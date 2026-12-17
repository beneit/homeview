"""
The segment builder (designs/model-design.md, Step 1 "Building segments").

From a data set config and a :class:`~app.models.source.BinnedSource`:

1. query every channel binned at the frequency (``mean`` for linear
   channels, ``last`` for step channels), labelled at the window end;
2. drop the bins inside the data set's exclusions;
3. per channel, decide **validity** at every grid point with one rule:

   - ``linear``: there are observations at ``a <= t <= b`` with
     ``b - a <= max_gap``;
   - ``step``: the last observation ``a <= t`` has ``t - a <= max_gap``;

   and compute two columns: the *target* version (linear interpolation, or
   the held value) and the *hold* version (the last value, never looking
   ahead, used for every input);
4. **segments** are the maximal runs where every channel is valid and no
   exclusion applies; a segment shorter than ``max(lags) + min(horizons)``
   cannot produce a sample and is dropped;
5. **split** the usable samples (every ``sample_stride``): the most recent
   ``min(test_fraction * n, test_max_samples)`` are the test set, and the
   training set ends ``max(horizons)`` before it (the embargo);
6. fit the **scaler** on the grid points the training samples use;
7. write ``segments.parquet`` (or ``.pkl.gz``) and ``build.json``.

The same per-channel functions serve execution (Step 3), which sees a short
live window instead of a data set's range.

Command line, for a look at real buckets before committing to gap settings::

    python -m app.models.dataset config/models/datasets/<id>.json --report
    python -m app.models.dataset <draft.json> --report --gaps 5min,22.5min,1h
    python -m app.models.dataset <id> --build          # build into data/models/
    ... --files demo/data/raw                          # read files, not InfluxDB
"""

import argparse
import gzip
import json
import logging
import math
import os
import pickle
import sys
import tempfile

import numpy as np
import pandas as pd

from app.models import available, schema
from app.models.schema import (format_duration, format_time, human_duration,
                                parse_duration, parse_time)
from app.models.source import grid_labels

logger = logging.getLogger(__name__)

HOLD = "|hold"


class BuildError(Exception):
    pass


def hold_column(key, fill):
    """The input column of a channel: ``key|hold`` for linear, ``key`` for step."""
    return key + HOLD if fill == "linear" else key


# ---------------------------------------------------------------------- #
#  Per channel                                                           #
# ---------------------------------------------------------------------- #
def process_channel(values, seconds, fill, max_gap):
    """
    Validity and the two value columns of one channel.

    Args:
        values (ndarray): binned values on the grid, NaN for empty bins.
        seconds (ndarray): the grid as int64 epoch seconds.
        fill (str): ``linear`` or ``step``.
        max_gap (int): seconds.

    Returns:
        dict: ``target``, ``hold`` (float arrays, NaN where not valid),
        ``valid`` (the channel's rule), ``hold_valid`` (the causal rule:
        last observation no older than ``max_gap``).
    """
    values = np.asarray(values, dtype=float)
    seconds = np.asarray(seconds, dtype=np.int64)
    n = len(values)
    obs = ~np.isnan(values)
    idx = np.arange(n)
    prev_idx = np.maximum.accumulate(np.where(obs, idx, -1)) if n else idx
    next_idx = (np.minimum.accumulate(np.where(obs, idx, n)[::-1])[::-1]) if n else idx
    has_prev, has_next = prev_idx >= 0, next_idx < n
    p, q = np.clip(prev_idx, 0, max(n - 1, 0)), np.clip(next_idx, 0, max(n - 1, 0))
    prev_t, next_t = seconds[p], seconds[q]
    prev_v, next_v = values[p], values[q]

    hold_valid = has_prev & (seconds - prev_t <= max_gap)
    hold = np.where(hold_valid, prev_v, np.nan)
    if fill == "step":
        return {"target": hold, "hold": hold, "valid": hold_valid,
                "hold_valid": hold_valid}
    valid = has_prev & has_next & (next_t - prev_t <= max_gap)
    span = (next_t - prev_t).astype(float)
    with np.errstate(invalid="ignore", divide="ignore"):
        w = np.where(span > 0, (seconds - prev_t) / np.where(span > 0, span, 1), 0.0)
    target = np.where(valid, prev_v + (next_v - prev_v) * w, np.nan)
    return {"target": target, "hold": hold, "valid": valid, "hold_valid": hold_valid}


def leaf_raw_key(leaf):
    """The raw column of a formula channel's leaf: its text and aggregate."""
    from app.signals.refs import text
    return f"{text(leaf)}#{'mean' if leaf.get('fill') == 'linear' else 'last'}"


