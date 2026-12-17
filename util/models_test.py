"""
Offline checks for the Models backend (app/models/, designs/model-design.md,
build steps 1-5) and its API routes (app/api/models.py, build steps 6
and 8).

Run from the repository root::

    python3 util/models_test.py            # everything that needs no database
    python3 util/models_test.py --influx   # also compare InfluxSource with
                                           # FileSource on real buckets
                                           # (reads config/dashboard.json)

No InfluxDB is needed for the default run: a fake client stands in for the
InfluxDB query API and computes aggregateWindow by its definition, window by
window. scikit-learn is optional; the checks that need it are skipped
without it.
"""

import json
import math
import os
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

from app.models import available, metrics, schema
from app.models.compat import check as compat_check
from app.models.dataset import (BuildError, assemble, build, fingerprint_differences,
                                load_segments, process_channel, query_channels)
from app.models.estimators import Persistence, SeasonalPersistence
from app.models.framing import (calendar_features, feature_specs, frame, samples,
                                scale_y, unscale_y)
from app.models.jobs import JobQueue
from app.models.registry import MODELS
from app.models.runtime import FileLock, LockError, ModelRuntime
from app.models.source import FileSource, InfluxSource, grid_labels
from app.models.store import ModelStore, StoreError, write_json
from app.models import training

RESULTS = []
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    line = f"  {'ok  ' if condition else 'FAIL'} {name}"
    if not condition and detail != "":
        line += f"\n       {detail}"
    print(line)


def section(title):
    print(f"\n{title}")


def raises(fn, exc=Exception):
    try:
        fn()
    except exc as e:
        return e
    return None


# ---------------------------------------------------------------------- #
#  Fixtures                                                              #
# ---------------------------------------------------------------------- #
DEVICES = {
    "ble_in": {"name": "Inside", "role": "sensor", "type": "BLE", "id": "AA:BB",
               "read_interval_sec": 60,
               "measurements": {"Temperature": "C", "Humidity": "%RH"}},
    "ble_out": {"name": "Outside", "role": "sensor", "type": "BLE", "id": "AA:CC",
                "read_interval_sec": 60, "measurements": {"Temperature": "C"}},
    "door": {"name": "Window", "role": "sensor", "type": "zigbee", "id": "0x01",
             "device_class": "contact",
             "measurements": {"contact": "bool", "device_temperature": "C"}},
    "plug": {"name": "Heater", "role": "actuator", "type": "zigbee", "id": "0x02",
             "device_class": "plug", "measurements": {"state_on": "onoff", "power": "W"}},
}
CATALOG = schema.channel_catalog(DEVICES)
T0 = pd.Timestamp("2026-10-01T00:00:00Z")


def tmp_root():
    path = tempfile.mkdtemp(prefix="models-test-")
    return path


def series_obs(node, field, times, values):
    return pd.DataFrame({"time": pd.DatetimeIndex(times), "field": field,
                         "value": list(values)}).assign(node=node)


def synthetic(days=10, gaps=(), seed=1):
    """
    Raw observations: two BLE nodes every minute (+5 s jitter), a door that
    reports on change plus a 50-minute heartbeat, a plug.

    Args:
        gaps: ``[(node, start, end)]`` stretches without observations.
    """
    rng = np.random.default_rng(seed)
    n = days * 1440
    times = T0 + pd.to_timedelta(np.arange(n) * 60 + 5, unit="s")
    hours = (times - T0).total_seconds() / 3600
    inside = 20 + 2 * np.sin(2 * np.pi * hours / 24) + rng.normal(0, 0.05, n)
    hum = 55 + 8 * np.cos(2 * np.pi * hours / 24) + rng.normal(0, 0.2, n)
    outside = 8 + 5 * np.sin(2 * np.pi * (hours - 3) / 24) + rng.normal(0, 0.1, n)
    frames = [series_obs("ble_in", "Temperature", times, inside),
              series_obs("ble_in", "Humidity", times, hum),
              series_obs("ble_out", "Temperature", times, outside)]
    door_t = T0 + pd.to_timedelta(np.arange(0, days * 1440, 50) * 60 + 20, unit="s")
    door_v = ["true" if (t.hour % 12) else "false" for t in door_t]
    frames.append(series_obs("door", "contact", door_t, door_v))
    plug_t = T0 + pd.to_timedelta(np.arange(0, days * 24) * 3600 + 7, unit="s")
    frames.append(series_obs("plug", "state_on", plug_t,
                             [1.0 if t.hour < 6 else 0.0 for t in plug_t]))
    df = pd.concat(frames, ignore_index=True)
    for node, a, b in gaps:
        a, b = pd.Timestamp(a), pd.Timestamp(b)
        df = df[~((df["node"] == node) & (df["time"] >= a) & (df["time"] < b))]
    return {node: g.drop(columns="node") for node, g in df.groupby("node")}


def base_draft(**over):
    d = {
        "name": "Inside climate",
        "start": "2026-10-01T02:00:00+02:00",
        "end": "2026-10-11T02:00:00+02:00",
        "horizons": ["15min", "1h", "6h"],
        "frequency": "1min",
        "sample_stride": "5min",
        "channels": [
            {"node": "ble_in", "field": "Temperature", "role": "both"},
            {"node": "ble_in", "field": "Humidity", "role": "both"},
            {"node": "ble_out", "field": "Temperature", "role": "input"},
            {"node": "door", "field": "contact", "role": "input"},
        ],
        "inputs": {"lags": ["0", "15min", "1h"], "calendar": ["hour_local"]},
        "split": {"test_fraction": 0.2, "test_max_samples": 300},
        "exclusions": [],
    }
    d.update(over)
    return d


# ---------------------------------------------------------------------- #
#  Step 1: schema                                                        #
# ---------------------------------------------------------------------- #
def test_durations():
    section("Durations and times")
    cases = {"22.5min": 1350, "24h": 86400, "0": 0, "15min": 900, "7d": 604800,
             "90s": 90, "1.5h": 5400}
    check("durations parse", all(schema.parse_duration(k) == v for k, v in cases.items()),
          {k: schema.parse_duration(k) for k in cases})
    spelled = {1350: "22.5min", 86400: "24h", 0: "0", 604800: "7d", 3600: "1h",
               5400: "90min", 90: "90s", 172800: "2d"}
    check("canonical spelling", all(schema.format_duration(k) == v for k, v in spelled.items()),
          {k: schema.format_duration(k) for k in spelled})
    check("bad durations are refused",
          all(raises(lambda v=v: schema.parse_duration(v), ValueError)
              for v in ("15", "abc", "1.0001s", "-5min", None, True)))
    check("a time needs an offset",
          raises(lambda: schema.parse_time("2026-10-01T00:00:00"), ValueError) is not None)
    check("times are written in local time",
          schema.format_time(pd.Timestamp("2026-11-24T20:00:00Z")) == "2026-11-24T21:00:00+01:00")
    check("grid rounding",
          schema.floor_to_grid("2026-10-01T00:07:30Z", 300) == pd.Timestamp("2026-10-01T00:05:00Z")
          and schema.ceil_to_grid("2026-10-01T00:07:30Z", 300) == pd.Timestamp("2026-10-01T00:10:00Z"))
    check("human durations", schema.human_duration(87300) == "24h 15min"
          and schema.human_duration(1330000) == "15d 9h", schema.human_duration(1330000))


def test_catalog():
    section("Channel defaults from devices.json")
    check("BLE number: linear, scaled", CATALOG["ble_in"]["Temperature"]["fill"] == "linear"
          and CATALOG["ble_in"]["Temperature"]["scale"] is True)
    check("contact (bool): step, not scaled", CATALOG["door"]["contact"]["fill"] == "step"
          and CATALOG["door"]["contact"]["scale"] is False)
    check("Zigbee device_temperature: step (too sparse to interpolate)",
          CATALOG["door"]["device_temperature"]["fill"] == "step")
    check("state_on (onoff): step, not scaled", CATALOG["plug"]["state_on"]["scale"] is False)


def test_resolve():
    section("resolve(): defaults, touched, errors, hints")
    globals_ = [
        {"id": "ex-all", "start": "2026-10-03T00:00:00+02:00",
         "end": "2026-10-03T06:00:00+02:00", "nodes": [], "note": "all"},
        {"id": "ex-plug", "start": "2026-10-04T00:00:00+02:00",
         "end": "2026-10-04T06:00:00+02:00", "nodes": ["plug"], "note": "plug only"},
        {"id": "ex-late", "start": "2026-12-01T00:00:00+01:00",
         "end": "2026-12-02T00:00:00+01:00", "nodes": [], "note": "outside the range"},
    ]
    draft = base_draft()
    draft.pop("exclusions")
    draft.pop("sample_stride")
    draft["start"] = "2026-10-01T02:00:20+02:00"
    r = schema.resolve(draft, [], catalog=CATALOG, global_exclusions=globals_)
    res = r["resolved"]
    check("no errors for a sensible draft", not r["errors"], r["errors"])
    check("start rounded up to the grid", res["start"] == "2026-10-01T02:01:00+02:00", res["start"])
    gaps = [c["max_gap"] for c in res["channels"]]
    check("max_gap: targets 1.5 x min(horizons), others 60 min",
          gaps == ["22.5min", "22.5min", "1h", "1h"], gaps)
    check("fill and scale from devices.json",
          [c["fill"] for c in res["channels"]] == ["linear", "linear", "linear", "step"]
          and res["channels"][3]["scale"] is False)
    check("stride defaults to the frequency", res["sample_stride"] == "1min")
    check("defaults are written in", res["live_half_life"] == "7d"
          and res["split"] == {"test_fraction": 0.2, "test_max_samples": 300})
    check("applicable global exclusions prefilled (others not)",
          [e["source"] for e in res["exclusions"]] == ["ex-all"], res["exclusions"])
    check("horizons sorted and canonical", res["horizons"] == ["15min", "1h", "6h"])

    # Horizons change: untouched max_gap follows, touched one stays.
    d2 = dict(res, horizons=["30min", "2h"])
    d2["channels"] = [dict(c) for c in res["channels"]]
    d2["channels"][1]["max_gap"] = "40min"
    r2 = schema.resolve(d2, ["channels.1.max_gap"], catalog=CATALOG, global_exclusions=globals_)
    gaps = [c["max_gap"] for c in r2["resolved"]["channels"]]
    check("untouched max_gap recalculated, touched kept", gaps[:2] == ["45min", "40min"], gaps)
    check("an existing exclusions list is kept; nothing left to offer",
          r2["prefill"]["exclusions"] == [] and len(r2["resolved"]["exclusions"]) == 1)
    d3 = dict(r2["resolved"], exclusions=[])
    r3 = schema.resolve(d3, [], catalog=CATALOG, global_exclusions=globals_)
    check("a removed global exclusion stays removed, but is offered",
          r3["resolved"]["exclusions"] == []
          and [e["source"] for e in r3["prefill"]["exclusions"]] == ["ex-all"])
    d4 = dict(res, channels=res["channels"] + [{"node": "plug", "field": "state_on"}])
    r4 = schema.resolve(d4, [], catalog=CATALOG, global_exclusions=globals_)
    check("a node-specific exclusion is offered once its node is used",
          "ex-plug" in [e["source"] for e in r4["prefill"]["exclusions"]], r4["prefill"])
    check("touched=None keeps every present value (a hand-written draft)",
          schema.resolve(d2, None, catalog=CATALOG)["resolved"]["channels"][0]["max_gap"] == "22.5min")

    base = dict(res, sample_stride="5min")
    base["channels"] = [dict(c) for c in res["channels"]]
    base["channels"][2]["max_gap"] = "2h"
    r5 = schema.resolve(json.loads(json.dumps(base)), [], base=base, catalog=CATALOG)
    check("from a base: its explicit choices stick (stride, a custom max_gap)",
          r5["resolved"]["sample_stride"] == "5min"
          and r5["resolved"]["channels"][2]["max_gap"] == "2h", r5["resolved"])
    moved = json.loads(json.dumps(base))
    moved["horizons"] = ["30min", "2h"]
    r6 = schema.resolve(moved, [], base=base, catalog=CATALOG)
    check("... while its default values keep following the horizons",
          [c["max_gap"] for c in r6["resolved"]["channels"]] == ["45min", "45min", "2h", "1h"],
          r6["resolved"]["channels"])
    short = dict(res, split={"test_fraction": 0.2, "test_max_samples": 300})
    check("hint: a test set shorter than the longest horizon",
          "none at all" in schema.resolve(dict(short, horizons=["15min", "6h"]), None,
                                          catalog=CATALOG)["hints"].get("split.test_max_samples", ""))

    bad = base_draft(horizons=["15min", "90s"], frequency="1min",
                     inputs={"lags": ["0", "30s"], "calendar": ["moon"]})
    bad["channels"].append({"node": "nope", "field": "x"})
    bad["channels"].append({"node": "ble_in", "field": "Temperature", "role": "input"})
    errors = schema.resolve(bad, [], catalog=CATALOG)["errors"]
    for path in ("horizons.0", "inputs.lags.1", "inputs.calendar.0", "channels.4.node", "channels.5"):
        check(f"error at {path}", path in errors, errors)
    check("90s is not a multiple of 1min", "multiple" in errors.get("horizons.0", ""), errors)
    errors = schema.resolve(base_draft(frequency="7min"), [], catalog=CATALOG)["errors"]
    check("the frequency must divide 24h", "frequency" in errors, errors)
    d = base_draft()
    d["channels"] = [dict(c, role="input") for c in d["channels"]]
    check("at least one target", "channels" in schema.resolve(d, [], catalog=CATALOG)["errors"])
    d = base_draft(inputs={"lags": ["0"], "calendar": ["day_of_year"]})
    check("day_of_year hint for a span under a year",
          "inputs.calendar" in schema.resolve(d, [], catalog=CATALOG)["hints"])


