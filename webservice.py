import atexit
import json
import logging
import mimetypes
import os
import sys
from datetime import datetime

from flask import Flask, redirect, send_from_directory
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS

from app.api import Services, register as register_api
from app.automation.state import WorldState, cached_reader, field_catalog
from app.automation.store import DEFAULT_PATH as AUTOMATIONS_PATH, AutomationStore
from app.floorplan.store import DEFAULT_PATH as FLOORPLAN_PATH, FloorplanStore
from app.devices import Devices
from app.modes.store import DEFAULT_PATH as MODES_PATH, ModeStore
from app.devices.zigbee.client import ZigbeeClient
from app.util.influxdb import get_bucket_from_sensor, get_latest_reading


LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)

# The frontend polls the JSON API from every open tab and widget. The WSGI
# server logs one INFO line per request, so an open browser produces a steady
# stream of them, none of them about anything that happened. They drown the
# application's own log in journalctl, so the request logger is raised to
# WARNING (where a 4xx/5xx still shows). Set WERKZEUG_LOG_LEVEL=INFO to get
# them back when debugging the HTTP layer.
logging.getLogger('werkzeug').setLevel(
    os.environ.get('WERKZEUG_LOG_LEVEL', 'WARNING').upper())

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# ---------- CONFIG LOADING ----------
with open("config/dashboard.json") as f:
    DASHBOARD_CONFIG = json.load(f)
with open("config/devices.json") as f:
    DEVICE_CONFIG = {k: v for k, v in json.load(f).items() if v.get("enabled", True)}

# Devices are split by role, not by transport:
#   sensor   -> recorded and plotted (Dashboard / Sensors tabs)
#   actuator -> switchable (Actuators tab)
#   remote   -> sends button presses; recorder.py turns them into commands
# app/api makes the same split for its routes (app.api.common.Services).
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


# ---------- MODELS ----------
# The Models tab's runtime (app/models/, designs/model-design.md). Jobs
# (data set builds, training) run one at a time in a child process with its
# own InfluxDB client; the runtime thread hands them over and runs the
# prediction ticks of the active models. A lock file keeps a second
# webservice from running a second runtime.
from app.models.jobs import JobQueue
from app.models.runtime import ModelRuntime
from app.models.store import ModelStore

MODELS_CONFIG = DASHBOARD_CONFIG.get("models") or {}
MODEL_STORE = ModelStore(PROJECT_ROOT, DEVICE_CONFIG, TIMEZONE)
MODEL_JOBS = JobQueue(MODEL_STORE, context={
    "root": PROJECT_ROOT,
    "devices": os.path.join(PROJECT_ROOT, "config", "devices.json"),
    "dashboard": os.path.join(PROJECT_ROOT, "config", "dashboard.json"),
    "timezone": TIMEZONE,
    "source": {"kind": "influx"},
}, niceness=MODELS_CONFIG.get("job_niceness", 10))
# Prediction ticks (build step 11) read sensors and model outputs through
# the webservice's own client and write to <prefix>_models in one batch.
from app.models.execution import Executor, InfluxSink
from app.models.source import InfluxSource
MODEL_EXECUTOR = Executor(MODEL_STORE,
                          InfluxSource(client, INFLUX_ORG, INFLUX_BUCKET_PREFIX),
                          InfluxSink(client, INFLUX_ORG, f"{INFLUX_BUCKET_PREFIX}_models"),
                          tz=TIMEZONE)
MODEL_RUNTIME = ModelRuntime(MODEL_STORE, MODEL_JOBS,
                             executor=MODEL_EXECUTOR if MODELS_CONFIG.get("execution", True) else None,
                             tick_delay=MODELS_CONFIG.get("tick_delay_sec", 5))
MODEL_RUNTIME.start()
atexit.register(MODEL_RUNTIME.stop)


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

# The device interfaces: they read the Zigbee cache in the app's terms
# ("state_on": 1.0, not "state": "ON") and carry out commands. Recording is
# the recorder's job; the web service only polls what has no other live
# source (the Tapo bulbs), in a thread of its own.
DEVICES = Devices(DEVICE_CONFIG, zigbee_client=zigbee_client,
                  tapo_account=DASHBOARD_CONFIG.get("tapo"))
DEVICES.log_errors()
DEVICES.start_live()
# Groups and their modes (config/modes.json): switched from the app and the
# floorplan, edited in the Actuators tab. The dispatcher finds it here.
DEVICES.modes = ModeStore(MODES_PATH, DEVICES)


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
    devices=DEVICES,
    timezone=TIMEZONE,
    fallback_reader=cached_reader(_influx_reader, ttl=PREVIEW_CACHE_TTL),
)


# ---------- FLASK APP ----------
# The browser gets static files from static/ (the frontend, with the widgets in
# static/widgets/) and JSON from /api/... (app/api/). There is no server-side
# rendering: every page is plain HTML/JS. See designs/frontend-port-design.md.
STATIC_DIR = os.path.join(PROJECT_ROOT, "static")
WIDGETS_DIR = os.path.join(STATIC_DIR, "widgets")

# static_folder=None: the routes below serve static/ themselves, at /, without
# caching (an edited file shows up on the next reload, as under Dash).
app = Flask(__name__, static_folder=None)

# Some Windows installs map .js to text/plain in the registry, and browsers
# refuse to run an ES module served that way.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")


# ---------- JSON API ----------
# Every JSON route lives in app/api/ as a Flask blueprint; this only hands the
# blueprints what was built above. The frontend's URLs are relative
# ("api/sensors"), the widgets' too ("../api/..." from widgets/).
SERVICES = Services(
    dashboard_config=DASHBOARD_CONFIG,
    device_config=DEVICE_CONFIG,
    influx_client=client,
    influx_org=INFLUX_ORG,
    zigbee_client=zigbee_client,
    devices=DEVICES,
    world=WORLD,
    automation_store=AUTOMATION_STORE,
    floorplan_store=FLOORPLAN_STORE,
    catalog=FIELD_CATALOG,
    root=PROJECT_ROOT,
    assets_dir=WIDGETS_DIR,
    model_store=MODEL_STORE,
    model_jobs=MODEL_JOBS,
    model_runtime=MODEL_RUNTIME,
)
register_api(app, SERVICES)


# ---------- FRONTEND ----------
@app.route("/")
def frontend_index():
    return send_from_directory(STATIC_DIR, "index.html", max_age=0)


@app.route("/<path:filename>")
def frontend_static(filename):
    # The API's routes are more specific than this one, so they win; an
    # unknown /api/... path ends here and is answered as a JSON 404 by the
    # handler app/api registers.
    return send_from_directory(STATIC_DIR, filename, max_age=0)


@app.route("/app")
@app.route("/app/")
def old_frontend_address():
    # The new frontend ran at /app/ next to Dash until the switch-over; keep
    # bookmarks working. The hash (#sensors) survives the redirect.
    return redirect("/", code=301)


# ---------- MAIN ----------
if __name__ == "__main__":
    app.run(host=HOST, port=PORT, debug=False)
