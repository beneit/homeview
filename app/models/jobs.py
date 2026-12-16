"""
Jobs: data set builds, training, porting (designs/model-design.md, "Where
the work runs").

One job at a time, each in a **child process**, never in the webservice's
own threads: pandas framing and the pure-Python parts of training hold the
GIL and would freeze the UI, and a crash or out-of-memory in training must
not take the dashboard down.

The child is a fresh interpreter (``python -m app.models.jobs run <job>``)
started with ``subprocess``, at lower priority (niceness 10 by default).
That is the design's ``spawn`` rule, done without ``multiprocessing``:
multiprocessing's spawn re-imports the parent's main module in the child,
and ``webservice.py`` connects to InfluxDB and MQTT at import time. A
separate interpreter inherits no threads, no clients and no main module;
it builds its own data source (its own InfluxDB client, from
dashboard.json).

Each job is one file, ``data/models/jobs/<job>.json``:

    {"id", "kind", "dataset" | "model", "args", "state", "created",
     "started", "finished", "progress": {"fraction", "message"},
     "error", "result", "pid", "context"}

``state``: queued -> running -> done | failed; a job found "running" when
the runtime starts is marked "interrupted" (and can be restarted). The
parent writes the file when it starts and reaps the child; in between only
the child writes it. Every write is atomic.
"""

import argparse
import json
import logging
import os
import secrets
import subprocess
import sys
import time
import traceback

from app.models import schema
from app.models.store import read_json, write_json

logger = logging.getLogger(__name__)

KINDS = ("build", "rebuild", "train", "retrain", "port")
# The two job strips (Data tab, Models tab). One queue runs them all, one
# at a time; the split is only what each tab shows.
DATA_KINDS = ("build", "rebuild")
MODEL_KINDS = ("train", "retrain", "port")
SCOPES = {"data": DATA_KINDS, "models": MODEL_KINDS}
ACTIVE = ("queued", "running")
FINISHED = ("done", "failed", "interrupted")
KEEP_FINISHED = 50          # job files kept once finished (newest first)
PROGRESS_EVERY = 1.0        # seconds between progress writes from the child


def list_jobs(jobs_dir):
    """Every job document, oldest first."""
    try:
        names = os.listdir(jobs_dir)
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        if not name.endswith(".json") or name.startswith("."):
            continue
        try:
            doc = read_json(os.path.join(jobs_dir, name))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return sorted(out, key=lambda j: (j.get("created") or "", j.get("id") or ""))


def _now_text(tz):
    return schema.format_time(schema.now_utc(), tz)


