"""Saves what was said: each turn goes to disk at once and to the platform sealed.

Other devices may talk to the same child on the same day. A save names the
version of the day it was made from; if somebody else was faster, the answer
brings their turns, both are merged by id, and the save is repeated. Turn ids are
made here, so repeating a save is harmless.
"""

import logging
import threading
from datetime import date
from typing import NamedTuple, Optional

import httpx

from .encryption import new_id
from .family import Family
from .storage import Storage

logger = logging.getLogger("DODI.platform")

_MAX_UNSAVED = 500  # only grows while offline
_MAX_TURNS_PER_DAY = 2000
_MAX_TURNS_PER_SAVE = 200
# Another device keeps saving the same day: try again later.
_MAX_MERGES = 5


class _Day(NamedTuple):
    turns: list[dict]
    version: int  # 0: not stored yet


def merge(base: list[dict], additions: list[dict]) -> list[dict]:
    """By id, the first list wins; in the order things were said."""
    known = {turn["id"] for turn in base}
    merged = [*base, *(turn for turn in additions if turn["id"] not in known)]
    return sorted(merged, key=lambda turn: turn["occurred_at"])[-_MAX_TURNS_PER_DAY:]


def repair(text: str) -> str:
    """Join emoji that were cut in half between two pieces of a transcript."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


class Conversations:
    def __init__(self, family: Family, storage: Storage):
        self._family = family
        self._storage = storage
        self._saving = threading.Lock()  # one save at a time
        self._personas: dict[str, str] = {}
        self._days: dict[tuple[str, str], _Day] = {}  # as stored, to save without asking first

    def begin(self, kid_id: str, persona_id: str) -> None:
        self._personas[kid_id] = persona_id

    def record(self, kid_id: str, role: str, text: str, began: str) -> bool:
        """Keep a finished turn until it is saved. Only writes to disk."""
        text = repair(text).strip()
        if not text:
            return False
        turn = {
            "id": new_id(),
            "role": role,
            "text": text,
            "occurred_at": began,
            "day": date.today().isoformat(),  # the child's local day
        }
        self._storage.add_unsaved(kid_id, turn, _MAX_UNSAVED)
        return True

    def save(self, kid_id: str) -> None:
        """Save what is waiting, oldest day first. What fails stays for the next time."""
        with self._saving:
            waiting = self._storage.unsaved(kid_id)
            for day in sorted({turn["day"] for turn in waiting}):
                turns = [{k: v for k, v in turn.items() if k != "day"} for turn in waiting if turn["day"] == day]
                for start in range(0, len(turns), _MAX_TURNS_PER_SAVE):
                    self._save_turns(kid_id, day, turns[start:start + _MAX_TURNS_PER_SAVE])

    def _save_turns(self, kid_id: str, day: str, turns: list[dict]) -> None:
        vault, path = self._family.vault, f"/api/kids/{kid_id}/transcripts"
        # Another day's copy is not needed any more.
        self._days = {key: value for key, value in self._days.items() if key == (kid_id, day)}
        stored = self._days.get((kid_id, day)) or self._read(
            self._family.api.get(path, {"date": day})
        )
        for _ in range(_MAX_MERGES):
            merged = merge(stored.turns, turns)
            response = self._family.save(path, lambda: {
                "localDate": day,
                "personaId": self._personas.get(kid_id),
                "contentEnc": vault.seal_json_for(kid_id, {"v": 1, "entries": merged}),
                "expectedVersion": stored.version,
                "entries": [
                    {
                        "id": turn["id"],
                        "role": turn["role"],
                        "content_enc": vault.seal_for(kid_id, turn["text"]),
                        "occurred_at": turn["occurred_at"],
                    }
                    for turn in turns
                ],
            })
            if response.status_code == 409 and "transcript" in response.json():
                stored = self._read(response.json()["transcript"])
                continue
            version = response.raise_for_status().json()["transcript"]["version"]
            self._days[(kid_id, day)] = _Day(merged, version)
            self._storage.remove_unsaved(kid_id, {turn["id"] for turn in turns})
            return
        self._days.clear()
        raise httpx.HTTPError("another device keeps saving this day")

    def _read(self, row: Optional[dict]) -> _Day:
        if row is None:
            return _Day([], 0)
        return _Day(self._family.open_day(row["content_enc"]) or [], row["version"])
