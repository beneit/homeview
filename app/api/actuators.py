"""
Actuator routes: what the plugs, bulbs and remotes are doing, and switching them.

    GET  api/actuators            plugs, bulbs and remotes, live
    POST api/actuators/set        {"target": "plug_1", "command": "toggle"}
                                  or a generic command:
                                  {"target": "bulb_1", "set": {"brightness": 40}}
    POST api/actuators/firmware   {"target": "bulb_1", "action": "check"|"install"}

The state comes from each device's live view (:meth:`app.devices.base.Device.live`):
for Zigbee the shared ZigbeeClient cache, which Zigbee2MQTT refreshes on every
change whoever caused it; for Tapo bulbs the web service's own poll. Both are
read through the device interfaces, so this module sees ``state_on``, never
"ON". Polling costs no database query. Commands go through the interfaces too.
"""

import logging
import time

from flask import Blueprint

from app.api.common import body_json, fail, ok, services, unavailable

logger = logging.getLogger(__name__)

bp = Blueprint("actuators", __name__)

# If Zigbee2MQTT's availability feature is off, treat silence this long as offline.
STALE_AFTER_SECONDS = 15 * 60
# How long POST set waits for Zigbee2MQTT to echo the new state, so the answer
# can carry the real state instead of a guess. (A Tapo bulb is read back.)
ACK_WAIT_SECONDS = 1.0
COMMANDS = ("on", "off", "toggle")

SWITCH_ON, SWITCH_OFF = "on", "off"
SWITCH_OFFLINE, SWITCH_UNKNOWN = "offline", "unknown"


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def switch_state(live):
    """``on`` / ``off`` / ``offline`` / ``unknown``: what the pill shows."""
    if not live:
        return SWITCH_UNKNOWN
    if live.get("online") is False:
        return SWITCH_OFFLINE
    value = (live.get("record") or {}).get("state_on")
    if value == 1:
        return SWITCH_ON
    if value == 0:
        return SWITCH_OFF
    return SWITCH_UNKNOWN


def telemetry(state):
    """The short readings under an actuator's name."""
    bits = []
    mode = state.get("color_mode")
    for key, fmt in (("brightness", "{:.0f} %"), ("color_temp", "{:.0f} K"),
                     ("hue", "hue {:.0f}°"), ("saturation", "sat {:.0f} %"),
                     ("power", "{:.1f} W"), ("voltage", "{:.0f} V"),
                     ("energy", "{:.2f} kWh"), ("linkquality", "lqi {:.0f}")):
        if key == "color_temp" and mode == "color":
            continue
        if key in ("hue", "saturation") and mode == "white":
            continue
        value = _number(state.get(key))
        if value is not None:
            bits.append(fmt.format(value))
    return bits


def _feature(cfg):
    return {"zigbee": "zigbee", "tapo": "tapo"}.get(cfg.get("type"))


def _bulb_details(info):
    """What the Actuators list shows about a bulb besides its state."""
    warnings = []
    if info.get("overheated"):
        warnings.append("overheated")
    if info.get("error"):
        warnings.append(info["error"])
    settings = []
    for key, label in (("auto_update", "auto update"), ("power_on", "after power cut"),
                       ("circadian", "circadian"), ("dynamic_effects", "dynamic effects")):
        value = info.get(key)
        if value is None:
            continue
        shown = {True: "on", False: "off", "last_state": "last state"}.get(value, str(value))
        settings.append(f"{label}: {shown}")
    rssi = _number(info.get("rssi"))
    return {
        "warnings": warnings,
        "details": " · ".join(bit for bit in (
            info.get("model"), info.get("host"),
            f"fw {info['firmware']}" if info.get("firmware") else None,
            f"{rssi:.0f} dBm" if rssi is not None else None) if bit),
        "settings": " · ".join(settings),
        "firmware": {
            "version": info.get("firmware"),
            "cloud": info.get("cloud"),
            "latest": info.get("latest_firmware"),
            "update_available": info.get("update_available"),
            "updating": bool(info.get("updating")),
        },
        "unreachable_since": info.get("unreachable_since"),
        "updating": bool(info.get("updating")),
    }


def actuator_entry(devices, node, cfg):
    device = devices.get(node)
    live = device.live() if device is not None else None
    live = live or {}
    record = live.get("record") or {}
    entry = {
        "node": node,
        "name": cfg.get("name", node),
        "type": cfg.get("type"),
        "feature": _feature(cfg),
        "switch": switch_state(live),
        "telemetry": telemetry(record),
        "last_seen": live.get("last_seen"),
        "reachable": live.get("online") is not False,
        "capabilities": device.capabilities() if device is not None else {},
        "state": record,
    }
    if cfg.get("type") == "tapo":
        entry.update(_bulb_details(live.get("info") or {}))
        if entry["updating"] and entry["switch"] == SWITCH_OFFLINE:
            entry["switch"] = SWITCH_UNKNOWN
    return entry


