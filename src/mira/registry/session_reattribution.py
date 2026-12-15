"""Relabel stored session records whose words an agent or the relay wrote.

An importer from before a fix stored some agent text as a person's record: a
spawned session's opening brief, or a relay directive logged ``origin: human``.
Importing the same transcript again changes nothing, because its stored text is
already there. This repair reads a session-history bundle, matches each
transcript to the revisions already stored for it, and runs the importer's
current author rule (``BundleFile.author``) on every cited quote.

A record is relabelled only when all of these hold:

- it is a person's record (``author_kind`` human, ``explicit_human``), live,
  at revision 1, so no person or reviewer has acted on it;
- every quote it cites lies in a stored revision whose text the bundle
  reproduces exactly (same sha256), inside one event;
- the current rule says no person wrote any of those quotes.

Anything else is counted and left as it is. A relabelled record gets what the
importer writes for agent text (an agent author at the ``agent_authored``
tier), a ``reattributed`` lifecycle version, and an automation author
attribution. A person can take one back with ``confirm``. The report lists each
change with its previous values. A second run changes nothing.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from mira.registry import wording
from mira.registry.access import AccessContext
from mira.registry.provenance import sha256_text
from mira.registry.session_history import (
    EMPTY_TEXT_SHA256,
    BundleFile,
    SessionHistoryImporter,
    _is_answer,
    _json_bytes,
    digest,
)

EVENT = "reattributed"
# The author rule that made the quote's author not a person, by attribution pointer.
RULES = {
    "meta.spawned": "spawn_brief",
    "event.relay_directive": "relay_directive",
    "event.origin": "relay_origin",
    "event.type": "agent_reply",
}
_PREVIOUS = ("author_kind", "author", "decided_by", "authority_tier", "basis", "model")
_CHUNK = 500


def _marks(values: list) -> str:
    return ", ".join("?" for _ in values)


class SessionReattribution:
    def __init__(self, registry: Any, *, access: AccessContext, user: str, bundle: str | Path):
        self.registry = registry
        self.importer = SessionHistoryImporter(registry, access=access, user=user, bundle=bundle)

    def run(self, *, apply: bool = False) -> dict:
        importer = self.importer
        policy = importer._policy()
        namespace = digest(_json_bytes([policy.corpus_id, importer.user]))
        files, _, _, _ = importer._load(namespace)
        counts: Counter[str] = Counter(
            transcripts_in_bundle=0,
            transcripts_unmatched=0,
            revisions_matched=0,
            records_checked=0,
            records_kept_human=0,
            records_unverified=0,
            records_reviewed_skip=0,
            reattributed=0,
        )
        rules: Counter[str] = Counter()
        changes: list[dict] = []
        for entry in files:
            if (
                entry.source_type != "transcript"
                or _is_answer(entry.source_id)
                or entry.text_sha256 == EMPTY_TEXT_SHA256
            ):
                continue
            counts["transcripts_in_bundle"] += 1
            file = BundleFile.load(importer.bundle, entry, namespace=namespace)
            stored = self._stored_prefixes(file)
            if not stored:
                counts["transcripts_unmatched"] += 1
                continue
            counts["revisions_matched"] += len(stored)
            for oid in self._person_records(stored):
                counts["records_checked"] += 1
                verdict = self._verdict(file, stored, oid)
                if verdict in ("kept_human", "unverified"):
                    counts[f"records_{verdict}"] += 1
                    continue
                change = self._relabel(oid, verdict, apply=apply)
                if change is None:
                    counts["records_reviewed_skip"] += 1
                    continue
                counts["reattributed"] += 1
                rules[verdict] += 1
                changes.append(change)
        return {
            "apply": apply,
            "counts": counts,
            "by_rule": rules,
            "AFFECTED_ROWS": len(changes),
            "changes": changes,
        }

    def _stored_prefixes(self, file: BundleFile) -> set[str]:
        """Evidence ids of the stored revisions this transcript's text starts with.

        A growing transcript is stored once per revision. Each revision's text is a
        prefix of the latest, so event offsets in it match the bundle's.
        """
        rev = file.revision
        text = rev.original_text
        # Compared in Python: MySQL's LENGTH counts bytes, not characters.
        rows = self.registry.db.execute(
            "SELECT evidence_id, content_sha256, original_text"
            " FROM registry_source_revisions WHERE source_system = ?"
            " AND source_type = 'transcript' AND source_id = ?",
            (rev.source_system, rev.source_id),
        )
        return {
            evidence_id
            for evidence_id, checksum, stored_text in rows
            if stored_text is not None
            and text.startswith(stored_text)
            and sha256_text(stored_text) == checksum
        }

    def _person_records(self, stored: set[str]) -> list[str]:
        ids = sorted(stored)
        found: set[str] = set()
        for start in range(0, len(ids), _CHUNK):
            batch = ids[start : start + _CHUNK]
            found.update(
                row[0]
                for row in self.registry.db.execute(
                    "SELECT DISTINCT d.id FROM registry_decisions d"
                    " JOIN registry_decision_evidence e ON e.object_id = d.id"
                    f" WHERE e.evidence_id IN ({_marks(batch)})"  # noqa: S608
                    " AND d.author_kind = 'human' AND d.authority_tier = 'explicit_human'",
                    batch,
                )
            )
        return sorted(found)

    def _verdict(self, file: BundleFile, stored: set[str], oid: str) -> str:
        """``kept_human``, ``unverified``, or the rule that makes every quote agent text."""
        rows = self.registry.db.execute(
            "SELECT evidence_id, evidence_role, quote, quote_start, quote_end"
            " FROM registry_decision_evidence WHERE object_id = ? ORDER BY quote_start",
            (oid,),
        )
        if not rows:
            return "unverified"
        text = file.revision.original_text
        rule = ""
        for evidence_id, role, quote, start, end in rows:
            start, end = int(start), int(end)
            span = next(
                (s for s in file.spans if s.start <= start < end <= s.end),
                None,
            )
            if evidence_id not in stored or span is None or text[start:end] != quote:
                return "unverified"
            author = file.author(span)
            if author.values.get("actor_kind") == "human":
                return "kept_human"
            found = RULES.get(author.states.get("actor_kind", {}).get("pointer", ""))
            if not found:
                return "unverified"
            if role == "statement" or not rule:
                rule = found
        return rule

    def _relabel(self, oid: str, rule: str, *, apply: bool) -> dict | None:
        registry = self.registry
        if not apply:
            return self._change(registry.get(oid), rule)
        # One transaction: ``_object_lock`` opens it, and the nested writes join it,
        # so a failure partway through leaves the record as it was.
        with registry._object_lock(oid):
            obj = registry.get(oid)
            change = self._change(obj, rule)
            if change is None:
                return None
            obj.update(
                author_kind="agent",
                author="",
                decided_by="",
                authority_tier="agent_authored",
                basis="migration",
                model="",
            )
            registry._write(obj)
            self._automation_author(oid, rule)
            registry._lifecycle_locked(obj, EVENT, None)
            wording.classify_ids(registry.db, [oid], force=True)
            change["revision"] = obj["decision_revision"]
            return change

    @staticmethod
    def _change(obj: dict, rule: str) -> dict | None:
        if (
            obj["author_kind"] != "human"
            or obj["authority_tier"] != "explicit_human"
            or obj["status"] != "recorded"
            or int(obj.get("decision_revision") or 0) > 1
        ):
            # A person or reviewer acted on it since import; leave it to them.
            return None
        return {"id": obj["id"], "rule": rule, "previous": {key: obj.get(key) for key in _PREVIOUS}}

    def _automation_author(self, oid: str, rule: str) -> None:
        pointer = next(key for key, value in RULES.items() if value == rule)
        db = self.registry.db
        for attribution_id, field_states in db.execute(
            "SELECT attribution_id, field_states FROM registry_attributions"
            " WHERE role = 'decision_author' AND actor_kind = 'human' AND object_id = ?",
            (oid,),
        ):
            try:
                states = json.loads(field_states) if field_states else {}
            except ValueError:
                states = {}
            entry = dict(states.get("actor_kind") or {})
            entry.update(state="stated", pointer=pointer, reason=f"{EVENT}: {rule}")
            states["actor_kind"] = entry
            db.execute(
                "UPDATE registry_attributions SET actor_kind = 'automation', field_states = ?"
                " WHERE attribution_id = ?",
                (json.dumps(states, sort_keys=True), attribution_id),
            )
