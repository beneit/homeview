"""
Zigbee devices behind Zigbee2MQTT: the payload side.

The transport is :class:`app.devices.zigbee.client.ZigbeeClient` (one MQTT
connection for all devices, with a cache of the last payload per device).
This module is what turns those payloads into records and generic commands
into ``.../set`` payloads.

Native -> app:
    "state": "ON"/"OFF"      -> "state_on": 1.0/0.0
    nested objects           -> dropped (InfluxDB stores scalars only)
    everything else          -> passed through under its own name
"""

import logging

from app.devices import fields
from app.devices.base import CommandError, Device, onoff_command_value

logger = logging.getLogger(__name__)

# generic state_on value -> Zigbee2MQTT's
_STATE_NATIVE = {1.0: "ON", 0.0: "OFF", "toggle": "TOGGLE"}


class ZigbeeDevice(Device):
    """Any Zigbee2MQTT device. Subclasses add their quirks."""

    def translate(self, raw):
        out = {}
        for key, value in (raw or {}).items():
            if key == "state":
                converted = fields.onoff_value(value)
                if converted is not None:
                    out["state_on"] = converted
                continue
            if fields.is_scalar(value):
                out[key] = value
        return out

    def config_errors(self):
        errors = super().config_errors()
        zigbee_id = self.cfg.get("id")
        if not zigbee_id or str(zigbee_id).startswith("REPLACE_WITH"):
            errors.append("has no usable Zigbee \"id\"")
        if "state" in {k.lower() for k in self.measurements}:
            errors.append("lists \"state\"; switches record \"state_on\" (unit "
                          "\"onoff\") instead (python3 util/migrate_devices_config.py)")
        return errors

    # ------------------------------------------------------------------ #
    #  Messages from the transport                                       #
    # ------------------------------------------------------------------ #
    @property
    def prime(self):
        """Ask the device for its state on connect. Only mains-powered devices:
        a sleeping battery device would only time out in the Zigbee2MQTT log."""
        return self.cfg.get("role") == "actuator"

    def on_message(self, raw):
        """Called by the hub for every message (on the MQTT network thread)."""
        self.emit(self.to_record(raw))

    #: Silence this long counts as offline if Zigbee2MQTT's availability
    #: feature is off.
    STALE_AFTER_SECONDS = 15 * 60

    def live(self):
        client = self.hub.zigbee_client if self.hub is not None else None
        if client is None:
            return None
        snap = client.snapshot(self.node)
        return {"record": self.to_record(snap["state"]),
                "online": client.is_online(self.node, stale_after=self.STALE_AFTER_SECONDS),
                "last_seen": snap["last_seen"], "info": {}}

    # ------------------------------------------------------------------ #
    #  Control                                                           #
    # ------------------------------------------------------------------ #
    def capabilities(self):
        if self.cfg.get("role") == "actuator" and "state_on" in self.measurements:
            return {"state_on": {"kind": fields.KIND_ONOFF}}
        return {}

    def native_command(self, cmd):
        """Generic command -> Zigbee2MQTT ``set`` payload."""
        self.check_command(cmd)
        return {"state": _STATE_NATIVE[onoff_command_value(cmd["state_on"])]}

    def command(self, cmd, wait=0.0):
        return self.command_native(self.native_command(cmd), wait)

    def command_native(self, payload, wait=0.0):
        if not isinstance(payload, dict) or not payload:
            raise CommandError(f"payload for {self.node} must be a non-empty object")
        client = self.hub.zigbee_client if self.hub is not None else None
        if client is None:
            logger.error(f"{self.node}: no Zigbee connection to send {payload}")
            return False
        return client.publish_set(node=self.node, payload=payload, wait_for_ack=wait)
