"""
Execution: live predictions, the live tally, the predictions bucket
(designs/model-design.md, Step 3 "Execution"; designs/variables-design.md,
"Timing between models"). Build step 11.

One **tick** at an aligned time ``t`` (a multiple of a model's ``every``,
counted from 00:00 UTC) runs every due model:

1. The due models are put in **levels** (``app.signals.graph.levels``):
   level 0 reads no due model's *issued* output, level 1 only level-0
   outputs, and so on. Without such a dependency there is one level.
2. Within a level the models are grouped **by data set**. Per data set,
   once: query its channels through the tick's :class:`TickCache` (one
   query per node, aggregate and frequency for the whole tick, however
   many data sets read it), resample and validate with the builder's own
   functions, evaluate formula channels from their frozen programs, and
   build the full feature vector at ``t`` in physical units, with
   per-feature validity (NaN = invalid).
3. Per model: select its fitted columns; if one is invalid, **skip** with
   the reason ("ble_out.Temperature: no data for 1h 3min"). Otherwise
   scale with its own scaler copy, predict, inverse-scale.
4. A level's predictions are **injected** into the cache before the next
   level runs, so a consumer at ``t`` reads its producer's prediction
   issued at ``t`` (the issued view) without a query.
5. Pending predictions whose target time has come **mature**: the actual
   is the target column of the same grid (the same resampling as the
   training labels), the squared error goes into the decaying ``S``/``N``
   tally (``metrics.tally_update``), per cell.
6. **One batch write** per tick to ``<prefix>_models``: measurement = model
   id, tags ``horizon`` (canonical duration) and ``generation``, one field
   per target channel (``…_std`` for a model's own standard error) and
   ``issued_at`` (epoch seconds); timestamp = the target time ``t + h``.
   Then every model's ``live.json``.

Nothing here knows about threads or clocks: :meth:`Executor.tick` runs one
tick at any ``t`` over any :class:`~app.models.source.BinnedSource`, so the
demo export (build step 14) can drive it with a simulated clock over files.
The thread that calls it on the wall clock is ``runtime.py``.

live.json (``data/models/models/<id>/live.json``)::

    {"generation": 2,
     "cells":   {channel: {horizon: {"S", "N", "t_last"}}},
     "pending": [{"target": iso, "horizon": "1h", "issued_at": iso,
                  "values": {channel: value}}],
     "latest":  {"issued_at": iso, "values": {channel: {horizon: value}},
                 "std": {channel: {horizon: value}}},
     "last_run": {"at": iso, "ok": bool, "reason": str | None,
                  "predictions": n}}

The cells and pending entries belong to one generation: a retrain resets
the file (``training.train``), and a file of another generation is started
over here too.
"""

import copy
import logging
import math
import os
import time

import numpy as np
import pandas as pd

from app.models import schema
from app.models.dataset import leaf_raw_key, process, process_channel, query_channels
from app.models.framing import feature_specs, frame, scale_x, unscale_std
from app.models.metrics import tally_update
from app.models.schema import format_duration, format_time, human_duration, parse_duration
from app.models.source import grid_labels
from app.models.store import mtime_ns, read_json, write_json

logger = logging.getLogger(__name__)

# Pending predictions whose target time is further back than this are
# dropped unevaluated (after a long downtime): the query that would mature
# them would reach back too far for one tick.
PENDING_REACH = 2 * 86400
TZ = schema.DEFAULT_TZ


# ---------------------------------------------------------------------- #
#  Small helpers                                                          #
# ---------------------------------------------------------------------- #
def channel_gap(ch):
    """How long a channel's last value stays valid: its ``max_gap``, or for a
    formula channel the longest of its leaves'."""
    if schema.channel_kind(ch) == "var":
        gaps = [parse_duration(leaf.get("max_gap") or "0")
                for leaf in schema.program_leaves(ch).values()]
        return max(gaps) if gaps else 0
    return parse_duration(ch.get("max_gap") or "0")


def is_due(every, t):
    """Aligned ticks: ``t`` is a multiple of ``every`` from 00:00 UTC."""
    return schema.epoch(t) % every == 0


def model_every(cfg):
    """A model's ``every`` in seconds, or None if it is unusable."""
    try:
        every = parse_duration(cfg.get("every") or schema.DEFAULTS["every"])
    except (ValueError, TypeError):
        return None
    return every if every > 0 and schema.DAY % every == 0 else None


