"""INDI client for the Sky-Watcher Alt-Az mount, talking to the
``indi_skywatcherAltAzMount`` driver (running under ``indiserver``, see
``firmware/indi/manager.py``) via the ``indi_setprop``/``indi_getprop``
command-line tools (part of the same ``indi-bin`` package as
``indiserver`` itself) rather than the ``PyIndi`` Python bindings --
discrete, one-shot commands (sync once, goto once, park once, a single
jog nudge) don't need a persistent event-driven client connection, and
this avoids depending on PyIndi's async property-discovery callbacks and
its API differences across versions. ``pyindi-client`` is still installed
(see ``install.sh``/``requirements-pyindi.lock``) but nothing in this
module uses it.

Every device/property/element name below is verified against the
driver's actual upstream source at the version Raspberry Pi OS trixie
ships in ``indi-bin`` (1.9.9; ``indilib/indi`` tag ``v1.9.9``,
``drivers/telescope/skywatcherAPIMount.cpp`` -- what the
``indi_skywatcherAltAzMount`` binary is built from -- plus the base
``INDI::Telescope``/``INDI::Connection::TCP`` classes it inherits from),
not guessed from naming convention:

- Device name: ``"Skywatcher Alt-Az"`` (``getDefaultName()``).
- ``EQUATORIAL_EOD_COORD`` (number): ``RA`` (decimal hours, 0-24),
  ``DEC`` (decimal degrees, -90..90). Its property state is ``Ok`` only
  while ``TrackState`` is ``SCOPE_TRACKING`` (``Telescope::NewRaDec``);
  1.8.8 (Bullseye) has no ``TELESCOPE_TRACK_STATE`` property at all.
- ``ON_COORD_SET`` (switch): ``SYNC`` to sync, ``TRACK`` to goto-and-
  then-track -- select this *before* sending new
  ``EQUATORIAL_EOD_COORD`` values; the driver reads which one is on
  when it receives them (``Telescope::ISNewNumber``, ``libs/indibase/
  inditelescope.cpp``). ``goto()`` deliberately selects ``TRACK``, not
  ``SLEW``: ``skywatcherAPIMount.cpp``'s own status-polling loop only
  starts tracking once the slew finishes *if* ``TRACK`` was selected --
  ``SLEW`` slews and then goes idle, which would silently leave the
  mount not tracking despite this project's UI calling that screen
  "TRACK".
- Sync goes through the driver's own ``Sync()`` (``ON_COORD_SET.SYNC``
  then ``EQUATORIAL_EOD_COORD``): unparked, it appends the current encoder
  direction to the Alignment Subsystem database and re-initialises the math
  plugin. Writing ``ALIGNMENT_POINT_MANDATORY_NUMBERS`` directly cannot work:
  its Julian date element is capped at 60000, so the whole vector is
  rejected, and a property commit never calls ``Initialise()``.
- ``EQUATORIAL_EOD_COORD`` is epoch-of-date ("EOD"/JNow), not J2000 --
  this project's catalogs and alignment stars are J2000, so
  ``_ra_dec_to_indi()`` precesses them first (``shared/astro.py``'s
  ``precess_j2000_to_date()``); skipping this would mispoint by a
  fraction of a degree and grows every year.
- ``TELESCOPE_ABORT_MOTION`` (switch): ``ABORT``.
- ``TELESCOPE_PARK`` (switch): ``PARK``/``UNPARK``.
- ``TELESCOPE_PARK_POSITION`` (number): ``PARK_AZ``/``PARK_ALT`` must be
  sent together; ``Telescope::ISNewNumber`` ignores an update missing
  either axis. ``TELESCOPE_PARK_OPTION.PARK_CURRENT`` stores the current
  encoders as the park position.
- ``TELESCOPE_MOTION_NS``/``TELESCOPE_MOTION_WE`` (switches):
  ``MOTION_NORTH``/``MOTION_SOUTH``, ``MOTION_WEST``/``MOTION_EAST``.
- ``TELESCOPE_SLEW_RATE`` (switch): numbered preset elements
  ``1x`` through ``8x``; the driver renames its final maximum
  element to ``SLEW_MAX``. UI preset 9 selects that maximum element.
- ``CONNECTION``/``CONNECTION_MODE``/``DEVICE_ADDRESS``: standard INDI
  properties, already used by ``firmware/ui/controller.py``'s
  ``_connect_mount_wifi()``.
"""
from __future__ import annotations

