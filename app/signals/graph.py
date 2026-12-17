"""
The dependency graph (designs/variables-design.md, "Dependencies, cycles
and timing", "Variables in data sets").

- **Formulas form a DAG**: :func:`variable_cycle` finds a path from a
  variable back to itself through the inputs of variables.
- **Expansion**: :func:`expand` turns one output of a variable into a
  *frozen program*: formula inputs inlined recursively until only sensors
  and model outputs remain, and only the steps the output needs kept. A
  data set stores that program, so editing the variable never changes what
  a trained model sees.
- **The model graph is acyclic**, and a model never uses its own output:
  :func:`model_cycle` follows a model's *selected* inputs (directly, or as
  leaves of frozen programs) to the models that produce them.
- **Levels**: :func:`levels` orders due models by issued-view dependencies
  for execution (model design, "Models that use other models").

A program::

    {"inputs": {"living":  {"node": "nRF52_3", "field": "Temperature",
                            "fill": "linear", "max_gap": "60min"}, ...},
     "params": {"comfort": 21.5},
     "steps":  [{"name": "dt", "expr": "living - outside"}]}

Its value is the step named like the channel's ``output``. Inlined names
carry the alias they were bound to as a prefix (``x__dt``), so they never
collide with the outer variable's names.
"""

import copy
import hashlib
import json

import numpy as np

from app.models import schema
from app.signals import formula, refs
from app.signals.refs import kind

SEP = "__"
MAX_DEPTH = 32


class ExpandError(ValueError):
    pass


# ---------------------------------------------------------------------- #
#  Variables                                                             #
# ---------------------------------------------------------------------- #
def variable_cycle(var_id, catalog, doc=None):
    """
    A path of variable ids from ``var_id`` back to itself, or None.

    Args:
        doc (dict): ``var_id``'s document as it would be saved (the form's
            draft); the stored one otherwise.
    """
    docs = dict(catalog.vars)
    if doc is not None:
        docs[var_id] = doc

    def uses(v):
        d = docs.get(v) or {}
        return [b.get("var") for b in (d.get("inputs") or {}).values()
                if isinstance(b, dict) and kind(b) == "var"]

    stack = [(var_id, [var_id])]
    seen = set()
    while stack:
        node, path = stack.pop()
        for nxt in uses(node):
            if nxt == var_id:
                return path + [var_id]
            if nxt in seen or nxt not in docs:
                continue
            seen.add(nxt)
            stack.append((nxt, path + [nxt]))
    return None


def needed_steps(outputs, name):
    """The outputs ``name`` needs (itself last), in their order."""
    by_name = {o.get("name"): o for o in outputs if isinstance(o, dict)}
    order = [o.get("name") for o in outputs if isinstance(o, dict)]
    if name not in by_name:
        return []
    keep, todo = set(), [name]
    while todo:
        n = todo.pop()
        if n in keep:
            continue
        keep.add(n)
        try:
            used = formula.parse(by_name[n].get("expr") or "").names
        except formula.FormulaError:
            continue
        pos = order.index(n)
        todo.extend(u for u in used if u in by_name and order.index(u) < pos)
    return [o for o in outputs if isinstance(o, dict) and o.get("name") in keep]


def expand(ref, catalog, docs=None):
    """
    The frozen program of a formula variable's output.

    Args:
        ref (dict): ``{"var", "output"}``.
        docs (dict): variable documents to use instead of the stored ones
            (the form's draft).

    Raises:
        ExpandError: a missing variable or output, a broken expression, a
            cycle, an input that does not resolve.
    """
    docs = dict(catalog.vars, **(docs or {}))
    program = {"inputs": {}, "params": {}, "steps": []}
    _expand(ref["var"], ref["output"], "", program, docs, catalog, [ref["var"]])
    return program


