#!/usr/bin/env python3
"""Log VATSIM pilots inside a GeoJSON polygon to SQLite. Standard library only."""

import argparse
import csv
import gzip
import json
import logging
import math
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone

from urllib.request import Request, urlopen

FEED_URL = "https://data.vatsim.net/v3/vatsim-data.json"
POLL_SECONDS = 15  # The feed is regenerated every 15 s; polling faster gains nothing.
MAX_BACKOFF_SECONDS = 120
BUFFER_NM = 60  # About 8 minutes of flight at 450 kt.
# Controllers have no position in the feed, so they are matched by callsign.
CONTROLLER_PREFIXES = ("CZQM,CZQX,CYHZ,CYQM,CYFC,CYSJ,CYYG,CYQY,CYZX,CYAW,"
                       "CYYT,CYQX,CYDF,CYJT,CYAY,CYYR,CYWK,CYZV")
# Centres and flight service stations in and around the area, by their VAT-Spy callsign prefixes:
# Moncton, Gander, Montreal, Gander and Shanwick Oceanic, Boston, New York.
CENTRE_PREFIXES = {"CZQM", "MCN", "CZQX", "GAND", "YQX", "CZUL", "MTL", "CZQO", "GAN", "NAT",
                   "EGGX", "BOS", "NY"}
CENTRE_FACILITIES = {1, 6}  # FSS and CTR
GRACE_SECONDS = 90  # How long a pilot may be missing from the feed before the visit ends.

log = logging.getLogger("traffic_logger")

SCHEMA = """
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY,
    cid INTEGER NOT NULL,
    callsign TEXT NOT NULL,
    logon_time TEXT NOT NULL,
    aircraft TEXT,
    departure TEXT,
    arrival TEXT,
    flight_rules TEXT,
    filed_altitude TEXT,
    route TEXT,
    entered_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    exited_at INTEGER,
    exit_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_visit
    ON visits (cid, callsign, logon_time) WHERE exited_at IS NULL;
CREATE INDEX IF NOT EXISTS visits_entered ON visits (entered_at);
CREATE TABLE IF NOT EXISTS positions (
    visit_id INTEGER NOT NULL REFERENCES visits (id),
    at INTEGER NOT NULL,  -- snapshot time
    updated_at INTEGER,   -- when VATSIM last heard from this pilot; use it for timing
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    altitude INTEGER,
    groundspeed INTEGER,
    heading INTEGER,
    transponder TEXT,
    in_buffer INTEGER NOT NULL,  -- 1 = outside the polygon but within the buffer
    PRIMARY KEY (visit_id, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS controllers (
    cid INTEGER NOT NULL,
    callsign TEXT NOT NULL,
    logon_time TEXT NOT NULL,
    frequency TEXT,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    PRIMARY KEY (cid, callsign, logon_time)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS atis (  -- one row per version of each ATIS
    callsign TEXT NOT NULL,
    cid INTEGER NOT NULL,
    logon_time TEXT NOT NULL,
    frequency TEXT,
    code TEXT,
    text TEXT NOT NULL,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    PRIMARY KEY (callsign, first_seen_at)
);
CREATE TABLE IF NOT EXISTS flight_plans (  -- one row per version of each visit's flight plan
    visit_id INTEGER NOT NULL REFERENCES visits (id),
    at INTEGER NOT NULL,  -- when this version was first seen
    flight_rules TEXT,
    aircraft TEXT,
    departure TEXT,
    arrival TEXT,
    alternate TEXT,
    deptime TEXT,
    enroute_time TEXT,
    fuel_time TEXT,
    cruise_tas TEXT,
    altitude TEXT,
    route TEXT,
    remarks TEXT,
    PRIMARY KEY (visit_id, at)
);
CREATE TABLE IF NOT EXISTS prefiles (  -- plans filed before connecting
    cid INTEGER NOT NULL,
    callsign TEXT NOT NULL,
    filed_at INTEGER NOT NULL,
    aircraft TEXT,
    departure TEXT,
    arrival TEXT,
    flight_rules TEXT,
    filed_altitude TEXT,
    deptime TEXT,
    enroute_time TEXT,
    route TEXT,
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    PRIMARY KEY (cid, callsign, filed_at)
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
"""


# The assigned squawk is left out: it changes often, and positions has the actual one.
PLAN_FIELDS = ("flight_rules", "aircraft", "departure", "arrival", "alternate", "deptime",
               "enroute_time", "fuel_time", "cruise_tas", "altitude", "route", "remarks")


# --- Polygon ---------------------------------------------------------------

def _in_ring(lon, lat, ring):
    inside = False
    x1, y1 = ring[-1]
    for x2, y2 in ring:
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
        x1, y1 = x2, y2
    return inside