def query_channels(source, cfg, start, stop, progress=None, generations=None):
    """
    Binned raw values of every channel, ``{key: ndarray}`` on the grid.

    One query per node and aggregate function, so the fields of one bucket
    share a round trip; the sensor leaves of formula channels are asked for
    in the same queries (``leaf_raw_key``). Model outputs (channels and
    leaves) are read through ``source.model_output``. A formula channel's
    own raw column is its program on the raw leaf bins (no hold): what the
    diagnosis counts as observed.

    Args:
        generations (dict | None): filled with ``{model-output text:
            [generations present]}`` (build.json records them).
    """
    from app.signals.graph import evaluate_program
    from app.signals.refs import text, view
    freq = parse_duration(cfg["frequency"])
    groups, models = {}, {}

    def want(node, fn, field, key):
        groups.setdefault((node, fn), {}).setdefault(field, []).append(key)

    for ch in cfg["channels"]:
        kind = schema.channel_kind(ch)
        fn = "mean" if ch.get("fill") == "linear" else "last"
        if kind == "sensor":
            want(ch["node"], fn, ch["field"], schema.channel_key(ch))
        elif kind == "model":
            models[schema.channel_key(ch)] = ch
        for leaf in schema.program_leaves(ch).values():
            if leaf.get("model") is not None:
                models[leaf_raw_key(leaf)] = leaf
            else:
                lfn = "mean" if leaf.get("fill") == "linear" else "last"
                want(leaf["node"], lfn, leaf["field"], leaf_raw_key(leaf))
    labels = grid_labels(start, stop, freq)
    out = {}
    steps = len(groups) + len(models)
    for i, ((node, fn), fields) in enumerate(sorted(groups.items())):
        if progress:
            progress(i / max(steps, 1) * 0.5, f"querying {node}")
        frame = source.binned(node, list(fields), start, stop, freq, fn)
        frame = frame.reindex(labels)
        for field, keys in fields.items():
            values = frame[field].to_numpy(dtype=float) \
                if field in frame else np.full(len(labels), np.nan)
            for key in keys:
                out[key] = values
    for j, (key, ref) in enumerate(sorted(models.items())):
        if progress:
            progress((len(groups) + j) / max(steps, 1) * 0.5, f"querying model {ref['model']}")
        frame = source.model_output(ref["model"], ref["output"], view(ref), start, stop, freq)
        out[key] = frame["value"].reindex(labels).to_numpy(dtype=float)
        if generations is not None:
            gens = generations.setdefault(text(ref), set())
            gens.update(frame.attrs.get("generations") or ())
    for ch in cfg["channels"]:
        if schema.channel_kind(ch) == "var":
            leaves = {a: out[leaf_raw_key(leaf)] for a, leaf in schema.program_leaves(ch).items()}
            out[schema.channel_key(ch)] = evaluate_program(ch["program"], ch["output"], leaves,
                                                           labels, n=len(labels))
    if generations is not None:
        for k in list(generations):
            generations[k] = sorted(generations[k])
    return labels, out


def _exclusion_windows(cfg, labels):
    """Each applicable exclusion as ``(mask, nodes)`` (nodes empty: all)."""
    freq = parse_duration(cfg["frequency"])
    seconds = schema.epoch_seconds(labels)
    nodes = schema.dataset_nodes(cfg)
    out = []
    for ex in cfg.get("exclusions") or ():
        ex_nodes = set(ex.get("nodes") or [])
        if ex_nodes and not ex_nodes & nodes:
            continue
        a, b = schema.epoch(ex["start"]), schema.epoch(ex["end"])
        out.append(((seconds - freq < b) & (seconds > a), ex_nodes))
    return out


def _node_mask(windows, node, n):
    """Bins whose observations of ``node`` are dropped (None: a model
    output, which only exclusions for every channel cover)."""
    mask = np.zeros(n, dtype=bool)
    for m, ex_nodes in windows:
        if not ex_nodes or (node is not None and node in ex_nodes):
            mask |= m
    return mask


def exclusion_masks(cfg, labels):
    """
    Bins touched by the data set's exclusions.

    A bin labelled ``t`` covers ``[t - frequency, t)``; it is excluded when
    that window overlaps ``[ex.start, ex.end)``.

    Returns:
        tuple: ``(excluded, per_channel)``: grid points no segment may
        contain, and ``{key: mask}`` of bins whose observations are dropped
        (all channels, or those of the listed nodes; for a formula channel,
        the bins where any of its sensor leaves is dropped).
    """
    n = len(labels)
    windows = _exclusion_windows(cfg, labels)
    excluded = np.zeros(n, dtype=bool)
    for m, _ in windows:
        excluded |= m
    per_channel = {}
    for ch in cfg["channels"]:
        kind = schema.channel_kind(ch)
        if kind == "var":
            mask = np.zeros(n, dtype=bool)
            for leaf in schema.program_leaves(ch).values():
                mask |= _node_mask(windows, leaf.get("node") if leaf.get("model") is None
                                   else None, n)
        else:
            mask = _node_mask(windows, ch["node"] if kind == "sensor" else None, n)
        per_channel[schema.channel_key(ch)] = mask
    return excluded, per_channel