import logging
import math
import socket
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Protocol

from shared import astro

logger = logging.getLogger(__name__)

class _SettingsLike(Protocol):
    def get(self, key: str, default: Optional[str] = None) -> Optional[str]: ...


@dataclass
class MountStatus:
    connected: bool
    ra: str
    dec: str
    alt: float
    az: float
    tracking: bool
    aligned: bool
    parked: bool


@dataclass
class MountDiagnostics:
    latitude: Optional[float]
    longitude: Optional[float]
    elevation: Optional[float]
    time_utc: str
    time_offset: str


def _format_ra(hours: float) -> str:
    tenths = round((hours % 24) * 36000) % (24 * 36000)
    h, rest = divmod(tenths, 36000)
    m, s = divmod(rest, 600)
    return f"{h:02d}h{m:02d}m{s / 10:04.1f}s"


def _format_dec(degrees: float) -> str:
    tenths = round(abs(degrees) * 36000)
    sign = "-" if degrees < 0 and tenths else "+"  # never "-00°00′00.0″"
    d, rest = divmod(tenths, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}°{m:02d}′{s / 10:04.1f}″"


_JOG_PROPERTIES = {
    "N": ("TELESCOPE_MOTION_NS", "MOTION_NORTH"),
    "S": ("TELESCOPE_MOTION_NS", "MOTION_SOUTH"),
    "E": ("TELESCOPE_MOTION_WE", "MOTION_EAST"),
    "W": ("TELESCOPE_MOTION_WE", "MOTION_WEST"),
}

# UI presets are ordinal positions in the driver's switch vector. The
# final driver element is renamed from its numbered name to SLEW_MAX.
_SLEW_RATE_ELEMENTS = {
    **{preset: f"{preset}x" for preset in range(1, 9)},
    9: "SLEW_MAX",
}


