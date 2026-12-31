"""Draw a frame for any wall from one panel up to 5 wide x 6 tall.

Deliberately no Pillow at runtime. The whole job is blitting hand-drawn 3x5 and
5x7 glyphs onto a flat RGB bytearray, which stdlib does fine, and a BeagleBone
does not need to carry an imaging library to run a text display. The only place
an image is produced is the --dump debugging path, which writes a PNG through
zlib.
"""

from __future__ import annotations

import re
import struct
import time
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache

from .aeroapi import FlightInfo
from .font import ARROWS, FONT_LARGE, FONT_SMALL, BitmapFont
from .santa import Santa, portrait
from .settings import KM_PER_MILE
from .logos import Logo, LogoSpace
from .opensky import Aircraft

# Gap between the end of a scrolling string and the start of its repeat.
SCROLL_GAP_PX = 8
# Hold a scrolling line still this long at the start of each cycle so the first
# characters are actually readable.
SCROLL_PAUSE_SEC = 1.5
SCROLL_PX_PER_SEC = 12.0
# How long the test pattern stays up.
TEST_PATTERN_SEC = 60

COMPASS_POINTS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

# Airline callsign: 3-letter ICAO operator code + flight number (e.g. SKW3291,
# DAL1165). The trailing group keeps any letter suffix some callsigns carry.
AIRLINE_CALLSIGN = re.compile(r"^([A-Z]{3})(\d[0-9A-Z]*)$")


@lru_cache(maxsize=512)
def _glyph_runs(rows: tuple[str, ...], bold: bool) -> tuple[tuple[int, int, int], ...]:
    """A glyph as horizontal (dx, dy, length) runs of lit pixels.

    bold smears each lit pixel one column right, making strokes 2px wide."""
    runs = []
    for dy, row in enumerate(rows):
        cells = [c == "#" for c in row] + [False]
        if bold:
            cells = [cells[i] or (i > 0 and cells[i - 1]) for i in range(len(cells))] + [False]
        start = None
        for dx, lit in enumerate(cells):
            if lit and start is None:
                start = dx
            elif not lit and start is not None:
                runs.append((start, dy, dx - start))
                start = None
    return tuple(runs)


class Canvas:
    """Flat RGB frame buffer with just enough drawing to render text rows.

    Everything is drawn as horizontal runs written in one slice. A 5x6 wall is
    30 times the pixels of one panel, far too many to set one at a time from
    Python on a BeagleBone. Coordinates are always physical pixels; scale only
    enlarges the thing being drawn."""

    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.buf = bytearray(width * height * 3)
        self._blank = bytes(width * height * 3)

    def clear(self) -> None:
        self.buf[:] = self._blank

    def rect(self, x: int, y: int, w: int, h: int, color: tuple[int, int, int]) -> None:
        left, right = max(0, x), min(self.width, x + w)
        if right <= left:
            return
        line = bytes(color) * (right - left)
        stride = self.width * 3
        for row in range(max(0, y), min(self.height, y + h)):
            i = row * stride + left * 3
            self.buf[i:i + len(line)] = line

    def set_pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        self.rect(x, y, 1, 1, color)

    def hline(self, x: int, y: int, length: int, color: tuple[int, int, int]) -> None:
        self.rect(x, y, length, 1, color)

    def blit(self, x: int, y: int, rows: tuple[str, ...], color: tuple[int, int, int],
             scale: int = 1) -> None:
        """Draw a raw glyph bitmap, for the bearing arrows."""
        for dx, dy, length in _glyph_runs(rows, False):
            self.rect(x + dx * scale, y + dy * scale, length * scale, scale, color)

    def text(self, x: int, y: int, text: str, font: BitmapFont,
             color: tuple[int, int, int], clip_x: int = 0, clip_w: int | None = None,
             bold: bool = False, scale: int = 1) -> int:
        """Blit text, honouring a horizontal clip window so scrolled rows stay
        inside their own column band. Returns the x after the last glyph.

        With bold the per-glyph advance grows by 1 so glyphs do not merge."""
        clip_right = self.width if clip_w is None else clip_x + clip_w
        extra = 1 if bold else 0
        cx = x
        for char in text:
            advance = (font.advance(char) + extra) * scale
            # Cheap reject for glyphs entirely outside the window, which matters
            # when a long scrolling string is mostly off-panel.
            if cx + advance > clip_x and cx < clip_right:
                for dx, dy, length in _glyph_runs(font.glyph(char), bold):
                    left = max(clip_x, cx + dx * scale)
                    right = min(clip_right, cx + (dx + length) * scale)
                    self.rect(left, y + dy * scale, right - left, scale, color)
            cx += advance
        return cx

    def image(self, x: int, y: int, width: int, height: int, rgb: bytes) -> None:
        """Copy in an RGB image, which must fit on the canvas."""
        line = width * 3
        for row in range(height):
            i = ((y + row) * self.width + x) * 3
            self.buf[i:i + line] = rgb[row * line:(row + 1) * line]

    def to_png(self) -> bytes:
        """Encode as a PNG. Debugging only."""
        raw = bytearray()
        stride = self.width * 3
        for y in range(self.height):
            raw.append(0)  # no per-scanline filter
            raw.extend(self.buf[y * stride:(y + 1) * stride])

        def chunk(tag: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        header = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", header)
                + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
                + chunk(b"IEND", b""))


