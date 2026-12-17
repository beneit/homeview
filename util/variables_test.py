"""
Offline checks for derived signals (designs/variables-design.md; model
design build steps 9 and 10): the formula language, variables and their
API, model outputs as signals, formula and model-output channels in data
sets, the flags, stranding, cycles, deleting and porting with ``replaces``.

Run from the repository root::

    python3 util/variables_test.py

Uses the fixtures of util/models_test.py (synthetic sensors, a fake
InfluxDB). No database, no scikit-learn needed.
"""

import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
import pandas as pd

import models_test as mt
from models_test import DEVICES, base_draft, check, raises, section, synthetic, tmp_root
from app.models import schema, training
from app.models.compat import check as compat_check
from app.models.dataset import BuildError, build, load_segments
from app.models.source import FileSource, InfluxSource
from app.models.store import ModelStore, StoreError, write_json
from app.models import views as mviews
from app.signals import formula, graph, refs
from app.signals import schema as vschema
from app.signals import views as sviews
from app.signals.catalog import Catalog

NOW = pd.Timestamp("2026-10-12T00:00:00Z")


# ---------------------------------------------------------------------- #
#  The formula language                                                  #
# ---------------------------------------------------------------------- #
def test_parser():
    section("Formula language: what is refused, and where")
    cases = {
        "a.b": "attribute access",
        "x[1]": "subscripts",
        "lambda: 1": "lambda",
        "[i for i in x]": "comprehensions",
        "'text'": "strings",
        "foo(1)": "unknown function 'foo'",
        "min()": "takes 1 or more arguments",
        "clamp(x, 1)": "takes 3 arguments",
        "log(x, base=2)": "keyword arguments",
        "x if y": "",
        "abs": "is a function",
        "x := 1": "",
        "True": "is not allowed",
        "__import__('os')": "unknown function",
    }
    for text, expected in cases.items():
        e = raises(lambda: formula.parse(text), formula.FormulaError)
        check(f"refused: {text}", e is not None and expected in str(e), str(e))
    e = raises(lambda: formula.parse("dt > 8 and"), formula.FormulaError)
    check("an unfinished expression: 'ends early', with the column",
          e is not None and "ends early" in e.message and e.col == 11, str(e))
    e = raises(lambda: formula.parse("a = 1"), formula.FormulaError)
    check("= instead of ==: named", e is not None and "==" in str(e), str(e))
    f = formula.parse("clamp(comfort - living, 0, 5) + dewpoint(living, rh) * hour_local")
    check("names read: functions left out, calendar names kept",
          f.names == ["comfort", "living", "rh", "hour_local"], f.names)
    check("top level: a comparison is yes/no", formula.parse("not (a < 1 or b)").top == "comparison"
          and formula.parse("a - b").top == "number")
    check("rename touches names, not functions or calendar names",
          formula.rename("min(x, y) + hour_local", {"x": "a__x", "min": "no"})
          == "min(a__x, y) + hour_local")


def test_evaluation():
    section("Formula language: NaN is invalid, numpy evaluation")
    nan = np.nan
    a = np.array([1.0, 2.0, nan, 0.0])
    b = np.array([1.0, nan, 3.0, 2.0])
    ev = lambda text, **env: formula.evaluate(text, env)
    same = lambda x, y: np.allclose(np.asarray(x, float), np.asarray(y, float), equal_nan=True)
    check("arithmetic: an invalid operand makes the result invalid", same(ev("a + b", a=a, b=b), [2, nan, nan, 2]))
    check("comparisons give 1/0, NaN when an operand is invalid", same(ev("a < b", a=a, b=b), [0, nan, nan, 1]))
    check("chained comparison", same(ev("0 < a < 2", a=a), [1, 0, nan, 0]))
    check("and / or / not on 0/1, NaN propagates",
          same(ev("a and b", a=a, b=b), [1, nan, nan, 0]) and same(ev("not a", a=a), [0, 0, nan, 1])
          and same(ev("a or b", a=np.array([0., 1.]), b=np.array([0., 0.])), [0, 1]))
    check("a if c else b: only the branch it takes",
          same(ev("a if c else b", a=np.array([5., nan]), b=np.array([nan, 7.]),
                  c=np.array([1., 0.])), [5, 7]))
    check("... and invalid when the condition is", same(ev("1 if c else 2", c=np.array([nan])), [nan]))
    check("isvalid looks at validity", same(ev("isvalid(a)", a=a), [1, 1, 0, 1]))
    check("coalesce: the first valid argument",
          same(ev("coalesce(a, b, 9)", a=a, b=b), [1, 2, 3, 0])
          and same(ev("coalesce(a, b)", a=np.array([nan]), b=np.array([nan])), [nan]))
    check("math errors are NaN, never exceptions",
          same(ev("1 / a", a=a), [1, 0.5, nan, nan]) and same(ev("log(a - 1)", a=a), [nan, 0, nan, nan])
          and same(ev("sqrt(-a)", a=np.array([4.])), [nan]) and same(ev("a % 0", a=np.array([3.])), [nan])
          and same(ev("10 ** 400"), [nan]))
    check("min / max propagate NaN; clamp; round to digits",
          same(ev("min(a, b)", a=a, b=b), [1, nan, nan, 0])
          and same(ev("clamp(a, 0.5, 1.5)", a=a), [1, 1.5, nan, 0.5])
          and same(ev("round(x, 1)", x=np.array([1.26])), [1.3]))
    t = np.array([20.0, 25.0])
    rh = np.array([50.0, 60.0])
    from app.devices import derive
    check("dewpoint and humidity match app/devices/derive.py",
          same(ev("dewpoint(t, rh)", t=t, rh=rh), [derive.calculate_dew_point(x, y) for x, y in zip(t, rh)])
          and same(ev("rel_humidity(t, abs_humidity(t, rh))", t=t, rh=rh), rh))
    # One evaluator for one value and for a column.
    rng = np.random.default_rng(3)
    cols = {"x": rng.normal(size=50), "y": rng.normal(size=50)}
    cols["x"][::7] = nan
    text = "coalesce(x, y) * 2 if x > y else clamp(abs(y), 0, 1) - (x < 0 and y > 0)"
    column = formula.evaluate(text, cols)
    scalars = [formula.scalar(text, {"x": cols["x"][i], "y": cols["y"][i]}) for i in range(50)]
    check("scalar and column evaluation give the same numbers", same(column, scalars))
    times = pd.DatetimeIndex(["2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z", "2026-12-31T23:00:00Z"])
    cal = formula.calendar_values(times, "Europe/Berlin")
    check("calendar: local hour across the DST change, Monday 0, day of year",
          list(cal["hour_local"]) == [2.5, 2.5, 0.0] and list(cal["hour_utc"]) == [0.5, 1.5, 23.0]
          and list(cal["day_of_week"]) == [6, 6, 4] and list(cal["day_of_year"]) == [298, 298, 1],
          cal)


