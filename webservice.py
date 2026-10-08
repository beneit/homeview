import atexit
import json
import logging
import os
import sys
from datetime import datetime

import dash
from dash import html, Input, Output
from flask import jsonify, request
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS

from app.automation import schema as automation_schema, status as automation_status
from app.automation.state import WorldState, cached_reader, field_catalog
from app.automation.store import DEFAULT_PATH as AUTOMATIONS_PATH, AutomationStore
from app.floorplan import live as floorplan_live, schema as floorplan_schema
from app.floorplan.store import DEFAULT_PATH as FLOORPLAN_PATH, FloorplanStore
from app.tabs import dashboard, models, system, sensors, actuators
from app.util.influxdb import get_bucket_from_sensor, get_latest_reading
from app.util.zigbee import ZigbeeClient, dispatch_specs


LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)

# Dash is a single-page app: every callback is an HTTP POST to
# /_dash-update-component, and the tabs poll on dcc.Interval components. The
# WSGI server logs one INFO line per request, so an open browser produces a
# steady stream of them -- several per poll, none of them about anything that
# happened. They drown the application's own log in journalctl, so the request
# logger is raised to WARNING (where a 4xx/5xx still shows). Set
# WERKZEUG_LOG_LEVEL=INFO to get them back when debugging the HTTP layer.
logging.getLogger('werkzeug').setLevel(
    os.environ.get('WERKZEUG_LOG_LEVEL', 'WARNING').upper())

# ---------- CONFIG LOADING ----------
with open("config/dashboard.json") as f:
    DASHBOARD_CONFIG = json.load(f)
with open("config/devices.json") as f:
    DEVICE_CONFIG = {k: v for k, v in json.load(f).items() if v.get("enabled", True)}

# Devices are split by role, not by transport:
#   sensor   -> recorded and plotted (Dashboard / Sensors tabs)
#   actuator -> switchable (Actuators tab)
#   remote   -> sends button presses; recorder.py turns them into commands
SENSOR_CONFIG = {k: v for k, v in DEVICE_CONFIG.items() if v.get("role", "sensor") == "sensor"}
CONTROL_CONFIG = {k: v for k, v in DEVICE_CONFIG.items()
                  if v.get("role") in ("actuator", "remote") and v.get("type") == "zigbee"}
# Every Zigbee device, whatever its role. The webservice subscribes to the
# sensors too -- not to record them, which is the recorder's job, but so the
# automation editor can show what a contact sensor or a plug is reporting right
# now while a condition is being written.
ZIGBEE_CONFIG = {k: v for k, v in DEVICE_CONFIG.items() if v.get("type") == "zigbee"}

INFLUX_URL = DASHBOARD_CONFIG["influx"]["url"]
INFLUX_TOKEN = DASHBOARD_CONFIG["influx"]["token"]
INFLUX_ORG = DASHBOARD_CONFIG["influx"]["org"]
INFLUX_BUCKET_PREFIX = DASHBOARD_CONFIG["influx"]["bucket"]

HOST = DASHBOARD_CONFIG["server"]["host"]
PORT = DASHBOARD_CONFIG["server"]["port"]

MQTT_HOST = DASHBOARD_CONFIG.get("mqtt", {}).get("host", "localhost")
MQTT_PORT = DASHBOARD_CONFIG.get("mqtt", {}).get("port", 1883)
MQTT_BASE_TOPIC = DASHBOARD_CONFIG.get("mqtt", {}).get("base_topic", "zigbee2mqtt")

TIMEZONE = DASHBOARD_CONFIG.get("timezone", "Europe/Berlin")
DASH_CFG = DASHBOARD_CONFIG["dashboard"]
# plots sub-config gets the timezone injected so the plot code can localize times
PLOTS_CFG = {**DASH_CFG["plots"], "timezone": TIMEZONE}


