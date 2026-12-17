"""
Formula variable documents: validation and the form's ``resolve``
(designs/variables-design.md, "Formula variables", "The Variables tab").

The file form is::

    {"id", "name", "created",
     "inputs":  {alias: {<reference>, "max_gap"?}},
     "params":  {name: number},
     "outputs": [{"name", "expr", "unit"?}]}

The form sends ``inputs`` and ``params`` as lists
(``[{"alias", <reference>, "max_gap"}]``, ``[{"name", "value"}]``), so a
row keeps its place while its name is typed; errors then name the row
(``inputs.2.alias``). :func:`to_document` turns that into the file form.
Both forms are accepted everywhere.
"""

import copy

from app.models import schema as mschema
from app.signals import formula, graph, refs
from app.signals.refs import kind


def _rows(part, key_name):
    """``(rows, as_list)``: a list or dict part as ``[(key, value, path)]``."""
    if isinstance(part, list):
        out = []
        for i, row in enumerate(part):
            row = row if isinstance(row, dict) else {}
            out.append((row.get(key_name), row, f"{i}"))
        return out, True
    if isinstance(part, dict):
        return [(k, v, k) for k, v in part.items()], False
    return [], isinstance(part, list)


def to_document(draft):
    """The form's draft (lists) -> the file form (dicts)."""
    d = copy.deepcopy(draft or {})
    if isinstance(d.get("inputs"), list):
        inputs = {}
        for row in d["inputs"]:
            if not isinstance(row, dict) or not row.get("alias"):
                continue
            binding = refs.ref_of(row)
            if row.get("max_gap"):
                binding["max_gap"] = row["max_gap"]
            inputs[row["alias"]] = binding
        d["inputs"] = inputs
    if isinstance(d.get("params"), list):
        d["params"] = {row["name"]: row.get("value") for row in d["params"]
                       if isinstance(row, dict) and row.get("name")}
    if isinstance(d.get("outputs"), list):
        outputs = []
        for o in d["outputs"]:
            if not isinstance(o, dict):
                continue
            item = {"name": o.get("name"), "expr": o.get("expr")}
            if o.get("unit"):
                item["unit"] = o["unit"]
            outputs.append(item)
        d["outputs"] = outputs
    return d


def to_form(doc):
    """The file form -> the form's lists."""
    d = copy.deepcopy(doc or {})
    if isinstance(d.get("inputs"), dict):
        d["inputs"] = [dict(alias=a, **(b if isinstance(b, dict) else {}))
                       for a, b in d["inputs"].items()]
    if isinstance(d.get("params"), dict):
        d["params"] = [{"name": k, "value": v} for k, v in d["params"].items()]
    return d


def suggest_alias(binding, taken):
    """A short name for a picked signal: its field, its output's name, or
    "forecast"; made unique with a number."""
    k = kind(binding)
    if k == "sensor":
        base = binding.get("field") or "x"
    elif k == "var":
        base = binding.get("output") or "x"
    else:
        base = "forecast"
    base = "".join(c if c.isalnum() else "_" for c in str(base)).strip("_").lower() or "x"
    if base[0].isdigit():
        base = "x_" + base
    if base in formula.RESERVED:
        base += "_in"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def _suggest_aliases(rows, touched, catalog):
    """Rows with a signal but no alias (one just picked) get a suggestion,
    unless the user has typed in the alias field."""
    taken = {r.get("alias") for r in rows if isinstance(r, dict) and r.get("alias")}
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("alias") or f"inputs.{i}.alias" in touched:
            continue
        if kind(row) is None or refs.shape_errors(row):
            continue
        row["alias"] = suggest_alias(row, taken)
        taken.add(row["alias"])


