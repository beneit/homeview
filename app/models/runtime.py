"""
The models runtime inside the webservice (designs/model-design.md, "Where
the work runs").

For now (build step 5) it only hands queued jobs to the job runner; the
prediction ticks arrive with build step 8. It is a single daemon thread that
wakes every few seconds.

**Single instance.** The runtime takes an exclusive lock on
``data/models/runtime.lock``. A second webservice (started by hand next to
the systemd one, or a future multi-worker server) fails to take it and runs
without a runtime instead of running every job twice. The lock is an OS file
lock, released by the OS when the process dies, so a crash never leaves a
stale lock behind.
"""

import logging
import os
import threading

logger = logging.getLogger(__name__)

POLL_SECONDS = 3.0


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


class ModelRuntime:
    """
    Args:
        store (ModelStore): the files.
        queue (JobQueue): the job runner.
        poll_seconds (float): how often queued jobs are looked for.
    """

    def __init__(self, store, queue, poll_seconds=POLL_SECONDS):
        self.store = store
        self.queue = queue
        self.poll_seconds = poll_seconds
        self.lock = FileLock(store.lock_path)
        self._thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()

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
        logger.info("Models runtime started")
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

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.queue.poll()
            except Exception as e:
                logger.error(f"Models runtime: {e}", exc_info=True)
            self._wake.wait(self.poll_seconds)
            self._wake.clear()
