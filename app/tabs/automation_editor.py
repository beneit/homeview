"""
The automation editor: one static panel, driven entirely by prop updates.

Design, and why it is worth explaining
--------------------------------------
The obvious way to build an editor in Dash is to render it from a draft held
in a ``dcc.Store`` and re-render on every change. That fights the framework:
re-rendering replaces the input components, which loses keyboard focus
mid-word, and a callback that both reads and writes the draft is a cycle.

So this editor is **built once, as part of the tab's layout, and never
rebuilt**. Everything afterwards is a change to a ``value``, an ``options`` or
a ``style`` prop:

* every parameter group for every trigger and condition kind exists in the
  tree from the start; choosing a kind only flips ``display`` on them
* the comparison value has both a number box and a dropdown, and the field's
  kind decides which one is visible -- so changing the field never changes
  the shape of the form
* action rows are a fixed number of slots (:data:`MAX_ACTIONS`); adding and
  removing rows shows, hides and shifts them

The result is that no callback ever has to reproduce a piece of layout, each
output has exactly one callback that owns it, and nothing the user has typed
is lost when they change their mind about a trigger.

The sentence-shaped form
------------------------
Both selectors are one flat, searchable dropdown rather than a cascade:

    When  [ Living Room · Temperature ▾ ]  [ rises above ▾ ]  [ 24 ] °C
          currently 21.4 °C (3s ago) — below the threshold

    Only run if  [ TV · state ▾ ]  [ is ▾ ]  [ ON ▾ ]
          currently OFF (2s ago) — condition does not hold

Typing "kitchen hum" finds the right entry among the ~60 device fields, which
a device dropdown followed by a field dropdown does not give you. The two
time-based conditions sit in the same list, under the devices.

The *kind* of trigger is then derived rather than asked for: a number gets a
threshold with a hysteresis band, anything discrete gets a state change. The
user picks what to watch and how to phrase it; "state_change" and "threshold"
are the file's vocabulary, not theirs.

The live readout under each row calls :func:`app.automation.engine.
evaluate_condition` -- the very function the engine uses -- so what the editor
promises and what the engine does cannot drift apart.
"""

import logging
import time

from dash import ALL, Input, Output, State, ctx, dcc, html, no_update

from app.automation import schema
from app.automation.engine import evaluate_condition
from app.automation.state import (
    KIND_BOOL, KIND_NUMBER, KIND_ONOFF, OK, bool_labels, display_unit,
    selectable_fields,
)
from app.tabs.ui import (
    BANNER_HIDDEN, BTN_SUBTLE, CARD_STYLE, COLOR_AMBER, COLOR_GREEN,
    COLOR_MUTED, COLOR_RED, META_STYLE, SECTION_NOTE_STYLE,
)

logger = logging.getLogger(__name__)

# Action rows are fixed slots rather than dynamically created components, so
# that no callback has to build layout. Six is well past anything useful: a
# single row can already address several devices at once.
MAX_ACTIONS = 6

DEVICE_PREFIX = "dev:"
PAIR_SEPARATOR = "::"

TRIGGER_FIXED_OPTIONS = [
    {"label": "At a time of day", "value": "time_of_day"},
    {"label": "Every so often", "value": "interval"},
]
CONDITION_FIXED_OPTIONS = [
    {"label": "— no condition, always run —", "value": "none"},
]
CONDITION_TIME_OPTIONS = [
    {"label": "Time of day is in a range", "value": "time_range"},
    {"label": "Day of the week is", "value": "weekday"},
]

DAY_OPTIONS = [{"label": day.capitalize(), "value": day} for day in schema.DAYS]
COMMAND_OPTIONS = [
    {"label": "turn ON", "value": "on"},
    {"label": "turn OFF", "value": "off"},
    {"label": "TOGGLE", "value": "toggle"},
]
INTERVAL_UNITS = [
    {"label": "seconds", "value": 1},
    {"label": "minutes", "value": 60},
    {"label": "hours", "value": 3600},
]
DIRECTION_OPTIONS = [
    {"label": "rises above", "value": "above"},
    {"label": "falls below", "value": "below"},
]
NUMERIC_OPS = [
    {"label": "is above", "value": ">"},
    {"label": "is below", "value": "<"},
    {"label": "is at least", "value": ">="},
    {"label": "is at most", "value": "<="},
    {"label": "is exactly", "value": "=="},
    {"label": "is not", "value": "!="},
]
DISCRETE_OPS = [
    {"label": "is", "value": "=="},
    {"label": "is not", "value": "!="},
]

# The editor only offers fields it can render a value widget for. Event fields
# (a remote's "action") are momentary and never a state worth testing;
# free-text fields have no sensible widget and no device currently reports one.
EDITABLE_KINDS = (KIND_NUMBER, KIND_BOOL, KIND_ONOFF)

# Every widget whose value the editor loads and reads back, in one place so
# the callback signatures and the marshalling cannot drift apart.
WIDGET_IDS = (
    ("autom-ed-name", "name"),
    ("autom-ed-notes", "notes"),
    ("autom-ed-enabled", "enabled"),
    ("autom-ed-trig-what", "trig_what"),
    ("autom-ed-at", "at"),
    ("autom-ed-every", "every"),
    ("autom-ed-every-unit", "every_unit"),
    ("autom-ed-days", "days"),
    ("autom-ed-direction", "direction"),
    ("autom-ed-threshold", "threshold"),
    ("autom-ed-hysteresis", "hysteresis"),
    ("autom-ed-to", "to"),
    ("autom-ed-from", "from_"),
    ("autom-ed-cond-what", "cond_what"),
    ("autom-ed-cond-op", "cond_op"),
    ("autom-ed-cond-num", "cond_num"),
    ("autom-ed-cond-opt", "cond_opt"),
    ("autom-ed-after", "after"),
    ("autom-ed-before", "before"),
    ("autom-ed-cond-days", "cond_days"),
)
WIDGET_KEYS = tuple(key for _id, key in WIDGET_IDS)

