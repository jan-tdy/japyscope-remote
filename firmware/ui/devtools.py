"""Dev Tools screens: diagnostics, Wi-Fi/Bluetooth, scripts."""
from __future__ import annotations

import logging
import socket
import subprocess

from shared import scripts


logger = logging.getLogger(__name__)


class DevToolsMixin:
    def _devtools_code(self, code: str) -> None:
        """Dispatch a 4-digit Dev Tools code — see docs/CODES.md for the
        full table, which must stay in sync with this method."""
        if code == "0000":
            self._set(self.state.return_screen)
        elif code == "0022":
            current = self.settings.get("update_repo", self.REPOS[0])
            self._set("DEV_REPO_SELECT", self.REPOS.index(current) if current in self.REPOS else 0)
        elif code == "0033":
            channels = [c for c, _ in self.UPDATE_CHANNELS]
            current = self.settings.get("update_channel", "stable")
            self._set("DEV_CHANNEL_SELECT", channels.index(current) if current in channels else 0)
        elif code == "0044":
            self._devtools_ssh()
        elif code == "1001":
            self._devtools_message(["More INDI drivers", "(camera, focuser, etc.)", "Coming soon"])
        elif code == "1111":
            self._devtools_restart_indi()
        elif code == "1234":
            self._devtools_system_info()
        elif code == "5000":
            self._set("WIFI_SETUP")
        elif code == "5001":
            self._open_wifi_switch_select()
        elif code == "5555":
            self._set("DRIVER_SELECT")
        elif code == "9600":
            ifaces = [k for k, _ in self.MOUNT_INTERFACES]
            current = self.settings.get("mount_interface", ifaces[0])
            self._set("IFACE_SELECT", ifaces.index(current) if current in ifaces else 0)
        elif code == "9601":
            self._start_bluetooth_scan()
        elif code == "9955":
            self.state.dev_scripts = self._list_custom_scripts()
            self._set("DEV_SCRIPT_SELECT")
        elif code == "9956":
            self.state.dev_scripts = self._list_official_scripts()
            self._set("DEV_OFFICIAL_SCRIPT_SELECT")
        elif code == "9999":
            self._devtools_message(["Why did the astronomer", "break up with the Moon?", "Because it needed space."])
        elif code == "4200":
            self._devtools_message(["42.", "Now point it at something", "interesting."])
        elif code == "1957":
            self._devtools_message(["1957 — Sputnik beeped.", "This one just tracks quietly."])
        elif code == "0905":
            self._devtools_message(["Protocol 09:", "the code stays free.", "— JapySoft"])
        else:
            self._devtools_message(["Invalid code.", "Full list: docs/CODES.md", "or the Web UI"])

    def _devtools_restart_indi(self) -> None:
        if self.indi_manager is None:
            self._devtools_message(["INDI restart unavailable", "(no managed indiserver", "in this mode)"])
            return
        try:
            self.indi_manager.restart()
            self._devtools_message(["INDI server restarted"])
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: INDI restart failed: %s", exc)
            self._devtools_message(["INDI restart failed", str(exc)[:32]])

    def _devtools_system_info(self) -> None:
        connected = self._truth(self.runtime.get("indi_connected", "false"))
        self._devtools_message([
            "System Info",
            f"{self._local_ip()} · {socket.gethostname()}.local",
            f"Uptime {self._uptime()} · INDI {'up' if connected else 'down'}",
            f"Web UI: http://{self._local_ip()}:8080/",
        ])

    @staticmethod
    def _subprocess_failure_detail(exc: Exception) -> str:
        """The real reason a sudo'd Dev Tools subprocess failed, for the
        one-line status screen — `str(CalledProcessError)` is just a repr
        of the command and its exit code ("Command '[...]' returned
        non-zero exit status 1."), which told the owner nothing they
        didn't already know and used to be all that got shown (truncated
        to 32 chars, e.g. "Command '['sudo', '/usr/local/s"). Prefer the
        failed command's own stderr/stdout — e.g. bluetoothctl's "No
        default controller available" — when there is any."""
        if isinstance(exc, subprocess.CalledProcessError):
            for stream in (exc.stderr, exc.stdout):
                if stream:
                    lines = [line.strip() for line in stream.strip().splitlines() if line.strip()]
                    if lines:
                        return lines[-1][:42]
            return f"exit status {exc.returncode}"
        return str(exc)[:42]

    @staticmethod
    def _time_sync_status() -> tuple[bool, str]:
        """Ask systemd whether the clock has actually been synchronized
        against NTP, and via what — the Menu's Time Sync screen used to
        claim "Time synchronized using system NTP" unconditionally, with
        no real check behind it."""
        try:
            result = subprocess.run(
                ["timedatectl", "show", "-p", "NTPSynchronized", "-p", "NTP", "--value"],
                capture_output=True, text=True, timeout=5, check=True,
            )
            lines = result.stdout.splitlines()
            synced = lines[0].strip() == "yes" if lines else False
            ntp_enabled = lines[1].strip() == "yes" if len(lines) > 1 else False
        except (OSError, subprocess.SubprocessError, IndexError):
            return False, "NTP status unknown"
        if synced:
            return True, "via systemd-timesyncd (NTP)"
        if ntp_enabled:
            return False, "NTP enabled, not synced yet"
        return False, "NTP is disabled"

    @staticmethod
    def _uptime() -> str:
        try:
            with open("/proc/uptime", encoding="ascii") as source:
                seconds = float(source.readline().split()[0])
        except (OSError, ValueError, IndexError):
            return "unknown"
        minutes, _ = divmod(int(seconds), 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h{minutes:02d}m"

    def _devtools_message(self, lines: list[str]) -> None:
        self.state.dev_message = list(lines)
        self._set("DEV_MESSAGE")

    def _host_action_blocked(self) -> bool:
        """True (after telling the user) in simulation mode, where host commands must not run."""
        if not self.simulated:
            return False
        self._devtools_message(["Disabled in", "simulation mode"])
        return True

    def _devtools_ssh(self) -> None:
        if self._host_action_blocked():
            return
        try:
            subprocess.run(["sudo", "/bin/systemctl", "enable", "--now", "ssh"], check=True, timeout=10)
            status = "SSH enabled"
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Dev Tools: could not enable ssh: %s", exc)
            status = "Could not enable SSH"
        self._devtools_message([status, f"{self._local_ip()} · {socket.gethostname()}.local", "user: japyscope"])

    def _open_wifi_switch_select(self) -> None:
        # Primary's SSID is only ever known here if it was set up via /setup
        # — a device whose Wi-Fi was configured some other way (Raspberry Pi
        # Imager, raspi-config, by hand) never recorded one, even though
        # that network is what's actually working. "(unknown)" rather than
        # "(not configured)" for that case — switching to it below doesn't
        # need this label to be right, it's display-only.
        primary = self.settings.get("wifi_ssid", "") or "(unknown)"
        secondary = self.settings.get("wifi_ssid_secondary", "") or "(not configured)"
        self.state.wifi_switch_labels = [f"Primary: {primary}", f"Secondary: {secondary}"]
        active = self.settings.get("wifi_active_slot", "primary")
        index = self.WIFI_SWITCH_SLOTS.index(active) if active in self.WIFI_SWITCH_SLOTS else 0
        self._set("WIFI_SWITCH_SELECT", index)

    def _devtools_wifi_switch(self, slot: str) -> None:
        if self._host_action_blocked():
            return
        # Only secondary needs a guard: it's the one slot JapyScope actually
        # creates, so nothing-saved-yet is a real "can't do this". Primary
        # is deliberately never gated on knowing its SSID — switching to it
        # means "stop overriding with secondary", which install/
        # wifi-switch.sh can always do regardless of whether this device's
        # Wi-Fi was ever set up through /setup (see its own comment).
        if slot == "secondary" and not self.settings.get("wifi_ssid_secondary", ""):
            self._devtools_message(["Secondary not set up", "Configure it in the Web UI", "System page first"])
            return
        try:
            subprocess.run(["sudo", "/usr/local/sbin/japyscope-wifi-switch", slot], check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: Wi-Fi switch to %s failed: %s", slot, exc)
            self._devtools_message([f"Switch to {slot} failed", str(exc)[:32]])
            return
        self.settings.set("wifi_active_slot", slot)
        self._devtools_message([f"Switched to {slot}", "Rejoin that network", "to keep using the Web UI"])

    def _start_bluetooth_scan(self) -> None:
        """Dev Tools codes 9600 (first-time Bluetooth pick) and 9601
        (re-pair). Blocks the UI for the scan's duration — same tradeoff
        as the other synchronous sudo'd Dev Tools actions, but longer
        (~8s) since it's a real radio scan; the message painted first is
        the only feedback until it's done."""
        if self._host_action_blocked():
            return
        self.state.dev_message = ["Scanning Bluetooth...", "(about 8 seconds)"]
        self._set("DEV_MESSAGE")
        try:
            result = subprocess.run(
                ["sudo", "/usr/local/sbin/japyscope-bluetooth-mount", "scan", "8"],
                capture_output=True, text=True, check=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: Bluetooth scan failed: %s", exc)
            self._devtools_message(["Bluetooth scan failed", self._subprocess_failure_detail(exc)])
            return
        devices: list[tuple[str, str]] = []
        for line in result.stdout.splitlines():
            mac, _, name = line.partition("|")
            if mac:
                devices.append((mac, name or mac))
        self.state.bt_scan_results = devices
        if not devices:
            self._devtools_message(["No Bluetooth devices found", "Check the mount is on", "and in range, then retry"])
            return
        self._set("BT_SCAN_SELECT")

    def _devtools_bluetooth_pair(self, mac: str, name: str) -> None:
        if self._host_action_blocked():
            return
        try:
            subprocess.run(
                ["sudo", "/usr/local/sbin/japyscope-bluetooth-mount", "pair", mac],
                capture_output=True, text=True, check=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: Bluetooth pairing with %s failed: %s", mac, exc)
            self._devtools_message([
                "Pairing failed", name[:21], self._subprocess_failure_detail(exc), "pair once over SSH",
            ])
            return
        self.settings.set("bluetooth_mount_paired", "1")
        self.settings.set("mount_interface", "bluetooth")
        self._devtools_message([f"Paired: {name[:21]}", "Bluetooth is now the", "active mount interface"])

    def _list_custom_scripts(self) -> list[str]:
        return scripts.list_custom_scripts()

    def _run_custom_script(self, name: str) -> None:
        if self._host_action_blocked():
            return
        path = scripts.custom_scripts_dir() / name
        try:
            subprocess.Popen(["/bin/sh", str(path)], cwd=str(path.parent))
            self._devtools_message([f"Running {name}", "", "(started in background)"])
        except OSError as exc:
            logger.error("Dev Tools: failed to run script %s: %s", name, exc)
            self._devtools_message([f"Failed to run {name}", str(exc)[:32]])

    def _list_official_scripts(self) -> list[str]:
        """Dev Tools code 9956 — see shared.scripts.list_official_scripts
        for what these are and how they're verified."""
        try:
            return scripts.list_official_scripts()
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Dev Tools: could not list official scripts: %s", exc)
            return []

    def _run_official_script(self, name: str) -> None:
        if self._host_action_blocked():
            return
        # Fire-and-forget, same as _run_custom_script — the privileged
        # helper does its own download+checksum-verify+execute inline
        # before this returns, which can take a while (network fetch
        # plus whatever the script itself does), so this doesn't block
        # the UI waiting for it.
        try:
            subprocess.Popen(["sudo", "/usr/local/sbin/japyscope-run-official-script", "run", name])
            self._devtools_message(["Verifying & running", name, "(started in background)"])
        except OSError as exc:
            logger.error("Dev Tools: failed to run official script %s: %s", name, exc)
            self._devtools_message([f"Failed to run {name}", str(exc)[:32]])
