"""Offline tests. No network, no FPP, no panel.

Run from the plugin root:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import calendar
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import tempfile
import time
import unittest

import struct
import zlib

import requests

from unittest import mock

from flightmatrix import migrate, render, settings
from flightmatrix.aeroapi import AeroAPI, FlightInfo
from flightmatrix.daemon import FlightMatrix
from flightmatrix.problems import Problems
from flightmatrix.font import FONT_4X5, FONT_5X7, FONT_LARGE, FONT_SMALL
from flightmatrix.output import OverlayOutput
from flightmatrix.legs import Leg, choose, fits
from flightmatrix.logos import LOGO_DIR, Logo, Logos, _fit, _over_black, decode_png, prepare
from flightmatrix.opensky import (Aircraft, OpenSky, OpenSkyRateLimited, bearing_deg,
                                  bounding_box, haversine_km)
from flightmatrix.render import Renderer, airline_code, compass, format_altitude, plan_layout, scroll_offset
from flightmatrix.santa import BAD_ROUTE, Santa, SantaDemo, SantaTracker, portrait
from flightmatrix.selector import Selector, SelectorConfig, is_airline
from flightmatrix.settings import FppSettings, Settings, read_fpp
from flightmatrix.worker import Worker


def aircraft(icao: str, lat: float, alt: float = 30000, ground: bool = False) -> Aircraft:
    return Aircraft(icao24=icao, callsign="CS" + icao, latitude=lat, longitude=-112.0,
                    altitude_ft=alt, velocity_kt=400, heading_deg=90, vertical_rate_fpm=0,
                    on_ground=ground, origin_country="United States")


class Inline:
    """Stands in for Worker, doing each job on the spot."""
    busy = False

    def start(self, work, done):
        done(work())

    def finish(self):
        pass


def daemon(values=None, lat=41.0, lon=-112.0, default=False, worker=None):
    """A FlightMatrix that knows where it is and does its lookups at once."""
    fm = FlightMatrix(Settings(values or {}), worker=worker or Inline())
    fm.write_state = lambda ac=None: None
    if lat is not None:
        fm.use_fpp_settings(FppSettings(lat, lon, default, False))
    return fm


class FakeOutput:
    """The overlay model, noting what was done to it."""
    width, height = 64, 32

    def __init__(self):
        self.done = []

    def __getattr__(self, name):
        return lambda *args: self.done.append(name)

    def stale(self):
        return False


def fpp_api(**saved):
    """A session answering as FPP's settings API. None means never saved."""
    defaults = {"Latitude": "38.938524", "Longitude": "-104.600945", "TimeFormat": "%I:%M %p"}

    class Session:
        def get(self, url, timeout=None):
            name = url.rsplit("/", 1)[1]
            info = {"name": name, "default": defaults[name]}
            if saved.get(name) is not None:
                info["value"] = saved[name]

            class Reply:
                def raise_for_status(self):
                    pass

                def json(self):
                    return info
            return Reply()
    return Session()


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
        self.assertEqual(cfg.str("IdleMode"), "release")

    def test_no_overlay_model_means_the_panel(self):
        for value in ("", "-- none --"):
            self.assertEqual(Settings({"OverlayModel": value}).overlay_model(), "LED Panels")
        self.assertEqual(Settings({}).overlay_model(), "LED Panels")
        self.assertEqual(Settings({"OverlayModel": "Wall 2"}).overlay_model(), "Wall 2")

    def test_bad_values_fall_back(self):
        self.path.write_text('Fps = "banana"\nAccentColor = "nonsense"\n')
        cfg = Settings.load(self.path)
        self.assertEqual(cfg.int("Fps", 20), 20)
        self.assertEqual(cfg.rgb("AccentColor", (1, 2, 3)), (1, 2, 3))

    def test_numbers_are_held_to_sensible_limits(self):
        for text, fps, poll in (("100000", 30, 3600), ("0", 1, 30), ("-5", 1, 30),
                                ("inf", 20, 30), ("nan", 20, 30), ("", 20, 30), ("25", 25, 30)):
            cfg = Settings({"Fps": text, "PollIntervalSec": text})
            self.assertEqual((cfg.limited("Fps"), cfg.limited("PollIntervalSec")), (fps, poll), text)
        for units in ("mi", "km"):
            self.assertAlmostEqual(Settings({"Radius": "9999", "Units": units}).radius_km(), 241.4, places=1)
        self.assertAlmostEqual(Settings({"Radius": "inf", "Units": "mi"}).radius_km(), 40.2, places=1)


class TestDataFolder(unittest.TestCase):
    """Where keys and other files live, and moving them out of the old places."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.media = pathlib.Path(folder.name)
        env = mock.patch.dict(os.environ, {"MEDIADIR": folder.name})
        env.start()
        self.addCleanup(env.stop)
        (self.media / "config").mkdir()
        self.config = self.media / "config" / "plugin.fpp-FlightMatrix"

    def test_keys_leave_the_public_settings_file(self):
        self.config.write_bytes(b'Units = "mi"\nAeroApiKey = "abc=1"\nOpenSkyClientSecret = "s"\n'
                                b'OpenSkyClientId = ""\nFps = "20"\n')
        migrate.run()
        self.assertEqual(self.config.read_bytes(), b'Units = "mi"\nFps = "20"\n')
        self.assertEqual(settings.load_credentials(),
                         {"AeroApiKey": "abc=1", "OpenSkyClientSecret": "s"})
        cfg = Settings.load()
        self.assertEqual(cfg.str("AeroApiKey"), "abc=1")
        self.assertEqual(cfg.str("Fps"), "20")

    def test_own_location_and_clock_settings_go(self):
        self.config.write_bytes(b'Latitude = "41"\nLongitude = "-112"\nZipCode = "12345"\nFps = "20"\n'
                                b'Country = "us"\nPlaceLabel = "Somewhere"\nClockFormat = "12"\n')
        migrate.run()
        self.assertEqual(self.config.read_bytes(), b'Fps = "20"\n')
        self.assertFalse(settings.credentials_file().exists())

    def test_running_twice_changes_nothing(self):
        self.config.write_bytes(b'AeroApiKey = "abc"\nFps = "20"\n')
        migrate.run()
        before = self.config.read_bytes(), settings.credentials_file().read_bytes()
        migrate.run()
        self.assertEqual((self.config.read_bytes(), settings.credentials_file().read_bytes()), before)

    def test_a_restored_backup_does_not_replace_a_newer_key(self):
        settings.save_credentials({"AeroApiKey": "new"})
        self.config.write_bytes(b'AeroApiKey = "old"\nOpenSkyClientId = "id"\n')
        migrate.run()
        self.assertEqual(settings.load_credentials(), {"AeroApiKey": "new", "OpenSkyClientId": "id"})
        self.assertNotIn(b"old", self.config.read_bytes())

    @unittest.skipIf(os.name == "nt", "Windows has no such file modes")
    def test_keys_are_private(self):
        settings.save_credentials({"AeroApiKey": "abc"})
        self.assertEqual(settings.credentials_file().stat().st_mode & 0o777, 0o600)

    def test_saved_flights_move_and_strays_go(self):
        data = self.media / "plugindata"
        (data / "fpp-FlightMatrix-cache").mkdir(parents=True)
        (data / "fpp-FlightMatrix-cache" / "DAL1.json").write_text("{}")
        (data / "fpp-FlightMatrix-state.json").write_text("{}")
        (data / "someone-else.json").write_text("{}")
        migrate.run()
        self.assertTrue((settings.cache_dir() / "DAL1.json").exists())
        self.assertEqual({p.name for p in data.iterdir()}, {"fpp-FlightMatrix", "someone-else.json"})

    def test_new_install_has_nothing_to_move(self):
        migrate.run()
        self.assertFalse(self.config.exists())
        self.assertFalse(settings.credentials_file().exists())


class TestFppLocation(unittest.TestCase):
    """The location and time format are FPP's own settings."""

    def test_saved_values(self):
        fpp = read_fpp(fpp_api(Latitude="41.1", Longitude="-112.1", TimeFormat="%H:%M"))
        self.assertEqual(fpp, FppSettings(41.1, -112.1, default_location=False, clock_24=True))
        self.assertTrue(fpp.located)

    def test_never_saved_means_fpps_default(self):
        fpp = read_fpp(fpp_api())
        self.assertEqual(fpp, FppSettings(38.938524, -104.600945, default_location=True, clock_24=False))
        self.assertTrue(read_fpp(fpp_api(Latitude="38.938524", Longitude="-104.600945")).default_location)

    def test_only_a_real_position_counts(self):
        for lat, lon in (("91", "0"), ("0", "181"), ("north", "west"), ("nan", "0")):
            self.assertFalse(read_fpp(fpp_api(Latitude=lat, Longitude=lon)).located)
        self.assertTrue(read_fpp(fpp_api(Latitude="0", Longitude="0")).located)

    def test_a_change_is_followed_without_a_restart(self):
        fm = daemon()
        fm.renderer = Renderer(64, 32, clock_24=False)
        fm.selector.update([aircraft("aaa", 41.1)])
        fm.next_poll = 9e9
        fm.use_fpp_settings(FppSettings(50.0, 8.0, False, True))
        self.assertIsNone(fm.selector.current)
        self.assertEqual(fm.next_poll, 0.0)
        self.assertTrue(fm.renderer.clock_24)
        for user in (fm.sky, fm.selector.config, fm.santa_tracker, fm.santa_demo):
            self.assertEqual((user.latitude, user.longitude), (50.0, 8.0))

    def test_unchanged_location_leaves_the_flight_alone(self):
        fm = daemon()
        fm.selector.update([aircraft("aaa", 41.1)])
        fm.use_fpp_settings(FppSettings(41.0, -112.0, False, True))
        self.assertIsNotNone(fm.selector.current)

    def test_fpp_not_answering(self):
        fm = daemon(lat=None)
        fm.use_fpp_settings(None)
        self.assertFalse(fm.located)
        self.assertIn("waiting for FPP", fm.last_error)
        fm.use_fpp_settings(FppSettings(41.0, -112.0, False, False))
        self.assertEqual(fm.last_error, "")
        fm.use_fpp_settings(None)  # later on, what we have still holds
        self.assertTrue(fm.located)
        self.assertEqual(fm.last_error, "")

    def labels(self, fm):
        shown = []
        fm.renderer = type("R", (), {
            "render_idle": lambda self, mode, now, label=None: shown.append((mode, label))})()
        fm.output = FakeOutput()
        fm.track_santa(0.0)
        fm.draw(0.0)
        return shown

    def test_panel_asks_for_a_location_and_santa_waits(self):
        fm = daemon({"SantaDemo": "1", "IdleMode": "blank"}, lat=float("nan"))
        self.assertEqual(self.labels(fm), [("clock", "SET LOCATION")])
        self.assertIn("not a valid position", fm.last_error)

    def test_panel_says_so_while_fpp_has_its_default(self):
        self.assertEqual(self.labels(daemon({"IdleMode": "clock"}, default=True)),
                         [("clock", "SET LOCATION")])
        self.assertEqual(self.labels(daemon({"IdleMode": "clock"})), [("clock", None)])


