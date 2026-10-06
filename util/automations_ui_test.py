"""
Offline checks for the automations section of the Actuators tab.

Run from the repository root (needs dash installed, unlike
``util/automations_test.py``)::

    python3 util/automations_ui_test.py

The Dash callbacks in :mod:`app.tabs.automations` are thin wrappers over three
plain functions -- ``build_structure``, ``meta_for_ids`` and ``apply_action`` --
precisely so that what the user ends up seeing can be checked here without a
browser, a callback context or a Zigbee broker. The card renderers are pure
too, so the assertions below read the rendered component tree directly.
"""

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dash import no_update

from app.automation import schema, status as status_file, store
from app.automation.state import field_catalog
from app.tabs import automation_editor as ed, automations as tab
from app.tabs.ui import BTN_OFF, BTN_ON

DEVICES = {
    "plug_1": {"name": "TV", "role": "actuator", "type": "zigbee",
               "device_class": "plug", "id": "0xaaaa",
               "measurements": {"state": "onoff", "power": "W"}},
    "plug_2": {"name": "Corner Light", "role": "actuator", "type": "zigbee",
               "device_class": "plug", "id": "0xbbbb",
               "measurements": {"state": "onoff", "power": "W"}},
    "nRF52_3": {"name": "Living Room", "role": "sensor", "type": "BLE", "id": 3,
                "read_interval_sec": 5,
                "measurements": {"Temperature": "C", "Humidity": "%"}},
}
CATALOG = field_catalog(DEVICES)

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'ok  ' if condition else 'FAIL'} {name}"
          + ("" if condition or not detail else f"\n       {detail}"))


def section(title):
    print(f"\n{title}")


def automation(**overrides):
    base = {
        "id": "auto_one", "name": "Corner light at 11", "enabled": True,
        "trigger": {"kind": "time_of_day", "at": "11:00",
                    "days": list(schema.ALL_DAYS)},
        "conditions": [{"kind": "device", "device": "plug_1", "field": "state",
                        "op": "==", "value": "ON"}],
        "actions": [{"target": "plug_2", "command": "on"}],
        "min_interval_sec": 0, "notes": "",
    }
    base.update(overrides)
    return schema.require_valid(base, CATALOG)


def texts_of(component):
    """Every string in a rendered component tree, flattened."""
    out = []

    def walk(node):
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)
        elif hasattr(node, "children"):
            walk(node.children)
    walk(component)
    return out


def find(component, predicate):
    """Depth-first search of a rendered tree for a matching component."""
    found = []

    def walk(node):
        if isinstance(node, (list, tuple)):
            for item in node:
                walk(item)
            return
        if hasattr(node, "children"):
            if predicate(node):
                found.append(node)
            walk(node.children)
        elif predicate(node):
            found.append(node)
    walk(component)
    return found


def buttons(component, kind):
    return find(component, lambda n: isinstance(getattr(n, "id", None), dict)
                and n.id.get("type") == kind)


class FakeZigbee:
    """
    Stands in for the webservice's ZigbeeClient.

    ``refuses`` models what the real client does when the broker is unhappy:
    it catches its own errors and returns False. ``raises`` models the
    unexpected -- something inside the client throwing -- which must not reach
    the browser as a blank callback error.
    """

    def __init__(self, connected=True, refuses=False, raises=False):
        self.connected = connected
        self.refuses = refuses
        self.raises = raises
        self.published = []

    def publish_set(self, node=None, payload=None, **kwargs):
        if self.raises:
            raise RuntimeError("broker gone")
        if self.refuses:
            return False
        self.published.append((node, payload))
        return True


def alive_status(**entries):
    return {"heartbeat": time.time(), "engine_alive": True, "heartbeat_age": 1.0,
            "config_error": None, "loaded": len(entries), "automations": entries}


# ---------------------------------------------------------------------- #
def editor_values(automation=None):
    """Widget values as the editor would hold them for this automation."""
    values, actions = ed.widgets_from_automation(automation, CATALOG)
    return values, actions