# Whichever callback sets a dropdown's ``options`` must also set its ``value``.
# A Dash dropdown discards a value that is not among its current options, so
# loading an automation by writing the value from one callback while the
# options still come from another loses it: the value lands first, against the
# previous (often empty) option list, and is dropped before the options
# arrive. That is what made a saved "TV state is ON" condition come back blank.
#
# So the four dropdowns whose options depend on the chosen field are owned
# entirely by the adapters below, and the controller asks for a value by
# publishing it to a store the adapter reads -- which also avoids two callbacks
# writing one prop, a browser-side race whose legality has changed between
# Dash versions.
ADAPTER_OWNED = ("cond_op", "cond_opt", "to", "from_")
OUTPUT_KEYS = tuple(key for key in WIDGET_KEYS if key not in ADAPTER_OWNED)

# The controller's non-widget outputs, named so the four response shapes below
# cannot drift out of positional agreement with the callback signature.
CONTROL_KEYS = ("style", "title", "errors", "errors_style", "id", "actions",
                "armed", "delete_label", "delete_style", "saved",
                "trig_wanted", "cond_wanted")

_ROW_STYLE = {"display": "flex", "alignItems": "center", "gap": "10px",
              "marginBottom": "8px", "flexWrap": "wrap"}
_HIDDEN = {"display": "none"}
_LABEL_STYLE = {"color": COLOR_MUTED, "fontSize": "0.85em", "minWidth": "70px"}
_INPUT_STYLE = {"backgroundColor": "#161616", "color": "#e0e0e0",
                "border": "1px solid #444", "borderRadius": "6px",
                "padding": "6px 8px"}
_DROPDOWN_STYLE = {"minWidth": "230px", "color": "#111"}
_SMALL_DROPDOWN_STYLE = {"minWidth": "150px", "color": "#111"}
_BTN_PRIMARY = BTN_SUBTLE | {"border": f"1px solid {COLOR_GREEN}",
                             "color": "#eafff2", "padding": "8px 18px"}
_BTN_DANGER = BTN_SUBTLE | {"border": f"1px solid {COLOR_RED}",
                            "color": "#f0b8b6"}


# ---------------------------------------------------------------------- #
#  Field pair encoding                                                   #
# ---------------------------------------------------------------------- #
def pair_value(device, field):
    """Encode a (device, field) pair as one dropdown value."""
    return f"{DEVICE_PREFIX}{device}{PAIR_SEPARATOR}{field}"


def split_pair(value):
    """Decode a dropdown value back to (device, field), or (None, None)."""
    if not isinstance(value, str) or not value.startswith(DEVICE_PREFIX):
        return None, None
    rest = value[len(DEVICE_PREFIX):]
    if PAIR_SEPARATOR not in rest:
        return None, None
    device, field = rest.split(PAIR_SEPARATOR, 1)
    return device or None, field or None


def editable_fields(device_config, catalog=None):
    """The (device, field) pairs the editor can offer, as dropdown options."""
    return [
        {"label": item["label"], "value": pair_value(item["device"], item["field"])}
        for item in selectable_fields(device_config, catalog)
        if item["kind"] in EDITABLE_KINDS
    ]


def actuator_options(device_config):
    """Devices an action can address: enabled Zigbee actuators."""
    return [
        {"label": cfg.get("name", key), "value": key}
        for key, cfg in sorted((device_config or {}).items(),
                               key=lambda kv: kv[1].get("name", kv[0]).lower())
        if cfg.get("role") == "actuator" and cfg.get("type") == "zigbee"
        and cfg.get("enabled", True)
    ]


def kind_of(catalog, device, field):
    return (catalog or {}).get(device, {}).get(field)


def value_options(device_config, device, field, kind):
    """Dropdown options for a discrete field's value."""
    if kind == KIND_ONOFF:
        return [{"label": "ON", "value": "ON"}, {"label": "OFF", "value": "OFF"}]
    if kind == KIND_BOOL:
        labels = bool_labels((device_config or {}).get(device) or {}, field)
        return [{"label": labels[True], "value": "true"},
                {"label": labels[False], "value": "false"}]
    return []


def unit_label(device_config, device, field):
    cfg = (device_config or {}).get(device) or {}
    return display_unit((cfg.get("measurements") or {}).get(field, ""))


def coerce_discrete(raw, kind):
    """Turn a dropdown value back into what the file should hold."""
    if raw is None or raw == "":
        return None
    if kind == KIND_BOOL:
        return schema.coerce_bool(raw)
    return raw


# ---------------------------------------------------------------------- #
#  Marshalling: automation <-> widget values                             #
# ---------------------------------------------------------------------- #
def split_interval(every_sec):
    """3600 -> (1, 3600); 900 -> (15, 60). Largest unit that divides evenly."""
    every_sec = int(every_sec or 0)
    for multiplier in (3600, 60):
        if every_sec and every_sec % multiplier == 0:
            return every_sec // multiplier, multiplier
    return every_sec or None, 1


