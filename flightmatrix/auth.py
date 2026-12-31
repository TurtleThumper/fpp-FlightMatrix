"""OpenSky OAuth2 client-credentials tokens.

OpenSky dropped HTTP basic auth on 2026-03-18. Programmatic access now uses the
client-credentials flow against Keycloak; tokens live 30 minutes. Without
credentials the API still answers anonymously, at roughly 400 credits a day and
10-second resolution, which is not enough to drive a continuous display but is
fine for a first smoke test.
"""

from __future__ import annotations

import logging
import time

import requests

TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network"
    "/protocol/openid-connect/token"
)

# Refresh early rather than discovering expiry through a 401 mid-poll.
REFRESH_MARGIN_SEC = 300

log = logging.getLogger(__name__)


class OpenSkyAuth:
    def __init__(self, client_id: str, client_secret: str, session: requests.Session | None = None):
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.session = session or requests.Session()
        self._token: str | None = None
        self._expires_at: float = 0.0

    @property
    def anonymous(self) -> bool:
        return not (self.client_id and self.client_secret)

    @property
    def expires_at(self) -> float:
        return self._expires_at

    def invalidate(self) -> None:
        """Drop the cached token so the next call fetches a fresh one."""
        self._token = None
        self._expires_at = 0.0

    def token(self) -> str | None:
        """Return a valid bearer token, or None when running anonymously."""
        if self.anonymous:
            return None

        if self._token and time.time() < self._expires_at - REFRESH_MARGIN_SEC:
            return self._token

        resp = self.session.post(
            TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()

        self._token = payload["access_token"]
        self._expires_at = time.time() + float(payload.get("expires_in", 1800))
        log.info("OpenSky token acquired, valid for %ss", payload.get("expires_in"))
        return self._token

    def headers(self) -> dict[str, str]:
        token = self.token()
        return {"Authorization": f"Bearer {token}"} if token else {}


def _main() -> int:
    """Smoke test: python3 -m flightmatrix.auth"""
    import json

    from .settings import Settings, read_fpp

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cfg = Settings.load()
    fpp = read_fpp()
    auth = OpenSkyAuth(cfg.str("OpenSkyClientId"), cfg.str("OpenSkyClientSecret"))

    if auth.anonymous:
        print("No OpenSky credentials configured, would run anonymously.")
    else:
        token = auth.token()
        print(f"Token acquired, {len(token)} chars, expires in "
              f"{int(auth.expires_at - time.time())}s")

    from .opensky import OpenSky

    sky = OpenSky(auth, fpp.latitude, fpp.longitude, cfg.radius_km())
    states = sky.fetch()
    print(f"{len(states)} aircraft in the bounding box")
    print(json.dumps([s.__dict__ for s in states[:5]], indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
