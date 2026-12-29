"""Who said a recorded decision: a person, or the agent that recorded it.

``put_decision`` labels a record at write time. The model never supplies the
label. Two inputs can make a record a person's:

- A trusted session chain. The gateway that holds the caller's session forwards
  the person events of the record session and of each parent session in
  ``params._meta["<prefix>/decisionEvidence"]``. It is trusted only when the
  verified registry JWT carries ``decision_evidence_sha256`` equal to the
  SHA-256 of the value's canonical JSON (``json.dumps(value, sort_keys=True,
  separators=(",", ":"), ensure_ascii=False)``, UTF-8). Anything else is
  ignored. The forwarder sends only person events, current session first.
- A trusted source store. A Linear or GitHub URL names a stored source
  revision whose own attribution says a person wrote it, with no agent marker.

Matching compares case and whitespace exactly after trimming the quote's
outer whitespace. Offsets are Unicode code points into the original event
text, end exclusive.

Missing, malformed or untrusted evidence is no match. Nothing here raises.

The same bound chain lets a session change records on the owner's words
(``OWNER_TOOLS``): the gateway forwards the owner's one matched message under a
person token for the owner, and ``owner_approval`` checks it is theirs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mira.registry.access import session_subject

META_NAME = "decisionEvidence"
CLAIM = "decision_evidence_sha256"
SIGNED_IN_SESSION_QUOTE = "signed_in_session_quote"
OWNER_WORD_SOURCES = frozenset({"owner_message", SIGNED_IN_SESSION_QUOTE})
_QUOTED = re.compile(r'"([^"\n]+)"|“([^”]+)”|(?<!\w)\x27([^\x27\n]+)\x27(?!\w)|‘([^’]+)’')
# An event id may contain colons (a question-card answer's does), so the
# ``:<start>-<end>`` offsets suffix is read only from the end.
_SESSION_SOURCE = re.compile(r"session:([^#]+)#(.+)")
_OFFSETS_SUFFIX = re.compile(r"(.+):(\d+)-(\d+)")
_AGENT_KINDS = {"bot", "agent", "automation"}
# Constant statements: the only values are bound parameters.
_REVISION_BY_URL = (
    "SELECT evidence_id FROM registry_source_revisions WHERE source_url = ? "  # noqa: S608
    "AND source_system IN ('linear', 'github') AND availability = 'available' "
    "ORDER BY source_updated_at DESC, observed_at DESC LIMIT 1"
)
_AUTHORS = (
    "SELECT actor_kind, normalized_identity, original_identity "  # noqa: S608
    "FROM registry_attributions WHERE evidence_id = ? AND role = 'decision_author'"
)


@dataclass(frozen=True)
class Event:
    session: str
    event: str
    text: str


@dataclass(frozen=True)
class Evidence:
    """A verified chain: person events of a session and its parents, current first."""

    session: str
    subject: str
    events: tuple[Event, ...]


@dataclass(frozen=True)
class SignedInSessionQuote:
    """Words forwarded by a signed-in agent without verification of who typed them.

    One is built per tool call. ``action`` keeps that call's stored quote apart
    from another call that repeats the same words, so a change to a Personal
    decision never hides the approval of a shared one.
    """

    session: str
    subject: str
    quote: str
    action: str = field(default_factory=lambda: secrets.token_hex(8), compare=False)


OwnerApproval = Evidence | SignedInSessionQuote


@dataclass(frozen=True)
class Match:
    author: str
    source_url: str
    quote: str


def canonical_sha256(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _meta_value(meta: Any, *, require_prefix: bool = False) -> Any:
    """The one ``<prefix>/decisionEvidence`` value, or None when absent or ambiguous."""
    if not isinstance(meta, dict):
        return None
    keys = [k for k in meta if isinstance(k, str) and k.rpartition("/")[2] == META_NAME]
    if len(keys) != 1 or (require_prefix and not keys[0].rpartition("/")[0]):
        return None
    return meta[keys[0]]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _bound_value(params: Any, claims: dict | None, *, require_prefix: bool = False) -> Any:
    expected = _text((claims or {}).get(CLAIM)).lower()
    meta = params.get("_meta") if isinstance(params, dict) else None
    value = _meta_value(meta, require_prefix=require_prefix)
    if expected and value is not None and hmac.compare_digest(canonical_sha256(value), expected):
        return value
    return None


def trusted_evidence(params: Any, claims: dict | None) -> Evidence | None:
    """The forwarded chain when the verified token binds it, else None."""
    try:
        value = _bound_value(params, claims)
        if not isinstance(value, dict) or value.get("kind") == SIGNED_IN_SESSION_QUOTE:
            return None
        if not isinstance(value.get("events"), list):
            return None
        session = _text(value.get("session")).strip()
        subject = session_subject(value.get("subject"))
        if not (session and subject):
            return None
        events = []
        for e in value["events"]:
            if not isinstance(e, dict):
                return None
            event = Event(_text(e.get("session")), _text(e.get("event")), _text(e.get("text")))
            if not (event.session and event.event and event.text):
                return None
            events.append(event)
        return Evidence(session, subject, tuple(events))
    except Exception:  # noqa: BLE001 - evidence never fails a call
        return None


def quoted_spans(*texts: str) -> list[str]:
    """Quoted spans, with equally long spans in their original order."""
    spans = [
        next(value for value in match.groups() if value is not None).strip()
        for text in texts
        for match in _QUOTED.finditer(text)
    ]
    return list(dict.fromkeys(filter(None, spans)))


def find(text: str, quote: str) -> tuple[int, int] | None:
    """Code-point offsets of the first exact occurrence."""
    if not quote or (start := text.find(quote)) < 0:
        return None
    return start, start + len(quote)


def _hit(
    evidence: Evidence, event: Event, quote: str, offsets: tuple[int, int] | None = None
) -> Match | None:
    hit = offsets if offsets is not None else find(event.text, quote)
    if (
        hit is None
        or not (0 <= hit[0] < hit[1] <= len(event.text))
        or event.text[hit[0] : hit[1]] != quote
    ):
        return None
    url = f"session:{event.session}#{event.event}:{hit[0]}-{hit[1]}"
    return Match(evidence.subject, url, quote)


def match_chain(evidence: Evidence | None, spans: Iterable[str]) -> Match | None:
    """The longest span of at least three words found in a person event."""
    if evidence is None:
        return None
    for span in sorted(dict.fromkeys(spans), key=lambda s: -len(s)):
        if sum(any(char.isalpha() for char in word) for word in span.split()) < 3:
            continue
        for event in evidence.events:
            found = _hit(evidence, event, span)
            if found:
                return found
    return None


def match_session_pair(evidence: Evidence | None, quote: str, source: str) -> Match | None:
    """An explicit ``session:<id>#<event>`` source, checked against the trusted chain."""
    parsed = _SESSION_SOURCE.fullmatch(source.strip())
    if evidence is None or not parsed:
        return None
    session, locator = parsed.group(1, 2)
    # The whole locator names the event, or it ends in offsets into the event
    # it names. An event whose own id ends like offsets is tried whole first;
    # either reading must still find the exact quote in that one event.
    readings: list[tuple[str, tuple[int, int] | None]] = [(locator, None)]
    if suffix := _OFFSETS_SUFFIX.fullmatch(locator):
        readings.append((suffix[1], (int(suffix[2]), int(suffix[3]))))
    for event_id, offsets in readings:
        for event in evidence.events:
            if (event.session, event.event) == (session, event_id):
                if found := _hit(evidence, event, quote, offsets):
                    return found
                break
    return None


