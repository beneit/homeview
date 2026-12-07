"""Zigbee smart plugs (Tuya TS011F and the like): switch + energy metering."""

from app.devices.zigbee.base import ZigbeeDevice

# Fields the plugs report as a whole number when idle ("power": 0) and as a
# fraction under load ("power": 41.2). InfluxDB fixes a field's type on the
# first write and then drops every point that disagrees, so the first idle
# message would prevent us from recording the non-zero values.
#
# This is a device quirk, so it is written out as an explicit list rather than
# inferred from units: nothing else can accidentally acquire this behaviour,
# and an unrelated field cannot silently change type. If a future actuator
# shows the same habit, give it the same treatment.
ACTUATOR_FLOAT_FIELDS = {
    "current",
    "energy",
    "energy_month",
    "energy_today",
    "energy_yesterday",
    "power",
    "voltage",
}


class ZigbeePlug(ZigbeeDevice):

    def translate(self, raw):
        out = super().translate(raw)
        for field in ACTUATOR_FLOAT_FIELDS:
            value = out.get(field)
            if isinstance(value, int) and not isinstance(value, bool):
                out[field] = float(value)
        return out
