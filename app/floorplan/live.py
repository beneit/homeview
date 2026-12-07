"""
Turning a validated floorplan config plus a :class:`~app.automation.state.WorldState`
into the payload ``/api/floorplan`` serves.

This is where device *meaning* is applied, and it is deliberately on the server
side of the wire. The renderer receives ``"state": "open"`` and draws an open
window; it never receives ``contact: true`` and a rule for interpreting it.
Three reasons:

**Polarity lives in devices.json and nowhere else.** Which boolean a contact
sensor reports for an open window depends on the device and on which way round
its magnet was mounted. That is recorded once, in ``value_labels``, and read
here through :func:`app.automation.schema.bool_labels` -- the same function the
automations editor and the engine use. A copy of that rule in JavaScript would
be a second place to get it wrong, and the wrong copy is never the one you
think to check.

**Staleness is already decided.** ``WorldState`` knows the per-field rules from
``devices.json`` and the Zigbee availability topic. Re-deriving "is this fresh"
in the browser from a timestamp would mean re-deriving those rules too.

**Units come from devices.json.** The config never repeats them, so the
payload carries them.

The payload is sent whole on every poll -- geometry and values together. The
renderer rebuilds its overlay only when ``config_version`` changes and
otherwise updates values in place, so the repetition costs a few hundred bytes
and buys a client with no notion of partial updates.
"""

import logging
import os

from app.automation.schema import bool_labels, coerce_onoff, display_unit
from app.automation.state import OFFLINE, OK, UNKNOWN, field_unit
from app.floorplan import schema

logger = logging.getLogger(__name__)

# Labels that mean an opening is open. A device may spell its own labels
# however it likes in value_labels; these are the spellings recognised as
# "this one is the open state".
_OPEN_WORDS = {"open", "opened", "offen", "auf", "geoeffnet", "geöffnet"}

# Switch states as the renderer understands them.
SWITCH_ON = "on"
SWITCH_OFF = "off"
SWITCH_UNKNOWN = "unknown"
SWITCH_OFFLINE = "offline"


# ---------------------------------------------------------------------- #
#  One bound value                                                       #
# ---------------------------------------------------------------------- #
def _reading(world, node, field, extra_max_age=None):
    """
    Read one field, optionally tightened by a per-element age bound.

    ``extra_max_age`` *narrows*; it never widens. A device that devices.json
    says goes stale after 60 s still goes stale after 60 s even if the element
    asks for 300, because the device's own rule is the one that knows how often
    it reports. A value of 0 or None means "no extra bound".
    """
    limit = world.max_age_for(node, field)
    if extra_max_age:
        limit = float(extra_max_age) if limit is None else min(limit, float(extra_max_age))
    return world.read(node, field, max_age_sec=limit)


def _value_block(world, device_config, bind, extra_max_age=None):
    """``{value, unit, status, age}`` for one ``{node, field}`` binding."""
    node, field = bind["node"], bind["field"]
    reading = _reading(world, node, field, extra_max_age)
    cfg = (device_config or {}).get(node) or {}
    unit = field_unit(cfg, field)
    return {
        "node": node,
        "field": field,
        "value": reading.value,
        "unit": display_unit(unit),
        "status": reading.status,
        "age": None if reading.age is None else round(reading.age, 1),
    }


# ---------------------------------------------------------------------- #
#  Opening state                                                         #
# ---------------------------------------------------------------------- #
def open_boolean(device_cfg, field):
    """
    Which boolean value of ``field`` means the opening is open.

    Resolved from the device's ``value_labels`` (or its ``device_class``
    default) rather than assumed, because the convention is only a convention:
    Zigbee2MQTT reports ``contact: true`` when the magnet is near, which is
    *usually* a shut window, but depends entirely on where the magnet was
    mounted.
    """
    labels = bool_labels(device_cfg, field)
    for value in (True, False):
        if str(labels.get(value, "")).strip().lower() in _OPEN_WORDS:
            return value
    # No label names the open state. Fall back to the Zigbee2MQTT convention,
    # which is also what BOOL_LABELS encodes for a contact-class device.
    return False


