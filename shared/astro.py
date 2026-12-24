"""Low-precision alt/az math for showing a catalog object's current
altitude on the display — good enough for "is this above the horizon
right now", not for actually pointing the mount (the INDI driver does its
own math for that). Self-contained (no astropy/skyfield — too heavy for a
Pi Zero and not already a dependency); this is the standard low-precision
GMST -> local sidereal time -> hour angle -> altitude formula.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Optional


def _sexagesimal_tokens(value: str) -> Optional[tuple[float, list[float]]]:
    """`-1` if the string has a minus sign (ASCII `-` or Unicode `−`),
    else `1`, plus every number found in it, in order. `None` if there's
    nothing to parse."""
    if not value or not value.strip():
        return None
    sign = -1.0 if re.search(r"[-−]", value) else 1.0
    tokens = re.findall(r"[0-9]+(?:\.[0-9]+)?", value)  # ASCII only: \d also matches e.g. Arabic-Indic digits
    if not tokens:
        return None
    numbers = [float(token) for token in tokens]
    if not all(map(math.isfinite, numbers)):
        return None
    return sign, numbers


def ra_to_degrees(ra: str) -> Optional[float]:
    """`"16h41m41s"` or colon-separated `"16:41:41"`-style sexagesimal
    (hours) -- custom catalog items entered through the Web UI use either
    -- or a single bare decimal-degree number, e.g. CDS Sesame's
    `jradeg`. Multiple numbers with no `h`/`m`/`s` letters are still
    sexagesimal hours (colon-separated); a lone number is ambiguous
    between hours and degrees, but Sesame's `jradeg` is always a single
    bare number, so that's the one case treated as decimal degrees."""
    parsed = _sexagesimal_tokens(ra)
    if parsed is None:
        return None
    sign, nums = parsed
    if len(nums) >= 2 or "h" in ra.lower():
        h = nums[0] if nums else 0.0
        m = nums[1] if len(nums) > 1 else 0.0
        s = nums[2] if len(nums) > 2 else 0.0
        degrees = sign * (h + m / 60 + s / 3600) * 15
        return degrees % 360 if math.isfinite(degrees) else None
    return (sign * nums[0]) % 360


def dec_to_degrees(dec: str) -> Optional[float]:
    """`"+36°28′"`-style sexagesimal (degrees/minutes, with or without
    seconds), or a plain decimal-degree string — e.g. CDS Sesame's
    `jdedeg`."""
    parsed = _sexagesimal_tokens(dec)
    if parsed is None:
        return None
    sign, nums = parsed
    d = nums[0]
    m = nums[1] if len(nums) > 1 else 0.0
    s = nums[2] if len(nums) > 2 else 0.0
    value = sign * (d + m / 60 + s / 3600)
    return max(-90.0, min(90.0, value))


_NUM = r"[0-9]+(?:\.[0-9]+)?"
_PLAIN = rf"{_NUM}(?:(?: ?: ?| ){_NUM}){{0,2}}"  # 12:34:56, 12 34 56, 10.6847
_RA_UNITS = rf"{_NUM} ?[hH](?: ?{_NUM}(?: ?[mM'′](?: ?{_NUM}(?: ?[sS\"″])?)?)?)?"
_DEC_UNITS = rf"{_NUM} ?[dD°º](?: ?{_NUM}(?: ?[mM'′](?: ?{_NUM}(?: ?[sS\"″])?)?)?)?"
_RA_FORMAT = re.compile(rf"\+?(?:{_PLAIN}|{_RA_UNITS})")
_DEC_FORMAT = re.compile(rf"[+\-−]?(?:{_PLAIN}|{_DEC_UNITS})")


def _well_formed(value: str, pattern: re.Pattern) -> bool:
    # Collapse whitespace runs first so the patterns need only single optional spaces.
    return pattern.fullmatch(" ".join(value.split())) is not None


