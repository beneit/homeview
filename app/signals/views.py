"""
The documents the Variables tab shows, and its form actions
(designs/variables-design.md, "The Variables tab", "Frontend and API").

``app/api/variables.py`` is a thin blueprint over these. Values arrive
formatted, reasons written for reading, "used by" already worked out.
Every function that shows values takes a data source, or None when there
is none (InfluxDB down): the values are then missing, with that reason.
"""

import copy
import math

import pandas as pd

from app.models import schema as mschema
from app.models.store import StoreError
from app.models.views import version_of, when
from app.signals import formula, graph, live, refs
from app.signals import schema as vschema
from app.signals.catalog import Catalog, display_unit, raw_unit, unit_kind
from app.signals.refs import kind

DRAFT_ID = "__draft__"
FORM_MODES = ("new", "edit", "duplicate")
NO_SOURCE = "no live data: InfluxDB is not reachable"


# ---------------------------------------------------------------------- #
#  Values                                                                #
# ---------------------------------------------------------------------- #
def value_text(value, unit):
    """1.23456, "°C" -> "1.23 °C"; a bool unit -> "yes" / "no"."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if unit_kind(unit) in ("bool", "onoff"):
        return "yes" if value else "no"
    magnitude = abs(value)
    digits = 0 if magnitude >= 1000 else 1 if magnitude >= 100 else 2 if magnitude >= 1 else 3
    text = f"{value:.{digits}f}"
    shown = display_unit(raw_unit(unit)) or (unit or "")
    return f"{text} {shown}".strip()


def _programs(catalog, var_id, doc, docs=None):
    """``{output: program | error text}`` for every output of a variable."""
    out = {}
    for o in doc.get("outputs") or ():
        if not isinstance(o, dict) or not o.get("name"):
            continue
        try:
            out[o["name"]] = graph.expand({"var": var_id, "output": o["name"]}, catalog,
                                          docs=docs)
        except graph.ExpandError as e:
            out[o["name"]] = str(e)
    return out


def _reader(programs, source, now):
    gaps = [mschema.parse_duration(leaf["max_gap"]) for p in programs if isinstance(p, dict)
            for leaf in p["inputs"].values()]
    span = max([live.LIVE_LOOKBACK] + [2 * g for g in gaps])
    start, stop = live._window(now, live.LIVE_EVERY, span)
    return live.LeafReader(source, start, stop, live.LIVE_EVERY)


def output_values(catalog, var_id, doc, source, *, now=None, tz=mschema.DEFAULT_TZ,
                  reader=None, docs=None, sparkline=False):
    """
    Every output of a variable with its current value (or why there is
    none), and with ``sparkline`` the last 24 h.
    """
    now = mschema.parse_time(now) if now is not None else mschema.now_utc()
    programs = _programs(catalog, var_id, doc, docs)
    if source is not None and reader is None:
        reader = _reader(programs.values(), source, now)
    rows = []
    for o in doc.get("outputs") or ():
        if not isinstance(o, dict) or not o.get("name"):
            continue
        name, unit = o["name"], o.get("unit") or ""
        program = programs.get(name)
        row = {"name": name, "text": f"var:{var_id}.{name}", "unit": unit,
               "unit_display": display_unit(raw_unit(unit)) or unit,
               "expr": o.get("expr"), "value": None, "value_text": None, "reason": None,
               "sparkline": None}
        if not isinstance(program, dict):
            row["reason"] = program or "cannot be computed"
        elif source is None:
            row["reason"] = NO_SOURCE
        else:
            try:
                result = live.current(program, name, source, now=now, catalog=catalog,
                                      reader=reader, tz=tz)
                row["value"] = result["value"]
                row["value_text"] = value_text(result["value"], unit)
                row["reason"] = result["reason"]
                if sparkline:
                    row["sparkline"] = live.preview(program, name, source, now=now, tz=tz)
            except Exception as e:          # a dead database must not break the page
                row["reason"] = f"could not read the data: {e}"
        rows.append(row)
    return rows


# ---------------------------------------------------------------------- #
#  The list                                                              #
# ---------------------------------------------------------------------- #
def _uses(catalog, doc):
    out = []
    for alias, binding in (doc.get("inputs") or {}).items():
        if not isinstance(binding, dict) or not kind(binding):
            out.append({"alias": alias, "label": "?", "error": "not a signal"})
            continue
        info = catalog.resolve(binding)
        out.append({"alias": alias, "label": info["label"] or info["text"], "text": info["text"],
                    "kind": kind(binding), "error": info["error"],
                    "max_gap": binding.get("max_gap")})
    return out


def _used_by(store, catalog, var_id):
    used = catalog.used_by(var=var_id)
    ds_models = {}
    for mid, m in catalog.models.items():
        ds_models.setdefault(m["dataset"], []).append(m)
    return {
        "variables": [{"id": v, "name": (catalog.vars.get(v) or {}).get("name") or v}
                      for v in used["variables"]],
        "datasets": [{"id": d} for d in used["datasets"]],
        "models": [{"id": m, "name": catalog.models[m]["name"],
                    "dataset": catalog.models[m]["dataset"]}
                   for m in used["models"] if catalog.models[m]["active"]],
    }


def variable_entry(store, catalog, var_id, doc, source, now, reader=None):
    errors = vschema.validate(doc, catalog, var_id)
    return {
        "id": var_id,
        "name": doc.get("name") or var_id,
        "created": when(doc.get("created"), store.tz) if doc.get("created") else None,
        "errors": [f"{k}: {v}" if k else v for k, v in errors.items()],
        "outputs": output_values(catalog, var_id, doc, source, now=now, tz=store.tz,
                                 reader=reader),
        "params": doc.get("params") or {},
        "uses": _uses(catalog, doc),
        "used_by": _used_by(store, catalog, var_id),
    }


def variables_doc(store, source, now=None):
    """``api/variables``: every formula variable, display-ready."""
    now = mschema.parse_time(now) if now is not None else mschema.now_utc()
    catalog = Catalog(store)
    programs = []
    for var_id, doc in catalog.vars.items():
        programs += [p for p in _programs(catalog, var_id, doc).values() if isinstance(p, dict)]
    reader = _reader(programs, source, now) if source is not None else None
    items = [variable_entry(store, catalog, var_id, doc, source, now, reader)
             for var_id, doc in sorted(catalog.vars.items(),
                                       key=lambda kv: str(kv[1].get("name") or kv[0]).lower())]
    unreadable = [{"id": v, "error": e} for v, e in store.variables.unreadable().items()]
    shape = {"variables": [dict(v, outputs=[{k: o[k] for k in ("name", "unit", "expr")}
                                            for o in v["outputs"]]) for v in items],
             "unreadable": unreadable}
    return {"variables": items, "unreadable": unreadable, "version": version_of(shape),
            "source": source is not None}


def variable_detail(store, var_id, source, now=None):
    catalog = Catalog(store)
    doc, error = store.variables.load(var_id)
    if doc is None:
        raise StoreError({"": error})
    entry = variable_entry(store, catalog, var_id, doc, source,
                           mschema.parse_time(now) if now else mschema.now_utc())
    entry["config"] = doc
    return entry


# ---------------------------------------------------------------------- #
#  Model outputs (read-only)                                             #
# ---------------------------------------------------------------------- #
def model_output_value(catalog, model_id, name, source, *, now=None, reader=None,
                       tz=mschema.DEFAULT_TZ):
    """
    A model output's current value in the target view: the prediction made
    at ``now - h`` for now, held for 1.5 x the model's ``every`` (the
    signal's default gap). ``{"value", "reason"}``.
    """
    m = catalog.models.get(model_id)
    if m is None or not m["uid"]:
        return {"value": None, "reason": "unknown model"}
    if not m["trained"]:
        return {"value": None, "reason": "untrained"}
    ref = {"model": model_id, "uid": m["uid"], "output": name}
    info = catalog.resolve(ref)
    gap = info.get("max_gap") or mschema.format_duration(
        int(1.5 * mschema.parse_duration(m["every"])))
    leaf = dict(ref, fill="step", max_gap=gap)
    program = {"inputs": {"value": leaf}, "params": {},
               "steps": [{"name": "out", "expr": "value"}]}
    result = live.current(program, "out", source, now=now, catalog=catalog, reader=reader, tz=tz)
    if result["reason"] and result["reason"].startswith("value: "):
        result["reason"] = result["reason"][len("value: "):]
    if result["value"] is None and not m["active"]:
        result["reason"] = "not running"
    return result


def model_outputs_doc(store, source=None, now=None):
    """
    ``api/variables/model-outputs``: every model's outputs, grouped by
    model, with its state and, for trained models, the current value in the
    target view (the prediction made ``h`` ago for now).
    """
    catalog = Catalog(store)
    now = mschema.parse_time(now) if now is not None else mschema.now_utc()
    reader = None
    if source is not None:
        start, stop = live._window(now, live.LIVE_EVERY, live.LIVE_LOOKBACK)
        reader = live.LeafReader(source, start, stop, live.LIVE_EVERY)
    models = []
    for model_id, m in sorted(catalog.models.items(), key=lambda kv: kv[1]["name"].lower()):
        state = ("active" if m["active"] else "not running") if m["trained"] else "untrained"
        outputs = []
        for name in m["outputs"]:
            ref = {"model": model_id, "uid": m["uid"], "output": name}
            info = catalog.resolve(ref) if m["uid"] else {"label": name, "unit": ""}
            row = {"name": name, "text": f"model:{model_id}.{name}",
                   "label": info.get("label"),
                   "unit_display": display_unit(raw_unit(info.get("unit"))),
                   "value": None, "value_text": None, "reason": None}
            if not m["trained"]:
                row["reason"] = "untrained"
            elif source is None:
                row["reason"] = NO_SOURCE
            else:
                try:
                    result = model_output_value(catalog, model_id, name, source, now=now,
                                                reader=reader, tz=store.tz)
                    row["value"] = result["value"]
                    row["value_text"] = value_text(result["value"], info.get("unit"))
                    row["reason"] = result["reason"]
                except Exception as e:      # a dead database must not break the page
                    row["reason"] = f"could not read the data: {e}"
            outputs.append(row)
        used = catalog.used_by(model=model_id)
        models.append({"id": model_id, "name": m["name"], "uid": m["uid"],
                       "dataset": m["dataset"], "every": m["every"], "state": state,
                       "generation": m["generation"], "outputs": outputs,
                       "used_by": used})
    doc = {"models": models}
    doc["version"] = version_of(doc)
    return doc


# ---------------------------------------------------------------------- #
#  api/signals                                                           #
# ---------------------------------------------------------------------- #
def unit_groups(entries):
    from app.models.views import unit_group_label
    groups = {}
    for e in entries:
        groups.setdefault(e["group"], unit_group_label(e["group"]))
    return [{"value": k, "label": v} for k, v in sorted(groups.items(), key=lambda kv: kv[1].lower())]


def signals_doc(store, kinds=refs.KINDS):
    """``api/signals``: every signal, the source of every channel picker."""
    catalog = Catalog(store)
    entries = catalog.signals(kinds=kinds)
    return {"signals": entries, "groups": unit_groups(entries)}


# ---------------------------------------------------------------------- #
#  The form                                                              #
# ---------------------------------------------------------------------- #
def _form_args(store, body):
    mode = body.get("as") or "new"
    if mode not in FORM_MODES:
        raise StoreError({"": f"unknown form mode {mode!r}"})
    var_id = body.get("from")
    if mode != "new":
        if not var_id:
            raise StoreError({"": f"a {mode} form needs the variable it starts from"})
        doc, error = store.variables.load(var_id)
        if doc is None:
            raise StoreError({"": error})
    return mode, var_id


def form_options(store, var_id):
    catalog = Catalog(store)
    entries = catalog.signals(exclude_var=var_id)
    units = sorted({e["unit"] for e in entries if e["unit"]} | {"bool"}, key=str.lower)
    return {"signals": entries, "groups": unit_groups(entries), "units": units,
            "functions": sorted(formula.FUNCTIONS), "calendar": list(formula.CALENDAR_NAMES)}


def resolve_form(store, body, source=None, now=None):
    """
    ``POST api/variables/resolve``: ``{as: new | edit | duplicate, from,
    draft, touched, options, preview}``. Without a draft the form is
    opening: the starting draft is returned. The preview (each output's
    current value and 24 h sparkline) is computed only when the draft has
    no errors and ``preview`` is not false.
    """
    mode, var_id = _form_args(store, body)
    catalog = Catalog(store)
    draft = body.get("draft")
    touched = body.get("touched")
    opening = draft is None
    if opening:
        touched = []
        if mode == "new":
            draft = {"name": "", "inputs": [], "params": [], "outputs": [{"name": "", "expr": ""}]}
        else:
            doc = store.variables.get(var_id)
            draft = vschema.to_form({k: copy.deepcopy(v) for k, v in doc.items()
                                     if k not in ("id", "created")})
            if mode == "duplicate":
                draft["name"] = f"{draft.get('name') or var_id} (copy)"
    elif not isinstance(draft, dict):
        raise StoreError({"": "the draft must be an object"})
    if touched is not None and not isinstance(touched, list):
        raise StoreError({"": "touched must be a list of paths, or null"})
    edit_id = var_id if mode == "edit" else None
    result = vschema.resolve(draft, touched, catalog=catalog, var_id=edit_id)
    if opening and mode == "new":
        result["errors"] = {}
    result["as"] = mode
    result["from"] = var_id
    result["preview"] = None
    if not result["errors"] and body.get("preview", True):
        doc = vschema.to_document(result["resolved"])
        pid = edit_id or DRAFT_ID
        result["preview"] = {
            "outputs": output_values(catalog, pid, doc, source, now=now, tz=store.tz,
                                     docs={pid: doc}, sparkline=True)} \
            if source is not None else {"outputs": [], "reason": NO_SOURCE}
    if body.get("options"):
        result["options"] = form_options(store, var_id if mode == "edit" else None)
    return result


def save_variable(store, body, now=None):
    """
    ``POST api/variables`` (new, duplicate) and ``PUT api/variables/<id>``
    (edit): the draft as the form showed it, resolved once more with every
    value counting as chosen. Returns the saved document; raises StoreError.
    """
    mode, var_id = _form_args(store, body)
    draft = body.get("draft")
    if not isinstance(draft, dict):
        raise StoreError({"": "the draft must be an object"})
    catalog = Catalog(store)
    with store.variables.lock:
        result = vschema.resolve(draft, None, catalog=catalog,
                                 var_id=var_id if mode == "edit" else None)
        if result["errors"]:
            raise StoreError(result["errors"])
        doc = vschema.to_document(result["resolved"])
        if mode == "edit":
            old = store.variables.get(var_id)
            doc["id"] = var_id
            doc["created"] = old.get("created")
        else:
            doc["id"] = store.variables.new_id(doc["name"])
            doc["created"] = mschema.format_time(
                mschema.parse_time(now) if now else mschema.now_utc(), store.tz)
        doc.setdefault("inputs", {})
        doc.setdefault("params", {})
        return store.variables.write(doc)


def dependents(store, var_id):
    """What deleting a variable affects, as sentences for the confirmation."""
    catalog = Catalog(store)
    used = catalog.used_by(var=var_id)
    lines = []
    if used["variables"]:
        lines.append("Variables that read it become invalid until redefined: "
                     + ", ".join(used["variables"]) + ".")
    if used["datasets"]:
        lines.append("Data sets keep their frozen copy (flagged “variable deleted”): "
                     + ", ".join(used["datasets"]) + ".")
    if used["models"]:
        lines.append("Models on those data sets run on, unaffected: "
                     + ", ".join(used["models"]) + ".")
    return {"used_by": used, "lines": lines}


def delete_variable(store, var_id):
    with store.variables.lock:
        doc, error = store.variables.load(var_id)
        if doc is None and var_id not in store.variables.ids():
            raise StoreError({"": error})
        info = dependents(store, var_id)
        store.variables.delete(var_id)
    return info
