"""
Variables and model outputs as plot lines (designs/variables-design.md,
"Dashboard"; model design build step 12).

``api/series`` (``app/api/dashboard.py``) calls :func:`signal_series` for
the signals a panel shows, next to the sensor fields it queries itself.

- **Formula variables** are evaluated over the plot's window: the leaves of
  each output's expanded program are queried on one grid at the plot's
  resolution, each held by its ``max_gap`` (hold only, as for the current
  value), and the program runs on the columns. Nothing is stored.
- **Model outputs** are drawn at their target time, read through the same
  source as every other reader. Unlike any other reader the dashboard also
  draws the points after now, so a relative range ("the last 24 h") reaches
  ``max(horizon)`` past now in the target view; the plot's x axis is
  widened to the last such point (``ahead_stop``). The issued view and the
  formula variables stop at now: they have no future.

The grid
--------
The step is the plot's aggregation window rounded up to a step from
:data:`STEPS` (at least 10 s), so the bins divide the usual model ``every``
values and a prediction lands in the bin labelled at its own target time.
The window is widened to the grid; a bin is labelled at its end, as
InfluxDB's ``aggregateWindow`` labels the sensor lines. The last bin of a
variable may still be filling: it is drawn at now, not at its future end.
A coarse window (a month at one point per hour) is a picture: a nonlinear
formula is applied to binned inputs.
"""

import numpy as np
import pandas as pd

from app.models import schema
from app.models.dataset import process_channel
from app.signals import graph, live, refs
from app.signals.catalog import Catalog
from app.signals.refs import kind

STEPS = (10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200,
         86400, 2 * 86400, 7 * 86400)
MAX_SIGNALS = 64
_LOCAL_FORMAT = "%Y-%m-%d %H:%M:%S"


def plot_step(span_seconds, points):
    """The grid step for a window of ``span_seconds`` drawn with about ``points`` points."""
    wanted = float(span_seconds) / max(int(points), 1)
    for step in STEPS:
        if step >= wanted:
            return step
    return STEPS[-1]


def parse_signals(texts):
    """
    The ``signals`` parameter: text forms of formula variables and model
    outputs. Returns ``(refs, error)``; sensors are asked for with
    ``fields`` and ``nodes``.
    """
    out = []
    for text in texts:
        try:
            ref = refs.parse_text(text)
        except ValueError as e:
            return None, str(e)
        if kind(ref) == "sensor":
            return None, f"{text}: sensors are asked for with fields and nodes"
        out.append(ref)
    if len(out) > MAX_SIGNALS:
        return None, f"at most {MAX_SIGNALS} signals at a time"
    return out, None


def _local(index, tz):
    return [t.tz_convert(tz).strftime(_LOCAL_FORMAT) for t in index]


def _line(labels, values, tz, now=None, *, step=False):
    """
    ``{"t", "v"}`` with runs of invalid bins collapsed into one null (the
    line breaks there) and the leading and trailing ones dropped. With
    ``now``, a last label after it is drawn at it.
    """
    values = np.asarray(values, dtype=float)
    valid = ~np.isnan(values)
    if not valid.any():
        return None
    first, last = np.flatnonzero(valid)[[0, -1]]
    keep = []
    for i in range(first, last + 1):
        if valid[i] or (valid[i - 1] if i > first else False):
            keep.append(i)
    times = _local(labels[keep], tz)
    if now is not None and labels[keep[-1]] > now:
        times[-1] = now.tz_convert(tz).strftime(_LOCAL_FORMAT)
    line = {"t": times,
            "v": [None if np.isnan(values[i]) else round(float(values[i]), 4) for i in keep]}
    if step:
        line["step"] = True
    return line


def _points(labels, values, tz, gap):
    """
    Sparse points (a model's predictions on a finer grid): the empty bins
    are left out, and a null is put where two points are further apart
    than ``gap`` seconds, so a pause is not drawn as a straight line.
    Returns the line and the last point's label (UTC).
    """
    values = np.asarray(values, dtype=float)
    idx = np.flatnonzero(~np.isnan(values))
    if not len(idx):
        return None, None
    seconds = schema.epoch_seconds(labels)
    times, out = [], []
    local = _local(labels[idx], tz)
    for j, i in enumerate(idx):
        if j and seconds[i] - seconds[idx[j - 1]] > gap:
            times.append(local[j])
            out.append(None)
        times.append(local[j])
        out.append(round(float(values[i]), 4))
    return {"t": times, "v": out}, labels[idx[-1]]


