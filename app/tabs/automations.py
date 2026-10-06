"""
Automations section of the Actuators tab: list, on/off switch, and Run now.

An automation is the same kind of object as an actuator from the user's point
of view -- a thing with a state you can switch -- so it is drawn with the same
card and the same pill button, from :mod:`app.tabs.ui`.

Where the information comes from
--------------------------------
Two sources, and keeping them apart is what makes this module simple:

    config/automations.json       what the automations *are*. Read (and later
                                  written) here through an AutomationStore.

    logs/automations_status.json  what the engine has *done* -- last fired,
                                  skip reasons, and a heartbeat. Written by
                                  recorder.py, which is where the engine runs.

The heartbeat is why the status file exists at all. With the engine in another
process, a dead recorder looks exactly like "nothing happened to trigger
anything", so an enabled automation that silently never runs would be
indistinguishable from a working one. A heartbeat older than
``STALE_HEARTBEAT_SEC`` puts a warning at the top of the section.

"Run now" needs no engine: an action is a devices.json command spec, and the
webservice has its own Zigbee client, so it dispatches through exactly the same
:func:`app.util.zigbee.dispatch_specs` the engine uses.

Why the list is not re-rendered on every poll
---------------------------------------------
The cards carry buttons with pattern-matching ids. Replacing them wholesale
every two seconds would reset their ``n_clicks`` and risk a rebuild landing
between a click and its callback -- which, for a button that arms or disarms an
automation, is not an acceptable kind of glitch. So the structure is rebuilt
only when the configuration actually changes (detected by comparing a cheap
version string), and the live parts -- the "last fired" line -- are updated in
place, the same approach ``actuators.py`` takes for its buttons.
"""

import json
import logging

import pytz
from dash import ALL, Input, Output, State, ctx, dcc, html, no_update

from app.automation import schema, status as status_file
from app.automation.state import field_catalog
from app.automation.store import DEFAULT_PATH as DEFAULT_CONFIG_PATH
from app.tabs import automation_editor
from app.tabs.ui import (
    BANNER_ERROR, BANNER_HIDDEN, BANNER_WARN, BTN_ARROW, BTN_ARROW_DISABLED,
    BTN_OFF, BTN_ON, BTN_SUBTLE, CARD_STYLE, COLOR_AMBER, COLOR_MUTED,
    META_STYLE, NAME_STYLE, SECTION_NOTE_STYLE, ago,
)
from app.util.zigbee import dispatch_specs

logger = logging.getLogger(__name__)

# The engine ticks every 5 s, so nothing in the status file can be fresher
# than that: polling faster would only add HTTP requests and log lines. A click
# on a pill or on Run now refreshes immediately via autom-tick, so this
# interval only governs how quickly a fire or a skip by the engine appears.
REFRESH_MS = 5000

_EMPTY_NOTE = (
    "No automations yet. Use “+ New automation” above, or add them to "
    "config/automations.json by hand — see manual/AUTOMATIONS.md. Either way "
    "the engine picks up the change within a few seconds, without a restart."
)


# ---------------------------------------------------------------------- #
#  Rendering (pure: no Dash callbacks, no I/O -- so it is testable)      #
# ---------------------------------------------------------------------- #
def meta_line(automation, entry, local_tz=None):
    """
    The grey (or amber) line under an automation's summary.

    A skip that is more recent than the last fire wins, because it is the thing
    the user needs to know: the automation tried to run and something stopped
    it. The reason comes from the engine, which is the only party that knows.
    """
    last_fired = entry.get("last_fired")
    skipped = entry.get("last_skipped") or {}
    skipped_at = skipped.get("at")

    if skipped_at and (not last_fired or skipped_at >= last_fired):
        return (f"⚠ skipped {ago(skipped_at, local_tz)} — {skipped.get('reason', '')}",
                dict(META_STYLE, color=COLOR_AMBER))

    if last_fired:
        count = entry.get("fire_count") or 0
        times = "once" if count == 1 else f"{count} times"
        detail = entry.get("last_detail") or ""
        text = f"last fired {ago(last_fired, local_tz)} · {times}"
        if detail:
            text += f" · {detail}"
        return text, META_STYLE

    if not automation.get("enabled"):
        return "switched off", META_STYLE
    return "has not fired yet", META_STYLE


