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
MAC = "binary_sensor.mechanical_room_macon_heat_pump_controller_"
PUMPS = [MAC + "fcec_hp_1_water_pump", MAC + "e540_hp_2_water_pump"]
LINKS = [MAC + "fcec_hp_1_heat_pump_connected", MAC + "e540_hp_2_heat_pump_connected"]
RELAYS = ["binary_sensor.aeco_1988_hp_stage_1_running",
          "binary_sensor.aeco_1988_hp_stage_2_running"]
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
    print("now", now.strftime("%m-%d %H:%M (Vancouver, UTC-7)"), "| cycle", live.get("cycle_id"),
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
    lag = st("number.aeco_1988_backup_lag_time")
    dif = st("number.aeco_1988_backup_differential")
    bk = st("binary_sensor.aeco_1988_backup_running")
    ta = tgt.get("attributes") or {}
    cur = num(tgt.get("state"))
    print("target", tgt.get("state"), "| polled", ta.get("polled_target"),
          "| min", ta.get("hot_tank_min_temp"), "| max", ta.get("hot_tank_max_temp"),
          "| data_acquired_at", ta.get("data_acquired_at"))
    if cur is None or abs(cur - NORMAL) >= 0.25:
        stop.append("target not %.1f" % NORMAL)
    # the new integration attributes are required: no legacy-mode GO
    for k in ("polled_target", "hot_tank_min_temp", "hot_tank_max_temp"):
        v = num(ta.get(k))
        if v is None or abs(v - NORMAL) >= 0.25:
            stop.append("%s not %.1f (needs hass_hbxcontrols >= 2.7.0)" % (k, NORMAL))
    # write records (hass_hbxcontrols >= 2.7.0): the counter and the
    # per-field records must be there (empty if nothing was written since
    # HA started); any record present must be well formed, and a last
    # write that failed or is still in flight is a STOP
    seq = ta.get("target_write_seq")
    if "target_write_seq" not in ta or isinstance(seq, bool) \
            or not isinstance(seq, int) or seq < 0:
        stop.append("target_write_seq missing/invalid (%r)" % (seq,))
    lw = ta.get("last_target_write")
    if not isinstance(lw, dict):
        stop.append("last_target_write missing/invalid (%r)" % (lw,))
        lw = {}
    for kind, w in sorted(lw.items()):
        ok = isinstance(w, dict) and kind in ("target", "min", "max")
        if ok:
            wq, wv = w.get("seq"), num(w.get("value"))
            ok = (isinstance(wq, int) and not isinstance(wq, bool)
                  and iso_ts(w.get("written_at")) is not None
                  and wv is not None and w.get("ok") in (True, False, None))
        if not ok:
            stop.append("last_target_write[%s] malformed (%r)" % (kind, w))
        elif w.get("ok") is not True:
            stop.append("last %s write not accepted (ok=%r, %.1f)"
                        % (kind, w.get("ok"), wv))
        elif abs(wv - NORMAL) >= 0.25:
            stop.append("last %s write was %.1f, not %.1f"
                        % (kind, wv, NORMAL))
    print("write records", lw, "| seq", seq)
    # the relays the app reads (same poll as data_acquired_at)
    pr = ta.get("polled_relays")
    print("polled_relays", pr)
    if not isinstance(pr, dict):
        stop.append("polled_relays missing (needs hass_hbxcontrols >= 2.7.0)")
    else:
        for k in ("stage_1", "stage_2"):
            if not isinstance(pr.get(k), bool):
                stop.append("polled_relays[%s] not true/false (%r)" % (k, pr.get(k)))
        if pr.get("backup") is not False:
            stop.append("polled_relays backup not false (%r)" % (pr.get("backup"),))
    acq = iso_ts(ta.get("data_acquired_at"))
    if acq is None or not -60 <= t - acq <= 120:
        stop.append("HBX snapshot not current (data_acquired_at %s)"
                    % ta.get("data_acquired_at"))
    # stage timing: Arctic water pumps + unit links (hass-macon), HBX relays
    for e in PUMPS + LINKS + RELAYS:
        s = st(e)
        print(e.split(".", 1)[1], s.get("state"), "since", s.get("last_changed"))
        want = ("on",) if e in LINKS else ("on", "off")
        if s.get("state") not in want:
            stop.append("%s is %s" % (e, s.get("state")))
    print("backup", bk.get("state"))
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
