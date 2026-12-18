"""
The Data, Models and Variables tabs of the demo (designs/model-design.md,
"Demo"; designs/variables-design.md, "Demo"; model design build step 14).

The demo has no server and no scikit-learn in the browser, so everything
is computed here, with the real pipeline, and the browser picks what fits
"now" (static/js/demo/adapters.js). Called by ``app/demo/export.py``.

1. **Store.** ``demo/config/models/`` (exclusions, data sets, models) and
   ``demo/config/variables/`` are copied into a temporary root and opened
   with the live ``ModelStore``. Sensor history comes from a ``FileSource``
   over the demo's records -- the training stretch before the loop
   included -- after the device interfaces (``export.load_node``), as the
   database would hold them.
2. **Build** every data set and **train** every model, at the start of the
   loop (the data sets end there: the four weeks before the loop are their
   training stretch, so nothing the models learned from is replayed).
   Models that the config marks active go through the live activation
   checks.
3. **Backfill**: the execution loop (``Executor``) on a simulated clock
   (``runtime.simulate``) over the loop, tick by tick, reading files and
   writing its predictions back into the same source, exactly as live
   execution would with InfluxDB. After every hour of simulated time a
   **snapshot** of each model's display-ready live parts: metrics (test /
   live), last run, latest predictions.
4. **Write** the documents the routes would answer (the parts that do not
   change with time), the snapshots one file per day, the predictions per
   model output, every formula variable's values over the loop at 1 min
   (the real evaluator, held as live), and per data set the forecast's
   actuals (the data set's own resampling of each target channel).

Files (all under ``data/``)::

    models/index.json                 what there is, the snapshot step
    models/exclusions.json            api/models/exclusions
    models/datasets.json              api/models/datasets
    models/dataset/<id>.json          api/models/datasets/<id>
    models/registry.json              api/models/registry
    models/table/<data set>.json      api/models/models?dataset= (live parts replaced)
    models/model/<id>.json            api/models/models/<id>    (live parts replaced)
    models/all.json                   api/models/all            (last runs replaced)
    models/forecast/<data set>.json   channels, models, actuals over the loop
    models/live/<day>.json            hourly snapshots
    variables/list.json               api/variables (values replaced)
    variables/variable/<id>.json      api/variables/<id>
    variables/model_outputs.json      api/variables/model-outputs (values replaced)
    signals.json                      api/signals
    signals/var/<id>.json             each output's value per minute of the loop
    signals/model/<id>.json           each output's predictions per tick

Times inside a snapshot are also given as seconds from the loop start
(``at_s``, ``issued_s``): the browser writes them for the cycle it shows.
"""

import glob
import logging
import os
import shutil
import tempfile

import numpy as np
import pandas as pd

logger = logging.getLogger("export")

SNAPSHOT_SEC = 3600             # one snapshot of the live parts per hour of the loop
VAR_STEP = 60                   # formula variables: one value per minute
DIGITS = 4


def _r(value):
    if value is None:
        return None
    value = float(value)
    if np.isnan(value) or np.isinf(value):
        return None
    out = round(value, DIGITS)
    return int(out) if out.is_integer() else out


def _ok(doc):
    """What a route answers: the document with ``ok``."""
    return dict({"ok": True}, **doc)


class _Fail(Exception):
    pass


# ---------------------------------------------------------------------- #
#  The store and the data                                                #
# ---------------------------------------------------------------------- #
def _open_store(demo, tmp):
    from app.models.store import ModelStore
    for sub in ("models", "variables"):
        src = os.path.join(demo.dir, "config", sub)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(tmp, "config", sub))
    return ModelStore(tmp, demo.devices, tz=demo.timezone)


def _raw_path(demo, node):
    for pattern in (f"{node}.csv.gz", f"{node}.csv"):
        paths = glob.glob(os.path.join(demo.dir, "data", "raw", pattern))
        if paths:
            return paths[0]
    return None


def _source(demo, load_node):
    """A FileSource over every record of the demo (loop and training stretch),
    each node loaded when first asked for."""
    from app.models.source import FileSource

    def load(node):
        path = _raw_path(demo, node)
        if node not in demo.devices or path is None:
            return None
        wide = load_node(demo, node, path, whole=True)
        if wide.empty:
            return None
        parts = []
        for field in wide.columns:
            col = wide[field].dropna()
            if not len(col):
                continue
            parts.append(pd.DataFrame({
                "time": demo.loop_start + pd.to_timedelta(col.index.to_numpy(), unit="s"),
                "field": field, "value": col.to_numpy()}))
        return pd.concat(parts, ignore_index=True) if parts else None

    return FileSource(load)