def formula_columns(ch, labels, raw, windows, tz=schema.DEFAULT_TZ):
    """
    A formula channel's target and hold columns: its program evaluated on
    the interpolated leaves and on the ``|hold`` leaves, each leaf with its
    own fill, max_gap and exclusions (the rule of :func:`process_channel`).
    Valid where the program is.
    """
    from app.signals.graph import evaluate_program
    seconds = schema.epoch_seconds(labels)
    target, hold = {}, {}
    for alias, leaf in schema.program_leaves(ch).items():
        values = raw[leaf_raw_key(leaf)].copy()
        values[_node_mask(windows, leaf.get("node") if leaf.get("model") is None else None,
                          len(labels))] = np.nan
        result = process_channel(values, seconds, leaf["fill"], parse_duration(leaf["max_gap"]))
        target[alias], hold[alias] = result["target"], result["hold"]
    n = len(labels)
    t = evaluate_program(ch["program"], ch["output"], target, labels, tz, n=n)
    hd = evaluate_program(ch["program"], ch["output"], hold, labels, tz, n=n)
    return t, hd, ~np.isnan(t)


def process(cfg, labels, raw, gap_override=None, tz=schema.DEFAULT_TZ):
    """
    Everything after the query: exclusions, validity, values, segments.

    Args:
        gap_override (int | None): use this ``max_gap`` (seconds) for every
            linear channel (the ``--report`` sweep). Step channels keep their
            own: a contact sensor with a 50-minute heartbeat would otherwise
            make every value below an hour meaningless. Formula channels
            keep their leaves' own.

    Returns:
        dict: ``grid`` (DataFrame of all columns on the whole grid, NaN where
        invalid), ``valid`` ({key: mask}), ``usable`` (mask), ``segments``
        (list of (first_index, last_index) kept), ``dropped`` (count, points).
    """
    seconds = schema.epoch_seconds(labels)
    excluded, per_channel = exclusion_masks(cfg, labels)
    windows = _exclusion_windows(cfg, labels)
    d = schema.durations(cfg)
    columns, valid = {}, {}
    all_valid = ~excluded
    for ch in cfg["channels"]:
        key = schema.channel_key(ch)
        if schema.channel_kind(ch) == "var":
            target, hold, ok = formula_columns(ch, labels, raw, windows, tz)
            columns[key], columns[key + HOLD] = target, hold
            valid[key] = ok
            all_valid &= ok
            continue
        values = raw[key].copy()
        values[per_channel[key]] = np.nan
        gap = (gap_override if gap_override is not None and ch["fill"] == "linear"
               else parse_duration(ch["max_gap"]))
        result = process_channel(values, seconds, ch["fill"], gap)
        columns[key] = result["target"]
        if ch["fill"] == "linear":
            columns[key + HOLD] = result["hold"]
        valid[key] = result["valid"]
        all_valid &= result["valid"]

    runs = _runs(all_valid)
    min_span = d["max_lag"] + d["min_horizon"]
    freq = d["frequency"]
    kept, dropped_count, dropped_points = [], 0, 0
    for a, b in runs:
        if (b - a) * freq >= min_span:
            kept.append((a, b))
        else:
            dropped_count += 1
            dropped_points += b - a + 1
    grid = pd.DataFrame(columns, index=labels)
    return {"grid": grid, "valid": valid, "usable": all_valid, "segments": kept,
            "dropped": (dropped_count, dropped_points), "raw": raw}


def _runs(mask):
    """Maximal runs of True as inclusive (first, last) index pairs."""
    mask = np.asarray(mask, dtype=bool)
    if not mask.any():
        return []
    padded = np.concatenate([[False], mask, [False]])
    changes = np.flatnonzero(padded[1:] != padded[:-1])
    starts, ends = changes[::2], changes[1::2] - 1
    return list(zip(starts.tolist(), ends.tolist()))


