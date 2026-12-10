"""
Offline checks for the JSON API (app/api/), through Flask's test client.

Run from the repository root::

    python3 util/api_test.py

No browser, no broker, no InfluxDB and no hardware: the Zigbee and InfluxDB
clients are replaced by small fakes, and the automations file lives in a
temporary directory. What is being checked is what the frontend relies on:
that every route answers JSON (errors included), that a missing feature
answers 503 with its name, that the presentation config never carries the
InfluxDB token, that the automation buttons and the editor's save, preview
and delete do what the Dash versions did, and that the validator's messages
come back attached to the right part of the form.

It replaced util/automations_ui_test.py, which tested the Dash tab and went
with it at the switch-over.
"""

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
from flask import Flask

from app import api
from app.api import automations as api_automations
from app.automation import schema, store
from app.automation.state import WorldState, field_catalog

# ---------------------------------------------------------------------- #
#  Fixtures                                                              #
# ---------------------------------------------------------------------- #
DEVICES = {
    "nRF52_3": {"name": "Living Room", "role": "sensor", "type": "BLE", "id": "D1:A2:B3:C4:D5:E6",
                "read_interval_sec": 5, "bucket": "sensor_data_nRF52_3",
                "measurements": {"Temperature": "C", "Humidity": "%",
                                 "DewPoint": "C", "AbsoluteHumidity": "g/m3",
                                 "Battery": "%"}},
    "aqara_door_1": {"name": "Window", "role": "sensor", "type": "zigbee",
                     "device_class": "contact", "id": "0xdddd",
                     "bucket": "sensor_data_aqara_door_1",
                     "measurements": {"contact": "bool", "battery": "%"}},
    "plug_1": {"name": "TV", "role": "actuator", "type": "zigbee",
               "device_class": "plug", "id": "0xaaaa", "bucket": "sensor_data_plug_1",
               "measurements": {"state_on": "onoff", "power": "W", "linkquality": "lqi"}},
    "plug_2": {"name": "Corner Light", "role": "actuator", "type": "zigbee",
               "device_class": "plug", "id": "0xbbbb",
               "measurements": {"state_on": "onoff", "power": "W"}},
    "remote_1": {"name": "Remote", "role": "remote", "type": "zigbee",
                 "id": "0xcccc", "measurements": {"action": "event", "battery": "%"},
                 "actions": {"1_single": [{"target": "plug_1", "command": "toggle"}]}},
}
CATALOG = field_catalog(DEVICES)

DASHBOARD = {
    "influx": {"url": "http://x", "token": "SECRET-TOKEN", "org": "home",
               "bucket": "sensor_data"},
    "server": {"host": "0.0.0.0", "port": 5000},
    "timezone": "Europe/Berlin",
    "dashboard": {
        "sections": ["plots"],
        "plots": {"default_range": "-24h", "target_max_points": 100,
                  "presets": [{"label": "1D", "value": "-24h"}],
                  "panels": [{"field": "Temperature", "title": "T", "unit": "°C"}]},
    },
}

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(f"  {'ok  ' if condition else 'FAIL'} {name}"
          + ("" if condition or not detail else f"\n       {detail}"))


def section(title):
    print(f"\n{title}")


class FakeZigbee:
    """The parts of ZigbeeClient the API uses, with a settable cache."""

    def __init__(self, connected=True):
        self.connected = connected
        self.states = {}
        self.times = {}
        self.online = {}
        self.published = []

    def set(self, node, state, online=None, at=None):
        self.states[node] = dict(state)
        self.times[node] = time.time() if at is None else at
        if online is not None:
            self.online[node] = online

    def get_state(self, node):
        return dict(self.states.get(node, {}))

    def get_state_time(self, node):
        return self.times.get(node)

    def is_online(self, node, stale_after=None):
        if self.online.get(node) is False:
            return False
        last = self.times.get(node)
        if stale_after and last is not None:
            return (time.time() - last) < stale_after
        return self.online.get(node)

    def snapshot(self, node):
        return {"state": self.get_state(node), "online": self.is_online(node),
                "last_seen": self.get_state_time(node)}

    def publish_set(self, node=None, payload=None, **kwargs):
        if not self.connected:
            return False
        self.published.append((node, payload))
        # Echo, as Zigbee2MQTT would.
        state = self.get_state(node)
        if payload.get("state") == "TOGGLE":
            state["state"] = "OFF" if state.get("state") == "ON" else "ON"
        elif "state" in payload:
            state["state"] = payload["state"]
        self.set(node, state)
        return True


