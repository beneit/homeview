"""
Tapo smart bulbs (first model: L430C), through python-kasa.

The bulb never sends anything by itself: the interface polls it every
``read_interval_sec`` (default 10 s), and reads the state back right after
every command, so a change is in the database and the UI at once.

Native -> app (what :meth:`TapoBulb.translate` makes of a poll):

    is_on                      -> state_on 1.0/0.0
    brightness                 -> brightness (%)
    color_temp > 0             -> color_mode "white", color_temp (K)
    color_temp == 0            -> color_mode "color", hue (deg), saturation (%)
    (the model's power table)  -> power (W), if listed
    unreachable                -> reachable 0, state_on 0, power 0

``reachable`` (1/0) is part of every record and needs no listing. Only the
fields of the current mode are recorded; the other mode's are absent, not
zero. Records are written on change (plus one at startup): a bulb switched
15 times a day writes about 15 points.

python-kasa is imported when the first bulb connects, so this module loads on
machines without it. A missing package or a missing Tapo account is logged
once and the bulb stays "unsupported"; the rest of the app runs.
"""

import asyncio
import logging
import time

from app.devices import fields
from app.devices.base import CommandError, Device, onoff_command_value
from app.devices.tapo import power as power_model

logger = logging.getLogger(__name__)

# Fields that only exist in one colour mode.
MODE_FIELDS = {"color_temp": "white", "hue": "color", "saturation": "color"}
WHITE, COLOR = "white", "color"

UPDATING_GRACE_SEC = 15 * 60    # how long "updating" may explain an absent bulb


def classify_error(e):
    """
    ``"unreachable"`` (timeout, no route: normal, the bulb is switched off at
    the wall) or ``"unsupported"`` (reachable, but the package cannot talk to
    it: authentication, protocol, firmware).
    """
    try:
        from kasa import AuthenticationError, UnsupportedDeviceError
        from kasa import TimeoutError as KasaTimeout
        if isinstance(e, (AuthenticationError, UnsupportedDeviceError)):
            return "unsupported"
        if isinstance(e, KasaTimeout):
            return "unreachable"
    except ImportError:
        pass
    if isinstance(e, (asyncio.TimeoutError, TimeoutError, OSError, ConnectionError,
                      asyncio.CancelledError)):
        return "unreachable"
    text = repr(e).lower()
    if any(word in text for word in ("timeout", "timed out", "unreachable", "connect",
                                     "no route", "refused", "host is down")):
        return "unreachable"
    return "unsupported"


def hint(e):
    text = repr(e).lower()
    if "auth" in text or "credential" in text or "login" in text:
        return "check the Tapo account in config/dashboard.json"
    if "device_id" in text:
        return "fix the IP in the router (DHCP reservation) or the entry's \"id\""
    if "no module named 'kasa'" in text or "python-kasa" in text:
        return "pip install python-kasa (requirements-optional.txt)"
    return "update the bulb's firmware in the Tapo app, or python-kasa"


