"""
The floorplan document: validation and normalisation.

Pure -- no I/O, no clock, no devices. Everything it needs about the
installation arrives as ``device_config`` (devices.json, already filtered to
enabled devices) and a *catalog* (see
:func:`app.automation.state.field_catalog`), exactly as
:mod:`app.automation.schema` does.

Document format (config/floorplan.json)::

    {
      "version": 1,
      "viewbox": [0, 0, 901, 641],
      "backdrop": {"src": "floorplan.svg", "scale": 100, "offset": [-282, 28]},
      "defaults": {"wall": 16, "opening_fill": "#efe9df",
                   "stale_after_sec": 300},
      "elements": [
        {"kind": "climate", "at": [448, 188],
         "bind": {"temperature": {"node": "nRF52_3", "field": "Temperature"},
                  "humidity":    {"node": "nRF52_3", "field": "Humidity"}}},
        {"kind": "window", "at": [118, 18], "angle": 0, "length": 110,
         "bind": {"node": "aqara_door_2", "field": "contact"}},
        {"kind": "door", "at": [198, 443], "angle": 90, "length": 80,
         "hinge": "left", "swing": "in"},
        {"kind": "switch", "at": [458, 68], "bind": {"node": "plug_1"}},
        {"kind": "light", "at": [860, 80], "bind": {"nodes": ["bulb_1", "bulb_2"]}},
        {"kind": "modes", "at": [800, 120], "group": "corner"},
        {"kind": "label", "at": [168, 55], "text": "Kitchen"}
      ]
    }

Shape decisions worth recording, because each one is a thing this module
refuses to do:

**Coordinates are centimetres, and the drawing is fitted to them.** Not the
other way round. ``viewbox`` is authoritative; ``backdrop.scale`` and
``backdrop.offset`` place the export inside it. An element's position
therefore never depends on the units the drawing tool happened to emit, and
re-exporting in a different frame is a two-number fix rather than a re-place
of every element.

**``climate`` binds two independent variables, not a device.** Each slot is
its own ``{node, field}`` and either may be omitted. Usually both come from
one BLE sensor; nothing requires it, and a temperature-only badge is valid.

**Nothing here records which boolean means "open".** That is a property of the
sensor and its mounting, recorded once in ``devices.json`` under
``value_labels``, and resolved by :mod:`app.floorplan.store`. Repeating it
here would reintroduce precisely the bug the automations work took care to
avoid -- and the duplicate is never the copy you think to check.

**``angle`` is stated, never inferred.** Snapping an opening to the nearest
wall would mean parsing the backdrop's geometry, which is the coupling this
whole design exists to avoid: a re-export would then quietly re-snap windows.

**A bad element is dropped; the file is not.** One mistyped device key costs
you one badge and a banner, not the dashboard.
"""

import re

from app.automation.schema import KIND_BOOL, KIND_NUMBER, KIND_ONOFF, KIND_STRING

DOCUMENT_VERSION = 1

KIND_CLIMATE = "climate"
KIND_WINDOW = "window"
KIND_DOOR = "door"
KIND_SWITCH = "switch"
KIND_LABEL = "label"
KIND_LIGHT = "light"     # one lamp: one or more bulbs switched and set together
KIND_MODES = "modes"     # the buttons of a group's modes (config/modes.json)

ELEMENT_KINDS = (KIND_CLIMATE, KIND_WINDOW, KIND_DOOR, KIND_SWITCH, KIND_LABEL,
                 KIND_LIGHT, KIND_MODES)
OPENING_KINDS = (KIND_WINDOW, KIND_DOOR)

# Slots a climate badge can fill. Both optional, at least one required.
CLIMATE_SLOTS = ("temperature", "humidity")

HINGES = ("left", "right")
SWINGS = ("in", "out")
ANCHORS = ("start", "middle", "end")
SWITCH_ICONS = ("plug", "lamp", "led", "tv", "fan", "heater")
SWITCH_COMMANDS = ("toggle", "on", "off")
MODES_LAYOUTS = ("column", "row")
_GROUP_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")

# Opening states. Four, not three: see manual/FLOORPLAN.md section 5.
STATE_CLOSED = "closed"
STATE_OPEN = "open"
STATE_UNSENSORED = "unsensored"
STATE_UNKNOWN = "unknown"

