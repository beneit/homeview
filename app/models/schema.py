"""
The three config files of the Models tab, and everything that decides what
is in them (designs/model-design.md, Steps 0-2 and "Form helpers").

    config/models/exclusions.json        global exclusions (hand-editable)
    config/models/datasets/<id>.json     one data set (a draft, or frozen once built)
    config/models/models/<id>.json       one model

Principles carried out here:

- **Defaults are applied once, by the builder, and written into the file.**
  :func:`resolve` fills every default and returns the complete document; that
  is what gets saved. :func:`validate_dataset` rejects a document with an
  implicit value, so a file always says exactly what was built.
- **Durations are strings** ("22.5min", "24h", "0") in the files and whole
  seconds in code. :func:`parse_duration` / :func:`format_duration` convert;
  resolve canonicalises, so "60min" is saved as "1h" and the data hash does
  not change with the spelling.
- **Times are absolute** ISO 8601 with an offset. Stored in local time (the
  dashboard's timezone), handled as UTC ``pandas.Timestamp`` in code.

Errors are ``{path: message}`` with dotted paths ("horizons.3",
"channels.1.max_gap"), the names the form shows them next to.

A channel is one of three kinds (designs/variables-design.md, "Variables in
data sets"):

    {"node", "field", "role", "fill", "max_gap", "scale"}          a sensor field
    {"var", "output", "role", "scale", "program", "source_hash"}   a formula variable,
                                                                   frozen into a program
    {"model", "uid", "output", "view"?, "role": "input", "fill",
     "max_gap", "scale"}                                           a model output

Any of them may carry ``replaces``: the channel it stands in for in this
version (the port maps the model's fitted columns to it).
"""

import copy
import hashlib
import json
import math
import re

import pandas as pd

from app.devices.fields import KIND_BOOL, KIND_NUMBER, KIND_ONOFF, field_kind

DEFAULT_TZ = "Europe/Berlin"
DAY = 86400

ROLES = ("input", "target", "both")
TARGET_ROLES = ("target", "both")
INPUT_ROLES = ("input", "both")
FILLS = ("linear", "step")
CALENDAR = ("hour_local", "hour_utc", "day_of_week", "day_of_year")
TARGET_MODES = ("level", "delta")
REVISIONS = (None, "refresh", "edit")

# Fields that change how a data set is *used*, not what it contains. Editable
# in place on a built data set, no version, no rebuild.
BEHAVIOUR_FIELDS = ("name", "live_half_life")
# Fields that only say where a document sits among its versions.
BOOKKEEPING_FIELDS = ("id", "lineage", "version", "parent", "revision", "created")

DEFAULTS = {
    "frequency": "1min",
    "lags": ["0"],
    "calendar": [],
    "split": {"test_fraction": 0.2, "test_max_samples": 1000},
    "live_half_life": "7d",
    "max_gap": "60min",            # everything that is not a target
    "target_gap_factor": 1.5,      # targets: 1.5 x min(horizons)
    "role": "input",
    "every": "15min",
}

# The order keys are written in, so a saved file reads like the form.
_DATASET_ORDER = ("id", "lineage", "version", "parent", "revision", "name",
                  "created", "start", "end", "horizons", "frequency",
                  "sample_stride", "channels", "inputs", "split",
                  "live_half_life", "exclusions")
_CHANNEL_ORDER = ("node", "field", "var", "model", "uid", "output", "view", "role", "fill",
                  "max_gap", "scale", "program", "source_hash", "replaces")
_EXCLUSION_ORDER = ("id", "source", "start", "end", "nodes", "note")
_MODEL_ORDER = ("id", "uid", "name", "dataset", "model", "params", "target_mode",
                "inputs", "options", "active", "every")
# A model's identity (designs/variables-design.md, "Model identity"):
# twelve random hex digits, set at creation, never changed.
UID_RE = re.compile(r"^[0-9a-f]{12}$")


# ---------------------------------------------------------------------- #
#  Durations                                                             #
# ---------------------------------------------------------------------- #
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|min|h|d)?\s*$")
_UNIT_SECONDS = {"s": 1, "sec": 1, "min": 60, "h": 3600, "d": DAY}


def parse_duration(value):
    """
    "22.5min" -> 1350, "24h" -> 86400, "0" -> 0. Whole seconds only.

    Raises:
        ValueError: with a message fit to show next to the field.
    """
    if isinstance(value, bool):
        raise ValueError("not a duration")
    if isinstance(value, (int, float)) and value == 0:
        return 0
    match = _DURATION_RE.match(str(value)) if value is not None else None
    if not match:
        raise ValueError(f"not a duration: {value!r} (use e.g. 15min, 1h, 7d)")
    number, unit = float(match.group(1)), match.group(2)
    if unit is None:
        if number == 0:
            return 0
        raise ValueError(f"{value!r} needs a unit (s, min, h, d)")
    seconds = number * _UNIT_SECONDS[unit]
    if abs(seconds - round(seconds)) > 1e-6:
        raise ValueError(f"{value!r} is not a whole number of seconds")
    return int(round(seconds))