def _iso(ts, tz=TZ):
    return format_time(ts, tz)


# ---------------------------------------------------------------------- #
#  Where predictions go                                                  #
# ---------------------------------------------------------------------- #
class InfluxSink:
    """
    The live installation: ``<prefix>_models`` in InfluxDB, created on
    first use. One batch write per tick.
    """

    def __init__(self, client, org, bucket):
        self.client = client
        self.org = org
        self.bucket = bucket
        self._ensured = False

    def write(self, points):
        from app.util.influxdb import ensure_bucket, write_points
        if not points:
            return 0
        if not self._ensured:
            ensure_bucket(self.client, self.org, self.bucket)
            self._ensured = True
        write_points(self.client, self.org, self.bucket, points)
        return len(points)


class MemorySink:
    """
    Keeps the points (the tests; the demo export's backfill). With a
    :class:`~app.models.source.FileSource` given, every write is also added
    to it, so later ticks read the predictions as they would from InfluxDB.
    """

    def __init__(self, source=None):
        self.points = []
        self.source = source

    def write(self, points):
        self.points.extend(points)
        if self.source is not None and hasattr(self.source, "add_predictions"):
            for model, rows in points_to_rows(points).items():
                self.source.add_predictions(model, rows)
        return len(points)

    def frames(self):
        """``{model id: DataFrame(time, horizon, field, value, generation)}``:
        the FileSource's predictions format."""
        return points_to_rows(self.points)


def points_to_rows(points):
    """Points as the long rows a FileSource reads (``issued_at`` left out)."""
    rows = {}
    for p in points:
        for field, value in p["fields"].items():
            if field == "issued_at":
                continue
            rows.setdefault(p["measurement"], []).append(
                {"time": p["time"], "horizon": p["tags"]["horizon"], "field": field,
                 "value": value, "generation": int(p["tags"]["generation"])})
    return {m: pd.DataFrame(r) for m, r in rows.items()}


# ---------------------------------------------------------------------- #
#  The tick's query cache                                                 #
# ---------------------------------------------------------------------- #
class _Recorder:
    """A source that answers nothing and remembers what was asked: the
    planning pass that lets the cache query each (node, fn, every) once,
    over the union of every data set's window."""

    def __init__(self):
        self.binned_calls = []
        self.output_calls = []

    def binned(self, node, fields, start, stop, every, fn):
        self.binned_calls.append((node, tuple(fields), start, stop, every, fn))
        frame_ = pd.DataFrame(index=grid_labels(start, stop, every))
        for f in fields:
            frame_[f] = np.nan
        return frame_

    def model_output(self, model, output, view, start, stop, every):
        self.output_calls.append((model, output, view, start, stop, every))
        frame_ = pd.DataFrame(index=grid_labels(start, stop, every))
        frame_["value"] = np.nan
        frame_.attrs["generations"] = []
        return frame_


