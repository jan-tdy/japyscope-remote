"""JapyScope controller entry point."""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from firmware.hal.backlight import make_backlight
from firmware.hal.display import make_display
from firmware.hal.input import make_input
from firmware.indi.client import IndiClient, MountStatus
from firmware.indi.manager import DEFAULT_DRIVER_BINARY, IndiServerManager
from firmware.ui import ControllerUI
from shared.db import DEFAULT_DB_PATH, HARDWARE_COMPONENTS, SettingsRepo, StateRepo, db_session
from shared.visual_astro import VisualAstroClient, flush_outbox

# How often the background flush loop below wakes up to check for a device
# token and queued events -- network I/O has no place in ControllerUI's own
# tick loop (firmware/ui/controller.py), which must stay responsive to
# keypad input, so this runs on its own daemon thread instead.
TELESCOPE_FLUSH_INTERVAL_SECONDS = 30.0


def run_telescope_flush_loop(db_path: str, stop_event: threading.Event) -> None:
    """Drains shared.db's telescope_event_outbox to Visual Astro whenever a
    device token is linked. Runs until `stop_event` is set. Each pass reads
    the token/project settings fresh (a pairing completed or was revoked
    from the Web UI, in a different process, since the last pass) rather
    than caching them once at thread start."""
    logger = logging.getLogger(__name__)
    while not stop_event.is_set():
        try:
            with db_session(db_path) as conn:
                settings = SettingsRepo(conn)
                token = settings.get("visual_astro_device_token")
                if token:
                    client = VisualAstroClient(
                        project_url=settings.get("visual_astro_project_url", "") or VisualAstroClient().project_url,
                        anon_key=settings.get("visual_astro_anon_key", "") or VisualAstroClient().anon_key,
                    )
                    sent = flush_outbox(conn, client, token)
                    while sent and not stop_event.is_set():
                        sent = flush_outbox(conn, client, token)
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
            logger.warning("telescope event flush skipped: %s", exc)
        except Exception:
            # Nothing restarts this daemon thread, so no single bad pass may end it.
            logger.exception("telescope event flush pass failed")
        stop_event.wait(TELESCOPE_FLUSH_INTERVAL_SECONDS)


def _show_fatal_error(display, code: str, detail: str) -> None:
    """Best-effort: paint a maintainer code (docs/CODES.md) straight to the
    e-ink panel on a fatal failure, bypassing the DB-backed ControllerUI
    entirely."""
    if display is None:
        return
    try:
        display.draw_lines([code, detail[:24], "Check journalctl", "docs/TROUBLESHOOTING.md"])
    except Exception:
        logging.getLogger(__name__).exception("Could not paint %s to the display", code)


def _record_fatal_error(db_path: str, code: str, detail: str) -> None:
    """Best-effort: persist the crash so the Web UI and Android app can show
    it after the restart. The database may itself be what failed (SYS-980)."""
    try:
        with db_session(db_path) as conn:
            state = StateRepo(conn)
            state.set("last_fatal_detail", detail[:300])
            state.set("last_fatal_at", str(time.time()))
            state.set("last_fatal_code", code)
    except Exception:
        logging.getLogger(__name__).warning("Could not persist %s for the Web UI", code)


def _poweroff() -> None:
    """Real power-off (install.sh grants the `japyscope` user passwordless
    sudo for exactly this). `systemctl poweroff` only *queues* the shutdown
    and returns almost immediately (the actual teardown, including this
    process, happens moments later) — so unlike a true fire-and-forget
    action, there IS something worth confirming here: that `sudo` actually
    accepted and queued it. A bounded wait (not a real poweroff's full
    duration) catches e.g. a missing/stale sudoers grant immediately,
    instead of silently leaving the device sitting on the SHUTDOWN screen
    forever. Raises subprocess.SubprocessError (caught by
    ControllerUI._shutdown()'s existing handler, logged as SYS-990) on a
    nonzero exit or if it doesn't even start within the timeout."""
    subprocess.run(["/usr/bin/sudo", "systemctl", "poweroff"], check=True, timeout=10)


def resolve_simulation_flags(simulate_all: bool, settings: SettingsRepo) -> dict[str, bool]:
    if simulate_all:
        return {name: True for name in HARDWARE_COMPONENTS}
    return {name: settings.get(f"hw_sim_{name}", "0") == "1" for name in HARDWARE_COMPONENTS}


