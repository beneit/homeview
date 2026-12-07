"""
Reading config/floorplan.json.

The counterpart of :mod:`app.automation.store`, minus every mutator: nothing in
this project writes the floorplan config. It is a hand-edited file, and the
only thing the application has to get right is noticing that a human changed
it.

That matters more than it looks. ``webservice.py`` reads its JSON configs once,
at import, into module globals. Without a reload the endpoint would serve the
copy that was on disk when the service started, and editing the file would
change nothing at all -- not after a browser refresh, not after an hour. The
user would conclude the config does not work.

So :meth:`FloorplanStore.reload_if_changed` is called at the top of
``/api/floorplan``, exactly as ``AUTOMATION_STORE.reload_if_changed()`` is at
the top of ``/api/automations``. Change detection is the file *signature* --
``(st_mtime_ns, st_size)`` from one ``stat()`` -- which costs microseconds and
reads no contents, so doing it on every request is free. ``st_mtime_ns`` rather
than ``st_mtime`` because some filesystems keep modification times to the
second, and two edits inside one second would then look identical.

**A broken file never blanks the dashboard.** A ``JSONDecodeError`` -- a comma
you were in the middle of moving -- leaves the previously loaded config in
place and raises a banner. A file that parses but contains a mistyped device
key loses that one element and keeps the rest.

The signature doubles as ``config_version`` in the API payload. The renderer
tears down and rebuilds its overlay when that value changes and otherwise only
updates values in place. That is not an optimisation: a rebuild landing between
a click on a switch and its handler would put the click on a different element.
"""

import json
import logging
import os
import threading

from app.floorplan import schema

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join("config", "floorplan.json")


def file_signature(path):
    """``(st_mtime_ns, st_size)``, or None if the file is absent."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning(f"Cannot stat {path}: {e}")
        return None
    return st.st_mtime_ns, st.st_size


def load(path=DEFAULT_PATH, device_config=None, catalog=None):
    """
    Read and validate the document.

    Returns:
        tuple: ``(config_or_None, errors, signature)``. A missing file is an
        error here, unlike automations: an absent automations.json means "no
        rules yet", but an absent floorplan.json means the dashboard section is
        configured and its configuration is gone.
    """
    signature = file_signature(path)
    if signature is None:
        return None, [f"{path} does not exist"], None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        return None, [f"{path} is not valid JSON: {e}"], signature
    except OSError as e:
        return None, [f"cannot read {path}: {e}"], signature

    config, errors = schema.validate_document(data, device_config, catalog)
    return config, errors, signature


class FloorplanStore:
    """
    In-memory floorplan config plus the file behind it.

    Flask serves requests on several threads, hence the lock.
    """

    def __init__(self, path=DEFAULT_PATH, device_config=None, catalog=None):
        self.path = path
        self.device_config = device_config or {}
        self.catalog = catalog
        self._config = schema.empty_document()
        self._errors = []
        self._signature = None
        self._lock = threading.RLock()
        self.reload()

    # -- reading ------------------------------------------------------- #
    def reload(self):
        """Re-read the file unconditionally."""
        config, errors, signature = load(self.path, self.device_config,
                                         self.catalog)
        with self._lock:
            if config is None and self._signature is not None:
                # Keep what we had. A file being saved mid-edit must not blank
                # a dashboard that was working a second ago.
                self._errors = errors
                for message in errors:
                    logger.error(f"{self.path}: {message} (keeping previous config)")
                return dict(self._config)
            self._config = config if config is not None else schema.empty_document()
            self._errors = errors
            self._signature = signature
        for message in errors:
            logger.error(f"{self.path}: {message}")
        return dict(self._config)

    def reload_if_changed(self):
        """Re-read only if the file changed since we last looked."""
        if file_signature(self.path) != self._signature:
            self.reload()
            return True
        return False

    def snapshot(self):
        with self._lock:
            return dict(self._config)

    @property
    def errors(self):
        with self._lock:
            return list(self._errors)

    def config_version(self):
        """
        An opaque token that changes whenever the file does.

        Derived from the signature rather than from a hash of the contents:
        the point is only "is this the same document the renderer already drew",
        and a stat() answers that without reading the file.
        """
        with self._lock:
            if self._signature is None:
                return "none"
            return f"{self._signature[0]}-{self._signature[1]}"

    # -- control ------------------------------------------------------- #
    def commandable(self):
        """
        Device keys that ``/api/floorplan/set`` will accept.

        Only the nodes a ``switch`` element actually points at. The endpoint is
        same-origin and unauthenticated like the rest of this service, and the
        floorplan is a dashboard rather than a remote control for every Zigbee
        device in the house -- so the config that decides what is *shown* also
        decides what can be *switched*, and there is no separate list to forget
        to prune.
        """
        with self._lock:
            return schema.switch_targets(self._config)

    def lights(self):
        """Bulbs of ``light`` elements: on/off and the popup's settings."""
        with self._lock:
            return schema.light_targets(self._config)

    def mode_groups(self):
        """Groups of ``modes`` elements: may be switched between their modes."""
        with self._lock:
            return schema.mode_groups(self._config)
