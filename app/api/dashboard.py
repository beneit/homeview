"""
Dashboard routes: the plotted time series, and the two widgets' readings.

    GET api/series     the plots
    GET api/overview   the overview widget
    GET api/advisor    the humidity advisor widget (only if configured)

The time-range rules (as the old Dash dashboard had them):

* a range is either *relative* (``-24h``, or ``0``/``all`` for everything) or
  *absolute* (a start and a stop);
* the aggregation window is recomputed from the displayed span
  (``span / target_max_points``), so a week is coarse and the last two hours
  are at full resolution, and no aggregation happens at all when the window
  would be shorter than 1.5 reads of the sensor.

Times and time zones
--------------------
Plotly.js has no notion of time zones: it draws a date string at the wall-clock
time written in it. So the series come back as *naive local* strings in the
configured timezone (``2026-11-30 18:36:00``), as the old Dash plots
did, and the plots look the same whatever zone the browser is in. For the
same reason ``start``/``stop`` may be sent back naive (a zoom on the plot, the
From/To boxes) and are then read as local time; with a ``Z`` or an offset they
are taken as written.
"""

import logging
import re
import warnings
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytz
from flask import Blueprint, request

from app.api.common import fail, ok, requires, services, unavailable
from app.devices.fields import KIND_ONOFF
# The InfluxDB client is imported where it is used, not here, so that the
# demo export (app/demo/export.py) can import this module's pure functions
# on a machine without influxdb-client.

try:
    from influxdb_client.client.warnings import MissingPivotFunction
    warnings.simplefilter("ignore", MissingPivotFunction)
except Exception:          # older client: the warning class does not exist
    pass

logger = logging.getLogger(__name__)

bp = Blueprint("dashboard", __name__)

_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
_RELATIVE_RE = re.compile(r"^-?\d+[mhdw]$")
# Field names go into a Flux query string, so only plain identifiers pass.
_FIELD_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_LOCAL_FORMAT = "%Y-%m-%d %H:%M:%S"
_INPUT_FORMAT = "%Y-%m-%dT%H:%M"


# ---------------------------------------------------------------------- #
#  Range resolution                                                     #
# ---------------------------------------------------------------------- #
def parse_relative_seconds(value):
    """'-24h' -> 86400 (seconds). Supports m/h/d/w."""
    value = value.strip().lstrip("-")
    return int(value[:-1]) * _UNIT_SECONDS[value[-1]]


def is_all(value):
    return value in ("0", "all")


def resolve_window(store, default_range="-24h", earliest_fn=None, now=None):
    """
    Turn a range description into concrete bounds.

    Args:
        store (dict): ``{"mode": "relative", "value": "-24h"}`` or
            ``{"mode": "absolute", "start": "...Z", "stop": "...Z"}``.
        earliest_fn (callable): returns the earliest timestamp in the data,
            for the "All" range. Without it, "All" is drawn as 30 days.
        now (datetime): aware UTC; defaults to the clock.

    Returns:
        dict with
            flux_start / flux_stop : strings to drop straight into Flux range()
                                     (flux_stop None -> Flux defaults to now())
            abs_start / abs_stop   : tz-aware UTC datetimes (for axis pinning)
            span_seconds           : displayed span, drives aggregation
    """
    now = now or datetime.now(timezone.utc)
    store = store or {"mode": "relative", "value": default_range}

    if store.get("mode") == "absolute":
        start = datetime.strptime(store["start"], _UTC_FORMAT).replace(tzinfo=timezone.utc)
        stop = datetime.strptime(store["stop"], _UTC_FORMAT).replace(tzinfo=timezone.utc)
        return {
            "flux_start": store["start"],
            "flux_stop": store["stop"],
            "abs_start": start,
            "abs_stop": stop,
            "span_seconds": max((stop - start).total_seconds(), 1.0),
        }

    value = store.get("value", default_range)
    if is_all(value):
        earliest = earliest_fn() if earliest_fn else None
        start = earliest if earliest is not None else now - timedelta(days=30)
        return {
            "flux_start": "0",
            "flux_stop": None,
            "abs_start": start,
            "abs_stop": now,
            "span_seconds": max((now - start).total_seconds(), 1.0),
        }

    span = parse_relative_seconds(value)
    return {
        "flux_start": value,
        "flux_stop": None,
        "abs_start": now - timedelta(seconds=span),
        "abs_stop": now,
        "span_seconds": span,
    }


