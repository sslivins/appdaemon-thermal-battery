# Read-only deploy preflight for thermal_battery. Prints GO or STOP.
# Runs inside the appdaemon container on appdaemon.bdl; expects the HA token in
# a global TOKEN (tb_remote.ps1 -Token passes it on stdin, never on a command
# line). Not deployed: tools/ stays off the box. Fails closed: anything it
# can't read or doesn't expect is a STOP.
import datetime as dt, json, math, sqlite3, sys, urllib.request
from zoneinfo import ZoneInfo
PT = ZoneInfo("America/Vancouver")
HA = "http://homeassistant.bdl:8123/api/states/"
DB = "file:/conf/apps/thermal_battery/thermal_battery.db?mode=ro"
LEAD_MIN, PAD_MIN = 45, 30          # probe.lead_min + a safety pad
NORMAL = 27.8                        # tank target the app restores to
LAGS = (30.0, 60.0)                  # ECO backup lag before / after the change
DIFF = 8.0                           # ECO backup differential (never changed)
now = dt.datetime.now(PT)
stop = []


def st(e):
    r = urllib.request.Request(HA + e, headers={"Authorization": "Bearer " + TOKEN})
    return json.load(urllib.request.urlopen(r, timeout=10))


def num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def pt(ts):
    return dt.datetime.fromtimestamp(ts, PT).strftime("%m-%d %H:%M") if ts else None


def iso_ts(s):
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def main():
    t = now.timestamp()
    c = sqlite3.connect(DB, uri=True)
    kv = {k: json.loads(v) for k, v in c.execute(
        "SELECT key, value FROM kv WHERE key IN ('live','tank_boost')")}
    live = kv.get("live")
    if not isinstance(live, dict) or not live.get("cycle_id"):
        stop.append("no live cycle on record")
        live = {}
    ws, we = num(live.get("window_start")), num(live.get("window_end"))
    print("now", now.strftime("%m-%d %H:%M PT"), "| cycle", live.get("cycle_id"),
          "| planned window", pt(ws), "-", pt(we))
    if ws is None or we is None:
        stop.append("no planned window on record")
    elif ws - (LEAD_MIN + PAD_MIN) * 60 <= t <= we + PAD_MIN * 60:
        stop.append("inside planned window / probe lead-in (+%d min pad)" % PAD_MIN)
    zones = live.get("zones") or {}
    open_s = [n for n, z in zones.items() if z.get("session")]
    restores = [n for n, z in zones.items() if z.get("restore")]
    print("sessions", open_s, "| setpoint restores", restores,
          "| live.boost_active", live.get("boost_active"))
    if open_s or restores or live.get("boost_active"):
        stop.append("session / setpoint restore / boost open")
    tb = kv.get("tank_boost")
    print("kv tank_boost", tb)
    if tb and (tb.get("owe") or tb.get("restoring")):
        stop.append("tank restore owed")

    tgt = st("number.aeco_1988_hot_tank_target_temperature")
    s2 = st("binary_sensor.aeco_1988_hp_stage_2_running")
    lag = st("number.aeco_1988_backup_lag_time")
    dif = st("number.aeco_1988_backup_differential")
    bk = st("binary_sensor.aeco_1988_backup_running")
    ta = tgt.get("attributes") or {}
    cur = num(tgt.get("state"))
    print("target", tgt.get("state"), "| min", ta.get("hot_tank_min_temp"),
          "| max", ta.get("hot_tank_max_temp"), "| last_poll", ta.get("last_poll"))
    if cur is None or abs(cur - NORMAL) >= 0.25:
        stop.append("target not %.1f" % NORMAL)
    if "hot_tank_min_temp" in ta or "hot_tank_max_temp" in ta:
        for k in ("hot_tank_min_temp", "hot_tank_max_temp"):
            v = num(ta.get(k))
            if v is None or abs(v - NORMAL) >= 0.25:
                stop.append("%s not %.1f" % (k, NORMAL))
        lp = iso_ts(ta.get("last_poll"))
        if lp is None or not -60 <= t - lp <= 120:
            stop.append("HBX poll not current (last_poll %s)" % ta.get("last_poll"))
    else:
        print("NOTE: HBX integration has no min/max/last_poll attributes:"
              " the app will not boost until it does")
    print("stage2", s2.get("state"), "since", s2.get("last_changed"),
          "| backup", bk.get("state"))
    if s2.get("state") not in ("on", "off"):
        stop.append("stage2 unreadable")
    if bk.get("state") != "off":
        stop.append("backup running / unreadable")
    lv, lu = num(lag.get("state")), (lag.get("attributes") or {}).get("unit_of_measurement")
    dv = num(dif.get("state"))
    print("lag", lag.get("state"), lu, "| differential", dif.get("state"),
          (dif.get("attributes") or {}).get("unit_of_measurement"))
    if lu != "min" or lv not in LAGS:
        stop.append("lag not one of %s min" % (LAGS,))
    if dv is None or abs(dv - DIFF) > 0.05:
        stop.append("differential not %.1f" % DIFF)


try:
    main()
except Exception as exc:  # noqa: BLE001
    stop.append("preflight error: %r" % exc)
print("STOP: " + "; ".join(stop) if stop else "GO")
sys.stdout.flush()
