"""
Floorplan routes (moved from webservice.py, behaviour unchanged).

    GET  api/floorplan       geometry, bindings and the current value of each
    POST api/floorplan/set   {"target": "plug_1", "command": "toggle"}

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

from app.api.common import body_json, fail, ok, services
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
    ))


@bp.route("/floorplan/set", methods=["POST"])
def floorplan_set():
    """
    Switch something from the drawing.

    The spec format and the dispatcher are the ones the Zigbee remote's buttons
    and the automations engine already use, so there is exactly one code path
    from an intention to an MQTT publish.

    Only devices that appear as a ``switch`` element in the current config may
    be commanded. The endpoint is same-origin and unauthenticated like the rest
    of this service, and that restriction is what keeps a dashboard from
    doubling as a remote control for every Zigbee device in the house.
    """
    svc = services()
    store = svc.floorplan_store
    if store is None:
        return fail("floorplan not configured", 404)
    store.reload_if_changed()
    body = body_json()
    target = body.get("target")
    command = str(body.get("command", "toggle")).strip().lower()

    if target not in store.commandable():
        logger.warning(f"floorplan: refused command for {target!r}, "
                       f"which is not a switch on the floorplan")
        return fail(f"{target!r} is not a switch on the floorplan", 403)
    if command not in floorplan_schema.SWITCH_COMMANDS:
        return fail(f"unknown command {command!r}")
    if not svc.zigbee_ok():
        return fail("not connected to Zigbee2MQTT", 503, feature="zigbee")

    from app.util.zigbee import dispatch_specs
    sent = dispatch_specs(svc.zigbee_client, svc.device_config,
                          [{"target": target, "command": command}],
                          source="floorplan")
    if not sent:
        # The spec is valid, so this is the broker being unreachable rather
        # than a bad request. Saying so lets the renderer drop the pending ring
        # and show the failure instead of waiting for an echo that is not
        # coming.
        return fail("command was not accepted by the broker", 502, sent=0)
    return ok(sent=sent, connected=svc.zigbee_client.connected)
