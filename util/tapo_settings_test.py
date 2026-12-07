"""
Tapo device-setting test script.

Checks whether a bulb accepts a change to a device-info setting through a raw
set_device_info request, the way homeview would write device_settings.
For each bulb and each setting:

    read -> write the opposite value -> report errors -> read again
         -> report whether it changed -> write the original value back -> read

Defaults to the two settings python-kasa has no module for on the L430C.

Credentials: same as util/tapo_test.py (config/dashboard.json "tapo" block,
then TAPO_USERNAME / TAPO_PASSWORD, then a prompt).

Usage:
    python util/tapo_settings_test.py 192.168.178.39
    python util/tapo_settings_test.py 192.168.178.39 192.168.178.40
    python util/tapo_settings_test.py 192.168.178.39 --keys auto_biorhythm_light_enable
"""

import argparse
import asyncio

from tapo_test import CredentialChain, connect_any, hint, now

DEFAULT_KEYS = ["auto_biorhythm_light_enable", "dynamic_light_effect_enable"]
SETTLE = 1.5  # seconds between write and read-back


async def read_info(dev):
    resp = await dev._query_helper("get_device_info")
    return resp.get("get_device_info", resp)  # the answer comes keyed by method name


async def write_info(dev, params):
    return await dev._query_helper("set_device_info", params)


async def test_key(dev, key):
    print(f"  {key}")
    info = await read_info(dev)
    if key not in info:
        print(f"    not in get_device_info, skipping")
        return
    original = info[key]
    target = (not original) if isinstance(original, bool) else original
    if not isinstance(original, bool):
        print(f"    value {original!r} is not a bool, only re-writing it unchanged")
    print(f"    before:     {original!r}")

    try:
        resp = await write_info(dev, {key: target})
        print(f"    write {target!r}: accepted (response {resp!r})")
    except Exception as e:
        print(f"    write {target!r}: ERROR {e!r}")
        return

    await asyncio.sleep(SETTLE)
    after = (await read_info(dev)).get(key)
    changed = after != original
    print(f"    after:      {after!r}  -> {'CHANGED' if changed else 'unchanged'}")

    if changed:
        try:
            await write_info(dev, {key: original})
            await asyncio.sleep(SETTLE)
            restored = (await read_info(dev)).get(key)
            ok = "ok" if restored == original else "NOT RESTORED, set it back in the Tapo app"
            print(f"    restored:   {restored!r}  ({ok})")
        except Exception as e:
            print(f"    restore: ERROR {e!r}  -- set it back in the Tapo app")


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("hosts", nargs="+", help="bulb IP addresses")
    p.add_argument("--keys", nargs="+", default=DEFAULT_KEYS, help="get_device_info keys to test")
    args = p.parse_args()

    chain = CredentialChain()
    for host in args.hosts:
        dev = None
        try:
            dev = await connect_any(host, chain)
            print(f"[{now()}] {host} ({dev.alias}, fw {dev.hw_info.get('sw_ver')})")
            for key in args.keys:
                await test_key(dev, key)
        except Exception as e:
            print(f"[{now()}] {host}: FAILED {e!r}\n  hint: {hint(e)}")
        finally:
            if dev:
                await dev.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