def render_card(automation, entry, device_config=None, local_tz=None,
                position=0, total=1):
    """
    One automation as a card. Mirrors the actuator cards above it.

    Args:
        position (int): index in the list, for the reorder arrows.
        total (int): how many there are, so the ends can be disabled.
    """
    auto_id = automation["id"]
    enabled = bool(automation.get("enabled"))
    text, style = meta_line(automation, entry, local_tz)

    name_style = NAME_STYLE if enabled else dict(NAME_STYLE, color=COLOR_MUTED)
    summary_style = dict(META_STYLE, color="#9a9a9a" if enabled else "#6e6e6e")

    return html.Div(
        [
            html.Div(
                [
                    html.Div(automation.get("name", auto_id), style=name_style),
                    html.Div(schema.summary(automation, device_config),
                             style=summary_style),
                    html.Div(text, id={"type": "autom-meta", "index": auto_id},
                             style=style),
                ],
                style={"flex": 1, "minWidth": 0},
            ),
            html.Div(
                [
                    html.Button(
                        "▲", id={"type": "autom-up", "index": auto_id},
                        n_clicks=0, disabled=position == 0,
                        style=BTN_ARROW if position > 0 else BTN_ARROW_DISABLED,
                        title="Move up"),
                    html.Button(
                        "▼", id={"type": "autom-down", "index": auto_id},
                        n_clicks=0, disabled=position >= total - 1,
                        style=(BTN_ARROW if position < total - 1
                               else BTN_ARROW_DISABLED),
                        title="Move down"),
                ],
                style={"display": "flex", "flexDirection": "column",
                       "gap": "2px"},
            ),
            html.Div(
                [
                    html.Button("▶ Run now",
                                id={"type": "autom-run", "index": auto_id},
                                n_clicks=0, style=BTN_SUBTLE,
                                title="Run this automation's actions now, "
                                      "ignoring its trigger and condition"),
                    html.Button("✎ Edit",
                                id={"type": "autom-edit", "index": auto_id},
                                n_clicks=0, style=BTN_SUBTLE,
                                title="Change this automation"),
                    html.Button("ON" if enabled else "OFF",
                                id={"type": "autom-toggle", "index": auto_id},
                                n_clicks=0, style=BTN_ON if enabled else BTN_OFF,
                                title="Arm or disarm this automation"),
                ],
                style={"display": "flex", "alignItems": "center", "gap": "10px"},
            ),
        ],
        style=CARD_STYLE,
    )


def render_cards(automations, status, device_config=None, local_tz=None):
    """The whole list, or a friendly note when there is nothing to show."""
    if not automations:
        return html.Div(_EMPTY_NOTE, style=dict(SECTION_NOTE_STYLE,
                                                fontStyle="italic"))
    total = len(automations)
    return [
        render_card(automation,
                    status_file.automation_status(status, automation["id"]),
                    device_config, local_tz, position=index, total=total)
        for index, automation in enumerate(automations)
    ]


def render_engine_banner(status):
    """
    Warn when the engine is not running.

    Three distinct cases, because the right thing to do differs: it has never
    reported (fresh install, or recorder.py has not been restarted since the
    automations were added), it has stopped reporting (recorder died), or all
    is well (say nothing).
    """
    if status.get("engine_alive"):
        return "", BANNER_HIDDEN
    if status.get("heartbeat") is None:
        return ("⚠ The automation engine has not reported yet. It runs inside "
                "recorder.py — restart that service if you have just added "
                "automations."), BANNER_WARN
    return (f"⚠ The automation engine stopped reporting "
            f"{ago(status.get('heartbeat'))} — is recorder.py running? "
            f"Automations are not being evaluated."), BANNER_WARN


def render_problems(status, store_errors=()):
    """
    Show configuration problems, naming which process complained.

    The engine's complaint is the one that decides what is actually armed, so
    it is listed first and labelled; the webservice's own validation is shown
    too because it is what would block a save.
    """
    lines = []
    engine_error = status.get("config_error")
    if engine_error:
        lines.append(f"The engine rejected part of config/automations.json:\n"
                     f"    {engine_error}")
    for message in store_errors or ():
        lines.append(f"This page could not load an automation:\n    {message}")
    if not lines:
        return "", BANNER_HIDDEN
    return "\n".join(lines), BANNER_ERROR


def config_version(automations):
    """
    A cheap string that changes when the *structure* of the list does.

    Used to decide whether the cards need rebuilding: everything a card shows
    except its live "last fired" line is in here.
    """
    return json.dumps([
        [a.get("id"), a.get("name"), a.get("enabled"),
         a.get("trigger"), a.get("conditions"), a.get("actions")]
        for a in automations
    ], sort_keys=True)


# ---------------------------------------------------------------------- #
#  Callback cores                                                        #
# ---------------------------------------------------------------------- #
# The Dash callbacks below are thin wrappers over these three functions. The
# split exists so the behaviour can be tested without a browser or a callback
# context: everything that decides what the user sees is an ordinary function
# of its inputs.
def build_structure(automations, errors, status, device_config=None,
                    local_tz=None, known_version=None):
    """
    Returns ``(cards, version, banner, banner_style, problems, problems_style)``.

    ``cards`` and ``version`` are :data:`dash.no_update` when the
    configuration has not changed, which is what keeps the buttons' click
    counters alive between polls.
    """
    banner, banner_style = render_engine_banner(status)
    problems, problems_style = render_problems(status, errors)
    version = config_version(automations)
    if version == known_version:
        return (no_update, no_update, banner, banner_style,
                problems, problems_style)
    cards = render_cards(automations, status, device_config, local_tz)
    return cards, version, banner, banner_style, problems, problems_style


