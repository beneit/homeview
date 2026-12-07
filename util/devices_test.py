"""
Offline checks for the device interfaces (app/devices/).

Run from the repository root::

    python3 util/devices_test.py

No broker, no Bluetooth adapter, no GPIO. Recorded raw payloads are fed to
each interface, and the record it makes is compared with what the recorder
wrote before the interfaces existed (the old producer quirks plus the old
writer task's filtering and deriving, reproduced below as the reference),
with the config changes of the devices design applied: ``state`` is
``state_on`` now, and DewPoint/AbsoluteHumidity are listed.
"""

import asyncio
import os
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.automation.state import WorldState, field_catalog
from app.devices import CommandError, Devices, build, derive
from app.devices.commands import dispatch_specs, spec_command
from app.devices.ble.nrf import MANUFACTURER_ID, NrfSensor, decode_ble_data
from app.devices.ble.scanner import BleScanner
from app.devices.dht import DhtDevice
from app.devices.zigbee import remote as remote_module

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
#  Fixtures                                                              #
# ---------------------------------------------------------------------- #
CLIMATE = {"Temperature": "C", "Humidity": "%RH", "DewPoint": "C",
           "AbsoluteHumidity": "g/m3", "Battery": "12BitADC"}
PLUG = {"state_on": "onoff", "power": "W", "current": "A", "voltage": "V",
        "energy": "kWh", "linkquality": "lqi"}
CONTACT = {"contact": "bool", "battery": "%", "linkquality": "lqi",
           "device_temperature": "C", "voltage": "mV",
           "power_outage_count": "count", "trigger_count": "count"}
REMOTE = {"action": "event", "battery": "%", "linkquality": "lqi"}

DEVICES = {
    "nRF52_3": {"name": "Living Room", "role": "sensor", "type": "BLE", "id": 3,
                "read_interval_sec": 5, "measurements": dict(CLIMATE)},
    "dht": {"name": "Hall", "role": "sensor", "type": "DHT11", "id": "dht11_1",
            "read_interval_sec": 0.01,
            "measurements": {"Temperature": "C", "Humidity": "%RH", "DewPoint": "C"}},
    "door": {"name": "Window", "role": "sensor", "type": "zigbee",
             "device_class": "contact", "id": "0xdddd", "measurements": dict(CONTACT)},
    "plug_1": {"name": "TV", "role": "actuator", "type": "zigbee",
               "device_class": "plug", "id": "0xaaaa", "measurements": dict(PLUG)},
    "plug_2": {"name": "Lamp", "role": "actuator", "type": "zigbee",
               "device_class": "plug", "id": "0xbbbb", "measurements": dict(PLUG)},
    "remote_1": {"name": "Remote", "role": "remote", "type": "zigbee",
                 "device_class": "scene_switch", "id": "0xcccc",
                 "measurements": dict(REMOTE),
                 "actions": {"1_single": [{"target": "plug_1", "command": "toggle"}],
                             "2_single": [{"targets": ["plug_1", "plug_2"], "command": "off"}],
                             "3_single": [{"target": "plug_1",
                                           "payload": {"state": "ON", "power_on_behavior": "on"}}]}},
}


# ---------------------------------------------------------------------- #
#  The reference: what recorder.py wrote before app/devices/             #
# ---------------------------------------------------------------------- #
OLD_FLOAT_FIELDS = {"current", "energy", "energy_month", "energy_today",
                    "energy_yesterday", "power", "voltage"}


def old_pipeline(cfg, data):
    """normalise_zigbee_payload (zigbee) + influx_writer_task's reformatting,
    with the old config (``state`` instead of ``state_on``)."""
    payload = dict(data)
    if cfg.get("type") == "zigbee":
        if cfg.get("role") == "actuator":
            for field in OLD_FLOAT_FIELDS:
                v = payload.get(field)
                if isinstance(v, int) and not isinstance(v, bool):
                    payload[field] = float(v)
        payload = {k: v for k, v in payload.items() if isinstance(v, (int, float, bool, str))}
    measurements = dict(cfg["measurements"])
    if "state_on" in measurements:
        measurements = {("state" if k == "state_on" else k): v for k, v in measurements.items()}
    measurements = {k: v for k, v in measurements.items()
                    if k not in ("DewPoint", "AbsoluteHumidity")}
    expected = {k.lower() for k in measurements}
    for field in list(payload):
        if field.lower() not in expected:
            payload.pop(field)
    if "temperature" in expected and "humidity" in expected:
        t, h = payload.get("Temperature"), payload.get("Humidity")
        if t is not None and h is not None:
            payload["DewPoint"] = derive.calculate_dew_point(t, h)
            payload["AbsoluteHumidity"] = derive.calculate_absolute_humidity(t, h)
    if isinstance(payload.get("state"), str):
        payload["state_on"] = 1.0 if payload["state"].upper() == "ON" else 0.0
    if payload.get("action") in ("", None):
        payload.pop("action", None)
    # What reached InfluxDB: None fields are not written; "state" is no longer.
    payload.pop("state", None)
    return {k: v for k, v in payload.items() if v is not None}


