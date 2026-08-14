"""Draw the 64x32 frame.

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
from dataclasses import dataclass

from .aeroapi import FlightInfo
from .font import ARROWS, FONT_LARGE, FONT_SMALL, BitmapFont
from .logos import LOGO_SIZE
from .settings import KM_PER_MILE
from .opensky import Aircraft

# Gap between the end of a scrolling string and the start of its repeat.
SCROLL_GAP_PX = 8
# Hold a scrolling line still this long at the start of each cycle so the first
# characters are actually readable.
SCROLL_PAUSE_SEC = 1.5
SCROLL_PX_PER_SEC = 12.0

COMPASS_POINTS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

# Airline callsign: 3-letter ICAO operator code + flight number (e.g. SKW3291,
# DAL1165). The trailing group keeps any letter suffix some callsigns carry.
AIRLINE_CALLSIGN = re.compile(r"^([A-Z]{3})(\d[0-9A-Z]*)$")


class Canvas:
    """Flat RGB frame buffer with just enough drawing to render text rows."""

    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.buf = bytearray(width * height * 3)

    def clear(self) -> None:
        # Zeroing in place avoids reallocating a 6 KB buffer 20 times a second.
        for i in range(len(self.buf)):
            self.buf[i] = 0

    def set_pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        if not (0 <= x < self.width and 0 <= y < self.height):
            return
        i = (y * self.width + x) * 3
        self.buf[i] = color[0]
        self.buf[i + 1] = color[1]
        self.buf[i + 2] = color[2]

    def hline(self, x: int, y: int, length: int, color: tuple[int, int, int]) -> None:
        for dx in range(length):
            self.set_pixel(x + dx, y, color)

    def rect(self, x: int, y: int, w: int, h: int, color: tuple[int, int, int]) -> None:
        for dy in range(h):
            self.hline(x, y + dy, w, color)

    def blit(self, x: int, y: int, rows: tuple[str, ...], color: tuple[int, int, int]) -> None:
        """Draw a raw glyph bitmap, for the bearing arrows."""
        for dy, row in enumerate(rows):
            for dx, cell in enumerate(row):
                if cell == "#":
                    self.set_pixel(x + dx, y + dy, color)

    def blit_rgb(self, x: int, y: int, w: int, h: int, rgb: bytes) -> None:
        """Copy a flat w*h*3 RGB buffer onto the canvas at (x, y), clipped to
        the canvas bounds - for the airline logo mark (see logos.py), which
        arrives pre-cropped and pre-sized, so this is a plain pixel copy
        rather than anything that needs scaling."""
        for row in range(h):
            py = y + row
            if not (0 <= py < self.height):
                continue
            src_row = row * w * 3
            for col in range(w):
                px = x + col
                if not (0 <= px < self.width):
                    continue
                i = src_row + col * 3
                self.set_pixel(px, py, (rgb[i], rgb[i + 1], rgb[i + 2]))

    def text(self, x: int, y: int, text: str, font: BitmapFont,
             color: tuple[int, int, int], clip_x: int = 0, clip_w: int | None = None,
             bold: bool = False) -> int:
        """Blit text, honouring a horizontal clip window so scrolled rows stay
        inside their own column band. Returns the x after the last glyph.

        bold=True smears each lit pixel one column right, making strokes 2px
        wide; the per-glyph advance grows by 1 so glyphs do not merge."""
        clip_right = self.width if clip_w is None else clip_x + clip_w
        extra = 1 if bold else 0
        cx = x
        for char in text:
            rows = font.glyph(char)
            # Cheap reject for glyphs entirely outside the window, which matters
            # when a long scrolling string is mostly off-panel.
            if cx + len(rows[0]) + extra > clip_x and cx < clip_right:
                for dy, row in enumerate(rows):
                    for dx, cell in enumerate(row):
                        if cell != "#":
                            continue
                        for bx in range(dx, dx + 1 + extra):  # dx, and dx+1 when bold
                            px = cx + bx
                            if clip_x <= px < clip_right:
                                self.set_pixel(px, y + dy, color)
            cx += font.advance(char) + extra
        return cx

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


class Renderer:
    """Turns an aircraft plus its AeroAPI record into frames.

    Row plan for 64x32, which is what the layout is tuned for:
        y 0-6    headline, 5x7, accent  - airline and flight number
        y 9-13   route, 3x5             - SLC > ATL
        y 15-19  type and altitude, 3x5
        y 21-25  distance, bearing, speed, 3x5
        y 27-31  proximity bar
    Taller panels get the same rows with the bar pushed to the bottom; shorter
    ones lose rows from the bottom up.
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

    def _distance(self, km: float) -> str:
        value = km if self.units == "km" else km / KM_PER_MILE
        return f"{value:.0f}{self.units.upper()}"

    def _row(self, index: int) -> int:
        # Detail rows are 6px apart starting under the 7px headline.
        return 9 + index * 6

    def _logo_clip(self, y: int, show_logo: bool) -> int:
        """Full width, unless the logo box (top-right, rows 0..LOGO_SIZE)
        shares this row's y position - then narrow enough to keep scrolling
        text from passing underneath the mark. At the original LOGO_SIZE
        only the headline row (y=0) qualified; a big enough mark reaches
        into the route row too, so this checks by position rather than
        hard-coding which row(s) that happens to be true for right now."""
        return self.width - LOGO_SIZE if show_logo and y < LOGO_SIZE else self.width

    def _scrolled(self, y: int, text: str, font: BitmapFont,
                  color: tuple[int, int, int], now: float, window: int | None = None) -> None:
        window = self.width if window is None else window
        offset = scroll_offset(text, font, window, now)
        if offset == 0:
            self.canvas.text(0, y, text, font, color, clip_x=0, clip_w=window)
            return
        cycle_px = font.text_width(text) + SCROLL_GAP_PX
        self.canvas.text(-offset, y, text, font, color, clip_x=0, clip_w=window)
        # Second copy so the line wraps continuously instead of going blank.
        self.canvas.text(-offset + cycle_px, y, text, font, color, clip_x=0, clip_w=window)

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
            trend = " +"
        elif ac.vertical_rate_fpm < -300:
            trend = " -"
        if info.found and info.aircraft_type:
            return f"{info.aircraft_type} {alt}{trend}"
        return f"{alt}{trend}"

    def _stats(self, ac: Aircraft) -> str:
        return f"{self._distance(ac.distance_km)} {ac.velocity_kt:.0f}KT"

    def render_flight(self, ac: Aircraft, info: FlightInfo, now: float | None = None,
                      logo: bytes | None = None) -> bytes:
        """logo, if given, is a pre-cropped, pre-sized LOGO_SIZE x LOGO_SIZE
        flat RGB buffer (see logos.logo_for_operator) composited into the
        top-right corner - skipped if the real panel is not at least
        LOGO_SIZE in both dimensions, same as an unmapped operator or one
        whose art has not finished downloading yet."""
        now = now if now is not None else time.time()
        c = self.canvas
        c.clear()

        show_logo = logo is not None and self.width >= LOGO_SIZE and self.height >= LOGO_SIZE
        self._scrolled(0, self._headline(ac, info), FONT_LARGE, self.theme.accent, now,
                       window=self._logo_clip(0, show_logo))
        self._scrolled(self._row(0), self._route(ac, info), FONT_SMALL, self.theme.text, now,
                       window=self._logo_clip(self._row(0), show_logo))
        self._scrolled(self._row(1), self._detail(ac, info), FONT_SMALL, self.theme.text, now,
                       window=self._logo_clip(self._row(1), show_logo))

        # The stats row keeps the right-hand 6px clear for the bearing arrow, so
        # it gets a narrower scroll window than the rows above it.
        stats_window = max(0, self.width - 6)
        self._scrolled(self._row(2), self._stats(ac), FONT_SMALL, self.theme.text, now,
                       window=stats_window)
        c.blit(self.width - 5, self._row(2), ARROWS[compass(ac.bearing_deg)], self.theme.accent)

        self._proximity_bar(ac)

        if show_logo:
            c.blit_rgb(self.width - LOGO_SIZE, 0, LOGO_SIZE, LOGO_SIZE, logo)

        return bytes(c.buf)

    def _proximity_bar(self, ac: Aircraft) -> None:
        y = self.height - 2
        if y <= self._row(2) + 5:
            return  # not enough room on a short panel

        self.canvas.hline(0, y, self.width, self.theme.dim)
        # Full bar directly overhead, empty at the edge of the search radius.
        fraction = max(0.0, min(1.0, 1.0 - ac.distance_km / self.radius_km))
        filled = int(self.width * fraction)
        if filled:
            self.canvas.hline(0, y, filled, self.theme.accent)
            self.canvas.hline(0, y + 1, filled, self.theme.accent)

    def render_idle(self, mode: str = "blank", now: float | None = None,
                    label: str | None = None) -> bytes:
        now = now if now is not None else time.time()
        c = self.canvas
        c.clear()

        if mode == "clock":
            lt = time.localtime(now)
            y = (self.height - 7) // 2 - 4
            # Bold (2px strokes) so the clock reads clearly across the room.
            if self.clock_24:
                stamp = time.strftime("%H:%M", lt)
                x = max(0, (self.width - FONT_LARGE.text_width(stamp, bold=True)) // 2)
                c.text(x, y, stamp, FONT_LARGE, self.theme.text, bold=True)
            else:
                # 12-hour: big bold time with the leading zero stripped, plus a
                # small AM/PM to its right, centered as a group.
                stamp = f"{lt.tm_hour % 12 or 12}:{lt.tm_min:02d}"
                mer = "AM" if lt.tm_hour < 12 else "PM"
                gap = 2
                big_w = FONT_LARGE.text_width(stamp, bold=True)
                total = big_w + gap + FONT_SMALL.text_width(mer)
                x = max(0, (self.width - total) // 2)
                c.text(x, y, stamp, FONT_LARGE, self.theme.text, bold=True)
                c.text(x + big_w + gap, y + 2, mer, FONT_SMALL, self.theme.text)
            # Caller can override the sub-label (e.g. "OPENSKY LIMIT") so a
            # rate-limited display does not read as empty sky.
            sub = label or "NO TRAFFIC"
            lx = max(0, (self.width - FONT_SMALL.text_width(sub)) // 2)
            c.text(lx, (self.height - 7) // 2 + 6, sub, FONT_SMALL, self.theme.dim)

        return bytes(c.buf)

    def render_test_pattern(self) -> bytes:
        """A frame with known landmarks, for checking the model geometry."""
        c = self.canvas
        c.clear()

        # Corner markers: red top-left, green top-right, blue bottom-left,
        # white bottom-right. If those land somewhere unexpected the overlay
        # model's orientation or start corner is wrong.
        c.rect(0, 0, 3, 3, (255, 0, 0))
        c.rect(self.width - 3, 0, 3, 3, (0, 255, 0))
        c.rect(0, self.height - 3, 3, 3, (0, 0, 255))
        c.rect(self.width - 3, self.height - 3, 3, 3, (255, 255, 255))

        c.text(2, 1, "FLIGHTMATRIX", FONT_SMALL, self.theme.accent)
        c.text(5, 8, f"{self.width}X{self.height}", FONT_SMALL, self.theme.text)
        c.text(5, 15, "DAL 1234", FONT_SMALL, self.theme.text)
        c.text(5, 22, "SLC > ATL", FONT_SMALL, self.theme.dim)
        return bytes(c.buf)


def _main() -> int:
    """python3 -m flightmatrix.render [--dump FILE] [--test-pattern]"""
    import argparse
    import logging

    parser = argparse.ArgumentParser(description="FlightMatrix renderer")
    parser.add_argument("--dump", metavar="FILE",
                        help="write a PNG instead of touching the panel")
    parser.add_argument("--test-pattern", action="store_true",
                        help="push a geometry test pattern to the overlay model")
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
        frame = renderer.render_flight(sample, info, now=args.seconds)
        renderer.canvas.buf[:] = frame
        with open(args.dump, "wb") as fh:
            fh.write(renderer.canvas.to_png())
        print(f"Wrote {args.dump} ({args.width}x{args.height})")
        return 0

    if args.test_pattern:
        from .output import OverlayOutput
        from .settings import Settings

        cfg = Settings.load()
        out = OverlayOutput(cfg.str("OverlayModel"))
        out.open()
        renderer = Renderer(out.width, out.height)
        out.enable()
        out.push(renderer.render_test_pattern())
        print(f"Test pattern pushed to '{cfg.str('OverlayModel')}' "
              f"({out.width}x{out.height}). It stays until the daemon or a "
              f"sequence overwrites it.")
        out.close()
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
