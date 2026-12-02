"""
WorldState: what every device is reporting *right now*.

This is the layer the automation engine evaluates against, and it exists
because neither existing source is sufficient on its own:

    * the :class:`~app.util.zigbee.ZigbeeClient` cache already holds the last
      full payload of every Zigbee device -- recorder.py registers sensors,
      actuators and remotes alike -- together with availability and a
      timestamp. For contact sensors and plugs this is authoritative and
      instant, because Zigbee2MQTT republishes on every change.

    * BLE and polled sensors have no such cache. recorder.py decodes an
      advertisement and puts it straight on the InfluxDB queue, after which it
      is gone. So WorldState keeps its own dict, fed by a single hook in
      ``influx_writer_task`` -- deliberately there rather than in
      ``detection_callback``, because by that point the payload has been
      normalised and the derived fields (DewPoint, AbsoluteHumidity, state_on)
      have been added, so the cache holds exactly what the database holds.

No InfluxDB query is involved in evaluating an automation.

The webservice builds a WorldState too, for the editor's live condition
preview. It has the same Zigbee cache available, but no BLE readings pass
through it, so it supplies a ``fallback_reader`` that fetches those from
InfluxDB. That path is only ever used while the editor is open, and the reader
is expected to do its own caching -- see
:func:`app.automation.state.cached_reader`.

Staleness
---------
There is no single correct timeout, because the devices report in
fundamentally different ways:

    polled numeric        Temperature, Humidity (read_interval_sec: 5)
                          -> stale after max(60, 10 x interval). A sensor that
                             has missed ten cycles is dead, not steady.

    latched discrete      contact, state (reported on change only)
                          -> no age limit. A window shut six hours ago is
                             still shut. Trust the availability topic instead.

    periodic telemetry    power, current (reported every few minutes)
                          -> stale after 30 minutes.

    slow-moving           battery, linkquality, device_temperature
                          -> no age limit.

A device entry in devices.json may override all of this with
``"max_age_sec": <seconds|null>``, and a single condition or trigger may
override it again with its own ``max_age_sec``.

Reads report *why* a value is unusable rather than just failing, so the engine
can log "skipped: Living Room - Temperature stale (14 min)" instead of silently
doing nothing, which is the worst failure mode a home automation can have.
"""

import logging
import threading
import time
from collections import namedtuple
from datetime import datetime

import pytz

from app.automation.schema import (
    BOOL_LABELS, DEFAULT_BOOL_LABELS, KIND_BOOL, KIND_EVENT, KIND_NUMBER,
    KIND_ONOFF, KIND_STRING, bool_labels, display_unit,
)

logger = logging.getLogger(__name__)

# BOOL_LABELS, DEFAULT_BOOL_LABELS and bool_labels are defined in schema.py and
# re-exported here deliberately: this is the module the UI asks about devices,
# so it should not have to know which half of the package owns value labels.
__all__ = [
    "OK", "STALE", "OFFLINE", "UNKNOWN", "Reading", "WorldState",
    "field_kind", "field_catalog", "default_max_age", "format_value",
    "cached_reader",
    "selectable_fields", "bool_labels", "BOOL_LABELS", "DEFAULT_BOOL_LABELS",
    "FIELD_NOTES",
]

# Value statuses, in order of increasing usability.
UNKNOWN = "unknown"      # never heard a value for this field
OFFLINE = "offline"      # device reported unreachable; last value not trusted
STALE = "stale"          # value is older than this field tolerates
OK = "ok"

Reading = namedtuple("Reading", "value timestamp status age")

# Sentinel so that ``max_age_sec=None`` ("never stale") is distinguishable from
# "caller did not express an opinion".
_DEFAULT = object()

# Unit strings in devices.json that denote a non-numeric value. Everything else
# ("C", "%", "W", "V", "A", "kWh", "mV", "lqi", "count", "12BitADC", ...) is a
# number, which is why the unit field doubles as a type annotation.
_UNIT_KINDS = {
    "bool": KIND_BOOL,
    "onoff": KIND_ONOFF,
    "event": KIND_EVENT,
    "string": KIND_STRING,
    "text": KIND_STRING,
}

# Fields that change so slowly that an age limit would only produce false alarms.
_SLOW_FIELDS = {
    "battery", "linkquality", "device_temperature", "voltage",
    "power_outage_count", "trigger_count", "energy",
}

# Numeric telemetry on a mains-powered device: reported periodically, not polled.
_MAINS_TELEMETRY_MAX_AGE = 30 * 60

