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
from app.tabs import automations as tab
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
    ids = {getattr(n, "id", None) for n in find(layout, lambda n: True)}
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


def main():
    print("Automations UI checks")
    for test in (test_card, test_meta_line, test_banners, test_structure,
                 test_meta_callback, test_actions, test_layout):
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