def _near_ring(lon, lat, ring, nm):
    """True if the point is within nm of the ring, on a flat map centred on the point."""
    kx, ky = 60 * math.cos(math.radians(lat)), 60
    x1, y1 = (ring[-1][0] - lon) * kx, (ring[-1][1] - lat) * ky
    for px, py in ring:
        x2, y2 = (px - lon) * kx, (py - lat) * ky
        dx, dy = x2 - x1, y2 - y1
        length2 = dx * dx + dy * dy
        t = max(0, min(1, -(x1 * dx + y1 * dy) / length2)) if length2 else 0
        if math.hypot(x1 + t * dx, y1 + t * dy) <= nm:
            return True
        x1, y1 = x2, y2
    return False


class Area:
    """GeoJSON polygons, with holes, plus a buffer around them. Coordinates are [lon, lat]."""

    def __init__(self, geojson, buffer_nm=0):
        self.buffer_nm = buffer_nm
        self.polygons = []
        self._collect(geojson)
        if not self.polygons:
            raise ValueError("no Polygon or MultiPolygon found")

    def _collect(self, obj):
        kind = obj.get("type")
        if kind == "FeatureCollection":
            for feature in obj["features"]:
                self._collect(feature)
        elif kind == "Feature":
            self._collect(obj["geometry"] or {})
        elif kind == "GeometryCollection":
            for geometry in obj["geometries"]:
                self._collect(geometry)
        elif kind == "Polygon":
            self._add(obj["coordinates"])
        elif kind == "MultiPolygon":
            for rings in obj["coordinates"]:
                self._add(rings)

    def _add(self, rings):
        rings = [[(float(p[0]), float(p[1])) for p in ring] for ring in rings]
        if not rings:
            raise ValueError("polygon has no rings")
        for ring in rings:
            if len(set(ring)) < 3:
                raise ValueError("a polygon ring needs at least 3 different points")
            if any(not (-180 <= x <= 180 and -90 <= y <= 90) for x, y in ring):
                raise ValueError("coordinates out of range; GeoJSON order is [longitude, latitude]")
        xs, ys = zip(*rings[0])
        if max(xs) - min(xs) > 180:
            raise ValueError("polygon crosses the 180° meridian; split it into two polygons there")
        self.polygons.append((min(xs), min(ys), max(xs), max(ys), rings))

    def contains(self, lon, lat):
        for x1, y1, x2, y2, rings in self.polygons:
            if (x1 <= lon <= x2 and y1 <= lat <= y2 and _in_ring(lon, lat, rings[0])
                    and not any(_in_ring(lon, lat, hole) for hole in rings[1:])):
                return True
        return False

    def in_buffer(self, lon, lat):
        """True if outside the polygons but within buffer_nm of one."""
        return (self.buffer_nm > 0 and not self.contains(lon, lat)
                and any(_near_ring(lon, lat, ring, self.buffer_nm)
                        for *_, rings in self.polygons for ring in rings))


def load_area(path, buffer_nm=0):
    with open(path, encoding="utf-8-sig") as f:
        return Area(json.load(f), buffer_nm)


# --- Storage ---------------------------------------------------------------

