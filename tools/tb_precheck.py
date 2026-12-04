# Read-only deploy preflight for thermal_battery. Prints GO or STOP.
# Runs inside the appdaemon container on appdaemon.bdl; expects the HA token in
# a global TOKEN (tb_remote.ps1 -Token passes it on stdin, never on a command
# line). Not deployed: tools/ stays off the box.
import datetime as dt, json, sqlite3, urllib.request
from zoneinfo import ZoneInfo
PT = ZoneInfo("America/Vancouver")
HA = "http://homeassistant.bdl:8123/api/states/"
DB = "file:/conf/apps/thermal_battery/thermal_battery.db?mode=ro"
LEAD_MIN, PAD_MIN = 45, 30          # probe.lead_min + a safety pad
now = dt.datetime.now(PT)
stop = []


def st(e):
    r = urllib.request.Request(HA + e, headers={"Authorization": "Bearer " + TOKEN})
    return json.load(urllib.request.urlopen(r, timeout=10))


def pt(ts):
    return dt.datetime.fromtimestamp(ts, PT).strftime("%m-%d %H:%M") if ts else None


c = sqlite3.connect(DB, uri=True)
kv = {k: json.loads(v) for k, v in c.execute(
    "SELECT key, value FROM kv WHERE key IN ('live','tank_boost')")}
live = kv.get("live") or {}
ws, we = live.get("window_start"), live.get("window_end")
print("now", now.strftime("%m-%d %H:%M PT"), "| planned window", pt(ws), "-", pt(we))
t = now.timestamp()
if ws and we and ws - (LEAD_MIN + PAD_MIN) * 60 <= t <= we + PAD_MIN * 60:
    stop.append("inside planned window / probe lead-in (+%d min pad)" % PAD_MIN)
open_s = [n for n, z in live.get("zones", {}).items() if z.get("session")]
restores = [n for n, z in live.get("zones", {}).items() if z.get("restore")]
print("sessions", open_s, "| setpoint restores", restores,
      "| live.boost_active", live.get("boost_active"))
if open_s or restores or live.get("boost_active"):
    stop.append("session / setpoint restore / boost open")
tb = kv.get("tank_boost")
print("kv tank_boost", tb)
if tb and tb.get("owe"):
    stop.append("tank restore owed")

tgt = st("number.aeco_1988_hot_tank_target_temperature")
s2 = st("binary_sensor.aeco_1988_hp_stage_2_running")
lag = st("number.aeco_1988_backup_lag_time")
dif = st("number.aeco_1988_backup_differential")
bk = st("binary_sensor.aeco_1988_backup_running")
print("target", tgt["state"])
print("stage2", s2["state"], "since", s2["last_changed"], "| backup", bk["state"])
print("lag", lag["state"], lag["attributes"].get("unit_of_measurement"),
      "| differential", dif["state"], dif["attributes"].get("unit_of_measurement"))
if abs(float(tgt["state"]) - 27.8) >= 0.25:
    stop.append("target not 27.8")
if s2["state"] not in ("on", "off"):
    stop.append("stage2 unreadable")
if lag["attributes"].get("unit_of_measurement") != "min":
    stop.append("lag unit not min")
if bk["state"] != "off":
    stop.append("backup running")
print("STOP: " + "; ".join(stop) if stop else "GO")