def scroll_offset(text: str, font: BitmapFont, window_px: int, now: float) -> int:
    """Pixels to shift a line left, 0 when it already fits."""
    text_px = font.text_width(text)
    if text_px <= window_px:
        return 0
    cycle_px = text_px + SCROLL_GAP_PX
    cycle_sec = SCROLL_PAUSE_SEC + cycle_px / SCROLL_PX_PER_SEC
    phase = now % cycle_sec
    if phase < SCROLL_PAUSE_SEC:
        return 0
    return int((phase - SCROLL_PAUSE_SEC) * SCROLL_PX_PER_SEC) % cycle_px


def airline_code(callsign: str) -> str:
    """The ICAO airline code in a callsign (DAL1234 -> DAL), or "" without one."""
    m = AIRLINE_CALLSIGN.match(callsign.strip())
    return m.group(1) if m else ""


def compass(bearing: float) -> str:
    return COMPASS_POINTS[int((bearing + 22.5) % 360 // 45)]


def format_altitude(ft: float) -> str:
    """FL350 above the transition altitude, plain feet below it."""
    if ft >= 18000:
        return f"FL{int(round(ft / 100)):03d}"
    return f"{int(round(ft / 100) * 100)}FT"


@dataclass
class Theme:
    text: tuple[int, int, int] = (255, 255, 255)
    accent: tuple[int, int, int] = (255, 170, 0)
    dim: tuple[int, int, int] = (0, 90, 140)


@dataclass(frozen=True)
class Block:
    """A region of the wall. x and y are physical pixels; width and height are
    logical ones, each drawn as a scale x scale square."""
    x: int
    y: int
    width: int
    height: int
    scale: int


@dataclass(frozen=True)
class Layout:
    main: Block
    listing: Block | None = None
    rows: int = 0  # how many other flights the listing has room for

    @property
    def logo_size(self) -> int:
        """Side in pixels of the airline logo at the main flight's top right, or 0.

        It sits above the bearing arrow, and only in width beyond the 64 columns
        the text is designed for, so a logo never makes a line scroll that would
        fit without one on a single panel."""
        spare = (self.main.width - BASE_W) * self.main.scale - LOGO_GAP
        size = min(spare, 20 * self.main.scale)
        return size if size >= LOGO_MIN and self.main.height >= BASE_H else 0

    @property
    def logo_space(self) -> LogoSpace | None:
        """Room for a logo, or None. Names get a wide, short box beside only the
        headline and route, so the longer type and altitude row keeps its width."""
        if not self.logo_size:
            return None
        scale = self.main.scale
        wide = (self.main.width - LOGO_WIDE_TEXT_W) * scale - LOGO_GAP
        return LogoSpace(self.logo_size, wide, 14 * scale)


# The main flight is designed on this grid and enlarged in whole steps.
BASE_W, BASE_H = 64, 32
# Logos smaller than this are unreadable. The gap keeps text off them.
LOGO_MIN, LOGO_GAP = 24, 4
# Columns left for the headline and route beside a wide logo.
LOGO_WIDE_TEXT_W = 52
# List rows are 5px text plus a 2px gap.
LIST_PITCH = 7
LIST_MIN_ROWS = 2
# Logical width at which a list row has room for a route.
LIST_ROUTE_W = 120


def _plan_list(x: int, y: int, w: int, h: int, max_scale: int) -> tuple[Block, int] | None:
    """The biggest text that still fits a useful list in this many pixels.

    Smaller text with routes beats bigger text without them."""
    for min_width in (LIST_ROUTE_W, BASE_W):
        for scale in range(max_scale, 0, -1):
            block = Block(x, y, w // scale, h // scale, scale)
            rows = block.height // LIST_PITCH
            if rows >= LIST_MIN_ROWS and block.width >= min_width:
                return block, rows
    return None


def plan_layout(width: int, height: int) -> Layout:
    """Bigger, then more: enlarge the main flight as far as the wall allows, then
    give whatever is left below it, or to its right, to a list of other flights.

    When the biggest size would leave no room for a list, a main flight at 3x or
    more gives up one step for it. At 2x that would cost too much legibility."""
    scale = max(1, min(width // BASE_W, height // BASE_H))
    layout = _plan_at(width, height, scale)
    if layout.listing is None and scale >= 3:
        layout = _plan_at(width, height, scale - 1)
    return layout


def _plan_at(width: int, height: int, scale: int) -> Layout:
    main_w, main_h = BASE_W * scale, BASE_H * scale

    below = _plan_list(0, main_h, width, height - main_h, scale)
    right = _plan_list(main_w, 0, width - main_w, height, scale)
    if below and right:
        # Only when neither dimension divides evenly. Keep the roomier one.
        if width * (height - main_h) >= (width - main_w) * height:
            right = None
        else:
            below = None

    if below:
        return Layout(Block(0, 0, width // scale, BASE_H, scale), *below)
    if right:
        return Layout(Block(0, 0, BASE_W, height // scale, scale), *right)
    return Layout(Block(0, 0, width // scale, height // scale, scale))


class View:
    """Records drawing into one block, translating logical to physical pixels.

    Recording rather than drawing lets the renderer notice that a frame is the
    same as the last one, which most are between scroll steps."""

    def __init__(self, ops: list, block: Block):
        self.ops = ops
        self.block = block
        self.width = block.width
        self.height = block.height

    def text(self, x: int, y: int, text: str, font: BitmapFont, color: tuple[int, int, int],
             clip_x: int = 0, clip_w: int | None = None, bold: bool = False) -> None:
        b = self.block
        clip_w = self.width - clip_x if clip_w is None else clip_w
        self.ops.append(("text", b.x + x * b.scale, b.y + y * b.scale, text, font, color,
                         b.x + clip_x * b.scale, clip_w * b.scale, bold, b.scale))

    def rect(self, x: int, y: int, w: int, h: int, color: tuple[int, int, int]) -> None:
        b = self.block
        self.ops.append(("rect", b.x + x * b.scale, b.y + y * b.scale,
                         w * b.scale, h * b.scale, color))

    def blit(self, x: int, y: int, rows: tuple[str, ...], color: tuple[int, int, int]) -> None:
        b = self.block
        self.ops.append(("blit", b.x + x * b.scale, b.y + y * b.scale, rows, color, b.scale))

    def scrolled(self, y: int, text: str, font: BitmapFont, color: tuple[int, int, int],
                 now: float, window: int | None = None, x: int = 0) -> None:
        window = self.width - x if window is None else window
        offset = scroll_offset(text, font, window, now)
        self.text(x - offset, y, text, font, color, clip_x=x, clip_w=window)
        if offset:
            # Second copy so the line wraps continuously instead of going blank.
            cycle_px = font.text_width(text) + SCROLL_GAP_PX
            self.text(x - offset + cycle_px, y, text, font, color, clip_x=x, clip_w=window)


class Renderer:
    """Turns an aircraft plus its AeroAPI record into frames.

    Row plan for the main flight, in logical pixels on a 64x32 grid:
        y 0-6    headline, 5x7, accent  - airline and flight number
        y 9-13   route, 4x5             - SLC > ATL
        y 15-19  type and altitude, 4x5
        y 21-25  distance, bearing, speed, 4x5
        y 30-31  proximity bar
    plan_layout() decides how far that is enlarged and where the list of other
    flights goes. Panels too short for the four rows get the headline and one
    scrolling line carrying everything else.
    """

    def __init__(self, width: int = 64, height: int = 32, theme: Theme | None = None,
                 units: str = "mi", radius_km: float = 40.0, clock_24: bool = True):
        self.width = width
        self.height = height
        self.theme = theme or Theme()
        self.units = "km" if units == "km" else "mi"
        # The proximity bar is drawn relative to the configured search radius, so
        # a full bar always means directly overhead whatever the radius is.
        self.radius_km = radius_km if radius_km > 0 else 40.0
        self.clock_24 = clock_24
        self.canvas = Canvas(width, height)
        self.layout = plan_layout(width, height)
        # The idle clock and test pattern have no list, so they use the whole wall.
        scale = self.layout.main.scale
        self._whole = Block(0, 0, width // scale, height // scale, scale)
        self._portrait: bytes | None = None
        self._last_ops: list | None = None
        self._last_frame = b""

    def _paint(self, ops: list) -> bytes:
        """Draw the recorded operations, or reuse the last frame if identical."""
        if ops != self._last_ops:
            self.canvas.clear()
            for name, *args in ops:
                getattr(self.canvas, name)(*args)
            self._last_ops = ops
            self._last_frame = bytes(self.canvas.buf)
        return self._last_frame

    def _distance(self, km: float) -> str:
        value = km if self.units == "km" else km / KM_PER_MILE
        return f"{value:.0f}{self.units.upper()}"

    def _row(self, index: int) -> int:
        # Detail rows are 6px apart starting under the 7px headline.
        return 9 + index * 6

    def _headline(self, ac: Aircraft, info: FlightInfo) -> str:
        # Derive the headline from the ADS-B callsign, not AeroAPI. An airline
        # callsign is the 3-letter ICAO operator code plus the flight number
        # (SKW3291), so splitting it gives "SKW 3291" - exactly what FlightAware
        # and FR24 show. AeroAPI's operator_iata would give "OO 3291" instead,
        # and the ICAO form is what people recognise. GA tail numbers (N355TH)
        # do not match the pattern and are shown whole.
        cs = ac.callsign.strip()
        m = AIRLINE_CALLSIGN.match(cs)
        if m:
            return f"{m.group(1)} {m.group(2)}"
        return cs or ac.icao24.upper() or "UNKNOWN"

    def _route(self, ac: Aircraft, info: FlightInfo) -> str:
        if info.found and info.origin and info.destination:
            return f"{info.origin} > {info.destination}"
        if info.found and info.destination:
            return f"TO {info.destination}"
        # GA traffic often has an origin airport but no filed destination. Showing
        # where it came from beats falling straight back to the country.
        if info.found and info.origin:
            return f"FROM {info.origin}"
        return ac.origin_country.upper() or "ROUTE UNKNOWN"

    def _detail(self, ac: Aircraft, info: FlightInfo) -> str:
        alt = format_altitude(ac.altitude_ft)
        trend = ""
        if ac.vertical_rate_fpm > 300:
            trend = "▲"
        elif ac.vertical_rate_fpm < -300:
            trend = "▼"
        if info.found and info.aircraft_type:
            return f"{info.aircraft_type} {alt}{trend}"
        return f"{alt}{trend}"

    def _stats(self, ac: Aircraft) -> str:
        return f"{self._distance(ac.distance_km)} {ac.velocity_kt:.0f}KT"

    def render_flight(self, ac: Aircraft, info: FlightInfo, now: float | None = None,
                      others: Sequence[tuple[Aircraft, FlightInfo]] = (),
                      logo: Logo | None = None) -> bytes:
        """logo must be made for layout.logo_space. None leaves the space black."""
        now = now if now is not None else time.time()
        ops: list = []
        main = self.layout.main
        w, h, rgb = self._pick_logo(ac, info, logo)
        self._draw_main(View(ops, main), ac, info, now, w, h)
        if rgb:
            ops.append(("image", main.x + main.width * main.scale - w, main.y, w, h, rgb))
        if self.layout.listing and others:
            self._draw_list(View(ops, self.layout.listing), others[:self.layout.rows], now)
        return self._paint(ops)

    def render_santa(self, santa: Santa, now: float | None = None) -> bytes:
        """The main block and list, telling Santa's story instead of a flight's."""
        now = now if now is not None else time.time()
        ops: list = []
        v = View(ops, self.layout.main)
        size = self.layout.logo_size
        beside = (v.width * v.block.scale - size - LOGO_GAP) // v.block.scale if size else v.width
        red = (255, 40, 40)

        over = santa.last_stop.upper() or "ON HIS WAY"
        coming = f"NEXT {santa.next_stop.upper()}" if santa.next_stop else "HO HO HO"
        away = f"{self._distance(santa.distance_km)} AWAY"
        v.scrolled(0, "SANTA", FONT_LARGE, red, now, window=beside)
        if v.height < self._row(2) + FONT_SMALL.height:
            v.scrolled(self._row(0), f"{over}  {coming}  {away}", FONT_SMALL, self.theme.text, now)
        else:
            v.scrolled(self._row(0), over, FONT_SMALL, self.theme.text, now, window=beside)
            v.scrolled(self._row(1), coming, FONT_SMALL, (60, 220, 90), now, window=beside)
            v.scrolled(self._row(2), away, FONT_SMALL, self.theme.text, now,
                       window=max(0, v.width - 6))
            v.blit(v.width - 5, self._row(2), ARROWS[compass(santa.bearing_deg)],
                   self.theme.accent)
            # Full overhead, empty on the far side of the world.
            self._bar(v, 1.0 - santa.distance_km / 20015.0)
        if size:
            if self._portrait is None:
                self._portrait = portrait(size)
            ops.append(("image", v.width * v.block.scale - size, 0, size, size, self._portrait))

        if self.layout.listing:
            self._draw_santa_facts(View(ops, self.layout.listing), santa, now)
        return self._paint(ops)

    def _draw_santa_facts(self, v: View, santa: Santa, now: float) -> None:
        facts = []
        if santa.gifts is not None:
            facts.append(("GIFTS", f"{santa.gifts:,}"))
        if santa.seconds_to_next is not None:
            minutes, seconds = divmod(int(santa.seconds_to_next), 60)
            facts.append(("NEXT STOP IN", f"{minutes}:{seconds:02d}"))
        if santa.speed_kmh:
            speed = santa.speed_kmh if self.units == "km" else santa.speed_kmh / KM_PER_MILE
            # Rounded, or the last digits flicker too fast to read.
            facts.append(("SPEED", f"{round(speed, -2):,.0f} {'KM/H' if self.units == 'km' else 'MPH'}"))
        facts.append(("DEMO" if santa.demo else "DATA", "NORAD TRACKS SANTA"))

        left = 0
        if v.block.x > 0:
            v.rect(0, 0, 1, v.height, self.theme.dim)
            left = 3
        rows = facts[:self.layout.rows]
        y = max(0, (v.height - (len(rows) * LIST_PITCH - 2)) // 2)
        for label, value in rows:
            value_w = FONT_SMALL.text_width(value)
            if left + FONT_SMALL.text_width(label) + 3 + value_w <= v.width:
                v.text(left, y, label, FONT_SMALL, self.theme.accent)
                v.text(v.width - value_w, y, value, FONT_SMALL, self.theme.text)
            else:
                v.scrolled(y, f"{label} {value}", FONT_SMALL, self.theme.text, now, x=left)
            y += LIST_PITCH

    def _pick_logo(self, ac: Aircraft, info: FlightInfo,
                   logo: Logo | None) -> tuple[int, int, bytes | None]:
        """(width, height, pixels) of the version to draw, zeros for none."""
        space = self.layout.logo_space
        if logo is None or space is None:
            return 0, 0, None
        if (logo.wide and len(logo.wide) == space.wide_w * space.wide_h * 3
                and FONT_LARGE.fits(self._headline(ac, info), LOGO_WIDE_TEXT_W)
                and FONT_SMALL.fits(self._route(ac, info), LOGO_WIDE_TEXT_W)):
            return space.wide_w, space.wide_h, logo.wide
        if len(logo.square) == space.size ** 2 * 3:
            return space.size, space.size, logo.square
        return 0, 0, None

    def _draw_main(self, v: View, ac: Aircraft, info: FlightInfo, now: float,
                   logo_w: int = 0, logo_h: int = 0) -> None:
        # Rows beside the logo end short of it.
        beside = v.width
        if logo_w:
            beside = (v.width * v.block.scale - logo_w - LOGO_GAP) // v.block.scale
        detail = beside if logo_h > self._row(1) * v.block.scale else v.width
        v.scrolled(0, self._headline(ac, info), FONT_LARGE, self.theme.accent, now, window=beside)

        if v.height < self._row(2) + FONT_SMALL.height:
            line = "  ".join((self._route(ac, info), self._detail(ac, info), self._stats(ac)))
            v.scrolled(self._row(0), line, FONT_SMALL, self.theme.text, now)
            return

        v.scrolled(self._row(0), self._route(ac, info), FONT_SMALL, self.theme.text, now,
                   window=beside)
        v.scrolled(self._row(1), self._detail(ac, info), FONT_SMALL, self.theme.text, now,
                   window=detail)

        # The stats row keeps the right-hand 6px clear for the bearing arrow, so
        # it gets a narrower scroll window than the rows above it.
        v.scrolled(self._row(2), self._stats(ac), FONT_SMALL, self.theme.text, now,
                   window=max(0, v.width - 6))
        v.blit(v.width - 5, self._row(2), ARROWS[compass(ac.bearing_deg)], self.theme.accent)

        self._proximity_bar(v, ac)

    def _draw_list(self, v: View, flights: Sequence[tuple[Aircraft, FlightInfo]],
                   now: float) -> None:
        """One row per flight: callsign, route, altitude, distance, bearing. The
        route and altitude are left out when the list is too narrow for them."""
        left = 0
        if v.block.x > 0:
            # Beside the main flight it needs a divider. Below it, the proximity
            # bar already runs the full width and does that job.
            v.rect(0, 0, 1, v.height, self.theme.dim)
            left = 3

        gap = 3
        names = [self._headline(ac, info) for ac, info in flights]
        distances = [self._distance(ac.distance_km) for ac, _ in flights]
        name_w = max(FONT_SMALL.text_width(n) for n in names)
        dist_w = max(FONT_SMALL.text_width(d) for d in distances)

        # On a narrow list the callsign matters more than the arrow.
        right = v.width
        show_arrow = left + name_w + gap + dist_w + gap + 5 <= right
        if show_arrow:
            right -= 5 + gap
        name_w = min(name_w, right - dist_w - gap - left)
        route_x = left + name_w + 2 * gap
        route_w = right - dist_w - 2 * gap - route_x

        # Altitude goes between route and distance, once a route has its space.
        altitudes = [format_altitude(ac.altitude_ft) for ac, _ in flights]
        alt_w = max(FONT_SMALL.text_width(a) for a in altitudes)
        alt_right = right - dist_w - 2 * gap
        show_altitude = route_w >= FONT_SMALL.text_width("SLC > ATL") + 2 * gap + alt_w
        if show_altitude:
            route_w -= alt_w + 2 * gap

        y = max(0, (v.height - (self.layout.rows * LIST_PITCH - 2)) // 2)
        for (ac, info), name, altitude, distance in zip(flights, names, altitudes, distances):
            v.scrolled(y, name, FONT_SMALL, self.theme.accent, now, window=name_w, x=left)
            if info.found and (info.origin or info.destination):
                route = self._route(ac, info)
                if FONT_SMALL.fits(route, route_w):
                    v.text(route_x, y, route, FONT_SMALL, self.theme.text)
            if show_altitude:
                v.text(alt_right - FONT_SMALL.text_width(altitude), y, altitude, FONT_SMALL,
                       self.theme.text)
            v.text(right - FONT_SMALL.text_width(distance), y, distance, FONT_SMALL,
                   self.theme.text)
            if show_arrow:
                v.blit(v.width - 5, y, ARROWS[compass(ac.bearing_deg)], self.theme.accent)
            y += LIST_PITCH

    def _proximity_bar(self, v: View, ac: Aircraft) -> None:
        # Full bar directly overhead, empty at the edge of the search radius.
        self._bar(v, 1.0 - ac.distance_km / self.radius_km)

    def _bar(self, v: View, fraction: float) -> None:
        y = v.height - 2
        if y <= self._row(2) + 5:
            return  # not enough room on a short panel

        v.rect(0, y, v.width, 1, self.theme.dim)
        filled = int(v.width * max(0.0, min(1.0, fraction)))
        if filled:
            v.rect(0, y, filled, 2, self.theme.accent)

    def render_idle(self, mode: str = "blank", now: float | None = None,
                    label: str | None = None) -> bytes:
        now = now if now is not None else time.time()
        ops: list = []
        if mode == "clock":
            self._draw_clock(View(ops, self._whole), now, label)
        return self._paint(ops)

    def _draw_clock(self, v: View, now: float, label: str | None) -> None:
        lt = time.localtime(now)
        y = (v.height - 7) // 2 - 4
        if self.clock_24:
            stamp, mer = time.strftime("%H:%M", lt), ""
        else:
            # 12-hour: big bold time with the leading zero stripped, plus a
            # small AM/PM to its right, centered as a group.
            stamp = f"{lt.tm_hour % 12 or 12}:{lt.tm_min:02d}"
            mer = "AM" if lt.tm_hour < 12 else "PM"

        # Bold (2px strokes) so the clock reads clearly across the room, unless
        # the panel is too narrow for it.
        bold = FONT_LARGE.text_width("00:00", bold=True) <= v.width
        big_w = FONT_LARGE.text_width(stamp, bold=bold)
        gap = 2
        total = big_w + gap + FONT_SMALL.text_width(mer) if mer else big_w
        if total > v.width:
            mer, total = "", big_w
        x = max(0, (v.width - total) // 2)
        v.text(x, y, stamp, FONT_LARGE, self.theme.text, bold=bold)
        if mer:
            v.text(x + big_w + gap, y + 2, mer, FONT_SMALL, self.theme.text)

        # Caller can override the sub-label (e.g. "OPENSKY LIMIT") so a
        # rate-limited display does not read as empty sky.
        sub = label or "NO TRAFFIC"
        sub_y = (v.height - 7) // 2 + 6
        if v.width >= BASE_W:
            lx = max(0, (v.width - FONT_SMALL.text_width(sub)) // 2)
            v.text(lx, sub_y, sub, FONT_SMALL, self.theme.dim)
        else:
            v.scrolled(sub_y, sub, FONT_SMALL, self.theme.dim, now)

    def render_test_pattern(self) -> bytes:
        """A frame with known landmarks, for checking the model geometry."""
        ops: list = []

        # Corner markers: red top-left, green top-right, blue bottom-left,
        # white bottom-right. If those land somewhere unexpected the overlay
        # model's orientation or start corner is wrong. Placed in physical
        # pixels so they sit in the true corners whatever the scale.
        size = 3 * self._whole.scale
        right, bottom = self.width - size, self.height - size
        for x, y, color in ((0, 0, (255, 0, 0)), (right, 0, (0, 255, 0)),
                            (0, bottom, (0, 0, 255)), (right, bottom, (255, 255, 255))):
            ops.append(("rect", x, y, size, size, color))

        v = View(ops, self._whole)
        v.text(2, 1, "FLIGHTMATRIX", FONT_SMALL, self.theme.accent)
        v.text(5, 8, f"{self.width}X{self.height}", FONT_SMALL, self.theme.text)
        v.text(5, 15, "DAL 1234", FONT_SMALL, self.theme.text)
        v.text(5, 22, "SLC > ATL", FONT_SMALL, self.theme.dim)
        return self._paint(ops)


def _show_test_pattern(seconds: float = TEST_PATTERN_SEC) -> int:
    """Put the test pattern on the panel for a while, then hand the panel back.

    Stop, and FPP going down, end it early with SIGTERM."""
    import signal

    import requests

    from .output import OverlayError, OverlayOutput
    from .settings import Settings, forget_pid, test_pid_file
    from .turn import take

    def leave(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # let the clean-up finish
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, leave)

    out = None
    enabled = False
    try:
        turn = take()  # held until this process exits
        if turn is None:
            print("The panel is still in use, so no test pattern was drawn.")
            return 1
        out = OverlayOutput(Settings.load().overlay_model())
        out.open()
        frame = Renderer(out.width, out.height).render_test_pattern()
        enabled = True
        out.enable()
        print(f"Showing the test pattern on '{out.model}' ({out.width}x{out.height}) "
              f"for {seconds:.0f} seconds", flush=True)
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            out.push(frame)
            time.sleep(min(1.0, seconds))
        return 0
    except (OverlayError, requests.RequestException) as exc:
        print(f"The test pattern could not be shown: {exc}")
        return 1
    finally:
        if enabled:
            try:
                out.clear()
                out.disable()
            except requests.RequestException as exc:
                print(f"Could not release the overlay model: {exc}")
        forget_pid(test_pid_file())


def _main() -> int:
    """python3 -m flightmatrix.render [--dump FILE] [--test-pattern]"""
    import argparse
    import logging

    parser = argparse.ArgumentParser(description="FlightMatrix renderer")
    parser.add_argument("--dump", metavar="FILE",
                        help="write a PNG instead of touching the panel")
    parser.add_argument("--test-pattern", action="store_true",
                        help="show a geometry test pattern on the panel for a minute")
    parser.add_argument("--width", type=int, default=64)
    parser.add_argument("--height", type=int, default=32)
    parser.add_argument("--seconds", type=float, default=0.0,
                        help="fake elapsed time, to capture a mid-scroll frame")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    renderer = Renderer(args.width, args.height)

    if args.dump:
        sample = Aircraft(
            icao24="a1b2c3", callsign="DAL1234", latitude=41.2, longitude=-112.1,
            altitude_ft=34000, velocity_kt=451, heading_deg=95,
            vertical_rate_fpm=-640, on_ground=False, origin_country="United States",
            distance_km=12.4, bearing_deg=118.0)
        info = FlightInfo(callsign="DAL1234", airline="DL", aircraft_type="B738",
                          origin="SLC", destination="ATL", found=True)
        others = [
            (replace(sample, callsign=callsign, distance_km=km, bearing_deg=bearing),
             FlightInfo(callsign=callsign, origin=origin, destination=dest, found=bool(dest)))
            for callsign, km, bearing, origin, dest in (
                ("SKW3291", 19.3, 2, "SLC", "BOI"), ("UAL88", 30.6, 268, "DEN", "SFO"),
                ("N355TH", 33.0, 140, "", ""), ("AAL602", 35.4, 190, "PHX", "SLC"),
                ("SWA1910", 37.0, 225, "SLC", "LAS"), ("FDX1407", 39.1, 80, "MEM", "SLC"))]
        frame = renderer.render_flight(sample, info, now=args.seconds, others=others)
        renderer.canvas.buf[:] = frame
        with open(args.dump, "wb") as fh:
            fh.write(renderer.canvas.to_png())
        print(f"Wrote {args.dump} ({args.width}x{args.height})")
        return 0

    if args.test_pattern:
        return _show_test_pattern()

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