def same(a, b):
    """Equal, with types (1.0 vs 1 and True vs 1 differ in InfluxDB)."""
    return a == b and all(type(a[k]) is type(b[k]) for k in a)


class FakeAdvertisement:
    def __init__(self, node_id, flags, battery, temp, hum):
        self.manufacturer_data = {MANUFACTURER_ID: struct.pack(
            "<HBHhH", node_id, flags, battery, int(round(temp * 100)), int(round(hum * 100)))}


class FakeZigbee:
    """What the interfaces use of ZigbeeClient."""

    def __init__(self):
        self.published = []
        self.states = {}
        self.times = {}
        self.connected = True

    def publish_set(self, node=None, payload=None, zigbee_id=None, wait_for_ack=0.0):
        self.published.append((node, dict(payload)))
        return True

    def get_state(self, node):
        return dict(self.states.get(node, {}))

    def get_state_time(self, node):
        return self.times.get(node)

    def is_online(self, node, stale_after=None):
        return True


# ---------------------------------------------------------------------- #
#  Records                                                               #
# ---------------------------------------------------------------------- #
def test_ble():
    section("BLE nRF52")
    sensor = build("nRF52_3", DEVICES["nRF52_3"])
    check("BLE builds an NrfSensor", isinstance(sensor, NrfSensor))
    for flags, label in ((0b11, "a good reading"), (0b10, "a reading with the sensor flagged bad")):
        decoded = decode_ble_data(FakeAdvertisement(3, flags, 2950, 21.37, 48.2))
        new = sensor.to_record(decoded)
        old = old_pipeline(DEVICES["nRF52_3"], decoded)
        check(f"{label}: the same record as before", same(new, old), (new, old))
    decoded = decode_ble_data(FakeAdvertisement(3, 0b11, 2950, 21.37, 48.2))
    check("device_id, sensor_ok, batt_ok are not recorded (not listed)",
          not {"device_id", "sensor_ok", "batt_ok"} & set(sensor.to_record(decoded)))

    lean = build("x", {"type": "BLE", "id": 3,
                       "measurements": {"Temperature": "C", "Humidity": "%RH"}})
    check("DewPoint is not computed when it is not listed",
          set(lean.to_record(decoded)) == {"Temperature", "Humidity"}, lean.to_record(decoded))

    devices = Devices({"nRF52_3": DEVICES["nRF52_3"]})
    queue = []
    devices.emit = lambda node, record, persist=True: queue.append((node, record, persist))
    scanner = BleScanner({3: devices.get("nRF52_3")})
    adv = FakeAdvertisement(3, 0b11, 2950, 21.37, 48.2)
    scanner.on_advertisement(None, adv)
    scanner.on_advertisement(None, adv)
    scanner.on_advertisement(None, FakeAdvertisement(9, 0b11, 2950, 20, 40))
    check("the scanner drops the burst repeat and unknown nodes", len(queue) == 1, queue)
    scanner.last_recorded[3] -= 1.0
    scanner.on_advertisement(None, adv)
    check("…and accepts the next reading", len(queue) == 2, queue)
    check("queue items carry the persist flag", queue[0][2] is True, queue[0])


def test_dht():
    section("DHT11")

    class Driver:
        def read(self):
            return {"Temperature": 20.0, "Humidity": 45.0}

    raw = Driver().read()
    dht = build("dht", DEVICES["dht"])
    check("DHT11 builds a DhtDevice", isinstance(dht, DhtDevice) and not dht.push)
    check("the record has the listed derived field only",
          set(dht.to_record(raw)) == {"Temperature", "Humidity", "DewPoint"}, dht.to_record(raw))

    async def run():
        devices = Devices({"dht": DEVICES["dht"]})
        queue = asyncio.Queue()
        devices.attach(queue, asyncio.get_running_loop())
        device = devices.get("dht")
        device.driver = Driver()
        await device.start()
        item = await asyncio.wait_for(queue.get(), 2)
        await device.stop()
        return item

    node, record, persist = asyncio.run(run())
    check("the polling loop queues (node, record, persist)",
          node == "dht" and record["Temperature"] == 20.0 and persist is True, (node, record))