# ---------- AUTOMATIONS ----------
# The webservice owns config/automations.json: this is where it is edited. It
# does not evaluate anything -- the engine in recorder.py watches the file and
# picks up a save within one of its ticks, so saving here is deploying. The
# catalog (every device field and its kind, derived from devices.json) is what
# lets the store reject an automation that names a device or field that does
# not exist, before it ever reaches the engine.
FIELD_CATALOG = field_catalog(DEVICE_CONFIG)
AUTOMATION_STORE = AutomationStore(AUTOMATIONS_PATH, DEVICE_CONFIG, FIELD_CATALOG)
logging.info(f"Automations: {len(AUTOMATION_STORE.snapshot())} loaded from "
             f"{AUTOMATIONS_PATH}")

# How long a value may be reused for the editor's live readout. The sensors
# themselves report every few seconds, so a two-second cache costs nothing in
# freshness and turns "one query per field per poll per open editor" into
# something that cannot surprise InfluxDB.
PREVIEW_CACHE_TTL = 2.0


# ---------- FLOORPLAN ----------
# config/floorplan.json is hand-edited and never written by this process, so
# the store has no mutators -- only a reload that /api/floorplan calls on every
# request. Without it the endpoint would serve the copy that was on disk when
# the service started, and editing the file would appear to do nothing at all.
# The same catalog that keeps an automation from naming a device that does not
# exist keeps a badge from being bound to one.
FLOORPLAN_STORE = FloorplanStore(FLOORPLAN_PATH, DEVICE_CONFIG, FIELD_CATALOG)
logging.info(f"Floorplan: {len(FLOORPLAN_STORE.snapshot()['elements'])} elements "
             f"loaded from {FLOORPLAN_PATH}")
for _problem in FLOORPLAN_STORE.errors:
    logging.error(f"{FLOORPLAN_PATH}: {_problem}")


# ---------- DATABASE SETUP ----------
client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)

# Check if bucket exists; if not, create it
buckets_api = client.buckets_api()
existing_buckets = [b.name for b in buckets_api.find_buckets().buckets]
write_api = client.write_api(write_options=SYNCHRONOUS)


# ---------- DEVICE INITIALIZATION ----------
for node, cfg in DEVICE_CONFIG.items():
    # Ensure a bucket exists for each device. recorder.py creates them, so a
    # missing bucket usually just means the recorder has not seen this device yet.
    bucket_name = get_bucket_from_sensor(INFLUX_BUCKET_PREFIX, node)
    if bucket_name not in existing_buckets:
        logging.warning(f"No bucket '{bucket_name}' yet for device '{node}' ('{cfg['name']}'). "
                        f"It is created by recorder.py on first data.")
    cfg['bucket'] = bucket_name


# ---------- ZIGBEE CONTROL ----------
# The webservice keeps its own Zigbee2MQTT connection, separate from the
# recorder's. It is used for two things: sending commands, and holding the last
# known state of every controllable device so the Actuators tab can render
# instantly without querying InfluxDB.
#
# Because Zigbee2MQTT republishes a device's full state on every change, this
# cache is correct regardless of who caused the change -- this app, the Zigbee
# remote, or the physical button on the plug.
zigbee_client = ZigbeeClient(
    host=MQTT_HOST,
    port=MQTT_PORT,
    base_topic=MQTT_BASE_TOPIC,
    client_id=f"homeview-webservice-{os.getpid()}",
)
for node, cfg in ZIGBEE_CONFIG.items():
    zigbee_id = cfg.get("id")
    if zigbee_id and not str(zigbee_id).startswith("REPLACE_WITH"):
        # Only mains-powered actuators are asked to republish on connect; a
        # sleeping battery sensor has nothing to answer with and would only
        # time out noisily in the Zigbee2MQTT log.
        zigbee_client.register(node, zigbee_id, prime=cfg.get("role") == "actuator")
    elif node in CONTROL_CONFIG:
        logging.warning(f"Device '{node}' has no usable zigbee id; it will not be controllable")