class _Record:
    def __init__(self, field, value, moment):
        self._field, self._value, self._time = field, value, moment

    def get_field(self):
        return self._field

    def get_value(self):
        return self._value

    def get_time(self):
        return self._time


class _Table:
    def __init__(self, records):
        self.records = records


class FakeQueryApi:
    def __init__(self, latest, frame):
        self.latest, self.frame = latest, frame
        self.queries = []

    def query(self, query, org=None):
        self.queries.append(query)
        bucket = query.split('bucket: "')[1].split('"')[0]
        return [_Table([_Record(f, v, t) for f, (v, t) in self.latest.get(bucket, {}).items()])]

    def query_data_frame(self, org=None, query=None):
        self.queries.append(query)
        return self.frame.copy()


class FakeInflux:
    def __init__(self, up=True, latest=None, frame=None):
        self.up = up
        self.api = FakeQueryApi(latest or {}, frame if frame is not None else pd.DataFrame())

    def ping(self):
        if not self.up:
            raise ConnectionError("down")
        return True

    def query_api(self):
        return self.api


def automation(**overrides):
    base = {
        "id": "auto_one", "name": "Corner light at 11", "enabled": True,
        "trigger": {"kind": "time_of_day", "at": "11:00", "days": list(schema.ALL_DAYS)},
        "conditions": [{"kind": "device", "device": "plug_1", "field": "state_on",
                        "op": "==", "value": 1}],
        "actions": [{"target": "plug_2", "command": "on"}],
        "min_interval_sec": 0, "notes": "",
    }
    base.update(overrides)
    return schema.require_valid(base, CATALOG)


def make_app(tmp, zigbee=None, influx=None, dashboard=None, automations=None,
             status=None):
    """A Flask app with the API mounted, as webservice.py mounts it."""
    path = os.path.join(tmp, "automations.json")
    store.save(automations if automations is not None else [automation()], path)
    status_path = os.path.join(tmp, "status.json")
    if status is not None:
        with open(status_path, "w") as f:
            json.dump(status, f)
    zigbee = zigbee if zigbee is not None else FakeZigbee()
    world = WorldState(DEVICES, zigbee_client=zigbee, timezone="Europe/Berlin")
    svc = api.Services(
        dashboard_config=dashboard or DASHBOARD, device_config=DEVICES,
        influx_client=influx, influx_org="home", zigbee_client=zigbee,
        world=world, automation_store=store.AutomationStore(path, DEVICES, CATALOG),
        floorplan_store=None, catalog=CATALOG, status_path=status_path,
        root=tmp, assets_dir=tmp,
    )
    app = Flask(__name__)
    api.register(app, svc)
    return app.test_client(), svc


