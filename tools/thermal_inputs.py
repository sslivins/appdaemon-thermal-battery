"""Historical inputs for offline scheduling. Nothing in this module actuates equipment."""

import argparse
import csv
import datetime as dt
import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

import tb_slab
from tools import replay

CHANNELS = ["out_temp"] + [f"hp{i}_{kind}" for i in (1, 2)
                           for kind in ("power", "thermal", "compressor", "mode")]


@dataclass(frozen=True)
class Delivery:
    start: int
    minutes: float
    heat: float


def deliveries(db, zone, start_ts=0, end_ts=2**63 - 1):
    bins = defaultdict(list)
    for row in db.execute("SELECT ts,calling,supply,ret,away FROM samples "
                          "WHERE zone=? AND ts>=? AND ts<? ORDER BY ts",
                          (zone, start_ts, end_ts)):
        bins[row[0] // 1800 * 1800].append(row)
    for start, rows in bins.items():
        if rows[0][0] - start > 120:
            continue
        minutes = heat = 0.0
        for (t, call, supply, ret, away), end in zip(rows, [r[0] for r in rows[1:]] + [start + 1800]):
            if not away or call is None or end - t > 180 or (call and None in (supply, ret)):
                break
            if call:
                minutes += (end - t) / 60
                heat += max(0, supply - ret) * (end - t) / 60
        else:
            if minutes:
                yield Delivery(start, minutes, heat)


def rate(history):
    # Three pseudo-observations at the controller's sparse-data fallback.
    full = [r.heat * 30 / r.minutes for r in history if r.minutes >= 27]
    if not full:
        return 200
    return (len(full) * median(full) + 3 * 200) / (len(full) + 3)


def capacity_score(rows):
    errors = []
    for i, r in enumerate(rows):
        if r.minutes < 27:
            continue
        hist = [h for h in rows[:i] if r.start - h.start <= 21 * 86400]
        old = tb_slab.charge_rate([{"q": h.heat / 100} for h in hist]) or 200
        actual = r.heat * 30 / r.minutes
        errors.append((r.start, abs(old - actual), abs(rate(hist) - actual)))
    return errors


def chronological(stream):
    # Local ISO strings interleave the two 01:00 hours on a fall-back day.
    records = []
    reader = csv.DictReader(stream)
    if not reader.fieldnames or set(reader.fieldnames) != {"ts", *CHANNELS}:
        raise ValueError("expected ts and HVAC plant channels: " + ", ".join(CHANNELS))
    for row in reader:
        stamp = dt.datetime.fromisoformat(row["ts"])
        if stamp.tzinfo is None:
            raise ValueError("plant timestamps need a UTC offset")
        records.append((stamp, row))
    yield from sorted(records, key=lambda pair: pair[0].timestamp())


def plant(path):
    """Daily outdoor bins of Wh input and gross heating Wh for both pumps."""
    days = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    coverage = defaultdict(float)
    tz = ZoneInfo("America/Vancouver")
    previous = None
    with path.open(newline="") as f:
        for stamp, row in chronological(f):
            if previous:
                start, last = previous
                seconds = stamp.timestamp() - start.timestamp()
                if seconds <= 0:
                    raise ValueError("plant samples must be in chronological order")
                if seconds <= 120 and all(last.values()):
                    bucket = math.floor(float(last["out_temp"]) / 3)
                    day = start.astimezone(tz).date()
                    coverage[day] += seconds
                    pair = days[day][bucket]
                    for hp in ("hp1_", "hp2_"):
                        power = float(last[hp + "power"])
                        mode = float(last[hp + "mode"])
                        if mode == 2:
                            raise ValueError("cooling data in heating study")
                        pair[0] += power * seconds / 3600
                        if mode == 1 and float(last[hp + "compressor"]) and power >= 200:
                            pair[1] += float(last[hp + "thermal"]) * seconds / 3600
            previous = stamp, row
    return {day: bins for day, bins in days.items() if coverage[day] >= 0.95 * 86400}


def curve(days, before):
    sums = defaultdict(lambda: [0.0, 0.0])
    for day, bins in days.items():
        if day < before:
            for key, (electric, thermal) in bins.items():
                sums[key][0] += electric
                sums[key][1] += thermal
    return {k: t / e for k, (e, t) in sums.items() if e >= 10000 and t > 0}


def cop(table, outdoor):
    key = math.floor(outdoor / 3)
    return table[min(table, key=lambda k: abs(k - key))]


def coasting(cycles):
    """Start at nightfall, stop at first call. No future air is used for initialization."""
    for c, first_call in cycles:
        stop = min(first_call, len(c.observed))
        if stop - c.night < 9:
            continue
        # The measured first half-hour is the anchor, not a scored observation.
        air = c.observed[c.night]
        offsets = range(c.night + 1, stop)
        yield [(c.slab[i] - c.slab[c.night], c.observed[i] - air) for i in offsets]


def read_cycles(db, zone):
    tz = ZoneInfo("America/Vancouver")
    for row in db.execute("SELECT cycle_id,issued_ts,state,params,actual_low FROM decisions "
                          "WHERE zone=? AND excluded='' AND actual_low IS NOT NULL ORDER BY issued_ts",
                          (zone,)):
        c, _ = replay.load(db, zone, row, tz)
        if c:
            first = db.execute("SELECT min(ts) FROM samples WHERE zone=? AND ts>=? AND ts<? "
                               "AND calling=1", (zone, c.start + 1800 * c.night, c.end)).fetchone()[0]
            yield c, (int(first or c.end) - c.start) // 1800


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("plant_csv", type=Path)
    args = parser.parse_args()
    days = plant(args.plant_csv)
    errors = []
    for day, bins in days.items():
        table = curve(days, day)
        actual = sum(e for e, _ in bins.values())
        if table and actual >= 1000:
            predicted = sum(t / cop(table, k * 3) for k, (_, t) in bins.items())
            errors.append((actual, abs(predicted - actual)))
    if not errors:
        parser.error("not enough plant history")
    print("Gross COP by lower bin edge (3 C bins):",
          {k * 3: round(v, 2) for k, v in sorted(curve(days, dt.date.max).items())})
    print("Plant days, electricity WAPE given thermal output:", len(errors),
          round(sum(e for _, e in errors) / sum(a for a, _ in errors), 3))
    db = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        for zone, in db.execute("SELECT DISTINCT zone FROM decisions ORDER BY zone"):
            scores = capacity_score(list(deliveries(db, zone)))
            print(zone, "full bins", len(scores), "MAE old/new",
                  [round(mean(v), 1) for v in list(zip(*scores))[1:]])
            paths = list(coasting(read_cycles(db, zone)))
            if paths:
                print("  coast n, hours, MAE hold/slab", len(paths), sum(map(len, paths)) / 2,
                      [round(mean(mean(abs(y - a*x) for x, y in p) for p in paths), 3)
                       for a in (0, 1)])
    finally:
        db.close()


if __name__ == "__main__":
    main()
