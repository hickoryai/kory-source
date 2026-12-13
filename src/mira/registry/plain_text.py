"""Validation for the plain wording supplied by a decision's writer."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from mira.registry import wording
from mira.registry.model import RegistryError

PLAIN_FIELDS = ("plain_title", "plain_summary")
WORDING_FIELDS = wording.WORDING_FIELDS
TITLE_LIMIT = 70
SUMMARY_LIMIT = 320
_WORD_BREAK = re.compile(r"[^\w\s]+")


def original_fields(row: Mapping) -> Iterable[str]:
    for key in WORDING_FIELDS:
        value = row.get(key)
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            yield from (part for part in value if isinstance(part, str))


def _four_words(text: str) -> set[tuple[str, ...]]:
    words = [word for _, _, word in wording._tokens(_WORD_BREAK.sub(" ", text))]
    return set(zip(words, words[1:], words[2:], words[3:], strict=False))


def validate(
    fields: Mapping, *, private: Iterable[str] = (), required: bool = False
) -> dict[str, str]:
    """Return the validated pair. Older callers may omit both fields."""
    if not required and not any(key in fields for key in PLAIN_FIELDS):
        return {}
    title, summary = (fields.get(key) for key in PLAIN_FIELDS)
    if not isinstance(title, str) or not title.strip():
        raise RegistryError("plain_title must be a nonempty string")
    if not isinstance(summary, str) or not summary.strip():
        raise RegistryError("plain_summary must be a nonempty string")
    if title.splitlines() != [title]:
        raise RegistryError("plain_title must be one line")
    title, summary = title.strip(), summary.strip()
    if len(title) > TITLE_LIMIT:
        raise RegistryError(f"plain_title must be at most {TITLE_LIMIT} characters")
    if len(summary) > SUMMARY_LIMIT:
        raise RegistryError(f"plain_summary must be at most {SUMMARY_LIMIT} characters")
    output = _four_words(title + " " + summary)
    if any(output & _four_words(text) for text in private):
        raise RegistryError(
            "plain_title and plain_summary must not copy four consecutive words "
            "from hand-typed wording"
        )
    return {"plain_title": title, "plain_summary": summary}


def for_record(db, row: Mapping, fields: Mapping) -> dict[str, str]:
    """Validate against the private wording and evidence attached to this decision."""
    pair = validate(fields)
    if not pair:
        return {}
    store = wording.Store(db)
    infos = store.infos([row["id"]])
    info = infos.get(row["id"])
    if info is None:
        raise RegistryError("decision wording is unavailable")
    store.hidden_texts(infos)
    private = [text for text, _ in info.hidden]
    if info.wording_source == wording.HAND_TYPED:
        private.extend(original_fields(row))
    return validate(pair, private=private)
