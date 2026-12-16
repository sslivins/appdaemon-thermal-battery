import datetime as dt
import json
import sqlite3
import unittest

import tb_slab
from tools import replay


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE forecast_snap(issued_ts, hour_ts, temp, gti);
            CREATE TABLE samples(zone, ts, air, calling, supply, ret, away, outdoor, floor);
        """)
        self.start = int(dt.datetime(2026, 11, 10, 12, tzinfo=dt.UTC).timestamp())
        self.end = self.start + 21 * 3600
        self.db.executemany("INSERT INTO forecast_snap VALUES(?,?,?,0)",
                            [(self.start + offset, t, temp)
                             for offset, temp in [(-300, -4), (1, 20)]
                             for t in range(self.start, self.end + 1, 3600)])

    def test_only_complete_as_issued_forecast(self):
        steps = replay.forecast(self.db, self.start, self.end)
        self.assertEqual({s["Tout"] for s in steps}, {-4})
        self.db.execute("DELETE FROM forecast_snap WHERE issued_ts<? AND hour_ts=?",
                        (self.start, self.start + 3600))
        self.assertIsNone(replay.forecast(self.db, self.start, self.end))

    def test_observations_do_not_leak_into_prediction(self):
        self.db.executemany("INSERT INTO samples VALUES('main_floor',?,13,0,30,20,1,0,NULL)",
                            [(t,) for t in range(self.start - 21600, self.end, 75)])
        row = ("2026-11-10", self.start, "[13,14,0]", json.dumps(tb_slab.default_params()), 13)

        def load():
            cycle, reason = replay.load(self.db, "main_floor", row, dt.UTC)
            self.assertIsNone(reason)
            return cycle

        original = load()
        self.db.execute("UPDATE samples SET air=19,outdoor=21 WHERE ts>=? AND ts<?",
                        (self.start, self.start + 3600))
        changed = load()
        self.assertNotEqual(original.observed, changed.observed)
        self.assertEqual(original.features, changed.features)
        self.assertEqual(original.slab, changed.slab)
        self.db.execute("UPDATE samples SET calling=1 WHERE ts>=? AND ts<?",
                        (self.start + 3600, self.start + 5400))
        heated = load()
        self.assertEqual(heated.features[:3], original.features[:3])
        self.assertGreater(heated.features[3][-1], original.features[3][-1])
        self.assertEqual(heated.coast, original.coast)
        self.assertGreater(heated.slab[-1], original.slab[-1])
        self.db.execute("DELETE FROM samples WHERE ts BETWEEN ? AND ?",
                        (self.start, self.start + 600))
        self.assertEqual(replay.load(self.db, "main_floor", row, dt.UTC)[1], "coverage")

    def test_only_completed_cycles_train_and_heat_cannot_cool(self):
        def cycle(i, temp):
            return replay.Cycle(dt.date(2026, 10, 1) + dt.timedelta(days=i),
                                i * 10, i * 10 + 9, 0, 13, [[1, 1]], [temp],
                                [14], [13], True, 60)

        history = [cycle(i, 11) for i in range(replay.WARMUP)]
        self.assertEqual(replay.calibrate(history)[1], 0)
        self.assertEqual(replay.fit(history)[-1], 0)
        current = cycle(len(history), 13)
        history[-1].end = current.start + 1
        self.assertEqual(list(replay.evaluate(history + [current])), [])
        history[-1].end = current.start
        expected = next(replay.evaluate(history + [current]))[1]
        current.observed = [25]
        self.assertEqual(next(replay.evaluate(history + [current]))[1], expected)

    def test_heat_ablation_keeps_the_same_fitted_coast(self):
        cycles = [replay.Cycle(dt.date(2026, 10, 1) + dt.timedelta(days=i),
                               i * 10, i * 10 + 9, 0, 13, [[1, 2]], [15],
                               [14], [12], True, 60)
                  for i in range(replay.WARMUP + 1)]
        models = next(replay.evaluate(cycles))[1]
        a, b = replay.calibrate(cycles[:-1])
        self.assertAlmostEqual(models["hybrid-off"][0], 13 - a)
        self.assertAlmostEqual(models["hybrid"][0] - models["hybrid-off"][0], 2 * b)
        self.assertGreater(models["response"][0], models["resp-off"][0])
