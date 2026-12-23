#!/usr/bin/env python3
"""Read-only HTTP API for the traffic logger's database. Standard library only."""

import argparse
import csv
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from traffic_logger import PLAN_FIELDS, _utc

BATCH_ROWS = 1000
UNITS = {"m": 60, "h": 3600, "d": 86400}

log = logging.getLogger("traffic_api")

# Rows match if they overlap the period. Flight plans are all versions seen before the period's
# end, for visits that overlap it. In positions, the visit's own times
# are checked too, so that SQLite reads only the relevant visits instead of the whole table.
TABLES = {
    "visits": (
        f"""SELECT id, cid, callsign, aircraft, departure, arrival, flight_rules,
        filed_altitude, route, {_utc('v.entered_at')} AS entered_at,
        {_utc('v.last_seen_at')} AS last_seen_at, {_utc('v.exited_at')} AS exited_at,
        exit_reason, v.last_seen_at - v.entered_at AS seconds_inside FROM visits v""",
        ["v.last_seen_at >= :start", "v.entered_at < :end"], "v.entered_at, v.id"),
    "positions": (
        f"""SELECT visit_id, cid, callsign, {_utc('p.at')} AS at,
        {_utc('p.updated_at')} AS updated_at, latitude, longitude, altitude, groundspeed,
        heading, transponder, in_buffer
        FROM visits v CROSS JOIN positions p ON p.visit_id = v.id""",
        ["v.last_seen_at >= :start", "v.entered_at < :end", "p.at >= :start", "p.at < :end"],
        "v.id, p.at"),
    "controllers": (
        f"""SELECT cid, callsign, frequency, {_utc('v.first_seen_at')} AS first_seen_at,
        {_utc('v.last_seen_at')} AS last_seen_at FROM controllers v""",
        ["v.last_seen_at >= :start", "v.first_seen_at < :end"], "v.first_seen_at, v.callsign"),
    "atis": (
        f"""SELECT callsign, cid, frequency, code, {_utc('v.first_seen_at')} AS first_seen_at,
        {_utc('v.last_seen_at')} AS last_seen_at, text FROM atis v""",
        ["v.last_seen_at >= :start", "v.first_seen_at < :end"], "v.first_seen_at, v.callsign"),
    "flight_plans": (
        f"""SELECT visit_id, cid, callsign, {_utc('p.at')} AS at,
        {', '.join('p.' + field for field in PLAN_FIELDS)}
        FROM visits v CROSS JOIN flight_plans p ON p.visit_id = v.id""",
        ["v.last_seen_at >= :start", "v.entered_at < :end", "p.at < :end"], "v.id, p.at"),
    "prefiles": (
        f"""SELECT cid, callsign, aircraft, departure, arrival, flight_rules, filed_altitude,
        deptime, enroute_time, route, {_utc('v.filed_at')} AS filed_at,
        {_utc('v.first_seen_at')} AS first_seen_at, {_utc('v.last_seen_at')} AS last_seen_at
        FROM prefiles v""",
        ["v.last_seen_at >= :start", "v.first_seen_at < :end"], "v.first_seen_at, v.callsign"),
}
FILTERS = {
    "callsign": "v.callsign GLOB :callsign",
    "cid": "v.cid = :cid",
    "airport": "(v.departure = :airport OR v.arrival = :airport)",
}