def open_db(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    return db


def epoch(text):
    """Epoch seconds from a feed timestamp such as 2026-12-23T02:41:47.6491407Z."""
    return int(datetime.fromisoformat(text[:19]).replace(tzinfo=timezone.utc).timestamp())


def _record_plan(db, visit_id, plan, now):
    """Store the flight plan if it differs from the visit's latest one."""
    new = tuple(plan.get(field) for field in PLAN_FIELDS)
    old = db.execute(f"SELECT {', '.join(PLAN_FIELDS)} FROM flight_plans WHERE visit_id = ? "
                     "ORDER BY at DESC LIMIT 1", (visit_id,)).fetchone()
    if old is None or tuple(old) != new:
        db.execute(f"INSERT INTO flight_plans (visit_id, at, {', '.join(PLAN_FIELDS)}) "
                   f"VALUES ({', '.join('?' * (len(new) + 2))})", (visit_id, now, *new))


def _record_atis(db, atis, now):
    """Store the ATIS if it differs from the station's latest one, else extend that one."""
    text = " ".join(atis.get("text_atis") or [])
    if not text:
        return
    new = (atis["cid"], atis["logon_time"], atis["frequency"], atis.get("atis_code"), text)
    old = db.execute("SELECT first_seen_at, cid, logon_time, frequency, code, text FROM atis "
                     "WHERE callsign = ? ORDER BY first_seen_at DESC LIMIT 1",
                     (atis["callsign"],)).fetchone()
    if old is not None and tuple(old)[1:] == new:
        db.execute("UPDATE atis SET last_seen_at = ? WHERE callsign = ? AND first_seen_at = ?",
                   (now, atis["callsign"], old["first_seen_at"]))
    else:
        # OR REPLACE: the feed can briefly list one callsign twice.
        db.execute("INSERT OR REPLACE INTO atis (callsign, cid, logon_time, frequency, code, text, "
                   "first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (atis["callsign"], *new, now, now))


def record(db, area, snapshot, controller_prefixes=(), centre_prefixes=()):
    """Store one snapshot in one transaction.

    Returns (logged, in_buffer, entered, exited) counts, or None if it isn't newer than the last one.
    """
    now = epoch(snapshot["general"]["update_timestamp"])
    last = db.execute("SELECT value FROM state WHERE key = 'last_snapshot'").fetchone()
    if last and now <= last["value"]:
        return None

    pilots = {(p["cid"], p["callsign"], p["logon_time"]): p for p in snapshot["pilots"]}
    buffered = {k for k, p in pilots.items() if area.in_buffer(p["longitude"], p["latitude"])}
    inside = {k: p for k, p in pilots.items()
              if k in buffered or area.contains(p["longitude"], p["latitude"])}
    entered = exited = 0

    with db:
        still_open = {}
        for v in db.execute("SELECT * FROM visits WHERE exited_at IS NULL").fetchall():
            key = (v["cid"], v["callsign"], v["logon_time"])
            expired = now - v["last_seen_at"] > GRACE_SECONDS
            if key in inside and not expired:
                still_open[key] = v["id"]
                continue
            if key in pilots:
                # After a long gap we can't know whether the pilot stayed inside.
                reason = "data_gap" if expired else "left_area"
            elif expired:
                reason = "disconnected"
            else:
                continue  # Briefly missing from the feed; it may come back.
            db.execute("UPDATE visits SET exited_at = last_seen_at, exit_reason = ? WHERE id = ?",
                       (reason, v["id"]))
            exited += 1

        for key, p in inside.items():
            visit_id = still_open.get(key)
            if visit_id is None:
                visit_id = db.execute(
                    "INSERT INTO visits (cid, callsign, logon_time, entered_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?)", (*key, now, now)).lastrowid
                entered += 1
            db.execute("UPDATE visits SET last_seen_at = ? WHERE id = ?", (now, visit_id))
            plan = p.get("flight_plan")
            if plan:  # Keep the last known plan if it is removed later.
                db.execute(
                    "UPDATE visits SET aircraft = ?, departure = ?, arrival = ?, flight_rules = ?, "
                    "filed_altitude = ?, route = ? WHERE id = ?",
                    (plan.get("aircraft_short"), plan.get("departure"), plan.get("arrival"),
                     plan.get("flight_rules"), plan.get("altitude"), plan.get("route"), visit_id))
                _record_plan(db, visit_id, plan, now)
            db.execute("INSERT INTO positions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (visit_id, now, epoch(p["last_updated"]), p["latitude"], p["longitude"], p.get("altitude"),
                        p.get("groundspeed"), p.get("heading"), p.get("transponder"), key in buffered))

        for c in snapshot["controllers"] + snapshot["atis"]:
            prefix = c["callsign"].split("_")[0]
            # Facility 0 is an observer.
            if (c["facility"] and prefix in controller_prefixes
                    or c["facility"] in CENTRE_FACILITIES and prefix in centre_prefixes):
                db.execute(
                    "INSERT INTO controllers VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT DO UPDATE SET frequency = excluded.frequency, "
                    "last_seen_at = excluded.last_seen_at",
                    (c["cid"], c["callsign"], c["logon_time"], c["frequency"], now, now))
        for a in snapshot["atis"]:
            if a["callsign"].split("_")[0] in controller_prefixes:
                _record_atis(db, a, now)
        for p in snapshot.get("prefiles", ()):
            plan = p.get("flight_plan") or {}
            if (plan.get("departure") in controller_prefixes
                    or plan.get("arrival") in controller_prefixes):
                db.execute(
                    "INSERT INTO prefiles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (cid, callsign, filed_at) DO UPDATE "
                    "SET last_seen_at = excluded.last_seen_at",
                    (p["cid"], p["callsign"], epoch(p["last_updated"]), plan.get("aircraft_short"),
                     plan.get("departure"), plan.get("arrival"), plan.get("flight_rules"),
                     plan.get("altitude"), plan.get("deptime"), plan.get("enroute_time"),
                     plan.get("route"), now, now))
        db.execute("INSERT OR REPLACE INTO state VALUES ('last_snapshot', ?)", (now,))
    return len(inside), len(buffered), entered, exited


# --- Commands --------------------------------------------------------------

def fetch():
    request = Request(FEED_URL, headers={"Accept-Encoding": "gzip",
                                         "User-Agent": "vatsim-traffic-logger"})
    with urlopen(request, timeout=10) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return json.loads(body)


def run(db, area, controller_prefixes, centre_prefixes):
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    log.info("Logging every %d s. Press Ctrl+C to stop.", POLL_SECONDS)
    failures = 0
    while not stop.is_set():
        started = time.monotonic()
        delay = POLL_SECONDS
        try:
            result = record(db, area, fetch(), controller_prefixes, centre_prefixes)
            failures = 0
            if result:
                log.info("%d aircraft (%d in buffer), %d entered, %d exited", *result)
            else:
                log.info("Feed has not changed; skipped")
        except sqlite3.Error:
            raise  # Not a network problem: retrying would silently lose data.
        except Exception as e:  # Any bad download or malformed feed: keep running.
            failures += 1
            delay = min(POLL_SECONDS * 2 ** min(failures - 1, 4), MAX_BACKOFF_SECONDS)
            log.warning("Update failed (%s: %s); retrying in %d s", type(e).__name__, e, delay)
        stop.wait(max(0, delay - (time.monotonic() - started)))
    log.info("Stopped")


def _utc(column):
    return f"strftime('%Y-%m-%dT%H:%M:%SZ', {column}, 'unixepoch')"


EXPORTS = {
    "visits": f"""SELECT id, cid, callsign, aircraft, departure, arrival, flight_rules,
        filed_altitude, route, {_utc('entered_at')} AS entered_at,
        {_utc('last_seen_at')} AS last_seen_at, {_utc('exited_at')} AS exited_at,
        exit_reason, last_seen_at - entered_at AS seconds_inside
        FROM visits ORDER BY visits.entered_at, id""",
    "positions": f"""SELECT visit_id, cid, callsign, {_utc('at')} AS at,
        {_utc('updated_at')} AS updated_at, latitude, longitude,
        altitude, groundspeed, heading, transponder, in_buffer
        FROM positions JOIN visits ON visits.id = visit_id ORDER BY positions.at, visit_id""",
    "controllers": f"""SELECT cid, callsign, frequency, {_utc('first_seen_at')} AS first_seen_at,
        {_utc('last_seen_at')} AS last_seen_at
        FROM controllers ORDER BY controllers.first_seen_at, callsign""",
    "atis": f"""SELECT callsign, cid, frequency, code, {_utc('first_seen_at')} AS first_seen_at,
        {_utc('last_seen_at')} AS last_seen_at, text
        FROM atis ORDER BY atis.first_seen_at, callsign""",
    "flight_plans": f"""SELECT visit_id, cid, callsign, {_utc('at')} AS at,
        {', '.join('p.' + field for field in PLAN_FIELDS)}
        FROM flight_plans p JOIN visits ON visits.id = visit_id ORDER BY visit_id, p.at""",
    "prefiles": f"""SELECT cid, callsign, aircraft, departure, arrival, flight_rules,
        filed_altitude, deptime, enroute_time, route, {_utc('filed_at')} AS filed_at,
        {_utc('first_seen_at')} AS first_seen_at, {_utc('last_seen_at')} AS last_seen_at
        FROM prefiles ORDER BY prefiles.first_seen_at, callsign""",
}


def export(db, table, path):
    rows = db.execute(EXPORTS[table])
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(c[0] for c in rows.description)
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="traffic.db", help="SQLite file (default: %(default)s)")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("run", help="log traffic until stopped")
    p.add_argument("--polygon", default="polygon.geojson",
                   help="GeoJSON file (default: %(default)s)")
    p.add_argument("--buffer-nm", type=float, default=BUFFER_NM,
                   help="also log this far outside the polygon (default: %(default)s; 0 = off)")
    p.add_argument("--controllers", default=CONTROLLER_PREFIXES, metavar="PREFIXES",
                   help="comma-separated callsign prefixes to log; also the airports whose "
                        "prefiled plans are logged (default: %(default)s)")
    p.add_argument("--centres", default=",".join(sorted(CENTRE_PREFIXES)), metavar="PREFIXES",
                   help="prefixes to log only as a centre or FSS (default: %(default)s)")
    p = commands.add_parser("export", help="write logged data to a CSV file")
    p.add_argument("table", choices=EXPORTS)
    p.add_argument("output")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "run":
        try:
            area = load_area(args.polygon, args.buffer_nm)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as e:
            sys.exit(f"Can't use polygon {args.polygon}: {e}")
        run(open_db(args.db), area, set(args.controllers.upper().split(",")),
            set(args.centres.upper().split(",")))
    else:
        export(open_db(args.db), args.table, args.output)


if __name__ == "__main__":
    main()