# ---------------------------------------------------------------------- #
#  Samples, split, scaler                                                #
# ---------------------------------------------------------------------- #
def sample_times(segments, cfg):
    """
    Usable sample times per segment: on the ``sample_stride`` grid (from the
    epoch), with every lag inside the segment and at least the shortest
    horizon's target inside it.

    Args:
        segments: list of ``(start, end)`` Timestamps (inclusive).

    Returns:
        list: one DatetimeIndex per segment.
    """
    d = schema.durations(cfg)
    out = []
    for start, end in segments:
        first = schema.epoch(start) + d["max_lag"]
        last = schema.epoch(end) - d["min_horizon"]
        first += (-first) % d["stride"]
        if last < first:
            out.append(pd.DatetimeIndex([], tz="UTC"))
            continue
        out.append(pd.date_range(schema.from_epoch(first), schema.from_epoch(last),
                                 freq=f"{d['stride']}s", tz="UTC"))
    return out


def split(times, cfg):
    """
    The capped split with embargo.

    Args:
        times: every usable sample time (any order).

    Returns:
        dict: ``train`` and ``test`` (DatetimeIndex), and the boundaries for
        build.json. Raises BuildError when either part would be empty.
    """
    d = schema.durations(cfg)
    times = pd.DatetimeIndex(sorted(times))
    n = len(times)
    if n == 0:
        raise BuildError("no usable samples: no segment is long enough "
                         "(max(lags) + min(horizons)); check max_gap and the time range")
    n_test = min(int(round(cfg["split"]["test_fraction"] * n)),
                 int(cfg["split"]["test_max_samples"]))
    n_test = max(n_test, 1)
    test = times[n - n_test:]
    t0 = test[0]
    embargo = pd.Timedelta(seconds=d["max_horizon"])
    train = times[times + embargo < t0]
    if len(train) == 0:
        raise BuildError(f"no training samples left before the test set "
                         f"(it starts {t0}, the embargo is {format_duration(d['max_horizon'])})")
    return {"train": train, "test": test, "embargo": embargo}


def fit_scaler(segments_df, cfg, train_times):
    """
    Mean and standard deviation per channel over the grid points the
    training samples touch (inputs back to ``max(lags)``, targets up to
    ``max(horizons)``), never the test period. Identity for ``scale: false``;
    a constant channel gets sigma 1.
    """
    d = schema.durations(cfg)
    lo = train_times.min() - pd.Timedelta(seconds=d["max_lag"])
    hi = train_times.max() + pd.Timedelta(seconds=d["max_horizon"])
    part = segments_df[(segments_df.index >= lo) & (segments_df.index <= hi)]
    scaler = {}
    for ch in cfg["channels"]:
        key = schema.channel_key(ch)
        if not ch["scale"]:
            scaler[key] = {"mean": 0.0, "std": 1.0}
            continue
        values = part[key].to_numpy(dtype=float)
        values = values[~np.isnan(values)]
        mean = float(values.mean()) if len(values) else 0.0
        std = float(values.std()) if len(values) else 1.0
        if not math.isfinite(std) or std <= 1e-12:
            std = 1.0
        scaler[key] = {"mean": mean, "std": std}
    return scaler


def fingerprint(raw):
    """Per channel: number of non-null bins and their sum (detects changed history)."""
    out = {}
    for key, values in raw.items():
        present = values[~np.isnan(values)]
        out[key] = {"count": int(len(present)), "sum": float(present.sum())}
    return out


def fingerprint_differences(a, b):
    """Channel keys whose fingerprints differ (or that only one side has)."""
    keys = set(a or {}) | set(b or {})
    out = []
    for k in sorted(keys):
        x, y = (a or {}).get(k), (b or {}).get(k)
        if x is None or y is None or x["count"] != y["count"] \
                or not math.isclose(x["sum"], y["sum"], rel_tol=1e-9, abs_tol=1e-9):
            out.append(k)
    return out


# ---------------------------------------------------------------------- #
#  Build                                                                 #
# ---------------------------------------------------------------------- #
def _longest_gap(mask, labels, freq):
    runs = _runs(~np.asarray(mask, dtype=bool))
    if not runs:
        return None
    a, b = max(runs, key=lambda r: r[1] - r[0])
    return {"start": labels[a], "end": labels[b], "seconds": (b - a + 1) * freq}


MAX_PIECES = 1000      # stretches listed in a diagnosis (the longest ones)


