"""
Offline checks for groups and modes (app/modes/, designs/modes-design.md).

Run from the repository root::

    python3 util/modes_test.py

No devices: a fake registry stands in for app.devices.Devices.
"""

import asyncio
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.devices.base import CommandError
from app.devices.commands import dispatch_specs
from app.modes import core, schema
from app.modes.store import ModeStore, StoreError, slug

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    line = f"  {'ok  ' if condition else 'FAIL'} {name}"
    if not condition and detail:
        line += f"\n       {detail}"
    print(line)


def section(title):
    print(f"\n{title}")


# ---------------------------------------------------------------------- #
#  A fake registry                                                       #
# ---------------------------------------------------------------------- #
BULB_CAPS = {"state_on": {"kind": "onoff"}, "brightness": {"min": 1, "max": 100},
             "color_temp": {"min": 2500, "max": 6500},
             "hue": {"min": 0, "max": 360}, "saturation": {"min": 0, "max": 100}}
PLUG_CAPS = {"state_on": {"kind": "onoff"}}

DEVICE_CONFIG = {
    "bulb_1": {"role": "actuator", "type": "tapo", "name": "Corner bottom"},
    "bulb_2": {"role": "actuator", "type": "tapo", "name": "Corner top"},
    "plug_1": {"role": "actuator", "type": "zigbee", "name": "LEDs"},
    "plug_2": {"role": "actuator", "type": "zigbee", "name": "TV"},
    "remote_1": {"role": "remote", "type": "zigbee"},
}


class FakeDevice:
    def __init__(self, node, caps, delay=0.0):
        self.node, self.caps, self.delay = node, caps, delay
        self.record = {"state_on": 0.0}
        self.online = True
        self.sent = []

    def capabilities(self):
        return dict(self.caps)

    def check_command(self, cmd):
        for key in cmd:
            if key not in self.caps:
                raise CommandError(f"{self.node} does not accept {key!r}")

    def command(self, cmd, wait=0.0):
        self.check_command(cmd)
        time.sleep(self.delay)
        self.sent.append((time.time(), dict(cmd)))
        rec = dict(self.record)
        rec.update({k: float(v) for k, v in cmd.items()})
        if "color_temp" in cmd:
            rec["color_mode"] = "white"
            rec.pop("hue", None), rec.pop("saturation", None)
        if "hue" in cmd:
            rec["color_mode"] = "color"
            rec.pop("color_temp", None)
        self.record = rec
        return True

    def live(self):
        return {"record": dict(self.record), "online": self.online}


class FakeDevices:
    def __init__(self, delay=0.0):
        self.config = DEVICE_CONFIG
        self._d = {n: FakeDevice(n, BULB_CAPS if n.startswith("bulb") else PLUG_CAPS, delay)
                   for n, c in DEVICE_CONFIG.items() if c["role"] == "actuator"}
        self.modes = None

    def get(self, node):
        return self._d.get(node)

    def items(self):
        return self._d.items()

    def live(self, node):
        d = self._d.get(node)
        return d.live() if d else None

    def dispatch(self, specs, source="", wait=0.0):
        return dispatch_specs(self, specs, source, wait=wait)


def caps_of(devices):
    return {n: d.capabilities() for n, d in devices.items()}


DOC = {
    "version": 1,
    "groups": [{
        "id": "corner", "name": "Corner light", "devices": ["bulb_1", "bulb_2", "plug_1"],
        "modes": [
            {"id": "bright", "name": "Bright", "settings": {
                "bulb_1": {"state_on": 1, "brightness": 100, "color_temp": 4000},
                "bulb_2": {"state_on": 1, "brightness": 100, "color_temp": 4000},
                "plug_1": {"state_on": 1}}},
            {"id": "evening", "name": "Evening", "settings": {
                "bulb_1": {"state_on": 1, "brightness": 35, "color_temp": 2700},
                "bulb_2": {"state_on": 1, "brightness": 20, "hue": 30, "saturation": 80},
                "plug_1": {"state_on": 1}}},
            {"id": "night", "name": "Night", "settings": {
                "bulb_1": {"state_on": 1, "brightness": 5, "hue": 20, "saturation": 100},
                "bulb_2": {"state_on": 0}, "plug_1": {"state_on": 0}}},
        ],
    }],
}