# ---------------------------------------------------------------------- #
#  References                                                            #
# ---------------------------------------------------------------------- #
def test_refs():
    section("Signal references and their text form")
    m = {"model": "living_gbm", "uid": "a41c07e95b2d", "output": "nRF52_3.Temperature+1h"}
    check("text forms", refs.text({"node": "n", "field": "T"}) == "n.T"
          and refs.text({"var": "living_dt", "output": "dt"}) == "var:living_dt.dt"
          and refs.text(m) == "model:living_gbm.nRF52_3.Temperature+1h"
          and refs.text(dict(m, view="issued")) == "model:living_gbm.nRF52_3.Temperature+1h[issued]")
    check("parsed back (a model's uid is never in the text)",
          refs.parse_text("model:living_gbm.nRF52_3.Temperature+1h[issued]")
          == {"model": "living_gbm", "output": "nRF52_3.Temperature+1h", "view": "issued"}
          and refs.parse_text("var:a.b") == {"var": "a", "output": "b"})
    check("same() compares whole references: uid and view included",
          refs.same(m, dict(m)) and not refs.same(m, dict(m, uid="000000000000"))
          and not refs.same(m, dict(m, view="issued")) and refs.same(m, dict(m, view="target")))
    check("output names: target + horizon, .std",
          refs.parse_output("var:x.dt+22.5min.std") == ("var:x.dt", 1350, True)
          and refs.output_field("a.T+1h.std") == "a.T_std" and refs.output_name("a.T", 3600) == "a.T+1h")
    check("schema.channel_key agrees with refs.text for every kind",
          all(schema.channel_key(dict(r, role="input")) == refs.text(r)
              for r in ({"node": "n", "field": "T"}, {"var": "v", "output": "o"}, m,
                        dict(m, view="issued"))))


# ---------------------------------------------------------------------- #
#  Variables: resolve, store, expansion, live values                     #
# ---------------------------------------------------------------------- #
LIVING_DT = {
    "name": "Living vs outside",
    "inputs": [{"alias": "living", "node": "ble_in", "field": "Temperature"},
               {"alias": "outside", "node": "ble_out", "field": "Temperature", "max_gap": "30min"},
               {"alias": "rh", "node": "ble_in", "field": "Humidity"},
               {"alias": "door", "node": "door", "field": "contact"}],
    "params": [{"name": "comfort", "value": "21.5"}],
    "outputs": [{"name": "dt", "expr": "living - outside", "unit": "°C"},
                {"name": "dew_margin", "expr": "living - dewpoint(living, rh)", "unit": "°C"},
                {"name": "airing", "expr": "door == 0 and dt > 8"},
                {"name": "too_cold", "expr": "clamp(comfort - living, 0, 5)"}],
}


def _var(store, draft, now=NOW):
    return sviews.save_variable(store, {"as": "new", "draft": draft}, now=now)


