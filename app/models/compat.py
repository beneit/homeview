"""
Port and retrain checks (designs/model-design.md, "Compatibility check").

Both only exist within a lineage: targets and horizons are the same there,
so they need no check.

Port (move the fitted weights to another version, keep their scaler):
    blocked  another lineage; untrained has nothing to port is fine (only the
             data set changes); a fitted input (channel, lag, calendar
             feature) the version does not offer; the version has no data on
             disk (its test metrics are recomputed); the type is unavailable;
             an input channel of the same name that is another signal (a
             model output of another uid: a new model under a deleted one's id)
    warns    frequency, fill or max_gap of a used channel changed since the
             fit; a used formula channel's frozen formula changed; the new
             test period overlaps the period the model was fitted on (its
             test metric is then optimistic); a channel that stands in for a
             fitted one (``replaces``): the port maps the fitted columns to
             it and the model scales it as it scaled the old input

References are compared whole (a model's uid included), never by their
text alone (designs/variables-design.md, "Model identity").

Retrain (fit afresh on a version):
    blocked  another lineage; the explicit input selection names something
             the version does not offer ("all" always works); what the type
             reads by itself is missing (persistence: lag 0 of each target);
             no data on disk; the type is unavailable
    warns    the input selection is "all" and now resolves to different inputs
"""

from app.models import schema
from app.models.registry import MODELS


def _result():
    return {"ok": True, "blocked": [], "warnings": []}


def _block(result, message):
    result["blocked"].append(message)
    result["ok"] = False


def _same_ref(a, b):
    from app.signals.refs import ref_of
    return ref_of(a) == ref_of(b)