zigbee_client.start()
atexit.register(zigbee_client.stop)


# ---------- LIVE VALUES FOR THE AUTOMATION EDITOR ----------
# The recorder's WorldState is fed by its own writer task; the webservice has
# no such stream, so Zigbee values come from the client's cache above and
# everything else (the BLE sensors) is fetched from InfluxDB on demand. This is
# only ever consulted while the editor is open.
def _influx_reader(node, field):
    cfg = DEVICE_CONFIG.get(node)
    if not cfg:
        return None, None
    reading = get_latest_reading(client, INFLUX_ORG, cfg["bucket"], [field], "-6h")
    entry = reading.get(field)
    if not entry:
        return None, None
    timestamp = None
    if entry.get("time"):
        try:
            timestamp = datetime.fromisoformat(
                entry["time"].replace("Z", "+00:00")).timestamp()
        except ValueError:
            timestamp = None
    return entry["value"], timestamp


WORLD = WorldState(
    DEVICE_CONFIG,
    zigbee_client=zigbee_client,
    timezone=TIMEZONE,
    fallback_reader=cached_reader(_influx_reader, ttl=PREVIEW_CACHE_TTL),
)


# ---------- DASH APP ----------
dash_app = dash.Dash(__name__, suppress_callback_exceptions=True)
dash_app.title = "Homeview"

DARK_MODE = True
THEME = "plotly_dark" if DARK_MODE else "plotly_white"
BG_COLOR = "#111111" if DARK_MODE else "#ffffff"
TEXT_COLOR = "#e0e0e0" if DARK_MODE else "#000000"


# ---------- JSON API FOR THE MODULAR HTML COMPONENTS ----------
# The overview and humidity-advisor widgets are standalone HTML/JS files in
# assets/. They are completely decoupled from Python and just poll these two
# same-origin endpoints for live readings. Presentation config (sensor order,
# colour scale, ...) is served alongside the data so the HTML stays a dumb
# renderer driven entirely by config/dashboard.json.

def _latest_value(bucket, field, lookback):
    reading = get_latest_reading(client, INFLUX_ORG, bucket, [field], lookback)
    entry = reading.get(field)
    return entry["value"] if entry else None


@dash_app.server.route("/api/overview")
def api_overview():
    ov = DASH_CFG["overview"]
    fields = ov.get("fields", ["Temperature", "Humidity"])
    lookback = ov.get("lookback", "-1h")
    sensors_out = []
    for node in ov.get("sensor_order", []):
        cfg = SENSOR_CONFIG.get(node)
        if not cfg:
            logging.warning(f"overview sensor_order references unknown sensor '{node}'")
            continue
        readings = get_latest_reading(client, INFLUX_ORG, cfg["bucket"], fields, lookback)
        entry = {"node": node, "name": cfg.get("name", node)}
        for field in fields:
            r = readings.get(field)
            entry[field] = r["value"] if r else None
            entry[f"{field}__time"] = r["time"] if r else None
        sensors_out.append(entry)
    return jsonify({
        "sensors": sensors_out,
        "fields": fields,
        "color_scale": ov.get("color_scale"),
    })


@dash_app.server.route("/api/advisor")
def api_advisor():
    adv = DASH_CFG["advisor"]
    lookback = adv.get("lookback", "-1h")
    indoor = SENSOR_CONFIG.get(adv["indoor_sensor"])
    outdoor = SENSOR_CONFIG.get(adv["outdoor_sensor"])
    
    def pair(cfg):
        if not cfg:
            return {"temp": None, "rh": None}
        return {
            "temp": _latest_value(cfg["bucket"], "Temperature", lookback),
            "rh": _latest_value(cfg["bucket"], "Humidity", lookback),
        }
    
    return jsonify({"indoor": pair(indoor), "outdoor": pair(outdoor)})


