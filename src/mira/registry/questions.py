"""Cited, read-only answers to source-history questions.

The central question: "Does PR #X override any prior decisions?"

1. Freeze the PR: base, head, merge base, title and body, changed files with
   renames and deletions, through the GET-only ``SnapshotReader``. A head that
   moved since the caller looked (``expected_head_sha``) is reported, not
   silently re-read.
2. Collect decisions anchored on any old or new path the PR touches (live
   anchors and historical anchor evidence), decisions stated in the PR's own
   imported revisions, and decisions recorded on tickets the PR links
   (unanchored: they are labeled so, never as a code match).
3. Walk every decision relationship with ``history_graph.walk``.
4. Judge each prior decision separately:
   ``confirmed_supersession`` (an active supersedes/corrects edge a person
   stands behind: a person's recorded action or words cited on the edge, or a
   newer record that is a person's), ``agent_supersession`` (an agent's record
   replaced a record that is not a person's), ``conflict``, ``compatible``,
   ``no_supported_override_found``, or ``insufficient_evidence``. "The PR
   changes code contrary to D" is a conflict; an agent never overrides a
   person's decision.
5. Cite the PR revision and each decision's original URL, exact quote,
   evidence revision, and every attribution role with original and normalized
   labels and unknown flags. Importer and extractor are a separate section.
6. The narrative is deterministic over the structured findings. Every
   sentence lists evidence ids, and the renderer refuses an id that is not in
   the citations.

Every stage after the snapshot is synchronous database work. It runs on its
own small thread pool, never on the HTTP event loop, so a question about a
large PR cannot stall every other call. A question has a total budget
(``QUESTION_SECONDS``). Past it, the answer is ``insufficient_evidence`` and
names the stage it stopped at. At most ``MAX_START_DECISIONS`` prior decisions
are judged; a larger set is named in ``limits``, so no verdict claims more than
was examined.

Nothing here imports, approves, supersedes, re-anchors, reviews, or writes to
GitHub or Linear. Callers need complete-corpus access; without it the answer
is the same uniform denial for every PR.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from threading import BoundedSemaphore
from typing import Any

from mira.registry import access as _access
from mira.registry import call_timing
from mira.registry.access import AccessContext, AccessDenied
from mira.registry.answer_copy import SharedRow, json_sizes
from mira.registry.db import DecisionSearchTimeout
from mira.registry.history_graph import walk
from mira.registry.imports import ImportRuns
from mira.registry.model import CLAIM_KINDS, LIVE_STATUSES, NotFound, RegistryError
from mira.registry.provenance import ProvenanceStore
from mira.registry.service import is_person_record
from mira.tracing.datadog import span

VERDICTS = (
    "confirmed_supersession",
    "agent_supersession",
    "conflict",
    "compatible",
    "no_supported_override_found",
    "insufficient_evidence",
)
_RANK = {v: i for i, v in enumerate(VERDICTS)}
_UNCERTAIN_ANCHORS = ("pending", "ambiguous", "dangling", "unsupported")
# Relationship states that are audit history only: never a current verdict.
# ``kept_both``: a person confirmed the narrower or wider decision, and both apply.
_INACTIVE_LINKS = (
    "rejected",
    "withdrawn",
    "kept_existing",
    "superseded_existing",
    "kept_both",
)
_RELATIONSHIP_VERDICTS = (
    "confirmed_supersession",
    "agent_supersession",
    "conflict",
    "compatible",
)
_PR_REF = re.compile(
    r"(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?\s*(?:#|pr\s*#?|pull\s*(?:request)?\s*#?)"
    r"\s*(?P<num>\d+)",
    re.I,
)
_OVERRIDE_Q = re.compile(r"\b(overrid|supersed|replac|revers|contradict|conflict|break)", re.I)
_HISTORY_Q = re.compile(r"\b(history|why|decid|decision|explain|reason|rationale)", re.I)
_TICKET = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")

SnapshotSource = Callable[[str, int], Awaitable[dict]]

logger = logging.getLogger(__name__)

# The gateway gives up on a call after 30 s; an answer must arrive before that.
QUESTION_SECONDS = 25.0
# Prior decisions judged per PR. ``history_graph.walk`` keeps 200 nodes as well.
MAX_START_DECISIONS = 200
# Questions get neither the decision read workers nor their database connections.
_QUESTION_CONCURRENCY = 2
_question_executor = ThreadPoolExecutor(
    max_workers=_QUESTION_CONCURRENCY, thread_name_prefix="question"
)
_question_slots = BoundedSemaphore(_QUESTION_CONCURRENCY)


class QuestionTimeout(Exception):
    """A question ran past its budget. ``stage`` names where it stopped."""

    def __init__(self, stage: str) -> None:
        super().__init__(stage)
        self.stage = stage


class _Budget:
    """A question's deadline, and for the log the time of each stage and the answer's size."""

    def __init__(self, seconds: float, running: str = "") -> None:
        self.started = time.monotonic()
        self.deadline = self.started + seconds
        self.stage = "snapshot"
        self.stages: dict[str, float] = {}
        self.answer_bytes: int | None = None
        self._mark = self.started
        self._running = running

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def check(self, stage: str) -> None:
        if stage != self._running:
            self._leave()
            self._running = stage
        self.stage = stage
        self.expire()

    def expire(self) -> None:
        """Raise once the deadline has passed. Starts and ends no stage."""
        if time.monotonic() > self.deadline:
            raise QuestionTimeout(self.stage)

    def _leave(self) -> None:
        """Count the time since the last stage ended for the one that ran."""
        now = time.monotonic()
        if self._running:
            self.stages[self._running] = self.stages.get(self._running, 0.0) + now - self._mark
        self._mark, self._running = now, ""

    def done(self, stage: str) -> None:
        self.stage = self._running = stage
        self._leave()
        self.expire()

    def summary(self) -> str:
        now = time.monotonic()
        running, mark = self._running, self._mark
        parts = [f"{k} {v:.2f}s" for k, v in self.stages.copy().items()]
        if running:
            parts.append(f"{running} {now - mark:.2f}s unfinished")
        size = "unknown" if self.answer_bytes is None else f"{self.answer_bytes} bytes"
        return f"{now - self.started:.2f}s ({', '.join(parts)}; answer {size})"


class CitationError(RegistryError):
    """A narrative sentence cited evidence that is not in the answer."""


def changed_files(diff_text: str, changed_paths: Iterable[str]) -> list[dict]:
    """GitHub-style ``filename`` / ``status`` / ``previous_filename`` from a frozen diff."""
    out: dict[str, dict] = {p: {"filename": p, "status": "modified"} for p in changed_paths}
    current: dict | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git a/"):
            rest = line[len("diff --git a/") :]
            old, _, new = rest.partition(" b/")
            current = out.setdefault(new, {"filename": new, "status": "modified"})
            if old != new:
                current.update(status="renamed", previous_filename=old)
        elif current is not None and line.startswith("new file mode"):
            current["status"] = "added"
        elif current is not None and line.startswith("deleted file mode"):
            current["status"] = "removed"
    return list(out.values())


async def default_snapshot(repo: str, number: int) -> dict:
    """Freeze a PR through the review API's GET-only reader."""
    from mira.review_api.service import current

    service = current()
    if service is None or service.reader_factory is None:
        raise RegistryError("no GitHub reader is configured for PR snapshots")
    owner, name = repo.split("/", 1)
    reader = await service.reader_factory(owner, name)
    meta = await reader.get_pull(number)
    snap = await reader.freeze(meta)
    return {
        "repo": repo,
        "number": meta.number,
        "url": meta.url,
        "title": meta.title,
        "body": meta.description,
        "state": meta.state,
        "author": meta.author,
        "base_sha": meta.base_sha,
        "head_sha": meta.head_sha,
        "merge_base_sha": snap.merge_base_sha,
        "files": changed_files(snap.diff_text, snap.changed_paths),
        "unavailable_paths": list(snap.unavailable_paths),
    }


