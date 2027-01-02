"""The registry service: objects, relationships, lifecycle, and reads.

A record is what happened, with its provenance: who said it and where. Nothing
is proposed or awaits approval. A merge is realization only: it never makes an
agent's record a person's and never resolves a conflict (registry authority
policy).
Realization is derived from branch and PR events. Confidence is recomputed on
every write and never accepted from a caller.

Every read and every mutation that names an object takes an ``access``
context (``mira.registry.access``). Without one, imported corpus rows are
invisible and indistinguishable from absent ones.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
import re
import secrets
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import asdict, dataclass
from functools import partial
from itertools import zip_longest
from threading import BoundedSemaphore
from typing import Any, TypeVar

from mira import decision_checks
from mira.exceptions import LLMError
from mira.registry import access as _access
from mira.registry import blockers, decision_evidence, jev, jev_records, plain_text
from mira.registry import readable_words as _readable_words
from mira.registry import recheck_state as _recheck_state
from mira.registry import scope_approval as _approval
from mira.registry import screening as _screening
from mira.registry import search_rank as _search_rank
from mira.registry import search_words as _search_words
from mira.registry import split as _split
from mira.registry import tables as _tables
from mira.registry import wording as _wording
from mira.registry import work_jobs as _work_jobs
from mira.registry.access import AccessContext
from mira.registry.authority import (
    CycleError,
    authority_rank,
    check_ancestry_edge,
    check_symmetric,
    pair_key,
)
from mira.registry.busy import RegistryBusy, Retry, patience, retried
from mira.registry.conflicts import (
    JEV_EXTRA_CANDIDATES,
    MAX_CANDIDATES,
    RECHECK_JUDGE_TIMEOUT_SECONDS,
    WRITE_JUDGE_TIMEOUT_SECONDS,
    Judge,
    ServerJudgeDisabled,
    UnreadableJudgment,
    background_judging_enabled,
    defers_from_write,
    judge_for_write,
    judge_of_public,
    judges_on_workstation,
)
from mira.registry.db import SEARCH_SECONDS, RegistryDB, is_unique_violation
from mira.registry.decision_evidence import (
    OWNER_WORD_SOURCES,
    SIGNED_IN_SESSION_QUOTE,
    Evidence,
    OwnerApproval,
    SignedInSessionQuote,
    canonical_sha256,
)
from mira.registry.live_set import group_records
from mira.registry.model import (
    ANCESTRY_TYPES,
    CLAIM_KINDS,
    DELIVERY_STATES,
    EVIDENCE_RESULTS,
    IMPORT_ONLY_KINDS,
    INACTIVE_REL_STATUSES,
    KINDS,
    LEGACY_CLAIM_KINDS,
    LEGACY_LINK_TYPES,
    LIVE_STATUSES,
    RELATIONSHIP_TYPES,
    SCOPES,
    STATUSES,
    WORK_LINKS,
    Actor,
    EditConflict,
    Forbidden,
    NotFound,
    RegistryError,
    SourceWriteFailed,
    compute_confidence,
    normalize_status,
    reaches,
)
from mira.registry.save_budget import (
    COMMIT_SECONDS,
    READ_BACK_SECONDS,
    SaveBudget,
    SaveTimedOut,
    SaveUnconfirmed,
)

logger = logging.getLogger(__name__)

# Bulk triage: the actions a person may apply to many records. ``confirm``
# moves a record from an agent to the person; ``retire`` withdraws it.
BATCH_ACTIONS = ("confirm", "retire")
# Action names from before records replaced proposals, accepted for one release.
_LEGACY_BATCH_ACTIONS = {"approve": "confirm", "reject": "retire"}

# Every field of a record in memory; each table stores its own subset (``tables``).
COLUMNS = _tables.COLUMNS
# Source-side fields an importer may set on its rows (migration 007).
_SOURCE_FIELDS = ("source_created_at", "source_updated_at", "source_archived_at", "source_refs")
# A source ticket's planning fields on its imported work (migration 008). Only an
# importer sets them; no caller field or work update writes them.
SOURCE_WORK_FIELDS = ("priority", "priority_label", "due_date", "status_name")
_REL_COLS = (
    "id",
    "source_id",
    "target_id",
    "type",
    "status",
    "relation",
    "new_clause",
    "existing_clause",
    "origin",
    "created_by",
    "created_at",
    "resolved_by",
    "resolved_at",
    "corpus_id",
    "pair_key",
)

# Fields a caller may set. Everything else is derived or comes from the actor.
_CALLER_FIELDS = {
    "title",
    "summary",
    "body",
    "scope",
    "repo",
    "repo_platform",
    "ticket",
    "session",
    "branch",
    "source_url",
    "rationale",
    "alternatives",
    "basis",
    "goal",
    "work_scope",
    "plan",
    "owner",
    "delivery_state",
}
_INPUT_ONLY = {"kind", "concepts", "anchors", "quote", "source"}
_CALLER_BASES = ("statement", "repository_analysis")
# A pending, incomplete or failed check keeps a merge unresolved.
_OPEN_CHECKS = ("pending", "partial", "failed")
# Admission is shared across registries and event loops. Writes never queue.
_write_judge_slots = BoundedSemaphore(2)
# The whole write-time check: candidate lookup, any in-process judgment
# (``WRITE_JUDGE_TIMEOUT_SECONDS``) and the save. A write never waits longer;
# what it could not judge is saved ``pending`` with reason ``queued`` for the
# background recheck.
_WRITE_CHECK_SECONDS = 2.0
_WRITE_CHECK_SAVE_SECONDS = 0.5
QUEUED = "queued"
# The judge would run on somebody else's computer, so a Personal decision is not sent.
PRIVATE = "personal"
# The ``relation`` of a replacement link that ended because its source was retired.
_REPLACEMENT_RETIRED = "replacement_retired"
# A write's own ``pending`` (blank reason) lasts at most ``_WRITE_CHECK_SECONDS``.
# One older than this was never saved (a failed save or an error), so the
# recheck takes it like a queued one.
STALE_PENDING_SECONDS = 60.0
RECHECK_BATCH = 20
# This many candidates in a row without an answer end a recheck pass: the seat
# is down or its queue is full, and more calls would only add to it.
RECHECK_STOP_AFTER = 3
# Unfinished checks worth judging again. ``disabled`` and ``candidate_limit``
# would end the same way on every pass. A blank reason is a row saved before
# reasons were stored.
RECHECK_REASONS = (
    "",
    "capacity_exhausted",
    "timeout",
    "no_model_available",
    "judge_error",
    "unreadable_answer",
)
_RECHECK_STATUSES = ("not_run", "partial", "failed")
RECHECK_ACTOR = Actor("agent", "conflict-recheck")
# Writes waiting for a registry snapshot must leave the shared executor free
# for unrelated HTTP and MCP work.
_decision_db_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="decision-db")
_T = TypeVar("_T")
_JUDGE_ERROR_REASONS = {
    "seat_provider_unconfigured": "no_model_available",
    "kory_timeout": "timeout",
    "codex_timeout": "timeout",
    "kory_bad_response": "unreadable_answer",
    "kory_empty_response": "unreadable_answer",
    "codex_empty_response": "unreadable_answer",
}


def _search_words_readable(viewer: _wording.Viewer | None) -> tuple[str, list[str]]:
    """SQL true for a decision whose original wording this viewer may read.

    The same rule as the word predicate of ``Registry._search_where``.
    """
    if viewer is None:
        return _search_words.EVERYTHING, []
    mine = sorted(viewer.identities)
    typist = f"typed_by IN ({', '.join('?' for _ in mine)})" if mine else "1 = 0"
    return (
        "(wording_source IN ('bot_steering', 'prompt_answer') "
        f"OR (wording_source = 'hand_typed' AND {typist}))",
        mine,
    )


def _scanned_text(row: Sequence[Any], mine: set[str] | None) -> tuple[str, str]:
    """A scanned row's titles, and all its text: the same text ``_search_where`` matches."""
    title, summary, body, plain_title, plain_summary, source, typist = row[4:11]
    if not (
        mine is None
        or source in ("bot_steering", "prompt_answer")
        or (source == "hand_typed" and typist in mine)
    ):
        title = summary = body = ""
    titles = f"{title} {plain_title or ''}"
    return titles, f"{titles} {summary} {body} {plain_summary or ''}"


def _held(terms: Iterable[str], text: str) -> int:
    """How many stems ``text`` holds, anywhere in a word: as ``_search_where`` counts them."""
    lowered = text.lower()
    return sum(term in lowered for term in terms)


async def _decision_db_call(fn: Callable[..., _T], *args: Any) -> _T:
    return await asyncio.get_running_loop().run_in_executor(
        _decision_db_executor, copy_context().run, fn, *args
    )


@dataclass(frozen=True)
class ConfirmedSave:
    """What a save that waited for an answer adds to an ordinary one."""

    # The idempotency key of the call that first sent the record.
    key: str
    # Runs in the transaction that stores the record; returns the record as it left it.
    finish: Callable[[dict], dict]


def _write_key(fields: dict, obj: dict, actor: Actor, evidence: Evidence | None) -> str:
    """The idempotency key of a claim write, or ``""`` when it quotes nothing.

    A quote can support several decisions. Include the proposed record and
    its attachments as well as the authenticated writer and submitted evidence.
    """
    quote = str(fields.get("quote") or "").strip()
    if not quote:
        return ""
    writer = asdict(actor)
    # GitHub access decides who may call, not who wrote: a retry keeps its key.
    del writer["github"]
    value = {
        "actor": writer,
        "evidence": asdict(evidence) if evidence is not None else None,
        "kind": obj["kind"],
        "record": {
            key: obj[key]
            for key in _CALLER_FIELDS & obj.keys()
            if key != "repo_platform" or obj[key]
        },
        "plain": {key: fields[key] for key in plain_text.PLAIN_FIELDS if key in fields},
        "concepts": fields.get("concepts") or [],
        "anchors": fields.get("anchors") or [],
        "source": str(fields.get("source") or "").strip(),
        "quote": quote,
    }
    return decision_evidence.canonical_sha256(value)


def _check_status(reason: str, judged: bool, remainder: int) -> tuple[str, str]:
    """The saved ``conflict_check`` and its reason after a judge run."""
    if reason == QUEUED:
        return "pending", QUEUED
    if reason == PRIVATE:
        # Final, whatever was judged before: ``partial`` would stay open for good.
        return "not_run", PRIVATE
    if reason in {"capacity_exhausted", "disabled"}:
        return ("partial" if judged else "not_run"), reason
    if reason:
        return ("partial" if judged else "failed"), reason
    if remainder:
        return "partial", "candidate_limit"
    return "done", ""


@dataclass
class _JevScreen:
    """A pending Jev request for a conflict check, and how to apply its answer."""

    # Holds the API key. Keep it out of logs and tracebacks.
    request: tuple[str, str, str, list[dict], float] | None = dataclasses.field(repr=False)
    ranked: list[dict]
    remainder: int
    pool: dict[str, dict]
    counted: set[str]
    carried: list[str] = dataclasses.field(default_factory=list)
    previous: list[str] = dataclasses.field(default_factory=list)
    eligible_previous: list[str] = dataclasses.field(default_factory=list)
    covered: dict[str, str] = dataclasses.field(default_factory=dict)

    def merge(self, flagged: list[str]) -> tuple[list[dict], int]:
        """Carried and flagged records go last, using free slots and then extra places.

        Call only after a successful ranking. No usual candidate moves.
        """
        room = MAX_CANDIDATES + JEV_EXTRA_CANDIDATES - len(self.ranked)
        taken = {r["id"] for r in self.ranked}
        ordered = dict.fromkeys([*self.carried, *flagged])
        added = [self.pool[oid] for oid in ordered if oid in self.pool and oid not in taken]
        added = [{**r, "found_by": "jev"} for r in added[:room]]
        accounted = self.covered.keys() | {r["id"] for r in added}
        return [*self.ranked, *added], max(0, self.remainder - len(self.counted & accounted))


@dataclass
class _RecheckSelection:
    """Candidates for this pass, including earlier answers that cover lexical overflow."""

    candidates: list[dict]
    remainder: int
    covered: dict[str, str] = dataclasses.field(default_factory=dict)
    deferred: bool = False


def _in_use(slots: Any) -> bool:
    return slots._value < slots._initial_value


def _foreground_busy() -> bool:
    """A decision write is judging or a decision search is reading."""
    from mira.registry import mcp

    searches = (mcp._search_slots, mcp._grouped_search_slots)
    return any(_in_use(slots) for slots in (_write_judge_slots, *searches))


def _wake_recheck() -> None:
    """Start the background recheck now rather than at its next interval."""
    from mira.registry import wake_recheck

    wake_recheck()


# The outcome of a recheck call that was refused before it reached the judge.
_NOT_ADMITTED = "not_admitted"


@dataclass
class _RecheckPass:
    """One background pass: its lease, and why it stopped early (blank if it did not)."""

    owner: str
    stopped: str = ""
    unanswered: int = 0


async def _finish_in_thread(func: Callable[..., _T], *args: Any) -> _T:
    """Run ``func`` in a thread. A cancelled caller still waits for it to end."""
    work = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait([work])
        raise


def _same_statement(before: dict, now: dict) -> bool:
    """Whether a judged record still says the same, in the same status, corpus and audience."""
    fields = ("status", "corpus_id", "scope", "scope_owner", "kind", "title", "summary", "body")
    return all(before[field] == now[field] for field in fields)


def _same_check(before: dict, now: dict) -> bool:
    """``_same_statement``, and nobody else settled the record's check meanwhile."""
    return _same_statement(before, now) and before["conflict_check"] == now["conflict_check"]


# Who made a claim, for the dashboard filter. A person is a human author at the
# explicit_human tier. An agent author or an agent_authored tier is an agent. Any
# other pairing is unknown, so an agent's record never reads as a person's.
_PERSON_SQL = "(author_kind = 'human' AND authority_tier = 'explicit_human')"
_AGENT_SQL = "(author_kind = 'agent' OR authority_tier = 'agent_authored')"
WHO_FILTERS = {
    "person": _PERSON_SQL,
    "agent": _AGENT_SQL,
    "unknown": f"(NOT {_PERSON_SQL} AND NOT {_AGENT_SQL})",
}
_REALIZED = ("in_progress", "submitted", "merged", "merged_with_conflict")
# Conflict queue: further-realized records first, because a merge already happened.
_REALIZATION_RANK = {
    "merged_with_conflict": 0,
    "merged": 1,
    "submitted": 2,
    "in_progress": 3,
    "stated": 4,
    "abandoned": 5,
}
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_DAY = 86400.0
# PostgreSQL advisory lock serializing ancestry validation with its write, so
# two concurrent inverse edges cannot both pass the cycle check.
_ANCESTRY_LOCK = 1282_5002
# Rows any caller may see: direct registry objects and non-corpus legacy mirrors.
# The values are module constants, so inlining them is not an injection path.
_LEGACY_ONLY = "corpus_id = '' AND source_system IN ({})".format(
    ", ".join(f"'{s}'" for s in _access.LEGACY_VISIBLE_SOURCES)
)
# A live record. Superseded and retired rows are not live. Who said it is
# what readers weigh.
# Owner corrections read every candidate, this many ids per query.
CANDIDATE_CHUNK = 200
_LIVE = "status = 'recorded'"
# A verified person's record: the explicit_human tier, which only a person's
# own words, their own write, their confirmation or (before migration 015)
# their approval sets. Scoped path and concept reads may surface these across
# corpora, and an agent's record is checked against them. A bare
# ``author_kind = 'human'`` is not enough here: an importer may run as a person.
_EXPLICIT_HUMAN = "authority_tier = 'explicit_human'"
_SCOPED_CLAIM = f"({_LIVE} AND {_EXPLICIT_HUMAN})"
# A live decision a review or conflict check may read across corpora.
_TOUCH_LIVE = f"{_LIVE} AND ({_LEGACY_ONLY} OR {_EXPLICIT_HUMAN})"
# The same for a review, whose findings everybody on the pull request reads.
_REVIEW_LIVE = f"{_TOUCH_LIVE} AND {_access.SHARED_SQL}"
# ``_linked`` without filtering: internal callers that never return rows.
_UNFILTERED: Any = object()
# Stale records excluded from conflict ranking by id; past this many the
# ranking joins the word index's versions instead (slower, same result).
_STALE_WORD_IDS = 400
# Up to this many words, looking each one up in a decision is cheaper than reading them all.
_LOOKED_UP_WORDS = 25
_INDEX_WORD = re.compile(r"[a-z0-9]+")

AnchorLookup = Callable[[str, str], "dict | None"]

# Reasons an import may retire a live object, and so may later undo.
_SOURCE_RETIRE_REASONS = ("source_retired", "source_deleted")
# Work fields the Linear importer writes. While Linear is authoritative an edit
# to them through the registry would be overwritten or drift.
_MIRRORED_WORK_FIELDS = ("title", "owner", "delivery_state", *SOURCE_WORK_FIELDS)
# Work links that mirror a Linear relation when both ends came from Linear.
_MIRRORED_WORK_LINKS = ("parent_of", "blocks", "relates")


# The dashboard Work page (fork-owned; see FORK.md). Each work item falls in one
# status group: a source ticket's own workflow status name when it has one
# (first matching rule wins), else its delivery state.
WORK_STATUSES = ("progress", "review", "todo", "backlog", "done", "canceled")
WORK_VIEWS = ("all", "active", "backlog", "mine")
_WORK_VIEW_STATUSES = {"active": ("progress", "review", "todo"), "backlog": ("backlog",)}
_STATUS_NAME_RULES = (
    ("review", ("%review%",)),
    ("progress", ("%progress%", "started")),
    ("todo", ("todo", "to do", "unstarted")),
    ("backlog", ("backlog", "triage")),
    ("done", ("done", "completed", "complete", "shipped")),
    ("canceled", ("canceled", "cancelled", "duplicate")),
)
_DELIVERY_STATUS = {
    "active": "progress",
    "planned": "todo",
    "shipped": "done",
    "archived": "done",
    "canceled": "canceled",
}
_STATUS_LABELS = {
    "progress": "In Progress",
    "review": "In Review",
    "todo": "Todo",
    "backlog": "Backlog",
    "done": "Done",
    "canceled": "Canceled",
}
# Decisions a work item records.
_WORK_DECISION_STATUSES = LIVE_STATUSES
_WHO_T = (
    "CASE WHEN t.author_kind = 'human' AND t.authority_tier = 'explicit_human' THEN 'person' "
    "WHEN t.author_kind = 'agent' OR t.authority_tier = 'agent_authored' THEN 'agent' "
    "ELSE 'unknown' END"
)
# A link counts on the Work page only while it is in force.
_OPERATIVE_REL = f"r.status NOT IN ({', '.join(repr(s) for s in INACTIVE_REL_STATUSES)})"


def ticket_decisions_sql(
    tickets: Iterable[str], *, operative: bool = False
) -> tuple[str, list[str]] | None:
    """Decisions that belong to these tickets, as a ``registry_decisions`` predicate.

    A decision belongs to a ticket when it names the ticket in its ``ticket``
    field, or the ticket's work item (id: the key in lower case) records it.
    With ``operative`` a rejected or withdrawn ``records`` link does not count.
    ``None`` when no ticket key is given.
    """
    keys = sorted({str(t).strip().upper() for t in tickets if str(t).strip()})
    if not keys:
        return None
    marks = ", ".join("?" for _ in keys)
    in_force = f" AND {_OPERATIVE_REL}" if operative else ""
    return (
        f"(UPPER(ticket) IN ({marks}) OR id IN (SELECT r.target_id FROM "
        f"registry_relationships r WHERE r.type = 'records' AND r.source_id IN ({marks})"
        f"{in_force}))",
        [*keys, *(k.lower() for k in keys)],
    )


def _like(value: str, pattern: str) -> bool:
    if pattern.startswith("%") and pattern.endswith("%"):
        return pattern.strip("%") in value
    return value == pattern


def _like_escape(text: str) -> str:
    """``text`` as a literal inside a ``LIKE ... ESCAPE '!'`` pattern."""
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def is_person_record(obj: dict) -> bool:
    """A person's record: a human author at the explicit_human tier (``_PERSON_SQL``).

    Reviews label, order and score records with this rule, the same one the
    dashboard's who filter uses. A human author at another tier, or an agent
    author at any tier, is not a person's record.
    """
    return obj.get("author_kind") == "human" and obj.get("authority_tier") == "explicit_human"


def _same_person_later(new: dict, old: dict) -> bool:
    """Whether one person made both records, ``new`` after ``old``."""
    if not (is_person_record(new) and is_person_record(old)):
        return False
    who = [_wording.identity(r["decided_by"] or r["author"]) for r in (new, old)]
    # Without the date of a ruling, its row says only when it was entered.
    when = [r["decided_at"] or 0 for r in (new, old)]
    return bool(who[0]) and who[0] == who[1] and when[0] > when[1] > 0


def work_status(obj: dict) -> str:
    """The status group of one work item; ``_WORK_STATUS_SQL`` is the same rule in SQL."""
    name = str(obj.get("status_name") or "").strip().lower()
    for group, patterns in _STATUS_NAME_RULES:
        if any(_like(name, p) for p in patterns):
            return group
    return _DELIVERY_STATUS.get(str(obj.get("delivery_state") or ""), "todo")


def work_status_label(obj: dict) -> str:
    """The ticket's own status name, else the group's name (archived says so)."""
    name = str(obj.get("status_name") or "").strip()
    if name:
        return name
    if obj.get("delivery_state") == "archived":
        return "Archived"
    return _STATUS_LABELS[work_status(obj)]


# History rows of a person's edit of a work's title and description.
WORK_EDIT_SOURCE_TYPE = "work_edit"
# The version of a ticket stored from its filer's copy (``put_work`` with ``linear_issue``).
# Every import has a higher one, also an import that names none, so the next always replaces it.
FILED_VERSION = -1
# In a ticket's ``source_refs``: the Linear timestamp for each planning field a filer
# passed on after the ticket was stored. An import clears it.
VALUES_TIME = "values_updated_at"


def work_text_field(obj: dict) -> str:
    """The field a work's page shows and edits as its description.

    A ticket copied from Linear keeps Linear's description in ``body``. Work
    filed here shows ``body`` when it has one, else its goal, else its summary.
    """
    if obj.get("source_system") == "linear" or obj.get("body"):
        return "body"
    for field in ("goal", "summary"):
        if obj.get(field):
            return field
    return "body"


def work_team(obj: dict) -> str:
    """The team key of a ticket id such as ``ENG-12``; empty for work with no ticket."""
    ticket = str(obj.get("ticket") or "")
    return ticket.split("-", 1)[0] if _TICKET_KEY.fullmatch(ticket) else ""


COMPACT_WORK_FIELDS = (
    "id",
    "ticket",
    "title",
    "status",
    "status_name",
    "team",
    "updated_at",
    "source_url",
)


def compact_work(obj: dict) -> dict:
    """A work item's short fields for a work search; the full record is read by id."""
    return {
        field: work_team(obj) if field == "team" else obj.get(field, "")
        for field in COMPACT_WORK_FIELDS
    }


def _work_status_sql(prefix: str = "") -> str:
    """``work_status`` in SQL. A contains rule uses ``REPLACE``, not ``LIKE '%..%'``:
    the server drivers read a literal ``%`` as a placeholder."""
    name = f"LOWER(TRIM({prefix}status_name))"
    cases = [
        f"WHEN REPLACE({name}, '{p.strip('%')}', '') <> {name} THEN '{group}'"
        if "%" in p
        else f"WHEN {name} = '{p}' THEN '{group}'"
        for group, patterns in _STATUS_NAME_RULES
        for p in patterns
    ]
    cases += [
        f"WHEN {prefix}delivery_state = '{state}' THEN '{group}'"
        for state, group in _DELIVERY_STATUS.items()
    ]
    return f"(CASE {' '.join(cases)} ELSE 'todo' END)"


# Module constants only, so inlining them in SQL is not an injection path.
_WORK_STATUS_SQL = _work_status_sql()
# A simple CASE works out the status group once per row; a searched CASE
# (``WHEN <group> = 'progress'``) worked it out again for every group.
_WORK_STATUS_RANK_SQL = (
    f"(CASE {_WORK_STATUS_SQL} "
    + " ".join(f"WHEN '{g}' THEN {i}" for i, g in enumerate(WORK_STATUSES))
    + f" ELSE {len(WORK_STATUSES)} END)"
)
_TICKET_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


# Ids per ``IN (...)`` read when an importer compares a page with stored rows.
_IN_BATCH = 500


# The labels of a ``scope_changed`` event that name a scope backfill run, or its undo.
_BACKFILL_RUN, _BACKFILL_UNDONE = "backfill_run", "undone_run"
# With the run, the parent of both events: ``registry_source_rev_parent`` finds them by it.
_BACKFILL_PARENT = "scope_backfill:"


class _ScopeMoved(Exception):
    """The decision is no longer as ``Registry.backfill_scope``'s caller last read it."""


class _ConcurrentInsert(Exception):
    """Another writer inserted the same source row first; retry the item."""


def new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(6)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]+", text.lower()) if len(w) > 3}


def _index_words(words: set[str]) -> list[str]:
    """``_words`` as the decision word index stores them: ``[a-z0-9]+``.

    A plain word is looked up as itself. An identifier such as ``get_acl`` is
    indexed as its parts, so it is looked up by every part, short ones
    included (``get``, ``acl``). A run of more than ``MAX_WORD`` letters and
    digits with no underscore (a digest or encoded blob) is not indexed, so
    it cannot match.
    """
    out: set[str] = set()
    for word in words:
        parts = word.split("_")
        if len(parts) == 1:
            if len(word) <= _search_words.MAX_WORD:
                out.add(word)
            continue
        out.update(p for p in parts if p and len(p) <= _search_words.MAX_WORD)
    return sorted(out)


def _word_literals(words: list[str]) -> str:
    """``words`` as SQL string literals, for an ``IN`` list of any length.

    Inlined, not bound, so a long decision stays one statement within every
    driver's bind limit. Only ``[a-z0-9]+`` words are accepted, so a literal
    can hold nothing but letters and digits.
    """
    for word in words:
        if not _INDEX_WORD.fullmatch(word):
            raise ValueError(f"not an index word: {word!r}")
    return ", ".join(f"'{word}'" for word in words)


_TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
_REVIEW_EXCERPT = 6000


def _anchor_applies(anchor: dict, repo: str) -> bool:
    """An anchor with no repo matches the repo under review. A named repo must match."""
    stored = str(anchor.get("repo") or "")
    return not stored or stored.lower() == str(repo or "").lower()


def _hunk_paths(path: str, hunks: dict[str, dict]) -> list[str]:
    """Files in ``hunks`` that this anchor path covers.

    A stored path that ends in ``/`` is a directory prefix. ``src/`` matches
    ``src/apps/perm.py``. Any other path matches that file only.
    """
    if not path:
        return []
    if path.endswith("/"):
        return [name for name in hunks if name.startswith(path)]
    return [path] if path in hunks else []


def _anchors_touched(anchors: list[dict], repo: str, hunks: dict[str, dict]) -> bool:
    """True when an anchor's symbol appears in the diff hunk for its file.

    A path-only anchor matches the file. A symbol anchor matches only when the
    qualified name, or its leaf, appears in that file's hunk text. An anchor
    stored with no repo matches this review's repo when the path matches.
    """
    for anchor in anchors:
        if not _anchor_applies(anchor, repo):
            continue
        name = str(anchor.get("qualified_name") or "")
        leaf = name.rsplit(".", 1)[-1] if name else ""
        for path in _hunk_paths(str(anchor.get("path") or ""), hunks):
            if not name:
                return True
            text = hunks[path].get("text") or ""
            if name in text or (leaf and leaf in text):
                return True
    return False


def _hit_location(obj: dict, hunks: dict[str, dict], repo: str) -> tuple[str, int]:
    for anchor in obj.get("anchors") or []:
        if not _anchor_applies(anchor, repo):
            continue
        name = str(anchor.get("qualified_name") or "")
        leaf = name.rsplit(".", 1)[-1] if name else ""
        for path in _hunk_paths(str(anchor.get("path") or ""), hunks):
            text = (hunks.get(path) or {}).get("text") or ""
            if not name or name in text or (leaf and leaf in text):
                return path, int((hunks.get(path) or {}).get("line") or 1)
    path = next(iter(hunks), "")
    hunk = hunks.get(path) or {}
    return path, int(hunk.get("line") or 1)


def _candidate_rank(obj: dict) -> tuple:
    """Sort key: an explicit human decision outranks an agent decision.

    Lower is stronger. ``author_kind == human`` ranks with ``explicit_human``
    even when the tier column is blank. Confidence breaks remaining ties.
    """
    return (
        authority_rank(obj.get("authority_tier"), obj.get("author_kind")),
        -float(obj.get("confidence") or 0),
    )


def _phrase_in(text: str, phrase: str) -> bool:
    """True when ``phrase`` occurs as a whole phrase. Short titles do not match."""
    cleaned = phrase.strip()
    if len(cleaned) < 4 or not text:
        return False
    return re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", text, re.IGNORECASE) is not None


def _pr_statement(title: str, body: str, hunks: dict[str, dict]) -> str:
    parts = [p for p in (title.strip(), body.strip()) if p]
    tickets = _TICKET_RE.findall(f"{title}\n{body}")
    if tickets:
        parts.append("Linked tickets: " + ", ".join(dict.fromkeys(tickets)))
    excerpt = "\n\n".join(f"# {path}\n{hunk.get('text') or ''}" for path, hunk in hunks.items())
    if len(excerpt) > _REVIEW_EXCERPT:
        excerpt = excerpt[:_REVIEW_EXCERPT]
    if excerpt:
        parts.append(excerpt)
    return "\n\n".join(parts)


def _with_review_sources(statement: str, ticket: str, brief: str, plan: str) -> str:
    """Append a ticket, child brief, or child plan only when that text is non-empty."""
    extras = []
    for label, text in (("Ticket", ticket), ("Child brief", brief), ("Child plan", plan)):
        cleaned = str(text or "").strip()
        if cleaned:
            extras.append(f"{label}:\n{cleaned}")
    if not extras:
        return statement
    if statement:
        return statement + "\n\n" + "\n\n".join(extras)
    return "\n\n".join(extras)


def _chunks(values: list[str], size: int = 500) -> Iterator[list[str]]:
    """Split a long ``IN (...)`` list so it stays under the driver's bind limit."""
    for start in range(0, len(values), size):
        yield values[start : start + size]


def search_kind(kind: str | None = None, kinds: Iterable[str] | None = None) -> str:
    """The one table a search reads, from the kinds a caller names.

    Decisions unless every named kind is another table's. A rule, constraint
    or requirement names a decision.
    """
    named = [*([kind] if kind else []), *(kinds or [])]
    found = list(dict.fromkeys("decision" if k in LEGACY_CLAIM_KINDS else k for k in named))
    if not found or "decision" in found:
        return "decision"
    if found[0] not in KINDS:
        raise RegistryError(f"unknown kind {found[0]!r}")
    return found[0]


class Registry:
    def __init__(
        self,
        db: RegistryDB,
        *,
        judge: Judge | None = None,
        anchor_lookup: AnchorLookup | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.judge = judge
        self.anchor_lookup = anchor_lookup
        self.clock = clock
        # Matches of the last ``keep_rulings`` search that the viewer may read,
        # counted up to ``question_judgments.COUNTED``.
        self.search_total = 0

    # ── rows ──────────────────────────────────────────────────────────

    def _row(self, kind: str, row: tuple) -> dict:
        obj = dict(_tables.DEFAULTS)
        obj.update(zip(_tables.columns(kind), row, strict=True))
        obj["kind"] = kind
        try:
            obj["alternatives"] = json.loads(obj["alternatives"]) if obj["alternatives"] else []
        except ValueError:
            obj["alternatives"] = [obj["alternatives"]]
        try:
            obj["source_refs"] = json.loads(obj["source_refs"]) if obj["source_refs"] else {}
        except ValueError:
            obj["source_refs"] = {}
        return obj

    def _rel(self, row: tuple) -> dict:
        return dict(zip(_REL_COLS, row, strict=True))

    def _get_direct(self, object_id: str) -> dict | None:
        kind = _tables.kind_of_id(object_id)
        if kind is None:
            return None
        key = _tables.work_key(object_id) if kind == "work" else object_id
        rows = self.db.execute(
            f"SELECT {_tables.select_list(kind)} FROM {_tables.table(kind)} WHERE id = ?", (key,)
        )
        return self._row(kind, rows[0]) if rows else None

    def get(self, object_id: str) -> dict:
        """The record with this id, or with an id it had before (a ``reg_`` id, an old ticket).

        While the table split is still copying, a record not copied yet is moved
        now, so a read finds it and a write lands in its table. A read-only
        connection cannot move it and reads it from ``registry_objects``.
        """
        object_id = str(object_id or "")
        obj = self._resolved(object_id)
        if obj is None:
            if not self.db.can_write:
                view = _split.legacy_view(self.db, object_id)
                if view is not None:
                    return self._row(*view)
            else:
                from mira.registry.db import is_unique_violation

                try:
                    _split.move_one(self.db, object_id, now=self.clock())
                except Exception as exc:
                    # Another copy (the background pass, another request) won the
                    # race and moved it; inside a caller's transaction that
                    # aborted it, so only a move in its own transaction recovers.
                    if self.db.in_transaction or not is_unique_violation(exc):
                        raise
                # Look again either way: whoever moved it, it is in its table now.
                obj = self._resolved(object_id)
        if obj is None:
            raise NotFound(f"no registry object {object_id}")
        return obj

    def _resolved(self, object_id: str) -> dict | None:
        obj = self._get_direct(object_id)
        if obj is None:
            current = _split.resolve(self.db, object_id)
            if current == object_id and _tables.kind_of_id(object_id) == "work":
                current = _split.resolve(self.db, _tables.work_key(object_id))
            if current != object_id:
                obj = self._get_direct(current)
        return obj

    def _move_sources(self, system: str, source_ids: Iterable[str]) -> None:
        """Move records still waiting in ``registry_objects`` for these source items."""
        if self.db.can_write:
            _split.move_sources(
                self.db, system, sorted({s for s in source_ids if s}), now=self.clock()
            )

    def current_id(self, object_id: str) -> str:
        """The id a record has now. Unknown ids come back unchanged."""
        try:
            return self.get(object_id)["id"]
        except NotFound:
            return object_id

    def earlier_ids(self, object_id: str) -> list[str]:
        """Ids this record had before; stored source revisions may name it by one of them."""
        return _split.old_ids(self.db, object_id)

    def get_visible(self, object_id: str, access: AccessContext | None) -> dict:
        """``get`` for a caller. An invisible object is ``NotFound``, same words as absent."""
        try:
            obj = self.get(object_id)
        except NotFound:
            raise NotFound(f"no registry object {object_id}") from None
        if not _access.visible(obj, access):
            raise NotFound(f"no registry object {object_id}")
        return obj

    def _confidence(self, obj: dict) -> float:
        """``obj``'s confidence from its current fields (and a learned rule's weight)."""
        score = compute_confidence(
            status=obj["status"],
            author_kind=obj["author_kind"],
            realization=obj["realization"],
            authority_tier=obj["authority_tier"],
        )
        if obj.get("source_system") == "mira_learned_rule":
            rows = self.db.execute(
                "SELECT weight FROM registry_learned_rule_weights WHERE object_id = ?",
                (obj["id"],),
            )
            if rows:
                score = round(score * float(rows[0][0]), 4)
        return score

    def refresh_confidence(self, batch: int = 1000) -> int:
        """Store today's confidence on every row whose stored score is stale.

        Confidence is computed on write, so rows written under an earlier
        formula (approval and age before records; the person weight on any
        human author or explicit_human tier) keep their old score until this
        runs. It changes only ``confidence``, never ``updated_at`` or a
        record's history. Safe to repeat. Returns the number of rows changed.
        """
        changed = 0
        for kind in KINDS:
            after = ""
            while True:
                rows = self._select("id > ? ORDER BY id LIMIT ?", (after, batch), kind=kind)
                if not rows:
                    break
                after = rows[-1]["id"]
                for obj in rows:
                    score = self._confidence(obj)
                    if abs(score - float(obj["confidence"] or 0.0)) > 1e-9:
                        # A write since the read already stored a current score.
                        changed += self.db.execute_rowcount(
                            f"UPDATE {_tables.table(kind)} SET confidence = ? "
                            "WHERE id = ? AND updated_at = ?",
                            (score, obj["id"], obj["updated_at"]),
                        )
        return changed

    def _select_visible(
        self,
        access: AccessContext | None,
        where: str = "1=1",
        params: Iterable = (),
        *,
        kind: str = "decision",
    ) -> list[dict]:
        pred, pparams = _access.visible_sql(access)
        return self._select(f"{pred} AND {where}", [*pparams, *params], kind=kind)

    def _select(
        self, where: str = "1=1", params: Iterable = (), *, kind: str = "decision"
    ) -> list[dict]:
        """Rows of one kind's table. ``where`` may name only that table's columns."""
        rows = self.db.execute(
            f"SELECT {_tables.select_list(kind)} FROM {_tables.table(kind)} WHERE {where}",
            tuple(params),
        )
        return [self._row(kind, r) for r in rows]

    def _select_all(self, where: str = "1=1", params: Iterable = ()) -> list[dict]:
        """Rows of every kind. ``where`` may name only the columns every table stores."""
        return [row for kind in KINDS for row in self._select(where, params, kind=kind)]

    def _write(
        self, obj: dict, *, insert: bool = False, require_visible_repo: bool = False
    ) -> dict:
        """Persist ``obj`` with a freshly computed confidence, in its kind's table."""
        from mira.registry.repository_scope import (
            bind_record,
            ownership_transaction,
            record_visible,
        )

        with ownership_transaction(self.db):
            bind_record(obj)
            if require_visible_repo and not record_visible(obj):
                raise NotFound("no such repository")
            return self._write_bound_record(obj, insert=insert)

    def _write_bound_record(self, obj: dict, *, insert: bool) -> dict:
        now = self.clock()
        obj["updated_at"] = now
        obj["confidence"] = self._confidence(obj)
        cols = _tables.columns(obj["kind"])
        values = []
        for c in cols:
            value = obj[c]
            if c == "alternatives":
                value = json.dumps(value) if value else ""
            elif c == "source_refs":
                value = json.dumps(value, sort_keys=True) if value else ""
            values.append(value)
        name = _tables.table(obj["kind"])
        if insert:
            marks = ", ".join("?" for _ in cols)
            self.db.execute(f"INSERT INTO {name} ({', '.join(cols)}) VALUES ({marks})", values)
        else:
            sets = ", ".join(f"{c} = ?" for c in cols[1:])
            self.db.execute(f"UPDATE {name} SET {sets} WHERE id = ?", [*values[1:], obj["id"]])
        if obj["kind"] == "decision":
            # The word index commits with the write that changed the text.
            _search_words.reindex(self.db, [obj["id"]])
        return obj

    def _blank(self, kind: str, actor: Actor, *, object_id: str = "") -> dict:
        """A new record of ``kind``. Work needs ``object_id``: its ticket key."""
        if kind == "work" and not object_id:
            raise RegistryError("work needs a ticket (such as ABC-123); its ticket is its id")
        now = self.clock()
        obj: dict[str, Any] = dict(_tables.DEFAULTS)
        obj.update(
            id=object_id or new_id(_tables.PREFIXES[kind]),
            kind=kind,
            scope="repo",
            status="recorded",
            realization="stated",
            confidence=0.0,
            author_kind=actor.kind,
            author=actor.sub,
            model=actor.model,
            decided_by=actor.sub,
            decided_at=now,
            basis="statement",
            alternatives=[],
            conflict_check="none",
            created_at=now,
            updated_at=now,
            source_refs={},
        )
        if kind == "work":
            obj["delivery_state"] = "planned"
        return obj

    # ── relationships ─────────────────────────────────────────────────

    def relationships(
        self, object_id: str, *, direction: str = "both", type: str | None = None
    ) -> list[dict]:
        clauses, params = [], []
        if direction in ("out", "both"):
            clauses.append("source_id = ?")
            params.append(object_id)
        if direction in ("in", "both"):
            clauses.append("target_id = ?")
            params.append(object_id)
        where = "(" + " OR ".join(clauses) + ")"
        if type:
            where += " AND type = ?"
            params.append(type)
        rows = self.db.execute(
            f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships WHERE {where} "
            "ORDER BY created_at, id",
            params,
        )
        return [self._rel(r) for r in rows]

    def _add_rel(
        self,
        source_id: str,
        target_id: str,
        type: str,
        actor: Actor,
        *,
        status: str = "active",
        origin: str = "",
        relation: str = "",
        new_clause: str = "",
        existing_clause: str = "",
        corpus_id: str = "",
    ) -> None:
        if type not in RELATIONSHIP_TYPES:
            raise RegistryError(f"unknown relationship type {type!r}")
        if source_id == target_id:
            raise RegistryError("an object cannot link to itself")
        corpus_id = self._edge_corpus(source_id, target_id, corpus_id)
        with self._ancestry_guard(type):
            if type in ANCESTRY_TYPES and status not in INACTIVE_REL_STATUSES:
                self._check_ancestry(source_id, target_id, type)
            self.db.execute(
                f"INSERT INTO registry_relationships ({', '.join(_REL_COLS)}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, ?, ?) "
                "ON CONFLICT (source_id, target_id, type) DO UPDATE SET status = excluded.status, "
                "relation = excluded.relation, new_clause = excluded.new_clause, "
                "existing_clause = excluded.existing_clause, corpus_id = excluded.corpus_id",
                (
                    new_id("rel_"),
                    source_id,
                    target_id,
                    type,
                    status,
                    relation,
                    new_clause,
                    existing_clause,
                    origin,
                    actor.sub,
                    self.clock(),
                    corpus_id,
                    pair_key(source_id, target_id, type),
                ),
            )

    def _edge_corpus(self, source_id: str, target_id: str, requested: str = "") -> str:
        """A relationship's corpus, derived from its endpoints.

        A link touching a protected object is protected by that object's
        corpus, whoever writes it. Links across two corpora are refused.
        """
        found: set[str] = set()
        for oid in (source_id, target_id):
            try:
                corpus = self.get(oid)["corpus_id"]
            except NotFound:
                continue
            if corpus:
                found.add(corpus)
        if requested:
            found.add(requested)
        if len(found) > 1:
            raise RegistryError("a relationship cannot join two corpora")
        return next(iter(found), "")

    def _lock_row(self, object_id: str) -> None:
        """Take the per-object lock inside an already-open transaction."""
        if self.db.server:
            self.db.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (object_id,))

    @contextmanager
    def _object_lock(self, object_id: str) -> Iterator[None]:
        """One transaction per lifecycle change, serialized per object.

        SQLite's ``BEGIN IMMEDIATE`` already serializes writers. PostgreSQL takes
        a transaction-scoped advisory lock on the object id, so two writers
        cannot both allocate the same decision revision.
        """
        with self.db.transaction_holding("SELECT pg_advisory_xact_lock(hashtext(?))", (object_id,)):
            yield

    @contextmanager
    def _object_locks(self, object_ids: Iterable[str]) -> Iterator[None]:
        """``_object_lock`` on each object, in id order so that two callers cannot deadlock."""
        with ExitStack() as held:
            for object_id in sorted(set(object_ids)):
                held.enter_context(self._object_lock(object_id))
            yield

    @contextmanager
    def _ancestry_guard(self, type: str = "supersedes") -> Iterator[None]:
        """Serialize ancestry validation with its write (SQLite: BEGIN IMMEDIATE)."""
        if type not in ANCESTRY_TYPES:
            yield
            return
        with self.db.transaction_holding("SELECT pg_advisory_xact_lock(?)", (_ANCESTRY_LOCK,)):
            yield

    def _ancestry_out(self, node: str) -> list[str]:
        marks = ", ".join("?" for _ in INACTIVE_REL_STATUSES)
        types = ", ".join("?" for _ in ANCESTRY_TYPES)
        rows = self.db.execute(
            f"SELECT target_id FROM registry_relationships WHERE source_id = ? "
            f"AND type IN ({types}) AND status NOT IN ({marks})",
            (node, *ANCESTRY_TYPES, *INACTIVE_REL_STATUSES),
        )
        return [r[0] for r in rows]

    def _check_ancestry(self, source_id: str, target_id: str, type: str) -> None:
        try:
            check_ancestry_edge(source_id, target_id, type, self._ancestry_out)
        except CycleError as exc:
            raise RegistryError(str(exc)) from None

    def _set_rel_status(self, source_id: str, target_id: str, type: str, status: str, by: str):
        with self._ancestry_guard(type):
            if type in ANCESTRY_TYPES and status not in INACTIVE_REL_STATUSES:
                rows = self.db.execute(
                    "SELECT status FROM registry_relationships "
                    "WHERE source_id = ? AND target_id = ? AND type = ?",
                    (source_id, target_id, type),
                )
                if rows and rows[0][0] in INACTIVE_REL_STATUSES:
                    # Reactivating an audit-only edge: it re-enters the DAG.
                    self._check_ancestry(source_id, target_id, type)
            self.db.execute(
                "UPDATE registry_relationships SET status = ?, resolved_by = ?, resolved_at = ? "
                "WHERE source_id = ? AND target_id = ? AND type = ?",
                (status, by, self.clock(), source_id, target_id, type),
            )

    def _linked(
        self, object_id: str, type: str, direction: str = "out", access: Any = _UNFILTERED
    ) -> list[dict]:
        rels = self.relationships(object_id, direction=direction, type=type)
        key = "target_id" if direction == "out" else "source_id"
        out = []
        for rel in rels:
            try:
                obj = self.get(rel[key])
            except NotFound:
                continue
            if access is _UNFILTERED or _access.visible(obj, access):
                out.append(obj)
        return out

    def _get_many(self, object_ids: Iterable[str]) -> dict[str, dict]:
        """``get`` for many ids at once: one query per kind, by the id each was asked by.

        An id found in no table directly (an earlier id, a record not yet moved
        out of ``registry_objects``) falls back to ``get``. Missing ids are left out.
        """
        wanted = list(dict.fromkeys(str(i or "") for i in object_ids))
        by_kind: dict[str, dict[str, str]] = {}
        for object_id in wanted:
            kind = _tables.kind_of_id(object_id)
            if kind is not None:
                key = _tables.work_key(object_id) if kind == "work" else object_id
                by_kind.setdefault(kind, {})[key] = object_id
        found: dict[str, dict] = {}
        for kind, keys in by_kind.items():
            names = list(keys)
            for start in range(0, len(names), _IN_BATCH):
                batch = names[start : start + _IN_BATCH]
                marks = ", ".join("?" for _ in batch)
                for row in self.db.execute(
                    f"SELECT {_tables.select_list(kind)} FROM {_tables.table(kind)} "
                    f"WHERE id IN ({marks})",
                    batch,
                ):
                    obj = self._row(kind, row)
                    found[keys[obj["id"]]] = obj
        for object_id in wanted:
            if object_id not in found:
                try:
                    found[object_id] = self.get(object_id)
                except NotFound:
                    continue
        return found

    def _linked_all(
        self, object_id: str, wanted: Iterable[tuple[str, str]], access: Any = _UNFILTERED
    ) -> dict[tuple[str, str], list[dict]]:
        """``_linked`` for several ``(type, direction)`` pairs in two queries.

        Each list keeps ``_linked``'s order (the link's ``created_at``, then id).
        """
        pairs = list(dict.fromkeys(wanted))
        types = sorted({t for t, _ in pairs})
        out: dict[tuple[str, str], list[dict]] = {pair: [] for pair in pairs}
        if not types:
            return out
        marks = ", ".join("?" for _ in types)
        rels = [
            self._rel(r)
            for r in self.db.execute(
                f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships "
                f"WHERE (source_id = ? OR target_id = ?) AND type IN ({marks}) "
                "ORDER BY created_at, id",
                (object_id, object_id, *types),
            )
        ]
        ends: list[tuple[tuple[str, str], str]] = []
        for rel in rels:
            if rel["source_id"] == object_id and (rel["type"], "out") in out:
                ends.append(((rel["type"], "out"), rel["target_id"]))
            if rel["target_id"] == object_id and (rel["type"], "in") in out:
                ends.append(((rel["type"], "in"), rel["source_id"]))
        objs = self._get_many(other for _, other in ends)
        for pair, other in ends:
            obj = objs.get(other)
            if obj is not None and (access is _UNFILTERED or _access.visible(obj, access)):
                # Each list gets its own copy: callers add fields per list.
                out[pair].append(dict(obj))
        return out

    def visible_relationships(self, object_id: str, access: AccessContext | None) -> list[dict]:
        """Relationships of a visible object whose other endpoint is visible too."""
        out = []
        for rel in self.relationships(object_id):
            other = rel["target_id"] if rel["source_id"] == object_id else rel["source_id"]
            try:
                if _access.visible(self.get(other), access):
                    out.append(rel)
            except NotFound:
                continue
        return out

    def relate(
        self,
        source_id: str,
        target_id: str,
        type: str,
        actor: Actor,
        *,
        status: str = "active",
        new_clause: str = "",
        existing_clause: str = "",
        origin: str = "",
        corpus_id: str = "",
        access: AccessContext | None = None,
    ) -> dict:
        """Record a decision relationship with relation-specific cycle rules.

        ``supersedes`` / ``corrects`` join the ancestry DAG and are refused if
        they would close a cycle through either type. ``compatible_with`` /
        ``conflicts_with`` are symmetric: a B->A submission after A->B joins the
        existing pair (one relationship, both stances kept as evidence) instead
        of creating a second link. Mixed cycles across types are valid.
        """
        self.get_visible(source_id, access)
        self.get_visible(target_id, access)
        if type in ("parent_of", "blocks", "records", "verifies", "belongs_to", *LEGACY_LINK_TYPES):
            raise RegistryError(f"{type} is a work or concept link; use link_work")
        try:
            check_symmetric(source_id, target_id, type)
        except ValueError as exc:
            raise RegistryError(str(exc)) from None
        key = pair_key(source_id, target_id, type)
        if key:
            rows = self.db.execute(
                f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships "
                "WHERE type = ? AND ((source_id = ? AND target_id = ?) "
                "OR (source_id = ? AND target_id = ?))",
                (type, source_id, target_id, target_id, source_id),
            )
            if rows:
                rel = self._rel(rows[0])
                return {**rel, "merged_into_pair": True}
        self._add_rel(
            source_id,
            target_id,
            type,
            actor,
            status=status,
            origin=origin,
            new_clause=new_clause,
            existing_clause=existing_clause,
            corpus_id=corpus_id,
        )
        rows = self.db.execute(
            f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships "
            "WHERE source_id = ? AND target_id = ? AND type = ?",
            (source_id, target_id, type),
        )
        return {**self._rel(rows[0]), "merged_into_pair": False}

    # ── concepts and anchors ──────────────────────────────────────────

    def concept(self, name: str, actor: Actor) -> dict:
        name = name.strip()
        if not name:
            raise RegistryError("concept name is empty")
        found = self._select("LOWER(title) = ?", (name.lower(),), kind="concept")
        if found:
            return found[0]
        obj = self._blank("concept", actor)
        obj.update(title=name, scope="org")
        return self._write(obj, insert=True)

    def _attach_concepts(self, obj: dict, names: Iterable[str], actor: Actor) -> None:
        for name in names:
            if not (name and name.strip()):
                continue
            if _access.is_personal(obj) and not self._select(
                "LOWER(title) = ?", (name.strip().lower(),), kind="concept"
            ):
                # Everyone reads a concept's title, so a Personal decision adds none.
                continue
            self._add_rel(obj["id"], self.concept(name, actor)["id"], "belongs_to", actor)

    def link_anchor(
        self,
        object_id: str,
        anchor: dict,
        actor: Actor,
        access: AccessContext | None = None,
        *,
        owner: OwnerApproval | None = None,
    ) -> dict:
        """Tie an object to a symbol. ``anchor_id`` is the index symbol anchor.

        With ``owner``, the supplied approval evidence is stored with the link.
        """
        obj = self.get_visible(object_id, access)
        object_id = obj["id"]
        repo = str(anchor.get("repo") or obj["repo"] or "").strip()
        path = str(anchor.get("path") or "").strip()
        qname = str(anchor.get("qualified_name") or "").strip()
        anchor_id = str(anchor.get("anchor_id") or "").strip()
        kind = str(anchor.get("symbol_kind") or "").strip()
        from mira.registry.repository_scope import bind_endpoint, record_visible

        platform = bind_endpoint(
            repo,
            anchor.get("repo_platform") or (obj["repo_platform"] if repo == obj["repo"] else ""),
        )
        if not record_visible({"repo": repo, "repo_platform": platform}):
            raise NotFound("no such repository")
        if anchor_id and self.anchor_lookup:
            found = self._resolve_anchor(repo, anchor_id, platform)
            if found:
                path = path or found.get("path", "")
                qname = qname or found.get("qualified_name", "")
                kind = kind or found.get("symbol_kind", "")
        if not _REPO_RE.match(repo):
            raise RegistryError("anchor repo must be owner/name")
        if not path:
            raise RegistryError("anchor needs a path or a resolvable anchor_id")
        self.db.execute(
            "INSERT INTO registry_anchors "
            "(object_id, repo, path, qualified_name, symbol_kind, anchor_id, created_at, "
            "corpus_id, repo_platform) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (object_id, repo, path, qualified_name) DO UPDATE SET "
            "anchor_id = excluded.anchor_id, symbol_kind = excluded.symbol_kind, "
            "repo_platform = excluded.repo_platform",
            (
                object_id,
                repo,
                path,
                qname,
                kind,
                anchor_id,
                self.clock(),
                obj["corpus_id"],
                platform,
            ),
        )
        if owner is not None:
            self._owner_approved(obj, "anchor_linked", actor, owner)
        return {
            "object_id": object_id,
            "repo": repo,
            "repo_platform": platform,
            "path": path,
            "qualified_name": qname,
            "symbol_kind": kind,
            "anchor_id": anchor_id,
        }

    def anchors(self, object_id: str) -> list[dict]:
        return self._anchors_by_id([object_id]).get(object_id, [])

    def _anchors_by_id(self, ids: list[str]) -> dict[str, list[dict]]:
        from mira.registry.repository_scope import endpoint_visible_sql

        visible, params = endpoint_visible_sql()
        found: dict[str, list[dict]] = {}
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            rows = self.db.execute(
                "SELECT object_id, repo, path, qualified_name, symbol_kind, anchor_id, "
                f"repo_platform FROM registry_anchors WHERE object_id IN ({marks}) AND {visible} "
                "ORDER BY repo, path, qualified_name",
                [*batch, *params],
            )
            for object_id, *anchor in rows:
                found.setdefault(object_id, []).append(self._current_anchor(tuple(anchor)))
        return found

    def _current_anchor(self, row: tuple) -> dict:
        """Snapshot row, with the path the index resolves today after a rename."""
        repo, path, qname, kind, anchor_id, platform = row
        out = {
            "repo": repo,
            "repo_platform": platform,
            "path": path,
            "qualified_name": qname,
            "symbol_kind": kind,
            "anchor_id": anchor_id,
            "resolution_status": "",
        }
        if anchor_id and self.anchor_lookup:
            try:
                found = self._resolve_anchor(repo, anchor_id, platform)
            except Exception:
                found = None
            if found:
                out["path"] = found.get("path") or path
                out["qualified_name"] = found.get("qualified_name") or qname
                out["resolution_status"] = found.get("resolution_status", "")
        return out

    def _resolve_anchor(self, repo: str, anchor_id: str, platform: str) -> dict | None:
        resolver = getattr(self.anchor_lookup, "with_platform", None)
        if resolver is not None:
            return resolver(repo, anchor_id, platform)
        return self.anchor_lookup(repo, anchor_id) if self.anchor_lookup else None

    def objects_on_paths(
        self, repo: str, paths: Iterable[str], symbols: Iterable[str] = (), *, platform: str = ""
    ) -> list[str]:
        """Ids of objects anchored to any of ``paths`` or ``symbols`` in ``repo``.

        An anchor stored with an empty repo matches ``repo`` when the path or
        symbol matches. A stored path that ends in ``/`` matches files under it.
        """
        wanted_paths, wanted_symbols = set(paths), set(symbols)
        from mira.registry.repository_scope import endpoint_visible_sql, repository_platforms

        visible, params = endpoint_visible_sql()
        platform_sql = ""
        platform_params = []
        if platform:
            candidates = repository_platforms(repo)
            unbound = (
                " OR repo_platform = '' OR repo_platform IS NULL"
                if not (candidates - {platform})
                else ""
            )
            # An empty-repo anchor applies to every repository, so an untagged
            # one still matches; one tagged with another platform does not.
            platform_sql = (
                " AND ((repo = '' AND (repo_platform = ? OR repo_platform = ''"
                f" OR repo_platform IS NULL)) OR (repo <> '' AND (repo_platform = ?{unbound})))"
            )
            platform_params.extend([platform, platform])
        rows = self.db.execute(
            "SELECT repo, path, qualified_name, symbol_kind, anchor_id, repo_platform, object_id "
            f"FROM registry_anchors WHERE (LOWER(repo) = ? OR repo = '') AND {visible}{platform_sql}",
            [repo.lower(), *params, *platform_params],
        )
        ids: list[str] = []
        for row in rows:
            anchor = self._current_anchor(row[:6])
            path = anchor["path"] or row[1]
            hit = path in wanted_paths or row[1] in wanted_paths
            if not hit and str(path).endswith("/"):
                hit = any(wanted.startswith(path) for wanted in wanted_paths)
            hit = hit or (anchor["qualified_name"] and anchor["qualified_name"] in wanted_symbols)
            if hit and row[6] not in ids:
                ids.append(row[6])
        return ids

    def attach_touchpoints(
        self,
        object_id: str,
        text: str,
        *,
        repo: str = "",
        actor: Actor,
        evidence_id: str = "",
        corpus_id: str = "",
    ) -> None:
        """Anchor paths named in ``text`` and link concepts that already exist.

        This does not create a concept. An unresolved path stays a pending
        anchor. ``repo`` is the source's own repository, or empty when the
        source names none. Text never names it: prose mentions any owner/name.
        """
        from mira.registry.imports import named_paths
        from mira.registry.provenance import ProvenanceStore

        obj = self.get(object_id)
        corpus_id = corpus_id or obj["corpus_id"]
        anchor_repo = repo if _REPO_RE.match(repo or "") else ""
        store = ProvenanceStore(self)
        for path in named_paths(text):
            self.db.execute(
                "INSERT INTO registry_anchors "  # noqa: S608
                "(object_id, repo, path, qualified_name, symbol_kind, anchor_id, created_at, "
                "corpus_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (object_id, repo, path, qualified_name) DO NOTHING",
                (object_id, anchor_repo, path, "", "", "", self.clock(), corpus_id),
            )
            store.add_anchor_evidence(
                object_id,
                corpus_id=corpus_id,
                repository=anchor_repo,
                observed_commit="",
                path=path,
                evidence_id=evidence_id,
                resolution_status="pending",
            )
        rows = self.db.execute("SELECT id, title, corpus_id FROM registry_concepts")
        for concept_id, title, concept_corpus in rows:
            if concept_corpus and concept_corpus != corpus_id:
                continue
            if not _phrase_in(text, str(title or "")):
                continue
            self._add_rel(object_id, concept_id, "belongs_to", actor, corpus_id=corpus_id)

    def concept_members(self, concept: str) -> list[str]:
        rows = self.db.execute(
            "SELECT r.source_id FROM registry_relationships r JOIN registry_concepts c "
            "ON c.id = r.target_id WHERE r.type = 'belongs_to' "
            "AND (c.id = ? OR LOWER(c.title) = ?)",
            (concept, concept.lower()),
        )
        return [r[0] for r in rows]

    def concept_titles(
        self, object_ids: Iterable[str], access: AccessContext | None
    ) -> dict[str, list[str]]:
        """Visible concept titles each object belongs to, in one query, by title."""
        ids = list(dict.fromkeys(object_ids))
        out: dict[str, list[str]] = {i: [] for i in ids}
        if not ids:
            return out
        pred, params = _access.visible_sql(access, "c")
        marks = ", ".join("?" for _ in ids)
        for source_id, title in self.db.execute(
            "SELECT r.source_id, c.title FROM registry_relationships r JOIN registry_concepts c "
            "ON c.id = r.target_id WHERE r.type = 'belongs_to' "
            f"AND r.source_id IN ({marks}) AND {pred} ORDER BY LOWER(c.title)",
            [*ids, *params],
        ):
            out[source_id].append(title)
        return out

    def concepts_touched(
        self,
        *,
        title: str = "",
        body: str = "",
        paths: Iterable[str] = (),
        repo: str = "",
        platform: str = "",
    ) -> list[str]:
        """Concept ids this review should read.

        A concept matches when its title is a phrase in the pull request title,
        body, or a changed path. An approved claim anchored on a touched path
        also contributes each concept it belongs to.
        """
        path_list = [str(path) for path in paths if path]
        blob = "\n".join([str(title or ""), str(body or ""), *path_list])
        found: list[str] = []
        seen: set[str] = set()
        rows = self.db.execute("SELECT id, title FROM registry_concepts")
        for concept_id, concept_title in rows:
            if concept_id in seen:
                continue
            if _phrase_in(blob, str(concept_title or "")):
                seen.add(concept_id)
                found.append(concept_id)
        if path_list:
            for oid in self.objects_on_paths(repo, path_list, platform=platform):
                if not self._select(f"id = ? AND {_REVIEW_LIVE}", (oid,)):
                    continue
                for concept in self._linked(oid, "belongs_to"):
                    concept_id = concept["id"]
                    if concept_id in seen or concept.get("kind") != "concept":
                        continue
                    seen.add(concept_id)
                    found.append(concept_id)
        return found

    # ── writes ────────────────────────────────────────────────────────

    async def put_object(
        self,
        fields: dict,
        actor: Actor,
        *,
        evidence: Evidence | None = None,
        access: AccessContext | None = None,
        save: SaveBudget | None = None,
        confirmed: ConfirmedSave | None = None,
    ) -> dict:
        """Record an object as what happened. Claims run the conflict check against
        people's records at write time and keep any conflict found with the record.

        An agent's claim is labelled at write time: a person's when its quote
        matches what that person said (``decision_evidence.attribute``), else
        the agent's. The label never comes from the body.

        The write ends within ``save``'s limits: ``SaveTimedOut`` means nothing
        was or will be stored. Once it is stored this returns the record, even
        if the check fails or a later step is slow.

        ``confirmed`` is a save that waited for its person's answer
        (``challenges``): its last step commits with the record, or neither does.
        """
        save = save or SaveBudget()
        kind = str(fields.get("kind") or "decision")
        kind = "decision" if kind in LEGACY_CLAIM_KINDS else kind
        try:
            obj, ignored, existing = await self._record_in_time(
                save, kind, fields, actor, evidence, access, confirmed
            )
        except SaveTimedOut:
            blockers.log_later(self.db, save.lock_wait)
            raise
        save.outcome = "existing" if existing else "saved"
        judgments: list[dict] = []
        check_reason = ""
        # A retry of a stored write needs neither: its check ran or is queued.
        if not existing:
            save.request_step("check")
            try:
                if kind in CLAIM_KINDS:
                    obj, judgments, check_reason = await self.check_conflicts(
                        obj, actor, access=access
                    )
                else:
                    async with asyncio.timeout(READ_BACK_SECONDS):
                        obj = await _decision_db_call(self.get, obj["id"])
            except Exception as exc:
                # The record is stored, so its caller must not be told otherwise.
                # A claim stays ``pending`` and the background recheck takes it.
                # Only the type: a database error can quote the record's text.
                logger.warning(
                    "%s is saved; its check did not finish: %s", obj["id"], type(exc).__name__
                )
        judgments = [{k: v for k, v in j.items() if k != "words"} for j in judgments]
        result = {
            "object": obj,
            "conflict_check": obj["conflict_check"],
            # Only what is left after screening. The rest is a note in ``judgments``.
            "conflicts": [j for j in judgments if j.get("action") in ("ask", "stop")],
            "judgments": judgments,
            "ignored_fields": ignored,
        }
        if existing:
            result["existing"] = True
        if check_reason:
            result["conflict_check_reason"] = check_reason
        return result

    async def _record_in_time(self, save: SaveBudget, *args: Any) -> tuple[dict, list[str], bool]:
        """Run ``_record_object`` on a worker and answer by the save's deadline.

        The worker leaves the HTTP event loop free. When time is up, the save is
        given up (it rolls back, or never starts) unless its COMMIT was already
        sent. A COMMIT is cut off ``COMMIT_SECONDS`` after its claim, whenever
        that was and whether or not the caller is still there.
        """
        loop = asyncio.get_running_loop()
        claimed = loop.create_future()

        def wake() -> None:
            if not claimed.done():
                claimed.set_result(None)

        save.on_claim = partial(loop.call_soon_threadsafe, wake)
        save.step("queue")
        record = partial(self._record_object, save, *args)
        future = _decision_db_executor.submit(copy_context().run, record)
        result = asyncio.wrap_future(future)
        result.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            await asyncio.wait(
                {result, claimed},
                timeout=save.remaining(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not result.done():
                if save.abandon():
                    raise SaveTimedOut()
                await asyncio.wait({result}, timeout=save.commit_remaining())
        except BaseException:
            # Out of time, or the caller is gone. Nobody will learn the id, so a
            # save that has not sent its COMMIT must not send it.
            if save.abandon():
                future.cancel()
                # Its waits end by themselves; a dead socket needs help.
                loop.call_later(COMMIT_SECONDS, save.cut)
            else:
                # A stalled COMMIT would keep the connection every write shares.
                loop.call_later(save.commit_remaining(), save.cut)
            raise
        if result.done():
            error = result.exception()
            if error is None:
                return result.result()
            if not (save.committed and save.record):
                raise error
        else:
            save.cut()
            if not (save.committed and save.record):
                raise SaveUnconfirmed(save.object_id)
        return save.record

    def _record_object(self, save: SaveBudget, *args: Any) -> tuple[dict, list[str], bool]:
        """Store the record. Start again, off the connection, while a lock it needs is held."""
        retry = Retry()
        retry.until = save.deadline
        while True:
            try:
                return self._record_once(save, *args)
            except RegistryBusy as exc:
                save.step("db_lock")
                if save.expired or not retry.wait():
                    raise SaveTimedOut() from exc

    def _record_once(
        self,
        save: SaveBudget,
        kind: str,
        fields: dict,
        actor: Actor,
        evidence: Evidence | None,
        access: AccessContext | None,
        confirmed: ConfirmedSave | None = None,
    ) -> tuple[dict, list[str], bool]:
        if kind not in KINDS or kind in IMPORT_ONLY_KINDS:
            raise RegistryError(
                f"kind must be one of {', '.join(k for k in KINDS if k not in IMPORT_ONLY_KINDS)}"
            )
        stored = set(_tables.columns(kind))
        caller_fields = (
            _CALLER_FIELDS | set(plain_text.PLAIN_FIELDS) if kind == "decision" else _CALLER_FIELDS
        )
        ignored = sorted(
            k
            for k in fields
            if k not in caller_fields | _INPUT_ONLY
            or (k in caller_fields and k not in stored and fields[k] not in (None, ""))
        )
        if kind == "work" and fields.get("linear_issue") is not None:
            return self._record_filed_issue(save, fields, actor, evidence, access)
        if kind == "work":
            key = _tables.work_key(str(fields.get("ticket") or ""))
            if not key:
                raise RegistryError("work needs a ticket (such as ABC-123); its ticket is its id")
            unused = sorted(k for k in fields if k != "kind")
            with self.db.save_limits(save):
                existing = self._resolved(key)
                if existing is not None:
                    # One work item per ticket: putting it again returns the one there.
                    # A key its ticket has left still names that ticket's work.
                    return self.get_visible(existing["id"], access), unused, True
            obj = self._blank(kind, actor, object_id=key)
        else:
            obj = self._blank(kind, actor)
        self._fill(obj, fields, actor)
        key = _write_key(fields, obj, actor, evidence) if kind in CLAIM_KINDS else ""
        if confirmed is not None:
            key = confirmed.key
        save.object_id = obj["id"]
        if not key:
            with self.db.save_limits(save):
                try:
                    # The record and who wrote it are saved together, or neither is.
                    with self.db.transaction():
                        new = self._store_new(kind, fields, actor, evidence, access, obj)
                        if confirmed is not None:
                            new = confirmed.finish(new)
                        save.record = new, ignored, False
                except Exception as exc:
                    if kind != "work" or self.db.in_transaction or not is_unique_violation(exc):
                        raise
                    # Another caller created this ticket's work after the read above.
                    return self.get_visible(obj["id"], access), unused, True
            return new, ignored, False
        # Claim the key and save the decision and its provenance atomically.
        # The unique key also serializes competing writes on other connections.
        with self.db.save_limits(save), self.db.transaction():
            claimed = self.db.execute_rowcount(
                "INSERT INTO registry_write_keys (key_sha256, object_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT (key_sha256) DO NOTHING",
                (key, obj["id"], time.time()),
            )
            if not claimed:
                [(object_id,)] = self.db.execute(
                    "SELECT object_id FROM registry_write_keys WHERE key_sha256 = ?", (key,)
                )
                save.object_id = object_id
                save.record = self.get_visible(object_id, access), ignored, True
                return save.record
            stored_obj = self._store_new(kind, fields, actor, evidence, access, obj)
            if confirmed is not None:
                stored_obj = confirmed.finish(stored_obj)
            save.record = stored_obj, ignored, False
        return stored_obj, ignored, False

    def _fill(self, obj: dict, fields: dict, actor: Actor) -> None:
        """Put the caller's fields on a blank record and refuse what may not be stored."""
        for key in _CALLER_FIELDS & obj.keys():
            if fields.get(key) not in (None, ""):
                obj[key] = fields[key]
        if not actor.is_human:
            # An agent's token sub is its session id, not a name. Its record
            # names nobody; readers show the agent from its attribution rows
            # (``provenance.agent_name``), which keep the session id. Cleared
            # after the caller fields, so no caller field can name an author.
            obj.update(author="", decided_by="")
        if isinstance(obj["alternatives"], str):
            obj["alternatives"] = [obj["alternatives"]]
        if _access.is_personal(obj):
            obj["scope_owner"] = _wording.identity(
                actor.owner or (actor.sub if actor.is_human else "")
            )
        self._validate(obj)
        if obj["kind"] in CLAIM_KINDS and not (obj["session"] and obj["branch"]):
            raise RegistryError(f"a {obj['kind']} needs both session and branch")
        if obj["basis"] not in _CALLER_BASES:
            raise RegistryError(f"basis must be one of {', '.join(_CALLER_BASES)}")

    def draft(
        self, fields: dict, actor: Actor, evidence: Evidence | None = None
    ) -> tuple[dict, str, bool]:
        """The decision ``put_object`` would store, its write key, and whether that is taken.

        Stores nothing. Raises what the save would raise about the fields.
        """
        obj = self._blank("decision", actor)
        self._fill(obj, fields, actor)
        key = _write_key(fields, obj, actor, evidence)
        return obj, key, bool(key) and self.write_key_taken(key)

    def write_key_taken(self, key: str) -> bool:
        """Whether a save with this idempotency key is stored."""
        return bool(
            self.db.execute("SELECT 1 FROM registry_write_keys WHERE key_sha256 = ?", (key,))
        )

    def _record_filed_issue(
        self,
        save: SaveBudget,
        fields: dict,
        actor: Actor,
        evidence: Evidence | None,
        access: AccessContext | None,
    ) -> tuple[dict, list[str], bool]:
        """Store a ticket just filed in Linear as the importer would store it.

        Work recorded by hand under the ticket is returned as it is. A ticket stored before,
        by a filer or by the import, takes only the priority and due date of a newer version
        (:meth:`_newer_values`). Decisions in the text are left to the sync, which replaces
        what is stored here.
        """
        from mira.registry.linear import IMPORT_ACTOR, SOURCE_SYSTEM, VALUE_FIELDS, filed_issue

        own = ("kind", "ticket", "linear_issue", "linear_values")
        more = sorted(k for k, v in fields.items() if k not in own and v not in (None, ""))
        if more:
            raise RegistryError(f"linear_issue holds the whole ticket; leave out {', '.join(more)}")
        item, corpus = filed_issue(fields["linear_issue"], access)
        asked = fields.get("linear_values")
        if asked is None:
            asked = list(VALUE_FIELDS)
        if not isinstance(asked, list) or any(name not in list(VALUE_FIELDS) for name in asked):
            raise RegistryError(f"linear_values is a list of {', '.join(VALUE_FIELDS)}")
        # A field that the issue leaves out is not a cleared one.
        given = [name for name in VALUE_FIELDS if name in asked and name in fields["linear_issue"]]
        key = _tables.work_key(item["ticket"])
        if fields.get("ticket") and _tables.work_key(str(fields["ticket"])) != key:
            raise RegistryError("ticket and linear_issue name different tickets")
        save.object_id = key

        def already(held: dict) -> tuple[dict, list[str], bool]:
            work = self.get_visible(held["id"], access)
            if work["id"] != key:
                raise RegistryError(
                    f"this Linear id is already stored as {work['ticket']}, not as {item['ticket']}"
                )
            return work, [], True

        def store() -> tuple[dict, list[str], bool]:
            with self.db.save_limits(save), self.db.transaction():
                # Locked first, so that another write of this ticket is seen whole or not at all.
                self._lock_row(key)
                held = self.by_source(SOURCE_SYSTEM, item["source_id"], "work")
                if held is not None:
                    answer = already(held)
                    return already(held) if self._newer_values(held, item, given) else answer
                held = self._get_direct(key)
                if held is not None:
                    self.get_visible(key, access)  # Says nothing of work the filer cannot see.
                    if not held["source_system"]:
                        return already(held)
                self._must_be_read_next(item)
                # Refuses a key that another source item holds.
                outcome, obj = self._upsert_import(
                    SOURCE_SYSTEM, item, IMPORT_ACTOR, None, "migration", corpus
                )
                if outcome != "created":
                    return already(obj)  # The sync stored it since the read above.
                self._import_links(SOURCE_SYSTEM, item, obj, IMPORT_ACTOR)
                _split.fill_comment_parents(self.db)
                obj = self.get(obj["id"])
                self._record_writer(obj, actor, evidence)
                save.record = obj, [], False
                return save.record

        try:
            return store()
        except _ConcurrentInsert:
            return store()  # The sync stored it after the read above. Its row stands.

    def _must_be_read_next(self, item: dict) -> None:
        """Refuse an issue that the sync would not read, so that nothing would correct it."""
        from mira.registry.linear import walked_from

        if item["source_updated_at"] < walked_from(self.db):
            raise RegistryError(
                "this issue last changed before the Linear sync's last pass; only an "
                "issue that the next pass reads can be stored from a copy"
            )

    def _newer_values(self, work: dict, item: dict, given: list[str]) -> bool:
        """Give ``work`` the ``given`` ones of priority and due date of a newer issue version.

        Its text stays, and so do its version and the time that Linear gave the text. The
        time of these values is noted apart, and an older call that comes late changes
        nothing. The next import of the issue replaces them, also at the version stored.
        """
        from mira.registry.linear import VALUE_FIELDS

        refs = dict(work["source_refs"] or {})
        noted = refs.get(VALUES_TIME)
        if not isinstance(noted, dict):
            # Older copies recorded both fields together.
            noted = dict.fromkeys(VALUE_FIELDS, float(noted or 0))
        updated_at = item["source_updated_at"]
        newer = [
            field
            for field in given
            if updated_at > max(work["source_updated_at"], noted.get(field, 0))
        ]
        if not newer:
            return False
        self._must_be_read_next(item)
        work.update({name: item[name] for field in newer for name in VALUE_FIELDS[field]})
        refs[VALUES_TIME] = noted | dict.fromkeys(newer, updated_at)
        work["source_refs"] = refs
        self._write(work)
        return True

    def _store_new(
        self,
        kind: str,
        fields: dict,
        actor: Actor,
        evidence: Evidence | None,
        access: AccessContext | None,
        obj: dict,
    ) -> dict:
        said = None
        if kind in CLAIM_KINDS:
            obj["conflict_check"] = "pending"
            if actor.is_human:
                obj["authority_tier"] = "explicit_human"
            else:
                said = decision_evidence.attribute(self, fields, evidence, access)
                obj["authority_tier"] = "explicit_human" if said else "agent_authored"
                if said:
                    obj.update(
                        author_kind="human",
                        author=said.author,
                        decided_by=said.author,
                        source_url=said.source_url,
                    )
        if kind == "decision":
            # Whose words the stored text is (``wording``): a person's own call
            # stores what they typed; an agent's text is the agent's, even when
            # it quotes a person.
            if actor.is_human:
                obj.update(
                    wording_source=_wording.HAND_TYPED,
                    typed_by=_wording.identity(actor.owner or actor.sub),
                )
            else:
                obj.update(wording_source=_wording.BOT_STEERING, typed_by="")
            private = list(plain_text.original_fields(obj)) if actor.is_human else []
            if said:
                private.append(said.quote)
            obj.update(plain_text.validate(fields, private=private))
        self._write(obj, insert=True, require_visible_repo=True)
        self._record_writer(obj, actor, evidence)
        self._attach_concepts(obj, fields.get("concepts") or [], actor)
        own = AccessContext(people=frozenset({obj["scope_owner"]} - {""}))
        for anchor in fields.get("anchors") or []:
            self.link_anchor(obj["id"], anchor, actor, own)
        return obj

    def _validate(self, obj: dict) -> None:
        if not str(obj["title"]).strip():
            raise RegistryError("title is required")
        if _access.is_personal(obj):
            if obj["kind"] not in ("decision", "verification_evidence"):
                raise RegistryError("only a decision can be personal")
            if not obj["scope_owner"]:
                raise RegistryError(
                    "a personal decision needs its person: this caller's token names nobody"
                )
        elif obj["scope"] in ("org", "repo"):
            obj["scope_owner"] = ""
        else:
            raise RegistryError("scope must be org, repo or personal")
        if obj["repo"] and not _REPO_RE.match(obj["repo"]):
            raise RegistryError("repo must be owner/name")
        if obj["scope"] == "repo" and not obj["repo"] and obj["kind"] != "concept":
            raise RegistryError("a repo-scoped object needs repo (owner/name)")
        if obj["branch"] and not obj["repo"]:
            raise RegistryError("branch needs repo so PR events can be matched")
        if obj["kind"] == "work" and obj["delivery_state"] not in DELIVERY_STATES:
            raise RegistryError(f"delivery_state must be one of {', '.join(DELIVERY_STATES)}")

    async def put_work(
        self, fields: dict, actor: Actor, access: AccessContext | None = None
    ) -> dict:
        return (await self.put_object({**fields, "kind": "work"}, actor, access=access))["object"]

    @retried()
    def update_work(
        self, work_id: str, fields: dict, actor: Actor, access: AccessContext | None = None
    ) -> dict:
        work_id = self.current_id(work_id)
        with self._object_lock(work_id):
            return self._update_work_locked(work_id, fields, access)

    def _update_work_locked(self, work_id: str, fields: dict, access: AccessContext | None) -> dict:
        obj = self.get_visible(work_id, access)
        if obj["kind"] != "work":
            raise RegistryError(f"{work_id} is not a work object")
        ticket = str(fields.get("ticket") or "").strip()
        if ticket and self.current_id(_tables.work_key(ticket) or ticket) != obj["id"]:
            raise RegistryError("id and ticket name different work; pass only the one you mean")
        if obj["source_system"] == "linear":
            changed = [
                k
                for k in _MIRRORED_WORK_FIELDS
                if fields.get(k) is not None and fields[k] != obj[k]
            ]
            if changed:
                raise RegistryError(
                    f"{work_id} mirrors Linear ticket {obj['ticket']}; Linear is authoritative "
                    f"for {', '.join(changed)}, so change them in Linear"
                )
        for key in ("title", "summary", "goal", "work_scope", "plan", "owner", "delivery_state"):
            if fields.get(key) is not None:
                obj[key] = fields[key]
        self._validate(obj)
        return self._write(obj, require_visible_repo=True)

    def edit_work_text(
        self,
        work_id: str,
        *,
        title: str | None,
        text: str | None,
        base_title: str,
        base_text: str,
        actor: Actor,
        access: AccessContext | None = None,
        linear: Any = None,
    ) -> dict:
        """A person's edit of a ticket's title and description (raw markdown).

        ``base_title`` and ``base_text`` are what the editor loaded. If the text
        there now differs, nothing is written and ``EditConflict`` carries the
        current text, so the person can compare and retry.

        Work created here is stored here. Work copied from Linear is a dual
        write: the edit goes to Linear first (``linear`` is a
        ``LinearIssueWriter``), checked against Linear's current text, and is
        stored only once Linear accepts it, as Linear stored it. Linear stays
        the source of truth: the next sync brings the same text. If Linear
        refuses or does not answer, nothing is stored (``SourceWriteFailed``).

        Each edit leaves an immutable history row naming who made it.
        """
        obj = self.get_visible(self.current_id(work_id), access)
        if obj["kind"] != "work":
            raise RegistryError(f"{work_id} is not a work object")
        if obj["source_system"] not in ("", "linear"):
            # Only Linear has a write-back; a copy edited here would be two sources of truth.
            raise RegistryError(f"{work_id} is copied from {obj['source_system']}; edit it there")
        field = work_text_field(obj)
        new_title = obj["title"] if title is None else str(title).strip()
        new_text = obj[field] if text is None else str(text)
        if not new_title:
            raise RegistryError("title is required")
        title_changed = new_title != base_title
        text_changed = new_text != base_text
        if not (title_changed or text_changed):
            return obj
        if obj["source_system"] == "linear" and linear is None:
            raise SourceWriteFailed(
                "this ticket is copied from Linear, and Linear writes are not configured "
                "here (LINEAR_SYNC_API_KEY); nothing was saved"
            )
        # The lock is held through the Linear round trip, so a second save of the
        # same ticket waits, then reads this one's text from Linear and gets
        # EditConflict instead of overwriting it. A Linear ticket is compared
        # with Linear, its source of truth: the copy here may lag until the
        # next sync, and a retry from Linear's text must go through.
        with self._object_lock(obj["id"]):
            fresh = self.get(obj["id"])
            if obj["source_system"] != "linear" and (
                fresh[field] != base_text or fresh["title"] != base_title
            ):
                raise EditConflict(
                    "this ticket changed since you opened the editor",
                    {"title": fresh["title"], "text": fresh[field]},
                )
            if obj["source_system"] == "linear":
                new_title, new_text = self._write_work_text_to_linear(
                    obj,
                    linear,
                    title=new_title if title_changed else None,
                    text=new_text if text_changed else None,
                    base_title=base_title,
                    base_text=base_text,
                )
            before = {"title": fresh["title"], "text": fresh[field]}
            fresh["title"], fresh[field] = new_title, new_text
            self._validate(fresh)
            self._write(fresh)
            self._record_work_edit(fresh, field, before, actor)
        return fresh

    @staticmethod
    def _write_work_text_to_linear(
        obj: dict,
        linear: Any,
        *,
        title: str | None,
        text: str | None,
        base_title: str,
        base_text: str,
    ) -> tuple[str, str]:
        """Check Linear still holds the editor's base, write the edit, return Linear's copy."""
        from mira.registry.linear import LinearError

        try:
            now = linear.issue_text(obj["source_id"])
        except LinearError as exc:
            raise SourceWriteFailed(f"could not read the ticket from Linear: {exc}") from None
        if now["description"] != base_text or now["title"] != base_title:
            raise EditConflict(
                f"{obj['ticket']} changed in Linear since you opened the editor",
                {"title": now["title"], "text": now["description"]},
            )
        try:
            stored = linear.update_issue_text(obj["source_id"], title=title, description=text)
        except LinearError as exc:
            raise SourceWriteFailed(str(exc)) from None
        return stored["title"] or (title if title is not None else base_title), stored[
            "description"
        ]

    def _record_work_edit(self, obj: dict, field: str, before: dict, actor: Actor) -> None:
        """An immutable history row: the new text, who wrote it, and what it replaced."""
        from mira.registry.provenance import ProvenanceStore, SourceRevision, sha256_text

        now = self.clock()
        ProvenanceStore(self).record_revision(
            SourceRevision(
                "registry",
                WORK_EDIT_SOURCE_TYPE,
                obj["id"],
                original_text=obj[field],
                source_labels={
                    "editor": actor.sub,
                    "editor_kind": actor.kind,
                    "field": field,
                    "changed": [
                        name
                        for name, was, now_ in (
                            ("title", before["title"], obj["title"]),
                            (field, before["text"], obj[field]),
                        )
                        if was != now_
                    ],
                    "title": obj["title"],
                    "previous_title": before["title"],
                    "previous_sha256": sha256_text(before["text"]),
                    "written_to": obj["source_system"] or "registry",
                    "at": now,
                    "nonce": secrets.token_hex(4),
                },
                source_updated_at=now,
            ),
            corpus=(obj["corpus_id"], obj["policy_version"]),
        )

    def work_edits(self, work_id: str) -> list[dict]:
        """Who edited this work's title or description here, and when, oldest first."""
        rows = self.db.execute(
            "SELECT source_labels, observed_at FROM registry_source_revisions "
            "WHERE source_system = 'registry' AND source_type = ? AND source_id = ? "
            "ORDER BY observed_at, evidence_id",
            (WORK_EDIT_SOURCE_TYPE, work_id),
        )
        out = []
        for labels, at in rows:
            try:
                data = json.loads(labels) if labels else {}
            except ValueError:
                data = {}
            out.append(
                {
                    "editor": data.get("editor", ""),
                    "editor_kind": data.get("editor_kind", ""),
                    "field": data.get("field", ""),
                    "changed": list(data.get("changed") or [data.get("field", "")]),
                    "written_to": data.get("written_to", ""),
                    "at": float(at or 0),
                }
            )
        return out

    def link_work(
        self,
        work_id: str,
        target_id: str,
        type: str,
        actor: Actor,
        access: AccessContext | None = None,
        *,
        owner: OwnerApproval | None = None,
    ) -> dict:
        """Link work to a decision, child work, or dependency.

        With ``owner``, the supplied approval evidence is stored with the link.
        """
        work, target = self.get_visible(work_id, access), self.get_visible(target_id, access)
        work_id, target_id = work["id"], target["id"]
        type = LEGACY_LINK_TYPES.get(type, type)
        if type not in WORK_LINKS:
            raise RegistryError(f"work link type must be one of {', '.join(WORK_LINKS)}")
        source_kind, target_kinds = WORK_LINKS[type]
        if work["kind"] != source_kind:
            raise RegistryError(f"{work_id} is a {work['kind']}, not work")
        if target["kind"] not in target_kinds:
            raise RegistryError(f"{type} links work to {' or '.join(target_kinds)}")
        if (
            type in _MIRRORED_WORK_LINKS
            and work["source_system"] == "linear"
            and target["source_system"] == "linear"
        ):
            raise RegistryError(
                f"{work['ticket']} and {target['ticket']} are Linear tickets; Linear is "
                f"authoritative for {type} between them, so link them in Linear"
            )
        self._check_work_link(work_id, target_id, type, access)
        self._add_rel(work_id, target_id, type, actor)
        if owner is not None:
            words = self._owner_approved(work, "work_linked", actor, owner)
            stance = (
                "linked on signed-in session quote"
                if isinstance(owner, SignedInSessionQuote)
                else "linked on owner's words"
            )
            self._rel_receipt(work_id, target_id, type, actor, stance, words)
        if type == "records":
            # A decision linked to a ticket's work follows the ticket's pull request.
            self.follow_tickets_of([work_id])
        return {"source_id": work_id, "target_id": target_id, "type": type}

    def _check_work_link(
        self, source_id: str, target_id: str, type: str, access: Any = _UNFILTERED
    ) -> None:
        if type == "parent_of":
            parents = [
                r
                for r in self.relationships(target_id, direction="in", type="parent_of")
                if r["source_id"] != source_id
            ]
            if parents:
                parent = parents[0]["source_id"]
                if access is not _UNFILTERED and not self._visible_id(parent, access):
                    raise RegistryError(f"{target_id} already has a parent")
                raise RegistryError(f"{target_id} already has parent {parent}")
            if self._reaches(target_id, source_id, "parent_of"):
                raise RegistryError("that parent link would make a cycle")
        if type == "blocks" and self._reaches(target_id, source_id, "blocks"):
            raise RegistryError("that dependency would make a blocks cycle")

    def _reaches(self, start: str, goal: str, type: str) -> bool:
        return reaches(
            start,
            goal,
            lambda node: [
                r["target_id"] for r in self.relationships(node, direction="out", type=type)
            ],
        )

    @retried()
    def put_evidence(self, fields: dict, actor: Actor, access: AccessContext | None = None) -> dict:
        """Record a verification result for one or more decisions at a revision.

        ``requirement_ids`` is the name from before requirements were decisions.
        """
        named = list(fields.get("decision_ids") or fields.get("requirement_ids") or [])
        if not named:
            raise RegistryError("evidence must name at least one decision")
        # Held until the evidence is written, so that its audience is still theirs then.
        with self._object_locks([self.get_visible(rid, access)["id"] for rid in named]):
            return self._put_evidence_locked(named, fields, actor, access)

    def _put_evidence_locked(
        self, named: list[str], fields: dict, actor: Actor, access: AccessContext | None
    ) -> dict:
        decision_ids = []
        audiences = set()
        for rid in named:
            target = self.get_visible(rid, access)
            if target["kind"] != "decision":
                raise RegistryError(f"{rid} is not a decision")
            decision_ids.append(target["id"])
            audiences.add(target["scope_owner"] if _access.is_personal(target) else "")
        if len(audiences) > 1:
            raise RegistryError("record evidence for a personal decision on its own")
        scope_owner = audiences.pop()
        result = str(fields.get("result") or "")
        if result not in EVIDENCE_RESULTS:
            raise RegistryError(f"result must be one of {', '.join(EVIDENCE_RESULTS)}")
        for key in ("tested_revision", "method"):
            if not str(fields.get(key) or "").strip():
                raise RegistryError(f"evidence needs {key}")
        obj = self._blank("verification_evidence", actor)
        obj.update(
            title=fields.get("title") or f"{fields['method']} at {fields['tested_revision'][:12]}",
            summary=fields.get("summary") or "",
            repo=fields.get("repo") or "",
            repo_platform=fields.get("repo_platform") or "",
            scope=_access.PERSONAL if scope_owner else "repo" if fields.get("repo") else "org",
            scope_owner=scope_owner,
            tested_revision=fields["tested_revision"],
            method=fields["method"],
            result=result,
            artifact_url=fields.get("artifact_url") or "",
            source_url=fields.get("artifact_url") or "",
            session=fields.get("session") or "",
            ticket=fields.get("ticket") or "",
        )
        self._validate(obj)
        self._write(obj, insert=True, require_visible_repo=True)
        self._record_writer(obj, actor)
        for rid in decision_ids:
            self._add_rel(obj["id"], rid, "verifies", actor)
        return obj

    def _record_writer(self, obj: dict, actor: Actor, evidence: Evidence | None = None) -> str:
        """Store who wrote a new record: a ``registry_write`` revision and its attribution.

        ``decision_author`` is the token's caller with its model, client and
        session. For an agent, ``invoking_actor`` is the person whose agent it
        is, when the token's issuer named them (the ``owner`` claim) or a
        trusted session chain did. Nothing else supplies an owner: without one
        there is no ``invoking_actor`` row and the dashboard says "unknown owner".
        """
        from mira.registry import attribution as attr
        from mira.registry.provenance import ProvenanceStore, SourceRevision

        now = self.clock()
        session, session_pointer = actor.session, "/token/session"
        owner, owner_pointer = actor.owner, "/token/owner"
        if evidence is not None:
            if not session:
                session, session_pointer = evidence.session, "/_meta/decisionEvidence/session"
            if not owner:
                owner, owner_pointer = evidence.subject, "/_meta/decisionEvidence/subject"
        labels = {
            "event": "write",
            "object_id": obj["id"],
            "kind": obj["kind"],
            "actor": f"{actor.kind}:{actor.sub}",
            "model": actor.model,
            "owner": owner,
            "client": actor.client,
            "session": session,
            "at": now,
        }
        store = ProvenanceStore(self)
        eid, _ = store.record_revision(
            SourceRevision(
                "registry",
                "registry_write",
                obj["id"],
                f"write: {obj['kind']} {obj['id']} by {actor.kind}:{actor.sub}",
                source_labels=labels,
                source_created_at=now,
                source_version=str(now),
            ),
            corpus=(obj["corpus_id"], obj["policy_version"]),
        )
        revision = int(obj.get("decision_revision") or 0)
        reason = "authenticated registry caller (dashboard session or verified JWT)"
        author = attr.Attribution("decision_author", eid, obj["id"], revision, reason=reason)
        author.set(
            "actor_kind", "human" if actor.is_human else "bot", "stated", pointer="/token/kind"
        )
        author.set("original_identity", actor.sub, "stated", pointer="/token/sub")
        author.set(
            "normalized_identity", f"registry-actor:{actor.sub}", "stated", pointer="/token/sub"
        )
        if actor.model:
            attr.set_model(author, actor.model, pointer="/token/model")
        elif not actor.is_human:
            author.unknown("original_model", "the token named no model")
        if actor.client:
            author.set("original_client", actor.client, "stated", pointer="/token/client")
            client = attr.normalize_client(actor.client)
            if client:
                author.set(
                    "client_interface",
                    client,
                    "inferred",
                    pointer="/token/client",
                    reason=attr.NORMALIZATION_VERSION,
                )
        else:
            author.unknown("original_client", "the token named no client")
        if session:
            author.set("source_session_id", session, "stated", pointer=session_pointer)
        author.set("occurred_at", now, "stated", pointer="/source_labels/at")
        rows = [author]
        if not actor.is_human and owner:
            invoker = attr.Attribution(
                "invoking_actor",
                eid,
                obj["id"],
                revision,
                reason="the person the token's issuer says this agent acts for",
            )
            invoker.set("actor_kind", "human", "stated", pointer=owner_pointer)
            invoker.set("original_identity", owner, "stated", pointer=owner_pointer)
            if session:
                invoker.set("source_session_id", session, "stated", pointer=session_pointer)
            rows.append(invoker)
        store.record_attributions(rows, corpus_id=obj["corpus_id"])
        return eid

    # ── conflict check ────────────────────────────────────────────────

    def conflict_candidates(self, obj: dict, access: Any = _UNFILTERED) -> tuple[list[dict], int]:
        """Live claims to judge against ``obj`` and how many were left out.

        See ``_lexical_conflict_candidates``. With Jev enabled, human decisions
        it flags may also take slots that nothing else needs, and up to
        ``JEV_EXTRA_CANDIDATES`` places after the last slot.
        """
        ranked, remainder, screen = self._lexical_conflict_candidates(obj, access)
        if screen is None or screen.request is None:
            return ranked, remainder
        call = jev.Call("conflict")
        flagged = jev.rank(*screen.request, call=call)
        return self._merge_screen(obj, screen, flagged, call)

    def _merge_screen(
        self, obj: dict, screen: _JevScreen, flagged: list[str], call: jev.Call
    ) -> tuple[list[dict], int]:
        if call.outcome == "ok":
            merged, remainder = screen.merge(flagged)
        else:
            merged = screen.ranked
            remainder = max(0, screen.remainder - len(screen.covered))
        # The trial measures what this call found. A carried comparison may
        # be selected without a score from the latest ranking.
        added = [r["id"] for r in merged[len(screen.ranked) :] if r["id"] in call.scores]
        jev_records.conflict(self, call, obj["id"], added)
        return merged, remainder

    async def _conflict_candidates_async(
        self, obj: dict, access: AccessContext, kept: dict[str, tuple[str, str]], run: _RecheckPass
    ) -> _RecheckSelection | None:
        """Choose background candidates and record a successful screen before judging."""
        ranked, remainder, screen = await asyncio.to_thread(
            self._candidates_aside, obj, access, True, kept
        )
        if screen is None:
            return _RecheckSelection(ranked, remainder)
        if screen.request is None:
            return _RecheckSelection(
                ranked, max(0, remainder - len(screen.covered)), screen.covered
            )
        call = jev.Call("conflict")
        token, state, instruction, public, budget = screen.request
        flagged = await jev.rank_async(token, state, instruction, public, budget, call)
        merged, remainder = self._merge_screen(obj, screen, flagged, call)
        if call.outcome != "ok":
            return _RecheckSelection(merged, remainder, screen.covered)
        selected = [cand["id"] for cand in merged[len(ranked) :]]
        # Keep eligible earlier selections, including any that did not fit
        # this pass and any whose verdict can cover lexical overflow later.
        remembered = list(dict.fromkeys([*screen.eligible_previous, *selected]))
        if remembered != screen.previous and not await _finish_in_thread(
            self._remember_jev_candidates, run, obj, remembered
        ):
            return None
        return _RecheckSelection(
            merged, remainder, screen.covered, deferred=len(screen.carried) > len(selected)
        )

    def _lexical_conflict_candidates(
        self,
        obj: dict,
        access: Any = _UNFILTERED,
        screen_jev: bool = True,
        kept: dict[str, tuple[str, str]] | None = None,
    ) -> tuple[list[dict], int, _JevScreen | None]:
        """Live claims to judge against ``obj``, how many were left out, and a Jev request.

        Shared-anchor and shared-concept candidates come first and count toward
        the cap. Live explicit_human records the caller may read fill the
        remaining slots next, ranked by word overlap, so an agent record that
        contradicts a person is judged even with no anchor or concept. Legacy
        org rules take any slots still free, also ranked by word overlap.
        Each candidate's ``found_by`` names the step that found it. A shared
        record never meets a Personal one here (``access.comparable_sql``).
        """
        legacy_live = f"{_LIVE} AND {_LEGACY_ONLY}"
        audience, owners = _access.comparable_sql(obj)
        own = self.anchors(obj["id"])
        anchor_ids: list[str] = []
        for a in own:
            anchor_ids += self.objects_on_paths(
                a["repo"], [a["path"]], [a["qualified_name"]] if a["qualified_name"] else []
            )
        concept_ids: list[str] = []
        for c in self._linked(obj["id"], "belongs_to"):
            concept_ids += self.concept_members(c["id"])

        ranked: list[dict] = []
        seen = {obj["id"]}
        for found_by, group in (("anchor", anchor_ids), ("concept", concept_ids)):
            batch = []
            for oid in group:
                if oid in seen:
                    continue
                seen.add(oid)
                where = f"id = ? AND {_TOUCH_LIVE} AND {audience}"
                cand = (
                    self._select(where, (oid, *owners))
                    if access is _UNFILTERED
                    else self._select_visible(access, where, (oid, *owners))
                )
                batch += [{**c, "found_by": found_by} for c in cand]
            ranked += sorted(batch, key=_candidate_rank)
        left_out = {c["id"] for c in ranked[MAX_CANDIDATES:]}
        remainder = len(left_out)
        ranked = ranked[:MAX_CANDIDATES]
        mine = _words(f"{obj['title']} {obj['summary']} {obj['body']}")
        humans, dropped = self._human_word_candidates(
            mine, seen, MAX_CANDIDATES - len(ranked), access, obj
        )
        remainder += dropped
        seen.update(c["id"] for c in humans)
        ranked += [{**c, "found_by": "word"} for c in humans]
        if len(ranked) < MAX_CANDIDATES:
            org = [
                c for c in self._select(f"scope = 'org' AND {legacy_live}") if c["id"] not in seen
            ]
            org.sort(
                key=lambda c: (
                    -len(mine & _words(f"{c['title']} {c['summary']} {c['body']}")),
                    -c["confidence"],
                )
            )
            org = [c for c in org if mine & _words(f"{c['title']} {c['summary']} {c['body']}")]
            free = MAX_CANDIDATES - len(ranked)
            ranked += [{**c, "found_by": "org_rule"} for c in org[:free]]
        if not screen_jev:
            return ranked, remainder, None
        screen = self._jev_screen(
            obj, access, ranked, remainder, seen, left_out, _index_words(mine), kept
        )
        return ranked, remainder, screen

    def _jev_screen(
        self,
        obj: dict,
        access: Any,
        ranked: list[dict],
        remainder: int,
        seen: set[str],
        left_out: set[str],
        words: list[str],
        kept: dict[str, tuple[str, str]] | None,
    ) -> _JevScreen | None:
        """A Jev request for human decisions that ``ranked`` does not hold.

        Flagged records take only slots that no candidate uses and the extra
        places after them, so no anchor, concept, word-matched human or legacy
        org rule is ever displaced. ``left_out`` holds the shared-anchor and
        shared-concept records past the cap.
        """
        token = jev.key()
        if access is _UNFILTERED:
            return None
        # A retry can still credit matching saved verdicts after the key is removed.
        previous = _recheck_state.jev_candidates(self.db, obj["id"]) if kept is not None else []
        if not token and not previous:
            return None
        where, params = self._live_human_where(access, obj)
        taken = {obj["id"], *(r["id"] for r in ranked)}
        pool = {}
        request = None
        if token:
            extra = self._select(
                f"{where} ORDER BY created_at DESC, id LIMIT ?",
                [*params, jev.POOL_SIZE + len(taken)],
            )
            pool = {r["id"]: r for r in extra if r["id"] not in taken}
            pool = dict(list(pool.items())[: jev.POOL_SIZE])
            public = _wording.public_records(self.db, [obj, *pool.values()]) if pool else []
            if len(public) >= 2 and public[0].get("id") == obj["id"]:
                request = (token, jev.excerpt(public[0]), jev.CONFLICT, public[1:], 0.45)
        if request is None and not previous:
            return None
        eligible_previous = []
        carried = []
        answered = {}
        if previous:
            by_id = {}
            for at in range(0, len(previous), CANDIDATE_CHUNK):
                chunk = previous[at : at + CANDIDATE_CHUNK]
                marks = ", ".join("?" for _ in chunk)
                eligible = self._select(f"{where} AND id IN ({marks})", [*params, *chunk])
                by_id.update((r["id"], r) for r in eligible if r["id"] != obj["id"])
            eligible_previous = [oid for oid in previous if oid in by_id]
            outside = {oid: row for oid, row in by_id.items() if oid not in taken}
            assert kept is not None
            inputs = self._judge_inputs(obj, [row for oid, row in outside.items() if oid in kept])
            answered = {
                oid: digest for oid, digest in inputs.items() if kept.get(oid, ("",))[0] == digest
            }
            if token:
                carried = [
                    oid for oid in eligible_previous if oid in outside and oid not in answered
                ]
            pool.update(outside)
        # Selectable records that ``remainder`` already counts: past the cap by anchor or
        # concept, with a stale word index, or word matches that found no slot.
        counted = left_out & pool.keys()
        if words:
            pool_ids = list(pool)
            for at in range(0, len(pool_ids), CANDIDATE_CHUNK):
                chunk = pool_ids[at : at + CANDIDATE_CHUNK]
                marks = ", ".join("?" for _ in chunk)
                in_pool, ids = f"{where} AND id IN ({marks})", [*params, *chunk]
                stale = set(self._stale_word_ids(in_pool, ids, seen))
                counted |= stale
                if len(ranked) >= MAX_CANDIDATES:
                    matches, _ = self._rank_word_matches(
                        words, seen | stale, len(chunk), in_pool, ids
                    )
                    counted.update(matches)
        return _JevScreen(
            request=request,
            ranked=ranked,
            remainder=remainder,
            pool=pool,
            counted=counted,
            carried=carried,
            previous=previous,
            eligible_previous=eligible_previous,
            covered={oid: digest for oid, digest in answered.items() if oid in counted},
        )

    def live_candidate_chunks(self, obj: dict) -> Iterator[list[dict]]:
        """Every live claim sharing an anchor, ticket or concept with ``obj``.

        The owner-correction pass judges all of them, agent records included,
        and earlier records of the same ticket join the shared-anchor group.
        Nothing is capped or ranked away: rows arrive in chunks of
        ``CANDIDATE_CHUNK`` ids, one query per chunk. Ticket and concept
        members are keyset-paged in the database with the live, kind and corpus
        filter applied first, so an inactive id is never loaded. Each claim is
        yielded once: only the live ids already yielded are remembered, and
        every one of them is judged anyway. A Personal claim is never yielded.
        """
        live = f"status = 'recorded' AND corpus_id = ? AND {_access.SHARED_SQL}"
        seen = {obj["id"]}

        def rows(ids: Iterable[str]) -> Iterator[list[dict]]:
            fresh = [oid for oid in dict.fromkeys(ids) if oid not in seen]
            for at in range(0, len(fresh), CANDIDATE_CHUNK):
                chunk = fresh[at : at + CANDIDATE_CHUNK]
                marks = ", ".join("?" for _ in chunk)
                found = self._select(f"id IN ({marks}) AND {live}", (*chunk, obj["corpus_id"]))
                seen.update(o["id"] for o in found)
                if found:
                    yield found

        def paged(sql: str, params: tuple) -> Iterator[list[dict]]:
            """Live ids from ``sql`` (selecting ``o.id``), one keyset page at a time."""
            last = ""
            while True:
                page = [
                    r[0]
                    for r in self.db.execute(
                        f"{sql} AND o.id > ? ORDER BY o.id LIMIT ?",
                        (*params, last, CANDIDATE_CHUNK),
                    )
                ]
                if not page:
                    return
                last = page[-1]
                yield from rows(page)
                if len(page) < CANDIDATE_CHUNK:
                    return

        for a in self.anchors(obj["id"]):
            yield from rows(
                self.objects_on_paths(
                    a["repo"], [a["path"]], [a["qualified_name"]] if a["qualified_name"] else []
                )
            )
        live_o = "o.status = 'recorded' AND o.corpus_id = ?"
        if obj.get("ticket"):
            # A ticket's live claims, never the corpus, read one page at a time.
            yield from paged(
                f"SELECT o.id FROM registry_decisions o WHERE o.ticket = ? AND {live_o}",
                (obj["ticket"], obj["corpus_id"]),
            )
        for c in self._linked(obj["id"], "belongs_to"):
            # Same membership rule as concept_members, paged and live-filtered in SQL.
            yield from paged(
                "SELECT o.id FROM registry_relationships r "
                "JOIN registry_concepts c ON c.id = r.target_id "
                "JOIN registry_decisions o ON o.id = r.source_id "
                "WHERE r.type = 'belongs_to' "
                f"AND (c.id = ? OR LOWER(c.title) = ?) AND {live_o}",
                (c["id"], c["id"].lower(), obj["corpus_id"]),
            )

    @retried()
    def owner_supersede(
        self,
        new_id: str,
        old_id: str,
        actor: Actor,
        *,
        reason: str,
        new_revision: int,
        old_revision: int,
        still: Callable[[dict, dict], bool],
    ) -> str:
        """An owner correction replaces ``old_id`` now, with no click.

        Writes an active ``supersedes`` link with its evidence and changes only
        the old record's status. Nothing is deleted. Both records are locked and
        re-read. Returns ``stale`` when either no longer holds, ``changed`` when
        either is no longer at the judged revision or ``still(new, old)`` fails
        (the verdict was about other text or another author), else ``superseded``.
        """
        first, second = sorted((new_id, old_id))
        with self._object_lock(first), self._object_lock(second):
            new, old = self.get(new_id), self.get(old_id)
            if new["status"] not in LIVE_STATUSES or old["status"] not in LIVE_STATUSES:
                return "stale"
            if (
                new["decision_revision"] != new_revision
                or old["decision_revision"] != old_revision
                or not still(new, old)
            ):
                return "changed"
            with self._ancestry_guard():
                self._add_rel(new_id, old_id, "supersedes", actor, status="active")
                self._rel_receipt(new_id, old_id, "supersedes", actor, reason)
                self._replace(old, actor)
        return "superseded"

    @retried()
    def owner_conflict(
        self,
        new_id: str,
        old_id: str,
        actor: Actor,
        *,
        new_revision: int,
        old_revision: int,
        still: Callable[[dict, dict], bool],
        relation: str,
        new_clause: str,
        existing_clause: str,
    ) -> str:
        """Record a ``conflicts_with`` finding for a person to answer, on fresh rows.

        Both records are locked in id order and re-read, as in
        :meth:`owner_supersede`. Returns ``stale`` when either no longer holds,
        ``changed`` when either moved off its judged revision or
        ``still(new, old)`` fails, ``answered`` when a person already answered
        this link (it is never reopened), else ``conflict``.
        """
        first, second = sorted((new_id, old_id))
        with self._object_lock(first), self._object_lock(second):
            new, old = self.get(new_id), self.get(old_id)
            if new["status"] not in LIVE_STATUSES or old["status"] not in LIVE_STATUSES:
                return "stale"
            if (
                new["decision_revision"] != new_revision
                or old["decision_revision"] != old_revision
                or not still(new, old)
            ):
                return "changed"
            if self._conflict_answered(new_id, old_id):
                return "answered"
            self._add_rel(
                new_id,
                old_id,
                "conflicts_with",
                actor,
                status="active",
                relation=relation,
                new_clause=new_clause,
                existing_clause=existing_clause,
            )
        return "conflict"

    async def check_conflicts(
        self, obj: dict, actor: Actor, *, access: AccessContext | None = None
    ) -> tuple[dict, list[dict], str]:
        """The write-time check. It never waits on a seat model turn.

        An in-process judge gets ``WRITE_JUDGE_TIMEOUT_SECONDS`` in total. A seat
        judge is not called. Anything left unjudged is saved ``pending`` with
        reason ``queued``, and the background recheck, woken now, records the
        verdicts on the decision.
        """
        deadline = time.monotonic() + _WRITE_CHECK_SECONDS
        object_id = obj["id"]
        judgments: list[dict] = []
        reason = self._handed_over(obj)
        remainder = 0
        # Hand over only to a recheck that can reach a model; otherwise say
        # the check timed out, as the write always did.
        can_queue = self.judge is not None and background_judging_enabled(self.judge)
        late = QUEUED if can_queue else "timeout"
        overrun = ("pending", QUEUED) if can_queue else ("partial", "timeout")
        try:
            async with asyncio.timeout(
                max(
                    0,
                    min(
                        WRITE_JUDGE_TIMEOUT_SECONDS,
                        deadline - _WRITE_CHECK_SAVE_SECONDS - time.monotonic(),
                    ),
                )
            ):
                candidates: list[dict] = []
                if not reason:
                    # Reserve the entire write window for the normal candidates.
                    candidates, remainder, _ = await _decision_db_call(
                        self._candidates_aside, obj, access, False
                    )
                if candidates and self.judge is None:
                    reason = "no_model_available"
                    logger.info(
                        "Registry conflict judge count=0 outcome=no_model_available duration_s=0"
                    )
                elif candidates and self.judge is not None and defers_from_write(self.judge):
                    reason = QUEUED
                elif candidates:
                    reason = await self._judge_write_candidates(obj, candidates, judgments)
                    if reason == "timeout":
                        reason = late
                # The recheck asks Jev, also when every usual slot is taken.
                if not reason and can_queue and jev.key():
                    reason = QUEUED
        except TimeoutError:
            reason = late
        status, reason = _check_status(reason, bool(judgments), remainder)

        save = asyncio.create_task(
            _decision_db_call(
                partial(self._save_conflict_check, overrun=overrun),
                object_id,
                actor,
                judgments,
                status,
                deadline,
                reason,
            )
        )
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                saved = await asyncio.shield(save)
        except TimeoutError:
            # The decision is already recorded. Let the queued save finish even
            # if the DB is locked, and return its ID without asking for a retry.
            def log_failure(done: asyncio.Task) -> None:
                if not done.cancelled() and (error := done.exception()) is not None:
                    logger.error("Could not save conflict check for %s", object_id, exc_info=error)
                elif not done.cancelled():
                    _wake_recheck()

            save.add_done_callback(log_failure)
            return {**obj, "conflict_check": overrun[0]}, judgments, overrun[1]
        # Without ``expect`` the save always writes a row.
        assert saved is not None
        if saved["conflict_check"] != status:
            reason = overrun[1]
        if reason == QUEUED:
            _wake_recheck()
        return saved, judgments, reason

    def _handed_over(self, obj: dict) -> str:
        """The write check's reason when no candidate could change it, else "".

        The recheck looks the candidates up itself. To rank people's decisions here
        too only slowed the searches beside the save.
        """
        if self._judge_is_elsewhere(obj):
            return PRIVATE
        # Without Jev, a record with no candidates is done at once.
        if self.judge is not None and defers_from_write(self.judge) and jev.key():
            return QUEUED
        return ""

    def _candidates_aside(self, *args: Any) -> tuple[list[dict], int, _JevScreen | None]:
        """``_lexical_conflict_candidates`` on a pooled read connection.

        Ranking people's decisions can take a second. On the shared connection every
        other save, renewal and review write waited for it.
        """
        with self.db.reader() as db:
            reader = Registry(
                db, judge=self.judge, anchor_lookup=self.anchor_lookup, clock=self.clock
            )
            return reader._lexical_conflict_candidates(*args)

    def _judge_is_elsewhere(self, obj: dict) -> bool:
        """Whether judging ``obj`` would show a Personal decision to another person's computer."""
        return (
            _access.is_personal(obj)
            and self.judge is not None
            and judges_on_workstation(self.judge)
        )

    async def _judge_write_candidates(
        self, obj: dict, candidates: list[dict], judgments: list[dict]
    ) -> str:
        """Judge a write's ``candidates`` in order, one write slot each, until one fails."""
        assert self.judge is not None
        judge = judge_for_write(self.judge)
        for cand in candidates:
            if not _write_judge_slots.acquire(blocking=False):
                reason = "capacity_exhausted"
                logger.info("Registry conflict judge count=0 outcome=%s duration_s=0", reason)
                return reason
            try:
                judgment, reason = await self._judge_candidate(
                    obj, cand, judge, WRITE_JUDGE_TIMEOUT_SECONDS, _decision_db_call
                )
            finally:
                _write_judge_slots.release()
            if judgment is None:
                return reason
            judgments.append(judgment)
        return ""

    async def _judge_candidate(
        self,
        obj: dict,
        cand: dict,
        judge: Judge,
        timeout: float,
        db_call: Callable[..., Any],
        admit: Callable[[], bool] | None = None,
    ) -> tuple[dict | None, str]:
        """One judgment by ``judge``, or None and the reason there is none.

        ``admit`` records the call itself, or returns False to refuse it.
        """
        object_id = obj["id"]
        judgment: dict | None = None
        reason = ""
        started = time.monotonic()
        outcome = "cancelled"
        try:
            if admit is None:
                session = str(obj.get("session") or "")
                await db_call(self._record_prompt, session, object_id, cand["id"])
            elif not await db_call(admit):
                reason = outcome = _NOT_ADMITTED
                return None, reason
            async with asyncio.timeout(timeout):
                verdict = await judge(obj, cand)
            # Write responses have always omitted the model's confidence.
            judgment = {
                "existing_id": cand["id"],
                "existing_title": cand["title"],
                **{key: verdict[key] for key in ("relation", "new_clause", "existing_clause")},
            }
            if verdict["relation"] != "none":
                judgment["screening"] = verdict.get("screening")
            # What it read. Either record can change before the verdict is saved.
            judgment["words"] = _screening.digest(obj, cand)
            jev_records.judged(self, object_id, cand, verdict["relation"])
            outcome = "ok"
        except ServerJudgeDisabled:
            reason = outcome = "disabled"
        except TimeoutError:
            reason = outcome = "timeout"
        except (UnreadableJudgment, KeyError, TypeError):
            reason = outcome = "unreadable_answer"
        except LLMError as exc:
            reason = outcome = _JUDGE_ERROR_REASONS.get(exc.code, "judge_error")
        except Exception:
            reason = outcome = "judge_error"
        finally:
            logger.info(
                "Registry conflict judge count=%d outcome=%s duration_s=%.3f",
                int(outcome not in {"disabled", "no_model_available", _NOT_ADMITTED}),
                outcome,
                time.monotonic() - started,
            )
        return (None, reason) if reason else (judgment, "")

    @retried()
    def _save_conflict_check(
        self,
        object_id: str,
        actor: Actor,
        judgments: list[dict],
        status: str,
        deadline: float,
        reason: str = "",
        expect: Callable[[dict], bool] | None = None,
        overrun: tuple[str, str] = ("pending", QUEUED),
        finish: Callable[[], None] | None = None,
    ) -> dict | None:
        """Save the verdicts' ``conflicts_with`` links, then the check and its reason.

        With ``expect``, nothing is saved (and None returned) unless the current
        row still passes it, read under the decision's lock. ``finish`` runs in
        the same transaction, after the check is saved.
        """
        with self._object_lock(object_id):
            if expect is not None and not expect(self.get(object_id)):
                return None
            for judgment in judgments:
                if self._stands(object_id, judgment):
                    self._link_conflict(object_id, judgment, actor)
                else:
                    # The judge read other words than the records have now: judge them again.
                    status, reason = overrun
            if time.monotonic() >= deadline:
                # The write ran out of time: the recheck judges it again.
                status, reason = overrun
            saved = self._set_conflict_check(object_id, status, reason)
            if finish is not None:
                finish()
        # Ticket realization depends on the saved check. Follow after releasing
        # this decision's lock because the ticket can also update other decisions.
        if saved["ticket"] and object_id in self.follow_tickets_of([object_id], repo=saved["repo"]):
            return self.get(object_id)
        return saved

    def _stands(self, object_id: str, judgment: dict) -> bool:
        """Whether both records still say what the judge read.

        This locks no row of the other record: a save that holds the ownership lock may want
        it. An edit right after this is still seen, because the verdict keeps the judged words.
        """
        ids = (object_id, judgment["existing_id"])
        return judgment["words"] == _screening.digest(*map(self.get, ids))

    def _conflict_answered(self, new_id: str, old_id: str) -> bool:
        return any(
            r["target_id"] == old_id and r["status"] != "active"
            for r in self.relationships(new_id, direction="out", type="conflicts_with")
        )

    def _link_conflict(self, object_id: str, judgment: dict, actor: Actor) -> None:
        """Screen a verdict that found a conflict. Link it only when a person should see it.

        One that a person already answered is never opened again.
        """
        if judgment["relation"] == "none":
            # An open link stays: only a person clears it.
            _screening.compatible(
                self.db, object_id, judgment["existing_id"], judgment["words"], self.clock()
            )
            return
        outcome = self._screened(object_id, judgment)
        judgment["action"], judgment["step"] = outcome
        if outcome.action != "note" and not self._conflict_answered(
            object_id, judgment["existing_id"]
        ):
            self._add_rel(
                object_id,
                judgment["existing_id"],
                "conflicts_with",
                actor,
                status="active",
                relation=judgment["relation"],
                new_clause=judgment["new_clause"],
                existing_clause=judgment["existing_clause"],
            )

    def _screened(self, object_id: str, judgment: dict) -> _screening.Outcome:
        """How the conflict of two records ends. What the steps say is kept with the pair.

        The stored outcome never depends on the decision checks' switch, so turning them
        off releases what only they held.

        The newest word of one person wins, so their older record is no conflict, unless it is
        a protected rule or prohibits exactly this. Only a person marks a record as replaced.
        """
        new, old = self.get(object_id), self.get(judgment["existing_id"])
        steps = judgment.get("screening")
        newest = _same_person_later(new, old)
        said = _screening.answered(self.db, old["id"], judgment["new_clause"], self._whose(new))
        outcome = _screening.screen(steps, replaced=newest, answer=said)
        stored = _screening.settled(steps, newest, said)
        if stored.action != "note" and not self._is_human(old):
            # A protected rule keeps its name: with the checks on it holds the work.
            step = stored.step if stored.step in _screening.PROTECTED else "agent_record"
            stored = _screening.Outcome("note", step)
            if not decision_checks.on():
                outcome = stored
        words = judgment.get("words") or _screening.digest(new, old)
        # One that only the switch holds stays a note when it was one while the switch was off.
        before = _screening.outcomes(self.db, new["id"]).get(old["id"])
        kept = before is not None and before.noted and before.words == words
        # A protected rule, and a conflict that nobody could screen, hold work once it is on.
        held = stored.step in (*_screening.PROTECTED, "not_screened")
        if kept and not held and outcome.step == "checks_on" and stored.action == "note":
            outcome = stored
        noted = (kept or not decision_checks.on()) and outcome.action == "note" and not held
        _screening.save(
            self.db, new["id"], old["id"], stored, self.clock(), words=words, noted=noted
        )
        return outcome

    @retried()
    def _set_conflict_check(self, object_id: str, value: str, reason: str = "") -> dict:
        """Write only the check result onto the current row (the judge may take a while)."""
        with self._object_lock(object_id):
            obj = self.get(object_id)
            obj["conflict_check"] = value
            saved = self._write(obj)
            self.db.execute(
                "UPDATE registry_decisions SET conflict_check_reason = ? WHERE id = ?",
                (reason, object_id),
            )
            return saved

    def conflict_check_reason(self, object_id: str) -> str:
        rows = self.db.execute(
            "SELECT conflict_check_reason FROM registry_decisions WHERE id = ?", (object_id,)
        )
        return str(rows[0][0]) if rows else ""

    # ── background conflict recheck ───────────────────────────────────

    def _unfinished_check(self) -> tuple[str, tuple]:
        """SQL true for a live decision whose check the recheck still has to finish."""
        checks = ", ".join("?" for _ in _RECHECK_STATUSES)
        reasons = ", ".join("?" for _ in RECHECK_REASONS)
        # A write's ``pending`` with blank reason may still be in flight; only
        # ``queued`` marks a check the write handed over.
        return (
            f"{_LIVE} "
            f"AND ((conflict_check IN ({checks}) AND conflict_check_reason IN ({reasons})) "
            "OR (conflict_check = 'pending' AND conflict_check_reason = ?) "
            "OR (conflict_check = 'pending' AND conflict_check_reason = '' "
            "AND updated_at < ?))",
            (
                *_RECHECK_STATUSES,
                *RECHECK_REASONS,
                QUEUED,
                self.clock() - STALE_PENDING_SECONDS,
            ),
        )

    def _recheck_queue(self, limit: int) -> list[str]:
        """Unfinished decisions that are due: fresh writes first, then oldest first."""
        where, params = self._unfinished_check()
        rows = self.db.execute(
            f"SELECT id FROM registry_decisions WHERE {where} "  # noqa: S608
            "AND NOT EXISTS (SELECT 1 FROM registry_conflict_rechecks r "
            "WHERE r.object_id = registry_decisions.id AND r.retry_at > ?) "
            # Fresh writes first, so a backlog of retries never delays them.
            "ORDER BY CASE WHEN conflict_check = 'pending' THEN 0 ELSE 1 END, "
            "created_at, id LIMIT ?",
            (*params, self.clock(), limit),
        )
        return [r[0] for r in rows]

    def _recheck_waiting(self) -> int:
        """Every unfinished decision, due or not."""
        where, params = self._unfinished_check()
        rows = self.db.execute(
            f"SELECT COUNT(*) FROM registry_decisions WHERE {where}",  # noqa: S608
            params,
        )
        return int(rows[0][0])

    async def recheck_conflicts(self, limit: int = RECHECK_BATCH) -> dict:
        """Judge the candidates that a decision's conflict check left unanswered.

        Each record is compared only with candidates its own corpus may read.
        Every verdict is saved as it lands, and a later pass asks only what has
        no verdict yet. A database lease allows one pass at a time across all
        servers, with one judgment open. A pass stops, and says why in
        ``stopped``, when a write is judging or a search is reading, when the
        hourly call limit is reached, when several candidates in a row got no
        answer, or when no model can be reached.
        """
        counts: dict[str, Any] = {
            "picked": 0,
            "finished": 0,
            "over_cap": 0,
            "unfinished": 0,
            "waiting": 0,
            "stopped": "",
        }
        if self.judge is None or not self.db.can_write:
            return counts
        claim = asyncio.create_task(asyncio.to_thread(_recheck_state.claim_lease, self.db))
        try:
            owner = await asyncio.shield(claim)
        except asyncio.CancelledError:
            # The claim still runs in its thread: free what it gets.
            if late := await claim:
                await asyncio.to_thread(_recheck_state.release_lease, self.db, late)
            raise
        if owner is None:
            counts["stopped"] = "other_pass"
            counts["waiting"] = await asyncio.to_thread(self._recheck_waiting)
            self._log_recheck(counts)
            return counts
        run = _RecheckPass(owner)
        try:
            await asyncio.to_thread(self._sweep_rechecks, run)
            await asyncio.to_thread(self._queue_changed_conflicts)
            for object_id in await asyncio.to_thread(self._recheck_queue, limit):
                if await self._recheck_must_stop(run):
                    break
                counts["picked"] += 1
                outcome = await self._recheck_one(object_id, run)
                if outcome in counts:
                    counts[outcome] += 1
                # At the hourly limit, a record with saved verdicts can still finish.
                if run.stopped not in ("", "hourly_limit"):
                    break
            counts["waiting"] = await asyncio.to_thread(self._recheck_waiting)
        finally:
            await asyncio.to_thread(_recheck_state.release_lease, self.db, owner)
        counts["stopped"] = run.stopped
        self._log_recheck(counts)
        return counts

    @staticmethod
    def _log_recheck(counts: dict[str, Any]) -> None:
        if counts["picked"] or counts["waiting"]:
            logger.info(
                "Registry conflict recheck picked=%d finished=%d over_cap=%d unfinished=%d "
                "waiting=%d stopped=%s",
                counts["picked"],
                counts["finished"],
                counts["over_cap"],
                counts["unfinished"],
                counts["waiting"],
                counts["stopped"] or "no",
            )

    async def _recheck_must_stop(self, run: _RecheckPass, *, judging: bool = False) -> bool:
        """Checked before every record, and with ``judging`` before every judge call.

        Sets ``run.stopped`` when it must not go on. Only a judge call needs
        room under the hourly limit.
        """
        if _foreground_busy():
            run.stopped = "foreground"
            return True
        if not await asyncio.to_thread(self._holds_lease, run):
            return True
        if judging and await asyncio.to_thread(_recheck_state.limit_reached, self.db):
            run.stopped = "hourly_limit"
            return True
        return False

    def _judge_inputs(self, obj: dict, candidates: list[dict]) -> dict[str, str]:
        """Each candidate's digest of what the judge would read for it now."""
        assert self.judge is not None
        rows = [obj, *candidates]
        if judge_of_public(judge_for_write(self.judge)) is not None:
            rows = _wording.public_records(self.db, rows)
        return {row["id"]: _recheck_state.input_hash(rows[0], row) for row in rows[1:]}

    def _recheck_start(self, object_id: str) -> dict | None:
        """The record, unless its check was settled since the pass chose it."""
        obj = self._get_direct(object_id)
        where, params = self._unfinished_check()
        due = self.db.execute(
            f"SELECT 1 FROM registry_decisions WHERE id = ? AND {where}",  # noqa: S608
            (object_id, *params),
        )
        return obj if due else None

    def _holds_lease(self, run: _RecheckPass) -> bool:
        """Renew the pass's lease, or stop the pass because another one took it over.

        Inside a transaction the renewal locks the lease until the commit, so no
        other pass can take over between this check and the writes that follow.
        """
        if _recheck_state.renew_lease(self.db, run.owner):
            return True
        run.stopped = "lease_lost"
        return False

    def _sweep_rechecks(self, run: _RecheckPass) -> None:
        """Drop the rows of settled records, unless another pass took over."""
        with self.db.transaction():
            if self._holds_lease(run):
                _recheck_state.sweep(self.db, *self._unfinished_check())

    def _changed_conflicts(self, obj: dict) -> list[dict]:
        """The other record of each open conflict of ``obj`` whose words changed since screening."""
        screened = _screening.outcomes(self.db, obj["id"])
        ids = [
            r["target_id"] for r in self._open_conflicts(obj["id"]) if r["target_id"] in screened
        ]
        if not ids:
            return []
        audience, owners = _access.comparable_sql(obj)
        marks = ", ".join("?" for _ in ids)
        found = self._select_visible(
            self._recheck_access(obj),
            f"id IN ({marks}) AND {_TOUCH_LIVE} AND {audience}",
            (*ids, *owners),
        )
        return [
            {**old, "found_by": "conflict"}
            for old in found
            if screened[old["id"]].words != _screening.digest(obj, old)
        ]

    def _queue_changed_conflicts(self) -> None:
        """Take up a finished check again when a record of one of its open conflicts changed.

        An edit of the older record alone does not touch the check of the newer one.
        """
        for object_id in _screening.changed(self.db):
            try:
                self._queue_changed(object_id)
            except RegistryBusy:
                continue  # The next pass sees it again.

    @retried()
    def _queue_changed(self, object_id: str) -> None:
        with self._object_lock(object_id):
            obj = self.get(object_id)
            check = (obj["conflict_check"], self.conflict_check_reason(object_id))
            if (
                (check[0] == "done" or check == ("partial", "candidate_limit"))
                and obj["status"] in LIVE_STATUSES
                and not self._judge_is_elsewhere(obj)
                and self._changed_conflicts(obj)
            ):
                self._set_conflict_check(object_id, "pending", QUEUED)

    def _prepare_pair(self, obj: dict, cand: dict) -> tuple[Judge, str] | None:
        """A judge for this one pair and the digest of exactly what it will read.

        None when either record changed since it was looked up.
        """
        if not self._pair_unchanged(obj, cand):
            return None
        assert self.judge is not None
        judge = judge_for_write(self.judge)
        inner = judge_of_public(judge)
        if inner is None:
            return judge, _recheck_state.input_hash(obj, cand)
        new, existing = _wording.public_records(self.db, [obj, cand])

        async def judge_these(_new: dict, _existing: dict) -> dict:
            return await inner(new, existing)

        return judge_these, _recheck_state.input_hash(new, existing)

    def _pair_unchanged(self, obj: dict, cand: dict) -> bool:
        record, candidate = self._get_direct(obj["id"]), self._get_direct(cand["id"])
        return (
            record is not None
            and candidate is not None
            and _same_check(obj, record)
            and _same_statement(cand, candidate)
        )

    def _hold_rows(self, ids: Iterable[str]) -> bool:
        """Lock these decisions' rows until the commit. False when one is gone or in use.

        A row lock stops every writer, also an import that takes no
        ``_object_lock``. It never waits: a save can hold one of these rows and
        want the other, so waiting here could deadlock with it. SQLite allows
        one writer at a time and needs no lock.
        """
        wanted = sorted(set(ids))
        if not self.db.server or not wanted:
            return True
        for at in range(0, len(wanted), CANDIDATE_CHUNK):
            chunk = wanted[at : at + CANDIDATE_CHUNK]
            marks = ", ".join("?" for _ in chunk)
            rows = self.db.execute(
                f"SELECT id FROM registry_decisions WHERE id IN ({marks}) "  # noqa: S608
                "ORDER BY id FOR UPDATE SKIP LOCKED",
                chunk,
            )
            if len(rows) != len(chunk):
                return False
        return True

    def _still_reads(self, obj: dict, cand: dict, digest: str) -> bool:
        """Whether the judge would read the same text for this pair now, and until the commit."""
        return (
            self._hold_rows((obj["id"], cand["id"]))
            and self._pair_unchanged(obj, cand)
            and self._judge_inputs(obj, [cand])[cand["id"]] == digest
        )

    def _admit_call(self, run: _RecheckPass, obj: dict, cand: dict, digest: str) -> bool:
        """Record one judge call, unless it must not start any more.

        The last check before the text leaves: the lease, the hourly limit, the
        pair and foreground work are read in the transaction that records the
        call. The pair is locked, so an edit or a corpus move lands before this
        check, which then refuses the call, or after the call was recorded.
        """
        with self.db.transaction():
            if not self._holds_lease(run):
                return False
            if _recheck_state.limit_reached(self.db):
                run.stopped = "hourly_limit"
                return False
            if not self._still_reads(obj, cand, digest):
                return False
            if _foreground_busy():
                run.stopped = "foreground"
                return False
            self._record_prompt(str(obj.get("session") or ""), obj["id"], cand["id"])
        return True

    @staticmethod
    def _recheck_access(obj: dict) -> AccessContext:
        """What the record's own corpus, and a Personal record's own person, may read."""
        corpus = str(obj.get("corpus_id") or "")
        person = obj["scope_owner"] if _access.is_personal(obj) else ""
        return AccessContext(
            principal=RECHECK_ACTOR.sub,
            purpose="read",
            corpus_ids=frozenset({corpus}) if corpus else frozenset(),
            people=frozenset({person} - {""}),
        )

    async def _recheck_one(self, object_id: str, run: _RecheckPass) -> str:
        """``finished``, ``over_cap``, ``unfinished``, or ``skipped`` (due again at once)."""
        obj = await asyncio.to_thread(self._recheck_start, object_id)
        if obj is None:
            return "skipped"
        kept = await asyncio.to_thread(_recheck_state.verdicts, self.db, object_id)
        if run.stopped == "hourly_limit" and not kept:
            # It would need a call, so do not search its candidates for nothing.
            return "skipped"
        selection = await self._conflict_candidates_async(obj, self._recheck_access(obj), kept, run)
        if selection is None:
            return "skipped"
        # The usual lookup may leave out a record that this one is in conflict with.
        changed = await asyncio.to_thread(self._changed_conflicts, obj)
        chosen = {cand["id"] for cand in selection.candidates}
        candidates = [
            *(cand for cand in changed if cand["id"] not in chosen),
            *selection.candidates,
        ]
        elsewhere = self._judge_is_elsewhere(obj)
        inputs = await asyncio.to_thread(self._judge_inputs, obj, candidates)
        answered = {oid: digest for oid, digest in selection.covered.items() if oid not in inputs}
        answered.update(
            (oid, digest) for oid, digest in inputs.items() if kept.get(oid, ("",))[0] == digest
        )
        reason = ""
        for cand in candidates:
            if cand["id"] in answered:
                continue
            if elsewhere:
                reason = PRIVATE
                break
            if await self._recheck_must_stop(run, judging=True):
                return "unfinished" if reason else "skipped"
            pair = await asyncio.to_thread(self._prepare_pair, obj, cand)
            if pair is None:
                # One of the two changed meanwhile: look both up again.
                return "unfinished" if reason else "skipped"
            judge, digest = pair
            judgment, failed = await self._judge_candidate(
                obj,
                cand,
                judge,
                RECHECK_JUDGE_TIMEOUT_SECONDS,
                asyncio.to_thread,
                partial(self._admit_call, run, obj, cand, digest),
            )
            if failed == _NOT_ADMITTED:
                return "unfinished" if reason else "skipped"
            if judgment is not None:
                run.unanswered = 0
                if not await _finish_in_thread(
                    self._keep_verdict, run, obj, cand, judgment, digest
                ):
                    return "unfinished" if reason else "skipped"
                answered[cand["id"]] = digest
                continue
            # At once, so that neither a crash nor any way out of this turn lets
            # the next pass ask the same slow candidate first.
            if failed in RECHECK_REASONS and not await _finish_in_thread(
                self._put_off, run, object_id, bool(reason)
            ):
                return "unfinished"
            reason = reason or failed
            run.unanswered += 1
            if failed in ("disabled", "no_model_available"):
                run.stopped = failed
            elif run.unanswered >= RECHECK_STOP_AFTER:
                run.stopped = f"repeated_{failed}"
            if run.stopped:
                break
        if selection.deferred and not reason:
            if not await _finish_in_thread(self._put_off, run, object_id, False):
                return "unfinished"
            reason = "capacity_exhausted"
        status, reason = _check_status(reason, bool(answered), selection.remainder)
        retried = reason in RECHECK_REASONS and status != "done"
        saved = await asyncio.to_thread(
            self._save_conflict_check,
            object_id,
            RECHECK_ACTOR,
            [],
            status,
            float("inf"),
            reason,
            lambda now: self._holds_lease(run) and self._answers_hold(obj, answered, now),
            # With the status, so that no later pass's rows can be deleted.
            finish=None if retried else partial(_recheck_state.forget, self.db, object_id),
        )
        if retried:
            return "unfinished"
        if saved is None:
            return "skipped"
        return {"": "finished", "candidate_limit": "over_cap"}.get(reason, "unfinished")

    def _answers_hold(self, obj: dict, answered: dict[str, str], now: dict) -> bool:
        """Whether every verdict still fits what both records say, until the commit.

        Not when a candidate left the live records or the record's corpus.
        """
        from mira.registry.repository_scope import try_ownership_lock

        # Saving the check needs the ownership lock too. While a repository switch
        # holds it (on MySQL, any save), waiting for it with these rows held
        # could deadlock, so the next pass finishes the check.
        if not try_ownership_lock(self.db) or not self._hold_rows((now["id"], *answered)):
            return False
        now = self.get(now["id"])
        if not _same_check(obj, now):
            return False
        access = self._recheck_access(now)
        current = [self._get_direct(candidate_id) for candidate_id in answered]
        live = [
            c
            for c in current
            if c is not None and c["status"] in LIVE_STATUSES and _access.visible(c, access)
        ]
        return self._judge_inputs(now, live) == answered

    @retried()
    def _remember_jev_candidates(self, run: _RecheckPass, obj: dict, selected: list[str]) -> bool:
        """Keep the selection while this pass owns the lease and the check is unchanged."""
        oid = obj["id"]
        with self._object_lock(oid):
            if not self._holds_lease(run) or not self._hold_rows((oid,)):
                return False
            current = self._get_direct(oid)
            if current is None or not _same_check(obj, current):
                return False
            _recheck_state.remember_jev(self.db, oid, selected)
        return True

    @retried()
    def _put_off(self, run: _RecheckPass, object_id: str, same_turn: bool) -> bool:
        """Save a failed record's retry time, unless another pass took over."""
        with self.db.transaction():
            if not self._holds_lease(run):
                return False
            _recheck_state.put_off(self.db, object_id, self.clock(), same_turn=same_turn)
        return True

    @retried()
    def _keep_verdict(
        self, run: _RecheckPass, obj: dict, cand: dict, judgment: dict, digest: str
    ) -> bool:
        """Save one verdict and its conflict link.

        Not when either record or its public wording changed, or when another
        pass took over.
        """
        with self._object_lock(obj["id"]):
            if not self._holds_lease(run) or not self._still_reads(obj, cand, digest):
                return False
            # A "none" leaves an older link of this pair open on purpose: a clean
            # verdict never removes a conflict link, only a person clears it.
            self._link_conflict(obj["id"], judgment, RECHECK_ACTOR)
            _recheck_state.keep_verdict(
                self.db, obj["id"], cand["id"], digest, judgment["relation"], self.clock()
            )
        return True

    def unresolved(self, obj: dict, access: Any = _UNFILTERED) -> list[str]:
        """Open conflicts on this live record. A merge with any is ``merged_with_conflict``.

        A conflict is open while its ``conflicts_with`` finding is active (no
        person answered keep or supersede) and the record it names is a live
        person's record. A Personal record never counts against a shared one,
        whose realization everybody reads. With ``access`` (a caller's view), blockers on objects
        the caller cannot see are left out, so no hidden id is ever named.
        """
        return self._unresolved_by_id([obj], access).get(obj["id"], [])

    def _unresolved_by_id(self, objects: list[dict], access: Any) -> dict[str, list[str]]:
        live = {obj["id"]: obj for obj in objects if obj["status"] in LIVE_STATUSES}
        ids = list(live)
        reasons = {
            oid: [f"conflict check {obj['conflict_check']}"]
            for oid, obj in live.items()
            if obj["conflict_check"] in _OPEN_CHECKS
        }
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            edges = self.db.execute(
                "SELECT source_id, target_id FROM registry_relationships "
                f"WHERE source_id IN ({marks}) AND type = 'conflicts_with' AND status = 'active' "
                "ORDER BY created_at, id",
                batch,
            )
            targets = self._get_many(target for _, target in edges)
            for source, target_id in edges:
                target = targets.get(target_id)
                if target is None or not self._live_human(target):
                    continue
                if not _access.comparable(target, live[source]):
                    continue
                if access is not _UNFILTERED and not _access.visible(target, access):
                    continue
                reasons.setdefault(source, []).append(f"conflicts_with {target['id']}")
        return reasons

    def _require_affected_visible(
        self, root_id: str, ids: Iterable[str], access: AccessContext | None
    ) -> None:
        """Refuse a change that would touch any object the caller cannot see.

        Checked inside the change's transaction, before any write. The refusal
        names only the root object, exactly like a root the caller cannot see.
        """
        for oid in ids:
            try:
                target = self.get(oid)
            except NotFound:
                continue
            if not _access.visible(target, access):
                raise NotFound(f"no registry object {root_id}")

    @staticmethod
    def _is_human(obj: dict) -> bool:
        """A record an agent may not replace on its own: a human author or the explicit_human tier.

        Broader than ``is_person_record`` on purpose. It guards replacement, so
        a record that may be a person's gets a conflict for a person to answer.
        """
        return obj["author_kind"] == "human" or obj["authority_tier"] == "explicit_human"

    def _live_human(self, obj: dict) -> bool:
        return obj["status"] in LIVE_STATUSES and self._is_human(obj)

    def _open_conflicts(self, object_id: str) -> list[dict]:
        """Active ``conflicts_with`` findings from ``object_id``: no person answered them.

        A shared record has none with a Personal one, not even for its owner:
        whoever answered it would learn that the Personal one exists.
        """
        found = [
            r
            for r in self.relationships(object_id, direction="out", type="conflicts_with")
            if r["status"] == "active"
        ]
        if not found:
            return []
        obj = self.get(object_id)
        targets = self._get_many(r["target_id"] for r in found)
        return [r for r in found if _access.comparable(targets.get(r["target_id"], {}), obj)]

    def _record_prompt(self, session: str, object_id: str, candidate_id: str) -> None:
        # The hourly limit counts every server's calls, so one clock times them all.
        now = _recheck_state.database_time(self.db)
        self.db.execute(
            "INSERT INTO registry_conflict_prompts "
            "(id, session, object_id, candidate_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (new_id("prm_"), session, object_id, candidate_id, now),
        )

    def _record_answer(self, object_id: str, session: str, choice: str, actor: Actor) -> None:
        self.db.execute(
            "INSERT INTO registry_conflict_answers "
            "(object_id, session, choice, answered_by, answered_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (object_id, session) DO UPDATE SET choice = excluded.choice, "
            "answered_by = excluded.answered_by, answered_at = excluded.answered_at",
            (object_id, session, choice, actor.sub, self.clock()),
        )

    def _answer(self, object_id: str, session: str) -> dict | None:
        rows = self.db.execute(
            "SELECT choice, answered_by, answered_at FROM registry_conflict_answers "
            "WHERE object_id = ? AND session = ?",
            (object_id, session),
        )
        if not rows:
            return None
        return {"choice": rows[0][0], "answered_by": rows[0][1], "answered_at": rows[0][2]}

    def conflict_views(self, obj: dict) -> list[dict]:
        """Each ``conflicts_with`` link, the operator's answer, and the session that asked."""
        answer = self._answer(obj["id"], obj.get("session") or "")
        views = []
        for rel in self.relationships(obj["id"], direction="out", type="conflicts_with"):
            views.append(
                {
                    **rel,
                    "session": obj.get("session") or "",
                    "answer": None if answer is None else answer["choice"],
                    "answered_by": "" if answer is None else answer["answered_by"],
                    "answered_at": 0 if answer is None else answer["answered_at"],
                }
            )
        return views

    def session_conflicts(self, session: str, access: AccessContext | None = None) -> dict:
        """The open conflicts of ``session``, and whether one of them blocks push.

        ``unresolved`` is true only for a conflict that stops work (``action``
        ``stop``, see ``screening``) and that nobody settled. With the decision checks on
        (``decision_checks``) that is every open conflict that screening did not find small. Keep
        and supersede settle it; defer leaves it open. ``pending_checks``
        names this session's live records whose conflict check the background
        recheck has not finished yet; a conflict it finds appears here later.
        ``unfinished_checks`` names records whose judging stopped without a
        full verdict (``partial``, ``failed`` or ``not_run``, with the reason),
        so a caller can tell a clean check from one that gave up.
        """
        session = str(session or "").strip()
        if not session:
            raise RegistryError("session is required")
        conflicts = []
        pending = []
        unfinished = []
        rows = self._select_visible(
            access,
            f"session = ? AND {_LIVE}",
            (session,),
        )
        for obj in rows:
            if obj["conflict_check"] == "pending":
                pending.append(obj["id"])
            elif obj["conflict_check"] in ("partial", "failed", "not_run"):
                unfinished.append(
                    {
                        "object_id": obj["id"],
                        "conflict_check": obj["conflict_check"],
                        "reason": self.conflict_check_reason(obj["id"]),
                    }
                )
            answer = self._answer(obj["id"], session)
            if answer is not None and answer["choice"] in ("keep", "supersede"):
                continue
            screened = _screening.outcomes(self.db, obj["id"])
            for rel in self._open_conflicts(obj["id"]):
                try:
                    target = self.get(rel["target_id"])
                except NotFound:
                    continue
                if not self._live_human(target) or not _access.visible(target, access):
                    continue
                # A link from an earlier release waits for the background recheck. While the
                # decision checks are off it stops nothing until then.
                found = screened.get(rel["target_id"])
                # So does one about other words than the records have now. Only a stop stays.
                waits = found is None or (
                    found.action != "stop" and found.words != _screening.digest(obj, target)
                )
                # One that was a note while the checks were off stays one.
                if found and found.noted and not waits:
                    continue
                action, step = "note", "not_screened"
                if found and not waits:
                    action, step = found.action, found.step
                if decision_checks.on() and step not in _screening.SMALL:
                    action = "stop"
                elif action == "note":
                    continue
                # The same words may have been accepted later, in another session or in a text.
                said = _screening.answered(
                    self.db, rel["target_id"], rel["new_clause"], self._whose(obj)
                )
                if said == "supersede" and not waits and step not in _screening.PROTECTED:
                    continue
                conflicts.append(
                    {
                        "object_id": obj["id"],
                        "existing_id": rel["target_id"],
                        "session": session,
                        "relation": rel["relation"],
                        "new_clause": rel["new_clause"],
                        "existing_clause": rel["existing_clause"],
                        "answer": (said or None) if answer is None else answer["choice"],
                        "action": action,
                        "step": step,
                    }
                )
        stopped = [c for c in conflicts if c["action"] == "stop"]
        return {
            "session": session,
            "unresolved": bool(stopped),
            "conflicts": conflicts,
            "pending_checks": pending,
            "unfinished_checks": unfinished,
        }

    def conflict_prompt_counts(self, access: AccessContext | None = None) -> dict:
        """Judge prompts per session, and the keep / supersede / defer split.

        Leaves out those about a Personal decision ``access`` may not read.
        """
        own, people = _access.personal_sql(access, "d")
        hidden = "NOT EXISTS (SELECT 1 FROM registry_decisions d WHERE d.id {} AND NOT " + own + ")"
        prompt_rows = self.db.execute(
            "SELECT p.session, COUNT(*) FROM registry_conflict_prompts p WHERE "
            f"{hidden.format('= p.object_id')} AND {hidden.format('= p.candidate_id')} "
            "GROUP BY p.session",
            [*people, *people],
        )
        answer_rows = self.db.execute(
            "SELECT a.choice, COUNT(*) FROM registry_conflict_answers a WHERE "
            f"{hidden.format('= a.object_id')} GROUP BY a.choice",
            people,
        )
        by_session = [{"session": r[0], "prompts": r[1]} for r in prompt_rows]
        answers = {"keep": 0, "supersede": 0, "defer": 0}
        for choice, count in answer_rows:
            if choice in answers:
                answers[choice] = count
        return {
            "prompts": sum(row["prompts"] for row in by_session),
            "answers": answers,
            "by_session": sorted(by_session, key=lambda row: row["session"]),
        }

    def _open_conflicting(self, decision_id: str, repo: str, branch: str) -> str | None:
        """A live shared record on this branch with an open conflict against ``decision_id``."""
        for rel in self.relationships(decision_id, direction="in", type="conflicts_with"):
            if rel["status"] != "active":
                continue
            try:
                src = self.get(rel["source_id"])
            except NotFound:
                continue
            if src["status"] not in LIVE_STATUSES or _access.is_personal(src):
                continue
            if repo and src["repo"].lower() != repo.lower():
                continue
            if branch and src["branch"] and src["branch"] != branch:
                continue
            return src["id"]
        return None

    async def review_findings(
        self,
        *,
        repo: str,
        hunks: dict[str, dict],
        pr_title: str = "",
        pr_body: str = "",
        branch: str = "",
        pr_number: int = 0,
        ticket_body: str = "",
        child_brief: str = "",
        child_plan: str = "",
    ) -> list[dict]:
        """Hits from ``decision_check``. Callers that only need the list stay unchanged."""
        checked = await self.decision_check(
            repo=repo,
            hunks=hunks,
            pr_title=pr_title,
            pr_body=pr_body,
            branch=branch,
            pr_number=pr_number,
            ticket_body=ticket_body,
            child_brief=child_brief,
            child_plan=child_plan,
        )
        return checked["hits"]

    async def decision_check(
        self,
        *,
        repo: str,
        hunks: dict[str, dict],
        pr_title: str = "",
        pr_body: str = "",
        branch: str = "",
        pr_number: int = 0,
        ticket_body: str = "",
        child_brief: str = "",
        child_plan: str = "",
    ) -> dict:
        """Judge a PR against people's decisions on the symbols it touches.

        ``status`` is ``ran`` or ``not_run``. An empty candidate list is ``ran``.
        A missing judge, or any judge error, is ``not_run``. This does not write
        a registry object and it does not report a pass.
        """
        try:
            candidates = self._review_candidates(repo, hunks, title=pr_title, body=pr_body)
        except Exception as exc:
            logger.warning("Registry decision check could not list candidates: %s", exc)
            return {"status": "not_run", "hits": []}
        if not candidates:
            return {"status": "ran", "hits": []}
        if self.judge is None:
            return {"status": "not_run", "hits": []}
        session = f"review:{repo}#{pr_number}" if pr_number else f"review:{repo}"
        statement = _with_review_sources(
            _pr_statement(pr_title, pr_body, hunks), ticket_body, child_brief, child_plan
        )
        synthetic = {
            "id": "",
            "kind": "decision",
            "title": pr_title or "Pull request",
            "summary": "",
            "body": statement,
        }

        async def _one(cand: dict) -> dict | None | str:
            self._record_prompt(session, "", cand["id"])
            try:
                verdict = await self.judge(synthetic, cand)  # type: ignore[misc]
            except Exception as exc:
                logger.warning("Registry review judge failed on %s: %s", cand["id"], exc)
                return "error"
            if verdict["relation"] == "none":
                return None
            outcome = _screening.screen(verdict.get("screening"))
            if outcome.action == "note":
                logger.info(
                    "Review of %s: conflict with %s is a note (%s)",
                    session,
                    cand["id"],
                    outcome.step,
                )
                return None
            cand["anchors"] = self.anchors(cand["id"])
            path, line = _hit_location(cand, hunks, repo)
            return {
                "relation": verdict["relation"],
                "new_clause": verdict["new_clause"],
                # Review reports, the gate CLI and PR comments are public: a
                # quote of a person's hand-typed wording never reaches them.
                "existing_clause": _wording.public_clause(
                    self.db, cand["id"], verdict["existing_clause"]
                ),
                "approved_id": cand["id"],
                "conflicting_id": self._open_conflicting(cand["id"], repo, branch) or "",
                "path": path,
                "line": line,
            }

        results = await asyncio.gather(*(_one(c) for c in candidates))
        hits = [r for r in results if isinstance(r, dict)]
        if any(r == "error" for r in results):
            return {"status": "not_run", "hits": hits}
        return {"status": "ran", "hits": hits}

    def _live_human_where(self, access: Any, obj: dict | None = None) -> tuple[str, list]:
        """Live explicit_human decisions ``access`` may read, as a WHERE fragment.

        With ``obj``, only those it may be compared with (``access.comparable_sql``).

        The write-time conflict check and the ticket and plan text checks share
        it. ``_UNFILTERED`` (internal callers) skips the access filter.
        """
        where, params = f"{_LIVE} AND {_EXPLICIT_HUMAN}", list[Any]()
        if obj is not None:
            audience, params = _access.comparable_sql(obj)
            where = f"{where} AND {audience}"
        if access is _UNFILTERED:
            return where, params
        pred, pparams = _access.visible_sql(access)
        return f"{pred} AND {where}", [*pparams, *params]

    def text_check_candidates(
        self, owner: str, access: AccessContext | None, *, amendments: bool = False
    ) -> list[dict]:
        """Every live record ``owner`` made or said that ``access`` may read, oldest first.

        No session scope: a rule set in one session binds a plan written in
        another. A statement imported from a session transcript is such a
        record too, stored under its speaker with no session of its own. The
        optional amendment flag uses the existing relationship source index.
        It orders readable owner records without expanding access.
        """
        where, params = self._text_check_owner(owner, access)
        if not amendments:
            return self._select(f"{where} ORDER BY created_at, id", params)
        rows = self.db.execute(
            f"SELECT {_tables.select_list('decision')}, "  # noqa: S608
            "EXISTS (SELECT 1 FROM registry_relationships r "
            "WHERE r.source_id = registry_decisions.id AND r.corpus_id = registry_decisions.corpus_id "
            "AND ((r.type IN ('supersedes', 'corrects') AND r.status = 'active') "
            "OR (r.type = 'conflicts_with' AND r.status = 'kept_both'))) "
            f"FROM registry_decisions WHERE {where} ORDER BY created_at, id",
            params,
        )
        return [
            self._row("decision", row[:-1]) | {"active_amendment": bool(row[-1])} for row in rows
        ]

    def text_check_replacements(
        self, owner: str, access: AccessContext, sessions: frozenset[str], candidates: list[str]
    ) -> set[str]:
        """Which live, readable owner amendments descend from the verified context.

        Walk backwards from live amendment candidates using the relationship source
        index. Check every ancestor's visibility and authorship. Only actual
        replacement edges count, so a scoped exception kept beside a rule stays
        separate from that rule.
        """
        if not sessions or not candidates:
            return set()
        visible, params = _access.visible_sql(access, alias="d")
        owned = (
            f"{visible} AND d.author_kind = 'human' AND d.authority_tier = 'explicit_human' "
            "AND LOWER(TRIM(d.author)) IN (?, ?)"
        )
        bindings = [*params, owner, f"registry-actor:{owner}"]
        names = sorted(sessions)
        session_slots = ", ".join("?" for _ in names)
        # Match the session column or the source before its optional fragment.
        # Compare encoded bytes so database collations cannot fold session IDs.
        session_keys = [session.encode().hex().upper() for session in names]
        sources = [f"session:{session}".encode().hex().upper() for session in names]
        source_session = (
            "CASE WHEN INSTR(d.source_url, '#') > 0 "
            "THEN SUBSTR(d.source_url, 1, INSTR(d.source_url, '#') - 1) ELSE d.source_url END"
        )
        exact = "HEX({})"
        if self.db.postgres:
            source_session = "SPLIT_PART(d.source_url, '#', 1)"
            exact = "UPPER(ENCODE(CONVERT_TO({}, 'UTF8'), 'hex'))"
        session_key = exact.format("d.session")
        source_key = exact.format(source_session)
        found: set[str] = set()
        for start in range(0, len(candidates), _IN_BATCH):
            self.db.check_search_deadline()
            batch = candidates[start : start + _IN_BATCH]
            slots = ", ".join("?" for _ in batch)
            # Keep SQLite's recursive join anchored to the reached IDs.
            rows = self.db.execute(
                "WITH RECURSIVE ancestry(replacement, ancestor) AS ("
                " SELECT d.id, d.id FROM registry_decisions d "
                f" WHERE d.id IN ({slots}) AND d.status = 'recorded' AND {owned}"  # noqa: S608
                " UNION "
                " SELECT a.replacement, d.id FROM ancestry a "
                " CROSS JOIN registry_relationships r CROSS JOIN registry_decisions d "
                " WHERE r.source_id = a.ancestor AND d.id = r.target_id "
                " AND r.type IN ('supersedes', 'corrects') AND r.status = 'active' "
                f" AND d.status = 'superseded' AND {owned}"
                ") SELECT DISTINCT a.replacement FROM ancestry a "
                "CROSS JOIN registry_decisions d "
                f"WHERE d.id = a.ancestor AND a.ancestor <> a.replacement "
                f"AND ({session_key} IN ({session_slots}) "
                f"OR {source_key} IN ({session_slots}))",
                [*batch, *bindings, *bindings, *session_keys, *sources],
            )
            found.update(key for (key,) in rows)
        return found

    def _text_check_owner(self, owner: str, access: AccessContext | None) -> tuple[str, tuple]:
        where, params = self._live_human_where(access)
        return (
            f"{where} AND {_PERSON_SQL} AND LOWER(TRIM(author)) IN (?, ?)",
            (*params, owner, f"registry-actor:{owner}"),
        )

    def text_check_owner_stamp(self, owner: str, access: AccessContext) -> list[tuple]:
        """An indexed reread of the visible owner's inventory, without reading the wording."""
        where, params = self._text_check_owner(owner, access)
        return self.db.execute(
            "SELECT id, updated_at, decision_revision, status FROM registry_decisions "
            f"WHERE {where} ORDER BY created_at, id",  # noqa: S608
            params,
        )

    def ticket_lineage(self, ticket: str, access: AccessContext | None) -> tuple[list[str], str]:
        """A ticket's key, then every ticket above it, and why the walk stopped early, if it did.

        ``ticket_unresolved``: no imported ticket this caller may read has that
        key. ``parent_unresolved``: a ticket's import still waits on a link
        target or a link was refused, or its parent is not readable here. The
        missing link may be the parent, so "no parent stored" is not "no parent".
        """
        try:
            work = self.get_visible(self.work_id_for(ticket, access), access)
        except NotFound:
            return [], "ticket_unresolved"
        tickets: list[str] = []
        seen: set[str] = set()
        while work["id"] not in seen:
            seen.add(work["id"])
            tickets.append(work["ticket"] or work["id"].upper())
            if work["sync_status"] in ("pending_links", "error"):
                return tickets, "parent_unresolved"
            parents = [
                rel["source_id"]
                for rel in self.relationships(work["id"], direction="in", type="parent_of")
                if rel["status"] not in INACTIVE_REL_STATUSES
            ]
            if not parents:
                break
            try:
                # Work has one parent (``_check_work_link``).
                work = self.get_visible(parents[0], access)
            except NotFound:
                return tickets, "parent_unresolved"
        return tickets, ""

    def decisions_of_tickets(self, tickets: Iterable[str]) -> set[str]:
        """Ids of the decisions that belong to these tickets (``ticket_decisions_sql``).

        Not filtered by access: callers keep only the ids they already may read.
        """
        belongs = ticket_decisions_sql(tickets, operative=True)
        if belongs is None:
            return set()
        where, params = belongs
        rows = self.db.execute(
            f"SELECT id FROM {_tables.table('decision')} WHERE {where}", tuple(params)
        )
        return {row[0] for row in rows}

    def _human_word_candidates(
        self,
        mine: set[str],
        seen: set[str],
        slots: int,
        access: Any,
        obj: dict | None = None,
    ) -> tuple[list[dict], int]:
        """Up to ``slots`` live explicit_human records sharing words with ``mine``.

        Ranked by how many index words they share, then confidence, then id.
        Returns those records and how many records it left out, so a check
        that could not read them all is saved as partial (``candidate_limit``).
        The ranking reads ids and counts from the decision word index
        (``search_words``, migration 020), never every record's text; full rows
        are read only for the winners.

        A record ``access`` may read, not in ``seen``, whose index rows are not
        at its current ``updated_at`` (copied by the table split or written by
        an older release, until the registry jobs index it) never ranks: its
        indexed words may be old. It counts once as left out. Every statement
        reads one snapshot, so a catch-up between them cannot mix versions.
        """
        words = _index_words(mine)
        if not words:
            return [], 0
        where, params = self._live_human_where(access, obj)
        with self.db.transaction(snapshot=True):
            stale = self._stale_word_ids(where, params, seen)
            if len(stale) > _STALE_WORD_IDS:
                unread = self._stale_word_count(where, params, seen)
                ids, total = self._rank_word_matches(
                    words, seen, slots, where, params, versioned=True
                )
            else:
                unread = len(stale)
                ids, total = self._rank_word_matches(words, seen | set(stale), slots, where, params)
            if slots <= 0 or not total:
                return [], total + unread
            marks = ", ".join("?" for _ in ids)
            by_id = {
                c["id"]: c for c in self._select(f"{where} AND id IN ({marks})", (*params, *ids))
            }
        found = [by_id[oid] for oid in ids if oid in by_id]
        return found, total - len(found) + unread

    def _rank_word_matches(
        self,
        words: list[str],
        skip: set[str],
        slots: int,
        where: str,
        params: list,
        *,
        versioned: bool = False,
    ) -> tuple[list[str], int]:
        """The top ``slots`` ids sharing ``words``, and how many share any, in one query.

        ``versioned`` ranks only records indexed at their current
        ``updated_at``, for when too many are stale to exclude by id.
        """
        table = _tables.table("decision")
        docs = (
            f"JOIN {_search_words.DOCS} s ON s.object_id = d.id AND s.updated_at = d.updated_at "
            if versioned
            else ""
        )
        skipped = sorted(skip)
        if self.db.postgres:
            return self._rank_per_decision(words, skipped, slots, where, params, docs)
        skip_sql = f" AND w.object_id NOT IN ({', '.join('?' for _ in skipped)})" if skipped else ""
        # One pass: the winners, and (window total) how many records share a word.
        rows = self.db.execute(
            f"SELECT w.object_id, COUNT(*) OVER () FROM {_search_words.WORDS} w "
            f"JOIN (SELECT id, confidence, updated_at FROM {table} WHERE {where}) d "
            f"ON d.id = w.object_id {docs}"
            f"WHERE w.word IN ({_word_literals(words)}) AND w.original > 0{skip_sql} "
            "GROUP BY w.object_id, d.confidence "
            "ORDER BY COUNT(*) DESC, COALESCE(d.confidence, 0) DESC, w.object_id "
            f"LIMIT {max(int(slots), 1)}",
            (*params, *skipped),
        )
        return [r[0] for r in rows], int(rows[0][1]) if rows else 0

    def _rank_per_decision(
        self,
        words: list[str],
        skipped: list[str],
        slots: int,
        where: str,
        params: list,
        docs: str,
    ) -> tuple[list[str], int]:
        """``_rank_word_matches`` on PostgreSQL: count inside each decision ``where`` selects.

        A person made few of the decisions. Joining every row of the matching words
        read most of the index in three processes and compiled the statement, on each
        save, and that slowed the searches beside it. Needs the caller's transaction.
        """
        table = _tables.table("decision")
        listed = _word_literals(words)
        # A few words are looked up one by one. For more, reading all of a decision's
        # words once is cheaper, and a FILTER keeps the index from looking each one up.
        # The subquery is hashed. A plain list is not before PostgreSQL 14.
        count = (
            f"SELECT COUNT(*) AS n FROM {_search_words.WORDS} w "
            f"WHERE w.object_id = d.id AND w.word IN ({listed}) AND w.original > 0"
            if len(words) <= _LOOKED_UP_WORDS
            else f"SELECT COUNT(*) FILTER (WHERE w.word IN (SELECT unnest(ARRAY[{listed}]))) AS n "
            f"FROM {_search_words.WORDS} w WHERE w.object_id = d.id AND w.original > 0"
        )
        skip_sql = f" AND d.id NOT IN ({', '.join('?' for _ in skipped)})" if skipped else ""
        # If no original word matches anywhere, no eligible decision can match.
        # Keep the one-time probe and per-decision counts in the same snapshot.
        # An ordered lookup per word lets a miss seek in the word/object index.
        sql = (
            f"SELECT d.id, COUNT(*) OVER () "
            f"FROM (SELECT id, confidence, updated_at FROM {table} WHERE {where}) d {docs}"
            f"CROSS JOIN LATERAL ({count}) c WHERE c.n > 0{skip_sql} "
            f"AND EXISTS (SELECT 1 FROM unnest(ARRAY[{listed}]) AS term(word) "
            f"CROSS JOIN LATERAL (SELECT 1 FROM {_search_words.WORDS} probe "
            "WHERE probe.word = term.word AND probe.original > 0 "
            "ORDER BY probe.object_id LIMIT 1) hit) "
            "ORDER BY c.n DESC, COALESCE(d.confidence, 0) DESC, d.id "
            f"LIMIT {max(int(slots), 1)}"
        )
        args = (*params, *skipped)
        # Compiling takes longer than it saves.
        previous = self.db.execute("SELECT current_setting('jit')")[0][0]
        self.db.execute("SET LOCAL jit = off")
        rows = self.db.execute(sql, args)
        # An error aborts the transaction, so only success gets here.
        self.db.execute("SELECT set_config('jit', ?, true)", (previous,))
        return [r[0] for r in rows], int(rows[0][1]) if rows else 0

    def _stale_word_sql(self, where: str, seen: set[str]) -> tuple[str, list[str]]:
        table = _tables.table("decision")
        skipped = sorted(seen)
        skip_sql = f" AND id NOT IN ({', '.join('?' for _ in skipped)})" if skipped else ""
        return (
            f"FROM {table} WHERE {where}{skip_sql} AND NOT EXISTS (SELECT 1 FROM "
            f"{_search_words.DOCS} s WHERE s.object_id = {table}.id "
            f"AND s.updated_at = {table}.updated_at)",
            skipped,
        )

    def _stale_word_ids(self, where: str, params: list, seen: set[str]) -> list[str]:
        """Up to ``_STALE_WORD_IDS + 1`` records ``where`` selects not indexed at their version."""
        sql, skipped = self._stale_word_sql(where, seen)
        rows = self.db.execute(f"SELECT id {sql} LIMIT {_STALE_WORD_IDS + 1}", (*params, *skipped))
        return [r[0] for r in rows]

    def _stale_word_count(self, where: str, params: list, seen: set[str]) -> int:
        """How many records ``where`` selects are not indexed at their version."""
        sql, skipped = self._stale_word_sql(where, seen)
        rows = self.db.execute(f"SELECT COUNT(*) {sql}", (*params, *skipped))
        return int(rows[0][0]) if rows else 0

    def _review_candidates(
        self,
        repo: str,
        hunks: dict[str, dict],
        *,
        title: str = "",
        body: str = "",
    ) -> list[dict]:
        """Live claims the diff or its topic touches (``_REVIEW_LIVE``).

        A path or symbol anchor qualifies. So does a live claim that belongs
        to a concept named in the title, body, or changed paths, or to a
        concept that a live claim on a touched path belongs to. An
        explicit human decision ranks first. An unscoped corpus search does not.
        """
        paths = list(hunks)
        path_ids = self.objects_on_paths(repo, paths, [])
        topic_ids: list[str] = []
        for concept_id in self.concepts_touched(title=title, body=body, paths=paths, repo=repo):
            topic_ids += self.concept_members(concept_id)
        on_topic = set(topic_ids)
        ranked = []
        seen: set[str] = set()
        for oid in [*path_ids, *topic_ids]:
            if oid in seen:
                continue
            seen.add(oid)
            rows = self._select(f"id = ? AND {_REVIEW_LIVE}", (oid,))
            if not rows:
                continue
            obj = rows[0]
            if oid not in on_topic and not _anchors_touched(self.anchors(obj["id"]), repo, hunks):
                continue
            ranked.append(obj)
        ranked.sort(key=_candidate_rank)
        return ranked[:MAX_CANDIDATES]

    # ── approval lifecycle ────────────────────────────────────────────

    @staticmethod
    def _require_human(actor: Actor, action: str) -> None:
        if not actor.is_human:
            raise Forbidden(f"only a person can {action}")

    # ── durable lifecycle provenance ──────────────────────

    # A person's own action on a record: its version cites the event as evidence.
    _APPROVAL_EVENTS = ("confirmed", "resolved_supersede", "supersede_chosen")
    # Owner words on these events ask for something else (a code link, a
    # replacement that could not apply, a replacement or shared scope that a person
    # confirmed); they are not the record's approval.
    _REQUEST_EVENTS = ("anchor_linked", "supersede_requested", "change_confirmed")
    _REALIZATION_EVENTS = ("realization",)

    def _lifecycle(
        self,
        obj: dict,
        event: str,
        actor: Actor | None,
        owner: OwnerApproval | None = None,
        words_out: list[str] | None = None,
        *,
        labels: dict[str, Any] | None = None,
        parent: str = "",
    ) -> str:
        """Append an immutable record of a status or realization change.

        Writes a ``registry_lifecycle_event`` source revision, a new
        ``registry_decision_versions`` row citing it, and, for a person's
        action, an ``approver`` or ``reviewer`` attribution. The mutable
        ``registry_decisions`` row stays the current projection. Returns the event
        evidence id. Claims only; ``actor=None`` is the registry's own automation.

        With ``owner``, the gateway-bound approval is stored too and the named
        person is its ``approver``. This evidence is
        listed first in the version's approval evidence unless the event is a
        request (``_REQUEST_EVENTS``), so it never becomes the approval of a
        record it asks to link or replace. ``words_out`` receives the stored
        message evidence ids. ``labels`` are stored on the event as well, such
        as a merge's source time (``merged_at``) or the ticket a followed
        change came from (``via_ticket``). ``parent`` names what the event is part of.
        """
        if obj["kind"] not in CLAIM_KINDS:
            return ""
        with self._object_lock(obj["id"]):
            return self._lifecycle_locked(
                obj, event, actor, owner, words_out, labels=labels, parent=parent
            )

    def _lifecycle_locked(
        self,
        obj: dict,
        event: str,
        actor: Actor | None,
        owner: OwnerApproval | None = None,
        words_out: list[str] | None = None,
        *,
        labels: dict[str, Any] | None = None,
        parent: str = "",
    ) -> str:
        from mira.registry.attribution import Attribution
        from mira.registry.provenance import ProvenanceStore, SourceRevision

        store = ProvenanceStore(self)
        now = self.clock()
        who = f"{actor.kind}:{actor.sub}" if actor else "automation:registry"
        labels = {
            "event": event,
            "object_id": obj["id"],
            "actor": who,
            "status": obj["status"],
            "status_reason": obj["status_reason"],
            "realization": obj["realization"],
            "pr": obj["pr"],
            "merge_commit": obj["merge_commit"],
            "at": now,
            "nonce": secrets.token_hex(4),
            **(labels or {}),
        }
        text = (
            f"{event}: {obj['id']} by {who}; status={obj['status']}, "
            f"realization={obj['realization']}"
        )
        corpus = (obj["corpus_id"], obj["policy_version"])
        eid, _ = store.record_revision(
            SourceRevision(
                "registry",
                "registry_lifecycle_event",
                f"{obj['id']}:{event}",
                text,
                parent_source_id=parent,
                source_labels=labels,
                source_created_at=now,
                source_version=str(now),
            ),
            corpus=corpus,
        )
        rows = self.db.execute(
            "SELECT COALESCE(MAX(revision), 0) FROM registry_decision_versions WHERE object_id = ?",
            (obj["id"],),
        )
        revision = int(rows[0][0] or 0) + 1
        words = self._owner_words(owner, obj["id"], revision, corpus) if owner else []
        if event in self._REQUEST_EVENTS and isinstance(owner, SignedInSessionQuote):
            store.add_decision_evidence(
                obj["id"],
                words[0],
                role="directive",
                quote=owner.quote,
                start=0,
                end=len(owner.quote),
                corpus_id=corpus[0],
                revision=revision,
                reason="request for this lifecycle change",
            )
        if words_out is not None:
            words_out.extend(words)
        approval = event in self._APPROVAL_EVENTS or (
            bool(words) and event not in self._REQUEST_EVENTS
        )
        appended = store.add_decision_version(
            obj["id"],
            revision=revision,
            claim_text=obj["body"] or obj["title"],
            corpus_id=corpus[0],
            authority_tier=obj["authority_tier"] or ("explicit_human" if approval else "legacy"),
            authority_reasons=[f"lifecycle event {event} by {who}"],
            approval_status=obj["status"],
            approval_evidence=[*words, eid] if approval else [],
            realization=obj["realization"],
            realization_evidence=[eid] if event.startswith("realization") else [],
            scope=obj["scope"],
            basis=obj["basis"],
            effective_from=now,
        )
        if not appended:
            # Never drop a lifecycle version silently; the whole change rolls back.
            raise RegistryError(f"decision version {revision} of {obj['id']} already exists")
        if actor is not None and actor.is_human:
            att = Attribution(
                "approver" if approval else "reviewer",
                eid,
                obj["id"],
                revision,
                reason="authenticated registry caller (dashboard session or verified JWT)",
            )
            att.set("actor_kind", "human", "stated", pointer="/source_labels/actor")
            att.set("original_identity", actor.sub, "stated", pointer="/source_labels/actor")
            att.set(
                "normalized_identity",
                f"registry-actor:{actor.sub}",
                "stated",
                pointer="/source_labels/actor",
            )
            att.set("occurred_at", now, "stated", pointer="/source_labels/at")
            store.record_attributions([att], corpus_id=corpus[0])
        self.db.execute(
            "UPDATE registry_decisions SET decision_revision = ? WHERE id = ?",
            (revision, obj["id"]),
        )
        obj["decision_revision"] = revision
        return eid

    def _owner_words(
        self, owner: OwnerApproval, object_id: str, revision: int, corpus: tuple[str, str]
    ) -> list[str]:
        """Store the approval evidence with the named person as approver."""
        from mira.registry.attribution import Attribution
        from mira.registry.provenance import ProvenanceStore, SourceRevision

        store = ProvenanceStore(self)
        if isinstance(owner, SignedInSessionQuote):
            sources = [
                SourceRevision(
                    "registry",
                    SIGNED_IN_SESSION_QUOTE,
                    canonical_sha256([corpus[0], owner.session, owner.action]),
                    owner.quote,
                    source_labels={
                        "subject": owner.subject,
                        "session": owner.session,
                        "passed_by": "signed_in_agent",
                        "typing_verified": False,
                    },
                )
            ]
            reason = "quote passed by a signed-in agent; typing unverified"
        else:
            sources = []
            for event in owner.events:
                ref = f"{event.session}#{event.event}"
                sources.append(
                    SourceRevision(
                        "registry",
                        "owner_message",
                        ref,
                        event.text,
                        source_url=f"session:{ref}",
                        source_labels={
                            "subject": owner.subject,
                            "session": event.session,
                            "event": event.event,
                            "caller_session": owner.session,
                        },
                    )
                )
            reason = "the owner's own message, bound to the gateway's person token"
        words = []
        for source in sources:
            eid, _ = store.record_revision(source, corpus=corpus)
            att = Attribution(
                "approver",
                eid,
                object_id,
                revision,
                reason=reason,
            )
            att.set("actor_kind", "human", "stated", pointer="/source_labels/subject")
            att.set("original_identity", owner.subject, "stated", pointer="/source_labels/subject")
            att.set(
                "normalized_identity",
                f"registry-actor:{owner.subject}",
                "stated",
                pointer="/source_labels/subject",
            )
            att.set("occurred_at", self.clock(), "stated")
            store.record_attributions([att], corpus_id=corpus[0])
            words.append(eid)
        return words

    def _owner_approved(self, obj: dict, event: str, actor: Actor, owner: OwnerApproval) -> str:
        """Store approval evidence on ``obj``, with a new version for a claim.

        Returns the evidence id of the first source.
        """
        if obj["kind"] in CLAIM_KINDS:
            words: list[str] = []
            self._lifecycle(obj, event, actor, owner, words)
            return words[0] if words else ""
        corpus = (obj["corpus_id"], obj["policy_version"])
        revision = int(obj.get("decision_revision") or 0)
        return self._owner_words(owner, obj["id"], revision, corpus)[0]

    def _current_words(self, object_id: str) -> str:
        """The owner approval quoted on the object's current version, or ``''``."""
        rows = self.db.execute(
            "SELECT v.approval_evidence FROM registry_decision_versions v "
            "JOIN registry_decisions o ON o.id = v.object_id AND o.decision_revision = v.revision "
            "WHERE v.object_id = ?",
            (object_id,),
        )
        try:
            first = json.loads(rows[0][0])[0] if rows else ""
        except (ValueError, IndexError):
            return ""
        rev = self.db.execute(
            "SELECT source_type FROM registry_source_revisions WHERE evidence_id = ?", (first,)
        )
        return first if rev and rev[0][0] in OWNER_WORD_SOURCES else ""

    def _rel_receipt(
        self,
        source_id: str,
        target_id: str,
        type: str,
        actor: Actor,
        stance: str,
        approving_evidence_id: str = "",
    ) -> None:
        """One relationship-evidence record for a lifecycle change to an edge."""
        from mira.registry.provenance import ProvenanceStore

        rows = self.db.execute(
            f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships "
            "WHERE source_id = ? AND target_id = ? AND type = ?",
            (source_id, target_id, type),
        )
        if not rows:
            return
        rel = self._rel(rows[0])
        ProvenanceStore(self).add_relationship_evidence(
            rel,
            corpus_id=rel["corpus_id"],
            stance=stance,
            approving_evidence_id=approving_evidence_id,
            created_by=f"{actor.kind}:{actor.sub}",
        )

    @retried()
    def confirm(self, object_id: str, actor: Actor, access: AccessContext | None = None) -> dict:
        """A person takes an agent's record as their own.

        The author becomes the person at the explicit_human tier, with a
        ``confirmed`` lifecycle version naming them. Status, realization,
        links and open conflicts are unchanged.
        """
        self._require_human(actor, "confirm")
        object_id = self.get_visible(object_id, access)["id"]
        with self._object_lock(object_id):
            obj = self.get_visible(object_id, access)
            if obj["status"] not in LIVE_STATUSES:
                raise RegistryError(f"{object_id} is {obj['status']}, not recorded")
            if obj["author_kind"] == "human" and obj["authority_tier"] == "explicit_human":
                raise RegistryError(f"{object_id} is already a person's record")
            obj.update(
                author_kind="human",
                author=actor.sub,
                authority_tier="explicit_human",
                decided_by=actor.sub,
                decided_at=self.clock(),
            )
            self._write(obj)
            self._lifecycle(obj, "confirmed", actor)
            return self.get(object_id)

    def batch_decision(
        self,
        object_ids: list[str],
        action: str,
        actor: Actor,
        reason: str = "",
        access: AccessContext | None = None,
    ) -> list[dict]:
        """Confirm or retire many records for one person, one record at a time.

        Each record goes through ``confirm`` or ``retire`` under its own lock,
        so each gets its own lifecycle version and attribution. One record's
        failure does not stop the rest; each id reports its own outcome. A
        record the caller cannot see reports the same words as a missing one.
        ``retire`` checks who may retire each one; whoever calls ``confirm`` has
        already checked who may confirm.
        Any number of ids is accepted; each is read and written on its own.
        """
        action = _LEGACY_BATCH_ACTIONS.get(action, action)
        if action not in BATCH_ACTIONS:
            raise RegistryError(f"action must be one of {', '.join(BATCH_ACTIONS)}")
        self._require_human(actor, action)
        ids = list(dict.fromkeys(i for i in object_ids if i))
        if not ids:
            raise RegistryError("no records selected")
        results: list[dict] = []
        for object_id in ids:
            try:
                if action == "confirm":
                    obj = self.confirm(object_id, actor, access)
                else:
                    obj = self.retire(object_id, actor, access, reason=reason)
            except (NotFound, _access.AccessDenied):
                results.append({"id": object_id, "ok": False, "error": "not found"})
            except RegistryError as exc:
                results.append({"id": object_id, "ok": False, "error": str(exc)})
            else:
                results.append({"id": object_id, "ok": True, "status": obj["status"]})
        return results

    @retried()
    def retire(
        self,
        object_id: str,
        actor: Actor,
        access: AccessContext | None = None,
        *,
        reason: str = "",
        owner: OwnerApproval | None = None,
    ) -> dict:
        """A person withdraws a live record. It stays stored, with the reason.

        Only the person whose decision it is may, or an admin on the page
        (``may_retire``). A decision this one replaced applies again. The caller
        may be unable to read that one, so nothing here tells them about it.
        ``owner`` is stored as the approval of the retirement.
        """
        self._require_human(actor, "retire")
        object_id = self.get_visible(object_id, access)["id"]
        locked = {object_id, *self._replacement_ends(object_id)}
        with self._object_locks(locked):
            if not locked.issuperset(self._replacement_ends(object_id)):
                raise RegistryBusy  # one was linked meanwhile: start again with its lock
            obj = self.get_visible(object_id, access)
            if not self.may_retire(obj, access):
                raise Forbidden(
                    "only the person who made this decision, or an admin on the Decisions page, "
                    "can retire it"
                )
            if obj["status"] not in LIVE_STATUSES:
                raise RegistryError(f"this decision is already {obj['status']}")
            obj.update(
                status="retired",
                status_reason=self._retire_reason(reason, owner),
                decided_by=actor.sub,
                decided_at=self.clock(),
            )
            self._write(obj)
            self._lifecycle(obj, "retired", actor, owner)
            queued = self._restore_replaced(object_id, actor)
            retired = self.get(object_id)
        if queued:
            _wake_recheck()
        return retired

    @staticmethod
    def _retire_reason(reason: str, owner: OwnerApproval | None) -> str:
        """The stored reason, which every reader of the record sees.

        Words of the ``owner`` that it repeats are hidden: only they read those.
        """
        if isinstance(owner, SignedInSessionQuote):
            reason = _wording.scrub(reason, [owner.quote])
        elif owner is not None:
            reason = _wording.scrub(reason, [event.text for event in owner.events])
        return reason or "retired"

    def may_retire(self, obj: dict, access: AccessContext | None) -> bool:
        """The record's own person (``decision_owners``), or an admin on the page."""
        access = access or _access.DENIED
        return access.all_personal or not access.people.isdisjoint(self.decision_owners(obj))

    def retired_by_person(self, object_id: str) -> bool:
        """Whether a person retired this decision (``retire``), whatever reason they gave.

        A job that brings back what a source or the registry itself retired asks
        this first. The reason alone does not say who retired the decision.
        """
        return bool(
            self.db.execute(
                "SELECT 1 FROM registry_decision_versions "
                "WHERE object_id = ? AND authority_reasons LIKE ? LIMIT 1",
                (object_id, "%lifecycle event retired by human:%"),
            )
        )

    def _restore_replaced(self, object_id: str, actor: Actor) -> bool:
        """Make the decisions the just-retired ``object_id`` replaced apply again.

        Each active link to one is marked ``withdrawn``, so it stays as history,
        with ``_REPLACEMENT_RETIRED`` to tell it from one that never took effect.
        A decision that was itself retired stays retired. One that another
        record still replaces stays superseded until that one is retired too.

        Nothing recorded while a decision was replaced was compared with it, so
        a restored one goes back to the background conflict recheck. A Personal
        one does not when the judge is on another person's computer. The caller
        holds the lock of each one, and wakes the recheck after the commit if
        this returns true.
        """
        queued = False
        links = [
            r
            for type in ANCESTRY_TYPES
            for r in self.relationships(object_id, direction="out", type=type)
            if r["status"] == "active"
        ]
        if not links:
            return False
        can_queue = background_judging_enabled(self.judge)
        # Held to the end of the transaction: of two replacements retired at once,
        # the second sees the first one's retirement.
        with self._ancestry_guard():
            for link in links:
                old_id, type = link["target_id"], link["type"]
                self._set_rel_status(object_id, old_id, type, "withdrawn", actor.sub)
                self.db.execute(
                    "UPDATE registry_relationships SET relation = ? "
                    "WHERE source_id = ? AND target_id = ? AND type = ?",
                    (_REPLACEMENT_RETIRED, object_id, old_id, type),
                )
                self._rel_receipt(object_id, old_id, type, actor, "replacement retired")
                old = self.get(old_id)
                if old["status"] != "superseded" or self._still_replaced(old_id):
                    continue
                old.update(status="recorded", status_reason="")
                self._write(old)
                self._lifecycle(old, "restored", actor, labels={"via_retired": object_id})
                if self._judge_is_elsewhere(old):
                    self._set_conflict_check(old_id, "not_run", PRIVATE)
                elif can_queue:
                    self._set_conflict_check(old_id, "pending", QUEUED)
                    queued = True
                else:
                    self._set_conflict_check(old_id, "not_run", "no_model_available")
        return queued

    def _still_replaced(self, object_id: str) -> bool:
        """Whether a link in force replaces ``object_id``."""
        return any(
            self._in_force(r)
            for type in ANCESTRY_TYPES
            for r in self.relationships(object_id, direction="in", type=type)
        )

    def _in_force(self, rel: dict) -> bool:
        """Whether an ancestry link still replaces its target.

        A record retired before retiring ended its links left them active.
        """
        return rel["status"] == "active" and self.get(rel["source_id"])["status"] != "retired"

    def supersede(
        self,
        new_id: str,
        old_id: str,
        actor: Actor,
        access: AccessContext | None = None,
        *,
        owner: OwnerApproval | None = None,
    ) -> dict:
        """``new_id`` replaces ``old_id``. The link is active when it is written.

        An agent's record never silently replaces a person's. The old record is
        superseded now when it is an agent's own record, when a person makes the
        call, when the new record is a person's, or with ``owner`` approval evidence
        for the link and the replaced record's new version. A person's call is recorded as a
        ``supersede_chosen`` version on the new record and cited by the link. Otherwise nothing is replaced and
        an open ``conflicts_with`` finding is recorded for a person to answer.
        The cycle check covers the union of ``supersedes`` and ``corrects``.
        """
        return self._ancestry_link(new_id, old_id, "supersedes", actor, access, owner)

    def correct(
        self, new_id: str, old_id: str, actor: Actor, access: AccessContext | None = None
    ) -> dict:
        """``new_id`` corrects ``old_id``: same lifecycle as supersede, kept as its own type."""
        return self._ancestry_link(new_id, old_id, "corrects", actor, access)

    @retried()
    def _ancestry_link(
        self,
        new_id: str,
        old_id: str,
        type: str,
        actor: Actor,
        access: AccessContext | None,
        owner: OwnerApproval | None = None,
    ) -> dict:
        # Refused in the words asked, so a hidden record's current id is never named.
        new_id = self.get_visible(new_id, access)["id"]
        old_id = self.get_visible(old_id, access)["id"]
        # Both, so that neither one's scope changes between the audience check and the link.
        with self.db.transaction(), ExitStack() as held:
            found = ""
            for object_id in sorted({new_id, old_id}):
                if object_id == old_id:
                    # One retired before this read is refused. One retired while this
                    # waits for its lock stays retired, and is still linked (``_replace``).
                    found = self.get_visible(old_id, access)["status"]
                held.enter_context(self._object_lock(object_id))
            # Both servers run at READ COMMITTED, so these reads see what was committed
            # during the wait, whatever was read before it.
            new, old = self.get_visible(new_id, access), self.get_visible(old_id, access)
            for o in (new, old):
                if o["kind"] not in CLAIM_KINDS:
                    raise RegistryError(f"{o['id']} is a {o['kind']}; only claims supersede")
            if found not in LIVE_STATUSES:
                raise RegistryError(f"{old_id} is already {found}")
            if new["status"] not in LIVE_STATUSES:
                raise RegistryError(f"{new_id} is {new['status']}")
            self._require_same_audience(new, old)
            # Protect any record a person may have written; only a verified
            # person's newer record (explicit_human) replaces one on its own.
            applied = (
                owner is not None
                or actor.is_human
                or not self._is_human(old)
                or new["authority_tier"] == "explicit_human"
            )
            if not applied:
                # An agent asked to replace a person's record: record the conflict.
                verb = "correct" if type == "corrects" else "supersede"
                self._add_rel(
                    new_id,
                    old_id,
                    "conflicts_with",
                    actor,
                    status="active",
                    relation="reverses",
                    new_clause=f"{new_id} would {verb} {old_id}",
                )
                self._rel_receipt(
                    new_id,
                    old_id,
                    "conflicts_with",
                    actor,
                    f"{verb} of a person's record recorded as a conflict",
                )
                return {"new": self.get(new_id), "old": self.get(old_id), "applied": False}
            with self._ancestry_guard():
                self._add_rel(new_id, old_id, type, actor, status="active")
                approval = ""
                if owner is None and actor.is_human:
                    # A person made the call: their action is the link's evidence.
                    approval = self._lifecycle(new, "supersede_chosen", actor)
                if owner is not None:
                    self._replace(old, actor, owner)
                    # A concurrent retirement stands; the words still go on record.
                    approval = self._current_words(old_id) or self._owner_approved(
                        self.get(old_id), "supersede_requested", actor, owner
                    )
                self._rel_receipt(new_id, old_id, type, actor, "recorded active", approval)
                if owner is None:
                    self._replace(old, actor)
            return {"new": self.get(new_id), "old": self.get(old_id), "applied": True}

    @staticmethod
    def _require_same_audience(new: dict, old: dict) -> None:
        """Refuse a Personal decision that would end one other people still follow."""
        if _access.is_personal(new) and new["scope_owner"] != old["scope_owner"]:
            raise RegistryError(
                f"{new['id']} is personal, so it cannot replace a decision other people follow"
            )

    def _replace(self, old: dict | str, actor: Actor, owner: OwnerApproval | None = None) -> None:
        """Supersede ``old`` from its current row, never from a caller's snapshot.

        Locks the target, re-reads it, and changes it only if it is still
        live, so a concurrent retirement stands.
        """
        old_id = old if isinstance(old, str) else old["id"]
        with self._object_lock(old_id):
            fresh = self.get(old_id)
            if fresh["status"] not in LIVE_STATUSES:
                return
            fresh.update(status="superseded", status_reason="superseded")
            self._write(fresh)
            self._lifecycle(fresh, fresh["status_reason"], actor, owner)

    def _latest_approval(self, object_id: str) -> str:
        """The newest evidence id a person's action or words left on an object, or ``''``."""
        rows = self.db.execute(
            "SELECT approval_evidence FROM registry_decision_versions WHERE object_id = ? "
            "AND approval_evidence <> '' AND approval_evidence <> '[]' "
            "ORDER BY revision DESC LIMIT 1",
            (object_id,),
        )
        if not rows:
            return ""
        try:
            ids = json.loads(rows[0][0])
        except ValueError:
            return ""
        return ids[-1] if ids else ""

    def _named_by_session(self, obj: dict) -> bool:
        """Whether the record's author is its session's owner, as its import named them.

        That owner answers the record's conflict. A person who took the record
        as their own (``confirm``) wrote its author through the registry, so
        they cannot answer it, as for any record they wrote.
        """
        if obj.get("source_system") not in _wording._session_systems():
            return False
        return not self.db.execute(
            "SELECT 1 FROM registry_source_revisions WHERE source_system = 'registry'"
            " AND source_type = 'registry_lifecycle_event' AND source_id = ? LIMIT 1",
            (f"{obj['id']}:confirmed",),
        )

    def _wrote_record(self, actor: Actor, obj: dict) -> bool:
        """Whether ``actor`` wrote ``obj``, so it may not answer the record's conflict.

        The stored author counts, except a session record's owner as its import
        named them (``_named_by_session``). So does the token subject on the
        record's ``registry_write`` revision: an agent's record stores no
        author, and its writer is known only from that revision.
        """
        if not actor.sub:
            return False
        if actor.sub == obj["author"] and not self._named_by_session(obj):
            return True
        return any(
            str(labels.get("actor") or "").partition(":")[2] == actor.sub
            for labels in self._write_labels(obj["id"])
        )

    def _write_labels(self, object_id: str) -> list[dict]:
        """The verified caller facts on a record's ``registry_write`` revisions."""
        ids = [object_id, *_split.old_ids(self.db, object_id)]
        marks = ", ".join("?" for _ in ids)
        rows = self.db.execute(
            "SELECT source_labels FROM registry_source_revisions WHERE source_system = 'registry'"
            f" AND source_type = 'registry_write' AND source_id IN ({marks})",
            tuple(ids),
        )
        out = []
        for (raw,) in rows:
            try:
                labels = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                continue
            if isinstance(labels, dict):
                out.append(labels)
        return out

    def decision_owners(self, obj: dict) -> frozenset[str]:
        """The identities of the person whose decision ``obj`` is; empty when unknown.

        A person's decision is its author's alone, whoever's agent wrote it
        down. An agent's is the person's that its verified token or trusted
        session named, or whose session history it was read from. An owner that
        only a source's text states does not count. Neither does an imported
        author that is not an email address: another system's account name can
        equal someone else's dashboard name. A session id as the author stands
        for the person whose session it is. A Personal decision is always its
        ``scope_owner``'s.
        """
        if obj["kind"] not in CLAIM_KINDS:
            return frozenset()
        if _access.is_personal(obj):
            return frozenset({str(obj["scope_owner"])})
        from mira.registry.author_names import SESSION_ID, AuthorNames

        author, system = str(obj["author"] or ""), obj["source_system"]
        in_session = system in _wording._session_systems()
        owners: set[str] = set()
        if obj["author_kind"] == "human" and not (in_session and SESSION_ID.match(author)):
            if author and (not system or "@" in author):
                owners.add(author)
                # A person's token may be an issuer's user id; its owner names them.
                owners.update(
                    str(labels.get("owner") or "")
                    for labels in self._write_labels(obj["id"])
                    if labels.get("actor") == f"human:{author}"
                )
        elif in_session:
            owners.add(AuthorNames(self).session_owner(obj["id"]))
        else:
            owners.update(
                str(labels.get("owner") or "")
                for labels in self._write_labels(obj["id"])
                if str(labels.get("actor") or "").startswith("agent:")
            )
        return frozenset(who for owner in owners if (who := _wording.identity(owner)))

    def may_set_scope(self, obj: dict, access: AccessContext | None) -> bool:
        """The decision's own person, or an admin on the page."""
        return obj["kind"] == "decision" and self.may_retire(obj, access)

    @retried()
    def set_scope(
        self, object_id: str, scope: str, actor: Actor, access: AccessContext | None = None
    ) -> dict:
        """Correct who a decision is for. Its text, status and links do not change.

        A decision made Personal belongs to its own person (``decision_owners``),
        whoever asks.
        """
        self._require_human(actor, "change a scope")
        object_id = self.get_visible(object_id, access)["id"]

        def current() -> dict:
            obj = self.get_visible(object_id, access)
            if not self.may_set_scope(obj, access):
                raise Forbidden("only the decision's owner or an admin can change its scope")
            return obj

        people = (access or _access.DENIED).people
        return self._change_scope(object_id, scope, actor, current, people=people)

    def approves(self, approval: str, text: str, owner: str) -> bool:
        """Whether ``approval`` is a live decision in which ``owner`` typed exactly ``text``.

        An agent can word a record for a person who only said yes to something, so its
        text approves nothing. Neither does a retired one.
        """
        try:
            obj = self.get(approval)
        except NotFound:
            return False
        said = " ".join(str(obj.get("body") or obj["title"]).split())
        return (
            obj["kind"] == "decision"
            and obj["status"] in LIVE_STATUSES
            and is_person_record(obj)
            and obj["wording_source"] == _wording.HAND_TYPED
            and said.rstrip(".").casefold() == text.casefold()
            and bool(owner)
            and obj["typed_by"] == owner
            and owner in self.decision_owners(obj)
        )

    def backfill_scope(
        self,
        object_id: str,
        candidates: list[dict],
        approval: str,
        actor: Actor,
        *,
        still: Callable[[dict], bool],
        rehearsed: set[str] | None = None,
    ) -> bool:
        """Make an older shared decision Personal, for the operator's ``scope_backfill``.

        ``candidates`` is the whole set that its owner approved with ``approval``. Its
        digest is in the text they typed, so an approval of anything else counts for
        nothing. An imported decision never changes, nor one whose scope ever changed: an
        old approval cannot answer a later choice. The event in the decision's history
        is what an undo goes by.

        With ``rehearsed`` it answers or refuses the same and writes nothing. That is the
        set of decisions whose change was rehearsed before in the same run. Each counts as
        made for the next one, and this one is added.
        """
        row = next((r for r in candidates if r["decision_id"] == object_id), None)
        if row is None:
            raise Forbidden("this decision is not among those that were approved")
        run = _approval.digest(candidates)
        labels: dict[str, Any] = {_BACKFILL_RUN: run, "words": row["words"]}
        text = _approval.apply_text(run)

        def own(obj: dict) -> bool:
            """Not imported: everyone who may read imported history keeps it."""
            if obj["corpus_id"] or obj["source_system"] or self._scope_events(object_id):
                return False
            # An undo leaves the decision alone when it finds a link that is not here.
            links = self.relationships(object_id, direction="in", type="verifies")
            labels["evidence"] = sorted(link["id"] for link in links)
            return still(obj)

        return self._backfill(
            object_id, _access.PERSONAL, actor, own, approval, text, labels, rehearsed=rehearsed
        )

    def undo_backfill_scope(
        self,
        object_id: str,
        run: str,
        approval: str,
        actor: Actor,
        *,
        still: Callable[[dict], bool],
        rehearsed: set[str] | None = None,
    ) -> bool:
        """Give a decision back the scope it had before ``backfill_scope`` changed it.

        Its owner approves the undo of the whole ``run``, for their own decisions.
        ``rehearsed`` is as in ``backfill_scope``.
        """
        events = [e for e in self._scope_events(object_id) if e.get(_BACKFILL_RUN) == run]
        if not events:
            raise Forbidden("this run did not change this decision")

        def only(obj: dict) -> bool:
            """Whether that is still the only change of its scope. It was the first, so any
            other is later, whatever the clock said, and this approval is not for it."""
            return len(self._scope_events(object_id)) == 1 and still(obj)

        labels = {_BACKFILL_UNDONE: run}
        text = _approval.undo_text(run)
        before = events[0]["scope_before"]
        return self._backfill(
            object_id, before, actor, only, approval, text, labels, rehearsed=rehearsed
        )

    def scope_backfill_events(self, run: str) -> list[dict]:
        """The labels of each scope change that ``run`` made, and of each undo of one."""
        rows = self.db.execute(
            "SELECT source_labels FROM registry_source_revisions "
            "WHERE source_system = 'registry' AND parent_source_id = ?",
            (_BACKFILL_PARENT + run,),
        )
        return sorted((json.loads(raw) for (raw,) in rows), key=lambda e: e["object_id"])

    def _scope_events(self, object_id: str) -> list[dict]:
        """The labels of every scope change of one decision."""
        rows = self.db.execute(
            "SELECT source_labels FROM registry_source_revisions WHERE source_system = 'registry' "
            "AND source_type = 'registry_lifecycle_event' AND source_id = ?",
            (f"{object_id}:scope_changed",),
        )
        return [json.loads(raw) for (raw,) in rows]

    @retried()
    def _backfill(
        self,
        object_id: str,
        scope: str,
        actor: Actor,
        still: Callable[[dict], bool],
        approval: str,
        text: str,
        labels: dict[str, Any],
        *,
        rehearsed: set[str] | None,
    ) -> bool:
        """``set_scope`` by its owner's approval instead of a person's own rights.

        ``still`` tests the locked row. When it no longer holds, nothing changes and the
        answer is False.
        """

        def current() -> dict:
            obj = self.get(object_id)
            if not still(obj):
                raise _ScopeMoved
            owners = self.decision_owners(obj)
            if len(owners) != 1 or not self.approves(approval, text, *owners):
                raise Forbidden(f'its owner did not approve this: they must record "{text}"')
            return obj

        try:
            # With the approval's lock, so that it cannot be retired before this is written.
            approval = self.get(approval)["id"]
            self._change_scope(
                object_id,
                scope,
                actor,
                current,
                labels=labels,
                parent=_BACKFILL_PARENT
                + str(labels.get(_BACKFILL_RUN, labels.get(_BACKFILL_UNDONE))),
                hold={approval},
                rehearsed=rehearsed,
            )
        except NotFound:
            raise Forbidden("the approval or the decision does not exist") from None
        except _ScopeMoved:
            return False
        return True

    def _change_scope(
        self,
        object_id: str,
        scope: str,
        actor: Actor,
        current: Callable[[], dict],
        *,
        people: frozenset[str] = frozenset(),
        labels: dict[str, Any] | None = None,
        parent: str = "",
        hold: Iterable[str] = (),
        rehearsed: set[str] | None = None,
    ) -> dict:
        """Write a scope. ``current`` reads the locked row, and raises to refuse.

        ``people`` are the caller's own identities, to pick an owner known by two.
        ``hold`` are other records to lock with it, because ``current`` reads them.
        ``rehearsed`` stops it after the last check, before the first write.
        """
        requeued = False
        # Both ends of each replacement, so that no other one's scope changes
        # between the audience check and the write.
        locked = {object_id, *hold, *self._replacement_ends(object_id)}
        with self._object_locks(locked):
            if not locked.issuperset(self._replacement_ends(object_id)):
                raise RegistryBusy  # one was linked meanwhile: start again with its lock
            obj = current()
            before = obj["scope"]
            if scope == before:
                return obj
            owners = self.decision_owners(obj)
            # A person can have an issuer's user id and an email address. Both the
            # page and their agents' tokens know them by the address.
            named = people & owners or owners
            owner = min(named, key=lambda who: ("@" not in who, who), default="")
            obj.update(scope=scope, scope_owner=owner)
            if scope == _access.PERSONAL:
                if not owner:
                    raise RegistryError(f"{object_id} names no person, so it cannot be personal")
                for rel in self.relationships(object_id, direction="out"):
                    if self._replaced_by_link(rel):
                        self._require_same_audience(obj, self.get(rel["target_id"]))
            elif before == _access.PERSONAL:
                self.require_shareable(object_id, shared=rehearsed or ())
            self._validate(obj)
            if rehearsed is not None:
                rehearsed.add(object_id)
                return obj
            # Shared decisions recorded while it was Personal were not compared with it.
            requeued = self.conflict_check_reason(object_id) == PRIVATE or (
                before == _access.PERSONAL and obj["status"] in LIVE_STATUSES
            )
            if requeued:
                obj["conflict_check"] = "pending"
            self._write(obj)
            if requeued:
                self.db.execute(
                    "UPDATE registry_decisions SET conflict_check_reason = ? WHERE id = ?",
                    (QUEUED, object_id),
                )
            self._lifecycle(
                obj,
                "scope_changed",
                actor,
                labels={**(labels or {}), "scope_before": before, "scope": scope},
                parent=parent,
            )
            self._share_evidence_like(obj)
            saved = self.get(object_id)
        if requeued:
            _wake_recheck()
        return saved

    def require_shareable(self, object_id: str, *, shared: Collection[str] = ()) -> None:
        """Refuse to share a decision that a Personal one replaced.

        Those in ``shared`` count as shared already.
        """
        for rel in self.relationships(object_id, direction="in"):
            if rel["source_id"] in shared:
                continue
            if self._replaced_by_link(rel) and _access.is_personal(self.get(rel["source_id"])):
                raise RegistryError(
                    f"a personal decision replaced {object_id}; share that one first"
                )

    @staticmethod
    def _replaced_by_link(rel: dict) -> bool:
        """Whether this link replaces a decision, or did until its source was retired.

        The replaced decision's versions say that it ended and applied again, so
        a retired replacement must not be hidden from its readers either. Any
        other withdrawn link never replaced anything (``settle_waiting_links``).
        """
        return rel["type"] in ANCESTRY_TYPES and (
            rel["status"] == "active"
            or (rel["status"] == "withdrawn" and rel["relation"] == _REPLACEMENT_RETIRED)
        )

    def _replacement_ends(self, object_id: str) -> set[str]:
        """Both ends of every link by which a record replaced another or was replaced."""
        return {
            end
            for rel in self.relationships(object_id)
            if self._replaced_by_link(rel)
            for end in (rel["source_id"], rel["target_id"])
        }

    def _share_evidence_like(self, obj: dict) -> None:
        """Give the evidence recorded for this decision the audience of all it verifies.

        Evidence is Personal while any decision it verifies is. When those belong
        to two people it names no owner, so only an admin on the page reads it.
        """
        links = self.relationships(obj["id"], direction="in", type="verifies")
        for evidence_id in sorted({r["source_id"] for r in links}):
            # Two of its decisions can change at once; the later one reads both.
            with self._object_lock(evidence_id):
                verified = self.relationships(evidence_id, direction="out", type="verifies")
                targets = self._get_many(r["target_id"] for r in verified).values()
                owners = {t["scope_owner"] for t in targets if _access.is_personal(t)}
                evidence = self.get(evidence_id)
                shared = "repo" if evidence["repo"] else "org"
                evidence.update(
                    scope=_access.PERSONAL if owners else shared,
                    scope_owner=owners.pop() if len(owners) == 1 else "",
                )
                self._write(evidence)

    @retried()
    def resolve_conflict(
        self,
        object_id: str,
        choice: str,
        actor: Actor,
        access: AccessContext | None = None,
        *,
        owner: OwnerApproval | None = None,
    ) -> dict:
        """A person answers keep, supersede, or defer for this record's session.

        keep retires this record and leaves the existing one in force.
        supersede replaces the existing record with this one. With ``owner``,
        the gateway-bound approval is stored as evidence on each record
        the answer changes. Defer changes no record.
        """
        if not actor.is_human:
            raise Forbidden("resolve_conflict needs a person; an agent token cannot answer")
        if object_id.startswith(_screening.CONFLICT_PREFIX):
            return self._answer_text_conflict(object_id, choice, actor, access, owner)
        object_id = self.get_visible(object_id, access)["id"]
        replaced: set[str] = set()
        if choice == "supersede":
            # Locked with it, so that no scope changes after the audience check.
            replaced = {r["target_id"] for r in self._open_conflicts(object_id)}
        with self._object_locks({object_id, *replaced}):
            obj = self.get_visible(object_id, access)
            if self._wrote_record(actor, obj):
                raise Forbidden("the author of a record cannot resolve its conflict")
            if choice not in ("keep", "supersede", "defer"):
                raise RegistryError("choice must be keep, supersede, or defer")
            if obj["status"] not in LIVE_STATUSES:
                raise RegistryError(f"{object_id} is {obj['status']}, not recorded")
            conflicts = self._open_conflicts(object_id)
            if not conflicts:
                raise RegistryError("no open conflict to answer")
            # Every object the answer touches must be visible to this caller.
            self._require_affected_visible(object_id, [r["target_id"] for r in conflicts], access)
            if choice == "supersede":
                if not replaced.issuperset(r["target_id"] for r in conflicts):
                    raise RegistryBusy  # one was found meanwhile: start again with its lock
                for r in conflicts:
                    self._require_same_audience(obj, self.get(r["target_id"]))
            now = self.clock()
            if choice == "defer":
                # The record and its conflict stay as they are. The question is not
                # asked again. A conflict that stops work still does.
                self._record_answer(object_id, obj["session"], "defer", actor)
                self._settle_conflicts(obj, conflicts, choice, actor)
                return self.get(object_id)
            self._record_answer(object_id, obj["session"], choice, actor)
            self._settle_conflicts(obj, conflicts, choice, actor)
            if choice == "keep":
                obj.update(
                    status="retired",
                    status_reason="conflicts_with_existing",
                    decided_by=actor.sub,
                    decided_at=now,
                )
                self._write(obj)
                self._lifecycle(obj, "retired_keep_existing", actor, owner)
                words = self._current_words(object_id) if owner else ""
                for r in conflicts:
                    self._set_rel_status(
                        object_id, r["target_id"], "conflicts_with", "kept_existing", actor.sub
                    )
                    self._rel_receipt(
                        object_id, r["target_id"], "conflicts_with", actor, "kept existing", words
                    )
                return self.get(object_id)

            obj.update(decided_by=actor.sub, decided_at=now)
            if obj["realization"] == "merged_with_conflict":
                obj["realization"] = "merged"
            if obj["conflict_check"] in _OPEN_CHECKS:
                obj["conflict_check"] = "done"
                self.db.execute(
                    "UPDATE registry_decisions SET conflict_check_reason = '' WHERE id = ?",
                    (object_id,),
                )
            self._write(obj)
            approval = self._lifecycle(obj, "resolved_supersede", actor, owner)
            words = self._current_words(object_id) if owner else ""
            if isinstance(owner, SignedInSessionQuote):
                approval = words
            for r in conflicts:
                target = r["target_id"]
                self._set_rel_status(
                    object_id, target, "conflicts_with", "superseded_existing", actor.sub
                )
                self._rel_receipt(
                    object_id, target, "conflicts_with", actor, "superseded existing", words
                )
                self._add_rel(object_id, target, "supersedes", actor)
                self._rel_receipt(
                    object_id, target, "supersedes", actor, "supersession chosen", approval
                )
                # Re-read under the target's lock: a concurrent retirement stands.
                with self._object_lock(target):
                    old = self.get(target)
                    if old["status"] in LIVE_STATUSES:
                        old.update(status="superseded", status_reason="superseded")
                        self._write(old)
                        self._lifecycle(old, "superseded", actor, owner)
            return self.get(object_id)

    def _people_of(self, obj: dict) -> list[str]:
        """Whose work this record is: its author, or the person whose agent wrote it."""
        if obj["author_kind"] == "human":
            names = [obj["decided_by"] or obj["author"]]
        else:
            rows = self.db.execute(
                "SELECT original_identity FROM registry_attributions "
                "WHERE object_id = ? AND role = 'invoking_actor' ORDER BY original_identity",
                (obj["id"],),
            )
            names = [name for (name,) in rows]
        return [_wording.identity(name) for name in names if name]

    def _whose(self, obj: dict) -> str:
        """The person an answer about this record covers. When nobody knows them, the record
        alone: the answer then never reaches another record."""
        return next(iter(self._people_of(obj)), "") or obj["id"]

    def _settle_conflicts(
        self, obj: dict, conflicts: list[dict], choice: str, actor: Actor
    ) -> None:
        """Keep the answer with the words, so no other text of the same person's work asks again."""
        person = self._whose(obj)
        for r in conflicts:
            _screening.settle(
                self.db,
                r["target_id"],
                r["new_clause"],
                obj.get("ticket") or "",
                person,
                choice,
                actor.owner or actor.sub,
                self.clock(),
            )

    def _answer_text_conflict(
        self,
        key: str,
        choice: str,
        actor: Actor,
        access: AccessContext | None,
        owner: OwnerApproval | None,
    ) -> dict:
        """A person's answer to a conflict that a ticket or plan check found.

        Only the person whose text was checked and the decision's author may answer.
        ``supersede``: the new ask wins. The author's own decision is marked replaced.
        Another author's is not: the caller saw one clause of a text, not whose decision
        would change for everyone. ``replaces`` says so, and ``supersede_decision``
        replaces it for everyone and tells its author. Work nobody asked for contradicts nothing,
        so accepting it never replaces what they did ask for.
        """
        if choice not in ("keep", "supersede", "defer"):
            raise RegistryError("choice must be keep, supersede, or defer")
        found = _screening.question(self.db, key)
        if found is None:
            raise NotFound(f"no registry object {key}")
        with self._object_lock(found["existing_id"]):
            existing = self.get_visible(found["existing_id"], access)
            who = {_wording.identity(value) for value in (actor.sub, actor.owner) if value}
            made = _wording.identity(existing["decided_by"] or existing["author"]) in who
            if not made and found["person"] not in who:
                raise Forbidden("only the person whose work this is about can answer it")
            replaces = choice == "supersede" and made
            replaces = replaces and found["relation"] != _screening.UNREQUESTED
            # One transaction with the answer: the lock opened it, and nested ones join it.
            if replaces:
                self._replace(existing, actor, owner)
            _screening.answer(self.db, key, choice, actor.owner or actor.sub, self.clock())
        return {
            "id": key,
            "existing_id": existing["id"],
            "choice": choice,
            "replaces": replaces,
        }

    # The expiry wrote ``rejected``. A ``retired`` row was retired by a person, who may
    # give any reason.
    _EXPIRED = "status = 'rejected' AND status_reason = 'expired'"
    _RECOVERED_EVENT = "recovered_from_expiry"

    @retried()
    def recover_expired(self, batch: int = 500) -> dict:
        """Give every claim the former 14-day expiry rejected the state it would have had.

        No person rejected these rows; automation did. Each becomes a live
        ``recorded`` record, or ``superseded`` when an active ``supersedes`` /
        ``corrects`` link points at it or a later live record of the same source
        passage replaced it. Authorship is unchanged: a person's row stays a
        person's, an agent's stays an agent's. Conflict findings recorded on
        it stay with it in the conflict system. Each row gets one
        ``recovered_from_expiry`` lifecycle version. A row a person retired or
        rejected keeps its state. Safe to repeat: a recovered row no longer
        matches. Returns ``{"recorded": n, "superseded": n, "by_source": {..}}``.
        """
        out: dict[str, Any] = {"recorded": 0, "superseded": 0, "by_source": {}}
        while True:
            listed = self._select(f"{self._EXPIRED} ORDER BY id LIMIT ?", (batch,))
            if not listed:
                return out
            for row in listed:
                with self._object_lock(row["id"]):
                    obj = self.get(row["id"])  # re-read: a person may have acted since
                    if (obj["status"], obj["status_reason"]) != ("rejected", "expired"):
                        continue
                    if self._replaced(obj):
                        obj.update(status="superseded", status_reason="superseded")
                    else:
                        obj.update(status="recorded", status_reason="")
                    self._write(obj)
                    self._lifecycle(obj, self._RECOVERED_EVENT, None)
                    out[obj["status"]] += 1
                    source = obj["source_system"] or "registry"
                    out["by_source"][source] = out["by_source"].get(source, 0) + 1

    def _replaced(self, obj: dict) -> bool:
        """Whether something newer already replaced ``obj``, as if it had never expired.

        An active ``supersedes`` / ``corrects`` link into it, or a later live
        record of the same source passage (an imported ``identity:hash``
        source id whose identity matches and whose text hash differs).
        """
        for type in ANCESTRY_TYPES:
            if any(
                r["status"] == "active"
                for r in self.relationships(obj["id"], direction="in", type=type)
            ):
                return True
        system, source_id = obj["source_system"], obj["source_id"]
        match = re.fullmatch(r"(?P<identity>.+):[0-9a-f]{16}", source_id or "")
        if not system or not match:
            return False
        identity = _like_escape(match["identity"])
        later = self.db.execute(
            f"SELECT 1 FROM {_tables.table(obj['kind'])} WHERE source_system = ? "
            "AND source_id LIKE ? ESCAPE '!' AND source_id <> ? AND id <> ? AND created_at > ? "
            # A later row the expiry also caught counts: recovery brings it back too.
            f"AND ({_LIVE} OR ({self._EXPIRED})) "
            "LIMIT 1",
            (system, f"{identity}:%", source_id, obj["id"], obj["created_at"]),
        )
        return bool(later)

    def expiry_recovery_counts(self) -> dict:
        """Rows the former expiry still holds, and rows recovered, by source system and state."""
        remaining: dict[str, int] = {}
        for system, count in self.db.execute(
            f"SELECT source_system, COUNT(*) FROM registry_decisions WHERE {self._EXPIRED} "
            "GROUP BY source_system"
        ):
            remaining[system or "registry"] = int(count)
        suffix = f":{self._RECOVERED_EVENT}"
        ids = [
            str(r[0])[: -len(suffix)]
            for r in self.db.execute(
                "SELECT DISTINCT source_id FROM registry_source_revisions "
                "WHERE source_system = 'registry' AND source_type = 'registry_lifecycle_event' "
                "AND source_id LIKE ?",
                (f"%{suffix}",),
            )
        ]
        # Events written before the split name the record by its reg_ id.
        ids = [self.current_id(i) if i.startswith(_tables.LEGACY_PREFIX) else i for i in ids]
        recovered: dict[str, dict[str, int]] = {}
        for start in range(0, len(ids), _IN_BATCH):
            chunk = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in chunk)
            for system, status, count in self.db.execute(
                "SELECT source_system, status, COUNT(*) FROM registry_decisions "
                f"WHERE id IN ({marks}) GROUP BY source_system, status",
                chunk,
            ):
                by = recovered.setdefault(system or "registry", {})
                by[status] = by.get(status, 0) + int(count)
        return {"still_expired": remaining, "recovered": recovered}

    _APPROVED_MARK = "approved_before_records"
    # Lifecycle events the old approve() and resolve_conflict(supersede) routes wrote.
    # Both required a person; merged_pr auto-approval, imports and source
    # restores never wrote them.
    _PERSON_APPROVAL_EVENTS = ("approved", "approved_supersede")
    _TIER_EVENT = "tier_from_person_approval"

    @retried()
    def settle_approved_tiers(self, batch: int = 500) -> dict:
        """Give the explicit_human tier to claims a person approved before records.

        Migration 015 marks claim rows that were ``approved`` with status
        reason ``approved_before_records`` and keeps their author and tier.
        Here a marked row becomes ``explicit_human`` only when a person
        approved it through the registry: a ``registry_lifecycle_event`` for
        ``approved`` or ``approved_supersede`` whose actor is a person. Each
        upgraded row gets one lifecycle version naming it. ``decided_by`` alone
        is not evidence (history imports set it to a session id), nor is
        ``approved`` (merged_pr auto-approval, review-learning rules and source
        restores set it with no person). Every marked row then loses the mark.
        Safe to repeat. Returns ``{"explicit_human": n, "unchanged": n}``.
        """
        out = {"explicit_human": 0, "unchanged": 0}
        while True:
            listed = self._select(
                "status_reason = ? ORDER BY id LIMIT ?", (self._APPROVED_MARK, batch)
            )
            if not listed:
                return out
            for row in listed:
                with self._object_lock(row["id"]):
                    obj = self.get(row["id"])  # re-read: a person may have acted since
                    if obj["status_reason"] != self._APPROVED_MARK:
                        continue
                    obj["status_reason"] = ""
                    upgrade = (
                        obj["authority_tier"] != "explicit_human"
                        and obj["status"] in LIVE_STATUSES
                        and self._person_approved(obj["id"])
                    )
                    if upgrade:
                        obj["authority_tier"] = "explicit_human"
                    self._write(obj)
                    if upgrade:
                        self._lifecycle(obj, self._TIER_EVENT, None)
                    out["explicit_human" if upgrade else "unchanged"] += 1

    def _person_approved(self, object_id: str) -> bool:
        """Whether a person approved ``object_id`` through the registry's approve routes."""
        # Events written before the split name the record by an earlier id.
        names = [object_id, *self.earlier_ids(object_id)]
        for event in self._PERSON_APPROVAL_EVENTS:
            for (labels,) in self.db.execute(
                "SELECT source_labels FROM registry_source_revisions "
                "WHERE source_system = 'registry' AND source_type = 'registry_lifecycle_event' "
                f"AND source_id IN ({', '.join('?' for _ in names)})",
                [f"{name}:{event}" for name in names],
            ):
                try:
                    stated = json.loads(labels or "{}")
                except ValueError:
                    continue
                if (
                    isinstance(stated, dict)
                    and stated.get("event") == event
                    and str(stated.get("actor", "")).startswith("human:")
                ):
                    return True
        return False

    def settle_waiting_links(self) -> int:
        """Settle ancestry links that waited for an approval before records replaced proposals.

        Migration 015 marks them ``withdrawn`` with relation ``awaiting_person``.
        Each is applied now when the older record is an agent's own, or becomes
        an open ``conflicts_with`` finding when it is a person's. Returns the
        number settled; safe to run repeatedly.
        """
        system = Actor("agent", "registry-migration")
        rows = self.db.execute(
            f"SELECT {', '.join(_REL_COLS)} FROM registry_relationships "
            "WHERE status = 'withdrawn' AND relation = 'awaiting_person' "
            "AND type IN ('supersedes', 'corrects') ORDER BY created_at, id"
        )
        settled = 0
        for rel in (self._rel(r) for r in rows):
            new_id, old_id, type = rel["source_id"], rel["target_id"], rel["type"]
            self._set_rel_status(new_id, old_id, type, "withdrawn", "registry-migration")
            self.db.execute(
                "UPDATE registry_relationships SET relation = '' "
                "WHERE source_id = ? AND target_id = ? AND type = ?",
                (new_id, old_id, type),
            )
            try:
                new, old = self.get(new_id), self.get(old_id)
            except NotFound:
                settled += 1
                continue
            if new["status"] in LIVE_STATUSES and old["status"] in LIVE_STATUSES:
                try:
                    if self._is_human(old) and new["authority_tier"] != "explicit_human":
                        verb = "correct" if type == "corrects" else "supersede"
                        self._add_rel(
                            new_id,
                            old_id,
                            "conflicts_with",
                            system,
                            status="active",
                            relation="reverses",
                            new_clause=f"{new_id} would {verb} {old_id}",
                        )
                        self._rel_receipt(
                            new_id, old_id, "conflicts_with", system, "recorded as a conflict"
                        )
                    else:
                        self._add_rel(new_id, old_id, type, system, status="active")
                        self._rel_receipt(new_id, old_id, type, system, "recorded active")
                        self._replace(old, system)
                except RegistryError as exc:
                    logger.warning("Could not settle %s %s %s: %s", new_id, type, old_id, exc)
            settled += 1
        return settled

    # ── realization ───────────────────────────────────────────────────

    def _on_branch(self, repo: str, branch: str) -> list[dict]:
        return self._select(
            "LOWER(repo) = ? AND branch = ? AND status = 'recorded'", (repo.lower(), branch)
        )

    def on_push(self, repo: str, branch: str) -> list[str]:
        changed = []
        for listed in self._on_branch(repo, branch):
            changed += self._push_event(listed["id"], repo, branch)
        return changed

    @retried()
    def _push_event(self, object_id: str, repo: str, branch: str) -> list[str]:
        with self._object_lock(object_id):
            obj = self.get(object_id)  # re-read and recheck under the lock
            if not self._on_this_branch(obj, repo, branch) or obj["realization"] != "stated":
                return []
            obj["realization"] = "in_progress"
            self._write(obj)
            self._lifecycle(obj, "realization_in_progress", None)
            return [obj["id"]]

    @staticmethod
    def _on_this_branch(obj: dict, repo: str, branch: str) -> bool:
        return (
            obj["repo"].lower() == repo.lower()
            and obj["branch"] == branch
            and obj["status"] in LIVE_STATUSES
            and obj["kind"] in CLAIM_KINDS
        )

    def on_pull_request(
        self,
        repo: str,
        branch: str,
        *,
        action: str,
        merged: bool = False,
        pr_url: str = "",
        merge_commit: str = "",
        merged_at: float | None = None,
    ) -> list[str]:
        """Apply one PR event to every claim recorded on ``branch``.

        ``merged_at`` is when the source says the PR merged (GitHub's
        ``merged_at``), not when the event arrived.
        """
        changed = []
        for listed in self._on_branch(repo, branch):
            if listed["realization"] in ("merged", "merged_with_conflict"):
                continue
            changed += self._locked_pull_request_event(
                listed["id"],
                lambda obj: self._on_this_branch(obj, repo, branch),
                (action, merged, pr_url, merge_commit),
                merged_at,
            )
        # The same ticket's other decisions in this repository follow this PR.
        return changed + self.follow_tickets_of(changed, repo=repo)

    @retried()
    def _locked_pull_request_event(
        self,
        object_id: str,
        applies: Callable[[dict], bool],
        event: tuple[str, bool, str, str],
        merged_at: float | None,
    ) -> list[str]:
        """``_pull_request_event`` for a record that still matches once it is locked.

        Each record starts again by itself, so the ones already changed stay in
        their caller's list and their tickets follow.
        """
        with self._object_lock(object_id):
            obj = self.get(object_id)
            if not applies(obj):
                return []
            return self._pull_request_event(obj, *event, merged_at=merged_at)

    @patience(math.inf)  # a merge is reported once, as a webhook is
    def observe_merge(
        self,
        repo: str,
        *,
        merge_sha: str,
        head_sha: str = "",
        commit_shas: Iterable[str] = (),
        session_ids: Iterable[str] = (),
        merged_at: float | None = None,
    ) -> dict:
        """Apply one merge a CI job reported, with no source branch to go on.

        Claims record their repo, branch and session but no commit, so a claim
        matches when its session is in ``session_ids``, or when verification
        evidence in ``repo`` names that session and was recorded at ``head_sha``
        or one of ``commit_shas``. The transition is the webhook's merge:
        ``merged``, or ``merged_with_conflict`` on an unresolved conflict. Work
        objects in the matched sessions get ``merge_commit`` only. ``merged_at``
        is the merge time the report gives; without it the ticket's other
        decisions do not follow this merge (``no_merge_time``).
        """
        sessions = {s.strip() for s in session_ids if s and s.strip()}
        # Sessions that only Personal evidence names: they match Personal claims alone.
        private_sessions: set[str] = set()
        matched_by: list[str] = ["session_ids"] if sessions else []
        # Git SHAs are hex: compare them case-insensitively.
        revisions = sorted({s.strip().lower() for s in (head_sha, *commit_shas) if s and s.strip()})
        if revisions:
            found: set[str] = set()
            for chunk in _chunks(revisions):
                marks = ", ".join("?" for _ in chunk)
                rows = self.db.execute(
                    "SELECT DISTINCT session, scope FROM registry_evidence "  # noqa: S608
                    "WHERE LOWER(repo) = ? "
                    f"AND session != '' AND LOWER(tested_revision) IN ({marks})",
                    (repo.lower(), *chunk),
                )
                for session, scope in rows:
                    named = private_sessions if scope == _access.PERSONAL else found
                    named.add(str(session))
            if found - sessions:
                matched_by.append("evidence_revision")
            sessions |= found
            private_sessions -= sessions

        def applies(obj: dict) -> bool:
            return self._merge_candidate(obj, repo, sessions) or (
                _access.is_personal(obj) and self._merge_candidate(obj, repo, private_sessions)
            )

        changed: list[str] = []
        listed_rows: list[dict] = []
        for chunk in _chunks(sorted(sessions | private_sessions)):
            marks = ", ".join("?" for _ in chunk)
            listed_rows += self._select(
                f"LOWER(repo) = ? AND session IN ({marks}) "  # noqa: S608
                "AND status = 'recorded' "
                "AND realization NOT IN ('merged', 'merged_with_conflict')",
                (repo.lower(), *chunk),
            )
        for listed in listed_rows:
            changed += self._locked_pull_request_event(
                listed["id"],
                applies,
                ("closed", True, "", merge_sha),
                merged_at,
            )
        changed += self._record_work_merge(repo, sessions, merge_sha)

        # The report goes back to a CI job, which reads nobody's Personal decision.
        def shared(ids: list[str]) -> list[str]:
            rows = self._get_many(ids)
            return [i for i in ids if not _access.is_personal(rows.get(i, {}))]

        # The tickets' other decisions in this repository follow this merge, but
        # not one that only a Personal decision matched: everyone reads them.
        changed = shared(changed)
        changed += shared(self.follow_tickets_of(changed, repo=repo))
        return {
            "changed": changed,
            "matched_by": matched_by or ["none"],
        }

    def _record_work_merge(self, repo: str, sessions: set[str], merge_sha: str) -> list[str]:
        """Set ``merge_commit`` on the matched sessions' work objects, once.

        ``delivery_state`` is left alone: no delivery state means merged, and
        ``shipped`` is a person's call, not a merge's.
        """
        changed: list[str] = []
        for chunk in _chunks(sorted(sessions)):
            marks = ", ".join("?" for _ in chunk)
            listed_rows = self._select(
                f"LOWER(repo) = ? AND session IN ({marks}) AND merge_commit = ''",  # noqa: S608
                (repo.lower(), *chunk),
                kind="work",
            )
            for listed in listed_rows:
                changed += self._record_one_work_merge(listed["id"], repo, sessions, merge_sha)
        return changed

    @retried()
    def _record_one_work_merge(
        self, work_id: str, repo: str, sessions: set[str], merge_sha: str
    ) -> list[str]:
        with self._object_lock(work_id):
            obj = self.get(work_id)  # re-read and recheck under the lock
            if (
                obj["kind"] != "work"
                or obj["merge_commit"]
                or obj["repo"].lower() != repo.lower()
                or obj["session"] not in sessions
            ):
                return []
            obj["merge_commit"] = merge_sha
            self._write(obj)
            return [obj["id"]]

    @staticmethod
    def _merge_candidate(obj: dict, repo: str, sessions: set[str]) -> bool:
        return (
            obj["repo"].lower() == repo.lower()
            and obj["session"] in sessions
            and obj["status"] in LIVE_STATUSES
            and obj["kind"] in CLAIM_KINDS
        )

    def _pull_request_event(
        self,
        obj: dict,
        action: str,
        merged: bool,
        pr_url: str,
        merge_commit: str,
        *,
        merged_at: float | None = None,
        via_ticket: str = "",
    ) -> list[str]:
        """One PR transition. Its history event records the source merge time
        (``merged_at``) and, for a change ``follow_ticket`` made, the ticket it
        followed (``via_ticket``), so that change is never another ticket's
        evidence of a pull request."""
        changed: list[str] = []
        if obj["realization"] not in ("merged", "merged_with_conflict"):
            before = (obj["realization"], obj["status"])
            if pr_url:
                obj["pr"] = pr_url
            if action == "closed" and merged:
                obj["merge_commit"] = merge_commit
                self._merge(obj)
            elif action == "closed":
                obj["realization"] = "abandoned"
            elif action in ("opened", "reopened", "ready_for_review", "synchronize"):
                if obj["realization"] in ("stated", "in_progress", "abandoned"):
                    obj["realization"] = "submitted"
            self._write(obj)
            if (obj["realization"], obj["status"]) != before:
                changed.append(obj["id"])
                labels: dict[str, Any] = {}
                if merged_at is not None and action == "closed" and merged:
                    labels["merged_at"] = float(merged_at)
                if via_ticket:
                    labels["via_ticket"] = via_ticket
                self._lifecycle(obj, f"realization_{obj['realization']}", None, labels=labels)
        return changed

    def _merge(self, obj: dict) -> None:
        """A merge records realization only (registry authority policy).

        It never makes an agent's record a person's and never resolves a
        conflict: a merged PR is not evidence that a person stands behind it.
        """
        if self.unresolved(obj):
            obj["realization"] = "merged_with_conflict"
            return
        obj["realization"] = "merged"

    # ── decisions follow their ticket's pull request ──────────────────

    def ticket_pull_request(self, ticket: str, repo: str = "") -> dict | None:
        """The pull request the registry already holds for one ticket.

        Read only from stored records: the decisions on the ticket that a PR
        event or reported merge already moved (their ``pr``, ``merge_commit``
        and realization), and the merge commit a CI-reported merge set on the
        ticket's work item. A pull request is its ``pr`` link; a merge commit
        no stored decision ties to a link counts as a pull request of its own.

        With ``repo``, only that repository's decisions, and the work item's
        merge commit only when the work item is in it: one repository's pull
        request never speaks for another's decisions. A decision whose PR
        state came from following another ticket (``via_ticket``) is not
        evidence for this one. Neither is a Personal decision: its pull request
        would move decisions of people who may not know that it exists.

        ``state`` is ``merged``, ``open`` (a decision carrying it is
        ``submitted`` and none was merged or abandoned), ``closed``, or
        ``several`` when the ticket holds more than one pull request: an epic
        or a ticket with a reopened PR. Only one pull request says which PR
        built a decision, so ``several`` moves nothing. ``merged_at`` is the
        earliest merge time the source gave for that PR (GitHub's
        ``merged_at`` or a reported merge's), or ``None`` when no stored
        merge carries one. ``None`` when nothing is stored.
        """
        key = str(ticket or "").strip().upper()
        belongs = ticket_decisions_sql([key], operative=True)
        if belongs is None:
            return None
        where, params = belongs[0], list(belongs[1])
        if repo:
            where += " AND LOWER(repo) = ?"
            params.append(repo.lower())
        rows = self._select(
            f"{where} AND {_access.SHARED_SQL} AND (pr <> '' OR merge_commit <> '') "
            "AND realization IN ('submitted', 'merged', 'merged_with_conflict', 'abandoned')",
            params,
        )
        history = self._realization_history([r["id"] for r in rows])
        rows = [r for r in rows if not self._inherited(r, history.get(r["id"], []), key)]
        work = self._get_direct(_tables.work_key(key))
        work_commit = ""
        if work and work["kind"] == "work" and (not repo or work["repo"].lower() == repo.lower()):
            work_commit = work["merge_commit"]
        merged_states = ("merged", "merged_with_conflict")
        # Merge commits a stored decision ties to a PR link.
        tied: dict[str, set[str]] = {}
        for r in rows:
            if r["pr"] and r["merge_commit"]:
                tied.setdefault(r["merge_commit"].lower(), set()).add(r["pr"])
        names: set[str] = {r["pr"] for r in rows if r["pr"]}
        commits = {r["merge_commit"].lower() for r in rows if r["merge_commit"]}
        if work_commit:
            commits.add(work_commit.lower())
        names |= {c for c in commits if c not in tied}
        # One PR link with two merge commits, or one commit on two links, is not one PR.
        several = len(names) > 1 or any(len(prs) > 1 for prs in tied.values())
        several = several or len({c for c in commits if c in tied}) > 1
        if not names:
            return None
        if several:
            return {
                "state": "several",
                "pr": "",
                "merge_commit": "",
                "source": "",
                "merged_at": None,
                "pull_requests": sorted(names),
            }
        (name,) = names
        merged = [r for r in rows if r["realization"] in merged_states]
        # A source with a PR link first, then the oldest, then by id.
        by_choice = lambda r: (not r["pr"], float(r["created_at"] or 0), r["id"])  # noqa: E731
        found: dict[str, Any] = {"pull_requests": [name], "merged_at": None}
        if merged:
            best = min(merged, key=by_choice)
            found.update(
                state="merged",
                pr=next((r["pr"] for r in merged if r["pr"]), ""),
                merge_commit=next((r["merge_commit"] for r in merged if r["merge_commit"]), ""),
                source=best["id"],
                merged_at=self._first_merge_time([history.get(r["id"], []) for r in merged]),
            )
        elif work_commit:
            found.update(
                state="merged", pr="", merge_commit=work_commit, source=_tables.work_key(key)
            )
        elif any(r["realization"] == "abandoned" for r in rows):
            source = min((r for r in rows if r["realization"] == "abandoned"), key=by_choice)
            found.update(state="closed", pr=source["pr"], merge_commit="", source=source["id"])
        else:
            source = min(rows, key=by_choice)
            found.update(state="open", pr=source["pr"], merge_commit="", source=source["id"])
        return found

    def _realization_history(self, object_ids: Iterable[str]) -> dict[str, list[dict]]:
        """Each decision's realization events, oldest first, with their stored labels."""
        events: dict[str, tuple[str, int, str]] = {}
        for chunk in _chunks(sorted({str(i) for i in object_ids if i})):
            marks = ", ".join("?" for _ in chunk)
            for object_id, revision, realization, evidence in self.db.execute(
                "SELECT object_id, revision, realization, realization_evidence "  # noqa: S608
                f"FROM registry_decision_versions WHERE object_id IN ({marks}) "
                "AND realization_evidence <> '' AND realization_evidence <> '[]'",
                chunk,
            ):
                try:
                    ids = json.loads(evidence)
                except ValueError:
                    continue
                for eid in ids if isinstance(ids, list) else []:
                    events[str(eid)] = (str(object_id), int(revision), str(realization))
        labels: dict[str, dict] = {}
        for chunk in _chunks(sorted(events)):
            marks = ", ".join("?" for _ in chunk)
            for eid, raw in self.db.execute(
                "SELECT evidence_id, source_labels FROM registry_source_revisions "  # noqa: S608
                f"WHERE evidence_id IN ({marks})",
                chunk,
            ):
                try:
                    value = json.loads(raw) if raw else {}
                except ValueError:
                    value = {}
                labels[str(eid)] = value if isinstance(value, dict) else {}
        out: dict[str, list[dict]] = {}
        for eid, (object_id, revision, realization) in events.items():
            out.setdefault(object_id, []).append(
                {"revision": revision, "realization": realization, "labels": labels.get(eid, {})}
            )
        for found in out.values():
            found.sort(key=lambda e: e["revision"])
        return out

    @staticmethod
    def _inherited(row: dict, history: list[dict], ticket: str) -> bool:
        """The row's PR state was copied from another ticket's pull request."""
        if not history:
            return False
        last = history[-1]["labels"]
        via = str(last.get("via_ticket") or "").upper()
        return (
            bool(via)
            and via != ticket
            and str(last.get("pr") or "") == row["pr"]
            and str(last.get("merge_commit") or "") == row["merge_commit"]
        )

    @staticmethod
    def _first_merge_time(histories: list[list[dict]]) -> float | None:
        """The earliest source merge time stored on these decisions' merge events."""
        times = [
            float(e["labels"]["merged_at"])
            for history in histories
            for e in history
            if e["realization"] in ("merged", "merged_with_conflict")
            and isinstance(e["labels"].get("merged_at"), (int, float))
            and not isinstance(e["labels"].get("merged_at"), bool)
        ]
        return min(times) if times else None

    def follow_ticket(self, ticket: str, *, apply: bool = True, repo: str = "") -> dict:
        """Move this ticket's decisions to its pull request's state, forward only.

        Each repository's decisions follow that repository's pull request on
        the ticket (``ticket_pull_request(ticket, repo)``), and only one with
        a single pull request is followed; ``repo`` limits this to one
        repository. Its merge moves ``stated``, ``in_progress`` and
        ``submitted`` decisions recorded no later than the source's merge time
        to ``merged`` (``merged_with_conflict`` on an unresolved conflict); a
        decision recorded after the merge, or any when no merge time is
        stored, is listed in ``skipped`` and left as it is, since that PR
        cannot have built it. An open PR moves ``stated`` and ``in_progress``
        ones to ``submitted``. A decision already tied to a different pull
        request or merge commit is never retargeted: it is listed in
        ``skipped`` as ``other_pull_request``. The change is the PR event's own
        (``_pull_request_event``), so it is logged in each decision's history,
        marked with this ticket (``via_ticket``).

        ``repos`` lists each repository with its decisions and pull request;
        ``pull_request`` is that pull request when there is one repository.
        Without ``apply`` nothing is written and no lock is taken: ``changes``
        lists what would change.
        """
        key = str(ticket or "").strip().upper()
        belongs = ticket_decisions_sql([key], operative=True)
        out: dict[str, Any] = {
            "ticket": key,
            "pull_request": None,
            "decisions": 0,
            "repos": [],
            "changes": [],
            "skipped": [],
        }
        if belongs is None:
            return out
        live = ", ".join("?" for _ in LIVE_STATUSES)
        where, params = f"{belongs[0]} AND status IN ({live})", [*belongs[1], *LIVE_STATUSES]
        if repo:
            where += " AND LOWER(repo) = ?"
            params.append(repo.lower())
        listed_rows = self._select(f"{where} ORDER BY created_at, id", params)
        out["decisions"] = len(listed_rows)
        groups: dict[str, list[dict]] = {}
        for listed in listed_rows:
            groups.setdefault(listed["repo"].lower(), []).append(listed)
        for scope, group in sorted(groups.items()):
            found = self.ticket_pull_request(key, scope)
            out["repos"].append(
                {"repo": group[0]["repo"], "decisions": len(group), "pull_request": found}
            )
            self._follow_repo(key, scope, group, found, apply, out)
        if len(out["repos"]) == 1:
            out["pull_request"] = out["repos"][0]["pull_request"]
        return out

    def _follow_repo(
        self, key: str, scope: str, group: list[dict], found: dict | None, apply: bool, out: dict
    ) -> None:
        """Move one repository's decisions on ``key`` to ``found``'s state."""
        if found is None or found["state"] not in ("merged", "open"):
            return
        merged = found["state"] == "merged"
        moves = ("stated", "in_progress", "submitted") if merged else ("stated", "in_progress")
        for listed in group:
            if listed["realization"] not in moves or listed["kind"] not in CLAIM_KINDS:
                continue
            reason = self._not_followed(listed, found)
            if reason:
                out["skipped"].append(
                    {
                        "ticket": key,
                        "decision_id": listed["id"],
                        "realization": listed["realization"],
                        "reason": reason,
                        "created_at": listed["created_at"],
                        "merged_at": found["merged_at"],
                        "source": found["source"],
                    }
                )
                continue
            if not apply:
                after = "submitted"
                if merged:
                    after = "merged_with_conflict" if self.unresolved(listed) else "merged"
                out["changes"].append(self._follow_change(key, listed, after, found))
                continue
            out["changes"] += self._follow_one(key, listed["id"], scope, moves, found)

    @retried()
    def _follow_one(
        self, key: str, object_id: str, scope: str, moves: tuple[str, ...], found: dict
    ) -> list[dict]:
        merged = found["state"] == "merged"
        with self._object_lock(object_id):
            obj = self.get(object_id)  # re-read and recheck under the lock
            if (
                obj["repo"].lower() != scope
                or obj["realization"] not in moves
                or obj["status"] not in LIVE_STATUSES
                or obj["kind"] not in CLAIM_KINDS
                or self._not_followed(obj, found)
            ):
                return []
            before = dict(obj)
            if not self._pull_request_event(
                obj,
                "closed" if merged else "opened",
                merged,
                found["pr"] if found["pr"] and not obj["pr"] else "",
                found["merge_commit"],
                merged_at=found["merged_at"] if merged else None,
                via_ticket=key,
            ):
                return []
            return [self._follow_change(key, before, obj["realization"], found)]

    @classmethod
    def _not_followed(cls, obj: dict, found: dict) -> str:
        """Why ``obj`` must not follow ``found``, or ``""``.

        A decision already tied to another pull request or merge commit keeps
        it: another ticket's PR never retargets it (``other_pull_request``).
        """
        if (obj["pr"] and obj["pr"] != found["pr"]) or (
            obj["merge_commit"] and obj["merge_commit"].lower() != found["merge_commit"].lower()
        ):
            return "other_pull_request"
        if found["state"] == "merged":
            return cls._not_built_by(obj, found["merged_at"])
        return ""

    @staticmethod
    def _not_built_by(obj: dict, merged_at: float | None) -> str:
        """Why a merge at ``merged_at`` cannot count as building ``obj``, or ``""``."""
        if merged_at is None:
            return "no_merge_time"
        if float(obj["created_at"] or 0) > merged_at:
            return "recorded_after_merge"
        return ""

    @staticmethod
    def _follow_change(ticket: str, obj: dict, after: str, found: dict) -> dict:
        return {
            "ticket": ticket,
            "decision_id": obj["id"],
            "before": obj["realization"],
            "after": after,
            "pr": found["pr"],
            "merge_commit": found["merge_commit"] if found["state"] == "merged" else "",
            "source": found["source"],
        }

    def tickets_of(self, object_ids: Iterable[str]) -> list[str]:
        """Ticket keys these decisions or work items belong to."""
        ids = sorted({str(i) for i in object_ids if i})
        keys: set[str] = set()
        for chunk in _chunks(ids):
            marks = ", ".join("?" for _ in chunk)
            for row in self.db.execute(
                f"SELECT ticket FROM registry_decisions WHERE id IN ({marks})",  # noqa: S608
                chunk,
            ):
                keys.add(_tables.work_key(str(row[0] or "")))
            for row in self.db.execute(
                "SELECT r.source_id FROM registry_relationships r "  # noqa: S608
                f"WHERE r.type = 'records' AND {_OPERATIVE_REL} AND r.target_id IN ({marks})",
                chunk,
            ):
                keys.add(_tables.work_key(str(row[0] or "")))
            keys |= {_tables.work_key(i) for i in chunk if _tables.kind_of_id(i) == "work"}
        return sorted(k.upper() for k in keys if k)

    def follow_tickets_of(self, object_ids: Iterable[str], *, repo: str = "") -> list[str]:
        """Follow the tickets of these objects, in ``repo`` only when given.

        Never raises: the caller's change stands.
        """
        changed: list[str] = []
        try:
            for key in self.tickets_of(object_ids):
                result = self.follow_ticket(key, repo=repo)
                changed += [c["decision_id"] for c in result["changes"]]
        except Exception as exc:
            logger.warning("Decisions did not follow their ticket's pull request: %s", exc)
        return changed

    def follow_tickets(self, tickets: Iterable[str] | None = None, *, apply: bool = False) -> dict:
        """Repair: every ticket's decisions follow its pull request (dry run by default).

        With no ``tickets``, every ticket a decision names or a work item
        records. The report lists the changes, the decisions left because they
        were recorded after the merge or no merge time is stored (``skipped``),
        and, per repository, the tickets with no pull request and those with
        more than one, which are left as they are (``tickets_with_several_prs``).
        A second run changes nothing.
        """
        if tickets is None:
            keys: set[str] = set()
            for row in self.db.execute(
                "SELECT DISTINCT ticket FROM registry_decisions WHERE ticket <> ''"
            ):
                keys.add(_tables.work_key(str(row[0] or "")))
            for row in self.db.execute(
                "SELECT DISTINCT r.source_id FROM registry_relationships r "  # noqa: S608
                f"WHERE r.type = 'records' AND {_OPERATIVE_REL}"
            ):
                keys.add(_tables.work_key(str(row[0] or "")))
            tickets = keys
        names = sorted({str(t).strip().upper() for t in tickets if _tables.work_key(str(t))})
        changes: list[dict] = []
        skipped: list[dict] = []
        without: list[dict] = []
        several: list[dict] = []
        for key in names:
            result = self.follow_ticket(key, apply=apply)
            changes += result["changes"]
            skipped += result["skipped"]
            for part in result["repos"]:
                found = part["pull_request"]
                if found is None:
                    without.append(
                        {"ticket": key, "repo": part["repo"], "decisions": part["decisions"]}
                    )
                elif found["state"] == "several":
                    several.append(
                        {
                            "ticket": key,
                            "repo": part["repo"],
                            "decisions": part["decisions"],
                            "pull_requests": found["pull_requests"],
                        }
                    )
        return {
            "apply": apply,
            "tickets_checked": len(names),
            "changed": len(changes),
            "changes": changes,
            "skipped": skipped,
            "tickets_without_pr": without,
            "tickets_with_several_prs": several,
        }

    # ── reads ─────────────────────────────────────────────────────────

    def detail(self, object_id: str, access: AccessContext | None = None) -> dict:
        obj = self.get_visible(object_id, access)
        object_id = obj["id"]
        rels = self.visible_relationships(object_id, access)
        visible_ids = {r["source_id"] for r in rels} | {r["target_id"] for r in rels}
        return {
            **obj,
            "anchors": self.anchors(object_id),
            "concepts": [c["title"] for c in self._linked(object_id, "belongs_to", access=access)],
            "relationships": rels,
            "conflicts": [c for c in self.conflict_views(obj) if c["target_id"] in visible_ids],
            "unresolved": self.unresolved(obj, access),
        }

    def search(
        self,
        query: str = "",
        *,
        kind: str | None = None,
        concept: str | None = None,
        repo: str | None = None,
        path: str | None = None,
        symbol: str | None = None,
        statuses: Iterable[str] | None = None,
        limit: int | None = None,
        access: AccessContext | None = None,
        match: str = "all",
        kinds: Iterable[str] | None = None,
        who: str | None = None,
        offset: int = 0,
        viewer: _wording.Viewer | None = None,
        for_judge: bool = False,
    ) -> list[dict]:
        """Return the matching registry items."""
        items, _ = self.search_page(
            query,
            kind=kind,
            kinds=kinds,
            concept=concept,
            repo=repo,
            path=path,
            symbol=symbol,
            statuses=statuses,
            who=who,
            limit=limit,
            offset=offset,
            access=access,
            match=match,
            viewer=viewer,
            for_judge=for_judge,
        )
        return items

    def search_page(
        self,
        query: str = "",
        *,
        kind: str | None = None,
        kinds: Iterable[str] | None = None,
        concept: str | None = None,
        repo: str | None = None,
        path: str | None = None,
        symbol: str | None = None,
        statuses: Iterable[str] | None = None,
        who: str | None = None,
        job: str | None = None,
        on_job: bool | None = None,
        scope: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        access: AccessContext | None = None,
        match: str = "all",
        viewer: _wording.Viewer | None = None,
        for_judge: bool = False,
    ) -> tuple[list[dict], bool]:
        """Return matching registry items and whether more matches exist.

        Concept and symbol never match prose. Without ``statuses`` only live
        records match; pass statuses to read history.

        ``match="all"`` requires every query word. That is the default, and
        the review tool keeps it. ``match="any"`` keeps a row when one word
        appears and ranks by how many distinct words match, then confidence.
        Every match is returned unless the caller passes a ``limit``; there is
        no default or ceiling. ``offset`` skips that many matches first; the
        order ends on ``id`` to break ties consistently.

        With a ``viewer`` the query matches only the text that reader may
        read (``wording``): a person's hand-typed wording matches only for
        that person, so a search never confirms someone else's exact words.
        Hidden words change neither the matches nor their order.

        ``for_judge`` is for a review's decision judge: the order still counts
        every word. The caller hides the words before anyone reads them.
        """
        built = self._search_where(
            query,
            kind=kind,
            kinds=kinds,
            concept=concept,
            repo=repo,
            path=path,
            symbol=symbol,
            statuses=statuses,
            who=who,
            job=job,
            on_job=on_job,
            scope=scope,
            access=access,
            match=match,
            viewer=viewer,
        )
        if built is None:
            return [], False
        where, params, order, order_params, table_kind = built
        skip = max(0, int(offset or 0))
        if self._filters_readable(query, viewer, table_kind):
            # Which rows still match once hidden words are gone is known only
            # after presenting them, so the page is cut from the filtered set.
            rows = self._select(f"{where} {order}", [*params, *order_params], kind=table_kind)
            kept = self._readable_matches(
                rows, query, match, viewer, table_kind, for_judge=for_judge
            )
            if limit is None:
                return kept[skip:], False
            limit_n = max(1, int(limit))
            return kept[skip : skip + limit_n], len(kept) > skip + limit_n
        if limit is None:
            rows = self._select(f"{where} {order}", [*params, *order_params], kind=table_kind)
            return rows[skip:], False
        limit_n = max(1, int(limit))
        rows = self._select(
            f"{where} {order} LIMIT ? OFFSET ?",
            [*params, *order_params, limit_n + 1, skip],
            kind=table_kind,
        )
        return rows[:limit_n], len(rows) > limit_n

    @contextmanager
    def decision_search_reader(self, deadline: float, *, pooled: bool = True) -> Iterator[Registry]:
        with self.db.search_reader(deadline, pooled=pooled) as db:
            yield Registry(db, anchor_lookup=self.anchor_lookup, clock=self.clock)

    @contextmanager
    def work_reader(self, *, deadline: float | None = None) -> Iterator[Registry]:
        with self.db.reader(deadline=deadline) as db:
            yield Registry(db, anchor_lookup=self.anchor_lookup, clock=self.clock)

    def decision_search_page(
        self,
        query: str,
        *,
        concept: str | None,
        repo: str | None,
        path: str | None,
        symbol: str | None,
        statuses: Iterable[str],
        access: AccessContext | None,
        viewer: _wording.Viewer,
        limit: int,
        offset: int,
        expected_view: str | None,
        grouped: bool,
        promoted: list[str] | None = None,
        ranked: list[str] | None = None,
        tickets: Iterable[str] | None = None,
        session: str | None = None,
        keep_rulings: bool = False,
    ) -> tuple[dict, int | None, str, list[int], list[str]] | jev.SearchPool:
        """Read one MCP page, with the original rank offsets for ungrouped rows.

        A word query is ranked by relevance (``search_rank``): common words
        are dropped and a record must match enough of the rest.

        With Jev enabled, the first read returns public excerpts for scoring.
        A second read interleaves the picks with the word matches. It passes
        the first read's word matches back as ``ranked``, so they are ranked
        once. Later pages pass the returned ``promoted`` ids back, so Jev never
        reorders a search part way through.

        ``keep_rulings`` gives a person's ruling its place on this page before a
        weaker word match by anyone else (``question_judgments.keep_rulings``).
        """
        if self.db.search_deadline is None:
            with self.decision_search_reader(time.monotonic() + SEARCH_SECONDS) as reader:
                return reader.decision_search_page(
                    query,
                    concept=concept,
                    repo=repo,
                    path=path,
                    symbol=symbol,
                    statuses=statuses,
                    access=access,
                    viewer=viewer,
                    limit=limit,
                    offset=offset,
                    expected_view=expected_view,
                    grouped=grouped,
                    promoted=promoted,
                    ranked=ranked,
                    tickets=tickets,
                    session=session,
                    keep_rulings=keep_rulings,
                )
        terms = _search_rank.query_terms(query) if query.split() else []
        query = " ".join(terms)
        # No viewer means every word may be read, so there is nothing to recount.
        readable = (
            _readable_words.Reader(self.db, viewer)
            if terms and ranked is None and viewer is not None
            else None
        )
        with self.db.transaction(snapshot=True):
            scope: dict[str, Any] = {
                "kind": "decision",
                "kinds": None,
                "concept": concept,
                "repo": repo,
                "path": path,
                "symbol": symbol,
                "statuses": statuses,
                "who": None,
                "access": access,
                "match": "any",
                "viewer": viewer,
                "tickets": tickets,
                "session": session,
            }
            # With the word index ready, words are matched there; the scope
            # (visibility, status, repo, tickets) is the same SQL without words.
            indexed = bool(terms) and _search_words.ready(self.db)
            built = self._search_where("" if indexed else query, **scope)
            candidates = []
            if built is not None:
                where, params, order, order_params, _ = built
                # Compute the cursor's ordered IDs from a coherent snapshot.
                if ranked is not None:
                    # Rows are still loaded through the scope below.
                    candidates = list(ranked)
                elif indexed:
                    candidates = self._indexed_ranked_ids(terms, where, params, viewer, readable)
                elif terms:
                    candidates = self._ranked_ids(
                        terms, where, params, (order, order_params), scope, viewer, readable
                    )
                else:
                    candidates = [
                        row[0]
                        for row in self.db.execute(
                            f"SELECT id FROM registry_decisions WHERE {where} {order}",  # noqa: S608
                            [*params, *order_params],
                        )
                    ]
            reused = list(promoted or [])
            broad = (
                self._search_where("", **scope) if terms and (promoted is None or reused) else None
            )
            if reused and broad is None:
                raise RegistryError("decision search results changed; restart without a cursor")
            if broad:
                wide_where, wide_params, wide_order, _, _ = broad
                if reused:
                    # Check against the scope, not the scored top N, which every write can change.
                    marks = ", ".join("?" for _ in reused)
                    still = self._select(
                        f"({wide_where}) AND id IN ({marks})", [*wide_params, *reused]
                    )
                    if len(still) != len(set(reused)):
                        raise RegistryError(
                            "decision search results changed; restart without a cursor"
                        )
                elif promoted is None and not offset:
                    # Reserve half the request for decisions with no shared vocabulary.
                    head = candidates[: jev.POOL_SIZE // 2]
                    pool: dict[str, dict] = {}
                    if head:
                        marks = ", ".join("?" for _ in head)
                        rows = self._select(
                            f"({wide_where}) AND id IN ({marks})", [*wide_params, *head]
                        )
                        by_id = {r["id"]: r for r in rows}
                        pool.update((oid, by_id[oid]) for oid in head if oid in by_id)
                    extra = self._select(
                        f"{wide_where} {wide_order} LIMIT ?", [*wide_params, jev.POOL_SIZE]
                    )
                    pool.update((r["id"], r) for r in extra)
                    pool = dict(list(pool.items())[: jev.POOL_SIZE])
                    public = _wording.public_records(self.db, list(pool.values()))
                    if public:
                        return jev.SearchPool(public, candidates)

        promoted = reused
        word_ids = candidates
        if promoted:
            where, params = wide_where, wide_params
            # Alternate with the word matches. The best word match stays first.
            mixed = [oid for pair in zip_longest(candidates, promoted) for oid in pair if oid]
            candidates = list(dict.fromkeys(mixed))
        if keep_rulings:
            from mira.registry.question_judgments import COUNTED
            from mira.registry.question_judgments import keep_rulings as fair

            if len(candidates) > limit:
                candidates = fair(candidates, word_ids, self._people_among(candidates), limit)
        view = hashlib.sha256(json.dumps(candidates).encode()).hexdigest()
        if expected_view is not None and expected_view != view:
            raise RegistryError("decision search results changed; restart without a cursor")
        if offset and offset >= len(candidates):
            raise RegistryError("invalid decision search cursor")

        # Every ranked match is in words the reader may read, so a page is read
        # without checking again. Reapply visibility and the other filters in
        # case a row changed between ranking and loading it.
        end = min(len(candidates), offset + limit)
        next_offset = end if end < len(candidates) else None
        # Counted from the same ranking, so words the viewer may not read never
        # move the total.
        self.search_total = min(len(candidates) - offset, COUNTED) if keep_rulings else 0
        ids = candidates[offset:end]
        marks = ", ".join("?" for _ in ids)
        by_id = (
            {
                row["id"]: row
                for row in self._select(
                    f"({where}) AND id IN ({marks})", [*params, *ids], kind="decision"
                )
            }
            if ids
            else {}
        )
        records = [by_id[object_id] for object_id in ids if object_id in by_id]
        has_more = next_offset is not None
        if grouped:
            return (
                self._group_live_records(records, access, has_more=has_more),
                next_offset,
                view,
                [],
                promoted,
            )
        ranks = {record_id: i for i, record_id in enumerate(candidates[offset:end], offset)}
        return (
            {"items": records, "has_more": has_more},
            next_offset,
            view,
            [ranks[row["id"]] for row in records],
            promoted,
        )

    def _people_among(self, ids: list[str]) -> set[str]:
        """Which of ``ids`` are a person's records."""
        found: set[str] = set()
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            marks = ", ".join("?" for _ in batch)
            found.update(
                row[0]
                for row in self.db.execute(
                    f"SELECT id FROM registry_decisions WHERE id IN ({marks}) "  # noqa: S608
                    f"AND {_PERSON_SQL}",
                    batch,
                )
            )
        return found

    def _indexed_ranked_ids(
        self,
        terms: list[str],
        where: str,
        params: list,
        viewer: _wording.Viewer | None,
        reader: _readable_words.Reader | None,
    ) -> list[str]:
        """Candidate ids in relevance order, matched in the word index.

        The same ranking as :meth:`_ranked_ids`, over the same readable text:
        the index returns, for each of the best-matching decisions, the words
        that start with a query stem, which is all the ranking reads.
        """
        readable, readable_params = _search_words_readable(viewer)
        timer = _search_words.Timer()
        if reader is not None:
            reader.timer = timer
        total, stale, hidden = _search_words.scope_counts(
            self.db, where, params, readable, readable_params, timer
        )
        timer.mark("count")
        found = _search_words.candidates(
            self.db,
            terms,
            where,
            params,
            readable,
            readable_params,
            _search_rank.CANDIDATE_CAP,
            stale=stale,
            total=total,
            hidden=hidden,
            recount=reader.recount if reader else None,
            ahead=reader.ahead if reader else None,
            timer=timer,
        )
        timer.mark("candidates")
        rows = [
            _search_rank.Candidate(
                id=row["id"],
                title=" ".join(row["title_words"]),
                text=" ".join(row["words"]),
                person=row["person"],
                confidence=row["confidence"],
                created_at=row["created_at"],
            )
            for row in found
        ]
        ranked = _search_rank.rank(rows, terms, total)
        timer.mark("rank")
        timer.log(terms=len(terms), candidates=len(rows), ranked=len(ranked), total=total)
        return ranked

    def _ranked_ids(
        self,
        terms: list[str],
        where: str,
        params: list,
        order: tuple[str, list],
        scope: dict,
        viewer: _wording.Viewer | None,
        reader: _readable_words.Reader | None,
    ) -> list[str]:
        """Candidate ids in relevance order, read from the text this viewer may read."""
        by_hits, hit_params = order
        mine = set(viewer.identities) if viewer is not None else None

        def top(limit: int) -> tuple[list, bool]:
            # The SQL order counts the stems each record holds, hidden or not.
            rows = self.db.execute(
                "SELECT id, 0, confidence, created_at, title, summary, body, plain_title, "
                "plain_summary, wording_source, typed_by, author_kind, authority_tier "
                f"FROM registry_decisions WHERE {where} {by_hits} LIMIT ?",  # noqa: S608
                [*params, *hit_params, limit],
            )
            found = [(row[0], _held(terms, _scanned_text(row, mine)[1]), *row[2:]) for row in rows]
            return found, len(rows) == limit

        def read(rows: Sequence[Sequence[Any]]) -> list[dict]:
            shown = reader.words([row[0] for row in rows]) if reader else {}
            found = []
            for row in rows:
                title, text = shown.get(row[0]) or _scanned_text(row, mine)
                hits = _held(terms, text)
                if hits:
                    found.append(
                        {
                            "id": row[0],
                            "hits": hits,
                            "title": title,
                            "text": text,
                            "person": row[11] == "human" and row[12] == "explicit_human",
                            "confidence": float(row[2] or 0),
                            "created_at": float(row[3] or 0),
                        }
                    )
            return found

        # With nothing hidden the first counts are true, so no more than the cap are needed.
        cap = _search_rank.CANDIDATE_CAP
        best = _search_words.best_matches(top, read, cap, cap if reader is None else None)
        candidates = [
            _search_rank.Candidate(**{k: v for k, v in row.items() if k != "hits"}) for row in best
        ]
        everything = self._search_where("", **scope)
        total = len(candidates)
        if everything is not None:
            all_where, all_params, *_ = everything
            counted = self.db.execute(
                f"SELECT COUNT(*) FROM registry_decisions WHERE {all_where}",  # noqa: S608
                all_params,
            )
            total = int(counted[0][0]) if counted else total
        return _search_rank.rank(candidates, terms, total)

    @staticmethod
    def _filters_readable(query: str, viewer: _wording.Viewer | None, table_kind: str) -> bool:
        return viewer is not None and table_kind == "decision" and bool(query.split())

    def _readable_matches(
        self,
        rows: list[dict],
        query: str,
        match: str,
        viewer: _wording.Viewer | None,
        table_kind: str,
        *,
        for_judge: bool = False,
    ) -> list[dict]:
        """Drop matches found only in words the viewer may not read (a bot's quote of a person).

        A placeholder and the hidden marker are not the record's text: matching
        their words would confirm that a hidden text holds them. The rest are
        ordered by the words the viewer may read. ``for_judge``: see
        ``search_page``.
        """
        words = list(dict.fromkeys(query.lower().split()))
        if viewer is None or table_kind != "decision" or not words or not rows:
            return rows
        shown = _wording.Redactor(self.db, viewer).present([dict(r) for r in rows])
        kept = []
        for row, view in zip(rows, shown, strict=True):
            hand_typed = view["wording_source"] == _wording.HAND_TYPED
            # Another person's hand-typed record shows its plain text as title and summary.
            shows_original = view["wording"]["visible"] or not hand_typed
            fields = ["title", "summary", "body"] if shows_original else []
            fields += [k for k in ("plain_title", "plain_summary") if view[f"{k}_written"]]
            text = " ".join(str(view.get(k) or "") for k in fields)
            text = text.replace(_wording.HIDDEN, " ").lower()
            hits = [w in text for w in words]
            if all(hits) if match == "all" else any(hits):
                kept.append((sum(hits), row))
        if match == "any" and not for_judge:
            # ``_search_where`` ordered them by every word, hidden ones too.
            kept.sort(key=lambda m: (-m[0], -m[1]["confidence"], -m[1]["created_at"], m[1]["id"]))
        return [row for _, row in kept]

    def search_count(
        self,
        query: str = "",
        *,
        kind: str | None = None,
        kinds: Iterable[str] | None = None,
        concept: str | None = None,
        repo: str | None = None,
        path: str | None = None,
        symbol: str | None = None,
        statuses: Iterable[str] | None = None,
        who: str | None = None,
        job: str | None = None,
        on_job: bool | None = None,
        scope: str | None = None,
        access: AccessContext | None = None,
        match: str = "all",
        viewer: _wording.Viewer | None = None,
    ) -> int:
        """How many items ``search_page`` would return with no limit or offset."""
        built = self._search_where(
            query,
            kind=kind,
            kinds=kinds,
            concept=concept,
            repo=repo,
            path=path,
            symbol=symbol,
            statuses=statuses,
            who=who,
            job=job,
            on_job=on_job,
            scope=scope,
            access=access,
            match=match,
            viewer=viewer,
        )
        if built is None:
            return 0
        where, params, _, _, table_kind = built
        if self._filters_readable(query, viewer, table_kind):
            # Count only what the reader can see match (``search_page``).
            rows = self._select(where, params, kind=table_kind)
            return len(self._readable_matches(rows, query, match, viewer, table_kind))
        rows = self.db.execute(
            f"SELECT COUNT(*) FROM {_tables.table(table_kind)} WHERE {where}", params
        )
        return int(rows[0][0]) if rows else 0

    def _search_where(
        self,
        query: str,
        *,
        kind: str | None,
        kinds: Iterable[str] | None,
        concept: str | None,
        repo: str | None,
        path: str | None,
        symbol: str | None,
        statuses: Iterable[str] | None,
        who: str | None,
        access: AccessContext | None,
        match: str,
        job: str | None = None,
        on_job: bool | None = None,
        viewer: _wording.Viewer | None = None,
        tickets: Iterable[str] | None = None,
        session: str | None = None,
        scope: str | None = None,
    ) -> tuple[str, list, str, list, str] | None:
        """WHERE, its params, ORDER BY, its params and the kind whose table is read.

        ``None`` when nothing can match. Decisions are searched unless ``kind``
        (or every one of ``kinds``) names another table's kind; a rule,
        constraint or requirement is a decision.
        """
        if match not in ("all", "any"):
            raise RegistryError("match must be all or any")
        if who and who not in WHO_FILTERS:
            raise RegistryError(f"who must be one of {', '.join(WHO_FILTERS)}")
        table_kind = search_kind(kind, kinds)
        statement = "LOWER(title || ' ' || summary || ' ' || body)"
        stmt_params: list[str] = []
        if viewer is not None and table_kind == "decision":
            # Only the text this reader may read matches (``wording``).
            mine = sorted(viewer.identities)
            typist = f"typed_by IN ({', '.join('?' for _ in mine)})" if mine else "1 = 0"
            statement = (
                "LOWER(CASE WHEN wording_source IN ('bot_steering', 'prompt_answer') "
                f"OR (wording_source = 'hand_typed' AND {typist}) "
                "THEN title || ' ' || summary || ' ' || body ELSE '' END "
                "|| ' ' || plain_title || ' ' || plain_summary)"
            )
            stmt_params = mine
        words: list[str] = []
        seen: set[str] = set()
        for word in query.lower().split():
            if word and word not in seen:
                seen.add(word)
                words.append(word)
        from mira.registry.repository_scope import visible_sql as repository_sql

        pred, pparams = _access.visible_sql(access, repository_scope=False)
        where, params = [pred], list(pparams)
        # Without an explicit status only records that can still hold match.
        st = list(dict.fromkeys(normalize_status(s) for s in (statuses or LIVE_STATUSES)))
        where.append(f"status IN ({', '.join('?' for _ in st)})")
        params += st
        if who:
            where.append(WHO_FILTERS[who])
        if scope:
            if scope not in SCOPES:
                raise RegistryError(f"scope must be one of {', '.join(SCOPES)}")
            where.append("scope = ?")
            params.append(scope)
        if (tickets is not None or session) and table_kind != "decision":
            raise RegistryError("tickets and session filter decision searches only")
        if tickets is not None:
            belongs = ticket_decisions_sql(tickets)
            if belongs is None:
                return None
            where.append(belongs[0])
            params += belongs[1]
        if session:
            where.append("session = ?")
            params.append(str(session))
        if job or on_job is not None:
            if table_kind != "decision":
                raise RegistryError("job and on_job filter decision searches only")
            w_pred, w_params = _access.visible_sql(access, "w")
            placed = (
                "SELECT 1 FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
                "WHERE UPPER(w.id) = registry_decisions.ticket AND l.state = 'placed' "
                f"AND {w_pred}"
            )
            if job:
                where.append(f"EXISTS ({placed} AND l.node_id = ?)")
                params += [*w_params, job]
            if on_job is not None:
                where.append(f"{'' if on_job else 'NOT '}EXISTS ({placed})")
                params += w_params
        if repo and not (path or symbol) and table_kind != "concept":
            # A Personal decision with no repository holds in every one, for its person.
            where.append("(LOWER(repo) = ? OR scope = 'org' OR (scope = 'personal' AND repo = ''))")
            params.append(repo.lower())
        order = "ORDER BY confidence DESC, created_at DESC, id"
        order_params: list[str] = []
        if words and match == "any":
            where.append("(" + " OR ".join(f"{statement} LIKE ?" for _ in words) + ")")
            word_params = [p for word in words for p in (*stmt_params, f"%{word}%")]
            params.extend(word_params)
            score = " + ".join(f"(CASE WHEN {statement} LIKE ? THEN 1 ELSE 0 END)" for _ in words)
            order = f"ORDER BY ({score}) DESC, confidence DESC, created_at DESC, id"
            order_params = word_params
        else:
            for word in words:
                where.append(f"{statement} LIKE ?")
                params.extend([*stmt_params, f"%{word}%"])
        ids: set[str] | None = None
        if concept:
            ids = set(self.concept_members(concept))
        if path or symbol:
            if not repo:
                raise RegistryError("path or symbol search needs repo")
            hits = set(
                self.objects_on_paths(repo, [path] if path else [], [symbol] if symbol else [])
            )
            ids = hits if ids is None else ids & hits
        if ids is not None:
            if not ids:
                return None
            # A path, symbol, or concept already narrowed the set. Approved
            # claims and live verified human claims can surface here; the
            # unscoped search still requires corpus access.
            id_list = sorted(ids)
            marks = ", ".join("?" for _ in id_list)
            if table_kind == "decision":
                own, people = _access.personal_sql(access)
                where[0] = f"({pred} OR ({_SCOPED_CLAIM} AND {own} AND id IN ({marks})))"
                params = [*pparams, *people, *id_list, *params[len(pparams) :]]
            where.append(f"id IN ({marks})")
            params += id_list
        repo_pred, repo_params = repository_sql()
        where.append(repo_pred)
        params.extend(repo_params)
        return " AND ".join(where), params, order, order_params, table_kind

    def decision_counts(self, access: AccessContext | None = None) -> dict:
        """Tile counts and repository choices for the dashboard Decisions page.

        Counts cover the decisions the caller can see. ``recorded`` counts every live record, split into
        ``by_person`` and ``by_agent``. ``open_conflicts`` counts visible live
        records with an open conflict check or an active conflict finding
        against a visible live person's record, the same test ``unresolved``
        applies to one record.
        """
        pred, pparams = _access.visible_sql(access)
        by_status = dict.fromkeys(STATUSES, 0)
        for status, count in self.db.execute(
            f"SELECT status, COUNT(*) FROM registry_decisions WHERE {pred} GROUP BY status",
            pparams,
        ):
            by_status[status] = int(count)
        o_pred, o_params = _access.visible_sql(access, "o")
        t_pred, t_params = _access.visible_sql(access, "t")
        check_marks = ", ".join("?" for _ in _OPEN_CHECKS)
        conflict_rows = self.db.execute(
            f"SELECT COUNT(*) FROM registry_decisions o WHERE {o_pred} "
            "AND o.status = 'recorded' "
            f"AND (o.conflict_check IN ({check_marks}) OR EXISTS ("
            "SELECT 1 FROM registry_relationships r "
            "JOIN registry_decisions t ON t.id = r.target_id "
            "WHERE r.source_id = o.id AND r.status = 'active' "
            "AND r.type = 'conflicts_with' AND t.status = 'recorded' "
            "AND (t.author_kind = 'human' OR t.authority_tier = 'explicit_human') "
            "AND (t.scope <> 'personal' OR (o.scope = 'personal' "
            f"AND t.scope_owner = o.scope_owner)) AND {t_pred}))",
            [*o_params, *_OPEN_CHECKS, *t_params],
        )
        repos = [
            row[0]
            for row in self.db.execute(
                f"SELECT DISTINCT repo FROM registry_decisions WHERE {pred} "
                "AND repo <> '' ORDER BY repo",
                pparams,
            )
        ]
        who_counts = {}
        for who in ("person", "agent"):
            rows = self.db.execute(
                f"SELECT COUNT(*) FROM registry_decisions WHERE {pred} "
                f"AND {_LIVE} AND {WHO_FILTERS[who]}",
                pparams,
            )
            who_counts[who] = int(rows[0][0]) if rows else 0
        return {
            "by_status": by_status,
            "recorded": by_status["recorded"],
            "by_person": who_counts["person"],
            "by_agent": who_counts["agent"],
            "superseded": by_status["superseded"],
            "open_conflicts": int(conflict_rows[0][0]) if conflict_rows else 0,
            "repos": repos,
        }

    def live_set(
        self,
        query: str = "",
        *,
        ids: Iterable[str] | None = None,
        kind: str | None = None,
        concept: str | None = None,
        repo: str | None = None,
        path: str | None = None,
        symbol: str | None = None,
        statuses: Iterable[str] | None = None,
        limit: int | None = None,
        access: AccessContext | None = None,
        viewer: _wording.Viewer | None = None,
    ) -> dict:
        """Group a page of search matches, or an explicit set of visible ids."""
        with self.db.transaction(snapshot=True):
            omitted_count = 0
            if ids is None:
                records, has_more = self.search_page(
                    query,
                    kind=kind,
                    concept=concept,
                    repo=repo,
                    path=path,
                    symbol=symbol,
                    # History is part of a live set: without an explicit
                    # status, inactive matches are read and go to history.
                    statuses=statuses or STATUSES,
                    limit=limit,
                    access=access,
                    match="any",
                    viewer=viewer,
                )
            else:
                requested = list(dict.fromkeys(ids))
                records = self.visible_by_ids(requested, access)
                omitted_count = len(requested) - len(records)
                has_more = False

            return self._group_live_records(
                records,
                access,
                has_more=has_more,
                by_ids=ids is not None,
                omitted_count=omitted_count,
            )

    def _group_live_records(
        self,
        records: list[dict],
        access: AccessContext | None,
        *,
        has_more: bool,
        by_ids: bool = False,
        omitted_count: int = 0,
    ) -> dict:
        record_ids = [record["id"] for record in records]
        supersedes = {}
        superseded_by = {}
        if record_ids:
            supersedes = self._live_links(record_ids, "source_id", "target_id", access)
            superseded_by = self._live_links(record_ids, "target_id", "source_id", access)
        groups, history = group_records(records, supersedes, superseded_by)
        return {
            "scoped_by": "ids" if by_ids else "search",
            "has_more": has_more,
            "omitted_count": omitted_count,
            "groups": groups,
            "history": history,
        }

    def _live_links(
        self,
        ids: list[str],
        local_endpoint: str,
        other_endpoint: str,
        access: AccessContext | None,
    ) -> dict[str, list[dict]]:
        marks = ", ".join("?" for _ in ids)
        visible, params = _access.visible_sql(access, alias="other")
        rows = self.db.execute(
            f"SELECT rel.{local_endpoint}, rel.{other_endpoint}, rel.status "
            "FROM registry_relationships rel "
            f"WHERE rel.{local_endpoint} IN ({marks}) AND rel.type = 'supersedes' "
            "AND rel.status = 'active' "
            "AND EXISTS (SELECT 1 FROM registry_decisions other "
            f"WHERE other.id = rel.{other_endpoint} AND {visible}) "
            "ORDER BY rel.created_at, rel.id",
            [*ids, *params],
        )
        links = defaultdict(list)
        for local_id, other_id, status in rows:
            links[local_id].append({"id": other_id, "edge_status": status})
        return links

    def chain(self, object_id: str, access: AccessContext | None = None) -> list[dict]:
        """The supersession chain through ``object_id``, oldest first, retired included.

        Legacy view: it follows the first edge each way. ``history_graph`` walks
        every ancestry and cross-link edge for completeness claims. A link still
        in force (``_in_force``) comes before one that is history.
        """

        def ended(rel: dict) -> bool:
            return not self._in_force(rel)

        object_id = self.get_visible(object_id, access)["id"]
        older, newer = [], []
        node = object_id
        seen = {object_id}
        while True:
            rels = [
                r
                for r in self.relationships(node, direction="out", type="supersedes")
                if r["target_id"] not in seen and self._visible_id(r["target_id"], access)
            ]
            if not rels:
                break
            node = min(rels, key=ended)["target_id"]
            seen.add(node)
            older.append(node)
        node = object_id
        while True:
            rels = [
                r
                for r in self.relationships(node, direction="in", type="supersedes")
                if r["source_id"] not in seen and self._visible_id(r["source_id"], access)
            ]
            if not rels:
                break
            node = min(rels, key=ended)["source_id"]
            seen.add(node)
            newer.append(node)
        nodes = [self.get(i) for i in [*reversed(older), object_id, *newer]]
        for node in nodes:
            node["conflicts"] = [
                c for c in self.conflict_views(node) if self._visible_id(c["target_id"], access)
            ]
        return nodes

    def visible_by_ids(self, ids: Iterable[str], access: AccessContext | None) -> list[dict]:
        """The visible records with these ids (current or earlier), in the order asked, once each."""
        out: list[dict] = []
        seen: set[str] = set()
        for object_id in ids:
            try:
                obj = self.get(object_id)
            except NotFound:
                continue
            if obj["id"] in seen or not _access.visible(obj, access):
                continue
            seen.add(obj["id"])
            out.append(obj)
        return out

    def _visible_id(self, object_id: str, access: AccessContext | None) -> bool:
        try:
            return _access.visible(self.get(object_id), access)
        except NotFound:
            return False

    def context_for_paths(
        self,
        repo: str,
        paths: Iterable[str] = (),
        *,
        symbols: Iterable[str] = (),
        platform: str = "",
        concepts: Iterable[str] = (),
        include_agent_records: bool = True,
        access: AccessContext | None = None,
        page: slice = slice(None),
    ) -> list[dict]:
        """Live claims on these files, symbols, or concepts, plus org-wide decisions, by confidence.

        An org-wide decision is one written to the registry directly with org
        scope; imported records are org-scoped only for want of a repository.

        Scoped lookups can include live people's claims from protected
        corpora. Unscoped reads still use normal corpus access. With
        ``include_agent_records`` false, only people's records are returned.
        """
        groups = self.context_groups(
            repo, paths, symbols=symbols, platform=platform, concepts=concepts, access=access
        )
        out = sorted(
            (
                obj
                for rows in groups.values()
                for obj in rows
                if include_agent_records or is_person_record(obj)
            ),
            key=lambda o: (-o["confidence"], o["created_at"], o["id"]),
        )[page]
        anchors = self._anchors_by_id([obj["id"] for obj in out])
        unresolved = self._unresolved_by_id(out, access)
        for obj in out:
            obj["anchors"] = anchors.get(obj["id"], [])
            obj["unresolved"] = unresolved.get(obj["id"], [])
        return out

    def context_groups(
        self,
        repo: str,
        paths: Iterable[str] = (),
        *,
        symbols: Iterable[str] = (),
        platform: str = "",
        concepts: Iterable[str] = (),
        access: AccessContext | None = None,
    ) -> dict[str, list[dict]]:
        """The claims of ``context_for_paths`` by why they matched, each claim once.

        ``linked`` is anchored to the files or symbols, ``concepts`` shares a
        concept, and ``company`` is every org-wide decision and the reader's own
        Personal ones that name no repository. In each group
        people's records come first, then higher confidence. Rows carry no
        anchors or open conflicts, so thousands of records stay cheap to list.
        """
        from mira.registry.repository_scope import record_visible

        linked = (
            list(self.objects_on_paths(repo, paths, symbols, platform=platform)) if repo else []
        )
        named = [oid for concept in concepts for oid in self.concept_members(concept)]
        records = self._get_many([*linked, *named])
        seen: set[str] = set()

        def claims(ids: list[str]) -> list[dict]:
            rows = []
            for oid in ids:
                obj = records.get(oid)
                if (
                    obj is None
                    or obj["id"] in seen
                    or obj["kind"] not in CLAIM_KINDS
                    or obj["status"] not in LIVE_STATUSES
                    or not record_visible(obj)
                    or not _access.personal_visible(obj, access)
                    or not (
                        _access.visible(obj, access) or obj["authority_tier"] == "explicit_human"
                    )
                ):
                    continue
                seen.add(obj["id"])
                rows.append(obj)
            return rows

        groups = {"linked": claims(linked), "concepts": claims(named)}
        marks = ", ".join("?" for _ in LIVE_STATUSES)
        groups["company"] = [
            obj
            for obj in self._select_visible(
                access,
                "(scope = 'org' OR (scope = 'personal' AND repo = '')) AND source_system = '' "
                f"AND status IN ({marks})",
                LIVE_STATUSES,
            )
            if obj["id"] not in seen
        ]
        for rows in groups.values():
            rows.sort(
                key=lambda o: (not is_person_record(o), -o["confidence"], o["created_at"], o["id"])
            )
        return groups

    def work_context(self, work_id: str, access: AccessContext | None = None) -> dict:
        """Plan, decisions, children, dependencies, then evidence."""
        work = self.get_visible(work_id, access)
        if work["kind"] != "work":
            raise RegistryError(f"{work_id} is not a work object")
        work_id = work["id"]
        a = access
        # One read of the links and one per kind of linked record, however many
        # there are: a page used to cost a query or more per related record.
        linked = self._linked_all(
            work_id,
            [
                ("records", "out"),
                ("parent_of", "in"),
                ("parent_of", "out"),
                ("blocks", "out"),
                ("blocks", "in"),
                ("relates", "out"),
                ("relates", "in"),
            ],
            access=a,
        )
        decisions = linked[("records", "out")]
        parent = linked[("parent_of", "in")]
        return {
            "work": work,
            "decisions": decisions,
            "children": linked[("parent_of", "out")],
            "dependencies": {
                "parent": parent[0] if parent else None,
                "blocks": linked[("blocks", "out")],
                "blocked_by": linked[("blocks", "in")],
                "relates": linked[("relates", "out")],
            },
            "evidence": self._evidence_for(decisions, a),
            "comments": self.comments_for(work),
            # Imported documents attached to this ticket. Each document owns its link.
            "documents": [o for o in linked[("relates", "in")] if o["kind"] == "document"],
        }

    def _evidence_for(self, decisions: list[dict], access: AccessContext | None) -> list[dict]:
        """Verification evidence for these decisions, each naming the decision it verifies.

        Ordered by decision, then by link, in one read of the links and one per kind.
        """
        ids = list(dict.fromkeys(d["id"] for d in decisions))
        links: dict[str, list[str]] = {i: [] for i in ids}
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for source, target in self.db.execute(
                "SELECT source_id, target_id FROM registry_relationships "
                f"WHERE type = 'verifies' AND target_id IN ({marks}) ORDER BY created_at, id",
                batch,
            ):
                links[target].append(source)
        objs = self._get_many(s for sources in links.values() for s in sources)
        evidence: list[dict] = []
        for decision_id in ids:
            for source in links[decision_id]:
                obj = objs.get(source)
                if obj is None or not _access.visible(obj, access):
                    continue
                evidence.append({**obj, "decision_id": decision_id})
        return evidence

    def work_view(self, work_id: str, access: AccessContext | None = None) -> dict:
        """Implementation (derived from PR events), verification (evidence only), delivery."""
        ctx = self.work_context(work_id, access)
        # Live claims that name this work's ticket belong to it too, after the linked ones.
        linked = {d["id"] for d in ctx["decisions"]}
        if ctx["work"]["ticket"]:
            named = [
                claim
                for claim in self._select_visible(
                    access,
                    "ticket = ? AND status IN "
                    f"({', '.join('?' for _ in _WORK_DECISION_STATUSES)}) ORDER BY created_at, id",
                    (ctx["work"]["ticket"], *_WORK_DECISION_STATUSES),
                )
                if claim["id"] not in linked
            ]
            ctx["decisions"] += named
            ctx["evidence"] += self._evidence_for(named, access)
        self._work_rows([ctx["work"]], access)
        ctx["work"]["description_field"] = work_text_field(ctx["work"])
        ctx["work"]["placements"] = _work_jobs.placements(self.db, ctx["work"]["id"])
        ctx["edits"] = self.work_edits(ctx["work"]["id"])
        deps = ctx["dependencies"]
        related = [*ctx["children"], *deps["blocks"], *deps["blocked_by"], *deps["relates"]]
        # Related tickets carry the Work list's row fields, read in one batch.
        self._work_rows(
            [
                i
                for i in [*related, *([deps["parent"]] if deps["parent"] else [])]
                if i["kind"] == "work"
            ],
            access,
        )
        records = ctx["decisions"]
        counts: dict[str, int] = {}
        for rec in records:
            counts[rec["realization"]] = counts.get(rec["realization"], 0) + 1
        # Only decisions something verified: a decision with no evidence is not listed.
        verification = []
        for decision in records:
            evs = sorted(
                (e for e in ctx["evidence"] if e["decision_id"] == decision["id"]),
                key=lambda e: e["created_at"],
            )
            if not evs:
                continue
            verification.append(
                {
                    "decision": decision,
                    "evidence": evs,
                    "latest_result": evs[-1]["result"],
                    "latest_revision": evs[-1]["tested_revision"],
                }
            )
        return {
            **ctx,
            "delivery_state": ctx["work"]["delivery_state"],
            "implementation": {
                "realization_counts": counts,
                "prs": sorted({r["pr"] for r in records if r["pr"]}),
                "merge_commits": sorted({r["merge_commit"] for r in records if r["merge_commit"]}),
            },
            "verification": verification,
        }

    def queue(self, access: AccessContext | None = None) -> list[dict]:
        """Live records with an open conflict a person can answer, merged ones first, then age."""
        rows = self._select_visible(access, _LIVE)
        open_rows = []
        for obj in rows:
            obj["unresolved"] = self.unresolved(obj, access)
            obj["conflicts"] = [
                c
                for c in self.conflict_views(obj)
                if c["status"] == "active" and self._visible_id(c["target_id"], access)
            ]
            if obj["unresolved"] or obj["realization"] == "merged_with_conflict":
                open_rows.append(obj)
        return sorted(
            open_rows,
            key=lambda o: (
                0 if o["unresolved"] or o["realization"] == "merged_with_conflict" else 1,
                _REALIZATION_RANK.get(o["realization"], 9),
                o["created_at"],
            ),
        )

    def concepts(self, access: AccessContext | None = None) -> list[dict]:
        out = []
        for c in self._select_visible(access, "1=1 ORDER BY LOWER(title)", kind="concept"):
            members = [m for m in self.concept_members(c["id"]) if self._visible_id(m, access)]
            c["member_count"] = len(members)
            out.append(c)
        return out

    def anchor_index(self, access: AccessContext | None = None) -> list[dict]:
        """Every anchor with its records. ``anchor_page`` reads part of a long list."""
        rows = []
        for rank in range(len(KINDS)):
            source, params = self._anchor_source(rank, access)
            # Without an order, a record this reader may not see can change it.
            rows += self.db.execute(f"{source} ORDER BY a.object_id", params)
        rows.sort(key=lambda r: (r[0], r[1], r[2], r[5]))
        return self._anchor_groups(rows)

    def anchor_page(
        self, limit: int, offset: int = 0, access: AccessContext | None = None
    ) -> tuple[list[dict], int]:
        """``limit`` records of the anchor list from ``offset``, and how many it holds.

        A page counts records, not anchors: one file can have thousands. An anchor
        cut by a page goes on in the next one. The database orders and cuts the
        list, so the server's other requests do not wait for that. It cuts a list
        of keys and then reads the titles of that page only.
        """
        ranks = range(len(KINDS))
        parts = [self._anchor_source(rank, access, keys_only=True) for rank in ranks]
        union = " UNION ALL ".join(source for source, _ in parts)
        params = [value for _, bound in parts for value in bound]
        keys = ("repo", "path", "qualified_name", "repo_platform", "kind_rank", "object_id")
        joins = " ".join(
            f"LEFT JOIN {_tables.table(KINDS[rank])} o{rank} "
            f"ON p.kind_rank = {rank} AND o{rank}.id = p.object_id"
            for rank in ranks
        )
        title = ", ".join(f"o{rank}.title" for rank in ranks)
        status = ", ".join(f"o{rank}.status" for rank in ranks)
        # One view for both reads, so a change between them cannot make the count
        # and the rows disagree.
        with self.db.transaction(snapshot=True):
            total = self.db.execute(f"SELECT COUNT(*) FROM ({union}) listed", params)[0][0]
            if offset >= total:
                # Also keeps an offset too large for a database integer out of the query.
                return [], total
            rows = self.db.execute(
                "SELECT p.repo, p.path, p.qualified_name, p.symbol_kind, p.anchor_id, "
                f"p.repo_platform, p.object_id, COALESCE({title}), COALESCE({status}), p.kind_rank "
                f"FROM (SELECT * FROM ({union}) listed ORDER BY {', '.join(keys)} "
                f"LIMIT ? OFFSET ?) p {joins} ORDER BY {', '.join(f'p.{key}' for key in keys)}",
                [*params, limit, offset],
            )
        return self._anchor_groups(rows, runs=True), total

    def _anchor_source(
        self, rank: int, access: AccessContext | None, *, keys_only: bool = False
    ) -> tuple[str, list]:
        """The visible anchors of the records of one kind, a row for each record."""
        from mira.registry.repository_scope import endpoint_visible_sql

        pred, params = _access.visible_sql(access, "o")
        anchor_pred, anchor_params = endpoint_visible_sql("a")
        return (
            "SELECT a.repo, a.path, a.qualified_name, a.symbol_kind, a.anchor_id, "
            f"a.repo_platform, a.object_id, {'' if keys_only else 'o.title, o.status, '}"
            f"{rank} AS kind_rank "
            f"FROM registry_anchors a JOIN {_tables.table(KINDS[rank])} o ON o.id = a.object_id "
            f"WHERE {pred} AND {anchor_pred}",
            [*params, *anchor_params],
        )

    def _anchor_groups(self, rows: list[tuple], *, runs: bool = False) -> list[dict]:
        """The rows by the anchor each one resolves to today.

        ``runs`` groups only neighbors, so the records keep the order of the rows
        when two stored paths resolve to one anchor.
        """
        grouped: dict[tuple, dict] = {}
        last, run = None, 0
        for row in rows:
            anchor = self._current_anchor(row[:6])
            key = (
                anchor["repo_platform"],
                anchor["repo"],
                anchor["path"],
                anchor["qualified_name"],
            )
            if runs and key != last:
                last, run = key, run + 1
            entry = grouped.setdefault((*key, run), {**anchor, "objects": []})
            entry["objects"].append(
                {"id": row[6], "title": row[7], "status": row[8], "kind": KINDS[row[9]]}
            )
        return list(grouped.values())

    def works(self, access: AccessContext | None = None) -> list[dict]:
        return self._select_visible(access, "1=1 ORDER BY updated_at DESC", kind="work")

    # ── the dashboard Work page ───────────────────────────────────────

    def _work_where(
        self,
        *,
        q: str = "",
        view: str = "all",
        user: str = "",
        team: str | None = None,
        status: str | None = None,
        priority: int | None = None,
        owner: str | None = None,
        has_decisions: bool | None = None,
        repo: str | None = None,
        map_key: str | None = None,
        job: str | None = None,
        placed: str | None = None,
        access: AccessContext | None = None,
    ) -> tuple[str, list]:
        """WHERE and params for live work the caller can see, under the page's filters.

        Retired work (a ticket deleted at its source) is left out. ``view``
        narrows to active groups, the backlog, or work owned by ``user``.
        """
        if view not in WORK_VIEWS:
            raise RegistryError(f"view must be one of {', '.join(WORK_VIEWS)}")
        if status and status not in WORK_STATUSES:
            raise RegistryError(f"status must be one of {', '.join(WORK_STATUSES)}")
        pred, pparams = _access.visible_sql(access)
        where, params = [pred, "status <> 'retired'"], list(pparams)
        groups = _WORK_VIEW_STATUSES.get(view)
        if groups:
            where.append(f"{_WORK_STATUS_SQL} IN ({', '.join('?' for _ in groups)})")
            params += groups
        if view == "mine":
            # No signed-in name matches nothing rather than every unowned item.
            where.append("LOWER(owner) = ?" if user.strip() else "1 = 0")
            params += [user.strip().lower()] if user.strip() else []
        if status:
            where.append(f"{_WORK_STATUS_SQL} = ?")
            params.append(status)
        if team:
            where.append("UPPER(ticket) LIKE ? ESCAPE '!'")
            params.append(f"{_like_escape(team.upper())}-%")
        if priority is not None:
            where.append("priority = ?")
            params.append(int(priority))
        if owner is not None:
            where.append("LOWER(owner) = ?")
            params.append(owner.strip().lower())
        if repo:
            where.append("LOWER(repo) = ?")
            params.append(repo.lower())
        if has_decisions is not None:
            t_pred, t_params = _access.visible_sql(access, "t")
            statuses = ", ".join("?" for _ in _WORK_DECISION_STATUSES)
            recorded = (
                "(EXISTS (SELECT 1 FROM registry_relationships r JOIN registry_decisions t "
                "ON t.id = r.target_id WHERE r.source_id = registry_work.id "
                f"AND r.type = 'records' AND {_OPERATIVE_REL} "
                f"AND t.status IN ({statuses}) AND {t_pred}) "
                "OR (registry_work.ticket <> '' AND EXISTS (SELECT 1 FROM registry_decisions t "
                "WHERE t.ticket = registry_work.ticket "
                f"AND t.status IN ({statuses}) AND {t_pred})))"
            )
            where.append(recorded if has_decisions else f"NOT {recorded}")
            params += [
                *_WORK_DECISION_STATUSES,
                *t_params,
                *_WORK_DECISION_STATUSES,
                *t_params,
            ]
        job_where, job_params = _work_jobs.job_filters(
            self.db, map_key=map_key, job=job, placed=placed, status_sql=_WORK_STATUS_SQL
        )
        where += job_where
        params += job_params
        for word in dict.fromkeys(q.lower().split()):
            where.append(
                "LOWER(title || ' ' || ticket || ' ' || id || ' ' || summary || ' ' || body "
                "|| ' ' || goal) LIKE ? ESCAPE '!'"
            )
            params.append(f"%{_like_escape(word)}%")
        return " AND ".join(where), params

    def work_page(
        self, *, limit: int = 50, offset: int = 0, group: str | None = None, **filters: Any
    ) -> tuple[list[dict], int]:
        """One page of work and the full match count.

        Ordered by status group (in progress, in review, todo, backlog, done,
        canceled), then priority (urgent first, none last), then most recently
        updated, ending on ``id`` so pages never overlap. Each item carries
        ``team``, ``status_group``, ``status_label``, ``decision_counts`` and
        ``blocked``.
        """
        if group not in (None, "", "status", "job"):
            raise RegistryError("group must be status or job")
        where, params = self._work_where(**filters)
        limit, offset = max(1, int(limit)), max(0, int(offset))
        # The job on each row is read for the job grouping and for the To place list.
        wants_job = group == "job" or filters.get("placed") == "no"
        job_map = _work_jobs.resolve_map(self.db, filters.get("map_key")) if wants_job else None
        order, order_params = ("", [])
        if job_map and group == "job":
            order, order_params = _work_jobs.job_order(job_map["id"])
            order += ", "
        rows = self._select(
            f"{where} ORDER BY {order}{_WORK_STATUS_RANK_SQL}, "
            "CASE WHEN priority BETWEEN 1 AND 4 THEN priority ELSE 5 END, "
            "updated_at DESC, id LIMIT ? OFFSET ?",
            [*params, *order_params, limit, offset],
            kind="work",
        )
        if job_map:
            _work_jobs.annotate(self.db, rows, job_map["id"], job_map["key"])
        if 0 < len(rows) < limit or (not rows and offset == 0):
            # The last page: its rows end the count, so the filters need no second scan.
            total = offset + len(rows)
        else:
            count = self.db.execute(f"SELECT COUNT(*) FROM registry_work WHERE {where}", params)
            total = int(count[0][0]) if count else 0
        return self._work_rows(rows, filters.get("access")), total

    def work_counts(self, **filters: Any) -> dict:
        """Group counts under the page's filters (status aside) and the filter choices.

        ``by_status`` counts every group across all pages. ``teams``,
        ``owners`` and ``repos`` list what the caller's visible work holds.
        """
        place_status = filters.get("status")
        filters = {k: v for k, v in filters.items() if k != "status"}
        access = filters.get("access")
        where, params = self._work_where(**filters)
        by_status = dict.fromkeys(WORK_STATUSES, 0)
        for group, n in self.db.execute(
            f"SELECT {_WORK_STATUS_SQL}, COUNT(*) FROM registry_work WHERE {where} "
            f"GROUP BY {_WORK_STATUS_SQL}",
            params,
        ):
            by_status[group] = int(n)
        all_where, all_params = self._work_where(access=access)
        teams: set[str] = set()
        owners: set[str] = set()
        repos: set[str] = set()
        for ticket, owner, repo in self.db.execute(
            f"SELECT DISTINCT ticket, owner, repo FROM registry_work WHERE {all_where}",
            all_params,
        ):
            if team := work_team({"ticket": ticket}):
                teams.add(team.upper())
            if owner:
                owners.add(owner)
            if repo:
                repos.add(repo)
        to_place = 0
        if _work_jobs.resolve_map(self.db, filters.get("map_key")):
            # The To place list reads all work, so its badge does too: no view, no job.
            # It honors the Status chip like the list; by_status above does not.
            place_where, place_params = self._work_where(
                **{**filters, "placed": "no", "job": None, "view": "all", "status": place_status}
            )
            found = self.db.execute(
                f"SELECT COUNT(*) FROM registry_work WHERE {place_where}", place_params
            )
            to_place = int(found[0][0]) if found else 0
        return {
            "by_status": by_status,
            "to_place": to_place,
            "total": sum(by_status.values()),
            "teams": sorted(teams),
            "owners": sorted(owners, key=str.lower),
            "repos": sorted(repos, key=str.lower),
        }

    def _work_rows(self, rows: list[dict], access: AccessContext | None) -> list[dict]:
        """Add the Work page's derived fields to work rows."""
        ids = [w["id"] for w in rows]
        decisions = self._work_decision_ids(rows, access)
        blockers = self._open_blockers(ids, access)
        for w in rows:
            w["team"] = work_team(w)
            w["status_group"] = work_status(w)
            w["status_label"] = work_status_label(w)
            found = decisions.get(w["id"], {})
            w["decision_counts"] = {
                "by_person": sum(1 for who in found.values() if who == "person"),
                "by_agent": sum(1 for who in found.values() if who == "agent"),
            }
            w["blocked"] = bool(blockers.get(w["id"]))
        return rows

    def _work_decision_ids(
        self, works: list[dict], access: AccessContext | None
    ) -> dict[str, dict[str, str]]:
        """Live claims each work records, by id with who said it (person or agent).

        A claim belongs to work through a ``records`` link, or by naming the
        work's ticket in its own ``ticket`` field.
        """
        out: dict[str, dict[str, str]] = {w["id"]: {} for w in works}
        if not works:
            return out
        t_pred, t_params = _access.visible_sql(access, "t")
        statuses = ", ".join("?" for _ in _WORK_DECISION_STATUSES)
        ids = [w["id"] for w in works]
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for source, target, status in self.db.execute(
                f"SELECT r.source_id, t.id, {_WHO_T} FROM registry_relationships r "
                "JOIN registry_decisions t ON t.id = r.target_id "
                f"WHERE r.type = 'records' AND {_OPERATIVE_REL} AND r.source_id IN ({marks}) "
                f"AND t.status IN ({statuses}) AND {t_pred}",
                [*batch, *_WORK_DECISION_STATUSES, *t_params],
            ):
                out[source][target] = status
        by_ticket: dict[str, list[str]] = {}
        for w in works:
            if w.get("ticket"):
                by_ticket.setdefault(w["ticket"], []).append(w["id"])
        tickets = list(by_ticket)
        for start in range(0, len(tickets), _IN_BATCH):
            batch = tickets[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for ticket, target, status in self.db.execute(
                f"SELECT t.ticket, t.id, {_WHO_T} FROM registry_decisions t "
                f"WHERE t.ticket IN ({marks}) "
                f"AND t.status IN ({statuses}) AND {t_pred}",
                [*batch, *_WORK_DECISION_STATUSES, *t_params],
            ):
                for work_id in by_ticket[ticket]:
                    out[work_id][target] = status
        return out

    def _open_blockers(self, ids: list[str], access: AccessContext | None) -> dict[str, int]:
        """How many visible, unfinished work items block each of ``ids``."""
        out: dict[str, int] = {}
        if not ids:
            return out
        b_pred, b_params = _access.visible_sql(access, "b")
        status = _work_status_sql("b.")
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            for target, n in self.db.execute(
                "SELECT r.target_id, COUNT(*) FROM registry_relationships r "
                "JOIN registry_work b ON b.id = r.source_id "
                f"WHERE r.type = 'blocks' AND {_OPERATIVE_REL} AND r.target_id IN ({marks}) "
                f"AND b.status <> 'retired' AND {status} NOT IN ('done', 'canceled') "
                f"AND {b_pred} GROUP BY r.target_id",
                [*batch, *b_params],
            ):
                out[target] = int(n)
        return out

    # ── import seam ───────────────────────────────────────

    def import_items(
        self,
        source_system: str,
        items: list[dict],
        actor: Actor,
        *,
        status: str | None = None,
        basis: str = "migration",
        corpus: tuple[str, str] = ("", ""),
    ) -> list[dict]:
        """Idempotent upsert keyed by ``(source_system, source_id, source_version)``.

        ``corpus`` is ``(corpus_id, policy_version)`` from an import operator's
        access context. Rows written with it are visible only to that corpus's
        approved readers; an existing unclassified row is classified by it.

        Same version is a no-op, an older one is ignored, a newer one updates the
        row and replaces its imported links. Links whose target has not arrived
        yet leave ``sync_status = pending_links`` and are retried on the next run.

        An item with links is written as ``pending_links`` and only marked
        ``synced`` once its links are in, so a crash between the two passes is
        retried by the next run instead of being skipped as unchanged.

        Each item has its own time to wait for a held lock. When one runs out of
        it, the items stored before it get their links and ``RegistryBusy`` is
        raised; sending the batch again goes on from there.
        """
        if not source_system or ":" in source_system:
            raise RegistryError("source_system is required and may not contain ':'")
        results: list[dict] = []
        touched: list[tuple[dict, dict]] = []
        gave_up: RegistryBusy | None = None
        for item in items:
            try:
                try:
                    outcome, obj = self._import_item(
                        source_system, item, actor, status, basis, corpus
                    )
                except _ConcurrentInsert:
                    outcome, obj = self._import_item(
                        source_system, item, actor, status, basis, corpus
                    )
            except RegistryBusy as exc:
                if self.db.held_by_this_thread:
                    raise  # the caller's transaction, and every item in it, is undone
                gave_up = exc
                break
            except RegistryError as exc:
                results.append(
                    {"source_id": item.get("source_id"), "outcome": "error", "error": str(exc)}
                )
                continue
            results.append(
                {"source_id": item["source_id"], "object_id": obj["id"], "outcome": outcome}
            )
            if outcome in ("created", "updated") or obj["sync_status"] in (
                "pending_links",
                "error",
            ):
                touched.append((item, obj))
        for item, obj in touched:
            sync, errors = self._import_item_links(source_system, item, obj, actor)
            for res in results:
                if res.get("object_id") == obj["id"]:
                    res["sync_status"] = sync
                    if errors:
                        res["link_errors"] = errors
        for res in results:
            if "object_id" in res and "sync_status" not in res:
                res["sync_status"] = self.get(res["object_id"])["sync_status"]
        if any(r.get("outcome") == "created" for r in results):
            # Comments that arrived before their parent attach to it now.
            _split.fill_comment_parents(self.db)
        if gave_up is not None:
            raise gave_up
        return results

    @retried()
    def _import_item(self, source_system: str, item: dict, *args: Any) -> tuple[str, dict]:
        with self.db.transaction():
            outcome, obj = self._upsert_import(source_system, item, *args)
            self._classify_import(obj, outcome, item)
        return outcome, obj

    @retried()
    def _import_item_links(self, *args: Any) -> tuple[str, list]:
        with self.db.transaction():
            return self._import_links(*args)

    def _classify_import(self, obj: dict, outcome: str, item: dict) -> None:
        """Say again whose words an imported decision is: its text or author may have changed."""
        if obj["kind"] == "decision" and outcome in ("created", "updated"):
            _wording.classify_ids(self.db, [obj["id"]], force=True)
            plain_text.for_record(self.db, obj, item)

    def by_source(self, source_system: str, source_id: str, kind: str | None = None) -> dict | None:
        """The record imported from this source item, in ``kind``'s table or any table."""
        self._move_sources(source_system, [source_id])
        for each in [kind] if kind else KINDS:
            rows = self._select(
                "source_system = ? AND source_id = ?", (source_system, source_id), kind=each
            )
            if rows:
                return rows[0]
        return None

    def _upsert_import(
        self,
        system: str,
        item: dict,
        actor: Actor,
        status: str | None,
        basis: str,
        corpus: tuple[str, str] = ("", ""),
    ) -> tuple[str, dict]:
        source_id = str(item.get("source_id") or "")
        if not source_id:
            raise RegistryError("source_id is required")
        try:
            version = int(item.get("source_version") or 0)
        except (TypeError, ValueError):
            raise RegistryError("source_version must be an integer") from None
        kind = str(item.get("kind") or "work")
        kind = "decision" if kind in LEGACY_CLAIM_KINDS else kind
        if kind not in KINDS:
            raise RegistryError(f"unknown kind {kind!r}")
        existing = self.by_source(system, source_id)
        if existing is not None:
            # Serialize with lifecycle changes to this object, then use its current row.
            self._lock_row(existing["id"])
            existing = self.get(existing["id"])
        if existing is not None and corpus[0] and existing["corpus_id"] != corpus[0]:
            if existing["corpus_id"]:
                raise RegistryError("source row belongs to another corpus")
            existing.update(corpus_id=corpus[0], policy_version=corpus[1])
            self._write(existing)
        if existing is not None and kind == "work" and existing["kind"] == "work":
            key = _tables.work_key(str(item.get("ticket") or ""))
            filed = (system, existing["source_version"]) == ("linear", FILED_VERSION)
            if key and key != existing["id"] and version != FILED_VERSION:
                # The ticket moved (another team): the work takes its new key.
                existing = (
                    self._correct_filed_key(existing, key, system, actor)
                    if filed
                    else self._move_work(existing, key, system)
                )
        if existing is not None:
            passed_on = VALUES_TIME in (existing["source_refs"] or {})
            if version == existing["source_version"] and not passed_on:
                refs = item.get("source_refs")
                if refs is None or (refs or {}) == (existing["source_refs"] or {}):
                    return "unchanged", existing
                # A source can re-parent an item without bumping its version (a
                # Linear document moved to another issue): take only the new refs.
                existing.update(
                    source_refs=refs,
                    sync_status="pending_links" if item.get("links") else "synced",
                    synced_at=self.clock(),
                )
                self._write(existing)
                return "updated", existing
            if version < existing["source_version"]:
                return "stale", existing
            obj = existing
            outcome = "updated"
        else:
            obj = self._new_import(kind, item, actor, system)
            if obj.get("_takes_over"):
                # Work already recorded for this ticket by hand: the source's copy wins
                # and keeps its id, links and comments.
                obj.pop("_takes_over")
                outcome = "updated"
            else:
                outcome = "created"
            obj.update(
                source_system=system,
                source_id=source_id,
                scope="org",
                basis=basis,
                corpus_id=corpus[0] or obj["corpus_id"],
                policy_version=corpus[1] or obj["policy_version"],
            )
            if status:
                obj["status"] = normalize_status(status)
        if obj["kind"] != kind:
            raise RegistryError(f"{source_id} changed kind from {obj['kind']} to {kind}")
        previous_wording = (
            tuple(obj[key] for key in plain_text.WORDING_FIELDS) if kind == "decision" else ()
        )
        # A source does not know that somebody made this record Personal.
        kept = {"basis", "scope"} if _access.is_personal(obj) else {"basis"}
        for key in _CALLER_FIELDS - kept:
            if key in item and item[key] is not None:
                obj[key] = item[key]
        for key in (
            "tested_revision",
            "method",
            "result",
            "artifact_url",
            *_SOURCE_FIELDS,
            *SOURCE_WORK_FIELDS,
        ):
            if key in item and item[key] is not None:
                obj[key] = item[key]
        stated_status = normalize_status(str(item.get("status") or ""))
        if stated_status == "retired" and obj["status"] in LIVE_STATUSES:
            # A source may withdraw what it records.
            reason = item.get("status_reason")
            reason = reason if reason in _SOURCE_RETIRE_REASONS else "source_retired"
            obj.update(status="retired", status_reason=reason)
        elif (
            stated_status == "recorded"
            and obj["status"] == "retired"
            and obj["status_reason"] in _SOURCE_RETIRE_REASONS
            and not self.retired_by_person(obj["id"])
        ):
            # The source restored what it had withdrawn (an untrashed ticket).
            obj.update(status="recorded", status_reason="")
        self._apply_source_author(obj, item.get("source_author"), actor)
        if isinstance(obj["alternatives"], str):
            obj["alternatives"] = [obj["alternatives"]]
        if kind == "decision":
            pair = plain_text.validate(item)
            if pair:
                obj.update(pair)
            elif previous_wording != tuple(obj[key] for key in plain_text.WORDING_FIELDS):
                obj.update(plain_title="", plain_summary="")
        if not obj["repo"] and not _access.is_personal(obj):
            obj["scope"] = "org"
        self._validate(obj)
        sync = "pending_links" if item.get("links") else "synced"
        obj.update(source_version=version, sync_status=sync, synced_at=self.clock())
        try:
            self._write(obj, insert=outcome == "created")
        except Exception as exc:
            if outcome != "created" or not is_unique_violation(exc):
                raise
            # Another importer inserted this source row between our read and
            # our insert. Its row stands. The transaction is rolled back and
            # the caller retries the item, which compares versions against it.
            raise _ConcurrentInsert(source_id) from exc
        if item.get("concepts"):
            self._attach_concepts(obj, item["concepts"], actor)
        return outcome, obj

    def _new_import(self, kind: str, item: dict, actor: Actor, system: str) -> dict:
        """A new record for an import item. Work is keyed by the item's ticket."""
        if kind != "work":
            return self._blank(kind, actor)
        key = _tables.work_key(str(item.get("ticket") or ""))
        if not key:
            raise RegistryError("imported work needs a ticket key (such as ABC-123)")
        held = self._get_direct(key)
        if held is None:
            return self._blank(kind, actor, object_id=key)
        if (held["source_system"], held["source_id"]) == (system, str(item.get("source_id"))):
            # Another importer wrote this item between our read and now; retry it.
            raise _ConcurrentInsert(key)
        if not held["source_system"] and item.get("source_version") == FILED_VERSION:
            # Recorded by hand since the filer's read. Only an import takes such work over.
            raise _ConcurrentInsert(key)
        if held["source_system"] and not (
            int(item.get("source_version") or 0) > FILED_VERSION
            and self._drop_filed_source(held, system)
        ):
            raise RegistryError(
                f"ticket {item.get('ticket')} is already imported from "
                f"{held['source_system']} {held['source_id']}"
            )
        self._lock_row(key)
        held["_takes_over"] = True
        return held

    def _drop_filed_source(self, held: dict, system: str) -> bool:
        """Whether ``held`` is only its filer's copy, which gives way to an import of its key.

        Nobody checked with Linear that the copy's source id belongs to its key. The links
        it owned go with that id. Links that other items own found it by that id, so they
        wait for the item that really has it.
        """
        if (system, held["source_system"], held["source_version"]) != (
            "linear",
            "linear",
            FILED_VERSION,
        ):
            return False
        self.db.execute(
            "DELETE FROM registry_relationships WHERE origin = ?",
            (f"import:{system}#{held['source_id']}",),
        )
        prefix = f"import:{system}#"
        found = self.db.execute(
            "SELECT id, origin FROM registry_relationships "
            "WHERE (source_id = ? OR target_id = ?) AND origin LIKE ?",
            (held["id"], held["id"], f"{prefix}%"),
        )
        for link_id, origin in found:
            self.db.execute("DELETE FROM registry_relationships WHERE id = ?", (link_id,))
            owner = self.by_source(system, origin.removeprefix(prefix))
            if owner is not None:
                # An issue walk reads every such item again before it completes.
                owner["sync_status"] = "pending_links"
                self._write(owner)
        return True

    def _move_work(self, work: dict, key: str, system: str) -> dict:
        """Give imported ``work`` its new ticket key. The old key keeps resolving to it.

        Work recorded by hand under the new key joins it: links to that key name
        this work from now on, and the source's copy wins.
        """
        self._lock_row(work["id"])
        held = self._get_direct(key)
        if held is not None:
            if held["source_system"] and not self._drop_filed_source(held, system):
                raise RegistryError(
                    f"ticket key {key} is already imported from {held['source_system']} "
                    f"{held['source_id']}"
                )
            logger.warning(
                "Work %s moved to %s, which work recorded by hand held; the %s copy wins: %s",
                work["id"],
                key,
                system,
                _split.summary({k: held[k] for k in ("id", "title", "author", "created_at")}),
            )
            self.db.execute("DELETE FROM registry_work WHERE id = ?", (key,))
        _split.rekey_work(self.db, work["id"], key, now=self.clock())
        return self.get(key)

    def _correct_filed_key(self, work: dict, key: str, system: str, actor: Actor) -> dict:
        """Give a filer's copy the key that Linear has for its id.

        Nobody confirmed the old key, so it does not lead to this ticket. What people
        recorded under it, a plan or a link, was about that key: it stays there, as work
        recorded by hand.
        """
        old = work["id"]
        links = self.db.execute(
            "SELECT id, source_id, target_id, type FROM registry_relationships "
            "WHERE (source_id = ? OR target_id = ?) AND origin NOT LIKE ?",
            (old, old, "import:%"),
        )
        fields = ("goal", "work_scope", "plan")
        own = {name: work[name] for name in fields if work[name]}
        there = self._get_direct(key) or {}
        # Out of the way of the move, which would fold them into the same links of ``key``.
        for link_id, source, target, _ in links:
            self.db.execute(
                "UPDATE registry_relationships SET source_id = ?, target_id = ? WHERE id = ?",
                (*(f"{old}#kept" if end == old else end for end in (source, target)), link_id),
            )
        moved = self._move_work(work, key, system)
        self.db.execute(f"DELETE FROM {_tables.ALIASES} WHERE old_id = ?", (old,))
        moved.update({name: there.get(name) or "" for name in fields})
        self._write(moved)
        if not links and not own:
            return moved
        kept = self._blank("work", actor, object_id=old)
        kept.update(
            own,
            title=work["ticket"],
            ticket=work["ticket"],
            scope=work["scope"],
            corpus_id=work["corpus_id"],
            policy_version=work["policy_version"],
        )
        self._write(kept, insert=True)
        for link_id, source, target, type in links:
            self.db.execute(
                "UPDATE registry_relationships SET source_id = ?, target_id = ?, pair_key = ? "
                "WHERE id = ?",
                (source, target, pair_key(source, target, type), link_id),
            )
        return moved

    @staticmethod
    def _apply_source_author(obj: dict, stated: dict | None, actor: Actor) -> None:
        """Label an imported record with the author its own source states.

        A record a person wrote is theirs. A record an agent wrote is the
        agent's, whichever account posted it. Both are records of what was
        said. The label follows the source: a later version that gains or
        loses an agent marker changes it. A record a person took as their own
        through the registry (``confirm``) is never handed back to an agent.
        """
        if not stated:
            return
        human = stated.get("kind") == "human"
        if not human and obj["author_kind"] == "human" and obj["decided_by"] != actor.sub:
            return
        obj.update(
            author_kind="human" if human else "agent",
            author=stated.get("identity") or "",
            authority_tier="explicit_human" if human else "agent_authored",
        )

    def _import_links(
        self, system: str, item: dict, obj: dict, actor: Actor
    ) -> tuple[str, list[str]]:
        """Replace the links this item owns.

        A link with ``"reverse": true`` is stored target -> this object (a child
        naming its parent). Ownership is the per-item ``origin``, so re-parenting
        drops the old reversed link even though its ``source_id`` is the parent.
        """
        origin = f"import:{system}#{obj['source_id']}"
        self.db.execute("DELETE FROM registry_relationships WHERE origin = ?", (origin,))
        # Links written before per-item origins were tagged ``import:{system}``.
        self.db.execute(
            "DELETE FROM registry_relationships WHERE source_id = ? AND origin = ?",
            (obj["id"], f"import:{system}"),
        )
        missing: list[str] = []
        errors: list[str] = []
        for link in item.get("links") or []:
            target_source = str(link.get("target_source_id") or "")
            target = self.by_source(system, target_source)
            if target is None:
                missing.append(target_source)
                continue
            type = str(link.get("type") or "")
            src, dst = (
                (target["id"], obj["id"]) if link.get("reverse") else (obj["id"], target["id"])
            )
            try:
                if type == "conflicts_with":
                    raise RegistryError("imports cannot assert conflicts")
                if type in WORK_LINKS:
                    self._check_work_link(src, dst, type)
                self._add_rel(src, dst, type, actor, origin=origin, corpus_id=obj["corpus_id"])
            except RegistryError as exc:
                errors.append(f"{type} -> {target_source}: {exc}")
        self._lock_row(obj["id"])
        obj = self.get(obj["id"])
        obj["sync_status"] = "error" if errors else ("pending_links" if missing else "synced")
        obj["synced_at"] = self.clock()
        self._write(obj)
        return obj["sync_status"], errors

    def _ids_by_source(self, system: str, source_ids: Iterable[str]) -> dict[str, str]:
        """``{source_id: object_id}`` for imported rows, read in batches."""
        wanted = sorted({s for s in source_ids if s})
        self._move_sources(system, wanted)
        found: dict[str, str] = {}
        for start in range(0, len(wanted), _IN_BATCH):
            chunk = wanted[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in chunk)
            for name in _tables.TABLES.values():
                for sid, oid in self.db.execute(
                    f"SELECT source_id, id FROM {name} WHERE source_system = ? "
                    f"AND source_id IN ({marks})",
                    (system, *chunk),
                ):
                    found[sid] = oid
        return found

    def reconcile_import_links(
        self, source_system: str, items: list[dict], actor: Actor
    ) -> list[dict]:
        """Rewrite an imported item's owned links only where they differ from ``items``.

        Each item is ``{"source_id", "links"}`` in the ``import_items`` link form,
        for an object already imported. Its fields and version are left alone,
        so a source that changes links without bumping its version (Linear
        relations) is still mirrored. Matching items are read and never written.
        An unknown ``source_id`` is reported ``missing``; nothing is created.
        """
        rows = {o["source_id"]: o for o in self._by_sources(source_system, items)}
        targets = [
            str(link.get("target_source_id") or "")
            for item in items
            for link in item.get("links") or []
        ]
        ids = self._ids_by_source(source_system, targets)
        owned = self._owned_links(source_system, list(rows.values()))
        results: list[dict] = []
        for item in items:
            sid = str(item.get("source_id") or "")
            obj = rows.get(sid)
            if obj is None:
                results.append({"source_id": sid, "outcome": "missing"})
                continue
            wanted: set[tuple[str, str, str]] = set()
            missing = False
            for link in item.get("links") or []:
                target = ids.get(str(link.get("target_source_id") or ""))
                if target is None:
                    missing = True
                    continue
                type = str(link.get("type") or "")
                wanted.add(
                    (target, obj["id"], type) if link.get("reverse") else (obj["id"], target, type)
                )
            current = owned.get(obj["id"])
            expected = "pending_links" if missing else "synced"
            if current is not None and current == wanted and obj["sync_status"] == expected:
                results.append(
                    {
                        "source_id": sid,
                        "object_id": obj["id"],
                        "outcome": "unchanged",
                        "sync_status": obj["sync_status"],
                    }
                )
                continue
            before = obj["sync_status"]
            sync, errors = self._import_item_links(source_system, item, obj, actor)
            # A link the registry refuses again leaves the same links and status:
            # the item was re-checked, not changed, so it is not counted as a write.
            same = (
                current is not None
                and sync == before
                and self._owned_links(source_system, [obj]).get(obj["id"]) == current
            )
            res = {
                "source_id": sid,
                "object_id": obj["id"],
                "outcome": "unchanged" if same else "relinked",
            }
            res["sync_status"] = sync
            if errors:
                res["link_errors"] = errors
            results.append(res)
        return results

    def fill_source_work_fields(self, source_system: str, items: list[dict]) -> list[dict]:
        """Set ``SOURCE_WORK_FIELDS`` on imported work already at the item's version.

        Each item is ``{"source_id", "source_version", <SOURCE_WORK_FIELDS>}``.
        Only those fields are written; the version, links and every other field
        are left alone. A row at another version is not touched: a newer source
        version is the import walk's to take (it writes these fields with the
        rest), and an older one is stale. An unknown ``source_id`` is ``missing``;
        nothing is created.
        """
        results: list[dict] = []
        for item in items:
            sid = str(item.get("source_id") or "")
            with self.db.transaction():
                obj = self.by_source(source_system, sid, "work")
                if obj is None:
                    results.append({"source_id": sid, "outcome": "missing"})
                    continue
                self._lock_row(obj["id"])
                obj = self.get(obj["id"])
                res = {"source_id": sid, "object_id": obj["id"]}
                version = int(item.get("source_version") or 0)
                if version != obj["source_version"]:
                    outcome = "newer_in_source" if version > obj["source_version"] else "stale"
                    results.append(res | {"outcome": outcome})
                    continue
                wanted = {k: item[k] for k in SOURCE_WORK_FIELDS if item.get(k) is not None}
                if all(obj[k] == v for k, v in wanted.items()):
                    results.append(res | {"outcome": "unchanged"})
                    continue
                obj.update(wanted)
                # Keep updated_at: only mirrored fields changed, not the record.
                self._write_fields(obj["id"], wanted)
                results.append(res | {"outcome": "updated"})
        return results

    def _write_fields(self, object_id: str, fields: dict, kind: str = "work") -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(
            f"UPDATE {_tables.table(kind)} SET {sets} WHERE id = ?", [*fields.values(), object_id]
        )

    @retried()
    def retire_source_deleted(self, source_system: str, source_id: str) -> bool:
        """Retire an imported row its source confirmed deleted. True if it changed.

        Only a live row is retired, as for a trashed ticket; a row a person
        retired keeps its state. A later import of the same source
        id restores it, because the reason is a source retire reason.
        """
        with self.db.transaction():
            obj = self.by_source(source_system, source_id)
            if obj is None:
                return False
            self._lock_row(obj["id"])
            obj = self.get(obj["id"])
            if obj["status"] not in LIVE_STATUSES:
                return False
            obj.update(status="retired", status_reason="source_deleted", synced_at=self.clock())
            self._write(obj)
            return True

    def follow_source(
        self,
        source_system: str,
        source_type: str,
        source_id: str,
        *,
        withdrawn: bool = False,
    ) -> dict[str, int]:
        """Make one source text's extracted records follow its latest stored revision.

        A passage still present in the latest text remains, even if extraction
        did not emit it again. A deleted or withdrawn source states nothing.
        Live records with absent passages are retired. A passage stated again
        restores its source-retired record.
        The newest revision is found here, so importers may call this in any
        order.
        """
        from mira.registry.provenance import ProvenanceStore

        revisions = self.db.execute(
            "SELECT evidence_id, availability, source_created_at, source_updated_at, "
            "source_deleted_at, observed_at FROM registry_source_revisions "
            "WHERE source_system = ? AND source_type = ? AND source_id = ?",
            (source_system, source_type, source_id),
        )
        if not revisions:
            return {"retired": 0, "restored": 0}
        cited = self._cited_quotes([r[0] for r in revisions])
        stated: set[str] = set()
        # A deletion record carries only its deletion time.
        latest = max(revisions, key=lambda r: (max(r[2], r[3], r[4]), r[5], r[0]))
        if not withdrawn and latest[1] == "available":
            revision = ProvenanceStore(self).revision(latest[0])
            if revision is None:
                return {"retired": 0, "restored": 0}
            text = revision["original_text"]
            stated = {oid for oid, _, quote in cited if quote and quote in text}
        return self._settle_passages(source_system, {oid for oid, _, _ in cited}, stated)

    def follow_text(
        self, source_system: str, source_type: str, source_id: str, text: str
    ) -> dict[str, int]:
        """Make one file's extracted records follow the text it holds now.

        For a source whose revisions are not whole texts (a file read along its
        history, passage by passage). A record is still stated when one of its
        quotes is in ``text``; an absent file is the empty text.
        """
        revisions = self.db.execute(
            "SELECT evidence_id FROM registry_source_revisions "
            "WHERE source_system = ? AND source_type = ? AND source_id = ?",
            (source_system, source_type, source_id),
        )
        cited = self._cited_quotes([r[0] for r in revisions])
        stated = {oid for oid, _, quote in cited if quote and quote in text}
        return self._settle_passages(source_system, {oid for oid, _, _ in cited}, stated)

    def _cited_quotes(self, evidence_ids: list[str]) -> list[tuple[str, str, str]]:
        """``(object_id, evidence_id, quote)`` for every record that cites these revisions."""
        out: list[tuple[str, str, str]] = []
        for start in range(0, len(evidence_ids), _IN_BATCH):
            chunk = evidence_ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in chunk)
            out += [
                (row[0], row[1], row[2])
                for row in self.db.execute(
                    "SELECT object_id, evidence_id, quote FROM registry_decision_evidence "
                    f"WHERE evidence_id IN ({marks})",
                    chunk,
                )
            ]
        return out

    def _settle_passages(
        self, source_system: str, records: set[str], stated: set[str]
    ) -> dict[str, int]:
        """Retire the live ``records`` not in ``stated``; restore the stated ones a source retired.

        A record a person retired or superseded keeps its state. An
        agent summary of a quote follows that quote.
        """
        counts = {"retired": 0, "restored": 0}
        for object_id in sorted(records):
            try:
                quoted = self.get(object_id)
            except NotFound:
                continue
            if quoted["source_system"] != source_system or quoted["kind"] not in CLAIM_KINDS:
                continue
            summary = self.by_source(source_system, f"{quoted['source_id']}:agent-summary")
            for listed in (quoted, summary):
                if listed is None:
                    continue
                with self._object_lock(listed["id"]):
                    obj = self.get(listed["id"])
                    live = obj["status"] in LIVE_STATUSES
                    source_retired = (
                        obj["status"] == "retired"
                        and obj["status_reason"] == "source_retired"
                        and not self.retired_by_person(obj["id"])
                    )
                    if object_id not in stated and live:
                        obj.update(status="retired", status_reason="source_retired")
                        self._write(obj)
                        self._lifecycle(obj, "retired", None)
                        counts["retired"] += 1
                    elif object_id in stated and source_retired:
                        obj.update(status="recorded", status_reason="")
                        self._write(obj)
                        self._lifecycle(obj, "restored", None)
                        counts["restored"] += 1
        return counts

    def _by_sources(self, system: str, items: list[dict]) -> list[dict]:
        wanted = sorted({str(i.get("source_id") or "") for i in items} - {""})
        self._move_sources(system, wanted)
        out: list[dict] = []
        for start in range(0, len(wanted), _IN_BATCH):
            chunk = wanted[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in chunk)
            for kind in KINDS:
                out += self._select(
                    f"source_system = ? AND source_id IN ({marks})", (system, *chunk), kind=kind
                )
        return out

    def _owned_links(
        self, system: str, objs: list[dict]
    ) -> dict[str, set[tuple[str, str, str]] | None]:
        """The links each imported object owns. ``None`` marks legacy-tagged links."""
        by_origin = {f"import:{system}#{o['source_id']}": o["id"] for o in objs}
        out: dict[str, set[tuple[str, str, str]] | None] = {o["id"]: set() for o in objs}
        origins = sorted(by_origin)
        for start in range(0, len(origins), _IN_BATCH):
            chunk = origins[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in chunk)
            for origin, src, dst, type in self.db.execute(
                "SELECT origin, source_id, target_id, type FROM registry_relationships "
                f"WHERE origin IN ({marks})",
                chunk,
            ):
                links = out[by_origin[origin]]
                if links is not None:
                    links.add((src, dst, type))
        ids = sorted(out)
        for start in range(0, len(ids), _IN_BATCH):
            chunk = ids[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in chunk)
            # Links from before per-item origins: rewrite them under the item's origin.
            for (src,) in self.db.execute(
                "SELECT DISTINCT source_id FROM registry_relationships "
                f"WHERE origin = ? AND source_id IN ({marks})",
                (f"import:{system}", *chunk),
            ):
                out[src] = None
        return out

    # ── mirrored comments ─────────────────────────────────

    def import_comments(
        self, source_system: str, comments: list[dict], *, corpus_id: str = ""
    ) -> list[dict]:
        """Upsert comments keyed by ``(source_system, source_id)`` with the same
        version rules as objects. A comment whose parent is not imported yet is
        stored anyway and attaches when the parent arrives.
        """
        results: list[dict] = []
        for c in comments:
            source_id = str(c.get("source_id") or "")
            parent = str(c.get("parent_source_id") or "")
            if not source_id or not parent:
                results.append(
                    {"source_id": source_id, "outcome": "error", "error": "source ids required"}
                )
                continue
            version = int(c.get("source_version") or 0)
            values = (
                str(c.get("author") or ""),
                str(c.get("author_kind") or ""),
                str(c.get("body") or ""),
                str(c.get("source_url") or ""),
                version,
                float(c.get("source_created_at") or 0),
                1 if c.get("archived") else 0,
                self.clock(),
                corpus_id,
            )
            outcome = self._import_comment(source_system, source_id, parent, version, values)
            results.append({"source_id": source_id, "outcome": outcome})
        _split.fill_comment_parents(self.db)
        return results

    @retried()
    def _import_comment(self, *args: Any) -> str:
        with self.db.transaction():
            return self._upsert_comment(*args)

    def _upsert_comment(
        self, source_system: str, source_id: str, parent: str, version: int, values: tuple
    ) -> str:
        select = (
            "SELECT source_version FROM registry_comments WHERE source_system = ? AND source_id = ?"
        )
        rows = self.db.execute(select, (source_system, source_id))
        if not rows:
            # ON CONFLICT DO NOTHING: when a concurrent importer inserted the row
            # first, nothing is returned and the outcome is read from its row.
            inserted = self.db.execute(
                "INSERT INTO registry_comments (id, source_system, source_id, "
                "parent_source_id, author, author_kind, body, source_url, source_version, "
                "source_created_at, archived, synced_at, corpus_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (source_system, source_id) DO NOTHING RETURNING id",
                (new_id("cmt_"), source_system, source_id, parent, *values),
            )
            if inserted:
                return "created"
            rows = self.db.execute(select, (source_system, source_id))
        if values[-1]:
            # Classify a legacy comment into the importing corpus.
            self.db.execute(
                "UPDATE registry_comments SET corpus_id = ? WHERE source_system = ? "
                "AND source_id = ? AND corpus_id = ''",
                (values[-1], source_system, source_id),
            )
        if version == rows[0][0]:
            return "unchanged"
        if version < rows[0][0]:
            return "stale"
        self.db.execute(
            "UPDATE registry_comments SET parent_source_id = ?, author = ?, author_kind = ?, "
            "body = ?, source_url = ?, source_version = ?, source_created_at = ?, "
            "archived = ?, synced_at = ?, corpus_id = ?, "
            "parent_id = CASE WHEN parent_source_id = ? THEN parent_id ELSE '' END "
            "WHERE source_system = ? AND source_id = ?",
            (parent, *values, parent, source_system, source_id),
        )
        return "updated"

    def comments_for(self, obj: dict) -> list[dict]:
        """Mirrored comments on ``obj``, oldest first. Archived ones are left out."""
        if not obj.get("source_system"):
            return []
        # By the source's parent id too: a comment named its parent before ``parent_id``.
        rows = self.db.execute(
            "SELECT id, source_id, author, author_kind, body, source_url, source_created_at "
            "FROM registry_comments WHERE (parent_id = ? OR (source_system = ? "
            "AND parent_source_id = ?)) AND archived = 0 ORDER BY source_created_at, source_id",
            (obj["id"], obj["source_system"], obj["source_id"]),
        )
        keys = ("id", "source_id", "author", "author_kind", "body", "source_url", "created_at")
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def work_by_ticket(self, ticket: str, access: AccessContext | None = None) -> dict:
        """The work object mirrored for a ticket key such as ``ENG-123``."""
        rows = self._select_visible(
            access, "ticket = ? AND source_system <> ''", (ticket,), kind="work"
        )
        if not rows:
            raise NotFound(f"no imported work for ticket {ticket}")
        return rows[0]

    def work_id_for(self, key: str, access: AccessContext | None = None) -> str:
        """The work id a Work page address names: a ticket key in any case, or an earlier id.

        ``/work/eng-123`` names the work for ticket ``ENG-123``; so does the
        ``reg_`` id it had before work was keyed by ticket, or the key of a
        ticket that has since moved.
        """
        missing = f"no work for ticket {key.upper()}" if _tables.work_key(key) else f"no work {key}"
        try:
            work = self.get_visible(key, access)
        except NotFound:
            raise NotFound(missing) from None
        if work["kind"] != "work":
            raise NotFound(missing)
        return work["id"]

    def sync_status(self, source_system: str, access: AccessContext | None = None) -> dict:
        """Counts by sync status over rows the caller may see; others are not counted."""
        pred, params = _access.visible_sql(access)
        out: dict[str, int] = {}
        for name in _tables.TABLES.values():
            for status, count in self.db.execute(
                f"SELECT sync_status, COUNT(*) FROM {name} WHERE {pred} "
                "AND source_system = ? GROUP BY sync_status",
                (*params, source_system),
            ):
                out[status] = out.get(status, 0) + int(count)
        return out

    def pending_link_sources(self, source_system: str) -> list[str]:
        """Source ids of imported work still waiting on a link target."""
        rows = self.db.execute(
            "SELECT source_id FROM registry_work WHERE source_system = ? "
            "AND sync_status = 'pending_links' ORDER BY source_id",
            (source_system,),
        )
        return [r[0] for r in rows]