def parse_time(text):
    """Unix seconds from Unix seconds, a date or an ISO 8601 time. UTC unless it has an offset."""
    if re.fullmatch(r"[0-9]{1,11}", text):
        return int(text)
    # A "+" in a URL query decodes to a space.
    iso = re.sub(r"[Zz]$", "+00:00", text.strip()).replace(" ", "+" if "T" in text else "T")
    try:
        at = datetime.fromisoformat(iso)
        return int((at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp())
    except (ValueError, OverflowError):
        raise ValueError(f"bad time {text!r}; use 2026-12-23, 2026-12-23T18:00Z or Unix seconds")


def build_query(table, params, now):
    """(sql, values, format) for a request. Raises ValueError if a parameter is wrong."""
    select, where, order = TABLES[table]
    params, where = dict(params), list(where)
    values = {"start": 0, "end": 1 << 62}

    last = params.pop("last", None)
    if last is not None:
        match = re.fullmatch(r"([0-9]{1,6})([mhd])", last)
        if not match:
            raise ValueError("last must look like 90m, 24h or 7d")
        if "from" in params or "to" in params:
            raise ValueError("use either last or from/to, not both")
        values["start"] = int(now) - int(match[1]) * UNITS[match[2]]
    if "from" in params:
        values["start"] = parse_time(params.pop("from"))
    if "to" in params:
        values["end"] = parse_time(params.pop("to"))
    if values["start"] >= values["end"]:
        raise ValueError("from must be earlier than to")

    fmt = params.pop("format", "csv")
    if fmt not in ("csv", "json"):
        raise ValueError("format must be csv or json")
    limit = params.pop("limit", None)
    if limit is not None and not re.fullmatch(r"[0-9]{1,12}", limit):
        raise ValueError("limit must be a whole number")

    for name, value in params.items():
        if name not in FILTERS or (name == "airport" and table in ("controllers", "atis")):
            raise ValueError(f"unknown parameter {name!r} for {table}")
        if name == "cid":
            if not re.fullmatch(r"[0-9]{1,12}", value):
                raise ValueError("cid must be a number")
            value = int(value)
        elif not re.fullmatch(r"[A-Za-z0-9_-]+\*?" if name == "callsign" else r"[A-Za-z0-9]+", value):
            raise ValueError(f"bad {name}")
        else:
            value = value.upper()
        where.append(FILTERS[name])
        values[name] = value

    sql = f"{select} WHERE {' AND '.join(where)} ORDER BY {order}"
    if limit is not None:
        sql += " LIMIT :limit"
        values["limit"] = int(limit)
    return sql, values, fmt


def render(rows, fmt):
    """Yield the response body in pieces, so large results never sit in memory."""
    names = [c[0] for c in rows.description]
    first = True
    if fmt == "csv":
        yield (",".join(names) + "\r\n").encode()
    while True:
        batch = rows.fetchmany(BATCH_ROWS)
        if not batch:
            break
        if fmt == "csv":
            out = io.StringIO(newline="")
            csv.writer(out).writerows(batch)
            yield out.getvalue().encode()
        else:
            text = ",\n".join(json.dumps(dict(zip(names, r)), ensure_ascii=False) for r in batch)
            yield (("[" if first else ",\n") + text).encode()
        first = False
    if fmt == "json":
        yield b"[]\n" if first else b"]\n"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # Drop clients that stall, which would otherwise hold a read lock.

    def reply(self, status, body, headers=()):
        data = (json.dumps(body) + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for header in headers:
            self.send_header(*header)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        sent = self.headers.get("Authorization", "").encode("latin-1", "replace")
        if not hmac.compare_digest(sent, b"Bearer " + self.server.token):
            return self.reply(401, {"error": "missing or wrong token"},
                              [("WWW-Authenticate", "Bearer")])
        url = urlsplit(self.path)
        table = url.path.strip("/")
        if table not in TABLES:
            return self.reply(404, {"error": "use one of: /" + ", /".join(TABLES)})
        try:
            params = parse_qs(url.query, keep_blank_values=True, max_num_fields=20)
            if any(len(v) > 1 for v in params.values()):
                raise ValueError("each parameter can be given only once")
            sql, values, fmt = build_query(table, {k: v[0] for k, v in params.items()}, time.time())
        except ValueError as e:
            return self.reply(400, {"error": str(e)})
        try:
            db = sqlite3.connect(self.server.db_uri, uri=True)
        except sqlite3.Error as e:
            log.error("Can't open the database: %s", e)
            return self.reply(503, {"error": "database unavailable"})
        with closing(db):
            try:
                rows = db.execute(sql, values)
            except sqlite3.Error as e:
                log.error("Query failed: %s", e)
                return self.reply(503, {"error": "database unavailable"})
            self.stream(rows, table, fmt)

    def stream(self, rows, table, fmt):
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8" if fmt == "csv"
                         else "application/json")
        self.send_header("Content-Disposition", f'attachment; filename="{table}.{fmt}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for piece in render(rows, fmt):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, sqlite3.Error) as e:
            # Without the final chunk the client can tell that the download is incomplete.
            log.warning("Download cut short: %s", e)
            self.close_connection = True

    def log_message(self, format, *args):
        log.info(format, *args)


def make_server(host, port, db_path, token):
    server = ThreadingHTTPServer((host, port), Handler)
    server.db_uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    server.token = token.encode()
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="traffic.db", help="SQLite file (default: %(default)s)")
    parser.add_argument("--host", default="127.0.0.1", help="default: %(default)s")
    parser.add_argument("--port", type=int, default=8090, help="default: %(default)s")
    parser.add_argument("--token-file", help="default: the systemd credential named token")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    path = args.token_file or os.path.join(os.environ.get("CREDENTIALS_DIRECTORY", "."), "token")
    try:
        token = Path(path).read_text(encoding="ascii").strip()
    except (OSError, ValueError) as e:
        sys.exit(f"Can't read the token: {e}")
    if len(token) < 32:
        sys.exit("The token must be at least 32 characters")
    server = make_server(args.host, args.port, args.db, token)
    log.info("Listening on %s:%d", args.host, args.port)
    server.serve_forever()


if __name__ == "__main__":
    main()
