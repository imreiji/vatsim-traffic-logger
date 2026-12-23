import csv
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from urllib.parse import urlencode

from traffic_api import build_query, make_server, parse_time
from traffic_logger import open_db

T0 = 1_800_000_000
TOKEN = "t" * 32


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        path = os.path.join(folder.name, "traffic.db")
        cls.db = open_db(path)  # Stays open, like the logger's connection.
        cls.addClassCleanup(cls.db.close)
        with cls.db:
            for i, (callsign, dep, start, count) in enumerate(
                    [("ACA1", "CYHZ", 0, 10), ("JZA2", "CYYT", 1000, 3000)], 1):
                cls.db.execute(
                    "INSERT INTO visits (id, cid, callsign, logon_time, departure, route, entered_at,"
                    " last_seen_at) VALUES (?, ?, ?, '', ?, 'É, \"X\"', ?, ?)",
                    (i, i, callsign, dep, T0 + start, T0 + start + count - 1))
                cls.db.executemany(
                    "INSERT INTO positions VALUES (?, ?, ?, 1, 2, 3, 4, 5, '1200', 0)",
                    [(i, T0 + start + n, T0 + start + n) for n in range(count)])
            cls.db.execute("INSERT INTO controllers VALUES (9, 'CYHZ_TWR', '', '118.4', ?, ?)",
                           (T0, T0 + 50))
            cls.db.execute("INSERT INTO atis VALUES ('CYHZ_ATIS', 9, '', '121.0', 'A', 'RWY 23', ?, ?)",
                           (T0, T0 + 50))
            cls.db.execute("INSERT INTO prefiles (cid, callsign, filed_at, arrival, first_seen_at, last_seen_at)"
                           " VALUES (7, 'ACA7', ?, 'CYHZ', ?, ?)", (T0 - 60, T0, T0 + 50))
            cls.db.executemany("INSERT INTO flight_plans (visit_id, at, route) VALUES (?, ?, ?)",
                               [(1, T0, "A"), (1, T0 + 5, "B"), (2, T0 + 1000, "C")])
        cls.server = make_server("127.0.0.1", 0, path, TOKEN)
        thread = threading.Thread(target=cls.server.serve_forever)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def get(self, table, token=TOKEN, **params):
        params = {k.rstrip("_"): v for k, v in params.items()}
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", f"/{table}?{urlencode(params)}",
                           headers={"Authorization": f"Bearer {token}"} if token else {})
        response = connection.getresponse()
        return response.status, response.read().decode()

    def rows(self, table, **params):
        status, body = self.get(table, format="json", **params)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_token_required(self):
        for token in (None, "wrong", TOKEN + "x", "é"):
            self.assertEqual(self.get("visits", token)[0], 401)

    def test_visits_overlapping_period(self):
        names = lambda **p: [r["callsign"] for r in self.rows("visits", **p)]
        self.assertEqual(names(), ["ACA1", "JZA2"])
        self.assertEqual(names(from_=T0 + 5, to=T0 + 1000), ["ACA1"])
        self.assertEqual(names(from_=T0 + 10), ["JZA2"])
        self.assertEqual(names(from_=T0 + 10, to=T0 + 1000), [])

    def test_positions_in_period(self):
        self.assertEqual(len(self.rows("positions", from_=T0 + 5, to=T0 + 1002)), 7)
        self.assertEqual(len(self.rows("positions")), 3010)  # Several batches
        self.assertEqual(len(self.rows("positions", limit=3)), 3)

    def test_filters(self):
        for params in ({"callsign": "jza*"}, {"callsign": "JZA2"}, {"cid": 2}, {"airport": "cyyt"}):
            self.assertEqual([r["id"] for r in self.rows("visits", **params)], [2], params)
        self.assertEqual(self.rows("visits", callsign="JZA"), [])
        self.assertEqual(len(self.rows("controllers", callsign="CYHZ*", to=T0 + 1)), 1)

    def test_atis_and_prefiles(self):
        self.assertEqual([r["code"] for r in self.rows("atis", from_=T0 + 20, to=T0 + 30)], ["A"])
        self.assertEqual(self.rows("atis", from_=T0 + 51), [])
        self.assertEqual([r["callsign"] for r in self.rows("prefiles", airport="CYHZ")], ["ACA7"])
        self.assertEqual(self.rows("prefiles", to=T0), [])
        self.assertEqual(self.get("atis", airport="CYHZ")[0], 400)

    def test_flight_plans(self):
        routes = lambda **p: [r["route"] for r in self.rows("flight_plans", **p)]
        self.assertEqual(routes(from_=T0 + 8, to=T0 + 100), ["A", "B"])
        self.assertEqual(routes(to=T0 + 5), ["A"])
        self.assertEqual(routes(airport="CYYT"), ["C"])

    def test_csv(self):
        status, body = self.get("visits", callsign="ACA1")
        self.assertEqual(status, 200)
        row, = csv.DictReader(io.StringIO(body, newline=""))
        self.assertEqual((row["route"], row["entered_at"]), ('É, "X"', "2027-01-15T08:00:00Z"))

    def test_bad_requests(self):
        for params in ({"from_": "soon"}, {"from_": 5, "to": 5}, {"last": "1y"}, {"frm": 1},
                       {"last": "1h", "to": 5}, {"format": "xml"}, {"limit": -1}, {"cid": "x"},
                       {"callsign": "' OR 1=1"}):
            self.assertEqual(self.get("visits", **params)[0], 400, params)
        self.assertEqual(self.get("controllers", airport="CYHZ")[0], 400)
        self.assertEqual(self.get("state")[0], 404)

    def test_times(self):
        expected = 1_798_048_800  # 2026-12-23T18:00:00Z
        for text in (str(expected), "2026-12-23T18:00Z", "2026-12-23T18:00:00", "2026-12-23 18:00",
                     "2026-12-23T14:00-04:00", "2026-12-23T20:00 02:00"):
            self.assertEqual(parse_time(text), expected, text)
        self.assertEqual(parse_time("2026-12-23"), expected - 18 * 3600)
        self.assertEqual(build_query("visits", {"last": "2h"}, T0)[1]["start"], T0 - 7200)


if __name__ == "__main__":
    unittest.main()
