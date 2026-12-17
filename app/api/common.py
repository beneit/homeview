"""
What every API module shares: the handle on the running services, JSON
response helpers, and the capability checks.

Why a ``Services`` object
-------------------------
The routes need the configs, the InfluxDB client, the Zigbee client, the
stores and the WorldState. ``webservice.py`` builds all of those at start-up;
the API modules must not build their own, and must not import
``webservice.py`` either (it connects to InfluxDB and MQTT on import). So
``webservice.py`` packs what it built into one ``Services`` and hands it to
:func:`app.api.register`, which keeps it on the Flask app. A route reaches it
with :func:`services`.

The same object is what the tests build, with fakes in place of the clients,
which is what lets every route be exercised through Flask's test client with
no broker and no database.

Capabilities
------------
Each part of the API depends on something that may be missing: InfluxDB may be
unreachable, the MQTT broker may be down, the config directory may be
read-only. :meth:`Services.features` answers which of those are available
right now, ``GET api/capabilities`` serves the answer, and a route that needs
a missing one answers **503** with the feature's name (see :func:`requires`).
The frontend greys out the controls that need it. The static demo is the case
where every feature is false.
"""

import functools
import importlib.util
import logging
import os
import threading
import time

from flask import current_app, jsonify

logger = logging.getLogger(__name__)

EXTENSION_KEY = "homeview"

# Feature name -> the sentence shown when it is missing. Kept next to the
# checks so a new feature cannot be added without a reason to show for it.
FEATURE_REASONS = {
    "influx": "InfluxDB is not reachable",
    "zigbee": "not connected to Zigbee2MQTT",
    "tapo": "python-kasa is not installed or the Tapo account is missing",
    "write_config": "the config directory is not writable",
    "system": "system control is not available",
    "models_runtime": "the models runtime is not running (see the webservice log)",
    "sklearn": "scikit-learn is not installed",
}

# How long an InfluxDB ping result is reused. A ping against a dead server
# can take the client's whole timeout, so it must not run on every request.
INFLUX_PING_TTL = 15.0


