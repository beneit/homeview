"""
Segments -> (X, y) (designs/model-design.md, "Framing").

For a sample time ``t``:

- **X**: for each selected input channel and lag ``L``, the channel's
  *hold* value at ``t - L`` (never looking ahead); plus the calendar
  features at ``t``.
- **y**: for each target channel and horizon ``h``, the *target* value at
  ``t + h``; NaN when ``t + h`` is outside the segment.
- **base**: each target channel's hold value at ``t``: what ``delta`` mode
  predicts the change from, and what persistence predicts.

Everything here is in **physical units**. Scaling is a separate step
(:func:`scale_x`, :func:`scale_y`, :func:`unscale_y`) because two different
scalers are in play: a model scales with its own copy, metrics compare with
the data set's.

Column names: ``nRF52_3.Temperature@-1h`` (a lag; ``@0`` for lag 0),
``nRF52_3.Temperature@+8h`` (a target), ``cal.hour_local_sin``.

The same :func:`frame` serves execution: called with one time on a live
grid without a ``segment`` column, every value that cannot be computed is
NaN, which is the per-feature validity execution needs.
"""

import numpy as np
import pandas as pd

from app.models import schema
from app.models.dataset import hold_column, sample_times, split
from app.models.schema import format_duration, parse_duration

TWO_PI = 2 * np.pi


# ---------------------------------------------------------------------- #
#  Column names                                                          #
# ---------------------------------------------------------------------- #
def lag_name(key, lag_seconds):
    return f"{key}@0" if lag_seconds == 0 else f"{key}@-{format_duration(lag_seconds)}"


def target_name(key, horizon_seconds):
    return f"{key}@+{format_duration(horizon_seconds)}"


def calendar_names(name):
    return [f"cal.{name}_sin", f"cal.{name}_cos"]


def feature_specs(dataset_cfg, selection=None):
    """
    The input columns, in a fixed order.

    Args:
        selection (dict | None): a model's resolved inputs
            (``{"channels": [...], "lags": [...], "calendar": [...]}``), or
            None for everything the data set offers.

    Returns:
        list: ``{"name", "channel", "lag"}`` or ``{"name", "calendar", "part"}``.
    """
    if selection is None:
        selection = schema.offered_features(dataset_cfg)
    lags = [parse_duration(x) for x in dataset_cfg["inputs"]["lags"]
            if schema.canonical_duration(x) in
            [schema.canonical_duration(y) for y in selection["lags"]]]
    specs = []
    for ch in schema.input_channels(dataset_cfg):
        key = schema.channel_key(ch)
        if key not in selection["channels"]:
            continue
        for lag in lags:
            specs.append({"name": lag_name(key, lag), "channel": key, "lag": lag})
    for name in schema.CALENDAR:
        if name in selection["calendar"] and name in dataset_cfg["inputs"]["calendar"]:
            for part, col in zip(("sin", "cos"), calendar_names(name)):
                specs.append({"name": col, "calendar": name, "part": part})
    return specs


def target_specs(dataset_cfg):
    """``{"name", "channel", "horizon"}`` for every target channel x horizon."""
    horizons = [parse_duration(h) for h in dataset_cfg["horizons"]]
    return [{"name": target_name(schema.channel_key(ch), h),
             "channel": schema.channel_key(ch), "horizon": h}
            for ch in schema.target_channels(dataset_cfg) for h in horizons]


# ---------------------------------------------------------------------- #
#  Calendar                                                              #
# ---------------------------------------------------------------------- #
def calendar_features(times, names, tz=schema.DEFAULT_TZ):
    """
    sin/cos encodings at the given UTC times.

    - ``hour_local``: wall-clock hour (minutes as a fraction) in ``tz``. It
      jumps at a DST change -- on purpose, routines follow the wall clock.
    - ``hour_utc``: the same in UTC, close to solar time.
    - ``day_of_week``: Monday = 0, in local time, over 7 days.
    - ``day_of_year``: day of the local year (with the time of day as a
      fraction) over that year's length, 365 or 366 days, so 31 Dec and
      1 Jan are neighbours.
    """
    times = pd.DatetimeIndex(times)
    local = times.tz_convert(tz)
    out = {}
    for name in names:
        if name == "hour_local":
            angle = TWO_PI * (local.hour + local.minute / 60 + local.second / 3600) / 24
        elif name == "hour_utc":
            utc = times.tz_convert("UTC")
            angle = TWO_PI * (utc.hour + utc.minute / 60 + utc.second / 3600) / 24
        elif name == "day_of_week":
            angle = TWO_PI * local.dayofweek / 7
        elif name == "day_of_year":
            length = np.where(local.is_leap_year, 366, 365)
            fraction = (local.hour + local.minute / 60) / 24
            angle = TWO_PI * (local.dayofyear - 1 + fraction) / length
        else:
            raise ValueError(f"unknown calendar feature {name!r}")
        s, c = calendar_names(name)
        out[s] = np.sin(np.asarray(angle, dtype=float))
        out[c] = np.cos(np.asarray(angle, dtype=float))
    return out


