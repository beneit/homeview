"""
Build the static demo: the frontend plus every document it needs, from the
authored files in ``demo/`` and the current code.

    python -m app.demo.export demo/ --out site/
    python -m app.demo.serve               # then open http://localhost:8000

What it does (see designs/frontend-port-design.md, "Export"):

1. Load ``demo/config/*`` through the real stores and validators. A demo
   config the live app would reject fails the export. If ``demo/data/raw/``
   is empty, run ``demo/generate.py`` first.
2. Copy ``static/`` to the output and replace ``js/mode.js`` with the demo
   version. Of ``static/widgets/`` only the pages (``*.html``) are copied;
   the demo's floorplan drawing goes next to them, never the apartment's.
3. Write ``demo.json`` (loop, banner, effects, build date and commit) and
   ``data/capabilities.json``.
4. Write every API document that does not change over time by calling the
   real API -- a Flask app with the demo's configs and no clients behind it --
   and saving its answers: ``config``, ``floorplan`` (geometry), the
   automation list (summaries) and the editor's catalog.
5. Write the replay data: per node and day of the loop, every message at its
   own resolution (``data/track/<node>/<day>.json``), and per sensor a
   15-minute average over the whole loop (``data/coarse/<node>.json``).
   ``data/raw/`` holds what the devices sent (native payloads, "state": "ON");
   every message goes through the device's interface (app/devices/), as in
   the recorder, so the replay holds the records the database would hold:
   ``state_on``, and the derived fields the config lists (DewPoint, ...).
6. Write the baked decisions (``data/world.json``): per field its unit, its
   kind, how its value is written, when it goes stale; which boolean of a
   contact sensor means "open"; which plugs the floorplan may switch.
7. Check that every demo file api.js names exists, and that nothing written
   contains a token or a key named like one.

The browser then only replays values and looks decisions up
(``static/js/demo/``). Nothing here imports hardware or service clients:
pandas, pytz, PyYAML (for generate.py) and Flask are all it needs
(``requirements-demo.txt``).

It never reads ``config/``: the demo is built from ``demo/`` alone.
"""

import argparse
import glob
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

import pandas as pd
import pytz

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.automation.schema import bool_labels, display_unit  # noqa: E402
from app.automation.state import (  # noqa: E402
    KIND_BOOL, KIND_NUMBER, KIND_ONOFF, WorldState, field_catalog, field_unit,
)
from app.devices import build as build_device  # noqa: E402
from app.devices.derive import is_derived  # noqa: E402
from app.automation.store import AutomationStore  # noqa: E402
from app.floorplan import live as floorplan_live  # noqa: E402
from app.floorplan import schema as floorplan_schema  # noqa: E402
from app.floorplan.store import FloorplanStore  # noqa: E402
from app.modes.store import ModeStore  # noqa: E402

logger = logging.getLogger("export")

DAY = 86400
COARSE_STEP = 900               # seconds per point of data/coarse/<node>.json
DERIVED_DIGITS = 3

# Words that must never appear as a key in a published file.
_SECRET_KEY = re.compile(
    r'"([^"]*(?:token|secret|password|passwd|api[_-]?key|apikey|credential)[^"]*)"\s*:',
    re.IGNORECASE)

DEMO_MODE_JS = """// Where this copy of the frontend runs. Written by the demo export
// (app/demo/export.py): this copy is the static demo. See
// designs/frontend-port-design.md.
export const MODE = "demo";
"""


class ExportError(Exception):
    """Something in demo/ the live app would reject, or a failed check."""


