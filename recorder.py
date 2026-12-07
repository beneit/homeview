import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import time
import os
import sys

from influxdb_client import InfluxDBClient

from app.devices import Devices
from app.devices.zigbee.client import ZigbeeClient
from app.util.influxdb import get_bucket_from_sensor, write_to_influx
from app.automation.engine import AutomationEngine
from app.automation.state import WorldState
from app.automation.status import StatusWriter
from app.automation import store as automation_store
from app.modes.store import DEFAULT_PATH as MODES_PATH, ModeStore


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

# Zigbee (via Zigbee2MQTT over MQTT)
MQTT_HOST = DASHBOARD_CONFIG.get("mqtt", {}).get("host", "localhost")
MQTT_PORT = DASHBOARD_CONFIG.get("mqtt", {}).get("port", 1883)
MQTT_BASE_TOPIC = DASHBOARD_CONFIG.get("mqtt", {}).get("base_topic", "zigbee2mqtt")

# Monitoring
QUEUE_SIZE_WARNING_THRESHOLD = 50
QUEUE_SIZE_CHECK_INTERVAL = 30  # seconds


async def influx_writer_task(data_queue, influx_client, world=None):
    """
    Pulls records from the queue, updates the world state and writes to InfluxDB.

    Queue items are ``(node, data, persist)``: ``data`` is a clean dict made by
    the device's interface (app/devices/), already filtered, translated and
    with its derived fields. The writer adds, drops and converts nothing.
    Every record updates the world state (the automation engine's view);
    only those with ``persist`` set are written to the database.

    The world-state hook sits here rather than at the producers so that it
    covers every transport at once. The cost is that a long InfluxDB backlog
    also delays it, which the engine warns about by watching the queue depth.
    """
    write_count = 0
    write_count_per_node = {}
    last_log_time = time.time()
    while True:
        node, data, persist = await data_queue.get()
        try:
            if not data:
                continue
            if world is not None:
                world.update(node, data)
            if not persist:
                continue

            cfg = DEVICE_CONFIG[node]
            write_start = time.time()
            await asyncio.to_thread(write_to_influx, influx_client, INFLUX_ORG, cfg["bucket"], cfg["name"], {}, data)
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


def handle_zigbee_availability(node, online):
    logging.info(f"Zigbee device '{node}' is {'online' if online else 'OFFLINE'}")


async def main():
    client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    # Check if bucket exists; if not, create it
    buckets_api = client.buckets_api()
    existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]

    # ---------- DEVICE INITIALIZATION ----------
    for node, cfg in DEVICE_CONFIG.items():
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

    # One interface per device (app/devices/): they translate the native
    # payloads into records for the writer, run the polling loops and the
    # remotes' button mappings, and carry out commands.
    devices = Devices(DEVICE_CONFIG, zigbee_client=zigbee_client,
                      tapo_account=DASHBOARD_CONFIG.get("tapo"))
    devices.log_errors()
    devices.attach(data_queue, loop)
    # Groups and their modes (config/modes.json), for the remotes' and the
    # automations' group commands. Reloaded when the file changes.
    devices.modes = ModeStore(MODES_PATH, devices)

    # What every device is reporting right now. Zigbee values are read from the
    # client's cache (through the interfaces); BLE and polled values arrive via
    # the writer task below. Created before the writer task so the hook is
    # never None.
    world = WorldState(DEVICE_CONFIG, zigbee_client=zigbee_client, timezone=TIMEZONE)

    # Start the central writer consumer task
    writer_task = asyncio.create_task(influx_writer_task(data_queue, client, world))
    # Start the queue monitoring task
    monitor_task = asyncio.create_task(queue_monitor_task(data_queue))

    # Connect to Zigbee2MQTT, start the polling loops and the BLE scanner.
    device_tasks = await devices.start()

    # ---------- AUTOMATION ENGINE ----------
    # Actions are dispatched through the same function the remote buttons use,
    # so both produce identical log lines and target checks.
    automation_status = StatusWriter(tick=AUTOMATION_TICK_SEC)
    automation_engine = AutomationEngine(
        world,
        dispatch=lambda specs, source: devices.dispatch(specs, source),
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
    background_tasks = [writer_task, monitor_task, automation_task, *device_tasks]
    logging.info(f"Background tasks running: {len(background_tasks)}")

    # Run until one of them ends (the writer never does; the BLE scanner only
    # on an error, which should restart the service).
    done, _ = await asyncio.wait(background_tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        if task.exception() is not None:
            logging.error(f"Task {task.get_name()} failed: {task.exception()!r}")
            raise task.exception()
    logging.info("Main function reached the end. Exiting.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Program stopped manually.")