# Floor for polled sensors, so a 1-second sensor does not get a 10-second limit.
_POLLED_MIN_MAX_AGE = 60
_POLLED_INTERVAL_FACTOR = 10

# Derived fields recorder.py computes and stores but devices.json does not list.
_DERIVED_TEMP_HUMIDITY = ("DewPoint", "AbsoluteHumidity")
_DERIVED_SWITCH = ("state_on",)

# The units of the derived fields, which devices.json cannot give since it does
# not list them. They make DewPoint a temperature and state_on a 0/1 series
# wherever units matter -- most of all in the plots that group by unit.
DERIVED_UNITS = {
    "DewPoint": "C",
    "AbsoluteHumidity": "g/m3",
    "state_on": "0/1",
}

# A note appended to a field's label where the name alone invites a wrong
# guess. state_on exists because "ON"/"OFF" is a string: InfluxDB cannot
# integrate it, so recorder.py stores a 1.0/0.0 twin and "how many hours was
# this plug on today" becomes an ordinary query. For an automation it is
# redundant -- state == "ON" says the same thing more plainly -- so the label
# says what it is rather than leaving two identical-looking choices.
FIELD_NOTES = {
    "state_on": "0/1 twin of state, for plotting",
}

# BOOL_LABELS / DEFAULT_BOOL_LABELS / bool_labels() are defined in schema.py
# and re-exported here, since this is the module the UI asks about devices.


# ---------------------------------------------------------------------- #
#  Device metadata derived from devices.json                             #
# ---------------------------------------------------------------------- #
def field_kind(unit):
    """Map a devices.json unit string to a value kind."""
    return _UNIT_KINDS.get(str(unit).strip().lower(), KIND_NUMBER)


def field_catalog(device_config):
    """
    Build ``{device_key: {field_name: kind}}`` for the whole installation.

    Includes the fields recorder.py derives but devices.json does not list, so
    an automation can condition on DewPoint or on a plug's numeric state_on
    twin exactly as it can on a raw reading.
    """
    catalog = {}
    for node, cfg in (device_config or {}).items():
        measurements = cfg.get("measurements") or {}
        fields = {name: field_kind(unit) for name, unit in measurements.items()}

        lowered = {name.lower() for name in measurements}
        if "temperature" in lowered and "humidity" in lowered:
            for derived in _DERIVED_TEMP_HUMIDITY:
                fields.setdefault(derived, KIND_NUMBER)
        if "state" in lowered:
            for derived in _DERIVED_SWITCH:
                fields.setdefault(derived, KIND_NUMBER)

        catalog[node] = fields
    return catalog


def field_unit(device_cfg, field):
    """
    The devices.json unit of a field, as written there ("C", "%RH", "mV"),
    including the derived fields'. "" if unknown.
    """
    measurements = (device_cfg or {}).get("measurements") or {}
    if field in measurements:
        return measurements[field]
    return DERIVED_UNITS.get(field, "")


def default_max_age(device_cfg, field, kind):
    """
    How old a value of this field may be before it stops being trusted.

    Returns:
        float | None: seconds, or None for "never stale" (latched values).
    """
    if device_cfg and "max_age_sec" in device_cfg:
        override = device_cfg["max_age_sec"]
        return None if override is None else float(override)

    interval = (device_cfg or {}).get("read_interval_sec")
    if interval and kind == KIND_NUMBER:
        return max(_POLLED_MIN_MAX_AGE, _POLLED_INTERVAL_FACTOR * float(interval))

    if kind != KIND_NUMBER:
        return None
    if str(field).lower() in _SLOW_FIELDS:
        return None
    if (device_cfg or {}).get("role") == "actuator":
        return _MAINS_TELEMETRY_MAX_AGE
    return None


def format_value(device_config, node, field, value):
    """Render a value the way the UI and the log should show it."""
    if value is None:
        return "—"
    cfg = (device_config or {}).get(node) or {}
    unit = field_unit(cfg, field)
    kind = field_kind(unit) if unit else None
    if isinstance(value, bool):
        return bool_labels(cfg, field)[value]
    if kind == KIND_NUMBER and isinstance(value, (int, float)):
        return f"{value:g} {display_unit(unit)}".strip()
    return str(value)


