# homeview
 A dashboard to view and control home appliances and environmental variables.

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
It also runs the automation engine (config/automations.json), for the same reason: it is the process
that is always running, and it already holds the live state of every device.

## config/automations.json
Time- and sensor-driven rules that switch actuators: triggers (time of day, interval, sensor state
change, numeric threshold), an optional condition, and a grouped list of actions. Written by the
webservice, executed by `recorder.py`, which reloads the file within about five seconds of a change -
no restart. Runtime state (last fired, skip reasons, engine heartbeat) is kept separately in
`logs/automations_status.json`. See manual/AUTOMATIONS.md.

## config/floorplan.json
The main dashboard view: your own drawing of the apartment (`assets/floorplan.svg`, which you
export from any floorplan tool) with live readings and clickable controls laid over it. The drawing is a dumb backdrop with no ids - it is maintained by
drawing - and this file says what sits on top of it and what each thing is bound to - it is maintained
by typing. Neither job requires touching the other file. Served by `/api/floorplan`, drawn by
`assets/floorplan.html`, and re-read on every poll, so an edit takes effect with no restart and no
refresh. See manual/FLOORPLAN.md; `python3 util/floorplan_test.py` checks it against devices.json
with no browser, broker or database.

## config/devices.json
The single device inventory. `type` is the transport (`zigbee`, `BLE`, `DHT11`), `role` is the purpose
(`sensor`, `actuator`, `remote`). See manual/DEVICE_SETUP.md for the full reference and pairing instructions.

## webservice.py
Services functionalities such as data visualization and machine learning use cases. Some functions and variables are
defined in config/dashboard.json. The Actuators tab also lists the automations, with an on/off switch, a "Run now"
button and a warning when the engine in recorder.py is not reporting.