# ---------------------------------------------------------------------- #
#  Capabilities, config, errors                                          #
# ---------------------------------------------------------------------- #
def test_shell_routes():
    section("capabilities, config and errors")
    with tempfile.TemporaryDirectory() as tmp:
        client, _svc = make_app(tmp, influx=FakeInflux(up=False))
        r = client.get("/api/capabilities")
        body = r.get_json()
        check("capabilities answers", r.status_code == 200 and body["ok"], body)
        check("it names the mode and every feature",
              body["mode"] == "live" and {"influx", "zigbee", "write_config", "system"}
              <= set(body["features"]), body)
        check("a dead InfluxDB reads as unavailable", body["features"]["influx"] is False)
        check("the broker reads as connected", body["features"]["zigbee"] is True)
        check("reasons come along, for the greyed-out tooltips",
              "influx" in body["reasons"])
        check("the API is mounted only at /api (the /app/api copy is gone)",
              client.get("/app/api/capabilities").status_code == 404)

        r = client.get("/api/config")
        text = r.get_data(as_text=True)
        body = r.get_json()
        check("config answers", r.status_code == 200, text[:200])
        check("config never carries the InfluxDB token or its block",
              "SECRET-TOKEN" not in text and "influx" not in body and "server" not in body)
        check("config does not leak Zigbee ids or remote mappings",
              "0xaaaa" not in text and "1_single" not in text)
        check("units come in display form",
              body["devices"]["nRF52_3"]["fields"]["Temperature"]["unit"] == "°C")
        check("derived fields are listed and marked",
              body["devices"]["nRF52_3"]["fields"]["DewPoint"]["derived"] is True)

        r = client.get("/api/nothing-here")
        check("an unknown API route is a JSON 404",
              r.status_code == 404 and r.get_json()["ok"] is False)

        r = client.get("/api/series?fields=Temperature")
        body = r.get_json()
        check("a route that needs a missing feature answers 503 with its name",
              r.status_code == 503 and body["feature"] == "influx", body)
        r = client.get("/api/advisor")
        check("the advisor needs InfluxDB first", r.status_code == 503)

        client, _ = make_app(tmp, influx=FakeInflux())
        r = client.get("/api/advisor")
        check("with no advisor block, api/advisor is a 404 rather than a crash",
              r.status_code == 404 and "not configured" in r.get_json()["error"])


# ---------------------------------------------------------------------- #
#  Series                                                                #
# ---------------------------------------------------------------------- #
def test_series():
    section("series")
    now = datetime.now(timezone.utc)
    frame = pd.DataFrame({
        "_time": [now - timedelta(minutes=10), now - timedelta(minutes=5), now],
        "_field": ["Temperature", "Temperature", "Humidity"],
        "_value": [21.0, float("nan"), 55.0],
    })
    with tempfile.TemporaryDirectory() as tmp:
        influx = FakeInflux(frame=frame)
        client, _ = make_app(tmp, influx=influx)

        check("fields are required", client.get("/api/series").status_code == 400)
        r = client.get('/api/series?fields=Temp")|>drop()')
        check("a field name that is not an identifier is refused (Flux injection)",
              r.status_code == 400, r.get_json())
        check("a malformed range is refused",
              client.get("/api/series?fields=Temperature&range=yesterday").status_code == 400)

        r = client.get("/api/series?fields=Temperature,Humidity&range=-24h")
        body = r.get_json()
        check("a relative range answers", r.status_code == 200 and body["ok"], body)
        living = next(s for s in body["series"] if s["node"] == "nRF52_3")
        temps = living["fields"].get("Temperature", {})
        check("NaN points are dropped (they are not valid JSON)",
              temps.get("v") == [21.0], temps)
        check("times are naive local strings, as Plotly draws them",
              temps.get("t") and "T" not in temps["t"][0] and "+" not in temps["t"][0], temps)
        check("the window comes back for the axis and the From/To boxes",
              {"start", "stop", "input_start", "input_stop"} <= set(body["window"]))
        check("24 h at 100 points aggregates (864 s windows)",
              living["aggregate_seconds"] == 864, living["aggregate_seconds"])
        check("the aggregation went into the query",
              any("aggregateWindow(every: 864s" in q for q in influx.api.queries))

        plug_frame = pd.DataFrame({
            "_time": [now - timedelta(minutes=m) for m in (50, 40, 30, 20, 10)],
            "_field": ["state_on"] * 5,
            "_value": [1.0, 1.0, 0.0, 0.0, 1.0],
        })
        influx_plug = FakeInflux(frame=plug_frame)
        client_plug, _ = make_app(tmp, influx=influx_plug)
        body = client_plug.get("/api/series?fields=state_on&nodes=plug_1&range=-24h").get_json()
        line = body["series"][0]["fields"].get("state_on", {})
        check("a plug's state_on is a step line of its changes, never averaged",
              line.get("step") is True and line.get("v") == [1.0, 0.0, 1.0, 1.0]
              and not any("aggregateWindow" in q for q in influx_plug.api.queries), line)

        r = client.get("/api/series?fields=Temperature&start=2026-11-30 10:00:00"
                       "&stop=2026-11-30 11:00:00")
        body = r.get_json()
        check("naive start/stop are read as local time",
              r.status_code == 200 and body["window"]["start_utc"] == "2026-11-30T09:00:00Z",
              body.get("window"))
        r = client.get("/api/series?fields=Temperature&start=2026-11-30T10:00:00Z"
                       "&stop=2026-11-30T10:30:00Z")
        body = r.get_json()
        check("start/stop with Z are taken as UTC",
              body["window"]["start_utc"] == "2026-11-30T10:00:00Z", body.get("window"))
        check("a 30 min window at 100 points aggregates to 18 s windows",
              body["series"][0]["aggregate_seconds"] == 18, body["series"][0])
        r = client.get("/api/series?fields=Temperature&start=2026-11-30T11:00:00Z"
                       "&stop=2026-11-30T10:00:00Z")
        check("a reversed range is refused", r.status_code == 400)


