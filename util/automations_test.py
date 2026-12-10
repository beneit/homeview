"""
Offline checks for the automation engine.

Run from the repository root::

    python3 util/automations_test.py

No MQTT broker, no InfluxDB, no hardware and no devices.json: the engine takes
its value source and its action dispatcher as arguments precisely so that both
can be faked here. What is being tested is the part that is easy to get subtly
wrong and hard to notice in a house -- edge detection, restart behaviour,
missed time windows, hysteresis, and the fail-safe handling of stale values.

The fake clock drives :meth:`WorldState.now`, which is what every time-of-day
decision uses. Value *ages* are still measured against the real clock, so tests
set them explicitly (``set(..., age=3600)``) rather than by advancing the fake
one.
"""

import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import time

from app.automation import schema, status as status_file, store
from app.automation.engine import AutomationEngine, evaluate_conditions
from app.automation.engine import evaluate_condition
from app.automation.state import WorldState, field_catalog
from app.devices import Devices
from app.devices.commands import spec_command

# ---------------------------------------------------------------------- #
#  Fixtures                                                              #
# ---------------------------------------------------------------------- #
DEVICES = {
    "plug_1": {
        "name": "TV", "role": "actuator", "type": "zigbee", "device_class": "plug",
        "id": "0xaaaa", "measurements": {"state_on": "onoff", "power": "W"},
    },
    "plug_2": {
        "name": "Corner Light", "role": "actuator", "type": "zigbee",
        "device_class": "plug", "id": "0xbbbb",
        "measurements": {"state_on": "onoff", "power": "W"},
    },
    "nRF52_3": {
        "name": "Living Room", "role": "sensor", "type": "BLE", "id": "D1:A2:B3:C4:D5:E6",
        "read_interval_sec": 5,
        "measurements": {"Temperature": "C", "Humidity": "%RH"},
    },
    "aqara_door_1": {
        "name": "Living Room Window", "role": "sensor", "type": "zigbee",
        "device_class": "contact", "id": "0xcccc",
        "measurements": {"contact": "bool", "battery": "%"},
    },
}
CATALOG = field_catalog(DEVICES)
MONDAY_1059 = datetime(2026, 10, 5, 10, 59, 0)


class FakeWorld(WorldState):
    """WorldState with a settable clock and directly injected values."""

    def __init__(self, start=MONDAY_1059):
        super().__init__(DEVICES, zigbee_client=None, timezone="Europe/Berlin")
        self._clock = self.tz.localize(start)

    def now(self):
        return self._clock

    def advance(self, seconds):
        self._clock += timedelta(seconds=seconds)

    def set(self, node, field, value, age=0.0):
        self.update(node, {field: value}, timestamp=time.time() - age)


class FakeStatus:
    """Records what the engine reported, instead of writing a file."""

    def __init__(self):
        self.fires, self.skips, self.config_errors = [], [], []
        self.loaded = None

    def record_fire(self, auto_id, detail="", timestamp=None):
        self.fires.append((auto_id, detail))

    def record_skip(self, auto_id, reason, timestamp=None):
        self.skips.append((auto_id, reason))

    def set_config_error(self, message):
        self.config_errors.append(message)

    def set_loaded(self, count, known_ids=None):
        self.loaded = count

    def heartbeat(self):
        pass


class FakeDispatcher:
    """Stands in for the Zigbee client; records the specs it was handed."""

    def __init__(self):
        self.calls = []

    def __call__(self, specs, source=""):
        self.calls.append((list(specs), source))
        return sum(len(spec.get("targets", [spec.get("target")])) for spec in specs)

    @property
    def count(self):
        return len(self.calls)

    def reset(self):
        self.calls = []


def automation(**overrides):
    base = {
        "id": "auto_test",
        "name": "Test",
        "enabled": True,
        "trigger": {"kind": "time_of_day", "at": "11:00", "days": list(schema.ALL_DAYS)},
        "conditions": [],
        "actions": [{"target": "plug_2", "command": "on"}],
        "min_interval_sec": 0,
        "notes": "",
    }
    base.update(overrides)
    return base


def build(tmpdir, automations, world=None, grace=300.0):
    """Write a document and return (engine, dispatcher, status, world, path)."""
    path = os.path.join(tmpdir, "automations.json")
    store.save([schema.require_valid(a, CATALOG) for a in automations], path)
    world = world or FakeWorld()
    dispatcher, status = FakeDispatcher(), FakeStatus()
    engine = AutomationEngine(world, dispatcher, path=path, status=status,
                              device_config=DEVICES, grace_sec=grace)
    engine.catalog = CATALOG
    return engine, dispatcher, status, world, path


