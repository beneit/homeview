"""
Device interfaces: one per kind of device, translating between its native
payloads and the app (designs/devices-design.md).

    Devices(device_config, zigbee_client)   the registry: builds an interface
                                            per enabled device, owns the writer
                                            queue, starts what needs starting
    build(node, cfg)                        one interface, chosen by type
                                            (+ device_class / role)

Nothing heavy is imported here: transport packages (bleak, paho-mqtt, the
Adafruit libraries) are imported inside the modules that use them, when they
are used. The web service, the demo export and the tests build the same
interfaces as translators only.
"""

import asyncio
import logging
import time

from app.devices.base import CommandError, Device

logger = logging.getLogger(__name__)

__all__ = ["Devices", "Device", "CommandError", "build"]


def _class_for(cfg):
    d_type = str(cfg.get("type", ""))
    if d_type == "BLE":
        from app.devices.ble.nrf import NrfSensor
        return NrfSensor
    if d_type == "DHT11":
        from app.devices.dht import DhtDevice
        return DhtDevice
    if d_type == "tapo":
        from app.devices.tapo.bulb import TapoBulb
        return TapoBulb
    if d_type == "zigbee":
        device_class = cfg.get("device_class")
        if cfg.get("role") == "remote" or device_class == "scene_switch":
            from app.devices.zigbee.remote import ZigbeeRemote
            return ZigbeeRemote
        if device_class == "plug":
            from app.devices.zigbee.plug import ZigbeePlug
            return ZigbeePlug
        if device_class == "contact":
            from app.devices.zigbee.contact import ZigbeeContact
            return ZigbeeContact
        from app.devices.zigbee.base import ZigbeeDevice
        return ZigbeeDevice
    return None


def build(node, cfg, hub=None):
    """The interface for one devices.json entry, or None for an unknown type."""
    cls = _class_for(cfg or {})
    return cls(node, cfg, hub) if cls is not None else None