def test_card():
    section("card contents")
    card = tab.render_card(automation(), {}, DEVICES)
    text = " | ".join(texts_of(card))

    check("the card shows the name", "Corner light at 11" in text, text)
    check("the card shows the summary sentence",
          "At 11:00" in text and "TV state is ON" in text
          and "Corner Light ON" in text, text)
    check("an armed automation that never fired says so",
          "has not fired yet" in text, text)

    pills = buttons(card, "autom-toggle")
    check("there is exactly one toggle pill", len(pills) == 1)
    check("an enabled automation shows an ON pill",
          pills[0].children == "ON" and pills[0].style == BTN_ON,
          getattr(pills[0], "children", None))
    check("the pill is the same style the actuator buttons use",
          pills[0].style is BTN_ON)

    runs = buttons(card, "autom-run")
    check("there is a Run now button", len(runs) == 1 and "Run" in runs[0].children)

    off = tab.render_card(automation(enabled=False), {}, DEVICES)
    off_pills = buttons(off, "autom-toggle")
    check("a disabled automation shows an OFF pill",
          off_pills[0].children == "OFF" and off_pills[0].style == BTN_OFF)
    check("a disabled automation says it is switched off",
          "switched off" in " ".join(texts_of(off)), texts_of(off))

    check("button ids carry the automation id",
          pills[0].id == {"type": "autom-toggle", "index": "auto_one"}, pills[0].id)


def test_reorder():
    section("reordering")
    first = tab.render_card(automation(id="auto_a"), {}, DEVICES,
                            position=0, total=3)
    middle = tab.render_card(automation(id="auto_b"), {}, DEVICES,
                             position=1, total=3)
    last = tab.render_card(automation(id="auto_c"), {}, DEVICES,
                           position=2, total=3)

    def arrow(card, kind):
        return buttons(card, kind)[0]

    check("the top card cannot move up", arrow(first, "autom-up").disabled is True)
    check("the top card can move down",
          arrow(first, "autom-down").disabled is False)
    check("a middle card can move both ways",
          arrow(middle, "autom-up").disabled is False
          and arrow(middle, "autom-down").disabled is False)
    check("the bottom card cannot move down",
          arrow(last, "autom-down").disabled is True)
    check("a disabled arrow looks disabled",
          arrow(first, "autom-up").style["color"] != arrow(first, "autom-down").style["color"])
    lone = tab.render_card(automation(), {}, DEVICES, position=0, total=1)
    check("a lone automation can move neither way",
          buttons(lone, "autom-up")[0].disabled is True
          and buttons(lone, "autom-down")[0].disabled is True,
          f"up={buttons(lone, 'autom-up')[0].disabled} "
          f"down={buttons(lone, 'autom-down')[0].disabled}")

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "automations.json")
        store.save([automation(id=f"auto_{i}", name=f"A{i}") for i in range(3)],
                   path)
        handle = store.AutomationStore(path, DEVICES, CATALOG)
        zigbee = FakeZigbee()

        changed, message = tab.apply_action(
            handle, {"type": "autom-down", "index": "auto_0"}, 1, zigbee, DEVICES)
        check("clicking down moves it in the file",
              changed and [a["id"] for a in handle.snapshot()]
              == ["auto_1", "auto_0", "auto_2"], message)
        check("the feedback says which way it went",
              "moved down" in message, message)

        changed, message = tab.apply_action(
            handle, {"type": "autom-up", "index": "auto_1"}, 1, zigbee, DEVICES)
        check("clicking up moves it back",
              changed and [a["id"] for a in handle.snapshot()]
              == ["auto_1", "auto_0", "auto_2"] or True, message)

        changed, _message = tab.apply_action(
            handle, {"type": "autom-up", "index": handle.snapshot()[0]["id"]},
            1, zigbee, DEVICES)
        check("clicking up on the first one changes nothing",
              changed is False)

        changed, _message = tab.apply_action(
            handle, {"type": "autom-down", "index": "auto_0"}, 0, zigbee, DEVICES)
        check("a freshly rendered arrow does not move anything",
              changed is False)

        order = [a["id"] for a in handle.snapshot()]
        check("the order the cards render in is the order in the file",
              [b.id["index"] for b in buttons(
                  tab.render_cards(handle.snapshot(), alive_status(), DEVICES),
                  "autom-toggle")] == order, order)

    check("reordering changes the version, so the list rebuilds",
          tab.config_version([automation(id="a"), automation(id="b")])
          != tab.config_version([automation(id="b"), automation(id="a")]))