def test_hash_and_lineage():
    section("Data hash, behaviour fields, lineage")
    cfg = schema.resolve(base_draft(), [], catalog=CATALOG)["resolved"]
    h = schema.data_hash(cfg)
    check("behaviour fields do not change the hash",
          schema.data_hash(dict(cfg, name="Other", live_half_life="3d", id="x-v9")) == h)
    note_changed = json.loads(json.dumps(cfg))
    note_changed["exclusions"] = [{"source": None, "start": cfg["start"], "end": cfg["end"],
                                   "nodes": [], "note": "a"}]
    other_note = json.loads(json.dumps(note_changed))
    other_note["exclusions"][0]["note"] = "b"
    check("an exclusion note does not change the hash",
          schema.data_hash(note_changed) == schema.data_hash(other_note))
    check("a data field changes it", schema.data_hash(dict(cfg, sample_stride="10min")) != h)
    v = dict(cfg, horizons=["15min", "1h"])
    check("changed horizons are a lineage error", "horizons" in schema.lineage_errors(v, cfg))
    v = json.loads(json.dumps(cfg))
    v["channels"][1]["role"] = "input"
    check("changed targets are a lineage error", "channels" in schema.lineage_errors(v, cfg))
    v = json.loads(json.dumps(cfg))
    v["channels"][2]["max_gap"] = "30min"
    check("other changes are fine within a lineage", not schema.lineage_errors(v, cfg))


def test_store():
    section("Store: lineages, versions, states, exclusions")
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        a = store.create_dataset(base_draft(), None)
        check("new lineage at v1", (a["id"], a["lineage"], a["version"], a["parent"])
              == ("inside_climate-v1", "inside_climate", 1, None), a)
        check("state draft", store.dataset_state(a["id"]) == "draft")
        b = store.create_dataset(base_draft(), None)
        check("same name, new lineage", b["id"] == "inside_climate_2-v1", b["id"])
        e = raises(lambda: store.create_dataset(store.derive(a["id"], "version"),
                                                as_="version", base_id=a["id"]), StoreError)
        check("no version without a change", e is not None and "nothing to version" in str(e))
        d = store.derive(a["id"], "version")
        d["horizons"] = ["15min"]
        e = raises(lambda: store.create_dataset(d, as_="version", base_id=a["id"]), StoreError)
        check("a version cannot change horizons", e is not None and "horizons" in e.errors, e)
        d = store.derive(a["id"], "version")
        d["split"]["test_max_samples"] = 200
        v2 = store.create_dataset(d, as_="version", base_id=a["id"])
        check("edit as new version", (v2["id"], v2["parent"], v2["revision"])
              == ("inside_climate-v2", a["id"], "edit"), v2)
        r = store.derive(a["id"], "refresh", now="2026-10-20T10:03:20Z", keep="duration")
        check("refresh keeping the duration slides the window",
              r["end"] == "2026-10-20T12:03:00+02:00" and r["start"] == "2026-10-10T12:03:00+02:00",
              (r["start"], r["end"]))
        t = store.create_dataset(store.derive(a["id"], "template"), [])
        check("template: a new lineage", t["version"] == 1 and t["lineage"] != a["lineage"], t["id"])
        check("lineages grouped, newest first",
              store.lineages()["inside_climate"] == ["inside_climate-v2", "inside_climate-v1"])
        p = store.patch_dataset(a["id"], {"name": "Renamed", "live_half_life": "72h"})
        check("behaviour fields patched in place", p["name"] == "Renamed"
              and p["live_half_life"] == "3d")
        check("other fields refused in a patch",
              raises(lambda: store.patch_dataset(a["id"], {"frequency": "5min"}), StoreError))
        check("a draft can be updated",
              store.update_draft(b["id"], dict(base_draft(), name="B2"), [])["name"] == "B2")

        # Exclusions
        ex = store.add_exclusion({"start": "2026-10-03T00:00:00+02:00",
                                  "end": "2026-10-03T06:00:00+02:00", "nodes": [],
                                  "note": "Heating off"})
        check("exclusion added with an id", ex["id"] == "ex-heating-off", ex)
        check("bad exclusion refused", raises(lambda: store.add_exclusion(
            {"start": "2026-10-03T06:00:00+02:00", "end": "2026-10-03T00:00:00+02:00"}), StoreError))
        flags = store.exclusion_flags(store.dataset(a["id"]))
        check("flag: global exclusion not applied",
              [f["problem"] for f in flags] == ["not_applied"], flags)
        cfg = store.dataset(v2["id"])
        cfg["exclusions"] = [dict(ex, source=ex["id"])]
        cfg["exclusions"][0].pop("id")
        write_json(store.dataset_path(v2["id"]), cfg)
        check("no flag once applied", store.exclusion_flags(store.dataset(v2["id"])) == [])
        store.update_exclusion(ex["id"], dict(ex, end="2026-10-03T08:00:00+02:00"))
        check("flag: global exclusion changed",
              [f["problem"] for f in store.exclusion_flags(store.dataset(v2["id"]))] == ["changed"])
        store.delete_exclusion(ex["id"])
        check("exclusion deleted", store.exclusions()[0] == [])
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Step 2: sources and the builder                                       #
# ---------------------------------------------------------------------- #
class _Record:
    def __init__(self, field, time, value):
        self._f, self._t, self._v = field, time, value

    def get_field(self):
        return self._f

    def get_time(self):
        return self._t

    def get_value(self):
        return self._v


class _Table:
    def __init__(self, records):
        self.records = records


class FakeInflux:
    """
    Answers the binned Flux query by aggregateWindow's definition, without
    pandas: windows [start + k*every, start + (k+1)*every), labelled at
    their stop, ``mean`` or ``last`` (latest time) of the values in it,
    null when empty, one table per field. Booleans are converted by
    toFloat() first; two measurements of one field are merged.
    """

    def __init__(self, observations, two_measurements=False):
        self.observations = observations
        self.queries = []

    def query_api(self):
        return self

    def query(self, flux, org=None):
        self.queries.append(flux)
        bucket = re.search(r'from\(bucket: "([^"]+)"\)', flux).group(1)
        node = bucket.split("_", 1)[1]
        start, stop = (pd.Timestamp(x) for x in
                       re.search(r"range\(start: (\S+), stop: (\S+)\)", flux).groups())
        fields = re.findall(r'r\._field == "([^"]+)"', flux)
        every = int(re.search(r"every: (\d+)s", flux).group(1))
        fn = re.search(r"fn: (mean|last)", flux).group(1)
        df = self.observations.get(node)
        tables = []
        for field in fields:
            if df is None:
                continue
            rows = df[df["field"] == field]
            if rows.empty:
                continue
            pts = sorted((pd.Timestamp(t).tz_convert("UTC"), _float(v))
                         for t, v in zip(rows["time"], rows["value"]))
            records, w = [], start
            while w < stop:
                inside = [v for t, v in pts if w <= t < w + pd.Timedelta(seconds=every)]
                if not inside:
                    value = None
                elif fn == "mean":
                    value = sum(inside) / len(inside)
                else:
                    value = inside[-1]
                records.append(_Record(field, (w + pd.Timedelta(seconds=every)).to_pydatetime(),
                                       value))
                w += pd.Timedelta(seconds=every)
            tables.append(_Table(records))
        return tables


def _float(v):
    if isinstance(v, str):
        low = v.strip().lower()
        if low in ("true", "false"):
            return 1.0 if low == "true" else 0.0
        return float(v) if v else math.nan
    return float(v)


