"""Bring an older install up to date. Safe to run any number of times.

Before 1.4.0 the API keys sat in FPP's plugin settings file, which anyone on the
network can read through FPP's API, and the other files were loose in plugindata.
Runs on install and update, and whenever the daemon starts, because restoring an
FPP backup can put old keys back.

Before 1.6.0 the plugin had its own location and clock format. FPP's are used now.
"""

from __future__ import annotations

import os
from pathlib import Path

from .settings import (CREDENTIALS, cache_dir, data_dir, give_to_fpp, load_credentials, media_dir,
                       save_credentials, settings_file)


RETIRED = ("Latitude", "Longitude", "ZipCode", "Country", "PlaceLabel", "ClockFormat")


def _clean_settings(path: Path) -> None:
    """Move the credentials out of FPP's settings file and drop retired settings."""
    try:
        handle = open(path, "r+", encoding="utf-8", errors="surrogateescape", newline="")
    except OSError:
        return
    with handle:
        try:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)  # FPP takes the same lock to save
        except ImportError:
            pass
        found: dict[str, str] = {}
        keep = []
        lines = handle.read().splitlines(keepends=True)
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip() in CREDENTIALS:
                found[key.strip()] = value.strip().strip('"')
            elif key.strip() not in RETIRED:
                keep.append(line)
        if found:
            # Safely stored first, so a crash here cannot lose them.
            save_credentials({**{k: v for k, v in found.items() if v}, **load_credentials()})
        if len(keep) != len(lines):
            handle.seek(0)
            handle.write("".join(keep))
            handle.truncate()


def run() -> None:
    data_dir()
    _clean_settings(settings_file())
    (data_dir() / "state.json").unlink(missing_ok=True)  # in RAM since 1.6.0

    old = media_dir() / "plugindata"
    old_cache, cache = old / "fpp-FlightMatrix-cache", cache_dir()
    if old_cache.is_dir():
        for item in old_cache.iterdir():
            target = cache / item.name
            if not target.exists():
                os.replace(item, target)
                give_to_fpp(target)
        # Whatever is left was already in the new place.
        import shutil
        shutil.rmtree(old_cache, ignore_errors=True)
    for name in ("fpp-FlightMatrix-state.json", "fpp-FlightMatrix.pid"):
        (old / name).unlink(missing_ok=True)


if __name__ == "__main__":
    run()
