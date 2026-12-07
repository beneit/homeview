"""
Migrate config/ to the devices design (designs/devices-design.md, step 4).

What changes:

    devices.json      a switch's "state": "onoff" becomes "state_on": "onoff";
                      a sensor with Temperature and Humidity gets DewPoint and
                      AbsoluteHumidity listed (they used to be added
                      implicitly; now only listed fields are computed)
    automations.json  triggers and conditions on a switch's "state" move to
                      "state_on", and "ON"/"OFF" become 1/0
    floorplan.json    a switch bound to "state" is bound to "state_on"

Nothing else is touched, and the order of everything is kept. Run it once per
installation (the Pi has its own config/):

    python3 util/migrate_devices_config.py            # show what would change
    python3 util/migrate_devices_config.py --write    # change it; keeps a .bak

Running it again finds nothing to do.
"""

import argparse
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DERIVED = (("DewPoint", "C"), ("AbsoluteHumidity", "g/m3"))


def _load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def migrate_devices(devices, notes):
    """Returns (new devices, set of nodes whose "state" became "state_on")."""
    switched = set()
    out = {}
    for node, cfg in devices.items():
        cfg = dict(cfg)
        measurements = cfg.get("measurements")
        if isinstance(measurements, dict):
            if not measurements:
                notes.append(f"devices.json: '{node}' has \"measurements\": {{}}, which no "
                             f"longer means \"everything\"; list its fields by hand")
            new = {}
            for field, unit in measurements.items():
                if field == "state":
                    new["state_on"] = "onoff"
                    switched.add(node)
                    notes.append(f"devices.json: '{node}': state -> state_on")
                else:
                    new[field] = unit
            low = {k.lower(): k for k in new}
            if "temperature" in low and "humidity" in low:
                missing = [(n, u) for n, u in DERIVED if n.lower() not in low]
                if missing:
                    items = list(new.items())
                    at = [k.lower() for k, _ in items].index("humidity") + 1
                    new = dict(items[:at] + missing + items[at:])
                for name, _ in missing:
                    notes.append(f"devices.json: '{node}': lists {name} (was implicit)")
            cfg["measurements"] = new
        out[node] = cfg
    return out, switched


def _onoff(value):
    if isinstance(value, str) and value.strip().upper() in ("ON", "OFF"):
        return 1 if value.strip().upper() == "ON" else 0
    if isinstance(value, bool):
        return 1 if value else 0
    return value


def _fix_ref(obj, switched, what, notes, value_keys):
    if not isinstance(obj, dict):
        return
    if obj.get("device") in switched and obj.get("field") == "state":
        obj["field"] = "state_on"
        for key in value_keys:
            if key in obj and obj[key] is not None:
                obj[key] = _onoff(obj[key])
        notes.append(f"{what}: {obj['device']}.state -> state_on")


def migrate_automations(doc, switched, notes):
    for automation in doc.get("automations") or []:
        what = f"automations.json: {automation.get('name', automation.get('id'))!r}"
        _fix_ref(automation.get("trigger"), switched, what, notes, ("to", "from", "value"))
        for condition in automation.get("conditions") or []:
            _fix_ref(condition, switched, what, notes, ("value",))
    return doc


def migrate_floorplan(doc, switched, notes):
    for element in doc.get("elements") or []:
        bind = element.get("bind")
        if element.get("kind") == "switch" and isinstance(bind, dict) \
                and bind.get("node") in switched and bind.get("field") == "state":
            bind["field"] = "state_on"
            notes.append(f"floorplan.json: {element.get('id')}: state -> state_on")
    return doc


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=os.path.join(ROOT, "config"),
                   help="the config folder (default: config/ of this repository)")
    p.add_argument("--write", action="store_true", help="write the changes (keeps .bak copies)")
    args = p.parse_args(argv)

    paths = {name: os.path.join(args.config, f"{name}.json")
             for name in ("devices", "automations", "floorplan")}
    if not os.path.exists(paths["devices"]):
        sys.exit(f"{paths['devices']} does not exist")

    notes = []
    devices, switched = migrate_devices(_load(paths["devices"]), notes)
    # A switch already migrated still needs its references checked.
    switched |= {node for node, cfg in devices.items()
                 if "state_on" in (cfg.get("measurements") or {})}
    docs = {"devices": devices}
    if os.path.exists(paths["automations"]):
        docs["automations"] = migrate_automations(_load(paths["automations"]), switched, notes)
    if os.path.exists(paths["floorplan"]):
        docs["floorplan"] = migrate_floorplan(_load(paths["floorplan"]), switched, notes)

    if not notes:
        print("Nothing to migrate.")
        return 0
    for note in notes:
        print(" ", note)
    if not args.write:
        print("\nDry run. Run again with --write to apply.")
        return 0
    for name, doc in docs.items():
        path = paths[name]
        if _load(path) == doc:
            continue
        shutil.copyfile(path, path + ".bak")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=4, ensure_ascii=False)
            f.write("\n")
        print(f"wrote {path} (previous version: {os.path.basename(path)}.bak)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