# ---------------------------------------------------------------------- #
#  Tiny harness                                                          #
# ---------------------------------------------------------------------- #
RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "ok  " if condition else "FAIL"
    line = f"  {mark} {name}"
    if not condition and detail:
        line += f"\n       {detail}"
    print(line)


def section(title):
    print(f"\n{title}")


# ---------------------------------------------------------------------- #
#  Schema                                                                #
# ---------------------------------------------------------------------- #
def test_schema():
    section("schema")

    good, errors = schema.validate_automation(automation(), CATALOG)
    check("a well-formed automation validates", good is not None and not errors, errors)

    _, errors = schema.validate_automation(
        automation(trigger={"kind": "time_of_day", "at": "25:00", "days": ["mon"]}),
        CATALOG)
    check("an impossible clock time is rejected", any("HH:MM" in e for e in errors), errors)

    _, errors = schema.validate_automation(
        automation(actions=[{"target": "no_such_plug", "command": "on"}]), CATALOG)
    check("an unknown action target is rejected",
          any("unknown device" in e for e in errors), errors)

    _, errors = schema.validate_automation(
        automation(trigger={"kind": "state_change", "device": "nRF52_3",
                            "field": "Temperature", "to": 21}), CATALOG)
    check("state_change on a numeric field suggests threshold",
          any("threshold" in e for e in errors), errors)

    _, errors = schema.validate_automation(
        automation(conditions=[{"kind": "device", "device": "plug_1",
                                "field": "state_on", "op": ">", "value": 1}]), CATALOG)
    check("ordered comparison on a switch field is rejected",
          any("use == or !=" in e for e in errors), errors)

    _, errors = schema.validate_automation(automation(actions=[]), CATALOG)
    check("an automation with no actions is rejected",
          any("non-empty" in e for e in errors), errors)

    _, errors = schema.validate_automation(
        automation(conditions=[{"kind": "device", "device": "nRF52_3",
                                "field": "temperature", "op": ">", "value": 24}]),
        CATALOG)
    check("field names resolve case-insensitively", not errors, errors)

    normalised, _ = schema.validate_automation(
        automation(trigger={"kind": "threshold", "device": "nRF52_3",
                            "field": "Temperature", "direction": "above",
                            "value": 24, "hysteresis": 0.5}), CATALOG)
    check("threshold trigger normalises", normalised["trigger"]["value"] == 24.0)

    text = schema.summary(automation(
        conditions=[{"kind": "device", "device": "plug_1", "field": "state_on",
                     "op": "==", "value": 1}]), DEVICES)
    check("summary reads as a sentence",
          "At 11:00" in text and "TV state_on is ON" in text and "Corner Light ON" in text,
          text)


# ---------------------------------------------------------------------- #
#  Letter case                                                           #
# ---------------------------------------------------------------------- #
def test_bool_labels():
    section("boolean labels")
    contact = {"name": "Window", "device_class": "contact",
               "measurements": {"contact": "bool"}}
    labels = schema.bool_labels(contact, "contact")
    check("a contact sensor labels its states by convention",
          labels == {True: "closed", False: "open"}, labels)

    flipped = dict(contact,
                   value_labels={"contact": {"true": "open", "false": "closed"}})
    labels = schema.bool_labels(flipped, "contact")
    check("a device can override the polarity",
          labels == {True: "open", False: "closed"}, labels)
    check("a field with no override falls back to the class convention",
          schema.bool_labels(flipped, "other") == {True: "closed", False: "open"},
          schema.bool_labels(flipped, "other"))
    check("a device with neither gets plain true/false",
          schema.bool_labels({"measurements": {"x": "bool"}}, "x")
          == {True: "true", False: "false"})
    partial = dict(contact, value_labels={"contact": {"true": "ajar"}})
    check("a half-given override keeps the default for the other side",
          schema.bool_labels(partial, "contact")
          == {True: "ajar", False: "false"},
          schema.bool_labels(partial, "contact"))

    check("the summary follows the override",
          "becomes open" in schema.describe_trigger(
              {"kind": "state_change", "device": "w", "field": "contact",
               "to": True}, {"w": flipped}),
          schema.describe_trigger({"kind": "state_change", "device": "w",
                                   "field": "contact", "to": True},
                                  {"w": flipped}))

    # "open"/"closed" must not be parsed as booleans: which one a sensor
    # reports depends on how it is mounted, so accepting them would guess.
    check("'open' is not accepted as a boolean",
          schema.coerce_bool("open") is None)
    check("'closed' is not accepted as a boolean",
          schema.coerce_bool("closed") is None)
    for text, expected in (("true", True), ("TRUE", True), ("1", True),
                           ("false", False), ("no", False), ("0", False)):
        check(f"{text!r} still parses as {expected}",
              schema.coerce_bool(text) is expected)

    _auto, errors = schema.validate_automation(automation(conditions=[
        {"kind": "device", "device": "aqara_door_1", "field": "contact",
         "op": "==", "value": "open"}]), CATALOG)
    check("a hand-written \"open\" is rejected rather than guessed",
          any("true or false" in e for e in errors), errors)


