"""A family's data as this bot sees it: fetched from the platform, opened here."""

import logging
import threading
from typing import Any, Callable, NamedTuple, Optional, TypeVar

import httpx

from .api import Api, answer_code
from .encryption import UnknownKeyError, Vault
from .prompts import PromptValues

logger = logging.getLogger("DODI.platform")

T = TypeVar("T")


class Kid(NamedTuple):
    id: str
    name: str


class Context(NamedTuple):
    """Everything a conversation with one child needs, opened."""

    kid_id: str
    persona_id: str
    values: PromptValues
    memory_version: int
    voice_model: Optional[dict]
    thinking_model: Optional[dict]
    prompts: dict


class Family:
    """Opens what the platform stores. Safe to use from any thread."""

    def __init__(self, api: Api, vault: Vault):
        self.api = api
        self.vault = vault
        self._lock = threading.Lock()
        self._contexts: dict[str, Context] = {}
        self._prompts: Optional[dict] = None
        self._has_keys = False
        self._changes = 0  # so that an answer from before a change is not kept
        self.is_live = False  # is the live channel up, so that kept data can be trusted?

    def mark_changed(self) -> None:
        """Something changed on the platform: don't use what is in memory any more."""
        with self._lock:
            self._changes += 1
            self._contexts.clear()

    # ----------------------------------------------------------------- keys

    def load_keys(self) -> None:
        self.vault.load_data_keys(self.api.get("/api/vault/data-keys")["keys"])
        self._has_keys = True

    def opened(self, open_values: Callable[[], T]) -> T:
        """Run ``open_values``; a key made elsewhere a moment ago is fetched first."""
        if not self._has_keys:
            self.load_keys()
        try:
            return open_values()
        except UnknownKeyError:
            self.load_keys()
            return open_values()

    def save(self, path: str, build: Callable[[], Any]) -> httpx.Response:
        """POST what ``build`` seals. If the child's key was replaced, seal again with the new one."""
        if not self._has_keys:
            self.load_keys()
        response = self.api.request("POST", path, build())
        if response.status_code == 409 and answer_code(response) == "KEY_OUTDATED":
            self.load_keys()
            response = self.api.request("POST", path, build())
        return response

    # ----------------------------------------------------------------- data

    def load_kids(self) -> list[Kid]:
        """The children a parent allows, the one from pairing first."""
        allowed = self.api.get("/api/authorized-clients/self")["kid_ids"]
        names = {row["id"]: row["display_name"] for row in self.api.get("/api/kids")}
        return self.opened(lambda: [Kid(i, self.vault.open(names[i]) or "") for i in allowed if i in names])

    def load_context(self, kid_id: str, is_fresh: bool = False) -> Context:
        with self._lock:
            kept, before, known = self._contexts.get(kid_id), self._changes, self._prompts
        if kept is not None and self.is_live and not is_fresh:
            return kept
        params = {"kid": kid_id, **({"prompts": known["version"]} if known else {})}
        answer = self.api.get("/api/authorized-clients/self/context", params)
        prompts = answer["prompts"] if "voice" in answer["prompts"] else known
        context = self.opened(lambda: self._open_context(answer, prompts))
        with self._lock:
            self._prompts = prompts
            if self._changes == before:
                self._contexts[kid_id] = context
        return context

    def _open_context(self, answer: dict, prompts: dict) -> Context:
        kid, persona, models = answer["kid"], answer["persona"], answer["models"] or {}
        read = self.vault.open
        return Context(
            kid_id=kid["id"],
            persona_id=persona["id"],
            memory_version=kid["memory_version"],
            voice_model=models.get("voice"),
            thinking_model=models.get("thinking"),
            prompts=prompts,
            values=PromptValues(
                persona_soul=read(persona["soul"]) or "",
                persona_name=read(persona["name"]) or "",
                companion_name=read(answer["companion_name_enc"]),
                child_name=read(kid["display_name"]) or "",
                child_birthdate=read(kid["birthdate"]),
                child_language=kid["language"],
                memory=read(kid["memory"]),
                parent_notes=read(kid["parent_notes"]),
            ),
        )

    def open_day(self, sealed: Optional[str]) -> Optional[list[dict]]:
        """The turns of a stored day; ``None`` when it can't be read.

        A missing key raises instead: the day would be saved over as if it were empty.
        """
        if not sealed:
            return None
        try:
            day = self.opened(lambda: self.vault.open_json(sealed))
            if day["v"] != 1:
                return None
            return [t for t in day["entries"] if _is_turn(t)]
        except (UnknownKeyError, httpx.HTTPError):
            raise
        except Exception as error:
            logger.warning("a stored day can't be read: %s", type(error).__name__)
            return None


def _is_turn(turn: Any) -> bool:
    return (
        isinstance(turn, dict)
        and turn.get("role") in ("kid", "dodi")
        and all(isinstance(turn.get(k), str) for k in ("id", "text", "occurred_at"))
    )
