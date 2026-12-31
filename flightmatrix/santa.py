"""Where Santa is, according to NORAD Tracks Santa.

This reads the route file behind the public map at https://www.noradsanta.org.
It is not a documented API, so it may move or change from one year to the next.
Anything unexpected here means "no Santa", never a crash, and the daemon goes
back to showing flights.

The route is a list of 15-minute pieces, only named as they become useful:
Santa.js says which piece covers when, and each piece carries Santa's positions,
the stops either side of now, and the running count of gifts.

NORAD is only asked on 24 and 25 December. Downloads are separate from locate(), so
the daemon can do them in the background while it draws.
"""

from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

from .opensky import bearing_deg, haversine_km

DEMO_FILE = Path(__file__).with_name("santa_demo.json")

ROUTE_URL = "https://route.noradsanta.org/"
INDEX_REFRESH_SEC = 1800
RETRY_SEC = 60
MAX_BYTES = 5_000_000

INDEX = "Santa.js"
# What a file that is not what we expect can raise.
BAD_ROUTE = (ValueError, KeyError, TypeError, IndexError, AttributeError, ZeroDivisionError)

_PIECE = re.compile(r"[A-Za-z0-9_-]+\.js")

log = logging.getLogger(__name__)


@dataclass
class Santa:
    last_stop: str
    next_stop: str
    seconds_to_next: float | None
    gifts: int | None
    distance_km: float
    bearing_deg: float
    speed_kmh: float
    demo: bool = False


def _unwrap(text: str) -> list[dict]:
    """The JSON inside a someFunction(...); wrapper."""
    data = json.loads(text[text.index("(") + 1:text.rindex(")")])
    if not isinstance(data, list):
        raise ValueError("route file is not a list")
    return [p for p in data if isinstance(p, dict)]


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(stamp: str) -> float:
    # NORAD writes more decimals than fromisoformat() takes.
    whole, _, fraction = stamp.rstrip("Z").partition(".")
    seconds = datetime.fromisoformat(whole).replace(tzinfo=timezone.utc).timestamp()
    return seconds + (float("0." + fraction) if fraction else 0.0)


def _during(entries: list[dict], now: float) -> dict | None:
    """The entry whose interval covers now. The stamps sort as plain text, which
    also copes with the years 0000 and 9999 that NORAD uses for "always"."""
    stamp = _stamp(now)
    for entry in entries or []:
        start, _, end = entry.get("interval", "").partition("/")
        if start <= stamp < end:
            return entry
    return None


def _sampled(entry: dict | None, now: float) -> float | None:
    """A number given as time, value, time, value... after an epoch."""
    if not entry:
        return None
    samples, at = entry["number"], now - _epoch(entry["epoch"])
    times, values = samples[0::2], samples[1::2]
    i = bisect_right(times, at)
    if i == 0 or i == len(times):
        return values[0] if i == 0 else values[-1]
    part = (at - times[i - 1]) / (times[i] - times[i - 1])
    return values[i - 1] + (values[i] - values[i - 1]) * part


def _plain(name: str) -> str:
    """Noumea rather than Noumea with an accent the panel font lacks."""
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()


def in_season(now: float) -> bool:
    """24 or 25 December, UTC. The 2026 flight ran from 11:00 to 10:14 the next day."""
    day = datetime.fromtimestamp(now, timezone.utc)
    return day.month == 12 and day.day in (24, 25)