def _gaps(usable, invalid, keys, excluded, labels, freq, tz):
    """
    The stretches between the usable ones (the longest ``MAX_PIECES``, in
    time order), each with its causes.

    A gap runs from the last usable point before it to the first one after
    it (or the edge of the range), so it meets the segments on either side.
    ``causes``: the channels that were invalid in it, with the share of the
    gap they were invalid for, most first; ``excluded``: the share an
    exclusion covers.
    """
    n = len(labels)
    runs = _runs(~np.asarray(usable, dtype=bool))
    runs = sorted(sorted(runs, key=lambda r: r[1] - r[0], reverse=True)[:MAX_PIECES])
    out = []
    for a, b in runs:
        width = b - a + 1
        first, last = labels[max(a - 1, 0)], labels[min(b + 1, n - 1)]
        causes = []
        for i, key in enumerate(keys):
            bad = int(invalid[i, a:b + 1].sum())
            if bad:
                causes.append({"key": key, "share": round(bad / width, 3)})
        causes.sort(key=lambda c: c["share"], reverse=True)
        seconds = int((last - first).total_seconds())
        out.append({"start": format_time(first, tz), "end": format_time(last, tz),
                    "length": human_duration(seconds), "seconds": seconds,
                    "causes": causes,
                    "excluded": round(float(np.asarray(excluded[a:b + 1]).mean()), 3)})
    return out


def diagnose(cfg, labels, raw, result, tz=schema.DEFAULT_TZ):
    """
    What the data looks like, channel by channel: the part of a build that
    says *why* segments are short or missing. Written into build.json, and
    into diagnosis.json when a build fails for want of usable samples.

    Per channel:

    - ``coverage``: share of the grid where the channel is valid (it has
      data, within its max_gap);
    - ``gaps``: how many invalid stretches it has (each one ends a segment);
    - ``longest_gap``;
    - ``alone``: share of the grid where this channel is the *only* invalid
      one, outside exclusions. That much time is lost because of it alone:
      the first channel to look at when segments are too short.

    Returns:
        dict: ``channels``, ``grid`` (whole-grid summary), ``pieces``:
        every stretch where all channels are valid, kept or too short, and
        ``gaps``: every stretch between them, with what caused it.
    """
    d = schema.durations(cfg)
    freq = d["frequency"]
    n = len(labels)
    excluded, _ = exclusion_masks(cfg, labels)
    keys = [schema.channel_key(ch) for ch in cfg["channels"]]
    invalid = np.array([~np.asarray(result["valid"][k], dtype=bool) for k in keys]) \
        if keys else np.zeros((0, n), dtype=bool)
    n_invalid = invalid.sum(axis=0) if keys else np.zeros(n, dtype=int)
    channels = {}
    for i, key in enumerate(keys):
        valid = np.asarray(result["valid"][key], dtype=bool)
        gap = _longest_gap(valid, labels, freq)
        observed = ~np.isnan(raw[key])
        alone = invalid[i] & (n_invalid == 1) & ~excluded
        channels[key] = {
            "coverage": round(float(valid.mean()) if n else 0.0, 4),
            "observed_bins": int(observed.sum()),
            "first": format_time(labels[int(np.argmax(observed))], tz) if observed.any() else None,
            "last": format_time(labels[n - 1 - int(np.argmax(observed[::-1]))], tz)
            if observed.any() else None,
            "gaps": len(_runs(~valid)),
            "alone": round(float(alone.mean()) if n else 0.0, 4),
            "longest_gap": None if gap is None else {
                "start": format_time(gap["start"], tz), "end": format_time(gap["end"], tz),
                "duration": human_duration(gap["seconds"]), "seconds": gap["seconds"]},
        }
    runs = _runs(result["usable"])
    kept = set(result["segments"])
    pieces = sorted(runs, key=lambda r: r[1] - r[0], reverse=True)[:MAX_PIECES]
    longest = pieces[0] if pieces else None
    return {
        "channels": channels,
        "gaps": _gaps(result["usable"], invalid, keys, excluded, labels, freq, tz),
        "grid": {
            "points": n,
            "usable": round(float(np.asarray(result["usable"]).mean()) if n else 0.0, 4),
            "pieces": len(runs),
            "kept": len(kept),
            "longest_piece": None if longest is None
            else human_duration((longest[1] - longest[0]) * freq),
            "needed": human_duration(d["max_lag"] + d["min_horizon"]),
        },
        "pieces": [{"start": format_time(labels[a], tz), "end": format_time(labels[b], tz),
                    "length": human_duration((b - a) * freq), "short": (a, b) not in kept}
                   for a, b in sorted(pieces)],
    }


