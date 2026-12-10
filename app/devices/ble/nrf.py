"""
The nRF52 BLE climate nodes: decoding their BTHome v2 advertisement, and the
interface.

The nodes run device_code/bthome_sensor/bthome_sensor.ino. Each one broadcasts
a burst of identical BTHome v2 advertisements (https://bthome.io/format/) per
reading; :mod:`app.devices.ble.scanner` receives them, folds each burst into one
reading and hands it to the node's :class:`NrfSensor`. The same packets are
understood by Home Assistant's BTHome integration.

A node is identified by its BLE address (factory-unique on the nRF52840), so
every board runs the same firmware and devices.json maps address -> room.
"""

import logging
import re
import struct

from app.devices.base import Device

logger = logging.getLogger(__name__)

BTHOME_UUID = "0000fcd2-0000-1000-8000-00805f9b34fb"

# BTHome v2 object id -> (name, struct format, factor). Only what the nodes
# send plus a few neighbours; an unknown id ends decoding (its length is
# unknown), which keeps what was read before it.
OBJECTS = {
    0x00: ("packet_id", "B", 1),
    0x01: ("battery", "B", 1),
    0x02: ("temperature", "h", 0.01),
    0x03: ("humidity", "H", 0.01),
    0x0C: ("voltage", "H", 0.001),
    0x0F: ("generic_boolean", "B", None),
    0x10: ("power", "B", None),
    0x15: ("battery_low", "B", None),
    0x16: ("battery_charging", "B", None),
    0x26: ("problem", "B", None),
    0x2E: ("humidity_int", "B", 1),
    0x45: ("temperature_dc", "h", 0.1),
}

ADDRESS_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def normalize_address(address):
    return str(address or "").strip().upper()


def decode_bthome(payload):
    """
    BTHome v2 service data (the bytes after the UUID) -> dict of object names
    to values, or None if it is not an unencrypted v2 packet. Booleans become
    bool, scaled values float.
    """
    if not payload:
        return None
    info = payload[0]
    if info & 0x01:            # encrypted: not supported here
        logger.debug("BTHome: encrypted packet ignored")
        return None
    if (info >> 5) != 2:       # version
        return None
    out = {}
    i = 1
    while i < len(payload):
        obj_id = payload[i]
        spec = OBJECTS.get(obj_id)
        if spec is None:
            logger.debug(f"BTHome: unknown object 0x{obj_id:02X}, rest ignored")
            break
        name, fmt, factor = spec
        size = struct.calcsize("<" + fmt)
        chunk = payload[i + 1:i + 1 + size]
        if len(chunk) < size:
            logger.debug(f"BTHome: truncated object 0x{obj_id:02X}")
            break
        (value,) = struct.unpack("<" + fmt, chunk)
        if factor is None:
            value = bool(value)
        elif factor != 1:
            value = round(value * factor, 3)
        out[name] = value
        i += 1 + size
    return out


def decode_ble_data(advertisement_data):
    """A bleak AdvertisementData -> decoded BTHome dict, or None."""
    payload = (advertisement_data.service_data or {}).get(BTHOME_UUID)
    if payload is None:
        return None
    try:
        return decode_bthome(bytes(payload))
    except Exception as e:
        logger.error(f"Error decoding BTHome data {bytes(payload).hex()}: {e}")
        return None


# BTHome name -> app field name.
FIELD_NAMES = {
    "temperature": "Temperature",
    "humidity": "Humidity",
    "battery": "Battery",
    "voltage": "BatteryVoltage",
    "battery_low": "BatteryLow",
    "battery_charging": "Charging",
    "problem": "Problem",
}


class NrfSensor(Device):
    """
    An nRF52 climate node. Reports Temperature, Humidity (absent when the SHT31
    failed; Problem is then true), Battery (%), BatteryVoltage (V), BatteryLow,
    Charging, Problem, and the link fields the scanner adds: RSSI (dBm, mean
    of the burst), Repeats (advertisements received of the burst) and Lost
    (bursts missed since the previous one). DewPoint and AbsoluteHumidity are
    computed when listed.

    The link fields describe the *previous* burst: a burst is only complete
    once the next one starts, and the reading itself is not held back for it.
    """

    REPORTS = ("Temperature", "Humidity", "Battery", "BatteryVoltage", "BatteryLow",
               "Charging", "Problem", "RSSI", "Repeats", "Lost")

    def reports(self):
        return self.REPORTS

    def translate(self, raw):
        out = {}
        for key, value in (raw or {}).items():
            out[FIELD_NAMES.get(key, key)] = value
        return out

    @property
    def address(self):
        return normalize_address(self.cfg.get("id"))

    def config_errors(self):
        errors = super().config_errors()
        if self.cfg.get("id") is None:
            errors.append("has no \"id\" (the node's BLE address, AA:BB:CC:DD:EE:FF)")
        elif not ADDRESS_RE.match(self.address):
            errors.append(f"\"id\" {self.cfg.get('id')!r} is not a BLE address "
                          f"(AA:BB:CC:DD:EE:FF); the BTHome firmware has no node number")
        return errors
