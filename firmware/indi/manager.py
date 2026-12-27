"""Owns the indiserver subprocess (Ekos-style): the firmware app starts it,
health-checks it, restarts it on crash, and stops it on shutdown. The Web UI
never talks to INDI directly (no mount control in the Web UI, per the
mockup/plan) — it only reads state the firmware app writes to
shared.db.StateRepo.

Bullseye's armhf ``indi-bin`` package contains the default driver executable
used here. Its property names (used by ``firmware/indi/client.py``'s
``IndiClient``) are sourced from the driver's own upstream code, not
guessed.

The Web UI's "Restart INDI" button just kills indiserver; the watchdog below
respawns it.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_INDISERVER_BIN = "indiserver"
DEFAULT_DRIVER_BINARY = "indi_skywatcherAltAzMount"
DEFAULT_PORT = 7624
RESTART_BACKOFF_S = 3.0
HEALTH_CHECK_INTERVAL_S = 5.0
# indiserver forks the driver asynchronously after it starts.
DRIVER_START_GRACE_S = 10.0
# Consecutive health checks with no driver child before a full respawn.
DRIVER_MISSING_CHECKS = 2


def find_driver_child(parent_pid: int, driver_binary: str) -> Optional[int]:
    """PID of a live `driver_binary` process whose parent is `parent_pid`, else
    None. Scans /proc: `pgrep -x` never matches names over 15 characters."""
    name = os.path.basename(driver_binary)
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/stat", "rb") as f:
                stat = f.read()
            # comm can contain spaces/parens; state and ppid follow the last ")".
            fields = stat[stat.rindex(b")") + 2:].split()
            if fields[0] == b"Z" or int(fields[1]) != parent_pid:
                continue
            with open(f"/proc/{entry.name}/cmdline", "rb") as f:
                argv0 = f.read().split(b"\0", 1)[0].decode(errors="replace")
        except (OSError, ValueError, IndexError):
            continue
        if os.path.basename(argv0) == name:
            return int(entry.name)
    return None


class IndiServerManager:
    def __init__(
        self,
        driver_binary: str = DEFAULT_DRIVER_BINARY,
        indiserver_bin: str = DEFAULT_INDISERVER_BIN,
        port: int = DEFAULT_PORT,
        command: Optional[list[str]] = None,
        driver_check: Optional[Callable[[int], Optional[int]]] = None,
    ):
        self.driver_binary = driver_binary
        self.indiserver_bin = indiserver_bin
        self.port = port
        # Overridable for tests, which swap in a harmless long-running
        # command instead of a real indiserver + mount driver.
        self._command = command or [self.indiserver_bin, "-v", "-p", str(self.port), self.driver_binary]
        # Maps the indiserver PID to its driver child's PID (or None). A custom
        # `command` has no real driver child, so it gets no default check.
        if driver_check is None and command is None:
            driver_check = lambda pid: find_driver_child(pid, self.driver_binary)
        self._driver_check = driver_check
        self._process: Optional[subprocess.Popen] = None
        self._spawned_at = 0.0
        self._driver_pid: Optional[int] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        # Serialises start()/stop()/restart() against each other (the watchdog
        # only takes _lock), so one caller's stop() can't join a watchdog
        # whose stop flag another caller just cleared -- that hung forever.
        self._control_lock = threading.RLock()
        # Bumped every time indiserver is (re)spawned -- by start(),
        # restart(), or the watchdog respawning a crashed one -- so
        # ControllerUI can notice a fresh driver (which has no memory of
        # the CONNECTION.CONNECT/GEOGRAPHIC_COORD/TIME_UTC this app sent
        # the previous one) and replay that setup. A plain int rather than
        # a callback: callers live in a different thread (the watchdog)
        # than the one that owns the sqlite connection ControllerUI's
        # settings reads go through, so the replay has to happen on
        # ControllerUI's own thread, polling this counter, not here.
        self.restart_count = 0

    def start(self) -> None:
        with self._control_lock:
            with self._lock:
                if self.is_running():
                    return
                logger.info("Starting indiserver with driver %s", self.driver_binary)
                self._spawn_locked()
            if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
                self._stop.clear()
                self._watchdog_thread = threading.Thread(target=self._watchdog_loop, daemon=True)
                self._watchdog_thread.start()

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def stop(self) -> None:
        # Signal the watchdog first and always join it below — regardless of
        # whether a process happens to be running right now — so a stale
        # watchdog can never keep running (and spawning replacements)
        # alongside a later start()'s fresh one.
        with self._control_lock:
            self._stop.set()
            with self._lock:
                if self._process is not None:
                    logger.info("Stopping indiserver")
                    self._terminate_locked()
            if self._watchdog_thread is not None:
                self._watchdog_thread.join()
                self._watchdog_thread = None

    def restart(self) -> None:
        with self._control_lock:
            self.stop()
            self.start()

    @property
    def driver_tracking(self) -> bool:
        return self._driver_check is not None

    @property
    def observed_driver_pid(self) -> Optional[int]:
        """Driver PID the watchdog last saw. indiserver restarts a crashed
        driver itself, so a change means a driver that lost its mount setup."""
        return self._driver_pid

    def current_driver_pid(self) -> Optional[int]:
        """Fresh driver lookup; None when not running, not found or unknown."""
        with self._lock:
            process = self._process
        if self._driver_check is None or process is None or process.poll() is not None:
            return None
        try:
            driver_pid = self._driver_check(process.pid)
        except Exception as exc:
            logger.warning("Could not check mount driver process: %s", exc)
            return None
        with self._lock:
            if self._process is process and driver_pid is not None:
                self._driver_pid = driver_pid
        return driver_pid

    def _spawn_locked(self) -> None:
        self._process = subprocess.Popen(
            self._command,
            stderr=subprocess.STDOUT,
        )
        self._spawned_at = time.monotonic()
        self._driver_pid = None
        self.restart_count += 1

    def _terminate_locked(self) -> None:
        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._process = None

    def _driver_is_dead(self, process: subprocess.Popen, missing: int) -> tuple[bool, int]:
        """Checks the driver child of a running `process`. Returns (respawn
        needed, updated consecutive-missing count). A failing check is
        treated as unknown, never as a dead driver."""
        if self._driver_check is None:
            return False, 0
        try:
            driver_pid = self._driver_check(process.pid)
        except Exception as exc:
            logger.warning("Could not check mount driver process: %s", exc)
            return False, 0
        with self._lock:
            if self._process is not process:
                return False, 0
            if driver_pid is not None:
                if self._driver_pid is not None and driver_pid != self._driver_pid:
                    logger.warning("indiserver restarted mount driver %s on its own", self.driver_binary)
                self._driver_pid = driver_pid
                return False, 0
            if time.monotonic() - self._spawned_at < DRIVER_START_GRACE_S:
                return False, 0
        missing += 1
        return missing >= DRIVER_MISSING_CHECKS, missing

    def _watchdog_loop(self) -> None:
        missing = 0
        while not self._stop.wait(HEALTH_CHECK_INTERVAL_S):
            with self._lock:
                process = self._process
            if process is not None and process.poll() is None:
                respawn, missing = self._driver_is_dead(process, missing)
                if not respawn:
                    continue
                logger.warning("mount driver %s is gone while indiserver keeps running, restarting", self.driver_binary)
            else:
                logger.warning("indiserver exited unexpectedly, restarting")
            missing = 0
            if self._stop.wait(RESTART_BACKOFF_S):
                return
            with self._lock:
                if self._stop.is_set():
                    return
                if self._process is not process and self.is_running():
                    continue  # a concurrent start()/restart() already replaced it
                if self.is_running():
                    self._terminate_locked()
                try:
                    self._spawn_locked()
                except OSError as exc:
                    logger.error("Could not respawn indiserver, retrying: %s", exc)