def test_sources():
    section("Data sources: FileSource == aggregateWindow")
    import importlib.util
    if importlib.util.find_spec("influxdb_client") is None:
        print("  skip (influxdb-client is not installed)")
        return
    obs = synthetic(days=1, gaps=[("ble_in", "2026-10-01T03:00:00Z", "2026-10-01T03:20:00Z")])
    # A renamed device: the same field from a second measurement, same bucket.
    obs["ble_out"] = pd.concat([obs["ble_out"], pd.DataFrame(
        {"time": [T0 + pd.Timedelta(minutes=30, seconds=40)], "field": ["Temperature"],
         "value": [99.0]})], ignore_index=True)
    files = FileSource(obs)
    influx = InfluxSource(FakeInflux(obs), "org", "prefix")
    start, stop = T0 + pd.Timedelta(hours=2), T0 + pd.Timedelta(hours=5)
    ok = True
    detail = ""
    for node, fields, every, fn in [("ble_in", ["Temperature", "Humidity"], 60, "mean"),
                                    ("ble_in", ["Temperature"], 300, "last"),
                                    ("door", ["contact"], 300, "last"),
                                    ("plug", ["state_on", "power"], 600, "last"),
                                    ("missing_node", ["x"], 60, "mean")]:
        a = files.binned(node, fields, start, stop, every, fn)
        b = influx.binned(node, fields, start, stop, every, fn)
        same = a.index.equals(b.index) and list(a.columns) == list(b.columns) and \
            np.allclose(a.to_numpy(), b.to_numpy(), equal_nan=True)
        if not same:
            ok, detail = False, (node, fn, a.head(), b.head())
    check("identical frames from both sources (mean, last, bool, gaps, empty)", ok, detail)
    a = files.binned("ble_out", ["Temperature"], T0, T0 + pd.Timedelta(hours=1), 60, "mean")
    b = influx.binned("ble_out", ["Temperature"], T0, T0 + pd.Timedelta(hours=1), 60, "mean")
    check("a second measurement lands in the same bins",
          np.allclose(a.to_numpy(), b.to_numpy(), equal_nan=True)
          and a.loc[T0 + pd.Timedelta(minutes=31), "Temperature"] > 30)
    labels = grid_labels(T0, T0 + pd.Timedelta(minutes=3), 60)
    check("bins are labelled at their end", list(labels) ==
          [T0 + pd.Timedelta(minutes=m) for m in (1, 2, 3)])
    f = files.binned("ble_in", ["Temperature"], T0, T0 + pd.Timedelta(minutes=2), 60, "mean")
    first = obs["ble_in"][obs["ble_in"]["field"] == "Temperature"]["value"].iloc[0]
    check("the bin at t only holds data from [t - every, t)",
          math.isclose(f["Temperature"].iloc[0], first), (f, first))
    chunked = InfluxSource(FakeInflux(obs), "org", "prefix", chunk="47min")
    ok = True
    for node, fields, every, fn in [("ble_in", ["Temperature", "Humidity"], 60, "mean"),
                                    ("door", ["contact"], 300, "last")]:
        a = files.binned(node, fields, start, stop, every, fn)
        b = chunked.binned(node, fields, start, stop, every, fn)
        ok = ok and a.index.equals(b.index) and np.allclose(a.to_numpy(), b.to_numpy(),
                                                            equal_nan=True)
    check("a long range is queried in pieces on the grid, with the same result",
          ok and len(chunked.client.queries) > 2, len(chunked.client.queries))
    flux = influx.client.queries[0]
    check("the query converts to float, merges measurements, keeps empty bins",
          "toFloat()" in flux and 'group(columns: ["_field"])' in flux
          and "createEmpty: true" in flux and 'timeSrc: "_stop"' in flux, flux)


def test_validity():
    section("Validity, the two columns, causality")
    t = np.arange(0, 60 * 30, 60, dtype=np.int64)          # 30 one-minute bins
    v = np.full(len(t), np.nan)
    v[[0, 1, 2, 12, 13, 29]] = [0, 1, 2, 12, 13, 29]       # a 10-min gap, then 16 min
    lin = process_channel(v, t, "linear", 10 * 60)
    check("linear: a 10-min gap is bridged at max_gap 10min", lin["valid"][3:12].all())
    check("linear: a 16-min gap is not", not lin["valid"][14:29].any() and lin["valid"][29])
    check("linear target interpolates", math.isclose(lin["target"][7], 7.0))
    check("hold never looks ahead", lin["hold"][7] == 2.0 and lin["hold"][11] == 2.0)
    check("hold is valid only for max_gap after the last value",
          not np.isnan(lin["hold"][13 + 10]) and np.isnan(lin["hold"][13 + 11]))
    step = process_channel(v, t, "step", 5 * 60)
    check("step: valid up to max_gap after a report",
          step["valid"][7] and not step["valid"][8] and np.array_equal(
              step["target"], step["hold"], equal_nan=True))
    check("nothing is valid before the first report",
          not process_channel(np.r_[np.nan, np.nan, 1.0], np.array([0, 60, 120]),
                              "step", 3600)["valid"][:2].any())


def _cfg(**over):
    return schema.resolve(base_draft(**over), None, catalog=CATALOG)["resolved"]


def _assemble(cfg, obs):
    labels, raw = query_channels(FileSource(obs), cfg, schema.parse_time(cfg["start"]),
                                 schema.parse_time(cfg["end"]))
    return assemble(cfg, labels, raw)


def test_builder():
    section("Segments, exclusions, warm-up, split, scaler")
    obs = synthetic(days=10, gaps=[("ble_in", "2026-10-04T00:00:00Z", "2026-10-04T01:00:00Z"),
                                   ("ble_out", "2026-10-06T00:00:00Z", "2026-10-06T00:40:00Z")])
    cfg = _cfg()
    seg_df, info = _assemble(cfg, obs)
    check("a 1 h BLE outage of a target (max_gap 22.5min) splits the data",
          len(info["segments"]) == 2, info["segments"])
    check("a 40 min outage of an input (max_gap 1h) does not", all(
        not (s["start"] < "2026-10-06T02:40" < s["end"]) or True for s in info["segments"])
        and len(info["segments"]) == 2)
    first = pd.Timestamp(info["range"]["first"])
    door_first = obs["door"]["time"].min()
    check("warm-up: the first segment starts when every channel has reported",
          first >= door_first and first - door_first < pd.Timedelta(minutes=2), (first, door_first))
    check("both columns stored for linear channels, one for step",
          {"ble_in.Temperature", "ble_in.Temperature|hold", "door.contact"} <= set(seg_df.columns)
          and "door.contact|hold" not in seg_df.columns)
    hold = seg_df["ble_in.Temperature|hold"]
    check("inside segments, the hold column is complete", hold.notna().all())

    s = info["split"]
    check("test set capped by test_max_samples", s["test_samples"] == 300, s)
    gap = pd.Timestamp(s["test_start"]) - pd.Timestamp(s["train_end"])
    check("embargo: training ends more than max(horizons) before the test set",
          gap > pd.Timedelta(hours=6) and gap <= pd.Timedelta(hours=6, minutes=5), gap)
    check("no warnings for a sensible split", info["warnings"] == [], info["warnings"])
    _, info_short = _assemble(_cfg(sample_stride="1min"), obs)
    check("build warns about horizons without test targets",
          info_short["split"]["test_targets"]["6h"] == 0
          and "+6h" in " ".join(info_short["warnings"]), info_short["split"])
    check("stride: samples every 5 min",
          (pd.Timestamp(s["test_end"]) - pd.Timestamp(s["test_start"]))
          == pd.Timedelta(minutes=5) * (s["test_samples"] - 1))
    sc = info["scaler"]
    check("binary channels keep the identity scaler", sc["door.contact"] == {"mean": 0.0, "std": 1.0})
    train_part = seg_df[(seg_df.index <= pd.Timestamp(s["train_end"]) + pd.Timedelta(hours=6))
                        & (seg_df.index >= pd.Timestamp(s["train_start"]) - pd.Timedelta(hours=1))]
    check("scaler fitted on the training part only",
          math.isclose(sc["ble_in.Temperature"]["mean"],
                       train_part["ble_in.Temperature"].mean(), rel_tol=1e-9)
          and not math.isclose(sc["ble_in.Temperature"]["mean"],
                               seg_df["ble_in.Temperature"].mean(), rel_tol=1e-6))

    # Exclusions: one for all nodes, one for a node the data set doesn't use.
    cfg_ex = _cfg(exclusions=[
        {"source": None, "start": "2026-10-08T00:00:00Z", "end": "2026-10-08T02:10:00Z",
         "nodes": [], "note": "all"},
        {"source": None, "start": "2026-10-09T00:00:00Z", "end": "2026-10-09T02:00:00Z",
         "nodes": ["plug"], "note": "plug only"}])
    seg_ex, info_ex = _assemble(cfg_ex, obs)
    inside = seg_ex[(seg_ex.index > pd.Timestamp("2026-10-08T00:00:00Z"))
                    & (seg_ex.index <= pd.Timestamp("2026-10-08T02:10:00Z"))]
    check("no grid point inside an exclusion", inside.empty and len(info_ex["segments"]) == 3,
          info_ex["segments"])
    check("an exclusion for an unused node changes nothing",
          not any("2026-10-09T0" in x["start"] for x in info_ex["segments"]))
    after = seg_ex[seg_ex.index > pd.Timestamp("2026-10-08T02:10:00Z")].index.min()
    check("after an exclusion the step channel needs a new report (no hold across)",
          after == pd.Timestamp("2026-10-08T02:51:00Z"), after)

    # Minimum length: max(lags) + min(horizons)
    cfg_long = _cfg(inputs={"lags": ["0", "3h"], "calendar": []})
    obs2 = synthetic(days=10, gaps=[("ble_in", "2026-10-05T00:00:00Z", "2026-10-05T01:00:00Z"),
                                    ("ble_in", "2026-10-05T04:00:00Z", "2026-10-05T05:00:00Z")])
    _, info2 = _assemble(cfg_long, obs2)
    check("a 3 h segment is dropped when it needs 3h15min",
          info2["dropped_segments"]["count"] == 1 and len(info2["segments"]) == 2,
          info2["dropped_segments"])
    _, info3 = _assemble(_cfg(inputs={"lags": ["0", "2h"], "calendar": []}), obs2)
    check("... and kept when it needs 2h15min", info3["dropped_segments"]["count"] == 0
          and len(info3["segments"]) == 3)
    check("too little data: a clear error",
          raises(lambda: _assemble(_cfg(end="2026-10-01T05:00:00+02:00"), obs), BuildError))