def assemble(cfg, labels, raw, tz=schema.DEFAULT_TZ):
    """
    Process, split and scale. No I/O; the --report sweep and the tests use it.

    Returns:
        tuple: ``(segments_df, info)``; ``info`` is build.json without the
        bookkeeping (build time, file name).
    """
    d = schema.durations(cfg)
    freq = d["frequency"]
    result = process(cfg, labels, raw, tz=tz)
    grid = result["grid"]
    parts, seg_list = [], []
    seg_bounds = [(labels[a], labels[b]) for a, b in result["segments"]]
    per_seg_times = sample_times(seg_bounds, cfg)
    for number, ((a, b), times) in enumerate(zip(result["segments"], per_seg_times)):
        piece = grid.iloc[a:b + 1].copy()
        piece.insert(0, "segment", number)
        parts.append(piece)
        seg_list.append({"start": format_time(labels[a], tz), "end": format_time(labels[b], tz),
                         "length": human_duration((b - a) * freq), "seconds": (b - a) * freq, "points": b - a + 1,
                         "samples": len(times)})
    columns = ["segment"] + list(grid.columns)
    segments_df = (pd.concat(parts) if parts
                   else pd.DataFrame(columns=columns, index=pd.DatetimeIndex([], tz="UTC")))
    segments_df.index.name = "time"

    all_times = per_seg_times[0].append(per_seg_times[1:]) if per_seg_times else []
    report = diagnose(cfg, labels, raw, result, tz)
    try:
        parts_split = split(all_times, cfg)
    except BuildError as e:
        # Keep what was found, so the tab can show which channel is to blame.
        e.diagnosis = dict(report, error=str(e))
        raise
    scaler = fit_scaler(segments_df, cfg, parts_split["train"])
    channels = report["channels"]
    train, test = parts_split["train"], parts_split["test"]
    seg_end = {}
    for (a, b) in result["segments"]:
        seg_end[labels[a]] = labels[b]
    starts = sorted(seg_end)
    ends = pd.DatetimeIndex([seg_end[starts[np.searchsorted(starts, t, side="right") - 1]]
                             for t in test]) if len(test) else pd.DatetimeIndex([], tz="UTC")
    test_targets = {format_duration(h): int(((test + pd.Timedelta(seconds=h)) <= ends).sum())
                    for h in d["horizons"]}
    warnings = [f"the test set has no +{h} target (it spans "
                f"{human_duration(int((test[-1] - test[0]).total_seconds()))}); raise "
                f"test_max_samples or sample_stride"
                for h, n in test_targets.items() if n == 0]
    kept_points = sum(b - a + 1 for a, b in result["segments"])
    info = {
        "data_hash": schema.data_hash(cfg),
        "timezone": tz,
        "range": {
            "start": cfg["start"], "end": cfg["end"],
            "first": format_time(segments_df.index[0], tz) if len(segments_df) else None,
            "last": format_time(segments_df.index[-1], tz) if len(segments_df) else None,
        },
        "grid": {"points": len(labels), "in_segments": kept_points,
                 "coverage": round(kept_points / max(len(labels), 1), 4)},
        "channels": channels,
        "segments": seg_list,
        "dropped_segments": {"count": result["dropped"][0], "points": result["dropped"][1],
                             "shorter_than": human_duration(d["max_lag"] + d["min_horizon"])},
        "short_pieces": [p for p in report["pieces"] if p["short"]],
        "gaps": report["gaps"],
        "split": {
            "samples": len(all_times),
            "train_samples": len(train), "test_samples": len(test),
            "train_start": format_time(train[0], tz), "train_end": format_time(train[-1], tz),
            "test_start": format_time(test[0], tz), "test_end": format_time(test[-1], tz),
            "embargo": format_duration(d["max_horizon"]),
            "test_targets": test_targets,
        },
        "warnings": warnings,
        "scaler": scaler,
        "fingerprint": fingerprint(raw),
    }
    return segments_df, info


def write_segments(directory, segments_df):
    """Atomically write the segment table; returns the file name used."""
    os.makedirs(directory, exist_ok=True)
    name = "segments.parquet" if available("pyarrow") else "segments.pkl.gz"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".seg", dir=directory)
    os.close(fd)
    try:
        if name.endswith(".parquet"):
            segments_df.to_parquet(tmp)
        else:
            with gzip.open(tmp, "wb", compresslevel=5) as f:
                pickle.dump(segments_df, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, os.path.join(directory, name))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # Only one format at a time: a stale file of the other kind would win
    # in segments_path() if pyarrow were installed later.
    for other in ("segments.parquet", "segments.pkl.gz"):
        if other != name and os.path.exists(os.path.join(directory, other)):
            os.remove(os.path.join(directory, other))
    return name