# ---------------------------------------------------------------------- #
#  Framing                                                               #
# ---------------------------------------------------------------------- #
def _shifted(grid, column, times, offset_seconds, segment_at_t):
    """``grid[column]`` at ``times + offset``; NaN if in another segment."""
    if column not in grid:
        return np.full(len(times), np.nan)
    shifted = times + pd.Timedelta(seconds=offset_seconds)
    values = grid[column].reindex(shifted).to_numpy(dtype=float)
    if segment_at_t is not None and offset_seconds:
        other = grid["segment"].reindex(shifted).to_numpy(dtype=float)
        values = np.where(other == segment_at_t, values, np.nan)
    return values


def frame(grid, times, dataset_cfg, *, features=None, tz=schema.DEFAULT_TZ):
    """
    Physical X, y and base at the given sample times.

    Args:
        grid (DataFrame): the segment table (with its ``segment`` column), or
            a live grid without one.
        times: sample times (UTC).
        features (list): :func:`feature_specs`; all offered ones by default.

    Returns:
        tuple: ``(X, Y, base)`` DataFrames indexed by ``times``.
    """
    times = pd.DatetimeIndex(times)
    features = feature_specs(dataset_cfg) if features is None else features
    fills = {schema.channel_key(c): schema.input_fill(c) for c in dataset_cfg["channels"]}
    seg = (grid["segment"].reindex(times).to_numpy(dtype=float)
           if "segment" in grid else None)

    x = {}
    cal_names = [s["calendar"] for s in features if "calendar" in s]
    cal = calendar_features(times, list(dict.fromkeys(cal_names)), tz) if cal_names else {}
    for spec in features:
        if "calendar" in spec:
            x[spec["name"]] = cal[spec["name"]]
        else:
            column = hold_column(spec["channel"], fills[spec["channel"]])
            x[spec["name"]] = _shifted(grid, column, times, -spec["lag"], seg)
    X = pd.DataFrame(x, index=times, columns=[s["name"] for s in features])

    y, base = {}, {}
    for spec in target_specs(dataset_cfg):
        y[spec["name"]] = _shifted(grid, spec["channel"], times, spec["horizon"], seg)
    for ch in schema.target_channels(dataset_cfg):
        key = schema.channel_key(ch)
        base[key] = _shifted(grid, hold_column(key, schema.input_fill(ch)), times, 0, seg)
    Y = pd.DataFrame(y, index=times, columns=[s["name"] for s in target_specs(dataset_cfg)])
    B = pd.DataFrame(base, index=times)
    return X, Y, B


def samples(segments_df, dataset_cfg):
    """
    The train and test sample times of a built data set, derived from the
    segment table exactly as the build did (so build.json's counts hold).

    Returns:
        dict: ``{"train": DatetimeIndex, "test": DatetimeIndex}``.
    """
    bounds = []
    if len(segments_df):
        groups = segments_df.reset_index().groupby("segment")["time"]
        bounds = list(zip(groups.min(), groups.max()))
    per_segment = sample_times(bounds, dataset_cfg)
    times = per_segment[0].append(per_segment[1:]) if per_segment else []
    parts = split(times, dataset_cfg)
    return {"train": parts["train"], "test": parts["test"]}


def training_period(train_times, dataset_cfg):
    """The span the training samples touch: first input to last target."""
    d = schema.durations(dataset_cfg)
    return (train_times.min() - pd.Timedelta(seconds=d["max_lag"]),
            train_times.max() + pd.Timedelta(seconds=d["max_horizon"]))


# ---------------------------------------------------------------------- #
#  Scaling                                                               #
# ---------------------------------------------------------------------- #
def scale_x(X, features, scaler):
    """Channel features standardised with ``scaler``; calendar features as they are."""
    out = X.copy()
    for spec in features:
        if "channel" in spec:
            s = scaler[spec["channel"]]
            out[spec["name"]] = (X[spec["name"]] - s["mean"]) / s["std"]
    return out


def scale_y(Y, base, scaler, mode):
    """Targets in the model's space: ``(y - mean) / std`` or ``(y - base) / std``."""
    out = Y.copy()
    for spec in _specs_of(Y):
        s = scaler[spec["channel"]]
        if mode == "delta":
            out[spec["name"]] = (Y[spec["name"]] - base[spec["channel"]]) / s["std"]
        else:
            out[spec["name"]] = (Y[spec["name"]] - s["mean"]) / s["std"]
    return out


def unscale_y(Y_s, base, scaler, mode):
    """The inverse of :func:`scale_y`: model output -> physical units."""
    out = Y_s.copy()
    for spec in _specs_of(Y_s):
        s = scaler[spec["channel"]]
        if mode == "delta":
            out[spec["name"]] = base[spec["channel"]] + s["std"] * Y_s[spec["name"]]
        else:
            out[spec["name"]] = s["mean"] + s["std"] * Y_s[spec["name"]]
    return out


def unscale_std(std_s, scaler):
    """A model's own standard error -> physical units (only sigma applies)."""
    out = std_s.copy()
    for spec in _specs_of(std_s):
        out[spec["name"]] = std_s[spec["name"]] * scaler[spec["channel"]]["std"]
    return out


def parse_target_name(name):
    """'nRF52_3.Temperature@+8h' -> ('nRF52_3.Temperature', 28800)."""
    key, _, horizon = name.rpartition("@+")
    return key, parse_duration(horizon)


def _specs_of(df):
    out = []
    for name in df.columns:
        key, h = parse_target_name(name)
        out.append({"name": name, "channel": key, "horizon": h})
    return out
