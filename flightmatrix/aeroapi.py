"""FlightAware AeroAPI enrichment: airline, route, aircraft type.

AeroAPI bills per query, so this module is built around not calling it. Results
are cached on disk per callsign with a long TTL because a given flight number
flies the same route almost every day, misses are cached too so an unroutable
callsign is not retried all afternoon, and a hard daily cap stops the bleeding if
something goes wrong.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import requests

AEROAPI_URL = "https://aeroapi.flightaware.com/aeroapi/flights/{ident}"

# Cache a miss for a day. Long enough to stop retry storms, short enough that a
# callsign that was simply not yet in FlightAware gets another chance tomorrow.
MISS_TTL_SEC = 86400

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
            self._counter_file.write_text(
                json.dumps({"date": date.today().isoformat(), "count": count}),
                encoding="utf-8")
        except OSError:
            log.warning("Could not update the AeroAPI query counter")

    # -- cache -------------------------------------------------------------

    def _cache_path(self, callsign: str) -> Path:
        # Callsigns come straight off the wire, so sanitize before they become
        # a filename.
        return self.cache_dir / (_SAFE_NAME.sub("_", callsign.upper()) + ".json")

    def _read_cache(self, callsign: str) -> FlightInfo | None:
        path = self._cache_path(callsign)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

        info = FlightInfo(**payload["info"])
        ttl = self.cache_ttl if info.found else MISS_TTL_SEC
        if time.time() - payload.get("fetched", 0) > ttl:
            return None
        return info

    def _write_cache(self, info: FlightInfo) -> None:
        try:
            self._cache_path(info.callsign).write_text(
                json.dumps({"fetched": time.time(), "info": asdict(info)}),
                encoding="utf-8")
        except OSError:
            log.warning("Could not write the AeroAPI cache for %s", info.callsign)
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

    # -- lookup ------------------------------------------------------------

    def cached(self, callsign: str) -> FlightInfo:
        """What is already known about a flight. Never makes a (paid) request."""
        callsign = (callsign or "").strip().upper()
        return (self._read_cache(callsign) if callsign else None) or FlightInfo(callsign=callsign)

    def needs_lookup(self, callsign: str) -> bool:
        """Whether lookup() would spend a query: nothing cached, and budget left."""
        callsign = (callsign or "").strip().upper()
        return (bool(callsign) and self.enabled and self._read_cache(callsign) is None
                and self.queries_today() < self.daily_cap)

    def lookup(self, callsign: str) -> FlightInfo:
        callsign = (callsign or "").strip().upper()
        if not callsign:
            return FlightInfo(callsign="")

        cached = self._read_cache(callsign)
        if cached is not None:
            return cached

        if not self.enabled:
            return FlightInfo(callsign=callsign)

        if self.queries_today() >= self.daily_cap:
            log.warning("AeroAPI daily cap of %d reached, skipping %s", self.daily_cap, callsign)
            # Deliberately not cached: the cap is a budget limit, not an answer
            # about this flight, and it lifts at midnight.
            return FlightInfo(callsign=callsign)

        info = FlightInfo(callsign=callsign)
        try:
            resp = self.session.get(
                AEROAPI_URL.format(ident=callsign),
                headers={"x-apikey": self.api_key, "Accept": "application/json"},
                params={"max_pages": 1},
                timeout=20)
            self._bump_counter()

            if resp.status_code == 404:
                log.debug("AeroAPI has no flight for %s", callsign)
            else:
                resp.raise_for_status()
                flights = resp.json().get("flights") or []
                if flights:
                    info = self._parse(callsign, flights[0])
        except requests.RequestException as exc:
            log.warning("AeroAPI lookup for %s failed: %s", callsign, exc)
            # Do not cache a transport failure as a miss.
            return info

        self._write_cache(info)
        return info

    @staticmethod
    def _parse(callsign: str, flight: dict) -> FlightInfo:
        origin = flight.get("origin") or {}
        destination = flight.get("destination") or {}

        def code(airport: dict) -> str:
            # IATA is three characters and fits a 64px panel; ICAO is the fallback.
            return (airport.get("code_iata") or airport.get("code") or "").strip()

        return FlightInfo(
            callsign=callsign,
            airline=(flight.get("operator_iata") or flight.get("operator") or "").strip(),
            aircraft_type=(flight.get("aircraft_type") or "").strip(),
            origin=code(origin),
            destination=code(destination),
            origin_city=(origin.get("city") or "").strip(),
            destination_city=(destination.get("city") or "").strip(),
            found=True,
        )
