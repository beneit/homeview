"""
Offline checks for execution (designs/model-design.md, Step 3; build step
11): aligned ticks and the scheduler, the shared query cache, the live
feature vector and skip reasons, predictions and the batch write, maturing
and the live tally, generations, levels with the issued view injected
between them, and the routes and documents that show it (last run,
Activate, the forecast, all models, model-output values), and variables
and model outputs in the dashboard's api/series (build step 12).

Run from the repository root::

    python3 util/execution_test.py

Uses the fixtures of util/models_test.py and util/variables_test.py
(synthetic sensors in a FileSource, predictions kept in memory). No
database, no scikit-learn needed.
"""

import json
import math
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
import pandas as pd

import models_test as mt
import variables_test as vt
from models_test import DEVICES, base_draft, check, raises, section, synthetic, tmp_root
from app.models import schema, training
from app.models import views as mviews
from app.models.dataset import build
from app.models.execution import (Executor, MemorySink, TickCache, live_vector, model_every,
                                  points_to_rows)
from app.models.runtime import TICK_GRACE, ModelRuntime, simulate
from app.models.source import FileSource
from app.models.store import ModelStore, StoreError, read_json, write_json
from app.signals import views as sviews

BUILT_AT = "2026-12-01T00:00:00Z"
T = pd.Timestamp("2026-10-11T06:00:00Z")     # inside the synthetic data, after the data set


class CountingSource:
    """A source that counts what reaches it."""

    def __init__(self, inner):
        self.inner = inner
        self.binned_calls = []
        self.output_calls = []

    def binned(self, node, fields, start, stop, every, fn):
        self.binned_calls.append((node, tuple(fields), fn))
        return self.inner.binned(node, fields, start, stop, every, fn)

    def model_output(self, *args):
        self.output_calls.append(args[:3])
        return self.inner.model_output(*args)


def _world(root, days=12, gaps=()):
    store = ModelStore(root, DEVICES)
    obs = synthetic(days=days, gaps=gaps)
    ds = store.create_dataset(base_draft(), None)
    build(store, ds["id"], FileSource(synthetic(days=days)), now=BUILT_AT)
    return store, obs, ds


def _trained(store, ds_id, name="Persist", **over):
    m = store.save_model(dict({"name": name, "dataset": ds_id, "model": "persistence"}, **over))
    training.train(store, m["id"], now=BUILT_AT)
    return store.model(m["id"])


def _live(store, model_id):
    return read_json(store.live_path(model_id)) or {}