def test_zigbee():
    section("Zigbee")
    plug = build("plug_1", DEVICES["plug_1"])
    for raw, label in (
            ({"state": "ON", "power": 41.2, "current": 0.18, "voltage": 231,
              "energy": 12, "linkquality": 120, "child_lock": "UNLOCK",
              "update": {"state": "idle"}}, "a plug under load"),
            ({"state": "OFF", "power": 0, "current": 0, "voltage": 230.5,
              "energy": 12.01, "linkquality": 96}, "an idle plug")):
        new, old = plug.to_record(raw), old_pipeline(DEVICES["plug_1"], raw)
        check(f"{label}: the same record as before", same(new, old), (new, old))
    record = plug.to_record({"state": "OFF", "power": 0})
    check("state becomes state_on 0.0, a float like before",
          record.get("state_on") == 0.0 and type(record["state_on"]) is float, record)
    check("an idle power 0 is written as 0.0", type(record["power"]) is float, record)
    check("\"state\" is not recorded", "state" not in record)

    door = build("door", DEVICES["door"])
    raw = {"contact": True, "battery": 100, "linkquality": 72, "device_temperature": 21,
           "voltage": 3015, "power_outage_count": 2, "trigger_count": 33}
    check("a contact sensor: the same record as before",
          same(door.to_record(raw), old_pipeline(DEVICES["door"], raw)))

    remote = build("remote_1", DEVICES["remote_1"])
    for raw, label in (({"action": "1_single", "battery": 100, "linkquality": 40}, "a press"),
                       ({"action": "", "battery": 100, "linkquality": 40}, "a non-event message")):
        check(f"remote, {label}: the same record as before",
              same(remote.to_record(raw), old_pipeline(DEVICES["remote_1"], raw)),
              (remote.to_record(raw), old_pipeline(DEVICES["remote_1"], raw)))


def test_derive():
    section("derived values")
    record = derive.fill({"Temperature": 20.0, "AbsoluteHumidity": 8.0},
                         {"Temperature": "C", "AbsoluteHumidity": "g/m3", "Humidity": "%RH"})
    back = derive.calculate_absolute_humidity(20.0, record["Humidity"])
    check("RH is computed from T and absolute humidity", abs(back - 8.0) < 1e-9, record)
    record = derive.fill({"Temperature": 20.0, "Humidity": 0.0},
                         {"Temperature": "C", "Humidity": "%RH", "DewPoint": "C"})
    check("an impossible input leaves the field out instead of failing",
          "DewPoint" not in record, record)
    check("can_derive knows the relations",
          derive.can_derive("DewPoint", {"temperature", "humidity"})
          and not derive.can_derive("DewPoint", {"humidity"}))


def test_config_errors():
    section("config checks")
    devices = Devices({
        "a": {"type": "BLE", "id": 1, "measurements": {}},
        "b": {"type": "BLE", "id": 2, "measurements": {"Temperature": "C", "Pressure": "hPa"}},
        "c": {"type": "zigbee", "device_class": "plug", "role": "actuator", "id": "0x1",
              "measurements": {"state": "onoff"}},
        "d": {"type": "nonsense", "measurements": {"x": "C"}},
        "e": {"type": "BLE", "id": 3, "measurements": dict(CLIMATE)},
    })
    errors = {}
    for node, message in devices.errors:
        errors.setdefault(node, []).append(message)
    check("empty measurements are an error", any("empty" in m for m in errors.get("a", [])), errors)
    check("a field the device cannot deliver is an error",
          any("Pressure" in m for m in errors.get("b", [])), errors)
    check("a listed \"state\" points to state_on", any("state_on" in m for m in errors.get("c", [])), errors)
    check("an unknown type is reported", "d" in errors, errors)
    check("a listed derived field is fine", "e" not in errors, errors.get("e"))