# ---------------------------------------------------------------------- #
def test_schema():
    section("Schema")
    devices = FakeDevices()
    caps = caps_of(devices)
    groups, errors = schema.validate_document(DOC, DEVICE_CONFIG, caps)
    check("the example document is valid", not errors and len(groups) == 1, errors)
    check("modes keep their order", [m["id"] for m in groups[0]["modes"]] ==
          ["bright", "evening", "night"])

    def errs_for(mutate):
        doc = json.loads(json.dumps(DOC))
        mutate(doc)
        return schema.validate_document(doc, DEVICE_CONFIG, caps)

    g, e = errs_for(lambda d: d["groups"][0]["modes"][0]["settings"].pop("plug_1"))
    check("a mode that misses a device is rejected, the rest kept",
          any("no setting for plug_1" in x for x in e) and len(g[0]["modes"]) == 2, e)
    g, e = errs_for(lambda d: d["groups"][0]["modes"][1]["settings"]["bulb_1"].update(hue=10, saturation=5))
    check("white and colour together are rejected", any("cannot both" in x for x in e), e)
    g, e = errs_for(lambda d: d["groups"][0]["modes"][0]["settings"]["bulb_1"].update(color_temp=9000))
    check("a value outside the device's range is rejected", any("outside" in x for x in e), e)
    g, e = errs_for(lambda d: d["groups"][0]["modes"][0]["settings"]["plug_1"].update(brightness=5))
    check("a field the device cannot take is rejected", any("cannot be set to 'brightness'" in x for x in e), e)
    g, e = errs_for(lambda d: d["groups"][0]["modes"][2]["settings"]["bulb_2"].update(brightness=5))
    check("an off device takes only state_on", any("takes only state_on" in x for x in e), e)
    g, e = errs_for(lambda d: d["groups"].append(
        {"id": "tv", "devices": ["plug_1", "plug_2"], "modes": []}))
    check("a device in two groups is rejected (the second group)",
          any("already in another group" in x for x in e) and len(g) == 1, e)
    g, e = errs_for(lambda d: d["groups"][0]["devices"].append("remote_1"))
    check("a non-actuator cannot be in a group", any("not an actuator" in x for x in e), e)
    g, e = errs_for(lambda d: d["groups"][0]["devices"].append("nope"))
    check("an unknown device is reported", any("unknown device 'nope'" in x for x in e), e)

    check("spec: apply", schema.validate_spec({"group": "corner", "mode": "evening"})[0] ==
          {"group": "corner", "mode": "evening"})
    check("spec: next", schema.validate_spec({"group": "corner", "command": "NEXT"})[0] ==
          {"group": "corner", "command": "next"})
    check("spec: apply without a mode is refused",
          schema.validate_spec({"group": "corner", "command": "apply"})[0] is None)
    check("spec: unknown command is refused",
          schema.validate_spec({"group": "corner", "command": "toggle"})[0] is None)
    check("slug", slug("Evening light!", {"evening_light"}) == "evening_light_2")