# ---------------------------------------------------------------------- #
#  Sensors                                                               #
# ---------------------------------------------------------------------- #
def test_sensors():
    section("sensors")
    now = datetime.now(timezone.utc)
    latest = {
        "sensor_data_nRF52_3": {
            "Temperature": (21.456, now - timedelta(seconds=20)),
            "Battery": (83.0, now - timedelta(seconds=20)),
        },
        "sensor_data_aqara_door_1": {
            "contact": (False, now - timedelta(hours=3)),
            "battery": (87.0, now - timedelta(hours=3)),
        },
    }
    with tempfile.TemporaryDirectory() as tmp:
        client, _ = make_app(tmp, influx=FakeInflux(latest=latest))
        r = client.get("/api/sensors")
        body = r.get_json()
        check("sensors answers", r.status_code == 200 and body["ok"], body)
        by_node = {s["node"]: s for s in body["sensors"]}
        living, window = by_node.get("nRF52_3"), by_node.get("aqara_door_1")
        check("only sensors are listed", set(by_node) == {"nRF52_3", "aqara_door_1"}, list(by_node))
        check("a fresh sensor is not stale", living and living["stale"] is False)
        check("a sensor silent for hours is stale", window and window["stale"] is True)
        check("a BLE battery is shown in %",
              living["battery"]["text"] == "83 %", living["battery"])
        check("a Zigbee battery is shown in %", window["battery"]["text"] == "87 %")
        temp = next(m for m in living["measurements"] if m["field"] == "Temperature")
        check("numbers are written with their display unit", temp["text"] == "21.46 °C", temp)
        hum = next(m for m in living["measurements"] if m["field"] == "Humidity")
        check("a field with no data says so", hum["text"] == "—" and hum["time_text"] == "no data")
        contact = next(m for m in window["measurements"] if m["field"] == "contact")
        check("a contact reading uses the device's labels", contact["text"] == "open", contact)


