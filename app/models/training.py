"""
Train, retrain, port (designs/model-design.md, "Train, port, retrain").

Plain functions over a :class:`~app.models.store.ModelStore`: load the
data set from disk, frame it, fit or evaluate, write the artifact,
``meta.json`` and the history. They run inside a job's child process, but
nothing here knows that: a script can call them directly.

    train(store, id)          fit on the training part of the model's data
                              set: fit() the first time, retrain() after.
                              With ``dataset=`` another version of the
                              lineage: fit there and move the model to it
                              (the port dialog's "retrain").
                              Adopts the data set's scaler, bumps the
                              generation, recomputes test metrics, resets
                              the live tally.
    port(store, id, ds_id)    move to another version of the lineage without
                              touching the weights or their scaler;
                              recompute test metrics on its test part; keep
                              the live tally.

meta.json keeps a frozen copy of the fitted-on data config and of the
scaler, so a deleted data set never breaks a model fitted on it.
"""

import copy
import os
import pickle
import tempfile

import numpy as np
import pandas as pd

from app.models import available, metrics, schema, versions
from app.models.compat import check
from app.models.dataset import load_segments
from app.models.framing import (feature_specs, frame, samples, scale_x, scale_y,
                                target_specs, training_period, unscale_y)
from app.models.registry import MODELS
from app.models.schema import format_time
from app.models.store import ARTIFACT_FILES, FITTED_FIELDS, write_json


class TrainingError(Exception):
    pass


# ---------------------------------------------------------------------- #
#  Artifacts                                                             #
# ---------------------------------------------------------------------- #
def save_artifact(store, model_id, estimator):
    directory = store.model_dir(model_id)
    os.makedirs(directory, exist_ok=True)
    use_joblib = available("sklearn")
    name = "model.joblib" if use_joblib else "model.pkl"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".model", dir=directory)
    os.close(fd)
    try:
        if use_joblib:
            import joblib
            joblib.dump(estimator, tmp)
        else:
            with open(tmp, "wb") as f:
                pickle.dump(estimator, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, os.path.join(directory, name))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    for other in ARTIFACT_FILES:
        if other != name and os.path.exists(os.path.join(directory, other)):
            os.remove(os.path.join(directory, other))
    return name


def load_artifact(store, model_id):
    path = store.artifact_path(model_id)
    if path is None:
        return None
    if path.endswith(".joblib"):
        import joblib
        return joblib.load(path)
    with open(path, "rb") as f:
        return pickle.load(f)


# ---------------------------------------------------------------------- #
#  Prediction in physical units                                          #
# ---------------------------------------------------------------------- #
def predict_physical(estimator, meta, X, base):
    """
    Physical X -> physical predictions, with the model's own scaler.

    Args:
        X (DataFrame): physical inputs with the model's feature columns.
        base (DataFrame): hold value at t per target channel (delta mode).
    """
    features, scaler, mode = meta["features"], meta["scaler"], meta["target_mode"]
    columns = [t["name"] for t in meta["targets"]]
    X_s = scale_x(X[[f["name"] for f in features]], features, scaler)
    Y_s = pd.DataFrame(estimator.predict(X_s), index=X.index, columns=columns)
    return unscale_y(Y_s, base, scaler, mode)


def evaluate(estimator, meta, ds_cfg, segments_df, test_times, tz):
    """Test cells (physical sums) of a fitted model on a data set's test part."""
    X, Y, B = frame(segments_df, test_times, ds_cfg, features=meta["features"], tz=tz)
    Y_hat = predict_physical(estimator, meta, X, B)
    return metrics.cell_sums(Y_hat, Y)


# ---------------------------------------------------------------------- #
#  Train / retrain                                                       #
# ---------------------------------------------------------------------- #
def _dataset(store, ds_id):
    cfg = store.dataset(ds_id)
    info = store.build_info(ds_id)
    if info is None or store.segments_path(ds_id) is None:
        raise TrainingError(f"{ds_id} has no data on disk; build or rebuild it first")
    if info.get("data_hash") != schema.data_hash(cfg):
        raise TrainingError(f"{ds_id} was edited after its build; revert it, or save "
                            f"the changes as a new version")
    return cfg, info, load_segments(store, ds_id)


def _blocked(result, action):
    if not result["ok"]:
        raise TrainingError(f"cannot {action}: " + "; ".join(result["blocked"]))


