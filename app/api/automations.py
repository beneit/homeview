"""
Automation routes: the list, its buttons, and the editor's backend.

    GET    api/automations                 list, engine status, problems
    POST   api/automations/<id>/toggle     arm / disarm
    POST   api/automations/<id>/run        run the actions now
    POST   api/automations/<id>/move       {"offset": -1 | 1}
    GET    api/automations/catalog         what the editor can offer
    POST   api/automations/preview         live readout for the editor
    POST   api/automations                 create
    PUT    api/automations/<id>            replace
    DELETE api/automations/<id>            delete

Two sources, kept apart as before:

    config/automations.json       what the automations *are*, through the
                                  AutomationStore. Every write validates with
                                  the same rules the engine applies, so a save
                                  the engine would reject never happens.

    logs/automations_status.json  what the engine has *done*: last fired,
                                  skip reasons, heartbeat. Read only.

Saving is deploying: the engine in recorder.py reloads the file within one of
its ticks.

Everything that *decides* something -- which of "last fired" and "skipped" is
the news, whether the engine is alive, whether a condition holds right now --
is decided here. The browser gets the decision and phrases it.
"""

import json
import logging
import re

from flask import Blueprint

from app.api.common import body_json, fail, ok, requires, services
from app.automation import schema, status as status_file
from app.automation.engine import evaluate_condition
from app.automation.state import (
    KIND_BOOL, KIND_NUMBER, KIND_ONOFF, OK, bool_labels, display_unit,
    field_unit, selectable_fields,
)
# The Zigbee helpers (and with them paho-mqtt) are imported where they are
# used, not here, so that the demo export (app/demo/export.py) can import
# this module's pure functions on a machine without paho-mqtt.

logger = logging.getLogger(__name__)

bp = Blueprint("automations", __name__)

# The editor offers only fields it has a value widget for. Event fields (a
# remote's "action") are momentary and never a state worth testing.
EDITABLE_KINDS = (KIND_NUMBER, KIND_BOOL, KIND_ONOFF)

# Tones for a readout line; the browser maps them to colours.
TONE_MUTED, TONE_OK, TONE_WARN = "muted", "ok", "warn"


# ---------------------------------------------------------------------- #
#  The list                                                              #
# ---------------------------------------------------------------------- #
def config_version(automations):
    """
    A cheap string that changes when the *structure* of the list does.

    The list is rebuilt only when this changes; the live "last fired" lines
    are updated in place, so a rebuild never lands between a click and its
    handler.
    """
    return json.dumps([
        [a.get("id"), a.get("name"), a.get("enabled"),
         a.get("trigger"), a.get("conditions"), a.get("actions")]
        for a in automations
    ], sort_keys=True)


def meta_state(automation, entry):
    """
    What the line under an automation should be about.

    A skip more recent than the last fire wins, because it is what the user
    needs to know: the automation tried to run and something stopped it.

    Returns:
        dict: ``{"kind": "skipped"|"fired"|"off"|"never", ...}`` with ``at``,
        ``reason``, ``count`` and ``detail`` where they apply.
    """
    last_fired = entry.get("last_fired")
    skipped = entry.get("last_skipped") or {}
    skipped_at = skipped.get("at")

    if skipped_at and (not last_fired or skipped_at >= last_fired):
        return {"kind": "skipped", "at": skipped_at,
                "reason": skipped.get("reason", "")}
    if last_fired:
        return {"kind": "fired", "at": last_fired,
                "count": entry.get("fire_count") or 0,
                "detail": entry.get("last_detail") or ""}
    if not automation.get("enabled"):
        return {"kind": "off"}
    return {"kind": "never"}


def engine_state(status):
    """
    ``ok``: running. ``never``: has not reported since the file exists (fresh
    install, or recorder.py not restarted). ``stopped``: reported, then went
    quiet -- recorder.py has probably died.
    """
    if status.get("engine_alive"):
        state = "ok"
    elif status.get("heartbeat") is None:
        state = "never"
    else:
        state = "stopped"
    return {"state": state, "heartbeat": status.get("heartbeat"),
            "heartbeat_age": status.get("heartbeat_age")}


def problems(status, store_errors=()):
    """Configuration problems, naming which process complained."""
    lines = []
    if status.get("config_error"):
        lines.append("The engine rejected part of config/automations.json: "
                     f"{status['config_error']}")
    for message in store_errors or ():
        lines.append(f"This page could not load an automation: {message}")
    return lines