def opening_state(world, device_config, bind):
    """
    One of the four states a window or door is drawn in.

    Returns:
        tuple: ``(state, age_or_None)``.

    ``unsensored`` and ``unknown`` are different on purpose. Most doors have no
    sensor and should read as *correct* -- that is simply what a floorplan
    looks like. ``unknown`` means a sensor that should be answering is not, and
    should read as *wrong*. Collapsing the two would make a dead battery
    indistinguishable from a door nobody ever instrumented, which is the one
    thing this view exists to make visible.
    """
    if not bind:
        return schema.STATE_UNSENSORED, None

    node, field = bind["node"], bind["field"]
    reading = _reading(world, node, field)
    if reading.status != OK or not isinstance(reading.value, bool):
        # Includes OFFLINE and STALE: a sensor exists, but nothing it says can
        # be trusted right now.
        age = None if reading.age is None else round(reading.age, 1)
        return schema.STATE_UNKNOWN, age

    cfg = (device_config or {}).get(node) or {}
    is_open = reading.value == open_boolean(cfg, field)
    age = None if reading.age is None else round(reading.age, 1)
    return (schema.STATE_OPEN if is_open else schema.STATE_CLOSED), age


def switch_state(world, device_config, bind):
    """``on`` / ``off`` / ``offline`` / ``unknown`` for a plug."""
    if not bind:
        return SWITCH_UNKNOWN, None
    reading = _reading(world, bind["node"], bind["field"])
    age = None if reading.age is None else round(reading.age, 1)
    if reading.status == UNKNOWN:
        return SWITCH_UNKNOWN, age
    if reading.status == OFFLINE:
        return SWITCH_OFFLINE, age
    normalised = coerce_onoff(reading.value)
    if normalised is None:
        return SWITCH_UNKNOWN, age
    return (SWITCH_ON if normalised == 1 else SWITCH_OFF), age


# ---------------------------------------------------------------------- #
#  The whole payload                                                     #
# ---------------------------------------------------------------------- #
def _device_name(device_config, bind, fallback=None):
    if not bind:
        return fallback
    cfg = (device_config or {}).get(bind["node"]) or {}
    return cfg.get("name", bind["node"])


def _climate_label(device_config, element):
    if element.get("label"):
        return element["label"]
    bound = element.get("bind") or {}
    for slot in schema.CLIMATE_SLOTS:
        if bound.get(slot):
            return _device_name(device_config, bound[slot])
    return None


LIGHT_FIELDS = ("brightness", "color_mode", "color_temp", "hue", "saturation")


def common_capabilities(devices, nodes):
    """What every bulb of a lamp can do: the fields all of them take, with
    the narrowest range."""
    common = None
    for node in nodes:
        device = devices.get(node) if devices is not None else None
        caps = device.capabilities() if device is not None else {}
        if common is None:
            common = {k: dict(v) for k, v in caps.items()}
            continue
        for key in list(common):
            if key not in caps:
                del common[key]
                continue
            spec = common[key]
            if "min" in spec and "min" in caps[key]:
                spec["min"] = max(spec["min"], caps[key]["min"])
            if "max" in spec and "max" in caps[key]:
                spec["max"] = min(spec["max"], caps[key]["max"])
    return common or {}


def light_state(devices, nodes):
    """
    A lamp of one or more bulbs: ``(state, light, per_node)``. On when any
    bulb is on; offline when all are unreachable; ``light`` is what the first
    bulb that is on shows (else the first that reports anything).
    """
    per_node, shown, on_any, offline_all, unknown_any = {}, None, False, True, False
    for node in nodes:
        live = devices.live(node) if devices is not None else None
        record = (live or {}).get("record") or {}
        if live is not None and live.get("online") is False:
            per_node[node] = SWITCH_OFFLINE
            continue
        offline_all = False
        on = coerce_onoff(record.get("state_on"))
        if live is None or on is None:
            per_node[node] = SWITCH_UNKNOWN
            unknown_any = True
            continue
        per_node[node] = SWITCH_ON if on == 1 else SWITCH_OFF
        values = {k: record[k] for k in LIGHT_FIELDS if record.get(k) is not None}
        if on == 1 and not on_any:
            shown, on_any = values, True
        elif shown is None:
            shown = values
    if on_any:
        state = SWITCH_ON
    elif nodes and offline_all:
        state = SWITCH_OFFLINE
    elif unknown_any:
        state = SWITCH_UNKNOWN
    else:
        state = SWITCH_OFF
    return state, shown or {}, per_node


