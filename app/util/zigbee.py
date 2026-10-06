"""
Shared Zigbee2MQTT client.

Both ``recorder.py`` and ``webservice.py`` talk to the same Zigbee network, but
they want different things from it:

    * the recorder wants every state message so it can archive it in InfluxDB,
      and it wants remote-control button presses so it can act on them
    * the webservice wants to know the *current* state of every actuator
      (on/off, online/offline, power draw) and wants to send commands

Both needs are served by one class, :class:`ZigbeeClient`, which keeps a
paho-mqtt connection open in a background thread, maintains an in-memory cache
of the last message per device, and publishes ``.../set`` commands.

Why a cache and not InfluxDB for the actuator state?
----------------------------------------------------
Zigbee2MQTT republishes a device's full state on *every* change, no matter who
caused it -- the app, the physical button on the plug, or the Zigbee remote.
Subscribing therefore gives us an authoritative, near-instant picture for free.
Reading it back out of InfluxDB would add a query round trip and a recorder
dependency for something we already have in memory.

Topics used (BASE defaults to ``zigbee2mqtt``):

    BASE/<id>                 -> device state, JSON            (subscribe)
    BASE/<id>/availability    -> {"state": "online"|"offline"}  (subscribe)
    BASE/<id>/set             -> command, JSON                  (publish)
    BASE/<id>/get             -> state request, JSON            (publish)

``<id>`` is the Zigbee2MQTT *friendly name*, which defaults to the device's
IEEE address. Keep them identical (see manual/DEVICE_SETUP.md) so that the
``id`` field in ``config/devices.json`` is the only identifier you ever need.
"""

import json
import logging
import threading
import time

import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)

DEFAULT_BASE_TOPIC = "zigbee2mqtt"

# Friendly command name -> payload sent to Zigbee2MQTT.
COMMAND_PAYLOADS = {
    "on": {"state": "ON"},
    "off": {"state": "OFF"},
    "toggle": {"state": "TOGGLE"},
}


def build_set_payload(spec):
    """
    Normalise one command spec from devices.json into an MQTT payload dict.

    Accepted forms::

        {"target": "plug_1", "command": "toggle"}
        {"targets": ["plug_1", "plug_2"], "command": "off"}
        {"target": "plug_1", "payload": {"state": "ON", "power_on_behavior": "on"}}

    Returns:
        dict | None: the payload to publish, or None if the spec is malformed.
    """
    if not isinstance(spec, dict):
        return None
    if "payload" in spec:
        payload = spec["payload"]
        return payload if isinstance(payload, dict) else None
    command = str(spec.get("command", "")).lower()
    return COMMAND_PAYLOADS.get(command)


def spec_targets(spec):
    """Return the list of device keys a command spec addresses."""
    if not isinstance(spec, dict):
        return []
    if "targets" in spec:
        targets = spec["targets"]
        return list(targets) if isinstance(targets, (list, tuple)) else [targets]
    target = spec.get("target")
    return [target] if target else []


def as_spec_list(value):
    """An action may map to a single command spec or a list of them."""
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def dispatch_specs(zigbee_client, device_config, specs, source=""):
    """
    Execute a list of command specs against the Zigbee network.

    This is the one place where a spec becomes an MQTT publish, shared by the
    two things that produce specs: a remote's button mapping in devices.json
    (handled by recorder.py's rule engine) and an automation's ``actions``
    list. One dispatcher means one log format, one set of validation errors,
    and no chance of the two drifting apart.

    Args:
        zigbee_client (ZigbeeClient): the connection to publish on.
        device_config (dict): devices.json, used to check targets.
        specs: one spec or a list of them.
        source (str): what asked for this, for the log line.

    Returns:
        int: how many commands were handed to the broker.
    """
    sent = 0
    for spec in as_spec_list(specs):
        payload = build_set_payload(spec)
        if payload is None:
            logger.error(f"{source or 'dispatch'}: cannot understand command spec {spec}")
            continue
        targets = spec_targets(spec)
        if not targets:
            logger.error(f"{source or 'dispatch'}: command spec {spec} names no target")
            continue
        for target in targets:
            target_cfg = (device_config or {}).get(target)
            if target_cfg is None:
                logger.error(f"{source or 'dispatch'}: unknown target '{target}'")
                continue
            if target_cfg.get("type") != "zigbee":
                logger.error(f"{source or 'dispatch'}: target '{target}' is not a "
                             f"zigbee device")
                continue
            if zigbee_client.publish_set(node=target, payload=payload):
                sent += 1
    return sent


