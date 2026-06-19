import math


def calculate_dew_point(temp_c, humidity_pct):
    """Magnus-Tetens approximation. Valid roughly -40°C to 50°C."""
    a, b = 17.625, 243.04
    gamma = math.log(humidity_pct / 100.0) + (a * temp_c) / (b + temp_c)
    return (b * gamma) / (a - gamma)


def calculate_absolute_humidity(temp_c, humidity_pct):
    """Returns absolute humidity in g/m^3."""
    saturation_vapor_pressure = 6.112 * math.exp((17.62 * temp_c) / (243.12 + temp_c))
    actual_vapor_pressure = (humidity_pct / 100.0) * saturation_vapor_pressure
    return 216.7 * actual_vapor_pressure / (273.15 + temp_c)
