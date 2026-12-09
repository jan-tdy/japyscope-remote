import datetime
import math

import pytest

from shared import astro


def test_ra_parses_hms_and_colon_and_decimal():
    assert astro.ra_to_degrees("16h41m41s") == astro.ra_to_degrees("16:41:41")
    assert round(astro.ra_to_degrees("16h41m41s"), 4) == round((16 + 41 / 60 + 41 / 3600) * 15, 4)
    # A single bare number (CDS Sesame's jradeg) is already decimal degrees.
    assert astro.ra_to_degrees("250.42") == 250.42


def test_dec_parses_symbol_and_colon_and_decimal():
    assert astro.dec_to_degrees("+36°28′") == astro.dec_to_degrees("+36:28")
    assert astro.dec_to_degrees("−06°40′") < 0
    assert astro.dec_to_degrees("-6.6667") == -6.6667


def test_ra_dec_return_none_for_garbage():
    assert astro.ra_to_degrees("") is None
    assert astro.ra_to_degrees("not a coordinate") is None
    assert astro.dec_to_degrees("") is None


def test_altitude_is_90_at_zenith():
    when_epoch = 1_700_000_000.0
    when_utc = datetime.datetime.fromtimestamp(when_epoch, tz=datetime.timezone.utc)
    lst_deg = astro._gmst_degrees(when_utc)  # observer longitude 0 => LST == GMST
    latitude = 45.0
    # An object whose RA equals the local sidereal time and whose Dec
    # equals the observer's latitude is, by definition, at the zenith.
    alt = astro.altitude_degrees(lst_deg, latitude, latitude, 0.0, when_epoch)
    assert round(alt, 6) == 90.0


def test_altitude_below_horizon_for_opposite_declination():
    when_epoch = 1_700_000_000.0
    when_utc = datetime.datetime.fromtimestamp(when_epoch, tz=datetime.timezone.utc)
    lst_deg = astro._gmst_degrees(when_utc)
    # At the north pole, anything south of the celestial equator never rises.
    alt = astro.altitude_degrees(lst_deg, -30.0, 90.0, 0.0, when_epoch)
    assert alt < 0


def test_altitude_matches_reference_sky_positions():
    # Madrid (40.4N, 3.7W), 2026-11-10 22:00 UTC: Vega is up in the north-west,
    # Sirius has not yet risen. Catalog coordinates are J2000, so precess first.
    when_epoch = datetime.datetime(2026, 11, 10, 22, tzinfo=datetime.timezone.utc).timestamp()

    def alt(ra: str, dec: str) -> float:
        ra_deg, dec_deg = astro.precess_j2000_to_date(
            astro.ra_to_degrees(ra), astro.dec_to_degrees(dec), when_epoch
        )
        return astro.altitude_degrees(ra_deg, dec_deg, 40.4, -3.7, when_epoch)

    assert abs(alt("18h36m56s", "+38°47′") - 19.56) < 0.05
    assert abs(alt("6h45m09s", "-16°43′") - -7.23) < 0.05


def test_precess_j2000_to_date_is_identity_at_j2000():
    # t == 0 at the J2000.0 epoch itself -- zeta/z/theta all vanish, so the
    # coordinates must come back unchanged (within floating-point noise).
    j2000_epoch = datetime.datetime(2000, 1, 1, 12, tzinfo=datetime.timezone.utc).timestamp()
    ra, dec = astro.precess_j2000_to_date(123.456, -17.5, j2000_epoch)
    assert round(ra, 6) == 123.456
    assert round(dec, 6) == -17.5


def test_precess_j2000_to_date_matches_known_rate_by_2026():
    # Precession moves the equinox ~50"/year; by 2026 (~26 years past
    # J2000.0) a star near the celestial equator should have drifted on
    # the order of 0.3-0.4 degrees -- not zero, and not wildly more.
    when_epoch = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
    ra, dec = astro.precess_j2000_to_date(250.42, -6.6667, when_epoch)
    assert 0.2 < abs(ra - 250.42) < 0.6
    assert abs(dec - (-6.6667)) < 0.3