def test_matching():
    section("Which mode a group is in")
    devices = FakeDevices()
    groups, _ = schema.validate_document(DOC, DEVICE_CONFIG, caps_of(devices))
    group = groups[0]
    state = core.group_state(group, devices.live)
    check("everything off and no Off mode: status off", state["status"] == "off", state)

    for node, setting in group["modes"][1]["settings"].items():
        devices.get(node).command(setting)
    state = core.group_state(group, devices.live)
    check("after applying Evening by hand: Evening", state["mode"] == "evening", state)

    devices.get("bulb_1").record["brightness"] = 36.0
    check("1 % off still matches", core.group_state(group, devices.live)["mode"] == "evening")
    devices.get("bulb_1").record["brightness"] = 50.0
    state = core.group_state(group, devices.live)
    check("dimmed by hand: custom", state["status"] == "custom" and state["mode"] is None, state)
    devices.get("bulb_1").record["brightness"] = 35.0
    devices.get("bulb_1").record["color_temp"] = 2730.0
    check("colour temperature within 50 K matches",
          core.group_state(group, devices.live)["mode"] == "evening")
    devices.get("bulb_2").record["hue"] = 359.0
    devices.get("bulb_2").record["hue"] = 31.0
    check("hue within 2° matches", core.group_state(group, devices.live)["mode"] == "evening")
    ok, why = core.setting_matches({"state_on": 1, "hue": 1, "saturation": 50},
                                   {"state_on": 1, "color_mode": "color", "hue": 359, "saturation": 50})
    check("hue distance goes round the circle", ok is True, why)
    ok, why = core.setting_matches({"state_on": 1, "color_temp": 2700},
                                   {"state_on": 1, "color_mode": "color", "hue": 30, "saturation": 80})
    check("a white setting does not match a bulb in colour mode", ok is False, why)

    for node, setting in group["modes"][2]["settings"].items():
        devices.get(node).command(setting)
    devices.get("bulb_2").online = False
    devices.get("bulb_2").record = {"state_on": 1.0, "brightness": 80.0}
    check("an unreachable device counts as off (Night matches)",
          core.group_state(group, devices.live)["mode"] == "night")
    devices.get("plug_1").live = lambda: None
    state = core.group_state(group, devices.live)
    check("a device without live state: unknown", state["status"] == "unknown", state)


