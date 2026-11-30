"""
System routes.

    GET  api/system          uptime and what is running
    POST api/system/update   ask the updater service to update and restart

The update itself is done by the ``system-updater`` service that bootstrap.py
installs: it watches for ``.update_trigger`` in the project directory. This
route only writes that file, as the Dash button did.
"""

import logging
import os
import platform
import subprocess
import sys
import time

from flask import Blueprint

from app.api.common import fail, ok, requires, services

logger = logging.getLogger(__name__)

bp = Blueprint("system", __name__)

TRIGGER_NAME = ".update_trigger"
_STARTED = time.time()


def _run(args, cwd=None):
    """Output of a short command, or None if it is not available here."""
    try:
        out = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                             timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (out.stdout or "").strip()
    return text if out.returncode == 0 and text else None


def system_info(root):
    """Everything the System tab shows. Each item may be None off the Pi."""
    commit = _run(["git", "rev-parse", "--short", "HEAD"], cwd=root)
    commit_date = _run(["git", "log", "-1", "--format=%cd", "--date=short"], cwd=root)
    return {
        "uptime": _run(["uptime", "-p"]),
        "hostname": platform.node() or None,
        "platform": f"{platform.system()} {platform.release()}".strip(),
        "python": sys.version.split()[0],
        "commit": commit,
        "commit_date": commit_date,
        "service_started": _STARTED,
        "update_pending": os.path.exists(os.path.join(root, TRIGGER_NAME)),
    }


@bp.route("/system")
def system():
    return ok(**system_info(services().root))


@bp.route("/system/update", methods=["POST"])
@requires("system")
def update():
    path = os.path.join(services().root, TRIGGER_NAME)
    try:
        with open(path, "w") as f:
            f.write(str(time.time()))
    except OSError as e:
        logger.error(f"Could not write {path}: {e}")
        return fail(f"could not write the update trigger: {e}", 500)
    logger.info("System update triggered from the webservice")
    return ok(message="Update triggered — the system will restart shortly.")
