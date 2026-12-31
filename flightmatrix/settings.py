"""Read plugin settings out of FPP's plugin settings file.

FPP writes plugin settings as ``Key = "value"`` lines in
``<mediadir>/config/plugin.fpp-FlightMatrix``. WriteSettingToFile() leaves JSON
values unquoted, so the reader here strips quotes the same way FPP's
ReadSettingFromFile() does rather than assuming they are always present.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path

import requests

PLUGIN_NAME = "fpp-FlightMatrix"

KM_PER_MILE = 1.609344

# Kept out of FPP's plugin settings file, which FPP serves to anyone on the network.
# api.php has the same list.
CREDENTIALS = ("OpenSkyClientId", "OpenSkyClientSecret", "AeroApiKey")

FPP_API = "http://127.0.0.1/api"

# In RAM. The state is rewritten at every poll, which would wear out an SD card.
RUNTIME_DIR = Path("/dev/shm") / PLUGIN_NAME

# Lowest and highest value used, whatever has been typed in.
LIMITS = {
    "Fps": (1, 30),
    # OpenSky's authenticated budget is about 4000 requests a day, so anything under
    # 22 seconds cannot run around the clock.
    "PollIntervalSec": (30, 3600),
}
MAX_RADIUS_KM = 150 * KM_PER_MILE

DEFAULTS = {
    # Distances are entered and displayed in Units; km is the internal canonical
    # unit because that is what the geometry and OpenSky both work in.
    "Units": "mi",
    "Radius": "25",
    # Superseded by Radius + Units. Still read so an existing install keeps its
    # configured range instead of silently snapping back to the default.
    "RadiusKm": "",
    "AltFloorFt": "500",
    "AltCeilingFt": "45000",
    # An airline in range takes the display from small planes, even closer ones.
    "PreferAirlines": "0",
    # FPP auto-creates one overlay model per channel output; for a panel output
    # it is named "LED Panels". That is the sane default on a PocketScroller.
    "OverlayModel": "LED Panels",
    "Fps": "20",
    "Brightness": "100",
    "AccentColor": "#FFAA00",
    "TextColor": "#FFFFFF",
    "ShowLogos": "1",
    # Show Santa instead of flights whenever NORAD has him in the air.
    "SantaTracker": "0",
    # Replay a recorded piece of his flight, on any day.
    "SantaDemo": "0",
    # Sequences get the matrix back while nothing is overhead.
    "IdleMode": "release",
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


def give_to_fpp(path: Path) -> None:
    """The install script is root, but the daemon and FPP's web pages are not."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        owner = media_dir().stat()
        os.chown(path, owner.st_uid, owner.st_gid)


def data_dir() -> Path:
    d = media_dir() / "plugindata" / PLUGIN_NAME
    if not d.is_dir():
        d.mkdir(parents=True, exist_ok=True)
        give_to_fpp(d)
    return d


def cache_dir() -> Path:
    d = data_dir() / "cache"
    if not d.is_dir():
        d.mkdir(parents=True, exist_ok=True)
        give_to_fpp(d)
    return d


def state_file() -> Path:
    return RUNTIME_DIR / "state.json"


def pid_file() -> Path:
    return data_dir() / "daemon.pid"


def test_pid_file() -> Path:
    return data_dir() / "test.pid"


def forget_pid(path: Path) -> None:
    """Remove a pid file, unless it already belongs to the next process."""
    try:
        if path.read_text(encoding="utf-8").strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


def credentials_file() -> Path:
    return data_dir() / "credentials.json"


def load_credentials() -> dict[str, str]:
    try:
        saved = json.loads(credentials_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    return {k: v for k, v in saved.items() if k in CREDENTIALS and isinstance(v, str) and v}


def save_credentials(values: dict[str, str]) -> None:
    path = credentials_file()
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    # Private from the moment it exists, not after the fact.
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                   encoding="utf-8") as handle:
        json.dump(values, handle)
    give_to_fpp(tmp)
    os.replace(tmp, path)


def settings_file() -> Path:
    return media_dir() / "config" / ("plugin." + PLUGIN_NAME)


@dataclass(frozen=True)
class FppSettings:
    """The settings FPP itself has, so the plugin does not ask for them again."""
    latitude: float
    longitude: float
    # Still where FPP starts out (Falcon, Colorado), so probably never set.
    default_location: bool
    clock_24: bool

    @property
    def located(self) -> bool:
        return -90 <= self.latitude <= 90 and -180 <= self.longitude <= 180


def read_fpp(session: requests.Session | None = None) -> FppSettings:
    """Ask FPP. Raises RequestException or ValueError if it does not answer."""
    def ask(name: str) -> tuple[str, str]:
        resp = (session or requests).get(f"{FPP_API}/settings/{name}", timeout=5)
        resp.raise_for_status()
        info = resp.json()
        if not isinstance(info, dict):
            raise ValueError(f"FPP has no answer for {name}")
        default = str(info.get("default", "")).strip()
        # There is no value until the user saves one.
        return str(info.get("value", "")).strip() or default, default

    def number(text: str) -> float:
        try:
            return float(text)
        except ValueError:
            return math.nan

    (lat, lat_default), (lon, lon_default) = ask("Latitude"), ask("Longitude")
    return FppSettings(
        number(lat), number(lon),
        default_location=(number(lat), number(lon)) == (number(lat_default), number(lon_default)),
        clock_24="%H" in ask("TimeFormat")[0])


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
        if path is None:
            path = settings_file()
            credentials = load_credentials()
        else:
            credentials = {}
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""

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
        values.update(credentials)
        present.update(credentials)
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
        except (TypeError, ValueError, OverflowError):
            return default

    def float(self, key: str, default: float = 0.0) -> float:
        try:
            value = float(self.str(key))
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) else default

    def limited(self, key: str) -> int:
        """A whole number, held to its LIMITS."""
        low, high = LIMITS[key]
        return max(low, min(high, self.int(key, int(DEFAULTS[key]))))

    def bool(self, key: str, default: bool = False) -> bool:
        value = self.str(key).strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        return default

    def overlay_model(self) -> str:
        """The overlay model to draw on, which there always has to be one of.

        The Setup page used to offer a "-- none --" entry that saved that text as
        the model name, so installs exist with it in their settings file.
        """
        value = self.str("OverlayModel").strip()
        return DEFAULTS["OverlayModel"] if value in ("", "-- none --") else value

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
                return min(legacy, MAX_RADIUS_KM)

        value = self.float("Radius", 25.0)
        if value <= 0:
            return 40.0
        return min(value * KM_PER_MILE if self.units() == "mi" else value, MAX_RADIUS_KM)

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
