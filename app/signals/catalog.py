"""
Every signal of the three kinds, and who uses what (designs/variables-design.md,
"Signal references", "Model outputs", "Editing, deleting, dependencies").

    sensors           devices.json (the model store's channel catalog)
    formula variables config/variables/<id>.json
    model outputs     model configs + their data sets (targets x horizons)
                      + meta.json; the catalog stores nothing for them, so it
                      can never get out of step with the Models tab

A :class:`Catalog` reads the files once and is meant to live for one
request (or one job): build a new one for the next.
"""

import json

from app.models import schema
from app.models.store import read_json
from app.signals import refs
from app.signals.refs import kind

GROUP_LABELS = {"sensor": "Sensors", "var": "Variables", "model": "Model outputs"}
SENSOR_MAX_GAP = "60min"
MODEL_GAP_FACTOR = 1.5


def display_unit(unit):
    from app.automation.schema import display_unit as show
    return show(unit) if unit else ""


def raw_unit(unit):
    """
    A unit as devices.json writes it: "°C" -> "C", so a variable in °C is
    grouped with the temperature sensors. Units devices.json does not know
    stay as they are.
    """
    from app.automation.schema import UNIT_DISPLAY
    if not unit:
        return ""
    for raw, shown in UNIT_DISPLAY.items():
        if shown and shown == unit and raw != "%RH":
            return raw
    return unit


def unit_kind(unit):
    from app.devices.fields import field_kind
    return field_kind(raw_unit(unit)) if unit else "number"


