import argparse
import sys
import subprocess
import json

from influxdb_client import InfluxDBClient

from app.util.influxdb import rename_db


with open("config/dashboard.json") as f:
    DASHBOARD_CONFIG = json.load(f)
INFLUX_URL = DASHBOARD_CONFIG["influx"]["url"]
INFLUX_TOKEN = DASHBOARD_CONFIG["influx"]["token"]
INFLUX_ORG = DASHBOARD_CONFIG["influx"]["org"]
INFLUX_BUCKET_PREFIX = DASHBOARD_CONFIG["influx"]["bucket"]


def stop_services():
    """Stops recording and dashboard background services."""
    subprocess.run(["systemctl", "stop", "sensor-recorder"])
    subprocess.run(["systemctl", "stop", "sensor-dashboard"])
    print("sensor-recorder.service, sensor-dashboard.service stopped!")


def stop_all_services():
    """Stops all services including updating related services."""
    subprocess.run(["systemctl", "stop", "sensor-recorder"])
    subprocess.run(["systemctl", "stop", "sensor-dashboard"])
    subprocess.run(["systemctl", "stop", "system-updater"])
    subprocess.run(["systemctl", "stop", "restart-watcher"])
    print("system-updater.service, restart-watcher.service, sensor-recorder.service, sensor-dashboard.service stopped!")


def restart_services():
    """Restarts recording and dashboard background services."""
    subprocess.run(["systemctl", "restart", "sensor-recorder"])
    subprocess.run(["systemctl", "restart", "sensor-dashboard"])
    print("sensor-recorder.service, sensor-dashboard.service restarted.")


def restart_all_services():
    """Restarts all services including updating related services."""
    subprocess.run(["systemctl", "restart", "sensor-recorder"])
    subprocess.run(["systemctl", "restart", "sensor-dashboard"])
    subprocess.run(["systemctl", "restart", "system-updater"])
    subprocess.run(["systemctl", "restart", "restart-watcher"])
    print("system-updater.service, restart-watcher.service, sensor-recorder.service, sensor-dashboard.service "
          "restarted.")


def rename_sensor(old_name, new_name):
    """
    Moves data from an old data bucket to a newly created one.
    
    Args:
        old_name (str): The name of the old sensor as specified in the sensors.json configuration file
        new_name (str): The name of the new sensor.
    """
    stop_services()
    client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
    try:
        rename_db(client, INFLUX_ORG, old_name, new_name)
        print("Bucket renamed successfully.")
    except Exception as e:
        print(f"Could not rename bucket: {e}")
    

def main():
    """
    The main entry point for the CLI tool.
    
    This function sets up the argument parser and maps command-line arguments
    to the corresponding functions defined above.
    """
    parser = argparse.ArgumentParser(
        description="A utility script to interact with background services.",
        formatter_class=argparse.RawTextHelpFormatter)
    subparsers = parser.add_subparsers(
        title='available commands',
        dest='command',
        metavar='<command>')
    subparsers.required = True
    
    # --- Define Each Command ---
    # Command: stop-services
    p_stop = subparsers.add_parser('stop-services', help=stop_services.__doc__.strip())
    p_stop.set_defaults(func=stop_services)
    
    # Command: stop-all-services
    p_stop = subparsers.add_parser('stop-all-services', help=stop_all_services.__doc__.strip())
    p_stop.set_defaults(func=stop_all_services)
    
    # Command: restart-services
    p_restart = subparsers.add_parser('restart-services', help=restart_services.__doc__.strip())
    p_restart.set_defaults(func=restart_services)
    
    # Command: restart-all-services
    p_restart = subparsers.add_parser('restart-all-services', help=restart_all_services.__doc__.strip())
    p_restart.set_defaults(func=restart_all_services)
    
    # Command: rename-bucket
    p_rename = subparsers.add_parser('rename-sensor', help=rename_sensor.__doc__.strip().split('\n')[0])
    p_rename.add_argument('old_sensor', type=str, help='The name of the old sensor as specified in the sensor.json '
                                                       'configuration file.')
    p_rename.add_argument('new_sensor', type=str, help='The name of the new sensor as specified in the sensor.json '
                                                       'configuration file.')
    p_rename.set_defaults(func=rename_sensor)
    
    args = parser.parse_args()
    if args.command == 'rename-sensor':
        args.func(old_name=args.old_bucket, new_name=args.new_bucket)
    elif args.command in ['stop-services', 'stop-all-services', 'restart-services', 'restart-all-services']:
        args.func()
    else:
        print("Error: Command not recognized.")
        parser.print_help()


if __name__ == "__main__":
    # If the script is run without any arguments, print the help menu automatically
    if len(sys.argv) == 1:
        main()  # Call main which will handle the help print via the parser if no subcommand is given
    else:
        main()
