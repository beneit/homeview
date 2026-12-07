"""
The automation document: validation, normalisation and human-readable summaries.

This module is pure -- no I/O, no clock, no devices. Everything it needs about
the installation is passed in as a *catalog* (see
:func:`app.automation.state.field_catalog`), which maps every device key to the
fields it reports and the kind of value each field carries. That keeps the
rules about what a valid automation *is* in one testable place, usable from the
recorder (which must reject a bad file without dying) and from the webservice
(which must explain to the user what is wrong before saving).

Document format (config/automations.json)::

    {
      "version": 1,
      "automations": [
        {
          "id": "auto_7fc3",
          "name": "Corner light when TV is on",
          "enabled": true,
          "trigger":    {"kind": "time_of_day", "at": "11:00", "days": [...]},
          "conditions": [{"kind": "device", "device": "plug_1",
                          "field": "state_on", "op": "==", "value": 1}],
          "actions":    [{"target": "plug_2", "command": "on"}],
          "min_interval_sec": 0,
          "notes": ""
        }
      ]
    }

Three shape decisions, each of which exists to avoid a future file migration:

``conditions`` is a list
    even though the UI currently offers zero or one. Adding AND/OR later is
    then a UI and evaluator change only, and old files stay valid.

``actions`` reuses the command-spec vocabulary of ``devices.json``
    the same ``{"target": ..., "command": ...}`` /
    ``{"targets": [...], "payload": {...}}`` forms that remote buttons use, so
    :mod:`app.devices.commands` does the work and there is only one such
    format in the project.

``min_interval_sec`` is accepted but not yet enforced in the UI
    it is the hook for a per-automation cooldown. Validated now so that turning
    it on later needs no file changes.

Runtime state (when an automation last fired, why it was skipped) is *not* in
this document. It lives in the status file, so the recorder never has to write
to a file the user edits, and the config stays diffable.
"""

import re

# Field value kinds. They decide which operators and which editor widget apply.
# Defined with the devices (app/devices/fields.py), which produce the values.
from app.devices.fields import (  # noqa: E402
    KIND_BOOL, KIND_CATEGORY, KIND_EVENT, KIND_NUMBER, KIND_ONOFF, KIND_STRING,
)

DISCRETE_KINDS = (KIND_BOOL, KIND_ONOFF, KIND_STRING, KIND_CATEGORY, KIND_EVENT)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ALL_DAYS = list(DAYS)
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]

TRIGGER_KINDS = ("time_of_day", "interval", "state_change", "threshold")
CONDITION_KINDS = ("device", "time_range", "weekday")

OPS = ("==", "!=", ">", "<", ">=", "<=")
EQUALITY_OPS = ("==", "!=")

DOCUMENT_VERSION = 1

# Units as devices.json spells them -> how to show them. Anything absent is
# shown verbatim; the empty string means "a bare number reads better".
UNIT_DISPLAY = {
    "C": "\u00b0C",
    "%RH": "%",
    "g/m3": "g/m\u00b3",
    "bool": "", "onoff": "", "event": "", "string": "", "text": "", "category": "",
    "deg": "°",
    "count": "", "lqi": "", "12BitADC": "", "0/1": "",
}

# The quantity a devices.json unit measures, for the plots that group fields
# by unit. The unit string is the grouping key, so it has to say what is
# measured, not just how: relative humidity is "%RH" because a plain "%" is
# also what a Zigbee battery reports, and the two must not share a panel.
# "V" and "mV" both read "Voltage" but stay separate groups. A unit missing
# here is shown as itself.
UNIT_QUANTITIES = {
    "C": "Temperature",
    "%RH": "Relative humidity",
    "g/m3": "Absolute humidity",
    "%": "Percent",
    "12BitADC": "Raw ADC",
    "V": "Voltage",
    "mV": "Voltage",
    "A": "Current",
    "mA": "Current",
    "W": "Power",
    "kWh": "Energy",
    "Wh": "Energy",
    "hPa": "Pressure",
    "ppm": "Concentration",
    "lx": "Illuminance",
    "lqi": "Link quality",
    "count": "Count",
    "0/1": "On/off",
    "onoff": "On/off",
    "K": "Colour temperature",
    "deg": "Hue",
}