def element_payload(element, world, device_config, devices=None, mode_store=None):
    """
    One element, geometry and live state together.

    Geometry is copied through unchanged -- the validator has already filled in
    every default -- and the live part is appended. The renderer tells the two
    apart by what it does with them, not by where they sit in the object.
    """
    out = dict(element)
    kind = element["kind"]

    if kind == schema.KIND_CLIMATE:
        bound = element.get("bind") or {}
        limit = element.get("stale_after_sec")
        out["values"] = {
            slot: _value_block(world, device_config, bind, limit)
            for slot, bind in bound.items()
        }
        out["label"] = _climate_label(device_config, element)

    elif kind in schema.OPENING_KINDS:
        state, age = opening_state(world, device_config, element.get("bind"))
        out["state"] = state
        out["age"] = age
        out["label"] = element.get("label") or _device_name(
            device_config, element.get("bind"))

    elif kind == schema.KIND_SWITCH:
        state, age = switch_state(world, device_config, element.get("bind"))
        out["state"] = state
        out["age"] = age
        out["label"] = element.get("label") or _device_name(
            device_config, element.get("bind"))

    elif kind == schema.KIND_LIGHT:
        nodes = element["bind"]["nodes"]
        state, light, per_node = light_state(devices, nodes)
        out["state"] = state
        out["light"] = light
        out["nodes"] = per_node
        out["capabilities"] = common_capabilities(devices, nodes)
        out["label"] = element.get("label") or _device_name(
            device_config, {"node": nodes[0]})

    elif kind == schema.KIND_MODES:
        group = mode_store.group(element["group"]) if mode_store is not None else None
        if group is None:
            out.update(state="unknown", mode=None, modes=[], label=element.get("label"))
        else:
            from app.modes.core import group_state
            st = group_state(group, mode_store.live_of)
            out.update(state=st["status"], mode=st["mode"],
                       modes=[{"id": m["id"], "name": m["name"]} for m in group["modes"]],
                       label=element.get("label") or group["name"])

    return out


def backdrop_payload(backdrop, assets_dir="static/widgets"):
    """
    The backdrop block, with the source turned into a URL the browser can use.

    The ``?v=<mtime>`` buster is why re-exporting the drawing does not need a
    hard refresh: the file name never changes, so without it the browser would
    keep serving the cached copy of a floorplan you have just redrawn.

    The URL is relative to the floorplan widget's page, because the drawing is
    always served next to it: ``/widgets/`` on the Pi, a sub-path on GitHub
    Pages for the demo. An absolute ``/widgets/...`` would break the second.
    ``assets_dir`` is the folder the drawing is read from for the buster:
    ``static/widgets`` live, ``demo/assets`` in the demo export.
    """
    out = dict(backdrop)
    src = backdrop.get("src", "")
    version = ""
    try:
        version = str(os.stat(os.path.join(assets_dir, src)).st_mtime_ns)
    except OSError:
        logger.warning(f"floorplan backdrop {src!r} not found under {assets_dir}/")
    out["url"] = src + (f"?v={version}" if version else "")
    return out


def payload(config, world, device_config, config_version, load_errors=(),
            assets_dir="static/widgets", devices=None, mode_store=None):
    """
    The complete ``/api/floorplan`` document. ``devices`` and ``mode_store``
    are needed for ``light`` and ``modes`` elements.
    """
    load_errors = list(load_errors)
    if mode_store is not None:
        mode_store.reload_if_changed()
        file_errors = mode_store.errors
        # A broken file is the cause; "no group X" would point at the floorplan.
        load_errors.extend(f"config/modes.json: {e}" for e in file_errors)
        known = {g["id"] for g in mode_store.snapshot()}
        for element in config["elements"]:
            if element["kind"] == schema.KIND_MODES and element["group"] not in known \
                    and not file_errors:
                load_errors.append(f"element {element['id']!r}: there is no group "
                                   f"{element['group']!r} in config/modes.json")
        # A renamed mode changes the buttons, so it must rebuild the overlay.
        config_version = f"{config_version}|{mode_store.config_version()}"
    return {
        "config_version": config_version,
        "viewbox": config["viewbox"],
        "backdrop": backdrop_payload(config["backdrop"], assets_dir),
        "defaults": config["defaults"],
        "color_scale": config.get("color_scale") or {},
        "load_errors": list(load_errors),
        "elements": [element_payload(e, world, device_config, devices, mode_store)
                     for e in config["elements"]],
    }
