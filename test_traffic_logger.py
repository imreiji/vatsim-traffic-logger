import unittest
from datetime import datetime, timezone

from traffic_logger import Area, load_area, open_db, record

SQUARE = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]
HOLE = [[4, 4], [6, 4], [6, 6], [4, 6], [4, 4]]


def pilot(lon=2, lat=2, cid=1, plan=None):
    return {"cid": cid, "callsign": f"TEST{cid}", "logon_time": "2026-01-01T00:00:00Z",
            "longitude": lon, "latitude": lat, "altitude": 30000, "groundspeed": 450,
            "heading": 90, "transponder": "1234",
            "last_updated": "2026-01-01T00:00:07.5Z", "flight_plan": plan}


def snap(seconds, *pilots):
    at = datetime.fromtimestamp(1_800_000_000 + seconds, timezone.utc)
    return {"general": {"update_timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.1234567Z")},
            "pilots": list(pilots), "controllers": [], "atis": []}


class AreaTest(unittest.TestCase):
    def test_inside_outside_and_hole(self):
        area = Area({"type": "Polygon", "coordinates": [SQUARE, HOLE]})
        self.assertTrue(area.contains(2, 2))
        self.assertFalse(area.contains(5, 5))
        self.assertFalse(area.contains(11, 5))

    def test_default_polygon_covers_moncton_and_gander(self):
        area = load_area("polygon.geojson")
        self.assertTrue(area.contains(-63.51, 44.88))   # CYHZ
        self.assertFalse(area.contains(-79.63, 43.68))  # CYYZ
        self.assertTrue(area.contains(-52.75, 47.62))   # CYYT
        self.assertTrue(area.contains(-60.43, 53.32))   # CYYR
        self.assertFalse(area.contains(-40, 50))        # Oceanic

    def test_buffer_distance(self):
        # At 60N a degree of longitude is about 30 NM, half of what it is at the equator.
        square = [[0, 55], [10, 55], [10, 65], [0, 65], [0, 55]]
        area = Area({"type": "Polygon", "coordinates": [square]}, buffer_nm=60)
        self.assertTrue(area.in_buffer(11.9, 60))
        self.assertFalse(area.in_buffer(12.1, 60))
        self.assertTrue(area.in_buffer(5, 54.1))
        self.assertFalse(area.in_buffer(5, 53.9))
        self.assertFalse(area.in_buffer(5, 60))  # Inside, so not in the buffer

    def test_bad_polygons_rejected(self):
        for ring in ([[0, 0], [1, 1], [0, 0]],
                     [[44, -163], [45, -163], [45, -162]],
                     [[179, 0], [-179, 0], [-179, 5], [179, 5]]):
            with self.assertRaises(ValueError):
                Area({"type": "Polygon", "coordinates": [ring]})
        with self.assertRaises(ValueError):
            Area({"type": "FeatureCollection", "features": []})


class RecordTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db(":memory:")
        self.addCleanup(self.db.close)
        self.area = Area({"type": "Polygon", "coordinates": [SQUARE]})

    def rec(self, *args):
        return record(self.db, self.area, snap(*args))

    def visits(self):
        return self.db.execute("SELECT * FROM visits ORDER BY id").fetchall()

    def test_enter_leave_and_reenter(self):
        self.assertEqual(self.rec(0, pilot(20)), (0, 0, 0, 0))
        self.assertEqual(self.rec(15, pilot()), (1, 0, 1, 0))
        self.assertEqual(self.rec(30, pilot(3)), (1, 0, 0, 0))
        self.assertEqual(self.rec(45, pilot(20)), (0, 0, 0, 1))
        self.assertEqual(self.rec(60, pilot()), (1, 0, 1, 0))
        first, second = self.visits()
        self.assertEqual(first["exit_reason"], "left_area")
        self.assertEqual(first["exited_at"] - first["entered_at"], 15)
        self.assertIsNone(second["exited_at"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM positions").fetchone()[0], 3)

    def test_buffer_to_polygon_is_one_visit(self):
        self.area = Area({"type": "Polygon", "coordinates": [SQUARE]}, buffer_nm=60)
        self.assertEqual(self.rec(0, pilot(10.5)), (1, 1, 1, 0))
        self.assertEqual(self.rec(15, pilot(9.5)), (1, 0, 0, 0))
        flags = [r[0] for r in self.db.execute("SELECT in_buffer FROM positions ORDER BY at")]
        self.assertEqual(flags, [1, 0])

    def test_duplicate_and_older_snapshots_skipped(self):
        self.rec(15, pilot())
        self.assertIsNone(self.rec(15, pilot()))
        self.assertIsNone(self.rec(0, pilot()))

    def test_short_dropout_keeps_visit(self):
        self.rec(0, pilot())
        self.assertEqual(self.rec(60), (0, 0, 0, 0))
        self.assertEqual(self.rec(75, pilot()), (1, 0, 0, 0))
        self.assertEqual(len(self.visits()), 1)

    def test_disconnect(self):
        self.rec(0, pilot())
        self.assertEqual(self.rec(105), (0, 0, 0, 1))
        self.assertEqual(self.visits()[0]["exit_reason"], "disconnected")

    def test_logger_downtime_splits_visit(self):
        self.rec(0, pilot())
        self.assertEqual(self.rec(3600, pilot()), (1, 0, 1, 1))
        self.assertEqual(self.visits()[0]["exit_reason"], "data_gap")

    def test_controllers_logged_by_prefix(self):
        def controller(callsign, facility=4):
            return {"cid": 9, "callsign": callsign, "logon_time": "2026-01-01T00:00:00Z",
                    "frequency": "118.400", "facility": facility}
        for t in (0, 15):
            s = snap(t)
            s["controllers"] = [controller("CYHZ_TWR"), controller("CYYZ_TWR"),
                                controller("CYHZ_OBS", 0)]
            s["atis"] = [controller("CYHZ_ATIS")]
            record(self.db, self.area, s, {"CYHZ"})
        rows = self.db.execute("SELECT * FROM controllers ORDER BY callsign").fetchall()
        self.assertEqual([r["callsign"] for r in rows], ["CYHZ_ATIS", "CYHZ_TWR"])
        self.assertEqual(rows[1]["last_seen_at"] - rows[1]["first_seen_at"], 15)

    def test_plan_filed_late_and_kept(self):
        self.rec(0, pilot())
        self.rec(15, pilot(plan={"departure": "CYHZ", "arrival": "CYYT"}))
        self.rec(30, pilot())
        self.assertEqual(self.visits()[0]["departure"], "CYHZ")

    def test_flight_plan_versions(self):
        first = {"departure": "CYHZ", "route": "A", "deptime": "1200"}
        for t, plan in ((0, first), (15, {**first, "assigned_transponder": "1234"}),
                        (30, {**first, "route": "B"}), (45, None), (60, first)):
            self.rec(t, pilot(plan=plan))
        rows = self.db.execute("SELECT at, route, deptime FROM flight_plans ORDER BY at").fetchall()
        self.assertEqual([(r[0] - 1_800_000_000, *r[1:]) for r in rows],
                         [(0, "A", "1200"), (30, "B", "1200"), (60, "A", "1200")])

    def test_atis_versions(self):
        for t, code, text in ((0, "A", ["RWY", "23"]), (15, "A", ["RWY", "23"]), (30, "B", ["RWY 14"]),
                              (45, None, None), (60, "B", ["RWY 14"])):
            s = snap(t)
            s["atis"] = [{"cid": 9, "callsign": c, "logon_time": "", "frequency": "121.000",
                          "facility": 4, "atis_code": code, "text_atis": text}
                         for c in ("CYHZ_ATIS", "CYYZ_ATIS")]
            record(self.db, self.area, s, {"CYHZ"})
        rows = self.db.execute("SELECT callsign, code, text, last_seen_at - first_seen_at FROM atis "
                               "ORDER BY first_seen_at").fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [("CYHZ_ATIS", "A", "RWY 23", 15), ("CYHZ_ATIS", "B", "RWY 14", 30)])

    def test_centres_logged_only_as_centres(self):
        s = snap(0)
        s["controllers"] = [{"cid": 9, "callsign": c, "logon_time": "", "frequency": "", "facility": f}
                            for c, f in (("BOS_CTR", 6), ("BOS_TWR", 4), ("NAT_FSS", 1), ("BOS_OBS", 0))]
        record(self.db, self.area, s, {"CYHZ"}, {"BOS", "NAT"})
        rows = self.db.execute("SELECT callsign FROM controllers ORDER BY callsign").fetchall()
        self.assertEqual([r[0] for r in rows], ["BOS_CTR", "NAT_FSS"])

    def test_prefiles_for_area_airports(self):
        def prefile(cid, departure, arrival, filed):
            return {"cid": cid, "callsign": f"TEST{cid}", "last_updated": f"2026-01-01T00:00:{filed}Z",
                    "flight_plan": {"departure": departure, "arrival": arrival}}
        for t, filed in ((0, "00"), (15, "00"), (30, "20")):
            s = snap(t)
            s["prefiles"] = [prefile(1, "CYHZ", "KBOS", filed), prefile(2, "EGLL", "CYHZ", "00"),
                             prefile(3, "KBOS", "KJFK", "00"),
                             {**prefile(4, "", "", "00"), "flight_plan": None}]
            record(self.db, self.area, s, {"CYHZ"})
        rows = self.db.execute("SELECT cid, last_seen_at - first_seen_at FROM prefiles "
                               "ORDER BY cid, filed_at").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(1, 15), (1, 0), (2, 30)])


if __name__ == "__main__":
    unittest.main()
