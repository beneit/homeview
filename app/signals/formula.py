"""
The formula language (designs/variables-design.md, "The formula language").

A restricted subset of Python expression syntax, parsed with
``ast.parse(text, mode="eval")`` and checked against a whitelist of node
types. Nothing is ever passed to ``eval``: :func:`evaluate` walks the tree
and applies numpy operations, so the same code computes one value (arrays
of length 1) and months of history (long columns).

Missing values are NaN, and NaN means invalid:

- an invalid operand makes the result invalid (arithmetic, comparisons,
  ``and``/``or``/``not``, every function);
- ``isvalid(x)`` and ``coalesce(a, b, ...)`` look at validity on purpose;
- ``a if c else b`` only needs the branch it takes (and ``c``);
- a math error (``log`` of a negative, division by zero, an overflow) gives
  NaN, never an exception.

Booleans are 1.0 / 0.0; anything non-zero counts as true.
"""

import ast
import math

import numpy as np
import pandas as pd

CALENDAR_NAMES = ("hour_local", "hour_utc", "day_of_week", "day_of_year")

# name -> (min args, max args or None for any number)
FUNCTIONS = {
    "abs": (1, 1), "min": (1, None), "max": (1, None), "clamp": (3, 3),
    "round": (1, 2), "floor": (1, 1), "ceil": (1, 1), "sqrt": (1, 1),
    "exp": (1, 1), "log": (1, 1), "log10": (1, 1), "sin": (1, 1), "cos": (1, 1),
    "isvalid": (1, 1), "coalesce": (1, None),
    "dewpoint": (2, 2), "abs_humidity": (2, 2), "rel_humidity": (2, 2),
}
RESERVED = set(FUNCTIONS) | set(CALENDAR_NAMES) | {"and", "or", "not", "if", "else",
                                                   "True", "False", "None"}

_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod)
_CMPOPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)
_DISALLOWED = {
    ast.Attribute: "attribute access (a.b)",
    ast.Subscript: "subscripts (a[i])",
    ast.Lambda: "lambda",
    ast.ListComp: "comprehensions",
    ast.SetComp: "comprehensions",
    ast.DictComp: "comprehensions",
    ast.GeneratorExp: "comprehensions",
    ast.List: "lists",
    ast.Tuple: "tuples",
    ast.Dict: "dicts",
    ast.Set: "sets",
    ast.Starred: "*arguments",
    ast.NamedExpr: "assignments (:=)",
    ast.JoinedStr: "strings",
    ast.Await: "await",
    ast.Yield: "yield",
}


class FormulaError(ValueError):
    """A formula that cannot be used; ``col`` is 1-based, or None."""

    def __init__(self, message, col=None):
        self.message = message
        self.col = col
        super().__init__(f"{message} (col {col})" if col else message)


def _col(node):
    return getattr(node, "col_offset", -1) + 1 or None


# ---------------------------------------------------------------------- #
#  Parsing and checking                                                  #
# ---------------------------------------------------------------------- #
class Formula:
    """
    A parsed, checked expression.

    Attributes:
        text (str): as typed.
        tree (ast.Expression): the parsed tree.
        names (list): the names it reads (not functions), in order of
            appearance, each once. Calendar names are included.
        top (str): "comparison" when the top level is a comparison or
            ``and``/``or``/``not`` (a yes/no value), else "number".
    """

    def __init__(self, text, tree):
        self.text = text
        self.tree = tree
        names = []
        functions = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        found = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and id(n) not in functions]
        for node in sorted(found, key=lambda n: (n.lineno, n.col_offset)):
            if node.id not in names:
                names.append(node.id)
        self.names = names
        body = tree.body
        self.top = ("comparison" if isinstance(body, (ast.Compare, ast.BoolOp))
                    or (isinstance(body, ast.UnaryOp) and isinstance(body.op, ast.Not))
                    else "number")

    def __repr__(self):
        return f"Formula({self.text!r})"


def parse(text):
    """
    Parse and check a formula.

    Raises:
        FormulaError: with a message fit to show next to the expression,
            and the column.
    """
    if not isinstance(text, str) or not text.strip():
        raise FormulaError("an expression is required")
    text = text.strip()
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        msg, col = e.msg or "syntax error", e.offset or 0
        if "was never closed" in msg:
            msg = f"{msg}: expression ends early"
            col = len(text) + 1
        elif col <= 0 or col > len(text):
            msg, col = "expression ends early", len(text) + 1
        elif msg.startswith("invalid syntax"):
            msg = "invalid syntax" if "=" not in text[max(col - 2, 0):col + 1] \
                else "invalid syntax (compare with ==, not =)"
        raise FormulaError(msg, col)
    _check(tree.body)
    return Formula(text, tree)