DEFAULT_WALL = 16.0              # cm; a typical interior wall
# The two colours the renderer cannot know, because both live in the drawing:
# what shows through a wall it has cut open (the floor) and what closes the cut
# (the wall itself). Neither is a theme colour and neither can be derived
# without reading the backdrop's geometry, which this design refuses to do, so
# both are configuration. These defaults are only a starting point.
DEFAULT_OPENING_FILL = "#efe9df"  # pale floor
DEFAULT_WALL_STROKE = "#535e51"   # dark olive wall
DEFAULT_STALE_AFTER = 300.0      # s; an upper bound on top of per-device rules
DEFAULT_LABEL_SIZE = 18.0        # cm
DEFAULT_SWITCH_FIELD = "state_on"

# An opening narrower than this is a mistake, not a configuration: the jamb
# caps alone would be wider than the hole.
MIN_OPENING_LENGTH = 10.0

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_COLOR_RE = re.compile(r"^(#[0-9A-Fa-f]{3,8}|[a-zA-Z]+|rgba?\([^()]*\))$")
_SAFE_SRC_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class _Errors:
    """Accumulator, so one pass reports every problem instead of the first."""

    def __init__(self, prefix=""):
        self.prefix = prefix
        self.messages = []

    def add(self, message):
        self.messages.append(f"{self.prefix}{message}" if self.prefix else message)

    @property
    def ok(self):
        return not self.messages


def is_number(value):
    """True for real numbers. Booleans are excluded -- bool subclasses int."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ---------------------------------------------------------------------- #
#  Small field validators                                                #
# ---------------------------------------------------------------------- #
def _number(errs, obj, key, default=None, minimum=None, maximum=None,
            required=False):
    if key not in obj or obj[key] is None:
        if required:
            errs.add(f'"{key}" is required')
        return default
    value = obj[key]
    if not is_number(value):
        errs.add(f'"{key}" must be a number, got {value!r}')
        return default
    value = float(value)
    if minimum is not None and value < minimum:
        errs.add(f'"{key}" must be >= {minimum:g}, got {value:g}')
        return default
    if maximum is not None and value > maximum:
        errs.add(f'"{key}" must be <= {maximum:g}, got {value:g}')
        return default
    return value


def _choice(errs, obj, key, options, default):
    value = obj.get(key, default)
    if value is None:
        return default
    text = str(value).strip().lower()
    if text not in options:
        errs.add(f'"{key}" must be one of {", ".join(options)}, got {value!r}')
        return default
    return text


def _colour(errs, obj, key, default):
    """A CSS colour, loosely checked. The point is to catch a typo'd key."""
    if key not in obj or obj[key] is None:
        return default
    value = obj[key]
    if not isinstance(value, str) or not _COLOR_RE.match(value.strip()):
        errs.add(f'"{key}" must be a CSS colour, got {value!r}')
        return default
    return value.strip()


def _point(errs, obj, key, required=True):
    """``[x, y]`` in centimetres."""
    value = obj.get(key)
    if value is None:
        if required:
            errs.add(f'"{key}" is required')
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        errs.add(f'"{key}" must be [x, y], got {value!r}')
        return None
    if not all(is_number(c) for c in value):
        errs.add(f'"{key}" coordinates must be numbers, got {value!r}')
        return None
    return [float(value[0]), float(value[1])]


# ---------------------------------------------------------------------- #
#  Bindings                                                              #
# ---------------------------------------------------------------------- #
def _resolve_field(catalog, node, field):
    """
    Case-insensitive field lookup, as everywhere else in this project.

    Returns:
        tuple: ``(canonical_name, kind)``, or ``(None, None)``. BLE reports
        ``Temperature`` and Zigbee ``battery``, so the config may be written
        either way round without it mattering.
    """
    fields = (catalog or {}).get(node) or {}
    if field in fields:
        return field, fields[field]
    lowered = str(field).lower()
    for name, kind in fields.items():
        if name.lower() == lowered:
            return name, kind
    return None, None


