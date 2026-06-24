import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
import time
import os
import sys

from influxdb_client import InfluxDBClient
from bleak import BleakScanner
import paho.mqtt.client as mqtt

from app.sensors.dht import DHTSensor
from app.util.influxdb import get_bucket_from_sensor, write_to_influx
from app.sensors.nrf import decode_ble_data
from app.util.physics import calculate_dew_point, calculate_absolute_humidity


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
with open("config/sensors.json") as f:
    SENSOR_CONFIG = json.load(f)

INFLUX_URL = DASHBOARD_CONFIG["influx"]["url"]
INFLUX_TOKEN = DASHBOARD_CONFIG["influx"]["token"]
INFLUX_ORG = DASHBOARD_CONFIG["influx"]["org"]
INFLUX_BUCKET_PREFIX = DASHBOARD_CONFIG["influx"]["bucket"]


# ---------- SENSOR HANDLER MAPPING ----------
# For Pullers
SENSOR_CLASS_MAP = {"DHT11": DHTSensor}
# For BLE devices
BLE_NODES = {}  # maps from ids to node
LAST_RECORDED_TIME = {}  # maps from ids to timestamps
GRACE_PERIOD_SECONDS = 0.5  # Should be a bit longer than the burst period but smaller than the interval

# Zigbee (via Zigbee2MQTT over MQTT)
ZIGBEE_NODES = {}  # maps ieee_address -> node name
MQTT_HOST = DASHBOARD_CONFIG.get("mqtt", {}).get("host", "localhost")
MQTT_PORT = DASHBOARD_CONFIG.get("mqtt", {}).get("port", 1883)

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


async def influx_writer_task(data_queue, influx_client):
    """Pulls data from the queue and writes to InfluxDB. data_queue.get format is node, data. node is the name of the
    node and data is a dict with fields and values"""
    write_count = 0
    write_count_per_node = {}
    last_log_time = time.time()
    while True:
        node, data = await data_queue.get()
        try:
            # remove and reformat data as necessary:
            cfg = SENSOR_CONFIG[node]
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


def on_zigbee_connect(client, userdata, flags, reason_code, properties):
    if not reason_code.is_failure:
        for ieee_address in ZIGBEE_NODES:
            client.subscribe(f"zigbee2mqtt/{ieee_address}")
        logging.info(f"Zigbee MQTT subscriber connected, subscribed to {len(ZIGBEE_NODES)} device(s)")
    else:
        logging.error(f"Zigbee MQTT connection failed: {reason_code}")


def on_zigbee_message(client, userdata, msg):
    try:
        parts = msg.topic.split("/")
        if len(parts) != 2:
            return
        ieee_address = parts[1]
        if ieee_address not in ZIGBEE_NODES:
            return
        data = json.loads(msg.payload.decode())
        node = ZIGBEE_NODES[ieee_address]
        loop = userdata["loop"]
        data_queue = userdata["data_queue"]
        asyncio.run_coroutine_threadsafe(data_queue.put((node, data)), loop)
    except Exception as e:
        logging.error(f"Error in on_zigbee_message: {e}", exc_info=True)


def start_zigbee_subscriber(data_queue, loop):
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        userdata={"loop": loop, "data_queue": data_queue}
    )
    client.on_connect = on_zigbee_connect
    client.on_message = on_zigbee_message
    try:
        client.connect(MQTT_HOST, MQTT_PORT)
        client.loop_start()
        logging.info(f"Zigbee MQTT subscriber started ({MQTT_HOST}:{MQTT_PORT})")
    except Exception as e:
        logging.error(f"Failed to start Zigbee MQTT subscriber: {e}")
    return client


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
    client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    # Check if bucket exists; if not, create it
    buckets_api = client.buckets_api()
    existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
    
    # ---------- SENSOR INITIALIZATION ----------
    for node, cfg in SENSOR_CONFIG.items():
        s_type = cfg["type"]
        cls = SENSOR_CLASS_MAP.get(s_type)
        if cls:
            cfg['instance'] = cls()
        # Ensure a bucket exists for each sensor
        bucket_name = get_bucket_from_sensor(INFLUX_BUCKET_PREFIX, node)
        if bucket_name not in existing_buckets:
            logging.info(f"Creating bucket '{bucket_name}'...")
            buckets_api.create_bucket(bucket_name=bucket_name, org=INFLUX_ORG)
        cfg['bucket'] = bucket_name
    
    data_queue = asyncio.Queue()
    # Start the central writer consumer task
    writer_task = asyncio.create_task(influx_writer_task(data_queue, client))
    # Start the queue monitoring task
    monitor_task = asyncio.create_task(queue_monitor_task(data_queue))
    
    # Start all PULL node producer tasks and inventory the BLE devices
    polling_tasks = []
    need_ble = False
    need_zigbee = False
    for node, cfg in SENSOR_CONFIG.items():
        s_type = cfg["type"]
        if s_type in SENSOR_CLASS_MAP:
            task = asyncio.create_task(poll_server_node_task(node, cfg, data_queue))
            polling_tasks.append(task)
        elif s_type == 'BLE':
            need_ble = True
            ble_id = cfg.get('id')
            if ble_id:
                BLE_NODES[ble_id] = node
            else:
                logging.error(f"No id for sensor type '{s_type}', skipping {node}")
        elif s_type == 'zigbee':
            need_zigbee = True
            zigbee_id = cfg.get('id')
            if zigbee_id:
                ZIGBEE_NODES[zigbee_id] = node
            else:
                logging.error(f"No id for sensor type 'zigbee', skipping {node}")
        else:
            logging.error(f"No handler for sensor type '{s_type}', skipping {node}")
    
    # Start Zigbee MQTT subscriber (runs in background thread via paho loop_start)
    if need_zigbee:
        loop = asyncio.get_event_loop()
        zigbee_mqtt_client = start_zigbee_subscriber(data_queue, loop)

    # Start the single BLE SCANNER producer task using a context manager
    if need_ble:
        logging.info("Starting BLE scanner and polling tasks...")
        loop = asyncio.get_event_loop()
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