class QuestionService:
    def __init__(
        self,
        registry: Any,
        *,
        snapshot: SnapshotSource | None = None,
        present_answer: Callable[[Any, dict], dict] | None = None,
    ) -> None:
        self.registry = registry
        self.store = ProvenanceStore(registry)
        self.snapshot = snapshot or default_snapshot
        self.present_answer = present_answer

    async def _off_loop(self, budget: _Budget, answer: Callable[[QuestionService], dict]) -> dict:
        budget.check("worker admission")
        if not _question_slots.acquire(blocking=False):
            call_timing.refused_busy()
            raise QuestionTimeout("worker admission (all question workers are busy)")

        def work() -> dict:
            with ExitStack() as stack:
                with span("mira.registry.question_stage", resource="database_connection"):
                    budget.check("database connection")
                    reader = stack.enter_context(
                        self.registry.decision_search_reader(budget.deadline, pooled=False)
                    )
                result = answer(QuestionService(reader))
                if self.present_answer is not None:
                    with span("mira.registry.question_stage", resource="presentation"):
                        budget.check("presentation")
                        budget.answer_bytes = json_sizes(result, budget.expire)[0]
                        budget.expire()
                        result = self.present_answer(reader, result)
                        budget.done("presentation")
                return result

        try:
            future = _question_executor.submit(copy_context().run, work)
        except BaseException:
            _question_slots.release()
            raise
        # A timed-out caller cannot stop a running thread. Keep its slot until
        # the worker exits so retries never build an executor queue.
        future.add_done_callback(lambda _: _question_slots.release())
        pending = asyncio.wrap_future(future)

        def log_late_failure(done: Future[dict]) -> None:
            if not done.cancelled() and (error := done.exception()) is not None:
                logger.warning("Source question worker failed after the wait ended", exc_info=error)

        try:
            async with asyncio.timeout(budget.remaining()):
                result = await pending
            budget.expire()
            return result
        except (TimeoutError, DecisionSearchTimeout) as exc:
            raise QuestionTimeout(budget.stage) from exc
        finally:
            if pending.cancelled():
                future.add_done_callback(log_late_failure)

    # ── entry points ──────────────────────────────────────────────────

    @staticmethod
    def resolve(
        question: str, repo: str | None, pr_number: int | None
    ) -> tuple[str | None, int | None]:
        """The repository and pull request a question is about, also from its own words."""
        ref = _PR_REF.search(question)
        if pr_number is None and ref:
            return repo or ref["repo"], int(ref["num"])
        return repo, pr_number

    @staticmethod
    def reads_history(
        question: str, repo: str | None, pr_number: int | None, paths: Any, symbols: Any
    ) -> bool:
        """Whether ``ask`` answers a resolved question from these paths' or symbols' history."""
        if not repo or not (paths or symbols):
            return False
        return pr_number is None or _OVERRIDE_Q.search(question) is None

    async def ask(
        self,
        question: str,
        access: AccessContext | None,
        *,
        repo: str | None = None,
        pr_number: int | None = None,
        paths: list[str] | None = None,
        symbols: list[str] | None = None,
        as_of_commit: str | None = None,
    ) -> dict:
        self._require(access)
        question = (question or "").strip()
        repo, pr_number = self.resolve(question, repo, pr_number)
        if pr_number is not None and (_OVERRIDE_Q.search(question) or not (paths or symbols)):
            if not repo:
                return self._needs("repo (owner/name) for that pull request")
            out = await self.explain_pr_decisions(repo, int(pr_number), access)
            out["question"] = question
            return out
        if repo and self.reads_history(question, repo, pr_number, paths, symbols):
            budget = _Budget(QUESTION_SECONDS)
            try:
                return await self._off_loop(
                    budget,
                    lambda service: service.decision_history(
                        repo,
                        paths or [],
                        symbols or [],
                        access,
                        question=question,
                        as_of_commit=as_of_commit,
                        budget=budget,
                    ),
                )
            except QuestionTimeout as exc:
                logger.warning("Source question timed out: %s at %s", budget.summary(), exc.stage)
                return self._history_timeout(repo, paths or [], symbols or [], question, exc)
        if _HISTORY_Q.search(question) and not repo:
            return self._needs("repo plus a path or symbol, or a pull request number")
        return self._needs("a pull request number, or repo plus paths or symbols")

    async def explain_pr_decisions(
        self,
        repo: str,
        pr_number: int,
        access: AccessContext | None,
        *,
        expected_head_sha: str | None = None,
    ) -> dict:
        self._require(access)
        policy = _access.current_policy()
        if policy is None or not policy.admits_repository(repo):
            raise AccessDenied()
        budget = _Budget(QUESTION_SECONDS, running="snapshot")
        try:
            with span("mira.registry.question_stage", resource="snapshot"):
                async with asyncio.timeout(budget.remaining()):
                    snap = await self.snapshot(repo, pr_number)
        except TimeoutError:
            logger.warning("Source question timed out: %s at snapshot", budget.summary())
            return self._insufficient(repo, pr_number, self._timeout_limit("snapshot"))
        except Exception as exc:  # reported, never guessed around
            return self._insufficient(repo, pr_number, f"PR snapshot unavailable: {exc}")
        try:
            budget.done("snapshot")
            answer = await self._off_loop(
                budget,
                lambda service: service._explain_snapshot(
                    repo, pr_number, access, snap, expected_head_sha, budget
                ),
            )
        except QuestionTimeout as exc:
            logger.warning("Source question timed out: %s at %s", budget.summary(), exc.stage)
            return self._insufficient(repo, pr_number, self._timeout_limit(exc.stage))
        logger.info(
            "Source question: %s; files=%d findings=%d",
            budget.summary(),
            len(answer.get("pr", {}).get("changed_files") or []),
            len(answer.get("findings") or []),
        )
        return answer

    def _explain_snapshot(
        self,
        repo: str,
        pr_number: int,
        access: AccessContext | None,
        snap: dict,
        expected_head_sha: str | None,
        budget: _Budget,
    ) -> dict:
        """Everything after the snapshot: synchronous, so it runs on the question pool."""
        limits: list[str] = []
        # Revision limits mean the evidence is not about the frozen head; no
        # affirmative verdict can stand on it.
        revision_limits: list[str] = []
        if expected_head_sha and snap["head_sha"] != expected_head_sha:
            revision_limits.append(
                f"head moved: expected {expected_head_sha[:12]}, frozen {snap['head_sha'][:12]}"
            )
        if snap.get("unavailable_paths"):
            limits.append(f"{len(snap['unavailable_paths'])} changed files have no patch")
        files = snap["files"]
        paths = sorted(
            {f["filename"] for f in files}
            | {f["previous_filename"] for f in files if f.get("previous_filename")}
        )
        with span("mira.registry.question_stage", resource="anchored"):
            budget.check("anchored")
            prior, anchored = self._anchored(repo, paths, access)
            budget.done("anchored")
        with span("mira.registry.question_stage", resource="stated"):
            budget.check("stated")
            stated, stale_stated, import_limit = self._stated_in_pr(repo, pr_number, snap, access)
            if import_limit:
                revision_limits.append(import_limit)
            tickets = self._ticket_decisions(
                f"{snap.get('title', '')}\n{snap.get('body', '')}", access
            )
            for oid in tickets:
                prior.setdefault(oid, {"why": "linked ticket (unanchored)", "anchors": []})
            for oid in stated | stale_stated:
                prior.pop(oid, None)
            budget.done("stated")
        if len(prior) > MAX_START_DECISIONS:
            # Anchored first, then linked tickets; ids keep the order stable.
            keep = sorted(prior, key=lambda oid: (prior[oid]["why"].startswith("linked"), oid))
            limits.append(
                f"{len(prior)} prior decisions touch this PR; only {MAX_START_DECISIONS} "
                "were examined, so narrow the question with paths or symbols"
            )
            prior = {oid: prior[oid] for oid in keep[:MAX_START_DECISIONS]}
        with span("mira.registry.question_stage", resource="graph"):
            budget.check("graph")
            graph = walk(self.registry, sorted({*prior, *stated}), access)
            budget.done("graph")
        with span("mira.registry.question_stage", resource="coverage"):
            budget.check("coverage")
            # A retired, superseded or rejected record no longer holds. It stays a
            # finding only when an edge ties it to a decision this PR states, so a
            # supersession by this PR is still explained.
            tied = {
                end
                for e in graph["edges"]
                if {e["source_id"], e["target_id"]} & stated
                for end in (e["source_id"], e["target_id"])
            }
            for oid in list(prior):
                if oid not in tied and self.registry.get(oid)["status"] not in LIVE_STATUSES:
                    prior.pop(oid)
            if graph["truncated"]:
                limits += graph["truncated"]
            if graph["hidden_links"]:
                limits.append("some related decisions are outside your readable corpus")
            coverage = self._coverage(repo, access)
            if not coverage["github_complete"]:
                limits.append("GitHub history import for this repository is not complete")
            budget.done("coverage")
        receipts: dict[str, dict] = {}
        findings = []
        with span("mira.registry.question_stage", resource="judge"):
            for oid, info in prior.items():
                budget.check("judge")
                findings.append(self._judge(oid, info, stated, graph, anchored, access, receipts))
            budget.done("judge")
        findings.sort(key=lambda f: (_RANK[f["verdict"]], f["decision"]["id"]))
        verdict = self._overall(findings, limits + revision_limits)
        limits = revision_limits + limits
        with span("mira.registry.question_stage", resource="citations"):
            budget.check("citations")
            citations = self._citations(
                [f["decision"]["id"] for f in findings] + sorted(stated), access
            )
            answer = {
                "kind": "pr_decisions",
                "repo": repo,
                "pr": {
                    "number": pr_number,
                    "url": snap.get("url", ""),
                    "title": snap.get("title", ""),
                    "base_sha": snap["base_sha"],
                    "head_sha": snap["head_sha"],
                    "merge_base_sha": snap.get("merge_base_sha", ""),
                    "changed_files": files,
                },
                "verdict": verdict,
                "findings": findings,
                "pr_decisions": sorted(stated),
                "stale_pr_decisions": sorted(stale_stated),
                "graph": graph,
                "coverage": coverage,
                "limits": limits,
                "revision_bound": not revision_limits,
                "citations": citations,
                "receipts": receipts,
                "read_only": True,
            }
            answer["narrative"] = render_narrative(answer, self._public_titles(answer))
            budget.done("citations")
        return answer

    def decision_history(
        self,
        repo: str,
        paths: list[str],
        symbols: list[str],
        access: AccessContext | None,
        *,
        question: str = "",
        as_of_commit: str | None = None,
        budget: _Budget | None = None,
    ) -> dict:
        self._require(access)
        budget = budget or _Budget(QUESTION_SECONDS)
        with span("mira.registry.question_stage", resource="anchored"):
            budget.check("anchored")
            prior, _ = self._anchored(repo, paths, access, symbols)
            budget.done("anchored")
        limits: list[str] = []
        if len(prior) > MAX_START_DECISIONS:
            limits.append(
                f"{len(prior)} decisions are anchored on these paths; only "
                f"{MAX_START_DECISIONS} were examined, so narrow the paths or symbols"
            )
            prior = {oid: prior[oid] for oid in sorted(prior)[:MAX_START_DECISIONS]}
        with span("mira.registry.question_stage", resource="graph"):
            budget.check("graph")
            graph = walk(self.registry, sorted(prior), access)
            budget.done("graph")
        limits += graph["truncated"]
        if graph["hidden_links"]:
            limits.append("some related decisions are outside your readable corpus")
        ids = list(graph["history_order"])
        if as_of_commit:
            # Not supported yet: the registry answers about its current state, so
            # presenting that as the history at a past commit would be false proof.
            limits.insert(
                0,
                f"as_of_commit {as_of_commit[:12]} is not supported: these are current "
                "registry records, not proof of what held at that commit",
            )
        verdict = "insufficient_evidence" if not ids or limits else "history"
        with span("mira.registry.question_stage", resource="citations"):
            budget.check("citations")
            answer = {
                "kind": "decision_history",
                "question": question,
                "repo": repo,
                "paths": paths,
                "symbols": symbols,
                "as_of_commit": as_of_commit or "",
                "as_of_supported": False,
                "verdict": verdict,
                "graph": graph,
                "limits": limits,
                "citations": self._citations(ids, access),
                "read_only": True,
            }
            answer["narrative"] = render_narrative(answer, self._public_titles(answer))
            budget.done("citations")
        return answer

    # ── helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _timeout_limit(stage: str) -> str:
        return (
            f"the question could not finish within its {QUESTION_SECONDS:.0f}s budget at {stage}; "
            "narrow it with paths or symbols, or ask again"
        )

    def _history_timeout(
        self, repo: str, paths: list[str], symbols: list[str], question: str, exc: QuestionTimeout
    ) -> dict:
        answer = {
            "kind": "decision_history",
            "question": question,
            "repo": repo,
            "paths": paths,
            "symbols": symbols,
            "verdict": "insufficient_evidence",
            "limits": [self._timeout_limit(exc.stage)],
            "citations": {},
            "read_only": True,
        }
        answer["narrative"] = render_narrative(answer, {})
        return answer

    @staticmethod
    def _require(access: AccessContext | None) -> None:
        if access is None or not access.has_corpus:
            raise AccessDenied()

    @staticmethod
    def _needs(what: str) -> dict:
        return {
            "kind": "needs_context",
            "verdict": "needs_context",
            "needs": what,
            "read_only": True,
        }

    def _insufficient(self, repo: str, number: int, why: str) -> dict:
        answer = {
            "kind": "pr_decisions",
            "repo": repo,
            "pr": {"number": number},
            "verdict": "insufficient_evidence",
            "findings": [],
            "limits": [why],
            "citations": {},
            "read_only": True,
        }
        answer["narrative"] = render_narrative(answer, {})
        return answer

    def _anchored(
        self,
        repo: str,
        paths: list[str],
        access: AccessContext | None,
        symbols: Iterable[str] = (),
    ) -> tuple[dict[str, dict], dict[str, list[dict]]]:
        found: dict[str, dict] = {}
        anchors: dict[str, list[dict]] = {}
        for oid in self.registry.objects_on_paths(repo, paths, symbols):
            found.setdefault(oid, {"why": "anchored on a changed path", "anchors": []})
        if paths:
            marks = ", ".join("?" for _ in paths)
            rows = self.registry.db.execute(
                "SELECT object_id, path, resolved_path, qualified_name, observed_commit, "
                "resolution_status, corpus_id FROM registry_anchor_evidence "
                f"WHERE LOWER(repository) = ? AND (path IN ({marks}) OR resolved_path IN ({marks}))",
                (repo.lower(), *paths, *paths),
            )
            for oid, path, rpath, qname, commit, status, corpus in rows:
                if not (access and access.can_read(corpus)):
                    continue
                found.setdefault(oid, {"why": "historical anchor on a changed path", "anchors": []})
                anchors.setdefault(oid, []).append(
                    {
                        "path": path,
                        "resolved_path": rpath,
                        "qualified_name": qname,
                        "observed_commit": commit,
                        "resolution_status": status,
                    }
                )
        out: dict[str, dict] = {}
        objs = self.registry._get_many(found)
        for oid, info in found.items():
            obj = objs.get(oid)
            if obj is None or not _access.visible(obj, access):
                continue
            if obj["kind"] in CLAIM_KINDS and obj["status"] not in ("rejected",):
                info["anchors"] = anchors.get(oid, [])
                out[oid] = info
        return out, anchors

    def _stated_in_pr(
        self, repo: str, number: int, snap: dict, access
    ) -> tuple[set[str], set[str], str]:
        """Decisions this PR states at its frozen head: ``(current, stale, limit)``.

        A description revision counts only when it was observed at the frozen
        head. Conversation comments have no head and count. A review or inline
        comment on another commit is stale. If the description was never
        imported at this head, ``limit`` says so and no verdict may be
        affirmative.
        """
        prefix = f"{repo}#{number}"
        head = snap.get("head_sha") or ""
        rows = self.registry.db.execute(
            "SELECT e.object_id, r.source_type, r.head_sha, r.commit_sha FROM "
            "registry_decision_evidence e JOIN registry_source_revisions r "
            "ON r.evidence_id = e.evidence_id WHERE r.source_system = 'github' "
            "AND (r.source_id = ? OR r.parent_source_id = ?)",
            (prefix, prefix),
        )
        current: set[str] = set()
        stale: set[str] = set()
        for oid, source_type, rev_head, commit in rows:
            if source_type == "github_pr_description":
                at_head = rev_head == head
            elif source_type in ("github_review", "github_review_comment"):
                at_head = not commit or commit == head
            else:
                at_head = True
            (current if at_head else stale).add(oid)
        stale -= current
        heads = self.registry.db.execute(
            "SELECT head_sha FROM registry_source_revisions WHERE source_system = 'github' "
            "AND source_type = 'github_pr_description' AND source_id = ?",
            (prefix,),
        )
        imported = {h[0] for h in heads}
        limit = ""
        if not imported:
            limit = "this PR's description has not been imported; its own decisions are unknown"
        elif head not in imported:
            limit = (
                f"stale import: this PR was imported at {sorted(imported)[-1][:12]}, "
                f"not the frozen head {head[:12]}"
            )
        url = snap.get("url") or ""
        if url:  # registry decisions recorded on this PR's branch
            current |= {o["id"] for o in self.registry._select_visible(access, "pr = ?", (url,))}
        current = {i for i in current if self._visible(i, access)}
        stale = {i for i in stale if self._visible(i, access)} - current
        return current, stale, limit

    def _ticket_decisions(self, text: str, access) -> set[str]:
        ids: set[str] = set()
        for ticket in dict.fromkeys(_TICKET.findall(text)):
            try:
                work = self.registry.work_by_ticket(ticket, access)
            except NotFound:
                continue
            ids |= {d["id"] for d in self.registry._linked(work["id"], "records", access=access)}
        return ids

    def _visible(self, oid: str, access) -> bool:
        try:
            self.registry.get_visible(oid, access)
            return True
        except NotFound:
            return False

    def _coverage(self, repo: str, access) -> dict:
        runs = ImportRuns(self.registry).coverage(
            access, streams=(f"pulls:{repo}", f"repository:{repo}")
        )
        return {
            "github_complete": any(
                r["stream"] == f"pulls:{repo}" and r["status"] == "complete" for r in runs
            ),
            "repository_runs": [
                {"run_id": r["run_id"], "stream": r["stream"], "status": r["status"]} for r in runs
            ],
        }

    def _relationship_receipt(self, edge: dict, access) -> dict:
        """The stored relationship and every evidence record for it."""
        rows = self.registry.db.execute(
            "SELECT created_by, created_at, resolved_by, resolved_at, origin FROM "
            "registry_relationships WHERE id = ?",
            (edge["id"],),
        )
        created_by, created_at, resolved_by, resolved_at, origin = rows[0] if rows else ("",) * 5
        return {
            "kind": "relationship",
            "id": edge["id"],
            "type": edge["type"],
            "status": edge["status"],
            "source_id": edge["source_id"],
            "target_id": edge["target_id"],
            "relation": edge.get("relation") or "",
            "created_by": created_by,
            "created_at": created_at,
            "resolved_by": resolved_by,
            "resolved_at": resolved_at,
            "origin": origin,
            "evidence": self.store.relationship_evidence(edge["id"], access),
        }

    def _approval_receipt(self, object_id: str, edge_receipt: dict, access) -> dict | None:
        """Proof a person stands behind ``object_id``'s edge, tied to its activation.

        Needs a person's recorded action or words with a human approver
        attribution, cited by a relationship-evidence record of this edge. A
        legacy ``decided_by`` alone is not proof.
        """
        approval = self.registry._latest_approval(object_id)
        if not approval:
            return None
        cited = any(r.get("approving_evidence_id") == approval for r in edge_receipt["evidence"])
        if not cited:
            return None
        approvers = [
            a
            for a in self.store.attributions(object_id, [approval], access)
            if a["role"] == "approver"
            and a["evidence_id"] == approval
            and a["actor_kind"] == "human"
        ]
        try:
            event = self.store.source_facts(approval, access)
        except NotFound:
            return None
        if not approvers:
            return None
        return {
            "kind": "approval",
            "id": approval,
            "object_id": object_id,
            "event": {k: event.get(k) for k in ("source_type", "source_labels", "observed_at")},
            "approvers": [_attr_view(a) for a in approvers],
        }

    def _judge(
        self,
        oid: str,
        info: dict,
        stated: set[str],
        graph: dict,
        anchored: dict[str, list[dict]],
        access,
        receipts: dict[str, dict],
    ) -> dict:
        obj = self.registry.get(oid)
        verdict = "no_supported_override_found"
        via: list[dict] = []
        inactive: list[dict] = []
        reasons: list[str] = []
        cited: list[str] = []
        unproven = False  # an edge exists but its proof does not
        for e in graph["edges"]:
            ends = {e["source_id"], e["target_id"]}
            if oid not in ends:
                continue
            other_id = next(iter((ends - {oid}) or {oid}))
            if other_id not in stated:
                continue
            if e["type"] not in ("supersedes", "corrects", "conflicts_with", "compatible_with"):
                continue
            if e["status"] in _INACTIVE_LINKS:
                # Audit history: shown, never a current verdict.
                inactive.append(e)
                continue
            receipt = self._relationship_receipt(e, access)
            if e["type"] in ("supersedes", "corrects") and e["target_id"] == oid:
                newer = self.registry.get(e["source_id"])
                approval = None
                if e["status"] == "active":
                    approval = self._approval_receipt(
                        newer["id"], receipt, access
                    ) or self._approval_receipt(oid, receipt, access)
                by_person = newer["authority_tier"] == "explicit_human"
                by_agent = newer["author_kind"] == "agent" or (
                    newer["authority_tier"] == "agent_authored"
                )
                older_is_person = is_person_record(self.registry.get(oid))
                if approval is not None:
                    v = "confirmed_supersession"
                    who = ", ".join(a["original_identity"] or "?" for a in approval["approvers"])
                    reasons.append(f"{newer['id']} {e['type']} it; recorded for {who}")
                    receipts[approval["id"]] = approval
                    cited.append(approval["id"])
                elif e["status"] == "active" and by_person:
                    v = "confirmed_supersession"
                    reasons.append(f"{newer['id']} {e['type']} it; the newer record is a person's")
                    person = {
                        "kind": "person_record",
                        "id": f"person_record:{newer['id']}",
                        "object_id": newer["id"],
                        "author": newer["author"],
                        "author_kind": newer["author_kind"],
                        "authority_tier": newer["authority_tier"],
                        "source_url": newer["source_url"],
                    }
                    receipts[person["id"]] = person
                    cited.append(person["id"])
                elif e["status"] == "active" and by_agent and older_is_person:
                    # An agent never overrides a person's decision.
                    v = "insufficient_evidence"
                    unproven = True
                    reasons.append(
                        f"{newer['id']} {e['type']} it, but it is an agent's record and {oid} is "
                        "a person's, and no person's action or words back the edge"
                    )
                elif e["status"] == "active" and by_agent:
                    v = "agent_supersession"
                    reasons.append(
                        f"{newer['id']} {e['type']} it; an agent's record replaced an agent's record"
                    )
                elif e["status"] == "active":
                    v = "insufficient_evidence"
                    unproven = True
                    reasons.append(
                        f"{newer['id']} {e['type']} it, but no person's action or words back the "
                        "edge and the newer record's author is unverified (a legacy decided_by "
                        "is not proof)"
                    )
                else:
                    # A link that is not active is history, never a current verdict.
                    inactive.append(e)
                    continue
            elif e["type"] in ("supersedes", "corrects"):
                continue  # the PR's decision is the older side: not an override of this one
            elif e["type"] == "conflicts_with":
                v = "conflict"
                reasons.append(
                    f"{other_id} conflicts ({e['relation'] or 'unspecified'}); "
                    "a conflict is not an authorized override"
                )
            else:
                v = "compatible"
                reasons.append(f"{other_id} is recorded as compatible")
            receipts[receipt["id"]] = receipt
            cited.append(receipt["id"])
            via.append(e)
            if _RANK[v] < _RANK[verdict]:
                verdict = v
        uncertain = [
            a for a in anchored.get(oid, []) if a["resolution_status"] in _UNCERTAIN_ANCHORS
        ]
        if verdict == "no_supported_override_found" and unproven:
            verdict = "insufficient_evidence"
        elif verdict == "no_supported_override_found":
            if info["why"].startswith("linked ticket"):
                verdict = "insufficient_evidence"
                reasons.append("linked through a ticket, not anchored to the changed code")
            elif uncertain:
                verdict = "insufficient_evidence"
                reasons.append(
                    "its anchor is uncertain ("
                    + ", ".join(sorted({a["resolution_status"] for a in uncertain}))
                    + ")"
                )
            else:
                reasons.append(
                    "the PR touches its anchored code; no current supersession, "
                    "correction, conflict or compatibility with this PR's decisions"
                )
        if inactive:
            reasons.append(
                f"{len(inactive)} inactive link(s) kept as history: "
                + ", ".join(f"{e['type']} {e['status']}" for e in inactive)
            )
        return {
            "decision": {
                k: obj.get(k)
                for k in (
                    "id",
                    "title",
                    "status",
                    "realization",
                    "authority_tier",
                    "source_url",
                    "repo",
                )
            },
            "verdict": verdict,
            "why_considered": info["why"],
            "anchors": info["anchors"],
            "via": via,
            "inactive_links": inactive,
            "receipts": cited,
            "reasons": reasons,
        }

    @staticmethod
    def _overall(findings: list[dict], limits: list[str]) -> str:
        """A complete verdict needs coverage. Individual findings remain visible."""
        if limits:
            return "insufficient_evidence"
        if not findings:
            return "no_supported_override_found"
        best = min(findings, key=lambda f: _RANK[f["verdict"]])["verdict"]
        if best == "no_supported_override_found" and any(
            f["verdict"] == "insufficient_evidence" for f in findings
        ):
            return "insufficient_evidence"
        return best

    def _public_titles(self, answer: dict) -> dict[str, str]:
        """Every decision the narrative names, titled as anyone may read it."""
        from mira.registry.wording import public_titles

        ids = [f["decision"]["id"] for f in answer.get("findings") or []]
        ids += list((answer.get("graph") or {}).get("nodes") or {})
        return public_titles(self.registry.db, ids)

    def _citations(self, ids: Iterable[str], access) -> dict[str, dict]:
        out: dict[str, dict] = {}
        # One source can back many decisions and carry thousands of attributions.
        # Each is one row in the answer, however many decisions it is listed under.
        attributed: dict[str, SharedRow] = {}
        revisions: dict[str, SharedRow] = {}

        def attribution(row: dict) -> SharedRow:
            key = row["attribution_id"]
            if key not in attributed:
                attributed[key] = SharedRow(_attr_view(row))
            return attributed[key]

        def revision(row: dict) -> SharedRow:
            key = row["evidence_id"]
            if key not in revisions:
                revisions[key] = SharedRow({k: row.get(k) for k in _REVISION_VIEW})
            return revisions[key]

        for oid, ev in self.store.evidence_for_many(ids, access).items():
            source_roles = [
                a for a in ev["attributions"] if a["role"] not in ("importer", "extractor")
            ]
            out[oid] = {
                "quotes": [
                    {
                        "evidence_id": q["evidence_id"],
                        "quote": q["quote"],
                        "role": q["evidence_role"],
                        "start": q["quote_start"],
                        "end": q["quote_end"],
                    }
                    for q in ev["quotes"]
                ],
                "revisions": [revision(r) for r in ev["revisions"]],
                "attribution": [attribution(a) for a in source_roles],
                "provenance": [
                    attribution(a)
                    for a in ev["attributions"]
                    if a["role"] in ("importer", "extractor")
                ],
                "legacy": ev["legacy"],
                "legacy_projection": ev["legacy_projection"],
                "anchors": ev["anchors"],
            }
        return out