# ---------------------------------------------------------------------- #
#  Commands                                                              #
# ---------------------------------------------------------------------- #
def test_commands():
    section("commands")
    zigbee = FakeZigbee()
    devices = Devices(DEVICES, zigbee_client=zigbee)

    sent = dispatch_specs(devices, [{"target": "plug_1", "command": "toggle"},
                                    {"targets": ["plug_1", "plug_2"], "command": "OFF"}])
    check("friendly commands are translated to Zigbee2MQTT's",
          sent == 3 and zigbee.published == [("plug_1", {"state": "TOGGLE"}),
                                             ("plug_1", {"state": "OFF"}),
                                             ("plug_2", {"state": "OFF"})], zigbee.published)
    zigbee.published.clear()
    sent = devices.dispatch([{"target": "plug_2", "set": {"state_on": 1}}])
    check("a generic command goes through the interface",
          sent == 1 and zigbee.published == [("plug_2", {"state": "ON"})], zigbee.published)
    zigbee.published.clear()
    sent = devices.dispatch([{"target": "plug_2", "set": {"brightness": 40}},
                             {"target": "door", "command": "on"},
                             {"target": "nope", "command": "on"},
                             {"target": "plug_2", "command": "dim"}])
    check("what a device cannot do is refused, nothing is sent",
          sent == 0 and not zigbee.published, zigbee.published)
    sent = devices.dispatch({"target": "plug_1", "payload": {"state": "ON", "power_on_behavior": "on"}})
    check("a raw payload is sent as it is",
          sent == 1 and zigbee.published == [("plug_1", {"state": "ON", "power_on_behavior": "on"})])
    try:
        devices.get("door").check_command({"state_on": 1})
        refused = False
    except CommandError:
        refused = True
    check("a sensor has no capabilities", refused and devices.get("door").capabilities() == {})
    check("a plug offers state_on", "state_on" in devices.get("plug_1").capabilities())
    check("spec_command tells the forms apart",
          spec_command({"command": "on"}) == ("generic", {"state_on": 1.0})
          and spec_command({"payload": {"state": "ON"}})[0] == "native"
          and spec_command({"command": "dim"}) is None)


def test_remote():
    section("remote buttons")
    zigbee = FakeZigbee()
    devices = Devices(DEVICES, zigbee_client=zigbee)
    devices.started_at = time.time()
    remote = devices.get("remote_1")
    now = time.time()
    check("a press during startup is ignored",
          remote.handle_action("1_single", now=now + 1) is None and not zigbee.published)
    later = now + remote_module.STARTUP_IGNORE_SECONDS + 1
    check("a press runs its mapping", remote.handle_action("1_single", now=later) == 1
          and zigbee.published == [("plug_1", {"state": "TOGGLE"})], zigbee.published)
    check("an identical repeat is debounced", remote.handle_action("1_single", now=later + 0.1) is None)
    check("a press after the debounce runs again", remote.handle_action("1_single", now=later + 1) == 1)
    check("one press can drive several targets", remote.handle_action("2_single", now=later + 2) == 2)
    check("an unmapped press sends nothing", remote.handle_action("4_hold", now=later + 3) == 0)

    queued = []
    devices.emit = lambda node, record, persist=True: queued.append((node, record))
    zigbee.published.clear()
    remote._last_action = (None, 0.0)
    devices.started_at = 0
    devices.on_zigbee_message("remote_1", {"action": "3_single", "battery": 90})
    check("a message is recorded and its action dispatched",
          queued == [("remote_1", {"action": "3_single", "battery": 90})]
          and zigbee.published == [("plug_1", {"state": "ON", "power_on_behavior": "on"})],
          (queued, zigbee.published))


def test_world():
    section("the world state reads Zigbee through the interfaces")
    zigbee = FakeZigbee()
    zigbee.states["plug_1"] = {"state": "ON", "power": 0, "update": {"x": 1}}
    zigbee.times["plug_1"] = time.time()
    world = WorldState(DEVICES, zigbee_client=zigbee)
    reading = world.read("plug_1", "state_on")
    check("state_on is read from the native cache", reading.value == 1.0, reading)
    check("the raw \"state\" is not a field any more", world.read("plug_1", "state").value is None)
    catalog = field_catalog(DEVICES)
    check("the catalog lists exactly the measurements",
          set(catalog["nRF52_3"]) == set(CLIMATE) and catalog["plug_1"]["state_on"] == "onoff",
          catalog["nRF52_3"])


def main():
    print("Device interface checks")
    for test in (test_ble, test_dht, test_zigbee, test_derive, test_config_errors,
                 test_commands, test_remote, test_world):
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
