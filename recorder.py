import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import time
import os
import sys

from influxdb_client import InfluxDBClient
from bleak import BleakScanner

from app.sensors.dht import DHTSensor
from app.util.influxdb import get_bucket_from_sensor, write_to_influx
from app.sensors.nrf import decode_ble_data
from app.util.physics import calculate_dew_point, calculate_absolute_humidity
from app.util.zigbee import ZigbeeClient, dispatch_specs
from app.automation.engine import AutomationEngine
from app.automation.state import WorldState
from app.automation.status import StatusWriter
from app.automation import store as automation_store


# ---------- LOGGING ----------
os.makedirs('logs', exist_ok=True)
LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
logger = logging.getLogger()
logger.setLevel(LOG_LEVEL)
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setLevel(LOG_LEVEL)
console_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s')
console_handler.setFormatter(console_formatter)

file_handler = RotatingFileHandler(
    'logs/recorder.log',
    maxBytes=10*1024*1024,  # 10MB
    backupCount=5
)
file_handler.setLevel(logging.INFO)  # Only warnings and errors to file
file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s')
file_handler.setFormatter(file_formatter)

logger.addHandler(console_handler)
logger.addHandler(file_handler)

# ---------- CONFIG LOADING ----------
with open("config/dashboard.json") as f:
    DASHBOARD_CONFIG = json.load(f)
with open("config/devices.json") as f:
    DEVICE_CONFIG = {k: v for k, v in json.load(f).items() if v.get("enabled", True)}

INFLUX_URL = DASHBOARD_CONFIG["influx"]["url"]
INFLUX_TOKEN = DASHBOARD_CONFIG["influx"]["token"]
INFLUX_ORG = DASHBOARD_CONFIG["influx"]["org"]
INFLUX_BUCKET_PREFIX = DASHBOARD_CONFIG["influx"]["bucket"]

TIMEZONE = DASHBOARD_CONFIG.get("timezone", "Europe/Berlin")

# ---------- AUTOMATIONS ----------
# The recorder owns the automation engine: it already holds the Zigbee state
# cache and sees every BLE reading, so evaluating a rule needs no database
# query, and it is the process that is always running. The webservice only
# edits config/automations.json; the engine notices the change within one tick.
AUTOMATION_TICK_SEC = 5.0


# ---------- DEVICE HANDLER MAPPING ----------
# For Pullers
SENSOR_CLASS_MAP = {"DHT11": DHTSensor}
# For BLE devices
BLE_NODES = {}  # maps from ids to node
LAST_RECORDED_TIME = {}  # maps from ids to timestamps
GRACE_PERIOD_SECONDS = 0.5  # Should be a bit longer than the burst period but smaller than the interval

# Zigbee (via Zigbee2MQTT over MQTT)
MQTT_HOST = DASHBOARD_CONFIG.get("mqtt", {}).get("host", "localhost")
MQTT_PORT = DASHBOARD_CONFIG.get("mqtt", {}).get("port", 1883)
MQTT_BASE_TOPIC = DASHBOARD_CONFIG.get("mqtt", {}).get("base_topic", "zigbee2mqtt")


# Fields the smart plugs report as a whole number when idle ("power": 0) and as a
# fraction under load ("power": 41.2), InfluxDB fixes a field's type on the first
# write and then drops every point that disagrees, so the first idle message would
# prevent us from recording the non-zero values.
#
# This is a device quirk, so it is written out as an explicit list rather than
# inferred from units: nothing else in the config can accidentally acquire this
# behaviour, and an unrelated field cannot silently change type. If a future
# actuator shows the same habit, add its field names here.
ACTUATOR_FLOAT_FIELDS = {
    "current",
    "energy",
    "energy_month",
    "energy_today",
    "energy_yesterday",
    "power",
    "voltage",
}

# Remote-control rule engine.
# Zigbee scene remotes of the Tuya TS0044 family do not bind directly to other
# devices -- every button press is reported to the coordinator and nothing else
# happens. So the Pi has to translate the press into a command, which is what
# these two guards and dispatch_remote_action() below do.
ACTION_DEBOUNCE_SECONDS = 0.5   # ignore an identical repeat of the same action
STARTUP_IGNORE_SECONDS = 3.0    # ignore actions right after connect (retained replays)
LAST_ACTION = {}                # node -> (action, timestamp)
_START_TIME = time.time()

# BLE Watchdog settings
BLE_WATCHDOG_TIMEOUT = 300  # 5 minutes - restart scanner if no data received
BLE_HEARTBEAT_INTERVAL = 30  # Log scanner status every 30 seconds
LAST_BLE_DATA_TIME = {}  # Track last data time per BLE device
SCANNER_RESTART_COUNT = 0

