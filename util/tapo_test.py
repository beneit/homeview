"""
Tapo smart bulb test script.

Connects to Tapo bulbs over the local network (python-kasa), prints everything
the app could need (identity, firmware, state, capabilities, raw device info)
and optionally exercises them. Every test restores the bulb's previous state.

Requires:
    pip install python-kasa      # >= 0.7

Credentials are your TP-Link / Tapo app account. They are read from the
"tapo" block of config/dashboard.json, else from env vars
(TAPO_USERNAME / TAPO_PASSWORD), else you get prompted.

Usage:
    python util/tapo_test.py --discover                      # find bulbs by broadcast
    python util/tapo_test.py 192.168.1.50 192.168.1.51       # dump info
    python util/tapo_test.py 192.168.1.50 --toggle           # off/on (or on/off) and back
    python util/tapo_test.py 192.168.1.50 --light            # brightness/colour/temp and back
    python util/tapo_test.py 192.168.1.50 --raw              # also print raw device JSON
    python util/tapo_test.py 192.168.1.50 --wait-online 180  # measure seconds from power-on at
                                                             # the wall until the bulb answers
"""

import argparse
import asyncio
import getpass
import json
import os
import time
from datetime import datetime

import ipaddress

from kasa import Credentials, Discover, Module
from kasa.exceptions import AuthenticationError

PAUSE = 2.0  # seconds to look at each test step


def now():
    return datetime.now().strftime("%H:%M:%S")


CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "dashboard.json")


def config_credentials():
    """(username, password) from config/dashboard.json, None where missing or a placeholder."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            block = json.load(f).get("tapo") or {}
    except (OSError, ValueError) as e:
        print(f"[{now()}] could not read {os.path.normpath(CONFIG_PATH)}: {e}")
        return None, None

    def clean(v):
        return v if isinstance(v, str) and v and not v.startswith("REPLACE_WITH") else None
    return clean(block.get("username")), clean(block.get("password"))


def credential_sources():
    """Yield (label, Credentials) in order: config, env vars, prompt."""
    cfg_user, cfg_pw = config_credentials()
    if cfg_user and cfg_pw:
        yield "config/dashboard.json", Credentials(cfg_user, cfg_pw)
    env_user, env_pw = os.environ.get("TAPO_USERNAME"), os.environ.get("TAPO_PASSWORD")
    if env_user and env_pw:
        yield "environment", Credentials(env_user, env_pw)
    user = input("Tapo account email: ")
    yield "prompt", Credentials(user, getpass.getpass("Tapo account password: "))


class CredentialChain:
    """Current credentials; next() moves to the next source after an auth failure."""

    def __init__(self):
        self._it = credential_sources()
        self.next()

    def next(self):
        try:
            self.label, self.creds = next(self._it)
        except StopIteration:
            return False
        print(f"[{now()}] using Tapo credentials from {self.label} ({self.creds.username})")
        return True


def is_auth_error(e):
    return isinstance(e, AuthenticationError) or "auth" in repr(e).lower()


async def connect_any(host, chain):
    """connect() with the chain's credentials, moving down the chain on auth errors."""
    while True:
        try:
            return await connect(host, chain.creds)
        except Exception as e:
            if not is_auth_error(e):
                raise
            print(f"[{now()}] {host}: credentials from {chain.label} rejected ({e!r})")
            if not chain.next():
                raise


async def connect(host, creds):
    dev = await Discover.discover_single(host, credentials=creds)
    try:
        await dev.update()
    except Exception:
        await dev.disconnect()
        raise
    return dev


def light_module(dev):
    return dev.modules.get(Module.Light) if hasattr(dev, "modules") else None


def light_caps(light):
    def has(name):
        if hasattr(light, "has_feature"):
            try:
                return light.has_feature(name)
            except Exception:
                pass
        return {"brightness": getattr(light, "is_dimmable", False),
                "hsv": getattr(light, "is_color", False),
                "color_temp": getattr(light, "is_variable_color_temp", False)}.get(name, False)
    return {k: has(k) for k in ("brightness", "hsv", "color_temp")}


