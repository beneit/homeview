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
HEALTH_LOG_INTERVAL = 3600      # seconds between health reports while all is well
HEALTH_CHECK_INTERVAL = 300     # seconds between checks; a problem is reported at the next one
SLOW_WRITE_SEC = 2.0


class WriterStats:
    """
    What the writer task did, counted twice: since the last health report
    (for its totals) and since the last check (to tell whether something
    is wrong right now).
    """

    def __init__(self):
        self.writes = 0
        self.per_node = {}
        self.recent_writes = 0
        self.recent_slow = 0
        self.recent_errors = 0

    def wrote(self, node, duration):
        self.writes += 1
        self.per_node[node] = self.per_node.get(node, 0) + 1
        self.recent_writes += 1
        if duration > SLOW_WRITE_SEC:
            self.recent_slow += 1

    def failed(self):
        self.recent_errors += 1

    def take_recent(self):
        recent = (self.recent_writes, self.recent_slow, self.recent_errors)
        self.recent_writes = self.recent_slow = self.recent_errors = 0
        return recent

    def take_report(self):
        report = (self.writes, ", ".join(f"{node}: {count}" for node, count in self.per_node.items()))
        self.writes = 0
        self.per_node = {}
        return report


async def influx_writer_task(data_queue, influx_client, world=None, stats=None):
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
    stats = stats if stats is not None else WriterStats()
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
            stats.wrote(node, write_duration)

            # Log slow writes
            if write_duration > SLOW_WRITE_SEC:
                logging.warning(f"Slow InfluxDB write detected: {write_duration: .2f}s for {node}")
        except Exception as e:
            stats.failed()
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


async def health_log_task(data_queue, stats):
    """
    The writer's health in the log: hourly while all is well, every
    HEALTH_CHECK_INTERVAL while something is wrong (failed or slow writes,
    no writes at all, a long queue), and once more when it is over.
    """
    last_report = time.time()
    troubled = False
    while True:
        await asyncio.sleep(HEALTH_CHECK_INTERVAL)
        writes, slow, errors = stats.take_recent()
        queue_size = data_queue.qsize()
        problems = []
        if errors:
            problems.append(f"{errors} failed write{'' if errors == 1 else 's'}")
        if slow:
            problems.append(f"{slow} slow write{'' if slow == 1 else 's'} (> {SLOW_WRITE_SEC:g}s)")
        if not writes:
            problems.append("no writes at all")
        if queue_size > QUEUE_SIZE_WARNING_THRESHOLD:
            problems.append(f"queue size {queue_size}")
        minutes = HEALTH_CHECK_INTERVAL // 60

        if problems:
            total, node_stats = stats.take_report()
            logging.warning(f"Writer task unhealthy in the last {minutes} min: {'; '.join(problems)}. "
                            f"{total} writes since the last report, queue size: {queue_size}")
            if node_stats:
                logging.warning(f"Writes per node - {node_stats}")
            last_report = time.time()
            troubled = True
        elif troubled or time.time() - last_report >= HEALTH_LOG_INTERVAL - 1:
            total, node_stats = stats.take_report()
            again = " again" if troubled else ""
            span = round((time.time() - last_report) / 60)
            logging.info(f"Writer task healthy{again}: {total} writes in the last {span} min, "
                         f"queue size: {queue_size}")
            if node_stats:
                logging.info(f"Writes per node - {node_stats}")
            last_report = time.time()
            troubled = False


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
    writer_stats = WriterStats()
    writer_task = asyncio.create_task(influx_writer_task(data_queue, client, world, writer_stats))
    # Start the queue monitoring task and the health log
    monitor_task = asyncio.create_task(queue_monitor_task(data_queue))
    health_task = asyncio.create_task(health_log_task(data_queue, writer_stats))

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
    background_tasks = [writer_task, monitor_task, health_task, automation_task, *device_tasks]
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