def test_case_insensitivity():
    section("letter case")
    errs = schema._Errors("x")

    stored = set()
    for written in ("ON", "on", "On", True, 1, 1.0):
        good, _ = schema.validate_automation(automation(conditions=[
            {"kind": "device", "device": "plug_1", "field": "state_on",
             "op": "==", "value": written}]), CATALOG)
        stored.add(good["conditions"][0]["value"])
    check("however a switch condition is written, it stores as 1",
          stored == {1}, stored)

    world = FakeWorld()
    results = set()
    for reported in (1.0, 1):
        world.set("plug_1", "state_on", reported)
        for want in (1, "ON", "on"):
            result, _ = evaluate_condition(
                world, {"kind": "device", "device": "plug_1", "field": "state_on",
                        "op": "==", "value": schema.coerce_onoff(want)},
                device_config=DEVICES)
            results.add(result)
    check("a switch condition matches the stored 1.0",
          results == {True}, results)

    devices = Devices(DEVICES)
    published = set()
    for written in ("on", "ON", "On"):
        action = schema.validate_action(
            {"target": "plug_2", "command": written}, CATALOG, errs, 0)
        form, cmd = spec_command(action)
        published.add(devices.get("plug_2").native_command(cmd)["state"])
    check("however a command is written, it publishes as 'ON'",
          published == {"ON"}, published)

    action = schema.validate_action(
        {"target": "plug_2", "payload": {"state": "on", "power_on_behavior": "on"}},
        CATALOG, errs, 0)
    form, payload = spec_command(action)
    check("a raw payload is sent as the native format",
          form == "native", form)
    check("a raw payload's state is normalised to uppercase",
          payload["state"] == "ON", payload)
    check("the rest of a raw payload is left alone",
          payload["power_on_behavior"] == "on", payload)

    good, _ = schema.validate_automation(automation(
        trigger={"kind": "state_change", "device": "plug_1",
                 "field": "state_on", "to": "on"}), CATALOG)
    check("a state_change target value is normalised too",
          good["trigger"]["to"] == 1, good["trigger"])


