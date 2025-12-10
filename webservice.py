import json
import logging
import os
import sys

import dash
from dash import html, Input, Output
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS

from app.tabs import dashboard, models, system
from app.util.influxdb import get_bucket_from_sensor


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

HOST = DASHBOARD_CONFIG["server"]["host"]
PORT = DASHBOARD_CONFIG["server"]["port"]


# ---------- DATABASE SETUP ----------
client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)

# Check if bucket exists; if not, create it
buckets_api = client.buckets_api()
existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
write_api = client.write_api(write_options=SYNCHRONOUS)


def sanitize_bucket_name(name: str) -> str:
    return name.replace(" ", "_").replace(":", "_")


# ---------- SENSOR INITIALIZATION ----------
for node, cfg in SENSOR_CONFIG.items():
    # Ensure a bucket exists for each sensor
    bucket_name = get_bucket_from_sensor(INFLUX_BUCKET_PREFIX, node)
    if bucket_name not in existing_buckets:
        logging.error(f"Couldn't find bucket: '{bucket_name}' for sensor: '{node}' with name: '{cfg['name']}'")
    cfg['bucket'] = bucket_name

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
                        html.Div("System", id="nav-system", n_clicks=0,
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
    Output("nav-system", "style"),
    Input("nav-dashboard", "n_clicks"),
    Input("nav-models", "n_clicks"),
    Input("nav-system", "n_clicks"),
)
def switch_tab(dash_click, model_click, system_click):
    ctx = dash.callback_context
    if not ctx.triggered:
        section = "nav-dashboard"
    else:
        section = ctx.triggered[0]["prop_id"].split(".")[0]

    base_style = {"padding": "10px", "cursor": "pointer"}
    active_style = base_style | {"backgroundColor": "#333333" if DARK_MODE else "#dddddd"}

    # Select layout based on clicked button
    if section == "nav-models":
        main_content = models.get_layout()
        styles = (base_style, active_style, base_style)
    elif section == "nav-system":
        main_content = system.get_layout()
        styles = (base_style, base_style, active_style)
    else:  # default to dashboard
        main_content = dashboard.get_layout(THEME, client, None, INFLUX_ORG)
        styles = (active_style, base_style, base_style)

    return (main_content,) + styles


# Register callbacks that belong specifically to the dashboard tab
dashboard.register_dashboard_callbacks(dash_app, client, SENSOR_CONFIG, INFLUX_ORG, THEME)


# ---------- MAIN ----------
if __name__ == "__main__":
    dash_app.run(host=HOST, port=PORT, debug=True)
