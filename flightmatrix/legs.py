"""Work out which leg of a flight number is the aircraft overhead.

Airlines use one flight number for several legs. SKW3828 flies Salt Lake to
Billings and back every evening, and on some days a number is a different route
altogether. AeroAPI answers with about two weeks of them, newest first, starting
with flights that have not happened yet. So the leg is chosen by when each one
flies and by what the aircraft is doing: one descending beside an airport is
arriving there, not leaving.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .opensky import Aircraft, bearing_deg, haversine_km

AIRPORT_FILE = Path(__file__).with_name("airports.csv")

DAY = 86400
# Close enough to an airport that climbing or descending says which end this is.
NEAR_KM = 120.0
TREND_FPM = 300.0


@dataclass(frozen=True)
class Leg:
    origin: str  # as shown on the panel, usually IATA
    destination: str
    origin_code: str  # as AeroAPI names it, usually ICAO
    destination_code: str
    aircraft_type: str
    airline: str
    off: float  # best known times: actual, else estimated, else scheduled
    on: float
    usual_off: float  # as scheduled
    usual_on: float
    departed: bool
    landed: bool

    @property
    def route(self) -> tuple[str, str]:
        return self.origin, self.destination


@lru_cache(maxsize=1)
def _airports() -> dict[str, tuple[float, float]]:
    found: dict[str, tuple[float, float]] = {}
    try:
        lines = AIRPORT_FILE.read_text(encoding="ascii").splitlines()
    except OSError:
        return found
    for line in lines:
        icao, iata, latitude, longitude = line.split(",")
        for code in (icao, iata):
            if code:
                found.setdefault(code, (float(latitude), float(longitude)))
    return found


def fits(leg: Leg, ac: Aircraft) -> bool:
    """False when the aircraft cannot sensibly be flying this leg. Anything
    uncertain, including an airport we have no position for, is True."""
    start, end = _airports().get(leg.origin_code), _airports().get(leg.destination_code)
    if start is None or end is None or start == end:
        return True
    here = (ac.latitude, ac.longitude)
    length = haversine_km(*start, *end)
    behind, ahead = haversine_km(*start, *here), haversine_km(*here, *end)
    if behind + ahead - length > max(200.0, 0.3 * length):
        return False  # far off the way between the two
    if min(behind, ahead) < NEAR_KM:
        if ac.vertical_rate_fpm < -TREND_FPM and behind < ahead:
            return False  # descending beside the origin
        if ac.vertical_rate_fpm > TREND_FPM and ahead < behind:
            return False  # climbing beside the destination
        return True
    turn = abs((ac.heading_deg - bearing_deg(*here, *end) + 180) % 360 - 180)
    return turn < 110  # not flying away from where it is going


def _only_route(legs: list[Leg]) -> Leg | None:
    """The most recent leg, if they all fly the same route."""
    return max(legs, key=lambda leg: leg.off) if len({leg.route for leg in legs}) == 1 else None


def _flies_at(leg: Leg, now: float) -> bool:
    """Whether this leg is usually in the air at this time of day."""
    early = 900
    since = (now - (leg.usual_off - early)) % DAY
    return since < leg.usual_on - leg.usual_off + early + 3600


def choose(legs: list[Leg], ac: Aircraft, now: float, recent: bool) -> Leg | None:
    """The leg this aircraft is flying, or None rather than a wrong answer.

    recent means the list was fetched lately enough to include this very flight.
    """
    # Airborne at this moment, as far as FlightAware knew.
    flying = [leg for leg in legs if leg.departed
              and leg.off - 300 <= now <= leg.on + (600 if leg.landed else 3600)]
    flying = [leg for leg in flying if fits(leg, ac)] or flying
    if flying:
        return max(flying, key=lambda leg: leg.off)

    possible = [leg for leg in legs if fits(leg, ac)]
    pick = _only_route(possible) or _only_route([leg for leg in possible if _flies_at(leg, now)])
    if pick is None and recent and possible:
        # Two routes both make sense. Take the one closest in time, if it is close.
        nearest = min(possible, key=lambda leg: abs(now - (leg.off + leg.on) / 2))
        if nearest.off - 3 * 3600 <= now <= nearest.on + 3 * 3600:
            pick = nearest
    return pick