def _check(store):
    """The demo config must be what the live app accepts."""
    from app.signals import schema as vschema
    from app.signals.catalog import Catalog
    problems = []
    _, errors = store.exclusions()
    problems += [f"exclusions: {v}" for v in errors.values()]
    for var_id, error in store.variables.unreadable().items():
        problems.append(f"variable {var_id}: {error}")
    catalog = Catalog(store)
    for var_id, doc in catalog.vars.items():
        for k, v in vschema.validate(doc, catalog, var_id).items():
            problems.append(f"variable {var_id}: {k + ': ' if k else ''}{v}")
    for ds_id in store.dataset_ids():
        cfg, errors = store.load_dataset(ds_id)
        problems += [f"data set {ds_id}: {k + ': ' if k else ''}{v}" for k, v in errors.items()]
    for model_id in store.model_ids():
        cfg, errors = store.load_model(model_id)
        problems += [f"model {model_id}: {k + ': ' if k else ''}{v}" for k, v in errors.items()]
        if cfg is not None and not cfg.get("uid"):
            problems.append(f"model {model_id}: no uid (the live store would give it one; "
                            f"write one into the demo config so the export is repeatable)")
    if problems:
        raise _Fail("; ".join(problems))


def _build_and_train(demo, store, source):
    from app.models import training
    from app.models.dataset import build
    at = demo.loop_start
    for ds_id in store.dataset_ids():
        build(store, ds_id, source, now=at)
        logger.info(f"  data set {ds_id}: built")
    active = []
    for model_id in store.model_ids():
        cfg = store.model(model_id)
        if not store.is_frozen(cfg["dataset"]):
            raise _Fail(f"model {model_id}: its data set {cfg['dataset']} was not built")
        training.train(store, model_id, now=at)
        logger.info(f"  model {model_id}: trained")
        if cfg.get("active"):
            active.append(model_id)
    for model_id in active:
        try:
            store.set_active(model_id, True)        # the live checks
        except Exception as e:
            raise _Fail(f"model {model_id} cannot be active: {e}")


# ---------------------------------------------------------------------- #
#  Backfill and snapshots                                                #
# ---------------------------------------------------------------------- #
def _offset(demo, value):
    from app.models import schema
    if not value:
        return None
    return int((schema.parse_time(value) - demo.loop_start).total_seconds())


def _snapshot(demo, store, model_id):
    """The parts of the model's documents that change with time."""
    from app.models import views
    from app.models.store import read_json
    cfg = dict(store.model(model_id), id=model_id)
    ds_cfg, errors = store.load_dataset(cfg.get("dataset") or "")
    usable = ds_cfg if ds_cfg is not None and not errors else None
    meta = store.meta(model_id) if store.artifact_path(model_id) else None
    live = read_json(store.live_path(model_id)) or {}
    run = views.last_run(store, model_id, live)
    if run:
        run["at_s"] = _offset(demo, live["last_run"]["at"])
    latest = views.latest_predictions(store, model_id, meta, usable, live)
    if latest:
        latest["issued_s"] = _offset(demo, live["latest"]["issued_at"])
    return {"metrics": views._metric_pairs(store, cfg, usable, meta),
            "last_run": run, "latest": latest}