# ---------------------------------------------------------------------- #
#  Actuators                                                             #
# ---------------------------------------------------------------------- #
def test_actuators():
    section("actuators")
    with tempfile.TemporaryDirectory() as tmp:
        zigbee = FakeZigbee()
        zigbee.set("plug_1", {"state": "ON", "power": 41.25, "linkquality": 120})
        zigbee.set("plug_2", {"state": "OFF"}, online=False)
        zigbee.set("remote_1", {"action": "1_single", "battery": 90})
        client, _ = make_app(tmp, zigbee=zigbee)

        body = client.get("/api/actuators").get_json()
        acts = {a["node"]: a for a in body["actuators"]}
        check("actuators answers with both lists", set(acts) == {"plug_1", "plug_2"}
              and len(body["remotes"]) == 1, body)
        check("the original 'devices' list is kept for scripts",
              {d["node"] for d in body["devices"]} == {"plug_1", "plug_2", "remote_1"})
        check("an ON plug reads on", acts["plug_1"]["switch"] == "on")
        check("an unreachable plug reads offline", acts["plug_2"]["switch"] == "offline")
        check("telemetry is written out", acts["plug_1"]["telemetry"] == ["41.2 W", "lqi 120"]
              or acts["plug_1"]["telemetry"] == ["41.3 W", "lqi 120"], acts["plug_1"])
        remote = body["remotes"][0]
        check("a remote shows its last press and mappings",
              remote["last_action"] == "1_single" and remote["mapped"] == 1
              and remote["battery_text"] == "90 %", remote)

        r = client.post("/api/actuators/set", json={"target": "nRF52_3", "command": "on"})
        check("a sensor cannot be switched", r.status_code == 403)
        r = client.post("/api/actuators/set", json={"target": "remote_1", "command": "on"})
        check("a remote cannot be switched", r.status_code == 403)
        r = client.post("/api/actuators/set", json={"target": "plug_1", "command": "dim"})
        check("an unknown command is refused", r.status_code == 400)

        r = client.post("/api/actuators/set", json={"target": "plug_1", "command": "toggle"})
        body = r.get_json()
        check("a toggle goes out through the dispatcher",
              r.status_code == 200 and zigbee.published[-1] == ("plug_1", {"state": "TOGGLE"}),
              (body, zigbee.published))
        check("the answer carries the echoed state", body["actuator"]["switch"] == "off", body)
        check("an actuator lists what it can do",
              "state_on" in body["actuator"]["capabilities"] and body["actuator"]["reachable"], body)

        r = client.post("/api/actuators/set", json={"target": "plug_1", "set": {"state_on": 1}})
        check("a generic command goes out through the interface",
              r.status_code == 200 and zigbee.published[-1] == ("plug_1", {"state": "ON"}),
              (r.get_json(), zigbee.published))
        r = client.post("/api/actuators/set", json={"target": "plug_1", "set": {"brightness": 40}})
        check("a generic command the device cannot do is refused", r.status_code == 400,
              r.get_json())

        zigbee.connected = False
        r = client.post("/api/actuators/set", json={"target": "plug_1", "command": "on"})
        check("with the broker down, switching is a 503 naming zigbee",
              r.status_code == 503 and r.get_json()["feature"] == "zigbee")
        check("and the list still answers", client.get("/api/actuators").status_code == 200)


# ---------------------------------------------------------------------- #
#  Automations: list and buttons                                         #
# ---------------------------------------------------------------------- #
def test_automation_list():
    section("automations: list and buttons")
    second = automation(id="auto_two", name="Second", enabled=False)
    status = {"heartbeat": time.time(), "automations": {
        "auto_one": {"last_fired": time.time() - 60, "fire_count": 2,
                     "last_skipped": {"at": time.time() - 5, "reason": "sensor stale"}},
    }}
    with tempfile.TemporaryDirectory() as tmp:
        zigbee = FakeZigbee()
        client, svc = make_app(tmp, zigbee=zigbee, automations=[automation(), second],
                               status=status)
        body = client.get("/api/automations").get_json()
        check("the list answers with a config_version", body["ok"] and body["config_version"])
        check("the engine reads as alive", body["engine"]["state"] == "ok", body["engine"])
        metas = {a["id"]: a["meta"]["kind"] for a in body["automations"]}
        check("a skip newer than the last fire is the news", metas["auto_one"] == "skipped", metas)
        check("a disarmed automation that never fired reads 'off'", metas["auto_two"] == "off")
        check("each carries its summary", "Corner Light" in body["automations"][0]["summary"])
        version = body["config_version"]

        r = client.post("/api/automations/auto_two/toggle")
        check("toggle arms it", r.status_code == 200 and svc.automation_store.get("auto_two")["enabled"])
        on_disk = store.load(svc.automation_store.path, CATALOG)[0]
        check("…in the file, which is what the engine reads",
              next(a for a in on_disk if a["id"] == "auto_two")["enabled"] is True)
        check("the config_version changes with it",
              client.get("/api/automations").get_json()["config_version"] != version)

        r = client.post("/api/automations/auto_two/move", json={"offset": -1})
        check("move up", r.status_code == 200 and
              [a["id"] for a in svc.automation_store.snapshot()] == ["auto_two", "auto_one"])
        r = client.post("/api/automations/auto_two/move", json={"offset": -1})
        check("moving past the top does nothing, quietly",
              r.status_code == 200 and r.get_json()["message"] is None)
        check("a bad offset is refused",
              client.post("/api/automations/auto_two/move", json={"offset": 3}).status_code == 400)

        r = client.post("/api/automations/auto_one/run")
        check("Run now sends the actions",
              r.status_code == 200 and ("plug_2", {"state": "ON"}) in zigbee.published,
              r.get_json())
        check("an unknown id is a 404",
              client.post("/api/automations/nope/toggle").status_code == 404)
        zigbee.connected = False
        r = client.post("/api/automations/auto_one/run")
        check("Run now with the broker down is a 503 naming zigbee",
              r.status_code == 503 and r.get_json()["feature"] == "zigbee")

        svc.config_writable = lambda: False
        r = client.post("/api/automations/auto_one/toggle")
        check("a read-only config directory makes toggle a 503 naming write_config",
              r.status_code == 503 and r.get_json()["feature"] == "write_config")

    with tempfile.TemporaryDirectory() as tmp:
        client, _ = make_app(tmp)
        body = client.get("/api/automations").get_json()
        check("no status file means the engine has never reported",
              body["engine"]["state"] == "never")
        client, _ = make_app(tmp, status={"heartbeat": time.time() - 600})
        check("an old heartbeat means it stopped",
              client.get("/api/automations").get_json()["engine"]["state"] == "stopped")


