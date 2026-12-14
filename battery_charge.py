#!/data/data/com.termux/files/usr/bin/python3.12
"""Battery-aware + window-limited charging control for the ZEB-SP110 plug.

Why both controls:
  * battery health  -> stop by 80 %, restart at 45 % (hysteresis)
  * fire safety     -> the plug only energises the charger inside allowed
                       windows, so the phone is not on charge all day while
                       nobody is home; a temperature guard cuts power early.

Run as a single-shot tick (cron every 10 min):
    python3.12 battery_charge.py --dry-run
Dry run (no plug contact, prints the decision):
    python3.12 battery_charge.py --dry-run

Output contract: prints ONLY when it acts or finds a fault, so an empty
stdout under cron (no_agent=True) means "all quiet".

Config  ~/.hermes/plug.json:
  {
    "ip": "192.168.1.x", "dev_id": "...", "local_key": "...", "version": 3.3,
    "on_below": 45, "off_above": 80, "force_on_below": 15,
    "fail_safe_target": 50, "temp_cooldown_min": 30,
    "windows": [["20:00","23:30"], ["07:00","08:30"]],
    "max_temp": 42, "stale_hours": 3
  }
  fail_safe_target: once the fail-safe fires, keep charging past the windows
    until this level. Without it the next tick sees "outside charge window"
    and switches off again, so the phone flaps between 15 % and ~20 % and the
    relay clicks every 20 minutes.
  windows: local HH:MM pairs; end < start means it crosses midnight.
  An empty/missing "windows" list means "allowed 24x7".
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
CONF = HOME / ".hermes" / "plug.json"
STATE = HOME / ".hermes" / "plug_state.json"
OVERRIDE = HOME / ".hermes" / "plug_override.json"
LOGDIR = HOME / ".hermes" / "logs"
LOG = LOGDIR / "battery_charge.log"

DEFAULTS = {
    "ip": None, "dev_id": None, "local_key": None, "version": 3.4,
    "on_below": 45, "off_above": 80, "force_on_below": 15,
    "fail_safe_target": 50, "temp_cooldown_min": 30,
    "windows": [["20:00", "23:30"], ["07:00", "08:30"]],
    "max_temp": 42, "stale_hours": 3,
}


def log(msg):
    LOGDIR.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return dict(default)


def battery():
    out = subprocess.run(["termux-battery-status"], capture_output=True,
                         text=True, timeout=60)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError((out.stderr or "no output")[:200])
    d = json.loads(out.stdout)
    return {"pct": int(d.get("percentage", -1)),
            "plugged": str(d.get("plugged", "")).upper(),
            "status": str(d.get("status", "")).upper(),
            "temp": float(d.get("temperature") or 0)}


def in_window(windows, now=None):
    """True if now falls inside any HH:MM window; empty list = always."""
    if not windows:
        return True
    now = now or time.localtime()
    cur = now.tm_hour * 60 + now.tm_min
    for start, end in windows:
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        s, e = sh * 60 + sm, eh * 60 + em
        if s <= e:
            if s <= cur < e:
                return True
        else:                       # crosses midnight
            if cur >= s or cur < e:
                return True
    return False


def recovery_update(pct, recovery, conf):
    """Fail-safe latch: enter at <= force_on_below, leave at >= fail_safe_target.

    While latched the windows are treated as open, so the tick that follows a
    fail-safe does not switch the plug straight back off. Hysteresis matters:
    without the second threshold the phone never gets above the entry level.
    """
    if pct <= conf["force_on_below"]:
        return True
    if recovery and pct >= conf.get("fail_safe_target", 50):
        return False
    return bool(recovery)


def hold_active():
    """True while the user has asked for charging to override the windows.

    plug_override.json = {"hold_on": true, "hold_until": "2026-12-13T23:30:00"}
    Used when someone is at home and wants the phone charging outside a window;
    clearing hold_on (or letting hold_until pass) returns control to the windows,
    so the next tick outside a window switches the plug off.
    """
    ov = load_json(OVERRIDE, {})
    if not ov.get("hold_on"):
        return False
    until = ov.get("hold_until")
    if until:
        try:
            if time.mktime(time.strptime(until, "%Y-%m-%dT%H:%M:%S")) <= time.time():
                return False
        except Exception:
            return False
    return True


def decide(pct, temp, plugged, plug_on, conf, allowed):
    """Pure decision -> (action, reason); action in on/off/none."""
    if plug_on and temp >= conf["max_temp"]:
        return "off", "temperature %.1fC >= %sC" % (temp, conf["max_temp"])
    if pct <= conf["force_on_below"] and plug_on is not True:
        return "on", "fail-safe: battery %d%%" % pct
    if plug_on is None:
        return "none", "plug state unknown"
    if plug_on and pct >= conf["off_above"]:
        return "off", "battery %d%% >= %d%%" % (pct, conf["off_above"])
    if plug_on and not allowed:
        return "off", "outside charge window, battery %d%%" % pct
    if plug_on and plugged == "UNPLUGGED":
        return "off", "plug on but phone reports UNPLUGGED"
    if (not plug_on) and allowed and pct <= conf["on_below"]:
        return "on", "battery %d%% <= %d%% in window" % (pct, conf["on_below"])
    return "none", "battery %d%%, plug %s, window %s" % (
        pct, "on" if plug_on else "off", "open" if allowed else "closed")


def plug_client(conf):
    # tinytuya, not pytuya: this SP110 speaks protocol 3.4 (pytuya stops at 3.3).
    # tinytuya falls back to pure-python pyaes when cryptography is absent, and
    # 3.4 is AES-CBC, so no GCM/pycryptodome is needed. 3.5 WOULD need GCM.
    import tinytuya
    return tinytuya.OutletDevice(conf["dev_id"], conf["ip"], conf["local_key"],
                                 version=float(conf.get("version", 3.4)))


def plug_is_on(conf):
    """True/False from the device, or None if unreachable."""
    try:
        st = plug_client(conf).status() or {}
        if st.get("Error"):
            log("status error: %s %s" % (st.get("Error"), st.get("Err")))
            return None
        dps = st.get("dps") or {}
        for k in ("1", "switch", "switch_1"):
            if k in dps:
                return bool(dps[k])
        return None
    except Exception as exc:
        log("status error: %s" % str(exc)[:160])
        return None


def plug_set(conf, want_on):
    d = plug_client(conf)
    return d.turn_on() if want_on else d.turn_off()


def tick(dry_run=False):
    conf = {**DEFAULTS, **load_json(CONF, DEFAULTS)}
    state = load_json(STATE, {"plug_on": None, "last_change": 0, "last_pct": None,
                              "failsafe_recovery": False, "temp_cut_at": 0})

    try:
        bat = battery()
    except Exception as exc:
        log("battery read failed: %s" % exc)
        print("Charging control: cannot read battery (%s); plug untouched." % exc)
        return 2

    pct, temp = bat["pct"], bat["temp"]
    held = hold_active()
    was_recovering = bool(state.get("failsafe_recovery"))
    recovery = recovery_update(pct, was_recovering, conf)
    # A latched fail-safe keeps the plug energised regardless of the clock: the
    # whole point of firing at 15 % is that the phone must reach a safe level,
    # and a window check ten minutes later would undo it.
    allowed = in_window(conf.get("windows")) or held or recovery
    configured = all(conf.get(k) for k in ("ip", "dev_id", "local_key"))
    if recovery != was_recovering:
        state["failsafe_recovery"] = recovery
        STATE.write_text(json.dumps(state))
        log("fail-safe latch %s at %d%%" % ("engaged" if recovery else
                                            "cleared (target %d%%)" % conf.get("fail_safe_target", 50),
                                            pct))

    if not configured and not dry_run:
        log("not configured (pct=%d%%, window=%s)" % (pct, "open" if allowed else "closed"))
        return 0                                      # silent until the key lands

    plug_on = state.get("plug_on") if not configured else plug_is_on(conf)
    action, reason = decide(pct, temp, bat["plugged"], plug_on, conf, allowed)

    # After a temperature cut, wait out the cooldown before energising again —
    # a hot cell that is switched straight back on cools on the charger and cuts
    # again, which is the same flapping in a different costume. The fail-safe
    # deliberately overrides this: a flat battery kills the agent.
    cooldown = conf.get("temp_cooldown_min", 30) * 60
    since_cut = time.time() - (state.get("temp_cut_at") or 0)
    if (action == "on" and not recovery and cooldown and
            since_cut < cooldown and reason.startswith("battery")):
        action, reason = "none", "temperature cooldown, %d min since cut" % (since_cut // 60)
    if action == "off" and "temperature" in reason:
        state["temp_cut_at"] = time.time()

    log("pct=%d%% temp=%.1f plugged=%s plug_on=%s window=%s%s%s -> %s (%s)" % (
        pct, temp, bat["plugged"], plug_on,
        "open" if allowed else "closed", " held" if held else "",
        " recovery" if recovery else "", action, reason))

    if dry_run:
        print("DRY-RUN %d%% %.1fC plugged=%s plug_on=%s window=%s%s -> %s (%s)" % (
            pct, temp, bat["plugged"], plug_on,
            "open" if allowed else "closed", " recovery" if recovery else "", action, reason))
        return 0

    if action == "none":
        if state.get("last_pct") != pct:
            state.update({"last_pct": pct, "last_change": time.time()})
            STATE.write_text(json.dumps(state))
        elif plug_on and pct < conf["off_above"]:
            hours = (time.time() - (state.get("last_change") or time.time())) / 3600.0
            if hours >= conf["stale_hours"]:
                print("Charging looks stuck: plug is on but the level has sat at %d%% "
                      "for %.0f h. Charger, cable or plug is probably dead." % (pct, hours))
                state["last_change"] = time.time()
                STATE.write_text(json.dumps(state))
        return 0

    want_on = (action == "on")
    try:
        plug_set(conf, want_on)
        verified = plug_is_on(conf)
        if verified is not None and verified != want_on:
            raise RuntimeError("device still reports %s" % ("on" if verified else "off"))
    except Exception as exc:
        log("control error: %s" % str(exc)[:200])
        print("Tried to switch the plug %s at %d%% but it failed (%s)." % (
            action.upper(), pct, str(exc)[:90]))
        return 1

    state.update({"plug_on": want_on, "last_change": time.time(), "last_pct": pct})
    STATE.write_text(json.dumps(state))
    log("switched %s" % action.upper())
    print("Charger %s — %d%%, %.0fC (%s)." % (
        "ON" if want_on else "OFF", pct, temp, reason))
    return 0


if __name__ == "__main__":
    sys.exit(tick(dry_run="--dry-run" in sys.argv))