def _backfill(demo, store, executor):
    """Run the loop tick by tick; a snapshot after every hour."""
    from app.models.runtime import simulate
    from app.models.schema import epoch
    start = int(epoch(demo.loop_start))
    ids = store.model_ids()
    snapshots = []
    done, ticks = start, 0
    for k in range(demo.loop_sec // SNAPSHOT_SEC):
        at = start + k * SNAPSHOT_SEC
        # Every tick up to and including `at`: the snapshot shown from `at`
        # holds nothing from after it.
        ticks += simulate(executor, done, at + 1)
        done = at + 1
        snapshots.append({m: _snapshot(demo, store, m) for m in ids})
        if k and k % (24 * 7) == 0:
            logger.info(f"  backfill: week {k // (24 * 7)} done")
    return snapshots, ticks


def _write_snapshots(demo, out, snapshots, write):
    per_day = 86400 // SNAPSHOT_SEC
    for day in range(demo.loop_days):
        part = snapshots[day * per_day:(day + 1) * per_day]
        models = {}
        for snap in part:
            for model_id, s in snap.items():
                models.setdefault(model_id, []).append(s)
        write(os.path.join(out, "data", "models", "live", f"{day}.json"),
              {"first_s": day * 86400, "step": SNAPSHOT_SEC, "models": models})


def _model_series(demo, store, sink):
    """Per model: every output's prediction per issue tick (null where the
    tick was skipped), as the predictions bucket holds them."""
    from app.models import schema
    from app.signals.catalog import Catalog
    from app.signals.refs import output_name, parse_output
    catalog = Catalog(store)
    by_model = {}
    for p in sink.points:
        h = schema.parse_duration(p["tags"]["horizon"])
        issued = int(p["fields"]["issued_at"])
        for field, value in p["fields"].items():
            if field == "issued_at":
                continue
            std = field.endswith("_std")
            key = field[:-4] if std else field
            name = output_name(key, h, std=std)
            by_model.setdefault(p["measurement"], {}).setdefault(name, {})[issued] = value
    start = int(schema.epoch(demo.loop_start))
    docs = {}
    for model_id, m in catalog.models.items():
        every = schema.parse_duration(m["every"])
        series = by_model.get(model_id, {})
        issues = sorted({t for values in series.values() for t in values})
        first = issues[0] - start if issues else 0
        n = (issues[-1] - issues[0]) // every + 1 if issues else 0
        outputs = {}
        for name in m["outputs"]:
            _, horizon, _ = parse_output(name)
            values = series.get(name, {})
            outputs[name] = {"h": horizon, "v": [
                _r(values.get(start + first + i * every)) for i in range(n)]}
        docs[model_id] = {"every": every, "first_s": first, "outputs": outputs}
    return docs


def _variable_series(demo, store, source):
    """Every formula variable output per minute of the loop, as the live
    value is computed (inputs held by their max gap), with the real
    evaluator."""
    from app.signals import graph, live
    from app.signals.catalog import Catalog
    catalog = Catalog(store)
    end = demo.loop_start + pd.Timedelta(seconds=demo.loop_sec)
    n = demo.loop_sec // VAR_STEP
    docs = {}
    for var_id, doc in catalog.vars.items():
        outputs = {}
        for o in doc.get("outputs") or ():
            name = o.get("name")
            try:
                program = graph.expand({"var": var_id, "output": name}, catalog)
            except graph.ExpandError as e:
                raise _Fail(f"variable {var_id}.{name}: {e}")
            values = live.preview(program, name, source, now=end, hours=demo.loop_sec / 3600,
                                  every=VAR_STEP, tz=demo.timezone)["values"]
            if len(values) != n:
                raise _Fail(f"variable {var_id}.{name}: {len(values)} values for {n} minutes")
            outputs[name] = [_r(v) for v in values]
        docs[var_id] = {"step": VAR_STEP, "outputs": outputs}
    return docs


def _actuals(demo, store, source, ds_id):
    """The forecast's actuals over the loop: the data set's own resampling of
    each target channel (target column, held where it has no value)."""
    from app.models import schema
    from app.models.dataset import process, query_channels
    from app.models.execution import live_config
    ds_cfg = store.dataset(ds_id)
    freq = schema.parse_duration(ds_cfg["frequency"])
    end = demo.loop_start + pd.Timedelta(seconds=demo.loop_sec)
    begin = demo.loop_start - pd.Timedelta(days=1)          # warm-up for the gaps
    series = {}
    for ch in schema.target_channels(ds_cfg):
        key = schema.channel_key(ch)
        cfg = live_config(ds_cfg)
        cfg["channels"] = [ch]
        labels, raw = query_channels(source, cfg, begin, end)
        grid = process(cfg, labels, raw, tz=demo.timezone)["grid"]
        values = grid[key]
        if key + "|hold" in grid:
            values = values.fillna(grid[key + "|hold"])
        values = values[labels > demo.loop_start]
        series[key] = [_r(v) for v in values]
    return {"step": freq, "series": series}


# ---------------------------------------------------------------------- #
#  The documents                                                         #
# ---------------------------------------------------------------------- #
def _documents(demo, store, source, out, write):
    from app.models import schema
    from app.models import views
    from app.signals import views as sviews
    end = demo.loop_start + pd.Timedelta(seconds=demo.loop_sec)
    d = lambda *parts: os.path.join(out, "data", *parts)

    write(d("models", "exclusions.json"), _ok(views.exclusions_doc(store)))
    write(d("models", "datasets.json"), _ok(views.datasets_doc(store, jobs=[])))
    write(d("models", "registry.json"), _ok(views.registry_doc()))
    for ds_id in store.dataset_ids():
        write(d("models", "dataset", f"{ds_id}.json"), _ok(views.dataset_detail(store, ds_id, jobs=[])))
        cfg, errors = store.load_dataset(ds_id)
        if errors:
            continue
        write(d("models", "table", f"{ds_id}.json"), _ok(views.models_doc(store, ds_id, jobs=[])))
        if schema.target_channels(cfg):
            base = views.forecast_doc(store, None, ds_id, now=end)
            models = []
            for model_id in store.model_ids():
                mcfg = store.model(model_id)
                if mcfg.get("dataset") == ds_id:
                    models.append({"id": model_id, "name": mcfg.get("name") or model_id,
                                   "every": schema.parse_duration(mcfg.get("every") or
                                                                  schema.DEFAULTS["every"]),
                                   "active": bool(mcfg.get("active"))})
            hz = [schema.parse_duration(h) for h in cfg.get("horizons") or []]
            write(d("models", "forecast", f"{ds_id}.json"), {
                "dataset": base["dataset"], "channels": base["channels"],
                "horizons": cfg.get("horizons") or [],
                "x_step": max(60, min(hz) // 15) if hz else 60,
                "models": sorted(models, key=lambda m: m["name"].lower()),
                "actual": _actuals(demo, store, source, ds_id)})
    for model_id in store.model_ids():
        write(d("models", "model", f"{model_id}.json"), _ok(views.model_detail(store, model_id, jobs=[])))
    write(d("models", "all.json"), _ok(views.all_models_doc(store)))

    write(d("variables", "list.json"), _ok(sviews.variables_doc(store, source, now=end)))
    for var_id in store.variables.ids():
        write(d("variables", "variable", f"{var_id}.json"),
              _ok(sviews.variable_detail(store, var_id, source, now=end)))
    write(d("variables", "model_outputs.json"), _ok(sviews.model_outputs_doc(store, source, now=end)))
    write(d("signals.json"), _ok(sviews.signals_doc(store)))


def export_models(demo, out, load_node, write):
    """
    Everything the Data, Models and Variables tabs (and the dashboard's
    variables and model outputs) need in the demo.

    Args:
        demo: the loaded demo (``export.Demo``).
        out (str): the output folder.
        load_node: ``export.load_node``.
        write: ``export._write_json``.

    Raises:
        ValueError: with what is wrong, for the export to report.
    """
    from app.models.execution import Executor, MemorySink
    tmp = tempfile.mkdtemp(prefix="homeview-demo-models-")
    try:
        store = _open_store(demo, tmp)
        source = _source(demo, load_node)
        try:
            _check(store)
            _build_and_train(demo, store, source)
        except _Fail as e:
            raise ValueError(str(e))
        except Exception as e:
            raise ValueError(f"building or training failed: {e}") from e

        sink = MemorySink(source)
        executor = Executor(store, source, sink, tz=demo.timezone)
        snapshots, ticks = _backfill(demo, store, executor)
        skipped = sum(1 for snap in snapshots for s in snap.values()
                      if s["last_run"] and not s["last_run"]["ok"])
        logger.info(f"  backfill: {ticks} ticks, {len(sink.points)} prediction points"
                    + (f", {skipped} skipped hours" if skipped else ""))
        _write_snapshots(demo, out, snapshots, write)
        for model_id, doc in _model_series(demo, store, sink).items():
            write(os.path.join(out, "data", "signals", "model", f"{model_id}.json"), doc)
        try:
            variables = _variable_series(demo, store, source)
        except _Fail as e:
            raise ValueError(str(e))
        for var_id, doc in variables.items():
            write(os.path.join(out, "data", "signals", "var", f"{var_id}.json"), doc)
        _documents(demo, store, source, out, write)
        write(os.path.join(out, "data", "models", "index.json"), {
            "snapshot_sec": SNAPSHOT_SEC, "snapshots": len(snapshots),
            "datasets": store.dataset_ids(), "models": store.model_ids(),
            "variables": store.variables.ids(), "var_step": VAR_STEP})
        return {"datasets": len(store.dataset_ids()), "models": len(store.model_ids()),
                "variables": len(store.variables.ids()), "ticks": ticks}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