class TickCache:
    """
    A :class:`~app.models.source.BinnedSource` in front of the real one for
    the duration of one tick (designs/model-design.md, "Per data set").

    - Sensor queries are keyed by (node, aggregate, frequency): two data sets
      reading the same sensor at the same frequency share one query, over
      the union of their windows and fields (:meth:`plan` gathers them
      first; a request outside what was planned widens the entry).
    - Model outputs likewise, by (model, output, view, frequency).
    - :meth:`inject` adds a prediction issued at the tick, so a consumer in a
      later level reads it in the issued view before anything is written.
    """

    def __init__(self, source):
        self.source = source
        self._binned = {}       # (node, every, fn) -> {"start", "stop", "fields", "frame"}
        self._outputs = {}      # (model, output, view, every) -> {"start", "stop", "frame"}
        self._plan_b = {}
        self._plan_o = {}
        self._injected = {}     # (model, output) -> {Timestamp: value}
        self.queries = 0

    # -- planning ----------------------------------------------------------
    def plan(self, recorder):
        for node, fields, start, stop, every, fn in recorder.binned_calls:
            key = (node, int(every), fn)
            p = self._plan_b.setdefault(key, {"start": start, "stop": stop, "fields": set()})
            p["start"], p["stop"] = min(p["start"], start), max(p["stop"], stop)
            p["fields"].update(fields)
        for model, output, view, start, stop, every in recorder.output_calls:
            key = (model, output, view, int(every))
            p = self._plan_o.setdefault(key, {"start": start, "stop": stop})
            p["start"], p["stop"] = min(p["start"], start), max(p["stop"], stop)

    # -- the BinnedSource interface ---------------------------------------
    def binned(self, node, fields, start, stop, every, fn):
        every = int(every)
        key = (node, every, fn)
        entry = self._binned.get(key)
        fields = list(fields)
        if entry is None or start < entry["start"] or stop > entry["stop"] \
                or not set(fields) <= entry["fields"]:
            plan = self._plan_b.get(key) or {"start": start, "stop": stop, "fields": set()}
            a = min([start, plan["start"]] + ([entry["start"]] if entry else []))
            b = max([stop, plan["stop"]] + ([entry["stop"]] if entry else []))
            want = set(fields) | plan["fields"] | (entry["fields"] if entry else set())
            self.queries += 1
            got = self.source.binned(node, sorted(want), a, b, every, fn)
            entry = {"start": a, "stop": b, "fields": want, "frame": got}
            self._binned[key] = entry
        labels = grid_labels(start, stop, every)
        return entry["frame"].reindex(labels)[fields]

    def model_output(self, model, output, view, start, stop, every):
        every = int(every)
        key = (model, output, view, every)
        entry = self._outputs.get(key)
        if entry is None or start < entry["start"] or stop > entry["stop"]:
            plan = self._plan_o.get(key) or {"start": start, "stop": stop}
            a = min([start, plan["start"]] + ([entry["start"]] if entry else []))
            b = max([stop, plan["stop"]] + ([entry["stop"]] if entry else []))
            self.queries += 1
            got = self.source.model_output(model, output, view, a, b, every)
            entry = {"start": a, "stop": b, "frame": got}
            self._outputs[key] = entry
        labels = grid_labels(start, stop, every)
        out = entry["frame"].reindex(labels)
        out.attrs["generations"] = list(entry["frame"].attrs.get("generations") or [])
        if view == "issued":
            for ts, value in (self._injected.get((model, output)) or {}).items():
                if ts in out.index:
                    out.loc[ts, "value"] = value
        return out

    def inject(self, model, output, t, value, generation=None):
        """A prediction issued at ``t``: the issued view's value at ``t``."""
        self._injected.setdefault((model, output), {})[t] = float(value)


# ---------------------------------------------------------------------- #
#  The live feature vector of one data set                               #
# ---------------------------------------------------------------------- #
def live_config(ds_cfg):
    """The data set as execution reads it: no exclusions (they are history)."""
    cfg = copy.deepcopy(ds_cfg)
    cfg["exclusions"] = []
    return cfg


def live_start(ds_cfg, t, pending_targets=()):
    """
    Where the live query for ``t`` starts: every lag reaches back to a
    valid last value (``t - max(lags) - max_gap``), and every pending
    target time ``T`` that may mature has its window ``[T - max_gap, ...]``.
    """
    d = schema.durations(ds_cfg)
    freq = d["frequency"]
    gap = max([channel_gap(ch) for ch in ds_cfg["channels"]] + [0])
    start = t - pd.Timedelta(seconds=d["max_lag"] + gap + freq)
    for target in pending_targets:
        start = min(start, target - pd.Timedelta(seconds=gap + freq))
    return schema.floor_to_grid(start, freq)


def live_vector(source, ds_cfg, t, start=None, tz=TZ):
    """
    Everything one data set offers at ``t``, in physical units.

    Returns:
        dict: ``X`` (one row: every offered feature, NaN where invalid),
        ``B`` (each target channel's hold value at ``t``), ``grid`` (the
        target and hold columns over the window, for maturing), ``raw``,
        ``labels``, ``cfg``, ``t``.
    """
    cfg = live_config(ds_cfg)
    start = live_start(cfg, t) if start is None else start
    labels, raw = query_channels(source, cfg, start, t)
    result = process(cfg, labels, raw, tz=tz)
    grid = result["grid"]
    features = feature_specs(cfg)
    X, _, B = frame(grid, pd.DatetimeIndex([t]), cfg, features=features, tz=tz)
    return {"X": X, "B": B, "grid": grid, "raw": raw, "labels": labels, "cfg": cfg,
            "t": t, "features": features}


