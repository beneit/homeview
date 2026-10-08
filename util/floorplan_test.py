"""
Offline checks for the floorplan config and its live payload.

Run from the repository root::

    python3 util/floorplan_test.py

No browser, no broker, no InfluxDB and no hardware. What is being checked is
the part that decides what the drawing *says*: that a mistyped device key is
caught rather than silently dropping a badge, that a contact sensor's polarity
is read from devices.json rather than assumed, and that the difference between
"no sensor here" and "the sensor stopped answering" survives all the way to the
payload. The second of those is the one that is easy to get backwards and hard
to notice -- a window drawn shut while it is open looks entirely plausible.

The real config/floorplan.json is validated too, so a hand edit that breaks a
binding fails here as well as in the log.
"""

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.automation.state import WorldState, field_catalog
from app.floorplan import live, schema, store

# ---------------------------------------------------------------------- #
#  Fixtures                                                              #
# ---------------------------------------------------------------------- #
DEVICES = {
    "nRF52_1": {
        "name": "Kitchen", "role": "sensor", "type": "BLE", "id": 1,
        "read_interval_sec": 5,
        "measurements": {"Temperature": "C", "Humidity": "%", "Battery": "12BitADC"},
    },
    "plug_1": {
        "name": "TV", "role": "actuator", "type": "zigbee", "device_class": "plug",
        "id": "0xaaaa", "measurements": {"state": "onoff", "power": "W"},
    },
    # Mounted so that contact=true means open. This is the override case: the
    # Zigbee2MQTT convention is the other way round.
    "aqara_open_true": {
        "name": "Kitchen Window", "role": "sensor", "type": "zigbee",
        "device_class": "contact", "id": "0xbbbb",
        "value_labels": {"contact": {"true": "open", "false": "closed"}},
        "measurements": {"contact": "bool", "battery": "%"},
    },
    # No override: falls back to the contact-class convention, where
    # contact=true is the magnet near the reed switch, i.e. shut.
    "aqara_default": {
        "name": "Bath Window", "role": "sensor", "type": "zigbee",
        "device_class": "contact", "id": "0xcccc",
        "measurements": {"contact": "bool", "battery": "%"},
    },
}
CATALOG = field_catalog(DEVICES)

FRAME = {
    "version": 1,
    "viewbox": [0, 0, 1000, 800],
    "backdrop": {"src": "floorplan.svg", "scale": 100, "offset": [-10, 20]},
    "defaults": {"wall": 16, "opening_fill": "#eee9df", "stale_after_sec": 300},
}


def document(elements):
    return dict(FRAME, elements=list(elements))


class FakeWorld(WorldState):
    """WorldState with values injected directly and no Zigbee client."""

    def __init__(self):
        super().__init__(DEVICES, zigbee_client=None, timezone="Europe/Berlin")

    def set(self, node, field, value, age=0.0):
        self.update(node, {field: value}, timestamp=time.time() - age)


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


def one(elements):
    """Validate a one-element document and return (element, errors)."""
    config, errors = schema.validate_document(document(elements), DEVICES, CATALOG)
    kept = config["elements"] if config else []
    return (kept[0] if kept else None), errors


# ---------------------------------------------------------------------- #
def test_frame():
    section("The frame is fatal, elements are not")

    config, errors = schema.validate_document(
        {"version": 1, "elements": []}, DEVICES, CATALOG)
    check("a missing viewbox fails the whole document",
          config is None and any("viewbox" in e for e in errors), errors)

    config, errors = schema.validate_document(dict(FRAME, version=7), DEVICES, CATALOG)
    check("an unknown document version is refused",
          config is None and any("version" in e for e in errors), errors)

    # A src with a path in it is handed straight to the browser, so it is the
    # one field where a typo could point the renderer somewhere else entirely.
    bad = dict(FRAME, backdrop={"src": "../../../etc/passwd", "scale": 1})
    config, errors = schema.validate_document(dict(bad, elements=[]), DEVICES, CATALOG)
    check("backdrop.src must be a plain file name",
          config is None and any("src" in e for e in errors), errors)

    config, errors = schema.validate_document(document([
        {"kind": "label", "at": [10, 10], "text": "good"},
        {"kind": "label", "at": [10, 10]},
    ]), DEVICES, CATALOG)
    check("one bad element is dropped and the rest survive",
          config is not None and len(config["elements"]) == 1 and len(errors) == 1,
          errors)


