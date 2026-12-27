"""Mount connection setup and observer site/time sync with the INDI driver."""
from __future__ import annotations

import logging
import math
import subprocess
import time
from typing import Optional

from shared import netinfo

logger = logging.getLogger(__name__)

SITE_RETRY_SECONDS = 60.0  # cooldown after the driver rejects the observer location


class MountLinkMixin:
    def _indi_setprop_steps(self, indi_host: str, indi_port: str, steps: list[str]) -> Optional[Exception]:
        """Runs each `indi_setprop` step in order, returning the first
        failure (or `None` on full success). Retries briefly, but only
        on exit code 2 -- per indi_setprop's own source
        (tools/setINDIproperty.c), that's specifically what
        openINDIServer() raises on a plain connect() failure to
        indiserver itself (the local control channel, not the mount),
        which is exactly the transient case a just-restarted indiserver
        can hit. Anything else (a malformed/unknown property) won't fix
        itself on retry."""
        for step in steps:
            exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    subprocess.run(
                        ["indi_setprop", "-h", indi_host, "-p", indi_port, step],
                        capture_output=True, text=True, check=True, timeout=10,
                    )
                    exc = None
                    break
                except (OSError, subprocess.SubprocessError) as retry_exc:
                    exc = retry_exc
                    retryable = isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 2
                    if attempt < 2 and retryable:
                        time.sleep(1)
                    else:
                        break
            if exc is not None:
                return exc
        return None

    def _indi_getprop(self, indi_host: str, indi_port: str, spec: str) -> Optional[str]:
        try:
            result = subprocess.run(
                ["indi_getprop", "-1", "-h", indi_host, "-p", indi_port, spec],
                capture_output=True, text=True, check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Dev Tools: indi_getprop %s failed: %s", spec, exc)
            return None
        return result.stdout.strip()

    def _reconnect_mount_interface(self) -> None:
        """Replays whichever mount interface was last selected via Dev
        Tools 9600 (`settings["mount_interface"]`) -- the connection
        setting `indi_skywatcherAltAzMount` actually uses lives on the
        driver process, not in this app's own SQLite state, so a freshly
        started indiserver has no memory of a previous boot's choice.
        Confirmed on hardware: without this, `mount_interface` already
        says "wifi" and `mount_wifi_host` is already saved, but every
        status poll fails after a reboot until the owner reopens Dev
        Tools and picks WiFi again manually.

        Logs and gives up quietly on failure -- the owner can still fix
        it via Dev Tools -- rather than blocking the whole boot on a
        mount that may simply be off or out of range right now."""
        interface = self.settings.get("mount_interface", "rj12")
        if interface not in ("wifi", "synscan_app"):
            return
        indi_host = str(getattr(self.indi, "host", "localhost"))
        indi_port = str(getattr(self.indi, "port", 7624))
        device = self.INDI_MOUNT_DEVICE
        host = self.settings.get("mount_wifi_host", "")
        if not host:
            logger.error("Boot: mount_interface is %s but no mount_wifi_host is saved; skipping reconnect", interface)
            return
        port = self.INDI_MOUNT_WIFI_PORT if interface == "wifi" else self.settings.get("mount_app_port", "")
        if not port:
            logger.error("Boot: mount_interface is synscan_app but no mount_app_port is saved; skipping reconnect")
            return
        steps = [
            f"{device}.CONNECTION_MODE.CONNECTION_TCP=On",
            f"{device}.DEVICE_ADDRESS.ADDRESS={host}",
            f"{device}.DEVICE_ADDRESS.PORT={port}",
            f"{device}.CONNECTION.CONNECT=On",
        ]
        exc = self._indi_setprop_steps(indi_host, indi_port, steps)
        if exc is not None:
            logger.error("Boot: mount %s reconnect to %s:%s failed: %s", interface, host, port, exc)

    def _sync_indi_location_and_time(self) -> None:
        """
        Best-effort, same as _reconnect_mount_interface(): logs and
        continues on failure rather than blocking boot on it."""
        self._sent_site = None
        self._site_retry_at = 0.0
        self._send_site_to_driver()
        # Time doesn't depend on the site; the driver needs it either way.
        try:
            self.indi.set_time()
        except (NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 setting time failed: %s", exc)

    def _observer_location(self) -> Optional[tuple[float, float]]:
        """(latitude, longitude) when a real site is configured. The untouched
        0/0 default counts as unset, so the UI neither shows altitudes nor
        warns "below horizon" for a site the owner never entered."""
        location = self._valid_location()
        return None if location == (0.0, 0.0) else location

    def _driver_site(self) -> Optional[tuple[float, float, float]]:
        """(latitude, longitude, elevation) to send to the driver, or None.

        The driver's alignment database keeps the first site it is given
        for the driver's lifetime, so the unset 0/0 default must not be sent."""
        location = self._observer_location()
        if location is None:
            return None
        try:
            elevation = float(self.settings.get("elevation_m", "0"))
        except (TypeError, ValueError):
            elevation = 0.0
        if not math.isfinite(elevation):
            elevation = 0.0
        return location[0], location[1], elevation

    def _send_site_to_driver(self) -> None:
        site = self._driver_site()
        if site is None:
            # The site location itself stays out of the journal (it is personal data).
            logger.error("INDI-002 not sending location: stored latitude/longitude are unset or invalid")
            return
        try:
            self.indi.set_location(*site)
        except (NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 setting location failed: %s", exc)
            # Don't hammer a driver that rejects it (or a mount that's off):
            # each attempt is a blocking indi_setprop on the UI thread.
            self._site_retry_at = self._mono() + SITE_RETRY_SECONDS
            return
        self._site_retry_at = 0.0
        self._sent_site = site

    def _poll_site_change(self) -> None:
        """Settings saved in the Web UI reach the driver without a restart."""
        if self.indi_manager is None:
            return
        site = self._driver_site()
        if site is not None and site != self._sent_site and self._mono() >= getattr(self, "_site_retry_at", 0.0):
            logger.info("Site location changed in Settings -- sending it to the mount driver")
            self._send_site_to_driver()

    def _valid_location(self) -> Optional[tuple[float, float]]:
        """Stored (latitude, longitude), or None unless both are finite and in range."""
        try:
            latitude = float(self.settings.get("latitude", "0.0"))
            longitude = float(self.settings.get("longitude", "0.0"))
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(latitude) and math.isfinite(longitude)):
            return None
        if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
            return None
        return latitude, longitude

    def _menu_reconnect(self) -> None:
        """Menu -> Connection -> Reconnect: the same WiFi/app reconnect
        `_reconnect_mount_interface()` already replays silently at boot,
        but triggerable on demand and with real feedback on the panel --
        for when the mount was off/out of range at boot and is now back,
        without waiting for the next reboot or hunting for the Dev Tools
        9600 code. Reuses `_connect_mount_wifi()`/`_connect_mount_app()`
        directly: same indi_setprop sequence, same success/failure
        message, same `mount_interface` persistence on success."""
        interface = self.settings.get("mount_interface", "rj12")
        if interface == "wifi":
            self._connect_mount_wifi()
        elif interface == "synscan_app":
            self._connect_mount_app()
        else:
            label = dict(self.MOUNT_INTERFACES).get(interface, interface)
            self._devtools_message([
                f"{label} has no", "automatic reconnect yet", "see docs/WIRING.md",
            ])

    def _connect_mount_wifi(self) -> None:
        """Dev Tools code 9600's "WiFi" choice. Points the already-running
        indi_skywatcherAltAzMount driver (firmware/indi/manager.py) at the
        mount's SynScan WiFi module over the network instead of a serial
        port, using indi_setprop directly (bundled with indi-bin, same
        subprocess style firmware/indi/client.py's IndiClient itself now
        uses for get_status/sync/goto/park/jog) — this is about which
        transport the driver talks to the mount over, unrelated to that."""
        host = self.settings.get("mount_wifi_host", "")
        if not host:
            self._devtools_message([
                "No mount WiFi IP set", "Set it in Web UI ->", "System first, then retry",
            ])
            return
        indi_host = str(getattr(self.indi, "host", "localhost"))
        indi_port = str(getattr(self.indi, "port", 7624))
        device = self.INDI_MOUNT_DEVICE
        steps = [
            f"{device}.CONNECTION_MODE.CONNECTION_TCP=On",
            f"{device}.DEVICE_ADDRESS.ADDRESS={host}",
            f"{device}.DEVICE_ADDRESS.PORT={self.INDI_MOUNT_WIFI_PORT}",
            f"{device}.CONNECTION.CONNECT=On",
        ]
        exc = self._indi_setprop_steps(indi_host, indi_port, steps)
        if exc is not None:
            logger.error("Dev Tools: mount WiFi connect failed: %s", exc)
            self._devtools_message(["Mount WiFi connect failed", self._subprocess_failure_detail(exc)])
            return
        self.settings.set("mount_interface", "wifi")
        self._devtools_message(["Connecting via WiFi", host, "now the active mount interface"])

    def _connect_mount_app(self) -> None:
        """Dev Tools code 9600's "SynScan/Stellarium app" choice.

        Unlike _connect_mount_wifi() (one fixed port, 11880, for the
        mount's own SynScan WiFi module), this is for the handful of
        other ports planetarium/mobile apps are known to use when they
        expect to be the ones listening, or connecting to a
        differently-configured relay: SynScan Pro app (11881), "SynScan"
        (11882), and Stellarium's own telescope-server protocol (10001).
        None of these three are independently confirmed against this
        project's actual hardware yet (unlike every other property in
        this file — see firmware/indi/client.py's module docstring) —
        this tries each in turn and keeps the first the driver can
        actually read EQUATORIAL_EOD_COORD back from, rather than assume
        indi_setprop's success (which only means indiserver accepted the
        request, not that the driver reached anything at that address —
        see _indi_setprop_steps' docstring). A real packet capture from
        Stellarium/SynScan Pro would let this be narrowed to the one
        port that's actually right instead of a guess-and-check list."""
        host = self.settings.get("mount_wifi_host", "")
        if not host:
            self._devtools_message([
                "No mount WiFi IP set", "Set it in Web UI ->", "System first, then retry",
            ])
            return
        indi_host = str(getattr(self.indi, "host", "localhost"))
        indi_port = str(getattr(self.indi, "port", 7624))
        device = self.INDI_MOUNT_DEVICE
        last_exc: Optional[Exception] = None
        for port, label in self.INDI_MOUNT_APP_PORTS:
            steps = [
                f"{device}.CONNECTION_MODE.CONNECTION_TCP=On",
                f"{device}.DEVICE_ADDRESS.ADDRESS={host}",
                f"{device}.DEVICE_ADDRESS.PORT={port}",
                f"{device}.CONNECTION.CONNECT=On",
            ]
            exc = self._indi_setprop_steps(indi_host, indi_port, steps)
            if exc is not None:
                last_exc = exc
                logger.error("Dev Tools: mount app connect via %s (%s) failed to set up: %s", label, port, exc)
                continue
            # CONNECT=On only means indiserver accepted the request --
            # the driver's own TCP connect to the mount happens async.
            # Give it a moment, then check whether it actually came up.
            connected = False
            for _ in range(5):
                time.sleep(1)
                if self._indi_getprop(indi_host, indi_port, f"{device}.CONNECTION.CONNECT") == "On":
                    connected = True
                    break
            if connected:
                self.settings.set("mount_interface", "synscan_app")
                self.settings.set("mount_app_port", str(port))
                self._devtools_message([f"Connected: {label}", f"{host}:{port}", "now the active mount interface"])
                return
            logger.error("Dev Tools: mount app connect via %s (%s) did not come up", label, port)
            # Best-effort: back out before trying the next port instead
            # of leaving the driver mid-connect-attempt to this one.
            self._indi_setprop_steps(indi_host, indi_port, [f"{device}.CONNECTION.DISCONNECT=On"])
        detail = self._subprocess_failure_detail(last_exc) if last_exc is not None else "no port responded"
        self._devtools_message(["Mount app connect failed", detail, "tried app/SynScan/Stellarium ports"])

    @staticmethod
    def _local_ip() -> str:
        return netinfo.local_ip()
