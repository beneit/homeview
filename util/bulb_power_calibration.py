"""
Bulb power calibration.

Measures how much power Tapo bulbs draw at different settings, using a Zigbee
power plug they are plugged in behind. The result is the data for a model that
derives a bulb's power draw from its recorded state.

How it works: all given bulbs are set to the same setting, the script waits for
the light and the plug's reading to settle, then collects the plug's power
readings for a while and records their median. That is repeated over a grid of
settings: off (standby), white at several colour temperatures and brightness
levels, colour at several hues, saturations and brightness levels.
The bulbs are put back the way they were at the end (also on Ctrl+C).

Only the bulbs should be behind the plug. The plug itself must be on.
Recorded values are for all bulbs together; the per-bulb column divides by
their number.

Devices are looked up in config/devices.json by key. The plug's Zigbee id and
the MQTT broker come from the config. A bulb can also be given as an IP
address if it is not in devices.json yet.

Usage:
    python util/bulb_power_calibration.py --plug plug_2 --lamps 192.168.178.39 192.168.178.40
    python util/bulb_power_calibration.py --plug plug_2 --lamps cornerlight_unten cornerlight_oben --quick
    python util/bulb_power_calibration.py ... --settle 10 --window 20 --out calib.csv

Output: a CSV (default bulb_power_<date>_<time>.csv in the current folder) with
one row per setting, printed as a table as it goes.

Requires python-kasa and paho-mqtt.
"""

import argparse
import asyncio
import csv
import ipaddress
import json
import os
import statistics
import threading
import time
from datetime import datetime

import paho.mqtt.client as mqtt

from tapo_test import CredentialChain, connect_any, hint, light_module, now

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


# ---------- the grid ----------

def build_grid(quick):
    """List of (mode, params) -- mode is off / white / color."""
    if quick:
        brightness = [1, 50, 100]
        temps = [2500, 6500]
        hues = [0, 120, 240]
        color_brightness = [50, 100]
        sats = [50]
    else:
        brightness = [1, 10, 25, 50, 75, 100]
        temps = [2500, 3500, 4500, 5500, 6500]
        hues = [0, 60, 120, 180, 240, 300]
        color_brightness = [10, 50, 100]
        sats = [0, 25, 50, 75]

    grid = [("off", {})]
    for t in temps:
        for b in brightness:
            grid.append(("white", {"color_temp": t, "brightness": b}))
    for h in hues:
        for b in color_brightness:
            grid.append(("color", {"hue": h, "saturation": 100, "brightness": b}))
    for s in sats:  # saturation sweep at red, full brightness
        grid.append(("color", {"hue": 0, "saturation": s, "brightness": 100}))
    grid.append(("off", {}))  # standby again at the end: shows drift
    return grid


# ---------- config ----------

def load_json(name):
    with open(os.path.join(ROOT, "config", name), encoding="utf-8") as f:
        return json.load(f)


def resolve_lamps(names, devices):
    hosts = []
    for name in names:
        try:
            ipaddress.ip_address(name)
            hosts.append((name, name))
            continue
        except ValueError:
            pass
        cfg = devices.get(name)
        if not cfg:
            raise SystemExit(f"lamp {name!r} is neither an IP address nor a key in config/devices.json")
        if cfg.get("type") != "tapo":
            raise SystemExit(f"lamp {name!r} has type {cfg.get('type')!r}, expected 'tapo'")
        hosts.append((name, cfg["id"]))
    return hosts


# ---------- the plug ----------

class PlugReader:
    """Collects the plug's power readings from Zigbee2MQTT on a background thread."""

    def __init__(self, host, port, base_topic, zigbee_id, field="power"):
        self.topic = f"{base_topic}/{zigbee_id}"
        self.field = field
        self.samples = []          # (monotonic time, value)
        self.state = None
        self.lock = threading.Lock()
        self.connected = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect(host, port)
        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        client.subscribe(self.topic)
        self.connected.set()

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        with self.lock:
            if "state" in data:
                self.state = data["state"]
            value = data.get(self.field)
            if isinstance(value, (int, float)):
                self.samples.append((time.monotonic(), float(value)))

    def request(self):
        """Ask the plug to report its power now (not every plug answers this)."""
        self.client.publish(f"{self.topic}/get", json.dumps({self.field: "", "state": ""}))

    def since(self, t0):
        with self.lock:
            return [v for t, v in self.samples if t >= t0]

    def last(self):
        with self.lock:
            return self.samples[-1][1] if self.samples else None

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()


# ---------- bulbs ----------

async def snapshot(dev):
    light = light_module(dev)
    return {"on": dev.is_on, "brightness": light.brightness,
            "hsv": tuple(light.hsv), "color_temp": light.color_temp}


async def restore(dev, snap):
    light = light_module(dev)
    if snap["color_temp"]:
        await light.set_color_temp(snap["color_temp"])
    else:
        await light.set_hsv(*snap["hsv"][:3])
    await light.set_brightness(snap["brightness"])
    await (dev.turn_on() if snap["on"] else dev.turn_off())