def unresolved_models(cfg, catalog):
    """
    The model outputs a data set reads (channels, and leaves of frozen
    programs) whose model no longer exists under that id and uid: messages,
    one per model. A data set with any is *stranded*.
    """
    out = []
    for ref, _ in catalog.dataset_refs(cfg):
        if ref.get("model") is not None and catalog.model_by_ref(ref) is None:
            message = f"model {ref['model']} deleted"
            if message not in out:
                out.append(message)
    return out


def load_segments(store, ds_id):
    """The segment table of a built data set (raises BuildError if deleted)."""
    path = store.segments_path(ds_id)
    if path is None:
        raise BuildError(f"{ds_id} has no data on disk (never built, or its data "
                         f"was deleted): rebuild it first")
    if path.endswith(".parquet"):
        return pd.read_parquet(path)
    with gzip.open(path, "rb") as f:
        return pickle.load(f)


def build(store, ds_id, source, *, progress=None, now=None):
    """
    Build a data set into data/models/datasets/<id>/.

    A first build freezes a draft. A rebuild (the data set is frozen) needs
    the config to match what was built, and records whether InfluxDB still
    holds the same data (the fingerprint).

    Returns:
        dict: the new build.json.
    """
    from app.models.store import write_json
    cfg, errors = store.load_dataset(ds_id)
    if cfg is None:
        raise BuildError(f"no data set {ds_id!r}")
    if errors:
        raise BuildError("the config is not valid: "
                         + "; ".join(f"{k}: {v}" for k, v in errors.items()))
    previous = store.build_info(ds_id)
    if previous and previous.get("data_hash") != schema.data_hash(cfg):
        raise BuildError(f"{ds_id} was edited after its build; revert it, or save "
                         f"the changes as a new version")
    now = parse_time(now) if now is not None else schema.now_utc()
    start, end = parse_time(cfg["start"]), parse_time(cfg["end"])
    if end > now:
        raise BuildError(f"the end ({cfg['end']}) lies in the future")
    from app.signals.catalog import Catalog
    missing = unresolved_models(cfg, Catalog(store))
    if missing:
        raise BuildError("stranded: " + "; ".join(missing) + ". Its predictions are gone, so "
                         "the channel would be empty: edit it as a new version that removes "
                         "or replaces the channel")

    progress = progress or (lambda f, m: None)
    progress(0.0, "querying")
    generations = {}
    labels, raw = query_channels(source, cfg, start, end, progress, generations=generations)
    progress(0.6, "building segments")
    diagnosis_path = os.path.join(store.dataset_dir(ds_id), "diagnosis.json")
    try:
        segments_df, info = assemble(cfg, labels, raw, store.tz)
    except BuildError as e:
        if getattr(e, "diagnosis", None):
            write_json(diagnosis_path, dict(e.diagnosis, failed_at=format_time(now, store.tz),
                                            data_hash=schema.data_hash(cfg)))
        raise
    if os.path.exists(diagnosis_path):
        os.remove(diagnosis_path)
    progress(0.9, "writing")
    name = write_segments(store.dataset_dir(ds_id), segments_df)
    info = dict({"dataset": ds_id, "built_at": format_time(now, store.tz),
                 "segments_file": name}, **info)
    if generations:
        # Per model output read (as a channel or a leaf): the generations of
        # its producer present in the data ("producer retrained" compares).
        info["generations"] = generations
    info["config"] = cfg
    if previous:
        differs = fingerprint_differences(previous.get("fingerprint"), info["fingerprint"])
        info["rebuild"] = {
            "previous_built_at": previous.get("built_at"),
            "fingerprint_matches": not differs,
            "differs": differs,
        }
    write_json(store.build_path(ds_id), info)
    progress(1.0, "built")
    return info


# ---------------------------------------------------------------------- #
#  --report                                                              #
# ---------------------------------------------------------------------- #
DEFAULT_REPORT_GAPS = ("5min", "10min", "22.5min", "30min", "1h", "2h")


