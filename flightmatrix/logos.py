"""Airline logos, fetched once per airline and shrunk to fit the wall.

The logos are the airlines' trademarks, so none ship with the plugin. Each FPP
downloads a logo the first time it sees that airline and keeps it.

There is no Pillow here (see render.py), so this carries just enough PNG to read
these files. The slow part runs once per airline and size; the result is cached.
"""

from __future__ import annotations

import logging
import re
import struct
import time
import zlib
from pathlib import Path

import requests

# Pinned to a commit, so what gets displayed cannot change underneath us.
LOGO_URL = ("https://raw.githubusercontent.com/Jxck-S/airline-logos/"
            "e0b218991caef4832e0db911136173e8eead942a/flightaware_logos/{code}.png")

# An airline with no logo is asked about again after a month, a failed download
# after ten minutes.
MISS_TTL_SEC = 30 * 86400
RETRY_SEC = 600

# These files are about 90x90 and a few KB. Anything far bigger is not a logo.
MAX_FILE_BYTES = 300_000
MAX_SIDE = 512

# A logo that is dark with next to nothing bright in it is lost on a black panel,
# so it is lifted to at least LIFT_TO. One with bright parts reads fine as it is,
# and lifting it would only wash it out.
DARK_BELOW = 72
BRIGHT_ABOVE = 110
LIFT_TO = 125

# Part of the cache file name. Change it when shrink() starts drawing differently.
CACHE_VERSION = 1

_CODE = re.compile(r"[A-Z]{3}")

log = logging.getLogger(__name__)


