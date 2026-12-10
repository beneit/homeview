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
from app.devices.ble.nrf import BTHOME_UUID, NrfSensor, decode_ble_data, decode_bthome
from app.devices.ble.scanner import BleScanner
from app.devices.dht import DhtDevice
from app.devices.tapo import power as power_model
from app.devices.tapo.bulb import TapoBulb, classify_error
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
           "AbsoluteHumidity": "g/m3", "Battery": "%", "BatteryVoltage": "V",
           "Problem": "bool", "RSSI": "dBm", "Repeats": "count", "Lost": "count"}
PLUG = {"state_on": "onoff", "power": "W", "current": "A", "voltage": "V",
        "energy": "kWh", "linkquality": "lqi"}
CONTACT = {"contact": "bool", "battery": "%", "linkquality": "lqi",
           "device_temperature": "C", "voltage": "mV",
           "power_outage_count": "count", "trigger_count": "count"}
REMOTE = {"action": "event", "battery": "%", "linkquality": "lqi"}

DEVICES = {
    "nRF52_3": {"name": "Living Room", "role": "sensor", "type": "BLE", "id": "d1:a2:b3:c4:d5:e6",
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


def bthome(packet_id, battery, temp, hum, mv, problem=False, charging=False, low=False):
    """The bytes bthome_sensor.ino sends (after the UUID)."""
    out = bytes([0x40, 0x00, packet_id, 0x01, battery])
    if temp is not None:
        out += bytes([0x02]) + struct.pack("<h", int(round(temp * 100)))
        out += bytes([0x03]) + struct.pack("<H", int(round(hum * 100)))
    out += bytes([0x0C]) + struct.pack("<H", mv)
    out += bytes([0x15, int(low), 0x16, int(charging), 0x26, int(problem)])
    return out


class FakeAdvertisement:
    def __init__(self, payload, rssi=-70):
        self.service_data = {BTHOME_UUID: payload}
        self.rssi = rssi


class FakeBleDevice:
    def __init__(self, address):
        self.address = address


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
    section("BLE nRF52 (BTHome v2)")
    sensor = build("nRF52_3", DEVICES["nRF52_3"])
    check("BLE builds an NrfSensor", isinstance(sensor, NrfSensor))
    check("a BLE address is a valid id", not sensor.config_errors(), sensor.config_errors())
    numbered = build("x", {"type": "BLE", "id": 3, "measurements": {"Temperature": "C"}})
    check("an old node number is a config error", numbered.config_errors())

    decoded = decode_bthome(bthome(7, 83, 21.37, 48.2, 3940))
    check("decodes every object", decoded == {
        "packet_id": 7, "battery": 83, "temperature": 21.37, "humidity": 48.2,
        "voltage": 3.94, "battery_low": False, "battery_charging": False,
        "problem": False}, decoded)
    check("negative temperatures", decode_bthome(bthome(1, 50, -7.5, 90, 3800))["temperature"] == -7.5)
    check("encrypted packets are ignored", decode_bthome(bytes([0x41, 0x00, 1])) is None)
    check("other BTHome versions are ignored", decode_bthome(bytes([0x20, 0x00, 1])) is None)
    check("an unknown object keeps what came before",
          decode_bthome(bytes([0x40, 0x00, 5, 0xF0, 1, 0x01, 9])) == {"packet_id": 5})
    check("no BTHome service data -> None",
          decode_ble_data(type("A", (), {"service_data": {}})()) is None)

    record = sensor.to_record({k: v for k, v in decoded.items() if k != "packet_id"})
    check("record in app names, derived fields added",
          record["Temperature"] == 21.37 and record["Battery"] == 83
          and record["BatteryVoltage"] == 3.94 and record["Problem"] is False
          and "DewPoint" in record and "AbsoluteHumidity" in record, record)
    check("unlisted fields (Charging, BatteryLow) are not recorded",
          not {"Charging", "BatteryLow"} & set(record), record)
    failed = sensor.to_record(decode_bthome(bthome(8, 83, None, None, 3940, problem=True)))
    check("a failed SHT31: no climate fields, Problem true",
          "Temperature" not in failed and "DewPoint" not in failed and failed["Problem"] is True, failed)

    devices = Devices({"nRF52_3": DEVICES["nRF52_3"]})
    queue = []
    devices.emit = lambda node, record, persist=True: queue.append((node, record, persist))
    scanner = BleScanner({"d1:a2:b3:c4:d5:e6": devices.get("nRF52_3")})
    node = FakeBleDevice("D1:A2:B3:C4:D5:E6")
    t = 1000.0
    for i, rssi in enumerate((-70, -72, -74)):
        scanner.handle(node, FakeAdvertisement(bthome(10, 83, 21.0, 50, 3940), rssi), now=t + i * 0.02)
    scanner.handle(FakeBleDevice("00:11:22:33:44:55"),
                             FakeAdvertisement(bthome(10, 83, 21.0, 50, 3940)), now=t)
    check("one record per burst, unknown nodes dropped", len(queue) == 1, queue)
    check("the first reading has no link stats yet",
          not {"RSSI", "Repeats", "Lost"} & set(queue[0][1]), queue[0][1])
    scanner.handle(node, FakeAdvertisement(bthome(13, 83, 21.1, 50, 3940), -60), now=t + 15)
    stats = queue[-1][1]
    check("the next burst carries the previous one's stats",
          stats.get("Repeats") == 3 and stats.get("RSSI") == -72.0 and stats.get("Lost") == 2, stats)
    scanner.handle(node, FakeAdvertisement(bthome(13, 83, 21.1, 50, 3940)), now=t + 30)
    check("the same packet id much later is a restart, not a repeat", len(queue) == 3, queue)
    check("queue items carry the persist flag", queue[0][2] is True, queue[0])
    import inspect
    check("the bleak callback takes exactly two parameters",
          len(inspect.signature(scanner.on_advertisement).parameters) == 2)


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
        "e": {"type": "BLE", "id": "D1:A2:B3:C4:D5:E6", "measurements": dict(CLIMATE)},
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


# ---------------------------------------------------------------------- #
#  Tapo bulbs                                                            #
# ---------------------------------------------------------------------- #
BULB = {"name": "Bath", "role": "actuator", "type": "tapo", "device_class": "light",
        "id": "192.0.2.41", "device_id": "ABC", "read_interval_sec": 10,
        "measurements": {"state_on": "onoff", "brightness": "%", "color_mode": "category",
                         "color_temp": "K", "hue": "deg", "saturation": "%", "power": "W"},
        "light": {"brightness": True, "color_temp": [2700, 4000], "color": True},
        "device_settings": {"auto_update": False, "power_on": "last_state"}}


class FakeLight:
    is_dimmable = is_color = is_variable_color_temp = True
    valid_temperature_range = (2500, 6500)

    def __init__(self):
        self.brightness, self.color_temp, self.hsv = 50, 3500, (0, 0, 50)
        self.calls = []

    async def set_brightness(self, b):
        self.calls.append(("brightness", b)); self.brightness = b

    async def set_color_temp(self, k):
        self.calls.append(("color_temp", k)); self.color_temp = k

    async def set_hsv(self, h, s, v):
        self.calls.append(("hsv", h, s, v)); self.hsv = (h, s, v); self.color_temp = 0; self.brightness = v


class FakeFirmware:
    def __init__(self):
        self.auto_update_enabled = True
        self.current_firmware = "1.0.9"

    async def set_auto_update_enabled(self, enabled):
        self.auto_update_enabled = enabled


class FakeBulb:
    def __init__(self, device_id="ABC"):
        self.is_on, self.model, self.device_id, self.rssi, self.alias = True, "L430C", device_id, -58, "Bath"
        self.light, self.fw = FakeLight(), FakeFirmware()
        self.modules = {"Light": self.light, "Firmware": self.fw,
                        "Cloud": type("Cloud", (), {"is_connected": False})()}
        self.sys_info = {"overheated": False, "default_states": {"type": "last_states"},
                         "auto_biorhythm_light_enable": False, "dynamic_light_effect_enable": False}
        self.fail = None
        self.hang = False

    async def update(self):
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail:
            raise self.fail

    async def turn_on(self):
        self.is_on = True

    async def turn_off(self):
        self.is_on = False

    async def disconnect(self):
        pass


def bulb_with(fake):
    async def connector(host, credentials):
        if fake.fail:
            raise fake.fail
        return fake
    devices = Devices({"bath": BULB})
    queue = []
    devices.emit = lambda node, record, persist=True: queue.append((record, persist))
    bulb = TapoBulb("bath", BULB, devices, connector=connector)
    return bulb, queue


def test_tapo():
    section("Tapo bulbs")
    check("type tapo builds a TapoBulb", isinstance(build("b", BULB), TapoBulb))
    bulb = build("b", BULB)
    white = bulb.to_record({"is_on": True, "brightness": 100, "color_temp": 3500,
                            "hue": 0, "saturation": 0, "model": "L430C"})
    check("white mode: state_on, brightness, color_mode, color_temp, power, reachable",
          white == {"state_on": 1.0, "brightness": 100.0, "color_mode": "white",
                    "color_temp": 3500.0, "power": 4.085, "reachable": 1.0}, white)
    color = bulb.to_record({"is_on": True, "brightness": 50, "color_temp": 0,
                            "hue": 120, "saturation": 100, "model": "L430C"})
    check("colour mode records hue and saturation, not color_temp",
          color["color_mode"] == "color" and "color_temp" not in color
          and color["hue"] == 120.0 and abs(color["power"] - (0.615 + 50 * 0.01951)) < 1e-3, color)
    off = bulb.to_record({"is_on": False, "brightness": 50, "color_temp": 3500, "model": "L430C"})
    check("off but reachable draws standby", off["power"] == 0.47 and off["state_on"] == 0.0, off)
    check("unreachable is off, 0 W, and nothing else",
          bulb.offline_record() == {"state_on": 0.0, "power": 0.0, "reachable": 0.0},
          bulb.offline_record())
    check("the power model interpolates between colour temperatures",
          abs(power_model.estimate(power_model.model_for("L430C(EU)"), 1, 100, "white", 3000)
              - (0.615 + 100 * (0.02726 + 0.03470) / 2)) < 1e-3)
    check("an unknown model gives no power", power_model.model_for("L999") is None)

    fake = FakeBulb()
    bulb, queue = bulb_with(fake)
    asyncio.run(bulb.refresh())
    check("the first poll is written", len(queue) == 1 and queue[0][1] is True, queue)
    check("device_settings: auto_update is switched off", fake.fw.auto_update_enabled is False)
    asyncio.run(bulb.refresh())
    check("an unchanged poll updates the world but is not written",
          len(queue) == 2 and queue[1][1] is False, queue)
    fake.light.brightness = 30
    asyncio.run(bulb.refresh())
    check("a change is written", queue[-1][1] is True and queue[-1][0]["brightness"] == 30.0)
    fake.fail = asyncio.TimeoutError()
    asyncio.run(bulb.refresh())
    asyncio.run(bulb.refresh())
    check("going unreachable writes the offline record once",
          [p for _, p in queue[-2:]] == [True, False]
          and queue[-1][0] == {"state_on": 0.0, "power": 0.0, "reachable": 0.0}, queue[-2:])
    live = bulb.live()
    check("the live view says unreachable since", live["online"] is False
          and live["info"]["unreachable_since"] is not None and live["info"]["error"] is None)
    fake.fail = None
    asyncio.run(bulb.refresh())
    check("back again: a record with reachable 1 is written",
          queue[-1][1] is True and queue[-1][0]["reachable"] == 1.0, queue[-1])
    check("the live view carries rssi, firmware and settings",
          bulb.live()["info"]["rssi"] == -58 and bulb.live()["info"]["firmware"] == "1.0.9"
          and bulb.live()["info"]["power_on"] == "last_state", bulb.live()["info"])

    other, queue2 = bulb_with(FakeBulb(device_id="XYZ"))
    asyncio.run(other.refresh())
    check("an IP that now belongs to another bulb is reported, not used",
          other.dev is None and other.error and "another bulb" in other.error, other.error)
    check("authentication problems are 'unsupported', timeouts 'unreachable'",
          classify_error(RuntimeError("authentication failed")) == "unsupported"
          and classify_error(asyncio.TimeoutError()) == "unreachable")

    caps = bulb.capabilities()
    check("capabilities follow the light block (a narrower white range)",
          caps["color_temp"] == {"min": 2700, "max": 4000} and "hue" in caps, caps)
    for bad in ({"color_temp": 6500}, {"brightness": 0}, {"dim": 1}, {"state_on": "maybe"}):
        try:
            bulb.check_command(bad)
            refused = False
        except CommandError:
            refused = True
        check(f"refused: {bad}", refused)
    narrow = build("n", {**BULB, "light": {"color": False, "brightness": False}})
    check("a lamp can be configured dumber than it is",
          set(narrow.capabilities()) == {"state_on", "color_temp"}, narrow.capabilities())

    # Commands from another thread run on the bulb's loop and read back.
    import threading
    fake = FakeBulb()
    bulb, queue = bulb_with(fake)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    bulb.loop = loop
    ok = bulb.command({"brightness": 40})
    check("a command from a web request is carried out and read back",
          ok is True and fake.light.calls == [("brightness", 40)]
          and queue[-1][0]["brightness"] == 40.0, (ok, fake.light.calls, queue[-1:]))
    ok = bulb.command({"hue": 240, "saturation": 80})
    check("hue and saturation go out together with the brightness",
          ok and fake.light.calls[-1] == ("hsv", 240, 80, 40)
          and queue[-1][0]["color_mode"] == "color", fake.light.calls)
    ok = bulb.command({"state_on": "toggle"})
    check("toggle reads the bulb's state", ok and fake.is_on is False and queue[-1][0]["state_on"] == 0.0)
    devices = Devices({"bath": BULB})
    devices._devices["bath"] = bulb
    sent = devices.dispatch([{"target": "bath", "command": "on"}])
    check("a remote's or an automation's 'on' reaches a bulb", sent == 1 and fake.is_on is True)
    loop.call_soon_threadsafe(loop.stop)
    catalog = field_catalog({"bath": BULB})
    check("reachable is in the catalog without being listed (plots, automations)",
          catalog["bath"].get("reachable") == "onoff" and "reachable" not in BULB["measurements"],
          catalog["bath"])
    check("the bulb is recorded on change, field by field",
          {"state_on", "brightness", "reachable"} <= bulb.on_change_fields()
          and bulb.mode_of("color_temp") == "white" and bulb.mode_of("brightness") is None)


def test_tapo_outside_changes():
    section("Tapo bulbs: changes made outside homeview")
    fake = FakeBulb()
    bulb, queue = bulb_with(fake)
    asyncio.run(bulb.refresh())
    fake.is_on = False                       # the Tapo app, or someone at the wall
    asyncio.run(bulb.refresh())
    check("a change made outside is picked up by the next poll and written",
          queue[-1][1] is True and queue[-1][0]["state_on"] == 0.0, queue[-1])

    # Switched off at the wall, then on again: the bulb comes back lit.
    fake.fail = asyncio.TimeoutError()
    asyncio.run(bulb.refresh())
    fake.fail, fake.is_on = None, True
    asyncio.run(bulb.refresh())
    check("back from the wall switch, the bulb's own state replaces the old one",
          queue[-1][1] is True and queue[-1][0]["state_on"] == 1.0
          and queue[-1][0]["reachable"] == 1.0, queue[-1])
    check("…and it is looked at again soon, while it settles", bulb._recheck_soon is True)

    # A poll that never answers must not freeze the bulb.
    fake.hang = True
    bulb.TIMEOUT = 0.05
    started = time.time()
    asyncio.run(bulb.refresh())
    check("a hanging poll times out and the bulb reads unreachable",
          time.time() - started < 2 and bulb.reachable is False
          and queue[-1][0]["reachable"] == 0.0, (time.time() - started, queue[-1]))
    fake.hang = False

    # A cancellation raised inside python-kasa is a failed poll, not the end.
    fake.fail = asyncio.CancelledError()
    try:
        asyncio.run(bulb.refresh())
        survived = True
    except BaseException:
        survived = False
    check("a CancelledError from inside python-kasa does not end the polling",
          survived and bulb.reachable is False)
    fake.fail = None
    asyncio.run(bulb.refresh())
    check("…and the next poll reconnects", bulb.reachable is True)

    # Toggle asks the bulb first, not the last poll.
    import threading
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    bulb.loop = loop
    bulb.state["is_on"] = False                # what the last poll saw
    fake.is_on = True                          # what the bulb is now
    bulb.command({"state_on": "toggle"})
    check("toggle reads the bulb before deciding", fake.is_on is False)
    loop.call_soon_threadsafe(loop.stop)


def test_step_line():
    section("change-only series")
    from app.api.dashboard import step_line
    line = step_line([("2026-01-01 10:00:00", 50)], 30, "2026-01-01 09:00:00",
                     "2026-01-01 12:00:00")
    check("the value before the window starts the line and the last one ends it",
          line["t"] == ["2026-01-01 09:00:00", "2026-01-01 10:00:00", "2026-01-01 12:00:00"]
          and line["v"] == [30.0, 50.0, 50.0] and line["step"], line)
    line = step_line([("2026-01-01 11:00:00", 3000)], 2700, "2026-01-01 09:00:00",
                     "2026-01-01 12:00:00",
                     modes=[("2026-01-01 10:00:00", "color"), ("2026-01-01 11:00:00", "white")],
                     mode_before="white", want="white")
    check("colour_temp breaks while the bulb is in colour mode",
          line["v"] == [2700.0, None, 3000.0, 3000.0], line)
    line = step_line([("2026-01-01 10:00:00", 1.0), ("2026-01-01 10:05:00", 1.0),
                      ("2026-01-01 10:10:00", 0.0), ("2026-01-01 10:20:00", 0.0)],
                     1.0, "2026-01-01 09:00:00", "2026-01-01 12:00:00")
    check("a plug's repeated state_on reports are reduced to its changes",
          line["v"] == [1.0, 0.0, 0.0] and line["t"][1] == "2026-01-01 10:10:00", line)
    line = step_line([], 2700, "a", "b", modes=[], mode_before="color", want="white")
    check("…and does not start with a stale value in colour mode", line["t"] == [], line)


def main():
    print("Device interface checks")
    for test in (test_ble, test_dht, test_zigbee, test_derive, test_config_errors,
                 test_commands, test_remote, test_world, test_tapo, test_tapo_outside_changes, test_step_line):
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
