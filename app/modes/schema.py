"""
config/modes.json: validation and normalisation. Pure: no I/O, no devices.

Format::

    {
      "version": 1,
      "groups": [
        {
          "id": "corner",
          "name": "Corner light",
          "devices": ["bulb_1", "bulb_2"],
          "modes": [
            {"id": "bright", "name": "Bright", "settings": {
                "bulb_1": {"state_on": 1, "brightness": 100, "color_temp": 4000},
                "bulb_2": {"state_on": 1, "brightness": 100, "color_temp": 4000}}},
            {"id": "off", "name": "Off", "settings": {
                "bulb_1": {"state_on": 0}, "bulb_2": {"state_on": 0}}}
          ]
        }
      ]
    }

A group is a set of devices and the modes they can be in. Every mode sets
every device of its group, so "which mode is the group in" always has an
answer (or none matches: "custom"). A device belongs to at most one group.

Each setting is a generic command (the ``set`` form of a command spec): an
off device has ``{"state_on": 0}`` only; an on bulb has white
(``color_temp``) or colour (``hue`` + ``saturation``), never both.

What a device may be set to comes from its interface's ``capabilities()``,
passed in as ``caps`` (``{node: {field: {"min", "max"} | {"kind"}}}``), so a
``light.color_temp`` range in devices.json limits a mode as it limits the
slider.

A bad mode is reported and dropped, the rest of its group stays. A group whose
device list is unusable is dropped with its modes.
"""

import re

DOCUMENT_VERSION = 1

ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")

WHITE_FIELDS = ("color_temp",)
COLOR_FIELDS = ("hue", "saturation")

GROUP_COMMANDS = ("apply", "next", "previous", "off")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _onoff(value):
    if isinstance(value, str):
        value = {"on": 1, "off": 0, "1": 1, "0": 0}.get(value.strip().lower(), value)
    if isinstance(value, bool):
        return 1 if value else 0
    if _is_number(value) and value in (0, 1):
        return int(value)
    return None


def validate_setting(node, setting, device_caps):
    """
    One device's setting in a mode. Returns ``(normalised, [errors])``.
    ``device_caps`` None skips the capability checks.
    """
    errors = []
    if not isinstance(setting, dict):
        return None, [f"{node}: the setting must be an object"]
    on = _onoff(setting.get("state_on"))
    if on is None:
        return None, [f"{node}: \"state_on\" must be 1 or 0"]
    if on == 0:
        extra = sorted(k for k in setting if k != "state_on")
        if extra:
            errors.append(f"{node}: is switched off, so it takes only state_on "
                          f"(remove {', '.join(extra)})")
        return {"state_on": 0}, errors

    out = {"state_on": 1}
    for key, value in setting.items():
        if key == "state_on":
            continue
        if not _is_number(value):
            errors.append(f"{node}: {key} must be a number, got {value!r}")
            continue
        if device_caps is not None:
            spec = device_caps.get(key)
            if spec is None:
                errors.append(f"{node}: cannot be set to {key!r} "
                              f"(it takes {', '.join(device_caps) or 'nothing'})")
                continue
            lo, hi = spec.get("min"), spec.get("max")
            if lo is not None and value < lo or hi is not None and value > hi:
                errors.append(f"{node}: {key} {value} is outside {lo}..{hi}")
                continue
        out[key] = int(value) if float(value).is_integer() else float(value)

    white = [k for k in WHITE_FIELDS if k in out]
    color = [k for k in COLOR_FIELDS if k in out]
    if white and color:
        errors.append(f"{node}: white (color_temp) and colour (hue, saturation) "
                      f"cannot both be set")
    elif color and len(color) != len(COLOR_FIELDS):
        errors.append(f"{node}: colour needs both hue and saturation")
    if device_caps is not None and "state_on" not in device_caps:
        errors.append(f"{node}: cannot be switched")
    return out, errors


def _validate_mode(group_id, devices, obj, caps, index):
    what = f"group {group_id!r}, mode {index + 1}"
    if not isinstance(obj, dict):
        return None, [f"{what} must be an object"]
    errors = []
    mode_id = obj.get("id")
    if not isinstance(mode_id, str) or not ID_RE.match(mode_id):
        return None, [f"{what}: \"id\" must be lowercase letters, digits and _ "
                      f"(got {mode_id!r})"]
    what = f"group {group_id!r}, mode {mode_id!r}"
    name = obj.get("name")
    name = name.strip() if isinstance(name, str) and name.strip() else mode_id
    settings = obj.get("settings")
    if not isinstance(settings, dict):
        return None, [f"{what}: \"settings\" must be an object, one entry per device"]
    out_settings = {}
    for node in devices:
        if node not in settings:
            errors.append(f"{what}: has no setting for {node} (a mode sets every "
                          f"device of its group)")
            continue
        norm, errs = validate_setting(node, settings[node],
                                      None if caps is None else caps.get(node))
        errors.extend(f"{what}: {e}" for e in errs)
        if norm is not None:
            out_settings[node] = norm
    for node in settings:
        if node not in devices:
            errors.append(f"{what}: sets {node}, which is not in the group")
    if errors:
        return None, errors
    return {"id": mode_id, "name": name, "settings": out_settings}, []


