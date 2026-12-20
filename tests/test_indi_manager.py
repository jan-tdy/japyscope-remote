import itertools
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from firmware.indi import manager as manager_module
from firmware.indi.manager import DEFAULT_DRIVER_BINARY, IndiServerManager, find_driver_child

# A harmless long-running stand-in for `indiserver <driver>` so lifecycle
# behavior (start/stop/restart/crash-recovery) can be tested without a real
# INDI install or mount hardware.
_FAKE_LONG_RUNNING = [sys.executable, "-c", "import time; time.sleep(30)"]
_FAKE_SHORT_LIVED = [sys.executable, "-c", "pass"]


def test_start_and_stop():
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    mgr.start()
    try:
        assert mgr.is_running() is True
        assert mgr._process.stdout is None
    finally:
        mgr.stop()
    assert mgr.is_running() is False


def test_restart_replaces_process():
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    mgr.start()
    first_pid = mgr._process.pid
    try:
        mgr.restart()
        assert mgr.is_running() is True
        assert mgr._process.pid != first_pid
    finally:
        mgr.stop()


def test_restart_bumps_restart_count():
    # ControllerUI._poll_indi_restart() watches this counter to know when
    # to replay the mount's WiFi/app CONNECTION.CONNECT and
    # GEOGRAPHIC_COORD/TIME_UTC setup on a freshly spawned driver --
    # start() must bump it every time it actually spawns a process.
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    mgr.start()
    try:
        assert mgr.restart_count == 1
        mgr.restart()
        assert mgr.restart_count == 2
    finally:
        mgr.stop()


def test_watchdog_restarts_after_crash():
    mgr = IndiServerManager(command=_FAKE_SHORT_LIVED)
    mgr.start()
    try:
        # The watchdog loop checks every HEALTH_CHECK_INTERVAL_S (5s), then
        # waits RESTART_BACKOFF_S (3s) before respawning — give it comfortable
        # margin beyond that combined 8s before giving up.
        deadline = time.monotonic() + 13
        pids_seen = set()
        while time.monotonic() < deadline:
            if mgr._process is not None:
                pids_seen.add(mgr._process.pid)
            time.sleep(0.2)
        assert len(pids_seen) > 1, "expected the watchdog to have restarted the crashed process"
    finally:
        mgr.stop()
    # Each pid change above was a respawn (the first start() plus every
    # watchdog respawn after) -- restart_count must have kept pace, or
    # ControllerUI would never notice and would never replay mount setup.
    assert mgr.restart_count >= len(pids_seen)


def _fast_watchdog(monkeypatch, grace=0.0):
    monkeypatch.setattr(manager_module, "HEALTH_CHECK_INTERVAL_S", 0.05)
    monkeypatch.setattr(manager_module, "RESTART_BACKOFF_S", 0.05)
    monkeypatch.setattr(manager_module, "DRIVER_START_GRACE_S", grace)


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_watchdog_respawns_indiserver_when_driver_child_dies(monkeypatch):
    # indiserver alive but its driver gone: only a fresh indiserver brings the
    # driver back, and restart_count must bump so ControllerUI replays setup.
    _fast_watchdog(monkeypatch)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: None)
    mgr.start()
    first = mgr._process
    try:
        assert _wait_for(lambda: mgr._process is not None and mgr._process is not first)
        assert first.poll() is not None, "the driverless indiserver must be terminated"
        assert mgr.restart_count >= 2
    finally:
        mgr.stop()