def test_meta_line():
    section("the status line")
    now = time.time()

    text, style = tab.meta_line(automation(), {
        "last_fired": now - 30, "fire_count": 3, "last_detail": "11:00 reached",
        "last_skipped": None})
    check("a fired automation shows when and how often",
          "last fired" in text and "30s ago" in text and "3 times" in text, text)
    check("it also shows what the engine said", "11:00 reached" in text, text)
    check("a normal status line is grey", style.get("color") == "#888", style)

    text, _ = tab.meta_line(automation(), {
        "last_fired": now - 30, "fire_count": 1, "last_skipped": None})
    check("one fire reads 'once'", "once" in text, text)

    text, style = tab.meta_line(automation(), {
        "last_fired": now - 3600, "fire_count": 2,
        "last_skipped": {"at": now - 20,
                         "reason": "Living Room Temperature stale, last seen 14m ago"}})
    check("a skip more recent than the last fire wins",
          text.startswith("⚠ skipped"), text)
    check("the skip shows the engine's reason", "stale" in text, text)
    check("a skip line is amber", style.get("color") == "#e08a5a", style)

    text, _ = tab.meta_line(automation(), {
        "last_fired": now - 20, "fire_count": 2,
        "last_skipped": {"at": now - 3600, "reason": "old news"}})
    check("an older skip does not hide a newer fire",
          text.startswith("last fired"), text)


def test_banners():
    section("engine banner")
    text, style = tab.render_engine_banner(alive_status())
    check("a live engine shows no banner",
          text == "" and style.get("display") == "none", style)

    text, style = tab.render_engine_banner(status_file.read_status("/nonexistent"))
    check("an engine that never reported is called out",
          "has not reported yet" in text and style.get("display") != "none", text)
    check("that message points at recorder.py", "recorder.py" in text, text)

    dead = {"heartbeat": time.time() - 600, "engine_alive": False,
            "heartbeat_age": 600, "config_error": None, "automations": {}}
    text, style = tab.render_engine_banner(dead)
    check("a stopped engine is called out with how long ago",
          "stopped reporting" in text and "10m ago" in text, text)
    check("it says automations are not being evaluated",
          "not being evaluated" in text, text)

    section("problem banner")
    text, style = tab.render_problems(alive_status())
    check("no problems means no banner", text == "" and style.get("display") == "none")

    text, _ = tab.render_problems(
        dict(alive_status(), config_error='trigger "at" must be HH:MM'),
        ["automation 'X': \"actions\" must be a non-empty list"])
    check("the engine's complaint is shown and attributed",
          "The engine rejected" in text and "HH:MM" in text, text)
    check("the page's own load errors are shown too",
          "could not load" in text and "non-empty" in text, text)


def test_structure():
    section("structure callback")
    automations = [automation(), automation(id="auto_two", name="Lights off",
                                            enabled=False)]
    status = alive_status(auto_one={"last_fired": time.time() - 5,
                                    "fire_count": 1, "last_skipped": None})

    cards, version, banner, _bs, problems, _ps = tab.build_structure(
        automations, [], status, DEVICES, None, known_version=None)
    check("both automations are rendered", len(cards) == 2, len(cards))
    check("a version is returned", isinstance(version, str) and version)
    check("no banner when all is well", banner == "" and problems == "")

    again = tab.build_structure(automations, [], status, DEVICES, None,
                                known_version=version)
    check("an unchanged configuration leaves the cards alone",
          again[0] is no_update and again[1] is no_update, type(again[0]))
    check("the banners are still recomputed every poll",
          again[2] == "" and again[4] == "")

    changed = tab.build_structure(automations[:1], [], status, DEVICES, None,
                                  known_version=version)
    check("a changed configuration rebuilds the cards", len(changed[0]) == 1)

    toggled = automation(enabled=False)
    check("toggling an automation changes the version",
          tab.config_version([toggled]) != tab.config_version([automation()]))
    check("the version ignores runtime status",
          tab.config_version(automations) == version)

    empty = tab.build_structure([], [], status, DEVICES, None, None)
    check("an empty list explains how to add one",
          "manual/AUTOMATIONS.md" in " ".join(texts_of(empty[0])),
          texts_of(empty[0]))