class TestWorker(unittest.TestCase):
    def finish(self, worker):
        until = time.monotonic() + 5
        while worker.busy and time.monotonic() < until:
            worker.finish()
            time.sleep(0.005)

    def test_result_waits_for_finish_and_can_start_the_next_job(self):
        worker, got = Worker(), []
        worker.start(lambda: 1, lambda n: (got.append(n), worker.start(lambda: 2, got.append)))
        time.sleep(0.05)
        self.assertEqual(got, [])
        self.finish(worker)
        self.assertEqual(got, [1, 2])

    def test_a_crash_reaches_the_loop(self):
        worker = Worker()
        worker.start(lambda: 1 / 0, lambda _: None)
        with self.assertRaises(ZeroDivisionError):
            self.finish(worker)

    def test_drawing_carries_on_during_a_slow_lookup(self):
        import threading
        release = threading.Event()
        fm = daemon({"IdleMode": "clock"}, worker=Worker())
        fm.sky.fetch = lambda: (release.wait(5), [aircraft("aaa", 41.05)])[1]
        fm.output, fm.renderer = FakeOutput(), Renderer(64, 32)
        fm.attached = True
        now = time.time()
        fm.next_check = now + 5
        fm.next_settings = fm.next_purge = now + 50
        for i in range(20):
            started = time.monotonic()
            fm.tick(now + i / 20)
            self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(fm.worker.busy)
        self.assertEqual(fm.output.done.count("push"), 20)
        self.assertIsNone(fm.selector.current)
        release.set()
        self.finish(fm.worker)
        self.assertEqual(fm.selector.current.icao24, "aaa")


class TestProblems(unittest.TestCase):
    def test_logged_once_when_it_starts_changes_and_clears(self):
        problems = Problems()
        with self.assertLogs("flightmatrix", "INFO") as logs:
            for _ in range(5):
                problems.set("OpenSky", "timed out")
            problems.set("OpenSky", "limited, 5 min", kind="limited")
            problems.set("OpenSky", "limited, 4 min", kind="limited")
            self.assertEqual(problems.text(), "OpenSky: limited, 4 min.")
            problems.clear("OpenSky")
            problems.clear("OpenSky")
        self.assertEqual(len(logs.output), 3)
        self.assertEqual(problems.text(), "")


class TestLettingGo(unittest.TestCase):
    """The overlay is only cleared and disabled by whoever is using it."""

    def daemon(self, plane):
        fm = daemon({"IdleMode": "release"})
        fm.output, fm.renderer = FakeOutput(), Renderer(64, 32)
        if plane:
            fm.selector.update([aircraft("aaa", 41.05)])
        fm.draw(0.0)
        return fm

    def test_stop_leaves_a_released_panel_alone(self):
        fm = self.daemon(plane=False)
        fm.shutdown()
        self.assertEqual(fm.output.done, ["close"])

    def test_stop_releases_a_panel_in_use(self):
        fm = self.daemon(plane=True)
        fm.shutdown()
        self.assertEqual(fm.output.done, ["enable", "push", "clear", "disable", "close"])

    def test_released_between_planes(self):
        fm = self.daemon(plane=True)
        fm.selector.forget()
        fm.draw(1.0)
        self.assertEqual(fm.output.done, ["enable", "push", "clear", "disable"])

    def test_test_pattern_clears_itself(self):
        for fail in (False, True):
            out = FakeOutput()
            out.model = "LED Panels"
            if fail:
                def push(frame):
                    raise requests.ConnectionError("down")
                out.push = push
            with mock.patch("flightmatrix.output.OverlayOutput", lambda model: out), \
                    mock.patch("flightmatrix.turn.take", lambda: True), \
                    mock.patch("signal.signal"), mock.patch("builtins.print"), \
                    mock.patch.dict(os.environ, {"MEDIADIR": tempfile.mkdtemp()}):
                self.assertEqual(render._show_test_pattern(0.01), int(fail))
            self.assertEqual(out.done[-2:], ["clear", "disable"])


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


