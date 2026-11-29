import itertools
import os
import shutil
import signal
import subprocess
import sys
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
    # Fake driver PIDs below aren't real processes; keep start times unknown unless a test sets them.
    monkeypatch.setattr(manager_module, "process_start_seconds", lambda pid: None)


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


def test_driver_replaced_before_the_first_check_bumps_restart_count(monkeypatch):
    # indiserver restarted its driver before the watchdog ever saw the first one.
    _fast_watchdog(monkeypatch)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: 4242)
    monkeypatch.setattr(
        manager_module, "process_start_seconds",
        lambda pid: 100.0 if pid == mgr._process.pid else 100.0 + manager_module.DRIVER_FIRST_FORK_MAX_S + 5,
    )
    mgr.start()
    try:
        assert _wait_for(lambda: mgr.restart_count == 2)
        time.sleep(0.3)
        assert mgr.restart_count == 2, "the same replacement must only be reported once"
    finally:
        mgr.stop()


def test_first_driver_forked_at_start_up_is_not_a_replacement(monkeypatch):
    _fast_watchdog(monkeypatch)
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: 4242)
    monkeypatch.setattr(
        manager_module, "process_start_seconds",
        lambda pid: 100.0 if pid == mgr._process.pid else 100.2,
    )
    mgr.start()
    try:
        time.sleep(0.5)
        assert mgr.restart_count == 1
    finally:
        mgr.stop()


def test_process_start_seconds_reads_proc():
    import os
    started = manager_module.process_start_seconds(os.getpid())
    assert started is not None and started >= 0
    assert manager_module.process_start_seconds(2 ** 22 + 12345) is None


def test_driver_restarted_by_indiserver_bumps_restart_count(monkeypatch):
    # indiserver restarts a crashed driver itself; the new driver has no
    # mount setup, so ControllerUI must be told even without a respawn here.
    _fast_watchdog(monkeypatch)
    pids = iter([100, 100, 200])
    mgr = IndiServerManager(command=_FAKE_LONG_RUNNING, driver_check=lambda pid: next(pids, 200))
    mgr.start()
    first = mgr._process
    try:
        assert _wait_for(lambda: mgr.restart_count == 2)
        time.sleep(0.3)
        assert mgr.restart_count == 2
        assert mgr._process is first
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