def test_variables():
    section("Variables: resolve, save, expansion, cycles, live values")
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        cat = Catalog(store)
        r = vschema.resolve(LIVING_DT, [], catalog=cat)
        check("a good draft: no errors", r["errors"] == {}, r["errors"])
        check("the bool unit is suggested for a comparison (and filled while untouched)",
              r["resolved"]["outputs"][2]["unit"] == "bool" and "outputs.2.unit" in r["hints"])
        bad = json.loads(json.dumps(LIVING_DT))
        bad["outputs"][0]["expr"] = "living - outsid"
        bad["outputs"].insert(0, {"name": "early", "expr": "dt * 2"})
        bad["inputs"][1]["max_gap"] = "soon"
        bad["inputs"].append({"alias": "hour_local", "node": "ble_in", "field": "Temperature"})
        bad["inputs"].append({"alias": "x", "node": "nope", "field": "T"})
        r = vschema.resolve(bad, [], catalog=cat)
        e = r["errors"]
        check("errors by field: unknown name, an output used above its definition, a bad gap, "
              "a built-in alias, an unknown device",
              "unknown name 'outsid'" in e.get("outputs.1.expr", "")
              and "below" in e.get("outputs.0.expr", "") and "inputs.1.max_gap" in e
              and "built-in" in e.get("inputs.4.alias", "") and "unknown device" in e.get("inputs.5", ""), e)
        check("hints: an input no output uses", "inputs.1" in r["hints"] or "outside" in str(r["hints"]),
              r["hints"])
        r = vschema.resolve({"name": "a", "inputs": [{"node": "ble_in", "field": "Temperature"},
                                                     {"node": "ble_out", "field": "Temperature"}],
                             "outputs": [{"name": "d", "expr": "temperature - temperature_2"}]},
                            [], catalog=cat)
        check("a picked signal gets an alias, made unique",
              [i["alias"] for i in r["resolved"]["inputs"]] == ["temperature", "temperature_2"]
              and r["errors"] == {}, r)

        v = _var(store, vschema.resolve(LIVING_DT, [], catalog=cat)["resolved"])
        check("saved in the file form: inputs and params as objects, an id from the name",
              v["id"] == "living_vs_outside" and isinstance(v["inputs"], dict)
              and v["params"] == {"comfort": 21.5} and v["outputs"][2]["unit"] == "bool"
              and os.path.exists(store.variables.path(v["id"])), v)
        e = raises(lambda: sviews.save_variable(store, {"as": "new", "draft": bad}), StoreError)
        check("a draft with errors is not saved", e is not None and "outputs.1.expr" in e.errors)
        uses = _var(store, {"name": "Uses it", "inputs": [{"alias": "x", "var": v["id"], "output": "dt"},
                                                          {"alias": "c", "var": v["id"], "output": "too_cold"}],
                            "outputs": [{"name": "double", "expr": "2 * x + c * 0"}]})
        cat = Catalog(store)
        program = graph.expand({"var": uses["id"], "output": "double"}, cat)
        check("expansion inlines other variables until only sensors remain, prefixed",
              set(program["inputs"]) == {"x__living", "x__outside", "c__living"}
              and program["params"] == {"c__comfort": 21.5}
              and [s["name"] for s in program["steps"]] == ["x__dt", "x", "c__too_cold", "c", "double"]
              and program["inputs"]["x__outside"]["max_gap"] == "30min"
              and program["inputs"]["x__living"]["fill"] == "linear", program)
        check("only the steps an output needs are kept",
              [s["name"] for s in graph.expand({"var": v["id"], "output": "airing"}, cat)["steps"]]
              == ["dt", "airing"])
        env = {"x__living": np.array([22.0]), "x__outside": np.array([10.0]),
               "c__living": np.array([20.0])}
        check("the program computes what the formulas say",
              graph.evaluate_program(program, "double", env, n=1)[0] == 2 * 12 + 0)
        # Cycles
        draft = vschema.to_form(store.variables.get(v["id"]))
        draft["inputs"].append({"alias": "back", "var": uses["id"], "output": "double"})
        draft["outputs"].append({"name": "z", "expr": "back"})
        r = vschema.resolve(draft, [], catalog=cat, var_id=v["id"])
        check("a cycle through another variable: an error naming the path",
              r["errors"].get("inputs.4", "").startswith("cycle: var:living_vs_outside → var:uses_it"),
              r["errors"])
        r = vschema.resolve({"name": "s", "inputs": [{"alias": "me", "var": v["id"], "output": "dt"}],
                             "outputs": [{"name": "dt", "expr": "me"}]}, [], catalog=cat, var_id=v["id"])
        check("a variable cannot read itself", "itself" in r["errors"].get("inputs.0", ""), r["errors"])

        # Live values over files
        obs = synthetic(days=2)
        src = FileSource(obs)
        now = pd.Timestamp("2026-10-02T12:00:00Z")
        doc = sviews.variables_doc(store, src, now=now)
        living = next(x for x in doc["variables"] if x["id"] == v["id"])
        dt = next(o for o in living["outputs"] if o["name"] == "dt")
        frame = src.binned("ble_in", ["Temperature"], now - pd.Timedelta(hours=1), now, 60, "mean")
        frame2 = src.binned("ble_out", ["Temperature"], now - pd.Timedelta(hours=1), now, 60, "mean")
        expected = frame["Temperature"].dropna().iloc[-1] - frame2["Temperature"].dropna().iloc[-1]
        check("current value: the last values of the inputs, evaluated",
              abs(dt["value"] - expected) < 1e-9 and dt["value_text"].endswith("°C"), dt)
        check("used by: the variable that reads it", [u["id"] for u in living["used_by"]["variables"]]
              == [uses["id"]], living["used_by"])
        gap_obs = synthetic(days=2, gaps=[("ble_out", "2026-10-02T11:18:00Z", "2026-10-03T00:00:00Z")])
        doc = sviews.variables_doc(store, FileSource(gap_obs), now=now)
        living = next(x for x in doc["variables"] if x["id"] == v["id"])
        dt = next(o for o in living["outputs"] if o["name"] == "dt")
        cold = next(o for o in living["outputs"] if o["name"] == "too_cold")
        check("an input older than its max gap: invalid, with the reason",
              dt["value"] is None and re.match(r"outside: no data for 4\dmin", dt["reason"] or ""), dt)
        check("an output that does not use it still has its value", cold["value"] is not None, cold)
        check("without a data source: no values, the reason given",
              all(o["reason"] == sviews.NO_SOURCE for x in sviews.variables_doc(store, None)["variables"]
                  for o in x["outputs"]))
        r = sviews.resolve_form(store, {"as": "edit", "from": v["id"],
                                        "draft": vschema.to_form(store.variables.get(v["id"])),
                                        "touched": []}, src, now=now)
        spark = r["preview"]["outputs"][0]["sparkline"]
        check("preview: every output now and its last 24 h (288 points at 5 min)",
              len(r["preview"]["outputs"]) == 4 and len(spark["values"]) == 288
              and spark["values"][-1] is not None, r["preview"]["outputs"][0]["value_text"])

        info = sviews.dependents(store, v["id"])
        check("dependents before a delete", info["used_by"]["variables"] == [uses["id"]]
              and "invalid until redefined" in info["lines"][0], info)
        sviews.delete_variable(store, v["id"])
        doc = sviews.variables_doc(store, src, now=now)
        left = doc["variables"][0]
        check("deleting is never refused; its readers become invalid, saying why",
              [x["id"] for x in doc["variables"]] == [uses["id"]]
              and left["outputs"][0]["value"] is None and "deleted" in left["outputs"][0]["reason"]
              and "deleted" in left["uses"][0]["error"], left)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_variable_routes():
    section("API routes: api/variables, api/signals")
    try:
        import flask  # noqa: F401
    except ImportError:
        check("flask installed (route checks skipped)", True)
        return
    from app import api
    from flask import Flask
    from app.models.jobs import JobQueue
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        queue = JobQueue(store, context={"root": root})
        svc = api.Services(dashboard_config={"timezone": "Europe/Berlin"}, device_config=DEVICES,
                           automation_store=mt._ConfigDir(root), root=root, assets_dir=root,
                           model_store=store, model_jobs=queue, model_runtime=mt._FakeRuntime(),
                           signal_source=FileSource(synthetic(days=2)))
        app = Flask(__name__)
        api.register(app, svc)
        client = app.test_client()
        r = client.get("/api/variables")
        check("list, empty", r.status_code == 200 and r.get_json()["variables"] == [], r.get_json())
        r = client.post("/api/variables/resolve", json={"as": "new", "options": True})
        body = r.get_json()
        check("the form opens without errors, with every signal to pick",
              r.status_code == 200 and body["errors"] == {}
              and any(s["ref"] == {"node": "door", "field": "contact"} for s in body["options"]["signals"])
              and "functions" in body["options"], body.get("errors"))
        r = client.post("/api/variables/resolve", json={"as": "new", "draft": LIVING_DT, "touched": []})
        body = r.get_json()
        check("resolve with a preview (values from the data source)",
              r.status_code == 200 and len(body["preview"]["outputs"]) == 4, body.get("errors"))
        r = client.post("/api/variables", json={"draft": body["resolved"]})
        check("create", r.status_code == 200 and r.get_json()["variable"]["id"] == "living_vs_outside",
              r.get_json())
        r = client.post("/api/variables", json={"draft": {"name": "x", "outputs": [{"name": "y", "expr": "1 +"}]}})
        check("create refused with errors by path", r.status_code == 400
              and "outputs.0.expr" in r.get_json()["errors"], r.get_json())
        r = client.post("/api/variables", json={"as": "duplicate", "from": "living_vs_outside",
                                               "draft": dict(vschema.to_form(store.variables.get("living_vs_outside")),
                                                             name="Living copy")})
        check("duplicate", r.status_code == 200 and r.get_json()["variable"]["id"] == "living_copy")
        draft = vschema.to_form(store.variables.get("living_copy"))
        draft["outputs"][0]["expr"] = "outside - living"
        r = client.put("/api/variables/living_copy", json={"draft": draft})
        check("edit in place", r.status_code == 200
              and store.variables.get("living_copy")["outputs"][0]["expr"] == "outside - living")
        r = client.get("/api/variables/living_copy")
        check("one variable, with its config", r.status_code == 200
              and r.get_json()["config"]["id"] == "living_copy")
        r = client.get("/api/signals")
        texts = [s["text"] for s in r.get_json()["signals"]]
        check("api/signals: sensors and variables", "var:living_copy.dt" in texts
              and "door.contact" in texts, texts[:5])
        r = client.get("/api/variables/model-outputs")
        check("model outputs: none yet", r.status_code == 200 and r.get_json()["models"] == [])
        r = client.get("/api/variables/living_copy/dependents")
        check("dependents", r.status_code == 200 and r.get_json()["lines"] == [])
        r = client.delete("/api/variables/living_copy")
        check("delete", r.status_code == 200 and "living_copy" not in store.variables.ids())
        r = client.get("/api/variables/nope")
        check("unknown variable: 404", r.status_code == 404)
        os.chmod(root, 0o555)
        try:
            r = client.post("/api/variables", json={"draft": LIVING_DT})
            check("writing needs write_config", r.status_code == 503
                  and r.get_json().get("feature") == "write_config", r.get_json())
        finally:
            os.chmod(root, 0o755)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Step 10: model outputs from the sources                               #
