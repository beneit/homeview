"""
config/modes.json: the file, and both processes' handle on it.

The web service writes the file (the app's "save as mode", rename, ...), the
recorder only reads it. Both reload it when its ``(st_mtime_ns, st_size)``
changes, checked before every use, so saving is deploying. Writes are atomic
and a bad entry costs that entry, not the file (as app/automation/store.py).

:class:`ModeStore` is also what the command dispatcher asks for group specs
(``devices.modes``), see app/devices/commands.py.
"""

import json
import logging
import os
import re
import tempfile
import threading

from app.automation.store import file_signature
from app.modes import core, schema

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join("config", "modes.json")


def load(path, device_config=None, caps=None):
    """``(groups, errors, signature)``; a missing file is "no modes yet"."""
    signature = file_signature(path)
    if signature is None:
        return [], [], None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        return [], [f"{path} is not valid JSON: {e}"], signature
    except OSError as e:
        return [], [f"cannot read {path}: {e}"], signature
    groups, errors = schema.validate_document(data, device_config, caps)
    return groups, errors, signature


def save(groups, path):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    document = {"version": schema.DOCUMENT_VERSION, "groups": groups}
    text = json.dumps(document, indent=4, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".modes-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return file_signature(path)


def slug(name, taken=(), fallback="mode"):
    """A readable id from a name: "Evening light" -> "evening_light"."""
    base = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")[:32] or fallback
    if not base[0].isalpha():
        base = f"{fallback}_{base}"[:32]
    candidate, n = base, 2
    while candidate in taken:
        candidate = f"{base}_{n}"
        n += 1
    return candidate


class StoreError(ValueError):
    """A change the store refuses; the message is for the user."""


class ModeStore:
    """
    The groups and their modes, plus the file behind them.

    Args:
        path (str): config/modes.json.
        devices (app.devices.Devices): config, capabilities and live state.
    """

    def __init__(self, path=DEFAULT_PATH, devices=None):
        self.path = path
        self.devices = devices
        self._groups = []
        self._errors = []
        self._signature = None
        self._lock = threading.RLock()
        self.reload()

    # -- reading ------------------------------------------------------- #
    def _caps(self):
        if self.devices is None:
            return None
        return {node: device.capabilities() for node, device in self.devices.items()}

    def _device_config(self):
        return self.devices.config if self.devices is not None else None

    def reload(self):
        with self._lock:
            groups, errors, signature = load(self.path, self._device_config(), self._caps())
            if errors and not groups and self._groups and signature is not None \
                    and any("not valid JSON" in e for e in errors):
                # A half-typed hand edit: keep what worked until it is fixed.
                self._errors = errors
                self._signature = signature
            else:
                self._groups, self._errors, self._signature = groups, errors, signature
            for error in errors:
                logger.error(f"modes: {error}")

    def reload_if_changed(self):
        if file_signature(self.path) != self._signature:
            self.reload()

    @property
    def errors(self):
        return list(self._errors)

    def config_version(self):
        sig = self._signature
        return f"{sig[0]}-{sig[1]}" if sig else "none"

    def snapshot(self):
        with self._lock:
            return json.loads(json.dumps(self._groups))

    def group(self, group_id):
        with self._lock:
            for group in self._groups:
                if group["id"] == group_id:
                    return json.loads(json.dumps(group))
        return None

    def group_of(self, node):
        """The group a device belongs to, or None."""
        with self._lock:
            for group in self._groups:
                if node in group["devices"]:
                    return group["id"]
        return None

    # -- live ---------------------------------------------------------- #
    def live_of(self, node):
        return self.devices.live(node) if self.devices is not None else None

    def state(self, group_id):
        group = self.group(group_id)
        return core.group_state(group, self.live_of) if group else None

    # -- commands ------------------------------------------------------ #
    def dispatch(self, spec, source=""):
        """
        Carry out a group spec (``{"group", "mode"}`` / ``{"group",
        "command"}``). Returns how many device commands were handed over.
        """
        who = source or "modes"
        self.reload_if_changed()
        norm, error = schema.validate_spec(spec)
        if norm is None:
            logger.error(f"{who}: group command {spec}: {error}")
            return 0
        group = self.group(norm["group"])
        if group is None:
            logger.error(f"{who}: unknown group {norm['group']!r}")
            return 0
        try:
            mode_id, commands = core.plan(group, norm, self.live_of)
        except ValueError as e:
            logger.error(f"{who}: {e}")
            return 0
        what = f"mode {mode_id!r}" if mode_id else norm.get("command", "apply")
        logger.info(f"{who}: group {group['id']!r} -> {what}")
        return core.send(self.devices, commands, source=who)

    # -- changes (web service) ----------------------------------------- #
    def _commit(self, groups):
        """Validate everything, write, then take it over."""
        checked, errors = schema.validate_document(
            {"version": schema.DOCUMENT_VERSION, "groups": groups},
            self._device_config(), self._caps())
        if errors:
            raise StoreError("; ".join(errors))
        with self._lock:
            self._signature = save(checked, self.path)
            self._groups = checked
            self._errors = []

    def _find(self, groups, group_id):
        for group in groups:
            if group["id"] == group_id:
                return group
        raise StoreError(f"no group {group_id!r}")

    def _current_settings(self, nodes):
        caps = self._caps() or {}
        out = {}
        for node in nodes:
            record = core.device_record(self.live_of(node))
            if record is None:
                raise StoreError(f"the state of {node} is not known yet; "
                                 f"try again when it has reported")
            out[node] = core.setting_from_record(record, caps.get(node))
        return out

    def create_group(self, name, devices):
        with self._lock:
            groups = self.snapshot()
            group_id = slug(name, {g["id"] for g in groups}, "group")
            groups.append({"id": group_id, "name": str(name).strip() or group_id,
                           "devices": list(devices or []), "modes": []})
            self._commit(groups)
            return group_id

    def update_group(self, group_id, name=None, devices=None):
        """Rename, or change the devices: a device added gets its current
        state in every mode, a device removed loses its settings."""
        with self._lock:
            groups = self.snapshot()
            group = self._find(groups, group_id)
            if name is not None:
                group["name"] = str(name).strip() or group["name"]
            if devices is not None:
                devices = list(devices)
                added = [d for d in devices if d not in group["devices"]]
                current = self._current_settings(added)
                for mode in group["modes"]:
                    mode["settings"] = {d: mode["settings"].get(d, current.get(d))
                                        for d in devices}
                group["devices"] = devices
            self._commit(groups)

    def delete_group(self, group_id):
        with self._lock:
            groups = [g for g in self.snapshot() if g["id"] != group_id]
            self._commit(groups)

    def save_mode(self, group_id, name=None, mode_id=None):
        """
        Store the devices' current state as a mode: a new one (``name``), or
        again into an existing one (``mode_id``). Returns the mode id.
        """
        with self._lock:
            groups = self.snapshot()
            group = self._find(groups, group_id)
            settings = self._current_settings(group["devices"])
            if mode_id is not None:
                mode = core.find_mode(group, mode_id)
                if mode is None:
                    raise StoreError(f"group {group_id!r} has no mode {mode_id!r}")
                mode["settings"] = settings
                if name:
                    mode["name"] = str(name).strip()
            else:
                if not str(name or "").strip():
                    raise StoreError("a new mode needs a name")
                mode_id = slug(name, {m["id"] for m in group["modes"]})
                group["modes"].append({"id": mode_id, "name": str(name).strip(),
                                       "settings": settings})
            self._commit(groups)
            return mode_id

    def rename_mode(self, group_id, mode_id, name):
        with self._lock:
            groups = self.snapshot()
            mode = core.find_mode(self._find(groups, group_id), mode_id)
            if mode is None:
                raise StoreError(f"group {group_id!r} has no mode {mode_id!r}")
            if not str(name or "").strip():
                raise StoreError("the name is empty")
            mode["name"] = str(name).strip()
            self._commit(groups)

    def delete_mode(self, group_id, mode_id):
        with self._lock:
            groups = self.snapshot()
            group = self._find(groups, group_id)
            group["modes"] = [m for m in group["modes"] if m["id"] != mode_id]
            self._commit(groups)

    def move_mode(self, group_id, mode_id, offset):
        with self._lock:
            groups = self.snapshot()
            modes = self._find(groups, group_id)["modes"]
            ids = [m["id"] for m in modes]
            if mode_id not in ids:
                raise StoreError(f"group {group_id!r} has no mode {mode_id!r}")
            i = ids.index(mode_id)
            j = max(0, min(len(modes) - 1, i + int(offset)))
            modes.insert(j, modes.pop(i))
            self._commit(groups)