# ---------------------------------------------------------------------- #
#  Small helpers                                                         #
# ---------------------------------------------------------------------- #
def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, data, pretty=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if pretty:
            json.dump(data, f, indent=1, ensure_ascii=False)
        else:
            json.dump(data, f, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def _compact(value):
    """A number as short as JSON allows: 2930.0 -> 2930, NaN -> None."""
    if value is None:
        return None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        if value.is_integer() and abs(value) < 1e15:
            return int(value)
    return value


def _git(*args):
    try:
        out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (out.stdout or "").strip()
    return text if out.returncode == 0 and text else None


def _size(path):
    total = 0
    for folder, _dirs, files in os.walk(path):
        total += sum(os.path.getsize(os.path.join(folder, f)) for f in files)
    return total


# ---------------------------------------------------------------------- #
#  1. The authored files                                                 #
# ---------------------------------------------------------------------- #
class Demo:
    """Everything under demo/, loaded and validated with the live code."""

    def __init__(self, demo_dir):
        self.dir = os.path.abspath(demo_dir)
        if os.path.abspath(os.path.join(ROOT, "config")) in (
                self.dir, os.path.dirname(self.dir)):
            raise ExportError("the demo must not be built from config/")
        config_dir = os.path.join(self.dir, "config")

        devices_path = os.path.join(config_dir, "devices.json")
        if not os.path.exists(devices_path):
            raise ExportError(f"{devices_path} does not exist")
        # The same filter webservice.py applies.
        self.devices = {k: v for k, v in _read_json(devices_path).items()
                        if v.get("enabled", True)}
        self.catalog = field_catalog(self.devices)

        self.dashboard = _read_json(os.path.join(config_dir, "dashboard.json"))
        for block in ("influx", "mqtt", "server", "tapo"):
            if block in self.dashboard:
                raise ExportError(f"demo/config/dashboard.json has an {block!r} "
                                  f"block; the demo needs none, and it would "
                                  f"be a place for secrets")
        self.timezone = self.dashboard.get("timezone", "Europe/Berlin")
        try:
            self.tz = pytz.timezone(self.timezone)
        except pytz.UnknownTimeZoneError:
            raise ExportError(f"unknown timezone {self.timezone!r}")
        self.dash = self.dashboard.get("dashboard") or {}

        self.automation_store = AutomationStore(
            os.path.join(config_dir, "automations.json"), self.devices,
            self.catalog)
        if self.automation_store.errors:
            raise ExportError("demo/config/automations.json: " +
                              "; ".join(self.automation_store.errors))

        self.floorplan_store = None
        floorplan_path = os.path.join(config_dir, "floorplan.json")
        if os.path.exists(floorplan_path) or "floorplan" in (self.dash.get("sections") or []):
            self.floorplan_store = FloorplanStore(floorplan_path, self.devices,
                                                  self.catalog)
            if self.floorplan_store.errors:
                raise ExportError("demo/config/floorplan.json: " +
                                  "; ".join(self.floorplan_store.errors))

        # Groups and their modes. The interfaces are only asked what each
        # device may be set to; nothing is started.
        from app.devices import Devices
        self.interfaces = Devices(self.devices)
        self.mode_store = ModeStore(os.path.join(config_dir, "modes.json"), self.interfaces)
        if self.mode_store.errors:
            raise ExportError("demo/config/modes.json: " + "; ".join(self.mode_store.errors))
        self.interfaces.modes = self.mode_store

        self.settings = _read_json(os.path.join(self.dir, "demo.json"))
        self._check_sections()
        self._read_loop()
        self._check_effects()

        self.sensors = {k: v for k, v in self.devices.items()
                        if v.get("role", "sensor") == "sensor"}
        self.actuators = {k: v for k, v in self.devices.items()
                          if v.get("role") == "actuator" and v.get("type") in ("zigbee", "tapo")}
        self.remotes = {k: v for k, v in self.devices.items()
                        if v.get("role") == "remote" and v.get("type") == "zigbee"}

    def _check_sections(self):
        components = self.dash.get("components") or {}
        for section in self.dash.get("sections") or []:
            if section == "plots":
                continue
            comp = components.get(section)
            if not comp:
                raise ExportError(f"dashboard.sections lists {section!r} but "
                                  f"dashboard.components has no entry for it")
            if not os.path.exists(os.path.join(ROOT, "static", "widgets", comp["src"])):
                raise ExportError(f"widget {comp['src']!r} not found in static/widgets/")
        if "advisor" in (self.dash.get("sections") or []) and not self.dash.get("advisor"):
            raise ExportError("the advisor section is listed but there is no "
                              "advisor block")

    def _read_loop(self):
        loop = self.settings.get("loop") or {}
        try:
            start = datetime.fromisoformat(loop["start"])
            weeks = int(loop["weeks"])
        except (KeyError, TypeError, ValueError) as e:
            raise ExportError(f"demo.json: loop needs start (ISO time with an "
                              f"offset) and weeks: {e}")
        if start.tzinfo is None:
            raise ExportError("demo.json: loop.start needs a UTC offset")
        local = start.astimezone(self.tz)
        if (local.hour, local.minute, local.second) != (0, 0, 0):
            raise ExportError(f"demo.json: loop.start must be local midnight "
                              f"in {self.timezone}, got {local.isoformat()}")
        if weeks < 1:
            raise ExportError("demo.json: loop.weeks must be at least 1")
        self.loop_start = pd.Timestamp(start).tz_convert("UTC")
        self.loop_weeks = weeks
        self.loop_sec = weeks * 7 * DAY
        self.loop_days = weeks * 7
        # How many times faster than real time the demo's clock runs
        # (static/js/clock.js). A whole number, so the data lines up again
        # where a loop of real time ends.
        speed = self.settings.get("speed", 1)
        if not isinstance(speed, int) or isinstance(speed, bool) or speed < 1:
            raise ExportError(f"demo.json: speed must be a whole number of at least 1, got {speed!r}")
        self.speed = speed

    def _check_effects(self):
        for index, effect in enumerate(self.settings.get("effects") or []):
            what = f"demo.json effect {index + 1}"
            plug = (effect.get("while") or {}).get("node")
            if plug not in self.devices or self.devices[plug].get("role") != "actuator":
                raise ExportError(f"{what}: 'while.node' {plug!r} is not an actuator")
            node, field = effect.get("node"), effect.get("field")
            if field not in (self.catalog.get(node) or {}):
                raise ExportError(f"{what}: {node}.{field} is not a device field")
            for key in ("rate_per_h", "toward"):
                if not isinstance(effect.get(key), (int, float)):
                    raise ExportError(f"{what}: {key} must be a number")


# ---------------------------------------------------------------------- #
#  2. Raw data                                                           #
# ---------------------------------------------------------------------- #
def raw_dir(demo):
    return os.path.join(demo.dir, "data", "raw")


def raw_files(demo):
    return sorted(glob.glob(os.path.join(raw_dir(demo), "*.csv")) +
                  glob.glob(os.path.join(raw_dir(demo), "*.csv.gz")))


def ensure_raw(demo):
    """Run demo/generate.py when the generated data is missing."""
    if raw_files(demo):
        return
    script = os.path.join(demo.dir, "generate.py")
    if not os.path.exists(script):
        raise ExportError(f"no data in {raw_dir(demo)} and no generate.py to make it")
    logger.info("demo/data/raw/ is empty: running generate.py (about a minute)")
    subprocess.run([sys.executable, script, demo.dir], check=True)
    if not raw_files(demo):
        raise ExportError("generate.py ran but wrote no data")



def _parse_native(text):
    """A value of data/raw/ as the device sent it: number, boolean or text."""
    if text is None or (isinstance(text, float) and math.isnan(text)):
        return None
    text = str(text).strip()
    low = text.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return float(text)
    except ValueError:
        return text


def load_node(demo, node, path):
    """
    One node's records inside the loop, as a wide table: one row per
    message time (seconds from the loop start), one column per recorded
    field. Each message is what the device sent; it goes through the
    device's interface exactly as in the recorder (translation, the
    measurements filter, the derived fields).
    """
    cfg = demo.devices[node]
    device = build_device(node, cfg)
    if device is None:
        raise ExportError(f"{node}: no device interface for type {cfg.get('type')!r}")

    df = pd.read_csv(path, dtype={"time": str, "field": str, "value": str})
    df["t"] = (pd.to_datetime(df["time"], utc=True) - demo.loop_start).dt.total_seconds()
    df = df[(df["t"] >= 0) & (df["t"] < demo.loop_sec)]
    df["t"] = df["t"].round().astype(int)

    messages = {}                                   # t -> native payload
    for t, field, value in zip(df["t"], df["field"], df["value"]):
        messages.setdefault(int(t), {})[str(field)] = _parse_native(value)
    rows = {}
    for t in sorted(messages):
        record = device.to_record(messages[t])
        if record:
            rows[t] = record
    if not rows:
        return pd.DataFrame()
    wide = pd.DataFrame.from_dict(rows, orient="index").sort_index()
    wide = wide.astype(object).where(pd.notna(wide), None)
    for field in wide.columns:
        if is_derived(field):
            wide[field] = [None if v is None else round(float(v), DERIVED_DIGITS)
                           for v in wide[field]]
    return wide


# ---------------------------------------------------------------------- #
#  5. Replay data                                                        #
# ---------------------------------------------------------------------- #
def write_tracks(demo, node, wide, out):
    """
    data/track/<node>/<day>.json, one per day of the loop:

        {"t0": 12, "dt": [60, 60, ...],           message times, seconds from
                                                  the loop start, delta-coded
         "f": {"Temperature": [17.2, ...], ...},  one value per message (null
                                                  where a message lacks it)
         "carry": {"Temperature": [-31, 17.1]}}   each field's last value
                                                  before the day began

    The carry is what lets the latest reading be read from one file. For the
    first day it comes from the end of the loop (as a negative time), because
    the replay wraps: what came before the loop's first day is its last one.
    """
    times = wide.index.to_numpy()
    last = {}                       # field -> (t, value), cyclic carry
    for field in wide.columns:
        col = wide[field]
        nonnull = col[col.notna()]
        if len(nonnull):
            last[field] = (int(nonnull.index[-1]) - demo.loop_sec, _compact(nonnull.iloc[-1]))

    folder = os.path.join(out, "data", "track", node)
    for day in range(demo.loop_days):
        lo, hi = day * DAY, (day + 1) * DAY
        mask = (times >= lo) & (times < hi)
        chunk = wide[mask]
        doc = {"carry": {f: list(v) for f, v in last.items()}}
        ts = [int(t) for t in chunk.index]
        if ts:
            doc["t0"] = ts[0]
            doc["dt"] = [b - a for a, b in zip(ts, ts[1:])]
            fields = {}
            for field in chunk.columns:
                values = [_compact(v) for v in chunk[field]]
                if any(v is not None for v in values):
                    fields[field] = values
            doc["f"] = fields
        else:
            doc["t0"], doc["dt"], doc["f"] = lo, [], {}
        _write_json(os.path.join(folder, f"{day}.json"), doc)
        # Carry forward for the next day.
        for field in chunk.columns:
            col = chunk[field]
            nonnull = col[col.notna()]
            if len(nonnull):
                last[field] = (int(nonnull.index[-1]), _compact(nonnull.iloc[-1]))


def write_coarse(demo, node, wide, out):
    """
    data/coarse/<node>.json: 15-minute means of every numeric field. A field
    the device records on change only (a bulb's) is a step function: its
    value per bin is the one in force at the bin's end, carried across bins
    without a change (the loop wraps, so the first bins carry the last value).
    """
    kinds = demo.catalog[node]
    interface = build_device(node, demo.devices[node])
    on_change = interface.on_change_fields() if interface is not None else set()
    n = demo.loop_sec // COARSE_STEP
    fields = {}
    bins = (wide.index.to_numpy() // COARSE_STEP).astype(int)
    for field in wide.columns:
        if kinds.get(field, KIND_NUMBER) not in (KIND_NUMBER, KIND_ONOFF):
            continue
        values = pd.to_numeric(wide[field], errors="coerce")
        if values.notna().sum() == 0:
            continue
        column = [None] * n
        if field in on_change:
            last = values.groupby(bins).last()
            current = values.dropna().iloc[-1]
            for b in range(n):
                if b in last.index and not math.isnan(last[b]):
                    current = last[b]
                column[b] = _compact(round(float(current), DERIVED_DIGITS))
        else:
            means = values.groupby(bins).mean()
            for b, v in means.items():
                if 0 <= b < n and not math.isnan(v):
                    column[b] = _compact(round(float(v), DERIVED_DIGITS))
        fields[field] = column
    _write_json(os.path.join(out, "data", "coarse", f"{node}.json"),
                {"step": COARSE_STEP, "f": fields})
    return list(fields)


def switch_history(demo, node, wide):
    """
    The plug's state *changes* inside the loop, ``[[t, "ON"], ...]``, and its
    typical power and current while on (what a simulated switch-on shows).
    "ON"/"OFF" is the browser simulation's own vocabulary (js/demo/), made
    from ``state_on`` here.

    Changes rather than every report, because a simulated click must hold
    until the replayed plug actually changes -- not until its next heartbeat
    repeats the old state.
    """
    if "state_on" not in wide:
        return None
    states = wide["state_on"].dropna().map(lambda v: "ON" if v == 1 else "OFF")
    changes = []
    previous = states.iloc[-1] if len(states) else None    # the loop wraps
    for t, state in states.items():
        if state != previous:
            changes.append([int(t), state])
            previous = state
    if not changes and len(states):
        changes.append([int(states.index[0]), states.iloc[0]])

    typical, typical_off = {}, {}
    on = wide[wide["state_on"] == 1]
    off = wide[wide["state_on"] == 0]
    for field in ("power", "current"):
        if field in on:
            values = pd.to_numeric(on[field], errors="coerce").dropna()
            values = values[values > 0]
            typical[field] = round(float(values.median()), 2) if len(values) else 0
        if field in off:
            # A bulb draws standby power while off; a plug draws nothing.
            values = pd.to_numeric(off[field], errors="coerce").dropna()
            if len(values) and float(values.median()) > 0:
                typical_off[field] = round(float(values.median()), 2)
    history = {"changes": changes, "typical": typical}
    if typical_off:
        history["typical_off"] = typical_off
    return history


def automation_events(demo):
    """data/raw/automations.csv inside the loop: [[t, kind, id, detail], ...]."""
    path = os.path.join(raw_dir(demo), "automations.csv")
    if not os.path.exists(path):
        return []
    known = {a["id"] for a in demo.automation_store.snapshot()}
    df = pd.read_csv(path, dtype=str).fillna("")
    df["t"] = (pd.to_datetime(df["time"], utc=True) - demo.loop_start).dt.total_seconds()
    df = df[(df["t"] >= 0) & (df["t"] < demo.loop_sec)]
    events = []
    for row in df.itertuples():
        if row.automation in known and row.event in ("fired", "skipped"):
            events.append([int(round(row.t)), row.event, row.automation, row.detail])
    events.sort(key=lambda e: e[0])
    return events


# ---------------------------------------------------------------------- #
#  6. Decisions                                                          #
# ---------------------------------------------------------------------- #
def bake_world(demo, world, decimals, coarse_fields, switches):
    """
    data/world.json: everything the browser looks up instead of deciding.

    Per field: kind, unit as displayed, whether the unit is shown at all,
    labels for a boolean, digits for a number, and when it goes stale (the
    WorldState rule). Plus the lists and rules the API routes apply: which
    nodes are sensors and in what order, the Sensors tab's battery column and
    stale limit, the floorplan's "open" booleans and switchable plugs.
    """
    from app.api import actuators as api_actuators
    from app.api import sensors as api_sensors

    devices = {}
    for node, cfg in demo.devices.items():
        measurements = cfg.get("measurements") or {}
        interface = build_device(node, cfg)
        on_change = interface.on_change_fields() if interface is not None else set()
        fields = {}
        for field, kind in demo.catalog[node].items():
            raw_unit = field_unit(cfg, field)
            entry = {
                "kind": kind,
                "unit": display_unit(raw_unit),
                "bare": (raw_unit in api_sensors._BARE_UNITS) or not raw_unit,
                # A field written on change only holds its value until the
                # next one: never stale (live, the poll keeps it fresh).
                "max_age": None if field in on_change else world.max_age_for(node, field),
                "on_change": field in on_change,
            }
            mode = interface.mode_of(field) if interface is not None else None
            if mode:
                entry["mode"] = mode
            if kind == KIND_BOOL:
                labels = bool_labels(cfg, field)
                entry["labels"] = {"true": labels[True], "false": labels[False]}
            if kind in (KIND_NUMBER, KIND_ONOFF):
                entry["decimals"] = decimals.get((node, field), 2)
            fields[field] = entry
        devices[node] = {
            "name": cfg.get("name", node),
            "role": cfg.get("role", "sensor"),
            "type": cfg.get("type", "—"),
            "zigbee": cfg.get("type") == "zigbee",
            "measurements": list(measurements),
            "fields": fields,
        }
        if cfg.get("type") == "tapo":
            # What the Actuators tab shows about a real bulb, made up.
            devices[node]["bulb"] = {
                "details": f"L430C · {cfg.get('id')} · fw 1.0.9 · -55 dBm",
                "settings": "auto update: off · after power cut: last state · "
                            "circadian: off · dynamic effects: off",
                "capabilities": interface.capabilities(),
            }

    sensor_rows = []
    for node, cfg in demo.sensors.items():
        measurements = cfg.get("measurements") or {}
        if not measurements:
            continue
        battery = next((f for f in measurements if f.lower() == "battery"), None)
        sensor_rows.append({
            "node": node,
            "battery": battery,
            "battery_unit": measurements.get(battery) if battery else None,
        })

    openings, commandable, lights, mode_groups = {}, [], [], []
    if demo.floorplan_store is not None:
        config = demo.floorplan_store.snapshot()
        for element in config["elements"]:
            bind = element.get("bind")
            if element["kind"] in floorplan_schema.OPENING_KINDS and bind:
                cfg = demo.devices.get(bind["node"]) or {}
                openings[f"{bind['node']}.{bind['field']}"] = \
                    floorplan_live.open_boolean(cfg, bind["field"])
        commandable = sorted(demo.floorplan_store.commandable())
        lights = sorted(demo.floorplan_store.lights())
        mode_groups = sorted(demo.floorplan_store.mode_groups())

    return {
        "timezone": demo.timezone,
        "devices": devices,
        "sensors": {
            "stale_after_sec": api_sensors.STALE_MINUTES * 60,
            "lookback_sec": 24 * 3600,
            "rows": sensor_rows,
        },
        "actuators": {
            "nodes": list(demo.actuators),
            "stale_after_sec": api_actuators.STALE_AFTER_SECONDS,
            "switches": switches,
        },
        "remotes": [{"node": n, "mapped": len(c.get("actions") or {})}
                    for n, c in demo.remotes.items()],
        "series": {
            "nodes": [{"node": n, "read_interval": c.get("read_interval_sec", 5),
                       "fields": coarse_fields.get(n, [])}
                      for n, c in demo.devices.items()],
        },
        "floorplan": {"open_value": openings, "commandable": commandable,
                      "lights": lights, "mode_groups": mode_groups},
    }


# ---------------------------------------------------------------------- #
#  4. API documents                                                      #
# ---------------------------------------------------------------------- #
def api_documents(demo):
    """
    Ask the real API for the documents that do not change over time.

    A Flask app with the demo's configs and stores, and no InfluxDB or Zigbee
    client behind it, answers the routes that only read configuration.
    """
    from flask import Flask

    from app import api

    with tempfile.TemporaryDirectory() as tmp:
        world = WorldState(demo.devices, timezone=demo.timezone)
        svc = api.Services(
            dashboard_config=demo.dashboard,
            device_config=demo.devices,
            devices=demo.interfaces,
            world=world,
            automation_store=demo.automation_store,
            floorplan_store=demo.floorplan_store,
            catalog=demo.catalog,
            # No engine status in the demo; the replay supplies "last fired".
            status_path=os.path.join(tmp, "no-status.json"),
            root=tmp,
            assets_dir=os.path.join(demo.dir, "assets"),
        )
        flask_app = Flask("homeview-demo-export")
        api.register(flask_app, svc, prefixes=("/api",))
        client = flask_app.test_client()

        def fetch(path):
            response = client.get(path)
            data = response.get_json(silent=True)
            if response.status_code != 200 or not data or not data.get("ok"):
                raise ExportError(f"the API refused {path}: "
                                  f"{(data or {}).get('error') or response.status_code}")
            return data

        docs = {
            "config": fetch("/api/config"),
            "automations": fetch("/api/automations"),
            "catalog": fetch("/api/automations/catalog"),
            # Groups and their modes; the browser works out which mode each
            # is in from the replayed and simulated lamps.
            "modes": fetch("/api/modes"),
        }
        if demo.floorplan_store is not None:
            docs["floorplan"] = fetch("/api/floorplan")
        return docs, world


# ---------------------------------------------------------------------- #
#  The whole export                                                      #
# ---------------------------------------------------------------------- #
def prepare_out(out):
    """
    Empty the output folder -- but only one a previous export made, so that a
    mistyped --out cannot wipe something else.
    """
    if os.path.exists(out) and os.listdir(out):
        if not (os.path.exists(os.path.join(out, "demo.json")) and
                os.path.exists(os.path.join(out, "js", "mode.js"))):
            raise ExportError(f"{out} exists and is not a previous export; "
                              f"refusing to overwrite it")
        shutil.rmtree(out)
    os.makedirs(out, exist_ok=True)


def copy_frontend(demo, out):
    static = os.path.join(ROOT, "static")
    static_widgets = os.path.join(static, "widgets")
    junk = shutil.ignore_patterns("__pycache__", "*.pyc")

    def ignore(folder, names):
        skipped = set(junk(folder, names))
        # Only the widget pages: static/widgets/floorplan.svg is the
        # apartment, which stays private. Anything else that is not a page
        # (a drawing under another name) stays behind for the same reason.
        if os.path.normcase(os.path.abspath(folder)) == os.path.normcase(static_widgets):
            skipped |= {n for n in names if not n.endswith(".html")}
        return skipped

    shutil.copytree(static, out, dirs_exist_ok=True, ignore=ignore)
    with open(os.path.join(out, "js", "mode.js"), "w", encoding="utf-8") as f:
        f.write(DEMO_MODE_JS)

    widgets = os.path.join(out, "widgets")
    os.makedirs(widgets, exist_ok=True)
    if demo.floorplan_store is not None:
        src = demo.floorplan_store.snapshot()["backdrop"]["src"]
        drawing = os.path.join(demo.dir, "assets", src)
        if not os.path.exists(drawing):
            raise ExportError(f"the floorplan drawing {drawing} does not exist")
        shutil.copy2(drawing, os.path.join(widgets, src))
    # GitHub Pages would otherwise run the site through Jekyll.
    open(os.path.join(out, ".nojekyll"), "w").close()


def write_settings(demo, out):
    built = datetime.now(timezone.utc)
    version = _git("describe", "--tags", "--exact-match")
    settings = {
        "banner": demo.settings.get("banner") or "Demo",
        "timezone": demo.timezone,
        "loop": {
            "start": demo.settings["loop"]["start"],
            "start_ms": int(demo.loop_start.timestamp() * 1000),
            "weeks": demo.loop_weeks,
            "length_sec": demo.loop_sec,
            "days": demo.loop_days,
        },
        "effects": demo.settings.get("effects") or [],
        "speed": demo.speed,
        "data": {"day_sec": DAY, "coarse_step": COARSE_STEP},
        "build": {
            "date": built.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "unix": built.timestamp(),
            "commit": _git("rev-parse", "--short", "HEAD"),
            "version": version,
            "python": sys.version.split()[0],
        },
    }
    _write_json(os.path.join(out, "demo.json"), settings, pretty=True)


def write_capabilities(out):
    from app.api.common import FEATURE_REASONS
    _write_json(os.path.join(out, "data", "capabilities.json"), {
        "ok": True,
        "mode": "demo",
        "features": {name: False for name in FEATURE_REASONS},
        "reasons": {name: "not available in the demo" for name in FEATURE_REASONS},
    }, pretty=True)


def check(out):
    """Every demo file api.js names exists; nothing contains a secret."""
    with open(os.path.join(out, "js", "api.js"), encoding="utf-8") as f:
        api_js = f.read()
    for path in re.findall(r'live:[^\n]*demo:\s*"([^"]+)"', api_js):
        if not os.path.exists(os.path.join(out, path)):
            raise ExportError(f"api.js expects {path} in the demo, but the "
                              f"export did not write it")
    for folder, _dirs, files in os.walk(out):
        for name in files:
            if not name.endswith(".json"):
                continue
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as f:
                hit = _SECRET_KEY.search(f.read())
            if hit:
                raise ExportError(f"{os.path.relpath(path, out)} contains a key "
                                  f"named like a secret ({hit.group(1)!r}); "
                                  f"nothing was published")


def export(demo_dir, out):
    started = time.time()
    demo = Demo(demo_dir)
    logger.info(f"demo config OK: {len(demo.devices)} devices, "
                f"{len(demo.automation_store.snapshot())} automations, loop "
                f"{demo.loop_start.isoformat()} + {demo.loop_weeks} weeks")
    ensure_raw(demo)

    out = os.path.abspath(out)
    prepare_out(out)
    copy_frontend(demo, out)
    write_settings(demo, out)
    write_capabilities(out)

    docs, world = api_documents(demo)
    _write_json(os.path.join(out, "data", "config.json"), docs["config"], pretty=True)
    _write_json(os.path.join(out, "data", "automations.json"), docs["automations"], pretty=True)
    _write_json(os.path.join(out, "data", "catalog.json"), docs["catalog"], pretty=True)
    _write_json(os.path.join(out, "data", "modes.json"), docs["modes"], pretty=True)
    if "floorplan" in docs:
        _write_json(os.path.join(out, "data", "floorplan.json"), docs["floorplan"], pretty=True)

    decimals, coarse_fields, switches = {}, {}, {}
    seen = set()
    for path in raw_files(demo):
        name = os.path.basename(path).split(".")[0]
        if name == "automations":
            continue
        if name not in demo.devices:
            logger.warning(f"{os.path.basename(path)}: no device {name!r} in "
                           f"devices.json; skipped")
            continue
        wide = load_node(demo, name, path)
        if wide.empty:
            logger.warning(f"{name}: no data inside the loop")
            continue
        seen.add(name)
        for field in wide.columns:
            numbers = [v for v in wide[field] if isinstance(v, float)]
            if numbers:
                decimals[(name, field)] = 0 if all(v.is_integer() for v in numbers) else 2
        write_tracks(demo, name, wide, out)
        # Every device, as api/series plots every device.
        coarse_fields[name] = write_coarse(demo, name, wide, out)
        if name in demo.actuators:
            history = switch_history(demo, name, wide)
            if history:
                switches[name] = history
        logger.info(f"  {name}: {len(wide)} messages")
    missing = sorted(set(demo.devices) - seen)
    if missing:
        logger.warning(f"no data for: {', '.join(missing)} (they will show no value)")
    # A node without data still gets empty tracks, so the browser never 404s.
    for node in missing:
        write_tracks(demo, node, pd.DataFrame(), out)

    _write_json(os.path.join(out, "data", "automation_events.json"),
                automation_events(demo))
    _write_json(os.path.join(out, "data", "world.json"),
                bake_world(demo, world, decimals, coarse_fields, switches), pretty=True)

    check(out)
    logger.info(f"wrote {out}: {_size(out) / 1e6:.1f} MB in "
                f"{time.time() - started:.0f} s")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build the static demo from demo/ into a folder that any "
                    "static web server (or GitHub Pages) can serve.")
    parser.add_argument("demo", nargs="?", default=os.path.join(ROOT, "demo"),
                        help="the authored demo folder (default: demo/)")
    parser.add_argument("--out", default=os.path.join(ROOT, "site"),
                        help="output folder (default: site/); emptied first "
                             "if it holds a previous export")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        export(args.demo, args.out)
    except ExportError as e:
        logger.error(f"export failed: {e}")
        return 1
    print(f"\nTry it with:  python -m app.demo.serve {os.path.relpath(args.out)}"
          f"  and open http://localhost:8000")
    return 0


if __name__ == "__main__":
    sys.exit(main())