class Services:
    """
    Everything the API needs from the running webservice.

    Args:
        dashboard_config (dict): the whole of config/dashboard.json. Only its
            presentation part is ever served (see ``api/config``).
        device_config (dict): enabled devices from config/devices.json, each
            with its ``bucket`` filled in by webservice.py.
        influx_client: an ``InfluxDBClient``, or None.
        influx_org (str): the InfluxDB org.
        zigbee_client (ZigbeeClient): or None.
        devices (app.devices.Devices): the device interfaces, for commands and
            for reading the Zigbee cache in the app's terms. Built from
            ``device_config`` and ``zigbee_client`` when not given.
        world (WorldState): live values for previews and the floorplan.
        automation_store (AutomationStore): config/automations.json.
        floorplan_store (FloorplanStore): config/floorplan.json.
        catalog (dict): ``{device: {field: kind}}``.
        status_path (str): the engine's status file; None for the default.
        root (str): the project directory (where ``.update_trigger`` goes).
        assets_dir (str): where the floorplan drawing lives (next to the
            widgets): ``static/widgets`` live, ``demo/assets`` in the export.
        model_store (app.models.store.ModelStore): the Models tab's files, or
            None (the models routes then answer 503).
        model_jobs (app.models.jobs.JobQueue): where builds and training are
            queued.
        model_runtime (app.models.runtime.ModelRuntime): the thread that runs
            the queue; ``models_runtime`` is available while it runs.
        signal_source (app.models.source.BinnedSource): where variable values
            are read from; None for an InfluxSource over ``influx_client``
            (the tests and the demo export pass a FileSource).
    """

    def __init__(self, *, dashboard_config, device_config, influx_client=None,
                 influx_org=None, zigbee_client=None, devices=None, world=None,
                 automation_store=None, floorplan_store=None, catalog=None,
                 status_path=None, root=".", assets_dir="static/widgets",
                 model_store=None, model_jobs=None, model_runtime=None,
                 signal_source=None):
        from app.devices import Devices

        self.dashboard_config = dashboard_config or {}
        self.device_config = device_config or {}
        self.influx_client = influx_client
        self.influx_org = influx_org
        self.zigbee_client = zigbee_client
        self.devices = (devices if devices is not None
                        else Devices(self.device_config, zigbee_client=zigbee_client))
        self.world = world
        self.automation_store = automation_store
        self.floorplan_store = floorplan_store
        self.catalog = catalog or {}
        self.status_path = status_path
        self.root = root
        self.assets_dir = assets_dir
        self.model_store = model_store
        self.model_jobs = model_jobs
        self.model_runtime = model_runtime
        self.signal_source = signal_source

        self.timezone = self.dashboard_config.get("timezone", "Europe/Berlin")
        self.dash_cfg = self.dashboard_config.get("dashboard") or {}

        # The same role split webservice.py makes.
        self.sensor_config = {k: v for k, v in self.device_config.items()
                              if v.get("role", "sensor") == "sensor"}
        self.actuator_config = {k: v for k, v in self.device_config.items()
                                if v.get("role") == "actuator"
                                and v.get("type") in ("zigbee", "tapo")}
        self.remote_config = {k: v for k, v in self.device_config.items()
                              if v.get("role") == "remote"
                              and v.get("type") == "zigbee"}

        self._ping_lock = threading.Lock()
        self._ping_at = 0.0
        self._ping_ok = False

    @property
    def mode_store(self):
        """config/modes.json (app.modes.store.ModeStore), or None."""
        return getattr(self.devices, "modes", None)

    # ------------------------------------------------------------------ #
    #  Feature checks                                                    #
    # ------------------------------------------------------------------ #
    def influx_ok(self):
        """Is InfluxDB answering? Cached for ``INFLUX_PING_TTL`` seconds."""
        if self.influx_client is None:
            return False
        now = time.time()
        if now - self._ping_at < INFLUX_PING_TTL:
            return self._ping_ok
        # One ping at a time; everyone else gets the previous answer.
        if not self._ping_lock.acquire(blocking=False):
            return self._ping_ok
        try:
            try:
                ok = bool(self.influx_client.ping())
            except Exception as e:
                logger.debug(f"InfluxDB ping failed: {e}")
                ok = False
            if ok != self._ping_ok:
                logger.info(f"InfluxDB {'reachable' if ok else 'NOT reachable'}")
            self._ping_ok, self._ping_at = ok, time.time()
            return ok
        finally:
            self._ping_lock.release()

    def zigbee_ok(self):
        return self.zigbee_client is not None and bool(self.zigbee_client.connected)

    def tapo_ok(self):
        return self.devices.tapo_ok()

    def transport_ok(self, node):
        """Can the device be reached through its transport right now?
        Returns the missing feature's name, or None."""
        kind = (self.device_config.get(node) or {}).get("type")
        if kind == "zigbee" and not self.zigbee_ok():
            return "zigbee"
        if kind == "tapo" and not self.tapo_ok():
            return "tapo"
        return None

    def config_writable(self):
        path = getattr(self.automation_store, "path", None)
        if not path:
            return False
        directory = os.path.dirname(os.path.abspath(path))
        return os.access(directory, os.W_OK)

    def models_ok(self):
        """Can jobs run? Only while the runtime thread (which holds the
        runtime lock) is alive."""
        runtime = self.model_runtime
        return (self.model_store is not None and self.model_jobs is not None
                and runtime is not None and bool(runtime.running))

    def features(self):
        """The ``features`` block of ``api/capabilities``."""
        # Only asking whether it is installed; importing it would take seconds.
        has_sklearn = importlib.util.find_spec("sklearn") is not None
        return {
            "influx": self.influx_ok(),
            "zigbee": self.zigbee_ok(),
            "tapo": self.tapo_ok(),
            "write_config": self.config_writable(),
            "system": True,
            "models_runtime": self.models_ok(),
            "sklearn": has_sklearn,
        }

    def feature_ok(self, name):
        checks = {
            "influx": self.influx_ok,
            "zigbee": self.zigbee_ok,
            "tapo": self.tapo_ok,
            "write_config": self.config_writable,
            "system": lambda: True,
            "models_runtime": self.models_ok,
        }
        check = checks.get(name)
        return check() if check else bool(self.features().get(name))


def services():
    """The running webservice's :class:`Services`, from inside a route."""
    return current_app.extensions[EXTENSION_KEY]


# ---------------------------------------------------------------------- #
#  Responses                                                             #
# ---------------------------------------------------------------------- #
def ok(**data):
    """``{"ok": true, ...}`` with status 200."""
    return jsonify({"ok": True, **data})


def fail(error, status=400, **extra):
    """``{"ok": false, "error": ...}`` with the given status."""
    return jsonify({"ok": False, "error": error, **extra}), status


def unavailable(feature):
    """The 503 a route answers when a feature it needs is missing."""
    return fail(FEATURE_REASONS.get(feature, f"{feature} is not available"),
                503, feature=feature)


def requires(*features):
    """
    Decorate a route that cannot work without the named features.

    The check runs before the route, so a dead InfluxDB produces a quick,
    named 503 instead of a slow timeout and a stack trace.
    """
    def decorate(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            svc = services()
            for feature in features:
                if not svc.feature_ok(feature):
                    return unavailable(feature)
            return view(*args, **kwargs)
        return wrapped
    return decorate


def body_json():
    """The request's JSON body as a dict, or {} when there is none."""
    from flask import request
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}