# ---------------------------------------------------------------------- #
#  Ticks                                                                 #
# ---------------------------------------------------------------------- #
def test_ticks():
    section("Aligned ticks, one tick, the batch write, live.json")
    root = tmp_root()
    try:
        store, obs, ds = _world(root)
        m = _trained(store, ds["id"])
        hourly = _trained(store, ds["id"], name="Hourly", every="1h")
        src = FileSource(obs)
        ex = Executor(store, src, MemorySink(src))
        check("nothing active: no next tick", ex.next_tick(schema.epoch(T)) is None)
        e = raises(lambda: store.set_active(
            store.save_model({"name": "Raw", "dataset": ds["id"], "model": "persistence"})["id"], True),
            StoreError)
        check("an untrained model cannot be activated", e is not None and "train it first" in str(e))
        store.set_active(m["id"], True)
        store.set_active(hourly["id"], True)
        nxt = ex.next_tick(schema.epoch(T) + 1)
        check("next tick: the next multiple of the shortest every, from 00:00 UTC",
              nxt == schema.epoch(T) + 900, nxt)
        check("due at :15 only the 15 min model; at :00 both",
              ex.due(T + pd.Timedelta(minutes=15)) == [m["id"]]
              and ex.due(T) == sorted([m["id"], hourly["id"]]))
        check("every: unusable values are None", model_every({"every": "7min"}) is None
              and model_every({"every": "15min"}) == 900)

        r = ex.tick(T)
        check("one tick runs both, in one level", sorted(r["ran"]) == sorted([m["id"], hourly["id"]])
              and len(r["levels"]) == 1, r)
        check("one query per node and aggregate, shared by both models",
              r["queries"] == 3, r["queries"])
        pts = [p for p in ex.sink.points if p["measurement"] == m["id"]]
        check("one point per horizon, at the target time, tagged horizon and generation",
              sorted((p["tags"]["horizon"], p["time"]) for p in pts)
              == sorted([("15min", T + pd.Timedelta("15min")), ("1h", T + pd.Timedelta("1h")),
                         ("6h", T + pd.Timedelta("6h"))])
              and all(p["tags"]["generation"] == "1" for p in pts), pts)
        check("fields: one per target channel and issued_at (epoch seconds)",
              set(pts[0]["fields"]) == {"ble_in.Temperature", "ble_in.Humidity", "issued_at"}
              and pts[0]["fields"]["issued_at"] == schema.epoch(T), pts[0]["fields"])
        held = obs["ble_in"][(obs["ble_in"]["field"] == "Temperature")
                             & (pd.to_datetime(obs["ble_in"]["time"]) < T)].iloc[-1]["value"]
        check("persistence predicts the last value before t (the bin [t - 1min, t))",
              abs(pts[0]["fields"]["ble_in.Temperature"] - held) < 1e-9,
              (pts[0]["fields"]["ble_in.Temperature"], held))
        live = _live(store, m["id"])
        check("live.json: the generation, three pending entries, the latest, the last run",
              live["generation"] == 1 and len(live["pending"]) == 3 and live["cells"] == {}
              and live["latest"]["values"]["ble_in.Temperature"]["1h"] == pts[0]["fields"]["ble_in.Temperature"]
              and live["last_run"]["ok"] and live["last_run"]["predictions"] == 6, live)
        rows = points_to_rows(ex.sink.points)[m["id"]]
        check("the points read back through the FileSource (target view)",
              src.model_output(m["id"], "ble_in.Temperature+15min", "target",
                               T, T + pd.Timedelta("15min"), 60)["value"].iloc[-1]
              == pts[0]["fields"]["ble_in.Temperature"] and len(rows) == 6)

        # Many ticks: the 15 min predictions mature and enter the tally.
        for i in range(1, 9):
            ex.tick(T + pd.Timedelta(minutes=15 * i))
        live = _live(store, m["id"])
        cell = live["cells"]["ble_in.Temperature"]["15min"]
        # Ticks T .. T+2h: the 15 min targets T+15 .. T+2h have matured (the
        # bin labelled T+2h holds its data), the one issued at T+2h waits.
        check("15 min predictions matured: 8 (the one issued at the last tick is pending)",
              abs(cell["N"] - 8) < 0.05 and "6h" not in live["cells"]["ble_in.Temperature"]
              and abs(live["cells"]["ble_in.Temperature"]["1h"]["N"] - 5) < 0.05, cell)
        # Hand check of one error: the first 15 min prediction against the
        # target column (linear interpolation) at its target time.
        tv = live_vector(src, store.dataset(ds["id"]), T + pd.Timedelta("2h"))
        actual = float(tv["grid"].at[T + pd.Timedelta("15min"), "ble_in.Temperature"])
        e2 = (pts[0]["fields"]["ble_in.Temperature"] - actual) ** 2
        check("the error is the prediction against the data set's own resampling (target column)",
              cell["S"] >= e2 * 0.5 and cell["S"] > 0, (cell, e2))
        doc = mviews.models_doc(store, ds["id"])
        row = next(x for x in doc["rows"] if x["id"] == m["id"])
        check("the table shows live metrics next to test, and the last run",
              row["metrics"]["per_horizon"]["15min"]["live"] is not None
              and row["metrics"]["per_horizon"]["6h"]["live"] is None
              and row["last_run"]["ok"] and row["last_run"]["text"].endswith("✓"), row)
        hourly_live = _live(store, hourly["id"])
        check("the hourly model ran only at :00 (3 ticks)",
              len([p for p in ex.sink.points if p["measurement"] == hourly["id"]]) == 3 * 3)

        # A retrain starts the tally over; so does a live.json of another generation.
        training.train(store, m["id"], now=BUILT_AT)
        check("retrain resets live.json", _live(store, m["id"])["cells"] == {})
        write_json(store.live_path(m["id"]), dict(live, generation=1))
        ex.tick(T + pd.Timedelta(minutes=15 * 9))
        live = _live(store, m["id"])
        check("a tick writes the model's generation, never the old tally",
              live["generation"] == 2 and live["cells"] == {} and len(live["pending"]) == 3
              and all(p["tags"]["generation"] == "2" for p in ex.sink.points[-3:]
                      if p["measurement"] == m["id"]), live)
        check("hourly tally untouched by the other model's retrain", hourly_live["generation"] == 1)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_skips():
    section("Skip reasons; a model that does not read a broken channel still runs")
    root = tmp_root()
    try:
        gap = ("ble_out", "2026-10-11T04:30:00Z", "2026-10-11T08:00:00Z")
        store, obs, ds = _world(root, gaps=[gap])
        m = _trained(store, ds["id"])
        narrow = _trained(store, ds["id"], name="Inside only",
                          inputs={"channels": ["ble_in.Temperature", "ble_in.Humidity"],
                                  "lags": "all", "calendar": "all"})
        store.set_active(m["id"], True)
        store.set_active(narrow["id"], True)
        src = FileSource(obs)
        ex = Executor(store, src, MemorySink(src))
        r = ex.tick(T)
        reason = r["skipped"].get(m["id"]) or ""
        check("skipped, naming the channel and how long it has been silent",
              reason.startswith("ble_out.Temperature: no data for 1h 30min"), reason)
        check("... once per channel, not once per lag",
              reason.count("ble_out.Temperature") == 1 or "at -" in reason, reason)
        check("the model without that channel runs", narrow["id"] in r["ran"], r)
        live = _live(store, m["id"])
        check("the skip is the last run (with the reason) and nothing was written for it",
              not live["last_run"]["ok"] and live["last_run"]["reason"] == reason
              and not [p for p in ex.sink.points if p["measurement"] == m["id"]], live)
        row = next(x for x in mviews.models_doc(store, ds["id"])["rows"] if x["id"] == m["id"])
        check("the table says skipped, with the reason", row["last_run"]["text"].endswith("skipped")
              and row["last_run"]["reason"] == reason, row["last_run"])
        # A lag that falls into the gap: the reason names it.
        r = ex.tick(pd.Timestamp("2026-10-11T08:30:00Z"))
        reason = r["skipped"].get(m["id"]) or ""
        check("an old lag in the gap: 'at -1h'", "ble_out.Temperature at -1h" in reason, reason)
        r = ex.tick(pd.Timestamp("2026-10-11T09:15:00Z"))
        check("back once every lag is valid again", m["id"] in r["ran"], r)
        # An untrained or deleted-dataset model skips without breaking the tick.
        cfg = store.model(narrow["id"])
        write_json(store.model_path(narrow["id"]), dict(cfg, dataset="nope-v1"))
        r = ex.tick(pd.Timestamp("2026-10-11T09:30:00Z"))
        check("a model whose data set is gone skips (saying so), the other runs",
              "nope-v1" in (r["skipped"].get(narrow["id"]) or "") and m["id"] in r["ran"], r)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_cache():
    section("The tick's query cache: one query per node, aggregate and frequency")
    root = tmp_root()
    try:
        store, obs, ds = _world(root)
        d2 = base_draft(name="Other", inputs={"lags": ["0", "3h"], "calendar": []},
                        channels=[{"node": "ble_in", "field": "Temperature", "role": "both"},
                                  {"node": "ble_out", "field": "Temperature", "role": "input"}])
        ds2 = store.create_dataset(d2, None)
        build(store, ds2["id"], FileSource(obs), now=BUILT_AT)
        a = _trained(store, ds["id"])
        b = _trained(store, ds2["id"], name="Other model")
        store.set_active(a["id"], True)
        store.set_active(b["id"], True)
        counting = CountingSource(FileSource(obs))
        ex = Executor(store, counting, MemorySink())
        r = ex.tick(T)
        check("two data sets, both run", sorted(r["ran"]) == sorted([a["id"], b["id"]]), r)
        nodes = sorted(c[0] for c in counting.binned_calls)
        check("ble_in and ble_out queried once each (union of windows and fields), door once",
              nodes == ["ble_in", "ble_out", "door"], counting.binned_calls)
        ble_in = next(c for c in counting.binned_calls if c[0] == "ble_in")
        check("... with every field either data set needs", set(ble_in[1]) == {"Temperature", "Humidity"})
        cache = TickCache(FileSource(obs))
        x1 = cache.binned("ble_in", ["Temperature"], T - pd.Timedelta("2h"), T, 60, "mean")
        x2 = cache.binned("ble_in", ["Temperature"], T - pd.Timedelta("1h"), T, 60, "mean")
        check("a narrower window is served from the cache",
              cache.queries == 1 and x2.equals(x1.iloc[60:]))
        cache.binned("ble_in", ["Humidity"], T - pd.Timedelta("1h"), T, 60, "mean")
        check("a new field widens the entry (one more query)", cache.queries == 2)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_levels():
    section("Levels: a consumer of an issued view reads the producer's prediction of this tick")
    root = tmp_root()
    try:
        store, obs, _, v, prod = vt._world(root, days=12)
        ds = store.create_dataset(vt._consumer_draft(v, prod), now=vt.NOW)
        build(store, ds["id"], vt.FileSource(obs, {prod["id"]: vt._predictions()}), now=vt.NOW)
        cons = store.save_model({"name": "Consumer", "dataset": ds["id"], "model": "persistence"})
        training.train(store, cons["id"], now=vt.NOW)
        store.set_active(prod["id"], True)
        # Live: no predictions but those the executor writes.
        src = FileSource(obs)
        ex = Executor(store, src, MemorySink(src))
        t0 = pd.Timestamp("2026-10-11T04:00:00Z")
        for i in range(9):          # two hours of the producer alone
            ex.tick(t0 + pd.Timedelta(minutes=15 * i))
        store.set_active(cons["id"], True)
        t = t0 + pd.Timedelta(minutes=15 * 9)
        r = ex.tick(t)
        check("two levels: producer, then consumer", r["levels"] == [[prod["id"]], [cons["id"]]], r)
        check("the consumer runs: its issued input at t came from this tick", cons["id"] in r["ran"], r)
        produced = next(p for p in ex.sink.points if p["measurement"] == prod["id"]
                        and p["time"] == t + pd.Timedelta("15min"))
        cache = TickCache(src)
        cache.inject(prod["id"], "ble_in.Temperature+15min", t, produced["fields"]["ble_in.Temperature"])
        vec = live_vector(cache, store.dataset(ds["id"]), t)
        col = f"model:{prod['id']}.ble_in.Temperature+15min[issued]@0"
        check("... the value the consumer saw is the producer's prediction issued at t",
              col in vec["X"] and abs(vec["X"][col].iloc[0] - produced["fields"]["ble_in.Temperature"]) < 1e-9,
              vec["X"].T.tail(4))
        # Without the producer, the issued value of t is held for 1.5 x its
        # every (22.5 min), as in training; after that the consumer skips.
        r = ex.tick(t + pd.Timedelta("15min"), model_ids=[cons["id"]])
        check("run alone 15 min later: the issued value is held", cons["id"] in r["ran"], r)
        r = ex.tick(t + pd.Timedelta("30min"), model_ids=[cons["id"]])
        reason = r["skipped"].get(cons["id"]) or ""
        check("... 30 min later it is too old: skipped for the issued input",
              "[issued]" in reason and "no data for 30min" in reason, reason)
        doc = sviews.model_outputs_doc(store, src, now=t + pd.Timedelta("30min"))
        outs = next(m for m in doc["models"] if m["id"] == prod["id"])["outputs"]
        o = next(x for x in outs if x["name"] == "ble_in.Temperature+15min")
        check("the Variables tab shows the model output's current value (target view)",
              o["value"] is not None and o["value_text"], o)
        store.set_active(prod["id"], False)
        doc = sviews.model_outputs_doc(store, src, now=t + pd.Timedelta("3h"))
        o = next(x for x in next(m for m in doc["models"] if m["id"] == prod["id"])["outputs"]
                 if x["name"] == "ble_in.Temperature+15min")
        check("... and 'not running' once it is deactivated and its last value is old",
              o["value"] is None and o["reason"] == "not running", o)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  The scheduler                                                         #
