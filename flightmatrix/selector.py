"""Pick which aircraft the wall should be showing.

The naive "nearest wins" rule flaps badly: two aircraft a similar distance out
swap places every poll and the display becomes unreadable. So the current pick is
sticky. It is only displaced by something meaningfully closer, and it survives a
few polls of absence before being dropped, which also rides out the gaps in
OpenSky coverage.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .opensky import Aircraft, bearing_deg, haversine_km
from .render import AIRLINE_CALLSIGN

# A challenger has to be this much closer before it takes the display over.
SWITCH_MARGIN_KM = 5.0
# How long the current aircraft may go unreported before it is dropped.
GRACE_SEC = 30.0

log = logging.getLogger(__name__)


def _is_airline(ac: Aircraft) -> bool:
    # Same rule the headline already splits a callsign with (see
    # render.Renderer._headline) - an ICAO operator code (3 letters) plus a
    # flight number. GA tail numbers (N355TH) do not match.
    return bool(AIRLINE_CALLSIGN.match((ac.callsign or "").strip()))


@dataclass
class SelectorConfig:
    latitude: float
    longitude: float
    radius_km: float
    alt_floor_ft: float
    alt_ceiling_ft: float
    # When on, an in-range airline flight always wins the display over
    # personal/GA traffic, even if the GA aircraft is closer - and a
    # tracked airline flight is not given up for a closer GA aircraft
    # either. Distance still decides between two aircraft in the same
    # category (see update()).
    prefer_airlines: bool = False


class Selector:
    def __init__(self, config: SelectorConfig):
        self.config = config
        self.current: Aircraft | None = None
        self._last_seen: float = 0.0

    def _annotate(self, ac: Aircraft) -> Aircraft:
        ac.distance_km = haversine_km(
            self.config.latitude, self.config.longitude, ac.latitude, ac.longitude)
        ac.bearing_deg = bearing_deg(
            self.config.latitude, self.config.longitude, ac.latitude, ac.longitude)
        return ac

    def _eligible(self, ac: Aircraft) -> bool:
        if ac.on_ground:
            return False
        if ac.distance_km > self.config.radius_km:
            return False
        if not (self.config.alt_floor_ft <= ac.altitude_ft <= self.config.alt_ceiling_ft):
            return False
        return True

    def update(self, aircraft: list[Aircraft], now: float | None = None) -> Aircraft | None:
        """Feed a fresh poll in, get back the aircraft to display (or None)."""
        now = now if now is not None else time.time()
        candidates = [ac for ac in (self._annotate(a) for a in aircraft) if self._eligible(ac)]
        candidates.sort(key=lambda a: a.distance_km)

        # Refresh the held aircraft's position if it is still being reported.
        if self.current is not None:
            still_there = next((a for a in candidates if a.icao24 == self.current.icao24), None)
            if still_there is not None:
                self.current = still_there
                self._last_seen = now
            elif now - self._last_seen > GRACE_SEC:
                log.info("Dropping %s, not seen for %.0fs", self._label(self.current), now - self._last_seen)
                self.current = None

        if not candidates:
            return self.current

        # The pool a "nearest" gets picked from: airline traffic first when
        # preferring it and any is in range, otherwise every eligible
        # aircraft - so a lone GA aircraft still gets shown when nothing
        # commercial is around, rather than leaving the panel idle.
        prefer = self.config.prefer_airlines
        airline_candidates = [a for a in candidates if _is_airline(a)] if prefer else []
        pool = airline_candidates or candidates
        nearest = pool[0]

        if self.current is None:
            self.current = nearest
            self._last_seen = now
            log.info("Now tracking %s at %.1f km", self._label(nearest), nearest.distance_km)
            return self.current

        current_is_airline = _is_airline(self.current)

        if prefer and airline_candidates and not current_is_airline:
            # An airline flight is in range and the current pick is personal
            # (GA) traffic - commercial preference means it takes over
            # immediately, regardless of the usual distance margin.
            log.info("Switching from %s (personal) to %s (commercial) - preferring airline traffic",
                     self._label(self.current), self._label(nearest))
            self.current = nearest
            self._last_seen = now
        elif prefer and current_is_airline and not airline_candidates:
            # Preferring commercial traffic means a closer GA aircraft does
            # not bump an already-tracked airline flight - it keeps the
            # display until it actually leaves (the grace-period drop
            # above), not until something merely closer shows up.
            pass
        elif (nearest.icao24 != self.current.icao24
                and nearest.distance_km < self.current.distance_km - SWITCH_MARGIN_KM):
            log.info("Switching from %s (%.1f km) to %s (%.1f km)",
                     self._label(self.current), self.current.distance_km,
                     self._label(nearest), nearest.distance_km)
            self.current = nearest
            self._last_seen = now

        return self.current

    @staticmethod
    def _label(ac: Aircraft) -> str:
        return ac.callsign or ac.icao24 or "unknown"