def ct_range(light):
    f = light.get_feature("color_temp") if hasattr(light, "get_feature") else None
    if f is not None:
        return f.minimum_value, f.maximum_value
    return tuple(light.valid_temperature_range)


def dump(dev, raw=False):
    print("=" * 60)
    print(f"[{now()}] {dev.host}")
    print("-" * 60)
    print("Identity")
    for label, attr in [("alias", "alias"), ("model", "model"), ("device_type", "device_type"),
                        ("mac", "mac"), ("device_id", "device_id"), ("hw_info", "hw_info"),
                        ("rssi", "rssi"), ("time", "time")]:
        try:
            print(f"  {label:12} {getattr(dev, attr)}")
        except Exception as e:
            print(f"  {label:12} <n/a: {e}>")

    print("State")
    print(f"  {'is_on':12} {dev.is_on}")
    light = light_module(dev)
    if light:
        caps = light_caps(light)
        print(f"  {'capabilities':12} {caps}")
        if caps["brightness"]:
            print(f"  {'brightness':12} {light.brightness}")
        if caps["hsv"]:
            print(f"  {'hsv':12} {light.hsv}")
        if caps["color_temp"]:
            print(f"  {'color_temp':12} {light.color_temp}  range {ct_range(light)}")
    else:
        print("  (no Light module)")

    print("Modules")
    print("  " + ", ".join(str(m) for m in dev.modules))

    print("Features (id: value)")
    for fid, f in dev.features.items():
        try:
            val = f.value
        except Exception as e:
            val = f"<err {e}>"
        unit = getattr(f, "unit", None) or ""
        print(f"  {fid:28} {val} {unit}".rstrip())

    if raw:
        print("Raw device info")
        info = getattr(dev, "internal_state", None) or getattr(dev, "sys_info", {})
        print(json.dumps(info, indent=2, default=str))


async def test_toggle(dev):
    was_on = dev.is_on
    print(f"[{now()}] toggle test, currently {'on' if was_on else 'off'}")
    for step in (not was_on, was_on):
        t = time.monotonic()
        await (dev.turn_on() if step else dev.turn_off())
        print(f"  -> {'on' if step else 'off'}  ({(time.monotonic() - t) * 1000:.0f} ms)")
        await asyncio.sleep(PAUSE)
    await dev.update()
    print(f"  restored, is_on={dev.is_on}")


async def test_light(dev):
    light = light_module(dev)
    if not light:
        print("  no Light module, skipping light test")
        return
    caps = light_caps(light)
    was_on = dev.is_on
    orig_b = light.brightness if caps["brightness"] else None
    orig_hsv = light.hsv if caps["hsv"] else None
    orig_ct = light.color_temp if caps["color_temp"] else None
    print(f"[{now()}] light test (b={orig_b} hsv={orig_hsv} ct={orig_ct})")

    if not was_on:
        await dev.turn_on()
    try:
        if caps["brightness"]:
            for b in (10, 100):
                await light.set_brightness(b)
                print(f"  brightness {b}")
                await asyncio.sleep(PAUSE)
        if caps["hsv"]:
            for hue, name in ((0, "red"), (120, "green"), (240, "blue")):
                await light.set_hsv(hue, 100, 80)
                print(f"  colour {name}")
                await asyncio.sleep(PAUSE)
        if caps["color_temp"]:
            lo, hi = ct_range(light)
            for ct in (lo, hi):
                await light.set_color_temp(ct)
                print(f"  color_temp {ct}K")
                await asyncio.sleep(PAUSE)
    finally:
        # Restore: a colour temp > 0 means the bulb was in white mode, else colour mode.
        if orig_ct:
            await light.set_color_temp(orig_ct)
        elif orig_hsv:
            await light.set_hsv(*orig_hsv[:3])
        if orig_b is not None:
            await light.set_brightness(orig_b)
        if not was_on:
            await dev.turn_off()
        await dev.update()
        print(f"  restored, is_on={dev.is_on}")