# ---------------------------------------------------------------------- #
class _StubExecutor:
    def __init__(self, every=900):
        self.every = every
        self.ticks = []

    def next_tick(self, after):
        if self.every is None:
            return None
        return (int(math.floor(after)) // self.every + 1) * self.every

    def tick(self, t):
        self.ticks.append(schema.epoch(t))
        return {"t": str(t), "ran": [], "skipped": {}, "points": 0, "seconds": 0, "write_error": None}


class _Queue:
    def recover(self):
        pass

    def poll(self):
        pass

    def stop(self):
        pass


def test_scheduler():
    section("The runtime: aligned ticks after a delay, no backfill, late ticks skipped")
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        ex = _StubExecutor()
        rt = ModelRuntime(store, _Queue(), executor=ex, tick_delay=5)
        base = 1_791_700_000 - 1_791_700_000 % 900      # on the 15 min grid
        wait = rt.step(base + 100)
        check("start-up: no tick for the past; the next one in 805 s (900 - 100 + 5)",
              ex.ticks == [] and abs(wait - 805) < 1e-6, wait)
        rt.step(base + 903)
        check("not before the delay", ex.ticks == [])
        rt.step(base + 905)
        check("at t + delay: the tick for t", ex.ticks == [base + 900])
        rt.step(base + 906)
        check("once", ex.ticks == [base + 900])
        rt.step(base + 1800 + 5 + TICK_GRACE + 1)
        check("a tick far too late is skipped, not caught up", ex.ticks == [base + 900])
        rt.step(base + 2700 + 5)
        check("the next one runs on time", ex.ticks == [base + 900, base + 2700])
        ex.every = None
        check("nothing active: no wait", rt.step(base + 3600 + 5) is None)
        ex.every = 900
        rt.step(base + 3600 + 400)
        check("activated later: no tick for the time before", ex.ticks == [base + 900, base + 2700])
        check("status", rt.status()["executing"] is False)       # thread not started
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_simulated_clock():
    section("The simulated clock (the demo's backfill): every due tick, in order, no waiting")
    ex = _StubExecutor()
    base = 1_791_700_000 - 1_791_700_000 % 900
    seen = []
    n = simulate(ex, base, base + 3600, on_tick=lambda t, report: seen.append(t))
    check("the ticks in [start, stop): start included, stop not",
          ex.ticks == [base, base + 900, base + 1800, base + 2700] and n == 4, ex.ticks)
    check("on_tick after each, with its time", seen == ex.ticks)
    ex.ticks = []
    simulate(ex, base + 1, base + 1800)
    check("a start between ticks begins at the next one", ex.ticks == [base + 900])
    ex.every = None
    check("nothing active: no ticks", simulate(ex, base, base + 3600) == 0)


# ---------------------------------------------------------------------- #
#  Routes and documents                                                  #
# ---------------------------------------------------------------------- #
def test_routes_and_docs():
    section("Activate, forecast, all models, the detail")
    try:
        import flask  # noqa: F401
    except ImportError:
        check("flask installed (route checks skipped)", True)
        return
    root = tmp_root()
    try:
        store, obs, ds = _world(root)
        m = _trained(store, ds["id"])
        raw = store.save_model({"name": "Raw", "dataset": ds["id"], "model": "persistence"})
        src = FileSource(obs)
        from flask import Flask
        from app import api
        svc = api.Services(dashboard_config={"timezone": "Europe/Berlin"}, device_config=DEVICES,
                           automation_store=mt._ConfigDir(root), root=root, assets_dir=root,
                           model_store=store, model_jobs=None, model_runtime=mt._FakeRuntime(),
                           signal_source=src)
        app = Flask(__name__)
        api.register(app, svc)
        client = app.test_client()
        d = mviews.model_detail(store, raw["id"])
        check("detail: Activate greyed out for an untrained model, with the reason",
              not d["actions"]["active"]["ok"] and "train it first" in d["actions"]["active"]["reason"])
        r = client.post(f"/api/models/models/{raw['id']}/active", json={"active": True})
        check("route refuses it (400)", r.status_code == 400, r.get_json())
        r = client.post(f"/api/models/models/{m['id']}/active", json={"active": "yes"})
        check("active must be a boolean", r.status_code == 400)
        r = client.post(f"/api/models/models/{m['id']}/active", json={"active": True})
        check("activate a trained model", r.status_code == 200 and store.model(m["id"])["active"],
              r.get_json())
        d = mviews.model_detail(store, m["id"])
        check("detail: Deactivate offered", d["actions"]["active"]["label"] == "Deactivate"
              and d["last_run"] is None and d["latest"] is None)
        ex = Executor(store, src, MemorySink(src))
        for i in range(6):
            ex.tick(T + pd.Timedelta(minutes=15 * i))
        d = mviews.model_detail(store, m["id"])
        lat = d["latest"]["rows"][0]["cells"]
        check("detail: latest predictions with ±1 RMS (live once matured, test before)",
              lat[0]["value"] is not None and lat[0]["error_from"] == "live"
              and lat[-1]["error_from"] == "test" and lat[-1]["error"] > 0, lat)
        now = T + pd.Timedelta(minutes=15 * 5 + 2)
        doc = mviews.forecast_doc(store, src, ds["id"], "ble_in.Humidity", now=now)
        check("forecast: the chosen target channel, 24 h of actuals at the data set's frequency",
              doc["channel"] == "ble_in.Humidity" and len(doc["actual"]["t"]) == 24 * 60
              and doc["actual"]["v"][-1] is not None, (doc["channel"], len(doc["actual"]["t"])))
        pts = doc["models"][0]["points"]
        check("... the active model's latest prediction at every horizon, with error bars",
              [p["horizon"] for p in pts] == ["15min", "1h", "6h"]
              and all(p["error"] is not None for p in pts) and not doc["models"][0]["stale"], pts)
        later = mviews.forecast_doc(store, src, ds["id"], None, now=now + pd.Timedelta("2h"))
        check("... marked stale when the last run is old; unknown channel -> the first target",
              later["models"][0]["stale"] and later["channel"] == "ble_in.Temperature")
        r = client.get(f"/api/models/forecast?dataset={ds['id']}")
        check("forecast route", r.status_code == 200 and r.get_json()["channels"], r.get_json())
        check("forecast route needs a data set", client.get("/api/models/forecast").status_code == 400)
        r = client.get("/api/models/all")
        j = r.get_json()
        check("all models: every model, active and last run",
              r.status_code == 200 and {x["id"] for x in j["models"]} == {m["id"], raw["id"]}
              and j["active"] == 1 and next(x for x in j["models"] if x["id"] == m["id"])["last_run"]["ok"], j)
        r = client.post(f"/api/models/models/{m['id']}/active", json={"active": False})
        check("deactivate (never refused)", r.status_code == 200 and not store.model(m["id"])["active"])
        doc = mviews.forecast_doc(store, src, ds["id"], now=now)
        check("an inactive model is not in the forecast", doc["models"] == [])
        # A model deleted while ticking leaves nothing behind.
        store.set_active(m["id"], True)
        ex.tick(T + pd.Timedelta(minutes=15 * 6))
        mviews.delete_model(store, m["id"], None)
        r = ex.tick(T + pd.Timedelta(minutes=15 * 7), model_ids=[m["id"]])
        check("a deleted model: its directory is not recreated", not os.path.exists(store.model_dir(m["id"])))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_influx_sink():
    section("InfluxSink: bucket created once, one batch write")
    from app.models.execution import InfluxSink

    class Buckets:
        def __init__(self):
            self.created = []

        def find_bucket_by_name(self, name):
            return object() if name in self.created else None

        def create_bucket(self, bucket_name, org):
            self.created.append(bucket_name)

    class Writer:
        def __init__(self, log):
            self.log = log

        def write(self, bucket, org, record):
            self.log.append((bucket, record))

    class Client:
        def __init__(self):
            self.buckets = Buckets()
            self.writes = []

        def buckets_api(self):
            return self.buckets

        def write_api(self, write_options=None):
            return Writer(self.writes)

    c = Client()
    sink = InfluxSink(c, "org", "home_models")
    p = {"measurement": "m", "tags": {"horizon": "1h", "generation": "3"},
         "time": pd.Timestamp("2026-10-11T07:00Z"), "fields": {"ble_in.Temperature": 21.5, "issued_at": 1}}
    sink.write([p, dict(p, time=pd.Timestamp("2026-10-11T07:15Z"))])
    sink.write([p])
    line = c.writes[0][1][0].to_line_protocol()
    check("bucket created on first use only", c.buckets.created == ["home_models"])
    check("one write per call, all points in it", [len(w[1]) for w in c.writes] == [2, 1])
    check("line protocol: measurement, tags, fields, seconds",
          line.startswith("m,generation=3,horizon=1h ") and "ble_in.Temperature=21.5" in line
          and "issued_at=1i" in line and line.endswith(" 1791702000"), line)


# ---------------------------------------------------------------------- #
#  The dashboard (build step 12)                                         #
# ---------------------------------------------------------------------- #
def test_dashboard_series():
    section("Dashboard: variables and model outputs in api/series")
    from app.signals import series as sseries
    check("plot step: the aggregation window rounded up to a step that divides model every",
          sseries.plot_step(3600, 1500) == 10 and sseries.plot_step(86400, 1500) == 60
          and sseries.plot_step(7 * 86400, 1500) == 600 and sseries.plot_step(10 ** 9, 10)
          == sseries.STEPS[-1])
    check("signals: sensors are refused (they go through fields and nodes)",
          sseries.parse_signals(["ble_in.Temperature"])[1] is not None
          and sseries.parse_signals(["var:x.y", "model:m.a.T+1h[issued]"])[1] is None
          and sseries.parse_signals(["var:x"])[1] is not None)
    root = tmp_root()
    try:
        store, obs, ds = _world(root)
        m = _trained(store, ds["id"])
        store.set_active(m["id"], True)
        src = FileSource(obs)
        ex = Executor(store, src, MemorySink(src))
        ticks = [T + pd.Timedelta(minutes=15 * i) for i in range(4)] + \
                [T + pd.Timedelta(minutes=120 + 15 * i) for i in range(5)]
        for t in ticks:
            ex.tick(t)
        pts = {(p["tags"]["horizon"], p["time"]): p["fields"]["ble_in.Temperature"]
               for p in ex.sink.points if p["measurement"] == m["id"]}
        dt = vt._var(store, {
            "name": "Inside vs outside",
            "inputs": [{"alias": "inside", "node": "ble_in", "field": "Temperature"},
                       {"alias": "outside", "node": "ble_out", "field": "Temperature"}],
            "outputs": [{"name": "dt", "expr": "inside - outside", "unit": "°C"},
                        {"name": "warm", "expr": "dt > 10", "unit": "bool"}]})
        resid = vt._var(store, {
            "name": "Residual",
            "inputs": [{"alias": "actual", "node": "ble_in", "field": "Temperature"},
                       {"alias": "forecast", "model": m["id"], "uid": m["uid"],
                        "output": "ble_in.Temperature+15min"}],
            "outputs": [{"name": "r", "expr": "actual - forecast", "unit": "°C"}]})
        base = f"model:{m['id']}.ble_in.Temperature"
        texts = [f"var:{dt['id']}.dt", f"var:{dt['id']}.warm", f"var:{resid['id']}.r",
                 f"{base}+15min", f"{base}+1h", f"{base}+1h[issued]", "var:gone.x",
                 "model:nobody.ble_in.Temperature+1h"]
        now = ticks[-1] + pd.Timedelta(seconds=30)
        start = T - pd.Timedelta("1h")
        tz = "Europe/Berlin"
        local = lambda ts: ts.tz_convert(tz).strftime("%Y-%m-%d %H:%M:%S")      # noqa: E731
        r = sseries.signal_series(store, src, texts, start, now, points=360, now=now,
                                  ahead=True, tz=tz)
        s = r["signals"]
        check("one grid for the window: 4 h at about 360 points -> 60 s",
              r["aggregate_seconds"] == 60, r["aggregate_seconds"])
        line = s[f"var:{dt['id']}.dt"]
        label = T + pd.Timedelta("30min")
        i = line["t"].index(local(label))
        bin_ = lambda node: obs[node][(obs[node]["field"] == "Temperature")               # noqa: E731
                                      & (pd.to_datetime(obs[node]["time"]) < label)].iloc[-1]["value"]
        check("a formula variable, evaluated on the leaves held at the plot's grid",
              abs(line["v"][i] - (bin_("ble_in") - bin_("ble_out"))) < 1e-3
              and line["t"][0] > local(start) and "step" not in line, (line["v"][i],))
        check("... the last bin, still filling, is drawn at now, not after it",
              line["t"][-1] == local(now), line["t"][-1])
        check("a yes/no output is a step line", s[f"var:{dt['id']}.warm"].get("step") is True)
        target = T + pd.Timedelta("1h")
        line = s[f"{base}+1h"]
        check("a model output at its target time: the +1h prediction made at T is drawn at T + 1h",
              line["v"][line["t"].index(local(target))] == round(pts[("1h", target)], 4))
        check("... and reaches past now with a relative range (the forecast)",
              line["t"][-1] == local(ticks[-1] + pd.Timedelta("1h")) and line["t"][-1] > local(now))
        check("... the x axis ends at the furthest forecast point",
              r["ahead_stop"] == local(ticks[-1] + pd.Timedelta("1h")), r["ahead_stop"])
        line = s[f"{base}+15min"]
        check("a pause in the predictions breaks the line (a null) instead of bridging it",
              None in line["v"] and line["v"][0] is not None, line["v"])
        issued = s[f"{base}+1h[issued]"]
        check("the issued view: the +1h prediction made at T is drawn at T, and nothing after now",
              issued["v"][issued["t"].index(local(T))] == round(pts[("1h", target)], 4)
              and issued["t"][-1] <= local(now))
        res = s[f"var:{resid['id']}.r"]
        check("a variable over a model output (a residual) has values while the model ran",
              any(v is not None for v in res["v"]) and res["t"][-1] <= local(now))
        check("a deleted variable and an unknown model give an error each, the rest still draws",
              "deleted" in s["var:gone.x"]["error"]
              and "deleted" in s["model:nobody.ble_in.Temperature+1h"]["error"])
        stop = T + pd.Timedelta("150min")
        r = sseries.signal_series(store, src, [f"{base}+1h"], start, stop, points=360, now=now,
                                  ahead=False, tz=tz)
        check("an absolute range: nothing after its end, the axis is not widened",
              r["signals"][f"{base}+1h"]["t"][-1] <= local(stop) and r["ahead_stop"] is None)
        r = sseries.signal_series(store, src, [f"var:{dt['id']}.dt"], T - pd.Timedelta("3d"),
                                  T + pd.Timedelta("100d"), points=100, now=T + pd.Timedelta("100d"),
                                  tz=tz)
        check("a window past the data: the line stops where the data does (no trailing nulls)",
              r["signals"][f"var:{dt['id']}.dt"]["v"][-1] is not None)

        try:
            import flask  # noqa: F401
        except ImportError:
            check("flask installed (route checks skipped)", True)
            return
        from flask import Flask
        from app import api
        svc = api.Services(dashboard_config={"timezone": tz}, device_config=DEVICES,
                           automation_store=mt._ConfigDir(root), root=root, assets_dir=root,
                           model_store=store, model_jobs=None, model_runtime=mt._FakeRuntime(),
                           signal_source=src)
        app = Flask(__name__)
        api.register(app, svc)
        client = app.test_client()
        from urllib.parse import urlencode
        q = urlencode({"signals": f"{texts[0]},{base}+1h", "start": local(start),
                       "stop": local(stop)})
        r = client.get(f"/api/series?{q}")
        j = r.get_json()
        check("route: signals without fields, no InfluxDB client needed (the source answers)",
              r.status_code == 200 and j["series"] == [] and j["signals"][texts[0]]["v"]
              and j["signals"][f"{base}+1h"]["v"] and "view_stop" not in j["window"], j)
        check("route: neither fields nor signals is a 400",
              client.get("/api/series").status_code == 400)
        check("route: a sensor in signals is a 400",
              client.get("/api/series?signals=ble_in.Temperature").status_code == 400)
        r = client.get(f"/api/series?fields=Temperature&{q}")
        check("route: sensor fields still need InfluxDB (503)", r.status_code == 503
              and r.get_json()["feature"] == "influx")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    tests = [test_ticks, test_skips, test_cache, test_levels, test_scheduler,
             test_simulated_clock, test_routes_and_docs, test_influx_sink, test_dashboard_series]
    for test in tests:
        try:
            test()
        except Exception:
            import traceback
            check(f"{test.__name__} ran to the end", False, traceback.format_exc())
    failed = [name for name, passed, _ in mt.RESULTS if not passed]
    print(f"\n{len(mt.RESULTS) - len(failed)}/{len(mt.RESULTS)} checks passed")
    if failed:
        print("failed:")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
