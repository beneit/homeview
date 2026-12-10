"""
BLE scanning for the nRF52 nodes.

One BleakScanner for all nodes, matched by BLE address. A node sends a burst of
identical BTHome advertisements per reading, all with the same packet id: the
first one of a new packet id is emitted at once, the repeats only count
towards the link statistics (RSSI, Repeats, Lost), which ride along with the
next reading.

bleak is imported in :meth:`BleScanner.run`, so this module loads on machines
without it (the web service, the demo export, tests).
"""

import asyncio
import logging
import time

from app.devices.ble.nrf import decode_ble_data, normalize_address

logger = logging.getLogger(__name__)

# Beyond this many missed packet ids the 8-bit counter may have wrapped, so
# Lost is not reported (the gap is visible in the data anyway).
MAX_COUNTABLE_GAP = 200
# A burst lasts ADV_REPEATS * ADV_INTERVAL (200 ms). The same packet id seen
# after this long is a node that restarted, not a repeat.
SAME_BURST_SECONDS = 2.0


class _Burst:
    __slots__ = ("packet_id", "started", "count", "rssi_sum", "rssi_n")

    def __init__(self, packet_id, now):
        self.packet_id = packet_id
        self.started = now
        self.count = 0
        self.rssi_sum = 0
        self.rssi_n = 0

    def add(self, rssi):
        self.count += 1
        if rssi is not None:
            self.rssi_sum += rssi
            self.rssi_n += 1

    def stats(self):
        out = {"Repeats": self.count}
        if self.rssi_n:
            out["RSSI"] = round(self.rssi_sum / self.rssi_n, 1)
        return out


class BleScanner:
    """
    Args:
        devices (dict): BLE address -> its :class:`~app.devices.ble.nrf.NrfSensor`.
    """

    def __init__(self, devices):
        self.devices = {normalize_address(k): v for k, v in devices.items()}
        self.bursts = {}          # address -> current _Burst
        self.last_data = {}       # address -> time of the last advertisement at all
        self.restart_count = 0

    def on_advertisement(self, device, advertisement_data):
        """BleakScanner's detection callback. Bleak insists on exactly two
        parameters, so the work (and the clock, for tests) is in :meth:`handle`."""
        self.handle(device, advertisement_data)

    def handle(self, device, advertisement_data, now=None):
        """Decode, fold bursts, emit."""
        try:
            address = normalize_address(getattr(device, "address", None))
            sensor = self.devices.get(address)
            if sensor is None:
                return
            data = decode_ble_data(advertisement_data)
            if not data or "packet_id" not in data:
                return
            now = time.time() if now is None else now
            self.last_data[address] = now
            rssi = getattr(advertisement_data, "rssi", None)
            packet_id = data.pop("packet_id")

            burst = self.bursts.get(address)
            if (burst is not None and burst.packet_id == packet_id
                    and now - burst.started < SAME_BURST_SECONDS):
                burst.add(rssi)
                return

            reading = dict(data)
            if burst is not None:
                reading.update(burst.stats())
                gap = (packet_id - burst.packet_id - 1) % 256
                if gap <= MAX_COUNTABLE_GAP:
                    reading["Lost"] = gap
            new = _Burst(packet_id, now)
            new.add(rssi)
            self.bursts[address] = new
            sensor.emit(sensor.to_record(reading))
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