def mode_names_for(mode_store):
    """``(group, mode) -> (group name, mode name)`` for the summaries."""
    if mode_store is None:
        return None
    groups = {g["id"]: g for g in mode_store.snapshot()}

    def names(group_id, mode_id):
        group = groups.get(group_id)
        if group is None:
            return None
        mode = next((m for m in group["modes"] if m["id"] == mode_id), None)
        return group["name"], (mode["name"] if mode else mode_id)
    return names


def mode_problems(automation, mode_store):
    """Group actions naming a group or mode that does not exist."""
    problems = []
    groups = {g["id"]: g for g in (mode_store.snapshot() if mode_store else [])}
    for i, action in enumerate(automation.get("actions") or []):
        if not isinstance(action, dict) or "group" not in action:
            continue
        group = groups.get(action.get("group"))
        if group is None:
            problems.append(f"action {i + 1}: there is no group {action.get('group')!r}")
        elif action.get("mode") is not None and \
                action["mode"] not in {m["id"] for m in group["modes"]}:
            problems.append(f"action {i + 1}: group {group['name']!r} has no mode "
                            f"{action['mode']!r}")
    return problems


def run_now(automation, devices):
    """
    Fire an automation's actions, ignoring its trigger and condition.

    The point is to check that the actions do what you meant while setting
    them up. The engine is not involved -- an action is a devices.json command
    spec and the webservice has its own Zigbee client -- and its schedule is
    unaffected.

    Returns:
        tuple: ``(ran, message)``.
    """
    zigbee_client = devices.zigbee_client
    if zigbee_client is None:
        return False, "No Zigbee connection is configured."
    if not zigbee_client.connected:
        return False, "Not connected to Zigbee2MQTT — cannot send commands."
    actions = automation.get("actions") or []
    described = schema.describe_actions(actions, devices.config,
                                        mode_names_for(getattr(devices, "modes", None)))
    try:
        sent = devices.dispatch(actions, source=f"Run now: automation "
                                                f"{automation.get('name')!r}")
    except Exception as e:
        logger.error(f"Run now failed for {automation.get('id')}: {e}",
                     exc_info=True)
        return False, f"Failed: {e}"
    if not sent:
        return False, f"Nothing was sent — check the targets of {described}."
    return True, (f"Ran {automation.get('name')!r}: {described} "
                  f"({sent} command(s)).")


def _read(svc):
    store = svc.automation_store
    if store is None:
        return [], ["no automation store is configured"], status_file.read_status(
            svc.status_path or status_file.DEFAULT_PATH)
    store.reload_if_changed()
    return (store.snapshot(), store.errors,
            status_file.read_status(svc.status_path or status_file.DEFAULT_PATH))


@bp.route("/automations", methods=["GET"])
def list_automations():
    svc = services()
    automations, errors, status = _read(svc)
    items = []
    for item in automations:
        entry = status_file.automation_status(status, item["id"])
        items.append({
            **item,
            "summary": schema.summary(item, svc.device_config,
                                      mode_names_for(svc.mode_store)),
            "status": entry,
            "meta": meta_state(item, entry),
        })
    return ok(
        config_version=config_version(automations),
        engine=engine_state(status),
        problems=problems(status, errors),
        # The original fields, kept for scripts.
        engine_alive=status.get("engine_alive"),
        heartbeat_age=status.get("heartbeat_age"),
        config_error=status.get("config_error"),
        load_errors=errors,
        automations=items,
    )


def _existing(svc, auto_id):
    store = svc.automation_store
    if store is None:
        return None, fail("no automation store is configured", 503,
                          feature="write_config")
    store.reload_if_changed()
    automation = store.get(auto_id)
    if automation is None:
        return None, fail(f"automation {auto_id} no longer exists", 404)
    return automation, None


@bp.route("/automations/<auto_id>/toggle", methods=["POST"])
@requires("write_config")
def toggle(auto_id):
    svc = services()
    _automation, error = _existing(svc, auto_id)
    if error:
        return error
    saved, errors = svc.automation_store.toggle_enabled(auto_id)
    if errors:
        return fail(f"Could not change it: {'; '.join(errors)}", 400, errors=errors)
    state = "armed" if saved.get("enabled") else "disarmed"
    logger.info(f"Automation {saved['name']!r} {state} from the webservice")
    return ok(message=f"{saved['name']!r} {state}.", automation=saved)


