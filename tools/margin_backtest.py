"""Backtest the slab-charge margin rule against the decisions history.

Run next to the app (or on a copy of the DB):
    python3 tools/margin_backtest.py [--db PATH] [--since YYYY-MM-DD]

For every scored decision of a live zone it recomputes the margin each
variant would have used (from the hindcast errors it could have seen at the
time) and estimates the morning low that target would have produced:

    est_low = actual_low + (max(min(T_new, cap), low_none)
                            - max(min(T_old, cap), low_none))

i.e. the slab model sizes the charge so its predicted low moves 1:1 with the
target (down to the no-charge low; a capped charge can't go higher). This is
the model's own sensitivity, not a physics re-run, so it is only a guide.
Nights affected by home mode, manual setpoints, overrides, partial cycles
or missing samples are not scored (the house wasn't coasting on the plan).
"""

import argparse
import datetime as dt
import math
import os
import sqlite3
import sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import tb_slab  # noqa: E402

TARGET_LOW = 12.5
FLOOR = 12.0
EVAL_SETTLE_H = 48
GRADE_TIME = (9, 0)    # thermal_battery.yaml grade_time
TZ = ZoneInfo("America/Vancouver")
LIVE = ("main_floor", "basement_bunk_rooms", "master_bedroom", "ski_room")
VARIANTS = [
    # name, exclude, settle_h, quantile, days, fill_days, max_c
    ("current", False, 0, 0.9, 7, 0, 1.0),
    ("excl settle24", True, 24, 0.9, 7, 0, 1.0),
    ("excl settle48", True, 48, 0.9, 7, 0, 1.0),
    ("excl settle48 max.75", True, 48, 0.9, 7, 0, 0.75),
    ("excl settle48 q.8", True, 48, 0.8, 7, 0, 1.0),
    ("excl settle48 min_n3", True, 48, 0.9, 7, 0, 1.0, 3),
    ("excl fill14", True, 24, 0.9, 7, 14, 1.0),
    ("excl fill21", True, 24, 0.9, 7, 21, 1.0),
    ("excl fill21 q.8", True, 24, 0.8, 7, 21, 1.0),
    ("excl fill21 max.75", True, 24, 0.9, 7, 21, 0.75),
]


SAMPLE_S = 60          # app sample_s
MIN_COVERAGE = 0.5     # app min_sample_coverage


def load(db, since):
    rows = db.execute(
        "SELECT d.cycle_id, d.zone, d.issued_ts, d.target, d.capped,"
        " d.low_none, d.low_with, d.hind_low, d.actual_low, c.reason"
        " FROM decisions d LEFT JOIN cycles c ON c.cycle_id=d.cycle_id"
        " AND c.zone=d.zone WHERE d.hind_low IS NOT NULL AND"
        " d.actual_low IS NOT NULL ORDER BY d.issued_ts").fetchall()
    out = []
    for cid, zone, issued, target, capped, l0, lw, hind, act, reason in rows:
        if zone not in LIVE:
            continue
        out.append({
            "cycle": cid, "zone": zone, "issued": issued, "target": target,
            "capped": bool(capped), "l0": l0, "lw": lw, "err": hind - act,
            "act": act, "reasons": [r.strip() for r in (reason or "").split(";")],
            "eval": cid >= since, "ce": cycle_end(cid),
            "graded": reason is not None,
        })
    return out


def recent_errors(rows, now, days, min_n, fill_days):
    """Errors from the last `days`; if fewer than min_n, topped up with the
    most recent older ones back to `fill_days` (variant only)."""
    rows = sorted(rows, reverse=True)
    recent = [e for t, e in rows if t >= now - days * 86400]
    if len(recent) >= min_n or fill_days <= days:
        return recent
    older = [e for t, e in rows
             if now - fill_days * 86400 <= t < now - days * 86400]
    return recent + older[:min_n - len(recent)]


def cycle_end(cid):
    """Grade time the day after the cycle date (the app's `ce`)."""
    d = dt.datetime.strptime(cid, "%Y-%m-%d").replace(
        hour=GRADE_TIME[0], minute=GRADE_TIME[1], tzinfo=TZ)
    return (d + dt.timedelta(days=1)).timestamp()


def home_before(db, zone, issued, hours, ce):
    """Home mode from `hours` before the decision through the end of the
    graded cycle - the same check as ThermalBattery._margin_exclusion."""
    if hours <= 0:
        return False
    return bool(db.execute(
        "SELECT 1 FROM samples WHERE zone=? AND ts>=? AND ts<? AND away=0"
        " LIMIT 1", (zone, issued - hours * 3600, ce)).fetchone())