# device_class -> default labels for a boolean field. "false" on its own is
# actively misleading for a window sensor, so it is worth naming the states --
# but the default is only a convention. Zigbee2MQTT reports contact: true when
# the magnet is near, which is *usually* a shut window; whether that is true of
# a particular sensor depends on where the magnet was mounted. A device whose
# polarity is the other way round overrides this in devices.json::
#
#     "value_labels": {"contact": {"true": "open", "false": "closed"}}
#
# which fixes the labels everywhere at once: the editor's dropdown, the
# summaries, and the engine's log lines.
BOOL_LABELS = {
    "contact": {True: "closed", False: "open"},
}
DEFAULT_BOOL_LABELS = {True: "true", False: "false"}

# An interval trigger faster than the engine tick would just fire every tick,
# and one slower than a day should be a time_of_day trigger instead.
MIN_INTERVAL_SEC = 10
MAX_INTERVAL_SEC = 24 * 3600

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class ValidationError(Exception):
    """Raised by :func:`require_valid`; carries the full list of problems."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


# ---------------------------------------------------------------------- #
#  Small helpers                                                         #
# ---------------------------------------------------------------------- #
def parse_hhmm(text):
    """'07:30' -> 450 (minutes since local midnight). None if unparseable."""
    if not isinstance(text, str):
        return None
    m = _TIME_RE.match(text.strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def format_hhmm(minutes):
    """450 -> '07:30'."""
    minutes = int(minutes) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def normalise_days(value):
    """
    Accept a list of day names in any case and any order.

    Returns a list in Mon..Sun order, or None if the value is not a usable list
    of day names. An empty list is rejected by the validators: an automation
    that can never run is a mistake, not a configuration.
    """
    if value is None:
        return list(ALL_DAYS)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return None
    out = set()
    for item in value:
        if not isinstance(item, str):
            return None
        day = item.strip().lower()[:3]
        if day not in DAYS:
            return None
        out.add(day)
    return [d for d in DAYS if d in out]


def is_number(value):
    """True for real numbers. Booleans are excluded -- bool is a subclass of int."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def coerce_onoff(value):
    """
    Normalise anything switch-like to 1 / 0 (how an on/off field is stored,
    e.g. ``state_on``), else None. Accepts booleans, 0/1 and "ON"/"OFF".
    """
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, str):
        text = value.strip().upper()
        if text in ("ON", "OFF"):
            return 1 if text == "ON" else 0
        return None
    if is_number(value) and value in (0, 1):
        return int(value)
    return None


def coerce_bool(value):
    """
    Normalise anything boolean-like to a real bool, else None.

    Deliberately does *not* accept "open"/"closed". Which boolean a contact
    sensor reports for an open window depends on the device and on how its
    magnet is mounted, so treating those words as aliases for true/false would
    bake a guess about the hardware into the parser. The words belong in
    ``value_labels`` (see :func:`app.automation.state.bool_labels`), which is
    per device and can be corrected without touching code.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "1"):
            return True
        if text in ("false", "no", "0"):
            return False
    return None


def values_equal(a, b):
    """
    Compare two device values tolerantly.

    Zigbee2MQTT, the BLE decoder and the JSON file do not always agree on
    representation -- ``"ON"`` vs ``"on"``, ``True`` vs ``"true"``, ``1`` vs
    ``1.0``. A condition should not silently fail over that.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        ba, bb = coerce_bool(a), coerce_bool(b)
        if ba is not None and bb is not None:
            return ba == bb
    if is_number(a) and is_number(b):
        return float(a) == float(b)
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().upper() == b.strip().upper()
    return a == b


