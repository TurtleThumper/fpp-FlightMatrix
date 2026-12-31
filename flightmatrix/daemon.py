"""The FlightMatrix loop.

Two clocks, deliberately decoupled. Data polling runs on the OpenSky interval,
while rendering runs at the configured frame rate so scrolling text stays smooth.
Web requests run on a background thread (worker.py) and everything the render tick
needs is local state, so a slow or failed request never stutters the display.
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
from .problems import Problems
from .render import Renderer, Theme, airline_code
from .santa import BAD_ROUTE, Santa, SantaDemo, SantaTracker, in_season
from .selector import HOLD_POLLS, Selector, SelectorConfig
from .settings import (KM_PER_MILE, FppSettings, Settings, cache_dir, forget_pid, log_dir, pid_file,
                       read_fpp, state_file)
from .turn import take
from .worker import Worker

log = logging.getLogger("flightmatrix")

# How often to check that fppd has not restarted underneath us.
FPPD_CHECK_SEC = 10
# How often to reread the location and time format from FPP.
FPP_SETTINGS_SEC = 60
# How often Santa's numbers move. The gift count changes every frame otherwise,
# and each change is a full redraw.
SANTA_UPDATE_SEC = 0.25
# Gap between lookups for listed flights, and how slow one can be before the rest
# wait for the next poll, so a struggling FlightAware does not hold up positions.
LIST_LOOKUP_SEC = 1.0
SLOW_LOOKUP_SEC = 5.0

# Longest we sleep in one go after a 429. If OpenSky asks for hours, we still
# re-check this often in case the budget frees up sooner.
RATE_LIMIT_RECHECK_CAP = 1800  # 30 minutes

# Longest wait between polls while OpenSky cannot be reached.
BACKOFF_CAP = 300

PURGE_SEC = 86400
NO_LOCATION = "not a valid position. Set the latitude and longitude in FPP's settings."


def setup_logging() -> None:
    handler = logging.handlers.WatchedFileHandler(str(log_dir() / "plugin-fpp-FlightMatrix.log"))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # FPP rotates the log directory itself; no rotation is configured here on
    # purpose, per the plugin guidelines.


class FlightMatrix:
    def __init__(self, cfg: Settings, worker: Worker | None = None):
        self.cfg = cfg
        self.running = True
        self.worker = worker or Worker()
        self.problems = Problems()
        # FPP's own location and time format. None until it has answered.
        self.fpp: FppSettings | None = None
        # For the worker. Drawing has its own.
        self.web = requests.Session()

        self.auth = OpenSkyAuth(cfg.str("OpenSkyClientId"), cfg.str("OpenSkyClientSecret"),
                                session=self.web)
        # One canonical radius in km, whatever unit the user typed it in.
        self.radius_km = cfg.radius_km()
        self.poll_interval = cfg.limited("PollIntervalSec")
        self.sky = OpenSky(self.auth, 0.0, 0.0, self.radius_km, session=self.web)
        self.selector = Selector(SelectorConfig(
            latitude=0.0,
            longitude=0.0,
            radius_km=self.radius_km,
            alt_floor_ft=cfg.float("AltFloorFt"),
            alt_ceiling_ft=cfg.float("AltCeilingFt"),
            prefer_airlines=cfg.bool("PreferAirlines"),
            hold_sec=self.poll_interval * HOLD_POLLS))
        self.aero = AeroAPI(
            api_key=cfg.str("AeroApiKey"),
            cache_dir=cache_dir(),
            cache_days=cfg.int("AeroApiCacheDays", 30),
            daily_cap=cfg.int("AeroApiDailyCap", 100),
            max_entries=cfg.int("AeroApiMaxEntries", 10000),
            enabled=cfg.bool("AeroApiEnabled"),
            session=self.web)

        self.output = OverlayOutput(cfg.overlay_model(), brightness=cfg.int("Brightness", 100))
        self.renderer: Renderer | None = None

        self.frame_interval = 1.0 / cfg.limited("Fps")
        self.idle_mode = cfg.str("IdleMode").lower()

        self.info = FlightInfo(callsign="")
        # Runners-up for walls with room to list them.
        self.others: list[tuple[Aircraft, FlightInfo]] = []
        self.pending_main: Aircraft | None = None  # main flight still to look up
        self.pending_lookups: list[Aircraft] = []
        self.logos = Logos(cache_dir(), enabled=cfg.bool("ShowLogos", True))
        self.logo: Logo | None = None
        self.pending_logo = ""  # airline code still to prepare
        self.santa_tracker = SantaTracker(0.0, 0.0, session=self.web)
        self.santa_enabled = cfg.bool("SantaTracker")
        self.santa_demo = SantaDemo(0.0, 0.0)
        self.demo_enabled = cfg.bool("SantaDemo")
        self.santa: Santa | None = None
        self._santa_at = 0.0
        self.last_poll: float = 0.0
        self.failed_polls = 0
        self.next_poll = self.next_purge = self.next_check = self.next_settings = 0.0
        self.last_lookup = 0.0  # monotonic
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

    @property
    def last_error(self) -> str:
        return self.problems.text()

    @property
    def located(self) -> bool:
        # Nothing can be looked up, or measured from, without knowing where we are.
        return self.fpp is not None and self.fpp.located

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
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            # Rename so the status page never reads a half-written file.
            tmp.replace(path)
        except OSError as exc:
            log.warning("Could not write the state file: %s", exc)

    # -- work --------------------------------------------------------------

    def read_fpp_settings(self) -> None:
        def ask():
            try:
                return read_fpp(self.web)
            except (requests.RequestException, ValueError):
                return None
        self.worker.start(ask, self.use_fpp_settings)

    def use_fpp_settings(self, fpp: FppSettings | None) -> None:
        if fpp is None:
            # Carry on with what we have. Before the first answer there is nothing.
            if self.fpp is None:
                self.next_settings = time.time() + FPPD_CHECK_SEC
                self.problems.set("Location", "waiting for FPP to say where it is")
                self.write_state()
            return
        was, self.fpp = self.fpp, fpp
        if self.renderer:
            self.renderer.clock_24 = fpp.clock_24
        if fpp.located:
            self.problems.clear("Location")
        else:
            self.problems.set("Location", NO_LOCATION)
        if was is None or (was.latitude, was.longitude) != (fpp.latitude, fpp.longitude):
            log.info("Using FPP's location%s", ", which is still FPP's default (Falcon, Colorado)"
                     if fpp.default_location else "")
            for user in (self.sky, self.santa_tracker, self.santa_demo, self.selector.config):
                user.latitude, user.longitude = fpp.latitude, fpp.longitude
            self.selector.forget()
            self.next_poll = 0.0
            self._selection_changed()

    def poll(self) -> None:
        self.last_poll = time.time()
        # Set again once the answer is in.
        self.next_poll = self.last_poll + self.poll_interval

        def fetch():
            try:
                return self.sky.fetch()
            except (OpenSkyRateLimited, requests.RequestException) as exc:
                return exc
        self.worker.start(fetch, self._polled)

    def _polled(self, result) -> None:
        self.clock_wrong = self.offline = False
        self.rate_limited_until = 0.0
        # Nothing is fed to the selector after a failure, which holds what it has
        # for a while and then lets it go.
        aircraft: list[Aircraft] = []
        if isinstance(result, OpenSkyRateLimited):
            # Back off for the window OpenSky asked for (capped so we still
            # re-check periodically), and say so plainly instead of showing
            # "no traffic" as if the sky were empty.
            self.rate_limited_until = time.time() + min(result.retry_after, RATE_LIMIT_RECHECK_CAP)
            self.next_poll = max(self.next_poll, self.rate_limited_until)
            mins = max(1, result.retry_after // 60)
            self.problems.set("OpenSky", f"rate limit hit; backing off ~{mins} min "
                              "(raise the poll interval)", kind="limited")
        elif isinstance(result, Exception):
            self.failed_polls += 1
            self.next_poll = self.last_poll + max(self.poll_interval, min(
                BACKOFF_CAP, self.poll_interval * 2 ** min(self.failed_polls - 1, 10)))
            if "certificate is not yet valid" in str(result):
                # Boards without a battery-backed clock boot with an old date and
                # rely on NTP. The raw SSL text hides that, so name the cause.
                self.clock_wrong = True
                self.problems.set("OpenSky", (
                    f"FPP clock is wrong (it says {time.strftime('%Y-%m-%d %H:%M')}). "
                    "Check the NTP server in FPP Settings > Time: use a plain hostname "
                    "such as pool.ntp.org, without https://"), kind="clock")
            else:
                self.offline = network_down(result)
                self.problems.set("OpenSky", describe_error(result))
        else:
            aircraft = result
            self.failed_polls = 0
            self.problems.clear("OpenSky")

        self.selector.update(aircraft)
        self._selection_changed()

    def _selection_changed(self) -> None:
        """Catch up with the selector: route, list and logo."""
        current = self.selector.current
        if current is None or (self.pending_main is not None
                               and self.pending_main.callsign != current.callsign):
            self.pending_main = None
        if current is None:
            self.info = FlightInfo(callsign="")
        else:
            info = self.aero.cached(current)
            if info.callsign != self.info.callsign:
                self.info = info
                if self.aero.needs_lookup(current):
                    self.pending_main = current
            elif info.found:
                # Same flight. Its climb or descent may since have settled which leg
                # this is, and looking again at what is saved is free.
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
        space = self.renderer.layout.logo_space
        # The current flight may be another by the time it is ready.
        self.worker.start(lambda: self.logos.load(code, space), lambda _: self._pick_logo())

    def _list_others(self) -> None:
        # Show what is cached now and queue the rest. They wait for the main flight,
        # so it gets first call on the daily cap.
        rows = self.renderer.layout.rows if self.renderer else 0
        self.others = [(ac, self.aero.cached(ac)) for ac in self.selector.others[:rows]]
        self.pending_lookups = [ac for ac, _ in self.others if self.aero.needs_lookup(ac)]

    def look_up_next(self) -> None:
        """Look up the main flight if that is still to do, else one listed flight."""
        if self.pending_main is not None:
            ac, self.pending_main = self.pending_main, None
        else:
            ac = self.pending_lookups.pop(0)
        started = time.monotonic()

        def done(_info) -> None:
            self.last_lookup = time.monotonic()
            if self.aero.last_error:
                self.problems.set("FlightAware", self.aero.last_error)
            else:
                self.problems.clear("FlightAware")
            current = self.selector.current
            if current is not None:
                info = self.aero.cached(current)
                if info.found:
                    self.info = info
            self.others = [(other, self.aero.cached(other)) for other, _ in self.others]
            slow = self.last_lookup - started > SLOW_LOOKUP_SEC
            self.pending_lookups = [] if slow else [
                other for other in self.pending_lookups if self.aero.needs_lookup(other)]
            self.write_state(current)
        self.worker.start(lambda: self.aero.lookup(ac), done)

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
            clock_24=self.fpp is not None and self.fpp.clock_24)
        layout = self.renderer.layout
        log.info("Wall is %dx%d: main flight at %dx, room to list %d more",
                 self.output.width, self.output.height, layout.main.scale, layout.rows)
        self._list_others()
        self._pick_logo()
        if self.overlay_enabled:
            self.output.enable()  # fppd comes back from a restart with it off
        self.attached = True

    def reattach_if_stale(self) -> None:
        if self.attached and not self.output.stale():
            return
        if self.attached:
            log.info("fppd restarted or rebuilt the overlay model, reattaching")
        self.attached = False
        try:
            self.attach()
            self.problems.clear("FPP")
        except (OverlayError, OSError) as exc:
            # RequestException is an OSError. fppd is probably still coming up.
            self.problems.set("FPP", f"waiting for it: {exc}", kind="waiting")
        self.write_state(self.selector.current)

    def track_santa(self, now: float) -> None:
        if not self.located:
            return
        if self.santa is not None and self.santa.demo and not self.demo_enabled:
            self.santa = None
            self.write_state(self.selector.current)
        if (self.santa_enabled or self.demo_enabled) and 0 <= now - self._santa_at < SANTA_UPDATE_SEC:
            return
        self._santa_at = now
        self._update_santa_route(now)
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

    def _update_santa_route(self, now: float) -> None:
        name = self.santa_tracker.needed(now) if self.santa_enabled and not self.worker.busy else ""
        if not name:
            if not self.santa_enabled or not in_season(now):
                self.problems.clear("Santa")
            return

        def download():
            try:
                return self.santa_tracker.download(name)
            except (requests.RequestException, *BAD_ROUTE) as exc:
                return exc

        def done(result) -> None:
            try:
                if isinstance(result, Exception):
                    raise result
                self.santa_tracker.accept(name, result, now)
                self.problems.clear("Santa")
            except (requests.RequestException, *BAD_ROUTE) as exc:
                self.santa_tracker.failed(now)
                self.problems.set("Santa", "could not update his route, " + (
                    describe_error(exc) if isinstance(exc, requests.RequestException)
                    else "NORAD may have changed it"))
        self.worker.start(download, done)

    def start_next_job(self, now: float) -> None:
        """Give the worker whatever is most due, if it is free."""
        if self.worker.busy:
            return
        if now >= self.next_settings or self.next_settings - now > FPP_SETTINGS_SEC:
            self.next_settings = now + FPP_SETTINGS_SEC
            self.read_fpp_settings()
        elif now >= self.next_purge:
            self.next_purge = now + PURGE_SEC
            self.worker.start(self.aero.purge_expired, lambda _: None)
        elif not self.attached:
            pass  # no panel, so do not spend OpenSky or AeroAPI
        elif self.santa is not None or not self.located:
            # Flights are hidden, so do not spend anything on them either.
            if now >= self.next_poll:
                self.write_state()
                self.next_poll = now + self.poll_interval
        elif now >= self.next_poll and self._within_active_hours(now):
            self.poll()
        elif self.pending_main or (self.pending_lookups and time.monotonic()
                                   - self.last_lookup >= LIST_LOOKUP_SEC):
            self.look_up_next()
        elif self.pending_logo:
            self.load_logo()

    def tick(self, now: float) -> None:
        """One turn of the loop. Nothing in here waits for a website."""
        self.worker.finish()

        if now >= self.next_check or self.next_check - now > FPPD_CHECK_SEC:
            # The second test covers the clock being set back.
            self.reattach_if_stale()
            # Read live, so the Santa checkboxes work without a Restart.
            live = Settings.load()
            self.santa_enabled = live.bool("SantaTracker")
            self.demo_enabled = live.bool("SantaDemo")
            # Linux deletes a user's files in /dev/shm when their last login ends, so
            # someone leaving SSH as fpp takes the Status page's file with them.
            if not state_file().exists():
                self.write_state(self.selector.current)
            self.next_check = time.time() + FPPD_CHECK_SEC

        self.track_santa(now)
        if self.selector.expire(now):
            self._selection_changed()
        self.start_next_job(now)

        if self.attached:
            try:
                self.draw(now, off_hours=not self._within_active_hours(now))
            except requests.RequestException as exc:
                self.problems.set("FPP", f"stopped answering, will reattach: {exc}", kind="lost")
                self.attached = False

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        log.info("FlightMatrix starting, model=%s poll=%ss fps=%.0f",
                 self.cfg.overlay_model(), self.poll_interval, 1 / self.frame_interval)
        self.write_state()  # so the Setup page can tell it is up
        try:
            while self.running:
                now = time.time()
                self.tick(now)
                # Sleep the remainder of the frame, never a negative amount.
                time.sleep(max(0.0, min(self.frame_interval,
                                        self.frame_interval - (time.time() - now))))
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
        misplaced = self.fpp is not None and not self.fpp.located
        if misplaced and idle_mode == "blank":
            idle_mode = "clock"  # a blank panel would not say what is missing

        if current is None and self.santa is None and idle_mode == "release":
            # Give the panel back so sequences can use it while nothing is overhead.
            if self.overlay_enabled:
                self.output.clear()
                self.output.disable()
                self.overlay_enabled = False
            return

        if not self.overlay_enabled:
            # Noted first: Stop can arrive in between, and has to know to release it.
            self.overlay_enabled = True
            self.output.enable()

        if self.santa is not None:
            frame = self.renderer.render_santa(self.santa, now)
        elif current is None:
            # Distinguish "genuinely nothing overhead" from off-hours, a wrong
            # clock, no network or OpenSky rate-limiting us - all would look like empty sky.
            if misplaced or (self.fpp is not None and self.fpp.default_location):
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
            self.problems.set("FPP", str(exc))
            self.running = False

    def shutdown(self) -> None:
        log.info("FlightMatrix stopping")
        try:
            # In release mode something else may have the panel by now.
            if self.overlay_enabled:
                self.output.clear()
                self.output.disable()
        except requests.RequestException as exc:
            log.warning("Could not release the overlay model: %s", exc)
        self.output.close()
        self.write_state()
        forget_pid(pid_file())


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
