"""Bring an older install up to date. Safe to run any number of times.

Before 1.4.0 the API keys sat in FPP's plugin settings file, which anyone on the
network can read through FPP's API, and the other files were loose in plugindata.
Runs on install and update, and whenever the daemon starts, because restoring an
FPP backup can put old keys back.
"""

from __future__ import annotations

import os
from pathlib import Path

from .settings import (CREDENTIALS, cache_dir, data_dir, give_to_fpp, load_credentials, media_dir,
                       save_credentials, settings_file)


def _take_credentials(path: Path) -> dict[str, str]:
    """Remove the credentials from FPP's settings file and return them."""
    try:
        handle = open(path, "r+", encoding="utf-8", errors="surrogateescape", newline="")
    except OSError:
        return {}
    with handle:
        try:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)  # FPP takes the same lock to save
        except ImportError:
            pass
        found: dict[str, str] = {}
        keep = []
        for line in handle.read().splitlines(keepends=True):
            key, _, value = line.partition("=")
            if key.strip() in CREDENTIALS:
                found[key.strip()] = value.strip().strip('"')
            else:
                keep.append(line)
        if found:
            # Safely stored first, so a crash here cannot lose them.
            save_credentials({**{k: v for k, v in found.items() if v}, **load_credentials()})
            handle.seek(0)
            handle.write("".join(keep))
            handle.truncate()
    return found


def run() -> None:
    data_dir()
    _take_credentials(settings_file())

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