@dash_app.server.route("/api/actuators")
def api_actuators():
    """Live actuator state, for scripts or future standalone HTML widgets."""
    out = []
    for node, cfg in CONTROL_CONFIG.items():
        snap = zigbee_client.snapshot(node)
        out.append({
            "node": node,
            "name": cfg.get("name", node),
            "role": cfg.get("role"),
            "online": snap["online"],
            "last_seen": snap["last_seen"],
            "state": snap["state"],
        })
    return jsonify({"connected": zigbee_client.connected, "devices": out})


@dash_app.server.route("/api/floorplan")
def api_floorplan():
    """
    The floorplan: geometry, bindings and the current value of each of them.

    Geometry and values travel together on every poll even though the geometry
    rarely changes, because the alternative -- a separate endpoint for the
    config -- would need the client to decide when to re-fetch it, which is the
    same problem one level further away. ``config_version`` is what the
    renderer actually watches: it rebuilds the overlay when that changes and
    otherwise updates values in place, so a rebuild can never land between a
    click on a switch and its handler.

    The reload at the top is what makes editing config/floorplan.json take
    effect without restarting the service.
    """
    FLOORPLAN_STORE.reload_if_changed()
    return jsonify(floorplan_live.payload(
        FLOORPLAN_STORE.snapshot(),
        WORLD,
        DEVICE_CONFIG,
        config_version=FLOORPLAN_STORE.config_version(),
        load_errors=FLOORPLAN_STORE.errors,
    ))


@dash_app.server.route("/api/floorplan/set", methods=["POST"])
def api_floorplan_set():
    """
    Switch something from the drawing: ``{"target": "plug_1", "command": "toggle"}``.

    The spec format and the dispatcher are the ones the Zigbee remote's buttons
    and the automations engine already use, so there is exactly one code path
    from an intention to an MQTT publish -- one log format, one set of
    validation rules, and no chance of two of them drifting apart.

    Only devices that appear as a ``switch`` element in the current config may
    be commanded. The endpoint is same-origin and unauthenticated like the rest
    of this service, and that restriction is what keeps a dashboard from
    doubling as a remote control for every Zigbee device in the house. It also
    means there is no second list to prune when an element is removed.
    """
    FLOORPLAN_STORE.reload_if_changed()
    body = request.get_json(silent=True) or {}
    target = body.get("target")
    command = str(body.get("command", "toggle")).strip().lower()

    if target not in FLOORPLAN_STORE.commandable():
        logging.warning(f"floorplan: refused command for {target!r}, "
                        f"which is not a switch on the floorplan")
        return jsonify({"ok": False,
                        "error": f"{target!r} is not a switch on the floorplan"}), 403
    if command not in floorplan_schema.SWITCH_COMMANDS:
        return jsonify({"ok": False,
                        "error": f"unknown command {command!r}"}), 400

    sent = dispatch_specs(zigbee_client, DEVICE_CONFIG,
                          [{"target": target, "command": command}],
                          source="floorplan")
    if not sent:
        # The spec is valid, so this is the broker being unreachable rather
        # than a bad request. Saying so lets the renderer drop the pending ring
        # and show the failure instead of waiting for an echo that is not
        # coming.
        return jsonify({"ok": False, "sent": 0,
                        "error": "command was not accepted by the broker"}), 502
    return jsonify({"ok": True, "sent": sent,
                    "connected": zigbee_client.connected})


@dash_app.server.route("/api/automations")
def api_automations():
    """
    Automations and what the engine has done with them.

    Mirrors what the Actuators tab shows, for scripts and for checking from
    outside the browser whether the engine is alive at all.
    """
    AUTOMATION_STORE.reload_if_changed()
    status = automation_status.read_status()
    automations = []
    for item in AUTOMATION_STORE.snapshot():
        automations.append({
            **item,
            "summary": automation_schema.summary(item, DEVICE_CONFIG),
            "status": automation_status.automation_status(status, item["id"]),
        })
    return jsonify({
        "engine_alive": status.get("engine_alive"),
        "heartbeat_age": status.get("heartbeat_age"),
        "config_error": status.get("config_error"),
        "load_errors": AUTOMATION_STORE.errors,
        "automations": automations,
    })