def ra_error(ra: str) -> Optional[str]:
    """Why `ra` isn't a usable right ascension, or None when it is (or is
    empty). Rejects what ra_to_degrees() would silently wrap or misread."""
    if not ra or not ra.strip():
        return None
    parsed = _sexagesimal_tokens(ra) if _well_formed(ra, _RA_FORMAT) else None
    if parsed is None:
        return "RA must look like 12:34:56, 12h34m56s or decimal degrees"
    _, nums = parsed
    if len(nums) > 3:
        return "RA has more than hours, minutes and seconds"
    if len(nums) >= 2 or "h" in ra.lower():
        if any(part >= 60 for part in nums[1:]):
            return "RA minutes and seconds must be below 60"
        if nums[0] + sum(part / 60 ** i for i, part in enumerate(nums[1:], start=1)) >= 24:
            return "RA must be below 24h"
    elif nums[0] >= 360:
        return "RA in decimal degrees must be below 360"
    return None


def dec_error(dec: str) -> Optional[str]:
    """Why `dec` isn't a usable declination, or None when it is (or is
    empty). Rejects what dec_to_degrees() would silently clamp."""
    if not dec or not dec.strip():
        return None
    parsed = _sexagesimal_tokens(dec) if _well_formed(dec, _DEC_FORMAT) else None
    if parsed is None:
        return "Dec must look like +41:16:09, +41°16′09″ or decimal degrees"
    _, nums = parsed
    if len(nums) > 3:
        return "Dec has more than degrees, minutes and seconds"
    if any(part >= 60 for part in nums[1:]):
        return "Dec minutes and seconds must be below 60"
    if nums[0] + sum(part / 60 ** i for i, part in enumerate(nums[1:], start=1)) > 90:
        return "Dec must be between -90° and +90°"
    return None


def angular_separation_degrees(ra1_deg: float, dec1_deg: float, ra2_deg: float, dec2_deg: float) -> float:
    """Great-circle separation between two RA/Dec points, in degrees
    (spherical law of cosines). Both points must already be in the same
    equinox -- this does no precession of its own; see
    `precess_j2000_to_date` for that. Raises `ValueError` on non-finite inputs."""
    _require_finite(ra1_deg, dec1_deg, ra2_deg, dec2_deg)
    ra1, dec1, ra2, dec2 = (math.radians(v) for v in (ra1_deg, dec1_deg, ra2_deg, dec2_deg))
    cos_sep = math.sin(dec1) * math.sin(dec2) + math.cos(dec1) * math.cos(dec2) * math.cos(ra1 - ra2)
    return math.degrees(math.acos(max(-1.0, min(1.0, cos_sep))))


def _julian_date(when_utc: datetime) -> float:
    y, mo = when_utc.year, when_utc.month
    if mo <= 2:
        y -= 1
        mo += 12
    a = y // 100
    b = 2 - a + a // 4
    day = when_utc.day + (when_utc.hour + when_utc.minute / 60 + when_utc.second / 3600) / 24
    return int(365.25 * (y + 4716)) + int(30.6001 * (mo + 1)) + day + b - 1524.5


def _utc(when_epoch: float) -> datetime:
    """`when_epoch` as a UTC datetime; an epoch outside what datetime can hold is a ValueError."""
    try:
        return datetime.fromtimestamp(when_epoch, tz=timezone.utc)
    except (OSError, OverflowError) as exc:
        raise ValueError("Timestamp out of range") from exc


def _require_finite(*values: float) -> None:
    if not all(map(math.isfinite, values)):
        raise ValueError("Coordinates and timestamp must be finite")


def _gmst_degrees(when_utc: datetime) -> float:
    jd = _julian_date(when_utc)
    t = (jd - 2451545.0) / 36525.0
    gmst = (
        280.46061837
        + 360.98564736629 * (jd - 2451545.0)
        + 0.000387933 * t**2
        - t**3 / 38710000.0
    )
    return gmst % 360.0


def _wrap_360(angle_deg: float) -> float:
    """`angle_deg` in [0, 360); float `%` can round a tiny negative angle up to exactly 360.0."""
    wrapped = angle_deg % 360.0
    return 0.0 if wrapped >= 360.0 else wrapped


def _hour_angle_radians(ra_deg: float, longitude_deg: float, when_epoch: float) -> float:
    when_utc = _utc(when_epoch)
    lst = (_gmst_degrees(when_utc) + longitude_deg) % 360.0
    return math.radians((lst - ra_deg + 540) % 360 - 180)