def report(cfg, source, gaps=DEFAULT_REPORT_GAPS, out=sys.stdout, tz=schema.DEFAULT_TZ):
    """Print coverage and fragmentation, as configured and at several max_gap values."""
    d = schema.durations(cfg)
    start, end = parse_time(cfg["start"]), parse_time(cfg["end"])
    labels, raw = query_channels(source, cfg, start, end)
    p = lambda *a: print(*a, file=out)
    p(f"{cfg.get('name') or cfg.get('id')}: {cfg['start']} .. {cfg['end']}, "
      f"{len(labels)} points at {cfg['frequency']}")
    p(f"  a segment needs {human_duration(d['max_lag'] + d['min_horizon'])} "
      f"(max lag {format_duration(d['max_lag'])} + min horizon "
      f"{format_duration(d['min_horizon'])})\n")

    p("Per channel, with its own max_gap:")
    base = process(cfg, labels, raw)
    width = max(len(k) for k in base["valid"]) + 2
    for ch in cfg["channels"]:
        key = schema.channel_key(ch)
        valid = base["valid"][key]
        gap = _longest_gap(valid, labels, d["frequency"])
        p(f"  {key:<{width}} {ch.get('fill', 'formula'):<6} max_gap {ch.get('max_gap', '-'):>7}  "
          f"bins {int((~np.isnan(raw[key])).sum()):>7}  valid {valid.mean():6.1%}  "
          f"longest gap {human_duration(gap['seconds']) if gap else '-':>8}"
          + (f" from {format_time(gap['start'], tz)}" if gap else ""))

    p("\nLinear channels at one max_gap (step channels keep their own):")
    p(f"  {'max_gap':>8} {'segments':>9} {'dropped':>8} {'coverage':>9} "
      f"{'samples':>8} {'longest':>9} {'median':>9}")
    for label, override in [("config", None)] + [(g, parse_duration(g)) for g in gaps]:
        r = process(cfg, labels, raw, override)
        segs = r["segments"]
        lengths = [(b - a) * d["frequency"] for a, b in segs]
        bounds = [(labels[a], labels[b]) for a, b in segs]
        samples = sum(len(t) for t in sample_times(bounds, cfg))
        covered = sum(b - a + 1 for a, b in segs) / max(len(labels), 1)
        p(f"  {label:>8} {len(segs):>9} {r['dropped'][0]:>8} {covered:>9.1%} {samples:>8} "
          f"{human_duration(max(lengths)) if lengths else '-':>9} "
          f"{human_duration(int(np.median(lengths))) if lengths else '-':>9}")
    try:
        _, info = assemble(cfg, labels, raw, tz)
        s = info["split"]
        p(f"\nSplit as configured: {s['train_samples']} training samples "
          f"({s['train_start']} .. {s['train_end']}), {s['test_samples']} test samples "
          f"({s['test_start']} .. {s['test_end']}), embargo {s['embargo']}")
    except BuildError as e:
        p(f"\nSplit as configured: {e}")


def _load_config(arg, store):
    """A path to a JSON file, or a data set id in the store."""
    if os.path.exists(arg):
        with open(arg, encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = store.dataset(arg)
    from app.signals.catalog import Catalog
    result = schema.resolve(cfg, None, catalog=store.catalog, tz=store.tz,
                            global_exclusions=store.exclusions()[0], signals=Catalog(store))
    if result["errors"]:
        raise SystemExit("config errors:\n" + "\n".join(
            f"  {k or '(document)'}: {v}" for k, v in result["errors"].items()))
    resolved = result["resolved"]
    for k in schema.BOOKKEEPING_FIELDS:
        if k in cfg:
            resolved[k] = cfg[k]
    return resolved


def main(argv=None):
    from app.models.source import FileSource, InfluxSource
    from app.models.store import ModelStore
    parser = argparse.ArgumentParser(prog="python -m app.models.dataset",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("config", help="a data set id, or a path to a config/draft JSON")
    parser.add_argument("--report", action="store_true",
                        help="print coverage and fragmentation (default)")
    parser.add_argument("--build", action="store_true",
                        help="build the data set (an id in config/models/datasets/)")
    parser.add_argument("--gaps", default=",".join(DEFAULT_REPORT_GAPS),
                        help="max_gap values for the report sweep")
    parser.add_argument("--files", metavar="DIR",
                        help="read <node>.csv(.gz) from DIR instead of InfluxDB")
    parser.add_argument("--devices", default=os.path.join("config", "devices.json"))
    parser.add_argument("--dashboard", default=os.path.join("config", "dashboard.json"))
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)

    with open(args.devices) as f:
        devices = {k: v for k, v in json.load(f).items() if v.get("enabled", True)}
    tz = schema.DEFAULT_TZ
    if os.path.exists(args.dashboard):
        with open(args.dashboard) as f:
            tz = json.load(f).get("timezone", tz)
    store = ModelStore(args.root, devices, tz)
    source = FileSource.from_dir(args.files) if args.files \
        else InfluxSource.from_dashboard(args.dashboard)

    if args.build:
        info = build(store, args.config, source,
                     progress=lambda f, m: print(f"  {f:4.0%} {m}"))
        s = info["split"]
        print(f"built {args.config}: {len(info['segments'])} segments, "
              f"{s['train_samples']} train / {s['test_samples']} test samples")
        return
    report(_load_config(args.config, store), source,
           [g.strip() for g in args.gaps.split(",") if g.strip()], tz=tz)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    main()
