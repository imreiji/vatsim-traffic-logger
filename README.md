# vatsim-traffic-logger

Logs VATSIM traffic inside a polygon to SQLite, from the public VATSIM data feed, every 15 seconds.
Needs Python 3.9+ and nothing else.

    python3 traffic_logger.py run
    python3 traffic_logger.py export visits visits.csv
    python3 traffic_logger.py export positions positions.csv
    python3 traffic_logger.py export controllers controllers.csv
    python3 traffic_logger.py export atis atis.csv
    python3 traffic_logger.py export prefiles prefiles.csv
    python3 traffic_logger.py export flight_plans flight_plans.csv

By default it covers Moncton (CZQM) and Gander domestic (CZQX) plus 60 NM around them.

    python3 traffic_logger.py run --buffer-nm 100
    python3 traffic_logger.py run --polygon my-area.geojson --controllers CYYZ,CZYZ

Draw your own area at https://geojson.io and save it as GeoJSON. Coordinates are `[longitude, latitude]`.

## What is stored

- `visits`: one row per aircraft per stay in the area, with flight plan, entry and exit.
  `exit_reason` is `left_area`, `disconnected` or `data_gap` (the logger was down).
- `positions`: one row per aircraft per snapshot. `in_buffer` is 1 outside the polygon itself.
  Use `updated_at`, not `at`, when working out event times.
- `controllers`: positions and ATIS online, matched by callsign prefix, plus the centres in and
  around the area (`--centres`).
- `atis`: each version of each ATIS, with its letter, text and when it was online.
- `flight_plans`: each version of each visit's flight plan, including times and remarks.
- `prefiles`: plans filed before connecting, to or from the airports in `--controllers`.

Times in the database are Unix seconds, UTC. CSV exports use ISO 8601. Nothing is deleted
automatically. Pilot names are not stored, but CIDs and callsigns are.

## Run as a service (Linux with systemd)

    sudo git clone https://github.com/imreiji/vatsim-traffic-logger /opt/vatsim-traffic-logger
    sudo cp /opt/vatsim-traffic-logger/vatsim-traffic-logger.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now vatsim-traffic-logger
    journalctl -u vatsim-traffic-logger -f

The database is `/var/lib/vatsim-traffic-logger/traffic.db`.

## Download API

`traffic_api.py` serves the database read-only over HTTP. Every request needs the token.

    curl -OJ -H "Authorization: Bearer $TOKEN" "https://example.com/visits?last=24h"
    curl -OJ -H "Authorization: Bearer $TOKEN" "https://example.com/positions?from=2026-12-23T18:00Z&to=2026-12-23T21:00Z&callsign=JZA*&format=json"

Paths are `/visits`, `/positions`, `/controllers`, `/atis`,
`/prefiles` and `/flight_plans`. All parameters are optional:

- `from`, `to`: a date, an ISO 8601 time or Unix seconds, in UTC unless there is an offset. `to` is
  exclusive, so `from=2026-12-23&to=2026-12-24` is one day. Everything that
  overlaps the period is included; for flight plans, that means their visit.
- `last`: instead of `from` and `to`, such as `90m`, `24h` or `7d`.
- `callsign`: exact, or a prefix such as `JZA*`. `cid`: exact.
- `airport`: departure or arrival (not for `/controllers` or `/atis`).
- `format`: `csv` (default) or `json`. `limit`: maximum number of rows.

To run it next to the logger on `127.0.0.1:8090`, behind an HTTPS reverse proxy:

    sudo install -m 600 /dev/null /etc/vatsim-traffic-api.token
    openssl rand -hex 32 | sudo tee /etc/vatsim-traffic-api.token >/dev/null
    sudo cp /opt/vatsim-traffic-logger/vatsim-traffic-api.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now vatsim-traffic-api

To listen elsewhere, set `API_ARGS` (such as `--host 172.17.0.1`) with `systemctl edit`.

## Tests

    python3 -m unittest

## Credits

`polygon.geojson` comes from the [VAT-Spy Data Project](https://github.com/vatsimnetwork/vatspy-data-project),
licensed CC BY-SA 4.0. The rest is MIT. For flight simulation only.
