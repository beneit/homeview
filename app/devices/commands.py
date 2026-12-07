"""
Command specs: the one format in which the project asks a device to do
something -- a remote's button mapping in devices.json and an automation's
``actions`` alike.

Accepted forms::

    {"target": "plug_1", "command": "toggle"}            on / off / toggle
    {"targets": ["plug_1", "plug_2"], "command": "off"}
    {"target": "plug_1", "set": {"state_on": 1}}         a generic command
    {"target": "plug_1", "payload": {"state": "ON", "power_on_behavior": "on"}}
                                                         the device's native
                                                         format, sent as is

A group of devices is switched between its modes (config/modes.json,
designs/modes-design.md)::

    {"group": "corner", "mode": "evening"}               apply a mode
    {"group": "corner", "command": "next"}               next / previous / off

``command`` and ``set`` go through the target's interface
(:meth:`app.devices.base.Device.command`), which checks them against what the
device can do and translates them. ``payload`` is for what the generic form
does not cover; only devices with a native format accept it (Zigbee).
"""

import logging

from app.devices.base import CommandError

logger = logging.getLogger(__name__)

COMMANDS = ("on", "off", "toggle")

# Friendly command -> generic command.
_FRIENDLY = {
    "on": {"state_on": 1.0},
    "off": {"state_on": 0.0},
    "toggle": {"state_on": "toggle"},
}


def friendly_command(command):
    """``"on"`` -> ``{"state_on": 1.0}``; None for anything else."""
    generic = _FRIENDLY.get(str(command or "").strip().lower())
    return dict(generic) if generic is not None else None


def spec_command(spec):
    """
    What a spec asks for: ``("generic", {...})``, ``("native", {...})`` or
    None if the spec is malformed.
    """
    if not isinstance(spec, dict):
        return None
    if "payload" in spec:
        payload = spec["payload"]
        return ("native", payload) if isinstance(payload, dict) and payload else None
    if "set" in spec:
        generic = spec["set"]
        return ("generic", dict(generic)) if isinstance(generic, dict) and generic else None
    generic = friendly_command(spec.get("command"))
    return ("generic", generic) if generic is not None else None


def spec_targets(spec):
    """Return the list of device keys a command spec addresses."""
    if not isinstance(spec, dict):
        return []
    if "targets" in spec:
        targets = spec["targets"]
        return list(targets) if isinstance(targets, (list, tuple)) else [targets]
    target = spec.get("target")
    return [target] if target else []


def as_spec_list(value):
    """An action may map to a single command spec or a list of them."""
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def dispatch_specs(devices, specs, source="", wait=0.0):
    """
    Execute a list of command specs through the targets' interfaces.

    The one place where a spec becomes a device command, shared by the remote
    buttons, the automations, the Actuators tab and the floorplan: one log
    format, one set of validation errors.

    Args:
        devices (app.devices.Devices): the registry.
        specs: one spec or a list of them.
        source (str): what asked for this, for the log line.
        wait (float): passed to the device; how long to wait for its echo.

    Returns:
        int: how many commands were handed to a device.
    """
    who = source or "dispatch"
    sent = 0
    for spec in as_spec_list(specs):
        if isinstance(spec, dict) and "group" in spec:
            modes = getattr(devices, "modes", None)
            if modes is None:
                logger.error(f"{who}: {spec} switches a group, but no modes are loaded")
                continue
            sent += modes.dispatch(spec, source=who)
            continue
        what = spec_command(spec)
        if what is None:
            logger.error(f"{who}: cannot understand command spec {spec}")
            continue
        targets = spec_targets(spec)
        if not targets:
            logger.error(f"{who}: command spec {spec} names no target")
            continue
        form, cmd = what
        for target in targets:
            device = devices.get(target)
            if device is None:
                logger.error(f"{who}: unknown target '{target}'")
                continue
            try:
                ok = (device.command(cmd, wait=wait) if form == "generic"
                      else device.command_native(cmd, wait=wait))
            except CommandError as e:
                logger.error(f"{who}: {e}")
                continue
            if ok:
                sent += 1
    return sent
