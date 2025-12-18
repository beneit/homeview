import asyncio
import json
import logging
import time
import os
import sys

from influxdb_client import InfluxDBClient
from bleak import BleakScanner

from app.sensors.dht import DHTSensor
from app.util.influxdb import get_bucket_from_sensor, write_to_influx
from app.sensors.nrf import decode_ble_data


LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)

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
            logging.error(f"Error polling {node}: {e}")
            await asyncio.sleep(interval)  # Wait a minute (?) before retrying on error


async def influx_writer_task(data_queue, influx_client):
    """Pulls data from the queue and writes to InfluxDB. data_queue.get format is node, data. node is the name of the
    node and data is a dict with fields and values"""
    while True:
        node, data = await data_queue.get()
        try:
            # remove and reformat data as necessary:
            cfg = SENSOR_CONFIG[node]
            expected_measurements = {key.lower() for key in cfg['measurements'].keys()}
            for field in list(data.keys()):
                if field.lower() not in expected_measurements:
                    data.pop(field)
            # tags = {"sensor_id": node, "location": cfg['name']}
            tags = {}
            await asyncio.to_thread(write_to_influx, influx_client, INFLUX_ORG, cfg["bucket"], cfg["name"], tags, data)
        except Exception as e:
            logging.error(f"Error while handling data: {data} from {node}: {e}")
        finally:
            data_queue.task_done()


def detection_callback(device, advertisement_data, data_queue):
    """Decodes BLE data AND performs deduplication check."""
    data = decode_ble_data(advertisement_data)
    if data and data['device_id'] in BLE_NODES:
        ble_id = data['device_id']
        current_time = time.time()
        last_time = LAST_RECORDED_TIME.get(ble_id)
        time_since_last_record = current_time - (last_time if last_time is not None else 0)
        
        if time_since_last_record > GRACE_PERIOD_SECONDS or last_time is None:
            node = BLE_NODES[ble_id]
            LAST_RECORDED_TIME[ble_id] = current_time
            asyncio.create_task(data_queue.put((node, data)))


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
    
    # Start all PULL node producer tasks and inventory the BLE devices
    polling_tasks = []
    need_ble = False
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
                logging.error((f"No id for sensor type '{s_type}', skipping {node}"))
        else:
            logging.error((f"No handler for sensor type '{s_type}', skipping {node}"))
    
    # Start the single BLE SCANNER producer task using a context manager
    if need_ble:
        logging.info("Starting BLE scanner and polling tasks...")
        scanner = BleakScanner(detection_callback=lambda d, ad: detection_callback(d, ad, data_queue))
        # RETRY LOOP: Allow time for the OS to release the adapter
        # FORCED CLEANUP: 
        # Attempt to stop any 'zombie' scans before entering the context manager.
        try:
            await scanner.stop()
        except Exception:
            pass  # Ignore errors if no scan was actually running
        async with scanner:
            logging.info("Scanner successfully started and bound to DBus.")
            await asyncio.Event().wait()
    else:
        logging.info("No BLE sensors found in config. Script will stay alive for other tasks.")
        await writer_task  # This keeps the script alive for DHT sensors
    logging.info("Main function reached the end. Exiting.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Program stopped manually.")