def _age_text(ref, values, seconds, idx, catalog=None):
    """Why a value is missing at grid index ``idx``: "no data for 42min"."""
    if ref.get("model") is not None and catalog is not None:
        m = catalog.model_by_ref(ref)
        if m is None:
            return f"model {ref['model']} deleted"
        if not m["active"]:
            return f"{ref['model']} not running"
    observed = np.flatnonzero(~np.isnan(values[:idx + 1]))
    if not len(observed):
        return f"no data for over {human_duration(int(seconds[idx] - seconds[0]))}"
    return f"no data for {human_duration(int(seconds[idx] - seconds[observed[-1]]))}"


def why_invalid(ch, vector, at, catalog=None):
    """The reason a channel has no valid input value at ``at``."""
    key = schema.channel_key(ch)
    labels = vector["labels"]
    seconds = schema.epoch_seconds(labels)
    try:
        idx = labels.get_loc(at)
    except KeyError:
        return f"{key}: outside the window read"
    lag = int(schema.epoch(vector["t"]) - schema.epoch(at))
    where = f"{key} at -{format_duration(lag)}" if lag else key
    if schema.channel_kind(ch) == "var":
        parts = []
        for alias, leaf in schema.program_leaves(ch).items():
            values = vector["raw"][leaf_raw_key(leaf)]
            held = process_channel(values, seconds, "step", parse_duration(leaf["max_gap"]))
            if np.isnan(held["hold"][idx]):
                parts.append(f"{alias} {_age_text(leaf, values, seconds, idx, catalog)}")
        return f"{where}: " + ("; ".join(parts) if parts else
                               "not defined for these values (e.g. a division by zero)")
    return f"{where}: {_age_text(ch, vector['raw'][key], seconds, idx, catalog)}"


# ---------------------------------------------------------------------- #
#  One model at one tick                                                 #
# ---------------------------------------------------------------------- #
def predict_one(model_id, meta, estimator, vector, *, want_std=False, catalog=None):
    """
    The model's predictions at ``vector["t"]``, or the reason it skips.

    Returns:
        dict: ``{"values": {channel: {horizon_s: v}}, "std": {...}}`` or
        ``{"skip": reason}``.
    """
    from app.models.framing import parse_target_name
    from app.models.training import predict_physical
    cfg = vector["cfg"]
    t = vector["t"]
    names = [f["name"] for f in meta["features"]]
    missing = [n for n in names if n not in vector["X"].columns]
    if missing:
        return {"skip": f"inputs the model was fitted with are not offered by its data set: "
                        f"{', '.join(missing[:3])}" + (" …" if len(missing) > 3 else "")}
    row = vector["X"].iloc[0]
    by_key = {schema.channel_key(c): c for c in cfg["channels"]}
    reasons = []
    seen = set()

    def invalid(key, lag):
        if (key, lag) in seen:
            return
        seen.add((key, lag))
        ch = by_key.get(key)
        reasons.append(why_invalid(ch, vector, t - pd.Timedelta(seconds=lag), catalog)
                       if ch is not None else f"{key}: not in the data set")

    for spec in meta["features"]:
        if "channel" in spec and not np.isfinite(row[spec["name"]]):
            invalid(spec["channel"], int(spec["lag"]))
    if meta.get("target_mode") == "delta":
        for key in vector["B"].columns:
            if not np.isfinite(vector["B"][key].iloc[0]):
                invalid(key, 0)
    if reasons:
        # Group by channel: one reason per channel, the shortest lag first.
        return {"skip": "; ".join(reasons)}
    X = vector["X"][names]
    Y = predict_physical(estimator, meta, X, vector["B"])
    values = {}
    for name in Y.columns:
        key, h = parse_target_name(name)
        v = float(Y[name].iloc[0])
        if math.isfinite(v):
            values.setdefault(key, {})[h] = v
    std = {}
    if want_std and hasattr(estimator, "predict_std"):
        X_s = scale_x(X, meta["features"], meta["scaler"])
        raw = estimator.predict_std(X_s)
        S = unscale_std(pd.DataFrame(raw, index=X.index, columns=list(Y.columns)), meta["scaler"])
        for name in S.columns:
            key, h = parse_target_name(name)
            v = float(S[name].iloc[0])
            if math.isfinite(v):
                std.setdefault(key, {})[h] = v
    if not values:
        return {"skip": "the model predicted nothing usable (NaN)"}
    return {"values": values, "std": std}


