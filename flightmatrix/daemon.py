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
from .logos import is_default_logo, logo_for_operator
from .opensky import OpenSky, OpenSkyRateLimited
from .output import OverlayError, OverlayOutput
from .render import AIRLINE_CALLSIGN, Renderer, Theme
from .selector import Selector, SelectorConfig
from .settings import KM_PER_MILE, Settings, cache_dir, log_dir, pid_file, preview_file, state_file

log = logging.getLogger("flightmatrix")

# Longest we sleep in one go after a 429. If OpenSky asks for hours, we still
# re-check this often in case the budget frees up sooner.
RATE_LIMIT_RECHECK_CAP = 1800  # 30 minutes

# Throttle for the status-page preview PNG, independent of the render/output
# rate (Fps, up to 20/s by default). A live preview does not need to update
# faster than a human can look at it, and PNG-encoding every rendered frame
# would be pure overhead on top of the actual panel push.
PREVIEW_INTERVAL_SEC = 1.0


def setup_logging() -> None:
    handler = logging.handlers.WatchedFileHandler(str(log_dir() / "plugin-fpp-FlightMatrix.log"))
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # FPP rotates the log directory itself; no rotation is configured here on
    # purpose, per the plugin guidelines.


def resolve_location(cfg: Settings, session: requests.Session) -> tuple[float, float]:
    """The (latitude, longitude) the daemon should actually use.

    UseFppLocation defaults on (see settings.DEFAULTS): FPP already has the
    show's location in its own System Settings, so reading that instead of
    the plugin's manual Latitude/Longitude means one less thing to enter for
    the common case of a display living wherever the rest of the show does.
    Falls back to the manual values - same as UseFppLocation being off - if
    FPP's own location can't be read at all, so a transient local API hiccup
    at startup costs a wrong-ish location rather than a daemon that never
    comes up.
    """
    if cfg.bool("UseFppLocation", True):
        try:
            api_base = "http://127.0.0.1/api"
            lat_resp = session.get(f"{api_base}/settings/Latitude", timeout=5)
            lon_resp = session.get(f"{api_base}/settings/Longitude", timeout=5)
            return float(lat_resp.json()["value"]), float(lon_resp.json()["value"])
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            log.warning("Could not read FPP's system location, falling back to the "
                       "manually entered Latitude/Longitude", exc_info=exc)
    return cfg.float("Latitude"), cfg.float("Longitude")