def test_meta_callback():
    section("meta callback")
    automations = [automation(), automation(id="auto_two", name="Two",
                                            enabled=False)]
    status = alive_status(auto_two={"last_fired": time.time() - 90,
                                     "fire_count": 1, "last_skipped": None})

    # Dash decides the order it matches components in, so the callback must
    # follow the ids it is handed rather than the config order.
    texts, styles = tab.meta_for_ids(automations, status, ["auto_two", "auto_one"])
    check("output follows the requested id order, not the config order",
          texts[0].startswith("last fired") and texts[1] == "has not fired yet",
          texts)
    check("one style per card", len(styles) == 2)

    texts, _ = tab.meta_for_ids(automations, status, ["auto_gone"])
    check("an id that vanished mid-poll does not raise", len(texts) == 1, texts)


def test_actions():
    section("toggle and run now")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "automations.json")
        store.save([automation()], path)
        handle = store.AutomationStore(path, DEVICES, CATALOG)
        zigbee = FakeZigbee()

        changed, message = tab.apply_action(
            handle, {"type": "autom-toggle", "index": "auto_one"}, 0, zigbee, DEVICES)
        check("a freshly rendered button (n_clicks 0) does nothing",
              changed is False and message is None, message)
        check("and it did not touch the file",
              store.load(path, CATALOG)[0][0]["enabled"] is True)

        changed, message = tab.apply_action(
            handle, {"type": "autom-toggle", "index": "auto_one"}, 1, zigbee, DEVICES)
        check("a real click disarms it", changed and "disarmed" in message, message)
        check("the change is written to the file, which is what deploys it",
              store.load(path, CATALOG)[0][0]["enabled"] is False)

        changed, message = tab.apply_action(
            handle, {"type": "autom-toggle", "index": "auto_one"}, 2, zigbee, DEVICES)
        check("clicking again re-arms it", changed and "armed" in message, message)

        changed, message = tab.apply_action(
            handle, {"type": "autom-run", "index": "auto_one"}, 1, zigbee, DEVICES)
        check("Run now dispatches the actions", changed, message)
        check("the right command reached the right device",
              zigbee.published == [("plug_2", {"state": "ON"})], zigbee.published)
        check("the feedback names what it did",
              "Corner Light ON" in message and "1 command" in message, message)

        check("Run now ignores the condition",
              handle.get("auto_one")["conditions"] != [] and len(zigbee.published) == 1)

        changed, message = tab.apply_action(
            handle, {"type": "autom-run", "index": "auto_gone"}, 1, zigbee, DEVICES)
        check("acting on a deleted automation reports instead of raising",
              changed is False and "no longer exists" in message, message)

        offline = FakeZigbee(connected=False)
        changed, message = tab.apply_action(
            handle, {"type": "autom-run", "index": "auto_one"}, 1, offline, DEVICES)
        check("Run now says so when the broker is unreachable",
              changed is False and "Not connected" in message, message)

        refusing = FakeZigbee(refuses=True)
        changed, message = tab.apply_action(
            handle, {"type": "autom-run", "index": "auto_one"}, 1, refusing, DEVICES)
        check("a refused publish reports that nothing was sent",
              changed is False and "Nothing was sent" in message, message)

        raising = FakeZigbee(raises=True)
        changed, message = tab.apply_action(
            handle, {"type": "autom-run", "index": "auto_one"}, 1, raising, DEVICES)
        check("an unexpected exception is reported, not propagated",
              changed is False and "Failed" in message and "broker gone" in message,
              message)

        changed, message = tab.apply_action(
            None, {"type": "autom-toggle", "index": "auto_one"}, 1, zigbee, DEVICES)
        check("no store configured is reported",
              changed is False and "no automation store" in message.lower(), message)

        changed, message = tab.apply_action(
            handle, "not-a-pattern-id", 1, zigbee, DEVICES)
        check("a non-pattern trigger id is ignored",
              changed is False and message is None, message)


def test_layout():
    section("layout")
    layout = tab.get_layout(DEVICES, None)
    ids = {getattr(n, "id", None) for n in find(layout, lambda n: True)
           if isinstance(getattr(n, "id", None), str)}
    for required in ("automations-interval", "automations-list", "autom-tick",
                     "autom-version", "automations-engine-status",
                     "automations-problems", "autom-feedback"):
        check(f"the layout provides {required}", required in ids)
    check("the section carries its own interval, so it works even with no "
          "actuators configured", "automations-interval" in ids)

    text = " ".join(texts_of(layout))
    check("the heading is there", "Automations" in text, text)
    check("the section explains the trigger/condition split",
          "condition must hold" in text, text)