def signal_series(store, source, texts, start, stop, *, points=1500, now=None,
                  ahead=False, tz=schema.DEFAULT_TZ, catalog=None):
    """
    The lines of formula variables and model outputs over a plot's window.

    Args:
        texts (list): text forms (``var:living_dt.dt``,
            ``model:living_gbm.nRF52_3.Temperature+1h``, ``…[issued]``).
        start, stop: the window, aware UTC.
        points (int): about how many points a line gets.
        now: the clock (aware UTC); defaults to it.
        ahead (bool): the window ends now (a relative range): model outputs
            in the target view reach past it, up to their horizon.

    Returns:
        dict: ``{"signals": {text: {"t", "v", "step"?} | {"error"} | {}},
        "aggregate_seconds": step, "ahead_stop": local string | None}``.
        ``{}`` is a signal with no data in the window.
    """
    catalog = catalog or Catalog(store)
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    start, stop = schema.parse_time(start), schema.parse_time(stop)
    span = max((stop - start).total_seconds(), 1.0)
    step = plot_step(span, points)
    grid_start = schema.floor_to_grid(start, step)
    past_stop = schema.ceil_to_grid(min(stop, now), step)
    if past_stop <= grid_start:
        past_stop = grid_start + pd.Timedelta(seconds=step)

    out, ahead_stop = {}, None
    programs = {}
    for text in texts:
        try:
            ref = refs.parse_text(text)
        except ValueError as e:
            out[text] = {"error": str(e)}
            continue
        if kind(ref) == "var":
            try:
                programs[text] = (graph.expand(ref, catalog), ref["output"],
                                  catalog.resolve(ref))
            except graph.ExpandError as e:
                out[text] = {"error": str(e)}
        elif kind(ref) == "model":
            m = catalog.models.get(ref["model"])
            if m is None or not m["uid"]:
                out[text] = {"error": f"model {ref['model']} deleted"}
                continue
            ref["uid"] = m["uid"]
            info = catalog.resolve(ref)
            if info["error"]:
                out[text] = {"error": info["error"]}
                continue
            try:
                line, last = _model_line(source, ref, info, grid_start, stop, now, step,
                                         ahead, tz)
            except Exception as e:          # a dead database must not break the plot
                out[text] = {"error": f"could not read the data: {e}"}
                continue
            out[text] = line or {}
            if line and refs.view(ref) == "target" and ahead:
                if last > stop and (ahead_stop is None or last > ahead_stop):
                    ahead_stop = last
        else:
            out[text] = {"error": f"{text}: sensors are asked for with fields and nodes"}

    if programs:
        _variable_lines(programs, source, grid_start, past_stop, now, step, tz, catalog, out)
    return {"signals": out, "aggregate_seconds": step,
            "ahead_stop": ahead_stop.tz_convert(tz).strftime(_LOCAL_FORMAT)
            if ahead_stop is not None else None}


def _model_line(source, ref, info, grid_start, stop, now, step, ahead, tz):
    horizon = int(info.get("horizon") or 0)
    if refs.view(ref) == "issued":
        until = min(stop, now)                  # issued at t: nothing after now
    elif ahead:
        until = max(stop, now) + pd.Timedelta(seconds=horizon)
    else:
        until = stop
    grid_stop = schema.ceil_to_grid(until, step)
    if grid_stop <= grid_start:
        return None, None
    frame = source.model_output(ref["model"], ref["output"], refs.view(ref),
                                grid_start, grid_stop, step)
    labels = frame.index
    values = frame["value"].to_numpy(dtype=float)
    keep = labels > grid_start
    gap = max(schema.parse_duration(info["max_gap"]), step) + step
    return _points(labels[keep], values[keep], tz, gap)


def _variable_lines(programs, source, grid_start, grid_stop, now, step, tz, catalog, out):
    """Every variable on one grid, each leaf queried once."""
    gaps = [schema.parse_duration(leaf["max_gap"]) for program, _, _ in programs.values()
            for leaf in program["inputs"].values()]
    margin = max(gaps) if gaps else 0
    margin += (-margin) % step
    read_start = grid_start - pd.Timedelta(seconds=margin)
    reader = live.LeafReader(source, read_start, grid_stop, step)
    labels = None
    for text, (program, output, info) in programs.items():
        try:
            leaves = {}
            for alias, leaf in program["inputs"].items():
                values = reader.values(leaf)
                labels = reader.labels
                leaves[alias] = process_channel(values, schema.epoch_seconds(labels), "step",
                                                schema.parse_duration(leaf["max_gap"]))["hold"]
            if labels is None:
                from app.models.source import grid_labels
                labels = grid_labels(read_start, grid_stop, step)
            values = graph.evaluate_program(program, output, leaves, labels, tz, n=len(labels))
        except Exception as e:              # a dead database must not break the plot
            out[text] = {"error": f"could not read the data: {e}"}
            continue
        keep = labels > grid_start
        is_bool = info.get("group") in ("bool", "onoff")
        out[text] = _line(labels[keep], values[keep], tz, now, step=is_bool) or {}
