import json
import threading
import time
from datetime import datetime

import dash
from dash import dcc, html
from dash.dependencies import Input, Output
import plotly.graph_objects as go
import pandas as pd
from influxdb_client import InfluxDBClient, Point, WriteOptions
from influxdb_client.client.write_api import SYNCHRONOUS

from app.sensors.dht import DHTSensor


# ---------- CONFIG LOADING ----------
with open("config/dashboard.json") as f:
    config = json.load(f)
with open("config/sensors.json") as f:
    sensors = json.load(f)

INFLUX_URL = config["influx"]["url"]
INFLUX_TOKEN = config["influx"]["token"]
INFLUX_ORG = config["influx"]["org"]
INFLUX_BUCKET = config["influx"]["bucket"]

SENSOR_READ_INTERVAL = sensors["read_interval_sec"]
HOST = config["server"]["host"]
PORT = config["server"]["port"]


# ---------- DATABASE SETUP ----------
client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)

# Check if bucket exists; if not, create it
buckets_api = client.buckets_api()
existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
if INFLUX_BUCKET not in existing_buckets:
    print(f"Creating bucket '{INFLUX_BUCKET}'...")
    buckets_api.create_bucket(bucket_name=INFLUX_BUCKET, org=INFLUX_ORG)

write_api = client.write_api(write_options=SYNCHRONOUS)
query_api = client.query_api()


# ---------- DATA ACQUISITION ----------
sensor = DHTSensor()

def acquisition_loop():
    """Continuously read data and write to InfluxDB."""
    while True:
        try:
            reading = sensor.read()
            if reading:
                point = (
                    Point("sensor_readings")
                    .field("Temperature", float(reading["Temperature"]))
                    .field("Humidity", float(reading["Humidity"]))
                    .time(datetime.utcnow())
                )
                write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=point)
                print(f"[{datetime.now()}] Wrote data: {reading}")
        except Exception as e:
            print("Error reading/writing sensor:", e)
        time.sleep(SENSOR_READ_INTERVAL)


# ---------- DASH APP ----------
dash_app = dash.Dash(__name__)
dash_app.title = "Live Sensor Dashboard"

dash_app.layout = html.Div(
    style={"font-family": "sans-serif", "padding": "2em"},
    children=[
        html.H1("🌡️ Home Sensor Dashboard", style={"text-align": "center"}),

        html.Div(
            [
                html.Label("Select time range:"),
                dcc.Dropdown(
                    id="time-range",
                    options=[
                        {"label": "Last 10 minutes", "value": "-10m"},
                        {"label": "Last 1 hour", "value": "-1h"},
                        {"label": "Last 6 hours", "value": "-6h"},
                        {"label": "Last 24 hours", "value": "-24h"},
                    ],
                    value="-1h",
                    clearable=False,
                    style={"width": "200px"},
                ),
            ],
            style={"margin-bottom": "1em"},
        ),

        dcc.Graph(id="live-graph"),
        dcc.Interval(id="interval-update", interval=10_000, n_intervals=0),
    ],
)


# ---------- CALLBACKS ----------
@dash_app.callback(
    Output("live-graph", "figure"),
    Input("interval-update", "n_intervals"),
    Input("time-range", "value"),
)
def update_graph(_, time_range):
    """Query the latest sensor data and update the plot."""
    query = f"""
    from(bucket: "{INFLUX_BUCKET}")
      |> range(start: {time_range})
      |> filter(fn: (r) => r._measurement == "sensor_readings")
      |> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value")
      |> keep(columns: ["_time", "temperature", "humidity"])
    """

    try:
        df = query_api.query_data_frame(query)
        if len(df) == 0:
            raise ValueError("No data yet")

        df["_time"] = pd.to_datetime(df["_time"])
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=df["_time"], y=df["temperature"], name="Temperature (°C)", mode="lines+markers"))
        fig.add_trace(go.Scatter(x=df["_time"], y=df["humidity"], name="Humidity (%)", mode="lines+markers"))
        fig.update_layout(
            title=f"Sensor Readings ({time_range})",
            xaxis_title="Time",
            yaxis_title="Value",
            template="plotly_white",
        )
        return fig

    except Exception as e:
        fig = go.Figure()
        fig.add_annotation(text=f"Error loading data: {e}", showarrow=False)
        return fig


# ---------- MAIN ----------
if __name__ == "__main__":
    threading.Thread(target=acquisition_loop, daemon=True).start()
    dash_app.run_server(host=HOST, port=PORT, debug=True)