async def wait_online(host, chain, timeout):
    """
    Measure how long the bulb takes to answer after power returns.

    1. switch the bulb off at the wall and leave it off
    2. wait until the script says it is offline
    3. press Enter at the same moment you switch it back on
    The time is counted from the Enter key.
    """
    dev = await connect_any(host, chain)
    print(f"[{now()}] {host} ({dev.alias}) connected. Switch it OFF at the wall now and leave it off.")
    try:
        while True:  # wait for it to drop
            try:
                await asyncio.wait_for(dev.update(), timeout=2)
                await asyncio.sleep(0.5)
            except Exception:
                break
        print(f"[{now()}] {host} is offline.")
        await asyncio.to_thread(input, "Press Enter at the moment you switch it back ON ... ")
        start = time.monotonic()
        print(f"[{now()}] power on, polling for {timeout}s ...")
        while time.monotonic() - start < timeout:
            try:
                await asyncio.wait_for(dev.update(), timeout=2)
                print(f"[{now()}] {host} answered after {time.monotonic() - start:.1f}s "
                      f"(is_on={dev.is_on})")
                return
            except Exception:
                await asyncio.sleep(0.2)
        print(f"[{now()}] {host}: no answer within {timeout}s")
    finally:
        await dev.disconnect()


async def discover(chain):
    print(f"[{now()}] discovering (broadcast) ...")
    found = await Discover.discover(credentials=chain.creds)
    if not found:
        print("  nothing found (broadcast may be blocked; try IPs directly)")
    for host, dev in found.items():
        try:
            try:
                await dev.update()
            except Exception as e:
                if not is_auth_error(e):
                    raise
                await dev.disconnect()
                dev = await connect_any(host, chain)
            print(f"  {host:16} {dev.model:10} {dev.alias}")
        except Exception as e:
            print(f"  {host:16} found but update failed: {e!r}")
        finally:
            await dev.disconnect()


def hint(e):
    s = repr(e).lower()
    if "resolve hostname" in s:
        return "not an IP address / known hostname (did you pass a placeholder like IP1?)"
    if "auth" in s or "credential" in s or "login" in s:
        return "check the Tapo account email/password"
    if "unsupported" in s or "protocol" in s or "encrypt" in s:
        return "device not supported by this python-kasa version (firmware too new/old?)"
    if "timeout" in s or "unreachable" in s or "connect" in s:
        return "not reachable: wrong IP, bulb powered off, or different network"
    return "unknown error"


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("hosts", nargs="*", help="bulb IP addresses")
    p.add_argument("--discover", action="store_true", help="broadcast discovery")
    p.add_argument("--toggle", action="store_true", help="switch off/on and back")
    p.add_argument("--light", action="store_true", help="cycle brightness/colour/temp and restore")
    p.add_argument("--raw", action="store_true", help="print raw device JSON")
    p.add_argument("--wait-online", type=int, metavar="SEC", help="measure power-up time")
    args = p.parse_args()

    for host in args.hosts:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            print(f"[{now()}] note: {host!r} is not an IP address, trying it as a hostname")

    chain = CredentialChain()

    if args.discover:
        await discover(chain)

    for host in args.hosts:
        if args.wait_online:
            await wait_online(host, chain, args.wait_online)
            continue
        dev = None
        try:
            t = time.monotonic()
            dev = await connect_any(host, chain)
            print(f"[{now()}] connected to {host} in {(time.monotonic() - t) * 1000:.0f} ms")
            dump(dev, raw=args.raw)
            if args.toggle:
                await test_toggle(dev)
            if args.light:
                await test_light(dev)
        except Exception as e:
            print(f"[{now()}] {host}: FAILED {e!r}\n  hint: {hint(e)}")
        finally:
            if dev:
                await dev.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