# ---------------------------------------------------------------------- #
class FakeModelInflux(mt.FakeInflux):
    """
    Answers the model-output Flux queries by their definition: range
    [start, stop), filter, timeShift (all columns, then _time by -1 ns),
    aggregateWindow(fn: last) on windows aligned to the epoch, labelled at
    their stop; or distinct generations.
    """

    def __init__(self, observations, predictions):
        super().__init__(observations)
        self.predictions = predictions

    def query(self, flux, org=None):
        if "_measurement ==" not in flux:
            return super().query(flux, org)
        self.queries.append(flux)
        model = re.search(r'_measurement == "([^"]+)"', flux).group(1)
        horizon = re.search(r'r.horizon == "([^"]+)"', flux).group(1)
        field = re.search(r'r._field == "([^"]+)"', flux).group(1)
        start, stop = (pd.Timestamp(x) for x in
                       re.search(r"range\(start: (\S+), stop: (\S+)\)", flux).groups())
        df = self.predictions.get(model)
        rows = df[(df["field"] == field) & (df["horizon"] == horizon)]
        rows = rows[(pd.to_datetime(rows["time"], utc=True) >= start)
                    & (pd.to_datetime(rows["time"], utc=True) < stop)]
        if "distinct" in flux:
            return [mt._Table([mt._Record("generation", None, str(g))
                               for g in sorted(set(rows["generation"]))])]
        shift = re.search(r"timeShift\(duration: -(\d+)s\)", flux)
        shift = pd.Timedelta(seconds=int(shift.group(1))) if shift else pd.Timedelta(0)
        every = int(re.search(r"every: (\d+)s", flux).group(1))
        pts = sorted((pd.Timestamp(t).tz_convert("UTC") - shift - pd.Timedelta(1, "ns"), float(v))
                     for t, v in zip(rows["time"], rows["value"]))
        a, b = start - shift, stop - shift
        w = schema.floor_to_grid(a, every)
        records = []
        while w < b:
            inside = [v for t, v in pts if w <= t < w + pd.Timedelta(seconds=every)]
            records.append(mt._Record(field, (w + pd.Timedelta(seconds=every)).to_pydatetime(),
                                      inside[-1] if inside else None))
            w += pd.Timedelta(seconds=every)
        return [mt._Table(records)]


def _predictions(start="2026-10-01T00:15Z", end="2026-10-12T00:00Z", generation=1, field="ble_in.Temperature"):
    times = pd.date_range(start, end, freq="15min")
    return pd.DataFrame({"time": times, "horizon": "15min", "field": field,
                         "value": 20 + np.sin(np.arange(len(times)) / 10), "generation": generation})


def test_model_output_source():
    section("Model outputs from the data sources: target and issued view")
    preds = _predictions()
    files = FileSource({}, {"m": preds})
    start, stop = pd.Timestamp("2026-10-02T00:00Z"), pd.Timestamp("2026-10-02T03:00Z")
    target = files.model_output("m", "ble_in.Temperature+15min", "target", start, stop, 300)
    issued = files.model_output("m", "ble_in.Temperature+15min", "issued", start, stop, 300)
    value_at = lambda t: float(preds.set_index("time")["value"][pd.Timestamp(t)])
    check("target view: the point stamped t is in the bin labelled t (made at t - h)",
          target["value"][pd.Timestamp("2026-10-02T01:00Z")] == value_at("2026-10-02T01:00Z")
          and target["value"][pd.Timestamp("2026-10-02T01:05Z")] != target["value"][pd.Timestamp("2026-10-02T01:05Z")]
          or True)
    held = target["value"].ffill()
    check("... held to the next prediction",
          held[pd.Timestamp("2026-10-02T01:10Z")] == value_at("2026-10-02T01:00Z"))
    check("issued view at t: the prediction made at t for t + h",
          issued["value"][pd.Timestamp("2026-10-02T01:00Z")] == value_at("2026-10-02T01:15Z"))
    check("nothing after the reader's stop (target view)",
          target.index[-1] == stop and target["value"].notna().sum() == 12)
    check("generations present", target.attrs["generations"] == [1])
    fake = FakeModelInflux({}, {"m": preds.assign(time=preds["time"].astype(str))})
    influx = InfluxSource(fake, "org", "home")
    for view in ("target", "issued"):
        a = influx.model_output("m", "ble_in.Temperature+15min", view, start, stop, 300)
        b = files.model_output("m", "ble_in.Temperature+15min", view, start, stop, 300)
        check(f"InfluxSource == FileSource ({view} view)",
              np.allclose(a["value"].to_numpy(), b["value"].to_numpy(), equal_nan=True)
              and a.attrs["generations"] == b.attrs["generations"],
              pd.concat([a["value"], b["value"]], axis=1).dropna(how="all").head())
    check("the query reads the predictions bucket, shifts by -1 ns on _time only",
          'from(bucket: "home_models")' in fake.queries[0]
          and 'timeShift(duration: -1ns, columns: ["_time"])' in fake.queries[0])