def mature(live, vector, half_life, gaps, now, tz=TZ):
    """
    Score the pending predictions whose target time has come.

    A channel of a pending entry matures at the first tick where the target
    at its target time is valid by the data set's rule (the grid's target
    column is not NaN there); it is dropped once it is still invalid
    ``max_gap`` after the target time, or when the target time is older
    than :data:`PENDING_REACH`. The tally decays by target time.

    Returns:
        int: how many errors were added.
    """
    grid = vector["grid"]
    t = vector["t"]
    cells = live.setdefault("cells", {})
    keep, added = [], 0
    for entry in live.get("pending") or []:
        try:
            target = schema.parse_time(entry["target"])
        except (KeyError, ValueError):
            continue
        if target > t:
            keep.append(entry)
            continue
        if (t - target).total_seconds() > PENDING_REACH:
            continue
        left = {}
        for key, value in (entry.get("values") or {}).items():
            actual = np.nan
            if key in grid.columns and target in grid.index:
                actual = float(grid.at[target, key])
            if math.isfinite(actual):
                e2 = (float(value) - actual) ** 2
                cell = cells.setdefault(key, {}).get(entry["horizon"])
                cells[key][entry["horizon"]] = tally_update(cell, e2, schema.epoch(target), half_life)
                added += 1
            elif (t - target).total_seconds() <= gaps.get(key, 0):
                left[key] = value
        if left:
            keep.append(dict(entry, values=left))
    live["pending"] = keep
    return added


