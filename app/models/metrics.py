"""
Metrics (designs/model-design.md, "Metrics" and "Live metrics").

**One error.** For target channel ``c``, horizon ``h`` and sample time ``t``,
the model's prediction is first brought back to physical units with *the
model's own* scaler (``framing.unscale_y``), the actual is taken in physical
units, and the difference is compared with *the current data set's* sigma::

    e^2 = ((y_hat - y) / sigma_dataset,c)^2

What is stored is in physical units (``(y_hat - y)^2``, before the
division): sigma_dataset is applied only when the numbers are shown, so a
port to a version with a slightly different sigma needs no recalculation.

**Cells, then summaries.** A cell is one (channel, horizon) with its own
mean squared error. The summaries are plain means *over cells*, each cell
weighted equally, square-rooted at the end:

    overall       sqrt(mean over all cells       of MSE[c, h] / sigma_c^2)
    per horizon   sqrt(mean over channels c      of ...)
    per channel   sqrt(mean over horizons h      of ...)

Pooling all squared errors instead would weight cells by their sample
count, and the long horizons, with fewer valid samples, would count less.

**Live**, per cell, a decaying sum ``S`` and count ``N`` (:func:`tally_update`)::

    d = 2 ** (-(t - t_last) / half_life)
    S <- d * S + e^2 ;  N <- d * N + 1 ;  MSE_live = S / N

Cells are stored nested: ``{channel: {horizon: {...}}}``, horizon spelled
like in the config ("15min", "24h").
"""

import math

import numpy as np

from app.models.framing import parse_target_name
from app.models.schema import format_duration


# ---------------------------------------------------------------------- #
#  Test: raw sums per cell                                               #
# ---------------------------------------------------------------------- #
def cell_sums(Y_hat, Y_true):
    """
    ``{channel: {horizon: {"sum_sq", "n"}}}`` in physical units, over the
    rows where the actual exists.

    Args:
        Y_hat, Y_true: DataFrames with the same target columns
            (``key@+h``), physical units.
    """
    out = {}
    for name in Y_true.columns:
        key, h = parse_target_name(name)
        err = Y_hat[name].to_numpy(dtype=float) - Y_true[name].to_numpy(dtype=float)
        err = err[~np.isnan(err)]
        out.setdefault(key, {})[format_duration(h)] = {
            "sum_sq": float(np.sum(err * err)), "n": int(len(err))}
    return out


def test_mse(cells):
    """``{channel: {horizon: mse | None}}`` from :func:`cell_sums`."""
    return {c: {h: (v["sum_sq"] / v["n"] if v.get("n") else None)
                for h, v in hs.items()} for c, hs in (cells or {}).items()}


# ---------------------------------------------------------------------- #
#  Live: the decaying tally                                              #
# ---------------------------------------------------------------------- #
def tally_update(cell, e2, t, half_life):
    """
    Add one squared error (physical units) at time ``t`` (epoch seconds).

    Args:
        cell (dict | None): ``{"S", "N", "t_last"}``; None for a new cell.
        half_life (int): seconds.

    Returns:
        dict: the updated cell (a new dict).
    """
    if not cell or cell.get("t_last") is None:
        return {"S": float(e2), "N": 1.0, "t_last": int(t)}
    dt = max(0, int(t) - int(cell["t_last"]))
    d = 2.0 ** (-dt / half_life) if half_life > 0 else 0.0
    return {"S": d * cell["S"] + float(e2), "N": d * cell["N"] + 1.0, "t_last": int(t)}


def live_mse(tally):
    """``{channel: {horizon: S/N | None}}`` from a live tally."""
    return {c: {h: (v["S"] / v["N"] if v and v.get("N") else None)
                for h, v in hs.items()} for c, hs in (tally or {}).items()}


# ---------------------------------------------------------------------- #
#  Display: sigma applied, summaries formed                              #
# ---------------------------------------------------------------------- #
def scaled_cells(mse, sigma):
    """MSE in physical units -> MSE in data set sigma units, per cell."""
    out = {}
    for c, hs in (mse or {}).items():
        s = (sigma or {}).get(c, {}).get("std", 1.0) or 1.0
        out[c] = {h: (v / (s * s) if v is not None else None) for h, v in hs.items()}
    return out


def _rms_mean(values):
    values = [v for v in values if v is not None and math.isfinite(v)]
    return math.sqrt(sum(values) / len(values)) if values else None


def summaries(mse, sigma, channels=None, horizons=None):
    """
    Scaled RMS summaries of one set of cells (test or live).

    Args:
        mse: ``{channel: {horizon: mse | None}}`` in physical units.
        sigma: the data set's scaler (``{channel: {"mean", "std"}}``).
        channels, horizons: the order to report in (all cells by default).
            A cell with no value is left out of every mean it belongs to.

    Returns:
        dict: ``{"overall", "per_horizon": {h}, "per_channel": {c},
        "cells": {c: {h}}}``, scaled RMS, None for "no value yet".
    """
    scaled = scaled_cells(mse, sigma)
    channels = list(channels) if channels is not None else list(scaled)
    if horizons is None:
        horizons = list(dict.fromkeys(h for hs in scaled.values() for h in hs))
    get = lambda c, h: (scaled.get(c) or {}).get(h)
    cells = {c: {h: (math.sqrt(get(c, h)) if get(c, h) is not None else None)
                 for h in horizons} for c in channels}
    return {
        "overall": _rms_mean([get(c, h) for c in channels for h in horizons]),
        "per_horizon": {h: _rms_mean([get(c, h) for c in channels]) for h in horizons},
        "per_channel": {c: _rms_mean([get(c, h) for h in horizons]) for c in channels},
        "cells": cells,
    }


def test_live(test, live):
    """
    Merge two :func:`summaries` into ``{"test": x, "live": y}`` per entry,
    the shape the table and the cell grid are served in.
    """
    def pair(a, b):
        return {"test": _round(a), "live": _round(b)}
    return {
        "overall": pair(test["overall"], live["overall"]),
        "per_horizon": {h: pair(v, live["per_horizon"].get(h))
                        for h, v in test["per_horizon"].items()},
        "per_channel": {c: pair(v, live["per_channel"].get(c))
                        for c, v in test["per_channel"].items()},
        "cells": {c: {h: pair(v, (live["cells"].get(c) or {}).get(h))
                      for h, v in hs.items()} for c, hs in test["cells"].items()},
    }


def rms_physical(mse):
    """An error bar: the RMS of a cell in physical units."""
    return math.sqrt(mse) if mse is not None else None


def error_bar(test_mse_cell, live_mse_cell):
    """±1 RMS: live as soon as the cell has a matured prediction, test before."""
    if live_mse_cell is not None:
        return {"rms": rms_physical(live_mse_cell), "from": "live"}
    if test_mse_cell is not None:
        return {"rms": rms_physical(test_mse_cell), "from": "test"}
    return {"rms": None, "from": None}


def _round(x, digits=4):
    return None if x is None else round(float(x), digits)