# ---------------------------------------------------------------------- #
#  Catalog lookup                                                        #
# ---------------------------------------------------------------------- #
def _lookup_field(catalog, device, field):
    """
    Resolve (device, field) against the catalog, tolerating field-name case.

    BLE sensors report 'Temperature', Zigbee reports 'battery'. Rather than
    force the user (or the UI) to remember which, resolve case-insensitively
    and return the canonical spelling.

    Returns:
        tuple: (canonical_field, kind) or (None, None) if unknown.
    """
    fields = catalog.get(device)
    if not fields:
        return None, None
    if field in fields:
        return field, fields[field]
    lowered = {f.lower(): f for f in fields}
    canonical = lowered.get(str(field).lower())
    if canonical is None:
        return None, None
    return canonical, fields[canonical]


# ---------------------------------------------------------------------- #
#  Validation                                                            #
# ---------------------------------------------------------------------- #
class _Errors:
    """Collects messages prefixed with where in the document they occurred."""

    def __init__(self, label):
        self.label = label
        self.messages = []

    def add(self, message):
        self.messages.append(f"{self.label}: {message}")

    @property
    def ok(self):
        return not self.messages


def _validate_device_field(errs, spec, catalog, what, numeric_only=False,
                           discrete_only=False):
    """Shared checks for every trigger/condition that names a device field."""
    device = spec.get("device")
    field = spec.get("field")
    if not isinstance(device, str) or not device:
        errs.add(f"{what} needs a \"device\"")
        return None, None
    if not isinstance(field, str) or not field:
        errs.add(f"{what} needs a \"field\"")
        return None, None
    if catalog is None:
        # No installation context (unit tests, or a file inspected on another
        # machine). Accept the names and let the engine report at runtime.
        return field, None
    if device not in catalog:
        errs.add(f"unknown device {device!r}")
        return None, None
    canonical, kind = _lookup_field(catalog, device, field)
    if canonical is None:
        known = ", ".join(sorted(catalog[device])) or "none"
        errs.add(f"device {device!r} does not report {field!r} (it reports: {known})")
        return None, None
    if numeric_only and kind != KIND_NUMBER:
        errs.add(f"{what} needs a numeric field, but {device}.{canonical} is {kind}")
        return canonical, kind
    if discrete_only and kind == KIND_NUMBER:
        errs.add(f"{device}.{canonical} is numeric; use a \"threshold\" trigger "
                 f"rather than \"state_change\"")
        return canonical, kind
    return canonical, kind


def _validate_value_for_kind(errs, value, kind, what):
    """Coerce a user-supplied comparison value to the field's kind."""
    if kind is None:            # unknown field kind -- accept as-is
        return value
    if kind == KIND_NUMBER:
        if not is_number(value):
            errs.add(f"{what} needs a number, got {value!r}")
            return None
        return float(value)
    if kind == KIND_BOOL:
        coerced = coerce_bool(value)
        if coerced is None:
            errs.add(f"{what} needs true or false, got {value!r}")
        return coerced
    if kind == KIND_ONOFF:
        coerced = coerce_onoff(value)
        if coerced is None:
            errs.add(f"{what} needs 1 (on) or 0 (off), got {value!r}")
        return coerced
    if not isinstance(value, str):
        errs.add(f"{what} needs a text value, got {value!r}")
        return None
    return value


