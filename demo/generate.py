#!/usr/bin/env python3
"""
build_data.py: simulate the demo installation and write its time series.

Copied into the demo folder as ``generate.py`` by build_demo.py, where the
demo export runs it when ``data/raw/`` is empty:

    python generate.py                      # inside the demo folder
    python build_data.py shop_demo          # from generate_demo_files
    python build_data.py shop_demo --days 7 --trace trace.csv

Reads, relative to the demo folder:

    shop_config.yaml            physics, people, sensors (the `data:` blocks)
    config/devices.json         what each device reports
    config/automations.json     run by the real automation engine
    data/outdoor.csv.gz         real outdoor readings, the one input from outside

Writes ``data/raw/<node>.csv.gz`` (time,field,value; what the recorder would
have stored, derived fields excluded) and ``data/raw/automations.csv`` (every
firing and skip of the engine). The same inputs and seed give the same
contents on any machine (the gzip bytes may differ with the zlib version).

How it works
------------
* Physics: every area with a ``physics:`` block is a room with two heat
  stores, the air (fast) and the building mass (slow). Walls conduct heat
  between rooms and to the outside; air flows carry heat and water vapour.
  Doors and windows add a large flow while open. Water vapour is tracked as
  absolute humidity (g/m^3); relative humidity follows from it and the
  temperature, so a heater lowers it without any water leaving.
* People: customers, staff walking between rooms, airing, manual switches.
  Planned up front from the schedule and a seed; they do not react to the
  simulation.
* Automations: the real engine from app/automation, on a simulated clock,
  fed with exactly the readings the sensors report. It switches the plugs,
  whose power heats the rooms, which the sensors report, ...
* Sensors: a reporting layer between the physics and the files: cadence,
  noise, battery, link quality, heartbeats, outages.

Needs PyYAML and pytz, and the repository (for app.automation), which is
found by searching upwards from the demo folder.
"""

import argparse
import bisect
import csv
import gzip
import heapq
import io
import json
import logging
import math
import random
import re
import sys
import time as _time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is missing: pip install pyyaml")
try:
    import pytz
except ImportError:
    sys.exit("pytz is missing: pip install pytz")


# =========================================================================== #
#  YAML (shared with build_demo.py)                                           #
# =========================================================================== #
class StrictLoader(yaml.SafeLoader):
    """
    SafeLoader without YAML 1.1's surprises: only true/false are booleans
    (so on/off/yes/no/ON stay strings) and 18:00 is not the number 1080.
    """


_BOOL = "tag:yaml.org,2002:bool"
_INT = "tag:yaml.org,2002:int"
_FLOAT = "tag:yaml.org,2002:float"
StrictLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in (_BOOL, _INT, _FLOAT)]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
StrictLoader.add_implicit_resolver(
    _BOOL, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))
