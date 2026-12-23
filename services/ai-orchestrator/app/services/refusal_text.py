"""The sentence of a refusal another HERD service answered (issue #2224, AI-COMMIT-21).

A `detail` has three forms a person can read: a sentence; the validation list every service
answers for a request outside its schema (`herd_common.validation_errors`), whose entries
become sentences in the form the frontend gives one (`detailText` in
frontend/src/lib/errors.ts), except that a location naming no field, `["body"]` alone, is
left out; and an object with the sentence in its `message`. Anything else is no sentence,
and the caller answers fixed words.
"""

from __future__ import annotations

from typing import Any

# The most entries of a validation list that are shown before `(and <n> more)`, and the
# most characters of a relayed text: a list's, and any other.
LIST_MAX_ITEMS = 3
LIST_MAX_LENGTH = 300
SENTENCE_MAX_LENGTH = 1000

# FastAPI starts every location with where the value came from; what follows is the field.
_SOURCES = frozenset({"body", "query", "path", "header", "cookie"})


def _entry_sentence(entry: Any) -> str | None:
    """`<field>: <message>` of one validation error, its message alone when it names no
    field, None when it has no message. The submitted value is never read."""
    if not isinstance(entry, dict):
        return None
    message = entry.get("msg")
    if not isinstance(message, str) or not message.strip():
        return None
    loc = entry.get("loc")
    parts: list[str] = []
    if isinstance(loc, list) and all(isinstance(part, str | int) for part in loc):
        parts = [str(part) for part in loc if str(part).strip()]
        if parts and parts[0] in _SOURCES:
            parts = parts[1:]
    field = ".".join(parts)
    return f"{field}: {message.strip()}" if field else message.strip()


def refusal_sentence(detail: Any) -> tuple[str, int] | None:
    """(the sentence of a refusal's `detail`, the most characters of it to show), or None
    when it has none. Not cut here: the caller replaces ids first, since a cut through an
    id would leave a part no longer recognized as one."""
    if isinstance(detail, dict):
        detail = detail.get("message")
    if isinstance(detail, str):
        return (detail, SENTENCE_MAX_LENGTH) if detail.strip() else None
    if not isinstance(detail, list) or not detail:
        return None
    entries = [_entry_sentence(entry) for entry in detail]
    if None in entries:
        return None
    shown = "; ".join(entry for entry in entries[:LIST_MAX_ITEMS] if entry)
    rest = len(entries) - LIST_MAX_ITEMS
    return (f"{shown} (and {rest} more)" if rest > 0 else shown), LIST_MAX_LENGTH


def bounded(text: str, limit: int) -> str:
    """`text`, cut to `limit` characters with `...` at its end when it is longer."""
    return text if len(text) <= limit else text[: limit - 3] + "..."
