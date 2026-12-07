"""Zigbee door/window contact sensors (Aqara MCCGQ11LM and the like).

Nothing to translate: ``contact`` is a boolean (true = magnet near, usually
closed; which way round is ``value_labels``' business), the rest are numbers.
"""

from app.devices.zigbee.base import ZigbeeDevice


class ZigbeeContact(ZigbeeDevice):
    pass
