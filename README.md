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
Records sensors and stores data in influxDB. Sensors are defined in config/sensors.json

## webservice.py
Services functionalities such as data visualization and machine learning use cases. Some functions and variables are
defined in config/dashboard.json