def match_source_pair(registry: Any, access: Any, quote: str, source: str) -> Match | None:
    """An explicit Linear or GitHub URL, checked against the stored source revision.

    The newest available revision with that URL must contain the quote, carry
    a ``decision_author`` attribution of kind human with an identity, and
    carry no agent marker. The caller must be able to read its corpus.
    """
    from mira.registry import attribution as attr
    from mira.registry.provenance import ProvenanceStore

    url = source.strip()
    if not url.startswith("https://"):
        return None
    store = ProvenanceStore(registry)
    rows = registry.db.execute(_REVISION_BY_URL, (url,))
    rev = store.revision(rows[0][0]) if rows else None
    if rev is None or not store._readable(rev["corpus_id"], access):
        return None
    text = rev["original_text"] or ""
    if not find(text, quote) or attr.agent_authored(attr.markers(text)):
        return None
    authors = registry.db.execute(_AUTHORS, (rev["evidence_id"],))
    kinds = {r[0] for r in authors}
    if "human" not in kinds or kinds & _AGENT_KINDS:
        return None
    identity = next((r[2] or r[1] for r in authors if r[0] == "human" and (r[2] or r[1])), "")
    if not identity:
        return None
    return Match(str(identity), url, quote)


def attribute(registry: Any, fields: dict, evidence: Evidence | None, access: Any) -> Match | None:
    """The person who said this record, or None for the recording agent.

    An explicit ``quote`` and ``source`` pair decides alone. Otherwise every
    quoted span in the title, summary, body and rationale, plus a lone
    ``quote``, is searched in the trusted chain bound to the record's session.
    """
    try:
        quote, source = _text(fields.get("quote")).strip(), _text(fields.get("source")).strip()
        if evidence is not None and evidence.session != _text(fields.get("session")).strip():
            evidence = None
        if source:
            if not quote:
                return None
            if source.startswith("session:"):
                return match_session_pair(evidence, quote, source)
            return match_source_pair(registry, access, quote, source)
        texts = [_text(fields.get(k)) for k in ("title", "summary", "body", "rationale")]
        spans = quoted_spans(*texts)
        if quote:
            spans.append(quote)
        return match_chain(evidence, spans)
    except Exception:  # noqa: BLE001 - a failed read never blocks the caller
        return None


