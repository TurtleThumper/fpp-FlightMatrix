"""Real airline logo art for the small upper-right mark, downloaded and cached.

This project doesn't ship any airline's logo art itself - it's public, and
airline logos are trademarked. Instead, the first time a given operator code
is seen, your own device downloads that logo from the
sexym0nk3y/airline-logos GitHub project (ICAO-coded PNGs) and caches the raw
file to disk, so it isn't re-downloaded on every restart. That source repo
carries no explicit license, so there's no clear grant to redistribute
these - this is meant for personal, non-commercial use on your own panel,
not a claim that this is clear for commercial redistribution.

Decoding/cropping/resizing needs Pillow, which is a genuinely optional
dependency (unlike requests): render.py and the rest of the render hot path
stay Pillow-free on purpose, and the cached result here is a flat RGB byte
buffer a frame just blits, no imaging library involved at render time.
Without Pillow installed, or offline, or for an operator code with no logo
in that repo, logo_for_operator() simply returns None and the panel falls
back to no mark for that flight, same as an operator code this project has
never heard of.

Keyed by the 3-letter ICAO operator code, the same code the headline is
already split out of an airline callsign to get (SKW3291 -> "SKW").
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

import requests

log = logging.getLogger("flightmatrix")

# The mark is composited straight into this many pixels of the real panel
# (see render.Renderer.render_flight), so there is no point processing or
# caching it any larger.
LOGO_SIZE = 14

_LOGO_SOURCE_URL = "https://raw.githubusercontent.com/sexym0nk3y/airline-logos/main/logos/{code}.png"

# Per-process cache: once an operator code has been resolved - to real art,
# to "confirmed no logo", or (implicitly, via a None that never gets cached
# on a transient failure - see below) left to retry - later sightings of the
# same operator are a dict lookup, not a disk read or a PIL decode. Looked
# up once per newly-tracked flight (see daemon.py's poll()), not from the
# render hot path, but keeping it cheap here too costs nothing.
_cache: dict[str, bytes | None] = {}


class _NotFound(Exception):
    """The source repo has no logo for this operator code (a 404)."""


def _raw_path(cache_dir: Path, code: str) -> Path:
    return cache_dir / f"{code}.png"


def _missing_path(cache_dir: Path, code: str) -> Path:
    return cache_dir / f"{code}.missing"


def _download(code: str, session: requests.Session | None, timeout: float) -> bytes:
    resp = (session or requests).get(_LOGO_SOURCE_URL.format(code=code), timeout=timeout)
    if resp.status_code == 404:
        raise _NotFound()
    resp.raise_for_status()
    return resp.content


def _to_rgb(raw: bytes, size: int) -> bytes | None:
    """Decode, crop the transparent padding out, and downsize with smooth
    (LANCZOS) resampling into a size x size flat RGB buffer composited onto
    black - a transparent source pixel then matches the panel's own
    background instead of showing as a box. Cropping to content first,
    rather than resizing the whole (often mostly-transparent) source square
    straight to size x size, means the actual mark fills as much of the
    tiny target box as its own aspect ratio allows, rather than shrinking
    further to account for padding that never had anything to show anyway.

    Returns None if Pillow is not installed or the download was not a
    decodable image - exactly like "no logo for this operator" as far as
    the caller is concerned, since the panel should stay legible without an
    optional dependency rather than raise.
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        # The bbox of the ALPHA channel specifically, not the whole RGBA
        # image - some source PNGs carry non-zero RGB noise under a fully
        # transparent alpha, which Image.getbbox() on the raw image would
        # count as content and crop too loosely.
        bbox = im.getchannel("A").getbbox()
        if bbox is not None:
            im = im.crop(bbox)
        im.thumbnail((size, size), Image.LANCZOS)
        canvas = Image.new("RGB", (size, size), (0, 0, 0))
        # im as both source and mask: paste() reads its alpha band as the
        # mask when one image is passed for both, compositing onto the
        # black canvas rather than overwriting it with im's raw
        # (unpremultiplied) RGB.
        canvas.paste(im, ((size - im.width) // 2, (size - im.height) // 2), im)
        return canvas.tobytes()
    except Exception as exc:
        log.warning("Could not decode the downloaded logo: %s", exc)
        return None


def logo_for_operator(code: str, cache_dir: Path, session: requests.Session | None = None,
                      timeout: float = 5.0) -> bytes | None:
    """A flat LOGO_SIZE x LOGO_SIZE RGB buffer for this ICAO operator code,
    or None if there simply is not one to show (see module docstring).
    """
    if code in _cache:
        return _cache[code]

    raw_path = _raw_path(cache_dir, code)
    if raw_path.exists():
        raw = raw_path.read_bytes()
    elif _missing_path(cache_dir, code).exists():
        _cache[code] = None
        return None
    else:
        try:
            raw = _download(code, session, timeout)
        except _NotFound:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                _missing_path(cache_dir, code).touch()
            except OSError as exc:
                log.warning("Could not write the logo cache: %s", exc)
            _cache[code] = None
            return None
        except requests.RequestException as exc:
            log.warning("Could not download a logo for %s: %s", code, exc)
            # Not cached: a transient failure (network hiccup, DNS) should
            # be retried the next time this operator is seen, not stuck
            # blank for the rest of the process's life like a confirmed
            # 404 is.
            return None

        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            raw_path.write_bytes(raw)
        except OSError as exc:
            log.warning("Could not write the logo cache: %s", exc)

    rgb = _to_rgb(raw, LOGO_SIZE)
    _cache[code] = rgb
    return rgb