StrictLoader.add_implicit_resolver(
    _INT, re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$"), list("-+0123456789"))
StrictLoader.add_implicit_resolver(
    _FLOAT,
    re.compile(r"^[-+]?(?:[0-9][0-9_]*)?\.[0-9_]+(?:[eE][-+]?[0-9]+)?$"
               r"|^[-+]?[0-9][0-9_]*(?:\.[0-9_]*)?[eE][-+]?[0-9]+$"
               r"|^[-+]?\.(?:inf|Inf|INF)$|^\.(?:nan|NaN|NAN)$"),
    list("-+0123456789."))


def load_yaml(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.load(fh, Loader=StrictLoader)


# =========================================================================== #
#  Physics helpers                                                            #
# =========================================================================== #
AIR_J_PER_M3K = 1200.0          # volumetric heat capacity of air
LATENT_J_PER_G = 2450.0         # condensing water in a dehumidifier releases this
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def saturation_density(temp_c):
    """Water vapour at 100 % RH, g/m^3 (same formula as app/devices/derive.py)."""
    p = 6.112 * math.exp((17.62 * temp_c) / (243.12 + temp_c))
    return 216.7 * p / (273.15 + temp_c)


def rel_humidity(temp_c, rho):
    return 100.0 * rho / saturation_density(temp_c)


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


# =========================================================================== #
#  Model: the YAML and devices.json, checked and resolved                     #
# =========================================================================== #
class ConfigError(Exception):
    def __init__(self, errors):
        super().__init__("\n".join(errors))
        self.errors = errors


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _range(v):
    return (isinstance(v, (list, tuple)) and len(v) == 2 and all(_num(x) for x in v)
            and v[0] <= v[1])


def _hours(text):
    """'08:00-18:00' -> (480, 1080) minutes, or None for closed."""
    if text in (None, "closed"):
        return None
    m = re.match(r"^(\d\d):(\d\d)-(\d\d):(\d\d)$", str(text))
    if not m:
        raise ValueError(text)
    a = int(m.group(1)) * 60 + int(m.group(2))
    b = int(m.group(3)) * 60 + int(m.group(4))
    return a, b


class Model:
    """Everything the simulation needs, resolved from the configuration."""

    def __init__(self, cfg, devices):
        errs = []
        self.cfg, self.devices = cfg, devices
        self.tz = pytz.timezone(cfg.get("timezone", "UTC"))
        demo = cfg.get("demo") or {}
        phys = cfg.get("physics") or {}
        people = cfg.get("people") or {}
        self.seed = demo.get("seed", 1)

        # ---- span ----
        start = demo.get("loop_start")
        if isinstance(start, str):
            start = date.fromisoformat(start)
        if not isinstance(start, date):
            errs.append("demo.loop_start must be a date")
            start = date(2026, 1, 5)
        weeks = demo.get("loop_weeks", 4)
        train = demo.get("training_weeks", 0)
        warm = demo.get("warmup_days", 3)
        self.loop_start_day = start
        self.day_first = start - timedelta(weeks=train, days=warm)
        self.day_train = start - timedelta(weeks=train)
        self.day_end = start + timedelta(weeks=weeks)
        self.t_first = self.midnight(self.day_first)
        self.t_train = self.midnight(self.day_train)
        self.t_end = self.midnight(self.day_end)

        # ---- schedule ----
        sched = cfg.get("schedule") or {}
        self.opening, self.staff_hours = {}, {}
        for name, target in (("opening_hours", self.opening), ("staff_hours", self.staff_hours)):
            for day in DAYS:
                try:
                    target[day] = _hours((sched.get(name) or {}).get(day, "closed"))
                except ValueError:
                    errs.append(f"schedule.{name}.{day} must be HH:MM-HH:MM or closed")
        self.closed_dates = set()
        for d in sched.get("closed_dates") or []:
            self.closed_dates.add(d if isinstance(d, date) else date.fromisoformat(str(d)))

        # ---- rooms ----
        self.height = phys.get("height_m", 3.0)
        air_kj = phys.get("air_kj_k_m3", 4.0)
        mass_kj = phys.get("mass_kj_k_m2", 150.0)
        mass_w = phys.get("mass_w_k_m2", 8.0)
        buffer = phys.get("moisture_buffer", 6.0)
        self.rooms, self.room_index = [], {}
        self.area_of = {}
        for akey, area in (cfg.get("areas") or {}).items():
            for dkey in (area.get("devices") or {}):
                self.area_of[dkey] = akey
            p = area.get("physics")
            if p is None:
                continue
            floor = p.get("floor_m2")
            if not _num(floor) or floor <= 0:
                errs.append(f"area {akey}: physics.floor_m2 must be a positive number")
                continue
            h = p.get("height_m", self.height)
            vol = floor * h
            room = {
                "key": akey, "name": area.get("name", akey),
                "volume": vol,
                "c_air": vol * p.get("air_kj_k_m3", air_kj) * 1000.0,
                "c_mass": floor * p.get("mass_kj_k_m2", mass_kj) * 1000.0,
                "g_mass": floor * p.get("mass_w_k_m2", mass_w),
                "v_moist": vol * p.get("moisture_buffer", buffer),
                "moisture_gs": p.get("moisture_g_h", 0.0) / 3600.0,
                "sensor": None,
            }
            self.room_index[akey] = len(self.rooms)
            self.rooms.append(room)
        if not self.rooms:
            errs.append("no area has a physics block")

        def room_ref(name, what):
            if name == "outside":
                return -1
            if name not in self.room_index:
                errs.append(f"{what}: {name!r} is not an area with physics (or outside)")
                return None
            return self.room_index[name]

        # ---- permanent links ----
        self.links = []
        for i, link in enumerate(phys.get("links") or []):
            what = f"physics.links #{i + 1}"
            pair = link.get("between") if isinstance(link, dict) else None
            if not (isinstance(pair, list) and len(pair) == 2):
                errs.append(f"{what}: between must be [area, area|outside]")
                continue
            a, b = room_ref(pair[0], what), room_ref(pair[1], what)
            if a is None or b is None:
                continue
            if a == -1:
                a, b = b, a
            if a == -1:
                errs.append(f"{what}: outside to outside")
                continue
            self.links.append({"a": a, "b": b, "ua": float(link.get("ua_w_k", 0)),
                               "air": float(link.get("air_m3_h", 0)) / 3600.0})

        start_state = phys.get("start") or {}
        self.start_temp = start_state.get("temp_c", 17.0)
        self.start_rh = start_state.get("humidity_pct", 55.0)
        self.substep = phys.get("substep_sec", 15)
        if 60 % self.substep:
            errs.append("physics.substep_sec must divide 60")
        person = phys.get("person") or {}
        self.person_w = person.get("heat_w", 90.0)
        self.person_gs = person.get("moisture_g_h", 50.0) / 3600.0
        open_defaults = phys.get("open_m3_h") or {}
        self.open_default = {"door_outside": open_defaults.get("door_outside", 1500.0),
                             "door": open_defaults.get("door", 700.0),
                             "window": open_defaults.get("window", 300.0)}

        # ---- devices ----
        self.climate, self.outdoor_sensor = [], None
        self.contacts, self.plugs, self.bulbs = {}, {}, {}
        for akey, area in (cfg.get("areas") or {}).items():
            for key, spec in (area.get("devices") or {}).items():
                if key not in devices:
                    continue
                kind, data = spec.get("kind"), spec.get("data") or {}
                where = f"{key}: data"
                if kind == "climate":
                    env = data.get("environment")
                    bat = data.get("battery") or {}
                    entry = {"node": key, "battery": (bat.get("start", 90),
                                                      bat.get("drain_per_week", 0.7))}
                    if env == "outdoor":
                        if self.outdoor_sensor:
                            errs.append(f"{key}: only one outdoor sensor is supported")
                        self.outdoor_sensor = entry
                    elif env == "indoor":
                        if akey not in self.room_index:
                            errs.append(f"{key}: indoor sensor in area {akey}, which has no physics")
                            continue
                        room = self.rooms[self.room_index[akey]]
                        if room["sensor"]:
                            errs.append(f"{key}: area {akey} already has a climate sensor")
                        room["sensor"] = key
                        entry["room"] = self.room_index[akey]
                        self.climate.append(entry)
                    else:
                        errs.append(f"{where}.environment must be indoor or outdoor")
                elif kind == "contact":
                    self._contact(key, spec, data, akey, room_ref, errs)
                elif kind == "plug":
                    self._plug(key, spec, data, akey, errs)
                elif kind == "bulb":
                    self._bulb(key, data, errs)
        if self.outdoor_sensor is None:
            errs.append("no climate sensor with environment: outdoor (the real data)")

        # ---- people ----
        self.staff = people.get("staff", 2)
        self.base_room = room_ref(people.get("base", "shop_floor"), "people.base")
        self.staff_doors = people.get("staff_doors") or []
        for d in self.staff_doors:
            if d not in self.contacts:
                errs.append(f"people.staff_doors: {d!r} is not a contact sensor")
        cust = people.get("customers") or {}
        self.customers = None
        if cust:
            door = cust.get("door")
            if door not in self.contacts:
                errs.append(f"people.customers.door: {door!r} is not a contact sensor")
            profile = cust.get("profile") or {}
            if not all(isinstance(h, int) and 0 <= h < 24 and _num(v) for h, v in profile.items()):
                errs.append("people.customers.profile must map hours (0-23) to factors")
            checkout = cust.get("checkout")
            if checkout is not None and checkout not in self.plugs:
                errs.append(f"people.customers.checkout: {checkout!r} is not a plug")
            if not _range(cust.get("dwell_min")):
                errs.append("people.customers.dwell_min must be [min, max]")
            self.customers = {
                "door": door, "peak": cust.get("peak_per_hour", 10.0),
                "profile": profile, "saturday": cust.get("saturday", 1.0),
                "dwell": cust.get("dwell_min", [2, 10]), "checkout": checkout,
                "wet_g": cust.get("wet_day_moisture_g", 0.0),
                "wet_rh": cust.get("wet_day_above_pct", 85.0),
            }
        self.trips = []
        for i, trip in enumerate(people.get("trips") or []):
            what = f"people.trips #{i + 1}"
            to = room_ref(trip.get("to"), what)
            doors = trip.get("doors") or []
            for d in doors:
                if d not in self.contacts:
                    errs.append(f"{what}: {d!r} is not a contact sensor")
            if not _range(trip.get("stay_min")):
                errs.append(f"{what}: stay_min must be [min, max]")
            if not (_num(trip.get("per_hour")) or _num(trip.get("per_day"))):
                errs.append(f"{what}: give per_hour or per_day")
            self.trips.append({"to": to, "doors": doors, "stay": trip.get("stay_min", [1, 5]),
                               "per_hour": trip.get("per_hour"), "per_day": trip.get("per_day"),
                               "moisture_g": trip.get("moisture_g", 0.0)})
        ev = people.get("evening_visits")
        self.evening = None
        if ev:
            try:
                window = _hours(ev.get("between"))
            except ValueError:
                window = None
                errs.append("people.evening_visits.between must be HH:MM-HH:MM")
            for d in ev.get("doors") or []:
                if d not in self.contacts:
                    errs.append(f"people.evening_visits: {d!r} is not a contact sensor")
            self.evening = {"per_week": ev.get("per_week", 1), "window": window,
                            "stay": ev.get("stay_min", [5, 15]), "doors": ev.get("doors") or [],
                            "to": room_ref(ev.get("to", "hallway"), "people.evening_visits")}

        # ---- outages ----
        self.outages = {}
        for i, o in enumerate(demo.get("outages") or []):
            node = o.get("node")
            if node not in devices:
                errs.append(f"demo.outages #{i + 1}: unknown node {node!r}")
                continue
            try:
                t0 = self.tz.localize(datetime.fromisoformat(str(o.get("at")))).timestamp()
            except ValueError:
                errs.append(f"demo.outages #{i + 1}: at must be 'YYYY-MM-DD HH:MM'")
                continue
            t1 = t0 + 60 * o.get("minutes", 60)
            if t0 < self.t_train or t1 > self.midnight(self.loop_start_day):
                errs.append(f"demo.outages #{i + 1}: must lie inside the training stretch")
            self.outages.setdefault(node, []).append((t0, t1))

        if errs:
            raise ConfigError(errs)

    # ---- device helpers ----
    def _contact(self, key, spec, data, akey, room_ref, errs):
        where = f"{key}: data"
        pattern = data.get("pattern")
        if pattern not in ("customer_door", "staff_door", "window"):
            errs.append(f"{where}.pattern must be customer_door, staff_door or window")
        if akey not in self.room_index:
            errs.append(f"{key}: in area {akey}, which has no physics")
            return
        other = room_ref(data.get("connects", "outside"), f"{key}: data.connects")
        if other is None:
            return
        place = spec.get("floorplan")
        place = place[0] if isinstance(place, list) and place else place
        kind = (place or {}).get("kind") or ("window" if pattern == "window" else "door")
        default = self.open_default["window"] if kind == "window" else (
            self.open_default["door_outside"] if other == -1 else self.open_default["door"])
        entry = {"node": key, "room": self.room_index[akey], "other": other,
                 "flow": float(data.get("open_m3_h", default)) / 3600.0,
                 "pattern": pattern, "inverted": bool(spec.get("inverted")),
                 "open_sec": data.get("open_sec", [3, 10])}
        if pattern == "window":
            airing = data.get("airing") or {}
            if not (_num(airing.get("per_day")) or _num(airing.get("per_week"))):
                errs.append(f"{where}.airing needs per_day or per_week")
            if not _range(airing.get("minutes")):
                errs.append(f"{where}.airing.minutes must be [min, max]")
            entry["airing"] = airing
        elif not _range(entry["open_sec"]):
            errs.append(f"{where}.open_sec must be [min, max]")
        bat = data.get("battery") or {}
        entry["battery"] = (bat.get("start", 90), bat.get("drain_per_week", 0.2))
        self.contacts[key] = entry

    def _bulb(self, key, data, errs):
        where = f"{key}: data"
        if data.get("switch") != "automation":
            errs.append(f"{where}.switch must be automation")
        b, ct = data.get("brightness", 80), data.get("color_temp", 2700)
        if not (_num(b) and 1 <= b <= 100):
            errs.append(f"{where}.brightness must be 1-100")
        if not (_num(ct) and 2500 <= ct <= 6500):
            errs.append(f"{where}.color_temp must be 2500-6500")
        self.bulbs[key] = {"node": key, "brightness": b, "color_temp": ct}

    def _plug(self, key, spec, data, akey, errs):
        where = f"{key}: data"
        switch = data.get("switch")
        if switch not in ("automation", "manual", "always_on"):
            errs.append(f"{where}.switch must be automation, manual or always_on")
        load = data.get("load") or {}
        lk = load.get("kind")
        if lk not in ("constant", "cycling", "bursts"):
            errs.append(f"{where}.load.kind must be constant, cycling or bursts")
        if not _num(load.get("watts")):
            errs.append(f"{where}.load.watts must be a number")
        if lk == "cycling" and not (_num(load.get("on_min")) and _num(load.get("off_min"))):
            errs.append(f"{where}.load: cycling needs on_min and off_min")
        if lk == "bursts" and not (_num(load.get("burst_w")) and _num(load.get("burst_sec"))):
            errs.append(f"{where}.load: bursts needs burst_w and burst_sec")
        if switch == "manual":
            s = data.get("sessions") or {}
            if not (_num(s.get("per_day")) and _range(s.get("minutes"))):
                errs.append(f"{where}.sessions needs per_day and minutes [min, max]")
        dh = data.get("dehumidifier")
        if dh is not None and not _num((dh or {}).get("max_g_h")):
            errs.append(f"{where}.dehumidifier.max_g_h must be a number")
        room = self.room_index.get(akey)
        if room is None and switch != "always_on":
            errs.append(f"{key}: in area {akey}, which has no physics (its heat goes nowhere)")
        self.plugs[key] = {"node": key, "room": room, "switch": switch, "load": load,
                           "sessions": data.get("sessions"),
                           "dehum": (dh or {}).get("max_g_h") if dh else None}

    # ---- time helpers ----
    def midnight(self, d):
        return self.tz.localize(datetime.combine(d, dtime())).timestamp()

    def at(self, d, minutes):
        return self.tz.localize(datetime.combine(d, dtime()) + timedelta(minutes=minutes)).timestamp()

    def hours_on(self, table, d):
        if d in self.closed_dates:
            return None
        return table[DAYS[d.weekday()]]

    def days(self):
        d = self.day_first
        while d < self.day_end:
            yield d
            d += timedelta(days=1)


def check(cfg, devices):
    """For build_demo.py: the list of problems, empty when the model is usable."""
    try:
        Model(cfg, devices)
        return []
    except ConfigError as e:
        return e.errors


# =========================================================================== #
#  People and other planned events                                            #
# =========================================================================== #
# Event kinds, in the order they are applied when they share a timestamp.
EV_CONTACT, EV_PRESENCE, EV_MOISTURE, EV_PLUG, EV_BURST = range(5)


class Planner:
    """Everything that happens regardless of the simulation's state."""

    def __init__(self, model, outdoor_rh):
        self.m = model
        self.outdoor_rh = outdoor_rh        # fn(t) -> outdoor RH, for wet days
        self.events = []                    # (t, kind, payload)
        self.door_open = {k: [] for k in model.contacts}   # node -> [(t0, t1)]

    def rng(self, name):
        return random.Random(f"{self.m.seed}:{name}")

    def plan(self):
        m = self.m
        for d in m.days():
            staff = m.hours_on(m.staff_hours, d)
            if staff:
                self._staff_day(d, staff)
            opening = m.hours_on(m.opening, d)
            if opening and m.customers:
                self._customers(d, opening)
            if m.evening and m.evening["window"]:
                self._evening(d)
            for c in m.contacts.values():
                if c["pattern"] == "window":
                    self._airing(d, c, staff)
            for p in m.plugs.values():
                if p["switch"] == "manual" and staff:
                    self._sessions(d, p, staff)
        for p in m.plugs.values():
            if p["switch"] == "always_on":
                self.events.append((m.t_first, EV_PLUG, (p["node"], "ON")))
        for node, spans in self.door_open.items():
            for t0, t1 in _merge(spans):
                self.events.append((t0, EV_CONTACT, (node, True)))
                self.events.append((t1, EV_CONTACT, (node, False)))
        self.events.sort(key=lambda e: (e[0], e[1]))
        return self.events

    # ---- pieces ----
    def _open(self, node, t, rng):
        lo, hi = self.m.contacts[node]["open_sec"]
        dur = rng.uniform(lo, hi)
        self.door_open[node].append((t, t + dur))
        return dur

    def _walk(self, doors, t, rng):
        """Open the doors one after the other; returns the time after the last."""
        for node in doors:
            dur = self._open(node, t, rng)
            t += dur + rng.uniform(2, 6)
        return t

    def _move(self, t, src, dst, n=1):
        self.events.append((t, EV_PRESENCE, (src, -n)))
        self.events.append((t, EV_PRESENCE, (dst, n)))

    def _staff_day(self, d, hours):
        m, rng = self.m, self.rng(f"staff:{d}")
        start, end = m.at(d, hours[0]), m.at(d, hours[1])
        doors_in = list(m.staff_doors)
        # arrive through the staff doors, leave the same way back
        for i in range(m.staff):
            t_in = start + rng.uniform(-300, 600) + i * 120
            t = self._walk(doors_in, t_in, rng)
            self.events.append((t, EV_PRESENCE, (m.base_room, 1)))
            t_out = end + rng.uniform(-600, 300) - i * 180
            self.events.append((t_out, EV_PRESENCE, (m.base_room, -1)))
            self._walk(list(reversed(doors_in)), t_out + 5, rng)
        # trips from the base room
        busy = []                       # (t0, t1) of trips already planned
        allowed = max(1, m.staff - 1)   # someone stays behind
        for i, trip in enumerate(m.trips):
            trng = self.rng(f"trip{i}:{d}")
            span = end - start - 2700           # after arriving, before leaving
            if span <= 0:
                continue
            if trip["per_hour"] is not None:
                lam = trip["per_hour"] * span / 3600.0
            else:
                lam = trip["per_day"]
            for _ in range(_poisson(trng, lam)):
                stay = 60 * trng.uniform(*trip["stay"])
                latest = span - stay - 120          # back before anyone goes home
                if latest <= 0:
                    continue
                t0 = start + 900 + trng.uniform(0, latest)
                t1 = t0 + stay + 60
                if sum(1 for a, b in busy if a < t1 and t0 < b) >= allowed:
                    continue
                busy.append((t0, t1))
                t = self._walk(trip["doors"], t0, trng)
                self._move(t, m.base_room, trip["to"])
                if trip["moisture_g"]:
                    self.events.append((t + 60, EV_MOISTURE, (trip["to"], trip["moisture_g"])))
                t_back = t + stay
                self._move(t_back, trip["to"], m.base_room)
                self._walk(list(reversed(trip["doors"])), t_back, trng)

    def _customers(self, d, hours):
        m, c = self.m, self.m.customers
        rng = self.rng(f"customers:{d}")
        factor = c["saturday"] if d.weekday() == 5 else 1.0
        t_open, t_close = m.at(d, hours[0]), m.at(d, hours[1])
        t = t_open
        peak = c["peak"] * factor / 3600.0
        while True:
            t += rng.expovariate(peak) if peak > 0 else 1e12
            if t >= t_close - 120:
                break
            hour = datetime.fromtimestamp(t, m.tz).hour
            if rng.random() > c["profile"].get(hour, 0.0):
                continue                         # thinning: quieter hours
            dwell = 60 * rng.uniform(*c["dwell"])
            self._open(c["door"], t, rng)
            self.events.append((t + 3, EV_PRESENCE, (m.base_room, 1)))
            if c["wet_g"] and self.outdoor_rh(t) > c["wet_rh"]:
                self.events.append((t + 30, EV_MOISTURE, (m.base_room, c["wet_g"])))
            t_leave = min(t + dwell, t_close + 300)
            if c["checkout"] and rng.random() < 0.85:
                self.events.append((t_leave - rng.uniform(20, 60), EV_BURST, (c["checkout"],)))
            self.events.append((t_leave, EV_PRESENCE, (m.base_room, -1)))
            self._open(c["door"], t_leave, rng)

    def _evening(self, d):
        m, ev = self.m, self.m.evening
        rng = self.rng(f"evening:{d}")
        if rng.random() >= ev["per_week"] / 7.0:
            return
        t0 = m.at(d, rng.uniform(*ev["window"]))
        stay = 60 * rng.uniform(*ev["stay"])
        t = self._walk(ev["doors"], t0, rng)
        self.events.append((t, EV_PRESENCE, (ev["to"], 1)))
        self.events.append((t + stay, EV_PRESENCE, (ev["to"], -1)))
        self._walk(list(reversed(ev["doors"])), t + stay, rng)

    def _airing(self, d, c, staff):
        if not staff:
            return
        a = c["airing"]
        rng = self.rng(f"airing:{c['node']}:{d}")
        lam = a["per_day"] if _num(a.get("per_day")) else a["per_week"] / 7.0
        for _ in range(_poisson(rng, lam)):
            t0 = self.m.at(d, rng.uniform(staff[0] + 15, staff[1] - 30))
            self.door_open[c["node"]].append((t0, t0 + 60 * rng.uniform(*a["minutes"])))

    def _sessions(self, d, p, staff):
        s = p["sessions"]
        rng = self.rng(f"sessions:{p['node']}:{d}")
        for _ in range(_poisson(rng, s["per_day"])):
            t0 = self.m.at(d, rng.uniform(staff[0] + 10, staff[1] - 20))
            t1 = t0 + 60 * rng.uniform(*s["minutes"])
            self.events.append((t0, EV_PLUG, (p["node"], "ON")))
            self.events.append((t1, EV_PLUG, (p["node"], "OFF")))


def _poisson(rng, lam):
    """Knuth; fine for the small means used here."""
    if lam <= 0:
        return 0
    limit, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return k
        k += 1


def _merge(spans):
    out = []
    for t0, t1 in sorted(spans):
        if out and t0 <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], t1)
        else:
            out.append([t0, t1])
    return out


