"""
Zigbee scene remotes (Tuya TS0044 family): button presses as events, and the
rule engine that turns a press into commands.

These remotes do not bind directly to other devices -- every press is reported
to the coordinator and nothing else happens. So the Pi translates the press
into commands, using the remote's ``actions`` block in devices.json::

    "actions": {
        "1_single": [{"target": "plug_1", "command": "toggle"}],
        "4_hold":   [{"targets": ["plug_1", "plug_2"], "command": "off"}]
    }

A single action may list several command specs, and a spec may address
several targets, so one button can drive any number of actuators.
"""

import logging
import time

from app.devices.zigbee.base import ZigbeeDevice

logger = logging.getLogger(__name__)

ACTION_DEBOUNCE_SECONDS = 0.5   # ignore an identical repeat of the same action
STARTUP_IGNORE_SECONDS = 3.0    # ignore actions right after connect (retained replays)


class ZigbeeRemote(ZigbeeDevice):

    def __init__(self, node, cfg, hub=None):
        super().__init__(node, cfg, hub)
        self._last_action = (None, 0.0)

    def translate(self, raw):
        out = super().translate(raw)
        # Remotes publish an empty action on their non-event messages.
        if out.get("action") in ("", None):
            out.pop("action", None)
        return out

    def on_message(self, raw):
        super().on_message(raw)
        action = (raw or {}).get("action")
        if action:
            self.handle_action(action)

    def handle_action(self, action, now=None):
        """Run the commands the press is mapped to, after the two guards.
        Returns how many commands were sent (None when guarded)."""
        now = time.time() if now is None else now
        started = self.hub.started_at if self.hub is not None else None
        if started is not None and now - started < STARTUP_IGNORE_SECONDS:
            logger.info(f"Remote '{self.node}': ignoring action '{action}' received during startup")
            return None
        last_action, last_time = self._last_action
        if action == last_action and (now - last_time) < ACTION_DEBOUNCE_SECONDS:
            logger.debug(f"Remote '{self.node}': debounced repeat of '{action}'")
            return None
        self._last_action = (action, now)

        logger.info(f"Remote '{self.node}': action '{action}'")
        specs = (self.cfg.get("actions") or {}).get(action)
        if not specs:
            logger.info(f"Remote '{self.node}': action '{action}' is not mapped to anything")
            return 0
        if self.hub is None:
            return 0
        return self.hub.dispatch(specs, source=f"Remote '{self.node}', action '{action}'")