def test_plan_and_store():
    section("Store, plan, dispatch")
    devices = FakeDevices(delay=0.3)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "modes.json")
    with open(path, "w") as f:
        json.dump(DOC, f)
    store = ModeStore(path, devices)
    devices.modes = store
    check("the store loads the file", [g["id"] for g in store.snapshot()] == ["corner"]
          and not store.errors, store.errors)

    t0 = time.time()
    sent = dispatch_specs(devices, [{"group": "corner", "mode": "bright"}], source="test")
    took = time.time() - t0
    check("applying a mode sends one command per device", sent == 3, sent)
    check("…at the same time (3 × 0.3 s devices in well under 0.9 s)", took < 0.7, f"{took:.2f} s")
    check("the group is now in Bright", store.state("corner")["mode"] == "bright")

    devices = FakeDevices()
    store.devices = devices
    devices.modes = store
    dispatch_specs(devices, [{"group": "corner", "command": "next"}])
    check("next from nothing: the first mode", store.state("corner")["mode"] == "bright")
    dispatch_specs(devices, [{"group": "corner", "command": "next"}])
    check("next: Evening", store.state("corner")["mode"] == "evening")
    dispatch_specs(devices, [{"group": "corner", "command": "next"}])
    dispatch_specs(devices, [{"group": "corner", "command": "next"}])
    check("next wraps round to Bright", store.state("corner")["mode"] == "bright")
    dispatch_specs(devices, [{"group": "corner", "command": "previous"}])
    check("previous from Bright: Night", store.state("corner")["mode"] == "night")
    dispatch_specs(devices, [{"group": "corner", "command": "off"}])
    check("off: everything off", store.state("corner")["status"] == "off")

    devices.get("bulb_2").online = False
    before = len(devices.get("bulb_2").sent)
    sent = dispatch_specs(devices, [{"group": "corner", "mode": "bright"}])
    check("an unreachable device misses the change", sent == 2 and
          len(devices.get("bulb_2").sent) == before, sent)
    devices.get("bulb_2").online = True
    check("unknown mode: nothing sent",
          dispatch_specs(devices, [{"group": "corner", "mode": "nope"}]) == 0)
    check("unknown group: nothing sent",
          dispatch_specs(devices, [{"group": "nope", "mode": "bright"}]) == 0)

    # From inside the event loop (the automation engine): no threads joined.
    async def in_loop():
        return dispatch_specs(devices, [{"group": "corner", "mode": "evening"}])
    check("dispatch from inside the event loop works", asyncio.run(in_loop()) == 3)

    section("Saving modes from the live state")
    devices.get("bulb_1").command({"state_on": 1, "brightness": 64, "hue": 200, "saturation": 70})
    devices.get("bulb_2").command({"state_on": 0})
    mode_id = store.save_mode("corner", "Movie night")
    saved = core.find_mode(store.group("corner"), mode_id)
    check("save as mode takes the current state", mode_id == "movie_night" and saved["settings"] == {
        "bulb_1": {"state_on": 1, "brightness": 64, "hue": 200, "saturation": 70},
        "bulb_2": {"state_on": 0}, "plug_1": {"state_on": 1}}, saved)
    with open(path) as f:
        on_disk = json.load(f)
    check("…and writes the file", any(m["id"] == "movie_night" for m in on_disk["groups"][0]["modes"]))
    check("…and the group is in it now", store.state("corner")["mode"] == "movie_night")
    devices.get("bulb_1").command({"brightness": 30})
    store.save_mode("corner", mode_id="movie_night")
    check("update stores the state again",
          core.find_mode(store.group("corner"), "movie_night")["settings"]["bulb_1"]["brightness"] == 30)
    store.rename_mode("corner", "movie_night", "Kino")
    store.move_mode("corner", "movie_night", -10)
    g = store.group("corner")
    check("rename and move", g["modes"][0]["id"] == "movie_night" and g["modes"][0]["name"] == "Kino")
    store.delete_mode("corner", "movie_night")
    check("delete", core.find_mode(store.group("corner"), "movie_night") is None)

    store.update_group("corner", devices=["bulb_1", "bulb_2", "plug_1", "plug_2"])
    g = store.group("corner")
    check("a device added to the group gets its current state in every mode",
          all(m["settings"]["plug_2"] == {"state_on": 0} for m in g["modes"]))
    store.update_group("corner", devices=["bulb_1", "bulb_2"])
    check("a device removed loses its settings",
          all(set(m["settings"]) == {"bulb_1", "bulb_2"} for m in store.group("corner")["modes"]))
    try:
        store.create_group("TV", ["bulb_1"])
        refused = False
    except StoreError:
        refused = True
    check("a group with a device of another group is refused", refused)
    gid = store.create_group("TV corner", ["plug_1", "plug_2"])
    check("create group", gid == "tv_corner" and store.group("tv_corner") is not None)
    devices.get("plug_2").live = lambda: None
    try:
        store.save_mode("tv_corner", "On")
        refused = False
    except StoreError:
        refused = True
    check("saving refuses a device whose state is unknown", refused)
    store.delete_group("tv_corner")

    section("Reload")
    with open(path, "w") as f:
        f.write("{ half typed")
    time.sleep(0.01)
    os.utime(path)
    store.reload_if_changed()
    check("a broken hand edit keeps the last good groups",
          store.group("corner") is not None and store.errors, store.errors)