def selectable_fields(device_config, catalog=None, include_events=False):
    """
    The (device, field) pairs worth offering in the editor's first dropdown.

    Event fields (a remote's ``action``) are excluded: they are momentary, so
    they are never a meaningful *state* to test. Everything else is offered,
    sorted by device name then field name, with a ready-made label so the UI can
    put them straight into a searchable dropdown.
    """
    catalog = catalog if catalog is not None else field_catalog(device_config)
    out = []
    for node, fields in catalog.items():
        cfg = (device_config or {}).get(node) or {}
        measurements = cfg.get("measurements") or {}
        for field, kind in fields.items():
            if kind == KIND_EVENT and not include_events:
                continue
            label = f"{cfg.get('name', node)} · {field}"
            note = FIELD_NOTES.get(field)
            if note:
                label = f"{label}  ({note})"
            out.append({
                "device": node,
                "field": field,
                "kind": kind,
                "label": label,
                "role": cfg.get("role", "sensor"),
                # True for a field recorder.py computes rather than one the
                # device reports; devices.json does not list these.
                "derived": field not in measurements,
            })
    out.sort(key=lambda item: (item["label"].lower(), item["field"].lower()))
    return out


# ---------------------------------------------------------------------- #
#  The live cache                                                        #
# ---------------------------------------------------------------------- #
class WorldState:
    """
    Current value of every device field, with staleness accounting.

    Args:
        device_config (dict): the devices.json mapping (enabled devices).
        zigbee_client (ZigbeeClient): optional; when given, Zigbee devices are
            read from its cache in preference to the local one, because it is
            updated straight off the MQTT thread with no queue in between, and
            it alone knows about availability.
        timezone (str): IANA name used for every time-of-day decision.
        fallback_reader (callable): optional ``fn(node, field) -> (value,
            timestamp)`` consulted only when neither cache has the field. This
            is how the webservice reaches BLE values, which only exist in
            InfluxDB from its point of view. It must be cheap to call
            repeatedly; wrap it in :func:`cached_reader`.
    """

    def __init__(self, device_config, zigbee_client=None, timezone="Europe/Berlin",
                 fallback_reader=None):
        self.device_config = device_config or {}
        self.zigbee_client = zigbee_client
        self.fallback_reader = fallback_reader
        self.catalog = field_catalog(self.device_config)
        try:
            self.tz = pytz.timezone(timezone)
        except Exception:
            logger.error(f"Unknown timezone {timezone!r}; falling back to UTC")
            self.tz = pytz.utc

        self._values = {}        # node -> {field: value}
        self._times = {}         # node -> {field: unix time}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    #  Writing                                                           #
    # ------------------------------------------------------------------ #
    def update(self, node, data, timestamp=None):
        """
        Record one payload. Called from recorder.py's InfluxDB writer task.

        Only simple scalars are kept -- the engine can only compare those, and
        Zigbee2MQTT occasionally sends nested objects.
        """
        if not isinstance(data, dict):
            return
        now = time.time() if timestamp is None else timestamp
        with self._lock:
            values = self._values.setdefault(node, {})
            times = self._times.setdefault(node, {})
            for field, value in data.items():
                if isinstance(value, (int, float, bool, str)):
                    values[field] = value
                    times[field] = now

    # ------------------------------------------------------------------ #
    #  Reading                                                           #
    # ------------------------------------------------------------------ #
    def _raw(self, node, field):
        """
        Resolve one field to (value, timestamp) from the best available source.

        Zigbee first (fresher, no queue in between), then the local cache,
        which is also where the derived fields live. Field names are matched
        case-insensitively because BLE uses 'Temperature' and Zigbee 'battery'.
        """
        cfg = self.device_config.get(node) or {}
        if self.zigbee_client is not None and cfg.get("type") == "zigbee":
            state = self.zigbee_client.get_state(node)
            if state:
                hit = _get_ci(state, field)
                if hit is not None:
                    return hit[1], self.zigbee_client.get_state_time(node)

        with self._lock:
            values = dict(self._values.get(node, {}))
            times = dict(self._times.get(node, {}))
        hit = _get_ci(values, field)
        if hit is not None:
            canonical, value = hit
            return value, times.get(canonical)

        if self.fallback_reader is not None:
            try:
                return self.fallback_reader(node, field)
            except Exception as e:
                logger.debug(f"fallback reader failed for {node}.{field}: {e}")
        return None, None

    def max_age_for(self, node, field):
        cfg = self.device_config.get(node) or {}
        kind = (self.catalog.get(node) or {}).get(field)
        if kind is None:
            canonical, kind = _resolve_kind(self.catalog.get(node) or {}, field)
            field = canonical or field
        return default_max_age(cfg, field, kind or KIND_NUMBER)

    def read(self, node, field, max_age_sec=_DEFAULT):
        """
        Read one field.

        Args:
            max_age_sec: override the per-field default. ``None`` means "never
                stale"; omit the argument to use the default rules.

        Returns:
            Reading: ``(value, timestamp, status, age)``. ``status`` is one of
            ``OK``, ``STALE``, ``OFFLINE``, ``UNKNOWN``; ``value`` is the last
            known value even when the status is not OK, so the UI can show it
            greyed out rather than showing nothing.
        """
        if node not in self.device_config:
            return Reading(None, None, UNKNOWN, None)

        value, timestamp = self._raw(node, field)
        if value is None:
            return Reading(None, None, UNKNOWN, None)

        age = None if timestamp is None else max(0.0, time.time() - timestamp)

        cfg = self.device_config.get(node) or {}
        if self.zigbee_client is not None and cfg.get("type") == "zigbee":
            if self.zigbee_client.is_online(node) is False:
                return Reading(value, timestamp, OFFLINE, age)

        limit = self.max_age_for(node, field) if max_age_sec is _DEFAULT else max_age_sec
        if limit is not None and age is not None and age > float(limit):
            return Reading(value, timestamp, STALE, age)
        return Reading(value, timestamp, OK, age)

    def read_many(self, pairs):
        """Read a list of ``(device, field)`` pairs into a dict keyed by pair."""
        return {(node, field): self.read(node, field) for node, field in pairs}

    # ------------------------------------------------------------------ #
    #  Clock                                                             #
    # ------------------------------------------------------------------ #
    def now(self):
        """Current local time, as an aware datetime in the configured zone."""
        return datetime.now(self.tz)

    def localize(self, naive_dt):
        """Attach the configured zone to a naive datetime, DST-correctly."""
        return self.tz.localize(naive_dt)

    def describe(self, node, field, reading=None):
        """
        '21.4 °C (3s ago)' / 'closed (contact = true, 3s ago)' / 'no value yet'.

        A boolean is shown with its raw value as well as its label, because a
        label like "closed" is only a convention about which way the sensor is
        mounted (see :func:`bool_labels`). Printing both means the polarity can
        be checked by opening the window and reading this line, rather than
        inferred from a trigger that fires at the wrong moment.
        """
        reading = self.read(node, field) if reading is None else reading
        if reading.status == UNKNOWN:
            return "no value yet"
        shown = format_value(self.device_config, node, field, reading.value)
        raw = (f"{field} = {str(reading.value).lower()}"
               if isinstance(reading.value, bool) else "")
        age = _age_phrase(reading.age)

        if reading.status == OK:
            return f"{shown} ({raw}, {age})" if raw else f"{shown} ({age})"
        suffix = f" ({raw})" if raw else ""
        if reading.status == OFFLINE:
            return f"{shown}{suffix} — device offline (last seen {age})"
        return f"{shown}{suffix} — stale, last seen {age}"