def aggregate_seconds(span_seconds, target_points, read_interval):
    """
    The aggregateWindow to apply, in seconds, or None for raw points.

    None when the window would be under a second, or not clearly coarser than
    the sensor's own reporting interval -- averaging two points into one buys
    nothing and blurs the line.
    """
    agg = int(span_seconds // max(int(target_points), 1))
    if agg >= 1 and agg > 1.5 * float(read_interval or 0):
        return agg
    return None


def build_query(bucket, fields, win, agg_seconds):
    """The Flux query for one bucket."""
    field_filter = " or ".join(f'r._field == "{f}"' for f in fields)
    if win["flux_stop"]:
        rng = f'range(start: {win["flux_start"]}, stop: {win["flux_stop"]})'
    else:
        rng = f'range(start: {win["flux_start"]})'
    query = (
        f'from(bucket: "{bucket}")\n'
        f'  |> {rng}\n'
        f'  |> filter(fn: (r) => {field_filter})'
    )
    if agg_seconds:
        query += f'\n  |> aggregateWindow(every: {agg_seconds}s, fn: mean, createEmpty: false)'
    return query


def query_earliest_utc(query_api, org, sensors):
    """Earliest timestamp across all device buckets (for the 'All' preset)."""
    earliest = None
    for _node, cfg in sensors.items():
        bucket = cfg.get("bucket")
        if not bucket:
            continue
        q = (f'from(bucket: "{bucket}") |> range(start: 0) |> first() '
             f'|> keep(columns: ["_time"])')
        try:
            tables = query_api.query(q, org=org)
            times = [rec.get_time() for t in tables for rec in t.records]
            if times:
                cand = min(times)
                earliest = cand if earliest is None else min(earliest, cand)
        except Exception as e:
            logger.debug(f"earliest lookup failed for {bucket}: {e}")
    return earliest


def query_bucket(query_api, org, bucket, fields, win, target_points,
                 read_interval, local_tz):
    """
    Run the query for one bucket.

    Returns:
        DataFrame | None: with ``_time`` as naive local time (so it lines up
        with an axis pinned in local time), ``_field`` and ``_value``.
    """
    agg = aggregate_seconds(win["span_seconds"], target_points, read_interval)
    df = query_api.query_data_frame(org=org, query=build_query(bucket, fields, win, agg))
    if isinstance(df, list):
        if not df:
            return None
        df = pd.concat(df)
    if df is None or df.empty:
        return None
    df["_time"] = pd.to_datetime(df["_time"]).dt.tz_convert(local_tz).dt.tz_localize(None)
    return df


# ---------------------------------------------------------------------- #
#  Local <-> UTC                                                         #
# ---------------------------------------------------------------------- #
def local_input_to_utc_iso(text, local_tz):
    """'2025-06-18T10:30' (local wall clock) -> '...Z' UTC iso."""
    naive = None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
            break
        except ValueError:
            naive = None
    if naive is None:
        raise ValueError(f"unparseable datetime-local value: {text}")
    return local_tz.localize(naive).astimezone(timezone.utc).strftime(_UTC_FORMAT)


def plotly_range_to_utc_iso(text, local_tz):
    """Plotly relayout range value (naive local string) -> '...Z' UTC iso."""
    naive = pd.to_datetime(text).to_pydatetime().replace(tzinfo=None)
    return local_tz.localize(naive).astimezone(timezone.utc).strftime(_UTC_FORMAT)


def any_to_utc_iso(text, local_tz):
    """
    A start or stop from the browser -> '...Z' UTC iso.

    Naive strings are local wall-clock time (what Plotly and the From/To boxes
    produce); strings with ``Z`` or an offset are taken as written.
    """
    stamp = pd.Timestamp(str(text).strip())
    if stamp.tzinfo is None:
        return plotly_range_to_utc_iso(str(text).strip(), local_tz)
    return stamp.tz_convert("UTC").strftime(_UTC_FORMAT)


def window_strings(win, local_tz):
    """The bounds in the forms the browser uses: axis range and input boxes."""
    start = win["abs_start"].astimezone(local_tz)
    stop = win["abs_stop"].astimezone(local_tz)
    return {
        "start": start.strftime(_LOCAL_FORMAT),
        "stop": stop.strftime(_LOCAL_FORMAT),
        "input_start": start.strftime(_INPUT_FORMAT),
        "input_stop": stop.strftime(_INPUT_FORMAT),
        "start_utc": win["abs_start"].astimezone(timezone.utc).strftime(_UTC_FORMAT),
        "stop_utc": win["abs_stop"].astimezone(timezone.utc).strftime(_UTC_FORMAT),
        "span_seconds": win["span_seconds"],
    }


def frame_to_series(df, fields):
    """``{field: {"t": [...], "v": [...]}}`` from a query result, NaNs dropped."""
    out = {}
    if df is None or "_field" not in df:
        return out
    for field in fields:
        sub = df[df["_field"] == field][["_time", "_value"]].dropna()
        if sub.empty:
            continue
        values = pd.to_numeric(sub["_value"], errors="coerce")
        keep = values.notna()
        if not keep.any():
            continue
        out[field] = {
            "t": sub["_time"][keep].dt.strftime(_LOCAL_FORMAT).tolist(),
            "v": [round(float(v), 4) for v in values[keep]],
        }
    return out


# ---------------------------------------------------------------------- #
#  Fields recorded on change (a bulb's state): step functions            #
# ---------------------------------------------------------------------- #
def frame_points(df, field):
    """``[(local time string, value)]`` of one field, in time order, raw."""
    if df is None or "_field" not in df:
        return []
    sub = df[df["_field"] == field][["_time", "_value"]].dropna().sort_values("_time")
    return list(zip(sub["_time"].dt.strftime(_LOCAL_FORMAT), sub["_value"]))


def query_last_before(query_api, org, bucket, fields, win):
    """Each field's last value before the window: ``{field: value}``."""
    if win["flux_start"] in ("0", 0):
        return {}
    field_filter = " or ".join(f'r._field == "{f}"' for f in fields)
    query = (f'from(bucket: "{bucket}")\n'
             f'  |> range(start: 0, stop: {win["flux_start"]})\n'
             f'  |> filter(fn: (r) => {field_filter})\n'
             f'  |> last()')
    out = {}
    for table in query_api.query(query, org=org):
        for record in table.records:
            out[record.get_field()] = record.get_value()
    return out


def step_line(points, before, start, stop, modes=None, mode_before=None, want=None):
    """
    A change-only or on/off series as a step line over the window.

    Only the changes are kept: a repeat of the value in force is dropped, so
    a plug that reports ``state_on`` with every power reading still comes out
    as a few points a day. Nothing is averaged, so an on/off line is 0 or 1
    at any zoom. The value in force at the window's start (the last one before it) is put
    at the start, and the last value is carried to the window's end, so a
    lamp that was switched once yesterday still has a line today. For a
    field that only exists in one mode (``want``: a bulb's colour_temp in
    "white"), ``modes`` are the mode's changes: the line breaks (a null)
    where the mode leaves ``want``, instead of carrying a stale value.

    Args:
        points: ``[(t, value)]`` inside the window, t as local time strings.
        before: the value before the window, or None.
        modes: ``[(t, mode)]`` inside the window, or None.
    Returns:
        ``{"t": [...], "v": [...], "step": True}``
    """
    t_out, v_out = [], []

    def add(t, v):
        t_out.append(t)
        v_out.append(None if v is None else round(float(v), 4))

    events = [(t, 1, v) for t, v in points]
    if modes is not None:
        events += [(t, 0, m) for t, m in modes]     # a mode change sorts first
    events.sort(key=lambda e: (e[0], e[1]))

    in_mode = want is None or mode_before in (None, want)
    current = before if in_mode else None
    if current is not None:
        add(start, current)
    for t, is_value, x in events:
        if not is_value:
            now_in = x == want
            if in_mode and not now_in and t_out:
                add(t, None)
                current = None
            in_mode = now_in
        elif in_mode:
            if current is None or x != current:
                add(t, x)
            current = x
    if current is not None and (not t_out or t_out[-1] < stop):
        add(stop, current)
    return {"t": t_out, "v": v_out, "step": True}


def step_series(query_api, org, bucket, fields, win, local_tz, interface):
    """``{field: step_line}`` for the change-only and on/off fields of one device."""
    wanted_modes = {f: (interface.mode_of(f) if interface is not None else None)
                    for f in fields}
    query_fields = list(fields)
    if any(wanted_modes.values()):
        query_fields.append("color_mode")
    df = query_api.query_data_frame(org=org, query=build_query(bucket, query_fields, win, None))
    if isinstance(df, list):
        df = pd.concat(df) if df else None
    if df is not None and not df.empty:
        df["_time"] = pd.to_datetime(df["_time"]).dt.tz_convert(local_tz).dt.tz_localize(None)
    before = query_last_before(query_api, org, bucket, query_fields, win)
    bounds = window_strings(win, local_tz)
    modes = frame_points(df, "color_mode") if "color_mode" in query_fields else None
    out = {}
    for field in fields:
        want = wanted_modes[field]
        points = [(t, v) for t, v in frame_points(df, field)
                  if isinstance(v, (int, float)) and not isinstance(v, bool)]
        line = step_line(points, before.get(field), bounds["start"], bounds["stop"],
                         modes if want else None, before.get("color_mode"), want)
        if line["t"]:
            out[field] = line
    return out


# ---------------------------------------------------------------------- #
#  Routes                                                                #
# ---------------------------------------------------------------------- #
@bp.route("/series")
def series():
    """
    Time series for the plots.

    Query parameters:
        fields  comma-separated field names
        nodes   comma-separated device keys to query (default: every device)
        signals comma-separated formula variables and model outputs, in their
                text form (``var:living_dt.dt``,
                ``model:living_gbm.nRF52_3.Temperature+1h``, ``…[issued]``)
                (at least one of fields and signals is required)
        range   relative range ('-24h', '0' or 'all' for everything), or
        start, stop   absolute bounds (naive = local time, or with Z/offset)
        points  target number of points per line (default from config)

    Returns per device ``{node, name, aggregate_seconds, fields: {F: {t, v}}}``
    and the resolved window (as axis range and as From/To box values). A
    field the device records on change only, and every on/off field, comes
    as ``{t, v, step: true}``: never aggregated, reduced to its changes,
    with the value in force at the window's start.

    ``signals`` come back as ``{text: {t, v, step?} | {error} | {}}``
    (``app/signals/series.py``): formula variables evaluated over the
    window, model outputs at their target time. With a relative range a
    forecast reaches past now; ``window.view_stop`` is then where the x
    axis should end (the last forecast point), and ``window.stop`` is now.
    """
    svc = services()
    plots_cfg = svc.dash_cfg.get("plots") or {}
    local_tz = pytz.timezone(svc.timezone)
    default_range = plots_cfg.get("default_range", "-24h")

    fields = [f.strip() for f in request.args.get("fields", "").split(",") if f.strip()]
    texts = [t.strip() for t in request.args.get("signals", "").split(",") if t.strip()]
    if not fields and not texts:
        return fail("give at least one field, e.g. ?fields=Temperature")
    bad = [f for f in fields if not _FIELD_RE.match(f)]
    if bad:
        return fail(f"not a field name: {', '.join(bad)}")
    if texts:
        from app.signals.series import parse_signals
        _, problem = parse_signals(texts)
        if problem:
            return fail(problem)

    try:
        points = int(request.args.get("points") or plots_cfg.get("target_max_points", 1500))
    except ValueError:
        return fail("points must be a whole number")
    points = max(10, min(points, 20000))

    start, stop = request.args.get("start"), request.args.get("stop")
    if start and stop:
        try:
            store = {"mode": "absolute",
                     "start": any_to_utc_iso(start, local_tz),
                     "stop": any_to_utc_iso(stop, local_tz)}
        except (ValueError, TypeError):
            return fail(f"cannot read the time range {start!r} – {stop!r}")
        if store["start"] >= store["stop"]:
            return fail("the start of the range must be before its end")
    else:
        value = (request.args.get("range") or default_range).strip()
        if not (is_all(value) or _RELATIVE_RE.match(value)):
            return fail(f"range must look like -24h, -7d or 0, got {value!r}")
        store = {"mode": "relative", "value": value}

    # Sensor fields are read here, signals through the data source
    # (InfluxDB live; the tests give a FileSource): each needs its own.
    source = None
    if texts:
        from app.api.variables import signal_source
        source = signal_source()
        if source is None or svc.model_store is None:
            return unavailable("influx")
    if fields and not svc.feature_ok("influx"):
        return unavailable("influx")
    query_api = svc.influx_client.query_api() if fields or svc.feature_ok("influx") else None
    win = resolve_window(
        store, default_range,
        earliest_fn=(lambda: query_earliest_utc(query_api, svc.influx_org, svc.device_config))
        if query_api is not None else None)

    # Every device, not only the sensors: a plug's power and a remote's
    # battery are plotted like any reading. The frontend picks the
    # (device, field) pairs each panel shows, and names the devices it needs
    # so that the other buckets are not queried at all.
    wanted = {n.strip() for n in request.args.get("nodes", "").split(",") if n.strip()}
    out = []
    for node, cfg in svc.device_config.items():
        if not fields:
            break
        if wanted and node not in wanted:
            continue
        bucket = cfg.get("bucket")
        if not bucket:
            continue
        interval = cfg.get("read_interval_sec", 5)
        entry = {
            "node": node,
            "name": cfg.get("name", node),
            "aggregate_seconds": aggregate_seconds(win["span_seconds"], points, interval),
            "fields": {},
        }
        interface = svc.devices.get(node)
        on_change = interface.on_change_fields() if interface is not None else set()
        kinds = svc.catalog.get(node) or {}
        stepped = [f for f in fields if f in on_change or kinds.get(f) == KIND_ONOFF]
        plain = [f for f in fields if f not in stepped]
        try:
            if plain:
                df = query_bucket(query_api, svc.influx_org, bucket, plain, win,
                                  points, interval, local_tz)
                entry["fields"] = frame_to_series(df, plain)
            if stepped:
                entry["fields"].update(step_series(query_api, svc.influx_org, bucket,
                                                   stepped, win, local_tz, interface))
        except Exception as e:
            logger.error(f"series query failed for {node}: {e}")
            entry["error"] = str(e)
        out.append(entry)

    window = window_strings(win, local_tz)
    signals = {}
    if texts:
        from app.signals.series import signal_series
        drawn = signal_series(svc.model_store, source, texts, win["abs_start"], win["abs_stop"],
                              points=points, now=win["abs_stop"] if store["mode"] == "relative"
                              else None, ahead=store["mode"] == "relative", tz=svc.timezone)
        signals = drawn["signals"]
        window["signals_aggregate_seconds"] = drawn["aggregate_seconds"]
        if drawn["ahead_stop"]:
            window["view_stop"] = drawn["ahead_stop"]
    return ok(window=window, fields=fields, series=out, signals=signals)


def _latest_value(svc, bucket, field, lookback):
    from app.util.influxdb import get_latest_reading
    reading = get_latest_reading(svc.influx_client, svc.influx_org, bucket,
                                 [field], lookback)
    entry = reading.get(field)
    return entry["value"] if entry else None


@bp.route("/overview")
@requires("influx")
def overview():
    """Latest readings for the overview widget, with its presentation config."""
    from app.util.influxdb import get_latest_reading
    svc = services()
    ov = svc.dash_cfg.get("overview")
    if not ov:
        return fail("overview not configured", 404)
    fields = ov.get("fields", ["Temperature", "Humidity"])
    lookback = ov.get("lookback", "-1h")
    sensors_out = []
    for node in ov.get("sensor_order", []):
        cfg = svc.sensor_config.get(node)
        if not cfg:
            logger.warning(f"overview sensor_order references unknown sensor '{node}'")
            continue
        readings = get_latest_reading(svc.influx_client, svc.influx_org,
                                      cfg["bucket"], fields, lookback)
        entry = {"node": node, "name": cfg.get("name", node)}
        for field in fields:
            r = readings.get(field)
            entry[field] = r["value"] if r else None
            entry[f"{field}__time"] = r["time"] if r else None
        sensors_out.append(entry)
    return ok(sensors=sensors_out, fields=fields,
              color_scale=ov.get("color_scale"))


@bp.route("/advisor")
@requires("influx")
def advisor():
    """
    Indoor and outdoor climate for the humidity advisor.

    Optional on both sides: with no ``advisor`` block in dashboard.json this
    answers 404 instead of failing on the missing key.
    """
    svc = services()
    adv = svc.dash_cfg.get("advisor")
    if not adv:
        return fail("advisor not configured", 404)
    lookback = adv.get("lookback", "-1h")

    def pair(node):
        cfg = svc.sensor_config.get(node)
        if not cfg:
            return {"temp": None, "rh": None}
        return {
            "temp": _latest_value(svc, cfg["bucket"], "Temperature", lookback),
            "rh": _latest_value(svc, cfg["bucket"], "Humidity", lookback),
        }

    return ok(indoor=pair(adv.get("indoor_sensor")),
              outdoor=pair(adv.get("outdoor_sensor")))
