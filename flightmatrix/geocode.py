"""Turn a postal code into a latitude and longitude.

Runs only when the user presses Look Up on the setup page. The result is written
straight into the Latitude and Longitude settings, so the daemon never geocodes
anything at runtime and the display keeps working with no internet lookup and no
API key.

Zippopotam.us is the source: free, no registration, no key, and it covers the US
plus about sixty other countries.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from dataclasses import dataclass

import requests

from .opensky import describe_error

ZIP_URL = "https://api.zippopotam.us/{country}/{code}"

# Deliberately loose: postal codes vary wildly by country. This only rejects the
# obviously hostile before it reaches a URL.
VALID_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 -]{1,10}$")

VALID_COUNTRY = re.compile(r"[a-z]{2}")

log = logging.getLogger(__name__)


class GeocodeError(RuntimeError):
    pass


@dataclass
class Place:
    latitude: float
    longitude: float
    name: str
    state: str
    country: str
    postal_code: str

    @property
    def label(self) -> str:
        bits = [b for b in (self.name, self.state) if b]
        return ", ".join(bits) if bits else self.postal_code


def lookup(code: str, country: str = "us", session: requests.Session | None = None) -> Place:
    code = (code or "").strip()
    country = (country or "us").strip().lower() or "us"

    if not VALID_CODE.match(code):
        raise GeocodeError(f"'{code}' does not look like a postal code")

    if not VALID_COUNTRY.fullmatch(country):
        raise GeocodeError("the country has to be a two-letter code")

    session = session or requests.Session()
    url = ZIP_URL.format(country=country, code=code.replace(" ", "%20"))
    try:
        resp = session.get(url, timeout=15)
    except requests.RequestException as exc:
        raise GeocodeError(f"lookup failed: {describe_error(exc)}") from exc

    if resp.status_code == 404:
        raise GeocodeError(f"no match for {code.upper()} in country '{country}'")
    if resp.status_code != 200:
        raise GeocodeError(f"lookup returned HTTP {resp.status_code}")

    try:
        payload = resp.json()
        places = payload["places"]
        first = places[0]
        # Several places can share a postal code. They are close enough together
        # that averaging them is more representative than picking the first.
        lat = sum(float(p["latitude"]) for p in places) / len(places)
        lon = sum(float(p["longitude"]) for p in places) / len(places)
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise GeocodeError("could not read the lookup response") from exc

    return Place(
        latitude=round(lat, 4),
        longitude=round(lon, 4),
        name=first.get("place name", "").strip(),
        state=first.get("state abbreviation") or first.get("state", "").strip(),
        country=payload.get("country", "").strip(),
        postal_code=payload.get("post code", code).strip(),
    )


def _main() -> int:
    """python3 -m flightmatrix.geocode <postal-code> [country]

    Prints JSON on stdout. The plugin's API endpoint shells out to this, so the
    lookup has exactly one implementation rather than one here and one in PHP.
    """
    if len(sys.argv) < 2:
        print(json.dumps({"status": "error", "message": "usage: geocode <postal-code> [country]"}))
        return 1

    code = sys.argv[1]
    country = sys.argv[2] if len(sys.argv) > 2 else "us"
    try:
        place = lookup(code, country)
    except GeocodeError as exc:
        print(json.dumps({"status": "error", "message": str(exc)}))
        return 1

    print(json.dumps({
        "status": "OK",
        "latitude": place.latitude,
        "longitude": place.longitude,
        "label": place.label,
        "postal_code": place.postal_code,
        "country": place.country,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
