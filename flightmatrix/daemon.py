"""The FlightMatrix loop.

Two clocks, deliberately decoupled. Data polling runs on the OpenSky interval
(15s or so, rate limits are real), while rendering runs at the configured frame
rate so scrolling text stays smooth between polls. Everything the render tick
needs is local state, so a slow or failed poll never stutters the display.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import signal
import time

import requests

from .aeroapi import AeroAPI, FlightInfo
from .auth import OpenSkyAuth
from .opensky import OpenSky
from .output import OverlayError, OverlayOutput
from .render import Renderer, Theme
from .selector import Selector, SelectorConfig
from .settings import KM_PER_MILE, Settings, cache_dir, log_dir, pid_file, state_file

log = logging.getLogger("flightmatrix")


def setup_logging() -> None:
    handler = logging.handlers.WatchedFileHandler(str(log_dir() / "plugin-fpp-FlightMatrix.log"))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # FPP rotates the log directory itself; no rotation is configured here on
    # purpose, per the plugin guidelines.


class FlightMatrix:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.running = True
        self.session = requests.Session()

        self.auth = OpenSkyAuth(cfg.str("OpenSkyClientId"), cfg.str("OpenSkyClientSecret"),
                                session=self.session)
        # One canonical radius in km, whatever unit the user typed it in.
        self.radius_km = cfg.radius_km()
        self.sky = OpenSky(self.auth, cfg.float("Latitude"), cfg.float("Longitude"),
                           self.radius_km, session=self.session)
        self.selector = Selector(SelectorConfig(
            latitude=cfg.float("Latitude"),
            longitude=cfg.float("Longitude"),
            radius_km=self.radius_km,
            alt_floor_ft=cfg.float("AltFloorFt"),
            alt_ceiling_ft=cfg.float("AltCeilingFt")))
        self.aero = AeroAPI(
            api_key=cfg.str("AeroApiKey"),
            cache_dir=cache_dir(),
            cache_days=cfg.int("AeroApiCacheDays", 30),
            daily_cap=cfg.int("AeroApiDailyCap", 100),
            max_entries=cfg.int("AeroApiMaxEntries", 10000),
            enabled=cfg.bool("AeroApiEnabled"))

        self.output = OverlayOutput(cfg.str("OverlayModel"), session=self.session)
        self.renderer: Renderer | None = None

        self.poll_interval = max(5, cfg.int("PollIntervalSec", 15))
        self.frame_interval = 1.0 / max(1, cfg.int("Fps", 20))
        self.idle_mode = cfg.str("IdleMode", "blank").lower()

        self.info = FlightInfo(callsign="")
        self.last_poll: float = 0.0
        self.last_error: str = ""
        self.overlay_enabled = False

    # -- lifecycle ---------------------------------------------------------

    def stop(self, *_) -> None:
        log.info("Stop requested")
        self.running = False

    def write_state(self, ac=None) -> None:
        state = {
            "pid": os.getpid(),
            "overlay_model": self.cfg.str("OverlayModel"),
            "flight": "",
            "distance": "",
            "last_poll": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.last_poll))
                         if self.last_poll else "",
            "token_expires": time.strftime("%H:%M:%S", time.localtime(self.auth.expires_at))
                             if self.auth.expires_at else ("anonymous" if self.auth.anonymous else ""),
            "aero_queries_today": self.aero.queries_today(),
            "aero_daily_cap": self.aero.daily_cap,
            "last_error": self.last_error,
        }
        if ac is not None:
            # Match the panel headline (ICAO callsign form, e.g. "SKW 3004")
            # rather than the raw IATA-airline + callsign ("OO SKW3004").
            state["flight"] = (self.renderer._headline(ac, self.info)
                               if self.renderer else ac.callsign)
            # Reported in the unit the user configured, not the internal km.
            units = self.cfg.units()
            value = ac.distance_km if units == "km" else ac.distance_km / KM_PER_MILE
            state["distance"] = f"{value:.1f} {units}"

        try:
            path = state_file()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            # Rename so the status page never reads a half-written file.
            tmp.replace(path)
        except OSError as exc:
            log.warning("Could not write the state file: %s", exc)

    # -- work --------------------------------------------------------------

    def poll(self) -> None:
        self.last_poll = time.time()
        try:
            aircraft = self.sky.fetch()
            self.last_error = ""
        except requests.RequestException as exc:
            self.last_error = f"OpenSky: {exc}"
            log.warning("OpenSky poll failed: %s", exc)
            # Feed the selector nothing rather than returning early, so the grace
            # timer still runs and a stale aircraft eventually clears.
            aircraft = []

        current = self.selector.update(aircraft)
        if current is None:
            self.info = FlightInfo(callsign="")
        elif current.callsign and current.callsign != self.info.callsign:
            self.info = self.aero.lookup(current.callsign)

        self.write_state(current)

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        # The daemon writes its own pid file. Capturing it from the launching
        # shell is fragile (background-job vs child pid), so make the process
        # that actually knows its pid the one that records it.
        try:
            pid_file().write_text(str(os.getpid()), encoding="utf-8")
        except OSError as exc:
            log.warning("Could not write the pid file: %s", exc)

        log.info("FlightMatrix starting, model=%s poll=%ss fps=%s",
                 self.cfg.str("OverlayModel"), self.poll_interval, self.cfg.int("Fps", 20))

        try:
            self.output.open()
        except (OverlayError, requests.RequestException) as exc:
            log.error("Cannot attach to the overlay model: %s", exc)
            self.last_error = str(exc)
            self.write_state()
            return 1

        self.renderer = Renderer(
            self.output.width, self.output.height,
            Theme(text=self.cfg.rgb("TextColor", (255, 255, 255)),
                  accent=self.cfg.rgb("AccentColor", (255, 170, 0))),
            units=self.cfg.units(),
            radius_km=self.radius_km)

        next_poll = 0.0
        try:
            while self.running:
                now = time.time()
                if now >= next_poll:
                    self.poll()
                    next_poll = now + self.poll_interval

                self.draw(now)

                # Sleep the remainder of the frame, never a negative amount.
                time.sleep(max(0.0, self.frame_interval - (time.time() - now)))
        finally:
            self.shutdown()
        return 0

    def draw(self, now: float) -> None:
        current = self.selector.current

        if current is None and self.idle_mode == "release":
            # Give the panel back so sequences can use it while nothing is overhead.
            if self.overlay_enabled:
                self.output.clear()
                self.output.disable()
                self.overlay_enabled = False
            return

        if not self.overlay_enabled:
            self.output.enable()
            self.overlay_enabled = True

        if current is None:
            frame = self.renderer.render_idle(self.idle_mode, now)
        else:
            frame = self.renderer.render_flight(current, self.info, now)

        try:
            self.output.push(frame)
        except OverlayError as exc:
            log.error("Frame push failed: %s", exc)
            self.last_error = str(exc)
            self.running = False

    def shutdown(self) -> None:
        log.info("FlightMatrix stopping")
        try:
            self.output.clear()
            self.output.disable()
        except requests.RequestException as exc:
            log.warning("Could not release the overlay model: %s", exc)
        self.output.close()
        self.write_state()
        try:
            pid_file().unlink(missing_ok=True)
        except OSError:
            pass


def main() -> int:
    setup_logging()
    cfg = Settings.load()
    return FlightMatrix(cfg).run()


if __name__ == "__main__":
    raise SystemExit(main())