def validate_trigger(trigger, catalog, errs):
    """Normalise one trigger. Returns the normalised dict (possibly partial)."""
    if not isinstance(trigger, dict):
        errs.add("\"trigger\" must be an object")
        return None
    kind = trigger.get("kind")
    if kind not in TRIGGER_KINDS:
        errs.add(f"trigger kind {kind!r} is not one of {', '.join(TRIGGER_KINDS)}")
        return None

    out = {"kind": kind}

    if kind == "time_of_day":
        if parse_hhmm(trigger.get("at")) is None:
            errs.add(f"trigger \"at\" must be HH:MM, got {trigger.get('at')!r}")
        else:
            out["at"] = format_hhmm(parse_hhmm(trigger.get("at")))
        days = normalise_days(trigger.get("days"))
        if days is None:
            errs.add(f"trigger \"days\" must be day names, got {trigger.get('days')!r}")
        elif not days:
            errs.add("trigger \"days\" is empty, so it could never fire")
        else:
            out["days"] = days

    elif kind == "interval":
        every = trigger.get("every_sec")
        if not is_number(every):
            errs.add(f"trigger \"every_sec\" must be a number, got {every!r}")
        elif not (MIN_INTERVAL_SEC <= every <= MAX_INTERVAL_SEC):
            errs.add(f"trigger \"every_sec\" must be between {MIN_INTERVAL_SEC} "
                     f"and {MAX_INTERVAL_SEC}, got {every}")
        else:
            out["every_sec"] = int(every)
        days = normalise_days(trigger.get("days"))
        if days is None:
            errs.add(f"trigger \"days\" must be day names, got {trigger.get('days')!r}")
        elif not days:
            errs.add("trigger \"days\" is empty, so it could never fire")
        else:
            out["days"] = days

    elif kind == "state_change":
        field, field_kind = _validate_device_field(
            errs, trigger, catalog, "a state_change trigger", discrete_only=True)
        if field is not None:
            out["device"] = trigger["device"]
            out["field"] = field
            if "to" not in trigger:
                errs.add("a state_change trigger needs a \"to\" value")
            else:
                out["to"] = _validate_value_for_kind(
                    errs, trigger["to"], field_kind, "trigger \"to\"")
            if trigger.get("from") is not None:
                out["from"] = _validate_value_for_kind(
                    errs, trigger["from"], field_kind, "trigger \"from\"")

    elif kind == "threshold":
        field, _kind = _validate_device_field(
            errs, trigger, catalog, "a threshold trigger", numeric_only=True)
        direction = str(trigger.get("direction", "")).lower()
        if direction not in ("above", "below"):
            errs.add(f"trigger \"direction\" must be \"above\" or \"below\", "
                     f"got {trigger.get('direction')!r}")
        if not is_number(trigger.get("value")):
            errs.add(f"trigger \"value\" must be a number, got {trigger.get('value')!r}")
        hysteresis = trigger.get("hysteresis", 0.0)
        if not is_number(hysteresis) or hysteresis < 0:
            errs.add(f"trigger \"hysteresis\" must be a number >= 0, got {hysteresis!r}")
            hysteresis = 0.0
        if field is not None:
            out["device"] = trigger["device"]
            out["field"] = field
            out["direction"] = direction if direction in ("above", "below") else "above"
            out["value"] = float(trigger["value"]) if is_number(trigger.get("value")) else 0.0
            out["hysteresis"] = float(hysteresis)

    if "max_age_sec" in trigger:
        age = trigger["max_age_sec"]
        if age is not None and (not is_number(age) or age <= 0):
            errs.add(f"\"max_age_sec\" must be a positive number or null, got {age!r}")
        else:
            out["max_age_sec"] = None if age is None else float(age)

    return out


