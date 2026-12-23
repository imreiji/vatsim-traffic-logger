# vatsim-traffic-logger

Logs VATSIM traffic inside a polygon to SQLite, from the public VATSIM data feed, every 15 seconds.
Needs Python 3.9+ and nothing else.

    python3 traffic_logger.py run
    python3 traffic_logger.py export visits visits.csv
    python3 traffic_logger.py export positions positions.csv
    python3 traffic_logger.py export controllers controllers.csv

By default it covers Moncton (CZQM) and Gander domestic (CZQX) plus 60 NM around them.

    python3 traffic_logger.py run --buffer-nm 100
    python3 traffic_logger.py run --polygon my-area.geojson --controllers CYYZ,CZYZ

Draw your own area at https://geojson.io and save it as GeoJSON. Coordinates are `[longitude, latitude]`.

## What is stored

- `visits`: one row per aircraft per stay in the area, with flight plan, entry and exit.
  `exit_reason` is `left_area`, `disconnected` or `data_gap` (the logger was down).
- `positions`: one row per aircraft per snapshot. `in_buffer` is 1 outside the polygon itself.
  Use `updated_at`, not `at`, when working out event times.
- `controllers`: positions and ATIS online, matched by callsign prefix.

Times in the database are Unix seconds, UTC. CSV exports use ISO 8601. Nothing is deleted
automatically. Pilot names are not stored, but CIDs and callsigns are.

## Run as a service (Linux with systemd)

    sudo git clone https://github.com/imreiji/vatsim-traffic-logger /opt/vatsim-traffic-logger
    sudo cp /opt/vatsim-traffic-logger/vatsim-traffic-logger.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now vatsim-traffic-logger
    journalctl -u vatsim-traffic-logger -f

The database is `/var/lib/vatsim-traffic-logger/traffic.db`.

## Tests

    python3 -m unittest

## Credits

`polygon.geojson` comes from the [VAT-Spy Data Project](https://github.com/vatsimnetwork/vatspy-data-project),
licensed CC BY-SA 4.0. The rest is MIT. For flight simulation only.