async def apply(dev, mode, params):
    light = light_module(dev)
    if mode == "off":
        await dev.turn_off()
        return
    if not dev.is_on:
        await dev.turn_on()
    if mode == "white":
        await light.set_color_temp(params["color_temp"])
        await light.set_brightness(params["brightness"])
    else:
        await light.set_hsv(params["hue"], params["saturation"], params["brightness"])


# ---------- measuring ----------

async def measure(plug, settle, window):
    """Wait for the setting to settle, then collect readings for `window` seconds."""
    await asyncio.sleep(settle)
    t0 = time.monotonic()
    while time.monotonic() - t0 < window:
        plug.request()
        await asyncio.sleep(2)
    values = plug.since(t0)
    if values:
        return values, False
    last = plug.last()  # the plug only reports on change: the value is still the last one
    return ([last] if last is not None else []), True


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--plug", required=True, help="devices.json key of the Zigbee plug")
    p.add_argument("--lamps", nargs="+", required=True, help="devices.json keys or IPs of the bulbs behind it")
    p.add_argument("--settle", type=float, default=8, help="seconds to wait after each change (default 8)")
    p.add_argument("--window", type=float, default=15, help="seconds of readings per setting (default 15)")
    p.add_argument("--quick", action="store_true", help="small grid, for a first try")
    p.add_argument("--out", help="CSV path")
    args = p.parse_args()

    devices = load_json("devices.json")
    dash = load_json("dashboard.json")
    plug_cfg = devices.get(args.plug)
    if not plug_cfg or plug_cfg.get("type") != "zigbee":
        raise SystemExit(f"{args.plug!r} is not a zigbee device in config/devices.json")
    mq = dash.get("mqtt", {})
    lamp_hosts = resolve_lamps(args.lamps, devices)

    plug = PlugReader(mq.get("host", "localhost"), mq.get("port", 1883),
                      mq.get("base_topic", "zigbee2mqtt"), plug_cfg["id"])
    if not plug.connected.wait(5):
        raise SystemExit("could not connect to the MQTT broker")
    plug.request()
    await asyncio.sleep(2)
    if plug.state is not None and str(plug.state).upper() != "ON":
        raise SystemExit(f"plug {args.plug} is {plug.state}: switch it on first")
    print(f"[{now()}] plug {args.plug}: state {plug.state}, power {plug.last()} W")

    chain = CredentialChain()
    bulbs = []
    try:
        for name, host in lamp_hosts:
            dev = await connect_any(host, chain)
            bulbs.append((name, dev, await snapshot(dev)))
            print(f"[{now()}] bulb {name} ({host}): {dev.alias}")
    except Exception as e:
        print(f"[{now()}] bulb connection FAILED {e!r}\n  hint: {hint(e)}")
        for _, dev, _ in bulbs:
            await dev.disconnect()
        plug.stop()
        return

    grid = build_grid(args.quick)
    per_step = args.settle + args.window
    print(f"[{now()}] {len(grid)} settings, about {len(grid) * per_step / 60:.0f} min")

    out = args.out or f"bulb_power_{datetime.now():%Y%m%d_%H%M}.csv"
    fields = ["mode", "color_temp", "hue", "saturation", "brightness",
              "n_bulbs", "power_median_w", "power_mean_w", "power_stdev_w",
              "power_per_bulb_w", "samples", "carried_forward"]
    n = len(bulbs)

    print(f"{'mode':6} {'ct':>5} {'hue':>4} {'sat':>4} {'bri':>4} | {'W total':>8} {'W/bulb':>7} {'n':>3}")
    try:
        with open(out, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            for mode, params in grid:
                await asyncio.gather(*(apply(dev, mode, params) for _, dev, _ in bulbs))
                values, carried = await measure(plug, args.settle, args.window)
                if not values:
                    print(f"{mode:6} no readings from the plug, skipping")
                    continue
                med = statistics.median(values)
                row = {
                    "mode": mode,
                    "color_temp": params.get("color_temp", ""),
                    "hue": params.get("hue", ""),
                    "saturation": params.get("saturation", ""),
                    "brightness": params.get("brightness", ""),
                    "n_bulbs": n,
                    "power_median_w": round(med, 3),
                    "power_mean_w": round(statistics.mean(values), 3),
                    "power_stdev_w": round(statistics.pstdev(values), 3),
                    "power_per_bulb_w": round(med / n, 3),
                    "samples": len(values),
                    "carried_forward": int(carried),
                }
                writer.writerow(row)
                f.flush()
                print(f"{mode:6} {row['color_temp']!s:>5} {row['hue']!s:>4} {row['saturation']!s:>4} "
                      f"{row['brightness']!s:>4} | {med:8.2f} {med / n:7.2f} {len(values):3}"
                      f"{'  (last value, plug sent nothing new)' if carried else ''}")
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\ninterrupted")
    finally:
        print(f"[{now()}] restoring bulbs ...")
        for name, dev, snap in bulbs:
            try:
                await restore(dev, snap)
            except Exception as e:
                print(f"  {name}: restore failed {e!r}")
            await dev.disconnect()
        plug.stop()
        print(f"[{now()}] results in {os.path.abspath(out)}")


if __name__ == "__main__":
    asyncio.run(main())