def _expand(var_id, output, prefix, program, docs, catalog, path):
    if len(path) > MAX_DEPTH:
        raise ExpandError("variables nested too deeply")
    doc = docs.get(var_id)
    if doc is None:
        raise ExpandError(f"variable {var_id} deleted" if var_id not in catalog.variables.ids()
                          else f"variable {var_id} cannot be read")
    outputs = [o for o in doc.get("outputs") or () if isinstance(o, dict)]
    steps = needed_steps(outputs, output)
    if not steps:
        raise ExpandError(f"variable {var_id} has no output {output!r}")
    inputs = doc.get("inputs") or {}
    params = doc.get("params") or {}
    local = set(inputs) | set(params) | {o.get("name") for o in outputs}
    used = set()
    parsed = []
    for step in steps:
        try:
            f = formula.parse(step.get("expr") or "")
        except formula.FormulaError as e:
            raise ExpandError(f"{var_id}.{step.get('name')}: {e}")
        parsed.append((step, f))
        used.update(f.names)
    mapping = {n: prefix + n for n in local} if prefix else {}
    for alias in [a for a in inputs if a in used]:
        binding = inputs[alias]
        problem = refs.shape_errors(binding)
        if problem:
            raise ExpandError(f"{var_id}: input {alias}: {problem}")
        if kind(binding) == "var":
            inner = binding["var"]
            if inner in path:
                raise ExpandError("cycle: " + " → ".join(f"var:{v}" for v in path + [inner]))
            inner_prefix = f"{prefix}{alias}{SEP}"
            _expand(inner, binding["output"], inner_prefix, program, docs, catalog, path + [inner])
            program["steps"].append({"name": prefix + alias,
                                     "expr": inner_prefix + binding["output"]})
            continue
        info = catalog.resolve(binding)
        if info["error"]:
            raise ExpandError(f"{var_id}: input {alias}: {info['error']}")
        leaf = refs.ref_of(binding)
        leaf["fill"] = info["fill"]
        leaf["max_gap"] = binding.get("max_gap") or info["max_gap"]
        try:
            leaf["max_gap"] = schema.canonical_duration(leaf["max_gap"])
        except ValueError as e:
            raise ExpandError(f"{var_id}: input {alias}: max_gap: {e}")
        program["inputs"][prefix + alias] = leaf
    for name in [p for p in params if p in used]:
        program["params"][prefix + name] = params[name]
    for step, f in parsed:
        expr = formula.rename(f.text, mapping) if mapping else f.text
        program["steps"].append({"name": prefix + step["name"], "expr": expr})


