# homeview
 A dashboard to view and control home appliances and environmental variables.

## Installation Instructions
`git clone https://github.com/beneit/homeview.git`  
Consider creating a virtual environment  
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