def altitude_degrees(
    ra_deg: float,
    dec_deg: float,
    latitude_deg: float,
    longitude_deg: float,
    when_epoch: float,
) -> float:
    """Topocentric altitude, in degrees, of (`ra_deg`, `dec_deg`) for an
    observer at (`latitude_deg`, `longitude_deg` east-positive) at
    `when_epoch` (Unix timestamp, i.e. `ControllerUI.clock()`).
    Raises `ValueError` on non-finite inputs."""
    if not all(map(math.isfinite, (ra_deg, dec_deg, latitude_deg, longitude_deg, when_epoch))):
        raise ValueError("Coordinates and timestamp must be finite")
    hour_angle = _hour_angle_radians(ra_deg, longitude_deg, when_epoch)
    lat = math.radians(latitude_deg)
    dec = math.radians(dec_deg)
    sin_alt = math.sin(lat) * math.sin(dec) + math.cos(lat) * math.cos(dec) * math.cos(hour_angle)
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))


def azimuth_degrees(
    ra_deg: float,
    dec_deg: float,
    latitude_deg: float,
    longitude_deg: float,
    when_epoch: float,
) -> float:
    """Topocentric azimuth, in degrees (0 = North, 90 = East), of
    (`ra_deg`, `dec_deg`) for the same observer/time as
    `altitude_degrees` -- same standard hour-angle-based spherical
    astronomy conversion. Raises `ValueError` on non-finite inputs."""
    _require_finite(ra_deg, dec_deg, latitude_deg, longitude_deg, when_epoch)
    hour_angle = _hour_angle_radians(ra_deg, longitude_deg, when_epoch)
    lat = math.radians(latitude_deg)
    dec = math.radians(dec_deg)
    az = math.atan2(
        -math.sin(hour_angle),
        math.cos(lat) * math.tan(dec) - math.sin(lat) * math.cos(hour_angle),
    )
    return _wrap_360(math.degrees(az))


def hours_until_rise(
    ra_deg: float,
    dec_deg: float,
    latitude_deg: float,
    longitude_deg: float,
    when_epoch: float,
) -> Optional[float]:
    """Clock hours until (`ra_deg`, `dec_deg`) next crosses above the
    horizon (altitude 0) for an observer at (`latitude_deg`,
    `longitude_deg`) -- `None` if it's circumpolar (never sets) or never
    rises there at all (`|cos(hour angle at rise)| > 1`, the standard
    `cos(H) = -tan(lat)*tan(dec)` rise/set condition). If the object is
    currently above the horizon, this is the time until its *next*
    rise (after it next sets), not "now" -- callers that only care about
    a currently-below-horizon object (e.g. the WARN screen) already know
    that from `altitude_degrees()` before calling this.

    Low-precision, same spirit/limits as `altitude_degrees()` above: a
    rough on-screen estimate, not a rise-time table. Raises `ValueError`
    on non-finite inputs."""
    _require_finite(ra_deg, dec_deg, latitude_deg, longitude_deg, when_epoch)
    lat = math.radians(latitude_deg)
    dec = math.radians(dec_deg)
    cos_h_rise = -math.tan(lat) * math.tan(dec)
    if abs(cos_h_rise) > 1.0:
        return None
    h_rise_deg = math.degrees(math.acos(max(-1.0, min(1.0, cos_h_rise))))
    now_h_deg = math.degrees(_hour_angle_radians(ra_deg, longitude_deg, when_epoch))
    target_h_deg = (-h_rise_deg) % 360.0
    delta_deg = (target_h_deg - now_h_deg) % 360.0
    # Hour angle advances at the sidereal rate (360.98564736629 deg per
    # 24h solar/clock hours -- same constant _gmst_degrees() uses), not
    # 15 deg/hour exactly.
    return delta_deg / (360.98564736629 / 24.0)