def test_watchdog_keeps_retrying_after_a_failed_respawn(monkeypatch):
    _fast_watchdog(monkeypatch)
    real_popen = subprocess.Popen
    calls = []

    def flaky_popen(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("cannot fork")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(manager_module.subprocess, "Popen", flaky_popen)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    mgr.start()
    try:
        mgr._process.kill()
        assert _wait_for(lambda: len(calls) >= 3 and mgr.is_running())
        assert mgr._watchdog_thread.is_alive()
    finally:
        mgr.stop()


def test_concurrent_restarts_do_not_hang(monkeypatch):
    monkeypatch.setattr(manager_module, "HEALTH_CHECK_INTERVAL_S", 0.05)
    monkeypatch.setattr(manager_module, "RESTART_BACKOFF_S", 0.05)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    mgr.start()
    try:
        os.kill(mgr._process.pid, signal.SIGKILL)  # the watchdog is about to respawn it
        time.sleep(0.02)
        mgr.start()
        threads = [threading.Thread(target=mgr.restart, daemon=True) for _ in range(5)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(15)
        assert not any(thread.is_alive() for thread in threads), "concurrent restart() calls deadlocked"
    finally:
        mgr.stop()


def test_start_replaces_a_dead_watchdog_thread():
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    mgr.start()
    mgr.stop()
    dead = threading.Thread(target=lambda: None); dead.start(); dead.join()
    mgr._watchdog_thread = dead
    mgr.start()
    try:
        assert mgr._watchdog_thread is not dead and mgr._watchdog_thread.is_alive()
    finally:
        mgr.stop()


def test_watchdog_leaves_a_healthy_driver_alone(monkeypatch):
    _fast_watchdog(monkeypatch)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: 4242)
    mgr.start()
    first = mgr._process
    try:
        time.sleep(0.5)
        assert mgr._process is first
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_watchdog_waits_out_driver_start_grace_period(monkeypatch):
    _fast_watchdog(monkeypatch, grace=60.0)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: None)
    mgr.start()
    first = mgr._process
    try:
        time.sleep(0.5)
        assert mgr._process is first
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_watchdog_needs_consecutive_missing_checks(monkeypatch):
    # A single missed check (alternating with a found driver) is not a dead driver.
    _fast_watchdog(monkeypatch)
    results = itertools.cycle([None, 4242])
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: next(results))
    mgr.start()
    first = mgr._process
    try:
        time.sleep(0.5)
        assert mgr._process is first
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_watchdog_does_not_restart_when_driver_check_fails(monkeypatch):
    _fast_watchdog(monkeypatch)

    def broken_check(pid):
        raise OSError("no /proc")

    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=broken_check)
    mgr.start()
    first = mgr._process
    try:
        time.sleep(0.5)
        assert mgr._process is first
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_failed_driver_check_breaks_a_run_of_misses(monkeypatch):
    # miss, unknown, miss, unknown... is never two consecutive misses.
    _fast_watchdog(monkeypatch)
    calls = itertools.count()

    def flaky_check(pid):
        if next(calls) % 2:
            raise OSError("transient /proc scan failure")
        return None

    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=flaky_check)
    mgr.start()
    first = mgr._process
    try:
        time.sleep(0.5)
        assert mgr._process is first
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_watchdog_records_a_driver_restarted_by_indiserver(monkeypatch):
    # indiserver restarts a crashed driver itself: no respawn here, but the new
    # PID is exposed so ControllerUI can replay the setup that driver lost.
    _fast_watchdog(monkeypatch)
    pids = iter([100, 100, 200])
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: next(pids, 200))
    mgr.start()
    first = mgr._process
    try:
        assert _wait_for(lambda: mgr.observed_driver_pid == 200)
        assert mgr._process is first
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_current_driver_pid_reads_the_driver_now(monkeypatch):
    _fast_watchdog(monkeypatch)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: 4242)
    assert mgr.current_driver_pid() is None, "nothing running yet"
    mgr.start()
    try:
        assert mgr.driver_tracking is True
        assert mgr.current_driver_pid() == 4242
        assert mgr.observed_driver_pid == 4242
    finally:
        mgr.stop()


def test_current_driver_pid_is_unknown_when_the_check_fails(monkeypatch):
    _fast_watchdog(monkeypatch)

    def broken_check(pid):
        raise OSError("no /proc")

    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=broken_check)
    mgr.start()
    try:
        assert mgr.current_driver_pid() is None
    finally:
        mgr.stop()


def test_custom_command_without_driver_check_never_checks_driver():
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING)
    assert mgr._driver_check is None
    assert IndiServerManager()._driver_check is not None


@pytest.mark.skipif(not os.path.isdir("/proc") or shutil.which("bash") is None, reason="needs Linux /proc and bash")
def test_find_driver_child_matches_a_long_driver_name_under_its_parent():
    # Names over 15 characters are truncated in /proc/<pid>/comm, so this must
    # match on argv[0] instead.
    parent = subprocess.Popen(
        ["bash", "-c", f"(exec -a /usr/bin/{DEFAULT_DRIVER_BINARY} sleep 30) & wait"],
        start_new_session=True,
    )
    try:
        assert _wait_for(lambda: find_driver_child(parent.pid, DEFAULT_DRIVER_BINARY) is not None)
        assert find_driver_child(os.getpid(), DEFAULT_DRIVER_BINARY) is None
        assert find_driver_child(parent.pid, "indi_other_driver") is None
    finally:
        os.killpg(parent.pid, signal.SIGKILL)
        parent.wait()


@pytest.mark.skipif(not os.path.isdir("/proc") or shutil.which("bash") is None, reason="needs Linux /proc and bash")
def test_watchdog_respawns_real_parent_whose_driver_child_exited(monkeypatch):
    _fast_watchdog(monkeypatch, grace=0.5)
    # Stand-in indiserver: its driver child exits after 0.3s, the parent stays up.
    fake_indiserver = ["bash", "-c", f"(exec -a {DEFAULT_DRIVER_BINARY} sleep 0.3) & sleep 30"]
    mgr = IndiServerManager(
        command=fake_indiserver,
        driver_check=lambda pid: find_driver_child(pid, DEFAULT_DRIVER_BINARY),
    )
    mgr.start()
    first = mgr._process
    try:
        assert _wait_for(lambda: mgr._process is not None and mgr._process is not first, timeout=5.0)
        assert first.poll() is not None
        assert mgr.restart_count >= 2
    finally:
        mgr.stop()
