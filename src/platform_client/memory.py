"""Works finished days into a child's memory.

The thinking model gets the memory so far and the new conversations, and answers
with changes to single memories plus a new summary. Everything is written in one
request that names the versions it read: if a parent or another device changed
the memory meanwhile, nothing is saved and the work starts over once. Today stays
open until tomorrow. When something fails, the day stays open for the next time
or for the parents' app.

The rules are those of the apps (core/client-state/src/memory-update.ts and
core/ai/src/memory-prompt.ts in the dodi-app repository).
"""

import json
import logging
import re
from datetime import date
from typing import Any, NamedTuple, Optional

import httpx

from .api import AiRefusedError
from .encryption import new_id
from .family import Context, Family
from .prompts import render

logger = logging.getLogger("DODI.platform")

# The only provider dodi AI uses for this; its answers come without its own system prompt.
_PROVIDER = "venice"
_THINKING_URL = "https://api.venice.ai/api/v1/chat/completions"
_PROVIDER_OPTIONS = {"venice_parameters": {"include_venice_system_prompt": False, "enable_web_search": "off"}}
_THINKING_TIMEOUT = httpx.Timeout(300.0, connect=10.0)

_MAX_DAYS = 14
_MAX_CHANGES = 50  # per kind, the platform's limit
_MAX_WORDS = 4000


class _OpenDay(NamedTuple):
    row: dict
    turns: list[dict]


# ------------------------------------------------------------------ the answer


def parse_answer(text: str) -> Optional[dict]:
    """The model's JSON; ``None`` if it is anything else (a refusal, half an answer)."""
    # The dossier may contain fences itself, so plain JSON comes first.
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    answer = None
    for candidate in (text, fenced[1] if fenced else ""):
        try:
            answer = json.loads(candidate)
            break
        except ValueError:
            continue
    if not isinstance(answer, dict) or not answer.keys() & {"dossier", "creates", "reinforces", "discards"}:
        return None
    dossier = answer.get("dossier")
    return {**answer, "dossier": dossier if isinstance(dossier, str) else ""}


def _items(value: Any) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _known(value: Any, known: set[str]) -> list[str]:
    """Only ids the model was shown; it sometimes makes some up."""
    ids = value if isinstance(value, list) else []
    return list(dict.fromkeys(i for i in ids if isinstance(i, str) and i in known))[:_MAX_CHANGES]


def cite(dossier: str, memories: list[dict]) -> str:
    """Mark the lines that say what a new memory says with that memory's sources."""
    lines = dossier.split("\n")
    for memory in memories:
        needle = memory["content"].strip()[:40].lower()
        if len(needle) < 8:
            continue
        marks = " ".join(f"[source:{source['id']}]" for source in memory["sources"])
        lines = [f"{line.rstrip()} {marks}" if needle in line.lower() else line for line in lines]
    return "\n".join(lines)


def clamp(dossier: str) -> str:
    """The platform can't see how long the memory is, so it is limited here."""
    words = dossier.split()
    return dossier.strip() if len(words) <= _MAX_WORDS else " ".join(words[:_MAX_WORDS])


# ------------------------------------------------------------------ the update


