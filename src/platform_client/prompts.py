"""Fills in the prompt templates the platform sends.

The platform can't write the prompts itself: a child's name, memory and notes are
sealed. The rules are those of renderDevicePrompt in the dodi-app repository
(core/ai/src/device-prompts.ts); tests/vectors/device-prompts.json checks them.
"""

import re
from datetime import date
from typing import NamedTuple, Optional

_PLACEHOLDER = re.compile(r"\{\{([a-z_]+)\}\}")


class PromptValues(NamedTuple):
    persona_soul: str
    persona_name: str
    companion_name: Optional[str]
    child_name: str
    child_birthdate: Optional[str]
    child_language: str
    memory: Optional[str]
    parent_notes: Optional[str]


def _parse_date(value: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat((value or "").strip()[:10])
    except ValueError:
        return None


def is_birthday(birthdate: Optional[str], today: Optional[date] = None) -> bool:
    born, today = _parse_date(birthdate), today or date.today()
    return born is not None and (born.month, born.day) == (today.month, today.day)


def _age(birthdate: Optional[str], today: date) -> Optional[int]:
    born = _parse_date(birthdate)
    if born is None:
        return None
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return age if age > 0 else None


def render(parts: list[dict], languages: dict, values: PromptValues, today: Optional[date] = None) -> str:
    """Keep the parts whose condition holds, join them, fill every placeholder once."""
    today = today or date.today()
    own_name = (values.companion_name or "").strip()
    answers_to = own_name or values.persona_name
    age = _age(values.child_birthdate, today)
    is_dodi = answers_to.lower() == "dodi"
    is_german = values.child_language == "de"
    holds = {
        "has_own_name": own_name != "" and own_name != values.persona_name,
        "has_memory": bool(values.memory),
        "no_memory": not values.memory,
        "has_parent_notes": bool(values.parent_notes),
        "has_age": age is not None,
        "is_birthday": is_birthday(values.child_birthdate, today),
        "is_dodi_german": is_dodi and is_german,
        "is_dodi_other": is_dodi and not is_german,
        "is_other_name": not is_dodi,
    }
    filled = {
        "persona_soul": values.persona_soul,
        "persona_name": values.persona_name,
        "companion_name": answers_to,
        "child_name": values.child_name,
        "child_age": str(age or ""),
        "language_name": languages["de"] if is_german else languages["fallback"],
        "memory": values.memory or "",
        "parent_notes": values.parent_notes or "",
    }
    text = "\n".join(p["text"] for p in parts if p.get("when") is None or holds.get(p["when"], False))
    # In one pass: text that was just filled in is not searched again.
    return _PLACEHOLDER.sub(lambda match: filled.get(match[1], match[0]), text)