# ---------------------------------------------------------------------- #
#  Automations: editor                                                   #
# ---------------------------------------------------------------------- #
def test_editor_catalog_and_preview():
    section("automations: catalog and preview")
    with tempfile.TemporaryDirectory() as tmp:
        zigbee = FakeZigbee()
        zigbee.set("plug_1", {"state": "ON"})
        zigbee.set("aqara_door_1", {"contact": True})
        client, svc = make_app(tmp, zigbee=zigbee)
        svc.world.update("nRF52_3", {"Temperature": 21.4})

        body = client.get("/api/automations/catalog").get_json()
        fields = {(f["device"], f["field"]): f for f in body["fields"]}
        check("the catalog lists editable fields", ("nRF52_3", "Temperature") in fields)
        check("event fields are not offered", ("remote_1", "action") not in fields)
        contact = fields[("aqara_door_1", "contact")]
        check("a contact's options are real booleans with the device's labels",
              contact["options"] == [{"label": "closed", "value": True},
                                     {"label": "open", "value": False}], contact)
        check("a number field carries its unit", fields[("nRF52_3", "Temperature")]["unit"] == "°C")
        check("actions can address only actuators",
              [t["value"] for t in body["targets"]] == ["plug_2", "plug_1"], body["targets"])
        check("a new-automation skeleton comes along, disarmed",
              body["new"]["enabled"] is False and body["new"]["id"] is None)

        def preview(**payload):
            return client.post("/api/automations/preview", json=payload).get_json()

        out = preview(trigger={"kind": "threshold", "device": "nRF52_3",
                               "field": "Temperature", "direction": "above", "value": 24})
        check("a threshold preview shows the value and where it is",
              "21.4 °C" in out["trigger"]["text"] and "below the threshold" in out["trigger"]["text"],
              out)
        out = preview(condition={"kind": "device", "device": "plug_1", "field": "state_on",
                                 "op": "==", "value": 1})
        check("a condition that holds says so, in green",
              out["condition"]["holds"] is True and out["condition"]["tone"] == "ok", out)
        out = preview(condition={"kind": "device", "device": "aqara_door_1", "field": "contact",
                                 "op": "==", "value": False})
        check("…and one that does not, too", out["condition"]["holds"] is False, out)
        out = preview(condition={"kind": "device", "device": "plug_1", "field": "state_on",
                                 "op": "==", "value": None})
        check("an incomplete condition just shows the reading",
              out["condition"]["text"].startswith("currently ON")
              and out["condition"]["holds"] is None, out)
        out = preview()
        check("an empty body is fine", out["ok"] and out["trigger"]["text"] == "")


