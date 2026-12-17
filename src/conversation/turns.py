"""Puts the streamed pieces of a conversation together into turns.

Providers send text in fragments, and the kid's words often arrive after DODI
has begun to answer. So both sides are collected until DODI's turn is over, then
passed on in the order they were said.
"""

from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

Turn = Callable[[str, str, str], None]  # (role, text, ISO time it began)


class TurnRecorder:
    """Collects fragments; ``on_turn`` gets each finished turn."""

    def __init__(self, on_turn: Turn, clock: Optional[Callable[[], datetime]] = None):
        self._on_turn = on_turn
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._text = {"kid": "", "dodi": ""}
        self._began: dict[str, Optional[datetime]] = {"kid": None, "dodi": None}

    def add(self, role: str, fragment: str) -> None:
        if self._began[role] is None:
            now = self._clock()
            dodi = self._began["dodi"]
            # The kid spoke before the answer, also when the text comes later.
            if role == "kid" and dodi is not None:
                now = min(now, dodi - timedelta(milliseconds=1))
            self._began[role] = now
        self._text[role] += fragment

    def finish(self) -> None:
        """DODI's turn is over, or the conversation is."""
        for role in ("kid", "dodi"):
            text, began = self._text[role].strip(), self._began[role]
            self._text[role], self._began[role] = "", None
            if text and began is not None:
                stamp = began.astimezone(timezone.utc).isoformat(timespec="milliseconds")
                self._on_turn(role, text, stamp.replace("+00:00", "Z"))
