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

A transcript's source id names the folder it was exported from
(``<root name>-<hash of the root path>/<file>``), and a later bundle may come
from another folder. So stored revisions are found by session file under any
root of the same user and system; the text check above is the evidence.

Anything else is counted and left as it is. A person's record that cites a
stored revision of one of the bundle's sessions but cannot be verified is
listed in ``unverified`` with its reason. A relabelled record gets what the
importer writes for agent text (an agent author at the ``agent_authored``
tier), a ``reattributed`` lifecycle version, and an automation author
attribution. A person can take one back with ``confirm``. The report lists each
change with its previous values. A second run changes nothing.

The report also says why each other record was left alone: ``kept_human``
lists each checked record the current rule still gives to a person, with that
rule and the quote that decided it; ``reviewed_skip`` lists each one a person or
reviewer acted on since import; and ``not_in_bundle`` lists each person's record
whose stored session has no transcript in the bundle, so it was never checked.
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
    SYSTEMS,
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
# The author rule that kept the quote a person's, by attribution pointer.
HUMAN_RULES = {"event.origin": "human_origin", "event.owner_relayed": "owner_relayed"}
KEPT = "kept_human"
_PREVIOUS = ("author_kind", "author", "decided_by", "authority_tier", "basis", "model")
_CHUNK = 500
UNVERIFIED = "unverified:"
# How far an unverified record got in the check, by reason. A copy of the session
# that reproduces the cited revision and fails later says more than one that does not.
_REACH = {"no_evidence": 0, "revision_not_reproduced": 1, "quote_mismatch": 2, "rule_unknown": 3}