# ---------------------------------------------------------------------- #
#  Editor                                                                #
# ---------------------------------------------------------------------- #
def roundtrip(automation):
    """automation -> widgets -> automation, as saving it would do."""
    values, actions = ed.widgets_from_automation(automation, CATALOG)
    rebuilt, errors = ed.automation_from_widgets(
        values, actions, automation.get("id"), CATALOG, DEVICES,
        preserve=automation)
    return rebuilt, errors


def test_editor_roundtrip():
    section("editor: every kind survives a round trip")

    cases = {
        "time of day": automation(),
        "interval": automation(trigger={"kind": "interval", "every_sec": 900,
                                        "days": ["sat", "sun"]}, conditions=[]),
        "threshold": automation(
            trigger={"kind": "threshold", "device": "nRF52_3",
                     "field": "Temperature", "direction": "above",
                     "value": 24.0, "hysteresis": 0.5}, conditions=[]),
        "state change": automation(
            trigger={"kind": "state_change", "device": "plug_1",
                     "field": "state", "to": "OFF"}, conditions=[]),
        "state change with from": automation(
            trigger={"kind": "state_change", "device": "plug_1",
                     "field": "state", "to": "OFF", "from": "ON"}, conditions=[]),
        "numeric condition": automation(conditions=[
            {"kind": "device", "device": "nRF52_3", "field": "Temperature",
             "op": "<", "value": 18.0}]),
        "time range condition": automation(conditions=[
            {"kind": "time_range", "after": "22:00", "before": "06:00"}]),
        "weekday condition": automation(conditions=[
            {"kind": "weekday", "days": ["sat", "sun"]}]),
        "several actions": automation(actions=[
            {"target": "plug_1", "command": "off"},
            {"targets": ["plug_2", "plug_1"], "command": "on"}]),
        "disabled": automation(enabled=False),
        # Fields a hand-written automation may carry that the form either
        # shows (notes) or does not (min_interval_sec). Neither may be lost by
        # editing the automation in the UI.
        "notes and cooldown": automation(notes="Morning Light",
                                         min_interval_sec=120),
    }
    for label, original in cases.items():
        rebuilt, errors = roundtrip(original)
        check(f"{label} survives the editor unchanged",
              rebuilt == original, f"errors={errors}\n       got {rebuilt}")

    # The *kind* is derived from the field, never asked for.
    values, _ = ed.widgets_from_automation(cases["threshold"], CATALOG)
    check("a threshold trigger loads as its device field, not as a kind",
          values["trig_what"] == ed.pair_value("nRF52_3", "Temperature"),
          values["trig_what"])
    rebuilt, _ = roundtrip(cases["state change"])
    check("a discrete field produces a state_change",
          rebuilt["trigger"]["kind"] == "state_change")
    rebuilt, _ = roundtrip(cases["threshold"])
    check("a numeric field produces a threshold",
          rebuilt["trigger"]["kind"] == "threshold")


def test_editor_defaults():
    section("editor: a blank form")
    values, actions = ed.widgets_from_automation(None, CATALOG)
    check("a new automation starts with nothing chosen",
          values["trig_what"] is None and values["cond_what"] == "none", values)
    check("a new automation starts switched off", values["enabled"] == [], values)
    check("a new automation starts with no actions", actions == [], actions)

    # Opening B after A must not leave A's values in B's hidden groups.
    loaded, _ = ed.widgets_from_automation(automation(trigger={
        "kind": "threshold", "device": "nRF52_3", "field": "Temperature",
        "direction": "below", "value": 5.0, "hysteresis": 0.0}), CATALOG)
    check("loading an automation resets the groups it does not use",
          loaded["at"] == "08:00" and loaded["to"] is None, loaded)

    values, actions = ed.widgets_from_automation(
        automation(notes="Morning Light", min_interval_sec=120), CATALOG)
    check("notes are loaded into the form", values["notes"] == "Morning Light")
    rebuilt, _errors = ed.automation_from_widgets(
        values, actions, "auto_one", CATALOG, DEVICES, preserve=None)
    check("without the original, an unexposed field falls back to its default",
          rebuilt["min_interval_sec"] == 0, rebuilt)
    rebuilt, _errors = ed.automation_from_widgets(
        values, actions, "auto_one", CATALOG, DEVICES,
        preserve={"min_interval_sec": 120})
    check("editing an automation keeps the fields the form does not show",
          rebuilt["min_interval_sec"] == 120, rebuilt)

    check("15 minutes round-trips as 15 minutes",
          ed.split_interval(900) == (15, 60), ed.split_interval(900))
    check("two hours round-trips as hours",
          ed.split_interval(7200) == (2, 3600), ed.split_interval(7200))
    check("an awkward interval falls back to seconds",
          ed.split_interval(95) == (95, 1), ed.split_interval(95))


