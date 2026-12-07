"""
Field kinds: what a value in ``devices.json`` ``measurements`` is, and how it
is written to InfluxDB.

The unit string doubles as a type annotation. Everything that is not listed
in ``UNIT_KINDS`` ("C", "%RH", "W", "lqi", "12BitADC", ...) is a number.

    number   a magnitude, stored as a number
    bool     true/false (a contact sensor), stored as a boolean
    onoff    a switch, stored as 1.0 / 0.0. Always a float: InfluxDB fixes a
             field's type on its first write, and ``state_on`` has been
             written as a float since it was introduced.
    string   free text, stored as a string
    category nominal categorical data with a few known values (a bulb's
             ``color_mode``: "white"/"color"), stored as a string
    event    a momentary string (a remote's ``action``), one point per event

Interfaces (``app/devices/``) hand the writer values of these kinds only.
"""

KIND_NUMBER = "number"
KIND_BOOL = "bool"
KIND_ONOFF = "onoff"
KIND_STRING = "string"
KIND_CATEGORY = "category"
KIND_EVENT = "event"

# Units in devices.json that denote a non-numeric value.
UNIT_KINDS = {
    "bool": KIND_BOOL,
    "onoff": KIND_ONOFF,
    "event": KIND_EVENT,
    "string": KIND_STRING,
    "text": KIND_STRING,
    "category": KIND_CATEGORY,
}

# Kinds whose values are stored as strings.
STRING_KINDS = (KIND_STRING, KIND_CATEGORY, KIND_EVENT)

# Kinds stored as numbers (on/off is 1.0/0.0): what a plot can draw.
NUMERIC_KINDS = (KIND_NUMBER, KIND_ONOFF)


def field_kind(unit):
    """Map a devices.json unit string to a value kind."""
    return UNIT_KINDS.get(str(unit).strip().lower(), KIND_NUMBER)


def onoff_value(value):
    """
    Anything switch-like as the stored 1.0 / 0.0, else None.

    Accepts booleans, "ON"/"OFF" in any case (Zigbee2MQTT's spelling) and
    the numbers 0 and 1.
    """
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, str):
        text = value.strip().upper()
        if text == "ON":
            return 1.0
        if text == "OFF":
            return 0.0
        return None
    if isinstance(value, (int, float)) and value in (0, 1):
        return float(value)
    return None


def is_scalar(value):
    """What InfluxDB (and the automation engine) can store: no None, no nesting."""
    return isinstance(value, (int, float, bool, str))
