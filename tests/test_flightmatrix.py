"""Offline tests. No network, no FPP, no panel.

Run from the plugin root:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import io
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import requests

from flightmatrix import geocode
from flightmatrix.aeroapi import AeroAPI, FlightInfo
from flightmatrix.daemon import FlightMatrix, resolve_location
from flightmatrix.geocode import GeocodeError
from flightmatrix.font import FONT_4X5, FONT_5X7, FONT_LARGE, FONT_SMALL
import flightmatrix.logos as logos_module
from flightmatrix.logos import BIG_LOGO_SIZE, LOGO_SIZE, is_default_logo, logo_for_operator
from flightmatrix.opensky import (Aircraft, OpenSky, OpenSkyRateLimited, bearing_deg,
                                  bounding_box, haversine_km)
from flightmatrix.render import Renderer, compass, format_altitude, logo_size_for, scroll_offset
from flightmatrix.selector import Selector, SelectorConfig
from flightmatrix.settings import Settings

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


def aircraft(icao: str, lat: float, alt: float = 30000, ground: bool = False) -> Aircraft:
    return Aircraft(icao24=icao, callsign="CS" + icao, latitude=lat, longitude=-112.0,
                    altitude_ft=alt, velocity_kt=400, heading_deg=90, vertical_rate_fpm=0,
                    on_ground=ground, origin_country="United States")


def airline_aircraft(icao: str, lat: float, callsign: str = "DAL123") -> Aircraft:
    # aircraft()'s own "CS" + icao callsign deliberately does not match
    # AIRLINE_CALLSIGN (no digit follows the letters) - this one does, for
    # exercising prefer_airlines.
    ac = aircraft(icao, lat)
    ac.callsign = callsign
    return ac


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.path = pathlib.Path(tempfile.mkdtemp()) / "plugin.fpp-FlightMatrix"

    def test_parses_fpp_format(self):
        # FPP writes Key = "value"; ReadSettingFromFile strips the quotes.
        self.path.write_text('Latitude = "41.089"\nFps = "25"\nAeroApiEnabled = "1"\n'
                             'AccentColor = "#FF8800"\n')
        cfg = Settings.load(self.path)
        self.assertAlmostEqual(cfg.float("Latitude"), 41.089)
        self.assertEqual(cfg.int("Fps"), 25)
        self.assertTrue(cfg.bool("AeroApiEnabled"))
        self.assertEqual(cfg.rgb("AccentColor"), (255, 136, 0))

    def test_defaults_fill_gaps(self):
        self.path.write_text('Latitude = "1.0"\n')
        cfg = Settings.load(self.path)
        self.assertEqual(cfg.str("OverlayModel"), "LED Panels")

    def test_blank_stays_blank(self):
        # An unset API key must not fall through to a default.
        self.path.write_text('AeroApiKey = ""\n')
        self.assertEqual(Settings.load(self.path).str("AeroApiKey"), "")

    def test_missing_file_is_all_defaults(self):
        cfg = Settings.load(self.path / "nope")
        self.assertEqual(cfg.str("IdleMode"), "blank")

    def test_bad_values_fall_back(self):
        self.path.write_text('Fps = "banana"\nAccentColor = "nonsense"\n')
        cfg = Settings.load(self.path)
        self.assertEqual(cfg.int("Fps", 20), 20)
        self.assertEqual(cfg.rgb("AccentColor", (1, 2, 3)), (1, 2, 3))

    def test_show_logo_defaults_on_and_can_be_turned_off(self):
        cfg = Settings.load(self.path / "nope")  # missing file - all defaults
        self.assertTrue(cfg.bool("ShowLogo", True))
        self.path.write_text('ShowLogo = "0"\n')
        self.assertFalse(Settings.load(self.path).bool("ShowLogo", True))


class TestUnits(unittest.TestCase):
    def setUp(self):
        self.path = pathlib.Path(tempfile.mkdtemp()) / "plugin.fpp-FlightMatrix"

    def radius(self, body: str) -> float:
        self.path.write_text(body)
        return Settings.load(self.path).radius_km()

    def test_miles_convert_to_km(self):
        self.assertAlmostEqual(self.radius('Units = "mi"\nRadius = "25"\n'), 40.23, places=2)

    def test_km_pass_through(self):
        self.assertAlmostEqual(self.radius('Units = "km"\nRadius = "40"\n'), 40.0)

    def test_legacy_radiuskm_is_honoured(self):
        # An install from before the units setting existed must keep its range.
        self.assertAlmostEqual(self.radius('RadiusKm = "60"\n'), 60.0)

    def test_new_radius_beats_legacy(self):
        self.assertAlmostEqual(
            self.radius('RadiusKm = "60"\nRadius = "10"\nUnits = "km"\n'), 10.0)

    def test_nonsense_radius_falls_back(self):
        self.assertAlmostEqual(self.radius('Units = "mi"\nRadius = "0"\n'), 40.0)
        self.assertAlmostEqual(self.radius('Units = "mi"\nRadius = "-5"\n'), 40.0)

    def test_units_default_to_miles(self):
        self.path.write_text("")
        self.assertEqual(Settings.load(self.path).units(), "mi")
        self.path.write_text('Units = "banana"\n')
        self.assertEqual(Settings.load(self.path).units(), "mi")
        self.path.write_text('Units = "km"\n')
        self.assertEqual(Settings.load(self.path).units(), "km")

    def test_configured_distinguishes_default_from_set(self):
        self.path.write_text('Radius = "12"\n')
        cfg = Settings.load(self.path)
        self.assertTrue(cfg.configured("Radius"))
        self.assertFalse(cfg.configured("Units"))

    def test_renderer_labels_the_unit(self):
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 40.2336, 90.0
        self.assertIn("25MI", Renderer(64, 32, units="mi")._stats(ac))
        self.assertIn("40KM", Renderer(64, 32, units="km")._stats(ac))


class TestGeocode(unittest.TestCase):
    def test_rejects_hostile_codes(self):
        for bad in ("", "../../etc", "a" * 40, "84075; rm -rf /", "<script>"):
            with self.assertRaises(GeocodeError):
                geocode.lookup(bad)

    def test_averages_multiple_places(self):
        # One postal code can cover several places; the midpoint represents them
        # better than whichever happens to be listed first.
        payload = {"post code": "84075", "country": "United States",
                   "places": [{"latitude": "41.00", "longitude": "-112.00",
                               "place name": "A", "state abbreviation": "UT"},
                              {"latitude": "41.20", "longitude": "-112.40",
                               "place name": "B", "state abbreviation": "UT"}]}

        class FakeResp:
            status_code = 200

            @staticmethod
            def json():
                return payload

        class FakeSession:
            def get(self, url, timeout=0):
                return FakeResp()

        place = geocode.lookup("84075", "us", session=FakeSession())
        self.assertAlmostEqual(place.latitude, 41.10, places=2)
        self.assertAlmostEqual(place.longitude, -112.20, places=2)
        self.assertEqual(place.label, "A, UT")

    def test_unknown_code_raises(self):
        class FakeResp:
            status_code = 404

        class FakeSession:
            def get(self, url, timeout=0):
                return FakeResp()

        with self.assertRaises(GeocodeError):
            geocode.lookup("00000", "us", session=FakeSession())


class TestOverlayOutput(unittest.TestCase):
    def test_model_info_retries_past_a_null(self):
        # FPP briefly returns JSON null at startup; model_info must ride that out
        # rather than crash on None.get().
        from flightmatrix.output import OverlayError, OverlayOutput

        class Resp:
            def __init__(self, payload):
                self._payload = payload
                self.status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return self._payload

        class FlakySession:
            def __init__(self, payloads):
                self._payloads = list(payloads)

            def get(self, url, timeout=0):
                return Resp(self._payloads.pop(0))

        out = OverlayOutput("LED Panels", session=FlakySession(
            [None, None, {"width": 64, "height": 32}]))
        info = out.model_info(retries=5, delay=0)
        self.assertEqual(info["width"], 64)

    def test_model_info_gives_up_cleanly(self):
        from flightmatrix.output import OverlayError, OverlayOutput

        class Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return None

        class DeadSession:
            def get(self, url, timeout=0):
                return Resp()

        out = OverlayOutput("LED Panels", session=DeadSession())
        with self.assertRaises(OverlayError):
            out.model_info(retries=3, delay=0)

    def test_model_name_is_url_encoded(self):
        from flightmatrix.output import OverlayOutput
        self.assertEqual(OverlayOutput("LED Panels").model_path, "LED%20Panels")


class TestGeometry(unittest.TestCase):
    def test_haversine(self):
        self.assertEqual(haversine_km(41.0, -112.0, 41.0, -112.0), 0.0)
        self.assertAlmostEqual(haversine_km(41.0, -112.0, 41.1, -112.0), 11.1, places=1)

    def test_bearing(self):
        self.assertAlmostEqual(bearing_deg(41.0, -112.0, 42.0, -112.0), 0.0, places=2)
        self.assertAlmostEqual(bearing_deg(41.0, -112.0, 40.0, -112.0), 180.0, places=2)
        # Initial great-circle bearing along a parallel is not exactly 90: the
        # rhumb line east and the great circle east diverge away from the equator.
        self.assertAlmostEqual(bearing_deg(41.0, -112.0, 41.0, -111.0), 89.67, places=1)
        self.assertAlmostEqual(bearing_deg(41.0, -112.0, 41.0, -113.0), 270.33, places=1)

    def test_bounding_box_contains_centre(self):
        lamin, lomin, lamax, lomax = bounding_box(41.089, -112.064, 40)
        self.assertLess(lamin, 41.089)
        self.assertGreater(lamax, 41.089)
        self.assertLess(lomin, -112.064)
        self.assertGreater(lomax, -112.064)

    def test_bounding_box_survives_the_pole(self):
        # cos(90) is 0; the clamp is what stops a division by zero here.
        lamin, lomin, lamax, lomax = bounding_box(90.0, 0.0, 40)
        self.assertGreater(lomax, lomin)


class TestStateVectorParsing(unittest.TestCase):
    def test_full_vector(self):
        state = ["a1b2c3", "DAL1234 ", "United States", 1, 2, -112.0, 41.0,
                 10363.0, False, 231.9, 95.0, -3.25, None, 10500.0, "1200", False, 0]
        ac = OpenSky._parse(state)
        self.assertEqual(ac.callsign, "DAL1234")
        self.assertAlmostEqual(ac.altitude_ft, 34000, delta=20)
        self.assertAlmostEqual(ac.velocity_kt, 450.8, delta=1)
        self.assertLess(ac.vertical_rate_fpm, -600)

    def test_null_position_is_dropped(self):
        self.assertIsNone(OpenSky._parse(["a", "b", "c", 1, 2, None, None, 0, False,
                                          0, 0, 0, None, 0, "", False, 0]))

    def test_null_baro_falls_back_to_geo_altitude(self):
        state = ["a1b2c3", "X", "US", 1, 2, -112.0, 41.0, None, False,
                 100.0, 0.0, 0.0, None, 3048.0, "", False, 0]
        self.assertAlmostEqual(OpenSky._parse(state).altitude_ft, 10000, delta=5)

    def test_truncated_vector_is_dropped(self):
        self.assertIsNone(OpenSky._parse(["a1b2c3", "X"]))


class TestBrightness(unittest.TestCase):
    def test_full_brightness_is_a_noop(self):
        from flightmatrix.output import OverlayOutput
        o = OverlayOutput("m", brightness=100)
        self.assertIsNone(o._bright_lut)

    def test_scaling_halves_values(self):
        from flightmatrix.output import OverlayOutput
        o = OverlayOutput("m", brightness=50)
        # translate maps each byte to i*50//100
        self.assertEqual(bytes([200, 100, 0]).translate(o._bright_lut), bytes([100, 50, 0]))

    def test_clamped_to_1_100(self):
        from flightmatrix.output import OverlayOutput
        self.assertEqual(OverlayOutput("m", brightness=0).brightness, 1)
        self.assertEqual(OverlayOutput("m", brightness=999).brightness, 100)

    def test_black_stays_black(self):
        from flightmatrix.output import OverlayOutput
        o = OverlayOutput("m", brightness=25)
        self.assertEqual(bytes([0, 0, 0]).translate(o._bright_lut), bytes([0, 0, 0]))


class TestActiveHours(unittest.TestCase):
    def setUp(self):
        self.path = pathlib.Path(tempfile.mkdtemp()) / "plugin.fpp-FlightMatrix"

    def cfg(self, start, end):
        self.path.write_text(f'ActiveStart = "{start}"\nActiveEnd = "{end}"\n')
        return Settings.load(self.path)

    def test_always_on_when_unset(self):
        self.path.write_text("")
        c = Settings.load(self.path)
        self.assertTrue(c.is_active(3 * 60))   # 03:00
        self.assertTrue(c.is_active(15 * 60))

    def test_same_day_window(self):
        c = self.cfg("07:00", "23:00")
        self.assertFalse(c.is_active(6 * 60 + 59))   # 06:59 before
        self.assertTrue(c.is_active(7 * 60))         # 07:00 start inclusive
        self.assertTrue(c.is_active(22 * 60 + 59))   # 22:59 inside
        self.assertFalse(c.is_active(23 * 60))       # 23:00 end exclusive
        self.assertFalse(c.is_active(2 * 60))        # 02:00 overnight off

    def test_overnight_window(self):
        c = self.cfg("22:00", "06:00")
        self.assertTrue(c.is_active(23 * 60))        # 23:00 inside
        self.assertTrue(c.is_active(1 * 60))         # 01:00 inside (wrapped)
        self.assertFalse(c.is_active(12 * 60))       # noon off
        self.assertTrue(c.is_active(22 * 60))        # start inclusive
        self.assertFalse(c.is_active(6 * 60))        # end exclusive

    def test_equal_start_end_is_always_on(self):
        c = self.cfg("09:00", "09:00")
        self.assertTrue(c.is_active(9 * 60))
        self.assertTrue(c.is_active(20 * 60))

    def test_bad_values_are_always_on(self):
        c = self.cfg("nonsense", "25:99")
        self.assertTrue(c.is_active(4 * 60))


class TestLifecycleSignals(unittest.TestCase):
    """stop() and request_refresh() are SIGTERM/SIGUSR1 handlers (see
    FlightMatrix.run()) - bound methods called with no way to construct a
    full FlightMatrix cheaply, so these poke at the two flags directly on a
    bypassed-__init__ instance rather than standing up the real daemon.

    Written after a refactor accidentally moved stop()'s self.running =
    False into request_refresh() instead - request_refresh ran fine and
    logged correctly, so the daemon exited silently on the very next loop
    check with no exception and nothing distinguishing it from a real Stop
    request anywhere in the log. Nothing else in this file would have
    caught that.
    """

    def _daemon(self) -> FlightMatrix:
        d = FlightMatrix.__new__(FlightMatrix)
        d.running = True
        d.refresh_requested = False
        return d

    def test_stop_sets_running_false(self):
        d = self._daemon()
        d.stop()
        self.assertFalse(d.running)

    def test_request_refresh_sets_the_flag_without_stopping(self):
        d = self._daemon()
        d.request_refresh()
        self.assertTrue(d.refresh_requested)
        self.assertTrue(d.running)


class TestResolveLocation(unittest.TestCase):
    def _cfg(self, use_fpp="1", lat="41.089", lon="-112.064"):
        path = pathlib.Path(tempfile.mkdtemp()) / "plugin.fpp-FlightMatrix"
        path.write_text(f'UseFppLocation = "{use_fpp}"\nLatitude = "{lat}"\nLongitude = "{lon}"\n')
        return Settings.load(path)

    def test_uses_fpp_location_by_default(self):
        class Resp:
            def __init__(self, value):
                self._value = value

            def json(self):
                return {"value": self._value}

        class FakeSession:
            def get(self, url, timeout=0):
                return Resp("38.938524" if url.endswith("/Latitude") else "-104.600945")

        lat, lon = resolve_location(self._cfg(), FakeSession())
        self.assertAlmostEqual(lat, 38.938524)
        self.assertAlmostEqual(lon, -104.600945)

    def test_falls_back_when_fpp_location_request_fails(self):
        class FailingSession:
            def get(self, url, timeout=0):
                raise requests.RequestException("boom")

        lat, lon = resolve_location(self._cfg(), FailingSession())
        self.assertAlmostEqual(lat, 41.089)
        self.assertAlmostEqual(lon, -112.064)

    def test_falls_back_on_a_malformed_value(self):
        class Resp:
            def json(self):
                return {"value": "not-a-number"}

        class FakeSession:
            def get(self, url, timeout=0):
                return Resp()

        lat, lon = resolve_location(self._cfg(), FakeSession())
        self.assertAlmostEqual(lat, 41.089)
        self.assertAlmostEqual(lon, -112.064)

    def test_manual_location_used_when_disabled(self):
        class ExplodingSession:
            def get(self, url, timeout=0):
                raise AssertionError("should never be called when UseFppLocation is off")

        lat, lon = resolve_location(self._cfg(use_fpp="0", lat="10.0", lon="20.0"),
                                    ExplodingSession())
        self.assertAlmostEqual(lat, 10.0)
        self.assertAlmostEqual(lon, 20.0)


class TestRateLimit(unittest.TestCase):
    def _sky(self, resp):
        class FakeSession:
            def get(self, url, params=None, headers=None, timeout=0):
                return resp
        auth = type("A", (), {"anonymous": True, "headers": lambda self: {},
                              "invalidate": lambda self: None})()
        return OpenSky(auth, 41.0, -112.0, 40, session=FakeSession())

    def test_429_raises_with_retry_after(self):
        resp = type("R", (), {"status_code": 429,
                              "headers": {"X-Rate-Limit-Retry-After-Seconds": "14489"},
                              "json": lambda self: {}, "raise_for_status": lambda self: None})()
        with self.assertRaises(OpenSkyRateLimited) as ctx:
            self._sky(resp).fetch()
        self.assertEqual(ctx.exception.retry_after, 14489)

    def test_429_defaults_when_header_missing(self):
        resp = type("R", (), {"status_code": 429, "headers": {},
                              "json": lambda self: {}, "raise_for_status": lambda self: None})()
        with self.assertRaises(OpenSkyRateLimited) as ctx:
            self._sky(resp).fetch()
        self.assertEqual(ctx.exception.retry_after, 60)


class TestSelector(unittest.TestCase):
    def setUp(self):
        self.sel = Selector(SelectorConfig(41.0, -112.0, 40, 500, 45000))
        self.t = 1000.0

    def test_picks_the_nearest(self):
        got = self.sel.update([aircraft("aaa", 41.2), aircraft("bbb", 41.05)], now=self.t)
        self.assertEqual(got.icao24, "bbb")

    def test_marginally_closer_does_not_steal_the_display(self):
        self.sel.update([aircraft("aaa", 41.1)], now=self.t)
        got = self.sel.update([aircraft("aaa", 41.1), aircraft("bbb", 41.09)], now=self.t + 15)
        self.assertEqual(got.icao24, "aaa")

    def test_decisively_closer_takes_over(self):
        self.sel.update([aircraft("aaa", 41.1)], now=self.t)
        got = self.sel.update([aircraft("aaa", 41.3), aircraft("bbb", 41.005)], now=self.t + 15)
        self.assertEqual(got.icao24, "bbb")

    def test_ground_traffic_is_ignored(self):
        self.assertIsNone(self.sel.update([aircraft("ggg", 41.01, ground=True)], now=self.t))

    def test_altitude_band_is_enforced(self):
        self.assertIsNone(self.sel.update([aircraft("hhh", 41.01, alt=60000)], now=self.t))
        self.assertIsNone(self.sel.update([aircraft("iii", 41.01, alt=100)], now=self.t))

    def test_radius_is_enforced(self):
        self.assertIsNone(self.sel.update([aircraft("jjj", 43.0)], now=self.t))

    def test_held_through_a_gap_then_dropped(self):
        self.sel.update([aircraft("aaa", 41.1)], now=self.t)
        # A single missed poll must not blank the display.
        self.assertIsNotNone(self.sel.update([], now=self.t + 15))
        self.assertIsNone(self.sel.update([], now=self.t + 200))

    def test_prefer_airlines_off_by_default_lets_a_closer_ga_aircraft_win(self):
        # Explicit regression check: without prefer_airlines on, a closer GA
        # aircraft beats a farther airline flight like any other pair would.
        got = self.sel.update([aircraft("ggg", 41.02), airline_aircraft("aaa", 41.2)], now=self.t)
        self.assertEqual(got.icao24, "ggg")


class TestSelectorPreferAirlines(unittest.TestCase):
    def setUp(self):
        self.sel = Selector(SelectorConfig(41.0, -112.0, 40, 500, 45000, prefer_airlines=True))
        self.t = 1000.0

    def test_initial_pick_prefers_a_farther_airline_over_a_closer_ga(self):
        got = self.sel.update([aircraft("ggg", 41.02), airline_aircraft("aaa", 41.2)], now=self.t)
        self.assertEqual(got.icao24, "aaa")

    def test_airline_displaces_a_tracked_ga_aircraft_regardless_of_distance(self):
        self.sel.update([aircraft("ggg", 41.02)], now=self.t)
        got = self.sel.update([aircraft("ggg", 41.02), airline_aircraft("aaa", 41.3)], now=self.t + 15)
        self.assertEqual(got.icao24, "aaa")

    def test_ga_never_displaces_a_tracked_airline_aircraft(self):
        self.sel.update([airline_aircraft("aaa", 41.2)], now=self.t)
        got = self.sel.update([airline_aircraft("aaa", 41.2), aircraft("ggg", 41.005)], now=self.t + 15)
        self.assertEqual(got.icao24, "aaa")

    def test_falls_back_to_ga_when_nothing_commercial_is_in_range(self):
        got = self.sel.update([aircraft("ggg", 41.02)], now=self.t)
        self.assertEqual(got.icao24, "ggg")

    def test_a_decisively_closer_airline_still_takes_over_from_another_airline(self):
        self.sel.update([airline_aircraft("aaa", 41.1, "DAL123")], now=self.t)
        got = self.sel.update([airline_aircraft("aaa", 41.3, "DAL123"),
                               airline_aircraft("bbb", 41.005, "SKW456")], now=self.t + 15)
        self.assertEqual(got.icao24, "bbb")

    def test_a_marginally_closer_airline_does_not_steal_the_display(self):
        self.sel.update([airline_aircraft("aaa", 41.1, "DAL123")], now=self.t)
        got = self.sel.update([airline_aircraft("aaa", 41.1, "DAL123"),
                               airline_aircraft("bbb", 41.09, "SKW456")], now=self.t + 15)
        self.assertEqual(got.icao24, "aaa")


class TestAeroAPI(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def test_no_key_means_disabled(self):
        self.assertFalse(AeroAPI("", self.dir, enabled=True).enabled)

    def test_cache_hit_works_while_disabled(self):
        api = AeroAPI("key", self.dir, enabled=False)
        api._write_cache(FlightInfo("UAL99", "UA", "B739", "DEN", "SFO", found=True))
        self.assertEqual(api.lookup("UAL99").origin, "DEN")

    def test_lookup_is_case_insensitive(self):
        api = AeroAPI("key", self.dir, enabled=False)
        api._write_cache(FlightInfo("UAL99", "UA", "B739", "DEN", "SFO", found=True))
        self.assertEqual(api.lookup("ual99").destination, "SFO")

    def test_hostile_callsign_cannot_escape_the_cache_dir(self):
        api = AeroAPI("key", self.dir, enabled=False)
        self.assertEqual(api._cache_path("../../etc/passwd").parent, self.dir)

    def test_daily_cap_counting(self):
        api = AeroAPI("key", self.dir, daily_cap=2, enabled=True)
        self.assertEqual(api.queries_today(), 0)
        api._bump_counter()
        api._bump_counter()
        self.assertEqual(api.queries_today(), 2)

    def test_cache_evicts_oldest_over_max(self):
        import os
        api = AeroAPI("key", self.dir, enabled=False, max_entries=3)
        # Write 5 entries with increasing mtimes so "oldest" is well defined.
        for i in range(5):
            api._write_cache(FlightInfo(f"CS{i}", "AA", "B738", "DEN", "SFO", found=True))
            os.utime(api._cache_path(f"CS{i}"), (1000 + i, 1000 + i))
            api._evict_if_needed()
        remaining = {p.stem for p in self.dir.glob("*.json") if p.name != "query-count.json"}
        self.assertEqual(len(remaining), 3)
        # The three newest survive; the two oldest are gone.
        self.assertEqual(remaining, {"CS2", "CS3", "CS4"})

    def test_cache_unbounded_when_max_is_zero(self):
        api = AeroAPI("key", self.dir, enabled=False, max_entries=0)
        for i in range(20):
            api._write_cache(FlightInfo(f"CS{i}", found=True))
        n = len([p for p in self.dir.glob("*.json") if p.name != "query-count.json"])
        self.assertEqual(n, 20)

    def test_parse_prefers_iata_codes(self):
        info = AeroAPI._parse("DAL1234", {
            "operator_iata": "DL", "aircraft_type": "B738",
            "origin": {"code": "KSLC", "code_iata": "SLC", "city": "Salt Lake City"},
            "destination": {"code": "KATL", "code_iata": "ATL", "city": "Atlanta"}})
        self.assertEqual((info.origin, info.destination), ("SLC", "ATL"))
        self.assertTrue(info.found)

    def test_parse_survives_a_missing_route(self):
        info = AeroAPI._parse("N12345", {"aircraft_type": "C172"})
        self.assertEqual(info.origin, "")
        self.assertTrue(info.found)


@unittest.skipUnless(HAVE_PIL, "Pillow not installed")
class TestLogos(unittest.TestCase):
    def setUp(self):
        # The in-memory cache is module-level and would otherwise leak
        # results (and fake-session expectations) between test methods.
        logos_module._cache.clear()
        self.cache_dir = pathlib.Path(tempfile.mkdtemp())

    @staticmethod
    def _sample_png(fill=(200, 16, 46, 255)) -> bytes:
        # A small solid-color mark padded with transparency on all sides -
        # stands in for a real logo's padded-square source art (see
        # logos._to_rgb's cropping).
        im = Image.new("RGBA", (20, 20), (0, 0, 0, 0))
        for y in range(6):
            for x in range(6):
                im.putpixel((x + 2, y + 2), fill)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    @staticmethod
    def _resp(status_code=200, content=b""):
        class Resp:
            def raise_for_status(self):
                if status_code >= 400 and status_code != 404:
                    raise requests.HTTPError(str(status_code))
        Resp.status_code = status_code
        Resp.content = content
        return Resp()

    def test_downloads_crops_and_resizes(self):
        png = self._sample_png()

        class FakeSession:
            def get(self, url, timeout=0):
                return TestLogos._resp(200, png)

        rgb = logo_for_operator("ABC", self.cache_dir, FakeSession())
        self.assertIsNotNone(rgb)
        self.assertEqual(len(rgb), LOGO_SIZE * LOGO_SIZE * 3)
        # The mark survived the crop-and-resize - some pixel is not just the
        # black background it was composited onto.
        pixels = [tuple(rgb[i:i + 3]) for i in range(0, len(rgb), 3)]
        self.assertTrue(any(p != (0, 0, 0) for p in pixels))
        # Cached to disk raw, exactly as downloaded - not the processed form.
        self.assertEqual((self.cache_dir / "ABC.png").read_bytes(), png)

    def test_uses_the_disk_cache_without_a_new_request(self):
        (self.cache_dir / "DEF.png").write_bytes(self._sample_png())

        class ExplodingSession:
            def get(self, url, timeout=0):
                raise AssertionError("should not hit the network - already cached on disk")

        rgb = logo_for_operator("DEF", self.cache_dir, ExplodingSession())
        self.assertIsNotNone(rgb)
        self.assertEqual(len(rgb), LOGO_SIZE * LOGO_SIZE * 3)

    def test_in_memory_cache_avoids_a_second_disk_or_network_hit(self):
        png = self._sample_png()

        class CountingSession:
            def __init__(self):
                self.calls = 0

            def get(self, url, timeout=0):
                self.calls += 1
                return TestLogos._resp(200, png)

        session = CountingSession()
        first = logo_for_operator("GHI", self.cache_dir, session)
        self.assertEqual(session.calls, 1)

        # Remove the disk cache too, so a second real lookup would have no
        # choice but to hit the network again if the in-memory cache did
        # not short-circuit it first.
        (self.cache_dir / "GHI.png").unlink()
        second = logo_for_operator("GHI", self.cache_dir, session)
        self.assertEqual(session.calls, 1)
        self.assertEqual(first, second)

    def test_caches_a_confirmed_404_and_does_not_retry(self):
        class CountingSession:
            def __init__(self):
                self.calls = 0

            def get(self, url, timeout=0):
                self.calls += 1
                return TestLogos._resp(404)

        session = CountingSession()
        self.assertTrue(is_default_logo(logo_for_operator("ZZZ", self.cache_dir, session), LOGO_SIZE))
        self.assertTrue((self.cache_dir / "ZZZ.missing").exists())
        self.assertTrue(is_default_logo(logo_for_operator("ZZZ", self.cache_dir, session), LOGO_SIZE))
        self.assertEqual(session.calls, 1)  # second call served from memory

    def test_missing_marker_on_disk_is_honoured_with_a_cold_memory_cache(self):
        (self.cache_dir / "JKL.missing").touch()

        class ExplodingSession:
            def get(self, url, timeout=0):
                raise AssertionError("should not hit the network - already confirmed missing")

        rgb = logo_for_operator("JKL", self.cache_dir, ExplodingSession())
        self.assertTrue(is_default_logo(rgb, LOGO_SIZE))

    def test_transient_failure_is_not_cached_and_can_be_retried(self):
        png = self._sample_png()

        class FlakySession:
            def __init__(self):
                self.calls = 0

            def get(self, url, timeout=0):
                self.calls += 1
                if self.calls == 1:
                    raise requests.RequestException("boom")
                return TestLogos._resp(200, png)

        session = FlakySession()
        # A transient failure still shows the default mark rather than
        # nothing, but is not cached negatively.
        first = logo_for_operator("MNO", self.cache_dir, session)
        self.assertTrue(is_default_logo(first, LOGO_SIZE))
        self.assertEqual(session.calls, 1)
        # Not cached negatively - a later sighting of the same operator
        # retries instead of being stuck on the default because of one bad
        # poll, and gets the real art this time.
        rgb = logo_for_operator("MNO", self.cache_dir, session)
        self.assertIsNotNone(rgb)
        self.assertFalse(is_default_logo(rgb, LOGO_SIZE))
        self.assertEqual(session.calls, 2)

    def test_corrupt_download_falls_back_to_default_logo(self):
        # A 200 response that is not actually a decodable image (a
        # truncated/corrupt download, a source repo serving an HTML error
        # page with a 200, etc.) - _to_rgb returns None, same "no real art"
        # outcome as a confirmed-missing operator.
        class FakeSession:
            def get(self, url, timeout=0):
                return TestLogos._resp(200, b"not a real image")

        rgb = logo_for_operator("BAD", self.cache_dir, FakeSession())
        self.assertTrue(is_default_logo(rgb, LOGO_SIZE))

    def test_missing_pillow_falls_back_to_default_logo(self):
        # Simulates Pillow genuinely not being installed (sys.modules["PIL"]
        # = None makes `from PIL import Image` raise ImportError, same as a
        # real absent package) - the default mark must still work, since it
        # ships as pre-rendered flat RGB rather than something _to_rgb has
        # to decode.
        png = self._sample_png()

        class FakeSession:
            def get(self, url, timeout=0):
                return TestLogos._resp(200, png)

        with mock.patch.dict(sys.modules, {"PIL": None}):
            rgb = logo_for_operator("NOP", self.cache_dir, FakeSession())
        self.assertTrue(is_default_logo(rgb, LOGO_SIZE))

    def test_default_logo_asset_loads_at_both_sizes_without_pil_or_network(self):
        # The bundled default is pre-rendered flat RGB, not a PNG Pillow has
        # to decode - it must work even when this test class's Pillow guard
        # would otherwise skip (exercised directly here, not through
        # logo_for_operator, so no network stub is even needed).
        from flightmatrix.logos import _default_logo
        small = _default_logo(LOGO_SIZE)
        big = _default_logo(BIG_LOGO_SIZE)
        self.assertEqual(len(small), LOGO_SIZE * LOGO_SIZE * 3)
        self.assertEqual(len(big), BIG_LOGO_SIZE * BIG_LOGO_SIZE * 3)
        # Not just a blank/black buffer - the silhouette actually survived.
        self.assertTrue(any(b for b in small))
        self.assertTrue(any(b for b in big))

    def test_big_size_shares_the_raw_download_but_not_the_resized_cache(self):
        png = self._sample_png()

        class CountingSession:
            def __init__(self):
                self.calls = 0

            def get(self, url, timeout=0):
                self.calls += 1
                return TestLogos._resp(200, png)

        session = CountingSession()
        small = logo_for_operator("PQR", self.cache_dir, session, size=LOGO_SIZE)
        big = logo_for_operator("PQR", self.cache_dir, session, size=BIG_LOGO_SIZE)
        # One raw download regardless of how many sizes are requested - the
        # second call reuses the cached raw PNG, it doesn't refetch it.
        self.assertEqual(session.calls, 1)
        self.assertEqual(len(small), LOGO_SIZE * LOGO_SIZE * 3)
        self.assertEqual(len(big), BIG_LOGO_SIZE * BIG_LOGO_SIZE * 3)


class TestFonts(unittest.TestCase):
    def test_glyph_rows_are_rectangular(self):
        for name, table, height in (("4x5", FONT_4X5, 5), ("5x7", FONT_5X7, 7)):
            for char, rows in table.items():
                self.assertEqual(len(rows), height, f"{name} {char!r} row count")
                widths = {len(r) for r in rows}
                self.assertEqual(len(widths), 1, f"{name} {char!r} ragged rows")

    def test_m_n_w_are_distinct(self):
        # The whole reason the detail font is 4x5 with variable width. If these
        # ever collapse again, FLIGHTMATRIX renders as FLIGHTMALL.
        for table in (FONT_4X5, FONT_5X7):
            shapes = {c: table[c] for c in "MNWUV"}
            self.assertEqual(len(set(shapes.values())), len(shapes))

    def test_variable_width_measurement(self):
        # W is wider than N, so the same character count is not the same width.
        self.assertGreater(FONT_SMALL.text_width("WW"), FONT_SMALL.text_width("NN"))
        self.assertLess(FONT_SMALL.text_width(".."), FONT_SMALL.text_width("NN"))

    def test_unmapped_character_renders_blank(self):
        self.assertEqual(FONT_SMALL.glyph("é"), FONT_4X5[" "])

    def test_a_full_detail_line_fits_64px(self):
        for line in ("SLC > ATL", "B738 FL340 -", "12KM 451KT"):
            self.assertLessEqual(FONT_SMALL.text_width(line), 64, line)


class TestFormatting(unittest.TestCase):
    def test_altitude(self):
        self.assertEqual(format_altitude(34000), "FL340")
        self.assertEqual(format_altitude(8237), "8200FT")

    def test_compass_wraps(self):
        self.assertEqual(compass(0), "N")
        self.assertEqual(compass(359), "N")
        self.assertEqual(compass(95), "E")
        self.assertEqual(compass(315), "NW")

    def test_scroll_holds_then_moves(self):
        long = "A VERY LONG STRING INDEED THAT CANNOT FIT"
        self.assertEqual(scroll_offset("SHORT", FONT_SMALL, 64, 0), 0)
        self.assertEqual(scroll_offset(long, FONT_SMALL, 64, 0), 0)  # opening pause
        self.assertGreater(scroll_offset(long, FONT_SMALL, 64, 3), 0)


class TestRenderer(unittest.TestCase):
    def test_frame_is_the_right_size(self):
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 12.0, 118.0
        frame = r.render_flight(ac, FlightInfo("CSaaa"), now=0.0)
        self.assertEqual(len(frame), 64 * 32 * 3)

    def test_frames_are_not_blank(self):
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 12.0, 118.0
        self.assertTrue(any(r.render_flight(ac, FlightInfo("CSaaa"), now=0.0)))
        self.assertTrue(any(r.render_test_pattern()))
        self.assertTrue(any(r.render_idle("clock", now=1770000000)))

    def test_blank_idle_really_is_blank(self):
        self.assertFalse(any(Renderer(64, 32).render_idle("blank", now=0.0)))

    def test_odd_panel_sizes_do_not_crash(self):
        for w, h in ((32, 16), (128, 32), (64, 64), (16, 8)):
            r = Renderer(w, h)
            ac = aircraft("aaa", 41.1)
            ac.distance_km, ac.bearing_deg = 5.0, 200.0
            self.assertEqual(len(r.render_flight(ac, FlightInfo("CSaaa"), now=2.0)), w * h * 3)

    def test_logo_composites_into_the_top_right_box(self):
        # A short route (fits comfortably within the corner mark's budget,
        # unlike the "UNITED STATES" fallback - see the suppression tests
        # below) so the mark actually has room to draw.
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        info = FlightInfo("CSaaa", origin="SLC", destination="ATL", found=True)
        color = (200, 16, 46)
        logo = bytes(color) * (LOGO_SIZE * LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        pixels = {(x, y) for y in range(LOGO_SIZE) for x in range(64 - LOGO_SIZE, 64)
                 if tuple(frame[(y * 64 + x) * 3:(y * 64 + x) * 3 + 3]) == color}
        self.assertTrue(pixels)

    def test_logo_never_appears_outside_its_box(self):
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        info = FlightInfo("CSaaa", origin="SLC", destination="ATL", found=True)
        color = (200, 16, 46)
        logo = bytes(color) * (LOGO_SIZE * LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        found_any = False
        for y in range(32):
            for x in range(64):
                i = (y * 64 + x) * 3
                if tuple(frame[i:i + 3]) == color:
                    found_any = True
                    self.assertGreaterEqual(x, 64 - LOGO_SIZE)
                    self.assertLess(y, LOGO_SIZE)
        self.assertTrue(found_any)  # otherwise the box checks above never ran

    def test_corner_logo_suppressed_when_it_would_force_an_avoidable_scroll(self):
        # "UNITED STATES" (64px) fits the full 64px buffer but not the 50px
        # left after reserving the corner box - narrowing for the mark would
        # make an otherwise-still route scroll just to make room for a
        # decoration. The mark should be skipped and the row left at full
        # width instead.
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.origin_country = "United States"
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        info = FlightInfo("CSaaa", found=False)
        route = r._route(ac, info)
        self.assertLessEqual(FONT_SMALL.text_width(route), r.width)
        self.assertGreater(FONT_SMALL.text_width(route), r.width - LOGO_SIZE)

        color = (200, 16, 46)
        logo = bytes(color) * (LOGO_SIZE * LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        self.assertNotIn(color, {tuple(frame[i:i + 3]) for i in range(0, len(frame), 3)})
        # And the route row does not scroll at now=0 (its opening pause) -
        # it got the full width back, which is enough to hold it still.
        self.assertEqual(scroll_offset(route, FONT_SMALL, r.width, 0.0), 0)

    def test_corner_logo_still_shows_when_the_row_would_scroll_anyway(self):
        # A route long enough to need scrolling even at the full 64px buffer
        # is unaffected either way, so the mark still draws.
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.origin_country = "A REALLY VERY LONG COUNTRY NAME INDEED"
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        info = FlightInfo("CSaaa", found=False)
        route = r._route(ac, info)
        self.assertGreater(FONT_SMALL.text_width(route), r.width)

        color = (200, 16, 46)
        logo = bytes(color) * (LOGO_SIZE * LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        self.assertIn(color, {tuple(frame[i:i + 3]) for i in range(0, len(frame), 3)})

    def test_no_logo_given_does_not_crash(self):
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        frame = r.render_flight(ac, FlightInfo("CSaaa"), now=0.0, logo=None)
        self.assertEqual(len(frame), 64 * 32 * 3)

    def test_logo_skipped_on_a_panel_smaller_than_logo_size(self):
        # An 8x8 buffer is smaller than LOGO_SIZE in both axes, so there is
        # no room for it regardless of the exact current value.
        r = Renderer(8, 8)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        color = (200, 16, 46)
        logo = bytes(color) * (LOGO_SIZE * LOGO_SIZE)
        frame = r.render_flight(ac, FlightInfo("CSaaa"), now=0.0, logo=logo)
        pixels = {tuple(frame[i:i + 3]) for i in range(0, len(frame), 3)}
        self.assertNotIn(color, pixels)

    def test_show_logo_false_reserves_no_room_even_on_a_wide_panel(self):
        # A 96-wide panel would normally get a side logo column (see
        # logo_size_for) - show_logo=False overrides that regardless of
        # geometry, same as if the panel were too small for any mark.
        r = Renderer(96, 32, show_logo=False)
        self.assertEqual(r.logo_size, 0)
        self.assertFalse(r._side_logo)
        self.assertEqual(r.text_width, 96)

    def test_show_logo_false_never_draws_even_when_art_is_given(self):
        r = Renderer(96, 32, show_logo=False)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        color = (200, 16, 46)
        logo = bytes(color) * (BIG_LOGO_SIZE * BIG_LOGO_SIZE)
        frame = r.render_flight(ac, FlightInfo("CSaaa"), now=0.0, logo=logo)
        pixels = {tuple(frame[i:i + 3]) for i in range(0, len(frame), 3)}
        self.assertNotIn(color, pixels)

    def test_headline_uses_icao_callsign_prefix(self):
        # SKW3291 -> "SKW 3291", matching flight trackers and the ADS-B callsign,
        # not AeroAPI's IATA "OO 3291".
        r = Renderer(64, 32)
        skw = aircraft("abc", 41.1)
        skw.callsign = "SKW3291"
        skw.distance_km, skw.bearing_deg = 5.0, 90.0
        self.assertEqual(r._headline(skw, FlightInfo("SKW3291", airline="OO", found=True)),
                         "SKW 3291")

    def test_headline_leaves_ga_tail_numbers_whole(self):
        r = Renderer(64, 32)
        ga = aircraft("abc", 41.1)
        ga.callsign = "N355TH"
        self.assertEqual(r._headline(ga, FlightInfo("N355TH")), "N355TH")

    def test_bold_clock_is_heavier_than_plain(self):
        r = Renderer(64, 32)
        plain = r.render_idle("clock", now=1770000000)
        plain_lit = sum(1 for b in plain if b)
        # Re-render (canvas is reused) and count the bold version by drawing it.
        from flightmatrix.render import Canvas
        from flightmatrix.font import FONT_LARGE
        c1 = Canvas(64, 32); c1.text(0, 0, "16:32", FONT_LARGE, (255, 255, 255))
        c2 = Canvas(64, 32); c2.text(0, 0, "16:32", FONT_LARGE, (255, 255, 255), bold=True)
        self.assertGreater(sum(1 for b in c2.buf if b), sum(1 for b in c1.buf if b))
        self.assertTrue(plain_lit > 0)

    def test_bold_text_is_wider(self):
        from flightmatrix.font import FONT_LARGE
        self.assertGreater(FONT_LARGE.text_width("16:32", bold=True),
                           FONT_LARGE.text_width("16:32"))

    def test_clock_formats_render(self):
        # 1770000000 = 2026-02-01 ~19:20 local depending on TZ; both modes should
        # produce a non-blank frame without error.
        self.assertTrue(any(Renderer(64, 32, clock_24=True).render_idle("clock", now=1770000000)))
        self.assertTrue(any(Renderer(64, 32, clock_24=False).render_idle("clock", now=1770000000)))

    def test_12h_and_24h_differ(self):
        import time as _t
        # Pick an afternoon UTC time and only assert the frames differ when the
        # local hour is >= 13 (so 24h "HH" differs from 12h "H"). Guard on TZ.
        now = 1770000000.0
        h = _t.localtime(now).tm_hour
        f24 = Renderer(64, 32, clock_24=True).render_idle("clock", now=now)
        f12 = Renderer(64, 32, clock_24=False).render_idle("clock", now=now)
        if h == 0 or h >= 13:  # 12h form visibly differs (leading digit / AM-PM)
            self.assertNotEqual(f24, f12)

    def test_off_hours_and_limit_labels_render(self):
        r = Renderer(64, 32)
        self.assertTrue(any(r.render_idle("clock", now=1770000000, label="OFF HOURS")))
        self.assertTrue(any(r.render_idle("clock", now=1770000000, label="OPENSKY LIMIT")))

    def test_png_dump_has_a_png_header(self):
        r = Renderer(64, 32)
        r.render_test_pattern()
        self.assertTrue(r.canvas.to_png().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_logo_size_for_picks_the_biggest_mark_that_fits(self):
        self.assertEqual(logo_size_for(96, 32), BIG_LOGO_SIZE)  # 64 text + 32 logo, exactly
        self.assertEqual(logo_size_for(95, 32), LOGO_SIZE)  # one short of a side column
        self.assertEqual(logo_size_for(96, 31), LOGO_SIZE)  # side column needs height too
        self.assertEqual(logo_size_for(64, 32), LOGO_SIZE)
        self.assertEqual(logo_size_for(13, 13), 0)

    def test_wide_panel_reserves_a_side_logo_column_and_stretches_text(self):
        r = Renderer(96, 32)
        self.assertEqual(r.logo_size, BIG_LOGO_SIZE)
        self.assertEqual(r.text_width, 96 - BIG_LOGO_SIZE)

    def test_narrow_panel_keeps_the_full_width_as_text(self):
        r = Renderer(64, 32)
        self.assertEqual(r.logo_size, LOGO_SIZE)
        self.assertEqual(r.text_width, 64)

    def test_side_logo_flush_against_the_column_when_text_fills_it(self):
        # "UNITED STATES" (this scenario's route fallback, since aircraft()'s
        # default FlightInfo has no origin/destination) happens to render at
        # exactly text_width (64px) in FONT_SMALL, so there is no slack to
        # center into and the mark sits flush - see the general centering
        # test below for the case with room to spare.
        w, h = 96, 32
        r = Renderer(w, h)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        color = (200, 16, 46)
        logo = bytes(color) * (BIG_LOGO_SIZE * BIG_LOGO_SIZE)
        frame = r.render_flight(ac, FlightInfo("CSaaa"), now=0.0, logo=logo)
        x0, y0 = w - BIG_LOGO_SIZE, (h - BIG_LOGO_SIZE) // 2
        pixels = {(x, y) for y in range(h) for x in range(w)
                 if tuple(frame[(y * w + x) * 3:(y * w + x) * 3 + 3]) == color}
        self.assertTrue(pixels)
        for x, y in pixels:
            self.assertGreaterEqual(x, x0)
            self.assertGreaterEqual(y, y0)
            self.assertLess(y, y0 + BIG_LOGO_SIZE)

    def test_side_logo_centers_in_the_gap_when_text_is_short(self):
        # Short strings on every row leave real slack between where the text
        # actually ends and the end of the buffer - the mark should center
        # in that gap rather than sit flush against the text_width column.
        w, h = 96, 32
        r = Renderer(w, h)
        ac = aircraft("aaa", 41.1)
        ac.callsign = "N1"  # too short to match the airline callsign pattern
        ac.origin_country = "US"
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        info = FlightInfo("N1", found=False)
        widest = max(FONT_LARGE.text_width(r._headline(ac, info)),
                    FONT_SMALL.text_width(r._route(ac, info)),
                    FONT_SMALL.text_width(r._detail(ac, info)),
                    FONT_SMALL.text_width(r._stats(ac)))
        text_end = min(widest, r.text_width)
        gap = w - text_end
        self.assertGreater(gap, BIG_LOGO_SIZE)  # there is real slack to center into
        expected_x = text_end + (gap - BIG_LOGO_SIZE) // 2

        color = (200, 16, 46)
        logo = bytes(color) * (BIG_LOGO_SIZE * BIG_LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        y = h // 2  # a row through the middle of the mark
        xs = [x for x in range(w)
             if tuple(frame[(y * w + x) * 3:(y * w + x) * 3 + 3]) == color]
        self.assertEqual(min(xs), expected_x)
        self.assertEqual(max(xs), expected_x + BIG_LOGO_SIZE - 1)

    def test_side_logo_replaces_the_corner_logo_not_both(self):
        r = Renderer(96, 32)
        ac = aircraft("aaa", 41.1)
        ac.distance_km, ac.bearing_deg = 5.0, 200.0
        color = (200, 16, 46)
        logo = bytes(color) * (BIG_LOGO_SIZE * BIG_LOGO_SIZE)
        frame = r.render_flight(ac, FlightInfo("CSaaa"), now=0.0, logo=logo)
        # No pixel of that color sits in the old top-right corner box - the
        # side column is the only place a wide panel's mark shows up.
        for y in range(LOGO_SIZE):
            for x in range(64 - LOGO_SIZE, 64):
                i = (y * 96 + x) * 3
                self.assertNotEqual(tuple(frame[i:i + 3]), color)

    def _bar_filled_pixels(self, r: Renderer, frame: bytes) -> int:
        y = r.height - 2
        return sum(1 for x in range(r.width)
                   if tuple(frame[(y * r.width + x) * 3:(y * r.width + x) * 3 + 3]) == r.theme.accent)

    def test_proximity_bar_length_matches_the_widest_text_row_with_a_side_logo(self):
        # Dynamic capping only matters with an actual side logo showing - it
        # is the only mark that can ever reach these bottom rows (see
        # _proximity_bar), so this needs a wide panel with real logo bytes,
        # not just short text on any panel.
        # distance_km=0 puts fraction at exactly 1.0, so the filled length is
        # the bar's full (capped) length, not some fraction of it.
        r = Renderer(96, 32, units="mi")
        ac = aircraft("aaa", 41.1)
        ac.callsign = "DAL123"
        ac.distance_km, ac.bearing_deg = 0.0, 90.0
        info = FlightInfo("DAL123", origin="SLC", destination="ATL", found=True,
                          aircraft_type="B738")
        headline, route = r._headline(ac, info), r._route(ac, info)
        detail, stats = r._detail(ac, info), r._stats(ac)
        expected = min(max(FONT_LARGE.text_width(headline), FONT_SMALL.text_width(route),
                           FONT_SMALL.text_width(detail), FONT_SMALL.text_width(stats)), r.width)
        self.assertLess(expected, r.width)  # this scenario's text is short - a real cap, not a no-op
        logo = bytes((10, 20, 30)) * (BIG_LOGO_SIZE * BIG_LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        self.assertEqual(self._bar_filled_pixels(r, frame), expected)

    def test_proximity_bar_is_full_width_with_a_corner_logo_even_if_text_is_short(self):
        # The corner mark only ever occupies the top LOGO_SIZE rows, nowhere
        # near the bar at the bottom, so there is nothing to leave room for
        # here even though it renders and the text is short.
        r = Renderer(64, 32, units="mi")
        ac = aircraft("aaa", 41.1)
        ac.callsign = "DAL123"
        ac.distance_km, ac.bearing_deg = 0.0, 90.0
        info = FlightInfo("DAL123", origin="SLC", destination="ATL", found=True,
                          aircraft_type="B738")
        logo = bytes((10, 20, 30)) * (LOGO_SIZE * LOGO_SIZE)
        frame = r.render_flight(ac, info, now=0.0, logo=logo)
        self.assertEqual(self._bar_filled_pixels(r, frame), r.width)

    def test_proximity_bar_is_full_width_with_no_logo_at_all(self):
        r = Renderer(64, 32, units="mi")
        ac = aircraft("aaa", 41.1)
        ac.callsign = "DAL123"
        ac.distance_km, ac.bearing_deg = 0.0, 90.0
        info = FlightInfo("DAL123", origin="SLC", destination="ATL", found=True,
                          aircraft_type="B738")
        frame = r.render_flight(ac, info, now=0.0, logo=None)
        self.assertEqual(self._bar_filled_pixels(r, frame), r.width)

    def test_proximity_bar_caps_at_the_overlay_width_for_long_text(self):
        r = Renderer(64, 32)
        ac = aircraft("aaa", 41.1)
        ac.origin_country = "A REALLY VERY LONG COUNTRY NAME"
        ac.distance_km, ac.bearing_deg = 0.0, 90.0
        info = FlightInfo("CSaaa")  # not found - route falls back to the (long) country name
        frame = r.render_flight(ac, info, now=0.0)
        self.assertEqual(self._bar_filled_pixels(r, frame), r.width)

    def test_proximity_bar_is_not_confined_to_the_side_logo_column(self):
        # A wide panel's bar is capped by the widest text row and the overlay
        # width, same formula as a narrow panel - it is no longer clipped to
        # text_width, so a long enough row can reach into the side logo's
        # column instead of stopping dead at its edge.
        r = Renderer(96, 32)
        ac = aircraft("aaa", 41.1)
        ac.origin_country = "A REALLY VERY LONG COUNTRY NAME"
        ac.distance_km, ac.bearing_deg = 0.0, 90.0
        info = FlightInfo("CSaaa")
        frame = r.render_flight(ac, info, now=0.0)
        self.assertEqual(self._bar_filled_pixels(r, frame), r.width)


if __name__ == "__main__":
    unittest.main()
