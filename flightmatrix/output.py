"""Push frames into an FPP Pixel Overlay Model.

FPP exposes each overlay model's frame buffer as POSIX shared memory precisely so
external programs can draw into it. The layout comes from
PixelOverlayModel::OverlayBufferData in src/overlays/PixelOverlayModel.h:

    uint32_t width
    uint32_t height
    uint32_t flags     bit 0 = dirty, bits 8-15 = bytes per pixel (0 means 3)
    uint8_t  data[]    width * height * bpp, row-major, RGB(W)

fppd checks the dirty bit on every output pass and flushes the buffer into the
model's channel data, so the write path here is: fill data, set bit 0, done. This
beats the per-pixel REST endpoint by three orders of magnitude and is the same
mechanism FPP's own effects use.
"""

from __future__ import annotations

import logging
import mmap
import os
import struct
import time
from urllib.parse import quote

import requests

HEADER_FORMAT = "=III"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 12
# The C struct carries a 4-byte data[] stub, so the mapping is 16 bytes larger
# than the pixels even though the pixels start right after the 12-byte header.
STRUCT_PADDING = 4

FPP_API = "http://127.0.0.1/api"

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
        self._fd: int | None = None
        self._map: mmap.mmap | None = None
        # What stale() compares against to notice fppd replacing the buffer.
        self._path = ""
        self._inode = 0
        self._fppd_start: float | None = None
        self._monotonic = time.monotonic
        self.width = 0
        self.height = 0
        self.bytes_per_pixel = 3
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
        self._put("state", {"State": 1})

    def disable(self) -> None:
        """Hand the pixels back to whatever sequence wants them."""
        self._put("state", {"State": 0})

    def clear(self) -> None:
        # clear is a GET on FPP 9.5.x (verified on-device: PUT .../clear 404s,
        # GET .../clear returns 200). Newer builds accept PUT too, so try GET
        # first and fall back rather than pinning to one verb.
        url = f"{self.api_base}/overlays/model/{self.model_path}/clear"
        resp = self.session.get(url, timeout=10)
        if resp.status_code == 404:
            resp = self.session.put(url, json={}, timeout=10)
        resp.raise_for_status()

    # -- shared memory -----------------------------------------------------

    def _shm_candidates(self) -> list[str]:
        # PixelOverlayModel falls back to a short name where PSHMNAMLEN <= 48.
        # Linux allows 255, so the long form is what a BeagleBone actually uses,
        # but check both rather than assuming.
        return [
            f"/dev/shm/FPP-Model-Overlay-Buffer-{self.model}",
            f"/dev/shm/FPPMB-{self.model}",
        ]

    def open(self) -> None:
        """Attach to the model's overlay buffer, creating it if needed."""
        if self._map is not None:
            return

        self._fppd_start = self._fppd_started()
        info = self.model_info()
        self.width = int(info.get("width", 0))
        self.height = int(info.get("height", 0))
        if self.width <= 0 or self.height <= 0:
            raise OverlayError(
                f"Overlay model '{self.model}' reports {self.width}x{self.height}. "
                "Create it under Input/Output Setup > Pixel Overlay Models first.")

        # Ask fppd to map the buffer. Until something calls this, the shm object
        # does not exist at all.
        self._put("mmap")

        path = next((p for p in self._shm_candidates() if os.path.exists(p)), None)
        if path is None:
            raise OverlayError(
                f"No shared memory buffer for '{self.model}' after the mmap call. "
                f"Looked for: {', '.join(self._shm_candidates())}")

        self._fd = os.open(path, os.O_RDWR)
        stat = os.fstat(self._fd)
        self._path, self._inode, size = path, stat.st_ino, stat.st_size
        self._map = mmap.mmap(self._fd, size, mmap.MAP_SHARED,
                              mmap.PROT_READ | mmap.PROT_WRITE)

        shm_w, shm_h, flags = struct.unpack_from(HEADER_FORMAT, self._map, 0)
        bpp = (flags >> 8) & 0xFF
        self.bytes_per_pixel = bpp if bpp else 3

        if (shm_w, shm_h) != (self.width, self.height):
            # Trust the buffer's own header over the API's view of the model.
            log.warning("Overlay buffer reports %dx%d but the API says %dx%d, using the buffer",
                        shm_w, shm_h, self.width, self.height)
            self.width, self.height = shm_w, shm_h

        expected = self.width * self.height * self.bytes_per_pixel + HEADER_SIZE + STRUCT_PADDING
        if size < expected:
            raise OverlayError(
                f"Overlay buffer for '{self.model}' is {size} bytes, expected at least {expected}")

        log.info("Attached to %s (%dx%d, %d bytes per pixel)",
                 path, self.width, self.height, self.bytes_per_pixel)

    def close(self) -> None:
        if self._map is not None:
            self._map.close()
            self._map = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _fppd_started(self) -> float | None:
        """When fppd started, on this process's monotonic clock. None if unknown."""
        try:
            resp = self.session.get(f"{self.api_base}/fppd/status", timeout=3)
            resp.raise_for_status()
            return self._monotonic() - float(resp.json()["uptimeTotalSeconds"])
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return None

    def stale(self) -> bool:
        """True when fppd has restarted or replaced the buffer since open().

        Saving the LED Panels page restarts fppd by exec-ing itself: the pid stays
        the same and no plugin hooks run, but the overlay comes back disabled and
        our mapping no longer reaches the panel. Writes to it still succeed, so
        nothing else would ever notice.
        """
        if self._map is None:
            return True
        try:
            if os.stat(self._path).st_ino != self._inode:
                return True
        except OSError:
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
        """Write one frame of packed RGB bytes and flag it dirty."""
        if self._map is None:
            raise OverlayError("push() called before open()")

        pixels = self.width * self.height
        if len(rgb) != pixels * 3:
            raise OverlayError(f"Frame is {len(rgb)} bytes, expected {pixels * 3}")

        # Apply brightness as a whole-frame byte remap (fast C-level translate).
        if self._bright_lut is not None:
            rgb = rgb.translate(self._bright_lut)

        if self.bytes_per_pixel == 3:
            self._map[HEADER_SIZE:HEADER_SIZE + len(rgb)] = rgb
        else:
            # RGBW model: expand, leaving the white channel dark. Deriving W from
            # the RGB minimum would desaturate every frame, which looks wrong on
            # a display that is mostly saturated text on black.
            out = bytearray(pixels * self.bytes_per_pixel)
            for i in range(pixels):
                out[i * self.bytes_per_pixel:i * self.bytes_per_pixel + 3] = rgb[i * 3:i * 3 + 3]
            self._map[HEADER_SIZE:HEADER_SIZE + len(out)] = bytes(out)

        # Set the dirty bit last, so fppd never flushes a half-written frame.
        _, _, flags = struct.unpack_from(HEADER_FORMAT, self._map, 0)
        struct.pack_into("=I", self._map, 8, flags | 0x1)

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
