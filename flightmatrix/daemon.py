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

from . import migrate
from .aeroapi import AeroAPI, FlightInfo
from .auth import OpenSkyAuth
from .logos import Logo, Logos
from .opensky import Aircraft, OpenSky, OpenSkyRateLimited, describe_error, network_down
from .output import OverlayError, OverlayOutput
from .render import Renderer, Theme, airline_code
from .santa import Santa, SantaDemo, SantaTracker
from .selector import Selector, SelectorConfig
from .settings import KM_PER_MILE, Settings, cache_dir, log_dir, pid_file, state_file
from .turn import take

log = logging.getLogger("flightmatrix")

# How often to check that fppd has not restarted underneath us.
FPPD_CHECK_SEC = 10
# How often Santa's numbers move. The gift count changes every frame otherwise,
# and each change is a full redraw.
SANTA_UPDATE_SEC = 0.25
# Gap between lookups for listed flights, and how slow one can be before the rest
# wait for the next poll. Each lookup holds up drawing, so they are spread out.
LIST_LOOKUP_SEC = 1.0
SLOW_LOOKUP_SEC = 5.0

# Longest we sleep in one go after a 429. If OpenSky asks for hours, we still
# re-check this often in case the budget frees up sooner.
RATE_LIMIT_RECHECK_CAP = 1800  # 30 minutes