# ---------------------------------------------------------------------- #
#  Store                                                                 #
# ---------------------------------------------------------------------- #
def test_store():
    section("store")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "automations.json")
        loaded, errors, signature = store.load(path, CATALOG)
        check("a missing file is not an error",
              loaded == [] and errors == [] and signature is None, errors)

        original = schema.require_valid(automation(), CATALOG)
        first = store.save([original], path)
        loaded, errors, signature = store.load(path, CATALOG)
        check("save/load round-trips", loaded == [original] and not errors, errors)
        check("signature is reported", signature == first)

        time.sleep(0.01)
        store.save([original, schema.require_valid(
            automation(id="auto_two", name="Second"), CATALOG)], path)
        check("signature changes after a write", store.file_signature(path) != first)

        with open(path, "w", encoding="utf-8") as f:
            f.write("{ this is not json")
        loaded, errors, _ = store.load(path, CATALOG)
        check("invalid JSON reports instead of raising",
              loaded == [] and any("not valid JSON" in e for e in errors), errors)

        ids = set()
        for _ in range(500):
            ids.add(store.new_id(ids))
        check("generated ids avoid the ids already in use", len(ids) == 500)
        check("generated ids are valid", all(
            schema._ID_RE.match(i) for i in ids))

        store.save([original], path)
        handle = store.AutomationStore(path, DEVICES, CATALOG)
        saved, errors = handle.upsert(automation(id=None, name="From UI"))
        check("upsert assigns an id", saved and saved["id"].startswith("auto_"), errors)
        check("upsert persists", len(store.load(path, CATALOG)[0]) == 2)
        _, errors = handle.upsert(automation(id=None, name="Bad", actions=[]))
        check("upsert rejects an invalid draft", bool(errors))
        check("a rejected upsert changes nothing", len(handle.snapshot()) == 2)
        handle.toggle_enabled(original["id"])
        check("toggle persists", handle.get(original["id"])["enabled"] is False)

        # Order in the file is the display order; moving rewrites the file.
        store.save([schema.require_valid(automation(id=f"auto_{i}", name=f"A{i}"),
                                         CATALOG) for i in range(3)], path)
        handle = store.AutomationStore(path, DEVICES, CATALOG)
        ids = lambda: [a["id"] for a in store.load(path, CATALOG)[0]]
        moved, errors = handle.move("auto_2", -1)
        check("moving up reorders the file",
              ids() == ["auto_0", "auto_2", "auto_1"], ids())
        check("the moved automation is returned",
              moved and moved["id"] == "auto_2", errors)
        handle.move("auto_2", 1)
        check("moving down reorders the file",
              ids() == ["auto_0", "auto_1", "auto_2"], ids())
        moved, errors = handle.move("auto_0", -1)
        check("moving past the top does nothing and is not an error",
              moved is None and not errors and ids() == ["auto_0", "auto_1", "auto_2"],
              f"{moved} {errors} {ids()}")
        moved, errors = handle.move("auto_2", 1)
        check("moving past the bottom does nothing and is not an error",
              moved is None and not errors, f"{moved} {errors}")
        _moved, errors = handle.move("auto_nope", -1)
        check("moving an automation that does not exist is reported",
              bool(errors), errors)
        check("moving does not change the automations themselves",
              all(a["name"] == f"A{i}" for i, a in enumerate(handle.snapshot())),
              handle.snapshot())


# ---------------------------------------------------------------------- #
#  Time triggers                                                         #
# ---------------------------------------------------------------------- #
def test_time_of_day():
    section("time_of_day trigger")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, status, world, _ = build(tmp, [automation()])

        engine.tick()
        check("does not fire before the target time", dispatcher.count == 0)

        world.advance(120)                      # 11:01
        engine.tick()
        check("fires once the time passes", dispatcher.count == 1)
        check("the dispatched spec is the configured action",
              dispatcher.calls[0][0] == [{"target": "plug_2", "command": "on"}],
              dispatcher.calls)

        world.advance(60)
        engine.tick()
        check("does not fire twice in one day", dispatcher.count == 1)

        world.advance(24 * 3600)
        engine.tick()
        check("fires again the next day", dispatcher.count == 2)

        check("fires are reported to the status file", len(status.fires) == 2)


def test_missed_window():
    section("time_of_day: missed window")
    with tempfile.TemporaryDirectory() as tmp:
        # The engine starts at 14:00; the automation was due at 11:00.
        late = FakeWorld(start=datetime(2026, 10, 5, 14, 0, 0))
        engine, dispatcher, status, world, _ = build(tmp, [automation()], world=late)

        engine.tick()
        check("a long-missed window does not fire late", dispatcher.count == 0)
        check("the miss is reported with a reason",
              any("missed the 11:00 window" in reason for _, reason in status.skips),
              status.skips)

        world.advance(20 * 3600)                 # Tuesday 10:00
        engine.tick()
        check("the next day's window is not pre-empted", dispatcher.count == 0)
        world.advance(3660)                      # Tuesday 11:01
        engine.tick()
        check("the next day fires normally", dispatcher.count == 1)

    with tempfile.TemporaryDirectory() as tmp:
        # Within the grace window: a brief restart should still fire.
        soon = FakeWorld(start=datetime(2026, 10, 5, 11, 2, 0))
        engine, dispatcher, _, _, _ = build(tmp, [automation()], world=soon)
        engine.tick()
        check("a window missed by minutes still fires", dispatcher.count == 1)


