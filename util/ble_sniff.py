#!/usr/bin/env python3
"""
Watch BTHome advertisements live, to check a node without the recorder.

    python3 util/ble_sniff.py                      # every BTHome node in range
    python3 util/ble_sniff.py D1:A2:B3:C4:D5:E6    # only this one

Prints one line per burst (packet id): address, how many repeats arrived, mean
RSSI, missed bursts, and the decoded values. Ctrl+C to stop.

It can run while recorder.py is running: BlueZ shares the adapter between
scanners, so both get the advertisements.
"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.devices.ble.nrf import decode_ble_data, normalize_address

ONLY = {normalize_address(a) for a in sys.argv[1:]}
bursts = {}   # address -> [packet_id, first_seen, repeats, rssi_list, data]


def flush(address):
    pid, _, n, rssis, data = bursts[address]
    values = ", ".join(f"{k}={v}" for k, v in data.items())
    rssi = sum(rssis) / len(rssis) if rssis else float("nan")
    print(f"{time.strftime('%H:%M:%S')} {address} #{pid:3d} repeats={n:2d} "
          f"rssi={rssi:6.1f} | {values}", flush=True)


def on_adv(device, adv):
    address = normalize_address(device.address)
    if ONLY and address not in ONLY:
        return
    data = decode_ble_data(adv)
    if not data or "packet_id" not in data:
        return
    pid = data.pop("packet_id")
    now = time.time()
    b = bursts.get(address)
    if b and b[0] == pid and now - b[1] < 2.0:
        b[2] += 1
        b[3].append(adv.rssi)
        return
    if b:
        flush(address)
        gap = (pid - b[0] - 1) % 256
        if gap:
            print(f"         {address} missed {gap} burst(s)", flush=True)
    else:
        print(f"         {address} first seen ({adv.local_name or 'no name'})", flush=True)
    bursts[address] = [pid, now, 1, [adv.rssi], data]


async def main():
    from bleak import BleakScanner
    async with BleakScanner(detection_callback=on_adv):
        print("Scanning for BTHome advertisements, Ctrl+C to stop "
              "(a burst is printed when the next one starts).", flush=True)
        await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
