import json
import threading
import time
from datetime import datetime, UTC

import dash
from dash import dcc, html
from influxdb_client import InfluxDBClient, Point, WriteOptions
from influxdb_client.client.write_api import SYNCHRONOUS

from app.sensors.dht import DHTSensor
from app.tabs.dashboard import register_dashboard_tab
from app.tabs.models import register_models_tab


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
HOST = dashboard_config["server"]["host"]
PORT = dashboard_config["server"]["port"]
READ_INTERVAL = sensor_config["read_interval_sec"]

# ---------- SENSOR HANDLER MAPPING ----------
SENSOR_CLASS_MAP = {
    "DHT11": DHTSensor,
    # Add future sensors here: "BMP180": BMP180Sensor, etc.
}

# ---------- DATABASE SETUP ----------
client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)

# Check if bucket exists; if not, create it
buckets_api = client.buckets_api()
existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
write_api = client.write_api(write_options=SYNCHRONOUS)
query_api = client.query_api()


def sanitize_bucket_name(name: str) -> str:
    """Influx bucket-safe name: replace spaces and colons."""
    return name.replace(" ", "_").replace(":", "_")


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
        continue
    sensors[key] = {"instance": cls(), "name": s_name}
    
    # Ensure a bucket exists for each sensor
    bucket_name = sanitize_bucket_name(f"{INFLUX_BUCKET_PREFIX}_{s_name}")
    if bucket_name not in existing_buckets:
        print(f"Creating bucket '{bucket_name}'...")
        buckets_api.create_bucket(bucket_name=bucket_name, org=INFLUX_ORG)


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
        time.sleep(READ_INTERVAL)


# ---------- DASH APP ----------
dash_app = dash.Dash(__name__)
dash_app.title = "Homeview"

DARK_MODE = True  # easily switchable later
THEME = "plotly_dark" if DARK_MODE else "plotly_white"
BG_COLOR = "#111111" if DARK_MODE else "#ffffff"
TEXT_COLOR = "#e0e0e0" if DARK_MODE else "#000000"

dash_app.layout = html.Div(
    style={"font-family": "sans-serif", "background-color": BG_COLOR, "color": TEXT_COLOR, "height": "100vh"},
    children=[
        dcc.Tabs(
            id="tabs",
            value="dashboard",
            colors={
                "border": "gray",
                "primary": "#1f77b4",
                "background": BG_COLOR,
            },
            children=[
                dcc.Tab(label="Dashboard", value="dashboard", style={"color": TEXT_COLOR}),
                dcc.Tab(label="Models", value="models", style={"color": TEXT_COLOR}),
            ],
        ),
        html.Div(id="tab-content", style={"padding": "2em"}),
    ],
)

# Register tab callbacks
register_dashboard_tab(dash_app, client, sensors, INFLUX_ORG, INFLUX_BUCKET_PREFIX, THEME)
register_models_tab(dash_app)


# ---------- MAIN ----------
if __name__ == "__main__":
    threading.Thread(target=acquisition_loop, daemon=True).start()
    dash_app.run(host=HOST, port=PORT, debug=True)