def resolve(draft, touched=None, *, catalog, var_id=None):
    """
    Check a variable draft (either form) and fill what can be filled.

    Args:
        touched (list | None): paths the user set. An output's ``unit`` that
            was not touched and is empty becomes ``bool`` when the
            expression is a comparison (or ``and``/``or``/``not``).
            ``None``: every value present counts as chosen (saving).
        var_id (str | None): the variable being edited, for the cycle check.

    Returns:
        dict: ``{"resolved", "errors", "hints", "uses"}``. ``uses``: the
        references the inputs bind, with their labels.
    """
    d = copy.deepcopy(draft or {})
    touched_set = None if touched is None else set(touched)
    errors, hints = {}, {}
    d["name"] = str(d.get("name") or "").strip()
    if not d["name"]:
        errors["name"] = "a name is required"

    # Inputs
    names = {}
    input_rows, inputs_list = _rows(d.get("inputs") if d.get("inputs") is not None else [], "alias")
    if d.get("inputs") is not None and not isinstance(d.get("inputs"), (list, dict)):
        errors["inputs"] = "must be a list or an object"
    uses = []
    if inputs_list and touched_set is not None:
        _suggest_aliases(d["inputs"], touched_set, catalog)
        input_rows, _ = _rows(d["inputs"], "alias")
    for alias, binding, key in input_rows:
        p = f"inputs.{key}"
        alias_path = f"{p}.alias" if inputs_list else p
        if not refs.is_alias(alias):
            errors[alias_path] = "a name: letters, digits and _, not starting with a digit"
        elif alias in formula.RESERVED:
            errors[alias_path] = f"{alias!r} is a built-in name"
        elif alias in names:
            errors[alias_path] = f"{alias!r} is used twice"
        else:
            names[alias] = "input"
        if not isinstance(binding, dict) or kind(binding) is None:
            errors[p] = "choose a signal"
            continue
        if binding.get("max_gap") not in (None, ""):
            try:
                seconds = mschema.parse_duration(binding["max_gap"])
                if seconds <= 0:
                    raise ValueError("must be longer than 0")
                binding["max_gap"] = mschema.format_duration(seconds)
            except ValueError as e:
                errors[f"{p}.max_gap"] = str(e)
        elif "max_gap" in binding:
            binding.pop("max_gap")
        if kind(binding) == "var" and var_id and binding.get("var") == var_id:
            errors[p] = "a variable cannot read itself"
            continue
        info = catalog.resolve(binding)
        if info["error"]:
            errors[p] = info["error"]
        uses.append({"alias": alias, "ref": refs.ref_of(binding), "text": info["text"],
                     "label": info["label"], "default_max_gap": info["max_gap"],
                     "error": info["error"]})

    # Params
    param_rows, params_list = _rows(d.get("params") if d.get("params") is not None else [], "name")
    for name, value, key in param_rows:
        p = f"params.{key}"
        name_path = f"{p}.name" if params_list else p
        if params_list:
            value = value.get("value")
        if not refs.is_alias(name):
            errors[name_path] = "a name: letters, digits and _, not starting with a digit"
        elif name in formula.RESERVED:
            errors[name_path] = f"{name!r} is a built-in name"
        elif name in names:
            errors[name_path] = f"{name!r} is used twice"
        else:
            names[name] = "param"
        value_path = f"{p}.value" if params_list else p
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                pass
        if not formula.is_number(value):
            errors[value_path] = "a number"
        elif params_list:
            d["params"][int(key)]["value"] = value
        else:
            d["params"][key] = value

    # Outputs
    outputs = d.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        errors["outputs"] = "at least one output is required"
        outputs = outputs if isinstance(outputs, list) else []
    used = set()
    defined = set()
    for i, o in enumerate(outputs):
        p = f"outputs.{i}"
        if not isinstance(o, dict):
            errors[p] = "must be an object"
            continue
        name = o.get("name")
        if not refs.is_alias(name):
            errors[f"{p}.name"] = "a name: letters, digits and _, not starting with a digit"
        elif name in formula.RESERVED:
            errors[f"{p}.name"] = f"{name!r} is a built-in name"
        elif name in names:
            errors[f"{p}.name"] = f"{name!r} is used twice"
        try:
            f = formula.parse(o.get("expr") or "")
        except formula.FormulaError as e:
            errors[f"{p}.expr"] = str(e)
            f = None
        if f is not None:
            later = {x.get("name") for x in outputs[i:] if isinstance(x, dict)}
            for n in f.names:
                if n in names or n in defined or n in formula.CALENDAR_NAMES:
                    used.add(n)
                    continue
                if n in later:
                    errors[f"{p}.expr"] = (f"{n!r} is defined {'here' if n == name else 'below'}: "
                                           "an output can only use the outputs above it")
                else:
                    errors[f"{p}.expr"] = f"unknown name {n!r}"
                break
            if f.top == "comparison" and not o.get("unit"):
                if touched_set is not None and f"{p}.unit" not in touched_set:
                    o["unit"] = "bool"
                hints.setdefault(f"{p}.unit", "a yes/no value (1 or 0): unit bool")
        if refs.is_alias(name) and name not in names:
            names[name] = "output"
            defined.add(name)
        unit = o.get("unit")
        if unit is not None and not isinstance(unit, str):
            errors[f"{p}.unit"] = "must be text"
        if unit == "":
            o.pop("unit")

    for alias, _, key in input_rows:
        if refs.is_alias(alias) and alias not in used and f"inputs.{key}" not in errors:
            hints.setdefault(f"inputs.{key}", f"{alias} is not used by any output")
    for name, _, key in param_rows:
        if refs.is_alias(name) and name not in used:
            hints.setdefault(f"params.{key}", f"{name} is not used by any output")

    # Cycles (through other variables)
    if var_id and not any(k.startswith("inputs") for k in errors):
        path = graph.variable_cycle(var_id, catalog, to_document(d))
        if path:
            first = path[1]
            key = next((key for alias, b, key in input_rows
                        if isinstance(b, dict) and b.get("var") == first), None)
            errors[f"inputs.{key}" if key is not None else "inputs"] = \
                "cycle: " + " → ".join(f"var:{v}" for v in path)

    return {"resolved": d, "errors": errors, "hints": hints, "uses": uses}


def validate(doc, catalog, var_id=None):
    """A stored document's errors (the file form), as resolve sees them."""
    if not isinstance(doc, dict):
        return {"": "must be a JSON object"}
    result = resolve(doc, None, catalog=catalog, var_id=var_id or doc.get("id"))
    errors = result["errors"]
    if var_id and doc.get("id") != var_id:
        errors["id"] = f"the file is {var_id}.json but its id is {doc.get('id')!r}"
    return errors