def remote_entry(devices, node, cfg):
    zigbee_client = devices.zigbee_client
    snap = zigbee_client.snapshot(node)
    state = snap["state"]
    battery = state.get("battery")
    return {
        "node": node,
        "name": cfg.get("name", node),
        "online": zigbee_client.is_online(node) is not False,
        "last_action": state.get("action") or None,
        "last_seen": snap["last_seen"],
        "battery_text": (f"{battery:.0f} %" if isinstance(battery, (int, float))
                         and not isinstance(battery, bool) else "—"),
        "mapped": len(cfg.get("actions") or {}),
        "buttons": button_list(devices, cfg),
    }


def button_list(devices, cfg):
    """What each mapped button does, in words (with mode names)."""
    from app.api.automations import mode_names_for
    from app.automation.schema import describe_actions
    from app.devices.commands import as_spec_list
    names = mode_names_for(getattr(devices, "modes", None))
    return [{"action": action, "does": describe_actions(as_spec_list(specs), devices.config, names)}
            for action, specs in (cfg.get("actions") or {}).items() if specs]


@bp.route("/actuators")
def actuators():
    """
    Plugs, bulbs and remotes.

    ``devices`` is the original raw form (kept for scripts); ``actuators``
    and ``remotes`` are what the Actuators tab draws.
    """
    svc = services()
    zc = svc.zigbee_client
    actuator_config = {n: c for n, c in svc.actuator_config.items()
                       if c.get("type") != "zigbee" or zc is not None}
    remote_config = svc.remote_config if zc is not None else {}

    devices = []
    for node, cfg in {**actuator_config, **remote_config}.items():
        live = svc.devices.live(node) or {}
        devices.append({
            "node": node,
            "name": cfg.get("name", node),
            "role": cfg.get("role"),
            "online": live.get("online"),
            "last_seen": live.get("last_seen"),
            "state": live.get("record") or {},
        })
    return ok(
        connected=bool(zc is not None and zc.connected),
        zigbee=zc is not None,
        devices=devices,
        actuators=[actuator_entry(svc.devices, n, c) for n, c in actuator_config.items()],
        remotes=[remote_entry(svc.devices, n, c) for n, c in remote_config.items()],
    )


def _target(svc, body):
    target = body.get("target")
    if target not in svc.actuator_config:
        return None, fail(f"{target!r} is not an actuator", 403)
    missing = svc.transport_ok(target)
    if missing:
        return None, unavailable(missing)
    return target, None


@bp.route("/actuators/set", methods=["POST"])
def actuators_set():
    """
    Switch or set an actuator.

    Only ``role: actuator`` devices, through the same dispatcher the remote's
    buttons and the automations use -- one path from an intention to a
    device command. The answer carries the resulting state: a Zigbee plug's
    echo (waited for briefly), a bulb's read-back.
    """
    from app.devices import CommandError

    svc = services()
    body = body_json()
    target, error = _target(svc, body)
    if error:
        return error

    if "set" in body:
        generic = body.get("set")
        device = svc.devices.get(target)
        try:
            device.check_command(generic)
        except CommandError as e:
            return fail(str(e))
        spec = {"target": target, "set": generic}
    else:
        command = str(body.get("command", "toggle")).strip().lower()
        if command not in COMMANDS:
            return fail(f"unknown command {command!r}; use on, off or toggle")
        spec = {"target": target, "command": command}

    zigbee = svc.device_config[target].get("type") == "zigbee"
    zc = svc.zigbee_client
    before = zc.get_state_time(target) if zigbee else None
    sent = svc.devices.dispatch([spec], source="actuators tab")
    if not sent:
        return fail("the device did not accept the command", 502, sent=0)

    if zigbee:
        deadline = time.time() + ACK_WAIT_SECONDS
        while time.time() < deadline and zc.get_state_time(target) == before:
            time.sleep(0.05)
    return ok(sent=sent,
              actuator=actuator_entry(svc.devices, target, svc.actuator_config[target]))


@bp.route("/actuators/firmware", methods=["POST"])
def actuators_firmware():
    """Check for, or install, a bulb's firmware (Tapo: through TP-Link's cloud)."""
    svc = services()
    body = body_json()
    target, error = _target(svc, body)
    if error:
        return error
    device = svc.devices.get(target)
    if not hasattr(device, "firmware"):
        return fail(f"{target!r} has no firmware update", 400)
    done, message = device.firmware(str(body.get("action", "check")))
    if not done:
        return fail(message, 409,
                    actuator=actuator_entry(svc.devices, target, svc.actuator_config[target]))
    return ok(message=message,
              actuator=actuator_entry(svc.devices, target, svc.actuator_config[target]))
