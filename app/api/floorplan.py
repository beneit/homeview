"""
Floorplan routes (moved from webservice.py, behaviour unchanged).

    GET  api/floorplan       geometry, bindings and the current value of each
    POST api/floorplan/set   {"target": "plug_1", "command": "toggle"}
                             {"targets": ["bulb_1", "bulb_2"], "command": "toggle"}
                             {"targets": ["bulb_1"], "set": {"brightness": 40}}
                             {"group": "corner", "mode": "evening"}

Geometry and values travel together on every poll even though the geometry
rarely changes, because the alternative -- a separate endpoint for the config
-- would need the client to decide when to re-fetch it, which is the same
problem one level further away. ``config_version`` is what the renderer
actually watches: it rebuilds the overlay when that changes and otherwise
updates values in place, so a rebuild can never land between a click on a
switch and its handler.

The reload at the top of each route is what makes editing
config/floorplan.json take effect without restarting the service.
"""

import logging

from flask import Blueprint

from app.api.common import body_json, fail, ok, services, unavailable
from app.floorplan import live as floorplan_live, schema as floorplan_schema
# The Zigbee helpers (and with them paho-mqtt) are imported where they are
# used, not here, so that the demo export (app/demo/export.py) can import
# this module's pure functions on a machine without paho-mqtt.

logger = logging.getLogger(__name__)

bp = Blueprint("floorplan", __name__)


@bp.route("/floorplan")
def floorplan():
    svc = services()
    store = svc.floorplan_store
    if store is None:
        return fail("floorplan not configured", 404)
    store.reload_if_changed()
    return ok(**floorplan_live.payload(
        store.snapshot(),
        svc.world,
        svc.device_config,
        config_version=store.config_version(),
        load_errors=store.errors,
        assets_dir=svc.assets_dir,
        devices=svc.devices,
        mode_store=svc.mode_store,
    ))


@bp.route("/floorplan/set", methods=["POST"])
def floorplan_set():
    """
    Switch something from the drawing.

    The spec format and the dispatcher are the ones the Zigbee remote's buttons
    and the automations engine already use, so there is exactly one code path
    from an intention to an MQTT publish.

    Only what the current config shows may be commanded: the device of a
    ``switch``, the bulbs of a ``light``, the group of a ``modes`` element. The endpoint is same-origin and unauthenticated like the rest
    of this service, and that restriction is what keeps a dashboard from
    doubling as a remote control for every Zigbee device in the house.
    """
    svc = services()
    store = svc.floorplan_store
    if store is None:
        return fail("floorplan not configured", 404)
    store.reload_if_changed()
    body = body_json()
    if "group" in body:
        return _set_mode(svc, store, body)
    if "targets" in body or "set" in body:
        return _set_light(svc, store, body)
    target = body.get("target")
    command = str(body.get("command", "toggle")).strip().lower()

    if target not in store.commandable() | store.lights():
        logger.warning(f"floorplan: refused command for {target!r}, "
                       f"which is not a switch on the floorplan")
        return fail(f"{target!r} is not a switch on the floorplan", 403)
    if command not in floorplan_schema.SWITCH_COMMANDS:
        return fail(f"unknown command {command!r}")
    missing = svc.transport_ok(target)
    if missing:
        return unavailable(missing)

    sent = svc.devices.dispatch([{"target": target, "command": command}],
                                source="floorplan")
    if not sent:
        # The spec is valid, so this is the broker being unreachable rather
        # than a bad request. Saying so lets the renderer drop the pending ring
        # and show the failure instead of waiting for an echo that is not
        # coming.
        return fail("command was not accepted by the broker", 502, sent=0)
    zc = svc.zigbee_client
    return ok(sent=sent, connected=bool(zc is not None and zc.connected))


def _set_light(svc, store, body):
    """A ``light`` element: all its bulbs on/off/toggle, or the popup's ``set``."""
    from app.devices import CommandError

    targets = body.get("targets", [body.get("target")])
    if not isinstance(targets, list) or not targets:
        return fail("\"targets\" must be a non-empty list")
    lights = store.lights()
    for target in targets:
        if target not in lights:
            logger.warning(f"floorplan: refused command for {target!r}, "
                           f"which is not a light on the floorplan")
            return fail(f"{target!r} is not a light on the floorplan", 403)
        missing = svc.transport_ok(target)
        if missing:
            return unavailable(missing)
    if "set" in body:
        generic = body.get("set")
        for target in targets:
            try:
                svc.devices.get(target).check_command(generic)
            except CommandError as e:
                return fail(str(e))
        commands = [(t, dict(generic)) for t in targets]
    else:
        command = str(body.get("command", "toggle")).strip().lower()
        if command not in floorplan_schema.SWITCH_COMMANDS:
            return fail(f"unknown command {command!r}")
        if command == "toggle":
            # A lamp of several bulbs toggles as one: off if any is on.
            on = any(((svc.devices.live(t) or {}).get("record") or {}).get("state_on")
                     and (svc.devices.live(t) or {}).get("online") is not False
                     for t in targets)
            command = "off" if on else "on"
        commands = [(t, {"state_on": 1 if command == "on" else 0}) for t in targets]
    from app.modes.core import send
    sent = send(svc.devices, commands, source="floorplan")
    if not sent:
        return fail("no bulb accepted the command (unreachable?)", 502, sent=0)
    return ok(sent=sent)


def _set_mode(svc, store, body):
    """A ``modes`` element: switch its group to a mode."""
    group = body.get("group")
    if group not in store.mode_groups():
        logger.warning(f"floorplan: refused mode change for {group!r}, "
                       f"which has no buttons on the floorplan")
        return fail(f"{group!r} has no mode buttons on the floorplan", 403)
    modes = svc.mode_store
    if modes is None:
        return fail("modes are not configured", 503, feature="modes")
    spec = {"group": group}
    if body.get("mode") is not None:
        spec["mode"] = body["mode"]
    else:
        spec["command"] = body.get("command", "next")
    sent = svc.devices.dispatch([spec], source="floorplan")
    if not sent:
        return fail("no device of the group accepted the command "
                    "(all unreachable?)", 502, sent=0)
    return ok(sent=sent)