class FlightMatrix:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.running = True
        self.session = requests.Session()

        self.auth = OpenSkyAuth(cfg.str("OpenSkyClientId"), cfg.str("OpenSkyClientSecret"),
                                session=self.session)
        # One canonical radius in km, whatever unit the user typed it in.
        self.radius_km = cfg.radius_km()
        latitude, longitude = resolve_location(cfg, self.session)
        self.sky = OpenSky(self.auth, latitude, longitude, self.radius_km, session=self.session)
        self.selector = Selector(SelectorConfig(
            latitude=latitude,
            longitude=longitude,
            radius_km=self.radius_km,
            alt_floor_ft=cfg.float("AltFloorFt"),
            alt_ceiling_ft=cfg.float("AltCeilingFt"),
            prefer_airlines=cfg.bool("PreferAirlines", False)))
        self.aero = AeroAPI(
            api_key=cfg.str("AeroApiKey"),
            cache_dir=cache_dir(),
            cache_days=cfg.int("AeroApiCacheDays", 30),
            daily_cap=cfg.int("AeroApiDailyCap", 100),
            max_entries=cfg.int("AeroApiMaxEntries", 10000),
            enabled=cfg.bool("AeroApiEnabled"))

        self.output = OverlayOutput(cfg.str("OverlayModel"), session=self.session,
                                    brightness=cfg.int("Brightness", 100))
        self.renderer: Renderer | None = None

        # OpenSky's authenticated budget is ~4000 credits/day, so anything under
        # ~22s cannot sustain 24/7 operation. Default to 30s and floor it there.
        self.poll_interval = max(30, cfg.int("PollIntervalSec", 30))
        self.frame_interval = 1.0 / max(1, cfg.int("Fps", 20))
        self.idle_mode = cfg.str("IdleMode", "blank").lower()

        self.info = FlightInfo(callsign="")
        # The current flight's airline mark, resolved once per newly-tracked
        # callsign (see poll()) rather than the render hot path - a flat RGB
        # buffer ready for Renderer.render_flight to blit (the real logo, or
        # the bundled default one - see logos.logo_for_operator), or None for
        # a GA tail number or nothing currently tracked.
        self.current_logo: bytes | None = None
        # Which size (if any) to fetch logo_for_operator at, set from the real
        # panel geometry once self.output is open (see run()) - 0 until then,
        # so an operator's mark is simply not fetched rather than guessed at.
        self.logo_size: int = 0
        self.last_poll: float = 0.0
        self.last_error: str = ""
        self.overlay_enabled = False
        # When rate-limited, back off until this monotonic time before polling
        # again (capped per-recheck below), and remember it for the display.
        self.rate_limited_until: float = 0.0
        self.last_preview_write: float = 0.0
        # Set by the SIGUSR1 handler below (see the "Refresh" button on the
        # status page) - checked once per main-loop iteration since a signal
        # handler has no business doing the actual work itself.
        self.refresh_requested: bool = False

    # -- lifecycle ---------------------------------------------------------

    def stop(self, *_) -> None:
        log.info("Stop requested")
        self.running = False

    def request_refresh(self, *_) -> None:
        log.info("Refresh requested")
        self.refresh_requested = True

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

    def _write_preview(self) -> None:
        """Snapshot the in-memory frame buffer to disk for the status page.

        The frame the status page's live preview shows is exactly what was
        just rendered - self.renderer.canvas, the same in-memory Canvas
        draw() just built and is about to push to the real overlay model -
        not a separate render pass and not read back from the model itself.
        """
        try:
            png = self.renderer.canvas.to_png()
            path = preview_file()
            tmp = path.with_suffix(".png.tmp")
            tmp.write_bytes(png)
            tmp.replace(path)
        except OSError as exc:
            log.warning("Could not write the preview file: %s", exc)

    # -- work --------------------------------------------------------------

    def poll(self) -> None:
        self.last_poll = time.time()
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
            self.last_error = f"OpenSky: {exc}"
            log.warning("OpenSky poll failed: %s", exc)
            # Feed the selector nothing rather than returning early, so the grace
            # timer still runs and a stale aircraft eventually clears.
            aircraft = []

        current = self.selector.update(aircraft)
        if current is None:
            self.info = FlightInfo(callsign="")
            self.current_logo = None
        elif current.callsign and current.callsign != self.info.callsign:
            self.info = self.aero.lookup(current.callsign)
            # Same operator code the headline is derived from (see
            # render.Renderer._headline) - a GA tail number does not match
            # and never even attempts a lookup, real or cached-negative.
            m = AIRLINE_CALLSIGN.match(current.callsign.strip())
            if m and self.logo_size:
                self.current_logo = logo_for_operator(m.group(1), cache_dir() / "airline_logos",
                                                       self.session, size=self.logo_size)
                if is_default_logo(self.current_logo, self.logo_size):
                    log.info("No real logo for %s; showing the default mark", m.group(1))
                else:
                    log.info("Logo for %s: %s", m.group(1),
                            "found" if self.current_logo else "none available")
            else:
                self.current_logo = None

        self.write_state(current)

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGUSR1, self.request_refresh)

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
            radius_km=self.radius_km,
            clock_24=self.cfg.str("ClockFormat", "12").strip() != "12",
            show_logo=self.cfg.bool("ShowLogo", True))
        # Single source of truth for which size (if any) to fetch
        # logo_for_operator at - the renderer already folds panel geometry
        # and the ShowLogo setting into this one decision (see
        # render.logo_size_for), so poll() just reads it back rather than
        # recomputing it and risking the two disagreeing.
        self.logo_size = self.renderer.logo_size

        next_poll = 0.0
        try:
            while self.running:
                now = time.time()
                active = self._within_active_hours(now)
                # Consumed either way, even off-hours - a queued refresh
                # firing whenever active hours eventually resume would be a
                # surprise, and "no API calls off-hours" is a documented
                # guarantee this should not quietly break.
                refresh_now = self.refresh_requested
                self.refresh_requested = False
                if active and (refresh_now or now >= next_poll):
                    if refresh_now:
                        # Drop the sticky pick so this poll's selector.update()
                        # treats it like a fresh sighting and picks whatever is
                        # nearest right now (see selector.py's SWITCH_MARGIN_KM)
                        # instead of just re-confirming the same aircraft.
                        self.selector.current = None
                    self.poll()
                    # After a 429, wait out the backoff window before polling
                    # again; otherwise the normal interval - a manual refresh
                    # resets the schedule the same way a normal poll does, so
                    # the next automatic one is a full interval out from now
                    # rather than arriving early.
                    if self.rate_limited_until > now:
                        next_poll = self.rate_limited_until
                    else:
                        next_poll = now + self.poll_interval

                self.draw(now, off_hours=not active)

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
        current = None if off_hours else self.selector.current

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
            # Distinguish "genuinely nothing overhead" from off-hours or from
            # OpenSky rate-limiting us - both previously looked like empty sky.
            if off_hours:
                label = "OFF HOURS"
            elif self.rate_limited_until > now:
                label = "OPENSKY LIMIT"
            else:
                label = None
            frame = self.renderer.render_idle(self.idle_mode, now, label=label)
        else:
            frame = self.renderer.render_flight(current, self.info, now, logo=self.current_logo)

        if now - self.last_preview_write >= PREVIEW_INTERVAL_SEC:
            self._write_preview()
            self.last_preview_write = now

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
        try:
            preview_file().unlink(missing_ok=True)
        except OSError:
            pass


def main() -> int:
    setup_logging()
    cfg = Settings.load()
    return FlightMatrix(cfg).run()


if __name__ == "__main__":
    raise SystemExit(main())