# ---------- DASHBOARD TAB LAYOUT (config-driven section order) ----------
def build_dashboard_tab(theme):
    components = DASH_CFG.get("components", {})
    children = []
    for section in DASH_CFG.get("sections", ["plots"]):
        if section == "plots":
            children.append(dashboard.get_layout(theme, PLOTS_CFG))
            continue
        comp = components.get(section)
        if not comp:
            logging.warning(f"dashboard.sections lists '{section}' but no component is configured")
            continue
        src = comp["src"]
        height = comp.get("height", 300)
        refresh = comp.get("refresh_sec", 0)
        children.append(
            html.Iframe(
                id=f"{section}-iframe",
                src=f"/assets/{src}?refresh={refresh}",
                style={
                    "width": "100%",
                    "height": f"{height}px",
                    "border": "none",
                    "marginBottom": "1.5em",
                },
            )
        )
    return html.Div(children)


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
                        html.Div("Sensors", id="nav-sensors", n_clicks=0,
                                 style={"padding": "10px", "cursor": "pointer"}),
                        html.Div("Actuators", id="nav-actuators", n_clicks=0,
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
    Output("nav-sensors", "style"),
    Output("nav-actuators", "style"),
    Output("nav-models", "style"),
    Output("nav-system", "style"),
    Input("nav-dashboard", "n_clicks"),
    Input("nav-sensors", "n_clicks"),
    Input("nav-actuators", "n_clicks"),
    Input("nav-models", "n_clicks"),
    Input("nav-system", "n_clicks"),
)
def switch_tab(dash_click, sensors_click, actuators_click, model_click, system_click):
    ctx = dash.callback_context
    if not ctx.triggered:
        section = "nav-dashboard"
    else:
        section = ctx.triggered[0]["prop_id"].split(".")[0]

    base_style = {"padding": "10px", "cursor": "pointer"}
    active_style = base_style | {"backgroundColor": "#333333" if DARK_MODE else "#dddddd"}

    # Select layout based on clicked button
    if section == "nav-sensors":
        main_content = sensors.get_layout()
        styles = (base_style, active_style, base_style, base_style, base_style)
    elif section == "nav-actuators":
        main_content = actuators.get_layout(DEVICE_CONFIG, AUTOMATION_STORE,
                                            FIELD_CATALOG)
        styles = (base_style, base_style, active_style, base_style, base_style)
    elif section == "nav-models":
        main_content = models.get_layout()
        styles = (base_style, base_style, base_style, active_style, base_style)
    elif section == "nav-system":
        main_content = system.get_layout()
        styles = (base_style, base_style, base_style, base_style, active_style)
    else:  # default to dashboard
        main_content = build_dashboard_tab(THEME)
        styles = (active_style, base_style, base_style, base_style, base_style)

    return (main_content,) + styles


# Register callbacks that belong specifically to the dashboard tab
dashboard.register_dashboard_callbacks(dash_app, client, SENSOR_CONFIG, INFLUX_ORG, THEME, PLOTS_CFG)

# Register callbacks for the sensors tab
sensors.register_sensors_callbacks(dash_app, client, SENSOR_CONFIG, INFLUX_ORG, TIMEZONE)

# Register callbacks for the actuators tab (this also covers the automations
# section embedded in it)
actuators.register_actuators_callbacks(dash_app, zigbee_client, DEVICE_CONFIG, TIMEZONE,
                                       automation_store=AUTOMATION_STORE,
                                       catalog=FIELD_CATALOG, world=WORLD)


# ---------- MAIN ----------
if __name__ == "__main__":
    dash_app.run(host=HOST, port=PORT, debug=False)
