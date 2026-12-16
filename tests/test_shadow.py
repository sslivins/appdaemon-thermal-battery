import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import tb_slab
from tools import schedules, shadow


class ShadowTests(unittest.TestCase):
    def test_read_only_once_then_grade_without_overwriting_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apps, out = root / "apps", root / "out"
            battery = apps / "thermal_battery" / "thermal_battery.db"
            metrics = apps / "hvac_metrics" / "metrics.db"
            for path in (battery, metrics):
                path.parent.mkdir(parents=True)
            now = dt.datetime(2026, 12, 15, 11, 5, tzinfo=shadow.TZ)
            start = int(now.replace(minute=0).timestamp())
            with closing(sqlite3.connect(battery)) as db:
                db.executescript("""
                    CREATE TABLE decisions(zone,cycle_id,issued_ts,state,params,target,
                                           slab_need,actual_low,excluded);
                    CREATE TABLE cycles(zone,cycle_id,delivered,unplanned);
                    CREATE TABLE samples(ts,zone,calling,supply,ret,away);
                    CREATE TABLE forecast_snap(issued_ts,hour_ts,temp,gti);
                """)
                self.assertEqual(shadow.observe(apps, out, now), "waiting for decisions")
                db.executemany("INSERT INTO decisions VALUES(?, ?, ?, '[13,14,0]', ?, "
                               "13, 60, NULL, NULL)",
                               [(z, str(now.date()), start, json.dumps(tb_slab.default_params()))
                                for z in schedules.LOADS])
                db.executemany("INSERT INTO forecast_snap VALUES(?,?,0,0)",
                               [(start, start + i * 3600) for i in range(24)])
                db.commit()
                with closing(sqlite3.connect(metrics)) as plant:
                    plant.execute("CREATE TABLE temps_raw(ts,kind,value)")
                    first = now.replace(hour=0, minute=0) - shadow.DAY
                    plant.executemany("INSERT INTO temps_raw VALUES(?,?,?)",
                                      [((first + dt.timedelta(minutes=i)).isoformat(), k, v)
                                       for i in range(1440)
                                       for k, v in zip(shadow.inputs.CHANNELS,
                                                       [0, 1000, 3000, 1, 1, 0, 0, 0, 0])])
                    plant.commit()
                with closing(shadow.readonly(battery)) as reader:
                    with self.assertRaises(sqlite3.OperationalError):
                        reader.execute("DELETE FROM decisions")
                self.assertEqual(shadow.observe(apps, out, now), "recorded")
                path = out / "2026-12-15.proposal.json"
                original = path.read_bytes()
                self.assertFalse(json.loads(original)["retrospective"])
                db.execute("UPDATE decisions SET actual_low=12.9, excluded='', slab_need=99")
                db.execute("INSERT INTO cycles SELECT zone,cycle_id,125,20 FROM decisions")
                db.commit()
                shadow.observe(apps, out, now + shadow.DAY)
                self.assertEqual(path.read_bytes(), original)
                grade = json.loads((out / "2026-12-15.actual.json").read_bytes())
                self.assertEqual(grade["ski_room"]["actual_low"], 12.9)