# =========================================================================== #
#  Output                                                                     #
# =========================================================================== #
def _stamp(t):
    return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(int(t)))


def _fmt(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return v


class Writer:
    """
    One gzip CSV per node, reproducible (no timestamp in the gzip header).

    Messages are produced almost, but not quite, in time order (a heartbeat
    and an engine command can land in the same second), so they wait in a
    small buffer and are written sorted once they are two minutes old.
    """

    LAG = 120.0

    def __init__(self, folder, model):
        self.folder, self.m = Path(folder), model
        self.folder.mkdir(parents=True, exist_ok=True)
        self.files, self.rows = {}, {}
        self.pending = {}
        self.seq = 0

    def _open(self, node):
        raw = open(self.folder / f"{node}.csv.gz", "wb")
        gz = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0)
        text = io.TextIOWrapper(gz, encoding="utf-8", newline="")
        w = csv.writer(text)
        w.writerow(["time", "field", "value"])
        self.files[node] = (raw, gz, text, w)
        self.rows[node] = 0
        return w

    def write(self, node, t, fields):
        if not (self.m.t_train <= t < self.m.t_end):
            return
        self.seq += 1
        self.pending.setdefault(node, []).append((t, self.seq, fields))

    def flush(self, now=math.inf):
        for node, items in self.pending.items():
            if not items:
                continue
            items.sort(key=lambda x: (x[0], x[1]))
            cut = len(items) if now == math.inf else bisect.bisect_left(
                [x[0] for x in items], now - self.LAG)
            if not cut:
                continue
            entry = self.files.get(node)
            w = entry[3] if entry else self._open(node)
            for t, _, fields in items[:cut]:
                stamp = _stamp(t)
                for k, v in fields.items():
                    w.writerow([stamp, k, _fmt(v)])
                self.rows[node] += len(fields)
            del items[:cut]

    def close(self):
        self.flush()
        for raw, gz, text, _ in self.files.values():
            text.close()
            raw.close()