def _export_path(exported: str) -> str:
    """The path under the export root of ``<root id>/<path>``, or ``""``."""
    root, _, path = exported.partition("/")
    return path if root and path else ""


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
        sessions = self._stored_sessions(namespace)
        counts: Counter[str] = Counter(
            transcripts_in_bundle=0,
            transcripts_unmatched=0,
            revisions_matched=0,
            revisions_unreproduced=0,
            records_checked=0,
            records_kept_human=0,
            records_unverified=0,
            records_reviewed_skip=0,
            records_not_in_bundle=0,
            reattributed=0,
        )
        rules: Counter[str] = Counter()
        changes: list[dict] = []
        unverified: dict[str, str] = {}
        kept: list[dict] = []
        reviewed: list[str] = []
        # Stored sessions some transcript in the bundle was checked against.
        seen: set[tuple[str, str]] = set()
        # A record with a verdict is final for the run. An unverified one may still
        # be verified by another copy of its session later in the bundle.
        decided: set[str] = set()
        for entry in files:
            if (
                entry.source_type != "transcript"
                or _is_answer(entry.source_id)
                or entry.text_sha256 == EMPTY_TEXT_SHA256
            ):
                continue
            counts["transcripts_in_bundle"] += 1
            file = BundleFile.load(importer.bundle, entry, namespace=namespace)
            key = (entry.system, _export_path(entry.source_id))
            seen.add(key)
            candidates = sessions.get(key, [])
            stored, unreproduced = self._stored_prefixes(file, candidates)
            if not stored:
                counts["transcripts_unmatched"] += 1
            counts["revisions_matched"] += len(stored)
            counts["revisions_unreproduced"] += len(unreproduced)
            for oid in self._person_records(stored | unreproduced):
                if oid in decided:
                    continue
                verdict, where = self._verdict(file, stored, oid)
                if verdict.startswith(UNVERIFIED):
                    reason = verdict.removeprefix(UNVERIFIED)
                    # Keep the reason from the copy that got furthest in the check.
                    if _REACH[reason] > _REACH.get(unverified.get(oid, ""), -1):
                        unverified[oid] = reason
                    continue
                unverified.pop(oid, None)
                decided.add(oid)
                if verdict.startswith(KEPT):
                    kept.append({"id": oid, "rule": verdict.removeprefix(KEPT + ":"), **where})
                    continue
                change = self._relabel(oid, verdict, apply=apply)
                if change is None:
                    reviewed.append(oid)
                    continue
                counts["reattributed"] += 1
                rules[verdict] += 1
                changes.append(change)
        not_in_bundle = self._not_in_bundle(
            {key: ids for key, ids in sessions.items() if key not in seen},
            decided | set(unverified),
        )
        counts["records_kept_human"] = len(kept)
        counts["records_reviewed_skip"] = len(reviewed)
        counts["records_unverified"] = len(unverified)
        counts["records_not_in_bundle"] = len(not_in_bundle)
        counts["records_checked"] = len(decided) + len(unverified)
        return {
            "apply": apply,
            "counts": counts,
            "by_rule": rules,
            "AFFECTED_ROWS": len(changes),
            "changes": changes,
            "unverified": [{"id": oid, "reason": unverified[oid]} for oid in sorted(unverified)],
            "kept_human": sorted(kept, key=lambda row: row["id"]),
            "reviewed_skip": sorted(reviewed),
            "not_in_bundle": not_in_bundle,
        }

    def _not_in_bundle(
        self, unseen: dict[tuple[str, str], list[str]], checked: set[str]
    ) -> list[dict]:
        """Person's records citing a stored session no bundle transcript was checked against.

        A record that also cites a checked session has its verdict there and is left out.
        """
        session = {evidence_id: key for key, ids in unseen.items() for evidence_id in ids}
        found: dict[str, set[tuple[str, str]]] = {}
        for oid, evidence_id in self._person_citations(set(session)):
            if oid not in checked:
                found.setdefault(oid, set()).add(session[evidence_id])
        return [
            {
                "id": oid,
                "sessions": [{"system": system, "path": path} for system, path in sorted(keys)],
            }
            for oid, keys in sorted(found.items())
        ]

    def _stored_sessions(self, namespace: str) -> dict[tuple[str, str], list[str]]:
        """Stored transcript revision ids of this user, by system and path in the export.

        A source id is ``<namespace>/<root id>/<path>``, and the root id hashes the
        folder the bundle was exported from. The same session exported from another
        folder has another root id, so a session is matched by its path under any
        root. Structured answers are separate files and are left out.
        """
        # The namespace is a hex digest, so it holds no LIKE wildcard.
        rows = self.registry.db.execute(
            "SELECT evidence_id, source_system, source_id FROM registry_source_revisions"
            f" WHERE source_system IN ({_marks(SYSTEMS)})"  # noqa: S608
            " AND source_type = 'transcript' AND source_id LIKE ?",
            (*SYSTEMS, f"{namespace}/%"),
        )
        found: dict[tuple[str, str], list[str]] = {}
        for evidence_id, system, source_id in rows:
            prefix, _, exported = source_id.partition("/")
            if prefix != namespace or _is_answer(exported):
                continue
            path = _export_path(exported)
            if path:
                found.setdefault((system, path), []).append(evidence_id)
        return found

    def _stored_prefixes(
        self, file: BundleFile, candidates: list[str]
    ) -> tuple[set[str], set[str]]:
        """The session's stored revisions this transcript's text starts with, and the rest.

        A growing transcript is stored once per revision. Each revision's text is a
        prefix of the latest, so event offsets in it match the bundle's. A revision
        the bundle does not reproduce is returned second, so its records are reported.
        """
        text = file.revision.original_text
        matched: set[str] = set()
        rest: set[str] = set()
        for start in range(0, len(candidates), _CHUNK):
            batch = candidates[start : start + _CHUNK]
            # Compared in Python: MySQL's LENGTH counts bytes, not characters.
            for evidence_id, checksum, stored_text in self.registry.db.execute(
                "SELECT evidence_id, content_sha256, original_text"
                f" FROM registry_source_revisions WHERE evidence_id IN ({_marks(batch)})",  # noqa: S608
                batch,
            ):
                if (
                    stored_text is not None
                    and text.startswith(stored_text)
                    and sha256_text(stored_text) == checksum
                ):
                    matched.add(evidence_id)
                else:
                    rest.add(evidence_id)
        return matched, rest

    def _person_records(self, stored: set[str]) -> list[str]:
        return sorted({oid for oid, _ in self._person_citations(stored)})

    def _person_citations(self, evidence: set[str]) -> set[tuple[str, str]]:
        """``(record id, evidence id)`` for each person's record citing these revisions."""
        ids = sorted(evidence)
        found: set[tuple[str, str]] = set()
        for start in range(0, len(ids), _CHUNK):
            batch = ids[start : start + _CHUNK]
            found.update(
                (row[0], row[1])
                for row in self.registry.db.execute(
                    "SELECT DISTINCT d.id, e.evidence_id FROM registry_decisions d"
                    " JOIN registry_decision_evidence e ON e.object_id = d.id"
                    f" WHERE e.evidence_id IN ({_marks(batch)})"  # noqa: S608
                    " AND d.author_kind = 'human' AND d.authority_tier = 'explicit_human'",
                    batch,
                )
            )
        return found

    def _verdict(self, file: BundleFile, stored: set[str], oid: str) -> tuple[str, dict]:
        """The verdict and, for a kept record, the quote that kept it.

        The verdict is ``kept_human:<rule>``, ``unverified:<reason>``, or the rule
        that makes every quote agent text.
        """
        rows = self.registry.db.execute(
            "SELECT evidence_id, evidence_role, quote, quote_start, quote_end"
            " FROM registry_decision_evidence WHERE object_id = ? ORDER BY quote_start",
            (oid,),
        )
        if not rows:
            return UNVERIFIED + "no_evidence", {}
        text = file.revision.original_text
        rule = ""
        for evidence_id, role, quote, start, end in rows:
            start, end = int(start), int(end)
            span = next(
                (s for s in file.spans if s.start <= start < end <= s.end),
                None,
            )
            if evidence_id not in stored:
                return UNVERIFIED + "revision_not_reproduced", {}
            if span is None or text[start:end] != quote:
                return UNVERIFIED + "quote_mismatch", {}
            author = file.author(span, start, end)
            pointer = author.states.get("actor_kind", {}).get("pointer", "")
            if author.values.get("actor_kind") == "human":
                kept = HUMAN_RULES.get(pointer, pointer or "unknown")
                return f"{KEPT}:{kept}", {"evidence_id": evidence_id, "quote_start": start}
            found = RULES.get(pointer)
            if not found:
                return UNVERIFIED + "rule_unknown", {}
            if role == "statement" or not rule:
                rule = found
        return rule, {}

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
