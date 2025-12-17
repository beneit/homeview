import os
import sys
import getpass
from string import Template


PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
USER = getpass.getuser()
PYTHON_BIN = sys.executable
SERVICE_DIR = "/etc/systemd/system"
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")

SERVICES_SUBDIR = os.path.join(PROJECT_ROOT, ".services")
PY_SERVICES_DIR = os.path.join(PROJECT_ROOT, "py-services")
BASH_SCRIPTS_DIR = os.path.join(PROJECT_ROOT, "bash-scripts")

for d in [LOG_DIR, SERVICES_SUBDIR, PY_SERVICES_DIR, BASH_SCRIPTS_DIR]:
    os.makedirs(d, exist_ok=True)

services = {
    "sensor-dashboard.service": {
        "template": "templates/generic_service.template",
        "description": "Homeview Web Server",
        "exec": f"{PYTHON_BIN} {PROJECT_ROOT}/webservice.py",
        "user": USER,
    },
    "sensor-recorder.service": {
        "template": "templates/recorder_service.template",
        "description": "Homeview Sensor Data Recorder",
        "exec": f"{PYTHON_BIN} {PROJECT_ROOT}/recorder.py",
        "user": USER,
    },
    "system-updater.service": {
        "template": "templates/generic_service.template",
        "description": "Homeview Update Listener",
        "exec": f"{PYTHON_BIN} {PY_SERVICES_DIR}/updater_service.py",
        "user": USER,
    },
    "restart-watcher.service": {
        "template": "templates/generic_service.template",
        "description": "Homeview Restart Watcher",
        "exec": f"{PYTHON_BIN} {PY_SERVICES_DIR}/restart_watcher.py",
        "user": "root",
    },
}


def create_service_files():
    for name, svc in services.items():
        # 1. Load the specific template file
        template_path = svc['template']
        if not os.path.exists(template_path):
            print(f"Error: Template {template_path} not found.")
            continue
        
        with open(template_path, "r") as t:
            src = Template(t.read())

        # 2. Prepare the substitution dictionary
        data = {"description": svc['description'], "exec": svc['exec'], "user": svc['user'],
            "working_dir": PROJECT_ROOT}

        # 3. Perform substitution and write file
        final_content = src.safe_substitute(data)

        service_output_path = os.path.join(SERVICES_SUBDIR, name)
        with open(service_output_path, "w") as f:
            f.write(final_content)

        os.chmod(service_output_path, 0o644)
        print(f"Successfully generated: {service_output_path}")


def create_service_installer():
    script_path = os.path.join(BASH_SCRIPTS_DIR, "install_services.sh")
    with open(script_path, "w") as f:
        f.write("#!/bin/bash\n\n")
        f.write("set -e\n")
        f.write(f"SERVICE_DIR={SERVICE_DIR}\n")
        f.write(f"cd {SERVICES_SUBDIR}\n")
        for name in services:
            f.write(f"sudo cp {name} $SERVICE_DIR/\n")
        f.write("sudo systemctl daemon-reload\n")
        for name in services:
            f.write(f"sudo systemctl enable {name}\n")
            f.write(f"sudo systemctl restart {name}\n")
        f.write('echo "Services installed and restarted."\n')
    os.chmod(script_path, 0o755)
    print(f"Created service install script {script_path}")


def create_updater_scripts():
    updater_py = os.path.join(PY_SERVICES_DIR, "updater_service.py")
    update_sh = os.path.join(BASH_SCRIPTS_DIR, "update_runner.sh")

    # ----- write update_runner.sh -----
    with open(update_sh, "w") as f:
        f.write(f"""#!/bin/bash
LOGFILE={LOG_DIR}/update.log
echo "[$(date)] Starting update..." >> $LOGFILE
cd {PROJECT_ROOT} || exit 1
git pull >> $LOGFILE 2>&1
{PYTHON_BIN} -m pip install -r requirements.txt >> $LOGFILE 2>&1
touch /tmp/homeview_restart_trigger
echo "[$(date)] Update complete." >> $LOGFILE
""")
    os.chmod(update_sh, 0o755)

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


def create_restart_watcher():
    watcher_py = os.path.join(PY_SERVICES_DIR, "restart_watcher.py")
    with open(watcher_py, "w") as f:
        f.write("""import os, time, subprocess

TRIGGER = "/tmp/homeview_restart_trigger"

while True:
    if os.path.exists(TRIGGER):
        os.remove(TRIGGER)
        subprocess.run(["systemctl", "restart", "sensor-recorder"])
        subprocess.run(["systemctl", "restart", "sensor-dashboard"])
    time.sleep(5)
""")
    os.chmod(watcher_py, 0o755)


create_service_files()
create_service_installer()
create_updater_scripts()
create_restart_watcher()

print("Installation complete")
print("Run 'sudo bash-scripts/install_services.sh' with privileges to install and start the systemd services.")
