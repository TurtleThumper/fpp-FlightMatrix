"""Push frames into an FPP Pixel Overlay Model.

Each frame is one request to FPP's API, PUT /api/overlays/model/<name>/data, which
FPP has had since 10.0. fppd does the drawing, so nothing here needs root or touches
fppd's shared memory. target=overlay puts the frame in the model's overlay buffer,
where FPP's own effects draw.

Frames go through http.client on one open connection, which costs a small board much
less per frame than requests does.
"""

from __future__ import annotations

import http.client
import logging
import time
from urllib.parse import quote

import requests

from .settings import FPP_API

FPP_ADDRESS = ("127.0.0.1", 80)
PUSH_TIMEOUT_SEC = 5
# A frame that has not changed is sent again this often, in case something else
# drew on the model.
REPEAT_SEC = 1.0

log = logging.getLogger(__name__)


class OverlayError(RuntimeError):
    pass


class OverlayOutput:
    def __init__(self, model: str, api_base: str = FPP_API,
                 session: requests.Session | None = None, brightness: int = 100):
        self.model = model
        # FPP's auto-created model for a panel output is literally named
        # "LED Panels", space and all, so the name has to be percent-encoded for
        # the URL. The shared-memory object uses the raw name, unencoded.
        self.model_path = quote(model, safe="")
        self.api_base = api_base.rstrip("/")
        self.session = session or requests.Session()
        self._http = http.client.HTTPConnection(*FPP_ADDRESS, timeout=PUSH_TIMEOUT_SEC)
        self._attached = False
        self._last_frame: bytes | None = None
        self._last_push = 0.0
        # What stale() compares against to notice fppd restarting.
        self._fppd_start: float | None = None
        self._monotonic = time.monotonic
        self.width = 0
        self.height = 0
        self.set_brightness(brightness)

    def set_brightness(self, brightness: int) -> None:
        """Scale output 1-100%. Built as a 256-entry byte translation table so
        dimming a full frame is a single C-speed bytes.translate(), not a Python
        loop over 6144 bytes every frame."""
        b = max(1, min(100, brightness))
        self.brightness = b
        # None means full brightness: skip the translate entirely.
        self._bright_lut = None if b >= 100 else bytes(i * b // 100 for i in range(256))

    # -- REST control ------------------------------------------------------

    def _put(self, path: str, payload: dict | None = None) -> None:
        url = f"{self.api_base}/overlays/model/{self.model_path}/{path}"
        resp = self.session.put(url, json=payload if payload is not None else {}, timeout=10)
        resp.raise_for_status()

    def model_info(self, retries: int = 10, delay: float = 1.0) -> dict:
        """Fetch the model definition, tolerating a not-ready-yet startup race.

        Right after fppd (or the daemon) starts, this endpoint can briefly return
        JSON null before the model registers. That is transient, so retry rather
        than crash on the first None.
        """
        last = None
        for attempt in range(retries):
            resp = self.session.get(f"{self.api_base}/overlays/model/{self.model_path}", timeout=10)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and data.get("width"):
                return data
            last = data
            if attempt < retries - 1:
                time.sleep(delay)
        raise OverlayError(
            f"Overlay model '{self.model}' not available after {retries} tries "
            f"(last response: {last!r}). Check the model exists under "
            "Input/Output Setup > Pixel Overlay Models.")

    def enable(self) -> None:
        """Take the model over. State 1 is Enabled."""
        self._last_frame = None
        self._put("state", {"State": 1})

    def disable(self) -> None:
        """Hand the pixels back to whatever sequence wants them."""
        self._put("state", {"State": 0})

    def clear(self) -> None:
        self._last_frame = None
        # clear is a GET on FPP 9.5.x (verified on-device: PUT .../clear 404s,
        # GET .../clear returns 200). Newer builds accept PUT too, so try GET
        # first and fall back rather than pinning to one verb.
        url = f"{self.api_base}/overlays/model/{self.model_path}/clear"
        resp = self.session.get(url, timeout=10)
        if resp.status_code == 404:
            resp = self.session.put(url, json={}, timeout=10)
        resp.raise_for_status()

    # -- attaching ---------------------------------------------------------

    def open(self) -> None:
        """Find out how big the model is and note when fppd started."""
        if self._attached:
            return

        self._fppd_start = self._fppd_started()
        info = self.model_info()
        self.width = int(info.get("width", 0))
        self.height = int(info.get("height", 0))
        if self.width <= 0 or self.height <= 0:
            raise OverlayError(
                f"Overlay model '{self.model}' reports {self.width}x{self.height}. "
                "Create it under Input/Output Setup > Pixel Overlay Models first.")
        self._last_frame = None
        self._attached = True
        log.info("Attached to %s (%dx%d)", self.model, self.width, self.height)

    def close(self) -> None:
        self._attached = False
        self._http.close()

    def _fppd_started(self) -> float | None:
        """When fppd started, on this process's monotonic clock. None if unknown."""
        try:
            resp = self.session.get(f"{self.api_base}/fppd/status", timeout=3)
            resp.raise_for_status()
            return self._monotonic() - float(resp.json()["uptimeTotalSeconds"])
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return None

    def stale(self) -> bool:
        """True when fppd has restarted since open().

        Saving the LED Panels page restarts fppd by exec-ing itself: the pid stays
        the same and no plugin hooks run, but the overlay comes back disabled.
        Frames sent to it are still accepted, so nothing else would ever notice.
        """
        if not self._attached:
            return True

        started = self._fppd_started()
        if started is None:
            return False  # down right now; look again once it answers
        if self._fppd_start is None:
            self._fppd_start = started
        # Uptime is whole seconds, so allow for rounding and a slow reply. A clock
        # correction can trip this too, which only costs a harmless reattach.
        return started > self._fppd_start + 3

    # -- frames ------------------------------------------------------------

    def push(self, rgb: bytes) -> None:
        """Show one frame of packed RGB bytes."""
        if not self._attached:
            raise OverlayError("push() called before open()")

        pixels = self.width * self.height
        if len(rgb) != pixels * 3:
            raise OverlayError(f"Frame is {len(rgb)} bytes, expected {pixels * 3}")

        now = self._monotonic()
        if rgb == self._last_frame and now - self._last_push < REPEAT_SEC:
            return

        # Apply brightness as a whole-frame byte remap (fast C-level translate).
        body = bytes(rgb) if self._bright_lut is None else rgb.translate(self._bright_lut)
        self._send(body)
        self._last_frame = bytes(rgb)
        self._last_push = now

    def _send(self, body: bytes) -> None:
        # fppd takes any body that starts with "{" for JSON, whatever its type says,
        # and refuses it. Blank bytes in front do not count. One step of one colour
        # of one pixel avoids that.
        start = len(body) - len(body.lstrip())
        if body[start:start + 1] == b"{":
            body = body[:start] + b"|" + body[start + 1:]

        # No size in the request, so if the model has been resized fppd refuses the
        # frame and the caller reattaches. An RGBW model's white stays dark.
        path = (f"/api/overlays/model/{self.model_path}/data"
                "?target=overlay&fmt=rgb&stopEffect=false")
        headers = {"Content-Type": "application/octet-stream"}
        for last_try in (False, True):
            try:
                self._http.request("PUT", path, body, headers)
                resp = self._http.getresponse()
                reply = resp.read()
                break
            except (OSError, http.client.HTTPException) as exc:
                self._http.close()  # the next request opens a new connection
                # FPP closes a connection after so many frames or a quiet spell. Only that is
                # worth another go; a timeout would just hold up drawing twice.
                if last_try or not isinstance(exc, (ConnectionError, http.client.BadStatusLine)):
                    raise requests.ConnectionError(f"FPP did not take a frame: {exc}") from exc
        if resp.status != 200:
            # fppd explains itself in JSON. Apache sends a page of HTML when fppd is down.
            why = reply[:200].decode("utf-8", "replace") if reply[:1] == b"{" else "fppd is not answering"
            raise requests.HTTPError(f"FPP refused a frame ({resp.status}): {why}")

    def __enter__(self) -> "OverlayOutput":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.clear()
            self.disable()
        except requests.RequestException:
            log.warning("Could not release overlay model '%s' cleanly", self.model)
        self.close()