def _validate_bind(errs, spec, device_config, catalog, what,
                   default_field=None, kinds=None, roles=None):
    """
    Check one ``{"node": ..., "field": ...}`` reference.

    Args:
        default_field (str): used when the spec omits ``field``. A switch is
            always about ``state``, so making it say so is noise.
        kinds (tuple): acceptable value kinds, or None for any.
        roles (tuple): acceptable devices.json roles, or None for any.

    Returns:
        dict | None: ``{"node": ..., "field": <canonical>}``.
    """
    if not isinstance(spec, dict):
        errs.add(f"{what} must be an object with a \"node\", got {spec!r}")
        return None

    node = spec.get("node")
    if not isinstance(node, str) or not node:
        errs.add(f"{what} needs a \"node\"")
        return None
    cfg = (device_config or {}).get(node)
    if cfg is None:
        errs.add(f"{what} references unknown or disabled device {node!r}")
        return None
    if roles and cfg.get("role", "sensor") not in roles:
        errs.add(f"{what}: device {node!r} has role "
                 f"{cfg.get('role', 'sensor')!r}, expected one of "
                 f"{', '.join(roles)}")
        return None

    field = spec.get("field", default_field)
    if not isinstance(field, str) or not field:
        errs.add(f"{what} needs a \"field\"")
        return None
    canonical, kind = _resolve_field(catalog, node, field)
    if canonical is None:
        known = ", ".join(sorted((catalog or {}).get(node) or {})) or "none"
        errs.add(f"{what}: device {node!r} does not report {field!r} "
                 f"(it has: {known})")
        return None
    if kinds and kind not in kinds:
        errs.add(f"{what}: {node}.{canonical} is a {kind} field, expected "
                 f"{' or '.join(kinds)}")
        return None
    return {"node": node, "field": canonical}


# ---------------------------------------------------------------------- #
#  Elements                                                              #
# ---------------------------------------------------------------------- #
def _auto_id(kind, at, index):
    x, y = (int(round(at[0])), int(round(at[1]))) if at else (0, 0)
    return f"{kind}_{x}_{y}" if at else f"{kind}_{index}"


def validate_element(obj, device_config=None, catalog=None, viewbox=None,
                     defaults=None, index=0):
    """
    Validate and normalise one element.

    Returns:
        tuple: ``(element_or_None, [error_strings])``. The returned element has
        every optional key filled in from ``defaults``, so the renderer and the
        API never have to repeat the fallback logic.
    """
    errs = _Errors(f"element #{index + 1}: ")
    defaults = defaults or {}

    if not isinstance(obj, dict):
        errs.add(f"must be an object, got {obj!r}")
        return None, errs.messages

    kind = str(obj.get("kind", "")).strip().lower()
    if kind not in ELEMENT_KINDS:
        errs.add(f'unknown "kind" {obj.get("kind")!r} '
                 f'(known: {", ".join(ELEMENT_KINDS)})')
        return None, errs.messages
    errs.prefix = f"element #{index + 1} ({kind}): "

    at = _point(errs, obj, "at")
    if at is not None and viewbox:
        min_x, min_y, width, height = viewbox
        if not (min_x <= at[0] <= min_x + width and
                min_y <= at[1] <= min_y + height):
            errs.add(f'"at" {at} is outside the viewbox '
                     f'[{min_x:g}, {min_y:g}, {width:g}, {height:g}]')

    element_id = obj.get("id")
    if element_id is None:
        element_id = _auto_id(kind, at, index)
    elif not isinstance(element_id, str) or not _ID_RE.match(element_id):
        errs.add(f'"id" must be 1-64 characters of [A-Za-z0-9_.:-], '
                 f'got {element_id!r}')
        element_id = _auto_id(kind, at, index)

    out = {"id": element_id, "kind": kind, "at": at}

    if kind == KIND_CLIMATE:
        _climate(errs, obj, out, device_config, catalog, defaults)
    elif kind in OPENING_KINDS:
        _opening(errs, obj, out, device_config, catalog, defaults, kind)
    elif kind == KIND_SWITCH:
        _switch(errs, obj, out, device_config, catalog)
    elif kind == KIND_LABEL:
        _label(errs, obj, out)
    elif kind == KIND_LIGHT:
        _light(errs, obj, out, device_config)
    elif kind == KIND_MODES:
        _modes(errs, obj, out)

    if not errs.ok:
        return None, errs.messages
    return out, []