class IndiClient:
    def __init__(
        self,
        host: str = "localhost",
        port: int = 7624,
        device: str = "Skywatcher Alt-Az",
        settings: Optional[_SettingsLike] = None,
        clock: Callable[[], float] = time.time,
    ):
        self.host = host
        self.port = port
        self.device = device
        # Used only to turn the mount's RA/Dec into an alt/az for display
        # (the driver exposes no horizontal-coordinate property at all --
        # confirmed against its source) via shared/astro.py, the same
        # module ControllerUI already uses for catalog objects. Optional:
        # without it, get_status() just reports alt=az=0.0.
        self.settings = settings
        # Overridable for tests (deterministic precession/alt-az output);
        # real callers never need to pass this.
        self.clock = clock
        self._aligned = False

    def connect(self) -> None:
        # A plain TCP reachability check -- indi_setprop/indi_getprop
        # (used by every other method here) open and close their own
        # short-lived connection per call, so there's no persistent
        # client connection to hold open; this just confirms indiserver
        # is actually listening before firmware/main.py's connect_indi()
        # stops retrying.
        try:
            with socket.create_connection((self.host, self.port), timeout=3):
                pass
        except OSError as exc:
            raise ConnectionError(f"Could not connect to indiserver at {self.host}:{self.port}") from exc

    def disconnect(self) -> None:
        pass

    def set_location(self, latitude_deg: float, longitude_deg: float, elevation_m: float = 0.0) -> None:
        """Writes the mount's own location -- standard INDI::Telescope
        GEOGRAPHIC_COORD property (LAT/LONG/ELEV). Confirmed on
        hardware as a real gap: this app's Settings page
        latitude/longitude were only ever used locally, for this
        module's own alt/az math (get_status()/sync_alt_az()) -- never
        actually sent to the driver, which independently needs them
        for every alt/az<->RA/Dec conversion IT does internally
        (GEOGRAPHIC_COORD read back as 0/0 on real hardware, the
        equator/Greenwich default, not the configured site).

        LONG is INDI's 0-360-degrees-east convention, not this
        project's -180..180 east-positive one (see shared/astro.py's
        module docstring) -- convert before sending."""
        indi_longitude = longitude_deg % 360.0
        self._setprop(f"GEOGRAPHIC_COORD.LAT={latitude_deg:.6f};LONG={indi_longitude:.6f};ELEV={elevation_m:.6f}")

    def set_time(self) -> None:
        """Writes the mount's own current UTC time -- standard
        INDI::Telescope TIME_UTC property. Unlike GEOGRAPHIC_COORD
        above, this driver (skywatcherAPIMount.cpp) never overrides
        INDI::Telescope::updateTime() -- the base class no-op -- so
        TIME_UTC has no effect on its pointing math at all; every
        alt/az<->RA/Dec conversion it does internally reads the host's
        system clock directly (libnova's ln_get_julian_from_sys(), UTC,
        independent of this process's TZ) instead. Still written on
        every connect for forward compatibility and because it's a
        standard, cheap property to keep current."""
        now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
        self._setprop(f"TIME_UTC.UTC={now.strftime('%Y-%m-%dT%H:%M:%S')};OFFSET=0")

    def get_diagnostics(self) -> MountDiagnostics:
        """Best-effort read-back of what the driver currently holds for
        GEOGRAPHIC_COORD/TIME_UTC -- independent of get_status(), whose
        contract is to return None on any read failure: a missing/stale
        diagnostic value must not take down the RA/Dec/tracking poll
        that drives the rest of the UI. None/empty means that element
        couldn't be read, not that it is actually unset on the driver."""
        def read_float(spec: str) -> Optional[float]:
            try:
                return float(self._getprop(spec))
            except (ConnectionError, ValueError):
                return None

        def read_text(spec: str) -> str:
            try:
                return self._getprop(spec)
            except ConnectionError:
                return ""

        return MountDiagnostics(
            latitude=read_float("GEOGRAPHIC_COORD.LAT"),
            longitude=read_float("GEOGRAPHIC_COORD.LONG"),
            elevation=read_float("GEOGRAPHIC_COORD.ELEV"),
            time_utc=read_text("TIME_UTC.UTC"),
            time_offset=read_text("TIME_UTC.OFFSET"),
        )

    def _setprop(self, spec: str) -> None:
        try:
            subprocess.run(
                ["indi_setprop", "-h", self.host, "-p", str(self.port), f"{self.device}.{spec}"],
                capture_output=True, text=True, check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ConnectionError(f"indi_setprop {self.device}.{spec} failed: {exc}") from exc

    def _getprop(self, spec: str) -> str:
        try:
            result = subprocess.run(
                ["indi_getprop", "-1", "-h", self.host, "-p", str(self.port), f"{self.device}.{spec}"],
                capture_output=True, text=True, check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ConnectionError(f"indi_getprop {self.device}.{spec} failed: {exc}") from exc
        return result.stdout.strip()

    def _getprops(self, *specs: str) -> dict[str, str]:
        """Reads several elements with one ``indi_getprop`` run: every run
        re-downloads the device's whole property set, so one call per element
        made a status poll slow enough to time out under Pi Zero load."""
        qualified = [f"{self.device}.{spec}" for spec in specs]
        try:
            result = subprocess.run(
                ["indi_getprop", "-h", self.host, "-p", str(self.port), *qualified],
                capture_output=True, text=True, check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ConnectionError(f"indi_getprop {', '.join(specs)} failed: {exc}") from exc
        values: dict[str, str] = {}
        for line in result.stdout.splitlines():
            for spec, full in zip(specs, qualified):
                if line.startswith(full + "="):
                    values[spec] = line[len(full) + 1:].strip()
        missing = [spec for spec in specs if spec not in values]
        if missing:
            raise ConnectionError(f"indi_getprop returned no value for {', '.join(missing)}")
        return values

    def get_status(self) -> Optional[MountStatus]:
        """Read the mount's current status. Returns None if not connected
        yet (e.g. indiserver just started and the driver hasn't reported in),
        or if any property read fails."""
        try:
            values = self._getprops(
                "EQUATORIAL_EOD_COORD.RA", "EQUATORIAL_EOD_COORD.DEC", "EQUATORIAL_EOD_COORD._STATE",
                "CONNECTION.CONNECT", "TELESCOPE_PARK.PARK", "TELESCOPE_PARK._STATE",
            )
            ra_hours = float(values["EQUATORIAL_EOD_COORD.RA"])
            dec_deg = float(values["EQUATORIAL_EOD_COORD.DEC"])
            if not (math.isfinite(ra_hours) and math.isfinite(dec_deg)):
                raise ValueError(f"non-finite RA/Dec from driver: {ra_hours!r}/{dec_deg!r}")
        except (ConnectionError, ValueError) as exc:
            logger.debug("INDI status read failed: %s", exc)
            return None
        connected = values["CONNECTION.CONNECT"] == "On"
        # Ok only while the driver is tracking: Busy during a slew or park, Idle when stopped.
        tracking = values["EQUATORIAL_EOD_COORD._STATE"] == "Ok"
        # PARK=On is set as the park slew starts; the property stays Busy until it ends.
        parked = values["TELESCOPE_PARK.PARK"] == "On" and values["TELESCOPE_PARK._STATE"] != "Busy"

        alt = az = 0.0
        if self.settings is not None:
            try:
                latitude = float(self.settings.get("latitude", "0.0"))
                longitude = float(self.settings.get("longitude", "0.0"))
                # The untouched 0/0 default or an out-of-range value is "no site":
                # alt/az would be meaningless numbers, so they stay at the placeholder.
                if (math.isfinite(latitude) and math.isfinite(longitude)
                        and -90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0
                        and (latitude, longitude) != (0.0, 0.0)):
                    now = self.clock()
                    ra_deg = ra_hours * 15.0
                    alt = astro.altitude_degrees(ra_deg, dec_deg, latitude, longitude, now)
                    az = astro.azimuth_degrees(ra_deg, dec_deg, latitude, longitude, now)
            except (TypeError, ValueError) as exc:
                logger.debug("could not compute alt/az from INDI RA/Dec: %s", exc)

        return MountStatus(
            connected=connected, ra=_format_ra(ra_hours), dec=_format_dec(dec_deg),
            alt=alt, az=az, tracking=tracking, aligned=self._aligned, parked=parked,
        )

    def _ra_dec_to_indi(self, ra: str, dec: str) -> tuple[float, float]:
        """INDI's EQUATORIAL_EOD_COORD wants RA in decimal hours (0-24)
        and Dec in decimal degrees (-90..90), precessed to the equinox
        of date (not J2000, which is what this project's catalogs and
        alignment stars are stored in -- see the module docstring).
        ra/dec strings (sexagesimal with h/m/s or colons, or decimal
        degrees from an online SmartSearch/Sesame result) are parsed the
        same way shared/astro.py already does for catalog altitude."""
        ra_deg = astro.ra_to_degrees(ra)
        dec_deg = astro.dec_to_degrees(dec)
        if ra_deg is None or dec_deg is None:
            raise ConnectionError(f"could not parse RA/Dec for INDI: {ra!r}/{dec!r}")
        ra_deg, dec_deg = astro.precess_j2000_to_date(ra_deg, dec_deg, self.clock())
        return ra_deg / 15.0, dec_deg

    def sync(self, ra: str, dec: str) -> None:
        """INDI Sync: tell the mount 'you are currently pointed at ra/dec'
        without moving — used for the startup park-confirmation flow (see
        docs/ARCHITECTURE.md: 'No' -> sync) and manual alignment. The
        Skywatcher Alt-Az driver uses INDI's Alignment Subsystem, so a sync
        appends an encoder direction and sky coordinate pair instead of only
        replacing EQUATORIAL_EOD_COORD."""
        ra_hours, dec_deg = self._ra_dec_to_indi(ra, dec)
        self._sync_eod(ra_hours, dec_deg)
        self._aligned = True

    def sync_alt_az(self, alt_deg: float, az_deg: float, latitude_deg: float, longitude_deg: float) -> None:
        """INDI Sync from a horizontal (alt/az) position rather than
        RA/Dec -- used by the boot park-confirmation flow
        (``ControllerUI``'s ``BOOT_PARK_CHECK`` "Yes — parked") to tell
        the driver it's actually at the configured park position,
        instead of leaving whatever RA/Dec the driver happened to have
        before the reboot. Deliberately does NOT go through
        ``sync()``/``_ra_dec_to_indi()``: ``shared.astro.ra_dec_from_alt_az``
        already returns RA/Dec in the equinox of date (it uses the
        current sidereal time directly, not a catalog epoch), so passing
        it through the J2000-to-date precession step again would
        double-apply precession and mispoint by the current ~0.37 degree
        offset (see the module docstring)."""
        ra_deg, dec_deg = astro.ra_dec_from_alt_az(alt_deg, az_deg, latitude_deg, longitude_deg, self.clock())
        self._sync_eod(ra_deg / 15.0, dec_deg)
        self._aligned = True

    def _sync_eod(self, ra_hours: float, dec_deg: float) -> None:
        """Driver Sync: record the current encoder direction against an EOD sky point.

        Parked, the driver instead re-zeroes its encoders and clears the
        alignment database, so this refuses rather than send it; callers
        unpark first. A grown pointset size confirms the point was appended.
        The driver rejects a point within 0.1% of an existing one (same star
        or same encoder direction), which leaves the size unchanged."""
        try:
            before = self._getprops("TELESCOPE_PARK.PARK", "ALIGNMENT_POINTSET_SIZE.ALIGNMENT_POINTSET_SIZE")
            pointset_size = int(float(before["ALIGNMENT_POINTSET_SIZE.ALIGNMENT_POINTSET_SIZE"]))
        except ValueError as exc:
            raise ConnectionError(f"could not read INDI alignment pointset size: {exc}") from exc
        if before["TELESCOPE_PARK.PARK"] == "On":
            raise ConnectionError("INDI sync refused: mount is parked")

        self._setprop("ON_COORD_SET.SYNC=On")
        self._setprop(f"EQUATORIAL_EOD_COORD.RA={ra_hours:.8f};DEC={dec_deg:.8f}")

        # indi_setprop only confirms that indiserver received the request.
        for _ in range(10):
            try:
                after = self._getprops(
                    "ALIGNMENT_POINTSET_SIZE.ALIGNMENT_POINTSET_SIZE", "EQUATORIAL_EOD_COORD._STATE",
                )
                updated_size = int(float(after["ALIGNMENT_POINTSET_SIZE.ALIGNMENT_POINTSET_SIZE"]))
            except ValueError as exc:
                raise ConnectionError(f"could not read INDI alignment pointset size after sync: {exc}") from exc
            if updated_size > pointset_size:
                return
            if after["EQUATORIAL_EOD_COORD._STATE"] == "Alert":
                raise ConnectionError(
                    "INDI driver rejected the sync point (too close to an existing alignment point, "
                    "or the encoders could not be read)"
                )
            time.sleep(0.2)
        raise ConnectionError(
            f"INDI driver did not append an alignment point (size remained {pointset_size})"
        )

    def goto(self, ra: str, dec: str) -> None:
        """TRACK, not SLEW -- see the module docstring: SLEW would leave
        the mount idle (not tracking) once it arrives."""
        ra_hours, dec_deg = self._ra_dec_to_indi(ra, dec)
        self._setprop("ON_COORD_SET.TRACK=On")
        self._setprop(f"EQUATORIAL_EOD_COORD.RA={ra_hours:.6f};DEC={dec_deg:.6f}")

    def abort(self) -> None:
        self._setprop("TELESCOPE_ABORT_MOTION.ABORT=On")

    def set_park_position(self, alt_deg: float, az_deg: float) -> None:
        """Writes the mount's own park position (standard INDI::Telescope
        TELESCOPE_PARK_POSITION property, PARK_AZ/PARK_ALT).

        Both elements are raw encoder counts for this driver, not degrees:
        skywatcherAPIMount.cpp calls SetParkDataType(PARK_AZ_ALT_ENCODER)
        (the property's "AZ Encoder"/"ALT Encoder" labels) and Park() slews
        by ``GetAxis1Park() - CurrentEncoders``. Degrees were written
        straight in until now, so a zenith park sent PARK_ALT=90 -- read as
        90 counts, an arbitrary position rather than straight up.

        Counts invert the driver's own current-position report
        (skywatcherAPIMount::ReadScopeStatus):

            degrees = (raw - zero) / microsteps_per_degree

        with ``zero = RAW_MICROSTEPS - OFFSET_FROM_INITIAL`` per axis, both
        read live here, so this assumes nothing about whether the mount's
        position is trusted. Without a correct value, `park()` below slews
        to whatever the driver already has stored (its own default, or a
        stale one from a previous session) -- not the Settings page's
        configured Park Configuration. Call this immediately before
        `park()`; counts wrap in the hardware's 24-bit counter."""
        try:
            values = self._getprops(
                "AXIS1_ENCODER_VALUES.RAW_MICROSTEPS", "AXIS1_ENCODER_VALUES.OFFSET_FROM_INITIAL",
                "AXIS1_ENCODER_VALUES.MICROSTEPS_PER_ARCSEC",
                "AXIS2_ENCODER_VALUES.RAW_MICROSTEPS", "AXIS2_ENCODER_VALUES.OFFSET_FROM_INITIAL",
                "AXIS2_ENCODER_VALUES.MICROSTEPS_PER_ARCSEC",
            )
            az_zero = (
                float(values["AXIS1_ENCODER_VALUES.RAW_MICROSTEPS"])
                - float(values["AXIS1_ENCODER_VALUES.OFFSET_FROM_INITIAL"])
            )
            alt_zero = (
                float(values["AXIS2_ENCODER_VALUES.RAW_MICROSTEPS"])
                - float(values["AXIS2_ENCODER_VALUES.OFFSET_FROM_INITIAL"])
            )
            # skywatcherAPI's scale is per arcsecond; the conversion wants
            # microsteps per degree.
            az_scale = float(values["AXIS1_ENCODER_VALUES.MICROSTEPS_PER_ARCSEC"]) * 3600.0
            alt_scale = float(values["AXIS2_ENCODER_VALUES.MICROSTEPS_PER_ARCSEC"]) * 3600.0
            if az_scale <= 0 or alt_scale <= 0:
                raise ValueError("encoder scale must be positive")
            az_counts = int(round(az_zero + az_deg * az_scale)) % 0x1000000
            alt_counts = int(round(alt_zero + alt_deg * alt_scale)) % 0x1000000
        except ValueError as exc:
            raise ConnectionError(f"could not read Skywatcher encoder calibration for park: {exc}") from exc
        # One update: the driver drops a TELESCOPE_PARK_POSITION write that lacks either axis.
        self._setprop(f"TELESCOPE_PARK_POSITION.PARK_AZ={az_counts};PARK_ALT={alt_counts}")

    def set_park_current(self) -> None:
        """Stores the mount's current encoder position as its park position,
        for when the owner confirms the mount is physically parked: unlike
        set_park_position() it assumes nothing about the encoder zero, so the
        following park() does not move the mount."""
        self._setprop("TELESCOPE_PARK_OPTION.PARK_CURRENT=On")

    def park(self) -> None:
        """Only issues the park command -- on real hardware the driver's
        Park() starts an asynchronous slew to the park position, so this
        returns long before the mount has actually finished moving.
        Callers must poll get_status().parked for real completion rather
        than assuming success (see ControllerUI._poll_parking()). Slews
        to whatever TELESCOPE_PARK_POSITION the driver currently has --
        call set_park_position() first to point it at this app's
        configured Park Configuration instead of a stale/default one."""
        self._setprop("TELESCOPE_PARK.PARK=On")

    def unpark(self) -> None:
        self._setprop("TELESCOPE_PARK.UNPARK=On")

    def jog(self, direction: str, speed: int) -> None:
        """Start continuous motion in one SynScan direction until stop_jog()."""
        jog_property = _JOG_PROPERTIES.get(direction)
        if jog_property is None:
            raise ConnectionError(f"unknown jog direction: {direction!r}")
        rate_element = _SLEW_RATE_ELEMENTS.get(speed)
        if rate_element is None:
            raise ConnectionError(f"unknown jog speed preset: {speed!r}")
        axis_property, on_element = jog_property
        self._setprop(f"TELESCOPE_SLEW_RATE.{rate_element}=On")
        self._setprop(f"{axis_property}.{on_element}=On")

    def stop_jog(self, direction: str) -> None:
        jog_property = _JOG_PROPERTIES.get(direction)
        if jog_property is None:
            raise ConnectionError(f"unknown jog direction: {direction!r}")
        axis_property, on_element = jog_property
        self._setprop(f"{axis_property}.{on_element}=Off")
