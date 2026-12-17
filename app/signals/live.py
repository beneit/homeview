"""
Current values and the 24 h preview of formula variables, over a data
source (designs/variables-design.md, "Validity", "The Variables tab").

Live, an input is its last value, valid while it is no older than its
``max_gap`` (the binding's override, else the signal's default). Hold
only, never interpolation: there is no future to interpolate towards. A
formula is evaluated on those values; where it is invalid, the reason
names the inputs that are missing ("outside: no data for 42 min").

Nothing here is stored: every value is computed when it is asked for, from
the leaves of the variable's expanded program.
"""

import numpy as np
import pandas as pd

from app.models import schema
from app.models.dataset import process_channel
from app.signals import graph, refs
from app.signals.refs import kind

LIVE_EVERY = 60                 # the grid the current value is read on
LIVE_LOOKBACK = 6 * 3600        # how far back a last value is looked for
PREVIEW_HOURS = 24
PREVIEW_EVERY = 300


class LeafReader:
    """
    Binned leaf values over one window, each (node, field, fn) or model
    output queried once, however many variables read it.
    """

    def __init__(self, source, start, stop, every):
        self.source = source
        self.start, self.stop, self.every = start, stop, every
        self.labels = None
        self._cache = {}

    def values(self, leaf):
        k = kind(leaf)
        fn = "mean" if leaf.get("fill") == "linear" else "last"
        key = (refs.text(leaf), fn)
        if key not in self._cache:
            if k == "model":
                frame = self.source.model_output(leaf["model"], leaf["output"], refs.view(leaf),
                                                 self.start, self.stop, self.every)
                values = frame["value"].to_numpy(dtype=float)
            else:
                frame = self.source.binned(leaf["node"], [leaf["field"]], self.start, self.stop,
                                           self.every, fn)
                values = frame[leaf["field"]].to_numpy(dtype=float) if leaf["field"] in frame \
                    else np.full(len(frame), np.nan)
            self.labels = frame.index
            self._cache[key] = values
        return self._cache[key]


def _window(now, every, span):
    stop = schema.floor_to_grid(now, every)
    return stop - pd.Timedelta(seconds=span), stop


def current(program, output, source, *, now=None, catalog=None, reader=None,
            tz=schema.DEFAULT_TZ):
    """
    The value of a program's output now.

    Returns:
        dict: ``{"value": float | None, "reason": str | None}``.
    """
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    gaps = {a: schema.parse_duration(leaf["max_gap"]) for a, leaf in program["inputs"].items()}
    span = max([LIVE_LOOKBACK] + [2 * g for g in gaps.values()])
    start, stop = _window(now, LIVE_EVERY, span)
    reader = reader or LeafReader(source, start, stop, LIVE_EVERY)
    leaves, missing = {}, []
    for alias, leaf in program["inputs"].items():
        values = reader.values(leaf)
        seconds = schema.epoch_seconds(reader.labels)
        held = process_channel(values, seconds, "step", gaps[alias])
        value = held["hold"][-1] if len(values) else np.nan
        leaves[alias] = np.array([value])
        if np.isnan(value):
            missing.append(_why(alias, leaf, values, seconds, catalog))
    result = graph.evaluate_program(program, output, leaves, pd.DatetimeIndex([stop]), tz, n=1)
    value = float(result[0])
    if np.isnan(value):
        return {"value": None, "reason": "; ".join(missing) if missing else
                "not defined for these values (e.g. log of a negative, a division by zero)"}
    return {"value": value, "reason": None}


def _why(alias, leaf, values, seconds, catalog):
    if kind(leaf) == "model" and catalog is not None:
        m = catalog.model_by_ref(leaf)
        if m is None:
            return f"{alias}: model {leaf['model']} deleted"
        if not m["active"]:
            return f"{alias}: {leaf['model']} not running"
    observed = np.flatnonzero(~np.isnan(values))
    if not len(observed):
        return f"{alias}: no data for over {schema.human_duration(int(seconds[-1] - seconds[0]))}" \
            if len(seconds) else f"{alias}: no data"
    age = int(seconds[-1] - seconds[observed[-1]])
    return f"{alias}: no data for {schema.human_duration(age)}"


def preview(program, output, source, *, now=None, hours=PREVIEW_HOURS, every=PREVIEW_EVERY,
            tz=schema.DEFAULT_TZ):
    """
    The last ``hours`` of a program's output at ``every``, each input held
    by its ``max_gap``.

    Returns:
        dict: ``{"times": [iso local], "values": [float | None]}``.
    """
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    gaps = {a: schema.parse_duration(leaf["max_gap"]) for a, leaf in program["inputs"].items()}
    margin = max(gaps.values()) if gaps else 0
    margin += (-margin) % every
    start, stop = _window(now, every, hours * 3600 + margin)
    reader = LeafReader(source, start, stop, every)
    leaves = {}
    labels = None
    for alias, leaf in program["inputs"].items():
        values = reader.values(leaf)
        labels = reader.labels
        leaves[alias] = process_channel(values, schema.epoch_seconds(labels), "step",
                                        gaps[alias])["hold"]
    if labels is None:
        from app.models.source import grid_labels
        labels = grid_labels(start, stop, every)
    result = graph.evaluate_program(program, output, leaves, labels, tz, n=len(labels))
    keep = labels > stop - pd.Timedelta(hours=hours)
    times = [t.tz_convert(tz).strftime("%Y-%m-%d %H:%M:%S") for t in labels[keep]]
    return {"times": times,
            "values": [None if np.isnan(v) else round(float(v), 6) for v in result[keep]]}
