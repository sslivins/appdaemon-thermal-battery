"""Read-only scheduled observer. All outputs live outside AppDaemon's app tree."""

import argparse
import datetime as dt
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

from tools import schedules, thermal_inputs as inputs

TZ = ZoneInfo("America/Vancouver")
DAY = dt.timedelta(days=1)


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def save(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)


def temperatures(db, day):
    # Short reads avoid holding the metrics rollback-journal lock across days.
    pivot = {}
    marks = ",".join("?" for _ in inputs.CHANNELS)
    for hour in range(24):
        start = dt.datetime.combine(day, dt.time(hour))
        end = start + dt.timedelta(hours=1)
        rows = db.execute(f"SELECT ts,kind,value FROM temps_raw WHERE ts>=? AND ts<? "
                          f"AND kind IN ({marks})",
                          (start.isoformat(), end.isoformat(), *inputs.CHANNELS)).fetchall()
        for ts, kind, value in rows:
            pivot.setdefault(ts, {})[kind] = "" if value is None else str(value)
    for ts in sorted(pivot, key=lambda v: dt.datetime.fromisoformat(v).timestamp()):
        yield dt.datetime.fromisoformat(ts), {k: pivot[ts].get(k, "") for k in inputs.CHANNELS}


def history(db, cache, day):
    days = {}
    for age in range(75, 0, -1):
        date = day - age * DAY
        path = cache / f"{date}.json"
        if not path.exists():
            bins = inputs.integrate(temperatures(db, date)).get(date, {})
            if bins or age > 1:
                save(path, bins)
        else:
            bins = json.loads(path.read_text(encoding="utf-8"))
        if bins:
            days[date] = {int(k): v for k, v in bins.items()}
    if not days or max(days) < day - 3 * DAY:
        raise ValueError("no recent complete plant days")
    return days


def proposal(db, days, day, now):
    zones, window, table, weather = schedules.decision(db, days, day)
    start = weather[0]["t"]
    costs = [inputs.cop(table, r["Tout"]) for r in weather]
    blocks = schedules.plan(zones, weather, costs, window, "energy")
    live = dict(db.execute("SELECT zone,slab_need FROM decisions WHERE cycle_id=?", (str(day),)))
    report = {"cycle": str(day), "recorded": now.isoformat(),
              "issued": dt.datetime.fromtimestamp(start, TZ).isoformat(),
              "retrospective": now.timestamp() >= start + 1800,
              "plant_days": len(days), "cop_by_bin": table, "zones": {}}
    for name, block in blocks.items():
        z = zones[name]
        zone = {"rate_c_min": z.rate, "live_initial_need_c_min": live[name],
                "shadow_forced_minutes": len(block) * 30,
                "slots": [dt.datetime.fromtimestamp(weather[i]["t"], TZ).isoformat()
                          for i in sorted(block)], "simulated": {}}
        for band in schedules.BANDS:
            base = schedules.simulate(z, weather, costs, set(), band)
            planned = schedules.simulate(z, weather, costs, block, band)
            zone["simulated"][str(band)] = {
                "thermostat_only_low": base.low, "shadow_low": planned.low,
                "thermostat_only_recovery_min": base.recovery * 30,
                "shadow_recovery_min": planned.recovery * 30}
        report["zones"][name] = zone
    return report


def grade(db, day):
    rows = db.execute(
        "SELECT zone,actual_low,excluded,delivered,unplanned FROM decisions "
        "JOIN cycles USING(zone,cycle_id) WHERE cycle_id=?", (str(day),))
    results = {z: {"actual_low": low, "excluded": reason, "delivered_c_min": heat,
                   "unplanned_c_min": other}
               for z, low, reason, heat, other in rows
               if z in schedules.LOADS and reason is not None}
    return results if results.keys() == schedules.LOADS.keys() else None


def observe(apps, output, now, seed=False):
    cache = output / "plant"
    cache.mkdir(parents=True, exist_ok=True)
    today = now.date()
    with closing(readonly(apps / "thermal_battery" / "thermal_battery.db")) as db:
        for day in ([today - DAY, today] if seed else [today]):
            path = output / f"{day}.proposal.json"
            if path.exists():
                continue
            names = {r[0] for r in db.execute("SELECT zone FROM decisions WHERE cycle_id=?",
                                              (str(day),))}
            if not names.issuperset(schedules.LOADS):
                if names and day == today and now.hour >= 19:
                    raise ValueError("incomplete live decisions after window close")
                continue
            with closing(readonly(apps / "hvac_metrics" / "metrics.db")) as metrics:
                days = history(metrics, cache, day)
            save(path, proposal(db, days, day, now))
        for path in output.glob("*.proposal.json"):
            day = dt.date.fromisoformat(path.name.split(".")[0])
            result = output / f"{day}.actual.json"
            if day < today and not result.exists():
                actual = grade(db, day)
                if actual:
                    save(result, actual)
    return "recorded" if (output / f"{today}.proposal.json").exists() else "waiting for decisions"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apps", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed", action="store_true", help="also reconstruct yesterday")
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.apps.resolve()):
        parser.error("output must be outside the AppDaemon apps directory")
    args.output.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(TZ)
    status = {"checked": now.isoformat()}
    try:
        status["state"] = observe(args.apps, args.output, now, args.seed)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        save(args.output / "status.json", dict(status, state="error", error=str(exc)))
        raise
    save(args.output / "status.json", status)
    print(json.dumps(status))


if __name__ == "__main__":
    main()