def ra_dec_from_alt_az(
    alt_deg: float,
    az_deg: float,
    latitude_deg: float,
    longitude_deg: float,
    when_epoch: float,
) -> tuple[float, float]:
    """Inverse of `altitude_degrees()`/`azimuth_degrees()`: the RA/Dec
    (both in degrees, RA in 0-360) currently at horizontal position
    (`alt_deg`, `az_deg`, same 0=North/90=East convention) for an
    observer at (`latitude_deg`, `longitude_deg`) at `when_epoch`.
    Standard reciprocal spherical-astronomy transform to the pair above
    (round-trip verified to floating-point noise) -- this is already in
    the equinox of date (uses the current sidereal time directly, not a
    catalog epoch), so unlike catalog RA/Dec it must NOT be passed through
    `precess_j2000_to_date()` again.
    Raises `ValueError` on non-finite inputs."""
    if not all(map(math.isfinite, (alt_deg, az_deg, latitude_deg, longitude_deg, when_epoch))):
        raise ValueError("Coordinates and timestamp must be finite")
    alt = math.radians(alt_deg)
    az = math.radians(az_deg)
    lat = math.radians(latitude_deg)

    sin_dec = math.sin(alt) * math.sin(lat) + math.cos(alt) * math.cos(lat) * math.cos(az)
    dec = math.asin(max(-1.0, min(1.0, sin_dec)))
    cos_dec = math.cos(dec)
    cos_lat = math.cos(lat)

    if abs(cos_dec) < 1e-9 or abs(cos_lat) < 1e-9:
        # At the celestial pole (alt=90 at this latitude) or an observer
        # at the geographic pole, the hour angle -- and so RA -- is
        # genuinely undefined; 0 is as good as any other value.
        hour_angle = 0.0
    else:
        sin_h = -math.sin(az) * math.cos(alt) / cos_dec
        cos_h = (math.sin(alt) - math.sin(lat) * math.sin(dec)) / (cos_lat * cos_dec)
        hour_angle = math.atan2(sin_h, cos_h)

    when_utc = _utc(when_epoch)
    lst_deg = _gmst_degrees(when_utc) + longitude_deg
    ra_deg_result = _wrap_360(lst_deg - math.degrees(hour_angle))
    return ra_deg_result, math.degrees(dec)


def precess_j2000_to_date(ra_deg: float, dec_deg: float, when_epoch: float) -> tuple[float, float]:
    """Precess (`ra_deg`, `dec_deg`) from the J2000.0 equinox -- what this
    project's catalogs and alignment stars are stored in -- to the
    equinox of `when_epoch`, i.e. "epoch of date"/JNow, which is what
    INDI's EQUATORIAL_EOD_COORD expects (confirmed against
    libs/indibase/inditelescope.cpp's own property comment and general
    INDI convention -- EOD literally stands for that). By 2026 this is
    already a ~0.37 degree difference, growing ~50"/year -- small next to
    this project's other low-precision math, but large enough to matter
    for GOTO accuracy if left uncorrected.

    Standard low-precision precession (Meeus, *Astronomical Algorithms*
    2nd ed., ch. 21, IAU 1976 model) -- accurate to a few arcseconds over
    a century, far more than this device needs.
    Raises `ValueError` on non-finite inputs."""
    if not all(map(math.isfinite, (ra_deg, dec_deg, when_epoch))):
        raise ValueError("Coordinates and timestamp must be finite")
    when_utc = _utc(when_epoch)
    jd = _julian_date(when_utc)
    t = (jd - 2451545.0) / 36525.0  # Julian centuries since J2000.0

    arcsec = math.pi / (180.0 * 3600.0)
    zeta = (2306.2181 * t + 0.30188 * t**2 + 0.017998 * t**3) * arcsec
    z = (2306.2181 * t + 1.09468 * t**2 + 0.018203 * t**3) * arcsec
    theta = (2004.3109 * t - 0.42665 * t**2 - 0.041833 * t**3) * arcsec

    ra0 = math.radians(ra_deg)
    dec0 = math.radians(dec_deg)

    a = math.cos(dec0) * math.sin(ra0 + zeta)
    b = math.cos(theta) * math.cos(dec0) * math.cos(ra0 + zeta) - math.sin(theta) * math.sin(dec0)
    c = math.sin(theta) * math.cos(dec0) * math.cos(ra0 + zeta) + math.cos(theta) * math.sin(dec0)

    ra = (math.degrees(math.atan2(a, b)) + math.degrees(z)) % 360.0
    dec = math.degrees(math.asin(max(-1.0, min(1.0, c))))
    return ra, dec