class MemoryUpdater:
    def __init__(self, family: Family, http: httpx.Client):
        self._family = family
        self._http = http
        self._asked_on: dict[str, date] = {}  # when the model last worked for a child

    def update(self, kid_id: str, is_repeat: bool = True) -> None:
        """Bring one child's memory up to date.

        ``is_repeat=False`` skips a child that had its turn today: reconnecting
        must not pay for the same failing day again and again.
        """
        if not is_repeat and self._asked_on.get(kid_id) == date.today():
            return
        if self._update_once(kid_id) == "changed":
            self._family.mark_changed()
            self._update_once(kid_id)

    def _update_once(self, kid_id: str) -> Optional[str]:
        """``"changed"``: the memory changed while we worked; nothing was saved."""
        family, path = self._family, f"/api/kids/{kid_id}"
        today = date.today()
        rows = family.api.get(f"{path}/transcripts", {"status": "open", "limit": _MAX_DAYS})
        finished = [row for row in rows if row["content_enc"] and row["local_date"] < today.isoformat()]
        # A day that can't be read is left open and doesn't block the others.
        days = [_OpenDay(row, turns) for row in finished if (turns := family.open_day(row["content_enc"]))]
        if not days:
            return None
        processed = [{"id": day.row["id"], "version": day.row["version"]} for day in days]
        talks = [day for day in days if any(turn["role"] == "kid" for turn in day.turns)]
        if not talks:  # only greetings: nothing to think about
            self._post(path, lambda: {"processedTranscripts": processed})
            return None

        context = family.load_context(kid_id, is_fresh=True)
        memories = family.api.get(f"{path}/memories", {"status": "active", "includeSources": "1"})
        question = family.opened(lambda: self._question(context, memories, talks))
        answer = self._think(kid_id, context, question)
        if answer is None:
            return None
        changes = self._changes(answer, {m["id"] for m in memories}, {t["id"] for d in talks for t in d.turns})
        dossier = clamp(cite(clamp(answer["dossier"] or context.values.memory or ""), changes["creates"]))

        def body() -> dict:
            seal = family.vault.seal_for
            creates = [
                {**{k: v for k, v in memory.items() if k != "content"}, "content_enc": seal(kid_id, memory["content"])}
                for memory in changes["creates"]
            ]
            return {
                **changes,
                "creates": creates,
                "processedTranscripts": processed,
                "expectedMemoryVersion": context.memory_version,
                "memoryDossierEnc": seal(kid_id, dossier),
            }

        if self._post(path, body) == 409:
            return "changed"
        family.mark_changed()
        logger.info("memory updated (%d days)", len(days))
        return None

    def _post(self, path: str, body) -> int:
        response = self._family.save(f"{path}/memory-sync", body)
        if response.status_code != 409:
            response.raise_for_status()
        return response.status_code

    def _question(self, context: Context, memories: list[dict], days: list[_OpenDay]) -> str:
        active = []
        for memory in memories:
            sources = ", ".join(
                f"{s['id']}:{s['relation']}:{s['transcript_entry_id']}" for s in memory.get("sources") or []
            )
            text = self._family.vault.open(memory["content_enc"]) or ""
            active.append(
                f"- memory_id={memory['id']} category={memory.get('category') or 'none'} :: {text}"
                + (f" [sources: {sources}]" if sources else "")
            )
        turns = []
        for day in days:
            turns.append(f"### Day {day.row['local_date']} (transcript {day.row['id']})")
            for turn in day.turns:
                who = "Dodi" if turn["role"] == "dodi" else "Kid"
                turns.append(f"- entry_id={turn['id']} [{turn['occurred_at']}] {who}: {turn['text']}")
        return "\n".join([
            "## Current Briefing Dossier",
            context.values.memory or "(empty — this was the first session)",
            "",
            "## Active Memories",
            *(active or ["(none)"]),
            "",
            "## New Transcript Entries",
            *turns,
        ])

    def _changes(self, answer: dict, memory_ids: set[str], turn_ids: set[str]) -> dict:
        creates, reinforces, discards = [], [], []
        for item in _items(answer.get("creates")):
            content, category = item.get("content"), item.get("category")
            turns = _known(item.get("transcript_entry_ids"), turn_ids)
            if isinstance(content, str) and content.strip() and turns:
                creates.append({
                    "id": new_id(),
                    "content": content.strip(),
                    "category": category[:64] if isinstance(category, str) else None,
                    # The ids are made here, so that the summary can name them.
                    "sources": [{"id": new_id(), "transcript_entry_id": t, "relation": "supports"} for t in turns],
                })
        for item in _items(answer.get("reinforces")):
            turns = _known(item.get("transcript_entry_ids"), turn_ids)
            if item.get("memory_id") in memory_ids and turns:
                sources = [{"transcript_entry_id": t, "relation": "supports"} for t in turns]
                reinforces.append({"memoryId": item["memory_id"], "sources": sources})
        for item in _items(answer.get("discards")):
            if item.get("memory_id") in memory_ids and item.get("transcript_entry_id") in turn_ids:
                discards.append({"memoryId": item["memory_id"], "transcriptEntryId": item["transcript_entry_id"]})
        return {
            "creates": creates[:_MAX_CHANGES],
            "reinforces": reinforces[:_MAX_CHANGES],
            "discards": discards[:_MAX_CHANGES],
        }

    # ------------------------------------------------------------- the model

    def _think(self, kid_id: str, context: Context, question: str) -> Optional[dict]:
        model = context.thinking_model
        if model is None or model["provider"] != _PROVIDER:
            return None
        try:
            key = self._family.api.thinking_key()
        except AiRefusedError as error:
            logger.info("memory update postponed: %s", error.reason)
            return None
        if key["provider"] != _PROVIDER:
            return None
        self._asked_on[kid_id] = date.today()
        instruction = render(context.prompts["memory"], context.prompts["languages"], context.values)
        request = {
            "model": model["model"],
            "messages": [
                {
                    "role": "system",
                    "content": f"{instruction}\n\nRespond with a single JSON object and nothing else.",
                },
                {"role": "user", "content": question},
            ],
            **_PROVIDER_OPTIONS,
        }
        # Not every model knows the JSON mode.
        for options in ({"response_format": {"type": "json_object"}}, {}):
            try:
                response = self._http.post(
                    _THINKING_URL,
                    json={**request, **options},
                    headers={"authorization": f"Bearer {key['apiKey']}"},
                    timeout=_THINKING_TIMEOUT,
                )
                text = response.raise_for_status().json()["choices"][0]["message"]["content"]
            except (httpx.HTTPError, ValueError, LookupError, TypeError):
                continue
            answer = parse_answer(text or "")
            if answer is not None:
                return answer
        logger.warning("memory update postponed: no usable answer")
        return None