def program_hash(program):
    """
    The formula a program computes: its steps, parameters and leaf
    references. Leaf ``fill`` and ``max_gap`` are left out: they are the
    data set's own settings, not the variable's formula.
    """
    shape = {"inputs": {a: refs.ref_of(leaf) for a, leaf in (program.get("inputs") or {}).items()},
             "params": program.get("params") or {}, "steps": program.get("steps") or []}
    text = json.dumps(shape, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def program_errors(program, output, path="program"):
    """A frozen program's shape, checked as the data set validator needs it."""
    errors = {}
    if not isinstance(program, dict):
        return {path: "must be an object"}
    inputs = program.get("inputs")
    if not isinstance(inputs, dict):
        errors[f"{path}.inputs"] = "must be an object"
        inputs = {}
    known = set()
    for alias, leaf in inputs.items():
        p = f"{path}.inputs.{alias}"
        if not refs.is_alias(alias):
            errors[p] = "not a valid name"
        k = kind(leaf)
        if k not in ("sensor", "model"):
            errors[p] = "a program's inputs are sensors or model outputs"
            continue
        problem = refs.shape_errors(leaf)
        if problem:
            errors[p] = problem
        if leaf.get("fill") not in schema.FILLS:
            errors[f"{p}.fill"] = f"must be one of {', '.join(schema.FILLS)}"
        try:
            if schema.parse_duration(leaf.get("max_gap")) <= 0:
                errors[f"{p}.max_gap"] = "must be longer than 0"
        except ValueError as e:
            errors[f"{p}.max_gap"] = str(e)
        known.add(alias)
    params = program.get("params")
    if not isinstance(params, dict):
        errors[f"{path}.params"] = "must be an object"
        params = {}
    for name, value in params.items():
        if not formula.is_number(value):
            errors[f"{path}.params.{name}"] = "must be a number"
        known.add(name)
    steps = program.get("steps")
    if not isinstance(steps, list) or not steps:
        errors[f"{path}.steps"] = "at least one step is required"
        steps = []
    for i, step in enumerate(steps):
        p = f"{path}.steps.{i}"
        if not isinstance(step, dict) or not refs.is_alias(step.get("name")):
            errors[p] = "each step needs a name and an expr"
            continue
        try:
            f = formula.parse(step.get("expr"))
            unknown = [n for n in f.names if n not in known and n not in formula.CALENDAR_NAMES]
            if unknown:
                errors[f"{p}.expr"] = f"unknown name {unknown[0]!r}"
        except formula.FormulaError as e:
            errors[f"{p}.expr"] = str(e)
        known.add(step["name"])
    if steps and output not in {s.get("name") for s in steps if isinstance(s, dict)}:
        errors[f"{path}.steps"] = f"no step computes the output {output!r}"
    return errors


def leaf_key(leaf):
    return refs.text(leaf)


def evaluate_program(program, output, leaves, times=None, tz=schema.DEFAULT_TZ, n=None):
    """
    A program's value.

    Args:
        leaves (dict): ``{alias: ndarray}`` (NaN where invalid).
        times: the grid (for calendar names), UTC.

    Returns:
        ndarray.
    """
    env = dict(leaves)
    env.update({k: float(v) for k, v in (program.get("params") or {}).items()})
    steps = program.get("steps") or []
    if times is not None and any(c in (s.get("expr") or "") for s in steps
                                 for c in formula.CALENDAR_NAMES):
        env.update(formula.calendar_values(times, tz))
    if n is None:
        n = len(times) if times is not None else None
    for step in steps:
        env[step["name"]] = formula.evaluate(step["expr"], env, n=n)
    return env[output]


# ---------------------------------------------------------------------- #
#  Models                                                                #
# ---------------------------------------------------------------------- #
def model_inputs(model_cfg, ds_cfg, catalog):
    """
    The producers a model's *selected* inputs read: ``[(producer id, view,
    via text)]``, directly or as leaves of frozen programs. Only references
    that resolve (id and uid) count.
    """
    if ds_cfg is None:
        return []
    selection, _ = schema.resolve_inputs(model_cfg.get("inputs"), ds_cfg)
    chosen = set(selection["channels"])
    out = []
    for ch in schema.input_channels(ds_cfg):
        try:
            key = schema.channel_key(ch)
        except (KeyError, ValueError):
            continue
        if key not in chosen:
            continue
        candidates = [ch] if kind(ch) == "model" else []
        program = ch.get("program") if isinstance(ch.get("program"), dict) else {}
        candidates += [leaf for leaf in (program.get("inputs") or {}).values()
                       if isinstance(leaf, dict) and kind(leaf) == "model"]
        for ref in candidates:
            m = catalog.model_by_ref(ref)
            if m is not None:
                out.append((ref["model"], refs.view(ref), key))
    return out


def model_cycle(model_id, catalog, model_cfg=None, ds_cfg=None):
    """
    The path by which a model would use its own output, or None.

    Args:
        model_cfg, ds_cfg: the model as it would be saved (the form's
            draft) and its data set; the stored ones otherwise.

    Returns:
        list | None: ``[model, via channel, model, via channel, ..., model]``.
    """
    def edges(mid):
        if mid == model_id and model_cfg is not None:
            cfg, ds = model_cfg, ds_cfg
        else:
            m = catalog.models.get(mid)
            if m is None:
                return []
            cfg, ds = m["cfg"], m["dataset_cfg"]
        return model_inputs(cfg, ds, catalog)

    stack = [(model_id, [model_id])]
    seen = set()
    while stack:
        node, path = stack.pop()
        for producer, _, via in edges(node):
            if producer == model_id:
                return path + [via, model_id]
            if producer in seen:
                continue
            seen.add(producer)
            stack.append((producer, path + [via, producer]))
    return None


def cycle_text(path):
    return " → ".join(path)


def levels(model_ids, catalog):
    """
    Due models in execution levels: level 0 uses no due model's *issued*
    output, level 1 only level-0 outputs, and so on.

    Returns:
        list: lists of model ids. Models caught in a cycle (which resolve
        and activation refuse) are put in a last level.
    """
    due = set(model_ids)
    deps = {}
    for mid in due:
        m = catalog.models.get(mid)
        uses = model_inputs(m["cfg"], m["dataset_cfg"], catalog) if m else []
        deps[mid] = {p for p, v, _ in uses if v == "issued" and p in due and p != mid}
    out, placed = [], set()
    while len(placed) < len(due):
        level = sorted(m for m in due - placed if deps[m] <= placed)
        if not level:
            out.append(sorted(due - placed))
            break
        out.append(level)
        placed.update(level)
    return out


def copy_program(program):
    return copy.deepcopy(program)


def leaf_values_shape(leaves, n):
    return {k: (np.full(n, np.nan) if v is None else v) for k, v in leaves.items()}