def test_bindings():
    section("Bindings are checked against devices.json")

    element, errors = one([{"kind": "climate", "at": [10, 10],
                            "bind": {"temperature": {"node": "nope", "field": "T"}}}])
    check("an unknown device is reported, not ignored",
          element is None and any("nope" in e for e in errors), errors)

    element, errors = one([{"kind": "climate", "at": [10, 10],
                            "bind": {"temperature": {"node": "nRF52_1",
                                                     "field": "Nonsense"}}}])
    check("a field the device does not report is reported",
          element is None and any("Nonsense" in e for e in errors), errors)

    element, errors = one([{"kind": "climate", "at": [10, 10],
                            "bind": {"temperature": {"node": "nRF52_1",
                                                     "field": "temperature"}}}])
    check("field names match case-insensitively, as everywhere else",
          element is not None and
          element["bind"]["temperature"]["field"] == "Temperature", errors)

    element, errors = one([{"kind": "climate", "at": [10, 10],
                            "bind": {"humidity": {"node": "nRF52_1",
                                                  "field": "Humidity"}}}])
    check("a humidity-only badge is valid", element is not None, errors)

    element, errors = one([{"kind": "switch", "at": [10, 10],
                            "bind": {"node": "nRF52_1"}}])
    check("a switch may not bind to a sensor",
          element is None and any("role" in e for e in errors), errors)

    element, errors = one([{"kind": "switch", "at": [10, 10],
                            "bind": {"node": "plug_1"}}])
    check("a switch defaults to the state field",
          element is not None and element["bind"]["field"] == "state", errors)

    element, errors = one([{"kind": "window", "at": [10, 10], "angle": 0,
                            "length": 100,
                            "bind": {"node": "nRF52_1", "field": "Temperature"}}])
    check("an opening may not bind to a number",
          element is None and any("bool" in e for e in errors), errors)

    element, errors = one([{"kind": "door", "at": [10, 10], "angle": 0,
                            "length": 80}])
    check("an opening without a sensor is valid, not a lesser configuration",
          element is not None and element["bind"] is None, errors)

    element, errors = one([{"kind": "window", "at": [10, 10], "angle": 0}])
    check("length has no default -- a guessed opening width is worse than an error",
          element is None and any("length" in e for e in errors), errors)

    element, errors = one([{"kind": "label", "at": [4000, 10], "text": "x"}])
    check("a position outside the viewbox is reported",
          element is None and any("viewbox" in e for e in errors), errors)


def test_defaults():
    section("Defaults are resolved once, by the validator")

    element, _ = one([{"kind": "door", "at": [10, 10], "angle": 0, "length": 80}])
    check("wall and opening_fill fall back to the document defaults",
          element["wall"] == 16 and element["opening_fill"] == "#eee9df", element)

    element, _ = one([{"kind": "door", "at": [10, 10], "angle": 0, "length": 80,
                       "wall": 26, "opening_fill": "#123456"}])
    check("per-element overrides win",
          element["wall"] == 26 and element["opening_fill"] == "#123456", element)

    element, _ = one([{"kind": "door", "at": [123.4, 56.7], "angle": 0,
                       "length": 80}])
    check("an id is derived when none is given", element["id"] == "door_123_57",
          element["id"])