def test_editor_save():
    section("automations: save and delete")
    with tempfile.TemporaryDirectory() as tmp:
        client, svc = make_app(tmp)
        new = {
            "id": None, "name": "  Lamp at dusk ", "enabled": False, "notes": "",
            "trigger": {"kind": "state_change", "device": "aqara_door_1",
                        "field": "contact", "to": False},
            "conditions": [], "actions": [{"targets": ["plug_1", "plug_2"], "command": "on"}],
        }
        r = client.post("/api/automations", json=new)
        body = r.get_json()
        check("a valid new automation is saved", r.status_code == 200 and body["ok"], body)
        saved = body.get("automation") or {}
        check("it gets an id from the store", str(saved.get("id", "")).startswith("auto_"))
        check("it is in the file", svc.automation_store.get(saved.get("id")) is not None)
        check("the name is trimmed", saved.get("name") == "Lamp at dusk")

        broken = dict(new, trigger={"kind": "threshold", "device": "nRF52_3",
                                    "field": "Temperature", "direction": "above",
                                    "value": None},
                      actions=[{"command": "on"}], name="")
        r = client.post("/api/automations", json=broken)
        body = r.get_json()
        check("an invalid one is a 400 listing every problem",
              r.status_code == 400 and len(body["errors"]) >= 3, body)
        check("messages lose the 'automation …:' prefix",
              not any(m.startswith("automation") for m in body["errors"]), body["errors"])
        fe = body.get("field_errors", {})
        check("problems are attached to the part of the form they are about",
              {"name", "trigger", "actions.0"} <= set(fe), fe)
        check("nothing was written", len(svc.automation_store.snapshot()) == 2)

        hand_written = dict(automation(), min_interval_sec=300)
        svc.automation_store.upsert(hand_written)
        r = client.put("/api/automations/auto_one",
                       json={k: v for k, v in automation(name="Renamed").items()
                             if k != "min_interval_sec"})
        check("PUT replaces it", r.status_code == 200
              and svc.automation_store.get("auto_one")["name"] == "Renamed", r.get_json())
        check("…keeping what the form has no input for",
              svc.automation_store.get("auto_one")["min_interval_sec"] == 300)
        check("PUT on an unknown id is a 404",
              client.put("/api/automations/nope", json=automation()).status_code == 404)

        r = client.delete(f"/api/automations/{saved.get('id')}")
        check("DELETE removes it", r.status_code == 200
              and svc.automation_store.get(saved.get("id")) is None)
        check("DELETE twice is a 404",
              client.delete(f"/api/automations/{saved.get('id')}").status_code == 404)


def test_error_fields():
    section("validation messages -> form parts")
    cases = {
        "automation 'X': \"name\" must not be empty": "name",
        "automation: \"name\" must not be empty": "name",
        "automation #2: trigger \"at\" must be HH:MM, got '25:00'": "trigger",
        "automation 'X': a threshold trigger needs a \"device\"": "trigger",
        "automation 'X': condition 1 needs a \"value\"": "conditions.0",
        "automation 'X': action 3 targets unknown device 'zz'": "actions.2",
        "automation 'X': \"actions\" must be a non-empty list": "actions",
        "automation 'X': unknown device 'zz'": None,
    }
    for message, expected in cases.items():
        got = api_automations.error_field(message)
        check(f"{expected!s:13} <- {api_automations.strip_label(message)[:50]}",
              got == expected, got)


# ---------------------------------------------------------------------- #
#  System and floorplan                                                  #
# ---------------------------------------------------------------------- #
def test_system():
    section("system")
    with tempfile.TemporaryDirectory() as tmp:
        client, _ = make_app(tmp)
        body = client.get("/api/system").get_json()
        check("system answers", body["ok"] and "python" in body and "uptime" in body, body)
        r = client.post("/api/system/update")
        check("update writes the trigger file the updater watches",
              r.status_code == 200 and os.path.exists(os.path.join(tmp, ".update_trigger")))
        check("…and says so next time", client.get("/api/system").get_json()["update_pending"])
        r = client.get("/api/floorplan")
        check("with no floorplan store, api/floorplan is a JSON 404",
              r.status_code == 404 and r.get_json()["ok"] is False)