# Monitoring
QUEUE_SIZE_WARNING_THRESHOLD = 50
QUEUE_SIZE_CHECK_INTERVAL = 30  # seconds


async def poll_server_node_task(node, cfg, data_queue):
    driver = cfg["instance"]
    interval = cfg["read_interval_sec"]
    
    while True:
        try:
            data_payload = await asyncio.to_thread(driver.read)
            if data_payload:
                await data_queue.put((node, data_payload))
            await asyncio.sleep(interval)
        
        except Exception as e:
            # logging.error(f"Error polling {node}: {e}") # TODO: Uncomment
            await asyncio.sleep(interval)  # Wait a minute (?) before retrying on error


async def influx_writer_task(data_queue, influx_client, world=None):
    """Pulls data from the queue and writes to InfluxDB. data_queue.get format is node, data. node is the name of the
    node and data is a dict with fields and values.

    This is also where the automation engine's view of the world is fed. The
    hook sits here rather than at the producers because by this point the
    payload has been filtered against the measurements whitelist and the
    derived fields (DewPoint, AbsoluteHumidity, state_on) have been added -- so
    the cache holds exactly what the database holds, for every transport at
    once. The cost is that a long InfluxDB backlog also delays the cache, which
    the engine warns about by watching the queue depth."""
    write_count = 0
    write_count_per_node = {}
    last_log_time = time.time()
    while True:
        node, data = await data_queue.get()
        try:
            # remove and reformat data as necessary:
            cfg = DEVICE_CONFIG[node]
            expected_measurements = {key.lower() for key in cfg['measurements'].keys()}
            if expected_measurements:  # empty dict = accept all fields
                for field in list(data.keys()):
                    if field.lower() not in expected_measurements:
                        data.pop(field)
            # tags = {"sensor_id": node, "location": cfg['name']}
            tags = {}
            
            # Additional logging of derived quantities
            if "temperature" in expected_measurements and "humidity" in expected_measurements:
                temp = data.get('Temperature')
                humidity = data.get('Humidity')
                if temp is not None and humidity is not None:
                    data['DewPoint'] = calculate_dew_point(temp, humidity)
                    data['AbsoluteHumidity'] = calculate_absolute_humidity(temp, humidity)
            
            # Switch state arrives as the string "ON"/"OFF", which is fine to store but
            # useless to plot or integrate. Store a numeric twin alongside it so that
            # "how long was this plug on" is a normal InfluxDB query.
            if isinstance(data.get('state'), str):
                data['state_on'] = 1.0 if data['state'].upper() == "ON" else 0.0
            
            # Remotes publish an empty action on their non-event messages; don't store those.
            if data.get('action') in ("", None):
                data.pop('action', None)
            
            if not data:
                continue
            
            if world is not None:
                world.update(node, data)

            # Write to client
            write_start = time.time()
            await asyncio.to_thread(write_to_influx, influx_client, INFLUX_ORG, cfg["bucket"], cfg["name"], tags, data)
            write_duration = time.time() - write_start
            write_count += 1
            write_count_per_node[node] = write_count_per_node.get(node, 0) + 1
            
            # Log slow writes
            if write_duration > 2.0:
                logging.warning(f"Slow InfluxDB write detected: {write_duration: .2f}s for {node}")
            
            # Periodic health log
            if time.time() - last_log_time > 300:  # Every 5 minutes
                node_stats = ", ".join([f"{node}: {count}" for node, count in write_count_per_node.items()])
                logging.info(f"Writer task healthy: {write_count} total writes, queue size: {data_queue.qsize()}")
                logging.info(f"Writes per node - {node_stats}")
                last_log_time = time.time()
                write_count = 0
                write_count_per_node.clear()
        except Exception as e:
            logging.error(f"Error while handling data: {data} from {node}: {e}")
        finally:
            data_queue.task_done()


async def queue_monitor_task(data_queue):
    """Monitors queue size and logs warnings if it grows too large"""
    while True:
        await asyncio.sleep(QUEUE_SIZE_CHECK_INTERVAL)
        queue_size = data_queue.qsize()

        if queue_size > QUEUE_SIZE_WARNING_THRESHOLD:
            logging.warning(f"Queue size is {queue_size}, which exceeds threshold of {QUEUE_SIZE_WARNING_THRESHOLD}. "
                            f"This suggests InfluxDB writes are slower than data arrival rate, or the writer task may "
                            f"have issues.")
        elif queue_size > 10:
            logging.info(f"Queue size: {queue_size} (normal backlog)")