def format_duration(seconds):
    """1350 -> "22.5min", 86400 -> "24h", 604800 -> "7d", 0 -> "0"."""
    seconds = int(seconds)
    if seconds == 0:
        return "0"
    # Days only from two days up: "24h" reads better than "1d" next to "8h".
    if seconds % DAY == 0 and seconds >= 2 * DAY:
        return f"{seconds // DAY}d"
    for unit, size in (("h", 3600), ("min", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    if seconds % 30 == 0 and seconds > 120:
        return f"{seconds / 60:g}min"
    return f"{seconds}s"


def human_duration(seconds):
    """For reading, not for files: 1455min -> "24h 15min", 15.4 days -> "15d 9h"."""
    seconds = int(seconds)
    if seconds >= 3600:
        seconds = int(round(seconds / 60)) * 60      # minutes are enough here
    if seconds < 60 or seconds % 60:
        return format_duration(seconds)
    days, rest = divmod(seconds, DAY) if seconds >= 2 * DAY else (0, seconds)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if minutes and not days:
        parts.append(f"{minutes}min")
    return " ".join(parts) or "0"


def canonical_duration(value):
    return format_duration(parse_duration(value))


# ---------------------------------------------------------------------- #
#  Times                                                                 #
# ---------------------------------------------------------------------- #
def parse_time(value):
    """ISO 8601 with an offset -> UTC Timestamp. Raises ValueError."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("required")
    if isinstance(value, pd.Timestamp):
        ts = value
    else:
        try:
            ts = pd.Timestamp(str(value))
        except (ValueError, TypeError):
            raise ValueError(f"not a time: {value!r}")
    if ts is pd.NaT:
        raise ValueError(f"not a time: {value!r}")
    if ts.tzinfo is None:
        raise ValueError(f"{value!r} needs a UTC offset (e.g. +01:00 or Z)")
    return ts.tz_convert("UTC")


def format_time(ts, tz=DEFAULT_TZ):
    """UTC Timestamp -> '2026-11-24T21:00:00+01:00' in ``tz``."""
    ts = parse_time(ts) if not isinstance(ts, pd.Timestamp) else ts
    return ts.tz_convert(tz).floor("s").isoformat()


_EPOCH = pd.Timestamp(0, tz="UTC")


def epoch(ts):
    """Whole epoch seconds, whatever the Timestamp's resolution (pandas 3
    keeps s/us where pandas 2 converted to ns)."""
    return int((parse_time(ts) - _EPOCH) // pd.Timedelta(seconds=1))


def epoch_seconds(index):
    """A DatetimeIndex as int64 epoch seconds, independent of its resolution.
    (``index.asi8`` is in the index's own unit: ns, us or s.)"""
    return pd.DatetimeIndex(index).as_unit("s").asi8.astype("int64")


def from_epoch(seconds):
    return pd.Timestamp(int(seconds), unit="s", tz="UTC")


def floor_to_grid(ts, step_seconds):
    s = epoch(ts)
    return from_epoch(s - s % step_seconds)


def ceil_to_grid(ts, step_seconds):
    s = epoch(ts)
    rem = s % step_seconds
    return from_epoch(s if rem == 0 else s + step_seconds - rem)


def now_utc():
    return pd.Timestamp.now(tz="UTC").floor("s")


# ---------------------------------------------------------------------- #
#  Channel catalog: which device fields can be a channel                 #
# ---------------------------------------------------------------------- #
def channel_catalog(device_config):
    """
    ``{node: {field: {"unit", "kind", "fill", "scale", "name"}}}`` for every
    numeric, boolean or on/off field in devices.json.

    The defaults the data set form applies come from here:

    - ``fill``: ``linear`` for a number from a device with a fixed
      ``read_interval_sec`` (the BLE nodes) that is not recorded on change
      only; ``step`` for everything event-driven (all Zigbee fields, a
      bulb's on-change fields, every on/off and boolean).
    - ``scale``: false for the units ``bool`` and ``onoff``, true otherwise.
    """
    from app.automation.state import field_catalog, field_unit
    from app.devices import build as build_device

    kinds = field_catalog(device_config)
    out = {}
    for node, cfg in (device_config or {}).items():
        try:
            interface = build_device(node, cfg)
        except Exception:
            interface = None
        on_change = interface.on_change_fields() if interface is not None else set()
        fields = {}
        for name, kind in (kinds.get(node) or {}).items():
            if kind not in (KIND_NUMBER, KIND_BOOL, KIND_ONOFF):
                continue
            unit = field_unit(cfg, name)
            kind = field_kind(unit) if unit else kind
            linear = (kind == KIND_NUMBER and bool(cfg.get("read_interval_sec"))
                      and name not in on_change)
            fields[name] = {
                "unit": unit,
                "kind": kind,
                "fill": "linear" if linear else "step",
                "scale": kind == KIND_NUMBER,
            }
        if fields:
            out[node] = fields
    return out


# ---------------------------------------------------------------------- #
#  Small accessors on a data set config                                  #
# ---------------------------------------------------------------------- #
def channel_kind(ch):
    """``"sensor"``, ``"var"`` (a formula channel) or ``"model"`` (a model output)."""
    if ch.get("model") is not None:
        return "model"
    if ch.get("var") is not None:
        return "var"
    return "sensor"


def channel_key(ch):
    """The channel's text form (app/signals/refs.py): ``nRF52_3.Temperature``,
    ``var:living_dt.dt``, ``model:outdoor_gbm.nRF52_4.Temperature+1h[issued]``.
    Raises KeyError for a channel without its reference."""
    k = channel_kind(ch)
    if k == "var":
        return f"var:{ch['var']}.{ch['output']}"
    if k == "model":
        text = f"model:{ch['model']}.{ch['output']}"
        return text + "[issued]" if (ch.get("view") or "target") == "issued" else text
    return f"{ch['node']}.{ch['field']}"


def ref_part(ch):
    """Only the reference keys of a channel (what ``replaces`` compares)."""
    k = channel_kind(ch)
    if k == "var":
        return {"var": ch.get("var"), "output": ch.get("output")}
    if k == "model":
        out = {"model": ch.get("model"), "uid": ch.get("uid"), "output": ch.get("output")}
        if (ch.get("view") or "target") != "target":
            out["view"] = ch.get("view")
        return out
    return {"node": ch.get("node"), "field": ch.get("field")}


def input_fill(ch):
    """
    The fill that decides a channel's input column (:func:`hold_column` in
    dataset.py). A formula channel always has a separate ``|hold`` column,
    evaluated on its leaves' hold values, so it counts as ``linear`` here.
    """
    return "linear" if channel_kind(ch) == "var" else ch.get("fill")


def program_leaves(ch):
    program = ch.get("program") if isinstance(ch.get("program"), dict) else {}
    inputs = program.get("inputs") if isinstance(program.get("inputs"), dict) else {}
    return {a: leaf for a, leaf in inputs.items() if isinstance(leaf, dict)}


def target_channels(cfg):
    return [c for c in cfg.get("channels") or () if c.get("role") in TARGET_ROLES]


def input_channels(cfg):
    return [c for c in cfg.get("channels") or () if c.get("role") in INPUT_ROLES]


def dataset_nodes(cfg):
    """Every sensor node the data set reads: its sensor channels and the
    sensor leaves of its formula channels (node-specific exclusions apply
    to them)."""
    nodes = set()
    for c in cfg.get("channels") or ():
        if not isinstance(c, dict):
            continue
        if c.get("node") and channel_kind(c) == "sensor":
            nodes.add(c["node"])
        for leaf in program_leaves(c).values():
            if leaf.get("node") and leaf.get("model") is None:
                nodes.add(leaf["node"])
    return nodes


def lineage_key(cfg):
    """What a lineage *is*: its targets and its horizons."""
    targets = sorted(_target_identity(c) for c in target_channels(cfg))
    horizons = []
    for h in cfg.get("horizons") or ():
        try:
            horizons.append(parse_duration(h))
        except ValueError:
            horizons.append(str(h))
    return {"targets": targets, "horizons": sorted(horizons, key=str)}


def _target_identity(ch):
    """A target as a lineage sees it: a formula target is its frozen formula
    too, so a changed formula for a target makes a new data set."""
    key = channel_key(ch)
    if channel_kind(ch) == "var" and isinstance(ch.get("program"), dict):
        from app.signals.graph import program_hash
        key += "#" + program_hash(ch["program"])[:12]
    return key


def data_fields(cfg):
    """
    The part of a data set config that decides the built data: everything
    except the behaviour and bookkeeping fields. An exclusion's ``note`` is
    left out too: it is a comment and changes nothing that is built.
    """
    out = {k: v for k, v in (cfg or {}).items()
           if k not in BEHAVIOUR_FIELDS and k not in BOOKKEEPING_FIELDS}
    # A formula channel's source_hash is bookkeeping (what the variable was
    # when it was frozen); its program is data.
    if isinstance(out.get("channels"), list):
        out["channels"] = [{k: v for k, v in ch.items() if k != "source_hash"}
                           if isinstance(ch, dict) else ch for ch in out["channels"]]
    if isinstance(out.get("exclusions"), list):
        out["exclusions"] = [{k: v for k, v in ex.items() if k != "note"}
                             if isinstance(ex, dict) else ex
                             for ex in out["exclusions"]]
    return out


def data_hash(cfg):
    """sha256 over the data fields, as stored in build.json."""
    text = json.dumps(data_fields(cfg), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def durations(cfg):
    """The data set's durations in seconds, for the code that builds and frames."""
    lags = [parse_duration(x) for x in cfg["inputs"]["lags"]]
    horizons = [parse_duration(x) for x in cfg["horizons"]]
    return {
        "frequency": parse_duration(cfg["frequency"]),
        "stride": parse_duration(cfg["sample_stride"]),
        "lags": lags,
        "horizons": horizons,
        "max_lag": max(lags) if lags else 0,
        "min_horizon": min(horizons),
        "max_horizon": max(horizons),
        "half_life": parse_duration(cfg["live_half_life"]),
    }


# ---------------------------------------------------------------------- #
#  Exclusions                                                            #
# ---------------------------------------------------------------------- #
def exclusion_applies(ex, start, end, nodes):
    """Does a (global) exclusion overlap [start, end) and concern these nodes?"""
    try:
        ex_start, ex_end = parse_time(ex["start"]), parse_time(ex["end"])
    except (KeyError, ValueError):
        return False
    if not (ex_start < parse_time(end) and ex_end > parse_time(start)):
        return False
    ex_nodes = ex.get("nodes") or []
    return not ex_nodes or bool(set(ex_nodes) & set(nodes))


def same_span(a, b):
    """Two exclusions cover the same time and nodes (notes aside)."""
    try:
        return (parse_time(a["start"]) == parse_time(b["start"])
                and parse_time(a["end"]) == parse_time(b["end"])
                and sorted(a.get("nodes") or []) == sorted(b.get("nodes") or []))
    except (KeyError, ValueError):
        return False


def _validate_exclusion(ex, catalog, path, errors, tz, keep_id):
    if not isinstance(ex, dict):
        errors[path] = "must be an object"
        return None
    out = {}
    if keep_id == "id":
        ex_id = str(ex.get("id") or "").strip()
        if not ex_id:
            errors[f"{path}.id"] = "missing id"
        out["id"] = ex_id
    else:
        source = ex.get("source")
        out["source"] = str(source) if source else None
    times = {}
    for key in ("start", "end"):
        try:
            times[key] = parse_time(ex.get(key))
            out[key] = format_time(times[key], tz)
        except ValueError as e:
            errors[f"{path}.{key}"] = str(e)
            out[key] = ex.get(key)
    if len(times) == 2 and not times["start"] < times["end"]:
        errors[f"{path}.end"] = "must be after the start"
    nodes = ex.get("nodes") or []
    if not isinstance(nodes, list):
        errors[f"{path}.nodes"] = "must be a list of device keys"
        nodes = []
    for i, node in enumerate(nodes):
        if catalog is not None and node not in catalog:
            errors[f"{path}.nodes.{i}"] = f"unknown device {node!r}"
    out["nodes"] = sorted(dict.fromkeys(str(n) for n in nodes))
    out["note"] = str(ex.get("note") or "")
    return out


def validate_exclusions(doc, catalog=None, tz=DEFAULT_TZ):
    """
    The global exclusions document.

    Returns:
        tuple: ``(exclusions, errors)``; invalid entries are left out.
    """
    errors = {}
    if not isinstance(doc, dict) or not isinstance(doc.get("exclusions", []), list):
        return [], {"": "expected {\"version\": 1, \"exclusions\": [...]}"}
    out, seen = [], set()
    for i, ex in enumerate(doc.get("exclusions") or []):
        local = {}
        item = _validate_exclusion(ex, catalog, f"exclusions.{i}", local, tz, "id")
        if item and item["id"] in seen:
            local[f"exclusions.{i}.id"] = f"duplicate id {item['id']!r}"
        errors.update(local)
        if item and not local:
            seen.add(item["id"])
            out.append(_ordered(item, _EXCLUSION_ORDER))
    return out, errors


def validate_exclusion(ex, catalog=None, tz=DEFAULT_TZ):
    """One global exclusion (the API's add/edit). Returns ``(exclusion, errors)``."""
    errors = {}
    item = _validate_exclusion(ex, catalog, "exclusion", errors, tz, "id")
    errors = {k.replace("exclusion.", "", 1): v for k, v in errors.items()}
    return (_ordered(item, _EXCLUSION_ORDER) if item else None), errors


# ---------------------------------------------------------------------- #
#  Data sets                                                             #
# ---------------------------------------------------------------------- #
def _duration_field(value, path, errors, *, positive=True):
    try:
        seconds = parse_duration(value)
    except ValueError as e:
        errors[path] = str(e)
        return None
    if positive and seconds <= 0:
        errors[path] = "must be longer than 0"
        return None
    return seconds


def _multiple(seconds, freq, path, errors, what="the frequency"):
    if seconds is not None and freq and seconds % freq:
        errors.setdefault(path, f"not a multiple of {what} ({format_duration(freq)})")


def _gap(value, path, errors, freq):
    gap = _duration_field(value, path, errors)
    if gap is not None and freq and gap < freq:
        errors[path] = f"must be at least the frequency ({format_duration(freq)})"
    return gap


def _validate_channel(ch, p, catalog, freq, errors):
    """One channel of any kind; returns it normalised (durations canonical)."""
    from app.signals import graph
    from app.signals.refs import parse_output, shape_errors, VIEWS
    item = dict(ch)
    kind = channel_kind(ch)
    if ch.get("role") not in ROLES:
        errors[f"{p}.role"] = f"must be one of {', '.join(ROLES)}"
    if not isinstance(ch.get("scale"), bool):
        errors[f"{p}.scale"] = "must be true or false"
    if kind == "sensor":
        node, field = ch.get("node"), ch.get("field")
        if not node or not field:
            errors[p] = "node and field are required"
        elif catalog is not None and node not in catalog:
            errors[f"{p}.node"] = f"unknown device {node!r}"
        elif catalog is not None and field not in catalog[node]:
            errors[f"{p}.field"] = f"{node} has no numeric field {field!r}"
    elif kind == "model":
        if not ch.get("output") or not ch.get("uid"):
            errors[p] = "model, uid and output are required"
        else:
            try:
                parse_output(ch["output"])
            except ValueError as e:
                errors[f"{p}.output"] = str(e)
        if (ch.get("view") or "target") not in VIEWS:
            errors[f"{p}.view"] = f"must be one of {', '.join(VIEWS)}"
        if ch.get("role") in TARGET_ROLES:
            errors[f"{p}.role"] = ("a model output can only be an input: predicting another "
                                   "model's output would tie the targets to a model that can "
                                   "be retrained under them")
    else:
        if not ch.get("output"):
            errors[p] = "var and output are required"
        for key in ("fill", "max_gap"):
            if key in ch:
                errors[f"{p}.{key}"] = ("a formula channel has none of its own: its inputs' "
                                        "are in its program")
        program = ch.get("program")
        if program is None:
            errors[f"{p}.program"] = "the frozen formula is missing (resolve fills it in)"
        else:
            problems = graph.program_errors(program, ch.get("output"), f"{p}.program")
            errors.update(problems)
            if isinstance(program, dict) and isinstance(program.get("inputs"), dict):
                norm = {}
                for alias, leaf in program["inputs"].items():
                    leaf = dict(leaf) if isinstance(leaf, dict) else leaf
                    lp = f"{p}.program.inputs.{alias}"
                    if isinstance(leaf, dict) and leaf.get("model") is None:
                        n, f = leaf.get("node"), leaf.get("field")
                        if catalog is not None and n and n not in catalog:
                            errors[f"{lp}.node"] = f"unknown device {n!r}"
                        elif catalog is not None and n and f not in catalog[n]:
                            errors[f"{lp}.field"] = f"{n} has no numeric field {f!r}"
                    if isinstance(leaf, dict) and f"{lp}.max_gap" not in errors:
                        gap = _gap(leaf.get("max_gap"), f"{lp}.max_gap", errors, freq)
                        if gap is not None:
                            leaf["max_gap"] = format_duration(gap)
                    norm[alias] = leaf
                item["program"] = dict(program, inputs=norm)
        if not isinstance(ch.get("source_hash"), str):
            errors[f"{p}.source_hash"] = "missing (resolve fills it in)"
    if kind != "var":
        if ch.get("fill") not in FILLS:
            errors[f"{p}.fill"] = f"must be one of {', '.join(FILLS)}"
        gap = _gap(ch.get("max_gap"), f"{p}.max_gap", errors, freq)
        if gap is not None:
            item["max_gap"] = format_duration(gap)
    if "replaces" in ch:
        problem = shape_errors(ch["replaces"]) if isinstance(ch["replaces"], dict) \
            else "must be a signal reference"
        if problem:
            errors[f"{p}.replaces"] = problem
    return item


def validate_dataset(cfg, catalog=None, tz=DEFAULT_TZ):
    """
    Check a complete data set config, as saved (every default resolved).

    Args:
        cfg (dict): the document.
        catalog (dict): :func:`channel_catalog`, or None to skip the checks
            against devices.json.

    Returns:
        tuple: ``(normalised_cfg, errors)``. Durations and times come back in
        their canonical spelling, keys in file order.
    """
    errors = {}
    if not isinstance(cfg, dict):
        return cfg, {"": "must be an object"}
    out = copy.deepcopy(cfg)

    if not str(cfg.get("name") or "").strip():
        errors["name"] = "a name is required"

    if "revision" in cfg and cfg.get("revision") not in REVISIONS:
        errors["revision"] = f"must be one of {', '.join(map(str, REVISIONS))}"

    freq = _duration_field(cfg.get("frequency"), "frequency", errors)
    if freq is not None and DAY % freq:
        errors["frequency"] = "must divide 24h (e.g. 1min, 5min, 15min)"
        freq = None

    times = {}
    for key in ("start", "end"):
        try:
            times[key] = parse_time(cfg.get(key))
            out[key] = format_time(times[key], tz)
        except ValueError as e:
            errors[key] = str(e)
    if len(times) == 2:
        if not times["start"] < times["end"]:
            errors["end"] = "must be after the start"
        elif freq:
            for key in ("start", "end"):
                if epoch(times[key]) % freq:
                    errors.setdefault(key, f"not on the {format_duration(freq)} grid")

    horizons = cfg.get("horizons")
    hz_seconds = []
    if not isinstance(horizons, list) or not horizons:
        errors["horizons"] = "at least one horizon is required"
    else:
        for i, h in enumerate(horizons):
            s = _duration_field(h, f"horizons.{i}", errors)
            _multiple(s, freq, f"horizons.{i}", errors)
            if s is not None:
                hz_seconds.append(s)
        if len(set(hz_seconds)) != len(hz_seconds):
            errors.setdefault("horizons", "horizons must be different")
        out["horizons"] = [format_duration(s) for s in sorted(set(hz_seconds))] \
            if len(hz_seconds) == len(horizons) else horizons

    stride = _duration_field(cfg.get("sample_stride"), "sample_stride", errors)
    _multiple(stride, freq, "sample_stride", errors)

    # Channels
    channels = cfg.get("channels")
    norm_channels = []
    if not isinstance(channels, list) or not channels:
        errors["channels"] = "at least one channel is required"
        channels = []
    seen = set()
    for i, ch in enumerate(channels):
        p = f"channels.{i}"
        if not isinstance(ch, dict):
            errors[p] = "must be an object"
            continue
        item = _validate_channel(ch, p, catalog, freq, errors)
        try:
            key = channel_key(ch)
        except KeyError:
            key = None
        if key is not None and key in seen:
            errors[p] = f"{key} is listed twice"
        seen.add(key)
        norm_channels.append(_ordered(item, _CHANNEL_ORDER))
    out["channels"] = norm_channels
    if channels and not any(c.get("role") in TARGET_ROLES for c in channels
                            if isinstance(c, dict)):
        errors.setdefault("channels", "at least one channel must be a target "
                                      "(role target or both)")

    # Inputs offered
    inputs = cfg.get("inputs")
    if not isinstance(inputs, dict):
        errors["inputs"] = "must be an object with lags and calendar"
        inputs = {}
    lags = inputs.get("lags")
    lag_seconds = []
    if not isinstance(lags, list):
        errors["inputs.lags"] = "must be a list"
        lags = []
    for i, lag in enumerate(lags):
        s = _duration_field(lag, f"inputs.lags.{i}", errors, positive=False)
        _multiple(s, freq, f"inputs.lags.{i}", errors)
        if s is not None:
            lag_seconds.append(s)
    if len(set(lag_seconds)) != len(lag_seconds):
        errors.setdefault("inputs.lags", "lags must be different")
    calendar = inputs.get("calendar")
    if not isinstance(calendar, list):
        errors["inputs.calendar"] = "must be a list"
        calendar = []
    for i, name in enumerate(calendar):
        if name not in CALENDAR:
            errors[f"inputs.calendar.{i}"] = f"must be one of {', '.join(CALENDAR)}"
    has_channel_inputs = any(isinstance(c, dict) and c.get("role") in INPUT_ROLES
                             for c in channels)
    if not (has_channel_inputs and lag_seconds) and not calendar:
        errors.setdefault("inputs", "the data set offers no input feature "
                                    "(an input channel with a lag, or a calendar feature)")
    if has_channel_inputs and not lags:
        errors.setdefault("inputs.lags", "input channels need at least one lag (e.g. 0)")
    out["inputs"] = {
        "lags": ([format_duration(s) for s in sorted(set(lag_seconds))]
                 if len(lag_seconds) == len(lags) else lags),
        "calendar": [c for c in CALENDAR if c in calendar]
        if all(c in CALENDAR for c in calendar) else calendar,
    }

    split = cfg.get("split")
    if not isinstance(split, dict):
        errors["split"] = "must be an object"
        split = {}
    fraction = split.get("test_fraction")
    if not isinstance(fraction, (int, float)) or isinstance(fraction, bool) \
            or not 0 < fraction < 1:
        errors["split.test_fraction"] = "must be between 0 and 1"
    cap = split.get("test_max_samples")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        errors["split.test_max_samples"] = "must be a whole number of at least 1"

    half = _duration_field(cfg.get("live_half_life"), "live_half_life", errors)
    if half is not None:
        out["live_half_life"] = format_duration(half)
    for key, s in (("frequency", freq), ("sample_stride", stride)):
        if s is not None:
            out[key] = format_duration(s)

    exclusions = cfg.get("exclusions")
    if not isinstance(exclusions, list):
        errors["exclusions"] = "must be a list"
        exclusions = []
    norm_ex = []
    for i, ex in enumerate(exclusions):
        item = _validate_exclusion(ex, catalog, f"exclusions.{i}", errors, tz, "source")
        if item:
            norm_ex.append(_ordered(item, _EXCLUSION_ORDER))
    out["exclusions"] = norm_ex

    return _ordered(out, _DATASET_ORDER), errors


def lineage_errors(cfg, base):
    """Targets and horizons must not change within a lineage."""
    errors = {}
    a, b = lineage_key(cfg), lineage_key(base)
    message = ("fixed within a lineage; to change it, use "
               "New data set from template")
    if a["horizons"] != b["horizons"]:
        errors["horizons"] = f"the horizons are {message}"
    if a["targets"] != b["targets"]:
        errors["channels"] = f"the target channels are {message}"
    return errors


# ---------------------------------------------------------------------- #
#  resolve(): defaults, errors and hints for the data set form           #
# ---------------------------------------------------------------------- #
def default_max_gap(role, horizons_seconds):
    """60 min, or 1.5 x min(horizons) for a target or ``both`` channel."""
    if role in TARGET_ROLES and horizons_seconds:
        seconds = DEFAULTS["target_gap_factor"] * min(horizons_seconds)
        return format_duration(int(round(seconds)))
    return DEFAULTS["max_gap"]


def _channel_defaults(ch, hz_seconds, catalog, signals):
    """The defaults resolve fills into a channel of any kind."""
    kind = channel_kind(ch)
    if kind == "sensor":
        info = ((catalog or {}).get(ch.get("node")) or {}).get(ch.get("field")) if catalog else None
        return {"fill": info["fill"] if info else None, "scale": info["scale"] if info else None,
                "max_gap": default_max_gap(ch.get("role"), hz_seconds)}
    info = signals.resolve(ref_part(ch)) if signals is not None else None
    good = info is not None and not info["error"]
    if kind == "model":
        return {"fill": "step", "scale": info["scale"] if good else None,
                "max_gap": info["max_gap"] if good else None}
    return {"scale": info["scale"] if good else None}


def _resolve_formula(ch, p, inherited, as_, touched_set, signals, errors, hints):
    """
    Freeze a formula channel's program from the variable's current
    definition, or keep the frozen copy:

    - kept as it is when saving (every value counts as chosen) or without a
      signal catalog;
    - kept for a target in a new version: a target's formula is part of
      what the lineage is (a changed one needs New data set from template);
    - otherwise frozen afresh, so the form always shows the current
      formula. Leaf ``fill`` and ``max_gap`` the user chose (touched, or
      inherited from the version it derives from) are carried over.
    """
    from app.signals.graph import ExpandError, expand, program_hash
    from app.signals.refs import ref_of
    frozen = ch.get("program") if isinstance(ch.get("program"), dict) else None
    keep = signals is None or (touched_set is None and frozen is not None)
    target_kept = (as_ in ("version", "refresh") and inherited is not None
                   and ch.get("role") in TARGET_ROLES and isinstance(inherited.get("program"), dict))
    if target_kept:
        keep = True
        frozen = inherited["program"]
        ch["program"] = copy.deepcopy(frozen)
        ch["source_hash"] = inherited.get("source_hash") or program_hash(frozen)
    fresh = None
    if signals is not None:
        try:
            fresh = expand({"var": ch.get("var"), "output": ch.get("output")}, signals)
        except ExpandError as e:
            if frozen is None:
                errors[p] = str(e)
            else:
                hints[p] = f"{e}: the frozen formula is kept"
    if target_kept and fresh is not None and program_hash(fresh) != program_hash(frozen):
        hints[p] = ("the variable has changed since: a target's formula is fixed within a "
                    "lineage; New data set from template freezes the current one")
    if not keep and fresh is not None:
        old_leaves = (frozen or {}).get("inputs") or {}
        base_leaves = program_leaves(inherited) if inherited else {}
        for alias, leaf in fresh["inputs"].items():
            old = old_leaves.get(alias)
            if not isinstance(old, dict) or ref_of(old) != ref_of(leaf):
                continue
            for name in ("fill", "max_gap"):
                path = f"{p}.program.inputs.{alias}.{name}"
                b = base_leaves.get(alias)
                inherited_choice = (b is not None and ref_of(b) == ref_of(leaf)
                                    and b.get(name) == old.get(name) and old.get(name) != leaf[name])
                if old.get(name) is not None and (touched_set is None or path in touched_set
                                                  or inherited_choice):
                    leaf[name] = old[name]
        ch["program"] = fresh
        ch["source_hash"] = program_hash(fresh)
    if isinstance(ch.get("program"), dict) and not isinstance(ch.get("source_hash"), str):
        ch["source_hash"] = program_hash(ch["program"])
    ch.pop("fill", None)
    ch.pop("max_gap", None)


def resolve(draft, touched=None, base=None, as_=None, *, catalog=None,
            global_exclusions=(), now=None, tz=DEFAULT_TZ, signals=None):
    """
    Fill every default into a data set draft, and say what is wrong with it.

    Args:
        draft (dict): the form's current values (may be incomplete).
        touched (list | None): dotted paths the user has set in this form
            session. A *derived* default (``channels.N.fill`` / ``.scale`` /
            ``.max_gap``, ``sample_stride``) is recomputed unless its path is
            here, so it follows the horizons, the frequency or the chosen
            channel. ``None`` means "every value present was set on purpose":
            only missing values are filled (a hand-written draft, a script).
        base (dict | None): the config this draft derives from (edit as new
            version, refresh). Its channels keep their values.
        as_ (str | None): ``"version"``, ``"refresh"``, ``"template"`` or None.
        catalog (dict): :func:`channel_catalog`.
        signals (app.signals.catalog.Catalog): every signal of the three
            kinds, for the defaults of formula and model-output channels,
            to freeze formula channels, and to name references that no
            longer resolve (a deleted model). None: those channels are
            checked for their shape only.
        global_exclusions (list): the global exclusions, for the prefill.
        now (Timestamp): for a missing ``end``; the current time by default.

    Returns:
        dict: ``{"resolved", "errors", "hints", "locked", "prefill"}``.
        ``resolved`` is the draft with every default filled in, also when
        there are errors.
    """
    d = copy.deepcopy(draft or {})
    errors, hints = {}, {}
    touched_set = None if touched is None else set(touched)
    now = parse_time(now) if now is not None else now_utc()
    base_channels = {}
    for c in (base or {}).get("channels") or ():
        try:
            base_channels[channel_key(c)] = c
        except (KeyError, TypeError, AttributeError):
            continue
    # What resolve would have given the base's channels: a base value that
    # differs from it was chosen by someone, and sticks; one that equals it
    # keeps following the defaults.
    base_defaults = {}
    if base:
        base_hz = []
        for h in base.get("horizons") or ():
            try:
                base_hz.append(parse_duration(h))
            except ValueError:
                pass
        for key, c in base_channels.items():
            base_defaults[key] = _channel_defaults(c, base_hz, catalog, signals)

    def keep(path, present):
        """Keep a derived value that is present? (else recompute)"""
        if not present:
            return False
        return touched_set is None or path in touched_set

    d["name"] = str(d.get("name") or "").strip()

    # Frequency first: the grid decides the rounding of the time range.
    if not d.get("frequency"):
        d["frequency"] = DEFAULTS["frequency"]
    try:
        freq = parse_duration(d["frequency"])
        d["frequency"] = format_duration(freq)
        if freq <= 0 or DAY % freq:
            freq = None
    except ValueError:
        freq = None

    # Time range: start rounded up, end rounded down to the grid.
    if d.get("start"):
        try:
            start = parse_time(d["start"])
            if freq:
                start = ceil_to_grid(start, freq)
            d["start"] = format_time(start, tz)
        except ValueError:
            pass
    if not d.get("end"):
        d["end"] = format_time(now, tz)
    try:
        end = parse_time(d["end"])
        if freq:
            end = floor_to_grid(end, freq)
        d["end"] = format_time(end, tz)
    except ValueError:
        pass

    # Horizons, before the channels: they decide the max_gap defaults.
    hz_seconds = []
    for h in d.get("horizons") or []:
        try:
            hz_seconds.append(parse_duration(h))
        except ValueError:
            pass
    d.setdefault("horizons", [])
    if hz_seconds and len(hz_seconds) == len(d["horizons"]):
        d["horizons"] = [format_duration(s) for s in sorted(set(hz_seconds))]

    inherited_stride = (base is not None and d.get("sample_stride") == base.get("sample_stride")
                        and base.get("sample_stride") != base.get("frequency"))
    if not inherited_stride and not keep("sample_stride", bool(d.get("sample_stride"))):
        d["sample_stride"] = d["frequency"]

    channels = []
    unresolved = set()      # channels whose signal is gone: one error, not one per default
    for i, ch in enumerate(d.get("channels") or []):
        if not isinstance(ch, dict):
            channels.append(ch)
            continue
        ch = dict(ch)
        p = f"channels.{i}"
        kind = channel_kind(ch)
        try:
            key = channel_key(ch)
        except KeyError:
            key = None
        inherited = base_channels.get(key)
        ch.setdefault("role", DEFAULTS["role"])
        defaults = _channel_defaults(ch, hz_seconds, catalog, signals)
        for name, default in defaults.items():
            present = ch.get(name) is not None
            if inherited is not None and present and inherited.get(name) == ch.get(name) \
                    and ch.get(name) != base_defaults.get(key, {}).get(name):
                continue    # a choice made in the version it derives from
            if not keep(f"{p}.{name}", present) and default is not None:
                ch[name] = default
        if kind == "var":
            _resolve_formula(ch, p, inherited, as_, touched_set, signals, errors, hints)
        elif kind == "model" and signals is not None:
            from app.signals.refs import ref_of
            info = signals.resolve(ref_of(ch))
            if info["error"]:
                errors.setdefault(p, info["error"])
                unresolved.add(p)
        channels.append(ch)
    d["channels"] = channels

    inputs = d.get("inputs") if isinstance(d.get("inputs"), dict) else {}
    inputs.setdefault("lags", list(DEFAULTS["lags"]))
    inputs.setdefault("calendar", list(DEFAULTS["calendar"]))
    d["inputs"] = inputs
    split = d.get("split") if isinstance(d.get("split"), dict) else {}
    for k, v in DEFAULTS["split"].items():
        split.setdefault(k, v)
    d["split"] = split
    if not d.get("live_half_life"):
        d["live_half_life"] = DEFAULTS["live_half_life"]

    # Global exclusions: a draft without the key gets every applicable one;
    # with the key, what it has is kept and the rest is only offered.
    prefill = []
    nodes = dataset_nodes(d)
    if d.get("start") and d.get("end"):
        try:
            for ex in global_exclusions or ():
                if exclusion_applies(ex, d["start"], d["end"], nodes):
                    prefill.append({"source": ex["id"], "start": ex["start"],
                                    "end": ex["end"], "nodes": list(ex.get("nodes") or []),
                                    "note": ex.get("note", "")})
        except ValueError:
            prefill = []
    if "exclusions" not in d or d["exclusions"] is None:
        d["exclusions"] = prefill
        prefill_left = []
    else:
        have = {ex.get("source") for ex in d["exclusions"] if isinstance(ex, dict)}
        prefill_left = [ex for ex in prefill if ex["source"] not in have]

    resolved, problems = validate_dataset(d, catalog, tz)
    for k, v in problems.items():
        if any(k.startswith(p + ".") for p in unresolved):
            continue
        errors.setdefault(k, v)
    # Keep bookkeeping fields only where the draft had them.
    resolved = {k: v for k, v in resolved.items()
                if k not in BOOKKEEPING_FIELDS or k in (draft or {})}

    locked = []
    if as_ in ("version", "refresh") and base:
        locked = ["horizons", "channels[role=target|both]"]
        for k, v in lineage_errors(resolved, base).items():
            errors.setdefault(k, v)
        if data_hash(resolved) == data_hash(base):
            hints[""] = "no data field differs from the version it derives from"

    # Hints
    try:
        span = parse_time(resolved["end"]) - parse_time(resolved["start"])
        if "day_of_year" in (resolved.get("inputs") or {}).get("calendar", []) \
                and span < pd.Timedelta(days=365):
            hints["inputs.calendar"] = (
                f"the data set spans {span.days} days, less than a year: "
                "day_of_year tells the model little")
    except (KeyError, ValueError, TypeError):
        pass

    hint = test_span_hint(resolved)
    if hint:
        hints["split.test_max_samples"] = hint

    return {"resolved": resolved, "errors": errors, "hints": hints,
            "locked": locked, "prefill": {"exclusions": prefill_left}}


def test_span_hint(cfg):
    """
    The test set is the last ``test_max_samples`` samples at most. Only the
    test samples at least ``h`` before the end of their segment have a
    ``+h`` target, so a test set spanning less than the longest horizon
    scores it on few samples, or none.
    """
    try:
        d = durations(cfg)
        span = int(cfg["split"]["test_max_samples"]) * d["stride"]
    except (KeyError, ValueError, TypeError):
        return None
    if span < 2 * d["max_horizon"]:
        return (f"the test set spans at most {human_duration(span)}: fewer than half of "
                f"its samples have a +{format_duration(d['max_horizon'])} target"
                + (" (none at all)" if span <= d["max_horizon"] - d["min_horizon"] else "")
                + "; raise test_max_samples or sample_stride")
    return None


def derive(base, as_, *, now=None, keep="start", tz=DEFAULT_TZ):
    """
    The starting draft for a data set derived from ``base``.

    Args:
        as_ (str): ``"version"`` (edit as new version: every data field
            copied), ``"template"`` (a new lineage: copied under a new name)
            or ``"refresh"`` (``end`` set to now; ``keep`` is ``"start"`` or
            ``"duration"`` for a sliding window).

    Returns:
        dict: a draft without bookkeeping fields; the store adds them.
    """
    draft = {k: copy.deepcopy(v) for k, v in base.items()
             if k not in BOOKKEEPING_FIELDS}
    if as_ == "template":
        draft["name"] = f"{base.get('name', '')} (copy)".strip()
    elif as_ == "refresh":
        now = parse_time(now) if now is not None else now_utc()
        freq = parse_duration(base["frequency"])
        old_start, old_end = parse_time(base["start"]), parse_time(base["end"])
        new_end = floor_to_grid(now, freq)
        draft["end"] = format_time(new_end, tz)
        if keep == "duration":
            draft["start"] = format_time(new_end - (old_end - old_start), tz)
    elif as_ != "version":
        raise ValueError(f"unknown derivation {as_!r}")
    return draft


# ---------------------------------------------------------------------- #
#  Models                                                                #
# ---------------------------------------------------------------------- #
def offered_features(dataset_cfg):
    """What a data set offers a model: channel keys, lag strings, calendar."""
    return {
        "channels": [channel_key(c) for c in input_channels(dataset_cfg)],
        "lags": list(dataset_cfg["inputs"]["lags"]),
        "calendar": list(dataset_cfg["inputs"]["calendar"]),
    }


def resolve_inputs(selection, dataset_cfg):
    """A model's ``inputs`` against a data set: ``"all"`` replaced by the lists.

    Returns:
        tuple: ``(resolved_selection, errors)``; names the data set does not
        offer are errors.
    """
    offered = offered_features(dataset_cfg)
    selection = selection if isinstance(selection, dict) else {}
    out, errors = {}, {}
    for part in ("channels", "lags", "calendar"):
        value = selection.get(part, "all")
        if value == "all":
            out[part] = list(offered[part])
            continue
        if not isinstance(value, list):
            errors[f"inputs.{part}"] = 'must be "all" or a list'
            out[part] = []
            continue
        if part == "lags":
            canon = []
            for i, lag in enumerate(value):
                try:
                    canon.append(canonical_duration(lag))
                except ValueError as e:
                    errors[f"inputs.lags.{i}"] = str(e)
            value = canon
        missing = [v for v in value if v not in offered[part]]
        if missing:
            errors[f"inputs.{part}"] = (f"not offered by data set "
                                        f"{dataset_cfg.get('id', '')}: {', '.join(missing)}")
        out[part] = [v for v in offered[part] if v in value]
    return out, errors


def validate_model(cfg, *, specs=None, dataset_cfg=None):
    """
    Check a model config.

    Args:
        specs (dict): the registry (``app.models.registry.MODELS``), or None
            to skip the type and parameter checks.
        dataset_cfg (dict): the data set it is on, or None to skip the
            checks that need it.

    Returns:
        tuple: ``(normalised_cfg, errors)``.
    """
    errors = {}
    if not isinstance(cfg, dict):
        return cfg, {"": "must be an object"}
    out = copy.deepcopy(cfg)
    # A missing uid is no error: the store gives a hand-written model one
    # the first time the tab lists it (ModelStore.ensure_uid).
    if "uid" in cfg and not (isinstance(cfg["uid"], str) and UID_RE.match(cfg["uid"])):
        errors["uid"] = "must be twelve hex digits (0-9, a-f); it is set when a model is created"
    if not str(cfg.get("name") or "").strip():
        errors["name"] = "a name is required"
    if not cfg.get("dataset"):
        errors["dataset"] = "a data set is required"
    spec = None
    if specs is not None:
        spec = specs.get(cfg.get("model"))
        if spec is None:
            errors["model"] = f"unknown model type {cfg.get('model')!r}"
    params = cfg.get("params")
    if not isinstance(params, dict):
        errors["params"] = "must be an object"
    elif spec is not None:
        normalised, problems = spec.check_params(params)
        out["params"] = normalised
        errors.update({f"params.{k}": v for k, v in problems.items()})
    if cfg.get("target_mode") not in TARGET_MODES:
        errors["target_mode"] = f"must be one of {', '.join(TARGET_MODES)}"
    inputs = cfg.get("inputs")
    if not isinstance(inputs, dict):
        errors["inputs"] = "must be an object"
    else:
        for part in ("channels", "lags", "calendar"):
            v = inputs.get(part)
            if v != "all" and not isinstance(v, list):
                errors[f"inputs.{part}"] = 'must be "all" or a list'
        if dataset_cfg is not None and not any(k.startswith("inputs") for k in errors):
            _, problems = resolve_inputs(inputs, dataset_cfg)
            errors.update(problems)
    if not isinstance(cfg.get("options"), dict):
        errors["options"] = "must be an object"
    elif spec is not None:
        for name in cfg["options"]:
            if name not in spec.options:
                errors[f"options.{name}"] = f"{cfg.get('model')} has no option {name!r}"
    if not isinstance(cfg.get("active"), bool):
        errors["active"] = "must be true or false"
    every = _duration_field(cfg.get("every"), "every", errors)
    if every is not None:
        out["every"] = format_duration(every)
        if DAY % every:
            errors["every"] = "must divide 24h"
        elif dataset_cfg is not None:
            _multiple(every, parse_duration(dataset_cfg["frequency"]), "every",
                      errors, "the data set's frequency")
    return _ordered(out, _MODEL_ORDER), errors


COPYABLE_MODEL_FIELDS = ("model", "params", "target_mode", "options", "every")


def copy_settings(source_cfg):
    """'Copy settings from…': type, parameters, target mode, options, every.
    Never the inputs: those come from the data set the new model is for."""
    return {k: copy.deepcopy(source_cfg[k]) for k in COPYABLE_MODEL_FIELDS
            if k in source_cfg}


def resolve_model(draft, touched=None, *, specs, dataset_cfg=None):
    """
    The model form's helper, like :func:`resolve` for data sets.

    ``touched``: the paths the user set (``"params.alpha"``), or None when
    every value present counts as chosen (saving, scripts, hand edits). With
    a list, parameters and options the chosen type does not have are
    dropped unless touched: they belong to the type picked before, and a new
    type starts from its own defaults.

    Returns:
        dict: ``{"resolved", "errors", "hints", "locked", "prefill"}``.
    """
    d = copy.deepcopy(draft or {})
    hints = {}
    d["name"] = str(d.get("name") or "").strip()
    spec = specs.get(d.get("model")) if d.get("model") else None
    params = d.get("params") if isinstance(d.get("params"), dict) else {}
    options = d.get("options") if isinstance(d.get("options"), dict) else {}
    if spec is not None:
        if touched is not None:
            chosen = set(touched)
            params = {k: v for k, v in params.items()
                      if k in spec.params or f"params.{k}" in chosen}
            options = {k: v for k, v in options.items()
                       if k in spec.options or f"options.{k}" in chosen}
        merged = dict(spec.params)
        merged.update(params)
        params = merged
        merged = dict(spec.options)
        merged.update(options)
        options = merged
        if not spec.is_available():
            hints["model"] = spec.unavailable_reason()
    d["params"] = params
    d["options"] = options
    d.setdefault("target_mode", "level")
    inputs = d.get("inputs") if isinstance(d.get("inputs"), dict) else {}
    for part in ("channels", "lags", "calendar"):
        inputs.setdefault(part, "all")
    d["inputs"] = inputs
    d.setdefault("active", False)
    if not d.get("every"):
        every = parse_duration(DEFAULTS["every"])
        if dataset_cfg is not None:
            freq = parse_duration(dataset_cfg["frequency"])
            if every % freq:
                every = freq
        d["every"] = format_duration(every)
    resolved, errors = validate_model(d, specs=specs, dataset_cfg=dataset_cfg)
    resolved = {k: v for k, v in resolved.items()
                if k not in ("id", "uid") or k in (draft or {})}
    return {"resolved": resolved, "errors": errors, "hints": hints,
            "locked": [], "prefill": {}}


# ---------------------------------------------------------------------- #
#  Helpers                                                               #
# ---------------------------------------------------------------------- #
def _ordered(doc, order):
    """Stable key order, so saves produce readable diffs."""
    if not isinstance(doc, dict):
        return doc
    out = {k: doc[k] for k in order if k in doc}
    for key in doc:
        out.setdefault(key, doc[key])
    return out


def is_finite_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
