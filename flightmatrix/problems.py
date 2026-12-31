"""What is wrong right now, for the Status page and the log.

A problem can come back at every retry for hours. It is logged once when it starts
or changes, and once when it clears.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class Problems:
    def __init__(self):
        self._current: dict[str, tuple[str, str]] = {}  # source: (kind, text)

    def set(self, source: str, text: str, kind: str = "") -> None:
        """Give a kind when the text has a time or count in it that keeps changing."""
        kind = kind or text
        if self._current.get(source, ("", ""))[0] != kind:
            log.warning("%s: %s", source, text)
        self._current[source] = (kind, text)

    def clear(self, source: str) -> None:
        if self._current.pop(source, None):
            log.info("%s: working again", source)

    def has(self, source: str) -> bool:
        return source in self._current

    def text(self) -> str:
        return " ".join(f"{source}: {text}" + ("" if text.endswith(".") else ".")
                        for source, (_, text) in self._current.items())