class ZigbeeClient:
    """
    A thin, reconnecting Zigbee2MQTT client with a last-state cache.

    Args:
        host (str): MQTT broker host.
        port (int): MQTT broker port.
        base_topic (str): Zigbee2MQTT base topic.
        client_id (str): MQTT client id; must be unique per process.
        on_state (callable): ``fn(node, data)`` called for every device message.
        on_availability (callable): ``fn(node, online_bool)``.

    The callbacks run on the paho network thread -- keep them short and do not
    block. The recorder hands work straight to its asyncio queue; the
    webservice does not use them at all and just reads the cache.
    """

    def __init__(self, host="localhost", port=1883, base_topic=DEFAULT_BASE_TOPIC,
                 client_id=None, on_state=None, on_availability=None):
        self.host = host
        self.port = port
        self.base_topic = base_topic.rstrip("/")
        self.on_state = on_state
        self.on_availability = on_availability

        self._nodes = {}          # zigbee id -> node key
        self._prime = set()       # zigbee ids worth asking for state on connect
        self._ids = {}            # node key  -> zigbee id
        self._state = {}          # node key  -> last payload dict
        self._state_time = {}     # node key  -> unix time of last payload
        self._online = {}         # node key  -> bool
        self._acks = {}           # node key  -> threading.Event
        self._lock = threading.Lock()
        self._connected = False

        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.reconnect_delay_set(min_delay=1, max_delay=60)

    # ------------------------------------------------------------------ #
    #  Registration / lifecycle                                          #
    # ------------------------------------------------------------------ #
    def register(self, node, zigbee_id, prime=True):
        """
        Register a device before (or after) calling :meth:`start`.

        Args:
            prime (bool): ask the device to republish its state on connect, so
                the cache is populated immediately. Set False for sleeping
                battery devices, which have no state to report and would only
                produce a timeout in the Zigbee2MQTT log.
        """
        self._nodes[str(zigbee_id)] = node
        self._ids[node] = str(zigbee_id)
        if prime:
            self._prime.add(str(zigbee_id))
        if self._connected:
            self._subscribe_one(str(zigbee_id))

    @property
    def nodes(self):
        return dict(self._ids)

    def start(self):
        """Connect and run the network loop in a background thread."""
        if not self._nodes:
            logger.info("ZigbeeClient: no devices registered, not connecting")
            return False
        try:
            self._client.connect(self.host, self.port, keepalive=60)
        except Exception as e:
            logger.error(f"ZigbeeClient: initial connect to {self.host}:{self.port} failed: {e}. "
                         f"Will keep retrying in the background.")
            # loop_start still retries, so carry on rather than dying here.
        self._client.loop_start()
        logger.info(f"ZigbeeClient started ({self.host}:{self.port}, "
                    f"{len(self._nodes)} device(s))")
        return True

    def stop(self):
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    #  MQTT callbacks                                                    #
    # ------------------------------------------------------------------ #
    def _subscribe_one(self, zigbee_id):
        self._client.subscribe(f"{self.base_topic}/{zigbee_id}")
        self._client.subscribe(f"{self.base_topic}/{zigbee_id}/availability")

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logger.error(f"Zigbee MQTT connection failed: {reason_code}")
            return
        self._connected = True
        for zigbee_id in self._nodes:
            self._subscribe_one(zigbee_id)
        logger.info(f"Zigbee MQTT connected, subscribed to {len(self._nodes)} device(s)")
        # Prime the cache: ask the mains-powered devices to report current state.
        for zigbee_id in self._prime:
            self.request_state(zigbee_id=zigbee_id)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self._connected = False
        logger.warning(f"Zigbee MQTT disconnected ({reason_code}); paho will reconnect")

    def _on_message(self, client, userdata, msg):
        try:
            prefix = f"{self.base_topic}/"
            if not msg.topic.startswith(prefix):
                return
            rest = msg.topic[len(prefix):]
            is_availability = rest.endswith("/availability")
            zigbee_id = rest[: -len("/availability")] if is_availability else rest

            node = self._nodes.get(zigbee_id)
            if node is None:
                return

            raw = msg.payload.decode("utf-8", errors="replace")
            if is_availability:
                online = self._parse_availability(raw)
                with self._lock:
                    self._online[node] = online
                if self.on_availability:
                    self.on_availability(node, online)
                return

            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(f"Non-JSON payload on '{msg.topic}', ignoring: {raw[:120]!r}")
                return
            if not isinstance(data, dict):
                return
            with self._lock:
                self._state[node] = data
                self._state_time[node] = time.time()
                # A message proves the device is reachable even without the
                # availability feature enabled in Zigbee2MQTT.
                self._online.setdefault(node, True)
                event = self._acks.get(node)
            if event is not None:
                event.set()
            if self.on_state:
                self.on_state(node, data)
        except Exception as e:
            logger.error(f"Error handling Zigbee message on '{msg.topic}': {e}", exc_info=True)

    @staticmethod
    def _parse_availability(raw):
        """Z2M publishes {"state":"online"} (new) or a bare "online" (legacy)."""
        text = raw.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                text = str(parsed.get("state", ""))
        except json.JSONDecodeError:
            pass
        return text.strip().strip('"').lower() == "online"

    # ------------------------------------------------------------------ #
    #  Publishing                                                        #
    # ------------------------------------------------------------------ #
    def publish_set(self, node=None, payload=None, zigbee_id=None, wait_for_ack=0.0):
        """
        Send a command to a device.

        Args:
            node (str): device key from devices.json (preferred).
            payload (dict): e.g. ``{"state": "TOGGLE"}``.
            zigbee_id (str): used instead of ``node`` if the device is unknown.
            wait_for_ack (float): block up to this many seconds for Zigbee2MQTT
                to publish the resulting state, so the caller can render the
                real new state instead of guessing. 0 = fire and forget.

        Returns:
            bool: True if the command was handed to the broker.
        """
        target_id = zigbee_id or self._ids.get(node)
        if not target_id or not isinstance(payload, dict):
            logger.error(f"publish_set: bad request node={node} id={zigbee_id} payload={payload}")
            return False

        event = None
        if wait_for_ack and node:
            event = threading.Event()
            with self._lock:
                self._acks[node] = event

        topic = f"{self.base_topic}/{target_id}/set"
        try:
            info = self._client.publish(topic, json.dumps(payload))
            ok = info.rc == mqtt.MQTT_ERR_SUCCESS
        except Exception as e:
            logger.error(f"publish_set failed for {node or target_id}: {e}")
            ok = False

        if ok:
            logger.info(f"Zigbee command -> {node or target_id}: {payload}")
        if event is not None:
            event.wait(wait_for_ack)
            with self._lock:
                self._acks.pop(node, None)
        return ok

    def request_state(self, node=None, zigbee_id=None, fields=("state",)):
        """Ask a device to republish the given fields (primes the cache)."""
        target_id = zigbee_id or self._ids.get(node)
        if not target_id:
            return False
        payload = {field: "" for field in fields}
        try:
            self._client.publish(f"{self.base_topic}/{target_id}/get", json.dumps(payload))
            return True
        except Exception as e:
            logger.debug(f"request_state failed for {node or target_id}: {e}")
            return False

    # ------------------------------------------------------------------ #
    #  Cache access                                                      #
    # ------------------------------------------------------------------ #
    def get_state(self, node):
        """Last full payload for a device, or {} if nothing has arrived yet."""
        with self._lock:
            return dict(self._state.get(node, {}))

    def get_state_time(self, node):
        with self._lock:
            return self._state_time.get(node)

    def is_online(self, node, stale_after=None):
        """
        True/False/None (unknown).

        Uses the Zigbee2MQTT availability topic when it is enabled. If it is
        not, and ``stale_after`` seconds is given, falls back to "have we heard
        anything recently".
        """
        with self._lock:
            online = self._online.get(node)
            last = self._state_time.get(node)
        if online is False:
            return False
        if stale_after and last is not None:
            return (time.time() - last) < stale_after
        return online

    def snapshot(self, node):
        """Everything the UI needs about one device in a single call."""
        return {
            "state": self.get_state(node),
            "online": self.is_online(node),
            "last_seen": self.get_state_time(node),
        }

    @property
    def connected(self):
        return self._connected