def validate_group(obj, device_config=None, caps=None, taken=(), index=0):
    """
    One group. Returns ``(group_or_None, [errors])``. A group with bad modes
    is kept without them. ``taken``: devices already in an earlier group.
    """
    what = f"group {index + 1}"
    if not isinstance(obj, dict):
        return None, [f"{what} must be an object"]
    group_id = obj.get("id")
    if not isinstance(group_id, str) or not ID_RE.match(group_id):
        return None, [f"{what}: \"id\" must be lowercase letters, digits and _ "
                      f"(got {group_id!r})"]
    what = f"group {group_id!r}"
    name = obj.get("name")
    name = name.strip() if isinstance(name, str) and name.strip() else group_id

    devices = obj.get("devices")
    if not isinstance(devices, list) or not devices \
            or not all(isinstance(d, str) for d in devices):
        return None, [f"{what}: \"devices\" must be a non-empty list of device keys"]
    errors = []
    if len(set(devices)) != len(devices):
        return None, [f"{what}: lists a device twice"]
    for node in devices:
        if device_config is not None:
            cfg = device_config.get(node)
            if cfg is None:
                errors.append(f"{what}: unknown device {node!r}")
                continue
            if cfg.get("role") != "actuator":
                errors.append(f"{what}: {node} is not an actuator")
                continue
        if node in taken:
            errors.append(f"{what}: {node} is already in another group "
                          f"(a device belongs to at most one)")
    if errors:
        return None, errors

    modes, seen = [], set()
    raw_modes = obj.get("modes", [])
    if not isinstance(raw_modes, list):
        errors.append(f"{what}: \"modes\" must be a list")
        raw_modes = []
    for i, raw in enumerate(raw_modes):
        mode, errs = _validate_mode(group_id, devices, raw, caps, i)
        errors.extend(errs)
        if mode is None:
            continue
        if mode["id"] in seen:
            errors.append(f"{what}: mode id {mode['id']!r} is used twice")
            continue
        seen.add(mode["id"])
        modes.append(mode)
    return {"id": group_id, "name": name, "devices": list(devices), "modes": modes}, errors


def validate_document(data, device_config=None, caps=None):
    """Returns ``(groups, [errors])``; whatever is valid is kept."""
    if not isinstance(data, dict):
        return [], ["the file must contain a JSON object"]
    version = data.get("version", DOCUMENT_VERSION)
    if version != DOCUMENT_VERSION:
        return [], [f"unknown version {version!r} (expected {DOCUMENT_VERSION})"]
    raw = data.get("groups", [])
    if not isinstance(raw, list):
        return [], ["\"groups\" must be a list"]
    groups, errors, ids, taken = [], [], set(), set()
    for i, obj in enumerate(raw):
        group, errs = validate_group(obj, device_config, caps, taken, i)
        errors.extend(errs)
        if group is None:
            continue
        if group["id"] in ids:
            errors.append(f"group id {group['id']!r} is used twice")
            continue
        ids.add(group["id"])
        taken.update(group["devices"])
        groups.append(group)
    return groups, errors


def validate_spec(spec):
    """
    The shape of a group command spec (no installation checks)::

        {"group": "corner", "mode": "evening"}
        {"group": "corner", "command": "next"}      next / previous / off

    Returns ``(normalised_or_None, error_or_None)``.
    """
    if not isinstance(spec, dict):
        return None, "must be an object"
    group = spec.get("group")
    if not isinstance(group, str) or not ID_RE.match(group):
        return None, f"\"group\" must be a group id, got {group!r}"
    mode = spec.get("mode")
    command = str(spec.get("command") or ("apply" if mode is not None else "")).strip().lower()
    if command not in GROUP_COMMANDS:
        return None, (f"\"command\" must be one of {', '.join(GROUP_COMMANDS)}, "
                      f"got {spec.get('command')!r}")
    if command == "apply":
        if not isinstance(mode, str) or not ID_RE.match(mode):
            return None, "applying needs a \"mode\""
        return {"group": group, "mode": mode}, None
    if mode is not None:
        return None, f"\"{command}\" takes no \"mode\""
    return {"group": group, "command": command}, None


def is_group_spec(spec):
    return isinstance(spec, dict) and "group" in spec