def _check(node):
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            what = "strings" if isinstance(node.value, str) else repr(node.value)
            raise FormulaError(f"{what} are not allowed: only numbers" if isinstance(node.value, str)
                               else f"{what} is not allowed: only numbers", _col(node))
        return
    if isinstance(node, ast.Name):
        if node.id in FUNCTIONS:
            raise FormulaError(f"{node.id} is a function: call it, e.g. {node.id}(x)", _col(node))
        return
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _BINOPS):
            raise FormulaError(f"the operator {type(node.op).__name__} is not allowed "
                               "(use + - * / ** %)", _col(node))
        _check(node.left)
        _check(node.right)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
            raise FormulaError("only -x, +x and not x are allowed", _col(node))
        _check(node.operand)
        return
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check(value)
        return
    if isinstance(node, ast.Compare):
        for op in node.ops:
            if not isinstance(op, _CMPOPS):
                raise FormulaError("only < <= > >= == != compare", _col(node))
        _check(node.left)
        for c in node.comparators:
            _check(c)
        return
    if isinstance(node, ast.IfExp):
        for part in (node.test, node.body, node.orelse):
            _check(part)
        return
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise FormulaError("only the built-in functions can be called", _col(node))
        name = node.func.id
        if name not in FUNCTIONS:
            raise FormulaError(f"unknown function {name!r}", _col(node))
        if node.keywords:
            raise FormulaError(f"{name}(): keyword arguments are not allowed", _col(node))
        lo, hi = FUNCTIONS[name]
        n = len(node.args)
        if n < lo or (hi is not None and n > hi):
            want = (f"{lo}" if lo == hi else f"{lo} or more" if hi is None else f"{lo} to {hi}")
            raise FormulaError(f"{name}() takes {want} argument{'' if want == '1' else 's'}, "
                               f"not {n}", _col(node))
        for arg in node.args:
            _check(arg)
        return
    what = _DISALLOWED.get(type(node), type(node).__name__)
    raise FormulaError(f"{what} not allowed", _col(node))


def rename(text, mapping):
    """
    The expression with names replaced (``{"x": "a__x"}``); functions and
    calendar names are left alone. Used to inline one variable's program
    into another's.
    """
    tree = ast.parse(text, mode="eval")

    class _Renamer(ast.NodeTransformer):
        def visit_Name(self, node):
            if node.id in mapping:
                return ast.copy_location(ast.Name(id=mapping[node.id], ctx=node.ctx), node)
            return node

        def visit_Call(self, node):
            node.args = [self.visit(a) for a in node.args]
            return node

    return ast.unparse(_Renamer().visit(tree))


# ---------------------------------------------------------------------- #
#  Evaluation                                                            #
# ---------------------------------------------------------------------- #
def _clean(x):
    """Infinities (division by zero, overflow) are invalid too."""
    x = np.asarray(x, dtype=float)
    return np.where(np.isfinite(x), x, np.nan)


def _bool(x):
    """1.0 / 0.0, NaN stays NaN."""
    x = np.asarray(x, dtype=float)
    return np.where(np.isnan(x), np.nan, (x != 0).astype(float))


def _all_valid(*xs):
    ok = True
    for x in xs:
        ok = ok & ~np.isnan(np.asarray(x, dtype=float))
    return ok


def dewpoint(t, rh):
    """Magnus-Tetens, as app/devices/derive.py."""
    a, b = 17.625, 243.04
    with np.errstate(all="ignore"):
        gamma = np.log(rh / 100.0) + (a * t) / (b + t)
        return (b * gamma) / (a - gamma)


def abs_humidity(t, rh):
    with np.errstate(all="ignore"):
        svp = 6.112 * np.exp((17.62 * t) / (243.12 + t))
        return 216.7 * (rh / 100.0) * svp / (273.15 + t)


def rel_humidity(t, ah):
    with np.errstate(all="ignore"):
        saturation = 216.7 * 6.112 * np.exp((17.62 * t) / (243.12 + t)) / (273.15 + t)
        return 100.0 * ah / saturation


def calendar_values(times, tz):
    """The calendar names at ``times`` (UTC DatetimeIndex)."""
    times = pd.DatetimeIndex(times)
    if times.tz is None:
        times = times.tz_localize("UTC")
    local = times.tz_convert(tz)
    utc = times.tz_convert("UTC")
    return {
        "hour_local": np.asarray(local.hour + local.minute / 60 + local.second / 3600, dtype=float),
        "hour_utc": np.asarray(utc.hour + utc.minute / 60 + utc.second / 3600, dtype=float),
        "day_of_week": np.asarray(local.dayofweek, dtype=float),
        "day_of_year": np.asarray(local.dayofyear, dtype=float),
    }