def test_days_filter():
    section("time_of_day: day filter")
    with tempfile.TemporaryDirectory() as tmp:
        saturday = FakeWorld(start=datetime(2026, 10, 10, 11, 30, 0))
        engine, dispatcher, _, _, _ = build(tmp, [automation(
            trigger={"kind": "time_of_day", "at": "11:00",
                     "days": ["mon", "tue", "wed", "thu", "fri"]})], world=saturday)
        engine.tick()
        check("a weekday-only automation stays quiet at the weekend",
              dispatcher.count == 0)


def test_interval():
    section("interval trigger")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, _, world, _ = build(tmp, [automation(
            trigger={"kind": "interval", "every_sec": 900,
                     "days": list(schema.ALL_DAYS)})])

        engine.tick()
        check("does not fire on the tick that armed it", dispatcher.count == 0)

        world.advance(600)
        engine.tick()
        check("does not fire before the interval elapses", dispatcher.count == 0)

        world.advance(400)
        engine.tick()
        check("fires once the interval elapses", dispatcher.count == 1)

        world.advance(10 * 3600)
        engine.tick()
        check("a long pause produces one fire, not a backlog", dispatcher.count == 2)


# ---------------------------------------------------------------------- #
#  Sensor triggers                                                       #
# ---------------------------------------------------------------------- #
def test_state_change():
    section("state_change trigger")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, _, world, _ = build(tmp, [automation(
            trigger={"kind": "state_change", "device": "aqara_door_1",
                     "field": "contact", "to": False})])

        world.set("aqara_door_1", "contact", True)
        engine.tick()
        check("priming pass does not fire", dispatcher.count == 0)

        engine.tick()
        check("an unchanged value does not fire", dispatcher.count == 0)

        world.set("aqara_door_1", "contact", False)
        engine.tick()
        check("the configured transition fires", dispatcher.count == 1)

        engine.tick()
        check("staying in the target state does not re-fire", dispatcher.count == 1)

        world.set("aqara_door_1", "contact", True)
        engine.tick()
        check("the reverse transition does not fire", dispatcher.count == 1)

        world.set("aqara_door_1", "contact", False)
        engine.tick()
        check("a second crossing fires again", dispatcher.count == 2)

    with tempfile.TemporaryDirectory() as tmp:
        # A restart with the value already at the target must not fire.
        engine, dispatcher, _, world, _ = build(tmp, [automation(
            trigger={"kind": "state_change", "device": "plug_1",
                     "field": "state_on", "to": 1})])
        world.set("plug_1", "state_on", 1.0)
        engine.tick()
        engine.tick()
        check("starting up already in the target state does not fire",
              dispatcher.count == 0)


def test_threshold():
    section("threshold trigger")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, _, world, _ = build(tmp, [automation(
            trigger={"kind": "threshold", "device": "nRF52_3",
                     "field": "Temperature", "direction": "above",
                     "value": 24.0, "hysteresis": 0.5})])

        world.set("nRF52_3", "Temperature", 21.0)
        engine.tick()
        check("priming pass does not fire", dispatcher.count == 0)

        world.set("nRF52_3", "Temperature", 24.1)
        engine.tick()
        check("crossing the threshold fires", dispatcher.count == 1)

        for value in (24.0, 23.9, 24.2, 23.8, 24.4):
            world.set("nRF52_3", "Temperature", value)
            engine.tick()
        check("hovering within the hysteresis band does not chatter",
              dispatcher.count == 1, f"{dispatcher.count} fires")

        world.set("nRF52_3", "Temperature", 23.4)     # below 24.0 - 0.5
        engine.tick()
        check("retreating past the hysteresis band does not itself fire",
              dispatcher.count == 1)

        world.set("nRF52_3", "Temperature", 24.6)
        engine.tick()
        check("a genuine second crossing fires", dispatcher.count == 2)

    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, _, world, _ = build(tmp, [automation(
            trigger={"kind": "threshold", "device": "nRF52_3",
                     "field": "Temperature", "direction": "below",
                     "value": 5.0, "hysteresis": 0.0})])
        world.set("nRF52_3", "Temperature", 2.0)
        engine.tick()
        engine.tick()
        check("starting below a 'below' threshold does not fire",
              dispatcher.count == 0)
        world.set("nRF52_3", "Temperature", 7.0)
        engine.tick()
        world.set("nRF52_3", "Temperature", 4.0)
        engine.tick()
        check("falling below fires after re-arming", dispatcher.count == 1)


