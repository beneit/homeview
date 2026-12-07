"""
The device interface: one class per kind of device, translating between the
device's native payloads and the app's terms (see designs/devices-design.md).

    raw payload --to_record()--> clean dict for the writer
    generic command --command()--> native call

``devices.json`` says what we want from a device (``measurements``: what to
record, in the app's names and units). The interface knows the device. A
field that is not listed is never recorded, and a listed field the device does
not report is computed if :mod:`app.devices.derive` can.
"""

import logging

from app.devices import derive, fields

logger = logging.getLogger(__name__)


class CommandError(ValueError):
    """A command the device cannot carry out (unknown field, out of range)."""


class Device:
    """
    Base class. Subclasses override :meth:`translate` (native payload to app
    field names and units) and, if they can be controlled, :meth:`capabilities`
    and :meth:`command`.

    Args:
        node (str): the devices.json key.
        cfg (dict): its entry.
        hub (Devices): the registry, which owns the transport clients and the
            writer queue. None for a translate-only instance (the web service's
            live view, the demo export, tests).
    """

    #: True for devices that report by themselves (Zigbee, BLE). Polled devices
    #: (DHT, Tapo) run their own loop in :meth:`start`.
    push = True
    #: True for polled devices the web service polls as well, for its live
    #: view (Tapo). Never for hardware only one process may own (GPIO).
    live_in_webservice = False

    def __init__(self, node, cfg, hub=None):
        self.node = node
        self.cfg = cfg or {}
        self.hub = hub
        self.measurements = dict(self.cfg.get("measurements") or {})
        self._names = {name.lower(): name for name in self.measurements}

    def __repr__(self):
        return f"<{type(self).__name__} {self.node}>"

    @property
    def name(self):
        return self.cfg.get("name", self.node)

    # ------------------------------------------------------------------ #
    #  Recording                                                         #
    # ------------------------------------------------------------------ #
    def reports(self):
        """
        The field names (app spelling) this device can deliver, or None when
        that is open-ended (Zigbee devices report whatever their converter
        exposes). Used to check the config at startup.
        """
        return None

    def translate(self, raw):
        """Native payload -> dict of app field names and values. Override."""
        return dict(raw or {})

    def to_record(self, raw):
        """
        The clean dict for the writer: listed fields only, in their configured
        spelling, scalars only, plus the listed derived fields. ``{}`` means
        there is nothing to write.
        """
        out = {}
        if raw:
            for key, value in self.translate(raw).items():
                name = self._names.get(str(key).lower())
                if name is None or not fields.is_scalar(value):
                    continue
                out[name] = value
        if out:
            derive.fill(out, self.measurements)
        return out

    def persist(self, record):
        """Whether a record is written to InfluxDB (it always updates the world
        state). Default: every reading. See "Observed vs recorded"."""
        return True

    def implicit_fields(self):
        """
        ``{field: unit}`` the interface records without being asked to, because
        they describe the connection rather than the device (a polled bulb's
        ``reachable``). They are in the catalog like listed fields, so plots
        and automations can use them; they are never listed in devices.json.
        """
        return {}

    def on_change_fields(self):
        """Fields recorded only when they change (step functions in a plot)."""
        return set()

    def mode_of(self, field):
        """For a field that only exists in one mode of the device (a bulb's
        colour_temp in white mode), that mode's name; else None."""
        return None

    def live(self):
        """
        The device's current state for the UI, where the process has one:
        ``{"record", "online", "last_seen", "info"}``. None when only the
        database knows (BLE, DHT seen from the web service).
        """
        return None

    def offline_record(self):
        """What to write while a polled device is unreachable."""
        return {}

    def config_errors(self):
        """Problems with this device's entry, as messages without the key."""
        errors = []
        if not self.measurements:
            errors.append("\"measurements\" is empty; list the fields to record "
                          "(\"{}\" no longer means \"everything\")")
        reported = self.reports()
        if reported is None:
            return errors
        have = {name.lower() for name in reported}
        for name in self.measurements:
            low = name.lower()
            if low in have or derive.can_derive(low, have):
                continue
            errors.append(f"lists {name!r}, which this device does not report "
                          f"and which cannot be computed from what it does")
        return errors

    # ------------------------------------------------------------------ #
    #  Control                                                           #
    # ------------------------------------------------------------------ #
    def capabilities(self):
        """What the UI may offer: ``{field: spec}``. Empty for a sensor."""
        return {}

    def command(self, cmd, wait=0.0):
        """
        Carry out a generic command such as ``{"state_on": 1}``.

        Returns True when the command was handed to the device (or its
        transport). Raises :class:`CommandError` for a command this device
        cannot carry out.
        """
        raise CommandError(f"{self.node} cannot be controlled")

    def command_native(self, payload, wait=0.0):
        """Send a payload in the device's own format (a remote's or an
        automation's raw ``payload``). Not every device has one."""
        raise CommandError(f"{self.node} takes no raw payloads")

    def check_command(self, cmd):
        """Validate a generic command against :meth:`capabilities`."""
        caps = self.capabilities()
        if not isinstance(cmd, dict) or not cmd:
            raise CommandError(f"empty command for {self.node}")
        for key in cmd:
            if key not in caps:
                raise CommandError(f"{self.node} does not accept {key!r} "
                                   f"(it accepts {', '.join(caps) or 'nothing'})")

    # ------------------------------------------------------------------ #
    #  Lifecycle                                                         #
    # ------------------------------------------------------------------ #
    async def start(self):
        """Start a polling loop (polled devices). Push devices do nothing."""

    async def stop(self):
        pass

    def emit(self, record, persist=None):
        """Hand a record to the writer (thread-safe)."""
        if self.hub is None or not record:
            return
        self.hub.emit(self.node, record,
                      self.persist(record) if persist is None else persist)


def onoff_command_value(value):
    """A generic ``state_on`` value: 1.0, 0.0 or "toggle"."""
    if isinstance(value, str) and value.strip().lower() == "toggle":
        return "toggle"
    if isinstance(value, str) and value.strip().lower() in ("on", "off"):
        return 1.0 if value.strip().lower() == "on" else 0.0
    converted = fields.onoff_value(value)
    if converted is None:
        raise CommandError(f"state_on must be 1, 0 or \"toggle\", got {value!r}")
    return converted