def widgets_from_automation(automation, catalog=None):
    """
    Spread an automation across the editor's widgets.

    Unused widgets get sensible defaults rather than being left alone, so that
    opening automation B after automation A never shows a leftover value from
    A in a group that happens to be hidden.
    """
    automation = automation or {}
    trigger = automation.get("trigger") or {}
    conditions = automation.get("conditions") or []
    condition = conditions[0] if conditions else {}

    values = {
        "name": automation.get("name", ""),
        "notes": automation.get("notes", ""),
        "enabled": ["on"] if automation.get("enabled") else [],
        "trig_what": None,
        "at": "08:00",
        "every": 15,
        "every_unit": 60,
        "days": list(schema.ALL_DAYS),
        "direction": "above",
        "threshold": None,
        "hysteresis": 0,
        "to": None,
        "from_": None,
        "cond_what": "none",
        "cond_op": "==",
        "cond_num": None,
        "cond_opt": None,
        "after": "15:00",
        "before": "23:00",
        "cond_days": ["sat", "sun"],
    }

    kind = trigger.get("kind")
    if kind in ("time_of_day", "interval"):
        values["trig_what"] = kind
        values["days"] = list(trigger.get("days") or schema.ALL_DAYS)
        if kind == "time_of_day":
            values["at"] = trigger.get("at", "08:00")
        else:
            number, unit = split_interval(trigger.get("every_sec"))
            values["every"], values["every_unit"] = number, unit
    elif kind in ("state_change", "threshold"):
        values["trig_what"] = pair_value(trigger.get("device"), trigger.get("field"))
        if kind == "threshold":
            values["direction"] = trigger.get("direction", "above")
            values["threshold"] = trigger.get("value")
            values["hysteresis"] = trigger.get("hysteresis", 0)
        else:
            values["to"] = _as_option(trigger.get("to"))
            values["from_"] = _as_option(trigger.get("from"))

    cond_kind = condition.get("kind")
    if cond_kind == "device":
        values["cond_what"] = pair_value(condition.get("device"),
                                         condition.get("field"))
        values["cond_op"] = condition.get("op", "==")
        field_kind = kind_of(catalog, condition.get("device"),
                             condition.get("field"))
        if field_kind == KIND_NUMBER:
            values["cond_num"] = condition.get("value")
        else:
            values["cond_opt"] = _as_option(condition.get("value"))
    elif cond_kind == "time_range":
        values["cond_what"] = "time_range"
        values["after"] = condition.get("after", "15:00")
        values["before"] = condition.get("before", "23:00")
    elif cond_kind == "weekday":
        values["cond_what"] = "weekday"
        values["cond_days"] = list(condition.get("days") or [])

    actions = []
    for action in automation.get("actions") or []:
        targets = action.get("targets") or (
            [action["target"]] if action.get("target") else [])
        actions.append([list(targets), action.get("command")])
    return values, actions