class Catalog:
    """
    Args:
        store (ModelStore): the Models files (and, through it, the variables).
    """

    def __init__(self, store):
        self.store = store
        self.variables = store.variables
        self._vars = None
        self._models = None

    # ------------------------------------------------------------------ #
    #  Reading                                                           #
    # ------------------------------------------------------------------ #
    @property
    def sensors(self):
        """``{node: {field: {"unit", "kind", "fill", "scale"}}}``."""
        return self.store.catalog

    @property
    def vars(self):
        """``{id: doc}`` of every readable variable file."""
        if self._vars is None:
            self._vars = self.variables.all()
        return self._vars

    def invalidate(self):
        self._vars = None
        self._models = None

    @property
    def models(self):
        """
        ``{id: {"cfg", "uid", "dataset", "outputs": [names], "trained",
        "generation", "active", "every"}}`` for every readable model config.
        """
        if self._models is None:
            from app.models.registry import MODELS
            out = {}
            for model_id in self.store.model_ids():
                try:
                    cfg = read_json(self.store.model_path(model_id)) or {}
                except (json.JSONDecodeError, OSError):
                    continue
                ds_cfg, ds_errors = self.store.load_dataset(cfg.get("dataset") or "")
                outputs = []
                if ds_cfg is not None:
                    spec = MODELS.get(cfg.get("model"))
                    std = bool((cfg.get("options") or {}).get("predict_std")) and \
                        spec is not None and "std" in spec.capabilities
                    hz = []
                    for h in ds_cfg.get("horizons") or ():
                        try:
                            hz.append(schema.parse_duration(h))
                        except ValueError:
                            pass
                    for ch in schema.target_channels(ds_cfg):
                        try:
                            key = schema.channel_key(ch)
                        except (KeyError, ValueError):
                            continue
                        for h in sorted(hz):
                            outputs.append(refs.output_name(key, h))
                            if std:
                                outputs.append(refs.output_name(key, h, std=True))
                artifact = self.store.artifact_path(model_id) is not None
                meta = self.store.meta(model_id) if artifact else None
                out[model_id] = {
                    "cfg": dict(cfg, id=model_id),
                    "uid": cfg.get("uid"),
                    "name": cfg.get("name") or model_id,
                    "dataset": cfg.get("dataset"),
                    "dataset_cfg": ds_cfg,
                    "outputs": outputs,
                    "trained": meta is not None,
                    "generation": int((meta or {}).get("generation") or 0),
                    "active": bool(cfg.get("active")),
                    "every": cfg.get("every") or schema.DEFAULTS["every"],
                }
            self._models = out
        return self._models

    def model_by_ref(self, ref):
        """The model a reference names, if its id *and* uid match."""
        m = self.models.get((ref or {}).get("model"))
        if m is None or not m["uid"] or m["uid"] != (ref or {}).get("uid"):
            return None
        return m

    # ------------------------------------------------------------------ #
    #  One signal                                                        #
    # ------------------------------------------------------------------ #
    def resolve(self, ref):
        """
        What a reference points to.

        Returns:
            dict: ``kind``, ``text``, ``label``, ``unit`` (as written),
            ``group`` (the unit as devices.json writes it, what pickers and
            plots group by), ``fill``, ``max_gap`` and ``scale`` defaults,
            and ``error`` (None, or why the reference does not resolve:
            an unknown sensor, a deleted variable or model ...).
        """
        k = kind(ref)
        problem = refs.shape_errors(ref)
        out = {"kind": k, "ref": refs.ref_of(ref) if k else None, "error": problem,
               "text": None, "label": None, "unit": "", "group": "",
               "fill": None, "max_gap": None, "scale": True}
        if problem:
            return out
        out["text"] = refs.text(ref)
        if k == "sensor":
            info = (self.sensors.get(ref["node"]) or {}).get(ref["field"])
            out["label"] = self.sensor_label(ref["node"], ref["field"])
            if ref["node"] not in self.sensors and ref["node"] not in self.store.device_config:
                out["error"] = f"unknown device {ref['node']!r}"
            elif info is None:
                out["error"] = f"{ref['node']} has no numeric field {ref['field']!r}"
            else:
                out.update(unit=info.get("unit") or "", group=info.get("unit") or "",
                           fill=info["fill"], max_gap=SENSOR_MAX_GAP, scale=info["scale"])
            return out
        if k == "var":
            doc = self.vars.get(ref["var"])
            if doc is None:
                out["label"] = out["text"]
                out["error"] = f"variable {ref['var']} deleted" \
                    if ref["var"] not in self.variables.ids() else \
                    f"variable {ref['var']} cannot be read: {self.variables.load(ref['var'])[1]}"
                return out
            output = next((o for o in doc.get("outputs") or ()
                           if isinstance(o, dict) and o.get("name") == ref["output"]), None)
            out["label"] = f"{doc.get('name') or ref['var']} · {ref['output']}"
            if output is None:
                out["error"] = f"variable {ref['var']} has no output {ref['output']!r}"
                return out
            unit = output.get("unit") or ""
            out.update(unit=unit, group=raw_unit(unit), scale=unit_kind(unit) == "number")
            return out
        # model output
        m = self.models.get(ref["model"])
        horizon_text = ""
        try:
            target, horizon, std = refs.parse_output(ref["output"])
            horizon_text = f" +{schema.format_duration(horizon)}" + (" ± (std)" if std else "")
        except ValueError:
            target, std = None, False
        issued = " (issued)" if refs.view(ref) == "issued" else ""
        if m is None or m["uid"] != ref.get("uid"):
            out["label"] = f"{ref['model']} · {target or ref['output']}{horizon_text}{issued}"
            out["error"] = f"model {ref['model']} deleted"
            return out
        target_info = self.resolve(refs.parse_text(target)) if target else {}
        out["label"] = f"{m['name']} · {target_info.get('label') or target}{horizon_text}{issued}"
        if ref["output"] not in m["outputs"]:
            out["error"] = f"model {ref['model']} has no output {ref['output']!r}"
            return out
        every = schema.parse_duration(m["every"])
        out.update(unit=target_info.get("unit") or "", group=target_info.get("group") or "",
                   fill="step", scale=bool(target_info.get("scale", True)),
                   max_gap=schema.format_duration(int(round(MODEL_GAP_FACTOR * every))),
                   every=m["every"], horizon=horizon)
        return out

    def sensor_label(self, node, field):
        name = (self.store.device_config.get(node) or {}).get("name", node)
        return f"{name} · {field}"

    def label(self, ref):
        return self.resolve(ref).get("label") or refs.text(ref)

    # ------------------------------------------------------------------ #
    #  Every signal, for the pickers                                     #
    # ------------------------------------------------------------------ #
    def signals(self, *, kinds=refs.KINDS, views=refs.VIEWS, exclude_var=None):
        """
        Every signal of the given kinds: ``{"ref", "text", "kind",
        "kind_label", "label", "unit", "unit_display", "group", "fill",
        "max_gap", "scale", "state"}``, sensors first, then variables, then
        model outputs (both views). ``exclude_var``: leave out this
        variable's own outputs (a variable cannot read itself).
        """
        out = []
        if "sensor" in kinds:
            for node, fields in self.sensors.items():
                for field in fields:
                    out.append(self._entry({"node": node, "field": field}))
        if "var" in kinds:
            for var_id, doc in sorted(self.vars.items()):
                if var_id == exclude_var:
                    continue
                for o in doc.get("outputs") or ():
                    if isinstance(o, dict) and o.get("name"):
                        out.append(self._entry({"var": var_id, "output": o["name"]}))
        if "model" in kinds:
            for model_id, m in sorted(self.models.items()):
                if not m["uid"]:
                    continue
                for name in m["outputs"]:
                    for v in views:
                        ref = {"model": model_id, "uid": m["uid"], "output": name}
                        if v == "issued":
                            ref["view"] = "issued"
                        entry = self._entry(ref)
                        entry["state"] = ("active" if m["active"] else "not running") \
                            if m["trained"] else "untrained"
                        out.append(entry)
        return out

    def _entry(self, ref):
        r = self.resolve(ref)
        k = kind(ref)
        return {"ref": refs.ref_of(ref), "text": r["text"], "kind": k,
                "kind_label": GROUP_LABELS[k], "label": r["label"], "unit": r["unit"],
                "unit_display": display_unit(raw_unit(r["unit"])) or (
                    "" if raw_unit(r["unit"]) in ("bool", "onoff") else r["unit"]),
                "group": r["group"], "fill": r["fill"], "max_gap": r["max_gap"],
                "scale": r["scale"], "error": r["error"]}

    # ------------------------------------------------------------------ #
    #  Who uses what                                                     #
    # ------------------------------------------------------------------ #
    def variable_inputs(self, doc):
        """The references a variable's inputs bind (valid shapes only)."""
        out = []
        for binding in (doc.get("inputs") or {}).values():
            if isinstance(binding, dict) and kind(binding) and not refs.shape_errors(binding):
                out.append(refs.ref_of(binding))
        return out

    def dataset_refs(self, ds_cfg):
        """
        Every signal a data set reads: its channels and the leaves of their
        frozen programs, as ``[(ref, where)]`` with ``where`` "channel" or
        "program".
        """
        out = []
        for ch in (ds_cfg or {}).get("channels") or ():
            if not isinstance(ch, dict) or not kind(ch):
                continue
            out.append((refs.ref_of(ch), "channel"))
            program = ch.get("program") if isinstance(ch.get("program"), dict) else {}
            for leaf in (program.get("inputs") or {}).values():
                if isinstance(leaf, dict) and kind(leaf):
                    out.append((refs.ref_of(leaf), "program"))
        return out

    def used_by(self, *, var=None, model=None):
        """
        Who uses a variable (any of its outputs) or a model's outputs:
        ``{"variables": [ids], "datasets": [ids], "models": [ids of models
        on those data sets]}``. A model is matched with its uid.
        """
        def matches(ref):
            if var is not None:
                return kind(ref) == "var" and ref.get("var") == var
            m = self.models.get(model)
            return (kind(ref) == "model" and ref.get("model") == model
                    and m is not None and ref.get("uid") == m["uid"])

        variables = sorted(v for v, doc in self.vars.items()
                           if v != var and any(matches(r) for r in self.variable_inputs(doc)))
        datasets = []
        for ds_id in self.store.dataset_ids():
            cfg, _ = self.store.load_dataset(ds_id)
            if cfg is None:
                continue
            if any(matches(r) for r, where in self.dataset_refs(cfg)
                   if where == "channel" or kind(r) == "model"):
                datasets.append(ds_id)
        models = sorted(mid for mid, m in self.models.items()
                        if m["dataset"] in datasets and mid != model)
        return {"variables": variables, "datasets": datasets, "models": models}
