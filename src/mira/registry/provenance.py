"""Immutable decision evidence: source revisions, quotes, attributions, anchors.

Flow: source reads -> immutable revisions -> recorded claims,
attributions and anchors -> people's lifecycle events -> cited read-only answers.

- A source revision is keyed by source system, type, id, and an observation
  hash: the text plus the revision context that can change without it (base,
  head and commit SHA, source version, account labels). Replaying an identical
  observation is a no-op; a new head or edit is a new revision; nothing is
  overwritten. ``evidence_id`` is derived from that key, so retries and
  concurrent importers converge on one row. ``content_sha256`` stays the text
  hash quotes are validated against.
- Every quote is validated against the stored original text at its offsets.
- Every row carries ``corpus_id``. Reads take an ``AccessContext`` and return
  nothing for a corpus the caller may not read.
- Legacy rows (written before this table existed) get a projection with the
  fields they actually have and explicit unknowns. No quote or approval is
  fabricated for them.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mira.registry import access as _access
from mira.registry import tables
from mira.registry.access import AccessContext, CorpusPolicy
from mira.registry.attribution import Attribution, normalize_model
from mira.registry.authority import AUTHORITY_POLICY_VERSION
from mira.registry.model import NotFound, RegistryError
from mira.registry.service import _IN_BATCH
from mira.tracing import datadog

REVISION_COLS = (
    "evidence_id",
    "source_system",
    "source_type",
    "source_id",
    "parent_source_id",
    "source_url",
    "source_labels",
    "payload",
    "original_text",
    "content_sha256",
    "observation_sha256",
    "source_version",
    "source_created_at",
    "source_updated_at",
    "observed_at",
    "source_deleted_at",
    "repository",
    "repo_platform",
    "commit_sha",
    "base_sha",
    "head_sha",
    "availability",
    "corpus_id",
    "policy_version",
    "import_run_id",
)
QUOTE_COLS = (
    "id",
    "decision_revision",
    "evidence_id",
    "evidence_role",
    "quote",
    "quote_start",
    "quote_end",
    "section",
    "stated_or_inferred",
    "confidence",
    "confidence_reason",
    "extraction_run_id",
    "corpus_id",
)
ANCHOR_COLS = (
    "id",
    "evidence_id",
    "repository",
    "observed_commit",
    "path",
    "qualified_name",
    "symbol_kind",
    "anchor_id",
    "line_start",
    "line_end",
    "heading",
    "fingerprint",
    "resolution_method",
    "resolution_status",
    "resolution_confidence",
    "resolved_commit",
    "resolved_path",
    "resolved_qualified_name",
    "corpus_id",
)
ATTRIBUTION_COLS = (
    "attribution_id",
    "evidence_id",
    "object_id",
    "decision_revision",
    "role",
    "actor_kind",
    "original_identity",
    "original_provider",
    "original_bot",
    "original_model",
    "original_client",
    "original_environment",
    "normalized_identity",
    "provider_family",
    "model_family",
    "model_version",
    "client_interface",
    "execution_environment",
    "normalization_version",
    "source_session_id",
    "source_run_id",
    "occurred_at",
    "field_states",
    "confidence",
    "reason",
    "corpus_id",
    "created_at",
)


# Product names for the provider families ``attribution.normalize_model`` emits.
_AGENT_BRANDS = {"anthropic": "Claude", "google": "Gemini", "openai": "OpenAI"}
_OWNER_ROLES = ("invoking_actor", "director")
_AGENT_ROLES = ("decision_author", "source_account")


def _agent_name(provider_family: str | None, *labels: str | None) -> str | None:
    """A product name from a normalized family, else the first label as given."""
    if provider_family in _AGENT_BRANDS:
        return _AGENT_BRANDS[provider_family]
    for label in labels:
        family = normalize_model(label)["provider_family"]
        if family in _AGENT_BRANDS:
            return _AGENT_BRANDS[family]
    return next((label.strip() for label in labels if label and label.strip()), None)


def summarize_agent(rows: list[dict], record_model: str = "") -> dict[str, str | None]:
    """Whose agent wrote a record, which agent, and where it ran.

    Reads only stored attribution values. ``owner`` comes from a human
    ``invoking_actor`` or ``director`` row; ``agent`` from a bot or automation
    ``decision_author`` or ``source_account`` row, else the record's own model;
    ``where`` from the client or environment label as the source gave it. A
    value nobody recorded stays ``None``; nothing is inferred from names.
    """

    def pick(roles: tuple[str, ...], kinds: tuple[str, ...]) -> list[dict]:
        return [
            r
            for role in roles
            for r in rows
            if r.get("role") == role and r.get("actor_kind") in kinds
        ]

    owner = None
    for r in pick(_OWNER_ROLES, ("human",)):
        owner = (r.get("normalized_identity") or r.get("original_identity") or "").strip() or None
        if owner:
            break
    agent = None
    agent_rows = pick(_AGENT_ROLES, ("bot", "automation"))
    for r in agent_rows:
        agent = _agent_name(
            r.get("provider_family"), r.get("original_model"), r.get("original_bot")
        )
        if agent:
            break
    if agent is None:
        agent = _agent_name(None, record_model) if record_model else None
    where = None
    for r in [*agent_rows, *pick(_OWNER_ROLES, ("human",))]:
        where = (r.get("original_client") or r.get("original_environment") or "").strip() or None
        if where:
            break
    return {"owner": owner, "agent": agent, "where": where}


def agent_name(summary: dict | None) -> str:
    """The agent label readers show, word for word ``agentName`` in ui/mira/src/lib/who.ts.

    "Owner's Claude agent in Kory Code". A missing owner reads "unknown owner";
    a missing agent or place is left out, never guessed.
    """
    summary = summary or {}
    where = f" in {summary['where']}" if summary.get("where") else ""
    agent = summary.get("agent")
    if summary.get("owner"):
        return f"{summary['owner']}'s {f'{agent} agent' if agent else 'agent'}{where}"
    return f"{f'{agent} agent' if agent else 'Agent'}{where}, unknown owner"


EVIDENCE_ROLES = ("statement", "directive", "approval", "correction", "realization", "support")
AVAILABILITY = ("available", "deleted", "unavailable")
ANCHOR_STATUSES = (
    "exact",
    "renamed",
    "fingerprint",
    "pending",
    "ambiguous",
    "dangling",
    "path_only",
    "unsupported",
)


class QuoteMismatch(RegistryError):
    """A quote does not match the stored source text at its offsets."""


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


def evidence_id_for(system: str, source_type: str, source_id: str, observation_sha: str) -> str:
    key = f"{system}\x1f{source_type}\x1f{source_id}\x1f{observation_sha}"
    return "ev_" + hashlib.sha256(key.encode()).hexdigest()[:24]


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str) if value not in (None, "") else ""


def _load(value: str) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return value


@dataclass
class SourceRevision:
    source_system: str
    source_type: str
    source_id: str
    original_text: str
    source_url: str = ""
    parent_source_id: str = ""
    source_labels: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    source_version: str = ""
    source_created_at: float = 0.0
    source_updated_at: float = 0.0
    source_deleted_at: float = 0.0
    repository: str = ""
    commit_sha: str = ""
    base_sha: str = ""
    head_sha: str = ""
    availability: str = "available"
    repo_platform: str = ""

    @property
    def content_sha256(self) -> str:
        return sha256_text(self.original_text)

    @property
    def observation_sha256(self) -> str:
        """Text plus the context that can change without it. Excludes observed_at."""
        key = {
            "text": self.content_sha256,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "commit_sha": self.commit_sha,
            "source_version": str(self.source_version),
            "labels": self.source_labels,
            "availability": self.availability,
            "parent": self.parent_source_id,
        }
        return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()

    @property
    def evidence_id(self) -> str:
        return evidence_id_for(
            self.source_system, self.source_type, self.source_id, self.observation_sha256
        )


def quote_span(text: str, quote: str, start: int | None = None) -> tuple[int, int]:
    """Offsets of ``quote`` in ``text`` (first occurrence at or after ``start``)."""
    idx = text.find(quote, start or 0)
    if idx < 0 or not quote:
        raise QuoteMismatch("quote is not in the source text")
    return idx, idx + len(quote)


class ProvenanceStore:
    """Read and write provenance rows through the registry's database."""

    def __init__(self, registry: Any) -> None:
        self.registry = registry
        self.db = registry.db
        self.clock = registry.clock
        # The last revision this store wrote. Revisions never change, so its
        # quotes are checked here instead of reading a long transcript back.
        self._written: dict[str, str] = {}

    # ── writes ────────────────────────────────────────────────────────

    def record_revision(
        self, rev: SourceRevision, *, corpus: tuple[str, str], run_id: str = ""
    ) -> tuple[str, bool]:
        """Store one immutable revision. Returns ``(evidence_id, created)``.

        Imported sources need a corpus. Registry-native lifecycle events
        (``source_system = 'registry'``) on a legacy object have none and keep
        the legacy object's visibility.
        """
        if not corpus[0] and rev.source_system != "registry":
            raise RegistryError("a source revision needs a corpus")
        if rev.availability not in AVAILABILITY:
            raise RegistryError(f"availability must be one of {', '.join(AVAILABILITY)}")
        values = {
            "evidence_id": rev.evidence_id,
            "source_system": rev.source_system,
            "source_type": rev.source_type,
            "source_id": rev.source_id,
            "parent_source_id": rev.parent_source_id,
            "source_url": rev.source_url,
            "source_labels": _json(rev.source_labels),
            "payload": _json(rev.payload),
            "original_text": rev.original_text,
            "content_sha256": rev.content_sha256,
            "observation_sha256": rev.observation_sha256,
            "source_version": str(rev.source_version),
            "source_created_at": float(rev.source_created_at or 0),
            "source_updated_at": float(rev.source_updated_at or 0),
            "observed_at": self.clock(),
            "source_deleted_at": float(rev.source_deleted_at or 0),
            "repository": rev.repository,
            "commit_sha": rev.commit_sha,
            "base_sha": rev.base_sha,
            "head_sha": rev.head_sha,
            "availability": rev.availability,
            "corpus_id": corpus[0],
            "policy_version": corpus[1],
            "import_run_id": run_id,
        }
        from mira.registry.repository_scope import (
            bind_endpoint,
            ownership_transaction,
            provenance_platform,
        )

        with ownership_transaction(self.db):
            explicit = provenance_platform(rev.repository, rev.source_system, rev.source_id)
            values["repo_platform"] = bind_endpoint(rev.repository, explicit or rev.repo_platform)
            marks = ", ".join("?" for _ in REVISION_COLS)
            rows = self.db.execute(
                f"INSERT INTO registry_source_revisions ({', '.join(REVISION_COLS)}) "
                f"VALUES ({marks}) ON CONFLICT DO NOTHING RETURNING evidence_id",
                [values[c] for c in REVISION_COLS],
            )
        if rows:
            self._written = {rev.evidence_id: rev.original_text}
        return rev.evidence_id, bool(rows)

    def tombstone(
        self,
        source_system: str,
        source_type: str,
        source_id: str,
        *,
        corpus: tuple[str, str],
        run_id: str,
        authoritative: bool,
    ) -> str | None:
        """Record a deletion, only after a complete enumeration or an authoritative 404.

        A timeout or 403 is not proof of deletion: callers pass
        ``authoritative=False`` for those and nothing is written.
        """
        if not authoritative:
            return None
        rev = SourceRevision(
            source_system,
            source_type,
            source_id,
            original_text="",
            availability="deleted",
            source_deleted_at=self.clock(),
            source_labels={"tombstone": True},
        )
        return self.record_revision(rev, corpus=corpus, run_id=run_id)[0]

    def record_attributions(self, attrs: Iterable[Attribution], *, corpus_id: str) -> int:
        n = 0
        for attr in attrs:
            row = attr.row()
            row.update(corpus_id=corpus_id, created_at=self.clock())
            marks = ", ".join("?" for _ in ATTRIBUTION_COLS)
            got = self.db.execute(
                f"INSERT INTO registry_attributions ({', '.join(ATTRIBUTION_COLS)}) "
                f"VALUES ({marks}) ON CONFLICT DO NOTHING RETURNING attribution_id",
                [row.get(c) for c in ATTRIBUTION_COLS],
            )
            n += bool(got)
        return n

    def revision(self, evidence_id: str) -> dict | None:
        rows = self.db.execute(
            f"SELECT {', '.join(REVISION_COLS)} FROM registry_source_revisions "
            "WHERE evidence_id = ?",
            (evidence_id,),
        )
        return self._revision(rows[0]) if rows else None

    @staticmethod
    def _revision(row: Iterable[Any]) -> dict:
        rev = dict(zip(REVISION_COLS, row, strict=True))
        rev["source_labels"] = _load(rev["source_labels"]) or {}
        rev["payload"] = _load(rev["payload"]) or {}
        return rev

    def validate_quote(self, evidence_id: str, quote: str, start: int, end: int) -> None:
        text = self._written.get(evidence_id)
        if text is None:
            rev = self.revision(evidence_id)
            if rev is None:
                raise QuoteMismatch("no such source revision")
            text = rev["original_text"]
        if not quote or start < 0 or end > len(text) or text[start:end] != quote:
            raise QuoteMismatch("quote does not match the frozen source text at its offsets")

    def add_decision_evidence(
        self,
        object_id: str,
        evidence_id: str,
        *,
        role: str,
        quote: str,
        start: int,
        end: int,
        corpus_id: str,
        revision: int = 1,
        section: str = "",
        stated_or_inferred: str = "stated",
        confidence: str = "unknown",
        reason: str = "",
        run_id: str = "",
    ) -> str:
        if role not in EVIDENCE_ROLES:
            raise RegistryError(f"evidence role must be one of {', '.join(EVIDENCE_ROLES)}")
        if stated_or_inferred not in ("stated", "inferred"):
            raise RegistryError("stated_or_inferred must be stated or inferred")
        self.validate_quote(evidence_id, quote, start, end)
        rid = "dev_" + secrets.token_hex(8)
        rows = self.db.execute(
            "INSERT INTO registry_decision_evidence (id, object_id, decision_revision, "
            "evidence_id, evidence_role, quote, quote_start, quote_end, section, "
            "stated_or_inferred, confidence, confidence_reason, extraction_run_id, corpus_id, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT DO NOTHING RETURNING id",
            (
                rid,
                object_id,
                revision,
                evidence_id,
                role,
                quote,
                start,
                end,
                section,
                stated_or_inferred,
                confidence,
                reason,
                run_id,
                corpus_id,
                self.clock(),
            ),
        )
        return rows[0][0] if rows else ""

    def add_decision_version(
        self,
        object_id: str,
        *,
        revision: int,
        claim_text: str,
        corpus_id: str,
        authority_tier: str,
        authority_reasons: list[str],
        approval_status: str = "recorded",
        approval_evidence: list[str] | None = None,
        realization: str = "stated",
        realization_evidence: list[str] | None = None,
        scope: str = "",
        basis: str = "",
        effective_from: float = 0.0,
    ) -> bool:
        """Append an immutable version. An existing (object, revision) is never rewritten."""
        rows = self.db.execute(
            "INSERT INTO registry_decision_versions (object_id, revision, claim_text, scope, "
            "basis, effective_from, effective_to, approval_status, approval_evidence, "
            "realization, realization_evidence, authority_tier, authority_reasons, "
            "authority_policy_version, corpus_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT DO NOTHING RETURNING object_id",
            (
                object_id,
                revision,
                claim_text,
                scope,
                basis,
                effective_from,
                approval_status,
                _json(approval_evidence or []),
                realization,
                _json(realization_evidence or []),
                authority_tier,
                _json(authority_reasons),
                AUTHORITY_POLICY_VERSION,
                corpus_id,
                self.clock(),
            ),
        )
        return bool(rows)

    def add_anchor_evidence(
        self,
        object_id: str,
        *,
        corpus_id: str,
        repository: str,
        observed_commit: str,
        path: str,
        evidence_id: str = "",
        qualified_name: str = "",
        symbol_kind: str = "",
        anchor_id: str = "",
        line_start: int = 0,
        line_end: int = 0,
        heading: str = "",
        fingerprint: str = "",
        resolution_method: str = "",
        resolution_status: str = "pending",
        resolution_confidence: str = "unknown",
        resolved_commit: str = "",
        resolved_path: str = "",
        resolved_qualified_name: str = "",
    ) -> str:
        if resolution_status not in ANCHOR_STATUSES:
            raise RegistryError(f"anchor status must be one of {', '.join(ANCHOR_STATUSES)}")
        rid = "anc_" + secrets.token_hex(8)
        rows = self.db.execute(
            "INSERT INTO registry_anchor_evidence (id, object_id, evidence_id, repository, "
            "observed_commit, path, qualified_name, symbol_kind, anchor_id, line_start, "
            "line_end, heading, fingerprint, resolution_method, resolution_status, "
            "resolution_confidence, resolved_commit, resolved_path, resolved_qualified_name, "
            "corpus_id, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT DO NOTHING RETURNING id",
            (
                rid,
                object_id,
                evidence_id,
                repository,
                observed_commit,
                path,
                qualified_name,
                symbol_kind,
                anchor_id,
                line_start,
                line_end,
                heading,
                fingerprint,
                resolution_method,
                resolution_status,
                resolution_confidence,
                resolved_commit,
                resolved_path,
                resolved_qualified_name,
                corpus_id,
                self.clock(),
            ),
        )
        return rows[0][0] if rows else ""

    def add_relationship_evidence(
        self,
        rel: dict,
        *,
        corpus_id: str,
        stance: str = "",
        source_clause: str = "",
        target_clause: str = "",
        evidence_id: str = "",
        approving_evidence_id: str = "",
        created_by: str = "",
        submitted_source: str = "",
        submitted_target: str = "",
    ) -> str:
        """One evidence record per submission; a reciprocal one keeps its own stance."""
        rid = "rev_" + secrets.token_hex(8)
        self.db.execute(
            "INSERT INTO registry_relationship_evidence (id, relationship_id, relation_type, "
            "relation_revision, status, source_object_id, source_revision, target_object_id, "
            "target_revision, pair_key, stance, source_clause, target_clause, evidence_id, "
            "approving_evidence_id, authority_policy_version, corpus_id, created_by, created_at) "
            "VALUES (?, ?, ?, 1, ?, ?, 0, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                rel["id"],
                rel["type"],
                rel["status"],
                submitted_source or rel["source_id"],
                submitted_target or rel["target_id"],
                rel.get("pair_key") or "",
                stance,
                source_clause,
                target_clause,
                evidence_id,
                approving_evidence_id,
                AUTHORITY_POLICY_VERSION,
                corpus_id,
                created_by,
                self.clock(),
            ),
        )
        return rid

    # ── reads ─────────────────────────────────────────────────────────

    def _readable(self, corpus_id: str, access: AccessContext | None) -> bool:
        # Corpus-less rows are registry-native records about legacy-visible objects.
        return not corpus_id or (access or _access.DENIED).can_read(corpus_id)

    def evidence_for(self, object_id: str, access: AccessContext | None) -> dict:
        """Everything recorded about one decision, for a caller allowed to see it."""
        object_id = str(object_id or "")
        found = self.evidence_for_many([object_id], access)
        if object_id not in found:
            raise NotFound(f"no registry object {object_id}")
        evidence = found[object_id]
        versions = self._rows(
            "SELECT revision, claim_text, scope, basis, effective_from, effective_to, "
            "approval_status, approval_evidence, realization, realization_evidence, "
            "authority_tier, authority_reasons, authority_policy_version, corpus_id "
            "FROM registry_decision_versions WHERE object_id = ? ORDER BY revision",
            (evidence["object_id"],),
            (
                "revision",
                "claim_text",
                "scope",
                "basis",
                "effective_from",
                "effective_to",
                "approval_status",
                "approval_evidence",
                "realization",
                "realization_evidence",
                "authority_tier",
                "authority_reasons",
                "authority_policy_version",
                "corpus_id",
            ),
            access,
        )
        for v in versions:
            for key in ("approval_evidence", "realization_evidence", "authority_reasons"):
                v[key] = _load(v[key]) or []
        return {**evidence, "versions": versions}

    def evidence_for_many(
        self, object_ids: Iterable[str], access: AccessContext | None
    ) -> dict[str, dict]:
        """``evidence_for`` without the versions, for many decisions in batched reads.

        Keyed by the id each was asked by, in that order. A decision the caller
        may not see is left out.
        """
        asked = list(dict.fromkeys(object_ids))
        found = self.registry._get_many(asked)
        objs = {i: found[i] for i in asked if i in found and _access.visible(found[i], access)}
        ids = list(dict.fromkeys(obj["id"] for obj in objs.values()))
        quotes = self._rows_of(
            "registry_decision_evidence",
            QUOTE_COLS,
            ids,
            "decision_revision, created_at, id",
            access,
        )
        revisions = self._source_revisions(
            (q["evidence_id"] for rows in quotes.values() for q in rows), access
        )
        quotes = {
            i: [q for q in rows if q["evidence_id"] in revisions] for i, rows in quotes.items()
        }
        cited = {
            i: list(dict.fromkeys(q["evidence_id"] for q in rows)) for i, rows in quotes.items()
        }
        # A decision keeps its own quote when the text it came from is private.
        private = self._private_texts(revisions.values(), access)
        attributions = self._attributions_of(cited, access)
        anchors = self._rows_of(
            "registry_anchor_evidence",
            ANCHOR_COLS,
            ids,
            "observed_commit, path, line_start",
            access,
        )
        return {
            asked_id: {
                "object_id": obj["id"],
                "legacy": not quotes[obj["id"]],
                "legacy_projection": None if quotes[obj["id"]] else self.legacy_projection(obj),
                "quotes": quotes[obj["id"]],
                "revisions": [revisions[e] for e in cited[obj["id"]] if e not in private],
                "attributions": attributions[obj["id"]],
                "anchors": anchors[obj["id"]],
            }
            for asked_id, obj in objs.items()
        }

    def _rows_of(
        self,
        table: str,
        cols: tuple[str, ...],
        object_ids: list[str],
        order: str,
        access: AccessContext | None,
    ) -> dict[str, list[dict]]:
        """The readable rows of ``table`` for each of ``object_ids``, each list in ``order``."""
        out: dict[str, list[dict]] = {i: [] for i in object_ids}
        for start in range(0, len(object_ids), _IN_BATCH):
            batch = object_ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for row in self._rows(
                f"SELECT object_id, {', '.join(cols)} FROM {table} "
                f"WHERE object_id IN ({marks}) ORDER BY {order}",
                batch,
                ("object_id", *cols),
                access,
            ):
                out[row.pop("object_id")].append(row)
        return out

    def _source_revisions(
        self, evidence_ids: Iterable[str], access: AccessContext | None
    ) -> dict[str, dict]:
        """The stored revisions of many ids whose corpus and repository the caller may read.

        They hold the whole text. ``_private_texts`` names those this caller may not read.
        """
        ids = list(dict.fromkeys(evidence_ids))
        out: dict[str, dict] = {}
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for row in self.db.execute(
                f"SELECT {', '.join(REVISION_COLS)} FROM registry_source_revisions "
                f"WHERE evidence_id IN ({marks})",
                batch,
            ):
                rev = self._revision(row)
                if self._revision_readable(rev, access):
                    out[rev["evidence_id"]] = rev
        return out

    def _attributions_of(
        self, cited: dict[str, list[str]], access: AccessContext | None
    ) -> dict[str, list[dict]]:
        """``attributions`` of many decisions, given the readable evidence each cites.

        A decision's own rows and the shared ones on its evidence come from one
        query, so the database orders them together, as it does for one decision.
        """
        out: dict[str, list[dict]] = {i: [] for i in cited}
        batch: list[str] = []
        evidence: dict[str, list[str]] = {}

        def read() -> None:
            for row in self.attributions(batch, list(evidence), access):
                if row["object_id"]:
                    out[row["object_id"]].append(row)
                    continue
                for object_id in evidence[row["evidence_id"]]:
                    out[object_id].append(dict(row))

        for object_id, evidence_ids in cited.items():
            # A batch ends before a decision that would take it over the limit,
            # never inside one.
            size = len(evidence.keys() | set(evidence_ids))
            if batch and (len(batch) >= _IN_BATCH or size > _IN_BATCH):
                read()
                batch, evidence = [], {}
            batch.append(object_id)
            for evidence_id in evidence_ids:
                evidence.setdefault(evidence_id, []).append(object_id)
        if batch:
            read()
        return out

    def attributions(
        self, object_ids: str | list[str], evidence_ids: list[str], access: AccessContext | None
    ) -> list[dict]:
        """Rows about these decisions, and rows about no decision on this evidence."""
        ids = [object_ids] if isinstance(object_ids, str) else object_ids
        where, params = f"object_id IN ({', '.join('?' for _ in ids)})", list(ids)
        if evidence_ids:
            marks = ", ".join("?" for _ in evidence_ids)
            where = f"({where} OR (object_id = '' AND evidence_id IN ({marks})))"
            params += evidence_ids
        rows = self._rows(
            f"SELECT {', '.join(ATTRIBUTION_COLS)} FROM registry_attributions WHERE {where} "
            "ORDER BY role, evidence_id, attribution_id",
            params,
            ATTRIBUTION_COLS,
            access,
        )
        for r in rows:
            r["field_states"] = _load(r["field_states"]) or {}
        return rows

    def agent_summaries(
        self, objects: Iterable[dict], access: AccessContext | None
    ) -> dict[str, dict[str, str | None]]:
        """``summarize_agent`` for many records in two queries, readable rows only.

        A record's rows are those written for it, plus corpus rows on the
        evidence its quotes cite (the same rows ``attributions`` returns).
        Rows come oldest first, then by id, so the same row wins every time.
        """
        objs = list(objects)
        ids = list(dict.fromkeys(o["id"] for o in objs))
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        cols = ", ".join(f"a.{c}" for c in ATTRIBUTION_COLS)
        by_object: dict[str, list[dict]] = {i: [] for i in ids}
        direct = self._rows(
            f"SELECT a.object_id, {cols} FROM registry_attributions a "
            f"WHERE a.object_id IN ({marks}) ORDER BY a.created_at, a.attribution_id",
            ids,
            ("owner_id", *ATTRIBUTION_COLS),
            access,
        )
        # A record cites one evidence in many quotes. Reduce quotes to distinct
        # (record, evidence) keys first, so each attribution row is read once per
        # record rather than once per quote and then deduplicated wide.
        shared = self._rows(
            f"SELECT e.object_id, {cols} FROM (SELECT DISTINCT object_id, evidence_id "
            f"FROM registry_decision_evidence WHERE object_id IN ({marks})) e "
            "JOIN registry_attributions a ON a.evidence_id = e.evidence_id AND a.object_id = '' "
            "ORDER BY a.created_at, a.attribution_id",
            ids,
            ("owner_id", *ATTRIBUTION_COLS),
            access,
        )
        for row in [*direct, *shared]:
            by_object[row["owner_id"]].append(row)
        # An imported record (a ticket's work, say) also has the rows of its own
        # source revisions, matched by source system and id.
        keys = {
            (o["source_system"], o["source_id"]): o["id"]
            for o in objs
            if o.get("source_system") and o.get("source_id")
        }
        for key, rows in self.source_rows(list(keys), access).items():
            by_object[keys[key]].extend(rows)
        return {o["id"]: summarize_agent(by_object[o["id"]], o.get("model") or "") for o in objs}

    def source_rows(
        self, keys: list[tuple[str, str]], access: AccessContext | None
    ) -> dict[tuple[str, str], list[dict]]:
        """Readable attribution rows of each ``(source_system, source_id)``'s revisions.

        Oldest first, then by id, as ``agent_summaries`` reads them.
        """
        out: dict[tuple[str, str], list[dict]] = {}
        cols = ", ".join(f"a.{c}" for c in ATTRIBUTION_COLS)
        for system in sorted({k[0] for k in keys}):
            ids = sorted({k[1] for k in keys if k[0] == system})
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                marks = ", ".join("?" for _ in batch)
                rows = self._rows(
                    f"SELECT s.source_id, {cols} FROM registry_source_revisions s "
                    "JOIN registry_attributions a ON a.evidence_id = s.evidence_id "
                    f"AND a.object_id = '' WHERE s.source_system = ? AND s.source_id IN ({marks}) "
                    "ORDER BY a.created_at, a.attribution_id",
                    [system, *batch],
                    ("key_id", *ATTRIBUTION_COLS),
                    access,
                )
                for row in rows:
                    out.setdefault((system, row["key_id"]), []).append(row)
        return out

    def source_summaries(
        self, keys: list[tuple[str, str]], access: AccessContext | None
    ) -> dict[tuple[str, str], dict[str, str | None]]:
        """``summarize_agent`` of each source record (a mirrored comment, say)."""
        rows = self.source_rows(keys, access)
        return {key: summarize_agent(rows.get(key, [])) for key in keys}

    def relationship_evidence(self, relationship_id: str, access: AccessContext | None) -> list:
        cols = (
            "id",
            "relationship_id",
            "relation_type",
            "status",
            "source_object_id",
            "target_object_id",
            "pair_key",
            "stance",
            "source_clause",
            "target_clause",
            "evidence_id",
            "approving_evidence_id",
            "authority_policy_version",
            "corpus_id",
            "created_by",
            "created_at",
        )
        rows = self._rows(
            f"SELECT {', '.join(cols)} FROM registry_relationship_evidence "
            "WHERE relationship_id = ? ORDER BY created_at, id",
            (relationship_id,),
            cols,
            access,
        )
        # A receipt names both endpoints: it is readable only when both are.
        return [
            r
            for r in rows
            if self._visible_object(r["source_object_id"], access)
            and self._visible_object(r["target_object_id"], access)
        ]

    def _visible_object(self, object_id: str, access: AccessContext | None) -> bool:
        try:
            self.registry.get_visible(object_id, access)
            return True
        except NotFound:
            return False

    def _rows(
        self,
        sql: str,
        params: Iterable[Any],
        cols: Iterable[str],
        access: AccessContext | None,
    ) -> list[dict]:
        cols = tuple(cols)
        out = []
        for row in self.db.execute(sql, tuple(params)):
            rec = dict(zip(cols, row, strict=True))
            if self._readable(rec.get("corpus_id") or "", access):
                out.append(rec)
        return out

    def source_revision(self, evidence_id: str, access: AccessContext | None) -> dict:
        """One source with its whole text, unless a Personal decision hidden from the caller
        is linked to it. A shared decision on the same source does not open it."""
        rev = self.revision(evidence_id)
        if (
            rev is None
            or not self._revision_readable(rev, access)
            or self._private_texts([rev], access)
        ):
            raise NotFound(f"no source evidence {evidence_id}")
        return rev

    def source_facts(self, evidence_id: str, access: AccessContext | None) -> dict:
        """What kind of source this is, and when: never its text or payload.

        A shared decision's approval is proven with it, so a Personal decision that the
        same words approved does not change that decision's answer.
        """
        rev = self.revision(evidence_id)
        if (
            rev is None
            or not self._revision_readable(rev, access)
            or self._only_of_hidden_personal(rev, access)
        ):
            raise NotFound(f"no source evidence {evidence_id}")
        return {k: rev[k] for k in ("evidence_id", "source_type", "source_labels", "observed_at")}

    def _private_texts(self, revs: Iterable[dict], access: AccessContext | None) -> set[str]:
        """The ids of those ``revs`` that a Personal decision ``access`` does not read is
        linked to, or that began in one."""
        links: list[tuple[str, str]] = []
        ids = []
        for rev in revs:
            ids.append(rev["evidence_id"])
            if rev["source_system"] == "registry":
                links.append((rev["evidence_id"], str(rev["source_id"]).partition(":")[0]))
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for table in ("registry_attributions", "registry_decision_evidence"):
                links += self.db.execute(
                    f"SELECT DISTINCT evidence_id, object_id FROM {table} "
                    f"WHERE evidence_id IN ({marks}) AND object_id <> ''",
                    batch,
                )
        hidden = self._hidden_personal({oid for _, oid in links}, access)
        return {evidence_id for evidence_id, oid in links if oid in hidden}

    def _hidden_personal(self, object_ids: set[str], access: AccessContext | None) -> set[str]:
        """Those of ``object_ids``, earlier ids too, that are Personal and not ``access``'s.

        Reads ids only: one transcript can be linked to very many decisions.
        """
        own, params = _access.personal_sql(access)
        ordered = sorted(object_ids - {""})
        out: set[str] = set()
        for start in range(0, len(ordered), _IN_BATCH):
            batch = ordered[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for kind in ("decision", "verification_evidence"):
                private = f"SELECT id FROM {tables.table(kind)} WHERE NOT ({own})"
                out |= {
                    row[0]
                    for row in self.db.execute(
                        f"{private} AND id IN ({marks}) UNION "
                        f"SELECT old_id FROM {tables.ALIASES} WHERE old_id IN ({marks}) "
                        f"AND new_id IN ({private})",
                        [*params, *batch, *batch, *params],
                    )
                }
        return out

    def _only_of_hidden_personal(self, rev: dict, access: AccessContext | None) -> bool:
        """Whether a revision began in somebody else's Personal decision, or is about one
        and none that ``access`` reads."""
        origin = ""
        ids = {
            row[0]
            for row in self.db.execute(
                "SELECT object_id FROM registry_attributions WHERE evidence_id = ? "
                "UNION SELECT object_id FROM registry_decision_evidence WHERE evidence_id = ?",
                (rev["evidence_id"], rev["evidence_id"]),
            )
        }
        if rev["source_system"] == "registry":
            origin = str(rev["source_id"]).partition(":")[0]
            ids.add(origin)
        found = self.registry._get_many(ids - {""})
        if origin in found and not _access.personal_visible(found[origin], access):
            return True
        about = found.values()
        return any(not _access.personal_visible(obj, access) for obj in about) and not any(
            _access.visible(obj, access) for obj in about
        )

    def _revision_readable(self, rev: dict, access: AccessContext | None) -> bool:
        from mira.registry.repository_scope import record_visible

        return self._readable(rev["corpus_id"], access) and record_visible(
            {**rev, "repo": rev["repository"]}
        )

    @staticmethod
    def legacy_projection(obj: dict) -> dict:
        """What a pre-provenance row actually records, with unknowns explicit."""

        def known(value: Any, reason: str) -> dict:
            if value in (None, "", 0, 0.0):
                return {"value": None, "state": "unknown", "reason": reason}
            return {"value": value, "state": "stated", "reason": "registry row"}

        return {
            "note": "legacy row: no preserved source quote; approval is unverified "
            "unless decided_by names a person who approved it in the registry",
            "author": known(obj.get("author"), "no author recorded"),
            "author_kind": known(obj.get("author_kind"), "no author kind recorded"),
            "model": known(obj.get("model"), "no model recorded"),
            "decided_by": known(obj.get("decided_by"), "no decider recorded"),
            "source_url": known(obj.get("source_url"), "no source URL recorded"),
            "session": known(obj.get("session"), "no session recorded"),
            "quote": {"value": None, "state": "unknown", "reason": "never captured"},
            "invoking_actor": {"value": None, "state": "unknown", "reason": "never captured"},
            "approval_evidence": {
                "value": None,
                "state": "unknown",
                "reason": "legacy approval unverified; no approval evidence stored",
            },
        }

    # ── legacy classification ─────────────────────────────────────────

    def classify_legacy(self, policy: CorpusPolicy, *, apply: bool = False) -> dict:
        """Assign unclassified imported rows to the approved corpus.

        Linear work is matched by its ticket's team key against the manifest;
        comments follow their parent. Rows that match no manifest team stay
        unclassified and denied. Returns a reconciliation report; writes only
        when ``apply``.
        """
        keys = set(policy.team_keys)
        from mira.registry import tables

        rows: list[tuple[str, str, str, str]] = []
        for kind, name in tables.TABLES.items():
            # Documents carry their ticket in source_refs; only work names it in a column.
            ticket = "ticket" if "ticket" in tables.columns(kind) else "''"
            rows += [
                (name, *row)
                for row in self.db.execute(
                    f"SELECT id, {ticket}, source_id FROM {name} "
                    "WHERE source_system = 'linear' AND corpus_id = ''"
                )
            ]
        matched, unmatched = [], 0
        for name, oid, ticket, source_id in rows:
            team = (ticket or "").split("-", 1)[0]
            if team in keys:
                matched.append((name, oid, source_id))
            else:
                unmatched += 1
        comments = 0
        if apply:
            with self.db.transaction():
                for name, oid, source_id in matched:
                    self.db.execute(
                        f"UPDATE {name} SET corpus_id = ?, policy_version = ? "
                        "WHERE id = ? AND corpus_id = ''",
                        (policy.corpus_id, policy.policy_version, oid),
                    )
                    self.db.execute(
                        "UPDATE registry_anchors SET corpus_id = ? WHERE object_id = ? "
                        "AND corpus_id = ''",
                        (policy.corpus_id, oid),
                    )
                    if self.db.mysql:
                        comments += self.db.execute_rowcount(
                            "UPDATE registry_comments SET corpus_id = ? WHERE source_system = "
                            "'linear' AND parent_source_id = ? AND corpus_id = ''",
                            (policy.corpus_id, source_id),
                        )
                        continue
                    got = self.db.execute(
                        "UPDATE registry_comments SET corpus_id = ? WHERE source_system = "
                        "'linear' AND parent_source_id = ? AND corpus_id = '' RETURNING id",
                        (policy.corpus_id, source_id),
                    )
                    comments += len(got)
                ids = [m[1] for m in matched]
                for i in range(0, len(ids), 200):
                    chunk = ids[i : i + 200]
                    marks = ", ".join("?" for _ in chunk)
                    self.db.execute(
                        "UPDATE registry_relationships SET corpus_id = ? WHERE corpus_id = '' "
                        f"AND (source_id IN ({marks}) OR target_id IN ({marks}))",
                        (policy.corpus_id, *chunk, *chunk),
                    )
        return {
            "corpus_id": policy.corpus_id,
            "policy_version": policy.policy_version,
            "apply": apply,
            "linear_work_classified": len(matched),
            "linear_work_left_unclassified_and_denied": unmatched,
            "comments_classified": comments if apply else None,
        }


@datadog.command("registry.provenance")
def main(argv: list[str] | None = None) -> int:
    """``python -m mira.registry.provenance classify-legacy [--apply]``."""
    import argparse
    import sys

    from mira.registry import get_registry
    from mira.registry.access import operator_context, require_import

    parser = argparse.ArgumentParser(prog="python -m mira.registry.provenance")
    parser.add_argument("command", choices=("classify-legacy",))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    policy = require_import(operator_context())
    registry = get_registry()
    assert registry is not None
    out = ProvenanceStore(registry).classify_legacy(policy, apply=args.apply)
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
