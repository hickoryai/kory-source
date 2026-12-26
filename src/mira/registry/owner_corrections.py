"""Owner corrections: a later owner statement retires the earlier record it contradicts.

The pass runs in the import job, never in the serving process. It pages the
corpus's imported Linear, GitHub and session records by id, so memory holds one
page and one chunk of one record's candidates at a time. Every candidate is
judged; nothing is capped. Each record whose verified source
identity is one of the owner's configured identities is judged against earlier
records by the existing contradiction judge (:mod:`mira.registry.conflicts`),
through the classifier worker transport of an admitted import run.

When the judge finds that the owner's later record reverses an earlier one:

- an earlier record of the owner, or an agent-written record, is superseded
  now, with no click;
- an earlier record a teammate wrote gets an open ``conflicts_with`` finding
  that a person answers. It is never retired by the pass.

Agent-marked text, and text from an unknown or unverified account, is never an
owner record, so it never supersedes anything. Identity comes only from the ids
in the corpus policy's ``owner_corrections.identities``, never from a name.

``mode: preview`` judges and records what the pass would do and changes no
record. ``mode: apply`` also acts. Every judged pair is kept in
``registry_owner_corrections``; nothing is deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mira.registry.access import (
    SHARED_SQL,
    AccessContext,
    AccessDenied,
    CorpusPolicy,
    is_personal,
    require_import,
)
from mira.registry.conflicts import Judge, public_judge, seat_judge
from mira.registry.import_work import (
    CORRECTION_EXTRACTOR,
    CORRECTION_SYSTEM,
    ImportWorkStore,
    correction_stream,
)
from mira.registry.imports import ImportRuns
from mira.registry.model import CLAIM_KINDS, LIVE_STATUSES, Actor, RegistryError
from mira.tracing import datadog

__all__ = ["OwnerCorrections", "OwnerIdentity", "preview_counts", "relation_counts"]

logger = logging.getLogger(__name__)

IMPORTER = "owner_corrections"
IMPORTER_VERSION = "1"
ACTOR = Actor("agent", "owner-corrections", f"{IMPORTER}/{IMPORTER_VERSION}")
SESSION_SOURCES = ("kory_code_session", "agent_memory", "offbox_session")
SOURCES = ("linear", "github", *SESSION_SOURCES)
PAGE_SIZE = 200
# Only a reversal with this much confidence acts. Narrows and widens, and
# low-confidence reversals, are recorded for the preview and change nothing.
SUPERSEDE_RELATIONS = ("reverses",)
MIN_CONFIDENCE = 0.8
# A judge call that does not answer within this many seconds leaves the pair unjudged.
JUDGE_TIMEOUT_SECONDS = 300


def _stored_time(obj: dict) -> float | None:
    """When a registry-native record was stated; ``None`` for an imported one.

    A record stated in the registry itself (no ``source_system``) was said when
    it was stored. An imported record's store time is only when it was backfilled,
    so it says nothing about when the source said it.
    """
    if obj.get("source_system"):
        return None
    return float(obj.get("created_at") or 0) or None


class OwnerIdentity:
    """Answers whose verified source identity a record carries, from ids only."""

    def __init__(self, registry: Any, policy: CorpusPolicy):
        self.db = registry.db
        self.owner = policy.owner_identities
        self.sessions = tuple(
            key.removeprefix("session:") for key in self.owner if key.startswith("session:")
        )
        self.accounts = tuple(key for key in self.owner if not key.startswith("session:"))

    def is_owner(self, obj: dict) -> bool:
        """True only for a person's text from one of the owner's verified identities.

        An agent author (markers or a bot account) is never the owner, whatever
        account posted it. An account without a stated id is unverified.
        """
        if obj.get("author_kind") != "human" or obj["kind"] not in CLAIM_KINDS:
            return False
        evidence = [
            r[0]
            for r in self.db.execute(
                "SELECT evidence_id FROM registry_decision_evidence "
                "WHERE object_id = ? AND evidence_role = 'statement'",
                (obj["id"],),
            )
        ]
        if not evidence:
            return False
        marks = ", ".join("?" for _ in evidence)
        # Every statement must come from an owner identity: one quote with no
        # owner stream or account, or any other one, fails the whole record.
        covered: set[str] = set()
        if obj.get("source_system") in SESSION_SOURCES:
            if not self.sessions:
                return False
            streams = tuple(f"session:{s}" for s in self.sessions)
            rows = self.db.execute(
                "SELECT s.evidence_id, r.stream FROM registry_source_revisions s "
                "JOIN registry_import_runs r ON r.run_id = s.import_run_id "
                f"WHERE s.evidence_id IN ({marks}) AND r.source_system = 'session_history'",
                tuple(evidence),
            )
            for evidence_id, stream in rows:
                if stream not in streams:
                    return False
                covered.add(evidence_id)
            return covered == set(evidence)
        if not self.accounts:
            return False
        rows = self.db.execute(
            "SELECT evidence_id, normalized_identity, actor_kind, field_states "
            "FROM registry_attributions "
            f"WHERE evidence_id IN ({marks}) AND role = 'source_account'",
            tuple(evidence),
        )
        for evidence_id, identity, kind, states in rows:
            try:
                state = json.loads(states or "{}").get("normalized_identity", {}).get("state")
            except (ValueError, AttributeError):
                return False
            if identity not in self.accounts or kind != "human" or state != "stated":
                return False
            covered.add(evidence_id)
        return covered == set(evidence)


class OwnerCorrections:
    """One streaming pass over a corpus's imported records."""

    def __init__(
        self,
        registry: Any,
        *,
        access: AccessContext,
        judge: Judge | None = None,
        model: str = "",
        page_size: int = PAGE_SIZE,
    ):
        self.registry = registry
        self.db = registry.db
        self.access = access
        self.runs = ImportRuns(registry)
        self._judge = judge
        self.model = model or _model()
        self.page_size = page_size

    # ── reading ───────────────────────────────────────────────────────

    def _pages(self, corpus_id: str, after: dict[str, str]) -> Iterator[tuple[str, list[str]]]:
        """``(source, ids)`` one bounded page at a time, by id within each source."""
        for source in SOURCES:
            last = after.get(source, "")
            while True:
                rows = self.db.execute(
                    "SELECT id FROM registry_decisions WHERE corpus_id = ? AND source_system = ? "
                    # A review worker's seat judges these, on another person's computer.
                    # ``_still_shared`` tests it again when the text is handed over.
                    f"AND {SHARED_SQL} "
                    "AND id > ? ORDER BY id LIMIT ?",
                    (corpus_id, source, last, self.page_size),
                )
                if not rows:
                    break
                ids = [r[0] for r in rows]
                last = ids[-1]
                yield source, ids
                if len(ids) < self.page_size:
                    break

    def _judged(self, new: dict, olds: list[dict], mode: str) -> set[tuple[str, int]]:
        """``(old_id, old_revision)`` already judged against ``new``: one query per batch."""
        marks = ", ".join("?" for _ in olds)
        return {
            (old_id, int(revision))
            for old_id, revision in self.db.execute(
                "SELECT old_id, old_revision FROM registry_owner_corrections "
                f"WHERE new_id = ? AND new_revision = ? AND mode = ? AND old_id IN ({marks})",
                (new["id"], new["decision_revision"], mode, *(o["id"] for o in olds)),
            )
        }

    def pair_batches(
        self, new: dict, mode: str, counts: Counter[str] | None = None
    ) -> Iterator[list[dict]]:
        """Every earlier live record to judge ``new`` against, not yet judged at these revisions.

        Nothing is capped: each candidate chunk is filtered with one said-at
        query and one judged-pair query, whatever its size. A pair whose order
        is unknown (an imported record with no source time) is never judged:
        it is counted in ``counts['pairs_undated']`` and changes nothing.
        """
        counts = counts if counts is not None else Counter()
        said = self.said_at(new)
        for chunk in self.registry.live_candidate_chunks(new):
            if said is None:
                counts["pairs_undated"] += len(chunk)
                continue
            times = self._said_at_many(chunk)
            judged = self._judged(new, chunk, mode)
            batch = []
            for old in chunk:
                at = times[old["id"]]
                if at is None:
                    counts["pairs_undated"] += 1
                elif at < said and (old["id"], int(old["decision_revision"])) not in judged:
                    batch.append(old)
            if batch:
                yield batch

    def said_at(self, obj: dict) -> float | None:
        """When the source said it, never when a person later approved it."""
        return self._said_at_many([obj])[obj["id"]]

    def _said_at_many(self, objs: list[dict]) -> dict[str, float | None]:
        """Source time of each record's statements, in one query.

        Every source, sessions included, stores the time the text was said on
        its source revision. ``decided_at`` is never read: approving a record
        later moves it. A record stated in the registry itself takes the time it
        was stored. An imported record with no source time is ``None``: its
        order is unknown, so it is never used to decide which came first.
        """
        marks = ", ".join("?" for _ in objs)
        said = {
            object_id: float(at)
            for object_id, at in self.db.execute(
                "SELECT e.object_id, MIN(s.source_created_at) FROM registry_decision_evidence e "
                "JOIN registry_source_revisions s ON s.evidence_id = e.evidence_id "
                f"WHERE e.object_id IN ({marks}) AND e.evidence_role = 'statement' "
                "AND s.source_created_at > 0 GROUP BY e.object_id",
                tuple(o["id"] for o in objs),
            )
            if at
        }
        return {o["id"]: said.get(o["id"]) or _stored_time(o) for o in objs}

    # ── deciding ──────────────────────────────────────────────────────

    @staticmethod
    def outcome(verdict: dict, old_is_owner: bool, old: dict) -> tuple[str, str]:
        """What a verdict does to the earlier record: ``(outcome, reason)``.

        Option A: a later owner correction retires only the owner's own earlier
        records and records stored as an agent's (author_kind agent). A
        teammate's record, and one whose author is empty or unknown, gets a
        conflict link a person reviews. An agent_authored tier alone proves
        nothing: classify() gives it to an unknown author too.
        """
        if verdict["relation"] == "none":
            return "none", "compatible"
        if verdict["relation"] not in SUPERSEDE_RELATIONS or verdict["confidence"] < MIN_CONFIDENCE:
            return "below_threshold", f"{verdict['relation']} at {verdict['confidence']:.2f}"
        if old_is_owner:
            return "superseded", "owner's own earlier record"
        if old.get("author_kind") == "agent":
            return "superseded", "agent record"
        if old.get("author_kind") != "human":
            # Not known to be an agent: a person reviews it, like a teammate.
            return "conflict", "unknown author; a person reviews it"
        return "conflict", "another person's record; a person reviews it"

    def _record(
        self, run_id: str, mode: str, new: dict, old: dict, verdict: dict, outcome: str, reason: str
    ) -> None:
        self.db.execute(
            "INSERT INTO registry_owner_corrections (id, corpus_id, run_id, mode, new_id, "
            "new_revision, old_id, old_revision, relation, new_clause, existing_clause, "
            "confidence, outcome, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (new_id, old_id, new_revision, old_revision, mode) DO NOTHING",
            (
                "oc_" + uuid.uuid4().hex,
                new["corpus_id"],
                run_id,
                mode,
                new["id"],
                new["decision_revision"],
                old["id"],
                old["decision_revision"],
                verdict["relation"],
                verdict["new_clause"],
                verdict["existing_clause"],
                float(verdict["confidence"]),
                outcome,
                reason,
                self.registry.clock(),
            ),
        )

    def _act(
        self, new: dict, old: dict, verdict: dict, outcome: str, identity: OwnerIdentity
    ) -> str:
        """Apply mode only. Returns the outcome that actually happened.

        ``changed`` means a record moved to another revision or author while the
        judge ran: nothing is written or recorded, so the next run judges it again.
        Both writes lock and re-read both records first.
        """

        def still(fresh_new: dict, fresh_old: dict) -> bool:
            # Re-decide on the locked rows: the author may have changed meanwhile.
            shared = not is_personal(fresh_new) and not is_personal(fresh_old)
            return (shared and identity.is_owner(fresh_new)) and (
                self.outcome(verdict, identity.is_owner(fresh_old), fresh_old)[0] == outcome
            )

        if outcome == "superseded":
            try:
                return self.registry.owner_supersede(
                    new["id"],
                    old["id"],
                    ACTOR,
                    reason="owner correction",
                    new_revision=new["decision_revision"],
                    old_revision=old["decision_revision"],
                    still=still,
                )
            except RegistryError as exc:  # a cycle, or a corpus mismatch
                logger.warning("owner correction %s -> %s refused: %s", new["id"], old["id"], exc)
                return "refused"
        if outcome == "conflict":
            try:
                # A person already answered this link: "answered", never reopened.
                return self.registry.owner_conflict(
                    new["id"],
                    old["id"],
                    ACTOR,
                    new_revision=new["decision_revision"],
                    old_revision=old["decision_revision"],
                    still=still,
                    relation=verdict["relation"],
                    new_clause=verdict["new_clause"],
                    existing_clause=verdict["existing_clause"],
                )
            except RegistryError as exc:  # a cycle, or a corpus mismatch
                logger.warning("owner conflict %s -> %s refused: %s", new["id"], old["id"], exc)
                return "refused"
        return outcome

    # ── running ───────────────────────────────────────────────────────

    @staticmethod
    def _to_judge(new: dict, identity: OwnerIdentity) -> bool:
        live = new["status"] in LIVE_STATUSES and not is_personal(new)
        return live and identity.is_owner(new)

    def _became_personal(self, new: dict, old: dict) -> bool:
        return any(is_personal(self.registry.get(obj["id"])) for obj in (new, old))

    @contextmanager
    def _still_shared(self, new: dict, old: dict) -> Iterator[None]:
        """Hold both decisions' scope while their text goes to another person's worker."""
        with self.registry._object_locks((new["id"], old["id"])):
            if self._became_personal(new, old):
                raise AccessDenied("a decision of this pair became personal")
            yield

    def _transport_judge(self, run: dict) -> Judge:
        """The existing judge on a worker-answered seat of this admitted run."""
        from mira.config import load_config
        from mira.llm.kory import KoryProvider

        config = load_config().llm.model_copy(
            update={
                "model": self.model,
                "provider": "kory",
                "kory_timeout_seconds": JUDGE_TIMEOUT_SECONDS,
                "kory_max_retries": 0,
            }
        )

        async def _judge(new: dict, existing: dict) -> dict:
            end = time.monotonic() + JUDGE_TIMEOUT_SECONDS
            provider = KoryProvider(
                config,
                transport=ImportWorkStore(self.registry).transport(
                    run["run_id"],
                    run["corpus_id"],
                    lambda: end,
                    lambda: self._still_shared(new, existing),
                ),
                relay=False,
            )
            return await seat_judge(provider)(new, existing)

        # An import worker answers this seat: its prompt leaves the service.
        return public_judge(_judge, self.registry.db)

    def estimate(self) -> dict:
        """Dry run: owner records and unjudged pairs. No judge call, no write."""
        policy = require_import(self.access)
        identity = OwnerIdentity(self.registry, policy)
        counts: Counter[str] = Counter()
        for _, ids in self._pages(policy.corpus_id, {}):
            for oid in ids:
                new = self.registry.get(oid)
                if not self._to_judge(new, identity):
                    continue
                counts["owner_records"] += 1
                counts["pairs_to_judge"] += sum(
                    len(batch) for batch in self.pair_batches(new, _mode(policy), counts)
                )
        return {"apply": False, "mode": policy.owner_corrections, **counts}

    def run(self, *, apply: bool = False) -> dict:
        policy = require_import(self.access)
        mode = _mode(policy)
        if mode == "off":
            return {"apply": apply, "mode": "off", "skipped": "owner_corrections is off"}
        if not apply:
            return self.estimate()
        run = self.runs.start(
            self.access,
            source_system=CORRECTION_SYSTEM,
            stream=correction_stream(policy.corpus_id),
            importer=IMPORTER,
            importer_version=IMPORTER_VERSION,
            # A run resumes only under the same worker admission: the same
            # manifest (policy version included), operator and judge model.
            scope={
                "mode": mode,
                "identities": sorted(policy.owner_identities),
                "manifest_sha256": policy.manifest_sha256,
                "operator": self.access.principal,
                "model": self.model,
            },
            extractor=CORRECTION_EXTRACTOR,
            extractor_version=IMPORTER_VERSION,
            extractor_model=self.model,
        )
        judge = self._judge or self._transport_judge(run)
        identity = OwnerIdentity(self.registry, policy)
        after = dict((run.get("checkpoint") or {}).get("after") or {})
        errors: list[str] = []
        # Pairs left unrecorded on purpose (a record changed while it was judged).
        retry: list[str] = []
        try:
            for source, ids in self._pages(policy.corpus_id, after):
                owners = sum(
                    self._one(run, mode, oid, identity, judge, errors, retry) for oid in ids
                )
                if not errors and not retry:
                    # A page with a failed or changed pair, and every page after it,
                    # keeps the checkpoint where it was, so a later exception cannot
                    # skip that unrecorded pair: the next run resumes before it.
                    after[source] = ids[-1]
                    run["next_checkpoint"] = {"after": dict(after)}
                with self.runs.page(run, self.access) as counts:
                    counts["owner_records"] += owners
        except Exception as exc:
            # Resumable: the next run starts after the last finished page.
            self.runs.finish(run, complete=False, errors=[*errors, str(exc)])
            raise
        # Every page was read. A run left incomplete by judge failures must
        # rescan from the start, so the failed pairs (and records whose random
        # ids sort below the last page) are judged next time. Judged pairs are
        # skipped by _judged, so a rescan only retries what failed.
        run["next_checkpoint"] = None
        with self.runs.page(run, self.access):
            pass
        final = self.runs.finish(run, complete=True, errors=errors)
        return {
            "apply": True,
            "mode": mode,
            "run_id": final["run_id"],
            "status": final["status"],
            "coverage": final["coverage"],
        }

    def _one(
        self,
        run: dict,
        mode: str,
        oid: str,
        identity: OwnerIdentity,
        judge: Judge,
        errors: list[str],
        retry: list[str],
    ) -> bool:
        """Judge one record if it is a live owner record. Returns whether it was."""
        new = self.registry.get(oid)
        if not self._to_judge(new, identity):
            return False
        skipped: Counter[str] = Counter()
        for pairs in self.pair_batches(new, mode, skipped):
            # Judge outside any transaction: the worker writes its answer meanwhile.
            verdicts = _run(_judge_all(judge, new, pairs))
            with self.runs.page(run, self.access) as counts:
                # The judge may have taken minutes. Act only under the policy the
                # run was started with: a new mode or identity list stops the run
                # here, before anything in this batch is written.
                current = require_import(self.access)
                if _mode(current) != mode or current.owner_identities != identity.owner:
                    raise AccessDenied("owner_corrections changed; start a new run")
                for old, verdict in zip(pairs, verdicts, strict=True):
                    if self._became_personal(new, old):
                        # Not sent, or its verdict is dropped. The next run leaves it out.
                        counts["pairs_changed"] += 1
                        retry.append(f"{new['id']} vs {old['id']}")
                        continue
                    if isinstance(verdict, Exception):
                        counts["judge_failures"] += 1
                        errors.append(f"judge failed on {new['id']} vs {old['id']}: {verdict}")
                        continue
                    outcome, reason = self.outcome(verdict, identity.is_owner(old), old)
                    if mode == "apply":
                        outcome = self._act(new, old, verdict, outcome, identity)
                    if outcome == "changed":
                        retry.append(f"{new['id']} vs {old['id']}")
                    else:
                        self._record(run["run_id"], mode, new, old, verdict, outcome, reason)
                    counts[f"pairs_{outcome}"] += 1
        if skipped:
            with self.runs.page(run, self.access) as counts:
                counts.update(skipped)
        return True