def train(store, model_id, *, dataset=None, progress=None, now=None):
    """
    Fit (first time) or retrain a model on its current data set, or on
    ``dataset``, another version of its lineage, which it then moves to.
    The config is only changed once the fit has succeeded. Returns meta.
    """
    progress = progress or (lambda f, m: None)
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    cfg = store.model(model_id)
    spec = MODELS.get(cfg["model"])
    ds_id = dataset or cfg["dataset"]
    moved_from = cfg["dataset"] if ds_id != cfg["dataset"] else None
    progress(0.05, f"loading {ds_id}")
    ds_cfg, info, segments_df = _dataset(store, ds_id)
    old_meta = store.meta(model_id) if store.artifact_path(model_id) else None
    _blocked(check(cfg, old_meta, ds_cfg, has_data=True)["retrain"],
             "retrain" if old_meta else "train")

    selection, _ = schema.resolve_inputs(cfg["inputs"], ds_cfg)
    features = feature_specs(ds_cfg, selection)
    targets = target_specs(ds_cfg)
    tz = info.get("timezone", store.tz)
    parts = samples(segments_df, ds_cfg)
    progress(0.15, "framing")
    X, Y, B = frame(segments_df, parts["train"], ds_cfg, features=features, tz=tz)
    keep = X.notna().all(axis=1) & Y.notna().any(axis=1)
    X, Y, B = X[keep], Y[keep], B[keep]
    if len(X) == 0:
        raise TrainingError("no training rows")
    scaler = copy.deepcopy(info["scaler"])
    X_s = scale_x(X, features, scaler)
    Y_s = scale_y(Y, B, scaler, cfg["target_mode"])

    progress(0.3, f"fitting {len(X_s)} rows x {X_s.shape[1]} features")
    estimator = load_artifact(store, model_id) if old_meta else None
    same_inputs = old_meta is not None and \
        [f["name"] for f in old_meta.get("features") or ()] == [f["name"] for f in features] \
        and old_meta.get("type") == cfg["model"] \
        and old_meta.get("target_mode") == cfg["target_mode"] \
        and old_meta.get("params") == cfg["params"]
    if estimator is not None and same_inputs and hasattr(estimator, "retrain"):
        estimator.retrain(X_s, Y_s)
        action = "retrain"
    else:
        estimator = spec.build(cfg["params"], cfg["target_mode"])
        estimator.fit(X_s, Y_s)
        action = "retrain" if old_meta else "train"

    meta = {
        "model": model_id,
        "type": cfg["model"],
        "generation": int((old_meta or {}).get("generation") or 0) + 1,
        "fitted_on": ds_id,
        "fitted_at": format_time(now, store.tz),
        "params": copy.deepcopy(cfg["params"]),
        "target_mode": cfg["target_mode"],
        "options": copy.deepcopy(cfg.get("options") or {}),
        # The config fields the fit used, to tell "changed since training".
        "config": {k: copy.deepcopy(cfg.get(k)) for k in FITTED_FIELDS},
        "inputs": selection,
        "features": features,
        "targets": targets,
        "scaler": scaler,
        "timezone": tz,
        "dataset_config": copy.deepcopy(ds_cfg),
        "build_hash": info.get("data_hash"),
        "training_rows": int(len(X_s)),
        "training_period": [format_time(t, store.tz)
                            for t in training_period(parts["train"], ds_cfg)],
        "history": list((old_meta or {}).get("history") or []),
        "versions": versions(),
    }
    progress(0.8, "evaluating on the test part")
    meta["test"] = _test_block(estimator, meta, ds_id, ds_cfg, segments_df,
                               parts["test"], tz, now, store, overlaps=False)
    entry = {"action": action, "dataset": ds_id, "generation": meta["generation"],
             "at": format_time(now, store.tz)}
    if moved_from:
        entry["from"] = moved_from
    meta["history"].append(entry)
    save_artifact(store, model_id, estimator)
    write_json(store.meta_path(model_id), meta)
    if moved_from:
        cfg = store.model(model_id)
        cfg["dataset"] = ds_id
        write_json(store.model_path(model_id), cfg)
    # The live tally belongs to one set of weights: a new fit starts it over.
    write_json(store.live_path(model_id), {"generation": meta["generation"],
                                           "cells": {}, "pending": []})
    progress(1.0, f"{action} done")
    return meta


def _test_block(estimator, meta, ds_id, ds_cfg, segments_df, test_times, tz, now,
                store, overlaps):
    return {
        "dataset": ds_id,
        "cells": evaluate(estimator, meta, ds_cfg, segments_df, test_times, tz),
        "period": [format_time(test_times[0], store.tz), format_time(test_times[-1], store.tz)],
        "samples": int(len(test_times)),
        "overlaps_training": bool(overlaps),
        "evaluated_at": format_time(now, store.tz),
    }