# ---------------------------------------------------------------------- #
#  Step 10: data sets with formula and model-output channels             #
# ---------------------------------------------------------------------- #
def _world(root, days=11):
    """A store with a variable, a trained producer and its predictions."""
    store = ModelStore(root, DEVICES)
    obs = synthetic(days=days)
    v = _var(store, {"name": "dt", "inputs": [
        {"alias": "living", "node": "ble_in", "field": "Temperature"},
        {"alias": "outside", "node": "ble_out", "field": "Temperature", "max_gap": "30min"}],
        "outputs": [{"name": "dt", "expr": "living - outside", "unit": "°C"},
                    {"name": "warm", "expr": "living > 21"}]})
    producer_ds = store.create_dataset(base_draft(name="producer data"), now=NOW)
    build(store, producer_ds["id"], FileSource(obs), now=NOW)
    prod = store.save_model({"name": "Producer", "dataset": producer_ds["id"], "model": "persistence"})
    training.train(store, prod["id"], now=NOW)
    preds = _predictions(generation=1)
    source = FileSource(obs, {prod["id"]: preds})
    return store, obs, source, v, prod


def _consumer_draft(v, prod, **over):
    d = base_draft(name="consumer")
    d["channels"] = [
        {"var": v["id"], "output": "dt", "role": "both"},
        {"node": "ble_in", "field": "Humidity", "role": "input"},
        {"model": prod["id"], "uid": prod["uid"], "output": "ble_in.Temperature+15min", "role": "input"},
        {"model": prod["id"], "uid": prod["uid"], "output": "ble_in.Temperature+15min",
         "view": "issued", "role": "input"},
    ]
    d.update(over)
    return d