class TestPush(unittest.TestCase):
    """Frames against a stand-in for fppd on a real socket."""

    def setUp(self):
        import http.server
        import threading
        test = self
        self.frames, self.paths, self.status, self.hang_up = [], [], 200, False

        class Fppd(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_PUT(self):
                test.paths.append(self.path)
                test.frames.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(test.status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                # Close without saying so, as fppd does to an idle connection.
                self.close_connection = test.hang_up

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fppd)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        from unittest import mock
        with mock.patch("flightmatrix.output.FPP_ADDRESS", self.server.server_address):
            self.out = OverlayOutput("LED Panels")
        self.addCleanup(self.out.close)
        self.out.width, self.out.height, self.out._attached = 2, 1, True
        self.now = 100.0
        self.out._monotonic = lambda: self.now

    def test_sends_the_frame_to_the_overlay(self):
        self.out.push(b"abcdef")
        self.assertEqual(self.frames, [b"abcdef"])
        self.assertTrue(self.paths[0].startswith("/api/overlays/model/LED%20Panels/data?"))
        self.assertIn("target=overlay", self.paths[0])

    def test_brightness_is_applied(self):
        self.out.set_brightness(50)
        self.out.push(bytes([200] * 6))
        self.assertEqual(self.frames, [bytes([100] * 6)])

    def test_frame_is_never_mistaken_for_json(self):
        # fppd skips C isspace() bytes, then looks for a brace.
        self.out.push(b"{bcdef")
        self.out.push(b" \t\n\r\x0b{")
        self.out.push(b"a{cdef")
        self.assertEqual(self.frames, [b"|bcdef", b" \t\n\r\x0b|", b"a{cdef"])

    def test_unchanged_frame_waits_a_second(self):
        self.out.push(b"abcdef")
        self.now += 0.5
        self.out.push(b"abcdef")
        self.assertEqual(len(self.frames), 1)
        self.out.push(b"ABCDEF")
        self.assertEqual(len(self.frames), 2)
        self.now += 1.0
        self.out.push(b"ABCDEF")
        self.assertEqual(len(self.frames), 3)

    def test_reused_canvas_buffer_still_counts_as_changed(self):
        canvas = bytearray(b"abcdef")
        self.out.push(canvas)
        canvas[0] = 0
        self.out.push(canvas)
        self.assertEqual(len(self.frames), 2)

    def test_dropped_connection_is_reopened(self):
        self.hang_up = True
        for frame in (b"aaaaaa", b"bbbbbb", b"cccccc"):
            self.out.push(frame)
        self.assertEqual(self.frames, [b"aaaaaa", b"bbbbbb", b"cccccc"])

    def test_refused_frame_makes_the_daemon_reattach(self):
        # What fppd says when the model has changed size. The daemon catches
        # RequestException and attaches again.
        self.status = 400
        with self.assertRaises(requests.RequestException):
            self.out.push(b"abcdef")

    def test_fppd_down_makes_the_daemon_reattach(self):
        self.out._http = __import__("http.client").client.HTTPConnection("127.0.0.1", 1, timeout=0.2)
        with self.assertRaises(requests.RequestException):
            self.out.push(b"abcdef")

    def test_wrong_size_frame_is_an_error(self):
        from flightmatrix.output import OverlayError
        with self.assertRaises(OverlayError):
            self.out.push(b"abc")
        self.assertEqual(self.frames, [])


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
        fm = daemon({"OverlayModel": "x", "IdleMode": "clock"})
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

    def test_errors_never_say_where_the_user_is(self):
        url = "https://opensky-network.org/api/states/all?lamin=40.7&lomin=-112.4"
        denied = requests.Response()
        denied.status_code = 401
        for exc, words in (
                (requests.exceptions.ConnectionError("refused: " + url), "network"),
                (requests.exceptions.ReadTimeout(url), "timed out"),
                (requests.exceptions.SSLError("certificate has expired " + url), "date and time"),
                (requests.exceptions.HTTPError("401 for " + url, response=denied), "HTTP 401"),
                (requests.exceptions.InvalidURL(url), "InvalidURL")):
            with self.assertLogs("flightmatrix", "WARNING") as logs:
                fm = self._poll(exc)
            self.assertFalse(fm.clock_wrong)
            for text in [fm.last_error, *logs.output]:
                self.assertIn(words, text)
                self.assertNotIn("lamin", text)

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

    def test_panel_says_no_network_only_when_offline(self):
        pool = "HTTPSConnectionPool(host='opensky-network.org', port=443): Max retries exceeded: "
        for text, label in (
                (pool + "[Errno -3] Temporary failure in name resolution", "NO NETWORK"),
                (pool + "[Errno -2] Name or service not known", "NO NETWORK"),
                (pool + "[Errno 101] Network is unreachable", "NO NETWORK"),
                (pool + "[Errno 113] No route to host", "NO NETWORK"),
                (pool + "[Errno 111] Connection refused", None)):  # OpenSky's trouble, not ours
            fm = self._poll(requests.exceptions.ConnectionError(text))
            labels = []
            fm.renderer = type("R", (), {
                "render_idle": lambda self, mode, now, label=None: labels.append(label)})()
            fm.output = type("O", (), {"enable": lambda self: None,
                                       "push": lambda self, frame: None})()
            fm.draw(0.0)
            self.assertEqual(labels, [label], text)

    def test_no_network_clears_once_it_is_back(self):
        fm = self._poll(requests.exceptions.ConnectionError("[Errno 101] Network is unreachable"), [])
        self.assertFalse(fm.offline)

    def test_failures_are_retried_less_and_less_often(self):
        down = requests.exceptions.ConnectionError("[Errno 101] Network is unreachable")
        waits = []
        for count in range(1, 8):
            fm = self._poll(*[down] * count)
            waits.append(round(fm.next_poll - fm.last_poll))
        self.assertEqual(waits, [30, 60, 120, 240, 300, 300, 300])
        fm = self._poll(down, down, down, [])
        self.assertEqual(round(fm.next_poll - fm.last_poll), 30)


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

    def test_one_missed_poll_never_drops_it(self):
        self.sel.update([aircraft("aaa", 41.1)], now=self.t)
        self.sel.update([], now=self.t + 30)
        self.assertFalse(self.sel.expire(self.t + 65))  # the next poll, answered slowly
        self.assertIsNotNone(self.sel.current)

    def test_expires_without_another_poll(self):
        self.sel.update([aircraft("aaa", 41.1), aircraft("bbb", 41.2)], now=self.t)
        self.assertTrue(self.sel.expire(self.t + 80))
        self.assertIsNone(self.sel.current)
        self.assertEqual(self.sel.others, [])

    def test_next_in_line_takes_over_when_the_current_one_expires(self):
        self.sel.update([aircraft("aaa", 41.1), aircraft("bbb", 41.2)], now=self.t)
        self.sel.update([aircraft("bbb", 41.2)], now=self.t + 60)
        self.assertTrue(self.sel.expire(self.t + 80))
        self.assertEqual(self.sel.current.icao24, "bbb")

    def test_others_are_nearest_first_without_the_current(self):
        self.sel.update([aircraft("far", 41.3), aircraft("cur", 41.05), aircraft("mid", 41.2),
                         aircraft("out", 43.0)], now=self.t)
        self.assertEqual(self.sel.current.icao24, "cur")
        self.assertEqual([a.icao24 for a in self.sel.others], ["mid", "far"])

    def test_others_survive_a_gap_then_clear(self):
        self.sel.update([aircraft("aaa", 41.05), aircraft("bbb", 41.2)], now=self.t)
        self.sel.update([], now=self.t + 15)
        self.assertEqual([a.icao24 for a in self.sel.others], ["bbb"])
        self.sel.update([], now=self.t + 200)
        self.assertEqual(self.sel.others, [])

    def test_others_never_repeat_the_current_after_a_gap(self):
        self.sel.update([aircraft("aaa", 41.05), aircraft("bbb", 41.2)], now=self.t)
        self.sel.update([aircraft("bbb", 41.2)], now=self.t + 200)
        self.assertEqual(self.sel.current.icao24, "bbb")
        self.assertEqual(self.sel.others, [])


def airline_aircraft(icao: str, lat: float, callsign: str = "DAL123") -> Aircraft:
    # aircraft()'s own "CS" + icao callsign deliberately does not look like an
    # airline's. This one does.
    ac = aircraft(icao, lat)
    ac.callsign = callsign
    return ac


class TestSelectorPreferAirlines(unittest.TestCase):
    """Most of these are Kyle Grymonprez's, from pull request #1."""

    def setUp(self):
        self.sel = Selector(SelectorConfig(41.0, -112.0, 40, 500, 45000, prefer_airlines=True))
        self.t = 1000.0

    def test_off_by_default_lets_a_closer_ga_aircraft_win(self):
        self.assertFalse(Settings({}).bool("PreferAirlines"))
        sel = Selector(SelectorConfig(41.0, -112.0, 40, 500, 45000))
        got = sel.update([aircraft("ggg", 41.02), airline_aircraft("aaa", 41.2)], now=self.t)
        self.assertEqual(got.icao24, "ggg")

    def test_initial_pick_prefers_a_farther_airline_over_a_closer_ga(self):
        got = self.sel.update([aircraft("ggg", 41.02), airline_aircraft("aaa", 41.2)], now=self.t)
        self.assertEqual(got.icao24, "aaa")

    def test_airline_displaces_a_tracked_ga_aircraft_regardless_of_distance(self):
        self.sel.update([aircraft("ggg", 41.02)], now=self.t)
        got = self.sel.update([aircraft("ggg", 41.02), airline_aircraft("aaa", 41.3)],
                              now=self.t + 15)
        self.assertEqual(got.icao24, "aaa")

    def test_ga_never_displaces_a_tracked_airline_aircraft(self):
        self.sel.update([airline_aircraft("aaa", 41.2)], now=self.t)
        got = self.sel.update([airline_aircraft("aaa", 41.2), aircraft("ggg", 41.005)],
                              now=self.t + 15)
        self.assertEqual(got.icao24, "aaa")
        # Nor during a missed report, while the airline is only being held.
        got = self.sel.update([aircraft("ggg", 41.005)], now=self.t + 30)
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

    def test_private_jets_and_flight_schools_are_not_airlines(self):
        for callsign in ("DAL123", "UPS2844", "AIP51", "SKW3828"):
            self.assertTrue(is_airline(airline_aircraft("aaa", 41.1, callsign)), callsign)
        for callsign in ("EJA512", "CXK416", "TKR911", "LXJ400", "N355TH", "BLADE5", "", "2282"):
            self.assertFalse(is_airline(airline_aircraft("aaa", 41.1, callsign)), callsign)

    def test_the_list_puts_airlines_first_too(self):
        self.sel.update([airline_aircraft("cur", 41.05), aircraft("ggg", 41.06),
                         airline_aircraft("jet", 41.07, "EJA512"),
                         airline_aircraft("far", 41.3, "SKW456"),
                         airline_aircraft("mid", 41.2, "UAL88")], now=self.t)
        self.assertEqual([a.icao24 for a in self.sel.others], ["mid", "far", "ggg", "jet"])


class TestAeroAPI(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def test_no_key_means_disabled(self):
        self.assertFalse(AeroAPI("", self.dir, enabled=True).enabled)

    @staticmethod
    def leg(origin="DEN", destination="SFO"):
        now = time.time()
        return Leg(origin, destination, "K" + origin, "K" + destination, "B739", "UA",
                   now - 3600, now + 3600, now - 3600, now + 3600, True, False)

    @staticmethod
    def over(callsign, latitude=41.0, longitude=-112.0, trend=0.0, heading=270.0):
        return Aircraft("abc", callsign, latitude, longitude, 9000, 300, heading, trend, False)

    def test_cache_hit_works_while_disabled(self):
        api = AeroAPI("key", self.dir, enabled=False)
        api._write_cache("UAL99", [self.leg()])
        self.assertEqual(api.lookup(self.over("UAL99")).origin, "DEN")

    def test_cached_never_makes_a_request(self):
        class NoNetwork:
            def get(self, *a, **k):
                raise AssertionError("cached() must not hit the network")
        api = AeroAPI("key", self.dir, session=NoNetwork())
        self.assertFalse(api.cached(self.over("UAL99")).found)
        api._write_cache("UAL99", [self.leg()])
        self.assertEqual(api.cached(self.over("ual99 ")).destination, "SFO")
        self.assertFalse(api.cached(self.over("")).found)

    def test_routes_saved_by_older_versions_are_not_trusted(self):
        api = AeroAPI("key", self.dir)
        api._cache_path("UAL99").write_text(json.dumps({"fetched": time.time(), "info": {
            "callsign": "UAL99", "origin": "BUR", "destination": "PHX", "found": True}}))
        self.assertFalse(api.cached(self.over("UAL99")).found)
        self.assertTrue(api.needs_lookup(self.over("UAL99")))

    def test_unexplained_flight_is_asked_about_again_but_not_at_once(self):
        api = AeroAPI("key", self.dir)
        overhead = self.over("UAL99", latitude=61.2, longitude=-150.0)  # Anchorage
        yesterday = dataclasses.replace(self.leg(), off=time.time() - 90000, on=time.time() - 80000)
        api._write_cache("UAL99", [yesterday])
        self.assertFalse(api.needs_lookup(overhead))
        path = api._cache_path("UAL99")
        saved = json.loads(path.read_text())
        path.write_text(json.dumps(dict(saved, fetched=time.time() - 13 * 3600)))
        self.assertTrue(api.needs_lookup(overhead))
        self.assertFalse(api.needs_lookup(self.over("UAL99")))  # on the way to SFO, explained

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
            api._write_cache(f"CS{i}", [self.leg()])
            os.utime(api._cache_path(f"CS{i}"), (1000 + i, 1000 + i))
            api._evict_if_needed()
        remaining = {p.stem for p in self.dir.glob("*.json") if p.name != "query-count.json"}
        self.assertEqual(len(remaining), 3)
        # The three newest survive; the two oldest are gone.
        self.assertEqual(remaining, {"CS2", "CS3", "CS4"})

    def test_expired_flights_are_deleted_but_not_the_daily_count(self):
        api = AeroAPI("k", self.dir, cache_days=30)
        old = time.time() - 31 * 86400
        for name, stamp in (("OLD1", old), ("NEW1", None), ("query-count", old)):
            path = self.dir / f"{name}.json"
            path.write_text("{}")
            if stamp:
                os.utime(path, (stamp, stamp))
        api.purge_expired()
        self.assertEqual({p.stem for p in self.dir.glob("*.json")}, {"NEW1", "query-count"})

    def test_cache_unbounded_when_max_is_zero(self):
        api = AeroAPI("key", self.dir, enabled=False, max_entries=0)
        for i in range(20):
            api._write_cache(f"CS{i}", [])
        n = len([p for p in self.dir.glob("*.json") if p.name != "query-count.json"])
        self.assertEqual(n, 20)

    def test_parse_prefers_iata_codes(self):
        leg, = AeroAPI._parse([{
            "operator_iata": "DL", "aircraft_type": "B738",
            "origin": {"code": "KSLC", "code_iata": "SLC", "city": "Salt Lake City"},
            "destination": {"code": "KATL", "code_iata": "ATL", "city": "Atlanta"}}])
        self.assertEqual((leg.route, leg.origin_code), (("SLC", "ATL"), "KSLC"))

    def test_parse_survives_a_missing_route_and_skips_cancelled(self):
        leg, = AeroAPI._parse([{"aircraft_type": "C172", "origin": None}, {"cancelled": True}])
        self.assertEqual((leg.origin, leg.aircraft_type), ("", "C172"))


class TestLegs(unittest.TestCase):
    """Real AeroAPI answers from the night SWA910 was shown as BUR > PHX while it
    was landing in Salt Lake City from Phoenix."""

    ANSWERS = json.loads(pathlib.Path(__file__).with_name("aeroapi_flights.json").read_text())

    def legs(self, callsign):
        return AeroAPI._parse(self.ANSWERS[callsign])

    @staticmethod
    def near_slc(trend):
        return Aircraft("abc", "X", 40.55, -111.95, 9000, 250, 180, trend, False)

    @staticmethod
    def at(*when):
        return calendar.timegm(when + (0,))

    def test_the_flight_that_was_wrong(self):
        legs = self.legs("SWA910")
        self.assertEqual(legs[0].route, ("BUR", "PHX"))  # two days away, used to be shown
        now = self.at(2026, 12, 25, 3, 47)
        self.assertEqual(choose(legs, self.near_slc(-700), now, True).route, ("PHX", "SLC"))

    def test_there_and_back_under_one_number(self):
        legs = self.legs("SKW3828")
        # On a later evening, from the saved list, at a minute when either could be up.
        now = self.at(2027, 1, 12, 1, 20)
        self.assertEqual(choose(legs, self.near_slc(1500), now, False).route, ("SLC", "BIL"))
        self.assertEqual(choose(legs, self.near_slc(-900), now, False).route, ("BIL", "SLC"))

    def test_time_of_day_decides_when_the_aircraft_gives_no_clue(self):
        legs = self.legs("SKW3828")
        self.assertEqual(choose(legs, self.near_slc(0), self.at(2027, 1, 12, 0, 0), False).route,
                         ("SLC", "BIL"))
        self.assertEqual(choose(legs, self.near_slc(0), self.at(2027, 1, 12, 2, 40), False).route,
                         ("BIL", "SLC"))

    def test_no_answer_rather_than_a_guess(self):
        legs = self.legs("SKW3828")
        self.assertIsNone(choose(legs, self.near_slc(0), self.at(2027, 1, 12, 1, 20), False))
        self.assertIsNone(choose([], self.near_slc(0), self.at(2027, 1, 12, 1, 20), True))
        miami = Aircraft("abc", "X", 25.8, -80.3, 9000, 250, 180, 0, False)
        self.assertIsNone(choose(legs, miami, self.at(2027, 1, 12, 0, 0), False))

    def test_unknown_airports_are_not_held_against_a_leg(self):
        leg = dataclasses.replace(self.legs("SWA910")[0], origin_code="", destination_code="ZZZZ")
        self.assertTrue(fits(leg, self.near_slc(-900)))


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
        for line in ("SLC > ATL", "B738 FL340▼", "B738 8200FT▲", "12KM 451KT"):
            self.assertLessEqual(FONT_SMALL.text_width(line), 64, line)


class TestFormatting(unittest.TestCase):
    def test_climb_and_descent_are_marked(self):
        r = Renderer(64, 32)
        ac = aircraft("1", 41.0)
        ac.altitude_ft = 8200
        for rate, line in ((900, "8200FT▲"), (-900, "8200FT▼"), (0, "8200FT"), (-300, "8200FT")):
            ac.vertical_rate_fpm = rate
            self.assertEqual(r._detail(ac, FlightInfo(callsign="DAL1")), line)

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


def sample(callsign="DAL1234", distance=12.4, bearing=118.0):
    ac = aircraft(callsign.lower(), 41.1)
    ac.callsign, ac.distance_km, ac.bearing_deg = callsign, distance, bearing
    ac.vertical_rate_fpm = -640
    return ac


INFO = FlightInfo("DAL1234", aircraft_type="B738", origin="SLC", destination="ATL", found=True)
OTHERS = [(sample(f"SKW{3290 + i}", 15.0 + i, i * 45.0),
           FlightInfo(f"SKW{3290 + i}", origin="SLC", destination="BOI", found=True))
          for i in range(40)]
P5, P10 = (64, 32), (32, 16)
WALLS = [(cols * w, rows * h) for w, h in (P5, P10)
         for cols in range(1, 6) for rows in range(1, 7)]


class TestDaemonList(unittest.TestCase):
    def daemon(self, cap=100, reply=None):
        """A 5x6 wall, which lists two flights, with four overhead."""
        requested = self.requested = []

        class Session:
            def get(self, url, **kwargs):
                requested.append(url.rsplit("/", 1)[1])
                if reply:
                    raise reply

                class Reply:
                    status_code = 200
                    def raise_for_status(self):
                        pass
                    def json(self):
                        return {"flights": [{"origin": {"code_iata": "SLC"},
                                             "destination": {"code_iata": "BOI"}}]}
                return Reply()

        class Sky:
            def fetch(self):
                return [aircraft("aaa", 41.10), aircraft("bbb", 41.15),
                        aircraft("ccc", 41.20), aircraft("ddd", 41.25)]

        fm = daemon({"Radius": "25"}, lat=41.089)
        fm.aero = AeroAPI("key", pathlib.Path(tempfile.mkdtemp()), daily_cap=cap, session=Session())
        fm.sky, fm.renderer = Sky(), Renderer(320, 192)
        fm.poll()
        if fm.pending_main:
            fm.look_up_next()  # the main flight
        return fm

    def test_main_flight_first_then_the_list_one_at_a_time(self):
        fm = self.daemon()
        self.assertEqual(self.requested, ["CSAAA"])
        self.assertEqual([ac.icao24 for ac, _ in fm.others], ["bbb", "ccc"])
        self.assertFalse(fm.others[0][1].found)
        fm.look_up_next()
        self.assertEqual(self.requested, ["CSAAA", "CSBBB"])
        self.assertEqual(fm.others[0][1].destination, "BOI")
        self.assertFalse(fm.others[1][1].found)
        fm.look_up_next()
        # ddd did not make the list, so it is never paid for.
        self.assertEqual(self.requested, ["CSAAA", "CSBBB", "CSCCC"])
        self.assertEqual(fm.pending_lookups, [])

    def test_known_flights_are_not_looked_up_again(self):
        fm = self.daemon()
        fm.look_up_next()
        fm.look_up_next()
        fm.poll()
        self.assertEqual(fm.pending_lookups, [])
        self.assertEqual(len(self.requested), 3)

    def test_daily_cap_covers_the_list_too(self):
        fm = self.daemon(cap=1)
        self.assertEqual(self.requested, ["CSAAA"])
        self.assertEqual(fm.pending_lookups, [])

    def test_failed_lookup_waits_for_the_next_poll(self):
        fm = self.daemon(reply=requests.ConnectionError("down"))
        self.assertIn("FlightAware: could not connect", fm.last_error)
        fm.look_up_next()
        self.assertEqual([ac.icao24 for ac in fm.pending_lookups], ["ccc"])
        fm.poll()
        self.assertEqual([ac.icao24 for ac in fm.pending_lookups], ["bbb", "ccc"])

    def test_wrong_flightaware_key_is_named_until_it_works(self):
        denied = requests.Response()
        denied.status_code = 401
        fm = self.daemon(reply=requests.HTTPError("401", response=denied))
        self.assertIn("FlightAware: HTTP 401, check the FlightAware API key", fm.last_error)
        fm.aero.session = type("S", (), {"get": lambda self, url, **k: type("R", (), {
            "status_code": 404})()})()
        fm.look_up_next()
        self.assertEqual(fm.last_error, "")

    def test_main_flight_still_waiting_is_not_forgotten(self):
        fm = daemon()
        fm.aero = AeroAPI("key", pathlib.Path(tempfile.mkdtemp()))
        fm.selector.update([aircraft("aaa", 41.05)])
        fm._selection_changed()
        fm._selection_changed()
        self.assertEqual(fm.pending_main.icao24, "aaa")


class TestFppdRestart(unittest.TestCase):
    """Saving FPP's LED Panels page restarts fppd in place: same pid, and no
    plugin hooks run. It comes back with the overlay off, so a
    daemon that does not notice draws into nothing while reporting it is fine."""

    def attached(self, uptime):
        out = OverlayOutput("LED Panels")
        out.uptime = uptime
        clock = self.clock = [1000.0]

        class Session:
            def get(self, url, timeout=None):
                if out.uptime is None:
                    raise requests.ConnectionError("fppd is down")

                class Reply:
                    def raise_for_status(self):
                        pass

                    def json(self):
                        return {"uptimeTotalSeconds": out.uptime}
                return Reply()
        out.session = Session()
        out._monotonic = lambda: clock[0]
        out._attached = True
        out._fppd_start = out._fppd_started()
        return out

    def test_steady_fppd_is_not_stale(self):
        out = self.attached(100)
        self.clock[0], out.uptime = 1010.0, 110
        self.assertFalse(out.stale())

    def test_restart_is_noticed(self):
        out = self.attached(100)
        self.clock[0], out.uptime = 1010.0, 4
        self.assertTrue(out.stale())

    def test_restart_is_noticed_even_when_uptime_has_caught_up(self):
        out = self.attached(5)
        self.clock[0], out.uptime = 1030.0, 12
        self.assertTrue(out.stale())

    def test_fppd_being_down_waits_for_it_to_return(self):
        out = self.attached(100)
        self.clock[0], out.uptime = 1010.0, None
        self.assertFalse(out.stale())

    def test_closed_is_stale(self):
        out = self.attached(100)
        out.close()
        self.assertTrue(out.stale())

    def daemon(self, **behaviour):
        class Output:
            width, height, opens, enables, fail = 64, 32, 0, 0, False
            pushed = []
            def open(self):
                if self.fail:
                    raise requests.ConnectionError("fppd is down")
                self.opens += 1
            def close(self):
                pass
            def stale(self):
                return True
            def enable(self):
                self.enables += 1
            def push(self, frame):
                self.pushed.append(len(frame))
        fm = daemon({"IdleMode": "clock"})
        fm.output = Output()
        fm.attach()
        fm.draw(1000.0)
        return fm

    def test_daemon_reattaches_at_the_new_size_and_turns_the_overlay_back_on(self):
        fm = self.daemon()
        fm.output.width, fm.output.height = 192, 96
        fm.reattach_if_stale()
        fm.draw(1001.0)
        self.assertEqual((fm.output.opens, fm.output.enables), (2, 2))
        self.assertEqual(fm.output.pushed[-1], 192 * 96 * 3)
        self.assertEqual(fm.renderer.layout.rows, 4)

    def test_daemon_keeps_trying_while_fppd_is_down(self):
        fm = self.daemon()
        fm.output.fail = True
        fm.reattach_if_stale()
        self.assertFalse(fm.attached)
        self.assertIn("fppd is down", fm.last_error)
        fm.output.fail = False
        fm.reattach_if_stale()
        self.assertTrue(fm.attached)
        self.assertEqual(fm.last_error, "")

    def test_daemon_waits_for_an_fpp_that_is_slow_to_start(self):
        fm = self.daemon()
        fm.attached, fm.output.fail, fm.next_check = False, True, 0.0
        fm.sky.fetch = lambda: self.fail("polled with nothing to draw on")
        fm.next_settings = fm.next_purge = time.time() + 50
        with mock.patch("flightmatrix.daemon.Settings.load", lambda: fm.cfg):
            fm.tick(time.time())
            self.assertTrue(fm.running)
            self.assertIn("FPP: waiting for it", fm.last_error)
            fm.output.fail, fm.next_check = False, 0.0
            fm.next_poll = time.time() + 50
            fm.tick(time.time())
        self.assertTrue(fm.attached)
        self.assertEqual(fm.last_error, "")

    def test_a_status_file_deleted_by_a_logout_comes_back(self):
        fm = daemon()
        del fm.write_state  # use the real one
        fm.output, fm.renderer, fm.attached = FakeOutput(), Renderer(64, 32), True
        fm.next_settings = fm.next_purge = fm.next_poll = time.time() + 50
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "fpp-FlightMatrix" / "state.json"
            with mock.patch("flightmatrix.daemon.state_file", lambda: path), \
                    mock.patch("flightmatrix.daemon.Settings.load", lambda: fm.cfg):
                fm.next_check = 0.0
                fm.tick(time.time())
                self.assertEqual(json.loads(path.read_text())["overlay_model"], "LED Panels")


class TestSinglePanelUnchanged(unittest.TestCase):
    """Hashes of 64x32 frames from the renderer as it was before walls could
    scale. A single P5 panel must keep looking exactly the same."""

    def check(self, frame, expected):
        self.assertEqual(hashlib.sha256(frame).hexdigest()[:16], expected)

    def test_flight(self):
        self.check(Renderer(64, 32).render_flight(sample(), INFO, now=0.0), "2fa3d6fdb2642212")
        # A lone panel has nowhere to list other flights.
        self.check(Renderer(64, 32).render_flight(sample(), INFO, now=0.0, others=OTHERS),
                   "2fa3d6fdb2642212")

    def test_mid_scroll(self):
        self.check(Renderer(64, 32).render_flight(sample(), FlightInfo("DAL1234"), now=3.0),
                   "7575ff27e2824d0e")

    def test_clock(self):
        now = time.mktime((2026, 2, 1, 19, 40, 0, 0, 0, -1))
        self.check(Renderer(64, 32, clock_24=False).render_idle("clock", now=now),
                   "c9837f47b64b5abd")
        self.check(Renderer(64, 32).render_idle("clock", now=now, label="OPENSKY LIMIT"),
                   "9bf3258ee1910ae3")

    def test_test_pattern(self):
        self.check(Renderer(64, 32).render_test_pattern(), "3539453177c910ca")


class TestWalls(unittest.TestCase):
    def test_documented_layouts(self):
        # wall size -> main flight scale, (list x, y, scale, rows) or None
        for size, scale, listing in (
                ((64, 32), 1, None), ((128, 64), 2, None), ((32, 16), 1, None),
                ((320, 64), 2, (128, 0, 1, 9)),
                ((192, 96), 2, (0, 64, 1, 4)),
                ((192, 128), 3, (0, 96, 1, 4)),
                ((320, 192), 5, (0, 160, 2, 2)),
                ((160, 96), 2, (0, 64, 1, 4))):
            with self.subTest(size=size):
                plan = plan_layout(*size)
                self.assertEqual(plan.main.scale, scale)
                got = plan.listing and (plan.listing.x, plan.listing.y,
                                        plan.listing.scale, plan.rows)
                self.assertEqual(got, listing)

    def test_blocks_stay_on_the_wall_and_apart(self):
        for w, h in WALLS:
            with self.subTest(size=(w, h)):
                plan = plan_layout(w, h)
                blocks = [plan.main] + ([plan.listing] if plan.listing else [])
                for b in blocks:
                    self.assertLessEqual(b.x + b.width * b.scale, w)
                    self.assertLessEqual(b.y + b.height * b.scale, h)
                if plan.listing:
                    m = plan.main
                    self.assertTrue(plan.listing.x >= m.x + m.width * m.scale
                                    or plan.listing.y >= m.y + m.height * m.scale)
                    self.assertGreaterEqual(plan.rows, 2)

    def test_every_wall_renders(self):
        for w, h in WALLS:
            with self.subTest(size=(w, h)):
                r = Renderer(w, h)
                for frame in (r.render_flight(sample(), INFO, now=3.0, others=OTHERS),
                              r.render_idle("clock", now=1770000000, label="OPENSKY LIMIT"),
                              r.render_test_pattern()):
                    self.assertEqual(len(frame), w * h * 3)
                    self.assertTrue(any(frame))

    def test_main_block_is_a_clean_enlargement(self):
        # Every pixel of a 2x2 P5 wall is the 64x32 frame's pixel, doubled.
        small = Renderer(64, 32).render_flight(sample(), INFO, now=0.0)
        big = Renderer(128, 64).render_flight(sample(), INFO, now=0.0)
        for y in range(64):
            for x in range(128):
                i, j = (y * 128 + x) * 3, (y // 2 * 64 + x // 2) * 3
                self.assertEqual(big[i:i + 3], small[j:j + 3])

    def test_list_draws_only_in_its_own_area(self):
        for w, h in WALLS:
            plan = plan_layout(w, h)
            if not plan.listing:
                continue
            with self.subTest(size=(w, h)):
                r = Renderer(w, h)
                without = r.render_flight(sample(), INFO, now=0.0)
                with_list = r.render_flight(sample(), INFO, now=0.0, others=OTHERS)
                self.assertNotEqual(without, with_list)
                m = plan.main
                for y in range(m.height * m.scale):
                    i, n = y * w * 3, m.width * m.scale * 3
                    self.assertEqual(without[i:i + n], with_list[i:i + n])

    def test_unchanged_frame_is_not_redrawn(self):
        r = Renderer(320, 192)
        first = r.render_flight(sample(), INFO, now=0.0, others=OTHERS)
        self.assertIs(r.render_flight(sample(), INFO, now=0.05, others=OTHERS), first)
        self.assertIsNot(r.render_idle("blank", now=0.1), first)

    def test_short_panel_scrolls_the_details_into_one_line(self):
        r = Renderer(32, 16)
        frames = {r.render_flight(sample(), INFO, now=t / 4) for t in range(80)}
        self.assertGreater(len(frames), 10)


def png(width, height, kind, rows, depth=8, extra=b""):
    """A PNG from raw rows, each already starting with its filter byte."""
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, kind, 0, 0, 0))
            + b"".join(chunk(t, d) for t, d in (extra or []))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


class TestPng(unittest.TestCase):
    def test_palette_with_transparency(self):
        data = png(4, 1, 3, [b"\x00\x1b"], depth=2, extra=[
            (b"PLTE", bytes((1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12))), (b"tRNS", b"\x00\x80")])
        self.assertEqual(decode_png(data)[2],
                         [(1, 2, 3, 0), (4, 5, 6, 128), (7, 8, 9, 255), (10, 11, 12, 255)])

    def test_every_filter_undoes_to_the_same_row(self):
        # Two grey rows of 10 20 30, the second stored with each filter in turn.
        first = bytes((0, 10, 20, 30))
        for second in ((0, 10, 20, 30), (1, 10, 10, 10), (2, 0, 0, 0), (3, 5, 5, 5), (4, 0, 0, 0)):
            pixels = decode_png(png(3, 2, 0, [first, bytes(second)]))[2]
            self.assertEqual([q[0] for q in pixels[3:]], [10, 20, 30], second)

    def test_junk_is_refused(self):
        good = png(3, 1, 0, [b"\x00\x01\x02\x03"])
        for bad in (b"", b"<html>503</html>", good[:30], good[:-30], png(9999, 1, 0, [b"\x00"]),
                    png(1, 1, 3, [b"\x00\x05"], extra=[(b"PLTE", b"\x01\x02\x03")])):
            with self.assertRaises(ValueError):
                decode_png(bad)


SPACE = plan_layout(192, 96).logo_space


class TestLogos(unittest.TestCase):
    RED = png(2, 2, 2, [b"\x00" + b"\xff\x00\x00" * 2] * 2)

    def setUp(self):
        self.source = pathlib.Path(tempfile.mkdtemp())
        self.cache = pathlib.Path(tempfile.mkdtemp())

    def logos(self, enabled=True, **files):
        for code, data in files.items():
            (self.source / f"{code}.png").write_bytes(data)
        return Logos(self.cache, enabled=enabled, source=self.source)

    def test_prepared_once_then_kept(self):
        logos = self.logos(DAL=self.RED)
        self.assertIsNone(logos.cached("DAL", SPACE))
        self.assertTrue(logos.needs_load("DAL", SPACE))
        self.assertEqual(logos.load("DAL", SPACE), Logo(b"\xff\x00\x00" * 1600))
        self.assertFalse(logos.needs_load("DAL", SPACE))
        # A new daemon finds it on disk.
        self.assertEqual(self.logos().cached("DAL", SPACE), Logo(b"\xff\x00\x00" * 1600))

    def test_airline_without_a_logo(self):
        self.assertFalse(self.logos().needs_load("ZZZ", SPACE))

    def test_unreadable_logo_is_not_tried_again_and_again(self):
        logos = self.logos(DAL=b"<html>")
        self.assertIsNone(logos.load("DAL", SPACE))
        self.assertFalse(logos.needs_load("DAL", SPACE))

    def test_only_airline_codes_become_paths(self):
        (self.source / "N35.png").write_bytes(self.RED)
        for code in ("", "../", "dal", "DALX", "N35", "DAL\n"):
            self.assertFalse(self.logos().needs_load(code, SPACE), code)
        self.assertEqual([airline_code(c) for c in ("DAL1234", "SKW3291 ", "N355TH", "")],
                         ["DAL", "SKW", "", ""])

    def test_turned_off(self):
        self.assertFalse(self.logos(enabled=False, DAL=self.RED).needs_load("DAL", SPACE))

    @unittest.skipUnless(LOGO_DIR.is_dir(), "logos ship in the published repo only")
    def test_shipped_logos_are_readable(self):
        files = sorted(LOGO_DIR.glob("*.png"))
        self.assertGreater(len(files), 1000)
        for path in files:
            self.assertRegex(path.name, r"^[A-Z]{3}\.png$")
        for path in files[::60]:
            prepare(path.read_bytes(), SPACE)

    def test_name_logos_also_get_a_wide_version(self):
        name = png(8, 2, 2, [b"\x00" + b"\xff\x00\x00" * 8] * 2)
        logo = self.logos(QXE=name).load("QXE", SPACE)
        self.assertEqual((len(logo.square), len(logo.wide)), (40 * 40 * 3, 84 * 28 * 3))
        # Survives the trip to disk, replacing what an older plugin left there.
        old = self.cache / "logos" / "QXE-40-v1.rgb"
        old.write_bytes(b"old")
        self.logos().load("QXE", SPACE)
        self.assertFalse(old.exists())
        self.assertEqual(self.logos().cached("QXE", SPACE), logo)

    @staticmethod
    def one(*pixels, width=1):
        """Prepared pixels, before any scaling."""
        return [tuple(round(c) for c in p) for row in _over_black(width, list(pixels)) for p in row]

    def test_dark_logos_are_brightened_and_bright_ones_left_alone(self):
        self.assertGreater(min(self.one((0, 0, 0, 255))[0]), 120)
        r, g, b = self.one((0, 50, 120, 255))[0]
        self.assertTrue(b == 255 and b > g > r)  # brighter, still blue
        self.assertEqual(self.one((255, 170, 0, 255)), [(255, 170, 0)])
        # Dark with a bright part, like the UPS shield, is readable already.
        shield = self.one(*[(0, 0, 0, 255)] * 3, (255, 200, 0, 255), width=2)
        self.assertEqual(shield[0], (0, 0, 0))

    def test_trimmed_and_placed(self):
        clear, white = (0, 0, 0, 0), (255, 255, 255, 255)
        # A 2x1 mark inside a transparent 4x3 image.
        rows = _over_black(4, [clear] * 5 + [white] * 2 + [clear] * 5)
        out = _fit(rows, 4, 4)
        self.assertEqual([out[y * 12] for y in range(4)], [0, 255, 255, 0])
        # In a box with width to spare it sits against the right edge.
        out = _fit(rows, 6, 2)
        self.assertEqual([out[x * 3] for x in range(6)], [0, 0, 255, 255, 255, 255])


class TestLogoOnTheWall(unittest.TestCase):
    def test_which_walls_have_room(self):
        for size, logo in (((64, 32), 0), ((128, 64), 0), ((192, 96), 40), ((192, 128), 0),
                           ((320, 192), 0), ((320, 160), 60), ((256, 128), 59), ((160, 96), 28)):
            self.assertEqual(plan_layout(*size).logo_size, logo, size)

    def test_wide_box_on_a_3x3_wall(self):
        self.assertEqual((SPACE.size, SPACE.wide_w, SPACE.wide_h), (40, 84, 28))

    def test_drawn_top_right_without_touching_anything_else(self):
        dot = b"\x01\x02\x03"
        for wall_w, wall_h in WALLS:
            space = plan_layout(wall_w, wall_h).logo_space
            if not space:
                continue
            square = Logo(dot * space.size ** 2)
            wide = Logo(square.square, dot * (space.wide_w * space.wide_h))
            for logo, w, h in ((square, space.size, space.size), (wide, space.wide_w, space.wide_h)):
                with self.subTest(wall=(wall_w, wall_h), logo=(w, h)):
                    r = Renderer(wall_w, wall_h)
                    plain = r.render_flight(sample(), INFO, now=0.0, others=OTHERS)
                    frame = r.render_flight(sample(), INFO, now=0.0, others=OTHERS, logo=logo)
                    right = r.layout.main.width * r.layout.main.scale
                    for y in range(wall_h):
                        i = y * wall_w * 3
                        want = bytearray(plain[i:i + wall_w * 3])
                        if y < h:
                            want[(right - w) * 3:right * 3] = dot * w
                        self.assertEqual(frame[i:i + wall_w * 3], bytes(want))

    def test_long_route_uses_the_square_and_scrolls_beside_it(self):
        r = Renderer(192, 96)
        info = FlightInfo("DAL1234", origin="A" * 12, destination="B" * 12, found=True)
        logo = Logo(b"\x01\x02\x03" * 1600, b"\x04\x05\x06" * (84 * 28))
        for now in (0.0, 2.5, 4.0):
            frame = r.render_flight(sample(), info, now=now, logo=logo)
            for y in range(40):
                self.assertFalse(any(frame[(y * 192 + 148) * 3:(y * 192 + 152) * 3]))
                self.assertEqual(frame[(y * 192 + 152) * 3:(y * 192 + 192) * 3], logo.square[:120])

    def test_wrong_size_logo_is_ignored(self):
        r = Renderer(192, 96)
        self.assertEqual(r.render_flight(sample(), INFO, now=0.0, logo=Logo(b"abc", b"def")),
                         r.render_flight(sample(), INFO, now=0.0))

    def test_daemon_prepares_then_shows_the_main_flights_logo(self):
        fm = daemon()
        fm.renderer = Renderer(192, 96)
        fm.selector.current = sample("DAL503")
        fm.logos = Logos(pathlib.Path(tempfile.mkdtemp()))
        fm.logos.needs_load = lambda code, space: True
        fm._pick_logo()
        self.assertEqual((fm.logo, fm.pending_logo), (None, "DAL"))
        prepared = []
        fm.logos.load = lambda code, space: prepared.append(f"{code}{space.size}")
        fm.logos.needs_load = lambda code, space: not prepared
        fm.logos.cached = lambda code, space: prepared[0] if prepared and code == "DAL" else None
        fm.load_logo()
        self.assertEqual((fm.logo, fm.pending_logo), ("DAL40", ""))
        fm.logos.needs_load = Logos(pathlib.Path(tempfile.mkdtemp())).needs_load
        fm.selector.current = sample("N355TH")
        fm._pick_logo()
        self.assertEqual((fm.logo, fm.pending_logo), (None, ""))


class TestSanta(unittest.TestCase):
    """Against a cut-down copy of the format NORAD served on 2026-12-24."""

    NOW = calendar.timegm((2026, 12, 25, 4, 0, 0))
    ALWAYS = "0000-01-01T00:00:00Z/9999-12-31T24:00:00Z"
    FLIGHT = "2026-12-24T11:00:00Z/2026-12-25T10:14:15Z"

    def files(self):
        leg = "2026-12-25T03:58:15Z/2026-12-25T04:01:15Z"
        # On the equator, moving east from longitude 0 at 500 m/s.
        samples = [n for t in range(0, 601, 6) for n in (t, 6378137.0, t * 500.0, 0.0, 0, 500, 0)]
        return {
            "Santa.js": "addRootCZMLData(" + json.dumps([
                {"id": "document", "version": "1.0"},
                {"id": "document", "document": [
                    {"interval": "0000-01-01T00:00:00Z/2026-12-25T03:44:00Z", "string": "old.js"},
                    {"interval": "2026-12-25T03:44:00Z/9999-12-31T24:00:00Z", "string": "now.js"},
                ]}]) + ");",
            "old.js": 'addCZMLData([{"id": "Santa", "name": "Santa"}]);',
            "now.js": "addCZMLData(" + json.dumps([
                {"id": "Santa", "position": {"epoch": "2026-12-25T03:58:20.2798953161109Z",
                                             "cartesianVelocity": samples}},
                {"id": "route",
                 "status": [{"interval": self.FLIGHT, "string": "flying"}],
                 "presents": [{"interval": self.FLIGHT, "epoch": "2026-12-24T11:00:00Z",
                               "number": [0, 0, 83655, 8365500000]}],
                 "previous": [{"interval": leg, "string": "Montr\u00e9al, Quebec, Canada"}],
                 "next": [{"interval": leg, "string": "Radisson, Quebec, Canada"}],
                 "remainingTime": [{"interval": leg, "epoch": "2026-12-25T03:58:15Z",
                                    "number": [0, 180, 180, 0]}]}]) + ");"}

    def tracker(self, files=None):
        self.served = files = self.files() if files is None else files
        self.calls = calls = []

        class Session:
            def get(self, url, timeout=None):
                name = url.rsplit("/", 1)[1]
                calls.append(name)
                if name not in files:
                    raise requests.ConnectionError("down")

                class Reply:
                    content = files[name].encode()

                    def raise_for_status(self):
                        pass
                return Reply()
        return SantaTracker(0.0, 0.0, session=Session())

    @staticmethod
    def update(tracker, now):
        """What the daemon does in the background, until there is nothing left to get."""
        while name := tracker.needed(now):
            try:
                tracker.accept(name, tracker.download(name), now)
            except (requests.RequestException, *BAD_ROUTE):
                tracker.failed(now)
        return tracker

    def locate(self, tracker, now):
        return self.update(tracker, now).locate(now)

    def test_norad_is_only_asked_around_christmas_eve(self):
        for day in ((2026, 12, 23, 23, 59, 0), (2026, 12, 26, 0, 0, 0), (2027, 7, 4, 12, 0, 0)):
            self.assertIsNone(self.locate(self.tracker(), calendar.timegm(day)))
            self.assertEqual(self.calls, [])
        self.assertEqual(self.tracker().needed(calendar.timegm((2027, 12, 24, 0, 0, 0))), "Santa.js")

    def test_reads_the_route(self):
        santa = self.locate(self.tracker(), self.NOW)
        self.assertEqual(santa.last_stop, "Montreal, Quebec, Canada")
        self.assertEqual(santa.next_stop, "Radisson, Quebec, Canada")
        self.assertAlmostEqual(santa.seconds_to_next, 75)
        self.assertEqual(santa.gifts, 6120000000)
        self.assertAlmostEqual(santa.distance_km, 49.9, delta=0.5)
        self.assertAlmostEqual(santa.bearing_deg, 90, delta=0.1)
        self.assertAlmostEqual(santa.speed_kmh, 1800, delta=5)

    def test_downloads_each_piece_once(self):
        tracker = self.tracker()
        for second in range(50):
            self.locate(tracker, self.NOW + second)
        self.assertEqual(self.calls, ["Santa.js", "now.js"])

    def test_no_santa_before_or_after_the_flight(self):
        self.assertIsNone(self.locate(self.tracker(), self.NOW - 86400))
        self.assertIsNone(self.locate(self.tracker(), self.NOW + 86400))

    def test_keeps_going_when_norad_stops_answering(self):
        tracker = self.tracker()
        self.locate(tracker, self.NOW)
        self.served.clear()
        tracker._index_at = 0
        self.assertIsNotNone(self.locate(tracker, self.NOW + 5))
        # And does not hammer the server while it is down.
        before = len(self.calls)
        self.locate(tracker, self.NOW + 6)
        self.assertEqual(len(self.calls), before)

    def test_nonsense_means_no_santa(self):
        good = self.files()
        for name in ("Santa.js", "now.js"):
            for bad in ("", "<html>", "f();", "f({});", 'f([{"id": "route", "status": 5}]);',
                        good[name].replace("now.js", "../../etc/passwd").replace("epoch", "x")):
                files = dict(good, **{name: bad})
                self.assertIsNone(self.locate(self.tracker(files), self.NOW), (name, bad[:40]))

    def test_every_wall_shows_him(self):
        santa = self.locate(self.tracker(), self.NOW)
        for w, h in WALLS:
            with self.subTest(size=(w, h)):
                r = Renderer(w, h)
                self.assertEqual(len(r.render_santa(santa, now=3.0)), w * h * 3)
                self.assertNotEqual(r.render_santa(santa, now=3.0), r.render_idle("blank", now=3.0))

    def test_portrait_is_the_size_asked_for(self):
        for size in (28, 40, 59):
            self.assertEqual(len(portrait(size)), size * size * 3)

    def test_he_overrides_flights_and_hands_back(self):
        fm = daemon({"SantaTracker": "1", "IdleMode": "release"})
        states, frames = [], []

        class Output:
            def enable(self):
                pass

            def push(self, frame):
                frames.append(frame)
        fm.write_state = lambda ac=None: states.append(fm.santa)
        fm.output, fm.renderer = Output(), Renderer(192, 96)
        fm.santa_tracker = self.update(self.tracker(), self.NOW)
        fm.selector.current = sample("DAL503")
        fm.track_santa(self.NOW)
        fm.draw(self.NOW, off_hours=True)
        self.assertEqual(frames[-1], Renderer(192, 96).render_santa(fm.santa, self.NOW))
        fm.santa_enabled = False
        fm.track_santa(self.NOW)
        fm.draw(self.NOW)
        self.assertEqual(frames[-1], Renderer(192, 96).render_flight(
            fm.selector.current, fm.info, self.NOW))
        self.assertEqual([s is None for s in states], [False, True])

    def test_numbers_hold_still_between_updates(self):
        fm = daemon({"SantaTracker": "1"})
        fm.write_state = lambda ac=None: None
        fm.santa_tracker = self.update(self.tracker(), self.NOW)
        fm.track_santa(self.NOW)
        first = fm.santa
        fm.track_santa(self.NOW + 0.1)
        self.assertIs(fm.santa, first)
        fm.track_santa(self.NOW + 0.3)
        self.assertGreater(fm.santa.gifts, first.gifts)

    def test_off_unless_asked_for(self):
        fm = daemon({})
        self.assertFalse(fm.santa_enabled or fm.demo_enabled)

    def test_demo_plays_all_the_way_through_and_repeats(self):
        demo = SantaDemo(40.0, -112.0)
        july = calendar.timegm((2027, 7, 4, 12, 0, 0))
        shots = [demo.locate(july + t) for t in range(465)]
        self.assertTrue(all(s and s.demo and s.next_stop and s.gifts and s.speed_kmh for s in shots))
        self.assertEqual(list(dict.fromkeys(s.last_stop.split(",")[0] for s in shots)),
                         ["Ottawa", "Albany", "Lakewood", "Niagara Falls", "Toronto"])
        self.assertEqual(demo.locate(july + 465), shots[0])

    def test_demo_without_its_file_shows_nothing(self):
        self.assertIsNone(SantaDemo(0, 0, path=pathlib.Path("missing.json")).locate(self.NOW))

    def test_real_santa_beats_the_demo_and_unticking_stops_it(self):
        fm = daemon({"SantaTracker": "1", "SantaDemo": "1"})
        fm.write_state = lambda ac=None: None
        fm.santa_tracker = self.update(self.tracker(), self.NOW)
        fm.track_santa(self.NOW)
        self.assertFalse(fm.santa.demo)
        fm.track_santa(self.NOW + 86400)
        self.assertTrue(fm.santa.demo)
        fm.demo_enabled = False
        fm.track_santa(self.NOW + 86401)
        self.assertIsNone(fm.santa)


class TestSetupPage(unittest.TestCase):
    def test_no_settings_fpp_already_has(self):
        page = (pathlib.Path(__file__).parent.parent / "content.php").read_text(encoding="utf-8")
        for name in migrate.RETIRED:
            self.assertNotIn(f'"{name}"', page)

    def test_every_checkbox_has_a_visible_label(self):
        # FPP uses a checkbox's title only in messages and never prints it.
        page = (pathlib.Path(__file__).parent.parent / "content.php").read_text(encoding="utf-8")
        boxes = re.findall(r'PrintSettingCheckbox\("[^"]+", "([^"]+)"', page)
        self.assertTrue(boxes)
        for name in boxes:
            self.assertIn(f'<label for="{name}">', page)


if __name__ == "__main__":
    unittest.main()
