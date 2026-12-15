"""
The estimators (designs/model-design.md, Step 2 "Interface").

Every model behaves like an sklearn regressor: ``fit(X, y)`` /
``predict(X)`` on scaled data, hyperparameters as constructor arguments
(``get_params`` / ``set_params``), optionally ``predict_std(X)``, plus
``retrain(X, y)``: what "retrain" means is the model's business (the
default is a fresh fit; an estimator with ``warm_start`` continues).

``X`` and ``y`` arrive as DataFrames with the framing's column names
(``nRF52_3.Temperature@0``, ``...@+8h``). The baselines need the names to
find their inputs; sklearn estimators get plain arrays through
:class:`PerColumn`.

The baselines are pure numpy, so they run without scikit-learn and are what
the pipeline is first tested with.
"""

import copy

import numpy as np

from app.models.schema import canonical_duration


class _Baseline:
    """get_params / set_params / retrain without sklearn."""
    _params = ()

    def get_params(self, deep=True):
        return {k: getattr(self, k) for k in self._params}

    def set_params(self, **params):
        for k, v in params.items():
            if k not in self._params:
                raise ValueError(f"{type(self).__name__} has no parameter {k!r}")
            setattr(self, k, v)
        return self

    def retrain(self, X, y):
        return self.fit(X, y)

    def _sources(self, X, y, lag):
        names = list(X.columns)
        out = []
        for target in y.columns:
            key = target.rpartition("@+")[0]
            source = f"{key}@0" if lag == "0" else f"{key}@-{lag}"
            if source not in names:
                raise ValueError(f"{type(self).__name__} needs the input {source} "
                                 f"for target {target}")
            out.append(names.index(source))
        return out

    @staticmethod
    def _array(X):
        return X.to_numpy(dtype=float) if hasattr(X, "to_numpy") else np.asarray(X, float)


class Persistence(_Baseline):
    """"The value at t + h equals the value now." In scaled space the target
    and its own lag-0 input share one scaler, so this is a copy of a column
    (level mode) or a change of zero (delta mode)."""
    _params = ("target_mode",)

    def __init__(self, target_mode="level"):
        self.target_mode = target_mode

    def fit(self, X, y):
        self.n_targets_ = y.shape[1]
        self.sources_ = None if self.target_mode == "delta" else self._sources(X, y, "0")
        return self

    def predict(self, X):
        A = self._array(X)
        if self.sources_ is None:
            return np.zeros((len(A), self.n_targets_))
        return A[:, self.sources_]


class SeasonalPersistence(_Baseline):
    """"The value at t + h equals the value one period ago": the input at lag
    ``period`` (which the data set must offer). In delta mode that value
    minus the value now."""
    _params = ("period", "target_mode")

    def __init__(self, period="24h", target_mode="level"):
        self.period = period
        self.target_mode = target_mode

    def fit(self, X, y):
        lag = canonical_duration(self.period)
        self.sources_ = self._sources(X, y, lag)
        self.now_ = self._sources(X, y, "0") if self.target_mode == "delta" else None
        return self

    def predict(self, X):
        A = self._array(X)
        out = A[:, self.sources_]
        if self.now_ is not None:
            out = out - A[:, self.now_]
        return out


class PerColumn:
    """
    One sklearn estimator per target column, each fitted on the rows where
    that column is not NaN: few estimators accept NaN in ``y``, and this gives
    every horizon all the data it has (long horizons lose rows at segment
    ends).
    """

    def __init__(self, estimator):
        self.estimator = estimator

    def get_params(self, deep=True):
        return self.estimator.get_params(deep)

    def set_params(self, **params):
        self.estimator.set_params(**params)
        return self

    def fit(self, X, y):
        from sklearn.base import clone
        A, Y = self._xy(X, y)
        self.estimators_ = []
        for j in range(Y.shape[1]):
            mask = ~np.isnan(Y[:, j])
            if not mask.any():
                self.estimators_.append(None)
                continue
            est = clone(self.estimator)
            est.fit(A[mask], Y[mask, j])
            self.estimators_.append(est)
        return self

    def retrain(self, X, y):
        """Continue the existing fits where the estimator supports
        ``warm_start`` (and it is switched on); otherwise a fresh fit."""
        warm = bool(self.estimator.get_params().get("warm_start"))
        if not warm or not getattr(self, "estimators_", None):
            return self.fit(X, y)
        A, Y = self._xy(X, y)
        for j, est in enumerate(self.estimators_):
            mask = ~np.isnan(Y[:, j])
            if est is not None and mask.any():
                est.fit(A[mask], Y[mask, j])
        return self

    def predict(self, X):
        A = self._x(X)
        cols = [est.predict(A) if est is not None else np.full(len(A), np.nan)
                for est in self.estimators_]
        return np.column_stack(cols) if cols else np.empty((len(A), 0))

    def predict_std(self, X):
        A = self._x(X)
        cols = []
        for est in self.estimators_:
            if est is None:
                cols.append(np.full(len(A), np.nan))
            else:
                cols.append(est.predict(A, return_std=True)[1])
        return np.column_stack(cols) if cols else np.empty((len(A), 0))

    @staticmethod
    def _x(X):
        return X.to_numpy(dtype=float) if hasattr(X, "to_numpy") else np.asarray(X, float)

    def _xy(self, X, y):
        Y = y.to_numpy(dtype=float) if hasattr(y, "to_numpy") else np.asarray(y, float)
        return self._x(X), Y.reshape(len(Y), -1)


def clone_estimator(estimator):
    """A fresh, unfitted copy (sklearn's clone when it is installed)."""
    try:
        from sklearn.base import clone
        if isinstance(estimator, PerColumn):
            return PerColumn(clone(estimator.estimator))
        return clone(estimator)
    except ImportError:
        return type(estimator)(**copy.deepcopy(estimator.get_params()))