def decode_png(data: bytes) -> tuple[int, int, list[tuple[int, int, int, int]]]:
    """PNG to (width, height, RGBA pixels). Raises ValueError if it cannot."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    pos, header, palette, trns, body = 8, None, b"", b"", bytearray()
    while pos + 8 <= len(data):
        length, tag = struct.unpack_from(">I4s", data, pos)
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR" and len(chunk) == 13:
            header = struct.unpack(">IIBBBBB", chunk)
        elif tag == b"PLTE":
            palette = chunk
        elif tag == b"tRNS":
            trns = chunk
        elif tag == b"IDAT":
            body += chunk
        elif tag == b"IEND":
            break
    if header is None:
        raise ValueError("no header")

    width, height, depth, kind, _, _, interlaced = header
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(kind)
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise ValueError(f"unreasonable size {width}x{height}")
    if channels is None or interlaced or not (depth == 8 or (depth in (1, 2, 4) and channels == 1)):
        raise ValueError(f"unsupported PNG (type {kind}, depth {depth}, interlace {interlaced})")

    stride = (width * channels * depth + 7) // 8
    need = (stride + 1) * height
    try:
        raw = zlib.decompressobj().decompress(bytes(body), need)
    except zlib.error as exc:
        raise ValueError(f"corrupt PNG: {exc}") from exc
    if len(raw) < need:
        raise ValueError("truncated PNG")

    rows = _unfilter(raw, stride, height, max(1, channels * depth // 8))
    pixels = []
    for row in rows:
        if depth < 8:
            mask, per = (1 << depth) - 1, 8 // depth
            row = [(row[x // per] >> (8 - depth - (x % per) * depth)) & mask for x in range(width)]
        if kind == 3:
            table = [tuple(palette[i:i + 3]) + (trns[i // 3] if i // 3 < len(trns) else 255,)
                     for i in range(0, len(palette) - 2, 3)]
            if max(row) >= len(table):
                raise ValueError("palette index out of range")
            pixels.extend(table[v] for v in row)
        elif kind in (0, 4):
            top = (1 << depth) - 1
            clear = struct.unpack(">H", trns)[0] if kind == 0 and len(trns) == 2 else None
            for i in range(0, width * channels, channels):
                v = row[i] * 255 // top
                pixels.append((v, v, v, row[i + 1] if kind == 4 else 0 if row[i] == clear else 255))
        else:
            clear = struct.unpack(">HHH", trns) if kind == 2 and len(trns) == 6 else None
            for i in range(0, width * channels, channels):
                rgb = tuple(row[i:i + 3])
                pixels.append(rgb + (row[i + 3] if kind == 6 else 0 if rgb == clear else 255,))
    return width, height, pixels


def _unfilter(raw: bytes, stride: int, height: int, bpp: int) -> list[bytearray]:
    rows, prev = [], bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind, row = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        if kind > 4:
            raise ValueError("bad PNG filter")
        for i in range(stride if kind else 0):
            left = row[i - bpp] if i >= bpp else 0
            up = prev[i]
            if kind == 1:
                add = left
            elif kind == 2:
                add = up
            elif kind == 3:
                add = (left + up) // 2
            else:
                corner = prev[i - bpp] if i >= bpp else 0
                guess = left + up - corner
                a, b, c = abs(guess - left), abs(guess - up), abs(guess - corner)
                add = left if a <= b and a <= c else up if b <= c else corner
            row[i] = (row[i] + add) & 0xFF
        rows.append(row)
        prev = row
    return rows


def _weights(source: int, target: int) -> list[list[tuple[int, float]]]:
    """For each target pixel, which source pixels it covers and by how much."""
    step = source / target
    out = []
    for i in range(target):
        start, end = i * step, min(source, (i + 1) * step)
        out.append([(s, (min(end, s + 1) - max(start, s)) / (end - start))
                    for s in range(int(start), min(source, int(end) + 1))
                    if min(end, s + 1) > max(start, s)])
    return out


def _luminance(p) -> float:
    return 0.3 * p[0] + 0.59 * p[1] + 0.11 * p[2]


def _lift(rgb) -> tuple[float, float, float]:
    """Brighten to LIFT_TO, keeping the hue as far as it goes, then adding white."""
    light = _luminance(rgb)
    if light >= LIFT_TO:
        return rgb
    if light > 0:
        gain = min(255 / max(rgb), LIFT_TO / light)
        rgb = tuple(c * gain for c in rgb)
        light *= gain
    mix = (LIFT_TO - light) / (255 - light)
    return tuple(c + (255 - c) * mix for c in rgb)


def shrink(width: int, height: int, pixels: list[tuple[int, int, int, int]], size: int) -> bytes:
    """Trim, brighten if needed, and centre on a black size x size RGB square."""
    solid = [i for i, p in enumerate(pixels) if p[3] > 40]
    if not solid:
        raise ValueError("logo is fully transparent")
    left, right = min(i % width for i in solid), max(i % width for i in solid) + 1
    top, bottom = solid[0] // width, solid[-1] // width + 1

    lights = sorted(_luminance(pixels[i]) for i in solid)
    lift = (lights[len(lights) // 2] < DARK_BELOW
            and lights[int(len(lights) * 0.9)] < BRIGHT_ABOVE)

    # Premultiplied by alpha, which is the same as laying it over black.
    flat = {}

    def over_black(p) -> tuple[float, float, float]:
        if p not in flat:
            rgb = _lift(p[:3]) if lift else p[:3]
            flat[p] = tuple(c * p[3] / 255 for c in rgb)
        return flat[p]

    w, h = right - left, bottom - top
    scale = size / max(w, h)
    out_w, out_h = max(1, round(w * scale)), max(1, round(h * scale))

    columns = _weights(w, out_w)
    narrow = []
    for y in range(top, bottom):
        row = [over_black(p) for p in pixels[y * width + left:y * width + right]]
        narrow.append([tuple(sum(row[s][c] * k for s, k in col) for c in range(3))
                       for col in columns])

    out = bytearray(size * size * 3)
    x0, y0 = (size - out_w) // 2, (size - out_h) // 2
    for y, line in enumerate(_weights(h, out_h)):
        for x in range(out_w):
            i = ((y0 + y) * size + x0 + x) * 3
            for c in range(3):
                out[i + c] = min(255, round(sum(narrow[s][x][c] * k for s, k in line)))
    return bytes(out)


class Logos:
    def __init__(self, cache_dir: Path, enabled: bool = True,
                 session: requests.Session | None = None):
        self.dir = cache_dir / "logos"
        self.enabled = enabled
        self.session = session or requests.Session()
        self._ready: dict[tuple[str, int], bytes] = {}
        self._retry_at: dict[str, float] = {}

    def _path(self, code: str, size: int) -> Path:
        return self.dir / f"{code}-{size}-v{CACHE_VERSION}.rgb"

    def cached(self, code: str, size: int) -> bytes | None:
        """The logo as size x size RGB if it is ready to draw. Never downloads."""
        if not self.enabled or not _CODE.fullmatch(code or ""):
            return None
        if (code, size) not in self._ready:
            try:
                data = self._path(code, size).read_bytes()
            except OSError:
                return None
            if len(data) != size * size * 3:
                return None
            self._ready[code, size] = data
        return self._ready[code, size]

    def needs_fetch(self, code: str, size: int) -> bool:
        if not self.enabled or not _CODE.fullmatch(code or "") or self.cached(code, size):
            return False
        if time.monotonic() < self._retry_at.get(code, 0.0):
            return False
        try:
            return time.time() - (self.dir / f"{code}.none").stat().st_mtime > MISS_TTL_SEC
        except OSError:
            return True

    def fetch(self, code: str, size: int) -> bytes | None:
        """Download and prepare one logo. Failing only means no logo."""
        self._retry_at[code] = time.monotonic() + RETRY_SEC
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            resp = self.session.get(LOGO_URL.format(code=code), timeout=10)
            if resp.status_code == 404:
                (self.dir / f"{code}.none").touch()
                log.info("No logo for %s", code)
                return None
            resp.raise_for_status()
            if len(resp.content) > MAX_FILE_BYTES:
                raise ValueError("file is too big")
            data = shrink(*decode_png(resp.content), size)
        except (requests.RequestException, OSError, ValueError) as exc:
            log.warning("Could not get the logo for %s: %s", code, exc)
            return None

        self._ready[code, size] = data
        try:
            path = self._path(code, size)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError as exc:
            log.warning("Could not save the logo for %s: %s", code, exc)
        log.info("Got the logo for %s", code)
        return data
