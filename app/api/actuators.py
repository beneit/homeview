"""
Actuator routes: what the plugs and remotes are doing, and switching a plug.

    GET  api/actuators       plugs and remotes, from the Zigbee client's cache
    POST api/actuators/set   {"target": "plug_1", "command": "toggle"}
                             or a generic command:
                             {"target": "plug_1", "set": {"state_on": 1}}

State comes from the shared :class:`~app.devices.zigbee.client.ZigbeeClient`
cache, which Zigbee2MQTT refreshes on every change, whoever caused it -- this
page, the remote, or the button on the plug. Polling it costs no database
query. The cache holds native payloads; they are read through the device's
interface (``svc.devices``), so this module sees ``state_on``, never "ON".
Commands go through the interface as well.
"""

import logging
import time

from flask import Blueprint

from app.api.common import body_json, fail, ok, requires, services
# The Zigbee helpers (and with them paho-mqtt) are imported where they are
# used, not here, so that the demo export (app/demo/export.py) can import
# this module's pure functions on a machine without paho-mqtt.

logger = logging.getLogger(__name__)

bp = Blueprint("actuators", __name__)

# If Zigbee2MQTT's availability feature is off, treat silence this long as offline.
STALE_AFTER_SECONDS = 15 * 60
# How long POST set waits for Zigbee2MQTT to echo the new state, so the answer
# can carry the real state instead of a guess.
ACK_WAIT_SECONDS = 1.0
COMMANDS = ("on", "off", "toggle")

SWITCH_ON, SWITCH_OFF = "on", "off"
SWITCH_OFFLINE, SWITCH_UNKNOWN = "offline", "unknown"


def live_record(devices, node):
    """The device's last payload, as its interface records it."""
    return devices.translate(node, devices.zigbee_client.get_state(node))


def switch_state(devices, node):
    """``on`` / ``off`` / ``offline`` / ``unknown``: what the pill shows."""
    online = devices.zigbee_client.is_online(node, stale_after=STALE_AFTER_SECONDS)
    if online is False:
        return SWITCH_OFFLINE
    value = live_record(devices, node).get("state_on")
    if value == 1:
        return SWITCH_ON
    if value == 0:
        return SWITCH_OFF
    return SWITCH_UNKNOWN


def telemetry(state):
    """The short readings under a plug's name: power, voltage, energy, link."""
    bits = []
    for key, fmt in (("power", "{:.1f} W"), ("voltage", "{:.0f} V"),
                     ("energy", "{:.2f} kWh"), ("linkquality", "lqi {:.0f}")):
        value = state.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            bits.append(fmt.format(value))
    return bits


def actuator_entry(devices, node, cfg):
    snap = devices.zigbee_client.snapshot(node)
    device = devices.get(node)
    return {
        "node": node,
        "name": cfg.get("name", node),
        "switch": switch_state(devices, node),
        "telemetry": telemetry(devices.translate(node, snap["state"])),
        "last_seen": snap["last_seen"],
        "reachable": snap["online"] is not False,
        "capabilities": device.capabilities() if device is not None else {},
    }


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
    }


@bp.route("/actuators")
def actuators():
    """
    Plugs and remotes.

    ``devices`` is the original raw form (kept for scripts); ``actuators``
    and ``remotes`` are what the Actuators tab draws.
    """
    svc = services()
    zc = svc.zigbee_client
    if zc is None:
        return ok(connected=False, devices=[], actuators=[], remotes=[])

    devices = []
    for node, cfg in {**svc.actuator_config, **svc.remote_config}.items():
        snap = zc.snapshot(node)
        devices.append({
            "node": node,
            "name": cfg.get("name", node),
            "role": cfg.get("role"),
            "online": snap["online"],
            "last_seen": snap["last_seen"],
            "state": svc.devices.translate(node, snap["state"]),
        })
    return ok(
        connected=bool(zc.connected),
        devices=devices,
        actuators=[actuator_entry(svc.devices, n, c) for n, c in svc.actuator_config.items()],
        remotes=[remote_entry(svc.devices, n, c) for n, c in svc.remote_config.items()],
    )


@bp.route("/actuators/set", methods=["POST"])
@requires("zigbee")
def actuators_set():
    """
    Switch a plug.

    Only ``role: actuator`` devices, through the same dispatcher the remote's
    buttons and the automations use -- one path from an intention to an MQTT
    publish. The answer waits briefly for the plug's echo and carries the
    resulting state.
    """
    from app.devices import CommandError

    svc = services()
    body = body_json()
    target = body.get("target")

    if target not in svc.actuator_config:
        return fail(f"{target!r} is not an actuator", 403)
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

    zc = svc.zigbee_client
    before = zc.get_state_time(target)
    sent = svc.devices.dispatch([spec], source="actuators tab")
    if not sent:
        return fail("command was not accepted by the broker", 502, sent=0)

    deadline = time.time() + ACK_WAIT_SECONDS
    while time.time() < deadline and zc.get_state_time(target) == before:
        time.sleep(0.05)
    return ok(sent=sent,
              actuator=actuator_entry(svc.devices, target, svc.actuator_config[target]))