class Devices:
    """
    Every enabled device's interface, plus what they share.

    Args:
        device_config (dict): devices.json (enabled devices).
        zigbee_client (ZigbeeClient): the MQTT connection, or None.
        tapo_account (dict): ``{"username", "password"}`` from the "tapo"
            block of dashboard.json, or None.

    The recorder calls :meth:`attach` with the writer queue and then
    :meth:`start`. The web service uses the registry for translation
    (:meth:`translate`) and commands (:meth:`dispatch`), and polls the devices
    that need it for a live view in a thread of its own (:meth:`start_live`).
    """

    def __init__(self, device_config, zigbee_client=None, tapo_account=None):
        self.config = device_config or {}
        self.zigbee_client = zigbee_client
        self.tapo_account = tapo_account
        self.live_loop = None
        self.started_at = None
        self._queue = None
        self._loop = None
        self._devices = {}
        self.errors = []                       # (node, message)
        self.modes = None                      # app.modes.store.ModeStore, set by the caller
        for node, cfg in self.config.items():
            device = build(node, cfg, self)
            if device is None:
                self.errors.append((node, f"no interface for type {cfg.get('type')!r}"))
                continue
            self._devices[node] = device
            self.errors.extend((node, message) for message in device.config_errors())

    # ------------------------------------------------------------------ #
    def get(self, node):
        return self._devices.get(node)

    def __contains__(self, node):
        return node in self._devices

    def items(self):
        return self._devices.items()

    def of_type(self, cls):
        return {node: d for node, d in self._devices.items() if isinstance(d, cls)}

    def translate(self, node, raw):
        """A native payload as the record the device would hand the writer."""
        device = self._devices.get(node)
        return device.to_record(raw) if device is not None else {}

    def live(self, node):
        """The device's live state (see :meth:`Device.live`), or None."""
        device = self._devices.get(node)
        return device.live() if device is not None else None

    def has_tapo(self):
        from app.devices.tapo.bulb import TapoBulb
        return bool(self.of_type(TapoBulb))

    def tapo_ok(self):
        """python-kasa installed and a Tapo account configured."""
        import importlib.util
        account = self.tapo_account or {}
        return (importlib.util.find_spec("kasa") is not None
                and bool(account.get("username")) and bool(account.get("password"))
                and not str(account.get("username")).startswith("REPLACE_WITH"))

    def log_errors(self):
        for node, message in self.errors:
            logger.error(f"devices.json: '{node}' {message}")
        if self.has_tapo() and not self.tapo_ok():
            logger.error("Tapo bulbs are configured, but python-kasa is not installed "
                         "(requirements-optional.txt) or config/dashboard.json has no "
                         "\"tapo\" account. They stay unreachable.")

    # ------------------------------------------------------------------ #
    #  Recording                                                         #
    # ------------------------------------------------------------------ #
    def attach(self, queue, loop):
        """Where records go: an asyncio queue of ``(node, data, persist)``."""
        self._queue, self._loop = queue, loop

    def emit(self, node, record, persist=True):
        """Queue a record for the writer. Safe from any thread."""
        if self._queue is None or not record:
            return
        item = (node, record, bool(persist))
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is self._loop:
                self._queue.put_nowait(item)
            else:
                asyncio.run_coroutine_threadsafe(self._queue.put(item), self._loop)
        except Exception as e:
            logger.error(f"Could not queue data from {node}: {e}")

    def on_zigbee_message(self, node, raw):
        """ZigbeeClient's on_state callback (MQTT network thread)."""
        device = self._devices.get(node)
        if device is not None and hasattr(device, "on_message"):
            device.on_message(raw)

    async def start(self):
        """
        Start every interface: register the Zigbee devices and connect, start
        the polling loops, and return the long-running tasks (the BLE scanner).
        """
        from app.devices.ble.nrf import NrfSensor
        from app.devices.zigbee.base import ZigbeeDevice

        tasks = []
        zigbee = self.of_type(ZigbeeDevice)
        if zigbee and self.zigbee_client is not None:
            for node, device in zigbee.items():
                zigbee_id = device.cfg.get("id")
                if not zigbee_id or str(zigbee_id).startswith("REPLACE_WITH"):
                    continue
                self.zigbee_client.register(node, zigbee_id, prime=device.prime)
            self.zigbee_client.on_state = self.on_zigbee_message
        self.started_at = time.time()
        if zigbee and self.zigbee_client is not None:
            self.zigbee_client.start()

        for node, device in self._devices.items():
            if not device.push:
                await device.start()

        ble = {d.cfg.get("id"): d for d in self.of_type(NrfSensor).values()
               if d.cfg.get("id") is not None}
        if ble:
            from app.devices.ble.scanner import BleScanner
            scanner = BleScanner(ble)
            tasks.append(asyncio.create_task(scanner.run(), name="ble scanner"))
        return tasks

    async def stop(self):
        for device in self._devices.values():
            await device.stop()
        if self.zigbee_client is not None:
            self.zigbee_client.stop()

    def start_live(self):
        """
        Poll the devices that have a live view (Tapo) in a background thread
        with its own event loop. For the web service: nothing is queued for a
        writer; the devices keep their state for :meth:`live`.
        """
        import threading

        live = [d for d in self._devices.values() if d.live_in_webservice]
        if not live:
            return None
        ready = threading.Event()

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.live_loop = loop

            async def begin():
                for device in live:
                    await device.start()
                ready.set()

            loop.run_until_complete(begin())
            loop.run_forever()

        thread = threading.Thread(target=run, name="devices-live", daemon=True)
        thread.start()
        ready.wait(5)
        return thread

    # ------------------------------------------------------------------ #
    #  Control                                                           #
    # ------------------------------------------------------------------ #
    def dispatch(self, specs, source="", wait=0.0):
        """Run command specs (see :mod:`app.devices.commands`)."""
        from app.devices.commands import dispatch_specs
        return dispatch_specs(self, specs, source, wait=wait)
