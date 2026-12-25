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

# A challenger has to be this much closer before it takes the display over.
SWITCH_MARGIN_KM = 5.0
# How long the current aircraft may go unreported before it is dropped.
GRACE_SEC = 30.0

log = logging.getLogger(__name__)


@dataclass
class SelectorConfig:
    latitude: float
    longitude: float
    radius_km: float
    alt_floor_ft: float
    alt_ceiling_ft: float


class Selector:
    def __init__(self, config: SelectorConfig):
        self.config = config
        self.current: Aircraft | None = None
        self._last_seen: float = 0.0
        # Everything else in range, nearest first, for walls with room to list it.
        self.others: list[Aircraft] = []
        self._others_seen: float = 0.0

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
        candidates = self._candidates(aircraft)
        self._update_current(candidates, now)
        self._update_others(candidates, now)
        return self.current

    def _candidates(self, aircraft: list[Aircraft]) -> list[Aircraft]:
        candidates = [ac for ac in (self._annotate(a) for a in aircraft) if self._eligible(ac)]
        candidates.sort(key=lambda a: a.distance_km)
        return candidates

    def _update_others(self, candidates: list[Aircraft], now: float) -> None:
        # An empty poll is as likely a failed one as an empty sky, so hold the
        # list for the same grace period as the current aircraft.
        if candidates:
            self.others = candidates
            self._others_seen = now
        elif now - self._others_seen > GRACE_SEC:
            self.others = []
        current = self.current.icao24 if self.current else None
        self.others = [a for a in self.others if a.icao24 != current]

    def _update_current(self, candidates: list[Aircraft], now: float) -> None:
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
            return

        nearest = candidates[0]
        if self.current is None:
            self.current = nearest
            self._last_seen = now
            log.info("Now tracking %s at %.1f km", self._label(nearest), nearest.distance_km)
        elif (nearest.icao24 != self.current.icao24
                and nearest.distance_km < self.current.distance_km - SWITCH_MARGIN_KM):
            log.info("Switching from %s (%.1f km) to %s (%.1f km)",
                     self._label(self.current), self.current.distance_km,
                     self._label(nearest), nearest.distance_km)
            self.current = nearest
            self._last_seen = now

    @staticmethod
    def _label(ac: Aircraft) -> str:
        return ac.callsign or ac.icao24 or "unknown"
