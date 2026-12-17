"""
Predictive models: data sets, models, execution (designs/model-design.md).

    schema.py      durations, validation of the three config files, defaults,
                   the data hash, resolve() for the forms
    store.py       atomic JSON I/O, ids and versions, states derived from files
    source.py      where sensor history comes from (InfluxDB or files)
    dataset.py     the segment builder (and a --report command line)
    framing.py     segments -> X, y; calendar features; the split
    metrics.py     per-cell errors, summaries, the live S/N tally
    estimators.py  baselines and the per-column wrapper
    registry.py    the model types and their availability
    compat.py      port and retrain checks
    training.py    train / retrain / port (run inside jobs)
    jobs.py        the job queue and its child process
    execution.py   one prediction tick: live features, predict, the live
                   tally, the batch write to <prefix>_models
    runtime.py     the thread inside the webservice: jobs and ticks

scikit-learn and pyarrow are optional. This module probes them once, cheaply
(``importlib.util.find_spec`` does not import the package), so that the rest
can ask :func:`available` instead of wrapping imports in try/except.
"""

import importlib.util

# Name used in requirements -> importable module name and install hint.
OPTIONAL = {
    "sklearn": {"module": "sklearn", "label": "scikit-learn",
                "install": "pip install scikit-learn"},
    "pyarrow": {"module": "pyarrow", "label": "pyarrow",
                "install": "pip install pyarrow"},
}

_PROBED = {}


def available(name):
    """Is the optional dependency ``name`` ("sklearn", "pyarrow") installed?"""
    if name not in _PROBED:
        spec = OPTIONAL.get(name, {"module": name})
        try:
            _PROBED[name] = importlib.util.find_spec(spec["module"]) is not None
        except (ImportError, ValueError):
            _PROBED[name] = False
    return _PROBED[name]


def missing(requires):
    """The entries of ``requires`` that are not installed, in order."""
    return [name for name in (requires or ()) if not available(name)]


def install_hint(name):
    """'requires scikit-learn (pip install scikit-learn)'."""
    spec = OPTIONAL.get(name, {"label": name, "install": f"pip install {name}"})
    return f"requires {spec['label']} ({spec['install']})"


def versions():
    """Library versions, as recorded in a model's meta.json."""
    import platform
    out = {"python": platform.python_version()}
    for module in ("numpy", "pandas", "sklearn", "pyarrow"):
        if module in ("sklearn", "pyarrow") and not available(module):
            continue
        try:
            out[module] = importlib.import_module(module).__version__
        except Exception:
            pass
    return out
