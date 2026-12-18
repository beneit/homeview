"""
The models runtime inside the webservice (designs/model-design.md, "Where
the work runs").

A single daemon thread that wakes every few seconds to hand queued jobs to
the job runner, and runs the **prediction ticks** (build step 11) on the
wall clock: at each aligned time ``t`` where an active model is due, a few
seconds after ``t`` (``models.tick_delay_sec`` in dashboard.json, so the
last bin before ``t`` has been recorded), it calls
:meth:`app.models.execution.Executor.tick`. The work of a tick lives there;
this file only decides when.

**No backfill.** The first tick is the first due time after start-up (or
after the first model is activated). A tick that could not run within
``TICK_GRACE`` seconds of its time (the machine was asleep, a tick took
far too long) is skipped, not caught up.

**Single instance.** The runtime takes an exclusive lock on
``data/models/runtime.lock``. A second webservice (started by hand next to
the systemd one, or a future multi-worker server) fails to take it and runs
without a runtime instead of running every job twice. The lock is an OS file
lock, released by the OS when the process dies, so a crash never leaves a
stale lock behind.

**A simulated clock** (:func:`simulate`) runs the same ticks back to back
over a stretch of the past, with no thread and no waiting: the demo
export's backfill (build step 14), over files instead of InfluxDB.
"""

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

POLL_SECONDS = 3.0
TICK_DELAY = 5.0        # seconds after t before the tick for t runs
TICK_GRACE = 300.0      # a tick later than this after its time is skipped


class LockError(Exception):
    pass


class FileLock:
    """An exclusive, non-blocking lock on a file (fcntl on POSIX, msvcrt on Windows)."""

    def __init__(self, path):
        self.path = path
        self._file = None

    def acquire(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        f = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise LockError(f"{self.path} is held by another process")
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()}\n")
        f.flush()
        self._file = f

    def release(self):
        if self._file is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._file.close()
        self._file = None

    @property
    def held(self):
        return self._file is not None


def simulate(executor, start, stop, on_tick=None):
    """
    Run every tick in ``[start, stop)`` (epoch seconds) at full speed, in
    order, as the wall clock would have: the same aligned due times
    (:meth:`Executor.next_tick`), each tick seeing exactly what was written
    before it. Nothing is skipped for being late.

    Args:
        executor (app.models.execution.Executor): over any source and sink
            (the demo: a FileSource and a MemorySink that feeds it).
        on_tick (callable): ``on_tick(t, report)`` after each tick, ``t`` in
            epoch seconds (the demo takes its snapshots there).

    Returns:
        int: the number of ticks run.
    """
    from app.models.schema import from_epoch
    n = 0
    t = executor.next_tick(start - 1)
    while t is not None and t < stop:
        report = executor.tick(from_epoch(t))
        n += 1
        if on_tick is not None:
            on_tick(t, report)
        t = executor.next_tick(t)
    return n


class ModelRuntime:
    """
    Args:
        store (ModelStore): the files.
        queue (JobQueue): the job runner.
        executor (app.models.execution.Executor): runs the prediction ticks;
            None for a runtime that only runs jobs (the tests).
        poll_seconds (float): how often queued jobs are looked for.
        tick_delay (float): seconds after a tick's time before it runs.
        clock (callable): epoch seconds now (``time.time``).
    """

    def __init__(self, store, queue, executor=None, poll_seconds=POLL_SECONDS,
                 tick_delay=TICK_DELAY, clock=time.time):
        self.store = store
        self.queue = queue
        self.executor = executor
        self.poll_seconds = poll_seconds
        self.tick_delay = float(tick_delay)
        self.clock = clock
        self.lock = FileLock(store.lock_path)
        self._thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._last = None           # epoch seconds: ticks up to here are done or skipped
        self.last_tick = None       # the last tick's report
        self.last_error = None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        """Take the lock, recover jobs, start the thread. False if another
        process holds the lock (the webservice then runs without one)."""
        if self.running:
            return True
        try:
            self.lock.acquire()
        except LockError as e:
            logger.error(f"Models runtime not started: {e}")
            return False
        self.queue.recover()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="models-runtime",
                                        daemon=True)
        self._thread.start()
        logger.info("Models runtime started" +
                    ("" if self.executor else " (jobs only, no prediction ticks)"))
        return True

    def wake(self):
        """Look at the queue now (after a submit) instead of at the next poll."""
        self._wake.set()

    def stop(self, timeout=5.0):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self.queue.stop()
        self.lock.release()

    def status(self):
        """For the Models tab: is execution running, and the last tick."""
        last = self.last_tick or {}
        return {"executing": self.running and self.executor is not None,
                "last_tick": last.get("t"), "last_tick_seconds": last.get("seconds"),
                "last_error": self.last_error}

    # ------------------------------------------------------------------ #
    #  Ticks                                                             #
    # ------------------------------------------------------------------ #
    def step(self, now=None):
        """
        Run the tick that is due at ``now`` (epoch seconds), if any.

        Returns:
            float | None: seconds until the next tick should run (None:
            no active model).
        """
        if self.executor is None:
            return None
        now = self.clock() if now is None else now
        if self._last is None:
            self._last = now - self.tick_delay
        nxt = self.executor.next_tick(self._last)
        if nxt is None:
            # Nothing active: ticks start from now once something is.
            self._last = now - self.tick_delay
            return None
        if now < nxt + self.tick_delay:
            return nxt + self.tick_delay - now
        if now - nxt > TICK_GRACE:
            logger.warning(f"Models: skipped the ticks up to {now - self.tick_delay:.0f} "
                           f"(the tick at {nxt} is {now - nxt:.0f} s late)")
            self._last = now - self.tick_delay
            return 0.0
        from app.models.schema import from_epoch
        try:
            report = self.executor.tick(from_epoch(nxt))
            self.last_tick = report
            self.last_error = report.get("write_error")
            if report["ran"] or report["skipped"]:
                logger.info(f"Models tick {report['t']}: {len(report['ran'])} ran, "
                            f"{len(report['skipped'])} skipped, {report['points']} points, "
                            f"{report['seconds']} s")
        except Exception as e:
            logger.error(f"Models tick at {nxt}: {e}", exc_info=True)
            self.last_error = str(e)
        self._last = nxt
        return 0.0

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.queue.poll()
            except Exception as e:
                logger.error(f"Models runtime: {e}", exc_info=True)
            wait = self.poll_seconds
            try:
                until = self.step()
                if until is not None:
                    wait = max(0.0, min(wait, until))
            except Exception as e:
                logger.error(f"Models runtime (ticks): {e}", exc_info=True)
            if wait > 0:
                self._wake.wait(wait)
                self._wake.clear()
