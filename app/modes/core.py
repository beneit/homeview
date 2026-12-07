"""
Which mode a group is in, and what to send to switch it.

The mode a group is in is *derived* from the devices' live state, never
stored: the mode whose settings the devices show. The web service, the
recorder and the demo (js/demo/modes.js, the same rules) therefore agree
without passing anything between them, the answer is right whoever changed
the lamps (app, remote, wall switch, Tapo app), and a restart loses nothing.
When someone dims one bulb by hand, the group is in no mode ("custom"); that
is the truth, and it is what a later transition uses to notice a manual
override (designs/modes-design.md).

The functions here are pure apart from ``send``. ``live_of(node)`` is
:meth:`app.devices.Devices.live`: ``{"record", "online", ...}`` or None.
"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from app.devices.base import CommandError

logger = logging.getLogger(__name__)

# How far a reported value may be from the mode's and still match: a bulb may
# round what it is sent.
TOLERANCE = {"brightness": 1.0, "color_temp": 50.0, "hue": 2.0, "saturation": 2.0}

STATUS_MODE = "mode"         # the devices show one of the group's modes
STATUS_CUSTOM = "custom"     # they show something else
STATUS_OFF = "off"           # ... and that something is "all off"
STATUS_UNKNOWN = "unknown"   # a device's state is not known (yet)


def device_record(live):
    """
    The state to compare, or None when unknown. An unreachable device is an
    off device, as everywhere else in the app.
    """
    if not live:
        return None
    if live.get("online") is False:
        return {"state_on": 0.0}
    record = live.get("record") or {}
    return record if record.get("state_on") is not None else None


def _distance(field, a, b):
    d = abs(float(a) - float(b))
    return min(d, 360.0 - d) if field == "hue" else d


def setting_matches(setting, record):
    """
    Does a device show this setting? ``(True | False | None, reason)``;
    None when the record lacks a value the setting needs.
    """
    if record is None:
        return None, "state unknown"
    on = bool(record.get("state_on"))
    if on != bool(setting.get("state_on")):
        return False, "is on" if on else "is off"
    if not on:
        return True, ""
    mode = record.get("color_mode")
    for field, want in setting.items():
        if field == "state_on":
            continue
        if field == "color_temp" and mode not in (None, "white"):
            return False, "is in colour mode"
        if field in ("hue", "saturation") and mode not in (None, "color"):
            return False, "is in white mode"
        have = record.get(field)
        if have is None:
            return None, f"{field} unknown"
        if _distance(field, have, want) > TOLERANCE.get(field, 0.0):
            return False, f"{field} {_short(have)} (mode: {_short(want)})"
    return True, ""


def group_state(group, live_of):
    """
    ``{"status", "mode", "records"}``: the mode the group is in (``mode`` its
    id, or None) and what each device shows.
    """
    records = {node: device_record(live_of(node)) for node in group["devices"]}
    unknown = [node for node, rec in records.items() if rec is None]
    if unknown:
        return {"status": STATUS_UNKNOWN, "mode": None, "records": records,
                "unknown": unknown}
    for mode in group["modes"]:
        if all(setting_matches(mode["settings"][node], records[node])[0] is True
               for node in group["devices"]):
            return {"status": STATUS_MODE, "mode": mode["id"], "records": records}
    all_off = not any(rec.get("state_on") for rec in records.values())
    return {"status": STATUS_OFF if all_off else STATUS_CUSTOM, "mode": None,
            "records": records}


def find_mode(group, mode_id):
    for mode in group["modes"]:
        if mode["id"] == mode_id:
            return mode
    return None


def plan(group, spec, live_of):
    """
    What to send for a (validated) group spec: ``(mode_id_or_None,
    [(node, generic_command)])``. Raises ValueError for a spec that cannot be
    carried out (unknown mode, a group without modes).
    """
    command = spec.get("command", "apply")
    if command == "off":
        return None, [(node, {"state_on": 0}) for node in group["devices"]]
    if command == "apply":
        mode = find_mode(group, spec.get("mode"))
        if mode is None:
            raise ValueError(f"group {group['id']!r} has no mode {spec.get('mode')!r}")
    else:
        modes = group["modes"]
        if not modes:
            raise ValueError(f"group {group['id']!r} has no modes to cycle through")
        current = group_state(group, live_of)["mode"]
        ids = [m["id"] for m in modes]
        step = 1 if command == "next" else -1
        if current in ids:
            index = (ids.index(current) + step) % len(ids)
        else:
            index = 0 if step == 1 else len(ids) - 1
        mode = modes[index]
    return mode["id"], [(node, dict(mode["settings"][node])) for node in group["devices"]]


def setting_from_record(record, caps):
    """
    The current state of a device as a mode setting, limited to what the
    device may be set to (``caps``). Used by "save as mode".
    """
    if not record or not record.get("state_on"):
        return {"state_on": 0}
    out = {"state_on": 1}

    def take(field):
        value = record.get(field)
        spec = (caps or {}).get(field)
        if value is None or spec is None:
            return
        lo, hi = spec.get("min"), spec.get("max")
        value = float(value)
        if lo is not None:
            value = max(lo, value)
        if hi is not None:
            value = min(hi, value)
        out[field] = int(round(value))

    take("brightness")
    if record.get("color_mode") == "color":
        take("hue")
        take("saturation")
    else:
        take("color_temp")
    return out


def send(devices, commands, source=""):
    """
    Send ``[(node, generic_command)]``, all devices at the same time, skipping
    unreachable ones (they miss the change: designs/modes-design.md).
    Returns how many were handed over.

    A Tapo command from a thread waits for the bulb's read-back (0.2-0.9 s),
    so one after the other a mode of four bulbs would switch as a visible
    ripple: each gets its own thread. From inside the event loop (the
    automation engine) commands return at once and run as tasks, so they are
    sent directly; joining threads there would block the loop they need.
    """
    who = source or "modes"
    todo = []
    for node, cmd in commands:
        device = devices.get(node)
        if device is None:
            logger.error(f"{who}: unknown device {node!r}")
            continue
        live = devices.live(node)
        if live is not None and live.get("online") is False:
            logger.info(f"{who}: {node} is unreachable and misses {cmd}")
            continue
        todo.append((node, device, cmd))

    def one(item):
        node, device, cmd = item
        try:
            return bool(device.command(cmd))
        except CommandError as e:
            logger.error(f"{who}: {e}")
        except Exception as e:                       # noqa: BLE001
            logger.error(f"{who}: command {cmd} to {node} failed: {e!r}")
        return False

    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False
    if in_loop or len(todo) < 2:
        return sum(one(item) for item in todo)
    with ThreadPoolExecutor(max_workers=len(todo)) as pool:
        return sum(pool.map(one, todo))


def _short(value):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(f)) if f.is_integer() else f"{f:.1f}"
