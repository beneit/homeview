"""
Reading and writing config/automations.json.

Ownership: the webservice writes this file, the recorder only reads it. Both
use :func:`load`; only the webservice uses :class:`AutomationStore`.

Two properties matter more than they might appear to.

**Writes are atomic.** The file is written to a sibling temp file, flushed,
fsynced and then :func:`os.replace`-d over the real path. ``os.replace`` is an
atomic rename at the filesystem level, so a reader can only ever see the
complete old file or the complete new one -- never a half-written one. Without
this, the recorder's reload could land in the middle of a save and hit a
``JSONDecodeError`` on a file that is actually fine a millisecond later.

**A bad file never disarms the engine.** :func:`load` returns whatever parsed
plus a list of problems. The caller keeps its previous set on failure, which
means a hand-edited typo costs you one automation and a log line, not your
whole installation.

Change detection uses the file *signature* -- ``(st_mtime_ns, st_size)`` from a
single ``stat()`` call, which costs microseconds and reads no contents, so the
recorder can check it on every tick. ``st_mtime_ns`` rather than ``st_mtime``
because some filesystems store modification times at one-second resolution,
and two saves within the same second would then look identical.
"""

import json
import logging
import os
import secrets
import tempfile
import threading

from app.automation import schema

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join("config", "automations.json")


# ---------------------------------------------------------------------- #
#  File primitives                                                       #
# ---------------------------------------------------------------------- #
def file_signature(path):
    """
    A cheap value that changes whenever the file does.

    Returns:
        tuple | None: ``(st_mtime_ns, st_size)``, or None if the file is absent.
    """
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning(f"Cannot stat {path}: {e}")
        return None
    return st.st_mtime_ns, st.st_size


def load(path=DEFAULT_PATH, catalog=None):
    """
    Read and validate the document.

    Returns:
        tuple: ``(automations, errors, signature)``. A missing file is not an
        error -- it means "no automations yet" -- so a fresh install starts
        quietly rather than logging a problem the user cannot fix.
    """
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

    automations, errors = schema.validate_document(data, catalog)
    return automations, errors, signature


