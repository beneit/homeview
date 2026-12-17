"""
The JSON API: every route the frontend (and the widgets) talk to.

Each module here is a Flask blueprint for one part of the app. They are
collected under one parent blueprint, which :func:`register` mounts at
``/api``: the frontend calls it as ``api/...`` (relative to /), the widgets
in ``static/widgets/`` as ``../api/...``, and scripts as ``/api/...``.

This module itself serves the two routes the frontend asks for first:
``capabilities`` (which features work right now) and ``config`` (the
presentation part of the configuration). Everything here answers JSON, errors
included.
"""

import logging

from flask import Blueprint, request
from werkzeug.exceptions import HTTPException

from app.api.common import (
    EXTENSION_KEY, FEATURE_REASONS, Services, fail, ok, services,
)
from app.automation.schema import display_unit, quantity_label
from app.automation.state import field_unit
from app.devices.derive import is_derived

logger = logging.getLogger(__name__)

__all__ = ["Services", "register", "create_blueprint"]

# Device keys the frontend may see. Everything else in a devices.json entry
# (Zigbee ids, MAC addresses, action mappings) stays on the server.
_DEVICE_PUBLIC_KEYS = ("name", "role", "type", "device_class",
                       "read_interval_sec")


def create_blueprint():
    """The parent blueprint, with every API module nested in it."""
    # Imported here rather than at the top so that the submodules can import
    # from app.api.common without a cycle through this package.
    from app.api import (actuators, automations, dashboard, floorplan, models,
                         modes, sensors, system, variables)

    api = Blueprint("api", __name__)
    api.add_url_rule("/capabilities", view_func=capabilities)
    api.add_url_rule("/config", view_func=config)
    for module in (dashboard, sensors, actuators, automations, floorplan,
                   modes, system, models, variables):
        api.register_blueprint(module.bp)

    @api.errorhandler(HTTPException)
    def _http_error(e):
        return fail(e.description or e.name, e.code or 500)

    @api.errorhandler(Exception)
    def _crash(e):
        logger.error(f"{request.method} {request.path} failed: {e}",
                     exc_info=True)
        return fail(f"internal error: {e}", 500)

    return api


def register(flask_app, svc, prefixes=("/api",)):
    """
    Attach the API to a Flask app.

    Args:
        flask_app: the Flask app (webservice.py's, or the demo export's).
        svc (Services): what the routes work with.
        prefixes: where to mount it, ``/api`` by default. The first mount
            keeps the blueprint's own name; later ones get a suffix, which
            Flask requires to tell them apart.
    """
    flask_app.extensions[EXTENSION_KEY] = svc
    api = create_blueprint()
    for index, prefix in enumerate(prefixes):
        name = "api" if index == 0 else f"api{index}"
        flask_app.register_blueprint(api, url_prefix=prefix, name=name)

    # An unknown URL under an API prefix never reaches a blueprint, so its 404
    # would be Flask's HTML page. Answer those in JSON too; anything else
    # (the static files) keeps its normal 404 page.
    @flask_app.errorhandler(404)
    def _not_found(e):
        if any(request.path.startswith(p + "/") for p in prefixes):
            return fail(f"no such API route: {request.path}", 404)
        return e


# ---------------------------------------------------------------------- #
#  Routes                                                                #
# ---------------------------------------------------------------------- #
def capabilities():
    """
    Which parts of the API work right now, and what to say when one does not.
    The demo has its own copy of this document.
    """
    return ok(mode="live", features=services().features(),
              reasons=FEATURE_REASONS)


def config():
    """
    The presentation part of the configuration.

    Never config/dashboard.json as it is: that file holds the InfluxDB token.
    Only the ``dashboard`` block, the timezone, and per device what the UI
    needs to label things -- names, roles and, per field, the unit as it
    should be shown and as written in devices.json, the quantity that unit
    measures, the kind of value (number, bool, onoff, ...), whether it is
    recorded on change only (drawn as steps), and for a field that only
    exists in one mode of the device, that mode.
    """
    svc = services()
    devices = {}
    for node, cfg in svc.device_config.items():
        interface = svc.devices.get(node)
        on_change = interface.on_change_fields() if interface is not None else set()
        fields = {}
        for field, kind in (svc.catalog.get(node) or {}).items():
            unit = field_unit(cfg, field)
            fields[field] = {
                "unit": display_unit(unit),
                # The unit as devices.json writes it ("C", "%RH"): what the
                # plots group by, since "%RH" and "%" both display as "%".
                "raw_unit": unit,
                "quantity": quantity_label(unit),
                "kind": kind,
                # Computed by the device's interface rather than reported.
                "derived": is_derived(field) or field == "power" and cfg.get("type") == "tapo",
                # Written only when it changes: a step function.
                "on_change": field in on_change,
            }
            mode = interface.mode_of(field) if interface is not None else None
            if mode:
                fields[field]["mode"] = mode
        entry = {key: cfg[key] for key in _DEVICE_PUBLIC_KEYS if key in cfg}
        entry["name"] = cfg.get("name", node)
        entry["fields"] = fields
        devices[node] = entry
    return ok(timezone=svc.timezone, dashboard=svc.dash_cfg, devices=devices)