# ---------------------------------------------------------------------- #
#  Port                                                                  #
# ---------------------------------------------------------------------- #
def port(store, model_id, ds_id, *, progress=None, now=None):
    """
    Move a model to another version of its lineage, weights untouched.

    Its own scaler copy stays (its weights only make sense with it); the new
    version only provides the data definition. Test metrics are recomputed
    on the new version's test part. Returns meta (None for an untrained
    model, which just changes data set).
    """
    progress = progress or (lambda f, m: None)
    now = schema.parse_time(now) if now is not None else schema.now_utc()
    cfg = store.model(model_id)
    meta = store.meta(model_id) if store.artifact_path(model_id) else None
    ds_cfg = store.dataset(ds_id)
    info = store.build_info(ds_id)
    test_period = None
    if info and info.get("split"):
        test_period = (schema.parse_time(info["split"]["test_start"]),
                       schema.parse_time(info["split"]["test_end"]))
    has_data = meta is None or store.segments_path(ds_id) is not None
    result = check(cfg, meta, ds_cfg, has_data=has_data, test_period=test_period)["port"]
    _blocked(result, "port")

    mapping = result.get("mapping") or {}
    if meta is not None and mapping:
        apply_mapping(meta, mapping)
    if mapping and isinstance((cfg.get("inputs") or {}).get("channels"), list):
        cfg["inputs"]["channels"] = [mapping.get(c, c) for c in cfg["inputs"]["channels"]]
    if meta is not None:
        progress(0.1, f"loading {ds_id}")
        ds_cfg, info, segments_df = _dataset(store, ds_id)
        tz = info.get("timezone", store.tz)
        parts = samples(segments_df, ds_cfg)
        estimator = load_artifact(store, model_id)
        overlaps = any("overlaps" in w for w in result["warnings"])
        progress(0.5, "evaluating on the test part")
        meta["test"] = _test_block(estimator, meta, ds_id, ds_cfg, segments_df,
                                   parts["test"], tz, now, store, overlaps)
        entry = {"action": "port", "from": cfg["dataset"], "dataset": ds_id,
                 "generation": meta["generation"], "warnings": result["warnings"],
                 "at": format_time(now, store.tz)}
        if mapping:
            entry["substitutions"] = mapping
        meta["history"].append(entry)
        write_json(store.meta_path(model_id), meta)

    cfg["dataset"] = ds_id
    write_json(store.model_path(model_id), cfg)
    progress(1.0, "ported")
    return meta


def apply_mapping(meta, mapping):
    """
    A port with substitutions (``replaces``): the fitted columns of an old
    channel become the new channel's, every lag; the model's own scaler
    keeps the old channel's mean and sigma under the new key (right for a
    true stand-in), and the fitted config says what the model now reads.
    """
    from app.models.framing import lag_name
    for f in meta.get("features") or ():
        if f.get("channel") in mapping:
            f["channel"] = mapping[f["channel"]]
            f["name"] = lag_name(f["channel"], f["lag"])
    scaler = meta.get("scaler") or {}
    for old, new in mapping.items():
        if old in scaler:
            scaler[new] = scaler.pop(old)
    selection = meta.get("inputs") or {}
    if isinstance(selection.get("channels"), list):
        selection["channels"] = [mapping.get(c, c) for c in selection["channels"]]
    fitted = (meta.get("config") or {}).get("inputs") or {}
    if isinstance(fitted.get("channels"), list):
        fitted["channels"] = [mapping.get(c, c) for c in fitted["channels"]]
    return meta


# ---------------------------------------------------------------------- #
#  Display                                                               #
# ---------------------------------------------------------------------- #
def test_summaries(store, model_id, ds_cfg=None, build=None):
    """The model's test metrics as scaled RMS on its current data set's sigma."""
    meta = store.meta(model_id) or {}
    cfg = store.model(model_id)
    ds_cfg = ds_cfg or store.dataset(cfg["dataset"])
    build = build or store.build_info(cfg["dataset"]) or {}
    sigma = build.get("scaler") or meta.get("scaler") or {}
    channels = [schema.channel_key(c) for c in schema.target_channels(ds_cfg)]
    return metrics.summaries(metrics.test_mse((meta.get("test") or {}).get("cells")),
                             sigma, channels, list(ds_cfg["horizons"]))


def rmse_physical(meta):
    """Test RMS per cell in physical units (``{channel: {horizon: rms}}``)."""
    return {c: {h: metrics.rms_physical(v) for h, v in hs.items()}
            for c, hs in metrics.test_mse((meta.get("test") or {}).get("cells")).items()}