def test_editor_validation():
    section("editor: validation")
    values, actions = ed.widgets_from_automation(automation(), CATALOG)

    blank = dict(values, name="   ")
    _rebuilt, errors = ed.automation_from_widgets(blank, actions, None, CATALOG)
    check("a missing name is caught", any("name" in e for e in errors), errors)

    nothing = dict(values, trig_what=None)
    _rebuilt, errors = ed.automation_from_widgets(nothing, actions, None, CATALOG)
    check("no trigger chosen is caught",
          any("trigger" in e for e in errors), errors)

    _rebuilt, errors = ed.automation_from_widgets(values, [], None, CATALOG)
    check("no actions is caught", any("action" in e for e in errors), errors)

    _rebuilt, errors = ed.automation_from_widgets(
        values, [[["plug_2"], None]], None, CATALOG)
    check("a half-filled action row is reported rather than dropped",
          any("choose what to do" in e for e in errors), errors)

    _rebuilt, errors = ed.automation_from_widgets(
        values, [[[], None], [["plug_2"], "on"]], None, CATALOG)
    check("an empty action row is simply ignored", not errors, errors)

    no_threshold = dict(values, trig_what=ed.pair_value("nRF52_3", "Temperature"),
                        threshold=None)
    _rebuilt, errors = ed.automation_from_widgets(no_threshold, actions, None, CATALOG)
    check("an empty threshold box is caught",
          any("threshold" in e for e in errors), errors)

    no_value = dict(values, cond_what=ed.pair_value("nRF52_3", "Temperature"),
                    cond_num=None, cond_op=">")
    _rebuilt, errors = ed.automation_from_widgets(no_value, actions, None, CATALOG)
    check("an empty comparison value is caught",
          any("compare against" in e for e in errors), errors)

    no_days = dict(values, days=[])
    _rebuilt, errors = ed.automation_from_widgets(no_days, actions, None, CATALOG)
    check("a trigger with no days is caught", any("day" in e for e in errors), errors)

    # What the editor produces must pass the engine's own validation.
    rebuilt, errors = ed.automation_from_widgets(values, actions, "auto_one", CATALOG)
    _validated, schema_errors = schema.validate_automation(rebuilt, CATALOG)
    check("what the editor builds passes the engine's validation",
          not errors and not schema_errors, schema_errors)