@bp.route("/automations/<auto_id>/run", methods=["POST"])
@requires("zigbee")
def run(auto_id):
    svc = services()
    automation, error = _existing(svc, auto_id)
    if error:
        return error
    ran, message = run_now(automation, svc.devices)
    if not ran:
        return fail(message, 502)
    return ok(message=message)


@bp.route("/automations/<auto_id>/move", methods=["POST"])
@requires("write_config")
def move(auto_id):
    svc = services()
    _automation, error = _existing(svc, auto_id)
    if error:
        return error
    offset = body_json().get("offset")
    if offset not in (-1, 1):
        return fail("offset must be -1 (up) or 1 (down)")
    moved, errors = svc.automation_store.move(auto_id, offset)
    if errors:
        return fail(f"Could not move it: {'; '.join(errors)}", 400, errors=errors)
    if moved is None:
        return ok(message=None)            # already at the end of the list
    where = "up" if offset < 0 else "down"
    return ok(message=f"{moved['name']!r} moved {where}.")


# ---------------------------------------------------------------------- #
#  The editor: what it can offer                                         #
# ---------------------------------------------------------------------- #
def value_options(device_config, device, field, kind):
    """
    The values a discrete field can take, as ``{label, value}`` with the
    value as it is stored in the file (a real boolean, or 1/0 for on/off).
    """
    if kind == KIND_ONOFF:
        return [{"label": "ON", "value": 1}, {"label": "OFF", "value": 0}]
    if kind == KIND_BOOL:
        labels = bool_labels((device_config or {}).get(device) or {}, field)
        return [{"label": labels[True], "value": True},
                {"label": labels[False], "value": False}]
    return []


def unit_label(device_config, device, field):
    return display_unit(field_unit((device_config or {}).get(device) or {}, field))


def editable_fields(device_config, catalog=None):
    """Every (device, field) the editor can offer, with what it needs to know."""
    out = []
    for item in selectable_fields(device_config, catalog):
        if item["kind"] not in EDITABLE_KINDS:
            continue
        device, field, kind = item["device"], item["field"], item["kind"]
        out.append({
            "device": device,
            "field": field,
            "kind": kind,
            "label": item["label"],
            "unit": unit_label(device_config, device, field),
            "options": value_options(device_config, device, field, kind),
        })
    return out


def actuator_targets(device_config):
    """Devices an action can address: enabled actuators, by name."""
    return [
        {"label": cfg.get("name", key), "value": key}
        for key, cfg in sorted((device_config or {}).items(),
                               key=lambda kv: kv[1].get("name", kv[0]).lower())
        if cfg.get("role") == "actuator" and cfg.get("type") in ("zigbee", "tapo")
        and cfg.get("enabled", True)
    ]


# Words for the file's vocabulary. Here rather than in the browser so the
# sentence the editor builds and the summary the list shows use one wording.
VOCABULARY = {
    "trigger_fixed": [
        {"label": "At a time of day", "value": "time_of_day"},
        {"label": "Every so often", "value": "interval"},
    ],
    "condition_fixed": [
        {"label": "— no condition, always run —", "value": "none"},
    ],
    "condition_time": [
        {"label": "Time of day is in a range", "value": "time_range"},
        {"label": "Day of the week is", "value": "weekday"},
    ],
    "directions": [
        {"label": "rises above", "value": "above"},
        {"label": "falls below", "value": "below"},
    ],
    "ops_number": [
        {"label": "is above", "value": ">"},
        {"label": "is below", "value": "<"},
        {"label": "is at least", "value": ">="},
        {"label": "is at most", "value": "<="},
        {"label": "is exactly", "value": "=="},
        {"label": "is not", "value": "!="},
    ],
    "ops_discrete": [
        {"label": "is", "value": "=="},
        {"label": "is not", "value": "!="},
    ],
    "commands": [
        {"label": "turn ON", "value": "on"},
        {"label": "turn OFF", "value": "off"},
        {"label": "TOGGLE", "value": "toggle"},
    ],
    # What a "mode" action does with its group (besides "switch to <mode>").
    "group_commands": [
        {"label": "next mode", "value": "next"},
        {"label": "previous mode", "value": "previous"},
        {"label": "all OFF", "value": "off"},
    ],
    "interval_units": [
        {"label": "seconds", "value": 1},
        {"label": "minutes", "value": 60},
        {"label": "hours", "value": 3600},
    ],
    "days": [{"label": d.capitalize(), "value": d} for d in schema.DAYS],
}


