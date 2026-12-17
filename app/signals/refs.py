"""
Signal references (designs/variables-design.md, "Signal references").

One JSON form per kind::

    {"node": "nRF52_3", "field": "Temperature"}                  a sensor field
    {"var": "living_dt", "output": "dt"}                         a formula variable's output
    {"model": "living_gbm", "uid": "a41c07e95b2d",
     "output": "nRF52_3.Temperature+1h"}                         a model output (target view)
    {..., "view": "issued"}                                      the same, issued view

and one text form, used in column names, labels and the API::

    nRF52_3.Temperature
    var:living_dt.dt
    model:living_gbm.nRF52_3.Temperature+1h
    model:living_gbm.nRF52_3.Temperature+1h[issued]

The text form never carries a model's ``uid``: two references that differ
only in it have the same text, so code that must tell them apart (the port
check, the stranded flag) compares whole references with :func:`same`.

A model output is named ``<target channel>+<horizon>``, with ``.std`` for
the standard error a model may write. Both come from the model's data set
(targets x horizons) and its options.
"""

import re

from app.models.schema import format_duration, parse_duration

KINDS = ("sensor", "var", "model")
VIEWS = ("target", "issued")
REF_KEYS = ("node", "field", "var", "output", "model", "uid", "view")
STD_SUFFIX = ".std"

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def kind(ref):
    """``"sensor"``, ``"var"``, ``"model"``, or None for anything else."""
    if not isinstance(ref, dict):
        return None
    if ref.get("model") is not None:
        return "model"
    if ref.get("var") is not None:
        return "var"
    if ref.get("node") is not None or ref.get("field") is not None:
        return "sensor"
    return None


def ref_of(doc):
    """
    Only the reference part of a channel or an input binding (no role, fill,
    max_gap, program ...), in a fixed key order. The issued view is kept;
    the target view (the default) is left out.
    """
    k = kind(doc)
    if k == "sensor":
        return {"node": doc.get("node"), "field": doc.get("field")}
    if k == "var":
        return {"var": doc.get("var"), "output": doc.get("output")}
    if k == "model":
        out = {"model": doc.get("model"), "uid": doc.get("uid"), "output": doc.get("output")}
        if doc.get("view", "target") != "target":
            out["view"] = doc.get("view")
        return out
    return {}


def view(ref):
    return (ref or {}).get("view") or "target"


def text(ref):
    """The text form. Raises ValueError for something that is not a reference."""
    k = kind(ref)
    if k == "sensor":
        return f"{ref.get('node')}.{ref.get('field')}"
    if k == "var":
        return f"var:{ref.get('var')}.{ref.get('output')}"
    if k == "model":
        out = f"model:{ref.get('model')}.{ref.get('output')}"
        return out + "[issued]" if view(ref) == "issued" else out
    raise ValueError(f"not a signal reference: {ref!r}")


def parse_text(value):
    """
    Text form -> reference (without a model's ``uid``, which only the
    catalog knows). Raises ValueError.
    """
    value = str(value or "").strip()
    if value.startswith("var:"):
        body = value[4:]
        var, dot, output = body.partition(".")
        if not dot or not var or not output:
            raise ValueError(f"{value!r}: expected var:<id>.<output>")
        return {"var": var, "output": output}
    if value.startswith("model:"):
        body = value[6:]
        issued = body.endswith("[issued]")
        if issued:
            body = body[:-len("[issued]")]
        model, dot, output = body.partition(".")
        if not dot or not model or not output:
            raise ValueError(f"{value!r}: expected model:<id>.<output>")
        out = {"model": model, "output": output}
        if issued:
            out["view"] = "issued"
        return out
    node, dot, field = value.partition(".")
    if not dot or not node or not field:
        raise ValueError(f"{value!r}: expected <node>.<field>, var:<id>.<output> "
                         f"or model:<id>.<output>")
    return {"node": node, "field": field}


def same(a, b):
    """Whole references equal (a model's ``uid`` and the view included)."""
    return kind(a) is not None and ref_of(a) == ref_of(b)


def shape_errors(ref):
    """What is wrong with a reference's shape (not whether it exists)."""
    k = kind(ref)
    if k is None:
        return "not a signal: give node and field, var and output, or model, uid and output"
    if k == "sensor":
        if not ref.get("node") or not ref.get("field"):
            return "node and field are required"
    elif k == "var":
        if not ref.get("var") or not ref.get("output"):
            return "var and output are required"
    else:
        if not ref.get("model") or not ref.get("output"):
            return "model and output are required"
        if not ref.get("uid"):
            return "uid is required (the model's identity)"
        if view(ref) not in VIEWS:
            return f"view must be one of {', '.join(VIEWS)}"
        try:
            parse_output(ref["output"])
        except ValueError as e:
            return str(e)
    return None


# ---------------------------------------------------------------------- #
#  Model outputs                                                         #
# ---------------------------------------------------------------------- #
def output_name(target_key, horizon_seconds, std=False):
    """'nRF52_3.Temperature', 3600 -> 'nRF52_3.Temperature+1h'."""
    return f"{target_key}+{format_duration(horizon_seconds)}" + (STD_SUFFIX if std else "")


def parse_output(name):
    """
    'nRF52_3.Temperature+1h.std' -> ('nRF52_3.Temperature', 3600, True).
    Raises ValueError.
    """
    name = str(name or "")
    std = name.endswith(STD_SUFFIX)
    if std:
        name = name[:-len(STD_SUFFIX)]
    key, plus, horizon = name.rpartition("+")
    if not plus or not key:
        raise ValueError(f"{name!r} is not a model output (<target channel>+<horizon>)")
    try:
        seconds = parse_duration(horizon)
    except ValueError:
        raise ValueError(f"{name!r}: {horizon!r} is not a horizon")
    return key, seconds, std


def output_field(name):
    """The field a model output is written to in ``<prefix>_models``:
    the target channel's key, with ``_std`` for a standard error."""
    key, _, std = parse_output(name)
    return key + ("_std" if std else "")


def is_id(value):
    return isinstance(value, str) and bool(_ID_RE.match(value))


def is_alias(value):
    return isinstance(value, str) and bool(_ALIAS_RE.match(value))