# ---------------------------------------------------------------------- #
#  Conditions                                                            #
# ---------------------------------------------------------------------- #
def test_conditions():
    section("conditions")
    with tempfile.TemporaryDirectory() as tmp:
        condition = {"kind": "device", "device": "plug_1", "field": "state_on",
                     "op": "==", "value": 1}
        engine, dispatcher, status, world, _ = build(
            tmp, [automation(conditions=[condition])])

        world.set("plug_1", "state_on", 0.0)
        world.advance(120)
        engine.tick()
        check("a false condition blocks the fire", dispatcher.count == 0)
        check("the blocking reason names the device",
              any("TV · state_on" in reason for _, reason in status.skips), status.skips)

        world.advance(24 * 3600)
        world.set("plug_1", "state_on", 1.0)
        engine.tick()
        check("a true condition lets it through", dispatcher.count == 1)

    with tempfile.TemporaryDirectory() as tmp:
        # Fail-safe: a value too old to trust must block, with an explanation.
        condition = {"kind": "device", "device": "nRF52_3", "field": "Temperature",
                     "op": ">", "value": 20}
        engine, dispatcher, status, world, _ = build(
            tmp, [automation(conditions=[condition])])
        world.set("nRF52_3", "Temperature", 25.0, age=3600)     # limit is 60 s
        world.advance(120)
        engine.tick()
        check("a stale value blocks the fire", dispatcher.count == 0)
        check("the skip says the value is stale",
              any("stale" in reason for _, reason in status.skips), status.skips)

    with tempfile.TemporaryDirectory() as tmp:
        condition = {"kind": "device", "device": "nRF52_3", "field": "Humidity",
                     "op": "<", "value": 60}
        engine, dispatcher, status, world, _ = build(
            tmp, [automation(conditions=[condition])])
        world.advance(120)
        engine.tick()
        check("a never-seen value blocks the fire", dispatcher.count == 0)
        check("the skip says there is no value",
              any("no value yet" in reason for _, reason in status.skips), status.skips)


def test_time_conditions():
    section("time conditions")
    world = FakeWorld(start=datetime(2026, 10, 5, 23, 30, 0))     # Monday night

    ok, _ = evaluate_conditions(
        world, [{"kind": "time_range", "after": "22:00", "before": "06:00"}],
        device_config=DEVICES)
    check("a range spanning midnight includes 23:30", ok)

    world._clock = world.tz.localize(datetime(2026, 10, 6, 7, 0, 0))
    ok, _ = evaluate_conditions(
        world, [{"kind": "time_range", "after": "22:00", "before": "06:00"}],
        device_config=DEVICES)
    check("a range spanning midnight excludes 07:00", not ok)

    ok, _ = evaluate_conditions(
        world, [{"kind": "time_range", "after": "06:00", "before": "22:00"}],
        device_config=DEVICES)
    check("an ordinary range includes 07:00", ok)

    ok, _ = evaluate_conditions(
        world, [{"kind": "weekday", "days": ["tue"]}], device_config=DEVICES)
    check("the weekday condition matches Tuesday", ok)

    ok, reason = evaluate_conditions(
        world, [{"kind": "weekday", "days": ["sat", "sun"]}], device_config=DEVICES)
    check("the weekday condition rejects Tuesday with a reason",
          not ok and "Tue" in reason, reason)