def test_polarity():
    """Which boolean means 'open' comes from devices.json and nowhere else."""
    section("Opening polarity")

    check("value_labels decides: contact=true means open here",
          live.open_boolean(DEVICES["aqara_open_true"], "contact") is True)
    check("without an override, the contact convention applies: true means shut",
          live.open_boolean(DEVICES["aqara_default"], "contact") is False)

    world = FakeWorld()
    world.set("aqara_open_true", "contact", True)
    world.set("aqara_default", "contact", True)

    state, _ = live.opening_state(world, DEVICES,
                                  {"node": "aqara_open_true", "field": "contact"})
    check("the overridden sensor reads open", state == schema.STATE_OPEN, state)

    state, _ = live.opening_state(world, DEVICES,
                                  {"node": "aqara_default", "field": "contact"})
    check("the same raw value reads closed on the other sensor",
          state == schema.STATE_CLOSED, state)


def test_states():
    section("The four opening states stay distinct")

    world = FakeWorld()
    bind = {"node": "aqara_open_true", "field": "contact"}

    state, _ = live.opening_state(world, DEVICES, None)
    check("no binding is 'unsensored', not 'unknown'",
          state == schema.STATE_UNSENSORED, state)

    state, _ = live.opening_state(world, DEVICES, bind)
    check("a bound sensor that has never reported is 'unknown'",
          state == schema.STATE_UNKNOWN, state)

    world.set("aqara_open_true", "contact", False)
    state, _ = live.opening_state(world, DEVICES, bind)
    check("a fresh false reads closed", state == schema.STATE_CLOSED, state)

    # A contact is latched, so age alone must not invalidate it: a window shut
    # six hours ago is still shut, and showing 'unknown' for it would cry wolf.
    world.set("aqara_open_true", "contact", False, age=6 * 3600)
    state, age = live.opening_state(world, DEVICES, bind)
    check("a latched contact does not go stale with age",
          state == schema.STATE_CLOSED and age > 3600, (state, age))


def test_climate_payload():
    section("Climate values and staleness")

    world = FakeWorld()
    element, _ = one([{"kind": "climate", "at": [10, 10],
                       "bind": {
                           "temperature": {"node": "nRF52_1", "field": "Temperature"},
                           "humidity": {"node": "nRF52_1", "field": "Humidity"}}}])

    out = live.element_payload(element, world, DEVICES)
    check("a value that never arrived is None, for the renderer to show as a dash",
          out["values"]["temperature"]["value"] is None and
          out["values"]["temperature"]["status"] == "unknown",
          out["values"]["temperature"])
    check("the label falls back to the device name",
          out["label"] == "Kitchen", out["label"])

    world.set("nRF52_1", "Temperature", 21.4)
    world.set("nRF52_1", "Humidity", 48)
    out = live.element_payload(element, world, DEVICES)
    check("a fresh reading is ok and carries its unit from devices.json",
          out["values"]["temperature"]["status"] == "ok" and
          out["values"]["temperature"]["unit"] == "°C",
          out["values"]["temperature"])

    # The failure this whole view exists to prevent: a confident 21.4 from a
    # sensor that died hours ago. The value is kept -- it is still the last
    # thing known -- but it must not come back marked ok.
    world.set("nRF52_1", "Temperature", 21.4, age=3600)
    out = live.element_payload(element, world, DEVICES)
    check("a dead sensor's last value is kept but marked stale",
          out["values"]["temperature"]["value"] == 21.4 and
          out["values"]["temperature"]["status"] == "stale",
          out["values"]["temperature"])

    # The per-element bound narrows; it must never widen past the device's own
    # rule, which is the one that knows how often the device reports.
    element, _ = one([{"kind": "climate", "at": [10, 10], "stale_after_sec": 86400,
                       "bind": {"temperature": {"node": "nRF52_1",
                                                "field": "Temperature"}}}])
    out = live.element_payload(element, world, DEVICES)
    check("stale_after_sec cannot widen the device's own staleness rule",
          out["values"]["temperature"]["status"] == "stale",
          out["values"]["temperature"])


