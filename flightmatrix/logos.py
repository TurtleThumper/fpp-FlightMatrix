"""Real airline logo art for the panel's airline mark, downloaded and cached.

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
Without Pillow installed, offline, or for an operator code with no logo in
that repo, logo_for_operator() falls back to a bundled default mark (a
plain plane silhouette, see assets/) rather than showing nothing - the
default itself ships pre-rendered as the same flat RGB buffers a real logo
would decode to, so it needs no Pillow to use even when Pillow is what's
missing. logo_for_operator() only actually returns None if that bundled
asset itself cannot be read off disk.

Keyed by the 3-letter ICAO operator code, the same code the headline is
already split out of an airline callsign to get (SKW3291 -> "SKW").
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

import requests

log = logging.getLogger("flightmatrix")

# The classic top-right corner mark, composited into this many pixels of a
# panel too narrow to spare a whole side column for it (see
# render.Renderer.render_flight / render.logo_size_for).
LOGO_SIZE = 14

# The bigger mark used instead, in a dedicated column to the right of the
# text on a panel wide enough to spare it without squeezing the text below
# its tuned 64px width - see render.NATIVE_TEXT_WIDTH.
BIG_LOGO_SIZE = 32

_LOGO_SOURCE_URL = "https://raw.githubusercontent.com/sexym0nk3y/airline-logos/main/logos/{code}.png"

_ASSETS_DIR = Path(__file__).parent / "assets"

# Per-process cache: once an (operator code, size) pair has been resolved -
# to real art, to "confirmed no logo" (the bundled default), or (implicitly,
# via a result that never gets cached on a transient failure - see below)
# left to retry - later sightings of the same operator at the same size are
# a dict lookup, not a disk read or a PIL decode. The raw downloaded PNG is
# shared across sizes (see _raw_path); only the decoded/resized RGB buffer
# is cached per size. Looked up once per newly-tracked flight (see
# daemon.py's poll()), not from the render hot path, but keeping it cheap
# here too costs nothing.
_cache: dict[tuple[str, int], bytes | None] = {}

# The bundled default mark, keyed by size, loaded from disk on first use -
# see _default_logo().
_default_cache: dict[int, bytes | None] = {}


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


def _default_logo(size: int) -> bytes | None:
    """The bundled fallback mark - a plain plane silhouette - pre-rendered
    to a flat size x size RGB buffer, same as a real logo would decode to,
    so it needs no Pillow to use. None only if the asset itself could not
    be read, which should not happen for a size render.py actually asks
    for (LOGO_SIZE or BIG_LOGO_SIZE, the only ones shipped)."""
    if size in _default_cache:
        return _default_cache[size]
    try:
        data = (_ASSETS_DIR / f"default_logo_{size}.rgb").read_bytes()
    except OSError as exc:
        log.warning("Could not read the bundled default logo (size %d): %s", size, exc)
        data = None
    _default_cache[size] = data
    return data


def is_default_logo(rgb: bytes | None, size: int) -> bool:
    """Whether a value logo_for_operator returned is the bundled default
    mark rather than a real downloaded one - for diagnostics/logging only,
    render.py draws either the same way."""
    return rgb is not None and rgb == _default_logo(size)


def logo_for_operator(code: str, cache_dir: Path, session: requests.Session | None = None,
                      timeout: float = 5.0, size: int = LOGO_SIZE) -> bytes | None:
    """A flat size x size RGB buffer for this ICAO operator code - the real
    downloaded mark when one is available, otherwise the bundled default
    (see module docstring). size is LOGO_SIZE or BIG_LOGO_SIZE depending on
    which mark the panel has room for - see render.logo_size_for.
    """
    key = (code, size)
    if key in _cache:
        return _cache[key]

    raw_path = _raw_path(cache_dir, code)
    if raw_path.exists():
        raw = raw_path.read_bytes()
    elif _missing_path(cache_dir, code).exists():
        _cache[key] = _default_logo(size)
        return _cache[key]
    else:
        try:
            raw = _download(code, session, timeout)
        except _NotFound:
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                _missing_path(cache_dir, code).touch()
            except OSError as exc:
                log.warning("Could not write the logo cache: %s", exc)
            _cache[key] = _default_logo(size)
            return _cache[key]
        except requests.RequestException as exc:
            log.warning("Could not download a logo for %s: %s", code, exc)
            # Not cached: a transient failure (network hiccup, DNS) should
            # be retried the next time this operator is seen, not stuck on
            # the default mark for the rest of the process's life like a
            # confirmed 404 is.
            return _default_logo(size)

        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            raw_path.write_bytes(raw)
        except OSError as exc:
            log.warning("Could not write the logo cache: %s", exc)

    rgb = _to_rgb(raw, size)
    if rgb is None:
        # No Pillow installed, or a corrupt/undecodable download - same "no
        # real art available" outcome as a confirmed-missing operator.
        rgb = _default_logo(size)
    _cache[key] = rgb
    return rgb