def _as_option(value):
    """A stored value as its dropdown representation."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def automation_from_widgets(values, actions, auto_id=None, catalog=None,
                            device_config=None, preserve=None):
    """
    Collect the widgets back into an automation.

    Only reports the problems that are about the *form* -- something not
    chosen, a number box left empty. Everything else is left to
    :func:`app.automation.schema.validate_automation`, which is the same
    validation the engine applies, so the editor cannot accept a file the
    engine would reject.

    Args:
        preserve (dict): the automation being edited, if any. Fields the editor
            has no widget for are copied from it rather than reset to their
            defaults -- otherwise saving a hand-written automation from the UI
            would quietly discard whatever the editor does not know about. At
            the moment that is ``min_interval_sec``, which is in the file
            format but deliberately not in the form yet.

    Returns:
        tuple: ``(automation_or_None, [errors])``
    """
    errors = []
    preserve = preserve or {}
    automation = {
        "id": auto_id,
        "name": (values.get("name") or "").strip(),
        "enabled": bool(values.get("enabled")),
        "notes": (values.get("notes") or "").strip(),
        "min_interval_sec": preserve.get("min_interval_sec", 0),
    }
    if not automation["name"]:
        errors.append("Give the automation a name.")

    trigger, trigger_errors = _trigger_from_widgets(values, catalog)
    errors.extend(trigger_errors)
    if trigger:
        automation["trigger"] = trigger

    condition, condition_errors = _condition_from_widgets(values, catalog)
    errors.extend(condition_errors)
    automation["conditions"] = [condition] if condition else []

    collected, action_errors = _actions_from_widgets(actions)
    errors.extend(action_errors)
    automation["actions"] = collected

    if errors:
        return None, errors
    return automation, []


def _trigger_from_widgets(values, catalog):
    what = values.get("trig_what")
    days = list(values.get("days") or [])

    if not what:
        return None, ["Choose what should trigger this automation."]

    if what == "time_of_day":
        if not values.get("at"):
            return None, ["Set the time of day the automation should run at."]
        if not days:
            return None, ["Pick at least one day for the trigger."]
        return {"kind": "time_of_day", "at": values["at"], "days": days}, []

    if what == "interval":
        number = values.get("every")
        if not number:
            return None, ["Set how often the automation should run."]
        if not days:
            return None, ["Pick at least one day for the trigger."]
        every_sec = int(round(float(number) * float(values.get("every_unit") or 1)))
        return {"kind": "interval", "every_sec": every_sec, "days": days}, []

    device, field = split_pair(what)
    if not device:
        return None, ["Choose what should trigger this automation."]
    kind = kind_of(catalog, device, field)

    if kind == KIND_NUMBER:
        if values.get("threshold") is None:
            return None, ["Set the threshold the value should cross."]
        return {
            "kind": "threshold", "device": device, "field": field,
            "direction": values.get("direction") or "above",
            "value": float(values["threshold"]),
            "hysteresis": float(values.get("hysteresis") or 0),
        }, []

    target = coerce_discrete(values.get("to"), kind)
    if target is None:
        return None, ["Choose the value the trigger should wait for."]
    trigger = {"kind": "state_change", "device": device, "field": field,
               "to": target}
    previous = coerce_discrete(values.get("from_"), kind)
    if previous is not None:
        trigger["from"] = previous
    return trigger, []


def _condition_from_widgets(values, catalog):
    what = values.get("cond_what") or "none"
    if what == "none":
        return None, []

    if what == "time_range":
        if not values.get("after") or not values.get("before"):
            return None, ["Set both ends of the condition's time range."]
        return {"kind": "time_range", "after": values["after"],
                "before": values["before"]}, []

    if what == "weekday":
        days = list(values.get("cond_days") or [])
        if not days:
            return None, ["Pick at least one day for the condition."]
        return {"kind": "weekday", "days": days}, []

    device, field = split_pair(what)
    if not device:
        return None, ["The condition's device is not recognised."]
    kind = kind_of(catalog, device, field)
    condition = {"kind": "device", "device": device, "field": field,
                 "op": values.get("cond_op") or "=="}

    if kind == KIND_NUMBER:
        if values.get("cond_num") is None:
            return None, ["Enter the value the condition should compare against."]
        condition["value"] = float(values["cond_num"])
    else:
        chosen = coerce_discrete(values.get("cond_opt"), kind)
        if chosen is None:
            return None, ["Choose the value the condition should compare against."]
        condition["value"] = chosen
    return condition, []


def _actions_from_widgets(actions):
    """
    Turn the visible action rows into command specs.

    A row with neither a device nor a command is simply an empty slot and is
    skipped; a half-filled row is a mistake worth reporting, because silently
    dropping it would lose something the user meant to do.
    """
    collected, errors = [], []
    for index, row in enumerate(actions or [], start=1):
        targets = [t for t in (row[0] or []) if t]
        command = row[1]
        if not targets and not command:
            continue
        if not targets:
            errors.append(f"Action {index}: choose at least one device.")
            continue
        if not command:
            errors.append(f"Action {index}: choose what to do.")
            continue
        spec = {"targets": targets} if len(targets) > 1 else {"target": targets[0]}
        spec["command"] = command
        collected.append(spec)
    if not collected and not errors:
        errors.append("Add at least one action.")
    return collected, errors


# ---------------------------------------------------------------------- #
#  Live readouts                                                         #
# ---------------------------------------------------------------------- #
def describe_reading(world, device, field, device_config=None):
    """'21.4 °C (3s ago)' for the row the user is editing."""
    if world is None or not device:
        return ""
    return world.describe(device, field)


def preview_condition(world, condition, device_config=None):
    """
    The line under the condition row.

    Shows the live value either way, and -- once the row is complete enough to
    evaluate -- whether the condition currently holds, using the engine's own
    evaluator.
    """
    if world is None or not condition:
        return "", META_STYLE
    device, field = condition.get("device"), condition.get("field")
    reading = world.read(device, field) if device else None
    shown = world.describe(device, field, reading) if device else ""

    result, _explanation = evaluate_condition(world, condition,
                                              device_config=device_config)
    if result is None:
        return (f"currently {shown} — cannot be used until the value is "
                f"available"), dict(META_STYLE, color=COLOR_AMBER)
    verdict = "condition holds right now" if result else "condition does not hold right now"
    color = COLOR_GREEN if result else COLOR_MUTED
    if reading is not None and reading.status != OK:
        color = COLOR_AMBER
    return f"currently {shown} — {verdict}", dict(META_STYLE, color=color)


def preview_threshold(world, device, field, direction, threshold,
                      device_config=None):
    """The line under a threshold trigger row."""
    if world is None or not device:
        return "", META_STYLE
    reading = world.read(device, field)
    shown = world.describe(device, field, reading)
    if threshold is None or not schema.is_number(reading.value):
        return f"currently {shown}", META_STYLE
    above = float(reading.value) >= float(threshold)
    if direction == "above":
        note = ("already above the threshold — it will fire on the next "
                "crossing from below" if above else "below the threshold")
    else:
        note = ("above the threshold" if above else
                "already below the threshold — it will fire on the next "
                "crossing from above")
    return f"currently {shown} — {note}", META_STYLE


# ---------------------------------------------------------------------- #
#  Layout                                                                #
# ---------------------------------------------------------------------- #
def _label(text):
    return html.Div(text, style=_LABEL_STYLE)


def _group(group_id, children, visible=False):
    return html.Div(children, id=group_id,
                    style=_ROW_STYLE if visible else _HIDDEN)


def _action_row(index, targets):
    return html.Div(
        [
            _label("then" if index == 0 else "and"),
            dcc.Dropdown(id={"type": "autom-ed-act-targets", "index": index},
                         options=targets, value=[], multi=True,
                         placeholder="device(s)…",
                         style=_DROPDOWN_STYLE | {"flex": 1}),
            dcc.Dropdown(id={"type": "autom-ed-act-cmd", "index": index},
                         options=COMMAND_OPTIONS, value=None,
                         placeholder="do what…", style=_SMALL_DROPDOWN_STYLE),
            html.Button("✕", id={"type": "autom-ed-act-del", "index": index},
                        n_clicks=0, style=BTN_SUBTLE | {"padding": "6px 10px"},
                        title="Remove this action"),
        ],
        id={"type": "autom-ed-act-row", "index": index},
        style=_ROW_STYLE if index == 0 else _HIDDEN,
    )


def get_layout(device_config=None, catalog=None):
    """
    The editor panel, hidden until something opens it.

    Built once and never rebuilt: see this module's docstring. Every group for
    every trigger and condition kind is present from the start, which is what
    lets the callbacks be pure prop updates.
    """
    fields = editable_fields(device_config, catalog)
    targets = actuator_options(device_config)

    return html.Div(
        id="autom-editor",
        style=_HIDDEN,
        children=[
            dcc.Store(id="autom-ed-id"),
            dcc.Store(id="autom-ed-actions", data=[]),
            dcc.Store(id="autom-ed-nactions", data=1),
            dcc.Store(id="autom-ed-armed", data=0),
            dcc.Store(id="autom-ed-trig-wanted"),
            dcc.Store(id="autom-ed-cond-wanted"),
            dcc.Store(id="autom-saved", data=0),

            html.Div(id="autom-ed-title",
                     style={"fontWeight": "600", "marginBottom": "0.8em"}),

            # -- name and armed state ----------------------------------- #
            html.Div(
                [
                    _label("Name"),
                    dcc.Input(id="autom-ed-name", type="text", value="",
                              placeholder="what this automation is for",
                              style=_INPUT_STYLE | {"flex": 1, "minWidth": "240px"}),
                    dcc.Checklist(id="autom-ed-enabled",
                                  options=[{"label": " switched on", "value": "on"}],
                                  value=[], style={"color": COLOR_MUTED,
                                                   "fontSize": "0.85em"}),
                ],
                style=_ROW_STYLE,
            ),
            html.Div(
                [
                    _label("Notes"),
                    dcc.Input(id="autom-ed-notes", type="text", value="",
                              placeholder="optional, ignored by the engine",
                              style=_INPUT_STYLE | {"flex": 1, "minWidth": "240px"}),
                ],
                style=_ROW_STYLE,
            ),

            # -- trigger ------------------------------------------------- #
            html.Div("Trigger — the moment something happens",
                     style=dict(SECTION_NOTE_STYLE, marginTop="1em",
                                marginBottom="0.4em")),
            html.Div(
                [
                    _label("When"),
                    dcc.Dropdown(id="autom-ed-trig-what",
                                 options=TRIGGER_FIXED_OPTIONS + fields,
                                 value=None, placeholder="a time, or a device value…",
                                 style=_DROPDOWN_STYLE | {"flex": 1}),
                ],
                style=_ROW_STYLE,
            ),
            _group("autom-ed-trig-time-group", [
                _label("at"),
                dcc.Input(id="autom-ed-at", type="time", value="08:00",
                          style=_INPUT_STYLE),
            ]),
            _group("autom-ed-trig-interval-group", [
                _label("every"),
                dcc.Input(id="autom-ed-every", type="number", value=15, min=1,
                          style=_INPUT_STYLE | {"width": "90px"}),
                dcc.Dropdown(id="autom-ed-every-unit", options=INTERVAL_UNITS,
                             value=60, clearable=False,
                             style=_SMALL_DROPDOWN_STYLE),
            ]),
            _group("autom-ed-trig-days-group", [
                _label("on"),
                dcc.Checklist(id="autom-ed-days", options=DAY_OPTIONS,
                              value=list(schema.ALL_DAYS), inline=True,
                              inputStyle={"marginRight": "4px"},
                              labelStyle={"marginRight": "12px"},
                              style={"color": COLOR_MUTED, "fontSize": "0.85em"}),
            ]),
            _group("autom-ed-trig-threshold-group", [
                _label(""),
                dcc.Dropdown(id="autom-ed-direction", options=DIRECTION_OPTIONS,
                             value="above", clearable=False,
                             style=_SMALL_DROPDOWN_STYLE),
                dcc.Input(id="autom-ed-threshold", type="number", value=None,
                          style=_INPUT_STYLE | {"width": "110px"}),
                html.Span(id="autom-ed-threshold-unit", style=_LABEL_STYLE),
                _label("deadband ±"),
                dcc.Input(id="autom-ed-hysteresis", type="number", value=0, min=0,
                          style=_INPUT_STYLE | {"width": "90px"},
                          # Without a deadband a value sitting on the threshold
                          # re-fires on every tick.
                          ),
            ]),
            _group("autom-ed-trig-change-group", [
                _label("becomes"),
                dcc.Dropdown(id="autom-ed-to", options=[], value=None,
                             placeholder="value…", style=_SMALL_DROPDOWN_STYLE),
                _label("coming from"),
                dcc.Dropdown(id="autom-ed-from", options=[], value=None,
                             placeholder="anything", style=_SMALL_DROPDOWN_STYLE),
            ]),
            html.Div(id="autom-ed-trig-preview", style=META_STYLE),

            # -- condition ----------------------------------------------- #
            html.Div("Condition — must hold at that moment, or nothing runs",
                     style=dict(SECTION_NOTE_STYLE, marginTop="1.2em",
                                marginBottom="0.4em")),
            html.Div(
                [
                    _label("Only run if"),
                    dcc.Dropdown(
                        id="autom-ed-cond-what",
                        options=CONDITION_FIXED_OPTIONS + fields
                                + CONDITION_TIME_OPTIONS,
                        value="none", clearable=False,
                        style=_DROPDOWN_STYLE | {"flex": 1}),
                ],
                style=_ROW_STYLE,
            ),
            _group("autom-ed-cond-device-group", [
                _label(""),
                dcc.Dropdown(id="autom-ed-cond-op", options=DISCRETE_OPS,
                             value="==", clearable=False,
                             style=_SMALL_DROPDOWN_STYLE),
                dcc.Input(id="autom-ed-cond-num", type="number", value=None,
                          style=_INPUT_STYLE | {"width": "110px"}),
                dcc.Dropdown(id="autom-ed-cond-opt", options=[], value=None,
                             placeholder="value…", style=_SMALL_DROPDOWN_STYLE),
                html.Span(id="autom-ed-cond-unit", style=_LABEL_STYLE),
            ]),
            _group("autom-ed-cond-time-group", [
                _label("between"),
                dcc.Input(id="autom-ed-after", type="time", value="15:00",
                          style=_INPUT_STYLE),
                _label("and"),
                dcc.Input(id="autom-ed-before", type="time", value="23:00",
                          style=_INPUT_STYLE),
            ]),
            _group("autom-ed-cond-weekday-group", [
                _label("one of"),
                dcc.Checklist(id="autom-ed-cond-days", options=DAY_OPTIONS,
                              value=["sat", "sun"], inline=True,
                              inputStyle={"marginRight": "4px"},
                              labelStyle={"marginRight": "12px"},
                              style={"color": COLOR_MUTED, "fontSize": "0.85em"}),
            ]),
            html.Div(id="autom-ed-cond-preview", style=META_STYLE),

            # -- actions -------------------------------------------------- #
            html.Div("Actions — grouped, so one automation can switch several "
                     "things at once",
                     style=dict(SECTION_NOTE_STYLE, marginTop="1.2em",
                                marginBottom="0.4em")),
            html.Div([_action_row(index, targets)
                      for index in range(MAX_ACTIONS)]),
            html.Button("+ Add action", id="autom-ed-act-add", n_clicks=0,
                        style=BTN_SUBTLE),

            # -- errors and buttons --------------------------------------- #
            html.Div(id="autom-ed-errors", style=BANNER_HIDDEN),
            html.Div(
                [
                    html.Button("Save", id="autom-ed-save", n_clicks=0,
                                style=_BTN_PRIMARY),
                    html.Button("Cancel", id="autom-ed-cancel", n_clicks=0,
                                style=BTN_SUBTLE),
                    html.Div(style={"flex": 1}),
                    html.Button("Delete", id="autom-ed-delete", n_clicks=0,
                                style=_BTN_DANGER),
                ],
                style=_ROW_STYLE | {"marginTop": "1.2em"},
            ),
        ],
    )


def panel_style(visible):
    """The editor's own card, a little brighter than the list's cards."""
    if not visible:
        return _HIDDEN
    return CARD_STYLE | {"display": "block", "backgroundColor": "#1a1a1a",
                         "borderColor": "#444", "padding": "18px 20px",
                         "marginBottom": "16px"}


# ---------------------------------------------------------------------- #
#  Callback cores (testable without Dash)                               #
# ---------------------------------------------------------------------- #
def trigger_groups(trig_what, catalog=None, device_config=None):
    """
    Which trigger parameter groups to show, and how to fill their options.

    The *kind* of trigger follows from what was chosen: a numeric field gets a
    threshold, anything else gets a state change. The user never has to know
    those words.
    """
    device, field = split_pair(trig_what)
    kind = kind_of(catalog, device, field) if device else None

    return {
        "time": _ROW_STYLE if trig_what == "time_of_day" else _HIDDEN,
        "interval": _ROW_STYLE if trig_what == "interval" else _HIDDEN,
        "days": _ROW_STYLE if trig_what in ("time_of_day", "interval") else _HIDDEN,
        "threshold": _ROW_STYLE if kind == KIND_NUMBER else _HIDDEN,
        "change": _ROW_STYLE if (device and kind != KIND_NUMBER) else _HIDDEN,
        "value_options": value_options(device_config, device, field, kind),
        "from_options": ([{"label": "anything", "value": ""}]
                         + value_options(device_config, device, field, kind)),
        "unit": unit_label(device_config, device, field) if device else "",
    }


def condition_groups(cond_what, catalog=None, device_config=None, current_op=None):
    """
    Which condition groups to show, plus the operators and value widget.

    Both value widgets exist in the tree; the field's kind decides which is
    visible, so changing the field never rebuilds the form. The operator list
    narrows to == / != for switches and contacts, because "a window is above
    closed" is not a question.
    """
    device, field = split_pair(cond_what)
    kind = kind_of(catalog, device, field) if device else None
    is_number = kind == KIND_NUMBER

    ops = NUMERIC_OPS if is_number else DISCRETE_OPS
    allowed = {option["value"] for option in ops}
    op = current_op if current_op in allowed else ("==" if not is_number else ">")

    return {
        "device": _ROW_STYLE if device else _HIDDEN,
        "time": _ROW_STYLE if cond_what == "time_range" else _HIDDEN,
        "weekday": _ROW_STYLE if cond_what == "weekday" else _HIDDEN,
        "ops": ops,
        "op": op,
        "num_style": ({"display": "inline-block"} if is_number else _HIDDEN),
        "opt_style": (_HIDDEN if is_number else {"display": "inline-block",
                                                 "minWidth": "150px"}),
        "value_options": value_options(device_config, device, field, kind),
        "unit": unit_label(device_config, device, field) if is_number else "",
    }


def keep_if_offered(value, options):
    """
    Keep a dropdown value only if the new option list still offers it.

    Switching a condition from a temperature to a window must not leave "ON"
    behind in the value box; switching between two switches should keep it.
    """
    if value is None or value == "":
        return None
    return value if any(option["value"] == value for option in options) else None


def action_rows(actions, count):
    """
    Styles and values for the fixed action slots.

    Returns ``(styles, targets, commands)``, each of length
    :data:`MAX_ACTIONS`. Slots past ``count`` are hidden and blanked, so a row
    the user removed cannot come back on the next save.
    """
    count = max(1, min(int(count or 1), MAX_ACTIONS))
    styles, targets, commands = [], [], []
    for index in range(MAX_ACTIONS):
        row = actions[index] if index < len(actions or []) else None
        visible = index < count
        styles.append(_ROW_STYLE if visible else _HIDDEN)
        targets.append(list(row[0]) if (visible and row) else [])
        commands.append(row[1] if (visible and row) else None)
    return styles, targets, commands


def remove_action(actions, index, count):
    """
    Drop one row and shift the rest up.

    With fixed slots, removing row 2 of 4 means rewriting the values of rows
    2 and 3 rather than deleting a component -- which is the price of never
    having a callback build layout, and is cheap.
    """
    rows = [list(row) for row in (actions or [])]
    while len(rows) < MAX_ACTIONS:
        rows.append([[], None])
    if 0 <= index < len(rows):
        rows.pop(index)
        rows.append([[], None])
    return rows, max(1, min(int(count or 1) - 1, MAX_ACTIONS))


def error_banner(errors):
    """The editor's own validation box."""
    if not errors:
        return "", BANNER_HIDDEN
    if len(errors) == 1:
        return errors[0], dict(META_STYLE, color=COLOR_RED, marginTop="1em")
    return (html.Ul([html.Li(message) for message in errors],
                    style={"margin": "0.4em 0 0 1.1em", "padding": 0}),
            dict(META_STYLE, color=COLOR_RED, marginTop="1em"))