def test_switch_payload():
    section("Switches")

    world = FakeWorld()
    element, _ = one([{"kind": "switch", "at": [10, 10],
                       "bind": {"node": "plug_1"}}])

    out = live.element_payload(element, world, DEVICES)
    check("a plug that has not reported is unknown",
          out["state"] == live.SWITCH_UNKNOWN, out["state"])

    world.set("plug_1", "state", "ON")
    out = live.element_payload(element, world, DEVICES)
    check("ON reads as on", out["state"] == live.SWITCH_ON, out["state"])

    world.set("plug_1", "state", "off")
    out = live.element_payload(element, world, DEVICES)
    check("case does not matter, as everywhere else",
          out["state"] == live.SWITCH_OFF, out["state"])

    check("only switch elements are commandable",
          schema.switch_targets(document([element])) == {"plug_1"})
    check("a floorplan with no switches commands nothing",
          schema.switch_targets(document([])) == set())


def test_store():
    section("The store reloads on a change and survives a broken file")

    directory = tempfile.mkdtemp(prefix="floorplan-test-")
    path = os.path.join(directory, "floorplan.json")
    good = document([{"kind": "label", "at": [10, 10], "text": "one"}])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(good, f)

    holder = store.FloorplanStore(path, DEVICES, CATALOG)
    first = holder.config_version()
    check("the file loads", len(holder.snapshot()["elements"]) == 1 and not holder.errors,
          holder.errors)
    check("an unchanged file is not re-read", holder.reload_if_changed() is False)

    time.sleep(0.01)
    two = document([{"kind": "label", "at": [10, 10], "text": "one"},
                    {"kind": "label", "at": [20, 20], "text": "two"}])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(two, f)
    check("an edited file is picked up with no restart",
          holder.reload_if_changed() is True and
          len(holder.snapshot()["elements"]) == 2)
    check("config_version changes with the file, so the renderer rebuilds",
          holder.config_version() != first)

    # A save caught mid-edit must not blank a dashboard that was working a
    # moment ago: the previous config stays and the problem is reported.
    time.sleep(0.01)
    with open(path, "w", encoding="utf-8") as f:
        f.write("{ truncated")
    holder.reload_if_changed()
    check("a broken file keeps the previous config and raises an error",
          len(holder.snapshot()["elements"]) == 2 and holder.errors,
          holder.errors)

    os.unlink(path)
    os.rmdir(directory)


def test_real_config():
    section("The configuration this installation actually uses")

    path = os.path.join("config", "floorplan.json")
    devices_path = os.path.join("config", "devices.json")
    if not (os.path.exists(path) and os.path.exists(devices_path)):
        print("  --   skipped (run from the repository root)")
        return

    with open(devices_path, encoding="utf-8") as f:
        devices = {k: v for k, v in json.load(f).items() if v.get("enabled", True)}
    catalog = field_catalog(devices)
    config, errors, _ = store.load(path, devices, catalog)

    check("config/floorplan.json is valid against config/devices.json",
          config is not None and not errors, errors)
    if not config:
        return

    check("it places at least one of every kind that binds to something",
          {e["kind"] for e in config["elements"]} >= {"climate", "window", "door",
                                                      "switch", "label"},
          sorted({e["kind"] for e in config["elements"]}))

    # Every element has to be reachable with a real payload build, which is
    # what catches a field that validates but that WorldState cannot read.
    world = FakeWorld.__new__(FakeWorld)
    WorldState.__init__(world, devices, zigbee_client=None, timezone="Europe/Berlin")
    body = live.payload(config, world, devices, config_version="test",
                        load_errors=errors, assets_dir="assets")
    check("the payload serialises as JSON", isinstance(json.dumps(body), str))
    check("every element reaches the payload",
          len(body["elements"]) == len(config["elements"]))
    check("the backdrop url carries a cache buster",
          "?v=" in body["backdrop"]["url"], body["backdrop"]["url"])

    openings = [e for e in body["elements"] if e["kind"] in ("window", "door")]
    check("every opening has a state with nothing connected",
          all(e["state"] in (schema.STATE_UNSENSORED, schema.STATE_UNKNOWN)
              for e in openings),
          [(e["id"], e["state"]) for e in openings])


# ---------------------------------------------------------------------- #
def main():
    print("Floorplan checks")
    for test in (test_frame, test_bindings, test_defaults, test_polarity,
                 test_states, test_climate_payload, test_switch_payload,
                 test_store, test_real_config):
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