def test_altitude_azimuth_match_an_independently_derived_formula():
    # altitude_degrees()/azimuth_degrees() and their inverse
    # ra_dec_from_alt_az() share _gmst_degrees()/_hour_angle_radians(), so
    # a round-trip test alone can't catch a sign/convention bug common to
    # both sides -- it would cancel out. This checks the forward
    # functions against a hand-derived spherical-trig formula written
    # independently (own hour-angle and azimuth expressions, not the
    # module's atan2 forms), using the Vega/Madrid case from
    # test_altitude_matches_reference_sky_positions above as the fixture
    # -- a mistake here would show pointing as if the observer's time or
    # longitude were offset from what they actually are.
    lat, lon = 40.4, -3.7
    when_epoch = datetime.datetime(2026, 11, 10, 22, tzinfo=datetime.timezone.utc).timestamp()
    ra_deg, dec_deg = astro.precess_j2000_to_date(
        astro.ra_to_degrees("18h36m56s"), astro.dec_to_degrees("+38°47′"), when_epoch
    )

    alt = astro.altitude_degrees(ra_deg, dec_deg, lat, lon, when_epoch)
    az = astro.azimuth_degrees(ra_deg, dec_deg, lat, lon, when_epoch)

    when_utc = datetime.datetime.fromtimestamp(when_epoch, tz=datetime.timezone.utc)
    lst_deg = (astro._gmst_degrees(when_utc) + lon) % 360.0
    hour_angle = math.radians(lst_deg - ra_deg)
    phi, dec = math.radians(lat), math.radians(dec_deg)
    sin_alt_ref = math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(hour_angle)
    alt_ref = math.degrees(math.asin(sin_alt_ref))
    az_ref = math.degrees(math.atan2(
        -math.cos(dec) * math.sin(hour_angle),
        math.sin(dec) * math.cos(phi) - math.cos(dec) * math.cos(hour_angle) * math.sin(phi),
    )) % 360.0

    assert alt == pytest.approx(alt_ref, abs=1e-9)
    assert az == pytest.approx(az_ref, abs=1e-9)

    ra2, dec2 = astro.ra_dec_from_alt_az(alt, az, lat, lon, when_epoch)
    assert ra2 == pytest.approx(ra_deg, abs=1e-6)
    assert dec2 == pytest.approx(dec_deg, abs=1e-6)


def test_ra_dec_from_alt_az_round_trips_with_altitude_azimuth():
    # Reciprocal pair: converting an RA/Dec to alt/az and back must
    # return the original RA/Dec (within floating-point noise), across
    # a spread of latitudes, azimuths, and times.
    when_epoch = 1_700_000_000.0
    for latitude in (-60.0, -10.0, 10.0, 60.0):
        for ra_deg in (12.3, 123.4, 250.7, 340.1):
            for dec_deg in (-70.0, -5.0, 40.0, 80.0):
                alt = astro.altitude_degrees(ra_deg, dec_deg, latitude, 17.0, when_epoch)
                if alt < 0:
                    continue  # below the horizon -- not a meaningful round trip
                az = astro.azimuth_degrees(ra_deg, dec_deg, latitude, 17.0, when_epoch)
                ra2, dec2 = astro.ra_dec_from_alt_az(alt, az, latitude, 17.0, when_epoch)
                ra_err = min(abs(ra2 - ra_deg), 360 - abs(ra2 - ra_deg))
                assert ra_err < 0.001
                assert abs(dec2 - dec_deg) < 0.001


def test_ra_dec_from_alt_az_at_zenith_does_not_crash():
    # At the zenith the hour angle (and so RA) is genuinely undefined --
    # must return a finite result, not raise or divide by zero.
    ra_deg, dec_deg = astro.ra_dec_from_alt_az(90.0, 0.0, 48.0, 17.0, 1_700_000_000.0)
    assert round(dec_deg, 6) == 48.0  # straight up at latitude L has dec == L
    assert 0.0 <= ra_deg < 360.0


def test_angular_separation_degrees_is_zero_for_the_same_point():
    assert astro.angular_separation_degrees(123.4, 45.6, 123.4, 45.6) == 0.0