# ---------------------------------------------------------------------- #
#  Tapo bulbs                                                            #
# ---------------------------------------------------------------------- #
def test_bulbs():
    section("bulbs")
    from app.devices import Devices
    bulb_cfg = {"name": "Bath", "role": "actuator", "type": "tapo", "device_class": "light",
                "id": "192.0.2.41", "bucket": "sensor_data_bath",
                "measurements": {"state_on": "onoff", "brightness": "%",
                                 "color_mode": "category", "color_temp": "K",
                                 "hue": "deg", "saturation": "%", "power": "W"}}
    devices_cfg = {**DEVICES, "bath": bulb_cfg}
    catalog = field_catalog(devices_cfg)
    zigbee = FakeZigbee()
    devices = Devices(devices_cfg, zigbee_client=zigbee)
    bulb = devices.get("bath")
    bulb.state = {"is_on": True, "brightness": 60, "color_temp": 2700, "hue": 0,
                  "saturation": 0, "model": "L430C"}
    bulb.reachable, bulb.last_seen = True, time.time()
    bulb.info = {"model": "L430C", "rssi": -61, "firmware": "1.0.9", "cloud": False,
                 "auto_update": False, "power_on": "last_state", "overheated": True}
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "automations.json")
        store.save([], path)
        world = WorldState(devices_cfg, zigbee_client=zigbee, devices=devices)
        svc = api.Services(
            dashboard_config=DASHBOARD, device_config=devices_cfg, zigbee_client=zigbee,
            devices=devices, world=world,
            automation_store=store.AutomationStore(path, devices_cfg, catalog),
            catalog=catalog, root=tmp, assets_dir=tmp)
        app = Flask(__name__)
        api.register(app, svc)
        client = app.test_client()

        body = client.get("/api/actuators").get_json()
        entry = next((a for a in body["actuators"] if a["node"] == "bath"), None)
        check("a bulb is listed with the actuators", entry is not None, body["actuators"])
        check("…switched on, with brightness, colour temperature and power",
              entry["switch"] == "on" and entry["telemetry"][:2] == ["60 %", "2700 K"]
              and any(bit.endswith(" W") for bit in entry["telemetry"]), entry)
        check("…its warnings, details and firmware state",
              entry["warnings"] == ["overheated"] and "-61 dBm" in entry["details"]
              and entry["firmware"]["cloud"] is False and entry["feature"] == "tapo", entry)

        fields = client.get("/api/config").get_json()["devices"]["bath"]["fields"]
        check("the config marks a bulb's fields as recorded on change",
              fields["brightness"]["on_change"] and fields["power"]["derived"]
              and fields["color_temp"]["mode"] == "white"
              and fields["reachable"]["kind"] == "onoff" and fields["reachable"]["on_change"]
              and not client.get("/api/config").get_json()["devices"]["plug_1"]["fields"]["power"]["on_change"],
              fields)
        check("the world state reads a bulb from its live view",
              world.read("bath", "brightness").value == 60.0, world.read("bath", "brightness"))

        r = client.post("/api/actuators/set", json={"target": "bath", "command": "on"})
        check("without python-kasa or an account, a bulb is a 503 naming tapo",
              r.status_code == 503 and r.get_json()["feature"] == "tapo", r.get_json())
        r = client.post("/api/actuators/firmware", json={"target": "plug_1", "action": "check"})
        check("a plug has no firmware button", r.status_code == 400, r.get_json())


def main():
    print("API checks")
    for test in (test_shell_routes, test_series, test_sensors, test_actuators, test_bulbs,
                 test_automation_list, test_editor_catalog_and_preview,
                 test_editor_save, test_error_fields, test_system):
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
