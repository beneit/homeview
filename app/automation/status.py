"""
The runtime status file: what the engine has actually been doing.

The engine lives in recorder.py but the UI lives in webservice.py, so the UI
cannot ask the engine anything directly. It does not need to: everything it
needs for *data* it can read itself (its own Zigbee client, its own InfluxDB
connection), and "Run now" is just a Zigbee publish. The only thing it cannot
reconstruct is what the engine *did* -- when each automation last fired, and
why one was skipped. That is what this file carries.

    logs/automations_status.json
    {
      "heartbeat": 1759658412.4,
      "started": 1759650000.0,
      "tick": 5.0,
      "config_error": null,
      "loaded": 3,
      "automations": {
        "auto_7fc3": {"last_fired": ..., "fire_count": 3, "last_skipped": null},
        "auto_91ab": {"last_fired": null, "fire_count": 0,
                      "last_skipped": {"at": ..., "reason": "..."}}
      }
    }

The heartbeat is the important field and the reason this file exists at all
rather than the status being inferred. With the engine in a separate process, a
dead recorder looks exactly like "nothing happened to trigger anything" --
which is indistinguishable from working correctly until the day you need it.
A heartbeat older than :data:`STALE_HEARTBEAT_SEC` lets the Actuators tab say
so out loud.

Same atomic-write discipline as the config file, minus the fsync: this is
written every few seconds and is disposable, so forcing it to the SD card each
time would cost wear for nothing. It lives under ``logs/`` precisely because it
is derived state, not configuration -- nobody should ever hand-edit it.
"""

import json
import logging
import os
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join("logs", "automations_status.json")

# Heartbeat older than this means the engine is not running.
STALE_HEARTBEAT_SEC = 30.0


class StatusWriter:
    """
    Accumulates engine facts and flushes them to disk at a bounded rate.

    Args:
        path (str): status file location.
        min_write_interval (float): a routine heartbeat is written at most this
            often. Anything the user is waiting to see -- a fire, a skip, a
            config error -- bypasses the throttle so the UI updates on its next
            2-second poll rather than whenever the heartbeat happens to land.
    """

    def __init__(self, path=DEFAULT_PATH, min_write_interval=5.0, tick=None):
        self.path = path
        self.min_write_interval = min_write_interval
        self._lock = threading.Lock()
        self._last_write = 0.0
        self._state = {
            "heartbeat": None,
            "started": time.time(),
            "tick": tick,
            "config_error": None,
            "loaded": 0,
            "automations": {},
        }

    # ------------------------------------------------------------------ #
    #  Recording                                                         #
    # ------------------------------------------------------------------ #
    def _entry(self, auto_id):
        return self._state["automations"].setdefault(
            auto_id, {"last_fired": None, "fire_count": 0, "last_skipped": None})

    def record_fire(self, auto_id, detail="", timestamp=None):
        with self._lock:
            entry = self._entry(auto_id)
            entry["last_fired"] = time.time() if timestamp is None else timestamp
            entry["fire_count"] = entry.get("fire_count", 0) + 1
            entry["last_detail"] = detail
            entry["last_skipped"] = None
        self.flush(force=True)

    def record_skip(self, auto_id, reason, timestamp=None):
        """
        Note that a trigger fired but the automation did not run.

        Surfacing the reason is the whole point: "skipped, Living Room
        Temperature stale (14 min)" tells the user a sensor battery died.
        Silence tells them nothing.
        """
        with self._lock:
            entry = self._entry(auto_id)
            entry["last_skipped"] = {
                "at": time.time() if timestamp is None else timestamp,
                "reason": reason,
            }
        self.flush(force=True)

    def set_config_error(self, message):
        with self._lock:
            changed = self._state.get("config_error") != message
            self._state["config_error"] = message
        self.flush(force=changed)

    def set_loaded(self, count, known_ids=None):
        """
        Record how many automations are armed, and forget deleted ones.

        Without the prune, the file would accumulate an entry per automation
        the user ever created.
        """
        with self._lock:
            self._state["loaded"] = count
            if known_ids is not None:
                keep = set(known_ids)
                self._state["automations"] = {
                    k: v for k, v in self._state["automations"].items() if k in keep
                }
        self.flush(force=True)

    def heartbeat(self):
        with self._lock:
            self._state["heartbeat"] = time.time()
        self.flush()

    # ------------------------------------------------------------------ #
    #  Writing                                                           #
    # ------------------------------------------------------------------ #
    def flush(self, force=False):
        now = time.time()
        with self._lock:
            if not force and (now - self._last_write) < self.min_write_interval:
                return False
            self._state["heartbeat"] = self._state["heartbeat"] or now
            payload = json.dumps(self._state, indent=2)
            self._last_write = now
        try:
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".status-", suffix=".tmp", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self.path)
            return True
        except Exception as e:
            # Never let a status-file problem stop the engine: this file is a
            # convenience for the UI, not part of the control path.
            logger.warning(f"Could not write {self.path}: {e}")
            return False


# ---------------------------------------------------------------------- #
#  Reading (webservice side)                                             #
# ---------------------------------------------------------------------- #
def read_status(path=DEFAULT_PATH):
    """
    Read the status file, tolerating absence and corruption.

    Returns:
        dict: the parsed file plus two computed convenience fields,
        ``engine_alive`` (bool) and ``heartbeat_age`` (seconds or None).
        A missing file yields ``engine_alive: False``, which is the correct
        reading: the engine has never run since the file would otherwise exist.
    """
    empty = {
        "heartbeat": None, "started": None, "tick": None,
        "config_error": None, "loaded": 0, "automations": {},
        "engine_alive": False, "heartbeat_age": None,
    }
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return empty
    except (json.JSONDecodeError, OSError) as e:
        logger.debug(f"Cannot read {path}: {e}")
        return empty
    if not isinstance(data, dict):
        return empty

    out = dict(empty)
    out.update(data)
    heartbeat = out.get("heartbeat")
    if isinstance(heartbeat, (int, float)):
        age = max(0.0, time.time() - heartbeat)
        out["heartbeat_age"] = age
        out["engine_alive"] = age <= STALE_HEARTBEAT_SEC
    if not isinstance(out.get("automations"), dict):
        out["automations"] = {}
    return out


def automation_status(status, auto_id):
    """One automation's entry, with the blanks filled in."""
    entry = (status.get("automations") or {}).get(auto_id) or {}
    return {
        "last_fired": entry.get("last_fired"),
        "fire_count": entry.get("fire_count", 0),
        "last_detail": entry.get("last_detail", ""),
        "last_skipped": entry.get("last_skipped"),
    }