PURGE_SEC = 86400
NO_LOCATION = "No location set. Set one on the Setup page, then press Restart."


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
        # Nothing can be looked up, or measured from, without knowing where we are.
        self.located = cfg.has_location()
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
            alt_ceiling_ft=cfg.float("AltCeilingFt"),
            prefer_airlines=cfg.bool("PreferAirlines")))
        self.aero = AeroAPI(
            api_key=cfg.str("AeroApiKey"),
            cache_dir=cache_dir(),
            cache_days=cfg.int("AeroApiCacheDays", 30),
            daily_cap=cfg.int("AeroApiDailyCap", 100),
            max_entries=cfg.int("AeroApiMaxEntries", 10000),
            enabled=cfg.bool("AeroApiEnabled"))

        self.output = OverlayOutput(cfg.overlay_model(), session=self.session,
                                    brightness=cfg.int("Brightness", 100))
        self.renderer: Renderer | None = None

        # OpenSky's authenticated budget is ~4000 credits/day, so anything under
        # ~22s cannot sustain 24/7 operation. Default to 30s and floor it there.
        self.poll_interval = max(30, cfg.int("PollIntervalSec", 30))
        self.frame_interval = 1.0 / max(1, cfg.int("Fps", 20))
        self.idle_mode = cfg.str("IdleMode", "blank").lower()

        self.info = FlightInfo(callsign="")
        # Runners-up for walls with room to list them.
        self.others: list[tuple[Aircraft, FlightInfo]] = []
        self.pending_lookups: list[Aircraft] = []
        self.logos = Logos(cache_dir(), enabled=cfg.bool("ShowLogos", True))
        self.logo: Logo | None = None
        self.pending_logo = ""  # airline code still to prepare
        self.santa_tracker = SantaTracker(cfg.float("Latitude"), cfg.float("Longitude"),
                                          session=self.session)
        self.santa_enabled = cfg.bool("SantaTracker")
        self.santa_demo = SantaDemo(cfg.float("Latitude"), cfg.float("Longitude"))
        self.demo_enabled = cfg.bool("SantaDemo")
        self.santa: Santa | None = None
        self._santa_at = 0.0
        self.last_poll: float = 0.0
        self.last_error: str = "" if self.located else NO_LOCATION
        self.overlay_enabled = False
        self.attached = False
        # When rate-limited, back off until this monotonic time before polling
        # again (capped per-recheck below), and remember it for the display.
        self.rate_limited_until: float = 0.0
        # Set when OpenSky's certificate looks "not yet valid", which means this
        # board's clock is behind rather than anything being wrong at OpenSky.
        self.clock_wrong = False
        # Set when this FPP cannot reach the internet at all.
        self.offline = False

    # -- lifecycle ---------------------------------------------------------

    def stop(self, *_) -> None:
        if not self.running:
            return  # already on the way out
        log.info("Stop requested")
        self.running = False
        # Leave at once, even out of a slow web request. run() still cleans up.
        raise SystemExit(0)

    def write_state(self, ac=None) -> None:
        state = {
            "pid": os.getpid(),
            "overlay_model": self.cfg.overlay_model(),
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
        if self.santa is not None:
            units = self.cfg.units()
            value = (self.santa.distance_km if units == "km"
                     else self.santa.distance_km / KM_PER_MILE)
            who = "Santa demo" if self.santa.demo else "Santa"
            state["flight"] = f"{who}, last seen over {self.santa.last_stop or 'the North Pole'}"
            state["distance"] = f"{value:,.0f} {units}"
        elif ac is not None:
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
        self.clock_wrong = False
        self.offline = False
        try:
            aircraft = self.sky.fetch()
            self.last_error = ""
            self.rate_limited_until = 0.0
        except OpenSkyRateLimited as exc:
            # Back off for the window OpenSky asked for (capped so we still
            # re-check periodically), and say so plainly instead of showing
            # "no traffic" as if the sky were empty.
            self.rate_limited_until = time.time() + min(exc.retry_after, RATE_LIMIT_RECHECK_CAP)
            mins = max(1, exc.retry_after // 60)
            self.last_error = f"OpenSky rate limit hit; backing off ~{mins} min (raise poll interval)"
            log.warning("OpenSky rate limited, retry after %ss", exc.retry_after)
            aircraft = []
        except requests.RequestException as exc:
            if "certificate is not yet valid" in str(exc):
                # Boards without a battery-backed clock boot with an old date and
                # rely on NTP. The raw SSL text hides that, so name the cause.
                self.clock_wrong = True
                self.last_error = (
                    f"FPP clock is wrong (it says {time.strftime('%Y-%m-%d %H:%M')}). "
                    "Check the NTP server in FPP Settings > Time: use a plain hostname "
                    "such as pool.ntp.org, without https://")
            else:
                self.offline = network_down(exc)
                self.last_error = f"OpenSky: {describe_error(exc)}"
            log.warning("OpenSky poll failed: %s", self.last_error)
            # Feed the selector nothing rather than returning early, so the grace
            # timer still runs and a stale aircraft eventually clears.
            aircraft = []

        current = self.selector.update(aircraft)
        if current is None:
            self.info = FlightInfo(callsign="")
        elif current.callsign and current.callsign != self.info.callsign:
            self.info = self.aero.lookup(current)
        else:
            # Same flight. Its climb or descent may since have settled which leg
            # this is, and looking again at what is saved is free.
            info = self.aero.cached(current)
            if info.found:
                self.info = info

        self._list_others()
        self._pick_logo()
        self.write_state(current)

    def _pick_logo(self) -> None:
        """Use the main flight's logo if we have it, otherwise queue it."""
        self.logo, self.pending_logo = None, ""
        space = self.renderer.layout.logo_space if self.renderer else None
        if space is None or self.selector.current is None:
            return
        code = airline_code(self.selector.current.callsign)
        self.logo = self.logos.cached(code, space)
        if self.logos.needs_load(code, space):
            self.pending_logo = code

    def load_logo(self) -> None:
        code, self.pending_logo = self.pending_logo, ""
        self.logo = self.logos.load(code, self.renderer.layout.logo_space)

    def _list_others(self) -> None:
        # Show what is cached now and queue the rest. The main flight has already
        # been looked up by this point, so it gets first call on the daily cap.
        rows = self.renderer.layout.rows if self.renderer else 0
        self.others = [(ac, self.aero.cached(ac)) for ac in self.selector.others[:rows]]
        self.pending_lookups = [ac for ac, _ in self.others if self.aero.needs_lookup(ac)]

    def look_up_next(self) -> None:
        """Look up one listed flight and fill in its row."""
        started = time.monotonic()
        self.aero.lookup(self.pending_lookups.pop(0))
        self.others = [(ac, self.aero.cached(ac)) for ac, _ in self.others]
        if time.monotonic() - started > SLOW_LOOKUP_SEC:
            self.pending_lookups = []

    # -- panel -------------------------------------------------------------

    def attach(self) -> None:
        """Map the overlay buffer and size the renderer to whatever FPP reports."""
        self.output.close()
        self.output.open()
        self.renderer = Renderer(
            self.output.width, self.output.height,
            Theme(text=self.cfg.rgb("TextColor", (255, 255, 255)),
                  accent=self.cfg.rgb("AccentColor", (255, 170, 0))),
            units=self.cfg.units(),
            radius_km=self.radius_km,
            clock_24=self.cfg.str("ClockFormat", "12").strip() != "12")
        layout = self.renderer.layout
        log.info("Wall is %dx%d: main flight at %dx, room to list %d more",
                 self.output.width, self.output.height, layout.main.scale, layout.rows)
        self._list_others()
        self._pick_logo()
        self.overlay_enabled = False
        self.attached = True

    def reattach_if_stale(self) -> None:
        if self.attached and not self.output.stale():
            return
        if self.attached:
            log.info("fppd restarted or rebuilt the overlay model, reattaching")
        self.attached = False
        try:
            self.attach()
            self.last_error = "" if self.located else NO_LOCATION
        except (OverlayError, OSError) as exc:
            # RequestException is an OSError. fppd is probably still coming up.
            log.warning("Could not reattach to the overlay model, will retry: %s", exc)
            self.last_error = f"Waiting for FPP: {exc}"

    def track_santa(self, now: float) -> None:
        if not self.located:
            return
        if self.santa is not None and self.santa.demo and not self.demo_enabled:
            self.santa = None
            self.write_state(self.selector.current)
        if (self.santa_enabled or self.demo_enabled) and 0 <= now - self._santa_at < SANTA_UPDATE_SEC:
            return
        self._santa_at = now
        was = self.santa is not None
        self.santa = self.santa_tracker.locate(now) if self.santa_enabled else None
        if self.santa is None and self.demo_enabled:
            # The real one always comes first.
            self.santa = self.santa_demo.locate(now)
        else:
            self.santa_demo.rewind()
        if was != (self.santa is not None):
            log.info("Santa is %s", "being shown instead of flights"
                     + (" (demo)" if self.santa.demo else "")
                     if self.santa else "not being shown, back to flights")
            self.write_state(self.selector.current)

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        log.info("FlightMatrix starting, model=%s poll=%ss fps=%s",
                 self.cfg.overlay_model(), self.poll_interval, self.cfg.int("Fps", 20))

        try:
            self.attach()
        except (OverlayError, requests.RequestException) as exc:
            log.error("Cannot attach to the overlay model: %s", exc)
            self.last_error = str(exc)
            self.write_state()
            self.forget_pid()
            return 1

        self.write_state()  # so the Setup page can tell it is up
        next_poll = 0.0
        next_purge = 0.0
        next_check = time.time() + FPPD_CHECK_SEC
        last_lookup = 0.0  # monotonic
        try:
            while self.running:
                now = time.time()
                active = self._within_active_hours(now)
                self.track_santa(now)
                if now >= next_purge:
                    self.aero.purge_expired()
                    next_purge = now + PURGE_SEC
                if self.santa is not None or not self.located:
                    # Flights are hidden, so do not spend OpenSky or AeroAPI on them.
                    if now >= next_poll:
                        self.write_state()
                        next_poll = now + self.poll_interval
                elif active and now >= next_poll:
                    self.poll()
                    # After a 429, wait out the backoff window before polling
                    # again; otherwise the normal interval.
                    if self.rate_limited_until > now:
                        next_poll = self.rate_limited_until
                    else:
                        next_poll = now + self.poll_interval

                if self.santa is None and self.pending_lookups and time.monotonic() - last_lookup >= LIST_LOOKUP_SEC:
                    self.look_up_next()
                    last_lookup = time.monotonic()
                elif self.pending_logo:
                    self.load_logo()

                if now >= next_check or next_check - now > FPPD_CHECK_SEC:
                    # The second test covers the clock being set back.
                    self.reattach_if_stale()
                    # Read live, so the Santa checkboxes work without a Restart.
                    live = Settings.load()
                    self.santa_enabled = live.bool("SantaTracker")
                    self.demo_enabled = live.bool("SantaDemo")
                    next_check = time.time() + FPPD_CHECK_SEC

                if self.attached:
                    try:
                        self.draw(now, off_hours=not active)
                    except requests.RequestException as exc:
                        # Only enabling or releasing the overlay talks to fppd.
                        log.warning("FPP stopped answering, will reattach: %s", exc)
                        self.attached = False

                # Sleep the remainder of the frame, never a negative amount.
                time.sleep(max(0.0, self.frame_interval - (time.time() - now)))
        finally:
            self.shutdown()
        return 0

    def _within_active_hours(self, now: float) -> bool:
        lt = time.localtime(now)
        return self.cfg.is_active(lt.tm_hour * 60 + lt.tm_min)

    def draw(self, now: float, off_hours: bool = False) -> None:
        # Outside the configured active hours, behave as if nothing is overhead
        # (we deliberately are not polling) so the panel idles instead of showing
        # a stale aircraft.
        current = None if off_hours or self.santa else self.selector.current

        idle_mode = self.idle_mode
        if not self.located and idle_mode == "blank":
            idle_mode = "clock"  # a blank panel would not say what is missing

        if current is None and self.santa is None and idle_mode == "release":
            # Give the panel back so sequences can use it while nothing is overhead.
            if self.overlay_enabled:
                self.output.clear()
                self.output.disable()
                self.overlay_enabled = False
            return

        if not self.overlay_enabled:
            self.output.enable()
            self.overlay_enabled = True

        if self.santa is not None:
            frame = self.renderer.render_santa(self.santa, now)
        elif current is None:
            # Distinguish "genuinely nothing overhead" from off-hours, a wrong
            # clock, no network or OpenSky rate-limiting us - all would look like empty sky.
            if not self.located:
                label = "SET LOCATION"
            elif off_hours:
                label = "OFF HOURS"
            elif self.rate_limited_until > now:
                label = "OPENSKY LIMIT"
            elif self.clock_wrong:
                label = "CHECK CLOCK"
            elif self.offline:
                label = "NO NETWORK"
            else:
                label = None
            frame = self.renderer.render_idle(idle_mode, now, label=label)
        else:
            frame = self.renderer.render_flight(current, self.info, now, others=self.others,
                                                logo=self.logo)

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
        self.forget_pid()

    @staticmethod
    def forget_pid() -> None:
        # After a restart the file already belongs to the next daemon.
        try:
            if pid_file().read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file().unlink()
        except OSError:
            pass


def main() -> int:
    # Launched by fppd, so drop any of its files and sockets that came along. Held
    # open, they could stop fppd from restarting.
    os.closerange(3, 1024)
    setup_logging()
    try:
        turn = take()  # held until this process exits
        if turn is None:
            log.error("Another FlightMatrix is still using the panel, giving up")
            return 1
        migrate.run()
        return FlightMatrix(Settings.load()).run()
    except Exception:
        log.exception("FlightMatrix stopped unexpectedly")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
