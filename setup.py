from setuptools import setup, find_packages
import os, sys, json, subprocess, getpass


PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
USER = getpass.getuser()
PYTHON_BIN = sys.executable
SERVICE_DIR = "/etc/systemd/system"
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")

services = {
    "sensor-dashboard.service": {
        "description": "Homeview Web Server",
        "exec": f"{PYTHON_BIN} {PROJECT_ROOT}/webservice.py"
    },
    "sensor-recorder.service": {
        "description": "Homeview Sensor Data Recorder",
        "exec": f"{PYTHON_BIN} {PROJECT_ROOT}/recorder.py"
    },
    "system-updater.service": {
        "description": "Homeview Update Listener",
        "exec": f"{PYTHON_BIN} {PROJECT_ROOT}/updater_service.py"
    }
}

os.makedirs(LOG_DIR, exist_ok=True)


def create_service_files():
    for name, svc in services.items():
        service_path = os.path.join(SERVICE_DIR, name)
        with open(service_path, "w") as f:
            f.write(f"""[Unit]
Description={svc['description']}
After=network.target influxdb.service

[Service]
ExecStart={svc['exec']}
WorkingDirectory={PROJECT_ROOT}
Restart=always
User={USER}
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
""")
        print(f"Created {service_path}")
        os.chmod(service_path, 0o644)
        
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    print("Systemd reloaded — you can enable/start your services with:")
    for name in services:
        subprocess.run(["systemctl", "enable", "system-updater.service"], check=False)
        subprocess.run(["systemctl", "start", "system-updater.service"], check=False)
        print(f"{name} installed and started.")


def create_updater_scripts():
    updater_py = os.path.join(PROJECT_ROOT, "updater_service.py")
    update_sh = os.path.join(PROJECT_ROOT, "update_runner.sh")

    # ----- write update_runner.sh -----
    with open(update_sh, "w") as f:
        f.write(f"""#!/bin/bash
LOGFILE={LOG_DIR}/update.log
echo "[$(date)] Starting update..." >> $LOGFILE
cd {PROJECT_ROOT} || exit 1
git pull >> $LOGFILE 2>&1
{PYTHON_BIN} -m pip install . >> $LOGFILE 2>&1
sudo systemctl restart sensor-recorder >> $LOGFILE 2>&1
sudo systemctl restart sensor-dashboard >> $LOGFILE 2>&1
echo "[$(date)] Update complete." >> $LOGFILE
""")
    os.chmod(update_sh, 0o700)

    # ----- write updater_service.py -----
    with open(updater_py, "w") as f:
        f.write(f"""import os, time, subprocess
TRIGGER_FILE = "{PROJECT_ROOT}/.update_trigger"
SCRIPT = "{update_sh}"

while True:
    if os.path.exists(TRIGGER_FILE):
        os.remove(TRIGGER_FILE)
        subprocess.run(["/bin/bash", SCRIPT])
    time.sleep(5)
""")


if os.geteuid() == 0:
    create_updater_scripts()
    create_service_files()
else:
    print("⚠️  Not root — skipping service installation.")

setup(
    name="homeview",
    version="1.0.0",
    packages=find_packages(),
    install_requires=open("requirements.txt").read().splitlines(),
    python_requires=">=3.9",
)