async def _judge_all(judge: Judge, new: dict, pairs: list[dict]) -> list[Any]:
    return await asyncio.gather(*(judge(new, old) for old in pairs), return_exceptions=True)


def _run(coro):
    from mira.registry.decision_llm import _run as run_sync

    return run_sync(coro)


def _mode(policy: CorpusPolicy) -> str:
    return policy.owner_corrections


def _model() -> str:
    from mira.config import load_config

    config = load_config().llm
    return (
        os.environ.get("REGISTRY_CORRECTION_MODEL")
        or os.environ.get("REGISTRY_EXTRACTION_MODEL")
        or config.indexing_model
        or config.model
    )


def preview_counts(registry: Any, corpus_id: str) -> dict:
    """Outcome counts per mode for one corpus, for the preview report."""
    rows = registry.db.execute(
        "SELECT mode, outcome, COUNT(*) FROM registry_owner_corrections WHERE corpus_id = ? "
        "GROUP BY mode, outcome",
        (corpus_id,),
    )
    out: dict[str, dict[str, int]] = {}
    for mode, outcome, n in rows:
        out.setdefault(mode, {})[outcome] = int(n)
    return out


def relation_counts(registry: Any, corpus_id: str) -> dict:
    """Judged pairs per mode by relation and by whether the reversal threshold was met.

    Narrows and widens are counted apart so the owner can decide, from the
    preview, whether they should act before apply mode is turned on.
    """
    rows = registry.db.execute(
        "SELECT mode, relation, CASE WHEN confidence >= ? THEN 1 ELSE 0 END, COUNT(*) "
        "FROM registry_owner_corrections WHERE corpus_id = ? GROUP BY 1, 2, 3",
        (MIN_CONFIDENCE, corpus_id),
    )
    out: dict[str, dict[str, int]] = {}
    for mode, relation, confident, n in rows:
        key = (
            relation
            if relation == "none"
            else f"{relation}_{'at' if confident else 'below'}_{MIN_CONFIDENCE:g}"
        )
        bucket = out.setdefault(mode, {})
        bucket[key] = bucket.get(key, 0) + int(n)
    return out


@datadog.command("registry.owner_corrections")
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.owner_corrections")
    parser.add_argument("command", choices=("run", "report"))
    parser.add_argument("--apply", action="store_true", help="judge and write (per policy mode)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    from mira.registry import get_registry
    from mira.registry.access import operator_context

    access = operator_context()
    registry = get_registry()
    assert registry is not None
    if args.command == "report":
        policy = require_import(access)
        out: dict = {
            "corpus_id": policy.corpus_id,
            "counts": preview_counts(registry, policy.corpus_id),
            "relations": relation_counts(registry, policy.corpus_id),
        }
    else:
        out = OwnerCorrections(registry, access=access).run(apply=args.apply)
    json.dump(out, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    # An incomplete run (a judge call failed) fails the invoking job.
    return 1 if out.get("status") == "incomplete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
