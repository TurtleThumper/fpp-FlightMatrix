"""OpenSky Network state-vector source.

Keep this module behind the small Aircraft/fetch() interface. Swapping in a local
dump1090/readsb feed later means writing a sibling module with the same two
symbols and nothing else in the plugin has to change.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import requests

from .auth import OpenSkyAuth

STATES_URL = "https://opensky-network.org/api/states/all"

EARTH_RADIUS_KM = 6371.0
M_TO_FT = 3.28084
MS_TO_KT = 1.94384

log = logging.getLogger(__name__)


def network_down(exc: requests.RequestException) -> bool:
    """Whether this FPP is offline, as opposed to OpenSky being down or refusing us.

    requests has no exception for it, so go by the system's own words."""
    return isinstance(exc, requests.ConnectionError) and any(words in str(exc) for words in (
        "Temporary failure in name resolution", "Name or service not known",
        "Network is unreachable", "No route to host"))


def describe_error(exc: requests.RequestException,
                   credential: str = "the OpenSky client ID and secret",
                   denied: tuple[int, ...] = (400, 401, 403)) -> str:
    """What went wrong, in words. The exception's own text has the whole URL in it,
    and that says where the user lives."""
    if exc.response is not None:
        status = exc.response.status_code
        hint = f", check {credential}" if status in denied else ""
        return f"HTTP {status}{hint}"
    if isinstance(exc, requests.exceptions.SSLError):
        return "secure connection failed, check this FPP's date and time"
    if isinstance(exc, requests.Timeout):
        return "timed out"
    if isinstance(exc, requests.ConnectionError):
        return "could not connect, check this FPP's network"
    return type(exc).__name__


class OpenSkyRateLimited(RuntimeError):
    """OpenSky returned HTTP 429. Carries the retry-after in seconds so the
    caller can back off instead of hammering (which is what exhausts the daily
    credit budget in the first place)."""

    def __init__(self, retry_after: int):
        super().__init__(f"OpenSky rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


@dataclass
class Aircraft:
    icao24: str
    callsign: str
    latitude: float
    longitude: float
    altitude_ft: float
    velocity_kt: float
    heading_deg: float
    vertical_rate_fpm: float
    on_ground: bool
    origin_country: str = ""
    # Filled in by the selector, relative to the configured home position.
    distance_km: float = 0.0
    bearing_deg: float = 0.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing from point 1 to point 2, degrees true."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def bounding_box(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    """(lamin, lomin, lamax, lomax) for a radius around a point.

    OpenSky only filters by box, so this is deliberately generous: the exact
    radius filter happens in the selector once real distances are known.
    """
    dlat = radius_km / 111.32
    # Longitude degrees shrink toward the poles. Clamp the cosine so a nonsense
    # latitude cannot produce a division by zero.
    dlon = radius_km / max(0.01, 111.32 * math.cos(math.radians(lat)))
    return (lat - dlat, lon - dlon, lat + dlat, lon + dlon)


class OpenSky:
    def __init__(self, auth: OpenSkyAuth, lat: float, lon: float, radius_km: float,
                 session: requests.Session | None = None):
        self.auth = auth
        self.latitude = lat
        self.longitude = lon
        self.radius_km = radius_km
        self.session = session or requests.Session()

    def fetch(self) -> list[Aircraft]:
        lamin, lomin, lamax, lomax = bounding_box(self.latitude, self.longitude, self.radius_km)
        params = {"lamin": lamin, "lomin": lomin, "lamax": lamax, "lomax": lomax}

        resp = self.session.get(STATES_URL, params=params, headers=self.auth.headers(), timeout=20)
        if resp.status_code == 401 and not self.auth.anonymous:
            # Token rejected before its stated expiry. Force one refresh and retry
            # once; a second failure is a real credentials problem, not staleness.
            log.warning("OpenSky returned 401, refreshing token and retrying")
            self.auth.invalidate()
            resp = self.session.get(STATES_URL, params=params, headers=self.auth.headers(), timeout=20)

        if resp.status_code == 429:
            # Daily credit budget or short-term rate limit exceeded. OpenSky tells
            # us how long to wait; honour it rather than polling into a wall.
            retry_after = resp.headers.get("X-Rate-Limit-Retry-After-Seconds") \
                or resp.headers.get("Retry-After") or "60"
            try:
                retry_after = int(retry_after)
            except (TypeError, ValueError):
                retry_after = 60
            raise OpenSkyRateLimited(retry_after)

        resp.raise_for_status()

        payload = resp.json()
        return [ac for ac in (self._parse(s) for s in (payload.get("states") or [])) if ac]

    @staticmethod
    def _parse(state: list) -> Aircraft | None:
        # State vector layout is documented at
        # https://openskynetwork.github.io/opensky-api/rest.html#response
        try:
            lon, lat = state[5], state[6]
            if lat is None or lon is None:
                return None
            # baro_altitude can be null on the ground or with a bad transponder;
            # geo_altitude is the fallback.
            alt_m = state[7] if state[7] is not None else state[13]
            return Aircraft(
                icao24=(state[0] or "").strip(),
                callsign=(state[1] or "").strip(),
                latitude=float(lat),
                longitude=float(lon),
                altitude_ft=float(alt_m) * M_TO_FT if alt_m is not None else 0.0,
                velocity_kt=float(state[9]) * MS_TO_KT if state[9] is not None else 0.0,
                heading_deg=float(state[10]) if state[10] is not None else 0.0,
                vertical_rate_fpm=float(state[11]) * M_TO_FT * 60.0 if state[11] is not None else 0.0,
                on_ground=bool(state[8]),
                origin_country=(state[2] or "").strip(),
            )
        except (IndexError, TypeError, ValueError):
            log.debug("Skipping malformed state vector: %r", state)
            return None