def save(automations, path=DEFAULT_PATH):
    """
    Write the document atomically. Returns the new signature.

    The output is indented and key-ordered so that a diff of two versions shows
    what actually changed, which matters because this file is meant to stay
    hand-editable.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    document = {
        "version": schema.DOCUMENT_VERSION,
        "automations": [_ordered(a) for a in automations],
    }
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"

    fd, tmp = tempfile.mkstemp(prefix=".automations-", suffix=".tmp", dir=directory)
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


_KEY_ORDER = ("id", "name", "enabled", "notes", "min_interval_sec",
              "trigger", "conditions", "actions")


def _ordered(automation):
    """Stable key order, so saves produce readable diffs."""
    out = {k: automation[k] for k in _KEY_ORDER if k in automation}
    for key in sorted(automation):
        out.setdefault(key, automation[key])
    return out


def new_id(existing=()):
    """
    A short, collision-checked identifier, e.g. 'auto_7fc3a1'.

    Callers inside this module always pass the ids already in use, so the
    check is what guarantees uniqueness; three bytes rather than two is for
    the callers that do not, where 16 bits of randomness would collide
    noticeably once a few hundred ids exist.
    """
    taken = set(existing)
    for _ in range(100):
        candidate = f"auto_{secrets.token_hex(3)}"
        if candidate not in taken:
            return candidate
    return f"auto_{secrets.token_hex(8)}"


# ---------------------------------------------------------------------- #
#  The webservice's handle on the file                                   #
# ---------------------------------------------------------------------- #
class AutomationStore:
    """
    In-memory list of automations plus the file behind it.

    Every mutator validates, writes the whole document, and only then updates
    the in-memory copy -- so a rejected edit leaves both the file and the
    process exactly as they were. The engine in the recorder notices the new
    file within one tick, so saving *is* deploying.

    Flask serves requests on several threads, hence the lock.
    """

    def __init__(self, path=DEFAULT_PATH, device_config=None, catalog=None):
        self.path = path
        self.device_config = device_config or {}
        self.catalog = catalog
        self._automations = []
        self._errors = []
        self._signature = None
        self._lock = threading.RLock()
        self.reload()

    # -- reading ------------------------------------------------------- #
    def reload(self):
        """Re-read the file unconditionally."""
        automations, errors, signature = load(self.path, self.catalog)
        with self._lock:
            if errors and not automations and self._automations:
                # Keep what we had; a broken file must not empty the UI.
                self._errors = errors
                logger.error(f"Keeping previous automations; {self.path}: "
                             f"{'; '.join(errors)}")
                return list(self._automations)
            self._automations = automations
            self._errors = errors
            self._signature = signature
        for message in errors:
            logger.error(f"{self.path}: {message}")
        return list(automations)

    def reload_if_changed(self):
        """Re-read only if the file changed since we last looked."""
        if file_signature(self.path) != self._signature:
            self.reload()
            return True
        return False

    def snapshot(self):
        with self._lock:
            return [dict(a) for a in self._automations]

    def get(self, auto_id):
        with self._lock:
            for automation in self._automations:
                if automation["id"] == auto_id:
                    return dict(automation)
        return None

    @property
    def errors(self):
        with self._lock:
            return list(self._errors)

    def summary(self, auto_id):
        automation = self.get(auto_id)
        return schema.summary(automation, self.device_config) if automation else ""

    # -- writing ------------------------------------------------------- #
    def upsert(self, automation):
        """
        Validate and store one automation, creating or replacing by id.

        Returns:
            tuple: ``(saved_automation_or_None, [errors])``
        """
        draft = dict(automation or {})
        with self._lock:
            if not draft.get("id"):
                draft["id"] = new_id(a["id"] for a in self._automations)
            validated, errors = schema.validate_automation(draft, self.catalog)
            if errors:
                return None, errors

            updated = [a for a in self._automations if a["id"] != validated["id"]]
            position = next((i for i, a in enumerate(self._automations)
                             if a["id"] == validated["id"]), len(updated))
            updated.insert(position, validated)
            return self._commit(updated, validated)

    def delete(self, auto_id):
        with self._lock:
            updated = [a for a in self._automations if a["id"] != auto_id]
            if len(updated) == len(self._automations):
                return None, [f"no automation with id {auto_id!r}"]
            return self._commit(updated, None)

    def set_enabled(self, auto_id, enabled):
        with self._lock:
            updated, target = [], None
            for automation in self._automations:
                if automation["id"] == auto_id:
                    target = dict(automation, enabled=bool(enabled))
                    updated.append(target)
                else:
                    updated.append(automation)
            if target is None:
                return None, [f"no automation with id {auto_id!r}"]
            return self._commit(updated, target)

    def move(self, auto_id, offset):
        """
        Move an automation up or down in the file.

        The order in the file *is* the display order -- there is no separate
        sort key to keep in sync, and a hand-edited file reorders itself by
        being hand-edited. Order has no effect on behaviour: the engine
        evaluates every automation on every tick regardless.

        Args:
            offset (int): -1 for one place earlier, +1 for one place later.

        Returns:
            tuple: ``(automation_or_None, [errors])``. Moving past either end
            is not an error, it simply does nothing.
        """
        with self._lock:
            index = next((i for i, a in enumerate(self._automations)
                          if a["id"] == auto_id), None)
            if index is None:
                return None, [f"no automation with id {auto_id!r}"]
            target = index + int(offset)
            if not (0 <= target < len(self._automations)):
                return None, []
            updated = list(self._automations)
            updated.insert(target, updated.pop(index))
            return self._commit(updated, updated[target])

    def toggle_enabled(self, auto_id):
        automation = self.get(auto_id)
        if automation is None:
            return None, [f"no automation with id {auto_id!r}"]
        return self.set_enabled(auto_id, not automation.get("enabled", False))

    def _commit(self, updated, result):
        """Persist a new list, then adopt it. Caller holds the lock."""
        try:
            self._signature = save(updated, self.path)
        except Exception as e:
            logger.error(f"Could not write {self.path}: {e}")
            return None, [f"could not write {self.path}: {e}"]
        self._automations = updated
        self._errors = []
        return (dict(result) if result else True), []