# ---------------------------------------------------------------------- #
#  Hot reload and enable/disable                                         #
# ---------------------------------------------------------------------- #
def test_hot_reload():
    section("hot reload")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, status, world, path = build(
            tmp, [automation(enabled=False)])

        world.advance(120)
        engine.tick()
        check("a disabled automation does not fire", dispatcher.count == 0)

        time.sleep(0.01)
        store.save([schema.require_valid(automation(enabled=True), CATALOG)], path)
        world.advance(24 * 3600)
        engine.tick()
        check("enabling it in the file arms it without a restart",
              dispatcher.count == 1)

        time.sleep(0.01)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{ broken")
        world.advance(24 * 3600)
        engine.tick()
        check("a broken file keeps the previously armed set",
              dispatcher.count == 2, f"{dispatcher.count} fires")
        check("the config error is reported",
              any(e and "not valid JSON" in e for e in status.config_errors),
              status.config_errors)

        time.sleep(0.01)
        before = engine.runtime_of("auto_test")
        check("the runtime carried state from the old trigger",
              before is not None and before.time_last_date is not None)
        store.save([schema.require_valid(
            automation(trigger={"kind": "time_of_day", "at": "09:00",
                                "days": list(schema.ALL_DAYS)}), CATALOG)], path)
        engine.reload_if_changed()
        after = engine.runtime_of("auto_test")
        check("editing the trigger resets its runtime state",
              after is not None and after.time_last_date is None and after.fresh,
              f"time_last_date={after.time_last_date if after else None}")


def test_cooldown():
    section("cooldown")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, status, world, _ = build(tmp, [automation(
            trigger={"kind": "interval", "every_sec": 10,
                     "days": list(schema.ALL_DAYS)},
            min_interval_sec=600)])
        engine.tick()                            # arms the interval
        world.advance(20)
        engine.tick()
        check("the first fire goes through", dispatcher.count == 1)
        world.advance(20)
        engine.tick()
        check("a fire inside the cooldown is suppressed", dispatcher.count == 1)
        check("the cooldown skip is reported",
              any("cooldown" in reason for _, reason in status.skips), status.skips)
        world.advance(700)
        engine.tick()
        check("after the cooldown it fires again", dispatcher.count == 2)


def test_multi_action():
    section("multiple actions")
    with tempfile.TemporaryDirectory() as tmp:
        engine, dispatcher, _, world, _ = build(tmp, [automation(actions=[
            {"target": "plug_1", "command": "off"},
            {"targets": ["plug_2", "plug_1"], "command": "on"},
        ])])
        world.advance(120)
        engine.tick()
        specs = dispatcher.calls[0][0]
        check("one automation dispatches all its actions together",
              len(specs) == 2 and specs[1]["targets"] == ["plug_2", "plug_1"], specs)


# ---------------------------------------------------------------------- #
#  Status file (the only contract between recorder and webservice)       #
# ---------------------------------------------------------------------- #
def test_status_file():
    section("status file")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "automations_status.json")

        missing = status_file.read_status(path)
        check("a missing status file reads as 'engine not running'",
              missing["engine_alive"] is False and missing["automations"] == {})

        writer = status_file.StatusWriter(path, tick=5.0)
        writer.set_loaded(2, ["auto_a", "auto_b"])
        writer.record_fire("auto_a", "11:00 reached")
        writer.record_skip("auto_b", "Living Room Temperature stale, last seen 14m ago")
        writer.heartbeat()

        read = status_file.read_status(path)
        check("a fresh heartbeat means the engine is alive",
              read["engine_alive"] is True and read["heartbeat_age"] < 5,
              read.get("heartbeat_age"))
        check("the loaded count survives the round trip", read["loaded"] == 2)

        fired = status_file.automation_status(read, "auto_a")
        check("a fire is recorded with its detail",
              fired["fire_count"] == 1 and fired["last_detail"] == "11:00 reached"
              and fired["last_fired"] is not None, fired)

        skipped = status_file.automation_status(read, "auto_b")
        check("a skip is recorded with its reason",
              skipped["last_skipped"] and "stale" in skipped["last_skipped"]["reason"],
              skipped)

        unknown = status_file.automation_status(read, "auto_never_seen")
        check("an unseen automation reads as blanks, not an error",
              unknown["fire_count"] == 0 and unknown["last_fired"] is None)

        writer.set_loaded(1, ["auto_a"])
        read = status_file.read_status(path)
        check("deleted automations are pruned from the status file",
              "auto_b" not in read["automations"], list(read["automations"]))

        with open(path, "w", encoding="utf-8") as f:
            f.write("{ truncated")
        read = status_file.read_status(path)
        check("a corrupt status file degrades to 'not running'",
              read["engine_alive"] is False)

        # A stale heartbeat is the case that matters: the recorder died but the
        # file it left behind still looks plausible.
        writer._state["heartbeat"] = time.time() - 120
        writer.flush(force=True)
        read = status_file.read_status(path)
        check("an old heartbeat reads as 'engine not running'",
              read["engine_alive"] is False and read["heartbeat_age"] > 60,
              read.get("heartbeat_age"))


# ---------------------------------------------------------------------- #
def main():
    print("Automation engine checks")
    for test in (test_schema, test_bool_labels, test_case_insensitivity,
                 test_store, test_time_of_day, test_missed_window,
                 test_days_filter, test_interval, test_state_change, test_threshold,
                 test_conditions, test_time_conditions, test_hot_reload,
                 test_cooldown, test_multi_action, test_status_file):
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