class TapoBulb(Device):
    """A Tapo colour bulb. ``id`` is its IP address."""

    push = False
    #: The web service polls bulbs too, for the live view and the Actuators tab.
    live_in_webservice = True
    DEFAULT_INTERVAL = 10
    TIMEOUT = 5
    COMMAND_TIMEOUT = 10
    REPORTS = ("state_on", "brightness", "color_mode", "color_temp", "hue",
               "saturation", "power")

    def __init__(self, node, cfg, hub=None, connector=None):
        super().__init__(node, cfg, hub)
        self.host = str(self.cfg.get("id") or "")
        self.expected_id = self.cfg.get("device_id")
        self.interval = float(self.cfg.get("read_interval_sec") or self.DEFAULT_INTERVAL)
        self.light_cfg = dict(self.cfg.get("light") or {})
        self.settings_cfg = {"auto_update": False, **(self.cfg.get("device_settings") or {})}
        self._connector = connector     # tests: async fn(host, credentials) -> device

        self.dev = None
        self.loop = None
        self._lock = None
        self._task = None
        self.state = None               # last poll, as translate() takes it
        self.reachable = None           # None until the first poll
        self.unreachable_since = None
        self.last_seen = None
        self.polled_at = None           # last poll, answered or not
        self.error = None               # "unsupported": what went wrong, with a hint
        self.updating_since = None
        self.info = {}                  # rssi, firmware, settings: shown, not recorded
        self._last_persisted = None
        self._logged = set()
        self._stopping = False
        self._recheck_soon = False

    # ------------------------------------------------------------------ #
    #  Recording                                                         #
    # ------------------------------------------------------------------ #
    def reports(self):
        return self.REPORTS

    def config_errors(self):
        errors = super().config_errors()
        if not self.host:
            errors.append("has no \"id\" (the bulb's IP address)")
        for name in self.measurements:
            if name == "power" and self.cfg.get("model") and \
                    power_model.model_for(self.cfg["model"]) is None:
                errors.append(f"lists power, but there is no power model for "
                              f"{self.cfg['model']!r}")
        return errors

    def translate(self, raw):
        raw = raw or {}
        if raw.get("reachable") is False:
            return {"reachable": 0.0, "state_on": 0.0, "power": 0.0}
        out = {"reachable": 1.0}
        on = fields.onoff_value(raw.get("is_on"))
        if on is not None:
            out["state_on"] = on
        brightness = raw.get("brightness")
        if isinstance(brightness, (int, float)):
            out["brightness"] = float(brightness)
        color_temp = raw.get("color_temp")
        if isinstance(color_temp, (int, float)) and color_temp > 0:
            out["color_mode"] = WHITE
            out["color_temp"] = float(color_temp)
        elif color_temp is not None:
            out["color_mode"] = COLOR
            for key in ("hue", "saturation"):
                if isinstance(raw.get(key), (int, float)):
                    out[key] = float(raw[key])
        watts = power_model.estimate(
            power_model.model_for(raw.get("model") or self.cfg.get("model")),
            out.get("state_on"), out.get("brightness"), out.get("color_mode"),
            out.get("color_temp"), out.get("saturation"))
        if watts is not None:
            out["power"] = float(watts)
        return out

    def to_record(self, raw):
        record = super().to_record(raw)
        if record or raw:
            reachable = self.translate(raw).get("reachable")
            if reachable is not None:
                record["reachable"] = reachable
        return record

    def offline_record(self):
        return self.to_record({"reachable": False})

    def implicit_fields(self):
        return {"reachable": "onoff"}

    def on_change_fields(self):
        """Every field of a bulb is recorded on change."""
        return set(self.measurements) | {"reachable"}

    def mode_of(self, field):
        """The colour mode a field belongs to ("white"/"color"), or None."""
        return MODE_FIELDS.get(field)

    def persist(self, record):
        """Write when anything differs from the last written record (and the
        first record after startup)."""
        if record == self._last_persisted:
            return False
        self._last_persisted = dict(record)
        return True

    # ------------------------------------------------------------------ #
    #  Talking to the bulb                                               #
    # ------------------------------------------------------------------ #
    def _credentials(self):
        account = (self.hub.tapo_account if self.hub is not None else None) or {}
        username, password = account.get("username"), account.get("password")
        if not username or not password or str(username).startswith("REPLACE_WITH"):
            raise RuntimeError("no Tapo account: add a \"tapo\" block with username "
                               "and password to config/dashboard.json")
        from kasa import Credentials
        return Credentials(username, password)

    async def _open(self):
        if self._connector is not None:
            return await self._connector(self.host, None)
        from kasa import Discover
        credentials = self._credentials()
        dev = await asyncio.wait_for(
            Discover.discover_single(self.host, credentials=credentials,
                                     discovery_timeout=self.TIMEOUT),
            self.TIMEOUT * 2)
        try:
            await asyncio.wait_for(dev.update(), self.TIMEOUT)
        except Exception:
            await dev.disconnect()
            raise
        return dev

    async def _connect(self):
        dev = await self._open()
        device_id = getattr(dev, "device_id", None)
        if self.expected_id and device_id and str(device_id) != str(self.expected_id):
            await dev.disconnect()
            raise RuntimeError(f"{self.host} is now another bulb (device_id {device_id}, "
                               f"expected {self.expected_id})")
        self.dev = dev
        await self._enforce_settings(dev)

    async def _drop(self):
        dev, self.dev = self.dev, None
        if dev is not None:
            try:
                await asyncio.wait_for(dev.disconnect(), self.TIMEOUT)
            except (Exception, asyncio.CancelledError):
                pass

    @staticmethod
    def _module(dev, name):
        modules = getattr(dev, "modules", None) or {}
        try:
            from kasa import Module
            key = getattr(Module, name)
        except Exception:
            key = name
        try:
            return modules.get(key) or modules.get(name)
        except Exception:
            return None

    def _light(self, dev):
        return self._module(dev, "Light")

    def _snapshot(self, dev):
        """The bulb's state as :meth:`translate` takes it."""
        light = self._light(dev)
        raw = {"is_on": bool(dev.is_on), "model": getattr(dev, "model", None)}
        if light is not None:
            raw["brightness"] = light.brightness
            raw["color_temp"] = light.color_temp or 0
            hsv = light.hsv
            raw["hue"], raw["saturation"] = hsv[0], hsv[1]
        return raw

    def _describe(self):
        state = self.state or {}
        bits = ["on" if state.get("is_on") else "off"]
        if state.get("brightness") is not None:
            bits.append(f"{state['brightness']} %")
        if state.get("color_temp"):
            bits.append(f"{state['color_temp']} K")
        elif state.get("color_temp") is not None:
            bits.append(f"hue {state.get('hue')} sat {state.get('saturation')}")
        return ", ".join(bits)

    def _seen(self, dev):
        self.state = self._snapshot(dev)
        if self.reachable is False:
            logger.info(f"Tapo '{self.node}' ({self.host}) is reachable again: {self._describe()}")
            # A bulb that has just been powered at the wall may still be
            # settling (power-on behaviour, the light it restores): look
            # again soon instead of only at the next regular poll.
            self._recheck_soon = True
        self.reachable = True
        self.unreachable_since = None
        self.updating_since = None
        self.last_seen = time.time()
        self.error = None
        sys_info = getattr(dev, "sys_info", None) or {}
        firmware = self._module(dev, "Firmware")
        cloud = self._module(dev, "Cloud")
        default_states = sys_info.get("default_states") or {}
        self.info.update({
            "model": getattr(dev, "model", None),
            "alias": getattr(dev, "alias", None),
            "rssi": getattr(dev, "rssi", None),
            "overheated": bool(sys_info.get("overheated", False)),
            "firmware": (getattr(firmware, "current_firmware", None)
                         or (getattr(dev, "hw_info", None) or {}).get("sw_ver")),
            "cloud": getattr(cloud, "is_connected", None) if cloud is not None else None,
            "auto_update": getattr(firmware, "auto_update_enabled", None)
                           if firmware is not None else None,
            "power_on": {"last_states": "last_state"}.get(default_states.get("type"),
                                                          default_states.get("type")),
            "circadian": sys_info.get("auto_biorhythm_light_enable"),
            "dynamic_effects": sys_info.get("dynamic_light_effect_enable"),
        })
        if self.info["overheated"]:
            self._log_once("overheated", logging.WARNING,
                           f"Tapo '{self.node}' reports overheated")

    def _log_once(self, key, level, message):
        if key not in self._logged:
            self._logged.add(key)
            logger.log(level, message)

    async def _enforce_settings(self, dev):
        """Write ``device_settings`` that differ from what the bulb reports."""
        sys_info = getattr(dev, "sys_info", None) or {}
        wanted = self.settings_cfg
        if "auto_update" in wanted:
            firmware = self._module(dev, "Firmware")
            current = getattr(firmware, "auto_update_enabled", None) if firmware else None
            if current is None:
                self._log_once("auto_update", logging.INFO,
                               f"Tapo '{self.node}': auto_update not supported, skipped")
            elif bool(current) != bool(wanted["auto_update"]):
                await firmware.set_auto_update_enabled(bool(wanted["auto_update"]))
                logger.info(f"Tapo '{self.node}': auto_update set to {wanted['auto_update']}")
        if wanted.get("power_on") == "last_state":
            current = (sys_info.get("default_states") or {}).get("type")
            if current is None:
                self._log_once("power_on", logging.INFO,
                               f"Tapo '{self.node}': power_on not supported, skipped")
            elif current != "last_states":
                try:
                    await dev._query_helper("set_device_info",
                                            {"default_states": {"type": "last_states"}})
                    logger.info(f"Tapo '{self.node}': power_on set to last_state")
                except Exception as e:
                    self._log_once("power_on_failed", logging.WARNING,
                                   f"Tapo '{self.node}': could not set power_on ({e!r})")
        for key, info_key in (("circadian", "auto_biorhythm_light_enable"),
                              ("dynamic_effects", "dynamic_light_effect_enable")):
            if key in wanted and info_key in sys_info and \
                    bool(sys_info[info_key]) != bool(wanted[key]):
                # Shown, not enforced: the L430C acknowledges the write and
                # changes nothing (util/tapo_settings_test.py).
                self._log_once(key, logging.INFO,
                               f"Tapo '{self.node}': {key} is {sys_info[info_key]}, "
                               f"wanted {wanted[key]} (set it in the Tapo app)")

    async def _failed(self, e):
        await self._drop()
        kind = classify_error(e)
        if kind == "unsupported":
            message = f"{e} ({hint(e)})"
            if message != self.error:
                logger.error(f"Tapo '{self.node}' ({self.host}) reachable but not usable: "
                             f"{e!r}. Hint: {hint(e)}")
            self.error = message
        if self.reachable is not False:
            if kind == "unreachable":
                logger.info(f"Tapo '{self.node}' ({self.host}) is not reachable")
            self.unreachable_since = time.time()
        self.reachable = False
        self.state = {"reachable": False}

    async def _poll_once(self):
        if self.dev is None:
            await self._connect()
        else:
            await asyncio.wait_for(self.dev.update(), self.TIMEOUT)
        self._seen(self.dev)

    async def refresh(self):
        """One poll: update the state and hand the record to the writer."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            try:
                # One bound for the whole poll, reconnect included: a poll
                # that hangs would freeze this bulb's state and its commands.
                await asyncio.wait_for(self._poll_once(), self.TIMEOUT * 4)
            except asyncio.CancelledError as e:
                if self._stopping:
                    raise
                # Raised inside python-kasa (a dropped connection), not a
                # stop: a failed poll like any other.
                await self._failed(e)
            except Exception as e:
                await self._failed(e)
            self.polled_at = time.time()
        self.emit(self.to_record(self.state))

    RECHECK_AFTER_SEC = 3

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._run(), name=f"poll {self.node}")

    async def _run(self):
        while not self._stopping:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                if self._stopping:
                    raise
                logger.warning(f"Tapo '{self.node}': poll cancelled inside python-kasa; "
                               f"carrying on")
            except Exception as e:      # never let one bulb end the loop
                logger.error(f"Tapo '{self.node}': poll failed: {e!r}", exc_info=True)
            if self._recheck_soon:
                self._recheck_soon = False
                await asyncio.sleep(self.RECHECK_AFTER_SEC)
            else:
                await asyncio.sleep(self.interval)

    async def stop(self):
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
        await self._drop()

    # ------------------------------------------------------------------ #
    #  What the UI sees                                                  #
    # ------------------------------------------------------------------ #
    @property
    def updating(self):
        return (self.updating_since is not None
                and time.time() - self.updating_since < UPDATING_GRACE_SEC)

    def live(self):
        """The current state for the UI and the world state."""
        record = self.to_record(self.state) if self.state is not None else {}
        info = dict(self.info)
        info.update({
            "host": self.host,
            "error": self.error,
            "unreachable_since": self.unreachable_since,
            "updating": self.updating,
            "settings_wanted": dict(self.settings_cfg),
        })
        return {"record": record, "online": self.reachable,
                "last_seen": self.last_seen, "polled_at": self.polled_at, "info": info}

    # ------------------------------------------------------------------ #
    #  Control                                                           #
    # ------------------------------------------------------------------ #
    def capabilities(self):
        """
        ``light`` in devices.json, filled in from the bulb: a key set to
        false switches a capability off, a key that is missing follows what
        the bulb reports (everything, until it has been reached once).
        """
        light = self._light(self.dev) if self.dev is not None else None
        caps = {"state_on": {"kind": fields.KIND_ONOFF}}

        def bulb_has(attr, default=True):
            return bool(getattr(light, attr, default)) if light is not None else default

        if self.light_cfg.get("brightness", bulb_has("is_dimmable")) is not False:
            caps["brightness"] = {"min": 1, "max": 100}
        ct = self.light_cfg.get("color_temp")
        if ct is not False and (ct is not None or bulb_has("is_variable_color_temp")):
            lo, hi = 2500, 6500
            if light is not None:
                try:
                    lo, hi = light.valid_temperature_range[:2]
                except Exception:
                    pass
            if isinstance(ct, (list, tuple)) and len(ct) == 2:
                lo, hi = max(lo, ct[0]), min(hi, ct[1])
            caps["color_temp"] = {"min": int(lo), "max": int(hi)}
        if self.light_cfg.get("color", bulb_has("is_color")) is not False:
            caps["hue"] = {"min": 0, "max": 360}
            caps["saturation"] = {"min": 0, "max": 100}
        return caps

    def check_command(self, cmd):
        super().check_command(cmd)
        caps = self.capabilities()
        for key, value in cmd.items():
            if key == "state_on":
                onoff_command_value(value)
                continue
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise CommandError(f"{self.node}: {key} must be a number, got {value!r}")
            lo, hi = caps[key]["min"], caps[key]["max"]
            if not lo <= value <= hi:
                raise CommandError(f"{self.node}: {key} must be within {lo}-{hi}, got {value!r}")

    def _run_on_loop(self, coro, timeout):
        """Run a coroutine on the bulb's loop, from any thread."""
        if self.loop is None:
            coro.close()
            raise CommandError(f"{self.node} is not being polled (no Tapo loop running)")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            # From inside the loop (the automation engine): do not block it.
            self.loop.create_task(coro)
            return True
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=timeout)
        except Exception as e:
            future.cancel()
            logger.error(f"Tapo '{self.node}': {e!r}")
            return False

    def command(self, cmd, wait=0.0):
        self.check_command(cmd)
        return self._run_on_loop(self._apply(dict(cmd)), self.COMMAND_TIMEOUT)

    async def _apply(self, cmd):
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            try:
                await asyncio.wait_for(self._do_apply(cmd), self.COMMAND_TIMEOUT - 1)
                ok = True
            except (Exception, asyncio.CancelledError) as e:
                if isinstance(e, asyncio.CancelledError) and self._stopping:
                    raise
                logger.error(f"Tapo '{self.node}': command {cmd} failed: {e!r}")
                await self._failed(e)
                ok = False
        self.emit(self.to_record(self.state))
        return ok

    async def _do_apply(self, cmd):
        if self.dev is None:
            await self._connect()
        dev = self.dev
        light = self._light(dev)
        on = cmd.get("state_on")
        if on is not None:
            on = onoff_command_value(on)
            if on == "toggle":
                # Toggle what the bulb is now, not what the last poll saw
                # (the wall switch may have changed it since).
                await asyncio.wait_for(dev.update(), self.TIMEOUT)
                on = 0.0 if dev.is_on else 1.0
        if "color_temp" in cmd:
            await light.set_color_temp(int(round(cmd["color_temp"])))
        if "hue" in cmd or "saturation" in cmd:
            hsv = light.hsv
            await light.set_hsv(int(round(cmd.get("hue", hsv[0]))),
                                int(round(cmd.get("saturation", hsv[1]))),
                                int(round(cmd.get("brightness", light.brightness))))
        elif "brightness" in cmd:
            await light.set_brightness(int(round(cmd["brightness"])))
        if on is not None:
            await (dev.turn_on() if on else dev.turn_off())
        logger.info(f"Tapo command -> {self.node}: {cmd}")
        # Commands return no state: read it back.
        await asyncio.wait_for(dev.update(), self.TIMEOUT)
        self._seen(dev)

    # ------------------------------------------------------------------ #
    #  Firmware                                                          #
    # ------------------------------------------------------------------ #
    def firmware(self, action):
        """
        ``"check"``: ask TP-Link for the latest firmware.
        ``"install"``: install it (the bulb reboots and is away for a while).
        Returns ``(ok, message)``.
        """
        if action not in ("check", "install"):
            return False, f"unknown firmware action {action!r}"
        if not self.reachable:
            return False, "the bulb is not reachable"
        if not self.info.get("cloud"):
            return False, "no internet access: lift the router block to update"
        try:
            return self._run_on_loop(self._firmware(action), 60)
        except CommandError as e:
            return False, str(e)

    async def _firmware(self, action):
        async with self._lock:
            firmware = self._module(self.dev, "Firmware") if self.dev else None
            if firmware is None:
                return False, "this bulb has no firmware module"
            try:
                await firmware.check_latest_firmware()
            except Exception as e:
                return False, f"could not check for firmware: {e}"
            latest = getattr(firmware, "latest_firmware", None)
            available = bool(getattr(firmware, "update_available", False))
            self.info.update({"latest_firmware": latest, "update_available": available})
            if action == "check":
                return True, (f"firmware {latest} is available" if available
                              else "the firmware is up to date")
            if not available:
                return False, "the firmware is up to date"
            self.updating_since = time.time()
            asyncio.get_running_loop().create_task(self._install(firmware))
            return True, f"installing {latest}; the bulb restarts and is away for a few minutes"

    async def _install(self, firmware):
        try:
            await firmware.update()
            logger.info(f"Tapo '{self.node}': firmware update finished")
        except Exception as e:
            logger.warning(f"Tapo '{self.node}': firmware update: {e!r}")