def validate_condition(condition, catalog, errs, index=0):
    """Normalise one condition."""
    what = f"condition {index + 1}"
    if not isinstance(condition, dict):
        errs.add(f"{what} must be an object")
        return None
    kind = condition.get("kind")
    if kind not in CONDITION_KINDS:
        errs.add(f"{what} kind {kind!r} is not one of {', '.join(CONDITION_KINDS)}")
        return None

    out = {"kind": kind}

    if kind == "device":
        field, field_kind = _validate_device_field(errs, condition, catalog, what)
        op = condition.get("op", "==")
        if op not in OPS:
            errs.add(f"{what} operator {op!r} is not one of {' '.join(OPS)}")
            op = None
        if op in (">", "<", ">=", "<=") and field_kind not in (None, KIND_NUMBER):
            errs.add(f"{what} compares {condition.get('device')}.{field} with {op!r}, "
                     f"but that field is {field_kind}; use == or !=")
        if field is not None and op is not None:
            out["device"] = condition["device"]
            out["field"] = field
            out["op"] = op
            if "value" not in condition:
                errs.add(f"{what} needs a \"value\"")
            else:
                out["value"] = _validate_value_for_kind(
                    errs, condition["value"], field_kind, f"{what} value")
        age = condition.get("max_age_sec")
        if "max_age_sec" in condition:
            if age is not None and (not is_number(age) or age <= 0):
                errs.add(f"{what} \"max_age_sec\" must be positive or null, got {age!r}")
            else:
                out["max_age_sec"] = None if age is None else float(age)

    elif kind == "time_range":
        after = parse_hhmm(condition.get("after"))
        before = parse_hhmm(condition.get("before"))
        if after is None:
            errs.add(f"{what} \"after\" must be HH:MM, got {condition.get('after')!r}")
        if before is None:
            errs.add(f"{what} \"before\" must be HH:MM, got {condition.get('before')!r}")
        if after is not None and before is not None:
            if after == before:
                errs.add(f"{what} spans zero minutes (\"after\" equals \"before\")")
            out["after"] = format_hhmm(after)
            out["before"] = format_hhmm(before)

    elif kind == "weekday":
        days = normalise_days(condition.get("days"))
        if days is None:
            errs.add(f"{what} \"days\" must be day names, got {condition.get('days')!r}")
        elif not days:
            errs.add(f"{what} \"days\" is empty, so it could never be true")
        else:
            out["days"] = days

    return out


def validate_action(action, catalog, errs, index=0):
    """
    Normalise one action, which is a devices.json-style command spec.

    Kept intentionally close to the remote-button format: one spec may address
    several targets, and a raw ``payload`` is allowed for anything the three
    friendly commands do not cover (brightness, power_on_behavior, ...).
    """
    what = f"action {index + 1}"
    if not isinstance(action, dict):
        errs.add(f"{what} must be an object")
        return None

    if "group" in action:
        # Switch a group between its modes (config/modes.json). Whether the
        # group and mode exist is checked where the modes are known: the
        # web service before saving, the dispatcher when it runs.
        from app.modes.schema import validate_spec
        spec, error = validate_spec(action)
        if spec is None:
            errs.add(f"{what}: {error}")
        return spec

    if "targets" in action:
        targets = action["targets"]
        if isinstance(targets, str):
            targets = [targets]
        if not isinstance(targets, (list, tuple)) or not targets:
            errs.add(f"{what} \"targets\" must be a non-empty list")
            return None
        targets = list(targets)
    elif isinstance(action.get("target"), str) and action["target"]:
        targets = [action["target"]]
    else:
        errs.add(f"{what} needs a \"target\" or \"targets\"")
        return None

    for target in targets:
        if not isinstance(target, str):
            errs.add(f"{what} target {target!r} is not a device key")
        elif catalog is not None and target not in catalog:
            errs.add(f"{what} targets unknown device {target!r}")

    out = {"targets": targets} if len(targets) > 1 else {"target": targets[0]}

    if "payload" in action:
        payload = action["payload"]
        if not isinstance(payload, dict) or not payload:
            errs.add(f"{what} \"payload\" must be a non-empty object")
        else:
            for key, value in payload.items():
                if not isinstance(value, (int, float, bool, str)):
                    errs.add(f"{what} payload field {key!r} must be a simple value")
            payload = dict(payload)
            # A raw payload is otherwise passed to Zigbee2MQTT verbatim, but
            # "state" is the one key it expects in a fixed spelling (ON / OFF /
            # TOGGLE). Normalise it so a lowercase "on" written by hand behaves
            # the same as the friendly commands, which always publish uppercase.
            if isinstance(payload.get("state"), str):
                payload["state"] = payload["state"].strip().upper()
            out["payload"] = payload
    else:
        command = str(action.get("command", "")).lower()
        if command not in ("on", "off", "toggle"):
            errs.add(f"{what} \"command\" must be on, off or toggle "
                     f"(or give a raw \"payload\"), got {action.get('command')!r}")
        else:
            out["command"] = command
    return out