def _climate(errs, obj, out, device_config, catalog, defaults):
    bind = obj.get("bind")
    if not isinstance(bind, dict):
        errs.add('"bind" must be an object with "temperature" and/or "humidity"')
        return

    bound, offered = {}, 0
    for slot in CLIMATE_SLOTS:
        spec = bind.get(slot)
        if spec is None:
            continue
        offered += 1
        resolved = _validate_bind(errs, spec, device_config, catalog,
                                  f'"bind.{slot}"', kinds=(KIND_NUMBER,))
        if resolved:
            bound[slot] = resolved
    unknown = set(bind) - set(CLIMATE_SLOTS)
    if unknown:
        errs.add(f'"bind" has unknown slot(s) {", ".join(sorted(unknown))}; '
                 f'only {" and ".join(CLIMATE_SLOTS)} are drawn')
    if not offered:
        # Only complain about an empty binding when none was attempted; a slot
        # that was offered and rejected has already said why, and repeating it
        # here describes one mistake twice.
        errs.add('"bind" must fill at least one of '
                 f'{" or ".join(CLIMATE_SLOTS)}')

    out["bind"] = bound
    out["label"] = _text_or_none(errs, obj, "label")
    out["stale_after_sec"] = _number(
        errs, obj, "stale_after_sec",
        default=defaults.get("stale_after_sec", DEFAULT_STALE_AFTER),
        minimum=0)


def _opening(errs, obj, out, device_config, catalog, defaults, kind):
    out["angle"] = _number(errs, obj, "angle", default=0.0, required=True)
    out["length"] = _number(errs, obj, "length", required=True,
                            minimum=MIN_OPENING_LENGTH)
    out["wall"] = _number(errs, obj, "wall",
                          default=defaults.get("wall", DEFAULT_WALL),
                          minimum=1)
    out["opening_fill"] = _colour(
        errs, obj, "opening_fill",
        defaults.get("opening_fill", DEFAULT_OPENING_FILL))
    out["wall_stroke"] = _colour(
        errs, obj, "wall_stroke",
        defaults.get("wall_stroke", DEFAULT_WALL_STROKE))

    if kind == KIND_DOOR:
        out["hinge"] = _choice(errs, obj, "hinge", HINGES, "left")
        out["swing"] = _choice(errs, obj, "swing", SWINGS, "in")

    out["label"] = _text_or_none(errs, obj, "label")

    bind = obj.get("bind")
    if bind is None:
        # Not an error, and not a lesser configuration: most doors have no
        # sensor and are drawn as the plain architectural symbol.
        out["bind"] = None
        return
    out["bind"] = _validate_bind(errs, bind, device_config, catalog, '"bind"',
                                 kinds=(KIND_BOOL,))


def _switch(errs, obj, out, device_config, catalog):
    bind = obj.get("bind")
    out["bind"] = _validate_bind(
        errs, bind, device_config, catalog, '"bind"',
        default_field=DEFAULT_SWITCH_FIELD,
        kinds=(KIND_ONOFF, KIND_BOOL, KIND_STRING),
        roles=("actuator",))
    out["icon"] = _choice(errs, obj, "icon", SWITCH_ICONS, "plug")
    out["command"] = _choice(errs, obj, "command", SWITCH_COMMANDS, "toggle")
    out["label"] = _text_or_none(errs, obj, "label")


def _light(errs, obj, out, device_config):
    """
    ``"bind": {"nodes": ["bulb_1", "bulb_2"]}`` (or ``{"node": "bulb_1"}``):
    the bulbs of one lamp. No field: a light is its whole state.
    """
    bind = obj.get("bind")
    if not isinstance(bind, dict):
        errs.add('"bind" must be an object with "nodes" (or "node")')
        return
    nodes = bind.get("nodes", [bind["node"]] if "node" in bind else None)
    if isinstance(nodes, str):
        nodes = [nodes]
    if not isinstance(nodes, list) or not nodes or \
            not all(isinstance(n, str) and n for n in nodes):
        errs.add('"bind.nodes" must be a non-empty list of device keys')
        return
    for node in nodes:
        cfg = (device_config or {}).get(node) if device_config is not None else {}
        if cfg is None:
            errs.add(f'"bind" references unknown or disabled device {node!r}')
        elif device_config is not None and (cfg.get("role") != "actuator"
                                             or cfg.get("device_class") != "light"):
            errs.add(f'"bind": {node!r} is not a light (role actuator, '
                     f'device_class light)')
    out["bind"] = {"nodes": list(dict.fromkeys(nodes))}
    out["label"] = _text_or_none(errs, obj, "label")


