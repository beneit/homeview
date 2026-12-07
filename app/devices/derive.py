"""
Derived values: fields an interface computes because ``measurements`` asks for
them and the device does not report them.

A field is computed only when it is listed. Nothing is added because a device
"happens to have" temperature and humidity.

The relations, by lower-case field name (temperature in C, relative humidity
in %, absolute humidity in g/m3):

    dewpoint           from temperature + humidity, or temperature + absolutehumidity
    absolutehumidity   from temperature + humidity
    humidity           from temperature + absolutehumidity
"""

import math

TEMPERATURE = "temperature"
HUMIDITY = "humidity"
DEW_POINT = "dewpoint"
ABSOLUTE_HUMIDITY = "absolutehumidity"

# Fields that are always computed, never reported, by the devices we have.
# Used to mark a field "derived" in the UI.
DERIVED_FIELDS = (DEW_POINT, ABSOLUTE_HUMIDITY)

# field -> the alternative input sets it can be computed from
_SOURCES = {
    DEW_POINT: ({TEMPERATURE, HUMIDITY}, {TEMPERATURE, ABSOLUTE_HUMIDITY}),
    ABSOLUTE_HUMIDITY: ({TEMPERATURE, HUMIDITY},),
    HUMIDITY: ({TEMPERATURE, ABSOLUTE_HUMIDITY},),
}


def calculate_dew_point(temp_c, humidity_pct):
    """Magnus-Tetens approximation. Valid roughly -40°C to 50°C."""
    a, b = 17.625, 243.04
    gamma = math.log(humidity_pct / 100.0) + (a * temp_c) / (b + temp_c)
    return (b * gamma) / (a - gamma)


def _saturation_density(temp_c):
    """Water vapour at 100 % RH, g/m^3."""
    saturation_vapor_pressure = 6.112 * math.exp((17.62 * temp_c) / (243.12 + temp_c))
    return 216.7 * saturation_vapor_pressure / (273.15 + temp_c)


def calculate_absolute_humidity(temp_c, humidity_pct):
    """Returns absolute humidity in g/m^3."""
    saturation_vapor_pressure = 6.112 * math.exp((17.62 * temp_c) / (243.12 + temp_c))
    actual_vapor_pressure = (humidity_pct / 100.0) * saturation_vapor_pressure
    return 216.7 * actual_vapor_pressure / (273.15 + temp_c)


def calculate_relative_humidity(temp_c, absolute_g_m3):
    """The inverse of :func:`calculate_absolute_humidity`: RH in %."""
    return 100.0 * absolute_g_m3 / _saturation_density(temp_c)


def is_derived(field):
    """True for a field our devices never report themselves (DewPoint, ...)."""
    return str(field).lower() in DERIVED_FIELDS


def can_derive(field, available):
    """
    Whether ``field`` can be computed from the lower-case field names in
    ``available`` (what the device reports or what is listed and derivable).
    """
    have = {str(name).lower() for name in available}
    return any(sources <= have for sources in _SOURCES.get(str(field).lower(), ()))


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def fill(record, measurements):
    """
    Add every field listed in ``measurements`` that ``record`` lacks and that
    can be computed from what it has. Changes ``record`` in place and returns
    it. Inputs that make a formula meaningless (humidity <= 0) leave the
    field out rather than failing the whole record.
    """
    wanted = {name.lower(): name for name in measurements or {}}
    missing = [low for low in wanted if low in _SOURCES
               and not any(k.lower() == low for k in record)]
    if not missing:
        return record

    lowered = {k.lower(): v for k, v in record.items()}
    t = _number(lowered.get(TEMPERATURE))
    rh = _number(lowered.get(HUMIDITY))
    ah = _number(lowered.get(ABSOLUTE_HUMIDITY))
    if t is None:
        return record
    try:
        if rh is None and ah is not None and ah > 0:
            rh = calculate_relative_humidity(t, ah)
        if rh is None or rh <= 0:
            return record
        values = {
            HUMIDITY: rh,
            DEW_POINT: calculate_dew_point(t, rh),
            ABSOLUTE_HUMIDITY: ah if ah is not None else calculate_absolute_humidity(t, rh),
        }
    except (ValueError, ZeroDivisionError, OverflowError):
        return record
    for low in missing:
        record[wanted[low]] = values[low]
    return record