class JobQueue:
    """
    The parent's side: queue, start, reap.

    Args:
        store (ModelStore): where the files are.
        context (dict): what the child needs to rebuild its world:
            ``{"root", "devices", "dashboard", "source"}``; ``source`` is
            ``{"kind": "influx"}`` (from dashboard.json) or
            ``{"kind": "files", "dir": ...}``.
        niceness (int): added to the child's niceness (POSIX).
    """

    def __init__(self, store, context, niceness=10, python=None):
        self.store = store
        self.context = context
        self.niceness = int(niceness)
        self.python = python or sys.executable
        self._proc = None
        self._job_id = None

    # -- files ----------------------------------------------------------- #
    def path(self, job_id):
        return os.path.join(self.store.jobs_dir, f"{job_id}.json")

    def get(self, job_id):
        return read_json(self.path(job_id))

    def list(self):
        return list_jobs(self.store.jobs_dir)

    def _write(self, job):
        write_json(self.path(job["id"]), job)

    # -- queueing --------------------------------------------------------- #
    def submit(self, kind, *, dataset=None, model=None, **args):
        """
        Queue a job. An identical job already queued or running is returned
        instead of a second one.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown job kind {kind!r}")
        target = {"dataset": dataset} if kind in DATA_KINDS else {"model": model}
        if not next(iter(target.values())):
            raise ValueError(f"a {kind} job needs a {next(iter(target))}")
        for job in self.list():
            if job.get("state") in ACTIVE and job.get("kind") == kind \
                    and all(job.get(k) == v for k, v in target.items()) \
                    and job.get("args") == args:
                return job
        stamp = schema.now_utc().strftime("%Y%m%d-%H%M%S")
        job = dict(target, id=f"job-{stamp}-{secrets.token_hex(2)}", kind=kind,
                   args=args, state="queued", created=_now_text(self.store.tz),
                   started=None, finished=None,
                   progress={"fraction": 0.0, "message": "queued"},
                   error=None, result=None, pid=None, context=self.context)
        self._write(job)
        return job

    def restart(self, job_id):
        """
        A failed or interrupted job, queued again as a new job. The old one
        records ``restarted_as`` and leaves the job board: the new job takes
        its place there.
        """
        job = self.get(job_id)
        if job is None:
            raise ValueError(f"no job {job_id!r}")
        if job.get("state") not in ("failed", "interrupted"):
            raise ValueError(f"job {job_id} is {job.get('state')}, not failed or interrupted")
        target = {k: job[k] for k in ("dataset", "model") if job.get(k)}
        new = self.submit(job["kind"], **target, **(job.get("args") or {}))
        job["restarted_as"] = new["id"]
        self._write(job)
        return new

    def dismiss(self, job_id):
        """Take a finished job off the job board (its file stays, for the log)."""
        job = self.get(job_id)
        if job is None:
            raise ValueError(f"no job {job_id!r}")
        if job.get("state") not in FINISHED:
            raise ValueError(f"job {job_id} is {job.get('state')}; only a finished job "
                             f"can be dismissed")
        job["dismissed"] = True
        self._write(job)
        return job

    def recover(self):
        """At start-up: whatever was running belongs to a previous process."""
        for job in self.list():
            if job.get("state") == "running":
                job.update(state="interrupted", finished=_now_text(self.store.tz),
                           error="the webservice stopped while this job ran")
                self._write(job)
                logger.warning(f"Models: job {job['id']} ({job['kind']}) was interrupted")

    # -- running ---------------------------------------------------------- #
    @property
    def busy(self):
        return self._proc is not None

    def poll(self):
        """Reap a finished child; start the next queued job. Never blocks."""
        if self._proc is not None:
            code = self._proc.poll()
            if code is None:
                return
            job = self.get(self._job_id) or {"id": self._job_id}
            if job.get("state") == "running":
                job.update(state="failed", finished=_now_text(self.store.tz),
                           error=f"the job process exited with code {code}")
                self._write(job)
            logger.info(f"Models: job {self._job_id} {job.get('state')}"
                        + (f": {job.get('error')}" if job.get("error") else ""))
            self._proc, self._job_id = None, None
            self._prune()
        queued = [j for j in self.list() if j.get("state") == "queued"]
        if queued:
            self._start(queued[0])

    def _start(self, job):
        job.update(state="running", started=_now_text(self.store.tz),
                   progress={"fraction": 0.0, "message": "starting"})
        self._write(job)
        cmd = [self.python, "-m", "app.models.jobs", "run", self.path(job["id"]),
               "--nice", str(self.niceness)]
        try:
            self._proc = subprocess.Popen(cmd, cwd=self.context.get("root") or ".",
                                          stdin=subprocess.DEVNULL)
        except OSError as e:
            job.update(state="failed", finished=_now_text(self.store.tz),
                       error=f"could not start the job process: {e}")
            self._write(job)
            return
        self._job_id = job["id"]
        job["pid"] = self._proc.pid
        self._write(job)
        logger.info(f"Models: job {job['id']} ({job['kind']} "
                    f"{job.get('dataset') or job.get('model')}) started, pid {self._proc.pid}")

    def wait(self, timeout=None):
        """Run the queue to the end (scripts and tests; never in the webservice)."""
        deadline = None if timeout is None else time.time() + timeout
        while True:
            self.poll()
            if not self.busy and not any(j.get("state") == "queued" for j in self.list()):
                return
            if deadline is not None and time.time() > deadline:
                raise TimeoutError("jobs still running")
            time.sleep(0.2)

    def stop(self):
        """Terminate the running child (webservice shutdown)."""
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()

    def _prune(self):
        finished = [j for j in self.list() if j.get("state") in FINISHED]
        for job in finished[:-KEEP_FINISHED] if len(finished) > KEEP_FINISHED else []:
            try:
                os.remove(self.path(job["id"]))
            except OSError:
                pass


# ---------------------------------------------------------------------- #
#  The child's side                                                      #
# ---------------------------------------------------------------------- #
def _make_world(context):
    from app.models.source import FileSource, InfluxSource
    from app.models.store import ModelStore
    root = context.get("root") or "."
    devices_path = context.get("devices") or os.path.join(root, "config", "devices.json")
    with open(devices_path) as f:
        devices = {k: v for k, v in json.load(f).items() if v.get("enabled", True)}
    tz = context.get("timezone") or schema.DEFAULT_TZ
    store = ModelStore(root, devices, tz, config_dir=context.get("config_dir"),
                       data_dir=context.get("data_dir"))
    source_spec = context.get("source") or {"kind": "influx"}

    def source():
        if source_spec["kind"] == "files":
            return FileSource.from_dir(source_spec["dir"])
        return InfluxSource.from_dashboard(
            context.get("dashboard") or os.path.join(root, "config", "dashboard.json"))
    return store, source


def execute(job, store, source_factory, progress):
    """Do the work of one job. Returns its ``result``."""
    from app.models import dataset, training
    kind = job["kind"]
    if kind in ("build", "rebuild"):
        info = dataset.build(store, job["dataset"], source_factory(), progress=progress)
        out = {"segments": len(info["segments"]),
               "train_samples": info["split"]["train_samples"],
               "test_samples": info["split"]["test_samples"],
               "coverage": info["grid"]["coverage"]}
        if "rebuild" in info:
            out["rebuild"] = info["rebuild"]
        return out
    args = job.get("args") or {}
    if kind in ("train", "retrain"):
        meta = training.train(store, job["model"], dataset=args.get("to"), progress=progress)
        overall = training.test_summaries(store, job["model"])["overall"]
        out = {"generation": meta["generation"], "dataset": meta["fitted_on"],
               "test_overall": overall}
    elif kind == "port":
        meta = training.port(store, job["model"], args["to"], progress=progress)
        out = {"dataset": args["to"],
               "warnings": (meta or {}).get("history", [{}])[-1].get("warnings", [])}
    else:
        raise ValueError(f"unknown job kind {kind!r}")
    if args.get("delete_when_empty"):
        out["deleted"] = delete_if_empty(store, args["delete_when_empty"], job["id"])
    return out


def delete_if_empty(store, ds_id, own_job=None):
    """
    The port dialog's "delete the old version once no models are left on
    it": after a model has moved, delete ``ds_id`` if nothing is on it and
    no other job for it or its models is waiting. The last job to move a
    model away does it. Returns whether it was deleted.
    """
    from app.models.store import StoreError
    if store.load_dataset(ds_id)[0] is None or store.models_on(ds_id):
        return False
    for other in list_jobs(store.jobs_dir):
        if other.get("id") == own_job or other.get("state") not in ACTIVE:
            continue
        if other.get("dataset") == ds_id or (other.get("args") or {}).get("delete_when_empty") == ds_id:
            return False
    try:
        store.delete_dataset(ds_id)
    except StoreError:
        return False
    return True


def run(job_path, niceness=0):
    """The child: run one job file to completion. Exit code 0 unless the
    job file itself cannot be handled."""
    if niceness and hasattr(os, "nice"):
        try:
            os.nice(niceness)
        except OSError:
            pass
    job = read_json(job_path)
    tz = (job.get("context") or {}).get("timezone") or schema.DEFAULT_TZ
    last = [0.0]

    def write(**changes):
        job.update(changes)
        write_json(job_path, job)

    def progress(fraction, message):
        now = time.time()
        if now - last[0] >= PROGRESS_EVERY or fraction >= 1.0:
            last[0] = now
            write(progress={"fraction": round(float(fraction), 3), "message": str(message)})

    try:
        store, source_factory = _make_world(job.get("context") or {})
        result = execute(job, store, source_factory, progress)
        write(state="done", finished=_now_text(tz), result=result,
              progress={"fraction": 1.0, "message": "done"})
    except Exception as e:
        logger.error(f"job {job.get('id')} failed: {e}", exc_info=True)
        write(state="failed", finished=_now_text(tz), error=str(e) or type(e).__name__,
              traceback=traceback.format_exc(limit=8))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m app.models.jobs")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="run one job file (what the runtime starts)")
    p_run.add_argument("job")
    p_run.add_argument("--nice", type=int, default=0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    sys.exit(run(args.job, args.nice))


if __name__ == "__main__":
    main()
