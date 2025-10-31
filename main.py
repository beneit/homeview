import json
import threading
import time
from datetime import datetime, UTC

import dash
from dash import dcc, html, Input, Output
from influxdb_client import InfluxDBClient, Point, WriteOptions
from influxdb_client.client.write_api import SYNCHRONOUS

from app.sensors.dht import DHTSensor
from app.tabs.dashboard import get_dashboard_layout, register_dashboard_callbacks
from app.tabs.models import get_models_layout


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


def sanitize_bucket_name(name: str) -> str:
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
dash_app = dash.Dash(__name__, suppress_callback_exceptions=True)
dash_app.title = "Homeview"

DARK_MODE = True  # easily switchable later
THEME = "plotly_dark" if DARK_MODE else "plotly_white"
BG_COLOR = "#111111" if DARK_MODE else "#ffffff"
TEXT_COLOR = "#e0e0e0" if DARK_MODE else "#000000"

dash_app.layout = html.Div(
    style={"display": "flex", "height": "100vh", "backgroundColor": BG_COLOR, "color": TEXT_COLOR},
    children=[
        html.Div(
            [
                html.H2("🏠 Dashboard", style={"textAlign": "center", "marginBottom": "2em"}),
                html.Div(
                    [
                        html.Div("Dashboard", id="nav-dashboard", n_clicks=0,
                                 style={"padding": "10px", "cursor": "pointer"}),
                        html.Div("Models", id="nav-models", n_clicks=0,
                                 style={"padding": "10px", "cursor": "pointer"}),
                    ]
                ),
            ],
            style={
                "width": "220px",
                "backgroundColor": "#222222" if DARK_MODE else "#f8f8f8",
                "padding": "20px",
                "boxShadow": "2px 0 5px rgba(0,0,0,0.2)",
            },
        ),
        html.Div(
            id="main-content",
            style={"flex": 1, "padding": "2em", "overflowY": "scroll"},
        ),
    ],
)

# Register tab callbacks
@dash_app.callback(
    Output("main-content", "children"),
    Output("nav-dashboard", "style"),
    Output("nav-models", "style"),
    Input("nav-dashboard", "n_clicks"),
    Input("nav-models", "n_clicks"),
)
def switch_tab(dash_click, model_click):
    ctx = dash.callback_context
    if not ctx.triggered:
        section = "nav-dashboard"
    else:
        section = ctx.triggered[0]["prop_id"].split(".")[0]

    base_style = {"padding": "10px", "cursor": "pointer"}
    active_style = base_style | {"backgroundColor": "#333333" if DARK_MODE else "#dddddd"}
    
    if section == "nav-models":
        return get_models_layout(), base_style, active_style
    else:
        return (
            get_dashboard_layout(THEME, client, sensors, INFLUX_ORG, INFLUX_BUCKET_PREFIX),
            active_style,
            base_style,
        )


# Register callbacks that belong specifically to the dashboard tab
register_dashboard_callbacks(dash_app, client, sensors, INFLUX_ORG, INFLUX_BUCKET_PREFIX, THEME)


# ---------- MAIN ----------
if __name__ == "__main__":
    threading.Thread(target=acquisition_loop, daemon=True).start()
    dash_app.run(host=HOST, port=PORT, debug=True)