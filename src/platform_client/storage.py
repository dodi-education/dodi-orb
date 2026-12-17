"""What is kept on disk: who this bot is, its pairing, and turns not saved yet.

Everything lives in one directory only this user can read, and is erased when a
parent removes the bot.
"""

import json
import os
import threading
from pathlib import Path
from typing import Any, Optional


def default_directory() -> Path:
    """The same place for the service and for a manual start."""
    chosen = os.environ.get("DODI_DATA_DIR")
    if chosen:
        return Path(chosen)
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "dodi-bot"


class Storage:
    """Safe to use from any thread."""

    def __init__(self, directory: Optional[Path] = None):
        self._directory = Path(directory or default_directory())
        self._lock = threading.RLock()
        self._platform_file = self._directory / "platform.json"
        self._unsaved_file = self._directory / "unsaved-turns.json"
        self._platform: dict = self._load(self._platform_file)
        self._unsaved: dict[str, list[dict]] = self._load(self._unsaved_file)

    @staticmethod
    def _load(path: Path) -> dict:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self, path: Path, value: Any) -> None:
        """Whole file or nothing, even if the power goes."""
        self._directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._directory, 0o700)
        temp = path.with_suffix(".tmp")
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)

    # -------------------------------------------------------------- pairing

    def get(self, name: str) -> Any:
        """``pending`` (code redeemed, app not answered yet), ``pairing``, ``active_kid_id``."""
        with self._lock:
            return self._platform.get(name)

    def update(self, **changes: Any) -> None:
        """Set values; ``None`` removes one."""
        with self._lock:
            merged = {**self._platform, **changes}
            self._platform = {k: v for k, v in merged.items() if v is not None}
            self._write(self._platform_file, self._platform)

    def erase(self) -> None:
        """Forget the family."""
        with self._lock:
            self._platform, self._unsaved = {}, {}
            for path in (self._platform_file, self._unsaved_file):
                path.unlink(missing_ok=True)
                path.with_suffix(".tmp").unlink(missing_ok=True)

    # -------------------------------------------------------- unsaved turns

    def unsaved(self, kid_id: str) -> list[dict]:
        with self._lock:
            return list(self._unsaved.get(kid_id, []))

    def add_unsaved(self, kid_id: str, turn: dict, limit: int) -> None:
        with self._lock:
            self._unsaved[kid_id] = [*self._unsaved.get(kid_id, []), turn][-limit:]
            self._write(self._unsaved_file, self._unsaved)

    def remove_unsaved(self, kid_id: str, turn_ids: set[str]) -> None:
        with self._lock:
            if kid_id not in self._unsaved:  # erased meanwhile: write nothing
                return
            rest = [t for t in self._unsaved[kid_id] if t["id"] not in turn_ids]
            if rest:
                self._unsaved[kid_id] = rest
            else:
                del self._unsaved[kid_id]
            self._write(self._unsaved_file, self._unsaved)