def meta_for_ids(automations, status, auto_ids, local_tz=None):
    """Returns ``(texts, styles)`` for the given card ids, in that order."""
    by_id = {a["id"]: a for a in automations}
    texts, styles = [], []
    for auto_id in auto_ids:
        automation = by_id.get(auto_id, {"id": auto_id, "enabled": False})
        text, style = meta_line(
            automation, status_file.automation_status(status, auto_id), local_tz)
        texts.append(text)
        styles.append(style)
    return texts, styles


def run_now(automation, zigbee_client, device_config=None):
    """
    Fire an automation's actions, ignoring its trigger and condition.

    Deliberately bypasses both: the point is to check that the actions do what
    you meant while you are setting them up. This does not involve the engine
    at all -- an action is a devices.json command spec and the webservice has
    its own Zigbee client -- and the engine's own schedule is unaffected.

    Returns:
        tuple: ``(ran, message)``.
    """
    if zigbee_client is None:
        return False, "No Zigbee connection is configured."
    if not zigbee_client.connected:
        return False, "Not connected to Zigbee2MQTT — cannot send commands."
    actions = automation.get("actions") or []
    described = schema.describe_actions(actions, device_config)
    try:
        sent = dispatch_specs(zigbee_client, device_config or {}, actions,
                              source=f"Run now: automation "
                                     f"{automation.get('name')!r}")
    except Exception as e:
        logger.error(f"Run now failed for {automation.get('id')}: {e}",
                     exc_info=True)
        return False, f"Failed: {e}"
    if not sent:
        return False, f"Nothing was sent — check the targets of {described}."
    return True, (f"Ran {automation.get('name')!r}: {described} "
                  f"({sent} command(s)).")


def apply_action(store, trigger, clicked, zigbee_client=None, device_config=None):
    """
    Handle a click on a card's toggle or Run now button.

    Args:
        trigger (dict): the pattern-matching id of the clicked button.
        clicked: that button's reported ``n_clicks``. A freshly rendered button
            reports 0 or None; only a real click carries a positive count.
            Without this check, rebuilding the list could look like a click and
            arm or disarm something on its own.

    Returns:
        tuple: ``(changed, message)``. ``changed`` is False when nothing
        happened, in which case the caller leaves the UI untouched.
    """
    if not isinstance(trigger, dict) or not clicked:
        return False, None
    if store is None:
        return False, "No automation store is configured."

    auto_id = trigger.get("index")
    automation = store.get(auto_id)
    if automation is None:
        return False, f"Automation {auto_id} no longer exists."

    if trigger.get("type") == "autom-toggle":
        saved, errors = store.toggle_enabled(auto_id)
        if errors:
            logger.error(f"Could not toggle {auto_id}: {'; '.join(errors)}")
            return False, f"Could not change it: {'; '.join(errors)}"
        state = "armed" if saved.get("enabled") else "disarmed"
        logger.info(f"Automation {saved['name']!r} {state} from the webservice")
        return True, f"{saved['name']!r} {state}."

    if trigger.get("type") == "autom-run":
        ran, message = run_now(automation, zigbee_client, device_config)
        return ran, message

    if trigger.get("type") in ("autom-up", "autom-down"):
        offset = -1 if trigger["type"] == "autom-up" else 1
        moved, errors = store.move(auto_id, offset)
        if errors:
            return False, f"Could not move it: {'; '.join(errors)}"
        if moved is None:
            return False, None            # already at the end of the list
        where = "up" if offset < 0 else "down"
        return True, f"{moved['name']!r} moved {where}."

    return False, None


