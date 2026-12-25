"""One thing draws on the panel at a time.

Start, stop and restart return before the daemon has finished, so a new daemon can
be launched while the old one is still releasing the overlay. Whoever draws holds
this lock, and the next one waits for it.
"""

from __future__ import annotations

import time

from .settings import data_dir

WAIT_SEC = 30


def take(timeout: float = WAIT_SEC):
    """The lock, as an open file to keep hold of. None if it never came free."""
    import fcntl  # not on Windows, where only the tests run

    handle = open(data_dir() / "panel.lock", "w")
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(0.25)