# ---------- REMOTE CONTROL RULE ENGINE ----------
def dispatch_remote_action(zigbee_client, node, action):
    """
    Run the commands a remote's button press is mapped to.

    The mapping lives on the remote's own entry in devices.json under "actions"::

        "actions": {
            "1_single": [{"target": "plug_1", "command": "toggle"}],
            "4_hold":   [{"targets": ["plug_1", "plug_2"], "command": "off"}]
        }

    A single action may list several command specs, and a spec may address
    several targets, so one button can drive any number of actuators.
    """
    cfg = DEVICE_CONFIG.get(node, {})
    specs = cfg.get("actions", {}).get(action)
    if not specs:
        logging.info(f"Remote '{node}': action '{action}' is not mapped to anything")
        return

    dispatch_specs(zigbee_client, DEVICE_CONFIG, specs,
                   source=f"Remote '{node}', action '{action}'")


def normalise_zigbee_payload(cfg, data):
    """
    Make one Zigbee2MQTT payload safe to store, before it enters the queue.

    The writer task is generic and trusts what it is handed, so the producer is
    responsible for the quirks of its own transport. Two of those:

      * the energy-metering fields flip between int and float (see
        ACTUATOR_FLOAT_FIELDS) -- pin them to float so a bucket's field type
        cannot depend on whether the plug happened to be idle at the time
      * Zigbee2MQTT sends some attributes as nested objects (the plugs report
        "update" and "overload_protection" that way). InfluxDB stores scalars
        only. The measurements whitelist normally removes them; this also covers
        a device configured with "measurements": {} to record everything.

    Returns a new dict; the caller's payload is left alone.
    """
    payload = dict(data)

    if cfg.get("role") == "actuator":
        for field in ACTUATOR_FLOAT_FIELDS:
            value = payload.get(field)
            if isinstance(value, int) and not isinstance(value, bool):
                payload[field] = float(value)

    for field, value in list(payload.items()):
        if not isinstance(value, (int, float, bool, str)):
            payload.pop(field)

    return payload


def handle_zigbee_state(zigbee_client, node, data, data_queue, loop):
    """
    Called for every Zigbee2MQTT device message (on the MQTT network thread).

    Two jobs: hand a storage-safe payload to the InfluxDB writer, and -- if this
    device is a remote and the payload carries an action -- run the mapped
    commands.
    """
    cfg = DEVICE_CONFIG.get(node, {})
    try:
        payload = normalise_zigbee_payload(cfg, data)
        asyncio.run_coroutine_threadsafe(data_queue.put((node, payload)), loop)
    except Exception as e:
        logging.error(f"Could not queue data from {node}: {e}")

    if cfg.get("role") != "remote":
        return

    action = data.get("action")
    if not action:
        return

    now = time.time()
    if now - _START_TIME < STARTUP_IGNORE_SECONDS:
        logging.info(f"Remote '{node}': ignoring action '{action}' received during startup")
        return
    last_action, last_time = LAST_ACTION.get(node, (None, 0.0))
    if action == last_action and (now - last_time) < ACTION_DEBOUNCE_SECONDS:
        logging.debug(f"Remote '{node}': debounced repeat of '{action}'")
        return
    LAST_ACTION[node] = (action, now)

    logging.info(f"Remote '{node}': action '{action}'")
    dispatch_remote_action(zigbee_client, node, action)


def handle_zigbee_availability(node, online):
    logging.info(f"Zigbee device '{node}' is {'online' if online else 'OFFLINE'}")


def detection_callback(device, advertisement_data, data_queue, loop):
    """Decodes BLE data AND performs deduplication check."""
    try:
        data = decode_ble_data(advertisement_data)
        if data and data['device_id'] in BLE_NODES:
            ble_id = data['device_id']
            current_time = time.time()
            last_time = LAST_RECORDED_TIME.get(ble_id)
            time_since_last_record = current_time - (last_time if last_time is not None else 0)
    
            # Update last data time for watchdog
            LAST_BLE_DATA_TIME[ble_id] = current_time
            
            if time_since_last_record > GRACE_PERIOD_SECONDS or last_time is None:
                node = BLE_NODES[ble_id]
                LAST_RECORDED_TIME[ble_id] = current_time
                asyncio.run_coroutine_threadsafe(data_queue.put((node, data)), loop)
    except Exception as e:
        logging.error(f"Error in detection_callback: {e}", exc_info=True)


