"""
Sensors route: one entry per sensor, with the latest value of every field.

    GET api/sensors

What the Sensors tab shows is decided here: which field is the battery, how a
value is written (a contact sensor's ``true`` becomes the label devices.json
gives it), when a sensor counts as inactive. The browser receives finished
text next to the raw values and only lays it out. Every measurement is in the
one response, so opening a sensor's detail panel needs no second request.
"""

import logging
from datetime import datetime, timezone

import pytz
from flask import Blueprint

from app.api.common import ok, requires, services
from app.automation.schema import bool_labels, display_unit
# The InfluxDB client is imported where it is used, not here, so that the
# demo export (app/demo/export.py) can import this module's pure functions
# on a machine without influxdb-client.

logger = logging.getLogger(__name__)

bp = Blueprint("sensors", __name__)

# How far back to look for the "last seen" timestamp and latest values.
LOOKBACK = "-24h"
# Sensors not heard from in this many minutes are shown as inactive.
STALE_MINUTES = 15

# Units after which a value reads better bare.
_BARE_UNITS = ("bool", "count", "lqi", "12BitADC", "onoff", "event",
               "string", "text", "category")


def battery_value(readings, measurements):
    """
    Return the battery reading (value, unit) or (None, None).
    Handles both BLE ("Battery") and zigbee ("battery") naming.
    """
    for field, unit in measurements.items():
        if field.lower() == "battery":
            entry = readings.get(field)
            if entry:
                return entry["value"], unit
    return None, None


def battery_text(value, unit):
    """Batteries are in % (BLE and Zigbee); a raw ADC unit (old BLE firmware) is shown bare."""
    if value is None:
        return "—"
    try:
        number = f"{float(value):.0f}"
    except (TypeError, ValueError):
        return str(value)
    return number if unit == "12BitADC" else f"{number} {unit}"


def value_text(device_cfg, field, value, unit):
    """
    How one measurement is written in the detail panel.

    A boolean uses the device's own labels -- which boolean a contact sensor
    reports for a shut window depends on how its magnet was mounted, so the
    words belong to the device, not to this code.
    """
    if value is None:
        return "—"
    if isinstance(value, bool):
        shown = bool_labels(device_cfg, field)[value]
    elif isinstance(value, float):
        shown = f"{value:.2f}"
    else:
        shown = str(value)
    if unit in _BARE_UNITS or not unit:
        return shown
    return f"{shown} {display_unit(unit)}"


def _parse_time(iso_str):
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return None


def _local_text(moment, local_tz):
    return moment.astimezone(local_tz).strftime("%Y-%m-%d %H:%M:%S") if moment else "—"


def sensor_entry(node, cfg, readings, local_tz, now=None):
    """One sensor's entry, from its latest readings. Pure, for testing."""
    now = now or datetime.now(timezone.utc)
    measurements = cfg.get("measurements") or {}

    rows, times = [], []
    for field, unit in measurements.items():
        entry = readings.get(field)
        moment = _parse_time(entry.get("time")) if entry else None
        if moment:
            times.append(moment)
        rows.append({
            "field": field,
            "unit": display_unit(unit),
            "value": entry["value"] if entry else None,
            "text": value_text(cfg, field, entry["value"], unit) if entry else "—",
            "time": moment.isoformat() if moment else None,
            "time_text": _local_text(moment, local_tz) if moment else "no data",
            "age": round((now - moment).total_seconds(), 1) if moment else None,
        })

    latest = max(times) if times else None
    age = (now - latest).total_seconds() if latest else None
    bat_value, bat_unit = battery_value(readings, measurements)
    return {
        "node": node,
        "name": cfg.get("name", node),
        "type": cfg.get("type", "—"),
        "last": latest.isoformat() if latest else None,
        "last_text": _local_text(latest, local_tz),
        "age": None if age is None else round(age, 1),
        "stale": age is None or age > STALE_MINUTES * 60,
        "battery": (None if bat_value is None else
                    {"value": bat_value, "text": battery_text(bat_value, bat_unit)}),
        "measurements": rows,
    }


@bp.route("/sensors")
@requires("influx")
def sensors():
    from app.util.influxdb import get_latest_reading
    svc = services()
    local_tz = pytz.timezone(svc.timezone)
    out = []
    for node, cfg in svc.sensor_config.items():
        fields = list((cfg.get("measurements") or {}).keys())
        bucket = cfg.get("bucket")
        if not bucket or not fields:
            continue
        readings = get_latest_reading(svc.influx_client, svc.influx_org,
                                      bucket, fields, LOOKBACK)
        out.append(sensor_entry(node, cfg, readings, local_tz))
    return ok(stale_after_sec=STALE_MINUTES * 60, sensors=out)