_REVISION_VIEW = (
    "evidence_id",
    "source_type",
    "source_url",
    "source_version",
    "source_created_at",
    "commit_sha",
    "base_sha",
    "head_sha",
    "content_sha256",
    "import_run_id",
)


def _attr_view(a: dict) -> dict:
    keep = (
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
        "source_session_id",
        "source_run_id",
        "occurred_at",
        "evidence_id",
        "reason",
    )
    view = {k: a.get(k) for k in keep}
    states = a.get("field_states") or {}
    view["unknown_fields"] = sorted(k for k, s in states.items() if s.get("state") == "unknown")
    view["inferred_fields"] = sorted(k for k, s in states.items() if s.get("state") == "inferred")
    return view


_SENTENCES = {
    "confirmed_supersession": "{title} ({id}) was replaced; the edge and the person behind it "
    "are cited.",
    "agent_supersession": "{title} ({id}) was replaced by a later agent record; no person's "
    "words are cited.",
    "conflict": "This PR's recorded decisions conflict with {title} ({id}); a conflict is "
    "not an authorized override.",
    "compatible": "{title} ({id}) is recorded as compatible with this PR.",
    "no_supported_override_found": "This PR touches code anchored to {title} ({id}); nothing "
    "recorded says it overrides that decision.",
    "insufficient_evidence": "The record is not enough to judge {title} ({id}).",
}