async def main():
    global _START_TIME
    client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    # Check if bucket exists; if not, create it
    buckets_api = client.buckets_api()
    existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
    
    # ---------- DEVICE INITIALIZATION ----------
    for node, cfg in DEVICE_CONFIG.items():
        d_type = cfg["type"]
        cls = SENSOR_CLASS_MAP.get(d_type)
        if cls:
            cfg['instance'] = cls()
        # Ensure a bucket exists for each device
        bucket_name = get_bucket_from_sensor(INFLUX_BUCKET_PREFIX, node)
        if bucket_name not in existing_buckets:
            logging.info(f"Creating bucket '{bucket_name}'...")
            buckets_api.create_bucket(bucket_name=bucket_name, org=INFLUX_ORG)
        cfg['bucket'] = bucket_name
    
    data_queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    zigbee_client = ZigbeeClient(
        host=MQTT_HOST,
        port=MQTT_PORT,
        base_topic=MQTT_BASE_TOPIC,
        client_id=f"homeview-recorder-{os.getpid()}",
        on_availability=handle_zigbee_availability,
    )
    zigbee_client.on_state = lambda node, data: handle_zigbee_state(
        zigbee_client, node, data, data_queue, loop
    )

    # What every device is reporting right now. Zigbee values are read straight
    # from the client's cache; BLE and polled values arrive via the writer task
    # below. Created before the writer task so the hook is never None.
    world = WorldState(DEVICE_CONFIG, zigbee_client=zigbee_client, timezone=TIMEZONE)

    # Start the central writer consumer task
    writer_task = asyncio.create_task(influx_writer_task(data_queue, client, world))
    # Start the queue monitoring task
    monitor_task = asyncio.create_task(queue_monitor_task(data_queue))

    # Start all PULL node producer tasks and inventory the BLE / Zigbee devices
    polling_tasks = []
    need_ble = False

    for node, cfg in DEVICE_CONFIG.items():
        d_type = cfg["type"]
        if d_type in SENSOR_CLASS_MAP:
            task = asyncio.create_task(poll_server_node_task(node, cfg, data_queue))
            polling_tasks.append(task)
        elif d_type == 'BLE':
            need_ble = True
            ble_id = cfg.get('id')
            if ble_id:
                BLE_NODES[ble_id] = node
            else:
                logging.error(f"No id for device type '{d_type}', skipping {node}")
        elif d_type == 'zigbee':
            zigbee_id = cfg.get('id')
            if zigbee_id and not str(zigbee_id).startswith("REPLACE_WITH"):
                # Only mains-powered devices are asked to republish their state on
                # connect. A sleeping battery device has no 'state' attribute and
                # would just time out noisily in the Zigbee2MQTT log.
                zigbee_client.register(node, zigbee_id, prime=cfg.get("role") == "actuator")
            else:
                logging.error(f"No usable id for zigbee device, skipping {node}")
        else:
            logging.error(f"No handler for device type '{d_type}', skipping {node}")
    
    # Start Zigbee MQTT subscriber (runs in a background thread via paho loop_start)
    _START_TIME = time.time()
    zigbee_client.start()

    # ---------- AUTOMATION ENGINE ----------
    # Actions are dispatched through the same function the remote-control rule
    # engine uses, so both produce identical log lines and target checks.
    automation_status = StatusWriter(tick=AUTOMATION_TICK_SEC)
    automation_engine = AutomationEngine(
        world,
        dispatch=lambda specs, source: dispatch_specs(
            zigbee_client, DEVICE_CONFIG, specs, source),
        path=automation_store.DEFAULT_PATH,
        status=automation_status,
        device_config=DEVICE_CONFIG,
        tick_sec=AUTOMATION_TICK_SEC,
        queue_depth=data_queue.qsize,
    )
    automation_task = asyncio.create_task(automation_engine.run())

    # asyncio only holds weak references to tasks, so a task whose only
    # reference goes out of scope can be garbage-collected mid-run. Keeping
    # them in one list is both the fix and the inventory of what is running.
    background_tasks = [writer_task, monitor_task, automation_task]
    logging.info(f"Background tasks running: {len(background_tasks)}")

    # Start the single BLE SCANNER producer task using a context manager
    if need_ble:
        logging.info("Starting BLE scanner and polling tasks...")
        scanner = BleakScanner(detection_callback=lambda d, ad: detection_callback(d, ad, data_queue, loop))
        # RETRY LOOP: Allow time for the OS to release the adapter
        # FORCED CLEANUP:
        # Attempt to stop any 'zombie' scans before entering the context manager.
        try:
            await scanner.stop()
        except Exception:
            pass  # Ignore all errors if no scan was actually running
        async with scanner:
            logging.info("Scanner successfully started and bound to DBus.")
            await asyncio.Event().wait()
    else:
        logging.info("No BLE sensors found in config. Script will stay alive for other tasks.")
        await writer_task  # This keeps the script alive for pull tasks
    logging.info("Main function reached the end. Exiting.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Program stopped manually.")