def start_browser_panel(host: str, port: int):
    """Display, input and the HTTP server connecting them to the browser front panel."""
    from firmware.hal.display.browser import BrowserDisplay
    from firmware.hal.input.browser import BrowserInput
    from firmware.hal.panel_server import PanelServer

    display, input_hal = BrowserDisplay(), BrowserInput()
    try:
        panel = PanelServer(display, input_hal, host, port)
    except OSError as exc:
        raise SystemExit(f"Cannot start the browser front panel on {host}:{port}: {exc}") from exc
    panel.start()
    logging.getLogger(__name__).info("Browser front panel: http://%s:%d/", host, panel.port)
    return display, input_hal, panel


class SimulatedIndiClient:
    """No-motion INDI stand-in used only by ``--simulate``."""

    def __init__(self):
        self.status = MountStatus(True, "05h34m32s", "+22°00′52″", 47.3, 132.8, False, False, False)

    def connect(self) -> None: pass
    def disconnect(self) -> None: pass
    def sync(self, ra: str, dec: str) -> None: self.status.aligned = True; self.status.ra = ra; self.status.dec = dec
    def sync_alt_az(self, alt_deg: float, az_deg: float, latitude_deg: float, longitude_deg: float) -> None:
        self.status.aligned = True; self.status.alt = alt_deg; self.status.az = az_deg
    def goto(self, ra: str, dec: str) -> None: self.status.ra = ra; self.status.dec = dec; self.status.tracking = True
    def set_park_position(self, alt_deg: float, az_deg: float) -> None:
        self.status.alt = alt_deg; self.status.az = az_deg
    def set_park_current(self) -> None: pass
    def park(self) -> None: self.status.parked = True
    def unpark(self) -> None: self.status.parked = False
    def abort(self) -> None: self.status.tracking = False
    def get_status(self) -> MountStatus: return self.status

    def jog(self, direction: str, speed: int) -> None:
        step = 0.01 * speed  # degrees per nudge — arbitrary, just visibly responsive at every SPEEDS tier
        if direction == "N": self.status.alt = min(90.0, self.status.alt + step)
        elif direction == "S": self.status.alt = max(-90.0, self.status.alt - step)
        elif direction == "E": self.status.az = (self.status.az + step) % 360
        elif direction == "W": self.status.az = (self.status.az - step) % 360

    def stop_jog(self, direction: str) -> None: pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="JapyScope Remote hand controller")
    parser.add_argument("--simulate", action="store_true", help="use terminal display/input and no real INDI process")
    parser.add_argument(
        "--panel-port", type=int, metavar="PORT",
        help="with --simulate: show the display and take key input in a browser front panel on this port "
        "instead of the terminal (0 picks a free port)",
    )
    parser.add_argument(
        "--panel-host", default="127.0.0.1",
        help="address the browser front panel listens on (default: loopback only; it has no login)",
    )
    parser.add_argument("--db", help=f"SQLite path (default: {DEFAULT_DB_PATH})")
    parser.add_argument("--driver", default=DEFAULT_DRIVER_BINARY, help="INDI mount driver executable")
    parser.add_argument(
        "--log-level",
        default=os.environ.get("JAPYSCOPE_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Overridable via JAPYSCOPE_LOG_LEVEL (e.g. in /etc/japyscope/environment) without "
        "editing the systemd unit — set DEBUG to see per-transition encoder diagnostics "
        "(firmware.hal.input.encoder) or e-paper refresh phase timing (firmware.hal.display.epaper).",
    )
    return parser


class StartupInterrupted(Exception):
    """Raised when shutdown is requested before the controller UI is running."""


_stop_requested = False


def connect_indi(client: IndiClient, timeout: float = 15.0) -> None:
    """Wait for the just-spawned indiserver socket instead of racing it."""
    deadline = time.monotonic() + timeout
    last_error: Optional[ConnectionError] = None
    while time.monotonic() < deadline:
        if _stop_requested:
            raise StartupInterrupted()
        try:
            client.connect()
            if _stop_requested:
                raise StartupInterrupted()
            return
        except ConnectionError as exc:
            last_error = exc
            if _stop_requested:
                raise StartupInterrupted() from exc
            time.sleep(0.5)
    if _stop_requested:
        raise StartupInterrupted()
    raise ConnectionError("indiserver did not accept a connection in time") from last_error


def main(argv: Optional[list[str]] = None) -> int:
    global _stop_requested
    _stop_requested = False
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.panel_port is not None and not args.simulate:
        parser.error("--panel-port requires --simulate")
    if args.panel_port is not None and not 0 <= args.panel_port <= 65535:
        parser.error("--panel-port must be 0-65535")
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db_path = args.db or (str(Path.cwd() / "japyscope-sim.db") if args.simulate else DEFAULT_DB_PATH)
    ui = None
    display = None
    input_hal = indi = manager = panel = None
    flush_stop_event = threading.Event()
    flush_thread: Optional[threading.Thread] = None

    def stop(_signum=None, _frame=None) -> None:
        global _stop_requested
        _stop_requested = True
        if ui is not None:
            ui.running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        with db_session(db_path) as conn:
            settings = SettingsRepo(conn)
            flags = resolve_simulation_flags(args.simulate, settings)
            if args.panel_port is None:
                display = make_display(flags["display"])
                joystick_enabled = args.simulate or settings.get("joystick_enabled", "0") == "1"
                joystick_simulated = flags["joystick"] if joystick_enabled else None
                input_hal = make_input(flags["keypad"], flags["encoder"], joystick_simulated)
            else:
                display, input_hal, panel = start_browser_panel(args.panel_host, args.panel_port)
            backlight = make_backlight(flags["backlight"])
            manager = None if flags["mount"] else IndiServerManager(driver_binary=args.driver)
            indi = SimulatedIndiClient() if flags["mount"] else IndiClient(settings=settings)
            if _stop_requested:
                return 0
            if manager is not None:
                manager.start()
                if _stop_requested:
                    return 0
                connect_indi(indi)
            if _stop_requested:
                return 0
            ui = ControllerUI(
                display, input_hal, indi, conn, backlight=backlight, indi_manager=manager,
                power_control=None if args.simulate else _poweroff, simulated=args.simulate,
            )
            # Started only now, not at the top of main() -- the db_session
            # above has already created the schema (or confirmed it exists)
            # on the main thread by this point, so this thread's own later
            # db_session() calls never race the one-time init_db() against
            # a file that doesn't exist yet (confirmed: that race produced
            # real "database is locked" failures when both ran at once).
            flush_thread = threading.Thread(
                target=run_telescope_flush_loop, args=(db_path, flush_stop_event), daemon=True,
                name="telescope-event-flush",
            )
            flush_thread.start()
            try:
                # A SIGTERM/SIGINT that landed while the UI was being built
                # found `ui` still None and could not stop it.
                if not _stop_requested:
                    ui.run()
            finally:
                # Before the db_session closes: stopping a held jog writes mount_busy.
                _best_effort("stop mount motion", lambda: getattr(ui, "stop_motion", lambda: None)())
        return 0
    except StartupInterrupted:
        logging.getLogger(__name__).info("Shutdown requested during startup")
        return 0
    except (FileNotFoundError, ConnectionError) as exc:
        logging.getLogger(__name__).error("INDI-001/INDI-002 startup failed: %s", exc)
        _show_fatal_error(display, "INDI-001", str(exc))
        _record_fatal_error(db_path, "INDI-001", str(exc))
        return 1
    except (sqlite3.OperationalError, sqlite3.DatabaseError, OSError) as exc:
        # SYS-980 (docs/CODES.md): an OS/storage-level failure (confirmed
        # during real bring-up: a weak power supply or bad SD card can send
        # the filesystem read-only mid-run — see docs/TROUBLESHOOTING.md)
        # crashed the whole app. Broad on purpose — this is a last-resort
        # catch-all, not a specific diagnosis — so the real detail goes to
        # the journal and only a short, honest "something at the OS level
        # broke, go look" goes on the panel.
        logging.getLogger(__name__).error("SYS-980 OS/storage-level failure: %s", exc)
        _show_fatal_error(display, "SYS-980", str(exc))
        _record_fatal_error(db_path, "SYS-980", str(exc))
        return 1
    except Exception as exc:
        # Catch-all for anything the two specific branches above don't name
        # (a bug in the UI/INDI code itself, not a startup or OS/storage
        # failure) — confirmed on hardware as a silent crash with nothing on
        # the panel to show for it. Deliberately the widest possible except:
        # this is the last line of defense, and an unattended device
        # (Piconcillo) left on a blank/stale screen after a crash is worse
        # than a wrong-but-honest code telling the owner to go check the
        # journal.
        logging.getLogger(__name__).exception("SYS-970 unhandled crash: %s", exc)
        _show_fatal_error(display, "SYS-970", str(exc))
        _record_fatal_error(db_path, "SYS-970", str(exc))
        return 1
    finally:
        flush_stop_event.set()
        if panel is not None:
            _best_effort("stop browser panel", panel.stop)
        if display is not None:
            _best_effort("sleep display", display.sleep)
        if input_hal is not None:
            _best_effort("close input", input_hal.close)
        if indi is not None:
            _best_effort("disconnect INDI", indi.disconnect)
        if manager is not None:
            _best_effort("stop indiserver", manager.stop)
        if flush_thread is not None:
            flush_thread.join(timeout=5.0)


def _best_effort(description: str, step: Callable[[], object]) -> None:
    try:
        step()
    except Exception:
        logging.getLogger(__name__).exception("Shutdown step failed: %s", description)


if __name__ == "__main__":
    raise SystemExit(main())