def validate_automation(obj, catalog=None, index=None):
    """
    Validate and normalise one automation.

    Args:
        obj (dict): the raw object from JSON.
        catalog (dict): ``{device_key: {field: kind}}``, or None to skip
            installation-specific checks.
        index (int): position in the document, used in error messages when the
            automation has no usable name yet.

    Returns:
        tuple: ``(normalised_dict_or_None, [error_strings])``
    """
    label = "automation"
    if isinstance(obj, dict) and isinstance(obj.get("name"), str) and obj["name"].strip():
        label = f"automation {obj['name'].strip()!r}"
    elif index is not None:
        label = f"automation #{index + 1}"
    errs = _Errors(label)

    if not isinstance(obj, dict):
        errs.add("must be an object")
        return None, errs.messages

    out = {}

    auto_id = obj.get("id")
    if not isinstance(auto_id, str) or not _ID_RE.match(auto_id):
        errs.add(f"\"id\" must be a short identifier, got {auto_id!r}")
    else:
        out["id"] = auto_id

    name = obj.get("name")
    if not isinstance(name, str) or not name.strip():
        errs.add("\"name\" must not be empty")
    else:
        out["name"] = name.strip()

    enabled = obj.get("enabled", True)
    if not isinstance(enabled, bool):
        errs.add(f"\"enabled\" must be true or false, got {enabled!r}")
        enabled = bool(enabled)
    out["enabled"] = enabled

    out["trigger"] = validate_trigger(obj.get("trigger"), catalog, errs)

    conditions = obj.get("conditions", [])
    if conditions is None:
        conditions = []
    if not isinstance(conditions, list):
        errs.add("\"conditions\" must be a list")
        conditions = []
    out["conditions"] = [
        c for c in (validate_condition(c, catalog, errs, i)
                    for i, c in enumerate(conditions))
        if c is not None
    ]

    actions = obj.get("actions", [])
    if not isinstance(actions, list) or not actions:
        errs.add("\"actions\" must be a non-empty list")
        actions = []
    out["actions"] = [
        a for a in (validate_action(a, catalog, errs, i)
                    for i, a in enumerate(actions))
        if a is not None
    ]

    cooldown = obj.get("min_interval_sec", 0)
    if not is_number(cooldown) or cooldown < 0:
        errs.add(f"\"min_interval_sec\" must be a number >= 0, got {cooldown!r}")
        cooldown = 0
    out["min_interval_sec"] = float(cooldown)

    notes = obj.get("notes", "")
    out["notes"] = notes if isinstance(notes, str) else ""

    if not errs.ok:
        return None, errs.messages
    return out, []


def validate_document(data, catalog=None):
    """
    Validate a whole automations.json payload.

    Invalid automations are dropped rather than failing the whole file: one
    broken rule should not disarm the others. Every problem is reported so the
    caller can log it and the UI can show it.

    Returns:
        tuple: ``(automations_list, [error_strings])``
    """
    errors = []
    if not isinstance(data, dict):
        return [], ["automations.json must contain a JSON object"]

    version = data.get("version", DOCUMENT_VERSION)
    if version != DOCUMENT_VERSION:
        errors.append(f"unsupported document version {version!r} "
                      f"(this build understands {DOCUMENT_VERSION})")
        return [], errors

    raw = data.get("automations", [])
    if not isinstance(raw, list):
        return [], ["\"automations\" must be a list"]

    out, seen = [], set()
    for i, item in enumerate(raw):
        automation, errs = validate_automation(item, catalog, index=i)
        errors.extend(errs)
        if automation is None:
            continue
        if automation["id"] in seen:
            errors.append(f"automation #{i + 1}: duplicate id {automation['id']!r}")
            continue
        seen.add(automation["id"])
        out.append(automation)
    return out, errors


