"""Read plugin settings out of FPP's plugin settings file.

FPP writes plugin settings as ``Key = "value"`` lines in
``<mediadir>/config/plugin.fpp-FlightMatrix``. WriteSettingToFile() leaves JSON
values unquoted, so the reader here strips quotes the same way FPP's
ReadSettingFromFile() does rather than assuming they are always present.
"""

from __future__ import annotations

import os
from pathlib import Path

PLUGIN_NAME = "fpp-FlightMatrix"

KM_PER_MILE = 1.609344

DEFAULTS = {
    "ZipCode": "",
    "Country": "us",
    "Latitude": "41.089",
    "Longitude": "-112.064",
    # When on (the default), Latitude/Longitude/ZipCode above are ignored in
    # favor of FPP's own System Settings location - but stay saved as-is
    # regardless, so unchecking this later goes right back to them with
    # nothing to re-enter.
    "UseFppLocation": "1",
    # Distances are entered and displayed in Units; km is the internal canonical
    # unit because that is what the geometry and OpenSky both work in.
    "Units": "mi",
    "Radius": "25",
    # Superseded by Radius + Units. Still read so an existing install keeps its
    # configured range instead of silently snapping back to the default.
    "RadiusKm": "",
    "AltFloorFt": "500",
    "AltCeilingFt": "45000",
    # When on, an in-range airline flight always wins the display over a
    # personal/GA aircraft even if the GA one is closer - see
    # selector.SelectorConfig.prefer_airlines. Off by default so an existing
    # install's behavior does not change under it.
    "PreferAirlines": "0",
    # FPP auto-creates one overlay model per channel output; for a panel output
    # it is named "LED Panels". That is the sane default on a PocketScroller.
    "OverlayModel": "LED Panels",
    # When on (the default), the airline mark (real logo or the bundled
    # default - see logos.py) is drawn and a text row's window narrows or
    # stretches to make room for it. Off skips all of that: no lookup, no
    # download, no reserved column - every row gets the panel's full width,
    # same as an operator this project has never heard of.
    "ShowLogo": "1",
    "Fps": "20",
    "Brightness": "100",
    "AccentColor": "#FFAA00",
    "TextColor": "#FFFFFF",
    "IdleMode": "blank",
    "ClockFormat": "12",
    "OpenSkyClientId": "",
    "OpenSkyClientSecret": "",
    "PollIntervalSec": "30",
    "AeroApiEnabled": "0",
    "AeroApiKey": "",
    "AeroApiDailyCap": "100",
    "AeroApiCacheDays": "30",
    "AeroApiMaxEntries": "10000",
    "AutoStart": "0",
    # Active hours: only poll OpenSky between these local times (HH:MM). Empty =
    # always on. Saves the daily credit budget while nobody is watching.
    "ActiveStart": "",
    "ActiveEnd": "",
}


def media_dir() -> Path:
    return Path(os.environ.get("MEDIADIR", "/home/fpp/media"))


def log_dir() -> Path:
    return Path(os.environ.get("LOGDIR", str(media_dir() / "logs")))


def plugin_data_dir() -> Path:
    d = media_dir() / "plugindata"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_dir() -> Path:
    d = plugin_data_dir() / "fpp-FlightMatrix-cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_file() -> Path:
    return plugin_data_dir() / "fpp-FlightMatrix-state.json"


def pid_file() -> Path:
    return plugin_data_dir() / "fpp-FlightMatrix.pid"


def preview_file() -> Path:
    return plugin_data_dir() / "fpp-FlightMatrix-preview.png"


def settings_file() -> Path:
    return media_dir() / "config" / ("plugin." + PLUGIN_NAME)


class Settings:
    """Snapshot of the plugin settings, with typed accessors."""

    def __init__(self, values: dict[str, str], present: set[str] | None = None):
        self._values = values
        # Which keys the settings file actually carried. Needed to tell "the user
        # configured this" from "this fell back to a default", which is what the
        # RadiusKm migration below turns on.
        self._present = present or set()

    def configured(self, key: str) -> bool:
        return key in self._present and self._values.get(key, "") != ""

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        values = dict(DEFAULTS)
        present: set[str] = set()
        path = path or settings_file()
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return cls(values, present)

        for line in raw.splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if not key:
                continue
            # Match ReadSettingFromFile(): trim whitespace and surrounding quotes.
            values[key] = value.strip().strip('"')
            present.add(key)
        return cls(values, present)

    def str(self, key: str, default: str = "") -> str:
        value = self._values.get(key)
        if value is None:
            return DEFAULTS.get(key, default)
        # An explicitly blank setting stays blank: that is how an unset API key
        # is distinguished from one that was never configured.
        return value

    def int(self, key: str, default: int = 0) -> int:
        try:
            return int(float(self.str(key)))
        except (TypeError, ValueError):
            return default

    def float(self, key: str, default: float = 0.0) -> float:
        try:
            return float(self.str(key))
        except (TypeError, ValueError):
            return default

    def bool(self, key: str, default: bool = False) -> bool:
        value = self.str(key).strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        return default

    # -- units ------------------------------------------------------------

    def units(self) -> str:
        """'mi' or 'km'. Anything unrecognised falls back to miles."""
        return "km" if self.str("Units").strip().lower() in ("km", "kilometers", "kilometres") else "mi"

    def radius_km(self) -> float:
        """The search radius in km, whatever unit it was entered in.

        Falls back to the pre-units RadiusKm setting so upgrading an existing
        install does not quietly reset the range.
        """
        # An install predating the units setting has RadiusKm and no Radius.
        # Honour it rather than snapping the range back to the default.
        if not self.configured("Radius") and self.configured("RadiusKm"):
            legacy = self.float("RadiusKm", 0.0)
            if legacy > 0:
                return legacy

        value = self.float("Radius", 25.0)
        if value <= 0:
            return 40.0
        return value * KM_PER_MILE if self.units() == "mi" else value

    # -- active hours -----------------------------------------------------

    @staticmethod
    def _parse_hhmm(s: str) -> int | None:
        """'HH:MM' -> minutes since midnight, or None if empty/invalid."""
        s = (s or "").strip()
        if not s:
            return None
        try:
            h, m = s.split(":")
            h, m = int(h), int(m)
        except (ValueError, AttributeError):
            return None
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
        return None

    def is_active(self, minutes_of_day: int) -> bool:
        """Whether the plugin should be polling at this local time-of-day.

        Empty/invalid/equal start & end means always on. A window where start <
        end is same-day (e.g. 07:00-23:00); start > end wraps past midnight
        (e.g. 22:00-06:00).
        """
        start = self._parse_hhmm(self.str("ActiveStart"))
        end = self._parse_hhmm(self.str("ActiveEnd"))
        if start is None or end is None or start == end:
            return True
        if start < end:
            return start <= minutes_of_day < end
        return minutes_of_day >= start or minutes_of_day < end

    def rgb(self, key: str, default: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int]:
        value = self.str(key).strip().lstrip("#")
        if len(value) == 3:
            value = "".join(c * 2 for c in value)
        if len(value) != 6:
            return default
        try:
            return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
        except ValueError:
            return default