def _quote_ids(cited: dict, oid: str) -> list[str]:
    return [q["evidence_id"] for q in (cited.get(oid) or {}).get("quotes", [])]


def render_narrative(answer: dict, titles: dict[str, str] | None = None) -> list[dict]:
    """Deterministic sentences with the quotes and receipts they rest on. Validated.

    ``titles`` names each decision as anyone may read it (``wording``): the
    sentences are plain text, so no reader-specific redaction reaches them.
    """
    titles = titles or {}
    cited = answer.get("citations") or {}
    receipts = answer.get("receipts") or {}
    out: list[dict] = []
    if answer.get("kind") == "pr_decisions":
        pr = answer.get("pr") or {}
        head = (pr.get("head_sha") or "")[:12]
        out.append(
            {
                "text": f"Verdict for PR #{pr.get('number')} at head {head or 'unknown'}: "
                f"{answer['verdict'].replace('_', ' ')}.",
                "evidence": [],
                "receipts": [],
            }
        )
        for f in answer.get("findings") or []:
            d = f["decision"]
            ev = _quote_ids(cited, d["id"])
            for e in f.get("via") or []:
                other = e["source_id"] if e["target_id"] == d["id"] else e["target_id"]
                ev += [x for x in _quote_ids(cited, other) if x not in ev]
            out.append(
                {
                    "text": _SENTENCES[f["verdict"]].format(
                        title=titles.get(d["id"], d["title"]), id=d["id"]
                    ),
                    "evidence": ev,
                    "receipts": list(f.get("receipts") or []),
                    "verdict": f["verdict"],
                }
            )
    else:
        for oid in (answer.get("graph") or {}).get("history_order", []):
            node = answer["graph"]["nodes"][oid]
            out.append(
                {
                    "text": f"{titles.get(oid, node['title'])} ({oid}), {node['status']}.",
                    "evidence": _quote_ids(cited, oid),
                    "receipts": [],
                }
            )
    for limit in answer.get("limits") or []:
        out.append({"text": f"Limit: {limit}.", "evidence": [], "receipts": []})
    validate_citations(out, cited, receipts)
    return out


def validate_citations(
    sentences: list[dict], citations: dict[str, dict], receipts: dict[str, dict] | None = None
) -> None:
    """Refuse a sentence whose cited proof is missing or does not support its claim.

    Every quote and receipt id must be in the answer. A relationship verdict
    must cite a relationship receipt; a confirmed supersession must also cite
    a person's recorded action or words, or the newer record being a person's.
    """
    receipts = receipts or {}
    known = {q["evidence_id"] for c in citations.values() for q in c.get("quotes", [])}
    for sentence in sentences:
        missing = [e for e in sentence.get("evidence", []) if e not in known]
        missing += [r for r in sentence.get("receipts", []) if r not in receipts]
        if missing:
            raise CitationError(f"narrative cites evidence not in the answer: {missing}")
        kinds = {receipts[r]["kind"] for r in sentence.get("receipts", [])}
        verdict = sentence.get("verdict")
        if verdict in _RELATIONSHIP_VERDICTS and "relationship" not in kinds:
            raise CitationError(f"a {verdict} sentence must cite the relationship it asserts")
        if verdict == "confirmed_supersession" and not kinds & {"approval", "person_record"}:
            raise CitationError("a confirmed supersession must cite the person behind it")