def cached_reader(reader, ttl=2.0):
    """
    Wrap a slow value reader in a short time-to-live cache.

    The editor's preview asks for the same ``(device, field)`` every few
    seconds, and the automations list may ask for several at once. Without a
    cache that is one database query per question; with a two-second TTL it is
    one per field per poll, which is well inside the freshness the preview
    needs (the underlying sensors report every five seconds anyway).

    Args:
        reader (callable): ``fn(node, field) -> (value, timestamp)``.
        ttl (float): seconds to reuse an answer, including a miss -- a device
            with no data should not be queried on every single poll either.
    """
    cache = {}
    lock = threading.Lock()

    def read(node, field):
        key = (node, field)
        now = time.time()
        with lock:
            hit = cache.get(key)
            if hit is not None and (now - hit[0]) < ttl:
                return hit[1]
        value = reader(node, field)
        with lock:
            cache[key] = (now, value)
        return value

    return read


def _get_ci(mapping, field):
    """Case-insensitive dict lookup. Returns (canonical_key, value) or None."""
    if field in mapping:
        return field, mapping[field]
    lowered = str(field).lower()
    for key, value in mapping.items():
        if key.lower() == lowered:
            return key, value
    return None


def _resolve_kind(fields, field):
    hit = _get_ci(fields, field)
    if hit is None:
        return None, None
    return hit[0], hit[1]


def _age_phrase(age):
    if age is None:
        return "unknown age"
    if age < 90:
        return f"{int(age)}s ago"
    if age < 5400:
        return f"{int(age // 60)}m ago"
    return f"{age / 3600:.1f}h ago"