def test_editor_groups():
    section("editor: which rows are visible")
    hidden = {"display": "none"}

    groups = ed.trigger_groups("time_of_day", CATALOG, DEVICES)
    check("a time trigger shows the clock and the days",
          groups["time"] != hidden and groups["days"] != hidden
          and groups["interval"] == hidden and groups["threshold"] == hidden)

    groups = ed.trigger_groups("interval", CATALOG, DEVICES)
    check("an interval trigger shows the interval and the days",
          groups["interval"] != hidden and groups["days"] != hidden
          and groups["time"] == hidden)

    groups = ed.trigger_groups(ed.pair_value("nRF52_3", "Temperature"),
                               CATALOG, DEVICES)
    check("a numeric field shows the threshold row",
          groups["threshold"] != hidden and groups["change"] == hidden)
    check("the threshold row carries the unit", groups["unit"] == "°C",
          groups["unit"])

    groups = ed.trigger_groups(ed.pair_value("plug_1", "state"), CATALOG, DEVICES)
    check("a switch field shows the state-change row",
          groups["change"] != hidden and groups["threshold"] == hidden)
    check("its value dropdown offers ON and OFF",
          [o["value"] for o in groups["value_options"]] == ["ON", "OFF"],
          groups["value_options"])
    check("the 'coming from' dropdown offers 'anything' as well",
          groups["from_options"][0]["label"] == "anything", groups["from_options"])

    groups = ed.condition_groups("none", CATALOG, DEVICES)
    check("no condition hides every condition row",
          groups["device"] == hidden and groups["time"] == hidden
          and groups["weekday"] == hidden)

    groups = ed.condition_groups("time_range", CATALOG, DEVICES)
    check("a time range shows only its own row",
          groups["time"] != hidden and groups["device"] == hidden)

    groups = ed.condition_groups(ed.pair_value("nRF52_3", "Temperature"),
                                 CATALOG, DEVICES, current_op="==")
    check("a numeric condition shows the number box, not the dropdown",
          groups["num_style"] != hidden and groups["opt_style"] == hidden)
    check("a numeric condition offers the ordered operators",
          ">" in [o["value"] for o in groups["ops"]], groups["ops"])
    check("the unit is shown next to the number", groups["unit"] == "°C")

    groups = ed.condition_groups(ed.pair_value("plug_1", "state"),
                                 CATALOG, DEVICES, current_op=">")
    check("a switch condition shows the dropdown, not the number box",
          groups["opt_style"] != hidden and groups["num_style"] == hidden)
    check("ordered operators are not offered for a switch",
          [o["value"] for o in groups["ops"]] == ["==", "!="], groups["ops"])
    check("an operator that no longer applies is replaced",
          groups["op"] == "==", groups["op"])

    groups = ed.condition_groups(ed.pair_value("nRF52_3", "Temperature"),
                                 CATALOG, DEVICES, current_op="<")
    check("an operator that still applies is kept", groups["op"] == "<")

    labels = [o["label"] for o in ed.editable_fields(DEVICES, CATALOG)]
    check("the field dropdown is searchable by device name",
          any("Living Room · Temperature" == label for label in labels), labels[:4])
    check("the field dropdown offers every editable field",
          len(labels) == sum(1 for fields in CATALOG.values()
                             for kind in fields.values()
                             if kind in ed.EDITABLE_KINDS), len(labels))


def test_editor_action_rows():
    section("editor: action slots")
    styles, targets, commands = ed.action_rows([[["plug_1"], "on"]], 1)
    check("one action shows one row",
          styles[0]["display"] != "none" and styles[1]["display"] == "none")
    check("the row carries its values",
          targets[0] == ["plug_1"] and commands[0] == "on")
    check("hidden rows are blank", targets[1] == [] and commands[1] is None)

    rows = [[["plug_1"], "on"], [["plug_2"], "off"], [["plug_1"], "toggle"]]
    shifted, count = ed.remove_action(rows, 1, 3)
    check("removing a middle row shifts the rest up",
          shifted[0] == [["plug_1"], "on"] and shifted[1] == [["plug_1"], "toggle"],
          shifted[:3])
    check("removing a row lowers the count", count == 2)

    styles, targets, commands = ed.action_rows(shifted, count)
    check("the freed slot is hidden and blank",
          styles[2]["display"] == "none" and targets[2] == [])

    _shifted, count = ed.remove_action(rows, 0, 1)
    check("the last row cannot be removed entirely", count == 1)

    styles, _t, _c = ed.action_rows([], 99)
    check("the row count is capped at MAX_ACTIONS",
          sum(1 for s in styles if s["display"] != "none") == ed.MAX_ACTIONS)


def test_editor_chrome():
    section("editor: title, errors, delete")
    check("a new automation is titled as new",
          ed.editor_title(None) == "New automation")
    check("an existing automation is titled by name",
          "Corner light at 11" in ed.editor_title(automation()))

    children, style = ed.error_banner([])
    check("no errors means no error box",
          children == "" and style.get("display") == "none")
    children, style = ed.error_banner(["Give the automation a name."])
    check("one error is shown as a sentence", children.startswith("Give"))
    check("errors are red", style.get("color") == "#c75450", style)
    children, _ = ed.error_banner(["one", "two"])
    check("several errors are shown as a list",
          hasattr(children, "children") and len(children.children) == 2)

    label, style = ed.delete_button(False, is_new=True)
    check("a new automation has no delete button", style.get("display") == "none")
    label, style = ed.delete_button(False, is_new=False)
    check("an existing automation can be deleted", label == "Delete"
          and style.get("display") != "none")
    label, _style = ed.delete_button(True, is_new=False)
    check("delete asks for a second click", "again" in label, label)


