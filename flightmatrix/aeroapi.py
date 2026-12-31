"""FlightAware AeroAPI enrichment: airline, route, aircraft type.

Lookups are limited, so this module is built around not calling it. One query
returns about two weeks of legs for a flight number. All of them are cached on
disk with a long TTL, legs.py picks the right one for each sighting, and only a
sighting that none of them explains is asked about again. Misses are cached too, so
an unroutable callsign is not retried all afternoon, and a hard daily cap stops
the bleeding if something goes wrong.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

import requests

from .legs import Leg, choose
from .opensky import Aircraft, describe_error

AEROAPI_URL = "https://aeroapi.flightaware.com/aeroapi/flights/{ident}"

# Cache a miss for a day. Long enough to stop retry storms, short enough that a
# callsign that was simply not yet in FlightAware gets another chance tomorrow.
MISS_TTL_SEC = 86400

# When nothing saved explains an aircraft, how long before asking again.
RECHECK_SEC = 12 * 3600

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]")

log = logging.getLogger(__name__)


@dataclass
class FlightInfo:
    callsign: str
    airline: str = ""
    aircraft_type: str = ""
    origin: str = ""
    destination: str = ""
    origin_city: str = ""
    destination_city: str = ""
    found: bool = False


class AeroAPI:
    def __init__(self, api_key: str, cache_dir: Path, cache_days: int = 30,
                 daily_cap: int = 100, enabled: bool = True, max_entries: int = 10000,
                 session: requests.Session | None = None):
        self.api_key = (api_key or "").strip()
        self.cache_dir = cache_dir
        self.cache_ttl = cache_days * 86400
        self.daily_cap = daily_cap
        # Bound the cache so the folder cannot grow without limit. 10000 flights
        # is a few MB and far more than a single airport sees, so in practice
        # nothing is ever evicted; it is just a backstop. What actually keeps API
        # calls down is the TTL (cache_days) - a longer TTL means cached flights
        # survive to be reused instead of being re-looked-up.
        self.max_entries = max_entries
        self.enabled = enabled and bool(self.api_key)
        self.session = session or requests.Session()
        self._counter_file = cache_dir / "query-count.json"
        # Why the last lookup failed, for the Status page. Empty once one works.
        self.last_error = ""

    @staticmethod
    def _save(path: Path, data: dict) -> None:
        # Swapped in whole: the display reads these while lookups write them.
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)

    # -- daily cap ---------------------------------------------------------

    def queries_today(self) -> int:
        try:
            data = json.loads(self._counter_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if data.get("date") != date.today().isoformat():
            return 0
        return int(data.get("count", 0))

    def _bump_counter(self) -> None:
        count = self.queries_today() + 1
        try:
            self._save(self._counter_file, {"date": date.today().isoformat(), "count": count})
        except OSError:
            log.warning("Could not update the AeroAPI query counter")

    # -- cache -------------------------------------------------------------

    def _cache_path(self, callsign: str) -> Path:
        # Callsigns come straight off the wire, so sanitize before they become
        # a filename.
        return self.cache_dir / (_SAFE_NAME.sub("_", callsign.upper()) + ".json")

    def _read_cache(self, callsign: str) -> tuple[float, list[Leg]] | None:
        """(when it was fetched, its legs). An empty list means AeroAPI had none.

        Files from before legs were kept hold a single route that was often the
        wrong one, so they do not count."""
        try:
            payload = json.loads(self._cache_path(callsign).read_text(encoding="utf-8"))
            fetched, legs = payload["fetched"], [Leg(**leg) for leg in payload["legs"]]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if time.time() - fetched > (self.cache_ttl if legs else MISS_TTL_SEC):
            return None
        return fetched, legs

    def _write_cache(self, callsign: str, legs: list[Leg]) -> None:
        try:
            self._save(self._cache_path(callsign),
                       {"fetched": time.time(), "legs": [asdict(leg) for leg in legs]})
        except OSError:
            log.warning("Could not write the AeroAPI cache for %s", callsign)
            return
        self._evict_if_needed()

    def _evict_if_needed(self) -> None:
        """Keep at most max_entries cached flights, dropping the oldest first."""
        if self.max_entries <= 0:
            return
        try:
            entries = [p for p in self.cache_dir.glob("*.json")
                       if p.name != "query-count.json"]
        except OSError:
            return
        if len(entries) <= self.max_entries:
            return
        # Oldest by mtime go first. Only the overflow is removed.
        entries.sort(key=lambda p: p.stat().st_mtime)
        for p in entries[:len(entries) - self.max_entries]:
            try:
                p.unlink()
            except OSError:
                pass

    def purge_expired(self) -> None:
        """Delete saved flights past their time, so they are not kept forever."""
        cutoff = time.time() - self.cache_ttl
        for path in self.cache_dir.glob("*.json"):
            try:
                if path != self._counter_file and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass

    # -- lookup ------------------------------------------------------------

    def cached(self, ac: Aircraft) -> FlightInfo:
        """What is already known about a flight. Never makes a request."""
        callsign = ac.callsign.strip().upper()
        saved = self._read_cache(callsign) if callsign else None
        if saved is None:
            return FlightInfo(callsign=callsign)
        fetched, legs = saved
        now = time.time()
        leg = choose(legs, ac, now, recent=now - fetched < RECHECK_SEC)
        if leg is None:
            return FlightInfo(callsign=callsign)
        return FlightInfo(callsign=callsign, airline=leg.airline, aircraft_type=leg.aircraft_type,
                          origin=leg.origin, destination=leg.destination, found=True)

    def needs_lookup(self, ac: Aircraft) -> bool:
        """Whether lookup() would spend a query: nothing saved that explains this
        aircraft, not asked about it lately, and budget left."""
        callsign = ac.callsign.strip().upper()
        if not callsign or not self.enabled or self.queries_today() >= self.daily_cap:
            return False
        saved = self._read_cache(callsign)
        if saved is None:
            return True
        fetched, legs = saved
        return bool(legs) and time.time() - fetched > RECHECK_SEC and not self.cached(ac).found

    def lookup(self, ac: Aircraft) -> FlightInfo:
        """What is known about a flight, asking AeroAPI if that is needed."""
        if not self.needs_lookup(ac):
            return self.cached(ac)

        callsign = ac.callsign.strip().upper()
        try:
            resp = self.session.get(
                AEROAPI_URL.format(ident=callsign),
                headers={"x-apikey": self.api_key, "Accept": "application/json"},
                params={"max_pages": 1},
                timeout=20)
            self._bump_counter()

            if resp.status_code == 404:
                log.debug("AeroAPI has no flight for %s", callsign)
                legs = []
            else:
                resp.raise_for_status()
                legs = self._parse(resp.json().get("flights") or [])
        except requests.RequestException as exc:
            # The daemon logs this, once rather than for every flight.
            self.last_error = describe_error(exc, "the FlightAware API key", (401, 403))
            # Do not cache a transport failure as a miss.
            return self.cached(ac)

        self.last_error = ""
        self._write_cache(callsign, legs)
        info = self.cached(ac)
        if legs and not info.found:
            log.debug("None of the %d flights listed for %s matches where it is", len(legs), callsign)
        return info

    @staticmethod
    def _parse(flights: list[dict]) -> list[Leg]:
        def code(airport: dict) -> str:
            # IATA is three characters and fits a 64px panel; ICAO is the fallback.
            return (airport.get("code_iata") or airport.get("code") or "").strip()

        def when(flight: dict, event: str, kinds: tuple[str, ...]) -> float:
            for kind in kinds:
                stamp = flight.get(f"{kind}_{event}")
                if stamp:
                    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            return 0.0

        legs = []
        for flight in flights:
            if flight.get("cancelled"):
                continue
            origin, destination = flight.get("origin") or {}, flight.get("destination") or {}
            best, usual = ("actual", "estimated", "scheduled"), ("scheduled", "estimated", "actual")
            off = when(flight, "off", best)
            usual_off = when(flight, "off", usual)
            legs.append(Leg(
                origin=code(origin), destination=code(destination),
                origin_code=(origin.get("code") or "").strip(),
                destination_code=(destination.get("code") or "").strip(),
                aircraft_type=(flight.get("aircraft_type") or "").strip(),
                airline=(flight.get("operator_iata") or flight.get("operator") or "").strip(),
                # A flight with no arrival time yet is taken to be a long one.
                off=off, on=when(flight, "on", best) or off + 6 * 3600,
                usual_off=usual_off, usual_on=when(flight, "on", usual) or usual_off + 6 * 3600,
                departed=bool(flight.get("actual_off")), landed=bool(flight.get("actual_on"))))
        return legs