def test_angular_separation_degrees_matches_known_right_angle_case():
    # Two points on the celestial equator 90 degrees apart in RA are
    # exactly 90 degrees apart on the sky.
    sep = astro.angular_separation_degrees(0.0, 0.0, 90.0, 0.0)
    assert abs(sep - 90.0) < 1e-9


def test_angular_separation_degrees_is_symmetric_and_antipodal():
    sep_ab = astro.angular_separation_degrees(10.0, 20.0, 190.0, -20.0)
    sep_ba = astro.angular_separation_degrees(190.0, -20.0, 10.0, 20.0)
    assert sep_ab == sep_ba
    assert abs(sep_ab - 180.0) < 1e-9  # opposite points on the sphere (ra+180, -dec)


def test_hours_until_rise_is_none_when_circumpolar():
    # At the north pole, anything with a positive declination never sets.
    assert astro.hours_until_rise(123.0, 30.0, 90.0, 0.0, 1_700_000_000.0) is None


def test_hours_until_rise_is_none_when_never_visible():
    # At the north pole, anything south of the celestial equator never rises.
    assert astro.hours_until_rise(123.0, -30.0, 90.0, 0.0, 1_700_000_000.0) is None


def test_hours_until_rise_predicts_when_altitude_crosses_back_above_zero():
    # Independent cross-check against altitude_degrees() (a different
    # function) rather than re-deriving the same formula: advancing the
    # clock by exactly the predicted duration must land right at the
    # horizon, not just satisfy hours_until_rise()'s own arithmetic.
    when_epoch = 1_700_000_000.0
    when_utc = datetime.datetime.fromtimestamp(when_epoch, tz=datetime.timezone.utc)
    lst_deg = astro._gmst_degrees(when_utc)  # longitude 0 => LST == GMST
    latitude, dec = 35.0, 10.0
    h_rise = math.degrees(math.acos(-math.tan(math.radians(latitude)) * math.tan(math.radians(dec))))
    # RA chosen so the object is just past setting right now (just below
    # the horizon, heading further down) -- "next rise" is a full below-
    # horizon stretch away, not "already up".
    ra_deg = (lst_deg - (h_rise + 0.5)) % 360.0

    assert astro.altitude_degrees(ra_deg, dec, latitude, 0.0, when_epoch) < 0

    hours = astro.hours_until_rise(ra_deg, dec, latitude, 0.0, when_epoch)
    assert hours is not None and 0.0 < hours < 24.0

    alt_at_predicted_rise = astro.altitude_degrees(ra_deg, dec, latitude, 0.0, when_epoch + hours * 3600.0)
    assert abs(alt_at_predicted_rise) < 0.05


@pytest.mark.parametrize("ra", ["", "16h41m41s", "16:41:41", "00 42 44.3", "10.68470833", "23:59:59.9", "16h41.7m"])
def test_ra_error_accepts_usable_right_ascensions(ra):
    assert astro.ra_error(ra) is None


@pytest.mark.parametrize("ra", ["99:00:00", "25h", "24:00:00", "12:70:00", "abc", "12abc", "360", "-1:00:00", "1:2:3:4", "12+30", "12h30h", "12h30m30m", "12m", "12h30s", "12:30:"])
def test_ra_error_rejects_what_ra_to_degrees_would_wrap_or_misread(ra):
    assert astro.ra_error(ra)


@pytest.mark.parametrize("dec", ["", "+36°28′", "+41:16:09", "-89:59:59", "41.2692", "-00:30", "+90"])
def test_dec_error_accepts_usable_declinations(dec):
    assert astro.dec_error(dec) is None


@pytest.mark.parametrize("dec", ["+200", "+95:00:00", "+410:16:09", "+41:70:00", "xyz", "+90:00:01", "-90.5", "+41-16", "41:-16", "+41:16+09", "--41", "+41d16d", "41°16′09″′", "+41:"])
def test_dec_error_rejects_what_dec_to_degrees_would_clamp(dec):
    assert astro.dec_error(dec)