# ── owner approval on a session's change ─────────────────────────────────

# Tools a Kory Code session may run on the owner's behalf when the gateway
# forwards the owner's own matched message.
OWNER_TOOLS = frozenset(
    {
        "supersede_decision",
        "resolve_conflict",
        "link_work",
        "link_anchor",
    }
)
MIN_OWNER_WORDS = 3


def _words(text: str) -> int:
    return sum(any(char.isalpha() for char in word) for word in text.split())


def signed_in_quote_approval(
    params: Any, claims: dict | None, actor: Any
) -> SignedInSessionQuote | None:
    """Read the signed-in agent's quote only under a token for the named person."""
    try:
        value = _bound_value(params, claims, require_prefix=True)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or value.keys() != {
        "kind",
        "subject",
        "session",
        "quote",
        "typing_verified",
    }:
        return None
    if value["kind"] != SIGNED_IN_SESSION_QUOTE or value["typing_verified"] is not False:
        return None
    if not getattr(actor, "is_human", False):
        return None
    subject = session_subject(value["subject"])
    if not subject or subject != session_subject(getattr(actor, "owner", "")):
        return None
    session = _text(value["session"]).strip()
    token_session = _text(getattr(actor, "session", "")).strip()
    quote = _text(value["quote"])
    if not session or (token_session and token_session != session):
        return None
    if "\x00" in session or "\x00" in quote or _words(quote) < MIN_OWNER_WORDS:
        return None
    return SignedInSessionQuote(session, subject, quote)


def owner_approval(evidence: Evidence | None, actor: Any) -> Evidence | None:
    """The owner's matched message when it authorizes this caller, else None.

    The gateway matched a quote of at least three words, word for word, in a
    message of the owner from the session or its parent chain, and mints a
    person token for that owner binding the message by hash. Kory Source checks
    the binding (``trusted_evidence``), that the token is a person's, that the
    forwarded subject is that person, and that each message is one they could
    have quoted three words from.

    The token's ``sub`` is the issuer's user id, not an email, so the person is
    the token's ``owner`` claim. A token without one approves nothing.
    """
    if evidence is None or not evidence.events or not getattr(actor, "is_human", False):
        return None
    owner = session_subject(getattr(actor, "owner", ""))
    if not owner or owner != evidence.subject:
        return None
    if any(_words(event.text) < MIN_OWNER_WORDS for event in evidence.events):
        return None
    return evidence
