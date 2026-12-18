# homeview
 A dashboard to view and control appliances and environmental variables.

## Forecasts: your home, one step ahead
Your sensors already know a lot about tomorrow. The Variables, Data and Models tabs turn the history you have been recording into live forecasts - the living room in 15 minutes, the humidity tonight, the outdoor temperature at breakfast - right in the browser, on the Pi you already have, with no cloud and no extra service. Pick your channels and build a frozen, versioned data set; train anything from a one-click baseline to gradient-boosted trees; and watch every model scored side by side, first on the same held-out test data, then on what really happened. Switch the winner on and it predicts like clockwork, draws its forecast with honest error bars, skips (and tells you why) when a sensor goes quiet, and hands its predictions to your own formula variables and to other models as ordinary signals - so a dew-point margin, a "window open and cold outside" flag or an outdoor forecast feeding an indoor model is a few lines of text away. It works out of the box and gets better with scikit-learn. See [manual/MODELS.md](manual/MODELS.md).

## Installation Instructions
`git clone https://github.com/beneit/homeview.git`  
Consider creating a virtual environment  
Install required packages  
`pip install -r requirements.txt`
Run the bootstrap script and start the data collection, dashboard and updating services  
`python bootstrap.py`  
`sudo bash-scripts/install_services.sh`  

## Interact with the Services
### Listen
`journalctl -u sensor-recorder.service -f`  
`journalctl -u sensor-dashboard.service -f`  
### Stop
`systemctl stop sensor-dashboard.service`  
### Restart
`systemctl restart sensor-dashboard.service`  
### Disable
`systemctl disable sensor-dashboard.service`  
### Check status
`systemctl status sensor-dashboard.service`  

## Use main.py
`python main.py`  
Prints main.py usage pattern to console. Serves as entry point to manipulate services and data management by hand.  

## recorder.py
Records devices and stores data in influxDB. All devices - sensors, actuators and remotes - are defined in
config/devices.json. The recorder also runs the remote-control rule engine: a button press on a Zigbee scene
remote is looked up in that remote's `actions` block and turned into commands for the mapped actuators.
It also runs the automation engine (config/automations.json).

## config/automations.json
Time- and sensor-driven rules that switch actuators: triggers (time of day, interval, sensor state
change, numeric threshold), an optional condition, and a grouped list of actions. Written by the
webservice, executed by `recorder.py`, which reloads the file within about five seconds of a change -
no restart. Runtime state (last fired, skip reasons, engine heartbeat) is kept separately in
`logs/automations_status.json`. See manual/AUTOMATIONS.md.

## config/floorplan.json
The main dashboard view: your own drawing of the apartment (`static/widgets/floorplan.svg`, which you
export from any floorplan tool; it is gitignored) with live readings and clickable controls laid over it. The drawing is a dumb backdrop with no ids - it is maintained by
drawing - and this file says what sits on top of it and what each thing is bound to - it is maintained
by typing. Neither job requires touching the other file. Served by `/api/floorplan`, drawn by
`static/widgets/floorplan.html`, and re-read on every poll, so an edit takes effect with no restart and no
refresh. See manual/FLOORPLAN.md; `python3 util/floorplan_test.py` checks it against devices.json
with no browser, broker or database.

## config/devices.json
The single device inventory. `type` is the transport (`zigbee`, `BLE`, `DHT11`), `role` is the purpose
(`sensor`, `actuator`, `remote`), `measurements` what to record, in the app's names and units. Each kind of
device has an interface in `app/devices/` that translates between its own payloads and the app (records in,
commands out); `python3 util/devices_test.py` checks them with no hardware. See manual/DEVICE_SETUP.md for the
full reference and pairing instructions, and designs/devices-design.md for the reasoning. Tapo smart bulbs
need python-kasa (`pip install -r requirements-optional.txt`) and a `tapo` account block in config/dashboard.json.

## demo/ - the static demo
A made-up shop with its own devices, floorplan, automations and generated data, published as a static
copy of the frontend (no server). Build it and try it locally on any machine - only
`requirements-demo.txt` is needed, not the Pi packages:  
`pip install -r requirements-demo.txt`  
`python -m app.demo.export demo --out site`  
`python -m app.demo.serve site` and open http://localhost:8000  
The data replays in a four-week loop, exactly as simulated: switching a device is accepted, but no device
answers, so the control shows its pending state and then the recorded one. Automation, mode and model
edits are kept in the visitor's browser ("Reset demo" forgets them). See designs/frontend-port-design.md, "The demo".
The Variables, Data and Models tabs show `demo/config/variables/` and `demo/config/models/`: the export
builds the data sets and trains the models (scikit-learn) on the four weeks before the loop, then runs the
models over the loop as if they had been active, so live metrics, forecasts and variable values replay
with the data (app/demo/models.py; designs/model-design.md, "Demo").

## webservice.py
A Flask app that serves the frontend at `http://<pi>:5000/` and the JSON API it talks to at `/api/...`. Some
functions and variables are defined in config/dashboard.json. The Actuators tab also lists the automations, with an
on/off switch, a "Run now" button and a warning when the engine in recorder.py is not reporting.

## The frontend (`static/`)
Plain HTML/JS with no framework and no build step, so the same files also run as the static demo: `index.html`,
`js/` (one module per tab, `api.js` is the only file that knows URLs), `css/`, vendored Plotly.js in `vendor/`, and
the dashboard widgets in `widgets/` (floorplan, overview, humidity advisor; shown as iframes). The JSON API lives in
`app/api/`, one Flask blueprint per part. `GET /api/capabilities` says which parts work right now; controls that
need a missing part are greyed out. `python3 util/api_test.py` checks the API with no browser, broker or database.
See designs/frontend-port-design.md. (The Dash frontend it replaced was removed in December 2026; the old address
`/app/` redirects to `/`.)