import json
import threading
import time
from datetime import datetime, UTC

from influxdb_client import InfluxDBClient, Point, WriteOptions
from influxdb_client.client.write_api import SYNCHRONOUS

from app.sensors.dht import DHTSensor


# ---------- CONFIG LOADING ----------
with open("config/dashboard.json") as f:
    dashboard_config = json.load(f)
with open("config/sensors.json") as f:
    sensor_config = json.load(f)

INFLUX_URL = dashboard_config["influx"]["url"]
INFLUX_TOKEN = dashboard_config["influx"]["token"]
INFLUX_ORG = dashboard_config["influx"]["org"]
INFLUX_BUCKET_PREFIX = dashboard_config["influx"]["bucket"]

SENSOR_READ_INTERVAL = sensor_config["read_interval_sec"]
READ_INTERVAL = sensor_config["read_interval_sec"]

# ---------- SENSOR HANDLER MAPPING ----------
SENSOR_CLASS_MAP = {"DHT11": DHTSensor}

# ---------- DATABASE SETUP ----------
client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)

# Check if bucket exists; if not, create it
buckets_api = client.buckets_api()
existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
write_api = client.write_api(write_options=SYNCHRONOUS)


def sanitize_bucket_name(name: str) -> str:
    return name.replace(" ", "_")


# ---------- SENSOR INITIALIZATION ----------
sensors = {}
for key, cfg in sensor_config.items():
    if key == "read_interval_sec":
        continue
    s_type = cfg["type"]
    s_name = cfg["name"]
    cls = SENSOR_CLASS_MAP.get(s_type)
    if not cls:
        print(f"⚠️ No handler for sensor type '{s_type}', skipping {s_name}")
    sensors[key] = {"instance": cls(), "name": s_name}
    # Ensure a bucket exists for each sensor
    bucket_name = sanitize_bucket_name(f"{INFLUX_BUCKET_PREFIX}_{s_name}")
    if bucket_name not in existing_buckets:
        print(f"Creating bucket '{bucket_name}'...")
        buckets_api.create_bucket(bucket_name=bucket_name, org=INFLUX_ORG)


print("Starting recorder loop...", flush=True)
# ---------- DATA ACQUISITION ----------
def acquisition_loop():
    """Continuously read data and write to InfluxDB."""
    while True:
        for key, sdata in sensors.items():
            sensor_instance = sdata["instance"]
            sensor_name = sdata["name"]
            bucket = sanitize_bucket_name(f"{INFLUX_BUCKET_PREFIX}_{sensor_name}")
            
            try:
                reading = sensor_instance.read()
                if not reading:
                    print(f"[{datetime.now()}] Failed to read sensor for {bucket}")
                
                point = Point("readings").time(datetime.now(UTC))
                for field, value in reading.items():
                    point = point.field(field.capitalize(), float(value))
                
                write_api.write(bucket=bucket, org=INFLUX_ORG, record=point)
                print(f"[{datetime.now()}] Wrote {reading} to {bucket}")
                
            except Exception as e:
                print(f"Error reading from {sensor_name}: {e}")
                time.sleep(15)
        time.sleep(READ_INTERVAL)

if __name__ == "__main__":
    # threading.Thread(target=acquisition_loop, daemon=True).start()
    while True:
        for key, sdata in sensors.items():
            sensor_instance = sdata["instance"]
            sensor_name = sdata["name"]
            bucket = sanitize_bucket_name(f"{INFLUX_BUCKET_PREFIX}_{sensor_name}")
            
            try:
                reading = sensor_instance.read()
                if not reading:
                    print(f"[{datetime.now()}] Failed to read sensor for {bucket}")
                
                point = Point("readings").time(datetime.now(UTC))
                for field, value in reading.items():
                    point = point.field(field.capitalize(), float(value))
                
                write_api.write(bucket=bucket, org=INFLUX_ORG, record=point)
                print(f"[{datetime.now()}] Wrote {reading} to {bucket}")
            
            except Exception as e:
                print(f"Error reading from {sensor_name}: {e}")
                time.sleep(15)
        time.sleep(READ_INTERVAL)