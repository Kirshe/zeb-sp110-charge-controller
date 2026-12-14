# zeb-sp110-charge-controller

Battery-aware, window-limited charging control for a phone that charges through a **ZEB-SP110
(Tuya 3.4) smart plug** — built for a phone that runs a Termux-based automation host 24×7.

Two goals, one controller:

* **Battery health** — never sit at 100 %. Charge up to 80 %, restart at 45 %.
* **Fire safety** — the charger only energises inside allowed windows, so the phone isn't on charge
  all day while nobody is home. A temperature guard cuts power early.

```
termux-battery-status ──► decide() ──► Tuya LAN (TCP 6668) ──► SP110 relay ──► charger
        ▲                                                                      │
        └───────────────────────── every 10 min (cron) ◄───────────────────────┘
```

## Requirements

* Termux with `termux-api` (`termux-battery-status` must work)
* Python 3.12 in Termux
* `tinytuya` — see the install note below; **`cryptography` is not required** for protocol 3.4

```bash
pkg install termux-api python
python3.12 -m pip install pyaes setuptools wheel requests colorama
python3.12 -m pip download tinytuya --no-deps -d /tmp/tt
python3.12 -m pip install --no-deps --no-build-isolation /tmp/tt/tinytuya-*.whl
```

`tinytuya` declares `cryptography`, which is Rust-built and won't install on Termux. It falls back
to pure-Python `pyaes`, which is fine for **3.1–3.4** (AES-CBC). Only **3.5** needs AES-GCM and
therefore a working pycryptodome/cryptography.

## Getting `device_id` + `local_key`

Neither the Zeb Home nor the Smart Life app shows these.

1. Pair the plug in **Smart Life** (same Tuya cloud as the Zeb app).
2. Free account at <https://iot.tuya.com> → Cloud → Create Cloud Project → industry *Smart Home*,
   data centre matching your country (India for IN).
3. Enable **IoT Core**, **Authorization Token Management**, **Device Status Notification**.
4. Project → **Devices → Link App Account → Add App Account** → scan the QR from Smart Life.
5. **Devices → All Devices** → copy the Device ID. → **Cloud → API Explorer → Device Management →
   Query Device Details** → read `local_key`.

The key **rotates on every re-pair** (and sometimes on firmware updates). If calls start failing with
`904`, re-fetch it.

### Which protocol version?

Don't assume — test:

```python
import tinytuya
for v in (3.3, 3.4, 3.5):
    try:
        print(v, tinytuya.OutletDevice(dev_id, ip, key, version=v).status())
    except Exception as e:
        print(v, type(e).__name__, e)
```

Symptom → cause:

| Result | Meaning |
|---|---|
| `904 Unexpected Payload` | wrong version/key for this firmware |
| `901 Unable to Connect` | wrong version branch or device asleep |
| socket opens, **zero bytes** back | family of wrong protocol version (3.3 sent to a 3.4 device) |
| `{'dps': {'1': False, ...}}` | **correct** — DP `1` is the relay |

## Configuration

`~/.hermes/plug.json` (never commit this file):

```json
{
  "ip": "192.168.1.21",
  "dev_id": "bf0a1c2d3e4f5a6b7c8d",
  "local_key": "0123456789abcdef",
  "version": 3.4,
  "on_below": 45,
  "off_above": 80,
  "force_on_below": 15,
  "windows": [["20:00", "23:30"], ["07:00", "08:30"]],
  "max_temp": 42,
  "stale_hours": 3
}
```

| Key | Meaning |
|---|---|
| `windows` | local `HH:MM` pairs the charger may run in. `end < start` crosses midnight. `[]` = 24×7 |
| `on_below` / `off_above` | hysteresis band; wide gaps stop the relay chattering |
| `force_on_below` | fail-safe: charge regardless of window, or the host dies and takes the automation with it |
| `fail_safe_target` | level the fail-safe stays latched to (default 50). Windows are ignored until it is reached |
| `temp_cooldown_min` | after a temperature cut, wait this long before energising again (default 30; the fail-safe overrides it) |
| `max_temp` | °C at which an ON plug is cut immediately |
| `stale_hours` | levels unchanged this long while "charging" = dead charger/cable/plug |

State lives in `~/.hermes/plug_state.json`; the log in `~/.hermes/logs/battery_charge.log`.

## Running it

```bash
python3.12 battery_charge.py --dry-run   # read battery, print the decision, touch nothing
bash battery_charge_tick.sh              # one real tick; silent unless it acts or faults
```

Cron (Hermes):

```
*/10 * * * *  → battery_charge_tick.sh   (no_agent: true, deliver: origin)
```

Silence is the contract: **empty stdout = healthy**. The script only speaks when it switches the
relay or detects a fault, so anything it sends is worth reading.

## Cost

0.6 s CPU per tick, ~1.4 min/day, ≈11 mAh — about 0.25 % of a 4,500 mAh cell.

## Why the fail-safe latches to a target

Firing the fail-safe only long enough to clear the entry threshold is worse than not firing it. The
sequence that motivated the latch, from the real log:

```
06:10  11%  -> on   (fail-safe: battery 11%)
06:20  17%  -> off  (outside charge window, battery 17%)
06:40  15%  -> on   (fail-safe: battery 15%)
06:50  21%  -> off  (outside charge window, battery 21%)
07:50  15%  -> on
08:00  22%  -> off
```

Twenty minutes of charging gains about six points, then the window rule switches off and the phone
drains back to the threshold. It never escapes, and the relay clicks every twenty minutes.

So `fail_safe_target` latches: the tick after a fail-safe treats the windows as open and keeps charging
until the target (default 50 %) is reached, then releases and normal window rules apply again. The
latch lives in `plug_state.json` (`failsafe_recovery`) so it survives restarts, and the temperature
guard still outranks it.

## Safety notes

* The SP110 is **10 A** rated (~2000 W). Fine for a phone charger; not for a geyser or AC.
* Local control needs the plug and the host on the same L2 network and a **DHCP reservation**, or the
  controller will one day address the wrong device.
* Keep the charging phone on a non-flammable surface, on its original charger, and check the cell for
  swelling periodically. Automation reduces unattended hours; it does not make an ageing battery safe.
