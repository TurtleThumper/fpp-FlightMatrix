"""Offline tests. No network, no FPP, no panel.

Run from the plugin root:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import pathlib
import tempfile
import unittest

import requests

from flightmatrix import geocode
from flightmatrix.aeroapi import AeroAPI, FlightInfo
from flightmatrix.daemon import FlightMatrix
from flightmatrix.geocode import GeocodeError
from flightmatrix.font import FONT_4X5, FONT_5X7, FONT_LARGE, FONT_SMALL
from flightmatrix.opensky import (Aircraft, OpenSky, OpenSkyRateLimited, bearing_deg,
                                  bounding_box, haversine_km)
from flightmatrix.render import Renderer, compass, format_altitude, scroll_offset
from flightmatrix.selector import Selector, SelectorConfig
from flightmatrix.settings import Settings


def aircraft(icao: str, lat: float, alt: float = 30000, ground: bool = False) -> Aircraft:
    return Aircraft(icao24=icao, callsign="CS" + icao, latitude=lat, longitude=-112.0,
                    altitude_ft=alt, velocity_kt=400, heading_deg=90, vertical_rate_fpm=0,
                    on_ground=ground, origin_country="United States")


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


class TestClockError(unittest.TestCase):
    """A board with no RTC boots with an old date, and TLS then fails."""

    # What requests really raised on a PocketBeagle stuck in 2024.
    NOT_YET_VALID = (
        "HTTPSConnectionPool(host='auth.opensky-network.org', port=443): Max retries "
        "exceeded with url: /token (Caused by SSLError(SSLCertVerificationError(1, "
        "'[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate is "
        "not yet valid (_ssl.c:992)')))")

    def _poll(self, *results):
        fm = FlightMatrix(Settings({"OverlayModel": "x", "IdleMode": "clock"}))
        fm.write_state = lambda ac=None: None
        queue = list(results)

        def fetch():
            r = queue.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        fm.sky.fetch = fetch
        for _ in results:
            fm.poll()
        return fm

    def test_not_yet_valid_certificate_blames_the_clock(self):
        fm = self._poll(requests.exceptions.SSLError(self.NOT_YET_VALID))
        self.assertTrue(fm.clock_wrong)
        self.assertIn("clock is wrong", fm.last_error)
        self.assertIn("NTP", fm.last_error)
        self.assertNotIn("HTTPSConnectionPool", fm.last_error)

    def test_other_errors_are_reported_as_they_are(self):
        for msg in ("Name or service not known", "certificate has expired",
                    "401 Client Error: Unauthorized"):
            fm = self._poll(requests.exceptions.ConnectionError(msg))
            self.assertFalse(fm.clock_wrong)
            self.assertEqual(fm.last_error, "OpenSky: " + msg)

    def test_clears_once_the_clock_is_fixed(self):
        fm = self._poll(requests.exceptions.SSLError(self.NOT_YET_VALID), [])
        self.assertFalse(fm.clock_wrong)
        self.assertEqual(fm.last_error, "")

    def test_panel_says_check_clock(self):
        fm = self._poll(requests.exceptions.SSLError(self.NOT_YET_VALID))
        labels = []
        fm.renderer = type("R", (), {
            "render_idle": lambda self, mode, now, label=None: labels.append(label)})()
        fm.output = type("O", (), {"enable": lambda self: None,
                                   "push": lambda self, frame: None})()
        fm.draw(0.0)
        self.assertEqual(labels, ["CHECK CLOCK"])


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


if __name__ == "__main__":
    unittest.main()