# =========================================================================== #
#  The simulation                                                             #
# =========================================================================== #
class SimTime:
    """Stands in for the time module inside app.automation.state."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now


class SimStatus:
    def __init__(self, sim):
        self.sim = sim
        self.rows = []

    def record_fire(self, auto_id, detail="", timestamp=None):
        self.rows.append((self.sim.t, "fired", auto_id, detail))

    def record_skip(self, auto_id, reason, timestamp=None):
        self.rows.append((self.sim.t, "skipped", auto_id, reason))

    def set_config_error(self, message):
        if message:
            raise RuntimeError(f"automations.json rejected by the engine: {message}")

    def set_loaded(self, count, known_ids=None):
        pass

    def heartbeat(self):
        pass


class Simulation:
    def __init__(self, model, demo_dir, outdoor, out_dir, trace=None):
        self.m = model
        self.t = model.t_first
        self.out = Writer(out_dir, model)
        self.trace = trace
        self.rng = random.Random(f"{model.seed}:sensors")
        self.outdoor_t, self.outdoor_T, self.outdoor_H = outdoor

        n = len(model.rooms)
        rho0 = model.start_rh / 100.0 * saturation_density(model.start_temp)
        self.Ta = [model.start_temp] * n
        self.Tm = [model.start_temp] * n
        self.rho = [rho0] * n
        self.people = [0] * n
        self.moisture_pulse = [0.0] * n      # grams waiting to be released this substep

        # plugs
        self.plug = {}
        prng = random.Random(f"{model.seed}:plugs")
        for key, p in model.plugs.items():
            self.plug[key] = {"on": False, "burst_until": 0.0, "energy": prng.uniform(0.5, 40),
                              "voltage": prng.uniform(229, 233), "lqi": prng.uniform(70, 170),
                              "next_report": 0.0, "phase0": prng.uniform(0, 3600),
                              "cycle_on": None, "noise": prng.gauss(0, 1)}
        # bulbs: switched by the automations only, no randomness (so adding
        # one changes no other device's data)
        self.bulb = {key: {"on": False} for key in model.bulbs}
        # contacts
        self.contact = {}
        crng = random.Random(f"{model.seed}:contacts")
        for key, c in model.contacts.items():
            self.contact[key] = {"open": False, "open_since": None, "acc": 0.0,
                                 "lqi": crng.uniform(60, 160), "outages": crng.randint(0, 3),
                                 "triggers": crng.randint(20, 400),
                                 "next_hb": model.t_first + crng.uniform(0, 3000),
                                 "offset": crng.uniform(-0.5, 0.5)}
        # climate sensors
        self.sensor = {}
        srng = random.Random(f"{model.seed}:climate")
        for c in model.climate + [model.outdoor_sensor]:
            self.sensor[c["node"]] = {"second": srng.randint(1, 14),
                                      "bias_t": srng.gauss(0, 0.15) if "room" in c else 0.0,
                                      "bias_h": srng.gauss(0, 1.0) if "room" in c else 0.0}

        self._setup_engine(demo_dir)

    # ------------------------------------------------------------------ #
    def _setup_engine(self, demo_dir):
        from app.automation import state as st
        from app.automation.engine import AutomationEngine

        self.simtime = SimTime()
        st.time = self.simtime               # staleness is judged on simulated time
        sim = self

        class SimWorld(st.WorldState):
            def now(self):
                return datetime.fromtimestamp(sim.t, self.tz)

        self.world = SimWorld(self.m.devices, None, self.m.cfg.get("timezone", "UTC"))
        # What the recorder does with a message: the device's interface turns
        # the native payload into the record the world state gets.
        from app.devices import build as build_device
        self.interfaces = {node: build_device(node, cfg) for node, cfg in self.m.devices.items()}
        self.status = SimStatus(self)
        self.engine = AutomationEngine(
            self.world, self._dispatch, path=str(Path(demo_dir) / "config" / "automations.json"),
            status=self.status, device_config=self.m.devices, tick_sec=60)
        self.engine.reload_if_changed(force=True)

    def _dispatch(self, specs, source=""):
        sent = 0
        for spec in specs:
            targets = spec.get("targets") or ([spec["target"]] if spec.get("target") else [])
            cmd = spec.get("command")
            if cmd is None and isinstance(spec.get("payload"), dict):
                cmd = str(spec["payload"].get("state", "")).lower() or None
            for node in targets:
                if node in self.plug and cmd in ("on", "off", "toggle"):
                    on = (not self.plug[node]["on"]) if cmd == "toggle" else cmd == "on"
                    self._set_plug(node, on, self.t + 0.3)
                    sent += 1
                elif node in self.bulb and cmd in ("on", "off", "toggle"):
                    on = (not self.bulb[node]["on"]) if cmd == "toggle" else cmd == "on"
                    self._set_bulb(node, on, self.t + 0.3)
                    sent += 1
        return sent

    def _report_bulb(self, key, t):
        """A Tapo bulb's state as python-kasa reads it (what the interface
        polls). Written on change only, as the recorder writes a bulb."""
        b = self.m.bulbs[key]
        self._report(key, t, {"is_on": self.bulb[key]["on"], "brightness": b["brightness"],
                              "color_temp": b["color_temp"], "hue": 0, "saturation": 0,
                              "model": "L430C"})

    def _set_bulb(self, key, on, t):
        if self.bulb[key]["on"] == on:
            return
        self.bulb[key]["on"] = on
        self._report_bulb(key, t)

    # ------------------------------------------------------------------ #
    #  Reporting                                                         #
    # ------------------------------------------------------------------ #
    def _silent(self, node, t):
        return any(a <= t < b for a, b in self.m.outages.get(node, ()))

    def _report(self, node, t, fields):
        """One message as the device sends it (native: "state": "ON"). data/raw/
        keeps it as sent; the world state gets the interface's record."""
        if not fields or self._silent(node, t):
            return
        self.simtime.now = max(self.simtime.now, t)
        interface = self.interfaces.get(node)
        record = interface.to_record(fields) if interface is not None else fields
        if record:
            self.world.update(node, record, timestamp=t)
        self.out.write(node, t, fields)

    def _weeks(self, t):
        return (t - self.m.t_first) / (7 * 86400.0)

    def _report_climate(self, t_min, outdoor_T, outdoor_H):
        for c in self.m.climate + [self.m.outdoor_sensor]:
            node, s = c["node"], self.sensor[c["node"]]
            t = t_min + s["second"]
            if "room" in c:
                i = c["room"]
                temp = self.Ta[i] + s["bias_t"] + self.rng.gauss(0, 0.02)
                hum = clamp(rel_humidity(self.Ta[i], self.rho[i]) + s["bias_h"]
                            + self.rng.gauss(0, 0.15), 0, 100)
            else:
                temp, hum = outdoor_T, outdoor_H
            start, drain = c["battery"]
            battery = int(clamp(round(start - drain * self._weeks(t) + self.rng.gauss(0, 0.4)), 0, 100))
            self._report(node, t, {"Temperature": round(temp, 2), "Humidity": round(hum, 2),
                                   "Battery": battery})

    def _plug_power(self, key, t):
        p, st = self.m.plugs[key], self.plug[key]
        if not st["on"]:
            return 0.0
        load = p["load"]
        w = float(load["watts"])
        if load["kind"] == "bursts" and t < st["burst_until"]:
            w = float(load["burst_w"])
        elif load["kind"] == "cycling":
            period = 60 * (load["on_min"] + load["off_min"])
            if (t - st["phase0"]) % period >= 60 * load["on_min"]:
                w = float(load.get("idle_w", 0.0))
        return w

    def _report_plug(self, key, t):
        st, load = self.plug[key], self.m.plugs[key]["load"]
        w = self._plug_power(key, t)
        if w > 0:
            w *= 1 + self.rng.gauss(0, load.get("noise_pct", 1.5) / 100.0)
        st["voltage"] = clamp(st["voltage"] + self.rng.gauss(0, 0.4), 226, 236)
        st["lqi"] = clamp(st["lqi"] + self.rng.gauss(0, 6), 30, 220)
        current = w / (st["voltage"] * 0.97) if w > 0 else 0.0
        self._report(key, t, {
            "state": "ON" if st["on"] else "OFF", "power": round(w, 1),
            "current": round(current, 3), "voltage": round(st["voltage"], 1),
            "energy": round(st["energy"], 3), "linkquality": int(st["lqi"])})
        st["next_report"] = t + (300 if st["on"] else 600) + self.rng.uniform(-10, 10)

    def _report_contact(self, key, t):
        st, c = self.contact[key], self.m.contacts[key]
        start, drain = c["battery"]
        battery = int(clamp(round(start - drain * self._weeks(t)), 1, 100))
        st["lqi"] = clamp(st["lqi"] + self.rng.gauss(0, 8), 15, 200)
        closed = not st["open"]
        self._report(key, t, {
            "contact": (not closed) if c["inverted"] else closed,
            "battery": battery, "linkquality": int(st["lqi"]),
            "device_temperature": int(round(self.Ta[c["room"]] + 1 + st["offset"])),
            "voltage": int(2850 + 2 * battery + self.rng.randint(-15, 15)),
            "power_outage_count": st["outages"], "trigger_count": st["triggers"]})
        st["next_hb"] = t + 3000 + self.rng.uniform(-120, 120)

    # ------------------------------------------------------------------ #
    #  Events                                                            #
    # ------------------------------------------------------------------ #
    def _set_plug(self, key, on, t):
        st = self.plug[key]
        if st["on"] == on:
            return
        st["on"] = on
        self._report_plug(key, t)

    def _apply(self, ev, t_sub):
        t, kind, payload = ev
        self.t = t
        self.simtime.now = t
        if kind == EV_CONTACT:
            node, is_open = payload
            st = self.contact[node]
            if is_open == st["open"]:
                return
            if is_open:
                st["open_since"] = t
                st["triggers"] += 1
            else:
                st["acc"] += t - max(st["open_since"], t_sub)
                st["open_since"] = None
            st["open"] = is_open
            self._report_contact(node, t + 0.1)
            self.engine.tick()               # a door may be what an automation waits for
        elif kind == EV_PRESENCE:
            room, delta = payload
            self.people[room] = max(0, self.people[room] + delta)
        elif kind == EV_MOISTURE:
            room, grams = payload
            self.moisture_pulse[room] += grams
        elif kind == EV_PLUG:
            node, state = payload
            self._set_plug(node, state == "ON", t)
        elif kind == EV_BURST:
            node = payload[0]
            st = self.plug[node]
            if st["on"]:
                st["burst_until"] = t + self.m.plugs[node]["load"]["burst_sec"]
                self._report_plug(node, t)
                self.pending.append((st["burst_until"], node))

    # ------------------------------------------------------------------ #
    #  Physics                                                           #
    # ------------------------------------------------------------------ #
    def _step(self, t0, dt, T_out, rho_out):
        m, n = self.m, len(self.m.rooms)
        Ta, Tm, rho = self.Ta, self.Tm, self.rho
        heat = [0.0] * n
        water = [0.0] * n                     # g/s

        def exchange(a, b, ua, flow):
            Tb = T_out if b == -1 else Ta[b]
            rb = rho_out if b == -1 else rho[b]
            q = (ua + AIR_J_PER_M3K * flow) * (Tb - Ta[a])
            w = flow * (rb - rho[a])
            heat[a] += q
            water[a] += w
            if b != -1:
                heat[b] -= q
                water[b] -= w

        for link in m.links:
            exchange(link["a"], link["b"], link["ua"], link["air"])
        for key, c in m.contacts.items():
            st = self.contact[key]
            open_s = st["acc"] + (t0 + dt - max(st["open_since"], t0) if st["open"] else 0.0)
            st["acc"] = 0.0
            if open_s > 0:
                exchange(c["room"], c["other"], 0.0, c["flow"] * min(1.0, open_s / dt))

        for key, p in m.plugs.items():
            if p["room"] is None:
                continue
            w = self._plug_power(key, t0 + dt / 2)
            heat[p["room"]] += w
            if p["dehum"] and w > 0:
                i = p["room"]
                rh = rel_humidity(Ta[i], rho[i])
                gs = p["dehum"] / 3600.0 * clamp((rh - 35) / 45, 0, 1) * clamp((Ta[i] - 3) / 22, 0.15, 1)
                water[i] -= gs
                heat[i] += gs * LATENT_J_PER_G
            self.plug[key]["energy"] += w * dt / 3.6e6

        for i, room in enumerate(m.rooms):
            heat[i] += self.people[i] * m.person_w + room["g_mass"] * (Tm[i] - Ta[i])
            water[i] += self.people[i] * m.person_gs + room["moisture_gs"]
            water[i] += self.moisture_pulse[i] / dt
            self.moisture_pulse[i] = 0.0

        for i, room in enumerate(m.rooms):
            Tm[i] += dt * room["g_mass"] * (Ta[i] - Tm[i]) / room["c_mass"]
            Ta[i] += dt * heat[i] / room["c_air"]
            rho[i] = clamp(rho[i] + dt * water[i] / room["v_moist"], 0.5,
                           saturation_density(Ta[i]))

    # ------------------------------------------------------------------ #
    #  Main loop                                                         #
    # ------------------------------------------------------------------ #
    def run(self, events, progress=True):
        m = self.m
        dt = m.substep
        events = list(events)
        ei = 0
        self.pending = []                     # (t, plug) burst ends
        for key in self.bulb:                 # the recorder's first point
            self._report_bulb(key, m.t_first)
        trace = self.trace
        t_min = m.t_first
        k = 0
        n_min = int((m.t_end - m.t_first) // 60)
        last_day = None
        while t_min < m.t_end:
            T_out, H_out = self.outdoor_T[k], self.outdoor_H[k]
            rho_out = H_out / 100.0 * saturation_density(T_out)
            for s in range(60 // dt):
                t0 = t_min + s * dt
                t1 = t0 + dt
                # planned events and burst ends inside this substep, in order
                while True:
                    nxt = events[ei][0] if ei < len(events) else math.inf
                    pend = min(self.pending)[0] if self.pending else math.inf
                    if min(nxt, pend) >= t1:
                        break
                    if pend <= nxt:
                        t, node = min(self.pending)
                        self.pending.remove((t, node))
                        self.t = t
                        if self.plug[node]["on"]:
                            self._report_plug(node, t)
                    else:
                        self._apply(events[ei], t0)
                        ei += 1
                self._step(t0, dt, T_out, rho_out)
                if s == 0:
                    self._report_climate(t_min, T_out, H_out)
            # once a minute: heartbeats, then the engine's regular tick
            t_mid = t_min + 30
            for key, st in self.plug.items():
                if t_mid >= st["next_report"]:
                    self._report_plug(key, t_mid + self.rng.uniform(0, 25))
                if m.plugs[key]["load"]["kind"] == "cycling" and st["on"]:
                    phase = self._plug_power(key, t_min) > 0
                    if phase != st["cycle_on"]:
                        st["cycle_on"] = phase
                        self._report_plug(key, t_min)
            for key, st in self.contact.items():
                if t_mid >= st["next_hb"]:
                    self._report_contact(key, t_mid)
            self.t = t_mid
            self.simtime.now = t_mid
            self.engine.tick()
            self.out.flush(t_min)

            if trace is not None and t_min >= m.t_train:
                trace.writerow([_stamp(t_min), round(T_out, 2), round(H_out, 1)]
                               + [round(x, 3) for x in self.Ta]
                               + [round(rel_humidity(self.Ta[i], self.rho[i]), 2)
                                  for i in range(len(self.Ta))]
                               + [sum(self.people)]
                               + [int(st["on"]) for st in self.plug.values()]
                               + [int(st["open"]) for st in self.contact.values()])
            day = _time.strftime("%Y-%m-%d", _time.gmtime(t_min))
            if progress and day != last_day and day.endswith(("01", "08", "15", "22", "29")):
                print(f"  {day}  ({100 * k / n_min:3.0f} %)", flush=True)
            last_day = day
            t_min += 60
            k += 1
        self.out.close()

    def trace_header(self):
        m = self.m
        return (["time", "T_out", "H_out"] + [f"T_{r['key']}" for r in m.rooms]
                + [f"H_{r['key']}" for r in m.rooms] + ["people"]
                + [f"on_{k}" for k in self.plug] + [f"open_{k}" for k in self.contact])


# =========================================================================== #
#  Inputs                                                                     #
# =========================================================================== #
def load_outdoor(path, model):
    """The real outdoor series on the simulation's minute grid (linear in gaps)."""
    series = {"Temperature": {}, "Humidity": {}}
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["field"] in series:
                t = datetime.fromisoformat(row["time"].replace("Z", "+00:00")).timestamp()
                series[row["field"]][t] = float(row["value"])
    grid = [model.t_first + 60 * k for k in range(int((model.t_end - model.t_first) // 60))]
    out = []
    for field in ("Temperature", "Humidity"):
        pts = sorted(series[field].items())
        if not pts or pts[0][0] > grid[0] + 3600 or pts[-1][0] < grid[-1] - 3600:
            raise SystemExit(f"{path}: {field} does not cover "
                             f"{_stamp(grid[0])} .. {_stamp(grid[-1])}")
        ts = [p[0] for p in pts]
        vals = []
        worst = 0.0
        for t in grid:
            j = bisect.bisect_left(ts, t)
            if j < len(ts) and ts[j] == t:
                vals.append(pts[j][1])
                continue
            a = pts[max(j - 1, 0)]
            b = pts[min(j, len(pts) - 1)]
            worst = max(worst, b[0] - a[0])
            f = 0.0 if b[0] == a[0] else (t - a[0]) / (b[0] - a[0])
            vals.append(a[1] + f * (b[1] - a[1]))
        if worst > 3 * 3600:
            print(f"  warning: outdoor {field} has a gap of {worst / 3600:.1f} h, interpolated")
        out.append(vals)
    for vals in out:
        close_loop_seam(vals, grid, model)
    return grid, out[0], out[1]


def close_loop_seam(vals, grid, model):
    """
    The demo replays the loop over and over, so its last minute is followed
    by its first. Real outdoor data does not line up there. Over the loop's
    last day, add an offset that grows linearly from 0 at the day's first
    minute to (almost) the whole difference at its last, so the last value
    meets the loop's first:

        v_i += i / N * (v_loop_start - v_(N-1)),   i = 0 .. N-1

    where i counts the minutes of the last day (N of them). Everything before
    the last day, the training stretch included, stays as recorded. Done in
    place on the minute grid, before the simulation reads it, so the rooms
    follow the smoothed values as well.
    """
    first = int((model.midnight(model.loop_start_day) - grid[0]) // 60)
    end = len(grid)
    day = int((model.t_end - 86400 - grid[0]) // 60)
    if not (0 <= first < day < end):
        return
    n = end - day
    diff = vals[first] - vals[end - 1]
    for i in range(n):
        vals[day + i] += i / n * diff


def find_repo(*starts):
    for start in starts:
        p = Path(start).resolve()
        for cand in [p] + list(p.parents):
            if (cand / "app" / "automation" / "engine.py").exists():
                return cand
    return None


def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("demo", nargs="?", default=str(here),
                    help="the demo folder (default: the folder of this script)")
    ap.add_argument("--out", help="output folder (default: <demo>/data/raw)")
    ap.add_argument("--days", type=float,
                    help="stop after this many days of the training stretch (for trying things)")
    ap.add_argument("--trace", help="also write the true room states per minute to this CSV")
    args = ap.parse_args()

    demo = Path(args.demo)
    repo = find_repo(demo, here)
    if repo is None:
        sys.exit("cannot find the homeview repository (app/automation) above the demo folder")
    sys.path.insert(0, str(repo))
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    logging.getLogger("app.automation").setLevel(logging.ERROR)

    cfg = load_yaml(demo / "shop_config.yaml")
    devices = json.loads((demo / "config" / "devices.json").read_text(encoding="utf-8"))
    try:
        model = Model(cfg, devices)
    except ConfigError as e:
        sys.exit("shop_config.yaml:\n  " + "\n  ".join(e.errors))
    if args.days:
        model.t_end = min(model.t_end, model.t_train + args.days * 86400)

    t_start = _time.time()
    print(f"Simulating {_stamp(model.t_first)} .. {_stamp(model.t_end)} "
          f"(output from {_stamp(model.t_train)}), seed {model.seed}")
    outdoor = load_outdoor(demo / "data" / "outdoor.csv.gz", model)

    def outdoor_rh(t):
        k = int(clamp((t - model.t_first) // 60, 0, len(outdoor[0]) - 1))
        return outdoor[2][k]

    events = Planner(model, outdoor_rh).plan()
    out_dir = Path(args.out) if args.out else demo / "data" / "raw"
    trace_fh = trace = None
    sim = Simulation(model, demo, outdoor, out_dir)
    if args.trace:
        trace_fh = open(args.trace, "w", newline="", encoding="utf-8")
        trace = csv.writer(trace_fh)
        trace.writerow(sim.trace_header())
        sim.trace = trace
    sim.run(events)
    if trace_fh:
        trace_fh.close()

    with open(out_dir / "automations.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["time", "event", "automation", "detail"])
        interval = {a["id"] for a in json.loads(
            (demo / "config" / "automations.json").read_text(encoding="utf-8"))["automations"]
            if (a.get("trigger") or {}).get("kind") == "interval"}
        for t, what, auto_id, detail in sim.status.rows:
            if not (model.t_train <= t < model.t_end):
                continue
            if what == "skipped" and auto_id in interval:
                continue          # "not cold enough" every half hour says nothing
            w.writerow([_stamp(t), what, auto_id, detail])

    total = sum(sim.out.rows.values())
    print(f"\nWrote {out_dir}: {len(sim.out.rows)} nodes, {total} rows "
          f"in {_time.time() - t_start:.0f} s")
    fired = {}
    for t, what, auto_id, _ in sim.status.rows:
        if what == "fired" and model.t_train <= t < model.t_end:
            fired[auto_id] = fired.get(auto_id, 0) + 1
    print("  automations fired: " + ", ".join(f"{k} {v}" for k, v in sorted(fired.items())))


if __name__ == "__main__":
    main()
