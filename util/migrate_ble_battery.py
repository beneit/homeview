#!/usr/bin/env python3
"""
One-off: convert the BLE nodes' battery history from raw ADC counts to the
BTHome firmware's units, so old and new readings plot on the same axis.

Before the BTHome firmware (device_code/bthome_sensor/) the nRF52 nodes sent
``Battery`` as the raw 10-bit ADC reading of VDDH/5 (about 140-250). Now they
send ``Battery`` in % and ``BatteryVoltage`` in V. This script rewrites every
old ``Battery`` point (value > 100, so new points are never touched) with the
same timestamp and measurement, which in InfluxDB replaces the value in place:

    Battery         raw ADC -> % (same discharge curve as the firmware)
    BatteryVoltage  added, in V (the firmware's two-point calibration)

The rest of the history (Temperature, Humidity, ...) needs nothing: it lives in
the node's bucket, which is named after its devices.json key. Keep the keys
(nRF52_1, ...) and names when you put in the new BLE addresses, and the new
readings continue the same series.

Run on the Pi, from the repository root, with the recorder stopped or not:

    python3 util/migrate_ble_battery.py            # dry run: counts and samples
    python3 util/migrate_ble_battery.py --apply    # rewrite

Re-running is harmless: converted points are <= 100 and are skipped.
Make an InfluxDB backup first if the history matters to you
(``influx backup <dir>``).
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Keep in step with device_code/bthome_sensor/bthome_sensor.ino.
CAL_RAW_A, CAL_MV_A = 223.0, 3940.0
CAL_RAW_B, CAL_MV_B = 203.0, 3610.0
BATT_CURVE = [
    (3950, 100),
    (3900,  95),
    (3850,  90),
    (3800,  85),
    (3770,  80),
    (3750,  70),
    (3730,  60),
    (3700,  50),
    (3680,  40),
    (3650,  30),
    (3600,  20),
    (3500,  10),
    (3300,   0),
]
CHARGING_MV = 4250


def raw_to_mv(raw):
    slope = (CAL_MV_A - CAL_MV_B) / (CAL_RAW_A - CAL_RAW_B)
    return max(0, round(CAL_MV_B + (raw - CAL_RAW_B) * slope))


def mv_to_percent(mv):
    if mv >= CHARGING_MV or mv >= BATT_CURVE[0][0]:
        return 100
    if mv <= BATT_CURVE[-1][0]:
        return 0
    for (hi_mv, hi_pct), (lo_mv, lo_pct) in zip(BATT_CURVE, BATT_CURVE[1:]):
        if mv >= lo_mv:
            return lo_pct + (mv - lo_mv) * (hi_pct - lo_pct) // (hi_mv - lo_mv)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--config", default="config")
    args = parser.parse_args()

    from influxdb_client import InfluxDBClient, Point, WritePrecision
    from influxdb_client.client.write_api import WriteOptions

    with open(os.path.join(args.config, "dashboard.json")) as f:
        influx = json.load(f)["influx"]
    with open(os.path.join(args.config, "devices.json")) as f:
        devices = {k: v for k, v in json.load(f).items() if v.get("type") == "BLE"}
    if not devices:
        print("No BLE devices in devices.json.")
        return 0

    client = InfluxDBClient(url=influx["url"], token=influx["token"], org=influx["org"])
    query_api = client.query_api()
    writer = client.write_api(write_options=WriteOptions(batch_size=5000, flush_interval=2000)) \
        if args.apply else None

    for node, cfg in devices.items():
        bucket = cfg.get("bucket") or f"{influx['bucket']}_{node}"
        query = f'''
            from(bucket: "{bucket}")
              |> range(start: 0)
              |> filter(fn: (r) => r._field == "Battery" and r._value > 100)
        '''
        count, samples = 0, []
        try:
            records = query_api.query_stream(query, org=influx["org"])
            for rec in records:
                raw = float(rec.get_value())
                mv = raw_to_mv(raw)
                pct = mv_to_percent(mv)
                count += 1
                if len(samples) < 3 or count % 200000 == 0:
                    samples.append(f"{rec.get_time():%Y-%m-%d %H:%M} raw {raw:.0f} -> {mv} mV {pct} %")
                if writer is not None:
                    point = (Point(rec.get_measurement())
                             .time(rec.get_time(), WritePrecision.NS)
                             .field("Battery", int(pct))
                             .field("BatteryVoltage", round(mv / 1000.0, 3)))
                    for key, value in rec.values.items():
                        if not key.startswith("_") and key not in ("result", "table"):
                            point = point.tag(key, value)
                    writer.write(bucket=bucket, org=influx["org"], record=point)
        except Exception as e:
            print(f"{node} ({bucket}): failed: {e}")
            continue
        verb = "rewrote" if args.apply else "would rewrite"
        print(f"{node} ({cfg.get('name', node)}, {bucket}): {verb} {count} points")
        for s in samples:
            print(f"    {s}")

    if writer is not None:
        writer.close()
    client.close()
    if not args.apply:
        print("\nDry run. Add --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