def _modes(errs, obj, out):
    """``"group": "corner"``: a group of config/modes.json. Whether it exists
    is checked with the live payload, where the modes are known."""
    group = obj.get("group")
    if not isinstance(group, str) or not _GROUP_ID_RE.match(group):
        errs.add(f'"group" must be a group id from config/modes.json, got {group!r}')
        group = None
    out["group"] = group
    out["layout"] = _choice(errs, obj, "layout", MODES_LAYOUTS, "column")
    out["label"] = _text_or_none(errs, obj, "label")


def _label(errs, obj, out):
    text = obj.get("text")
    if not isinstance(text, str) or not text.strip():
        errs.add('"text" is required and must be a non-empty string')
        text = ""
    out["text"] = text
    out["size"] = _number(errs, obj, "size", default=DEFAULT_LABEL_SIZE,
                          minimum=1)
    out["anchor"] = _choice(errs, obj, "anchor", ANCHORS, "middle")


def _text_or_none(errs, obj, key):
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        errs.add(f'"{key}" must be a string, got {value!r}')
        return None
    return value


# ---------------------------------------------------------------------- #
#  Document                                                              #
# ---------------------------------------------------------------------- #
def _viewbox(errs, data):
    value = data.get("viewbox")
    if value is None:
        errs.add('"viewbox" is required: [min_x, min_y, width, height] in cm')
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        errs.add(f'"viewbox" must be [min_x, min_y, width, height], got {value!r}')
        return None
    if not all(is_number(v) for v in value):
        errs.add(f'"viewbox" entries must be numbers, got {value!r}')
        return None
    box = [float(v) for v in value]
    if box[2] <= 0 or box[3] <= 0:
        errs.add(f'"viewbox" width and height must be positive, got '
                 f'{box[2]:g} x {box[3]:g}')
        return None
    return box


def _backdrop(errs, data):
    value = data.get("backdrop")
    if not isinstance(value, dict):
        errs.add('"backdrop" must be an object with "src", "scale" and "offset"')
        return None

    src = value.get("src")
    if not isinstance(src, str) or not _SAFE_SRC_RE.match(src):
        # A bare filename, because it is resolved next to the floorplan widget and handed
        # straight to the browser. Anything with a slash in it would let the
        # config point the renderer somewhere it has no business fetching from.
        errs.add('"backdrop.src" must be a plain file name inside static/widgets/, '
                 f'got {src!r}')
        return None

    scale = _number(errs, value, "scale", default=1.0)
    if scale is not None and scale == 0:
        errs.add('"backdrop.scale" must not be zero')
        scale = 1.0
    offset = _point(errs, value, "offset", required=False) or [0.0, 0.0]
    return {"src": src, "scale": scale, "offset": offset}


def _color_scale(errs, data):
    """
    Optional ``{slot: [{max, color}, ...]}``, in the shape the overview widget
    used. Stops are tried in order and the first whose ``max`` the value does
    not exceed wins, so a ``null`` max is the open-ended last one.

    The ascending check is the point of validating this at all: an out-of-order
    stop does not fail, it quietly shadows every stop after it, and the result
    is a colour that is merely wrong rather than visibly broken.
    """
    raw = data.get("color_scale")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        errs.add('"color_scale" must be an object keyed by '
                 f'{" or ".join(CLIMATE_SLOTS)}')
        return {}

    out = {}
    for slot, stops in raw.items():
        where = f'"color_scale.{slot}"'
        if slot not in CLIMATE_SLOTS:
            errs.add(f'{where}: unknown slot; only {" and ".join(CLIMATE_SLOTS)} '
                     f'are coloured')
            continue
        if not isinstance(stops, list) or not stops:
            errs.add(f"{where} must be a non-empty list of stops")
            continue

        cleaned, previous, seen_open_end = [], None, False
        for i, stop in enumerate(stops):
            at = f"{where} stop #{i + 1}"
            if not isinstance(stop, dict):
                errs.add(f"{at} must be an object with \"max\" and \"color\"")
                continue
            colour = _colour(errs, stop, "color", None)
            if colour is None:
                errs.add(f"{at} needs a \"color\"")
                continue
            top = stop.get("max")
            if top is not None and not is_number(top):
                errs.add(f"{at}: \"max\" must be a number or null, got {top!r}")
                continue
            if seen_open_end:
                errs.add(f"{at} comes after a stop with \"max\": null, "
                         f"so it can never be reached")
                continue
            if top is None:
                seen_open_end = True
            else:
                top = float(top)
                if previous is not None and top <= previous:
                    errs.add(f"{at}: \"max\" {top:g} is not above the previous "
                             f"stop's {previous:g}; stops must ascend")
                    continue
                previous = top
            cleaned.append({"max": top, "color": colour})
        if cleaned:
            out[slot] = cleaned
    return out


