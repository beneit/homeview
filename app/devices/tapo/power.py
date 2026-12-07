"""
Power draw of a smart bulb, derived from its state.

Bulbs have no power meter, so ``power`` (W) is computed from what the bulb
reports, by a model per bulb model. The models come from measurements:
util/bulb_power_calibration.py sets bulbs behind a Zigbee power plug through
a grid of settings and records the plug's reading for each.

The model, per bulb:

    unreachable (switched off at the wall)   0 W
    off, but reachable                       standby
    on                                       on_base + slope * brightness

``brightness`` is in % (1-100). ``slope`` (W per %) depends on the mode:

    white   interpolated linearly in colour temperature (K) between the
            table's points, clamped at its ends
    colour  interpolated linearly in saturation (%); hue has no measurable
            effect

L430C (fw 1.0.9), measured 2026-12-07 with two bulbs and a 2.8 W reference
load on the plug (``Claude outputs/bulb_power_20261207_1951.csv``): one
straight line per mode from 1 % to 100 %, with one common intercept. Fit:
rms 0.026 W, worst point 0.12 W (hue 300 at 100 %, 5 % low). Standby is the
mean of two readings (0.40 and 0.55 W); TP-Link states 0.3 W. The on-mode
maximum (3500 K, 100 %) is 4.1 W; TP-Link states 4.8 W.
"""

MODELS = {
    "L430C": {
        "standby": 0.47,
        "on_base": 0.615,
        # colour temperature (K) -> W per % brightness
        "white": [(2500, 0.02726), (3500, 0.03470), (4500, 0.03017),
                  (5500, 0.02831), (6500, 0.02689)],
        # saturation (%) -> W per % brightness
        "color": [(0, 0.02575), (25, 0.02320), (50, 0.02140),
                  (75, 0.01955), (100, 0.01951)],
    },
}


def model_for(model_name):
    """The model for a bulb model name ("L430C", "L430C(EU)"), or None."""
    if not model_name:
        return None
    name = str(model_name).upper()
    for key, model in MODELS.items():
        if name == key or name.startswith(key + "(") or name.startswith(key + " "):
            return model
    return None


def _interpolate(table, x):
    if x <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return table[-1][1]


def estimate(model, state_on, brightness=None, color_mode=None, color_temp=None,
             saturation=None, reachable=True):
    """
    Power draw in W, or None when the inputs are not enough to tell.

    Args:
        model (dict): from :func:`model_for`.
        state_on: 1/0 (or True/False).
        brightness (float): %, 1-100.
        color_mode (str): "white" or "color".
        color_temp (float): K, in white mode.
        saturation (float): %, in colour mode.
        reachable (bool): False for a bulb switched off at the wall.
    """
    if not reachable:
        return 0.0
    if model is None:
        return None
    if not state_on:
        return model["standby"]
    if brightness is None:
        return None
    if color_mode == "color":
        if saturation is None:
            return None
        slope = _interpolate(model["color"], float(saturation))
    else:
        if color_temp is None:
            return None
        slope = _interpolate(model["white"], float(color_temp))
    return round(model["on_base"] + slope * float(brightness), 3)
