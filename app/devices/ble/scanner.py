"""
BLE scanning for the nRF52 nodes (moved from recorder.py).

One BleakScanner for all nodes. Every advertisement is decoded; a node sends a
short burst of identical advertisements per reading, so anything within
``GRACE_PERIOD_SECONDS`` of the last accepted one is dropped (dedup).

bleak is imported in :meth:`BleScanner.run`, so this module loads on machines
without it (the web service, the demo export, tests).
"""

import asyncio
import logging
import time

from app.devices.ble.nrf import decode_ble_data

logger = logging.getLogger(__name__)

GRACE_PERIOD_SECONDS = 0.5  # a bit longer than the burst, shorter than the interval

# Watchdog settings. Only the last-data times are tracked so far; nothing
# restarts the scanner yet (as before the move).
BLE_WATCHDOG_TIMEOUT = 300   # restart the scanner if no data for this long
BLE_HEARTBEAT_INTERVAL = 30  # log scanner status this often


class BleScanner:
    """
    Args:
        devices (dict): BLE id (the number the node broadcasts) -> its
            :class:`~app.devices.ble.nrf.NrfSensor`.
    """

    def __init__(self, devices):
        self.devices = dict(devices)
        self.last_recorded = {}   # ble id -> time of the last accepted advertisement
        self.last_data = {}       # ble id -> time of the last advertisement at all
        self.restart_count = 0

    def on_advertisement(self, device, advertisement_data):
        """BleakScanner's detection callback: decode, dedup, emit."""
        try:
            data = decode_ble_data(advertisement_data)
            if not data or data["device_id"] not in self.devices:
                return
            ble_id = data["device_id"]
            now = time.time()
            last = self.last_recorded.get(ble_id)
            self.last_data[ble_id] = now
            if last is None or now - last > GRACE_PERIOD_SECONDS:
                self.last_recorded[ble_id] = now
                sensor = self.devices[ble_id]
                sensor.emit(sensor.to_record(data))
        except Exception as e:
            logger.error(f"Error in BLE detection callback: {e}", exc_info=True)

    async def run(self):
        """Scan until cancelled."""
        from bleak import BleakScanner

        scanner = BleakScanner(detection_callback=self.on_advertisement)
        # Stop any 'zombie' scan before entering the context manager, so the
        # OS releases the adapter.
        try:
            await scanner.stop()
        except Exception:
            pass  # no scan was running
        async with scanner:
            logger.info(f"BLE scanner started ({len(self.devices)} node(s)).")
            await asyncio.Event().wait()
