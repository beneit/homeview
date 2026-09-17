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

## config/devices.json
The single device inventory. `type` is the transport (`zigbee`, `BLE`, `DHT11`), `role` is the purpose
(`sensor`, `actuator`, `remote`). See manual/DEVICE_SETUP.md for the full reference and pairing instructions.

## webservice.py
Services functionalities such as data visualization and machine learning use cases. Some functions and variables are
defined in config/dashboard.json