def check(model_cfg, meta, dataset_cfg, *, has_data=True, test_period=None):
    """
    Args:
        model_cfg (dict): the model's config.
        meta (dict | None): its meta.json (None if untrained).
        dataset_cfg (dict): the version to port to / retrain on.
        has_data (bool): whether that version's segments are on disk.
        test_period (tuple | None): its test period ``(start, end)`` as
            timestamps, from build.json, for the overlap warning.

    Returns:
        dict: ``{"port": {...}, "retrain": {...}}``, each
        ``{"ok", "blocked": [messages], "warnings": [messages]}``; the port's
        also ``mapping``: ``{fitted channel: the channel standing in for it}``.
    """
    port, retrain = _result(), _result()
    spec = MODELS.get(model_cfg.get("model"))
    target_ds = dataset_cfg.get("id", "the data set")

    current_lineage = (meta or {}).get("dataset_config", {}).get("lineage")
    if current_lineage is None:
        current_lineage = model_cfg.get("dataset", "").rpartition("-v")[0] or None
    if current_lineage and dataset_cfg.get("lineage") != current_lineage:
        message = (f"{target_ds} is in another lineage ({dataset_cfg.get('lineage')}); "
                   f"models never move between lineages")
        _block(port, message)
        _block(retrain, message)

    if spec is None:
        message = f"unknown model type {model_cfg.get('model')!r}"
        _block(port, message)
        _block(retrain, message)
    elif not spec.is_available():
        _block(port, f"model type unavailable: {spec.unavailable_reason()}")
        _block(retrain, f"model type unavailable: {spec.unavailable_reason()}")

    if not has_data:
        message = f"{target_ds} has no data on disk; build or rebuild it first"
        _block(port, message)
        _block(retrain, message)

    offered = schema.offered_features(dataset_cfg)

    # --- port --------------------------------------------------------- #
    port["mapping"] = {}
    if meta is None:
        port["warnings"].append("untrained: only the data set changes")
    else:
        old = meta.get("dataset_config") or {}
        old_refs = {}
        for c in old.get("channels") or ():
            try:
                old_refs[schema.channel_key(c)] = schema.ref_part(c)
            except KeyError:
                continue
        new_by_key = {}
        for c in dataset_cfg["channels"]:
            try:
                new_by_key[schema.channel_key(c)] = c
            except KeyError:
                continue
        fitted_channels = list(dict.fromkeys(f["channel"] for f in meta.get("features") or ()
                                             if "channel" in f))
        mapping = {}
        for key in fitted_channels:
            now_ch = new_by_key.get(key)
            if now_ch is not None and key in offered["channels"]:
                if key in old_refs and schema.ref_part(now_ch) != old_refs[key]:
                    if isinstance(now_ch.get("replaces"), dict) \
                            and _same_ref(now_ch["replaces"], old_refs[key]):
                        # A new model under the deleted one's id, put in explicitly.
                        mapping[key] = key
                        port["warnings"].append(
                            f"{key} (a new model of the same id) stands in for the deleted "
                            f"one; the model scales it as it scaled the old input")
                    else:
                        _block(port, f"input channel {key} is another signal now (a model of "
                                     f"the same id but another uid): replace it explicitly "
                                     f"(Replace with…), or retrain")
                continue
            # Not offered under its name: does a channel stand in for it?
            for new_key, c in new_by_key.items():
                if new_key in offered["channels"] and isinstance(c.get("replaces"), dict) \
                        and key in old_refs and _same_ref(c["replaces"], old_refs[key]):
                    mapping[key] = new_key
                    port["warnings"].append(
                        f"{new_key} stands in for {key}; the model scales it as it scaled "
                        f"the old input")
                    break
        port["mapping"] = mapping
        missing_lags = {}           # lag -> fitted inputs that need it
        for f in meta.get("features") or ():
            if "calendar" in f:
                if f["calendar"] not in offered["calendar"]:
                    _block(port, f"calendar feature {f['calendar']} is not offered")
                continue
            lag = schema.format_duration(f["lag"])
            channel = mapping.get(f["channel"], f["channel"])
            if channel not in offered["channels"]:
                _block(port, f"input channel {f['channel']} is not offered")
            elif lag not in offered["lags"]:
                missing_lags.setdefault(lag, []).append(f["name"])
        # One message per missing lag, however many channels were fitted with it.
        for lag, names in missing_lags.items():
            _block(port, f"lag {lag} is not offered" + (
                f" ({names[0]})" if len(names) == 1 else f" ({len(names)} fitted inputs use it)"))
        # Deduplicate (one message per missing channel, not per lag).
        port["blocked"] = list(dict.fromkeys(port["blocked"]))
        if old.get("frequency") and old["frequency"] != dataset_cfg["frequency"]:
            port["warnings"].append(f"frequency changed ({old['frequency']} -> "
                                    f"{dataset_cfg['frequency']}): features are computed "
                                    f"slightly differently than at fit time")
        old_channels = {schema.channel_key(c): c for c in old.get("channels") or ()}
        used = {f["channel"] for f in meta.get("features") or () if "channel" in f}
        used |= {t["channel"] for t in meta.get("targets") or ()}
        for ch in dataset_cfg["channels"]:
            key = schema.channel_key(ch)
            before = old_channels.get(key)
            if key not in used or before is None:
                continue
            for name in ("fill", "max_gap"):
                if before.get(name) != ch.get(name):
                    port["warnings"].append(f"{key}: {name} changed ({before.get(name)} -> "
                                            f"{ch.get(name)})")
            if schema.channel_kind(ch) == "var" and before.get("program") != ch.get("program"):
                port["warnings"].append(f"{key}: its frozen formula (or its inputs' fill and "
                                        f"max gap) changed since the fit")
        period = meta.get("training_period")
        if period and test_period:
            a, b = schema.parse_time(period[0]), schema.parse_time(period[1])
            c, d = test_period
            if c <= b and d >= a:
                port["warnings"].append("the test period overlaps the period the model "
                                        "was fitted on: its test metric is optimistic")

    # --- retrain ------------------------------------------------------ #
    selection, problems = schema.resolve_inputs(model_cfg.get("inputs"), dataset_cfg)
    for message in problems.values():
        _block(retrain, message)
    if spec is not None:
        lags = spec.needed_lags(model_cfg.get("params"), model_cfg.get("target_mode"))
        for ch in schema.target_channels(dataset_cfg):
            key = schema.channel_key(ch)
            for lag in lags:
                if key not in selection["channels"] or lag not in selection["lags"]:
                    _block(retrain, f"{spec.label or model_cfg.get('model')} needs the input "
                                    f"{key} at lag {lag}"
                                    + ("" if key in offered["channels"]
                                       else f" ({key} is a target but not an input; "
                                            f"make it role 'both')"))
    if meta is not None and not problems:
        fitted = [f["name"] for f in meta.get("features") or ()]
        from app.models.framing import feature_specs
        now = [f["name"] for f in feature_specs(dataset_cfg, selection)]
        if fitted and fitted != now:
            retrain["warnings"].append(f"the inputs change: {len(fitted)} -> {len(now)} "
                                       f"features; the model is fitted afresh")
    return {"port": port, "retrain": retrain}