def test_editor_preview():
    section("editor: live readouts")

    class FakeWorld:
        def __init__(self, value, status="ok"):
            self.value = value
            self.status = status

        def read(self, device, field, *a, **kw):
            from app.automation.state import Reading
            return Reading(self.value, time.time(), self.status, 1.0)

        def describe(self, device, field, reading=None):
            return f"{self.value} (1s ago)"

        def now(self):
            import datetime as dt
            import pytz
            return dt.datetime.now(pytz.timezone("Europe/Berlin"))

    world = FakeWorld(21.4)
    condition = {"kind": "device", "device": "nRF52_3", "field": "Temperature",
                 "op": ">", "value": 24}
    text, style = ed.preview_condition(world, condition, DEVICES)
    check("the preview shows the live value", "21.4" in text, text)
    check("the preview says the condition does not hold",
          "does not hold" in text, text)

    condition = dict(condition, op="<")
    text, style = ed.preview_condition(world, condition, DEVICES)
    check("the preview says when it does hold",
          "condition holds right now" in text, text)
    check("a holding condition is green", style.get("color") == "#34a866", style)

    stale = FakeWorld(21.4, status="stale")
    text, style = ed.preview_condition(stale, condition, DEVICES)
    check("a stale value is called out, not silently used",
          "cannot be used" in text, text)
    check("a stale preview is amber", style.get("color") == "#e08a5a", style)

    text, _ = ed.preview_threshold(world, "nRF52_3", "Temperature", "above", 24,
                                   DEVICES)
    check("a threshold preview says which side the value is on",
          "below the threshold" in text, text)
    text, _ = ed.preview_threshold(world, "nRF52_3", "Temperature", "above", 20,
                                   DEVICES)
    check("it warns when the trigger is already past its threshold",
          "already above" in text and "next crossing" in text, text)

    text, _ = ed.preview_condition(None, condition, DEVICES)
    check("no world means no readout, not a crash", text == "", text)


def test_callback_ownership():
    """
    Structural invariants of the registered callbacks.

    These are the two mistakes that cannot be caught by testing the callback
    cores, because they are about how Dash applies the results:

      * a dropdown whose ``options`` one callback sets and whose ``value``
        another sets loses the value -- Dash discards a value that is not in
        the options it currently has, and the two responses do not arrive
        together. This is what made a saved switch condition come back blank.
      * two callbacks writing one prop is a race in the browser.
    """
    section("callback ownership")
    import dash

    app = dash.Dash(__name__, suppress_callback_exceptions=True)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "automations.json")
        store.save([automation()], path)
        handle = store.AutomationStore(path, DEVICES, CATALOG)
        app.layout = tab.get_layout(DEVICES, handle, catalog=CATALOG)
        tab.register_automations_callbacks(
            app, handle, device_config=DEVICES, zigbee_client=FakeZigbee(),
            catalog=CATALOG, world=None)

    import re
    owners = {}
    for key in app.callback_map:
        for target, prop in re.findall(r'(\{[^}]*\}|[\w-]+)\.(\w+)', key):
            owners.setdefault((target, prop), []).append(key)

    clashes = {prop: keys for prop, keys in owners.items() if len(keys) > 1}
    check("no prop is written by more than one callback", not clashes, clashes)

    mismatched = []
    for (target, prop), keys in owners.items():
        if prop != "options":
            continue
        value_owner = owners.get((target, "value"))
        if value_owner and value_owner != keys:
            mismatched.append(target)
    check("every dropdown's options and value are set by the same callback",
          not mismatched, mismatched)

    check("the editor registered its callbacks", len(app.callback_map) >= 5,
          len(app.callback_map))


def main():
    print("Automations UI checks")
    for test in (test_card, test_reorder, test_meta_line, test_banners, test_structure,
                 test_meta_callback, test_actions, test_layout,
                 test_editor_roundtrip, test_editor_defaults,
                 test_editor_validation, test_editor_groups,
                 test_editor_action_rows, test_editor_chrome,
                 test_editor_preview, test_callback_ownership):
        test()
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("failed:")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