class SantaTracker:
    def __init__(self, latitude: float, longitude: float,
                 session: requests.Session | None = None):
        self.latitude = latitude
        self.longitude = longitude
        self.session = session or requests.Session()
        self._index: list[dict] = []
        self._index_at = 0.0
        self._piece = ""
        self._route: dict = {}
        self._start = 0.0
        self._step = 7
        self._positions: list[float] = []
        self._times: list[float] = []
        self._retry_at = 0.0

    # -- data --------------------------------------------------------------

    def needed(self, now: float) -> str:
        """The next file to download, or "" for nothing right now."""
        if not in_season(now) or now < self._retry_at:
            return ""
        if not self._index or now - self._index_at > INDEX_REFRESH_SEC:
            return INDEX
        piece = (_during(self._index, now) or {}).get("string", "")
        return piece if piece != self._piece else ""

    def download(self, name: str) -> list[dict]:
        """Fetch one file. Changes nothing here, so it can run in the background."""
        if not _PIECE.fullmatch(name):
            raise ValueError(f"unexpected route piece {name!r}")
        resp = self.session.get(ROUTE_URL + name, timeout=10)
        resp.raise_for_status()
        if len(resp.content) > MAX_BYTES:
            raise ValueError("route file is too big")
        return _unwrap(resp.content.decode("utf-8"))

    def accept(self, name: str, pieces: list[dict], now: float) -> None:
        """Start using a downloaded file. Raises one of BAD_ROUTE if it makes no sense."""
        if name == INDEX:
            index = next((p["document"] for p in pieces if "document" in p), None)
            if not isinstance(index, list) or not all(
                    isinstance(e.get(key), str) for e in index for key in ("interval", "string")):
                raise ValueError("route index is not a list")
            self._index, self._index_at = index, now
        else:
            self._load(pieces)
            self._piece = name
            log.info("Loaded NORAD route piece %s", name)

    def failed(self, now: float) -> None:
        # Keep what we have: each piece runs on past its own 15 minutes.
        self._retry_at = now + RETRY_SEC

    def _load(self, pieces: list[dict]) -> None:
        packets = {p.get("id"): p for p in pieces}
        position = packets.get("Santa", {}).get("position", {})
        step = 7 if "cartesianVelocity" in position else 4
        samples = position.get("cartesianVelocity") or position.get("cartesian") or []
        self._start = _epoch(position["epoch"]) if samples else 0.0
        self._step, self._positions, self._times = step, samples, samples[0::step]
        self._route = packets.get("route", {})

    def _earth_position(self, now: float) -> tuple[float, float, float] | None:
        at = now - self._start
        i = bisect_right(self._times, at)
        if i == 0 or i == len(self._times):
            return None
        a, b = (i - 1) * self._step, i * self._step
        part = (at - self._times[i - 1]) / (self._times[i] - self._times[i - 1])
        x, y, z = (self._positions[a + c] + (self._positions[b + c] - self._positions[a + c]) * part
                   for c in (1, 2, 3))
        return x, y, z

    # -- answer ------------------------------------------------------------

    def locate(self, now: float) -> Santa | None:
        """Santa right now, or None when he is not flying or cannot be found."""
        return self._answer(now) if in_season(now) else None

    def _answer(self, now: float) -> Santa | None:
        try:
            return self._work_out(now)
        except BAD_ROUTE as exc:
            log.debug("Could not read Santa's route: %s", exc)
            return None

    def _work_out(self, now: float) -> Santa | None:
        def named(key: str) -> str:
            return _plain((_during(self._route.get(key), now) or {}).get("string", ""))

        if named("status") != "flying":
            return None
        here, before = self._earth_position(now), self._earth_position(now - 5)
        if here is None:
            return None
        x, y, z = here
        # The small term allows for the Earth being wider at the equator.
        latitude = math.degrees(math.atan2(z, math.hypot(x, y) * (1 - 0.00669438)))
        longitude = math.degrees(math.atan2(y, x))
        gifts = _sampled(_during(self._route.get("presents"), now), now)
        return Santa(
            last_stop=named("previous"), next_stop=named("next"),
            seconds_to_next=_sampled(_during(self._route.get("remainingTime"), now), now),
            gifts=None if gifts is None else int(gifts),
            distance_km=haversine_km(self.latitude, self.longitude, latitude, longitude),
            bearing_deg=bearing_deg(self.latitude, self.longitude, latitude, longitude),
            speed_kmh=math.dist(here, before) / 5 * 3.6 if before else 0.0)


class SantaDemo(SantaTracker):
    """A recorded few minutes of a real flight, repeating, for any day of the year."""

    def __init__(self, latitude: float, longitude: float, path: Path = DEMO_FILE):
        super().__init__(latitude, longitude)
        self._path = path
        self._from = 0.0
        self._length = 0.0
        self._began: float | None = None

    def locate(self, now: float) -> Santa | None:
        if not self._length:
            try:
                recording = json.loads(self._path.read_text(encoding="utf-8"))
                self._load(recording["packets"])
                self._from = _epoch(recording["start"])
                self._length = _epoch(recording["end"]) - self._from
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.warning("Could not load the Santa demo: %s", exc)
                return None
        if self._began is None:
            self._began = now
        santa = self._answer(self._from + (now - self._began) % self._length)
        if santa is not None:
            santa.demo = True
        return santa

    def rewind(self) -> None:
        """Start from the beginning next time."""
        self._began = None


# A 20x20 portrait for the space an airline logo would take.
_COLORS = {".": (0, 0, 0), "R": (225, 20, 25), "W": (255, 255, 255), "S": (255, 185, 140),
           "B": (20, 30, 60), "P": (255, 95, 85), "G": (205, 215, 230)}
_PORTRAIT = (
    ".......RRRRRR.......",
    ".....RRRRRRRRRR.....",
    "....RRRRRRRRRRRRR...",
    "...RRRRRRRRRRRRRRR..",
    "...RRRRRRRRRRR.RRR..",
    "..RRRRRRRRRRRR..WWW.",
    "..RRRRRRRRRRRRR.WWW.",
    ".WWWWWWWWWWWWWWWWWW.",
    ".WWWWWWWWWWWWWWWW...",
    "..WSSWWSSSSWWSSW....",
    "..WSSBBSSSSBBSSW....",
    "..WSSBBSSSSBBSSW....",
    "..WSPSSSPPSSSPSW....",
    "..WWWWWWPPWWWWWW....",
    "..WWGWWWWWWWWGWW....",
    "..WWWWGRRRRGWWWW....",
    "...WWWWGGGGWWWW.....",
    "...WWGWWWWWWGWW.....",
    ".....WWWGGWWW.......",
    ".......WWWW.........",
)


def portrait(size: int) -> bytes:
    """Santa's face as size x size RGB."""
    n = len(_PORTRAIT)
    return b"".join(bytes(_COLORS[_PORTRAIT[y * n // size][x * n // size]])
                    for y in range(size) for x in range(size))