def _defaults(errs, data):
    raw = data.get("defaults") or {}
    if not isinstance(raw, dict):
        errs.add('"defaults" must be an object')
        raw = {}
    return {
        "wall": _number(errs, raw, "wall", default=DEFAULT_WALL, minimum=1),
        "opening_fill": _colour(errs, raw, "opening_fill", DEFAULT_OPENING_FILL),
        "wall_stroke": _colour(errs, raw, "wall_stroke", DEFAULT_WALL_STROKE),
        "stale_after_sec": _number(errs, raw, "stale_after_sec",
                                   default=DEFAULT_STALE_AFTER, minimum=0),
    }


def validate_document(data, device_config=None, catalog=None):
    """
    Validate a whole floorplan.json payload.

    Invalid *elements* are dropped and reported; the rest of the document still
    renders. An invalid *frame* (viewbox or backdrop) is fatal, because without
    it there is no coordinate system to draw anything in and every element
    would be reported as out of bounds -- a hundred errors describing one
    mistake.

    Returns:
        tuple: ``(config, [error_strings])``. ``config`` is None only when the
        frame itself is unusable.
    """
    errs = _Errors()
    if not isinstance(data, dict):
        return None, ["floorplan.json must contain a JSON object"]

    version = data.get("version", DOCUMENT_VERSION)
    if version != DOCUMENT_VERSION:
        return None, [f"unsupported document version {version!r} "
                      f"(this build understands {DOCUMENT_VERSION})"]

    viewbox = _viewbox(errs, data)
    backdrop = _backdrop(errs, data)
    defaults = _defaults(errs, data)
    color_scale = _color_scale(errs, data)
    if viewbox is None or backdrop is None:
        return None, errs.messages

    raw = data.get("elements", [])
    if not isinstance(raw, list):
        return None, errs.messages + ['"elements" must be a list']

    elements, seen = [], set()
    for i, item in enumerate(raw):
        element, element_errors = validate_element(
            item, device_config, catalog, viewbox, defaults, index=i)
        errs.messages.extend(element_errors)
        if element is None:
            continue
        if element["id"] in seen:
            errs.add(f"element #{i + 1}: duplicate id {element['id']!r}")
            continue
        seen.add(element["id"])
        elements.append(element)

    config = {
        "version": DOCUMENT_VERSION,
        "viewbox": viewbox,
        "backdrop": backdrop,
        "defaults": defaults,
        "color_scale": color_scale,
        "elements": elements,
    }
    return config, errs.messages


def empty_document():
    """A valid, empty document -- what a missing file is treated as."""
    return {
        "version": DOCUMENT_VERSION,
        "viewbox": [0, 0, 1000, 1000],
        "backdrop": {"src": "floorplan.svg", "scale": 1.0, "offset": [0.0, 0.0]},
        "defaults": {
            "wall": DEFAULT_WALL,
            "opening_fill": DEFAULT_OPENING_FILL,
            "wall_stroke": DEFAULT_WALL_STROKE,
            "stale_after_sec": DEFAULT_STALE_AFTER,
        },
        "color_scale": {},
        "elements": [],
    }


def switch_targets(config):
    """
    Every device key a ``switch`` element points at.

    :func:`app.floorplan.store.FloorplanStore.commandable` uses this to refuse
    a ``/api/floorplan/set`` for anything the drawing does not actually show.
    The drawing is a dashboard, not a general-purpose remote for the house.
    """
    targets = set()
    for element in (config or {}).get("elements", []):
        if element.get("kind") == KIND_SWITCH and element.get("bind"):
            targets.add(element["bind"]["node"])
    return targets


def light_targets(config):
    """Every bulb a ``light`` element shows: switched and set from the popup."""
    targets = set()
    for element in (config or {}).get("elements", []):
        if element.get("kind") == KIND_LIGHT and element.get("bind"):
            targets.update(element["bind"]["nodes"])
    return targets


def mode_groups(config):
    """Every group a ``modes`` element shows."""
    return {e["group"] for e in (config or {}).get("elements", [])
            if e.get("kind") == KIND_MODES and e.get("group")}
