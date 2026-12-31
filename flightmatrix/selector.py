"""Pick which aircraft the wall should be showing.

The naive "nearest wins" rule flaps badly: two aircraft a similar distance out
swap places every poll and the display becomes unreadable. So the current pick is
sticky. It is only displaced by something meaningfully closer, and it survives a
missed poll before being dropped, which also rides out the gaps in OpenSky
coverage.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .opensky import Aircraft, bearing_deg, haversine_km
from .render import airline_code

# A challenger has to be this much closer before it takes the display over.
SWITCH_MARGIN_KM = 5.0
# How many poll intervals an aircraft may go unreported before it is dropped. Over
# two, or it would be gone before the poll after a missed one could bring it back.
HOLD_POLLS = 2.5

# Operators whose callsigns look like an airline's (EJA512) but are not one, from
# the FAA's list of designators. Anything not listed counts as an airline.
NOT_AIRLINES = frozenset((
    # private jets, charter and aircraft management
    "ASP", "CBC", "CNS", "CTF", "CYO", "EJA", "EJM", "FWK", "HUE", "JCY", "JRE", "JTL", "KFB",
    "KNT", "KOW", "LXJ", "MVJ", "PFT", "PGR", "SAH", "SBE", "SIS", "SWW", "SYB", "TCN", "TIV",
    "TTE", "TWY", "VJA", "VJT", "WUP", "XFL", "XLJ", "XSR", "YEL",
    # companies flying their own aircraft
    "IDD", "LBQ", "PWR", "SGO",
    # flight schools, and services that lend private flights a callsign
    "CXK", "DCM", "EPI", "FFL",
    # government, military, firefighting and volunteers
    "ADA", "CAP", "NGF", "PAT", "RCH", "TKR", "XCN",
))

log = logging.getLogger(__name__)


def is_airline(ac: Aircraft) -> bool:
    """Passenger or cargo airline, going by the callsign. Tail numbers are not."""
    code = airline_code(ac.callsign or "")
    return bool(code) and code not in NOT_AIRLINES


@dataclass
class SelectorConfig:
    latitude: float
    longitude: float
    radius_km: float
    alt_floor_ft: float
    alt_ceiling_ft: float
    # An airline in range always beats anything else, however close. Distance
    # still decides between two aircraft of the same kind.
    prefer_airlines: bool = False
    # How long something may go unreported before it is dropped.
    hold_sec: float = 30 * HOLD_POLLS


class Selector:
    def __init__(self, config: SelectorConfig):
        self.config = config
        self.current: Aircraft | None = None
        self._last_seen: float = 0.0
        # Everything else in range, best first, for walls with room to list it.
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

    def expire(self, now: float) -> bool:
        """Drop whatever has gone unreported too long. True if anything changed.

        Called between polls as well, since the next one can be half an hour away
        when OpenSky is limiting us."""
        changed = False
        if self.others and now - self._others_seen > self.config.hold_sec:
            self.others, changed = [], True
        if self.current is not None and now - self._last_seen > self.config.hold_sec:
            log.debug("Dropping %s, not seen for %.0fs", self._label(self.current), now - self._last_seen)
            self.current, changed = None, True
            if self.others:
                self.current, self._last_seen = self.others.pop(0), self._others_seen
        return changed

    def forget(self) -> None:
        self.current, self.others = None, []

    def _candidates(self, aircraft: list[Aircraft]) -> list[Aircraft]:
        candidates = [ac for ac in (self._annotate(a) for a in aircraft) if self._eligible(ac)]
        # Best first, which with prefer_airlines puts every airline ahead of the
        # rest. The list of other flights is in this order too.
        candidates.sort(key=lambda a: (not self._preferred(a), a.distance_km))
        return candidates

    def _preferred(self, ac: Aircraft) -> bool:
        return self.config.prefer_airlines and is_airline(ac)

    def _update_others(self, candidates: list[Aircraft], now: float) -> None:
        # An empty poll is as likely a failed one as an empty sky, so hold the
        # list for as long as the current aircraft.
        if candidates:
            self.others = candidates
            self._others_seen = now
        elif now - self._others_seen > self.config.hold_sec:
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
            elif now - self._last_seen > self.config.hold_sec:
                log.debug("Dropping %s, not seen for %.0fs", self._label(self.current), now - self._last_seen)
                self.current = None

        if not candidates:
            return

        best = candidates[0]
        if self.current is None:
            self.current = best
            self._last_seen = now
            log.debug("Now tracking %s at %.1f km", self._label(best), best.distance_km)
        elif best.icao24 != self.current.icao24 and self._displaces(best, self.current):
            log.debug("Switching from %s (%.1f km) to %s (%.1f km)",
                     self._label(self.current), self.current.distance_km,
                     self._label(best), best.distance_km)
            self.current = best
            self._last_seen = now

    def _displaces(self, challenger: Aircraft, current: Aircraft) -> bool:
        if self._preferred(challenger) != self._preferred(current):
            # One is an airline and the other is not. No distance margin needed.
            return self._preferred(challenger)
        return challenger.distance_km < current.distance_km - SWITCH_MARGIN_KM

    @staticmethod
    def _label(ac: Aircraft) -> str:
        return ac.callsign or ac.icao24 or "unknown"