class _Evaluator:
    def __init__(self, env, n):
        self.env = env
        self.n = n

    def full(self, value):
        return np.full(self.n, float(value))

    def value(self, name, node):
        if name not in self.env:
            raise FormulaError(f"unknown name {name!r}", _col(node))
        v = self.env[name]
        if np.isscalar(v) or np.ndim(v) == 0:
            return self.full(v if v is not None else np.nan)
        return np.asarray(v, dtype=float)

    def __call__(self, node):
        with np.errstate(all="ignore"):
            return _clean(self.ev(node))

    def ev(self, node):
        if isinstance(node, ast.Constant):
            return self.full(node.value)
        if isinstance(node, ast.Name):
            return self.value(node.id, node)
        if isinstance(node, ast.BinOp):
            a, b = _clean(self.ev(node.left)), _clean(self.ev(node.right))
            op = node.op
            if isinstance(op, ast.Add):
                return a + b
            if isinstance(op, ast.Sub):
                return a - b
            if isinstance(op, ast.Mult):
                return a * b
            if isinstance(op, ast.Div):
                return np.where(b == 0, np.nan, a / np.where(b == 0, 1, b))
            if isinstance(op, ast.Mod):
                return np.where(b == 0, np.nan, np.mod(a, np.where(b == 0, 1, b)))
            if isinstance(op, ast.Pow):
                return np.power(a, b)
        if isinstance(node, ast.UnaryOp):
            x = _clean(self.ev(node.operand))
            if isinstance(node.op, ast.USub):
                return -x
            if isinstance(node.op, ast.UAdd):
                return x
            return np.where(np.isnan(x), np.nan, (x == 0).astype(float))
        if isinstance(node, ast.BoolOp):
            values = [_bool(self.ev(v)) for v in node.values]
            valid = _all_valid(*values)
            stacked = np.vstack(values)
            if isinstance(node.op, ast.And):
                out = np.all(stacked == 1, axis=0).astype(float)
            else:
                out = np.any(stacked == 1, axis=0).astype(float)
            return np.where(valid, out, np.nan)
        if isinstance(node, ast.Compare):
            left = _clean(self.ev(node.left))
            result = np.ones(self.n)
            valid = ~np.isnan(left)
            for op, comp in zip(node.ops, node.comparators):
                right = _clean(self.ev(comp))
                valid &= ~np.isnan(right)
                if isinstance(op, ast.Lt):
                    r = left < right
                elif isinstance(op, ast.LtE):
                    r = left <= right
                elif isinstance(op, ast.Gt):
                    r = left > right
                elif isinstance(op, ast.GtE):
                    r = left >= right
                elif isinstance(op, ast.Eq):
                    r = left == right
                else:
                    r = left != right
                result = result * r
                left = right
            return np.where(valid, result, np.nan)
        if isinstance(node, ast.IfExp):
            cond = _bool(self.ev(node.test))
            a, b = _clean(self.ev(node.body)), _clean(self.ev(node.orelse))
            return np.where(np.isnan(cond), np.nan, np.where(cond == 1, a, b))
        if isinstance(node, ast.Call):
            return self.call(node)
        raise FormulaError(f"{type(node).__name__} not allowed", _col(node))

    def call(self, node):
        name = node.func.id
        args = [_clean(self.ev(a)) for a in node.args]
        if name == "isvalid":
            return (~np.isnan(args[0])).astype(float)
        if name == "coalesce":
            out = np.full(self.n, np.nan)
            for a in reversed(args):
                out = np.where(np.isnan(a), out, a)
            return out
        if name == "abs":
            return np.abs(args[0])
        if name == "min":
            return np.minimum.reduce(args) if len(args) > 1 else args[0]
        if name == "max":
            return np.maximum.reduce(args) if len(args) > 1 else args[0]
        if name == "clamp":
            x, lo, hi = args
            return np.minimum(np.maximum(x, lo), hi)
        if name == "round":
            if len(args) == 1:
                return np.round(args[0])
            digits = args[1]
            factor = np.power(10.0, np.round(digits))
            return np.round(args[0] * factor) / factor
        if name == "floor":
            return np.floor(args[0])
        if name == "ceil":
            return np.ceil(args[0])
        if name == "sqrt":
            return np.sqrt(args[0])
        if name == "exp":
            return np.exp(args[0])
        if name == "log":
            return np.log(args[0])
        if name == "log10":
            return np.log10(args[0])
        if name == "sin":
            return np.sin(args[0])
        if name == "cos":
            return np.cos(args[0])
        if name == "dewpoint":
            return dewpoint(*args)
        if name == "abs_humidity":
            return abs_humidity(*args)
        if name == "rel_humidity":
            return rel_humidity(*args)
        raise FormulaError(f"unknown function {name!r}", _col(node))


def _length(env):
    n = None
    for v in env.values():
        if v is not None and np.ndim(v) == 1:
            if n is None:
                n = len(v)
            elif len(v) != n:
                raise ValueError("the columns of one evaluation must have the same length")
    return 1 if n is None else n


def evaluate(formula, env, n=None):
    """
    Evaluate a parsed formula.

    Args:
        formula (Formula | str): parsed, or text (parsed here).
        env (dict): ``{name: number | ndarray}``. Arrays must share one
            length; numbers are broadcast. NaN is "invalid".
        n (int): the length when ``env`` has no array (default 1).

    Returns:
        ndarray: float, NaN where invalid.
    """
    if not isinstance(formula, Formula):
        formula = parse(formula)
    n = n if n is not None else _length(env)
    return _Evaluator(env, n)(formula.tree.body)


def scalar(formula, env):
    """One value: :func:`evaluate` on numbers, as a float (NaN if invalid)."""
    value = evaluate(formula, {k: (np.nan if v is None else v) for k, v in env.items()}, n=1)[0]
    return float(value)


def is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