def require_valid(obj, catalog=None):
    """Like :func:`validate_automation` but raises :class:`ValidationError`."""
    automation, errors = validate_automation(obj, catalog)
    if errors:
        raise ValidationError(errors)
    return automation


def empty_document():
    return {"version": DOCUMENT_VERSION, "automations": []}


def new_automation(name="New automation"):
    """A valid skeleton for the editor to start from."""
    return {
        "id": None,                     # the store assigns one on save
        "name": name,
        "enabled": False,               # never arm something half-configured
        "trigger": {"kind": "time_of_day", "at": "08:00", "days": list(ALL_DAYS)},
        "conditions": [],
        "actions": [],
        "min_interval_sec": 0,
        "notes": "",
    }


# ---------------------------------------------------------------------- #
#  Human-readable summaries (used by the UI list and by log lines)       #
# ---------------------------------------------------------------------- #
def display_unit(unit):
    """How a devices.json unit string should appear next to a value."""
    if not unit:
        return ""
    return UNIT_DISPLAY.get(unit, unit)


def quantity_label(unit):
    """What a devices.json unit measures ("C" -> "Temperature"); the unit itself if unknown."""
    if not unit:
        return ""
    return UNIT_QUANTITIES.get(unit, unit)


def bool_labels(device_cfg, field=None):
    """
    Labels for a boolean field: the device's own override, else its class's
    default, else plain true/false.

    Args:
        device_cfg (dict): the device's devices.json entry.
        field (str): the field being labelled. A device may override one field
            and leave others alone.
    """
    cfg = device_cfg or {}
    overrides = cfg.get("value_labels") or {}
    override = overrides.get(field) if field else None
    if isinstance(override, dict):
        labels = dict(DEFAULT_BOOL_LABELS)
        for key, label in override.items():
            coerced = coerce_bool(key)
            if coerced is not None and isinstance(label, str):
                labels[coerced] = label
        return labels
    return BOOL_LABELS.get(cfg.get("device_class"), DEFAULT_BOOL_LABELS)


def _display(device_config, key, field=None):
    name = key
    if device_config and key in device_config:
        name = device_config[key].get("name", key)
    return f"{name} {field}" if field else name


def _day_phrase(days):
    days = list(days or [])
    if len(days) == 7:
        return ""
    if days == WEEKDAYS:
        return " on weekdays"
    if days == ["sat", "sun"]:
        return " at weekends"
    return " on " + ", ".join(d.capitalize() for d in days)


def _value_phrase(value, unit="", labels=None, onoff=False):
    if onoff and coerce_onoff(value) is not None:
        return "ON" if coerce_onoff(value) else "OFF"
    if isinstance(value, bool):
        return (labels or DEFAULT_BOOL_LABELS)[value]
    if is_number(value):
        return f"{value:g} {unit}".strip()
    return str(value)


def _unit_of(device_config, device, field):
    if not device_config:
        return ""
    from app.automation.state import field_unit      # state imports this module
    return display_unit(field_unit(device_config.get(device) or {}, field))


def _is_onoff(device_config, device, field):
    if not device_config:
        return False
    from app.automation.state import field_unit      # state imports this module
    return str(field_unit(device_config.get(device) or {}, field)).lower() == "onoff"


def _labels_of(device_config, device, field=None):
    return bool_labels((device_config or {}).get(device) or {}, field)


