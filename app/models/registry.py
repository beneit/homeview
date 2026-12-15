"""
The model types (designs/model-design.md, "Registry and optional
dependencies").

A type whose requirements are missing is still listed: the form shows it
greyed out with the install hint, an existing model of that type is
"unavailable" and skipped by execution. Nothing imports scikit-learn until
a model of such a type is built or loaded.
"""

import importlib
from dataclasses import dataclass, field

from app.models import install_hint, missing
from app.models.estimators import PerColumn, Persistence, SeasonalPersistence
from app.models.schema import canonical_duration


@dataclass
class ModelSpec:
    """
    Args:
        target: the estimator class, or ``"module:Class"`` imported on demand
            (sklearn estimators; these are wrapped in :class:`PerColumn`).
        requires: optional dependencies ("sklearn").
        params: user-facing parameters and their defaults. The type of the
            default is the parameter's type, unless ``param_types`` says
            otherwise ("duration").
        options: model-specific switches and their defaults
            (``{"predict_std": False}`` for a model with ``std``).
        capabilities: "std" for a model that can estimate its own error.
        needs: per target channel, the lags this type reads by itself, as a
            function ``(params, target_mode) -> [lag strings]``: persistence
            needs lag 0 in level mode. The compatibility check enforces it.
        bounds: ``{param: (min, max)}`` (None for open), inclusive.
    """
    target: object
    requires: list = field(default_factory=list)
    params: dict = field(default_factory=dict)
    label: str = ""
    description: str = ""
    options: dict = field(default_factory=dict)
    capabilities: tuple = ()
    param_types: dict = field(default_factory=dict)
    needs: object = None
    bounds: dict = field(default_factory=dict)

    # -- availability --------------------------------------------------- #
    def is_available(self):
        return not missing(self.requires)

    def unavailable_reason(self):
        gone = missing(self.requires)
        return install_hint(gone[0]) if gone else None

    # -- construction --------------------------------------------------- #
    def estimator_class(self):
        if isinstance(self.target, str):
            module, _, name = self.target.partition(":")
            return getattr(importlib.import_module(module), name)
        return self.target

    def build(self, params, target_mode="level"):
        """A fresh estimator with these (user-facing) parameters."""
        cls = self.estimator_class()
        kwargs = dict(self.params)
        kwargs.update(params or {})
        if isinstance(self.target, str):
            return PerColumn(cls(**kwargs))
        if "target_mode" in cls.__init__.__code__.co_varnames:
            kwargs["target_mode"] = target_mode
        return cls(**kwargs)

    def needed_lags(self, params, target_mode):
        return list(self.needs(dict(self.params, **(params or {})), target_mode)) \
            if self.needs else []

    # -- parameters ----------------------------------------------------- #
    def param_type(self, name):
        if name in self.param_types:
            return self.param_types[name]
        default = self.params.get(name)
        if isinstance(default, bool):
            return "bool"
        if isinstance(default, int):
            return "int"
        if isinstance(default, float):
            return "float"
        return "str"

    def check_params(self, params):
        """``(normalised, {name: message})`` for a model config's ``params``."""
        out, errors = {}, {}
        for name, value in (params or {}).items():
            if name not in self.params:
                errors[name] = f"unknown parameter {name!r}"
                continue
            kind = self.param_type(name)
            try:
                if kind == "bool":
                    if not isinstance(value, bool):
                        raise ValueError("must be true or false")
                elif kind == "int":
                    if isinstance(value, bool) or not isinstance(value, int):
                        if isinstance(value, float) and value.is_integer():
                            value = int(value)
                        else:
                            raise ValueError("must be a whole number")
                elif kind == "float":
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ValueError("must be a number")
                    value = float(value)
                elif kind == "duration":
                    value = canonical_duration(value)
                else:
                    value = str(value)
            except ValueError as e:
                errors[name] = str(e)
                continue
            lo, hi = self.bounds.get(name, (None, None))
            if lo is not None and value < lo:
                errors[name] = f"must be at least {lo}"
            elif hi is not None and value > hi:
                errors[name] = f"must be at most {hi}"
            out[name] = value
        return out, errors

    def describe(self, key):
        """The registry entry as ``api/models/registry`` serves it."""
        return {
            "type": key,
            "label": self.label or key,
            "description": self.description,
            "available": self.is_available(),
            "reason": self.unavailable_reason(),
            "requires": list(self.requires),
            "params": [{"name": n, "type": self.param_type(n), "default": d,
                        "min": self.bounds.get(n, (None, None))[0],
                        "max": self.bounds.get(n, (None, None))[1]}
                       for n, d in self.params.items()],
            "options": [{"name": n, "default": d} for n, d in self.options.items()],
            "capabilities": list(self.capabilities),
        }


MODELS = {
    "persistence": ModelSpec(
        Persistence, label="Persistence",
        description="The value at t + h equals the value now. A yardstick.",
        needs=lambda p, mode: [] if mode == "delta" else ["0"]),
    "seasonal_persistence": ModelSpec(
        SeasonalPersistence, params={"period": "24h"}, param_types={"period": "duration"},
        label="Seasonal persistence",
        description="The value at t + h equals the value one period ago. "
                    "Needs the period among the data set's lags.",
        needs=lambda p, mode: [canonical_duration(p["period"])] + (["0"] if mode == "delta" else [])),
    "ridge": ModelSpec(
        "sklearn.linear_model:Ridge", requires=["sklearn"], params={"alpha": 1.0},
        bounds={"alpha": (0.0, None)}, label="Ridge regression",
        description="Linear regression with L2 regularisation."),
    "hist_gbm": ModelSpec(
        "sklearn.ensemble:HistGradientBoostingRegressor", requires=["sklearn"],
        params={"max_iter": 200, "learning_rate": 0.1},
        bounds={"max_iter": (1, None), "learning_rate": (1e-6, 1.0)},
        label="Gradient boosting (histogram)",
        description="Gradient-boosted trees. Cannot extrapolate beyond the "
                    "levels it saw: delta mode often helps."),
}


def describe_all():
    return [spec.describe(key) for key, spec in MODELS.items()]