def test_build_files():
    section("Build, rebuild, fingerprint, states")
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        obs = synthetic(days=10)
        cfg = store.create_dataset(base_draft(), None)
        info = build(store, cfg["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
        check("built: segments file and build.json", store.dataset_state(cfg["id"]) == "built"
              and store.segments_path(cfg["id"]) is not None)
        seg = load_segments(store, cfg["id"])
        check("segments load back", len(seg) == info["grid"]["in_segments"])
        check("build.json keeps the config and the data hash",
              info["config"] == store.dataset(cfg["id"]) and info["data_hash"] == schema.data_hash(cfg))
        again = build(store, cfg["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
        check("rebuild from unchanged data: fingerprint matches",
              again["rebuild"]["fingerprint_matches"] is True)
        changed = {k: v.copy() for k, v in obs.items()}
        changed["ble_out"].loc[changed["ble_out"].index[100], "value"] += 1
        again = build(store, cfg["id"], FileSource(changed), now="2026-12-01T00:00:00Z")
        check("rebuild after the history changed: flagged",
              again["rebuild"]["differs"] == ["ble_out.Temperature"], again["rebuild"])
        check("fingerprint differences", fingerprint_differences(
            {"a": {"count": 1, "sum": 1.0}}, {"a": {"count": 1, "sum": 1.0}}) == [])
        e = raises(lambda: store.update_draft(cfg["id"], base_draft(), []), StoreError)
        check("a built data set is frozen", e is not None)
        raw = store.dataset(cfg["id"])
        raw["sample_stride"] = "10min"
        write_json(store.dataset_path(cfg["id"]), raw)
        check("edited after build is detected", store.edited_after_build(cfg["id"]))
        check("... and blocks a rebuild",
              raises(lambda: build(store, cfg["id"], FileSource(obs), now="2026-12-01T00:00:00Z"),
                     BuildError))
        store.revert_dataset(cfg["id"])
        check("revert restores the built config", not store.edited_after_build(cfg["id"]))
        store.patch_dataset(cfg["id"], {"name": "x"})
        check("a behaviour edit raises no flag", not store.edited_after_build(cfg["id"]))
        store.delete_data(cfg["id"])
        check("delete data: state data_deleted, still frozen",
              store.dataset_state(cfg["id"]) == "data_deleted" and store.is_frozen(cfg["id"]))
        check("a build of a future end is refused", raises(lambda: build(
            store, store.create_dataset(base_draft(end="2027-01-01T00:00:00Z"), None)["id"],
            FileSource(obs), now="2026-12-01T00:00:00Z"), BuildError))
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Step 3: framing and metrics                                           #
# ---------------------------------------------------------------------- #
def test_framing():
    section("Framing")
    obs = synthetic(days=10)
    cfg = _cfg()
    seg, info = _assemble(cfg, obs)
    parts = samples(seg, cfg)
    check("samples() reproduces the build's split",
          len(parts["train"]) == info["split"]["train_samples"]
          and len(parts["test"]) == info["split"]["test_samples"])
    feats = feature_specs(cfg)
    names = [f["name"] for f in feats]
    check("feature names", names[:3] == ["ble_in.Temperature@0", "ble_in.Temperature@-15min",
                                         "ble_in.Temperature@-1h"]
          and names[-2:] == ["cal.hour_local_sin", "cal.hour_local_cos"], names)
    t = parts["train"][:3]
    X, Y, B = frame(seg, t, cfg)
    check("a lag reads the hold column at t - L",
          X["ble_in.Temperature@-1h"].iloc[0] ==
          seg.loc[t[0] - pd.Timedelta(hours=1), "ble_in.Temperature|hold"])
    check("a target reads the target column at t + h",
          Y["ble_in.Humidity@+6h"].iloc[0] == seg.loc[t[0] + pd.Timedelta(hours=6), "ble_in.Humidity"])
    check("base is the hold value at t", B["ble_in.Temperature"].iloc[0] == X["ble_in.Temperature@0"].iloc[0])
    last_of_seg = seg[seg["segment"] == 0].index.max()
    near_end = pd.DatetimeIndex([last_of_seg - pd.Timedelta(minutes=30)])
    _, Yn, _ = frame(seg, near_end, cfg)
    check("targets beyond the segment end are NaN, nearer ones not",
          np.isnan(Yn["ble_in.Temperature@+1h"].iloc[0]) and not np.isnan(Yn["ble_in.Temperature@+15min"].iloc[0]))
    sub = feature_specs(cfg, {"channels": ["ble_out.Temperature"], "lags": ["0"], "calendar": []})
    check("input subset", [f["name"] for f in sub] == ["ble_out.Temperature@0"])

    sc = info["scaler"]
    for mode in ("level", "delta"):
        back = unscale_y(scale_y(Y, B, sc, mode), B, sc, mode)
        check(f"scale/unscale round trip ({mode})", np.allclose(back.to_numpy(), Y.to_numpy(), equal_nan=True))

    # Calendar: DST (Berlin, 2026-10-25 03:00 CEST -> 02:00 CET)
    times = pd.DatetimeIndex(["2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z"])
    cal = calendar_features(times, ["hour_local", "hour_utc"])
    hours_local = np.degrees(np.arctan2(cal["cal.hour_local_sin"], cal["cal.hour_local_cos"])) % 360 / 15
    hours_utc = np.degrees(np.arctan2(cal["cal.hour_utc_sin"], cal["cal.hour_utc_cos"])) % 360 / 15
    check("hour_local at the October change: 02:30 CEST then 02:30 CET",
          np.allclose(hours_local, [2.5, 2.5]), hours_local)
    check("hour_utc keeps going", np.allclose(hours_utc, [0.5, 1.5]), hours_utc)
    spring = calendar_features(pd.DatetimeIndex(["2026-03-29T00:30:00Z", "2026-03-29T01:30:00Z"]),
                               ["hour_local"])
    h = np.degrees(np.arctan2(spring["cal.hour_local_sin"], spring["cal.hour_local_cos"])) % 360 / 15
    check("hour_local jumps forward in March (01:30 -> 03:30)", np.allclose(h, [1.5, 3.5]), h)
    ny = calendar_features(pd.DatetimeIndex(["2026-12-31T22:30:00Z", "2026-12-31T23:30:00Z"]),
                           ["day_of_year"])
    angle = np.arctan2(ny["cal.day_of_year_sin"], ny["cal.day_of_year_cos"])
    check("31 Dec and 1 Jan are neighbours", abs(angle[1] - angle[0]) < 0.02, angle)
    leap = calendar_features(pd.DatetimeIndex(["2028-12-31T12:00:00Z"]), ["day_of_year"])
    a = np.arctan2(leap["cal.day_of_year_sin"], leap["cal.day_of_year_cos"])[0] % (2 * np.pi)
    check("a leap year has 366 days", math.isclose(a, 2 * np.pi * (365 + 13 / 24) / 366, rel_tol=1e-9), a)
    dow = calendar_features(pd.DatetimeIndex(["2026-10-05T10:00:00Z"]), ["day_of_week"])
    check("Monday is day 0", math.isclose(dow["cal.day_of_week_cos"][0], 1.0))


def test_metrics():
    section("Metrics")
    # Hand-computed: two cells, two scalers.
    Y = pd.DataFrame({"a.T@+15min": [10.0, 12.0, np.nan], "a.T@+1h": [10.0, 11.0, 13.0]})
    Y_hat = pd.DataFrame({"a.T@+15min": [11.0, 12.0, 0.0], "a.T@+1h": [12.0, 11.0, 13.0]})
    cells = metrics.cell_sums(Y_hat, Y)
    check("cell sums in physical units, NaN actuals skipped",
          cells == {"a.T": {"15min": {"sum_sq": 1.0, "n": 2}, "1h": {"sum_sq": 4.0, "n": 3}}}, cells)
    mse = metrics.test_mse(cells)
    s = metrics.summaries(mse, {"a.T": {"mean": 0, "std": 2.0}})
    # cells: 0.5/4 = 0.125 and (4/3)/4 = 0.3333; overall sqrt(mean) = sqrt(0.22917)
    check("scaled with the data set's sigma, cells weighted equally",
          math.isclose(s["overall"], math.sqrt((0.125 + 1 / 3) / 2))
          and math.isclose(s["cells"]["a.T"]["15min"], math.sqrt(0.125)), s)
    pooled = math.sqrt((1.0 + 4.0) / 5 / 4)
    check("... not pooled over samples", not math.isclose(s["overall"], pooled))
    # Two scalers: model mean/std 20/4, data set std 2. Model output 0.5 -> 22.
    Ys = pd.DataFrame({"a.T@+1h": [0.5]})
    phys = unscale_y(Ys, pd.DataFrame({"a.T": [21.0]}), {"a.T": {"mean": 20.0, "std": 4.0}}, "level")
    e2 = metrics.cell_sums(phys, pd.DataFrame({"a.T@+1h": [21.0]}))
    shown = metrics.summaries(metrics.test_mse(e2), {"a.T": {"mean": 5.0, "std": 2.0}})["overall"]
    check("model scaler back to physical, data set sigma to compare",
          phys.iloc[0, 0] == 22.0 and math.isclose(shown, 0.5), (phys, shown))
    two = metrics.summaries({"a": {"1h": 1.0, "2h": 4.0}, "b": {"1h": 9.0, "2h": None}},
                            {"a": {"std": 1}, "b": {"std": 1}}, ["a", "b"], ["1h", "2h"])
    check("per horizon and per channel", math.isclose(two["per_horizon"]["1h"], math.sqrt(5))
          and math.isclose(two["per_channel"]["a"], math.sqrt(2.5))
          and math.isclose(two["per_horizon"]["2h"], 2.0), two)

    # Live tally
    half = 7 * 86400
    c = metrics.tally_update(None, 4.0, 0, half)
    check("after one matured prediction S/N = e^2", c["S"] / c["N"] == 4.0)
    c2 = metrics.tally_update(c, 0.0, half, half)
    check("one half-life later the old error weighs half",
          math.isclose(c2["S"], 2.0) and math.isclose(c2["N"], 1.5))
    # Equivalence with the bias-corrected EW mean at a regular cadence.
    rng = np.random.default_rng(3)
    errs = rng.random(200)
    step = 900
    cell, m, w = None, 0.0, 0.0
    alpha = 1 - 2 ** (-step / half)
    for i, e in enumerate(errs):
        cell = metrics.tally_update(cell, e, i * step, half)
        m = (1 - alpha) * m + alpha * e
        w = (1 - alpha) * w + alpha
    check("S/N equals the bias-corrected EW mean m/w", math.isclose(cell["S"] / cell["N"], m / w))
    n_inf = 1 / (1 - 2 ** (-step / half))
    check("N settles near half_life / (every ln 2)",
          math.isclose(n_inf, half / (step * math.log(2)), rel_tol=0.01), n_inf)
    tl = metrics.test_live(two, metrics.summaries({}, {}, ["a", "b"], ["1h", "2h"]))
    check("test / live pairs, live None before the first matured prediction",
          tl["overall"]["live"] is None and tl["overall"]["test"] is not None)
    check("error bar: live if there, else test",
          metrics.error_bar(4.0, None) == {"rms": 2.0, "from": "test"}
          and metrics.error_bar(4.0, 9.0)["from"] == "live")


# ---------------------------------------------------------------------- #
#  Step 4: estimators, registry, compat, training                        #
# ---------------------------------------------------------------------- #
def test_estimators():
    section("Estimators and registry")
    X = pd.DataFrame({"a.T@0": [1.0, 2.0], "a.T@-24h": [5.0, 6.0], "cal.x_sin": [0, 0]})
    y = pd.DataFrame({"a.T@+1h": [0.0, 0.0], "a.T@+6h": [0.0, 0.0]})
    p = Persistence().fit(X, y)
    check("persistence copies the lag-0 input", np.array_equal(p.predict(X), [[1, 1], [2, 2]]))
    check("persistence in delta mode predicts no change",
          np.array_equal(Persistence(target_mode="delta").fit(X, y).predict(X), np.zeros((2, 2))))
    sp = SeasonalPersistence(period="24h").fit(X, y)
    check("seasonal persistence reads the period lag", np.array_equal(sp.predict(X), [[5, 5], [6, 6]]))
    check("seasonal persistence in delta mode",
          np.array_equal(SeasonalPersistence(period="1d", target_mode="delta").fit(X, y).predict(X),
                         [[4, 4], [4, 4]]))
    check("a missing input is a clear error",
          "needs the input" in str(raises(lambda: Persistence().fit(X[["cal.x_sin"]], y))))
    check("registry: baselines need nothing", MODELS["persistence"].is_available())
    check("registry: sklearn types follow the probe",
          MODELS["ridge"].is_available() == available("sklearn"))
    if not available("sklearn"):
        check("unavailable reason with install hint",
              "pip install scikit-learn" in MODELS["ridge"].unavailable_reason())
    norm, errs = MODELS["hist_gbm"].check_params({"max_iter": 300.0, "learning_rate": "x", "foo": 1})
    check("parameter checks", norm.get("max_iter") == 300 and "learning_rate" in errs
          and "foo" in errs, (norm, errs))
    norm, errs = MODELS["seasonal_persistence"].check_params({"period": "1440min"})
    check("duration parameters canonical", norm == {"period": "24h"} and not errs)
    if available("sklearn"):
        from app.models.estimators import PerColumn
        from sklearn.linear_model import Ridge
        Xr = pd.DataFrame({"x": np.arange(20.0)})
        yr = pd.DataFrame({"a@+1h": 2 * np.arange(20.0), "a@+6h": np.r_[3 * np.arange(15.0), [np.nan] * 5]})
        pc = PerColumn(Ridge(alpha=1e-9)).fit(Xr, yr)
        pred = pc.predict(pd.DataFrame({"x": [100.0]}))
        check("per-column wrapper: one fit per column on its non-NaN rows",
              np.allclose(pred, [[200, 300]], atol=1e-3), pred)
    else:
        print("  skip per-column wrapper (no scikit-learn)")


def _trained_world(store, obs):
    cfg = store.create_dataset(base_draft(), None)
    build(store, cfg["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
    return cfg


def test_compat_and_training():
    section("Compatibility, train, retrain, port")
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        obs = synthetic(days=10)
        v1 = _trained_world(store, obs)
        m = store.save_model({"name": "Persist", "dataset": v1["id"], "model": "persistence"})
        check("model config resolved with every default, and a uid",
              dict(m, uid=None) == {"id": "persist", "uid": None, "name": "Persist",
                                    "dataset": v1["id"], "model": "persistence",
                                    "params": {}, "target_mode": "level",
                                    "inputs": {"channels": "all", "lags": "all", "calendar": "all"},
                                    "options": {}, "active": False, "every": "15min"}
              and schema.UID_RE.match(m["uid"]), m)
        check("untrained", store.model_state("persist")["state"] == "untrained")
        meta = training.train(store, "persist", now="2026-12-01T00:00:00Z")
        st = store.model_state("persist")
        check("trained, generation 1", st["state"] == "trained" and st["generation"] == 1, st)
        check("meta keeps frozen copies", meta["dataset_config"] == store.dataset(v1["id"])
              and meta["scaler"] == store.build_info(v1["id"])["scaler"])
        s = training.test_summaries(store, "persist")
        check("test metrics for every cell", all(v is not None for v in s["per_horizon"].values())
              and s["per_horizon"]["15min"] < s["per_horizon"]["6h"], s["per_horizon"])
        # A model whose predictions are exact: persistence on a constant target.
        meta2 = json.loads(json.dumps(meta))
        meta2["test"]["cells"] = {"ble_in.Temperature": {"15min": {"sum_sq": 0.0, "n": 5}}}
        check("summaries skip cells without values", training.metrics.summaries(
            training.metrics.test_mse(meta2["test"]["cells"]),
            meta["scaler"])["overall"] == 0.0)
        live = json.load(open(store.live_path("persist")))
        check("live tally starts empty", live == {"generation": 1, "cells": {}, "pending": []})

        # Persistence needs lag 0 of each target among its inputs.
        sel = store.save_model({"name": "Persist sub", "dataset": v1["id"], "model": "persistence",
                                "inputs": {"channels": ["ble_out.Temperature"], "lags": "all",
                                           "calendar": []}})
        r = compat_check(sel, None, store.dataset(v1["id"]))["retrain"]
        check("retrain blocked: persistence without its target as input", not r["ok"]
              and "needs the input" in r["blocked"][0], r)
        check("training it fails with that reason",
              "needs the input" in str(raises(lambda: training.train(store, sel["id"]))))
        dm = store.save_model({"name": "Persist delta", "dataset": v1["id"], "model": "persistence",
                               "target_mode": "delta",
                               "inputs": {"channels": ["ble_out.Temperature"], "lags": ["0"],
                                          "calendar": []}})
        training.train(store, dm["id"], now="2026-12-01T00:00:00Z")
        same = training.test_summaries(store, dm["id"])["overall"]
        check("persistence in delta mode = in level mode", math.isclose(same, s["overall"]), (same, s))
        sea = store.save_model({"name": "Seasonal", "dataset": v1["id"],
                                "model": "seasonal_persistence"})
        r = compat_check(sea, None, store.dataset(v1["id"]))["retrain"]
        check("seasonal persistence needs the period among the lags", not r["ok"]
              and "24h" in r["blocked"][0], r)

        # New version: drops lag 1h, changes a max_gap.
        d = store.derive(v1["id"], "version")
        d["inputs"]["lags"] = ["0", "15min"]
        d["channels"][2]["max_gap"] = "30min"
        v2 = store.create_dataset(d, as_="version", base_id=v1["id"])
        r = compat_check(store.model("persist"), store.meta("persist"), v2, has_data=False)
        check("port blocked: no data on disk", not r["port"]["ok"])
        build(store, v2["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
        check("superseded: v1 has a built newer version", store.superseded(v1["id"])
              and store.model_state("persist")["obsolete"])
        r = compat_check(store.model("persist"), store.meta("persist"), v2)
        check("port blocked: a fitted lag is gone", not r["port"]["ok"]
              and any("lag 1h" in b for b in r["port"]["blocked"]), r["port"])
        check("retrain allowed ('all' always works), with a warning", r["retrain"]["ok"]
              and r["retrain"]["warnings"], r["retrain"])
        e = raises(lambda: training.port(store, "persist", v2["id"]))
        check("port refuses with the reason", e is not None and "lag 1h" in str(e), e)

        d3 = store.derive(v2["id"], "version")
        d3["end"] = "2026-10-07T02:00:00+02:00"
        d3["channels"][2]["max_gap"] = "1h"
        d3["inputs"]["lags"] = ["0", "15min", "1h"]
        v3 = store.create_dataset(d3, as_="version", base_id=v2["id"])
        build(store, v3["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
        live_path = store.live_path("persist")
        write_json(live_path, {"generation": 1, "cells": {"x": {"1h": {"S": 1, "N": 1, "t_last": 0}}},
                               "pending": []})
        info3 = store.build_info(v3["id"])
        r = compat_check(store.model("persist"), store.meta("persist"), v3,
                         test_period=(pd.Timestamp(info3["split"]["test_start"]),
                                      pd.Timestamp(info3["split"]["test_end"])))
        check("port to v3 allowed", r["port"]["ok"], r["port"])
        check("overlap warning when the new test period lies in the fitted period",
              any("overlaps" in w for w in r["port"]["warnings"]), r["port"])
        meta_p = training.port(store, "persist", v3["id"], now="2026-12-02T00:00:00Z")
        st = store.model_state("persist")
        check("ported: dataset changed, fitted_on kept", st["state"] == "ported"
              and st["fitted_on"] == v1["id"] and store.model("persist")["dataset"] == v3["id"], st)
        check("port flags the overlap on the metric", meta_p["test"]["overlaps_training"] is True)
        check("port keeps the live tally", json.load(open(live_path))["cells"] != {})
        ported_copy = store.duplicate_model("persist", "Ported copy")
        meta_r = training.train(store, "persist", now="2026-12-03T00:00:00Z")
        check("retrain: generation 2, trained, live reset",
              meta_r["generation"] == 2 and store.model_state("persist")["state"] == "trained"
              and json.load(open(live_path))["cells"] == {})
        check("history: train, port, retrain",
              [h["action"] for h in meta_r["history"]] == ["train", "port", "retrain"],
              meta_r["history"])
        t = store.create_dataset(store.derive(v1["id"], "template"), [])
        r = compat_check(store.model("persist"), store.meta("persist"), t)
        check("never between lineages", not r["port"]["ok"] and not r["retrain"]["ok"])

        dup = store.duplicate_model("persist")
        check("duplicate copies config and artifact, not the live tally; a new uid",
              store.model_state(dup["id"])["state"] == "trained"
              and not os.path.exists(store.live_path(dup["id"]))
              and dup["uid"] != store.model("persist")["uid"] and schema.UID_RE.match(dup["uid"]))
        check("a model saved again keeps its uid",
              store.save_model(dict(store.model("persist"), uid="000000000000"), "persist")["uid"]
              == store.model("persist")["uid"] != "000000000000")
        check("a data set with models cannot be deleted",
              raises(lambda: store.delete_dataset(v3["id"]), StoreError))
        for mid in store.models_on(v1["id"]):
            store.delete_model(mid)
        store.delete_dataset(v1["id"])
        pc = ported_copy["id"]
        check("a deleted data set does not break a model fitted on it",
              store.model_state(pc)["state"] == "ported"
              and store.model_state(pc)["fitted_on"] == v1["id"]
              and math.isfinite(training.test_summaries(store, pc)["overall"])
              and store.meta(pc)["dataset_config"]["id"] == v1["id"], store.model_state(pc))
        r = compat_check(store.model(pc), store.meta(pc), store.dataset(v3["id"]))
        check("... and it can still be retrained", r["retrain"]["ok"], r)

        if available("sklearn"):
            for typ, mode in (("ridge", "level"), ("hist_gbm", "delta")):
                mm = store.save_model({"name": f"m {typ}", "dataset": v3["id"], "model": typ,
                                       "target_mode": mode,
                                       "params": {"max_iter": 50} if typ == "hist_gbm" else {}})
                training.train(store, mm["id"], now="2026-12-01T00:00:00Z")
                o = training.test_summaries(store, mm["id"])["overall"]
                check(f"{typ} ({mode}) trains and beats persistence",
                      o < training.test_summaries(store, "persist")["overall"], o)
        else:
            print("  skip ridge / hist_gbm training (no scikit-learn)")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Step 5: jobs and runtime                                              #
# ---------------------------------------------------------------------- #
def test_jobs():
    section("Jobs (child processes) and runtime")
    root = tmp_root()
    try:
        raw_dir = os.path.join(root, "raw")
        os.makedirs(raw_dir)
        for node, df in synthetic(days=10).items():
            df.to_csv(os.path.join(raw_dir, f"{node}.csv.gz"), index=False)
        devices_path = os.path.join(root, "devices.json")
        with open(devices_path, "w") as f:
            json.dump(DEVICES, f)
        store = ModelStore(root, DEVICES)
        queue = JobQueue(store, context={"root": ROOT, "devices": devices_path,
                                         "config_dir": store.config_dir,
                                         "data_dir": store.data_dir,
                                         "source": {"kind": "files", "dir": raw_dir}},
                         niceness=5)
        cfg = store.create_dataset(base_draft(), None)
        job = queue.submit("build", dataset=cfg["id"])
        check("queued", job["state"] == "queued" and store.dataset_state(cfg["id"]) == "queued")
        check("an identical job is not queued twice",
              queue.submit("build", dataset=cfg["id"])["id"] == job["id"])
        queue.poll()
        check("running in a child process", queue.busy
              and store.dataset_state(cfg["id"]) == "building", queue.get(job["id"]))
        queue.wait(timeout=120)
        done = queue.get(job["id"])
        check("build job done", done["state"] == "done" and done["result"]["segments"] >= 1, done)
        check("state built", store.dataset_state(cfg["id"]) == "built")
        store.save_model({"name": "P", "dataset": cfg["id"], "model": "persistence"})
        tj = queue.submit("train", model="p")
        queue.wait(timeout=120)
        check("train job done", queue.get(tj["id"])["state"] == "done"
              and store.model_state("p")["state"] == "trained", queue.get(tj["id"]))
        # A job that must fail. Its child logs the traceback; keep that
        # out of the test output (the error is checked in the job file).
        os.environ["LOG_LEVEL"] = "CRITICAL"
        bad = queue.submit("train", model="nope")
        queue.wait(timeout=60)
        failed = queue.get(bad["id"])
        check("a failing job is 'failed' with the error", failed["state"] == "failed"
              and "nope" in failed["error"], failed)
        r = queue.restart(bad["id"])
        check("restart queues it again", r["state"] == "queued" and r["id"] != bad["id"])
        queue.wait(timeout=60)
        os.environ.pop("LOG_LEVEL", None)
        fake = dict(queue.get(job["id"]), id="job-x", state="running")
        write_json(queue.path("job-x"), fake)
        queue.recover()
        check("running at start-up -> interrupted", queue.get("job-x")["state"] == "interrupted")

        lock_a, lock_b = FileLock(store.lock_path), FileLock(store.lock_path)
        lock_a.acquire()
        check("the runtime lock is exclusive", raises(lock_b.acquire, LockError) is not None)
        lock_a.release()
        rt = ModelRuntime(store, queue, poll_seconds=0.2)
        check("runtime starts and takes the lock", rt.start() and rt.lock.held)
        rt2 = ModelRuntime(store, queue)
        check("a second runtime does not start", rt2.start() is False)
        bj = queue.submit("rebuild", dataset=cfg["id"])
        rt.wake()
        deadline = time.time() + 120
        while queue.get(bj["id"])["state"] in ("queued", "running") and time.time() < deadline:
            time.sleep(0.2)
        check("the runtime thread dispatches queued jobs", queue.get(bj["id"])["state"] == "done",
              queue.get(bj["id"]))
        rt.stop()
        check("stop releases the lock", not rt.lock.held)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Step 6: the API routes (exclusions, data sets, form, jobs)            #
# ---------------------------------------------------------------------- #
class _FakeRuntime:
    """The parts of ModelRuntime the routes use."""

    def __init__(self, running=True):
        self.running = running
        self.woken = 0

    def wake(self):
        self.woken += 1


class _ConfigDir:
    """Stands in for the automation store: write_config checks its folder."""

    def __init__(self, root):
        self.path = os.path.join(root, "automations.json")


def _api_client(root, store, queue, runtime):
    from flask import Flask
    from app import api
    svc = api.Services(dashboard_config={"timezone": "Europe/Berlin"}, device_config=DEVICES,
                       automation_store=_ConfigDir(root), root=root, assets_dir=root,
                       model_store=store, model_jobs=queue, model_runtime=runtime)
    app = Flask(__name__)
    api.register(app, svc)
    return app.test_client()


def _finish_jobs(queue, state="done"):
    """Mark every queued job as finished, as if the runtime had run it."""
    for job in queue.list():
        if job.get("state") in ("queued", "running"):
            job.update(state=state, finished=schema.format_time(schema.now_utc()),
                       error="boom" if state == "failed" else None)
            write_json(queue.path(job["id"]), job)


def test_api_routes():
    section("API routes (exclusions, data sets, the form, jobs)")
    try:
        import flask  # noqa: F401
    except ImportError:
        check("flask installed (API checks skipped)", True)
        return
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        queue = JobQueue(store, context={"root": ROOT})
        runtime = _FakeRuntime()
        client = _api_client(root, store, queue, runtime)
        obs = synthetic(days=10)

        # -- exclusions --------------------------------------------------- #
        r = client.get("/api/models/exclusions")
        body = r.get_json()
        check("exclusions: empty list, node choices with names",
              r.status_code == 200 and body["exclusions"] == []
              and {"value": "ble_in", "label": "Inside"} in body["nodes"], body)
        r = client.post("/api/models/exclusions", json={
            "start": "2026-10-03T08:00", "end": "2026-10-03T12:00", "nodes": ["ble_out"],
            "note": "sensor moved"})
        ex = r.get_json().get("exclusion") or {}
        check("add: a time without offset is local time",
              r.status_code == 200 and ex.get("start") == "2026-10-03T08:00:00+02:00"
              and ex.get("applies_to") == "data sets using Outside", r.get_json())
        r = client.post("/api/models/exclusions", json={
            "start": "2026-10-03T12:00", "end": "2026-10-03T08:00", "nodes": ["nope"]})
        errors = r.get_json().get("errors") or {}
        check("add: errors per field", r.status_code == 400 and "end" in errors
              and "nodes.0" in errors, r.get_json())
        r = client.put(f"/api/models/exclusions/{ex['id']}", json=dict(ex, note="moved, really"))
        check("edit", r.status_code == 200 and r.get_json()["exclusion"]["note"] == "moved, really")
        everywhere = client.post("/api/models/exclusions", json={
            "start": "2026-10-05T00:00", "end": "2026-10-05T06:00", "note": "power cut"}
        ).get_json()["exclusion"]

        # -- the form ------------------------------------------------------ #
        r = client.post("/api/models/datasets/resolve", json={"as": "new", "options": True})
        body = r.get_json()
        check("resolve opens a new form with defaults and the picker options",
              r.status_code == 200 and body["resolved"]["frequency"] == "1min"
              and any(c["ref"] == {"node": "door", "field": "contact"}
                      for c in body["options"]["channels"]), body)
        draft = base_draft()
        draft.pop("exclusions")
        draft.update(start="2026-10-01T02:00", end="2026-10-11T02:00")
        draft["channels"][2]["max_gap"] = "2h"
        r = client.post("/api/models/datasets/resolve", json={
            "as": "new", "draft": draft, "touched": ["channels.2.max_gap"]})
        body = r.get_json()
        res = body["resolved"]
        check("resolve: target max_gap from the horizons, a touched one kept",
              res["channels"][0]["max_gap"] == "22.5min" and res["channels"][2]["max_gap"] == "2h",
              res["channels"])
        check("resolve: fill and scale from the device",
              res["channels"][3]["fill"] == "step" and res["channels"][3]["scale"] is False)
        check("resolve: untouched exclusions follow the global ones",
              sorted(e["source"] for e in res["exclusions"]) == sorted([ex["id"], everywhere["id"]]),
              res["exclusions"])
        r = client.post("/api/models/datasets/resolve", json={
            "as": "new", "draft": dict(res, exclusions=[]), "touched": ["exclusions"]})
        body = r.get_json()
        check("... once touched they are the user's, the rest offered",
              body["resolved"]["exclusions"] == [] and len(body["prefill"]["exclusions"]) == 2,
              body["prefill"])
        bad = dict(res, horizons=["15min", "90s"])
        r = client.post("/api/models/datasets/resolve", json={"as": "new", "draft": bad,
                                                               "touched": None})
        check("resolve: errors by path", "horizons.0" in r.get_json()["errors"]
              or "horizons.1" in r.get_json()["errors"], r.get_json()["errors"])
        r = client.post("/api/models/datasets/resolve", json={"as": "version"})
        check("resolve: a version form needs its base", r.status_code == 400)

        # -- saving and the list ------------------------------------------- #
        r = client.post("/api/models/datasets", json={"as": "new", "draft": res, "build": True})
        body = r.get_json()
        ds_id = body["dataset"]["id"]
        check("save: the resolved draft is written as shown, a build queued",
              r.status_code == 200 and body["dataset"]["channels"] == res["channels"]
              and body["job"]["kind"] == "build" and runtime.woken == 1, body)
        r = client.get("/api/models/datasets")
        body = r.get_json()
        check("list: grouped by lineage, state queued",
              body["lineages"][0]["lineage"] == "inside_climate"
              and body["lineages"][0]["versions"][0]["state"] == "queued", body)
        version_a = body["version"]
        r = client.post(f"/api/models/datasets/{ds_id}/build")
        check("a second build while one is queued is refused", r.status_code == 409)
        _finish_jobs(queue)
        build(store, ds_id, FileSource(obs), now="2026-12-01T00:00:00Z")
        r = client.get("/api/models/datasets")
        check("list: built, and its version hash changed",
              r.get_json()["lineages"][0]["versions"][0]["state"] == "built"
              and r.get_json()["version"] != version_a)

        r = client.get(f"/api/models/datasets/{ds_id}")
        d = r.get_json()
        strip = d["strip"] or {}
        check("detail: coverage strip as fractions, with the exclusions",
              strip.get("built") and strip["segments"]
              and all(0 <= s["from"] <= s["to"] <= 1 for s in strip["segments"])
              and len(strip["exclusions"]) == 2, strip)
        check("detail: build facts, channel coverage, actions",
              d["build"] and any(k == "Samples" for k, _ in d["build"]["facts"])
              and d["channels"][0]["coverage"] and d["actions"]["rebuild"]["ok"]
              and not d["actions"]["build"]["ok"] and d["actions"]["version"]["ok"], d["actions"])
        r = client.get("/api/models/datasets/nope-v1")
        check("detail of an unknown data set: 404", r.status_code == 404)

        # -- versions ------------------------------------------------------ #
        r = client.post("/api/models/datasets/resolve", json={"as": "version", "from": ds_id})
        body = r.get_json()
        check("version form: targets and horizons locked, 'nothing differs' hint",
              "horizons" in body["locked"] and "" in body["hints"], body["hints"])
        changed = dict(body["resolved"], sample_stride="10min")
        r = client.post("/api/models/datasets", json={"as": "version", "from": ds_id,
                                                      "draft": changed})
        v2 = r.get_json().get("dataset") or {}
        check("save as version: <lineage>-v2 with its parent",
              v2.get("id") == "inside_climate-v2" and v2.get("parent") == ds_id, r.get_json())
        locked = dict(changed, horizons=["15min", "1h"])
        r = client.post("/api/models/datasets", json={"as": "version", "from": ds_id,
                                                      "draft": locked})
        check("a version cannot change the horizons", r.status_code == 400
              and "horizons" in r.get_json()["errors"])
        r = client.put(f"/api/models/datasets/{v2['id']}",
                       json={"draft": dict(changed, sample_stride="15min")})
        check("a draft is edited in place", r.status_code == 200
              and store.dataset(v2["id"])["sample_stride"] == "15min", r.get_json())
        r = client.put(f"/api/models/datasets/{ds_id}", json={"draft": changed})
        check("a built data set is not", r.status_code == 400)
        r = client.get(f"/api/models/datasets/{v2['id']}")
        check("detail of v2 names its parent", (r.get_json()["parent"] or {}).get("id") == ds_id)

        # -- behaviour fields, hand edits ---------------------------------- #
        r = client.patch(f"/api/models/datasets/{ds_id}", json={"live_half_life": "72h"})
        check("PATCH a behaviour field", r.status_code == 200
              and store.dataset(ds_id)["live_half_life"] == "3d", r.get_json())
        r = client.patch(f"/api/models/datasets/{ds_id}", json={"frequency": "5min"})
        check("PATCH a data field is refused", r.status_code == 400)
        raw = store.dataset(ds_id)
        raw["inputs"]["lags"] = ["0", "1h"]
        write_json(store.dataset_path(ds_id), raw)
        d = client.get(f"/api/models/datasets/{ds_id}").get_json()
        check("a hand edit shows 'edited after build' and blocks rebuild",
              d["edited_after_build"] and not d["actions"]["rebuild"]["ok"]
              and d["actions"]["revert"]["ok"])
        r = client.post(f"/api/models/datasets/{ds_id}/edits-as-version")
        v3 = r.get_json().get("dataset") or {}
        check("edits as a new version: v3 holds them, v1 is back as built",
              v3.get("version") == 3 and v3["inputs"]["lags"] == ["0", "1h"]
              and not store.edited_after_build(ds_id), r.get_json())

        # -- flags ---------------------------------------------------------- #
        client.post("/api/models/exclusions", json={
            "start": "2026-10-08T00:00", "end": "2026-10-08T03:00", "note": "late addition"})
        flags = client.get("/api/models/datasets").get_json()["lineages"][0]["versions"]
        v1 = next(v for v in flags if v["id"] == ds_id)
        check("a later global exclusion is flagged as not applied",
              any("not applied" in f for f in v1["flags"]), v1["flags"])

        # -- deleting -------------------------------------------------------- #
        store.save_model({"name": "P", "dataset": ds_id, "model": "persistence"})
        r = client.delete(f"/api/models/datasets/{ds_id}")
        check("a data set with a model is not deleted", r.status_code == 400
              and os.path.exists(store.dataset_path(ds_id)))
        d = client.get(f"/api/models/datasets/{ds_id}").get_json()
        check("... and says why", not d["actions"]["delete"]["ok"]
              and "1 model" in d["actions"]["delete"]["reason"])
        r = client.delete(f"/api/models/datasets/{ds_id}/data")
        check("delete data", r.status_code == 200 and store.dataset_state(ds_id) == "data_deleted")
        r = client.delete(f"/api/models/datasets/{v3['id']}")
        check("delete an empty data set", r.status_code == 200
              and not os.path.exists(store.dataset_path(v3["id"])))

        # -- jobs ------------------------------------------------------------ #
        client.post(f"/api/models/datasets/{v2['id']}/build")
        _finish_jobs(queue, "failed")
        body = client.get("/api/models/jobs").get_json()
        failed = [j for j in body["jobs"] if j["state"] == "failed"]
        check("jobs: finished ones of the last day, failed ones restartable, no paths",
              failed and failed[0]["restartable"] and "context" not in failed[0]
              and failed[0]["dataset"] == v2["id"] and len(body["jobs"]) == 2, body)
        check("a failed first build shows as such",
              store.dataset_state(v2["id"]) == "failed")
        r = client.post(f"/api/models/jobs/{failed[0]['id']}/restart")
        check("restart", r.status_code == 200 and r.get_json()["job"]["state"] == "queued")
        board = client.get("/api/models/jobs").get_json()["jobs"]
        check("... the new job takes the failed one's place on the board",
              failed[0]["id"] not in [j["id"] for j in board]
              and any(j["state"] == "queued" for j in board), board)
        done = next(j for j in board if j["state"] == "done")
        r = client.post(f"/api/models/jobs/{done['id']}/dismiss")
        check("dismiss takes a finished job off the board", r.status_code == 200
              and done["id"] not in [j["id"] for j in client.get("/api/models/jobs").get_json()["jobs"]])
        check("a queued job cannot be dismissed",
              client.post(f"/api/models/jobs/{next(j for j in board if j['state'] == 'queued')['id']}"
                          f"/dismiss").status_code == 400)

        # -- a failed build leaves a diagnosis ------------------------------ #
        holes = [("ble_out", T0 + pd.Timedelta(minutes=40 * k + 30), T0 + pd.Timedelta(minutes=40 * k + 40))
                 for k in range(10 * 36)]
        flaky = synthetic(days=10, gaps=holes)
        bad = store.create_dataset(base_draft(name="Flaky outside", channels=[
            {"node": "ble_in", "field": "Temperature", "role": "both"},
            {"node": "ble_out", "field": "Temperature", "role": "input", "max_gap": "5min"}]), None)
        e = raises(lambda: build(store, bad["id"], FileSource(flaky), now="2026-12-01T00:00:00Z"),
                   BuildError)
        diag = store.diagnosis(bad["id"])
        check("a build without usable samples fails, but leaves a diagnosis",
              e is not None and diag and diag["channels"]["ble_out.Temperature"]["gaps"] > 300, diag and diag["grid"])
        d = client.get(f"/api/models/datasets/{bad['id']}").get_json()
        check("... the detail names the culprit and fills the channel table",
              d["attempt"] and "Outside · Temperature alone is missing" in d["attempt"]["culprits"][0]
              and d["channels"][1]["gaps"] and d["channels"][1]["alone"]
              and d["channels"][0]["gaps"] == "0", d.get("attempt"))
        check("... and the strip shows the stretches that were too short",
              d["strip"]["built"] and len(d["strip"]["short"]) > 100 and not d["strip"]["segments"])
        build(store, bad["id"], FileSource(synthetic(days=10)), now="2026-12-01T00:00:00Z")
        d = client.get(f"/api/models/datasets/{bad['id']}").get_json()
        check("a successful build removes the diagnosis; its table has the same columns",
              store.diagnosis(bad["id"]) is None and d["attempt"] is None
              and d["channels"][1]["gaps"] is not None and d["channels"][1]["alone"] == "0.0 %", d["channels"])

        # -- unfinished drafts, order, unit groups -------------------------- #
        half = {"name": "Half done", "horizons": ["15min"],
                "channels": [{"node": "ble_in", "field": "Temperature", "role": "input"}]}
        r = client.post("/api/models/datasets", json={"as": "new", "draft": half, "build": True})
        check("save and build refuses an invalid data set", r.status_code == 400
              and "channels" in r.get_json()["errors"], r.get_json())
        r = client.post("/api/models/datasets", json={"as": "new", "draft": half})
        body = r.get_json()
        half_id = (body.get("dataset") or {}).get("id")
        check("save as draft keeps an unfinished data set, and says so",
              r.status_code == 200 and "problem" in body["message"], body)
        d = client.get(f"/api/models/datasets/{half_id}").get_json()
        check("... shown with its errors, not buildable, editable",
              d["errors"] and not d["actions"]["build"]["ok"] and d["actions"]["edit_draft"]["ok"])
        fixed = dict(d["config"], channels=[dict(d["config"]["channels"][0], role="both")],
                     start="2026-10-01T02:00", end="2026-10-08T02:00")
        r = client.put(f"/api/models/datasets/{half_id}", json={"draft": fixed})
        check("... and once fixed it is valid", r.status_code == 200
              and not store.load_dataset(half_id)[1], r.get_json())
        r = client.post("/api/models/datasets", json={"as": "new", "draft": dict(half, name="")})
        check("a draft without a name is not saved (its id comes from the name)",
              r.status_code == 400 and "name" in r.get_json()["errors"])
        r = client.post("/api/models/datasets", json={"as": "version", "from": ds_id,
                                                      "draft": dict(changed, horizons=["2h"])})
        check("an unfinished version still keeps its lineage's horizons",
              r.status_code == 400 and "horizons" in r.get_json()["errors"])
        starts = [e["start"] for e in client.get("/api/models/exclusions").get_json()["exclusions"]]
        check("exclusions listed by start", starts == sorted(starts) and len(starts) >= 3, starts)
        opts = client.post("/api/models/datasets/resolve", json={"as": "new", "options": True}
                           ).get_json()["options"]
        labels = {g["value"]: g["label"] for g in opts["groups"]}
        check("unit groups for the picker, labelled as the dashboard does",
              labels.get("C") == "Temperature (°C)" and labels.get("bool") == "Yes/no"
              and all("group" in c for c in opts["channels"]), labels)

        runtime.running = False
        _finish_jobs(queue)
        r = client.post(f"/api/models/datasets/{v2['id']}/build")
        check("without a runtime: build answers 503 models_runtime",
              r.status_code == 503 and r.get_json()["feature"] == "models_runtime")
        r = client.get("/api/capabilities")
        check("capabilities say so", r.get_json()["features"]["models_runtime"] is False)
        r = client.delete(f"/api/models/exclusions/{everywhere['id']}")
        check("delete an exclusion", r.status_code == 200
              and all(e["id"] != everywhere["id"] for e in store.exclusions()[0]))
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Step 8: the Models tab's routes                                        #
# ---------------------------------------------------------------------- #
def test_model_routes():
    section("API routes (models: registry, table, detail, form, jobs, port dialog)")
    try:
        import flask  # noqa: F401
    except ImportError:
        check("flask installed (API checks skipped)", True)
        return
    from app.models import jobs as jobs_mod
    root = tmp_root()
    try:
        store = ModelStore(root, DEVICES)
        queue = JobQueue(store, context={"root": ROOT})
        runtime = _FakeRuntime()
        client = _api_client(root, store, queue, runtime)
        obs = synthetic(days=10)
        v1 = store.create_dataset(base_draft(), None)
        draft_ds = store.create_dataset(base_draft(name="Not built"), None)

        r = client.get("/api/models/registry")
        types = {t["type"]: t for t in r.get_json()["types"]}
        check("registry: every type, with availability and parameters",
              types["persistence"]["available"] and types["seasonal_persistence"]["params"][0]["name"]
              == "period" and types["ridge"]["available"] == available("sklearn"), types)

        r = client.get(f"/api/models/models?dataset={draft_ds['id']}")
        body = r.get_json()
        check("table of an unbuilt data set: empty, Add model greyed out with the reason",
              r.status_code == 200 and body["rows"] == [] and not body["actions"]["add"]["ok"]
              and "build it first" in body["actions"]["add"]["reason"], body)
        r = client.post("/api/models/models", json={"dataset": draft_ds["id"],
                                                    "draft": {"name": "X", "model": "persistence"}})
        check("... and the API refuses a model on it", r.status_code == 400
              and "dataset" in r.get_json()["errors"], r.get_json())
        check("table needs a data set", client.get("/api/models/models").status_code == 400)
        check("table of an unknown data set: 404",
              client.get("/api/models/models?dataset=nope-v1").status_code == 404)

        build(store, v1["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
        body = client.get(f"/api/models/models?dataset={v1['id']}").get_json()
        check("table of a built data set: Add model allowed, columns = targets x horizons",
              body["actions"]["add"]["ok"] and body["columns"]["horizons"] == ["15min", "1h", "6h"]
              and [c["key"] for c in body["columns"]["channels"]]
              == ["ble_in.Temperature", "ble_in.Humidity"]
              and body["columns"]["channels"][0]["label"] == "Inside · Temperature", body["columns"])

        # -- the form -------------------------------------------------------- #
        r = client.post("/api/models/models/resolve", json={"as": "new", "dataset": v1["id"],
                                                            "options": True})
        body = r.get_json()
        check("form opens with defaults, without complaining about the empty name",
              r.status_code == 200 and body["resolved"]["every"] == "15min"
              and body["resolved"]["inputs"] == {"channels": "all", "lags": "all", "calendar": "all"}
              and "name" not in body["errors"] and "model" in body["errors"], body)
        opts = body["options"]
        check("form options: types, offered inputs with labels",
              any(t["type"] == "hist_gbm" for t in opts["types"])
              and {"value": "ble_out.Temperature", "label": "Outside · Temperature"} in opts["channels"]
              and [l["value"] for l in opts["lags"]] == ["0", "15min", "1h"]
              and opts["calendar"][0]["label"] == "hour of day (local)", opts)
        r = client.post("/api/models/models/resolve", json={
            "as": "new", "dataset": v1["id"], "touched": ["model"],
            "draft": {"name": "S", "model": "seasonal_persistence", "params": {"alpha": 1.0}}})
        body = r.get_json()
        check("a new type starts from its own parameters (the old type's are dropped)",
              body["resolved"]["params"] == {"period": "24h"} and not body["errors"], body)
        check("... and the form says it could not be trained (24h is not a lag)",
              "24h" in body["hints"].get("inputs", ""), body["hints"])
        r = client.post("/api/models/models/resolve", json={
            "as": "new", "dataset": v1["id"], "touched": None,
            "draft": {"name": "S", "model": "persistence", "params": {"alpha": 1.0},
                      "inputs": {"channels": ["nope.x"], "lags": "all", "calendar": "all"},
                      "every": "7min"}})
        errors = r.get_json()["errors"]
        check("errors by path: unknown parameter, input not offered, every",
              "params.alpha" in errors and "inputs.channels" in errors and "every" in errors, errors)

        # -- create, train ------------------------------------------------------ #
        r = client.post("/api/models/models", json={
            "dataset": v1["id"], "train": True,
            "draft": {"name": "Persist", "model": "persistence"}})
        body = r.get_json()
        m = body.get("model") or {}
        check("create: saved with a uid, training queued",
              r.status_code == 200 and schema.UID_RE.match(m.get("uid") or "")
              and body["job"]["kind"] == "train" and body["job"]["label"] == "Train persist", body)
        r = client.post("/api/models/models/persist/train")
        check("a second train while one is queued: 409", r.status_code == 409)
        row = client.get(f"/api/models/models?dataset={v1['id']}").get_json()["rows"][0]
        check("table row: untrained, job queued, no metrics yet",
              row["state"] == "untrained" and row["job"] == "Train queued" and row["metrics"] is None
              and row["inputs"] == 4 * 3 + 2, row)

        body = client.get("/api/models/jobs?scope=data").get_json()
        check("the Data tab's strip has no training jobs, but says one is waiting",
              body["jobs"] == [] and body["elsewhere"] and "Models tab" in body["elsewhere"]["text"]
              and body["elsewhere"]["queued"] == 1, body)
        body = client.get("/api/models/jobs?scope=models").get_json()
        check("the Models tab's strip has it", [j["kind"] for j in body["jobs"]] == ["train"]
              and body["elsewhere"] is None, body)
        check("an unknown scope: 400", client.get("/api/models/jobs?scope=x").status_code == 400)
        check("no scope: every job", len(client.get("/api/models/jobs").get_json()["jobs"]) == 1)

        _finish_jobs(queue)
        training.train(store, "persist", now="2026-12-01T00:00:00Z")
        row = client.get(f"/api/models/models?dataset={v1['id']}").get_json()["rows"][0]
        mt = row["metrics"] or {}
        check("trained: overall, per horizon and per channel as test / live",
              row["state"] == "trained" and isinstance(mt["overall"]["test"], float)
              and mt["overall"]["live"] is None and set(mt["per_horizon"]) == {"15min", "1h", "6h"}
              and set(mt["per_channel"]) == {"ble_in.Temperature", "ble_in.Humidity"}, row)
        d = client.get("/api/models/models/persist").get_json()
        check("detail: cell grid, history, facts, Retrain allowed",
              d["metrics"]["cells"]["ble_in.Humidity"]["6h"]["test"] > 0
              and d["history"][0]["text"].startswith("Trained on")
              and d["actions"]["train"]["ok"] and d["actions"]["train"]["label"] == "Retrain"
              and not d["actions"]["port"]["ok"] and any(k == "Uid" for k, _ in d["facts"])
              and d["inputs"]["features"] == 14, d["actions"])
        check("detail of an unknown model: 404", client.get("/api/models/models/nope").status_code == 404)

        # -- edit, duplicate, copy settings ------------------------------------ #
        edit = client.post("/api/models/models/resolve", json={"as": "edit", "from": "persist"}
                           ).get_json()
        check("edit form opens with the config, without id and uid",
              edit["resolved"]["name"] == "Persist" and "uid" not in edit["resolved"], edit["resolved"])
        changed = dict(edit["resolved"], target_mode="delta")
        r = client.post("/api/models/models/resolve", json={
            "as": "edit", "from": "persist", "draft": changed, "touched": ["target_mode"]})
        check("... a change to a fitted field: the form says what it means",
              "changed since training" in r.get_json()["hints"].get("", ""), r.get_json()["hints"])
        r = client.put("/api/models/models/persist", json={"draft": changed})
        check("edit saved; the model is 'changed since training', its uid kept",
              r.status_code == 200 and "retrain" in r.get_json()["message"]
              and r.get_json()["model"]["uid"] == m["uid"]
              and client.get("/api/models/models/persist").get_json()["changed"], r.get_json())
        r = client.post("/api/models/models/persist/duplicate", json={"name": "Persist B"})
        dup = r.get_json().get("model") or {}
        check("duplicate: immediate, a new id and uid, trained",
              dup.get("id") == "persist_b" and dup.get("uid") != m["uid"]
              and store.model_state("persist_b")["state"] == "trained", r.get_json())
        r = client.post("/api/models/models/resolve", json={"as": "new", "dataset": v1["id"],
                                                            "copy": "persist"})
        res = r.get_json()["resolved"]
        check("copy settings: type, target mode, every; inputs start at all",
              res["model"] == "persistence" and res["target_mode"] == "delta" and res["name"] == ""
              and res["inputs"]["channels"] == "all" and not res["active"], res)
        write_json(store.model_path("hand"), {"id": "hand", "name": "By hand", "dataset": v1["id"],
                                              "model": "persistence", "params": {},
                                              "target_mode": "level",
                                              "inputs": {"channels": "all", "lags": "all",
                                                         "calendar": "all"},
                                              "options": {}, "active": False, "every": "15min"})
        client.get(f"/api/models/models?dataset={v1['id']}")
        check("a hand-written model gets its uid when the tab lists it",
              schema.UID_RE.match(store.model("hand").get("uid") or ""), store.model("hand"))

        # -- a new version: the port dialog ------------------------------------- #
        d2 = store.derive(v1["id"], "version")
        d2["inputs"]["lags"] = ["0", "15min"]
        v2 = store.create_dataset(d2, as_="version", base_id=v1["id"])
        build(store, v2["id"], FileSource(obs), now="2026-12-01T00:00:00Z")
        detail = client.get(f"/api/models/datasets/{v2['id']}").get_json()
        rows = {r["id"]: r for r in detail["parent"]["models"]}
        check("port dialog: per model, port and retrain checked against the new version",
              set(rows) == {"persist", "persist_b", "hand"}
              and not rows["persist"]["compat"]["port"]["ok"]
              and rows["persist"]["compat"]["retrain"]["ok"]
              and rows["hand"]["compat"]["port"]["ok"], rows["persist"]["compat"])
        r = client.post("/api/models/models/persist/port", json={"to": v2["id"]})
        check("port refused with the reason (lag 1h is gone)", r.status_code == 400
              and "1h" in r.get_json()["error"], r.get_json())
        r = client.post("/api/models/models/hand/port", json={"to": v2["id"],
                                                              "delete_when_empty": v1["id"]})
        check("an untrained model is ported at once",
              r.status_code == 200 and store.model("hand")["dataset"] == v2["id"]
              and os.path.exists(store.dataset_path(v1["id"])), r.get_json())
        r = client.post("/api/models/models/persist/retrain",
                        json={"to": v2["id"], "delete_when_empty": v1["id"]})
        job = r.get_json().get("job") or {}
        check("retrain on the new version: a job, labelled with the version",
              r.status_code == 200 and job.get("to") == v2["id"]
              and job["label"] == f"Retrain persist on {v2['id']}", r.get_json())
        r = client.post("/api/models/models/persist_b/retrain",
                        json={"to": v2["id"], "delete_when_empty": v1["id"]})
        queued = {j["model"]: j for j in queue.list() if j["state"] == "queued"}
        # Run the two jobs as the child would, one after the other.
        first = queued["persist"]
        first["state"] = "running"
        write_json(queue.path(first["id"]), first)
        out = jobs_mod.execute(first, store, None, lambda f, msg: None)
        check("after the first move, the old version still has a model: kept",
              store.model("persist")["dataset"] == v2["id"] and out.get("deleted") is False
              and store.meta("persist")["history"][-1].get("from") == v1["id"], out)
        _finish_jobs(queue)
        out = jobs_mod.execute(queued["persist_b"], store, None, lambda f, msg: None)
        check("after the last move, the old version is deleted",
              out.get("deleted") is True and not os.path.exists(store.dataset_path(v1["id"])), out)
        d = client.get("/api/models/models/persist").get_json()
        check("retrained there: trained on v2, generation 2, no longer 'changed'",
              d["state"] == "trained" and "generation 2" in d["history"][0]["text"]
              and not d["changed"], d["history"])

        # -- delete -------------------------------------------------------------- #
        client.post("/api/models/models/hand/train")
        r = client.delete("/api/models/models/hand")
        check("a model with a queued job is not deleted", r.status_code == 409)
        _finish_jobs(queue)
        r = client.delete("/api/models/models/hand")
        check("delete", r.status_code == 200 and "hand" not in store.model_ids())
        runtime.running = False
        r = client.post("/api/models/models/persist/train")
        check("without a runtime: train answers 503 models_runtime",
              r.status_code == 503 and r.get_json()["feature"] == "models_runtime")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------- #
#  Optional: against real InfluxDB                                       #
# ---------------------------------------------------------------------- #
def test_influx_live():
    """InfluxSource vs FileSource over raw points read from the same bucket."""
    section("InfluxSource against the real database (--influx)")
    from influxdb_client import InfluxDBClient
    with open(os.path.join(ROOT, "config", "dashboard.json")) as f:
        influx = json.load(f)["influx"]
    with open(os.path.join(ROOT, "config", "devices.json")) as f:
        devices = json.load(f)
    client = InfluxDBClient(url=influx["url"], token=influx["token"], org=influx["org"])
    source = InfluxSource(client, influx["org"], influx["bucket"])
    stop = schema.floor_to_grid(schema.now_utc() - pd.Timedelta(minutes=5), 300)
    start = stop - pd.Timedelta(hours=6)
    catalog = schema.channel_catalog(devices)
    for node, fields in catalog.items():
        names = [f for f, info in fields.items() if info["kind"] in ("number", "bool", "onoff")][:3]
        if not names:
            continue
        rows = []
        q = (f'from(bucket: "{source.bucket(node)}") |> range(start: {start.isoformat()}, '
             f'stop: {stop.isoformat()}) |> filter(fn: (r) => '
             + " or ".join(f'r._field == "{n}"' for n in names) + ")")
        for table in client.query_api().query(q, org=influx["org"]):
            for rec in table.records:
                rows.append({"time": rec.get_time(), "field": rec.get_field(),
                             "value": rec.get_value()})
        files = FileSource({node: pd.DataFrame(rows, columns=["time", "field", "value"])})
        for fn in ("mean", "last"):
            a = source.binned(node, names, start, stop, 60, fn)
            b = files.binned(node, names, start, stop, 60, fn)
            check(f"{node} {fn}: identical frames",
                  np.allclose(a.to_numpy(), b.to_numpy(), equal_nan=True),
                  (a.compare(b) if a.shape == b.shape else (a.shape, b.shape)))


def main():
    print("Models checks (scikit-learn " + ("installed" if available("sklearn") else "not installed")
          + ", pyarrow " + ("installed" if available("pyarrow") else "not installed") + ")")
    tests = [test_durations, test_catalog, test_resolve, test_hash_and_lineage, test_store,
             test_sources, test_validity, test_builder, test_build_files, test_framing,
             test_metrics, test_estimators, test_compat_and_training, test_jobs,
             test_api_routes, test_model_routes]
    if "--influx" in sys.argv:
        tests.append(test_influx_live)
    for test in tests:
        try:
            test()
        except Exception as e:
            import traceback
            check(f"{test.__name__} ran to the end", False, traceback.format_exc())
    failed = [name for name, passed, _ in RESULTS if not passed]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("failed:")
        for name in failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