def mode_groups(mode_store):
    """Groups an action can switch, with their modes, for the editor."""
    if mode_store is None:
        return []
    mode_store.reload_if_changed()
    return [{"label": g["name"], "value": g["id"],
             "modes": [{"label": m["name"], "value": m["id"]} for m in g["modes"]]}
            for g in mode_store.snapshot()]


@bp.route("/automations/catalog")
def catalog():
    svc = services()
    return ok(
        fields=editable_fields(svc.device_config, svc.catalog),
        targets=actuator_targets(svc.device_config),
        groups=mode_groups(svc.mode_store),
        new=schema.new_automation(),
        limits={"min_interval_sec": schema.MIN_INTERVAL_SEC,
                "max_interval_sec": schema.MAX_INTERVAL_SEC},
        **VOCABULARY,
    )


# ---------------------------------------------------------------------- #
#  The editor: live readouts                                             #
# ---------------------------------------------------------------------- #
def describe_reading(world, device, field):
    """'21.4 °C (3s ago)' for the row being edited."""
    if world is None or not device:
        return ""
    return world.describe(device, field)


def preview_condition(world, condition, device_config=None):
    """
    The line under a device condition: the live value and -- with the
    engine's own evaluator -- whether the condition holds right now.

    Returns:
        tuple: ``(text, tone, holds)``; ``holds`` is None when it cannot be
        decided (no value, stale value).
    """
    if world is None or not condition:
        return "", TONE_MUTED, None
    device, field = condition.get("device"), condition.get("field")
    reading = world.read(device, field) if device else None
    shown = world.describe(device, field, reading) if device else ""

    result, _explanation = evaluate_condition(world, condition,
                                              device_config=device_config)
    if result is None:
        return (f"currently {shown} — cannot be used until the value is "
                f"available"), TONE_WARN, None
    verdict = ("condition holds right now" if result
               else "condition does not hold right now")
    tone = TONE_OK if result else TONE_MUTED
    if reading is not None and reading.status != OK:
        tone = TONE_WARN
    return f"currently {shown} — {verdict}", tone, bool(result)


def preview_threshold(world, device, field, direction, threshold):
    """The line under a threshold trigger. Returns ``(text, tone)``."""
    if world is None or not device:
        return "", TONE_MUTED
    reading = world.read(device, field)
    shown = world.describe(device, field, reading)
    if threshold is None or not schema.is_number(reading.value):
        return f"currently {shown}", TONE_MUTED
    above = float(reading.value) >= float(threshold)
    if direction == "above":
        note = ("already above the threshold — it will fire on the next "
                "crossing from below" if above else "below the threshold")
    else:
        note = ("above the threshold" if above else
                "already below the threshold — it will fire on the next "
                "crossing from above")
    return f"currently {shown} — {note}", TONE_MUTED


def preview_trigger(world, trigger):
    """``{text, tone}`` for whatever trigger the editor currently holds."""
    trigger = trigger if isinstance(trigger, dict) else {}
    kind = trigger.get("kind")
    device, field = trigger.get("device"), trigger.get("field")
    if kind == "threshold" and device and field:
        value = trigger.get("value")
        text, tone = preview_threshold(
            world, device, field, trigger.get("direction", "above"),
            value if schema.is_number(value) else None)
        return {"text": text, "tone": tone}
    if kind == "state_change" and device and field and world is not None:
        return {"text": f"currently {describe_reading(world, device, field)}",
                "tone": TONE_MUTED}
    return {"text": "", "tone": TONE_MUTED}


def preview_condition_block(world, condition, catalog, device_config):
    """``{text, tone, holds}`` for whatever condition the editor holds."""
    condition = condition if isinstance(condition, dict) else {}
    device, field = condition.get("device"), condition.get("field")
    if condition.get("kind") != "device" or not device or not field or world is None:
        return {"text": "", "tone": TONE_MUTED, "holds": None}
    errs = schema._Errors("preview")
    normalised = schema.validate_condition(condition, catalog, errs)
    if errs.ok and normalised and "value" in normalised:
        text, tone, holds = preview_condition(world, normalised, device_config)
        return {"text": text, "tone": tone, "holds": holds}
    # Not complete yet (no value chosen): show the reading on its own.
    return {"text": f"currently {describe_reading(world, device, field)}",
            "tone": TONE_MUTED, "holds": None}


