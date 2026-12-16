"""Host telemetry, process and update status, and the privileged action runners."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import socket
import time

from firmware.indi.manager import DEFAULT_DRIVER_BINARY, find_driver_child
from shared.db import StateRepo
from shared.version import current_version


def get_system_telemetry() -> dict[str, str]:
    telemetry = {
        "cpu_temp": "N/A",
        "cpu_load": "N/A",
        "ram_usage": "N/A",
        "disk_usage": "N/A",
        "uptime": "N/A",
    }
    # CPU Temp
    try:
        temp_val = None
        if os.path.exists("/sys/class/thermal/thermal_zone0/temp"):
            with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8") as f:
                raw = f.read().strip()
                if raw and raw.isdigit():
                    t = float(raw) / 1000.0
                    if t > 0:
                        temp_val = f"{t:.1f}°C"
        if not temp_val:
            try:
                proc = subprocess.run(
                    ["vcgencmd", "measure_temp"],
                    capture_output=True,
                    text=True,
                    timeout=1,
                    check=False,
                )
                if proc.stdout and "temp=" in proc.stdout:
                    temp_val = proc.stdout.strip().replace("temp=", "").replace("'", "°")
            except Exception:
                pass
        if temp_val:
            telemetry["cpu_temp"] = temp_val
    except Exception:
        pass

    # CPU Load
    try:
        l1, l5, l15 = os.getloadavg()
        telemetry["cpu_load"] = f"{l1:.2f}, {l5:.2f}, {l15:.2f}"
    except Exception:
        pass

    # RAM
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            lines = f.readlines()
        info = {}
        for line in lines:
            parts = line.split(":")
            if len(parts) == 2:
                info[parts[0].strip()] = int(parts[1].split()[0])
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        pct = int(used_kb / total_kb * 100) if total_kb else 0
        telemetry["ram_usage"] = f"{used_kb // 1024} MB / {total_kb // 1024} MB ({pct}%)"
    except Exception:
        pass

    # Disk
    try:
        usage = shutil.disk_usage("/")
        used_gb = (usage.total - usage.free) / (1024**3)
        total_gb = usage.total / (1024**3)
        pct = int((usage.total - usage.free) / usage.total * 100) if usage.total else 0
        telemetry["disk_usage"] = f"{used_gb:.1f} GB / {total_gb:.1f} GB ({pct}%)"
    except Exception:
        pass

    # Uptime
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            secs = float(f.readline().split()[0])
        mins, secs = divmod(int(secs), 60)
        hours, mins = divmod(mins, 60)
        days, hours = divmod(hours, 24)
        if days > 0:
            telemetry["uptime"] = f"{days}d {hours}h {mins}m"
        elif hours > 0:
            telemetry["uptime"] = f"{hours}h {mins}m"
        else:
            telemetry["uptime"] = f"{mins}m"
    except Exception:
        pass

    return telemetry


def _default_wifi_configurator(ssid: str, password: str, slot: str = "primary") -> None:
    subprocess.run(
        ["sudo", "/usr/local/sbin/japyscope-wifi", "--slot", slot, ssid],
        input=password + "\n", text=True, check=True, timeout=30,
    )


ACTION_EARLY_FAILURE_WAIT_S = 2.0


def _default_action_runner(command: list[str]) -> None:
    """Starts `command` in the background, raising CalledProcessError if it
    fails straight away (e.g. sudo refusing a missing sudoers grant); a
    command still running after the short wait is left to finish on its own."""
    process = subprocess.Popen(command, start_new_session=True)
    try:
        returncode = process.wait(timeout=ACTION_EARLY_FAILURE_WAIT_S)
    except subprocess.TimeoutExpired:
        return
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, command)


def _local_ip() -> str:
    # UDP "connect" never sends a packet -- just asks the routing table
    # which local address would be used, which is all we need here.
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "unknown"
    finally:
        sock.close()


# Commands system() (and the JSON API's equivalent) may queue. Keyed by the
# same "action" value the Web UI's System page forms and the Android app's
# JSON API both submit.
SYSTEM_COMMANDS = {
    # The controller's IndiServerManager watchdog respawns indiserver
    # (and its driver) a few seconds after it dies.
    "restart-indi": ["pkill", "-x", "indiserver"],
    "restart-controller": ["sudo", "systemctl", "restart", "japyscope-app.service"],
    "wifi-setup": ["sudo", "/usr/local/sbin/japyscope-wifi-ap", "--force"],
    "update-now": ["sudo", "systemctl", "start", "japyscope-update-now.service"],
    "reboot": ["sudo", "systemctl", "reboot"],
    "poweroff": ["sudo", "systemctl", "poweroff"],
}


UPDATE_SCOPES = ("apt", "fw")


UPDATE_UNITS = ("japyscope-update-now.service", "japyscope-update.service")


def _update_unit_active() -> bool:
    """True while the manual or the scheduled updater unit is active (the latter publishes no state)."""
    try:
        return any(
            subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0
            for unit in UPDATE_UNITS
        )
    except OSError:
        return False


def _update_busy(conn) -> bool:
    return _update_status(conn)["running"] or _update_unit_active()


def _update_status(conn) -> dict:
    """Progress the update unit (install/update.py run-scoped) publishes to `state.update_*`."""
    state = StateRepo(conn)
    status = state.get("update_status", "") or ""
    age = time.time() - (state.get_updated_at("update_status") or 0)
    running = status == "running" and age < 3 * 3600
    if running and age > 60:
        try:
            running = any(
                subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0
                for unit in UPDATE_UNITS
            )
        except OSError:
            pass
    return {
        "running": running,
        "step": state.get("update_step", "") or "",
        "phase": state.get("update_phase", "") or "",
        "tag": state.get("update_tag", "") or "",
        "error": state.get("update_error", "") or "",
        "apt_error": state.get("update_apt_error", "") or "",
        "scope": [s for s in (state.get("update_scope", "") or "").split(",") if s],
        "result": state.get("update_result", "") or "",
        "result_at": state.get("update_result_at", "") or "",
        "version": current_version() or "dev",
    }


def indi_process_status() -> dict[str, bool]:
    """Whether the indiserver and mount driver processes are alive. Both run
    as children of the controller's IndiServerManager under the same
    account as the Web UI, so pgrep can see them without privileges."""
    try:
        result = subprocess.run(["pgrep", "-x", "indiserver"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return {"indiserver": False, "driver": False}
    pids = [int(line) for line in result.stdout.split() if line.isdigit()] if result.returncode == 0 else []
    # Not `pgrep -x <driver>`: process names are truncated to 15 characters, so it never matches.
    try:
        driver = any(find_driver_child(pid, DEFAULT_DRIVER_BINARY) is not None for pid in pids)
    except OSError:
        driver = False
    return {"indiserver": bool(pids), "driver": driver}


# "wake_access_code" (shared.db.StateRepo) asks firmware/ui/controller.py to
# wake the e-ink display and show the current Wi-Fi/Web access code, so
# nobody has to walk over to the device just to read it off before logging
# in. Rate-limited to this one shared window regardless of how many clients
# or IPs ask -- a script hammering the login page from the LAN must not be
# able to keep forcing the display to refresh (docs/CODES.md's access-code
# section: a deterrent-level control, not something worth a per-request
# cryptographic check).
WAKE_ACCESS_CODE_INTERVAL_SECONDS = 600


def request_access_code_wake(conn: sqlite3.Connection) -> None:
    runtime = StateRepo(conn)
    last = runtime.get("wake_access_code")
    now = time.time()
    if last is not None:
        try:
            if now - float(last) < WAKE_ACCESS_CODE_INTERVAL_SECONDS:
                return
        except ValueError:
            pass
    runtime.set("wake_access_code", str(now))