def editor_title(automation):
    if not automation:
        return "New automation"
    return f"Editing “{automation.get('name', automation.get('id'))}”"


def delete_button(armed, is_new):
    """
    Two-click delete: no modal, no accidents.

    A browser confirm dialog would do the same job, but it cannot be exercised
    in a test and it blocks the page; arming the button in place is visible,
    reversible by clicking anything else, and plain to read in the code.
    """
    if is_new:
        return "Delete", _HIDDEN
    if armed:
        return "Click again to delete", _BTN_DANGER | {
            "backgroundColor": "#3a1f1f", "color": "#ffd9d7"}
    return "Delete", _BTN_DANGER


# ---------------------------------------------------------------------- #
#  Callbacks                                                             #
# ---------------------------------------------------------------------- #
def register_editor_callbacks(app, store, device_config=None, catalog=None,
                              world=None):
    """
    Wire up the editor.

    Args:
        store (AutomationStore): saving writes the file, which is what deploys
            the change -- the engine reloads within one of its ticks.
        world (WorldState): optional; drives the live readouts. Without it the
            editor works exactly as it does with it, minus those two lines.
    """
    device_config = device_config or {}
    value_outputs = [Output(widget_id, "value") for widget_id, key in WIDGET_IDS
                     if key not in ADAPTER_OWNED]
    value_states = [State(widget_id, "value") for widget_id, _key in WIDGET_IDS]

    # ------------------------------------------------------------------ #
    #  One controller owns the panel: open, cancel, save, delete         #
    # ------------------------------------------------------------------ #
    # Deliberately a single callback. Each of those four actions sets the same
    # outputs (the panel's visibility, the title, the error box, the widget
    # values), and Dash allows one owner per output, so splitting them would
    # mean either duplicate outputs or a chain of stores standing in for what
    # is really one decision.
    @app.callback(
        Output("autom-editor", "style"),
        Output("autom-ed-title", "children"),
        Output("autom-ed-errors", "children"),
        Output("autom-ed-errors", "style"),
        Output("autom-ed-id", "data"),
        Output("autom-ed-actions", "data"),
        Output("autom-ed-armed", "data"),
        Output("autom-ed-delete", "children"),
        Output("autom-ed-delete", "style"),
        Output("autom-saved", "data"),
        Output("autom-ed-trig-wanted", "data"),
        Output("autom-ed-cond-wanted", "data"),
        *value_outputs,
        Input("autom-new", "n_clicks"),
        Input({"type": "autom-edit", "index": ALL}, "n_clicks"),
        Input("autom-ed-cancel", "n_clicks"),
        Input("autom-ed-save", "n_clicks"),
        Input("autom-ed-delete", "n_clicks"),
        State("autom-ed-id", "data"),
        State("autom-ed-armed", "data"),
        State("autom-ed-nactions", "data"),
        State("autom-saved", "data"),
        State({"type": "autom-ed-act-targets", "index": ALL}, "value"),
        State({"type": "autom-ed-act-cmd", "index": ALL}, "value"),
        *value_states,
        prevent_initial_call=True,
    )
    def control(_new, _edits, _cancel, _save, _delete, auto_id, armed,
                n_actions, saved, row_targets, row_commands, *widget_values):
        trigger = ctx.triggered_id
        clicked = ctx.triggered[0].get("value") if ctx.triggered else None
        if not clicked:
            # A freshly rendered Edit button reports 0; only a real click has a
            # positive count. Same guard as the list's buttons.
            return _unchanged()

        if trigger == "autom-new":
            return _open(None, saved)

        if isinstance(trigger, dict) and trigger.get("type") == "autom-edit":
            automation = store.get(trigger.get("index")) if store else None
            if automation is None:
                return _unchanged()
            return _open(automation, saved)

        if trigger == "autom-ed-cancel":
            return _close(saved)

        values = dict(zip(WIDGET_KEYS, widget_values))

        if trigger == "autom-ed-delete":
            if not auto_id:
                return _close(saved)
            if not armed:
                # First click arms, second click deletes.
                label, style = delete_button(True, False)
                return _hold(values, auto_id, row_targets, row_commands,
                             armed=1, delete=(label, style), saved=saved)
            _result, errors = store.delete(auto_id)
            if errors:
                return _hold(values, auto_id, row_targets, row_commands,
                             armed=0, errors=errors, saved=saved)
            logger.info(f"Automation {auto_id} deleted from the webservice")
            return _close((saved or 0) + 1)

        if trigger == "autom-ed-save":
            visible = max(1, min(int(n_actions or 1), MAX_ACTIONS))
            actions = [[row_targets[i] or [], row_commands[i]]
                       for i in range(min(visible, len(row_targets)))]
            existing = store.get(auto_id) if (store and auto_id) else None
            automation, errors = automation_from_widgets(
                values, actions, auto_id, catalog, device_config,
                preserve=existing)
            if not errors:
                saved_automation, errors = store.upsert(automation)
                if not errors:
                    logger.info(f"Automation {saved_automation['name']!r} saved "
                                f"from the webservice "
                                f"({'new' if not auto_id else 'updated'})")
                    return _close((saved or 0) + 1)
            return _hold(values, auto_id, row_targets, row_commands,
                         armed=0, errors=errors, saved=saved)

        return _unchanged()

    # -- the four shapes a controller response can take ---------------- #
    def _response(control, values=None):
        """Assemble a response from named parts, so order cannot drift."""
        return tuple([control[key] for key in CONTROL_KEYS]
                     + [(values or {}).get(key, no_update) for key in OUTPUT_KEYS])

    def _unchanged():
        return _response({key: no_update for key in CONTROL_KEYS})

    def _open(automation, saved):
        values, actions = widgets_from_automation(automation, catalog)
        label, style = delete_button(False, automation is None)
        return _response({
            "style": panel_style(True), "title": editor_title(automation),
            "errors": "", "errors_style": BANNER_HIDDEN,
            "id": (automation or {}).get("id"), "actions": actions, "armed": 0,
            "delete_label": label, "delete_style": style, "saved": saved,
            # The nonce makes re-opening the same automation a change the
            # adapters notice; without it Dash would see identical data.
            "trig_wanted": {"to": values["to"], "from": values["from_"],
                            "n": time.monotonic()},
            "cond_wanted": {"op": values["cond_op"], "opt": values["cond_opt"],
                            "n": time.monotonic()},
        }, values)

    def _close(saved):
        return _response({
            "style": _HIDDEN, "title": no_update, "errors": "",
            "errors_style": BANNER_HIDDEN, "id": None, "actions": no_update,
            "armed": 0, "delete_label": "Delete", "delete_style": _HIDDEN,
            "saved": saved, "trig_wanted": no_update, "cond_wanted": no_update,
        })

    def _hold(values, auto_id, row_targets, row_commands, armed=0, errors=(),
              delete=None, saved=None):
        """Keep the panel open, changing only what the action affected."""
        children, style = error_banner(list(errors))
        label, button_style = delete if delete else delete_button(armed, not auto_id)
        del values, row_targets, row_commands        # left as the user typed them
        return _response({
            "style": panel_style(True), "title": no_update, "errors": children,
            "errors_style": style, "id": auto_id, "actions": no_update,
            "armed": armed, "delete_label": label, "delete_style": button_style,
            "saved": saved, "trig_wanted": no_update, "cond_wanted": no_update,
        })

    # ------------------------------------------------------------------ #
    #  Trigger and condition groups: pure prop updates                   #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output("autom-ed-trig-time-group", "style"),
        Output("autom-ed-trig-interval-group", "style"),
        Output("autom-ed-trig-days-group", "style"),
        Output("autom-ed-trig-threshold-group", "style"),
        Output("autom-ed-trig-change-group", "style"),
        Output("autom-ed-to", "options"),
        Output("autom-ed-to", "value"),
        Output("autom-ed-from", "options"),
        Output("autom-ed-from", "value"),
        Output("autom-ed-threshold-unit", "children"),
        Input("autom-ed-trig-what", "value"),
        Input("autom-ed-trig-wanted", "data"),
        State("autom-ed-to", "value"),
        State("autom-ed-from", "value"),
    )
    def adapt_trigger(trig_what, wanted, current_to, current_from):
        groups = trigger_groups(trig_what, catalog, device_config)
        loading = ctx.triggered_id == "autom-ed-trig-wanted" and bool(wanted)
        if loading:
            current_to = (wanted or {}).get("to")
            current_from = (wanted or {}).get("from")
        return (groups["time"], groups["interval"], groups["days"],
                groups["threshold"], groups["change"],
                groups["value_options"],
                keep_if_offered(current_to, groups["value_options"]),
                groups["from_options"],
                keep_if_offered(current_from, groups["from_options"]),
                groups["unit"])

    @app.callback(
        Output("autom-ed-cond-device-group", "style"),
        Output("autom-ed-cond-time-group", "style"),
        Output("autom-ed-cond-weekday-group", "style"),
        Output("autom-ed-cond-op", "options"),
        Output("autom-ed-cond-op", "value"),
        Output("autom-ed-cond-num", "style"),
        Output("autom-ed-cond-opt", "style"),
        Output("autom-ed-cond-opt", "options"),
        Output("autom-ed-cond-opt", "value"),
        Output("autom-ed-cond-unit", "children"),
        Input("autom-ed-cond-what", "value"),
        Input("autom-ed-cond-wanted", "data"),
        State("autom-ed-cond-op", "value"),
        State("autom-ed-cond-opt", "value"),
    )
    def adapt_condition(cond_what, wanted, current_op, current_opt):
        # Loading an automation publishes its operator and value through the
        # store, so both arrive in the same response as the options they have
        # to match. Afterwards the user's own choices are kept whenever they
        # are still legal for the chosen field.
        if ctx.triggered_id == "autom-ed-cond-wanted" and wanted:
            current_op = wanted.get("op") or current_op
            current_opt = wanted.get("opt")
        groups = condition_groups(cond_what, catalog, device_config, current_op)
        return (groups["device"], groups["time"], groups["weekday"],
                groups["ops"], groups["op"], groups["num_style"],
                groups["opt_style"], groups["value_options"],
                keep_if_offered(current_opt, groups["value_options"]),
                groups["unit"])

    # ------------------------------------------------------------------ #
    #  Action slots                                                      #
    # ------------------------------------------------------------------ #
    # Owns the row styles and values, whether they come from opening an
    # automation (the actions store), from "+ Add action", or from a removal.
    @app.callback(
        Output({"type": "autom-ed-act-row", "index": ALL}, "style"),
        Output({"type": "autom-ed-act-targets", "index": ALL}, "value"),
        Output({"type": "autom-ed-act-cmd", "index": ALL}, "value"),
        Output("autom-ed-nactions", "data"),
        Input("autom-ed-actions", "data"),
        Input("autom-ed-act-add", "n_clicks"),
        Input({"type": "autom-ed-act-del", "index": ALL}, "n_clicks"),
        State("autom-ed-nactions", "data"),
        State({"type": "autom-ed-act-targets", "index": ALL}, "value"),
        State({"type": "autom-ed-act-cmd", "index": ALL}, "value"),
        prevent_initial_call=True,
    )
    def manage_actions(loaded, _add, _dels, count, row_targets, row_commands):
        trigger = ctx.triggered_id
        current = [[row_targets[i] or [], row_commands[i]]
                   for i in range(len(row_targets))]

        if trigger == "autom-ed-actions":
            rows = [list(row) for row in (loaded or [])]
            styles, targets, commands = action_rows(rows, max(1, len(rows)))
            return styles, targets, commands, max(1, len(rows))

        if trigger == "autom-ed-act-add":
            count = min(int(count or 1) + 1, MAX_ACTIONS)
            styles, targets, commands = action_rows(current, count)
            return styles, targets, commands, count

        if isinstance(trigger, dict) and trigger.get("type") == "autom-ed-act-del":
            if not ctx.triggered or not ctx.triggered[0].get("value"):
                return no_update, no_update, no_update, no_update
            rows, count = remove_action(current, trigger.get("index"), count)
            styles, targets, commands = action_rows(rows, count)
            return styles, targets, commands, count

        return no_update, no_update, no_update, no_update

    # ------------------------------------------------------------------ #
    #  Live readouts                                                     #
    # ------------------------------------------------------------------ #
    # Driven by the section's poll, but gated on the panel being open, so a
    # closed editor issues no InfluxDB reads at all.
    @app.callback(
        Output("autom-ed-trig-preview", "children"),
        Output("autom-ed-cond-preview", "children"),
        Output("autom-ed-cond-preview", "style"),
        Input("automations-interval", "n_intervals"),
        Input("autom-ed-trig-what", "value"),
        Input("autom-ed-direction", "value"),
        Input("autom-ed-threshold", "value"),
        Input("autom-ed-cond-what", "value"),
        Input("autom-ed-cond-op", "value"),
        Input("autom-ed-cond-num", "value"),
        Input("autom-ed-cond-opt", "value"),
        State("autom-editor", "style"),
    )
    def refresh_previews(_n, trig_what, direction, threshold, cond_what, cond_op,
                         cond_num, cond_opt, panel):
        if world is None or not panel or panel.get("display") == "none":
            return "", "", META_STYLE

        device, field = split_pair(trig_what)
        if device and kind_of(catalog, device, field) == KIND_NUMBER:
            trig_text = preview_threshold(world, device, field, direction,
                                          threshold, device_config)[0]
        elif device:
            trig_text = f"currently {describe_reading(world, device, field)}"
        else:
            trig_text = ""

        values = {"cond_what": cond_what, "cond_op": cond_op,
                  "cond_num": cond_num, "cond_opt": cond_opt,
                  "after": None, "before": None, "cond_days": None}
        condition, _errors = _condition_from_widgets(values, catalog)
        if condition and condition.get("kind") == "device":
            cond_text, cond_style = preview_condition(world, condition,
                                                      device_config)
        elif split_pair(cond_what)[0]:
            device, field = split_pair(cond_what)
            cond_text = f"currently {describe_reading(world, device, field)}"
            cond_style = META_STYLE
        else:
            cond_text, cond_style = "", META_STYLE
        return trig_text, cond_text, cond_style