def test_api():
    section("API")
    try:
        from flask import Flask
    except ImportError:
        print("  (flask not installed: skipped)")
        return
    from app import api
    from app.automation import store as automation_store
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "modes.json")
    with open(path, "w") as f:
        json.dump(DOC, f)
    devices = FakeDevices()
    devices.modes = ModeStore(path, devices)
    auto_path = os.path.join(tmp, "automations.json")
    automation_store.save([], auto_path)
    svc = api.Services(dashboard_config={}, device_config=DEVICE_CONFIG, devices=devices,
                       automation_store=automation_store.AutomationStore(auto_path, DEVICE_CONFIG),
                       root=tmp, assets_dir=tmp)
    app = Flask(__name__)
    api.register(app, svc)
    client = app.test_client()

    body = client.get("/api/modes").get_json()
    group = body["groups"][0]
    check("GET api/modes lists the group, its modes and its status",
          body["ok"] and group["id"] == "corner" and len(group["modes"]) == 3
          and group["status"] == "off", body)
    check("…with the devices' names", group["devices"][0]["name"] == "Corner bottom")
    body = client.post("/api/modes/corner/set", json={"mode": "evening"}).get_json()
    check("set a mode", body["ok"] and body["group"]["mode"] == "evening", body)
    body = client.post("/api/modes/corner/set", json={"command": "next"}).get_json()
    check("next", body["ok"] and body["group"]["mode"] == "night", body)
    r = client.post("/api/modes/corner/set", json={"mode": "nope"})
    check("an unknown mode is a 404", r.status_code == 404)
    body = client.post("/api/modes/corner/modes", json={"name": "Reading"}).get_json()
    check("save as mode", body["ok"] and body["mode"] == "reading"
          and body["group"]["mode"] == "night", body)
    body = client.put("/api/modes/corner/modes/reading", json={"name": "Lesen"}).get_json()
    check("rename", body["ok"] and body["group"]["modes"][-1]["name"] == "Lesen", body)
    body = client.post("/api/modes/corner/modes/reading/move", json={"offset": -1}).get_json()
    check("move", body["ok"] and body["group"]["modes"][2]["id"] == "reading", body)
    body = client.delete("/api/modes/corner/modes/reading").get_json()
    check("delete mode", body["ok"] and len(body["group"]["modes"]) == 3, body)
    r = client.post("/api/modes", json={"name": "TV", "devices": ["plug_1"]})
    check("a group with a device of another group is a 400", r.status_code == 400, r.get_json())
    body = client.post("/api/modes", json={"name": "TV", "devices": ["plug_2"]}).get_json()
    check("create group", body["ok"] and body["group"]["id"] == "tv", body)
    check("delete group", client.delete("/api/modes/tv").get_json()["ok"])

    cat = client.get("/api/automations/catalog").get_json()
    check("the automation catalog offers the groups with their modes",
          cat["groups"][0]["value"] == "corner" and len(cat["groups"][0]["modes"]) == 3, cat.get("groups"))
    draft = {"name": "Night at 23:00", "enabled": True,
             "trigger": {"kind": "time_of_day", "at": "23:00", "days": ["mon"]},
             "conditions": [], "actions": [{"group": "corner", "mode": "night"}]}
    body = client.post("/api/automations", json=draft).get_json()
    check("an automation can switch a group to a mode", body.get("ok"), body)
    listed = client.get("/api/automations").get_json()["automations"][0]
    check("…and its summary names the group and mode", "Corner light: Night" in listed["summary"],
          listed["summary"])
    draft["actions"] = [{"group": "corner", "mode": "nope"}]
    r = client.post("/api/automations", json=draft)
    check("an unknown mode in an automation is refused", r.status_code == 400, r.get_json())


