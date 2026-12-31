"""Run slow jobs beside the display.

Waiting for a website must not hold up scrolling, so every web request is a job
here. One thread, one job at a time. A job only returns a result: the display loop
collects it with finish() and acts on it there, so nothing changes mid-frame.
"""

from __future__ import annotations

import queue
import threading
from typing import Any, Callable


class Worker:
    def __init__(self):
        self.busy = False
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._results: queue.SimpleQueue = queue.SimpleQueue()
        # A daemon thread, so Stop never waits for a request to time out.
        threading.Thread(target=self._run, name="lookups", daemon=True).start()

    def _run(self) -> None:
        while True:
            work, done = self._jobs.get()
            try:
                self._results.put((done, work(), None))
            except Exception as exc:  # handed to the display loop
                self._results.put((done, None, exc))

    def start(self, work: Callable[[], Any], done: Callable[[Any], None]) -> None:
        """Run work() in the background, then done(its result) from finish()."""
        if self.busy:
            raise RuntimeError("one job at a time")
        self.busy = True
        self._jobs.put((work, done))

    def finish(self) -> None:
        """Hand over a finished job, if there is one. Raises whatever it raised."""
        try:
            done, result, error = self._results.get_nowait()
        except queue.Empty:
            return
        self.busy = False  # first, so done() can start the next job
        if error is not None:
            raise error
        done(result)