# ---------------------------------------------------------------------- #
#  The executor                                                          #
# ---------------------------------------------------------------------- #
class Executor:
    """
    Runs ticks against a store, a source and a sink.

    Args:
        store (ModelStore): configs, artifacts, live.json.
        source (BinnedSource): where sensor history and model outputs come
            from (InfluxSource live; a FileSource in the tests and the demo).
        sink: where predictions go (:class:`InfluxSink`, :class:`MemorySink`).
        tz (str): the dashboard's timezone (calendar features, times in files).
    """

    def __init__(self, store, source, sink, tz=None):
        self.store = store
        self.source = source
        self.sink = sink
        self.tz = tz or store.tz
        self._loaded = {}       # model id -> (stamp, estimator, meta)
        self.last = None        # the last tick's report

    # -- which models -----------------------------------------------------
    def active_models(self):
        """``{id: (cfg, every)}`` of the active models with a usable ``every``."""
        out = {}
        for model_id in self.store.model_ids():
            try:
                cfg = read_json(self.store.model_path(model_id)) or {}
            except Exception:
                continue
            if cfg.get("active") is not True:
                continue
            every = model_every(cfg)
            if every is not None:
                out[model_id] = (dict(cfg, id=model_id), every)
        return out

    def due(self, t):
        return sorted(m for m, (_, every) in self.active_models().items() if is_due(every, t))

    def next_tick(self, after):
        """The first aligned time strictly after ``after`` (epoch seconds) at
        which some active model is due, or None when none is active."""
        everies = {every for _, every in self.active_models().values()}
        if not everies:
            return None
        after = int(math.floor(after))
        return min((after // e + 1) * e for e in everies)

    # -- artifacts --------------------------------------------------------
    def _model(self, model_id):
        from app.models.training import load_artifact
        path = self.store.artifact_path(model_id)
        if path is None:
            self._loaded.pop(model_id, None)
            return None, None
        stamp = (mtime_ns(path), mtime_ns(self.store.meta_path(model_id)))
        cached = self._loaded.get(model_id)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        meta = self.store.meta(model_id)
        estimator = load_artifact(self.store, model_id)
        self._loaded[model_id] = (stamp, estimator, meta)
        return estimator, meta

    def _live(self, model_id, generation):
        try:
            live = read_json(self.store.live_path(model_id)) or {}
        except Exception:
            live = {}
        if live.get("generation") != generation:
            live = {"generation": generation, "cells": {}, "pending": []}
        live.setdefault("cells", {})
        live.setdefault("pending", [])
        return live

    # -- one tick -------------------------------------------------------------
    def tick(self, t, model_ids=None):
        """
        Run every due model at ``t`` (or exactly ``model_ids``).

        Returns:
            dict: ``{"t", "levels", "ran": [ids], "skipped": {id: reason},
            "points": n, "write_error", "queries", "seconds"}``.
        """
        from app.models.registry import MODELS
        from app.signals import graph, refs
        from app.signals.catalog import Catalog
        started = time.monotonic()
        t = schema.parse_time(t)
        due = sorted(model_ids) if model_ids is not None else self.due(t)
        report = {"t": _iso(t, self.tz), "levels": [], "ran": [], "skipped": {},
                  "points": 0, "write_error": None, "queries": 0, "seconds": 0.0}
        if not due:
            self.last = report
            return report
        catalog = Catalog(self.store)
        levels = graph.levels(due, catalog)
        report["levels"] = levels
        cache = TickCache(self.source)

        # Load everything once: configs, data sets, artifacts, live files.
        models, skip = {}, {}
        for model_id in due:
            cfg, errors = self.store.load_model(model_id)
            if cfg is None:
                skip[model_id] = "the model's config cannot be read"
                continue
            cfg = dict(cfg, id=model_id)
            if errors:
                first = next(iter(errors.items()))
                skip[model_id] = "the model's config has errors: " + \
                    (f"{first[0]}: {first[1]}" if first[0] else str(first[1]))
                continue
            spec = MODELS.get(cfg.get("model"))
            if spec is None or not spec.is_available():
                skip[model_id] = ("unavailable: " + spec.unavailable_reason()) if spec \
                    else f"unknown model type {cfg.get('model')!r}"
                continue
            try:
                estimator, meta = self._model(model_id)
            except Exception as e:
                logger.error(f"loading {model_id}: {e}", exc_info=True)
                skip[model_id] = f"its artifact cannot be loaded: {e}"
                continue
            if estimator is None or meta is None:
                skip[model_id] = "untrained"
                continue
            ds_cfg, ds_errors = self.store.load_dataset(cfg.get("dataset") or "")
            if ds_cfg is None or ds_errors:
                skip[model_id] = f"its data set {cfg.get('dataset')} " + \
                    ("does not exist" if ds_cfg is None else "has errors")
                continue
            spec_std = "std" in (spec.capabilities or ())
            models[model_id] = {
                "cfg": cfg, "meta": meta, "estimator": estimator, "ds_cfg": ds_cfg,
                "live": self._live(model_id, int(meta.get("generation") or 0)),
                "want_std": spec_std and bool((cfg.get("options") or {}).get("predict_std")),
            }

        # Planning: what every data set will ask for, so that each sensor
        # is queried once over the union of the windows.
        windows = {}
        for model_id, m in models.items():
            ds_id = m["cfg"]["dataset"]
            pending = []
            for e in m["live"]["pending"]:
                try:
                    pending.append(schema.parse_time(e["target"]))
                except (KeyError, ValueError):
                    pass
            pending = [p for p in pending if p <= t and (t - p).total_seconds() <= PENDING_REACH]
            start = live_start(m["ds_cfg"], t, pending)
            windows[ds_id] = min(windows.get(ds_id, start), start)
        recorder = _Recorder()
        for ds_id, start in windows.items():
            ds_cfg = next(m["ds_cfg"] for m in models.values() if m["cfg"]["dataset"] == ds_id)
            try:
                query_channels(recorder, live_config(ds_cfg), start, t)
            except Exception:
                pass
        cache.plan(recorder)

        points = []
        for level in levels:
            groups = {}
            for model_id in level:
                if model_id in models:
                    groups.setdefault(models[model_id]["cfg"]["dataset"], []).append(model_id)
            for ds_id, ids in sorted(groups.items()):
                ds_cfg = models[ids[0]]["ds_cfg"]
                try:
                    vector = live_vector(cache, ds_cfg, t, windows[ds_id], self.tz)
                except Exception as e:
                    logger.error(f"tick {t}: reading {ds_id}: {e}", exc_info=True)
                    for model_id in ids:
                        skip[model_id] = f"could not read the inputs: {e}"
                    continue
                gaps = {schema.channel_key(c): channel_gap(c)
                        for c in schema.target_channels(ds_cfg)}
                half_life = parse_duration(ds_cfg.get("live_half_life") or
                                           schema.DEFAULTS["live_half_life"])
                for model_id in ids:
                    m = models[model_id]
                    try:
                        mature(m["live"], vector, half_life, gaps, t, self.tz)
                    except Exception as e:
                        logger.error(f"tick {t}: maturing {model_id}: {e}", exc_info=True)
                    try:
                        result = predict_one(model_id, m["meta"], m["estimator"], vector,
                                             want_std=m["want_std"], catalog=catalog)
                    except Exception as e:
                        logger.error(f"tick {t}: {model_id}: {e}", exc_info=True)
                        result = {"skip": f"error: {e}"}
                    if "skip" in result:
                        skip[model_id] = result["skip"]
                        continue
                    m["result"] = result
                    points.extend(self._points(model_id, m, result, t))
                    self._remember(m, result, t)
                    for key, hs in result["values"].items():
                        for h, v in hs.items():
                            cache.inject(model_id, refs.output_name(key, h), t, v)
                    for key, hs in result["std"].items():
                        for h, v in hs.items():
                            cache.inject(model_id, refs.output_name(key, h, std=True), t, v)
                    report["ran"].append(model_id)

        try:
            report["points"] = self.sink.write(points) if points else 0
        except Exception as e:
            logger.error(f"tick {t}: writing {len(points)} predictions: {e}", exc_info=True)
            report["write_error"] = str(e)

        at = _iso(t, self.tz)
        for model_id in due:
            if model_id not in models and model_id not in skip:
                continue
            reason = skip.get(model_id)
            if model_id in models:
                live = models[model_id]["live"]
            else:
                # Not loaded (untrained, unavailable, …): keep its file as it
                # is, apart from the last run.
                try:
                    live = read_json(self.store.live_path(model_id)) or {}
                except Exception:
                    live = {}
                if not live and not self.store.artifact_path(model_id):
                    live = {"generation": 0, "cells": {}, "pending": []}
            n = sum(len(hs) for hs in (models.get(model_id, {}).get("result") or {})
                    .get("values", {}).values())
            run = {"at": at, "ok": reason is None, "reason": reason, "predictions": n}
            if reason is None and report["write_error"]:
                run["reason"] = f"predictions not written: {report['write_error']}"
            live["last_run"] = run
            report["skipped"].update({model_id: reason} if reason else {})
            if not os.path.exists(self.store.model_path(model_id)):
                continue            # deleted during the tick: leave nothing behind
            try:
                os.makedirs(self.store.model_dir(model_id), exist_ok=True)
                write_json(self.store.live_path(model_id), live)
            except Exception as e:
                logger.error(f"writing live.json of {model_id}: {e}")
        report["queries"] = cache.queries
        report["seconds"] = round(time.monotonic() - started, 3)
        self.last = report
        return report

    def _points(self, model_id, m, result, t):
        from app.models.source import horizon_tag
        generation = str(int(m["meta"].get("generation") or 0))
        by_h = {}
        for key, hs in result["values"].items():
            for h, v in hs.items():
                by_h.setdefault(h, {})[key] = v
        for key, hs in result["std"].items():
            for h, v in hs.items():
                by_h.setdefault(h, {})[f"{key}_std"] = v
        out = []
        for h, fields in sorted(by_h.items()):
            fields = dict(fields, issued_at=int(schema.epoch(t)))
            out.append({"measurement": model_id,
                        "tags": {"horizon": horizon_tag(h), "generation": generation},
                        "time": t + pd.Timedelta(seconds=h), "fields": fields})
        return out

    def _remember(self, m, result, t):
        live = m["live"]
        by_h = {}
        for key, hs in result["values"].items():
            for h, v in hs.items():
                by_h.setdefault(h, {})[key] = v
        for h, values in sorted(by_h.items()):
            live["pending"].append({"target": _iso(t + pd.Timedelta(seconds=h), self.tz),
                                    "horizon": format_duration(h),
                                    "issued_at": _iso(t, self.tz), "values": values})
        live["latest"] = {
            "issued_at": _iso(t, self.tz),
            "values": {k: {format_duration(h): v for h, v in hs.items()}
                       for k, hs in result["values"].items()},
            "std": {k: {format_duration(h): v for h, v in hs.items()}
                    for k, hs in result["std"].items()},
        }