@bp.route("/automations/preview", methods=["POST"])
def preview():
    """
    Body: ``{"trigger": {...}, "condition": {...}}``, either or both, as the
    editor currently has them (complete or not).
    """
    svc = services()
    body = body_json()
    return ok(
        trigger=preview_trigger(svc.world, body.get("trigger")),
        condition=preview_condition_block(svc.world, body.get("condition"),
                                          svc.catalog, svc.device_config),
    )


# ---------------------------------------------------------------------- #
#  The editor: save and delete                                           #
# ---------------------------------------------------------------------- #
_LABEL_PREFIX = re.compile(r"^automation(?: '[^']*'| \"[^\"]*\"| #\d+)?:\s*")
_INDEXED = re.compile(r"^(condition|action) (\d+)\b")


def strip_label(message):
    """'automation 'Lamp': trigger ...' -> 'trigger ...'."""
    return _LABEL_PREFIX.sub("", message, count=1)


def error_field(message):
    """
    Which part of the form a validation message is about, or None.

    ``name``, ``trigger``, ``conditions.<i>``, ``actions.<i>``, ``actions``.
    The validator does not tag its messages, so this reads their wording; a
    message it cannot place is shown at the top of the form only.
    """
    text = strip_label(message)
    match = _INDEXED.match(text)
    if match:
        group = "conditions" if match.group(1) == "condition" else "actions"
        return f"{group}.{int(match.group(2)) - 1}"
    if text.startswith('"name"'):
        return "name"
    if text.startswith('"actions"'):
        return "actions"
    if text.startswith('"conditions"'):
        return "conditions"
    if ("trigger" in text.split(" needs ")[0] or text.startswith("trigger")
            or text.startswith('"trigger"') or text.startswith('"max_age_sec"')):
        return "trigger"
    return None


def validation_failure(errors):
    """The 400 a save answers when the store rejects the automation."""
    # "got None" is Python talking; the form sent an empty value.
    messages = [strip_label(m).replace("got None", "got nothing") for m in errors]
    by_field = {}
    for raw, message in zip(errors, messages):
        key = error_field(raw)
        if key:
            by_field.setdefault(key, []).append(message)
    return fail(messages[0] if messages else "invalid automation", 400,
                errors=messages, field_errors=by_field)


def _save(svc, draft, auto_id):
    draft = dict(draft)
    draft["id"] = auto_id
    missing = mode_problems(draft, svc.mode_store)
    if missing:
        return validation_failure(missing)
    saved, errors = svc.automation_store.upsert(draft)
    if errors:
        return validation_failure(errors)
    logger.info(f"Automation {saved['name']!r} saved from the webservice "
                f"({'updated' if auto_id else 'new'})")
    return ok(automation=saved)


@bp.route("/automations", methods=["POST"])
@requires("write_config")
def create():
    svc = services()
    if svc.automation_store is None:
        return fail("no automation store is configured", 503, feature="write_config")
    body = body_json()
    if not body:
        return fail("send the automation as a JSON object")
    return _save(svc, body, None)


@bp.route("/automations/<auto_id>", methods=["PUT"])
@requires("write_config")
def replace(auto_id):
    svc = services()
    existing, error = _existing(svc, auto_id)
    if error:
        return error
    body = body_json()
    if not body:
        return fail("send the automation as a JSON object")
    # Keep what the form has no input for (min_interval_sec, anything a
    # future version adds) unless the body says otherwise.
    draft = {**existing, **body}
    return _save(svc, draft, auto_id)


@bp.route("/automations/<auto_id>", methods=["DELETE"])
@requires("write_config")
def delete(auto_id):
    svc = services()
    _existing_automation, error = _existing(svc, auto_id)
    if error:
        return error
    _result, errors = svc.automation_store.delete(auto_id)
    if errors:
        return fail("; ".join(errors), 400, errors=errors)
    logger.info(f"Automation {auto_id} deleted from the webservice")
    return ok()