# ---------------------------------------------------------------------- #
#  Layout                                                                #
# ---------------------------------------------------------------------- #
def get_layout(device_config=None, store=None, status_path=None, catalog=None):
    """
    The automations section, embedded by the Actuators tab.

    Self-contained, including its own ``dcc.Interval``: the actuators layout
    returns early when no actuators are configured, and this section should
    still work in that case.

    The editor panel is part of this layout and hidden, rather than built when
    it is opened -- see :mod:`app.tabs.automation_editor` for why that matters.
    """
    del store, status_path                    # read in the callbacks, live
    catalog = catalog if catalog is not None else field_catalog(device_config)
    return html.Div(
        [
            html.Div(
                [
                    html.H4("⚙ Automations",
                            style={"margin": 0, "color": "#aaa"}),
                    html.Button("+ New automation", id="autom-new", n_clicks=0,
                                style=BTN_SUBTLE,
                                title="Create an automation"),
                ],
                style={"display": "flex", "alignItems": "center",
                       "justifyContent": "space-between", "marginTop": "2.5em",
                       "marginBottom": "0.5em"},
            ),
            html.Div(
                "Triggers fire at a moment (a time, a sensor change); a "
                "condition must hold at that moment for the actions to run. "
                "Executed by recorder.py.",
                style=SECTION_NOTE_STYLE,
            ),
            dcc.Interval(id="automations-interval", interval=REFRESH_MS,
                         n_intervals=0),
            dcc.Store(id="autom-tick", data=0),
            dcc.Store(id="autom-version", data=None),
            html.Div(id="automations-engine-status", style=BANNER_HIDDEN),
            html.Div(id="automations-problems", style=BANNER_HIDDEN),
            automation_editor.get_layout(device_config, catalog),
            html.Div(id="automations-list"),
            html.Div(id="autom-feedback", style=META_STYLE),
        ]
    )


# ---------------------------------------------------------------------- #
#  Callbacks                                                             #
# ---------------------------------------------------------------------- #
def register_automations_callbacks(app, store, device_config=None,
                                   zigbee_client=None,
                                   timezone_str="Europe/Berlin",
                                   status_path=None, catalog=None, world=None):
    """
    Wire up the section.

    Args:
        store (AutomationStore): the webservice's handle on
            config/automations.json. Writes here are picked up by the engine
            within one of its ticks, so saving is deploying.
        zigbee_client (ZigbeeClient): used only by "Run now".
        status_path (str): defaults to the engine's status file.
        catalog (dict): device fields and their kinds, for the editor.
        world (WorldState): optional, for the editor's live readouts.
    """
    local_tz = pytz.timezone(timezone_str)
    status_path = status_path or status_file.DEFAULT_PATH
    device_config = device_config or {}
    catalog = catalog if catalog is not None else field_catalog(device_config)

    automation_editor.register_editor_callbacks(
        app, store, device_config=device_config, catalog=catalog, world=world)

    def _read():
        """Current configuration and engine status, refreshed from disk."""
        if store is not None:
            store.reload_if_changed()
            automations, errors = store.snapshot(), store.errors
        else:
            automations, errors = [], [
                f"no automation store configured; expected {DEFAULT_CONFIG_PATH}"]
        return automations, errors, status_file.read_status(status_path)

    # ------------------------------------------------------------------ #
    #  Structure: rebuilt only when the configuration changes            #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output("automations-list", "children"),
        Output("autom-version", "data"),
        Output("automations-engine-status", "children"),
        Output("automations-engine-status", "style"),
        Output("automations-problems", "children"),
        Output("automations-problems", "style"),
        Input("automations-interval", "n_intervals"),
        Input("autom-tick", "data"),
        Input("autom-saved", "data"),
        State("autom-version", "data"),
    )
    def refresh_structure(_n, _tick, _saved, known_version):
        automations, errors, status = _read()
        return build_structure(automations, errors, status, device_config,
                               local_tz, known_version)

    # ------------------------------------------------------------------ #
    #  Live parts: updated in place                                      #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output({"type": "autom-meta", "index": ALL}, "children"),
        Output({"type": "autom-meta", "index": ALL}, "style"),
        Input("automations-interval", "n_intervals"),
        Input("autom-tick", "data"),
        Input("autom-saved", "data"),
    )
    def refresh_meta(_n, _tick, _saved):
        automations, _errors, status = _read()
        # Read the ids back out of the callback context rather than assuming
        # the order matches the config: Dash decides the matching order.
        keys = [output["id"]["index"] for output in ctx.outputs_list[0]]
        return meta_for_ids(automations, status, keys, local_tz)

    # ------------------------------------------------------------------ #
    #  Arm / disarm                                                      #
    # ------------------------------------------------------------------ #
    @app.callback(
        Output("autom-tick", "data"),
        Output("autom-feedback", "children"),
        Input({"type": "autom-toggle", "index": ALL}, "n_clicks"),
        Input({"type": "autom-run", "index": ALL}, "n_clicks"),
        Input({"type": "autom-up", "index": ALL}, "n_clicks"),
        Input({"type": "autom-down", "index": ALL}, "n_clicks"),
        State("autom-tick", "data"),
        prevent_initial_call=True,
    )
    def act(_toggles, _runs, _ups, _downs, tick):
        clicked = ctx.triggered[0].get("value") if ctx.triggered else None
        changed, message = apply_action(store, ctx.triggered_id, clicked,
                                        zigbee_client, device_config)
        if message is None:
            return no_update, no_update
        # Bump the tick even on a failed Run now, so the feedback line and the
        # "last fired" lines refresh immediately rather than on the next poll.
        return ((tick or 0) + 1 if changed else no_update), message
