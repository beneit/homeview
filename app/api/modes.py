"""
Groups and their modes (config/modes.json, designs/modes-design.md).

    GET    api/modes                               groups, their modes, the mode each is in
    POST   api/modes/<group>/set                   {"mode": "evening"} or {"command": "next"}
    POST   api/modes                               new group {name, devices}
    PUT    api/modes/<group>                       {name?, devices?}
    DELETE api/modes/<group>
    POST   api/modes/<group>/modes                 save the current state as a new mode {name}
    PUT    api/modes/<group>/modes/<mode>          {name?} and/or {"refresh": true}
    DELETE api/modes/<group>/modes/<mode>
    POST   api/modes/<group>/modes/<mode>/move     {offset: -1 | 1}

The mode a group is in is derived from the devices' live state on every GET
(app/modes/core.py), so the answer is right whoever switched the lamps.
"""

import logging

from flask import Blueprint

from app.api.common import body_json, fail, ok, requires, services
from app.modes import core
from app.modes.store import StoreError

logger = logging.getLogger(__name__)

bp = Blueprint("modes", __name__)


def device_summary(record):
    """What a mode row shows of a device: on/off and, for a light, its colour."""
    if record is None:
        return {"known": False}
    out = {"known": True, "on": bool(record.get("state_on"))}
    for key in ("brightness", "color_mode", "color_temp", "hue", "saturation"):
        if record.get(key) is not None:
            out[key] = record[key]
    return out


def group_entry(group, state, device_config):
    """One group as the frontend sees it."""
    return {
        "id": group["id"],
        "name": group["name"],
        "devices": [{"node": node,
                     "name": (device_config.get(node) or {}).get("name", node),
                     "state": device_summary(state["records"].get(node))}
                    for node in group["devices"]],
        "modes": group["modes"],
        "status": state["status"],
        "mode": state["mode"],
    }


def payload(store, device_config):
    """The ``api/modes`` document (also what the demo export writes)."""
    store.reload_if_changed()
    groups = store.snapshot()
    return {
        "config_version": store.config_version(),
        "errors": store.errors,
        "groups": [group_entry(g, core.group_state(g, store.live_of), device_config)
                   for g in groups],
    }


def _store():
    svc = services()
    store = svc.mode_store
    if store is None:
        return None, fail("modes are not configured", 503, feature="modes")
    store.reload_if_changed()
    return store, None


def _entry(store, group_id):
    group = store.group(group_id)
    return group_entry(group, core.group_state(group, store.live_of),
                       services().device_config) if group else None


@bp.route("/modes")
def modes():
    store, error = _store()
    if error:
        return error
    return ok(**payload(store, services().device_config))


@bp.route("/modes/<group_id>/set", methods=["POST"])
def modes_set(group_id):
    """Switch a group to a mode (``mode``) or ``next`` / ``previous`` / ``off``."""
    store, error = _store()
    if error:
        return error
    group = store.group(group_id)
    if group is None:
        return fail(f"no group {group_id!r}", 404)
    body = body_json()
    spec = {"group": group_id}
    if body.get("mode") is not None:
        spec["mode"] = body["mode"]
        if core.find_mode(group, body["mode"]) is None:
            return fail(f"{group['name']!r} has no mode {body['mode']!r}", 404)
    else:
        spec["command"] = body.get("command", "next")
    sent = services().devices.dispatch([spec], source="app")
    if not sent:
        return fail("no device of the group accepted the command "
                    "(all unreachable?)", 502, sent=0)
    return ok(sent=sent, group=_entry(store, group_id))


def _change(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs), None
    except StoreError as e:
        return None, fail(str(e), 400)


@bp.route("/modes", methods=["POST"])
@requires("write_config")
def create_group():
    store, error = _store()
    if error:
        return error
    body = body_json()
    group_id, error = _change(store.create_group, body.get("name") or "Group",
                              body.get("devices") or [])
    if error:
        return error
    logger.info(f"modes: group {group_id!r} created from the app")
    return ok(group=_entry(store, group_id))


@bp.route("/modes/<group_id>", methods=["PUT"])
@requires("write_config")
def update_group(group_id):
    store, error = _store()
    if error:
        return error
    body = body_json()
    _, error = _change(store.update_group, group_id, name=body.get("name"),
                       devices=body.get("devices"))
    if error:
        return error
    return ok(group=_entry(store, group_id))


@bp.route("/modes/<group_id>", methods=["DELETE"])
@requires("write_config")
def delete_group(group_id):
    store, error = _store()
    if error:
        return error
    _, error = _change(store.delete_group, group_id)
    return error or ok()


@bp.route("/modes/<group_id>/modes", methods=["POST"])
@requires("write_config")
def save_mode(group_id):
    store, error = _store()
    if error:
        return error
    mode_id, error = _change(store.save_mode, group_id, name=body_json().get("name"))
    if error:
        return error
    logger.info(f"modes: mode {group_id}/{mode_id} saved from the app")
    return ok(mode=mode_id, group=_entry(store, group_id))


@bp.route("/modes/<group_id>/modes/<mode_id>", methods=["PUT"])
@requires("write_config")
def update_mode(group_id, mode_id):
    store, error = _store()
    if error:
        return error
    body = body_json()
    if body.get("refresh"):
        _, error = _change(store.save_mode, group_id, name=body.get("name"), mode_id=mode_id)
    elif body.get("name") is not None:
        _, error = _change(store.rename_mode, group_id, mode_id, body["name"])
    else:
        return fail("nothing to change: give \"name\" or \"refresh\"")
    if error:
        return error
    return ok(group=_entry(store, group_id))


@bp.route("/modes/<group_id>/modes/<mode_id>", methods=["DELETE"])
@requires("write_config")
def delete_mode(group_id, mode_id):
    store, error = _store()
    if error:
        return error
    _, error = _change(store.delete_mode, group_id, mode_id)
    return error or ok(group=_entry(store, group_id))


@bp.route("/modes/<group_id>/modes/<mode_id>/move", methods=["POST"])
@requires("write_config")
def move_mode(group_id, mode_id):
    store, error = _store()
    if error:
        return error
    offset = body_json().get("offset")
    if offset not in (-1, 1):
        return fail("offset must be -1 (up) or 1 (down)")
    _, error = _change(store.move_mode, group_id, mode_id, offset)
    return error or ok(group=_entry(store, group_id))