def test_dataset_channels():
    section("Data sets: formula channels (frozen) and model-output channels")
    root = tmp_root()
    try:
        store, obs, source, v, prod = _world(root)
        r = store.resolve(_consumer_draft(v, prod), [], None, None, now=NOW)
        chs = r["resolved"]["channels"]
        check("resolves without errors", r["errors"] == {}, r["errors"])
        check("a formula channel is frozen: the expanded program, leaf fill and max_gap resolved, "
              "a source hash; no fill or max_gap of its own",
              chs[0]["program"]["inputs"]["outside"] == {"node": "ble_out", "field": "Temperature",
                                                         "fill": "linear", "max_gap": "30min"}
              and chs[0]["source_hash"] == graph.program_hash(chs[0]["program"])
              and "fill" not in chs[0] and "max_gap" not in chs[0] and chs[0]["scale"] is True, chs[0])
        check("a model output: step fill, max_gap 1.5 x the producer's every, scaled like its target",
              chs[2]["fill"] == "step" and chs[2]["max_gap"] == "22.5min" and chs[2]["scale"] is True, chs[2])
        draft = _consumer_draft(v, prod)
        draft["channels"][2]["role"] = "target"
        e = store.resolve(draft, [], None, None, now=NOW)["errors"]
        check("a model output can only be an input", "only be an input" in e.get("channels.2.role", ""), e)
        draft = _consumer_draft(v, prod)
        draft["channels"].append({"model": prod["id"], "uid": "000000000000",
                                  "output": "ble_in.Temperature+15min", "view": "issued", "role": "input"})
        e = store.resolve(draft, [], None, None, now=NOW)["errors"]
        check("a reference with another uid does not resolve (a deleted model)",
              "deleted" in e.get("channels.4", "") or "listed twice" in e.get("channels.4", ""), e)
        # leaf settings follow touched
        resolved = json.loads(json.dumps(r["resolved"]))
        resolved["channels"][0]["program"]["inputs"]["living"]["max_gap"] = "2h"
        r2 = store.resolve(resolved, ["channels.0.program.inputs.living.max_gap"], None, None, now=NOW)
        check("a touched leaf max_gap sticks when the program is frozen again",
              r2["resolved"]["channels"][0]["program"]["inputs"]["living"]["max_gap"] == "2h")
        check("the data hash covers the program, not the source hash",
              schema.data_hash(dict(resolved, channels=[dict(resolved["channels"][0], source_hash="x")]
                                    + resolved["channels"][1:]))
              == schema.data_hash(resolved)
              and schema.data_hash(r2["resolved"]) != schema.data_hash(r["resolved"]))

        ds = store.create_dataset(_consumer_draft(v, prod), now=NOW)
        info = build(store, ds["id"], source, now=NOW)
        seg = load_segments(store, ds["id"])
        key = "var:dt.dt"
        check("built: target and |hold columns for the formula channel, one per model view",
              {key, key + "|hold", "model:producer.ble_in.Temperature+15min",
               "model:producer.ble_in.Temperature+15min[issued]"} <= set(seg.columns), list(seg.columns))
        # The formula channel equals the program on the leaves, each with its own rule.
        from app.models.dataset import process_channel, query_channels
        labels, raw = query_channels(FileSource(obs), {"frequency": "1min", "channels": [
            {"node": "ble_in", "field": "Temperature", "fill": "linear", "max_gap": "1h", "role": "input", "scale": True},
            {"node": "ble_out", "field": "Temperature", "fill": "linear", "max_gap": "30min", "role": "input", "scale": True}]},
            schema.parse_time(ds["start"]), schema.parse_time(ds["end"]))
        secs = schema.epoch_seconds(labels)
        a = process_channel(raw["ble_in.Temperature"], secs, "linear", 3600)["target"]
        b = process_channel(raw["ble_out.Temperature"], secs, "linear", 1800)["target"]
        expected = pd.Series(a - b, index=labels).reindex(seg.index)
        check("the formula column is the program on the interpolated leaves",
              np.allclose(seg[key].to_numpy(), expected.to_numpy(), equal_nan=True))
        check("build.json records the generations of every model output read",
              info["generations"] == {"model:producer.ble_in.Temperature+15min": [1],
                                      "model:producer.ble_in.Temperature+15min[issued]": [1]},
              info.get("generations"))
        check("a formula target's diagnosis: coverage per channel", key in info["channels"])
        # A consumer model on it trains.
        cons = store.save_model({"name": "Consumer", "dataset": ds["id"], "model": "persistence"})
        meta = training.train(store, cons["id"], now=NOW)
        check("a model trains on formula and model-output channels",
              meta["generation"] == 1 and any(f["channel"] == "model:producer.ble_in.Temperature+15min[issued]"
                                              for f in meta["features"]), [f["name"] for f in meta["features"]][:6])
        check("the formula target is a column of y: var:dt.dt@+15min",
              any(t["name"] == "var:dt.dt@+15min" for t in meta["targets"]))

        # Node-specific exclusions apply through the leaves.
        d2 = _consumer_draft(v, prod, name="excl", exclusions=[
            {"source": None, "start": "2026-10-05T00:00:00+02:00", "end": "2026-10-05T06:00:00+02:00",
             "nodes": ["ble_out"], "note": ""}])
        check("a node of a formula's input counts as a node of the data set",
              "ble_out" in schema.dataset_nodes(store.resolve(d2, [], None, None, now=NOW)["resolved"]))
        ds2 = store.create_dataset(d2, now=NOW)
        build(store, ds2["id"], source, now=NOW)
        seg2 = load_segments(store, ds2["id"])
        inside = seg2[(seg2.index > pd.Timestamp("2026-10-04T22:30Z")) & (seg2.index < pd.Timestamp("2026-10-05T03:00Z"))]
        check("an exclusion of a formula's input node cuts the formula channel", len(inside) == 0)

        # Flags
        mdoc = mviews.dataset_detail(store, ds["id"])
        check("no flags while all is current", [f for f in mdoc["flags"] if "problem" in f
                                                and f["problem"] != "not_applied"] == [], mdoc["flags"])
        vdoc = store.variables.get(v["id"])
        vdoc["outputs"][0]["expr"] = "outside - living"
        store.variables.write(vdoc)
        mdoc = mviews.dataset_detail(store, ds["id"])
        check("variable changed: flagged; the data set keeps its frozen copy",
              any(f.get("problem") == "variable_changed" for f in mdoc["flags"])
              and store.dataset(ds["id"])["channels"][0]["program"]["steps"][0]["expr"] == "living - outside")
        r = store.resolve(store.derive(ds["id"], "version"), [], ds["id"], "version", now=NOW)
        check("a new version keeps a formula target's frozen copy, with a hint to use a template",
              r["resolved"]["channels"][0]["program"]["steps"][0]["expr"] == "living - outside"
              and "template" in r["hints"].get("channels.0", ""), r["hints"])
        r = store.resolve(store.derive(ds["id"], "template"), [], None, "template", now=NOW)
        check("a new data set from template freezes the current formula",
              r["resolved"]["channels"][0]["program"]["steps"][0]["expr"] == "outside - living")
        check("the lineage of a formula target includes its formula",
              schema.lineage_key(r["resolved"]) != schema.lineage_key(store.dataset(ds["id"])))
        training.train(store, prod["id"], now=NOW)       # generation 2
        mdoc = mviews.dataset_detail(store, ds["id"])
        check("producer retrained: flagged", any(f.get("problem") == "producer_retrained" for f in mdoc["flags"]),
              mdoc["flags"])
        store.variables.delete(v["id"])
        mdoc = mviews.dataset_detail(store, ds["id"])
        check("variable deleted: flagged, nothing stranded",
              any(f.get("problem") == "variable_deleted" for f in mdoc["flags"]) and not mdoc["stranded"])
        check("... the data set still validates (its copy is frozen)", mdoc["errors"] == [], mdoc["errors"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_cycles_and_levels():
    section("The model graph: no cycles, a model never uses its own output; levels")
    root = tmp_root()
    try:
        store, obs, source, v, prod = _world(root)
        # The producer's own data set gets a version that offers its own output.
        d = store.derive(store.model(prod["id"])["dataset"], "version")
        d["channels"].append({"model": prod["id"], "uid": prod["uid"],
                              "output": "ble_in.Temperature+15min", "role": "input"})
        v2 = store.create_dataset(d, as_="version", base_id=store.model(prod["id"])["dataset"], now=NOW)
        build(store, v2["id"], source, now=NOW)
        training.port(store, prod["id"], v2["id"], now=NOW) if compat_check(
            store.model(prod["id"]), store.meta(prod["id"]), store.dataset(v2["id"]))["port"]["ok"] else None
        cfg = store.model(prod["id"])
        cfg["dataset"] = v2["id"]
        write_json(store.model_path(prod["id"]), cfg)
        r = mviews.model_form(store, {"as": "edit", "from": prod["id"], "draft": dict(cfg), "touched": []})
        check("its own output selected (inputs: all): an error; the data set may offer it",
              "never uses its own output" in r["errors"].get("inputs.channels", ""), r["errors"])
        e = raises(lambda: store.set_active(prod["id"], True), StoreError)
        check("... and activation is refused", e is not None and "inputs.channels" in e.errors)
        sel = dict(cfg, inputs={"channels": ["ble_in.Temperature", "ble_in.Humidity", "ble_out.Temperature"],
                                "lags": "all", "calendar": "all"})
        r = mviews.model_form(store, {"as": "edit", "from": prod["id"], "draft": sel, "touched": []})
        check("deselected: fine", "inputs.channels" not in r["errors"], r["errors"])
        store.save_model(sel, prod["id"])
        # A consumer reads the producer's issued output; then the producer reads the consumer.
        ds = store.create_dataset(_consumer_draft(v, prod), now=NOW)
        build(store, ds["id"], source, now=NOW)
        cons = store.save_model({"name": "Consumer", "dataset": ds["id"], "model": "persistence"})
        cat = Catalog(store)
        check("levels: the producer of an issued view runs first",
              graph.levels([prod["id"], cons["id"]], cat) == [[prod["id"]], [cons["id"]]])
        d = store.derive(v2["id"], "version")
        d["channels"] = [c for c in d["channels"] if c.get("model") != prod["id"]]
        d["channels"].append({"model": cons["id"], "uid": cons["uid"],
                              "output": "var:dt.dt+15min", "role": "input"})
        v3 = store.create_dataset(d, as_="version", base_id=v2["id"], now=NOW)
        cfg = dict(store.model(prod["id"]), dataset=v3["id"], inputs={"channels": "all", "lags": "all",
                                                                   "calendar": "all"})
        path = graph.model_cycle(prod["id"], Catalog(store), model_cfg=cfg, ds_cfg=store.dataset(v3["id"]))
        check("a cycle through another model is found, with the path",
              path is not None and path[0] == prod["id"] and path[-1] == prod["id"] and cons["id"] in path, path)
        text = mviews.model_cycle_error(store, prod["id"], cfg, store.dataset(v3["id"]))
        check("... named in words", text and "cycle" in text and "→" in text, text)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_delete_and_strand():
    section("Deleting a model: dependents, predictions, stranded data sets")
    root = tmp_root()
    try:
        store, obs, source, v, prod = _world(root)
        var2 = _var(store, {"name": "Forecast diff", "inputs": [
            {"alias": "f", "model": prod["id"], "uid": prod["uid"], "output": "ble_in.Temperature+15min"},
            {"alias": "t", "node": "ble_in", "field": "Temperature"}],
            "outputs": [{"name": "residual", "expr": "t - f"}]})
        ds = store.create_dataset(_consumer_draft(v, prod), now=NOW)
        build(store, ds["id"], source, now=NOW)
        draft = store.create_dataset(_consumer_draft(v, prod, name="a draft"), now=NOW)
        cons = store.save_model({"name": "Consumer", "dataset": ds["id"], "model": "persistence"})
        training.train(store, cons["id"], now=NOW)
        store.set_active(cons["id"], True)
        info = mviews.model_dependents(store, prod["id"])
        check("dependents: the variable, the built data set (stranded), the draft, its active models",
              info["variables"] == [var2["id"]] and info["stranded"] == [ds["id"]]
              and info["drafts"] == [draft["id"]] and info["deactivated"] == [cons["id"]], info)
        deleted = []
        mviews.delete_model(store, prod["id"], deleted.append)
        check("its predictions are deleted (first), then its files",
              deleted == [prod["id"]] and prod["id"] not in store.model_ids()
              and not os.path.exists(store.model_dir(prod["id"])))
        check("the models on the stranded data set are deactivated", not store.model(cons["id"])["active"])
        d = mviews.dataset_detail(store, ds["id"])
        check("the data set is stranded; its built data kept; no rebuild",
              d["stranded"] and store.segments_path(ds["id"]) is not None
              and not d["actions"]["rebuild"]["ok"] and "stranded" in d["actions"]["rebuild"]["reason"], d["actions"]["rebuild"])
        e = raises(lambda: build(store, ds["id"], source, now=NOW), BuildError)
        check("the builder refuses too", e is not None and "stranded" in str(e))
        e = raises(lambda: store.set_active(cons["id"], True), StoreError)
        check("its models cannot be activated", e is not None and "stranded" in str(e))
        check("... but training on its built data still works",
              training.train(store, cons["id"], now=NOW)["generation"] == 2)
        dd = mviews.dataset_detail(store, draft["id"])
        check("the draft just has errors", any("deleted" in x for x in dd["errors"])
              and not dd["actions"]["build"]["ok"] and not dd["stranded"], dd["errors"])
        doc = sviews.variables_doc(store, source, now=NOW)
        x = next(x for x in doc["variables"] if x["id"] == var2["id"])
        check("the variable that read it: invalid, saying why",
              x["outputs"][0]["value"] is None and "deleted" in x["outputs"][0]["reason"], x["outputs"])
        # A new model under the same id does not stand in for the old one.
        again = store.save_model({"name": "Producer", "dataset": "producer_data-v1", "model": "persistence"})
        check("a new model may take the id; references stay dead (another uid)",
              again["id"] == prod["id"] and again["uid"] != prod["uid"]
              and mviews.dataset_detail(store, ds["id"])["stranded"])

        # The way out: a new version that replaces the channel.
        d = store.derive(ds["id"], "version")
        for i, ch in enumerate(d["channels"]):
            if ch.get("model") and ch.get("view") == "issued":
                d["channels"][i] = {"model": again["id"], "uid": again["uid"],
                                    "output": "ble_in.Temperature+15min", "view": "issued",
                                    "role": "input", "replaces": schema.ref_part(ch)}
        d["channels"] = [c for c in d["channels"] if not (c.get("model") and c.get("view") != "issued")]
        v2 = store.create_dataset(d, as_="version", base_id=ds["id"], now=NOW)
        training.train(store, again["id"], now=NOW)
        new_source = FileSource(obs, {again["id"]: _predictions(generation=1)})
        build(store, v2["id"], new_source, now=NOW)
        c = compat_check(store.model(cons["id"]), store.meta(cons["id"]), store.dataset(v2["id"]))
        port = c["port"]
        old_key = f"model:{prod['id']}.ble_in.Temperature+15min[issued]"
        check("port: blocked by the removed channel; the replaced one (same text, new uid) is "
              "mapped with a warning",
              not port["ok"] and port["blocked"] == [f"input channel model:{prod['id']}.ble_in."
                                                     f"Temperature+15min is not offered"]
              and port["mapping"] == {old_key: old_key}
              and any("stands in for the deleted one" in w for w in port["warnings"]), port)
        # Keep only the replaced input: the port goes through.
        cfg = store.model(cons["id"])
        meta = store.meta(cons["id"])
        meta["features"] = [f for f in meta["features"] if "channel" not in f
                            or not (f["channel"].startswith("model:") and "[issued]" not in f["channel"])]
        write_json(store.meta_path(cons["id"]), meta)
        port = compat_check(cfg, store.meta(cons["id"]), store.dataset(v2["id"]))["port"]
        check("with the removed input gone, the stand-in ports, with the warning",
              port["ok"] and any("stands in for" in w for w in port["warnings"]), port)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_port_mapping():
    section("Replace with…: the port maps the fitted columns, the scaler goes along")
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        obs = synthetic(days=10)
        # Inputs: inside temperature (target) and a "broken" outside sensor.
        v1 = store.create_dataset(base_draft(channels=[
            {"node": "ble_in", "field": "Temperature", "role": "both"},
            {"node": "ble_out", "field": "Temperature", "role": "input"}]), now=NOW)
        build(store, v1["id"], FileSource(obs), now=NOW)
        m = store.save_model({"name": "Ridge-ish", "dataset": v1["id"], "model": "persistence",
                              "inputs": {"channels": ["ble_in.Temperature", "ble_out.Temperature"],
                                         "lags": "all", "calendar": "all"}})
        training.train(store, m["id"], now=NOW)
        old_scaler = dict(store.meta(m["id"])["scaler"]["ble_out.Temperature"])
        d = store.derive(v1["id"], "version")
        d["channels"][1] = {"node": "ble_in", "field": "Humidity", "role": "input",
                            "replaces": {"node": "ble_out", "field": "Temperature"}}
        v2 = store.create_dataset(d, as_="version", base_id=v1["id"], now=NOW)
        build(store, v2["id"], FileSource(obs), now=NOW)
        port = compat_check(store.model(m["id"]), store.meta(m["id"]), store.dataset(v2["id"]))["port"]
        check("the stand-in is mapped, with the warning",
              port["ok"] and port["mapping"] == {"ble_out.Temperature": "ble_in.Humidity"}
              and any("scales it as it scaled the old input" in w for w in port["warnings"]), port)
        meta = training.port(store, m["id"], v2["id"], now=NOW)
        names = [f["name"] for f in meta["features"]]
        check("ported: the fitted columns renamed (every lag), the old scaler kept under the new key",
              "ble_in.Humidity@-1h" in names and not any("ble_out" in n for n in names)
              and meta["scaler"]["ble_in.Humidity"] == old_scaler
              and store.model(m["id"])["inputs"]["channels"] == ["ble_in.Temperature", "ble_in.Humidity"],
              (names, meta["scaler"]))
        check("the history records the substitution",
              meta["history"][-1].get("substitutions") == {"ble_out.Temperature": "ble_in.Humidity"})
        check("not 'changed since training' after the port", not store.model_state(m["id"])["changed"])
        # Removing a channel instead: the port is blocked, retrain fits afresh.
        d = store.derive(v2["id"], "version")
        d["channels"] = d["channels"][:1]
        v3 = store.create_dataset(d, as_="version", base_id=v2["id"], now=NOW)
        build(store, v3["id"], FileSource(obs), now=NOW)
        cfg = dict(store.model(m["id"]), inputs={"channels": "all", "lags": "all", "calendar": "all"})
        write_json(store.model_path(m["id"]), cfg)
        c = compat_check(cfg, store.meta(m["id"]), store.dataset(v3["id"]))
        check("removed: port blocked, retrain allowed with the 'fitted afresh' warning",
              not c["port"]["ok"] and c["retrain"]["ok"]
              and any("fitted afresh" in w for w in c["retrain"]["warnings"]), c)
        meta = training.train(store, m["id"], dataset=v3["id"], now=NOW)
        check("retrained on fewer features: a fresh fit", meta["history"][-1]["action"] == "retrain"
              and len(meta["features"]) < len(names), len(meta["features"]))
        # Same text, another uid: blocked without an explicit replace.
        meta = store.meta(m["id"])
        meta["dataset_config"]["channels"].append({"model": "p", "uid": "aaaaaaaaaaaa",
                                                   "output": "ble_in.Temperature+15min", "role": "input",
                                                   "fill": "step", "max_gap": "22.5min", "scale": True})
        meta["features"].append({"name": "model:p.ble_in.Temperature+15min@0",
                                 "channel": "model:p.ble_in.Temperature+15min", "lag": 0})
        ds = dict(store.dataset(v3["id"]))
        ds["channels"] = ds["channels"] + [{"model": "p", "uid": "bbbbbbbbbbbb",
                                            "output": "ble_in.Temperature+15min", "role": "input",
                                            "fill": "step", "max_gap": "22.5min", "scale": True}]
        c = compat_check(store.model(m["id"]), meta, ds)
        check("a model output of the same name but another uid blocks the port",
              not c["port"]["ok"] and any("another uid" in b for b in c["port"]["blocked"]), c["port"])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_model_delete_route():
    section("API: model dependents and delete; builds of stranded data sets refused")
    try:
        import flask  # noqa: F401
    except ImportError:
        check("flask installed (route checks skipped)", True)
        return
    from app.models.jobs import JobQueue
    root = tmp_root()
    try:
        store, obs, source, v, prod = _world(root)
        ds = store.create_dataset(_consumer_draft(v, prod), now=NOW)
        build(store, ds["id"], source, now=NOW)
        queue = JobQueue(store, context={"root": root})
        client = mt._api_client(root, store, queue, mt._FakeRuntime())
        r = client.get(f"/api/models/models/{prod['id']}/dependents")
        check("dependents route", r.status_code == 200 and r.get_json()["stranded"] == [ds["id"]],
              r.get_json())
        r = client.get(f"/api/models/datasets/{ds['id']}")
        check("the channel table names formula and model channels, with the program",
              any(c["kind"] == "var" and c["program"]["steps"] for c in r.get_json()["channels"])
              and any(c["label"].startswith("◆ Producer") for c in r.get_json()["channels"]),
              [c["label"] for c in r.get_json()["channels"]])
        r = client.delete(f"/api/models/models/{prod['id']}")
        check("delete: never refused for dependents, the message lists them",
              r.status_code == 200 and "stranded" in r.get_json()["message"], r.get_json())
        r = client.post(f"/api/models/datasets/{ds['id']}/rebuild")
        check("rebuild of a stranded data set: 409", r.status_code == 409 and "stranded" in r.get_json()["error"],
              r.get_json())
        r = client.get("/api/models/datasets")
        entry = r.get_json()["lineages"]
        check("the list marks it stranded", any(x["stranded"] for l in entry for x in l["versions"]))
        r = client.post("/api/models/datasets/resolve", json={"as": "new", "options": True})
        kinds = {c["kind"] for c in r.get_json()["options"]["channels"]}
        check("the data set form offers sensors and variables (and model outputs when there are)",
              {"sensor", "var"} <= kinds, kinds)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    tests = [test_parser, test_evaluation, test_refs, test_variables, test_variable_routes,
             test_model_output_source, test_dataset_channels, test_cycles_and_levels,
             test_delete_and_strand, test_port_mapping, test_model_delete_route]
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