def describe_trigger(trigger, device_config=None):
    if not isinstance(trigger, dict):
        return "(no trigger)"
    kind = trigger.get("kind")
    if kind == "time_of_day":
        return f"At {trigger.get('at', '??:??')}{_day_phrase(trigger.get('days'))}"
    if kind == "interval":
        every = trigger.get("every_sec", 0)
        if every % 3600 == 0 and every >= 3600:
            span = f"{every // 3600} h"
        elif every % 60 == 0 and every >= 60:
            span = f"{every // 60} min"
        else:
            span = f"{every} s"
        return f"Every {span}{_day_phrase(trigger.get('days'))}"
    if kind == "state_change":
        where = _display(device_config, trigger.get("device"), trigger.get("field"))
        labels = _labels_of(device_config, trigger.get("device"),
                            trigger.get("field"))
        onoff = _is_onoff(device_config, trigger.get("device"), trigger.get("field"))
        to = _value_phrase(trigger.get("to"), labels=labels, onoff=onoff)
        if trigger.get("from") is not None:
            return (f"When {where} goes "
                    f"{_value_phrase(trigger['from'], labels=labels, onoff=onoff)} → {to}")
        return f"When {where} becomes {to}"
    if kind == "threshold":
        where = _display(device_config, trigger.get("device"), trigger.get("field"))
        unit = _unit_of(device_config, trigger.get("device"), trigger.get("field"))
        verb = "rises above" if trigger.get("direction") == "above" else "falls below"
        return f"When {where} {verb} {_value_phrase(trigger.get('value'), unit)}"
    return "(unknown trigger)"


def describe_condition(condition, device_config=None):
    if not isinstance(condition, dict):
        return ""
    kind = condition.get("kind")
    if kind == "device":
        where = _display(device_config, condition.get("device"), condition.get("field"))
        unit = _unit_of(device_config, condition.get("device"), condition.get("field"))
        op = condition.get("op", "==")
        word = {"==": "is", "!=": "is not", ">": "is above",
                "<": "is below", ">=": "is at least", "<=": "is at most"}.get(op, op)
        labels = _labels_of(device_config, condition.get("device"),
                            condition.get("field"))
        onoff = _is_onoff(device_config, condition.get("device"), condition.get("field"))
        return f"{where} {word} {_value_phrase(condition.get('value'), unit, labels, onoff)}"
    if kind == "time_range":
        return f"time is between {condition.get('after')} and {condition.get('before')}"
    if kind == "weekday":
        days = condition.get("days") or []
        return "day is " + ", ".join(d.capitalize() for d in days)
    return ""


def describe_actions(actions, device_config=None, mode_names=None):
    """``mode_names(group, mode)`` -> ``(group name, mode name)``, for group
    actions; ids are shown without it."""
    parts = []
    for action in actions or []:
        if "group" in action:
            group, mode = action.get("group"), action.get("mode")
            names = mode_names(group, mode) if mode_names else None
            group_name, mode_name = names or (group, mode)
            if mode is not None:
                parts.append(f"{group_name}: {mode_name}")
            else:
                parts.append(f"{group_name}: {action.get('command', '')} mode"
                             if action.get("command") in ("next", "previous")
                             else f"{group_name} OFF")
            continue
        targets = action.get("targets") or ([action["target"]] if action.get("target") else [])
        names = ", ".join(_display(device_config, t) for t in targets)
        if "payload" in action or "set" in action:
            what = ", ".join(f"{k}={v}" for k, v in
                             (action.get("payload") or action.get("set") or {}).items())
        else:
            what = str(action.get("command", "")).upper()
        parts.append(f"{names} {what}".strip())
    return " + ".join(parts) if parts else "(no actions)"


def summary(automation, device_config=None, mode_names=None):
    """One grey line under the automation's name in the UI."""
    if not isinstance(automation, dict):
        return ""
    bits = [describe_trigger(automation.get("trigger"), device_config)]
    conditions = automation.get("conditions") or []
    if conditions:
        joined = " and ".join(describe_condition(c, device_config) for c in conditions)
        bits.append(f"if {joined}")
    return " · ".join(bits) + " → " + describe_actions(
        automation.get("actions"), device_config, mode_names)