def away_covered(db, zone, issued, hours, ce):
    """Enough away samples to call the span away (absent history is
    unknown, not away) - as ThermalBattery._margin_exclusion."""
    t0 = issued - hours * 3600
    n = db.execute(
        "SELECT COUNT(*) FROM samples WHERE zone=? AND ts>=? AND ts<? AND"
        " away IS NOT NULL", (zone, t0, ce)).fetchone()[0]
    return n * SAMPLE_S / max(1.0, ce - t0) >= MIN_COVERAGE


def run(db, rows, variant):
    name, exclude, settle, q, days, fill, mx = variant[:7]
    min_n = variant[7] if len(variant) > 7 else 5
    for r in rows:
        base = tb_slab.margin_exclusion(r["reasons"])
        r["excl"] = base or (
            "home before" if home_before(db, r["zone"], r["issued"], settle,
                                         r["ce"])
            else "unknown" if not r["graded"] or (
                settle > 0 and not away_covered(db, r["zone"], r["issued"],
                                                settle, r["ce"]))
            else "")
        # same scored nights for every variant, and the production rule
        # for a valid night (clean, graded, away and covered) at the
        # strictest settle window
        r["skip"] = bool(
            base or not r["graded"]
            or home_before(db, r["zone"], r["issued"], EVAL_SETTLE_H,
                           r["ce"])
            or not away_covered(db, r["zone"], r["issued"], EVAL_SETTLE_H,
                                r["ce"]))
    res = []
    for r in rows:
        if not r["eval"] or r["skip"]:
            continue
        prior = [(p["issued"], p["err"]) for p in rows
                 if p["zone"] == r["zone"] and p["issued"] < r["issued"] - 3600
                 and p["issued"] >= r["issued"] - max(days, fill) * 86400
                 and not (exclude and p["excl"])]
        errs = recent_errors(prior, r["issued"], days, min_n, fill)
        m = tb_slab.error_margin(errs, q, min_n, 0.5, mx)
        t_new = TARGET_LOW + m
        cap = r["lw"] if r["capped"] else math.inf
        est = r["act"] + (max(min(t_new, cap), r["l0"])
                          - max(min(r["target"], cap), r["l0"]))
        res.append((r, t_new, est))
    return res


def summarize(name, res):
    by = {}
    for r, t, est in res:
        by.setdefault(r["zone"], []).append((r, t, est))
    print("\n== %s" % name)
    print("   %-20s %3s %7s %7s %7s %6s %6s" % (
        "zone", "n", "target", "act", "est", "<12.5", "<12.0"))
    tot = []
    for zone in LIVE:
        v = by.get(zone, [])
        if not v:
            continue
        tot += v
        print("   %-20s %3d %7.2f %7.2f %7.2f %6d %6d" % (
            zone, len(v), sum(t for _, t, _ in v) / len(v),
            sum(r["act"] for r, _, _ in v) / len(v),
            sum(e for _, _, e in v) / len(v),
            sum(e < TARGET_LOW - 0.05 for _, _, e in v),
            sum(e < FLOOR - 0.05 for _, _, e in v)))
    if tot:
        print("   %-20s %3d %7.2f %7.2f %7.2f %6d %6d" % (
            "all", len(tot), sum(t for _, t, _ in tot) / len(tot),
            sum(r["act"] for r, _, _ in tot) / len(tot),
            sum(e for _, _, e in tot) / len(tot),
            sum(e < TARGET_LOW - 0.05 for _, _, e in tot),
            sum(e < FLOOR - 0.05 for _, _, e in tot)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "thermal_battery.db"))
    ap.add_argument("--since", default="2026-11-08",
                    help="first cycle to score (all four zones live)")
    ap.add_argument("--nights", action="store_true",
                    help="print every scored night per variant")
    a = ap.parse_args()
    db = sqlite3.connect("file:%s?mode=ro" % a.db, uri=True)
    rows = load(db, a.since)
    print("actual low = measured; est = estimated low under the variant's"
          " target (see module doc). Nights since %s, excluded nights not"
          " scored." % a.since)
    for v in VARIANTS:
        res = run(db, rows, v)
        summarize(v[0], res)
        if a.nights:
            for r, t, est in res:
                print("     %s %-20s tgt %.2f->%.2f act %.2f est %.2f" % (
                    r["cycle"], r["zone"], r["target"], t, r["act"], est))


if __name__ == "__main__":
    main()
