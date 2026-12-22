"""Agent-authored records that a ticket or plan cites as requirements.

An agent's record says what an agent chose. A plan that says "the owner
requires X (dec_...)" about one gives it an authority it does not have. This
module finds those citations by wording alone, with no model call. A plain
reference ("see dec_...", "replaces dec_...") is not a finding, and neither is
text in code fences, comments or quotes.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from mira.registry import wording
from mira.registry.access import AccessContext
from mira.registry.model import NotFound
from mira.registry.uncited import _BULLET, _CITATION, _HEADING, _visible

_MAX_CLAUSE = 300
_ID = r"[`*_\[(]*(?:dec|reg)_[0-9a-f]{12}"
_OWNER_NOUN = r"\bowner(?:['’]s)?\s+(?:decisions?|requirements?|rules?|requests?|instructions?)\b"
_ASSERTED = re.compile(
    r"\brequire(?:s|d|ments?)\b|\bmandat(?:es?|ed|ory)\b|" + _OWNER_NOUN + "|"
    r"\bowner\b[^.;]{0,300}\b(?:decided|decides|wants?|wanted|asked|said|says|approved|chose|picked|"
    r"instructed|ruled|confirmed)\b|"
    r"\b(?:per|under|according\s+to|as\s+decided\s+(?:in|by))\s+" + _ID + "|"
    r"\b(?:must|shall)\b.{0,300}[(\[]\s*" + _ID,
    re.I,
)
_HEADING_ASSERTS = re.compile(r"\brequirements?\b|" + _OWNER_NOUN, re.I)
# The sentence already says the record is an agent's.
_AGENTS = re.compile(r"\bagent(?:['’]s)?[\s-]+(?:authored|written|records?|decisions?)\b", re.I)
# The clause says something is not the owner's requirement.
_DISCLAIMED = re.compile(
    r"\b(?:not|never|no\s+longer|(?:is|was|are|were)n['’]t)\b[^.;,]{0,40}\b(?:requir|owner|mandat)|"
    r"(?:n['’]t|\bcannot|\bnothing)\b[^.;,]{0,40}\b(?:requir|mandat)|"
    r"\bno\s+(?:owner|requir|mandat)|"
    r"\bowner\s+(?:(?:has|had|did|does)\s+(?:not|never)|never|cannot|\w+n['’]t)\s+(?:\w+\s+)?"
    r"(?:requir|mandat|ask|decid|want|sa(?:y|id)|cho[os]|pick|instruct|approv|rul|confirm)",
    re.I,
)
# A denial of one id, up to that id. Other ids in the clause still count. In "decided
# not to batch (dec_...)" the id is the source of a claimed decision, not what is denied.
_DENIED = re.compile(
    r"\b(?:nothing\s+about|not\s+to\s+(?:follow|adopt|use|keep|apply))\s+" + _ID + "|"
    r"(?:\b(?:not|nothing|never|cannot)|n['’]t)\b"
    r"(?:(?!\b(?:per|under|according|as|because|since|until|unless)\b)[^.;,(\[]){0,80}?\s[`*_]*"
    r"(?:dec|reg)_[0-9a-f]{12}",
    re.I,
)
_VERBS = r"supersed(?:e[sd]?|ing)|replac(?:e[sd]?|ing)|compar(?:e[sd]?|ing)"
_REFERENCE = re.compile(r"\b(?:see|related|background|context|" + _VERBS + r")\b", re.I)
# Ids that a reference word introduces: "replaces dec_...", "see dec_... and dec_...".
# In "the owner requires more context (dec_...)" the id is the source, not a reference.
_REFERRED = re.compile(
    r"\b(?:(?P<see>see)|(?:related|background|context|superseded|replaced|compared)\b(?![\s:]*[(\[])|"
    r"supersed(?:es?|ing)|replac(?:es?|ing)|compar(?:es?|ing))\b[\s:]*"
    r"(?:(?:also|to|with|by|in|the|decisions?|records?)\s+)*"
    + _ID
    + r"(?:[`*_\])]*(?:\s*,\s*|\s+)(?:(?:and|or|with|by|to)\s+"
    r"(?:(?:also|the|decisions?|records?)\s+)*)?" + _ID + ")*",
    re.I,
)
# Where a clause with its own claim starts, so a denial before it does not reach it:
# "we don't require a freeze | and the owner requires snapshots (dec_...)".
_CLAUSE = re.compile(
    r"(?=(?:[;:,]|\b(?:and|but|because|since|until|unless|while|whereas|although|however)\b|"
    r"(?<!not\s)(?<!never\s)(?<!n['’]t\s)\bas\b)"
    r"[^.;:,]{0,80}?\b(?:owner|requir|mandat|must|shall))",
    re.I,
)
# "(dec_...), which the owner requires": the id belongs to the clause after it.
_LAST_ID = re.compile(_ID + r"[`*_\])]*\s*$", re.I)
_RELATIVE = re.compile(r",?\s*(?:which|that)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`\"*_])")


def _blocks(text: str) -> Iterator[tuple[bool, str]]:
    """Paragraphs and list items on one line each, and whether their heading asserts."""
    asserts = False
    block: list[str] = []
    for _, line in [*_visible(text), (0, None)]:
        stripped = (line or "").strip()
        heading = bool(line and _HEADING.match(line))
        if block and (not stripped or heading or _BULLET.match(line or "")):
            yield asserts, " ".join(block)
            block = []
        if heading:
            asserts = bool(_HEADING_ASSERTS.search(stripped))
        if stripped:
            block.append(stripped)
            if heading:
                yield False, " ".join(block)
                block = []


def _without_references(sentence: str) -> str:
    """Drop referred ids, but keep "the owner requires X, see dec_...": that is its source."""
    first = _ASSERTED.search(sentence)
    asserted_at = first.start() if first else len(sentence)
    return _REFERRED.sub(
        lambda match: match[0] if match["see"] and asserted_at < match.start() else "", sentence
    )


def _claims(sentence: str) -> str:
    """The sentence without its plain references and without what it denies."""
    clauses = _CLAUSE.split(_without_references(sentence))
    for i in range(len(clauses) - 1):
        last = _LAST_ID.search(clauses[i])
        if last and _RELATIVE.match(clauses[i + 1]):
            clauses[i] = clauses[i][: last.start()]
            clauses[i + 1] = last[0] + clauses[i + 1]
    return "".join(_DENIED.sub("", part) for part in clauses if not _DISCLAIMED.search(part))


def cited(text: str) -> dict[str, str]:
    """Each id cited as a requirement, with the first sentence that does so."""
    found: dict[str, str] = {}
    for under_heading, block in _blocks(text):
        for sentence in _SENTENCE.split(block):
            if not _CITATION.search(sentence) or _AGENTS.search(sentence):
                continue
            claims = _claims(sentence)
            if _ASSERTED.search(claims) or (under_heading and not _REFERENCE.search(sentence)):
                for object_id in _CITATION.findall(claims):
                    found.setdefault(object_id, sentence[:_MAX_CLAUSE])
    return found


def find(registry: Any, text: str, access: AccessContext | None) -> list[dict]:
    """The cited requirements that are agents' records this caller may read.

    An id the caller cannot read is left out, so the answer never says whether
    it exists.
    """
    clauses: dict[str, str] = {}
    for object_id, clause in cited(text).items():
        try:
            obj = registry.get_visible(object_id, access)
        except NotFound:
            continue
        agent = obj["author_kind"] == "agent" and obj["authority_tier"] != "explicit_human"
        if obj["kind"] == "decision" and agent:
            clauses.setdefault(obj["id"], clause)
    titles = wording.public_titles(registry.db, clauses)
    return [
        {"decision_id": object_id, "decision_title": titles[object_id], "text_clause": clause}
        for object_id, clause in clauses.items()
    ]