def test_floorplan():
    section("Floorplan: light and modes elements")
    from app.floorplan import live, schema as fp_schema
    cfg = dict(DEVICE_CONFIG)
    cfg["bulb_1"] = {**cfg["bulb_1"], "device_class": "light"}
    cfg["bulb_2"] = {**cfg["bulb_2"], "device_class": "light"}
    doc = {"version": 1, "viewbox": [0, 0, 1000, 1000],
           "backdrop": {"src": "x.svg", "scale": 1, "offset": [0, 0]},
           "elements": [
               {"id": "lamp", "kind": "light", "at": [100, 100], "bind": {"nodes": ["bulb_1", "bulb_2"]}},
               {"id": "one", "kind": "light", "at": [200, 100], "bind": {"node": "bulb_1"}},
               {"id": "plugs", "kind": "light", "at": [300, 100], "bind": {"nodes": ["plug_1"]}},
               {"id": "btns", "kind": "modes", "at": [100, 200], "group": "corner", "layout": "row"},
               {"id": "bad", "kind": "modes", "at": [100, 300], "group": "Not An Id"},
           ]}
    config, errors = fp_schema.validate_document(doc, cfg, {})
    ids = [e["id"] for e in config["elements"]]
    check("light (several bulbs or one) and modes elements are valid", ids == ["lamp", "one", "btns"], ids)
    check("a plug is not a light", any("'plug_1' is not a light" in e for e in errors), errors)
    check("a malformed group id is rejected", any('"group" must be a group id' in e for e in errors), errors)
    check("lights are commandable from the floorplan",
          fp_schema.light_targets(config) == {"bulb_1", "bulb_2"})
    check("groups of modes elements", fp_schema.mode_groups(config) == {"corner"})

    devices = FakeDevices()
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "modes.json")
    with open(path, "w") as f:
        json.dump(DOC, f)
    store = ModeStore(path, devices)
    devices.modes = store
    devices.get("bulb_2").command({"state_on": 1, "brightness": 20, "hue": 30, "saturation": 80})
    devices.get("bulb_1").online = False

    class World:
        pass
    out = live.payload(config, World(), cfg, "v1", devices=devices, mode_store=store)
    lamp = next(e for e in out["elements"] if e["id"] == "lamp")
    check("a lamp is on when one bulb is on, and shows that bulb's light",
          lamp["state"] == "on" and lamp["light"]["hue"] == 30.0 and lamp["nodes"]["bulb_1"] == "offline",
          lamp)
    check("…with what all its bulbs can do", set(lamp["capabilities"]) ==
          {"state_on", "brightness", "color_temp", "hue", "saturation"}, lamp["capabilities"])
    one = next(e for e in out["elements"] if e["id"] == "one")
    check("a lamp whose only bulb is unreachable is offline", one["state"] == "offline", one)
    btns = next(e for e in out["elements"] if e["id"] == "btns")
    check("a modes element lists the group's modes and is labelled with its name",
          [m["id"] for m in btns["modes"]] == ["bright", "evening", "night"]
          and btns["label"] == "Corner light", btns)
    check("the config version follows config/modes.json too", out["config_version"].startswith("v1|"))
    doc["elements"].append({"id": "ghost", "kind": "modes", "at": [100, 400], "group": "ghost"})
    config, _ = fp_schema.validate_document(doc, cfg, {})
    out = live.payload(config, World(), cfg, "v1", devices=devices, mode_store=store)
    check("a modes element of an unknown group is reported",
          any("no group 'ghost'" in e for e in out["load_errors"]), out["load_errors"])

    try:
        from flask import Flask
    except ImportError:
        return
    from app import api
    from app.floorplan.store import FloorplanStore
    fp_path = os.path.join(tmp, "floorplan.json")
    with open(fp_path, "w") as f:
        json.dump(doc, f)
    devices.get("bulb_1").online = True
    svc = api.Services(dashboard_config={}, device_config=cfg, devices=devices,
                       floorplan_store=FloorplanStore(fp_path, cfg, {}), root=tmp, assets_dir=tmp)
    svc.tapo_ok = lambda: True
    app = Flask(__name__)
    api.register(app, svc)
    client = app.test_client()
    r = client.post("/api/floorplan/set", json={"group": "corner", "mode": "evening"})
    check("floorplan/set switches a group shown on the plan", r.status_code == 200
          and store.state("corner")["mode"] == "evening", r.get_json())
    r = client.post("/api/floorplan/set", json={"targets": ["bulb_1", "bulb_2"], "command": "toggle"})
    check("toggling a lamp with a bulb on switches all its bulbs off", r.status_code == 200 and
          not devices.get("bulb_1").record["state_on"] and not devices.get("bulb_2").record["state_on"],
          r.get_json())
    r = client.post("/api/floorplan/set", json={"targets": ["bulb_1"], "set": {"brightness": 40}})
    check("the popup's settings go to the bulbs", r.status_code == 200
          and devices.get("bulb_1").record["brightness"] == 40.0, r.get_json())
    r = client.post("/api/floorplan/set", json={"targets": ["bulb_1"], "set": {"volume": 4}})
    check("a field the bulb does not take is a 400", r.status_code == 400, r.get_json())
    r = client.post("/api/floorplan/set", json={"targets": ["plug_1"], "command": "on"})
    check("a device that is no lamp on the plan is refused", r.status_code == 403, r.get_json())
    r = client.post("/api/floorplan/set", json={"group": "tv", "mode": "x"})
    check("a group without buttons on the plan is refused", r.status_code == 403, r.get_json())


def main():
    print("Mode checks")
    for test in (test_schema, test_matching, test_plan_and_store, test_api, test_floorplan):
        test()
    failed = [name for name, passed, _ in RESULTS if not passed]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("failed:")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
