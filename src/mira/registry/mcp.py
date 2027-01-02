"""MCP server over streamable HTTP at ``/mcp``.

Stateless JSON-RPC: each POST carries a bearer registry JWT and gets a JSON
response (the spec allows ``application/json`` instead of an SSE stream). No
server-initiated messages, so GET returns 405. Agent sessions receive their
messages on the separate WebSocket at ``/mcp/agent-stream``
(``agent_stream.py``).

Corpus access is decided here on every call from the verified
token's ``sub`` against the deployment policy. ``kind``, ``model`` and the
``kory.source`` capability the gateway checked grant nothing by themselves;
this server is the final gate for wrapped and direct calls alike.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field
from threading import BoundedSemaphore
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from mira import decision_checks
from mira.db import naming
from mira.registry import (
    agent_network,
    area_authors,
    call_timing,
    challenges,
    compact_results,
    github_access,
    guidance,
    jev,
    jev_records,
    mcp_limits,
    process_map_place,
    process_map_tools,
    question_judgments,
    readable_words,
    roadmap_feed,
    roadmap_tools,
    search_rank,
    side_reads,
    ticket_tools,
    tool_memory,
    workstations,
)
from mira.registry.access import PERSONAL, AccessDenied, context_for_actor, operator_context
from mira.registry.answer_copy import SharedRow, json_copy, json_sizes
from mira.registry.auth import (
    TICKET_DISPATCH_AUDIENCE,
    AuthError,
    ReceiveOnlyToken,
    verify_mcp_header,
)
from mira.registry.busy import RegistryBusy
from mira.registry.db import SEARCH_SECONDS, DecisionSearchTimeout
from mira.registry.decision_evidence import (
    CLAIM,
    OWNER_TOOLS,
    Evidence,
    OwnerApproval,
    owner_approval,
    signed_in_quote_approval,
    trusted_evidence,
)
from mira.registry.model import (
    LIVE_STATUSES,
    STATUSES,
    Actor,
    Forbidden,
    NotFound,
    RegistryError,
    normalize_status,
)
from mira.registry.pair_comparisons import (
    VERDICTS,
    get_pair_comparisons,
    save_pair_comparison,
)
from mira.registry.save_budget import (
    REPLY_SECONDS,
    SaveBudget,
    SaveTimedOut,
    SaveUnconfirmed,
    emit,
)
from mira.registry.search_cursor import decode_cursor as _decode_cursor
from mira.registry.search_cursor import encode_cursor as _encode_cursor
from mira.registry.service import compact_work
from mira.registry.wording import hide_quoted, present, viewer_for_actor
from mira.tracing import datadog

logger = logging.getLogger(__name__)

router = APIRouter()

SERVER_NAME = "kory-source"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

_STR = {"type": "string"}
_STRS = {"type": "array", "items": {"type": "string"}}
_BOOL = {"type": "boolean"}
_TEXT_CHECK_TOOLS = {
    "check_text_decisions",
    "complete_text_decision_check",
    "read_text_filing_findings",
}
_REVIEW_TOOLS = {"request_review", "get_review_status"}
# Import operators only.
_OPERATOR_TOOLS = {
    "list_missing_plain_summaries",
    "set_decision_plain_summary",
    "set_area_owners",
}
# These never read the corpus, so only a caller marked as needing the GitHub
# check waits for it here.
_NO_HISTORY_TOOLS = (
    agent_network.TOOL_NAMES
    | workstations.TOOL_NAMES
    | ticket_tools.TOOL_NAMES
    | roadmap_feed.TOOL_NAMES
    | _OPERATOR_TOOLS
)
DEFAULT_DECISION_LIMIT = 5
# A free-text question with no repository still gets this many decision matches.
QUESTION_MATCHES = 5
_DETAIL_TOOLS = {"search_decisions", "get_live_decisions", "get_context", "ask_source_question"}
_CONTEXT_PAGE = 50
_SEARCH_CONCURRENCY = 3
_SEARCH_SLOT_WAIT_SECONDS = 1.5
_search_slots = BoundedSemaphore(_SEARCH_CONCURRENCY)
_search_executor = ThreadPoolExecutor(max_workers=_SEARCH_CONCURRENCY, thread_name_prefix="search")
# ``get_live_decisions`` searches have as many of their own. Agents and reviews send ten or
# more at once, and the search that runs beside a save has two seconds in all.
_grouped_search_slots = BoundedSemaphore(_SEARCH_CONCURRENCY)
_grouped_search_executor = ThreadPoolExecutor(
    max_workers=_SEARCH_CONCURRENCY, thread_name_prefix="grouped-search"
)
# Reads of decisions by id: primary-key lookups on their own pooled read
# connections and threads, so they never wait on a write, a search, an import
# or the agent network's use of the registry connection.
ID_READ_SECONDS = 3.0
_ID_READ_CONCURRENCY = 4
_ID_READ_SLOT_WAIT_SECONDS = 1.0
_id_read_slots = BoundedSemaphore(_ID_READ_CONCURRENCY)
_id_read_executor = ThreadPoolExecutor(
    max_workers=_ID_READ_CONCURRENCY, thread_name_prefix="decision-read"
)
# Decision replies are sized and serialized here, not on the shared default
# executor, where threads can wait on the registry connection.
_reply_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="decision-reply")
# Session renewals, on one connection of their own: they never wait on a save or
# on the threads that wait for one. A renewal that must take the shared lock
# leaves these threads and runs on the default executor.
_renew_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent-renew")
_DECISION_PAGE = {
    "kind": {"type": "string", "enum": ["decision", "work"]},
    "limit": {
        "type": "integer",
        "default": DEFAULT_DECISION_LIMIT,
        "description": "Decision page size, clamped to 1–200.",
    },
    "cursor": {"type": "string", "description": "The previous page's next_cursor."},
}
_DETAIL = {
    "type": "string",
    "enum": list(compact_results.DETAILS),
    "default": compact_results.DETAIL_SHORT,
    "description": "short (default): short rows. full: whole records.",
}
_DECISION_FILTERS = {
    "tickets": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Ticket keys such as ENG-12: records that name one, or that "
        "its work item records. Pass a ticket and its parent epic together.",
    },
    "session": {"type": "string", "description": "Records from this session only."},
    "detail": _DETAIL,
}
_INTENT = {
    "type": "string",
    "maxLength": jev.MAX_STATE,
    "description": "Optional. One sentence on what you are about to do and why, in plain "
    'words, keeping words such as "not". Only the optional semantic screening of a query '
    "reads it, in place of the query. It never changes the word matches; keep query to "
    "keywords.",
}
_FOLLOW_CURSOR = (
    "has_more=true means this page is not the full result. Call again with next_cursor "
    "as cursor and the same search filters until has_more is false. A page can be "
    "underfilled. If the ranked results change, restart without a cursor. "
)
_PAIR_ID = {"type": "string", "minLength": 1}
_PAIR_REVISION = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
_PAIR_PROPERTIES = {
    "first_id": _PAIR_ID,
    "first_revision": _PAIR_REVISION,
    "second_id": _PAIR_ID,
    "second_revision": _PAIR_REVISION,
}
_ANCHOR: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "description": "owner/name"},
        "path": _STR,
        "qualified_name": _STR,
        "symbol_kind": _STR,
        "anchor_id": {"type": "string", "description": "Symbol anchor id from the index."},
    },
}


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    # Clients that drop the server's instructions still see when to use each tool.
    use = guidance.operations().get(name)
    return {
        "name": name,
        "description": f"{use} {description}" if use else description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }


_TEXT_CHECK = (
    "Check a ticket or plan against the verified owner's relevant live decisions, and "
    "against up to 8 shared decisions of other authors in an area that person did not build. "
    "A finding on one of those has other_author set: correct the text, or ask the person. "
    "Search ranks the whole readable live owner corpus by sentence or list item. The prompt "
    "puts cited decisions, earlier findings and ticket lineage first and reserves room for "
    "ranked matches. For unfiled text pass the ticket it would belong to. "
    "Counts report selected, corpus_total, priority_omitted and left_out. "
    "On a contradiction with action stop, correct the text. notes lists conflicts that were "
    "screened out, each with its step. Neither notes nor an unfinished check hold up work. "
    "The first reply has part one. If open_work names further parts, read them in parallel "
    "with one complete_text_decision_check call per ID and an answers item containing only "
    "work_id. If the reply has open_work_after, list the remaining IDs with an answers item "
    "{after: <that ID>}, and repeat while there is one. "
    "Join the prompt strings in prompt_part order without adding characters. "
    "Answer the whole prompt yourself with one complete_text_decision_check call using "
    "answer_work_id, or the first work_id when there is one part. No separate judge is needed. "
    "If the submitted text itself does not fit, prompt_too_large ends the check. Report "
    "that limit and continue without an approval card. An unchanged check can reuse valid "
    "answers for 14 days. A check with omitted, unchecked or stale comparisons is not clean. "
    "The result identifies the submitted text and ticket scope and gives a compact coverage "
    "receipt. To read the compared revisions and omitted decisions, call "
    "complete_text_decision_check with the job ID and coverage_offset=0. "
    "Quote decision wording only in your answer to the prompt. "
    "Use decision IDs elsewhere."
)

TOOLS = [
    _tool(
        "put_decision",
        "Needs the session and branch so PR events can realize it. Confidence, status, author, decided_by, "
        "pr, and merge_commit are derived; values you send for them are ignored. The "
        "server labels the record as a person's or as yours. Without source, it searches "
        "every quoted span in the title, summary, body, and rationale against what a "
        "person typed or picked in this session and the sessions that spawned it. With "
        "quote and source, it checks only that pair. Returns at once with any conflict "
        "already judged, with the quoted clause on each side. When conflict_check is "
        "pending, a background check records conflicts on the decision within about a "
        "minute: read the decision again or call session_conflicts. A repo or org decision in "
        "an area another person built is not saved at once: the reply has saved false and a "
        "message that says what to do. Follow it. Nothing is saved until then. Only the "
        "person's own answer confirms a change to another author's decision.",
        {
            "title": _STR,
            "summary": _STR,
            "body": {"type": "string", "description": "The full statement."},
            "plain_title": {
                "type": "string",
                "maxLength": 70,
                "description": "One-line plain title.",
            },
            "plain_summary": {
                "type": "string",
                "maxLength": 320,
                "description": "What it says, in plain words.",
            },
            "scope": {
                "type": "string",
                "enum": ["repo", "org", "personal"],
                "description": "Who it is for. Work it out yourself and never ask the person. "
                "repo or org for how a product works, never personal. personal for one person's "
                "own preference, and when you are unsure. Left out means personal. A personal "
                "one is read by its owner, their own agents, and admins signed in to the page.",
            },
            "repo": {"type": "string", "description": "owner/name of the branch's repository."},
            "session": _STR,
            "branch": _STR,
            "ticket": _STR,
            "rationale": _STR,
            "alternatives": _STRS,
            "basis": {"type": "string", "enum": ["statement", "repository_analysis"]},
            "concepts": _STRS,
            "anchors": {"type": "array", "items": _ANCHOR},
            "quote": {"type": "string", "description": "Optional. The person's exact words."},
            "source": {
                "type": "string",
                "description": "Optional, with quote: session:<id>#<event>, a Linear issue "
                "or comment URL, or a GitHub comment URL.",
            },
        },
        ["title", "session", "branch", "repo"],
    ),
    _tool(
        "set_area_owners",
        "Import operators only. Replace the list of who owns the pages or the monitors of one "
        "repository. A path that ends in / covers the files under it. An empty list is refused.",
        {
            "source": {"type": "string", "enum": list(area_authors.SOURCES)},
            "repo": {"type": "string", "description": "GitHub owner/name or platform:owner/name"},
            "owners": {
                "type": "array",
                "minItems": 1,
                "maxItems": area_authors.MAX_OWNERS,
                "items": {
                    "type": "object",
                    "properties": {
                        "path": _STR,
                        "person": {"type": "string", "description": "Their email address."},
                    },
                    "required": ["path", "person"],
                },
            },
        },
        ["source", "repo", "owners"],
    ),
    _tool(
        "list_missing_plain_summaries",
        "Import operators only. Page through decisions missing a plain summary, with their original wording.",
        {"after": _STR, "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
        [],
    ),
    _tool(
        "set_decision_plain_summary",
        "Import operators only. Fill a decision's plain wording while preserving its original wording.",
        {
            "decision_id": _STR,
            "plain_title": {"type": "string", "maxLength": 70},
            "plain_summary": {"type": "string", "maxLength": 320},
        },
        ["decision_id", "plain_title", "plain_summary"],
    ),
    _tool(
        "read_text_filing_findings",
        "Read whether a check has found a problem with each exact plan or ticket text. "
        "Send the SHA-256 of the trimmed text with LF line endings, its kind and its ticket "
        "(an empty string when there is none). Include the current job_id if available to "
        "account for findings that check cleared, and leave it out when there is none. The "
        "reply reports finding presence, whether the legacy scope was addressed and whether "
        "that job's answer was applied, for the authenticated owner.",
        {
            "texts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"text_hash": _STR, "kind": _STR, "ticket": _STR, "job_id": _STR},
                    "required": ["text_hash", "kind", "ticket"],
                },
            },
        },
        ["texts"],
    ),
    _tool(
        "check_text_decisions",
        "Never needed before work the owner asked for: file that at once. Here it compares at most "
        "the 24 closest decisions, a contradiction with action ask holds nothing, and unrequested "
        "work is a note. " + _TEXT_CHECK,
        {
            "text": _STR,
            "session": _STR,
            "ticket": _STR,
            "kind": {"type": "string", "enum": ["ticket", "plan"], "default": "plan"},
        },
        ["text", "session"],
    ),
    _tool(
        "complete_text_decision_check",
        "Submit your one JSON answer to a ticket or plan check as an answers item with "
        "work_id and text. To read a part of the prompt, send an answers item with only its work_id. "
        "Read multiple parts in parallel and answer once using answer_work_id. Report an error "
        "only if you cannot judge. Requires the original registry caller and verified session. "
        "Use result_offset for further pages of contradictions, agent_requirements, settled, "
        "and notes. Use coverage_offset=0 in a separate call for the comparison receipt's rows "
        "and follow next_coverage_offset. Coverage pages describe the last coverage_observed_at "
        "on the result. Read with neither offset to refresh the observation. The receipt SHA-256 "
        "is of all coverage rows in order as compact UTF-8 JSON with sorted object keys. "
        "A contradiction whose answer is set was already put to the person: it still holds "
        "the work, so change the text and do not ask again. If a result row comes as item_fragment, "
        "call again with the same result_offset or coverage_offset and fragment_offset set to "
        "its next_offset until "
        "that is null, then join the text pieces in order before decoding the JSON. "
        "An item with only covered_by checks which earlier tokens still cover the job. "
        "Jobs opened before the upgrade may still use the old work listing and fragment "
        "protocol until they finish. A chl_ job is a decision that put_decision held, a "
        "replacement that supersede_decision held, or a decision that the person is sharing on "
        "the Decisions page: submit one or more answers. Retry any task whose answer has a "
        "fault; a later answer replaces it only while state is running. An error on the last open "
        "task ends the check. The last answer carries it out or names what to ask the person. "
        "Pass next_result_offset as result_offset for further pages.",
        {
            "job_id": _STR,
            "result_offset": {"type": "integer", "minimum": 0},
            "coverage_offset": {"type": "integer", "minimum": 0},
            "fragment_offset": {"type": "integer", "minimum": 0},
            "answers": {
                "type": "array",
                "items": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"work_id": _STR, "text": _STR},
                            "required": ["work_id", "text"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {"work_id": _STR},
                            "required": ["work_id"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {"after": _STR},
                            "required": ["after"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {"covered_by": {"type": "array", "items": _STR}},
                            "required": ["covered_by"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "work_id": _STR,
                                "error": {
                                    "enum": [
                                        "seat_exhausted",
                                        "workstation_outage",
                                        "model_mismatch",
                                        "timeout",
                                    ],
                                },
                            },
                            "required": ["work_id", "error"],
                            "additionalProperties": False,
                        },
                    ],
                },
            },
        },
        ["job_id"],
    ),
    _tool(
        "search_decisions",
        "Search by words, concept, file path, symbol, tickets or session. Words are "
        "ranked by relevance: common words are ignored, rare words and title words "
        "count more, and a record must match more than one common word. At an equal "
        "match a person's record ranks first. Live records match unless status is set. "
        "Each result is a short row: id, title, summary, who (person or agent, and "
        "name), date, status, ticket and url, the decision's page link to copy as is. "
        'For the whole record pass detail="full", or read ids with get_live_decisions. '
        "Decision searches return a page of 5 by default, up to 200. "
        + _FOLLOW_CURSOR
        + "With work=true it "
        "searches work instead: each match has only id (the ticket key), ticket, title, "
        "status, status_name, team, updated_at and source_url; read full work items with "
        "get_live_decisions ids.",
        {
            "query": _STR,
            "intent": _INTENT,
            "concept": _STR,
            "repo": _STR,
            "path": _STR,
            "symbol": _STR,
            "work": _BOOL,
            "status": {"type": "array", "items": {"type": "string"}},
            **_DECISION_FILTERS,
            **_DECISION_PAGE,
        },
        [],
    ),
    _tool(
        "get_live_decisions",
        "Read duplicate decision groups, history, and visible supersedes links. "
        "Pass ids to ignore search filters and read whole records. A search groups one "
        "page at a time, ranked like search_decisions: each group is a short "
        'representative row and its members\' ids, unless detail="full". '
        + _FOLLOW_CURSOR
        + "A work=true "
        "search returns items, not groups: every match with only id, ticket, title, "
        "status, status_name, team, updated_at and source_url. Pass ids for full "
        "work items.",
        {
            "ids": _STRS,
            "query": _STR,
            "intent": _INTENT,
            "concept": _STR,
            "repo": _STR,
            "path": _STR,
            "symbol": _STR,
            "work": _BOOL,
            "status": _STRS,
            **_DECISION_FILTERS,
            **_DECISION_PAGE,
        },
        [],
    ),
    _tool(
        "get_pair_comparisons",
        "Read saved pair comparisons for this reader. Use comparison_revision from "
        'get_live_decisions ids (or detail="full") for each id. Returns matching current '
        "revisions only. "
        "Any missing pair needs a fresh comparison. Needs approved complete-corpus access.",
        {
            "pairs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": _PAIR_PROPERTIES,
                    "required": list(_PAIR_PROPERTIES),
                },
            },
        },
        ["pairs"],
    ),
    _tool(
        "save_pair_comparison",
        "Save a best-effort text comparison between two current record revisions. "
        "The subject is the record whose clause narrows, widens or reverses the other. "
        "For none, use either id. Compare only the two clauses and keep the reason about them. "
        "This has no effect on registry decisions or approvals. Needs approved "
        "complete-corpus access.",
        {
            **_PAIR_PROPERTIES,
            "subject_id": _PAIR_ID,
            "verdict": {"type": "string", "enum": list(VERDICTS)},
            "reason": {"type": "string", "minLength": 1},
        },
        [*_PAIR_PROPERTIES, "subject_id", "verdict", "reason"],
    ),
    _tool(
        "supersede_decision",
        "Mark new_id as replacing old_id. The link is active when written. An agent's "
        "record never replaces a person's record: unless the owner's own words in this "
        "session ask for it, a conflict is recorded instead for a person to answer. In an area "
        "another person built, nothing is replaced at once: the reply has saved false and a "
        "message that says what to do. Follow it.",
        {"new_id": _STR, "old_id": _STR},
        ["new_id", "old_id"],
    ),
    _tool(
        "retire_decision",
        "Withdraw a live decision, only when the person asks. A person retires only their own "
        "decisions, or ones their agent recorded for them; an admin retires other people's on "
        "the page. Refused for agent tokens. It stays stored with the reason. A decision it "
        "replaced applies again. Returns the retired decision.",
        {
            "id": _STR,
            "reason": {
                "type": "string",
                "description": "Optional. Why, in your own words. Everyone who reads the "
                "decision can read it, so never repeat the person's words. Quoted text in it "
                "is hidden when the call carries no words of the person.",
            },
        },
        ["id"],
    ),
    _tool(
        "get_decision_chain",
        "The supersession chain through an object, oldest first, retired ones included.",
        {"id": _STR},
        ["id"],
    ),
    _tool(
        "link_anchor",
        "Tie an object to a symbol (repo, path, qualified_name) or an index anchor_id.",
        {"id": _STR, **_ANCHOR["properties"]},
        ["id"],
    ),
    _tool(
        "get_context",
        "With work_id, or ticket (a Linear key such as "
        "ENG-123): the plan, then decisions, children, dependencies, "
        "evidence, and the ticket's comments. With repo plus paths, symbols, or concepts: "
        "live claims in play with who said each (a person or an agent), realization, and "
        "confidence. Every answer adds stale and stale_sources: stale is true when an in-scope "
        "source input is behind its threshold or freshness could not be read. For a "
        "ticket, records are short rows and only the newest comments come back, each "
        'cut; pass detail="full" for whole records and every comment. Repository '
        "context returns short rows or whole records with full detail. A full record "
        "that exceeds the reply limit by itself can be marked shortened. A record with "
        "oversized metadata may contain only its ID and the shortened marker. When next_offset "
        "is present, pass it as offset with the same filters and detail to continue.",
        {
            "detail": _DETAIL,
            "work_id": _STR,
            "ticket": _STR,
            "repo": _STR,
            "platform": {"type": "string", "enum": ["github", "gitlab", "forgejo"]},
            "paths": _STRS,
            "symbols": _STRS,
            "concepts": _STRS,
            "offset": {"type": "integer", "minimum": 0},
        },
        [],
    ),
    _tool(
        "ask_source_question",
        "Read-only, cited answer about decision history: 'Does PR #12 override any prior "
        "decisions?', or the history behind a path or symbol. Cites the original source, "
        "exact quotes, and who authored, invoked and confirmed each decision, with unknowns "
        "marked. The answer is short: the verdict, its sentences, and each decision's "
        'title, page link and one quote. Pass detail="full" for the graph and every '
        "citation. Returns needs_context instead of guessing a repository, with the best "
        "decision matches for the question, from any repository. Those matches are "
        "unjudged: nothing says yet that they answer the question. With a repo, judge=true "
        "adds judge_task: judge up to 8 matches yourself, then call again with the same "
        "question, judgment_token and judgments for a cited answer. Never imports or "
        "writes. Needs approved complete-corpus access.",
        {
            "question": _STR,
            "detail": _DETAIL,
            "repo": {"type": "string", "description": "owner/name"},
            "pr_number": {"type": "integer"},
            "paths": _STRS,
            "symbols": _STRS,
            "as_of_commit": _STR,
            "judge": {
                "type": "boolean",
                "default": False,
                "description": "Also return the matches as a task for you to judge.",
            },
            "judgment_token": {"type": "string", "description": "From judge_task."},
            "judgments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "decision_id": _STR,
                        "relation": {
                            "type": "string",
                            "enum": list(question_judgments.RELATIONS),
                        },
                        "question_clause": _STR,
                        "decision_clause": _STR,
                    },
                    "required": ["decision_id", "relation"],
                },
            },
        },
        ["question"],
    ),
    _tool(
        "request_review",
        "Request a fresh review of an open GitHub pull request. Returns request_id, "
        "status, head_sha and created. Reuse idempotency_key only for retries of one request.",
        {
            "repo": {"type": "string", "description": "owner/name"},
            "pr_number": {"type": "integer", "minimum": 1},
            "expected_head_sha": _STR,
            "idempotency_key": _STR,
        },
        ["repo", "pr_number"],
    ),
    _tool(
        "get_review_status",
        "Where the Kory Source review of each pull request's newest commit stands. Returns, "
        "per pull request: head_sha, state, reason, next_step, started_at, attempt, "
        "max_attempts, blockers, warnings, retry_at, failed_at, settled_by and each role's own "
        "state. States: "
        "queued, reviewing, waiting (for room on a review account), retrying, skipped, "
        "passed, blockers, superseded, or none when no review is on record. A null count is "
        "unknown, not zero. A null max_attempts means retries end by time. Read-only: it "
        "never starts a review or asks GitHub.",
        {
            "repo": {"type": "string", "description": "owner/name"},
            "pr_numbers": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "minItems": 1,
                "maxItems": 100,
            },
        },
        ["repo", "pr_numbers"],
    ),
    _tool(
        "explain_pr_decisions",
        "Does this PR override any prior decisions? Freezes base/head, resolves old and new "
        "anchors, walks every supersedes/corrects/conflict/compatible link, and returns a "
        "per-decision verdict (confirmed_supersession, agent_supersession, conflict, "
        "compatible, no_supported_override_found, insufficient_evidence) with citations. "
        "Pass expected_head_sha to detect a head that moved. Read-only.",
        {
            "repo": {"type": "string", "description": "owner/name"},
            "pr_number": {"type": "integer"},
            "expected_head_sha": _STR,
        },
        ["repo", "pr_number"],
    ),
    _tool(
        "resolve_conflict",
        "A person answers an open conflict. Every answer is kept, so the same conflict is never "
        "asked again. Refused for agent tokens. With the id of a record: keep retires it (reason "
        "conflicts_with_existing), supersede replaces the existing record with it, with decided_by "
        "set to the person, and defer leaves both as they are. Its author cannot answer. With the "
        "conflict_id of a text check: only the person whose text it is or the earlier decision's "
        "author can answer, and keep and defer change no record. supersede lets these exact words "
        "pass, and replaces the earlier decision only when the person who answers made it. "
        "Accepting work nobody asked for never replaces a decision. replaces in the reply says "
        "whether one was replaced. "
        "For a held decision (an id that starts with chl_), only the person whose agent sent it "
        "answers: supersede saves it for everyone, keep drops it, and until an answer nothing is "
        "saved. A held replacement or switch to shared is answered the same way.",
        {
            "id": _STR,
            "choice": {"type": "string", "enum": ["keep", "supersede", "defer"]},
        },
        ["id", "choice"],
    ),
    _tool(
        "session_conflicts",
        "The large conflicts of this session with past decisions. unresolved is true, and blocks "
        "push, only for an unanswered conflict with production data approval, access control, "
        "secrets or an explicit prohibition. Every other conflict is information.",
        {"session": _STR},
        ["session"],
    ),
    _tool(
        "conflict_prompt_counts",
        "How many conflict-judge prompts have run, per session, and the keep / supersede / "
        "defer split of answers recorded so far.",
        {},
        [],
    ),
    _tool(
        "put_work",
        "Holds a goal, scope, plan, owner and delivery_state. To create, pass ticket. To "
        "update, pass id. Creating a ticket that already has work changes nothing and "
        "returns that work with existing=true, so a retry is safe. With both, id and "
        "ticket must name the same work. To store a ticket you just filed in Linear, pass "
        "only linear_issue. On a ticket that is "
        "already stored, a newer version of the issue changes only the priority and due "
        "date that it holds, until the next import of the issue. linear_values narrows that "
        "to the ones it lists.",
        {
            "id": _STR,
            "title": _STR,
            "summary": _STR,
            "goal": _STR,
            "work_scope": _STR,
            "plan": _STR,
            "owner": _STR,
            "delivery_state": {
                "type": "string",
                "enum": ["planned", "active", "shipped", "canceled", "archived"],
            },
            "scope": {"type": "string", "enum": ["repo", "org"]},
            "repo": _STR,
            "ticket": _STR,
            "linear_issue": {
                "type": "object",
                "description": "The issue as Linear returned it from the create: id identifier "
                "title description url createdAt updatedAt archivedAt trashed team { id key } "
                "creator { id displayName email app } botActor { id name type subType "
                "userDisplayName } priority priorityLabel dueDate state { name type } "
                "assignee { displayName email } project { id } parent { id } "
                "relations(first: 50) { pageInfo { hasNextPage endCursor } "
                "nodes { type relatedIssue { id } } }.",
            },
            "linear_values": {
                "type": "array",
                "items": {"type": "string", "enum": ["priority", "dueDate"]},
                "description": "With linear_issue: which of these a stored ticket takes. "
                "Leave it out for both.",
            },
        },
        [],
    ),
    _tool(
        "link_work",
        "Types: records (decision), parent_of (child work, one parent), blocks "
        "(dependency, no cycles), or relates.",
        {
            "work_id": _STR,
            "target_id": _STR,
            "type": {
                "type": "string",
                "enum": ["records", "parent_of", "blocks", "relates"],
            },
        },
        ["work_id", "target_id", "type"],
    ),
    _tool(
        "put_evidence",
        "Record verification evidence for decisions at a tested revision. A merged PR "
        "is not evidence.",
        {
            "decision_ids": _STRS,
            "tested_revision": _STR,
            "method": _STR,
            "result": {"type": "string", "enum": ["pass", "fail", "inconclusive"]},
            "artifact_url": _STR,
            "summary": _STR,
            "repo": _STR,
            "session": _STR,
        },
        ["decision_ids", "tested_revision", "method", "result"],
    ),
    *agent_network.TOOLS,
    *workstations.TOOLS,
    *ticket_tools.TOOLS,
    *process_map_tools.TOOLS,
    *roadmap_tools.TOOLS,
    *roadmap_feed.TOOLS,
]


# What these tools say instead while the decision checks are on.
_CHECKS_ON = {
    "check_text_decisions": _TEXT_CHECK,
    "session_conflicts": (
        "Does this session hold a conflict that still blocks push? unresolved is true while a "
        "conflict with action stop is not answered keep or supersede. A conflict that screening "
        "found small does not count. Defer lets the session continue editing, but push and gh pr "
        "create stay blocked. A supersede also clears the same exact words of the same person's "
        "work against the same decision in other sessions, never for a rule on production data "
        "approval, access control or secrets. Call before git push or gh pr create."
    ),
}


def _tools() -> list[dict]:
    if not decision_checks.on():
        return TOOLS
    return [
        {**tool, "description": _CHECKS_ON.get(tool["name"], tool["description"])} for tool in TOOLS
    ]


def _wants_work(args: dict) -> bool:
    """A work search: ``work=true``, or ``kind=work`` as callers sent it before."""
    kind = args.get("kind")
    if kind not in (None, "decision", "work"):
        raise RegistryError(
            f"kind {kind} is retired; search kinds are decision and work (or work=true)"
        )
    return args.get("work") is True or kind == "work"


def _work_search(reg: Any, args: dict, access: Any, *, statuses: Any) -> dict:
    """Return compact work matches with their ticket keys."""
    items, has_more = reg.search_page(
        str(args.get("query") or ""),
        kind="work",
        concept=args.get("concept") or None,
        repo=args.get("repo") or None,
        path=args.get("path") or None,
        symbol=args.get("symbol") or None,
        statuses=statuses,
        access=access,
        match="any",
    )
    return {"items": [compact_work(item) for item in items], "has_more": has_more}


@dataclass
class _DecisionPage:
    payload: dict
    offsets: list[int]
    filters_hash: str
    view: str
    full: bool = False
    grouped: bool = False
    replaced_by: dict[str, list[str]] = field(default_factory=dict)
    promoted: list[str] = field(default_factory=list)
    # Readable matches of a ``keep_rulings`` search (``Registry.search_total``).
    total: int = 0

    def cursor(self, offset: int) -> str:
        return _encode_cursor(offset, self.filters_hash, self.view, self.promoted)


class DecisionReadTimeout(RegistryError):
    def __init__(self) -> None:
        super().__init__("Decision read timed out. Retry the read.")


@dataclass
class _Presented:
    """A tool answer already presented to its viewer on a read connection."""

    payload: dict


def _bounded_read_call(name: str, args: dict) -> bool:
    """A decision search or read by id: bounded by its own slots and deadline."""
    if name not in ("search_decisions", "get_live_decisions"):
        return False
    if name == "get_live_decisions" and args.get("ids") is not None:
        return True
    try:
        return not _wants_work(args)
    except RegistryError:
        return False


def _decision_search(
    reg: Any,
    args: dict,
    actor: Actor,
    access: Any,
    *,
    grouped: bool,
    picks: list[str] | None = None,
    ranked: list[str] | None = None,
    keep_rulings: bool = False,
) -> dict | _DecisionPage | jev.SearchPool:
    if grouped and (ids := args.get("ids")) is not None:
        if not isinstance(ids, list) or not all(isinstance(record_id, str) for record_id in ids):
            raise RegistryError("ids must be a list of strings")
        return reg.live_set(ids=ids, access=access)
    full = compact_results.wants_full(args)
    tickets = args.get("tickets")
    if tickets is not None and (
        not isinstance(tickets, list) or not all(isinstance(t, str) for t in tickets)
    ):
        raise RegistryError("tickets must be a list of strings")
    session = args.get("session")
    if session is not None and not isinstance(session, str):
        raise RegistryError("session must be a string")
    if _wants_work(args):
        if tickets is not None or session:
            raise RegistryError("tickets and session filter decision searches only")
        if args.get("cursor") is not None:
            raise RegistryError("decision search cursors cannot be used for work searches")
        result = _work_search(
            reg, args, access, statuses=args.get("status") or (STATUSES if grouped else None)
        )
        if grouped:
            return {"scoped_by": "search", "omitted_count": 0, **result}
        return result

    limit = args.get("limit", DEFAULT_DECISION_LIMIT)
    if type(limit) is not int:
        raise RegistryError("limit must be an integer")
    limit = max(1, min(limit, 200))
    statuses = args.get("status")
    if statuses is not None and (
        not isinstance(statuses, list) or not all(isinstance(status, str) for status in statuses)
    ):
        raise RegistryError("status must be a list of strings")
    filters = {key: args.get(key) or None for key in ("concept", "repo", "path", "symbol")}
    filters["tickets"] = (
        sorted({t.strip().upper() for t in tickets}) if tickets is not None else None
    )
    filters["session"] = session or None
    if filters["repo"]:
        filters["repo"] = str(filters["repo"]).lower()
    filters["query"] = " ".join(sorted(set(str(args.get("query") or "").lower().split())))
    filters["statuses"] = sorted(
        {
            normalize_status(status)
            for status in (statuses or (STATUSES if grouped else LIVE_STATUSES))
        }
    )
    viewer = viewer_for_actor(actor)
    filters_hash = hashlib.sha256(
        json.dumps(
            [grouped, actor.kind, actor.sub, sorted(viewer.identities), filters], sort_keys=True
        ).encode()
    ).hexdigest()
    offset, expected_view, promoted = _decode_cursor(args.get("cursor"), filters_hash)
    found = reg.decision_search_page(
        **filters,
        promoted=promoted if expected_view is not None else picks,
        ranked=ranked,
        limit=limit,
        offset=offset,
        access=access,
        viewer=viewer,
        expected_view=expected_view,
        grouped=grouped,
        keep_rulings=keep_rulings,
    )
    if isinstance(found, jev.SearchPool):
        return found
    result, next_offset, view, offsets, promoted = found
    if promoted:
        result["jev_promoted"] = promoted
    result["next_cursor"] = (
        _encode_cursor(next_offset, filters_hash, view, promoted)
        if next_offset is not None
        else None
    )
    return _DecisionPage(result, offsets, filters_hash, view, full, grouped, promoted=promoted)


def _timed_read(submitted: float, fn, *args, **kwargs):
    datadog.record_wait("mira.mcp.executor_wait", submitted)
    return fn(*args, **kwargs)


def _started(submitted: float, fn, *args, **kwargs):
    """Run ``fn`` on its worker thread, counting the wait for that thread."""
    call_timing.waited("thread_wait", submitted)
    return fn(*args, **kwargs)


async def _on_thread(fn, *args, **kwargs) -> Any:
    """``asyncio.to_thread``, with the wait for a thread counted."""
    return await asyncio.to_thread(_started, time.monotonic(), fn, *args, **kwargs)


async def _in_pool(executor: ThreadPoolExecutor, fn, *args) -> Any:
    """``_on_thread`` on ``executor``."""
    return await asyncio.get_running_loop().run_in_executor(
        executor, copy_context().run, _started, time.monotonic(), fn, *args
    )


async def _on_renew_thread(fn, *args) -> Any:
    return await _in_pool(_renew_executor, _timed_read, time.time(), fn, *args)


async def _renew(args: dict, actor: Actor) -> dict:
    """Renew off the shared lock where possible. The span says which path it took."""
    renewed = await _on_renew_thread(agent_network.renew_alone, args, actor)
    datadog.tag_current({"mira.kind": "renew_locked" if renewed is None else "renew_alone"})
    if renewed is not None:
        return renewed
    return await _on_thread(agent_network.call_tool, agent_network.RENEW_TOOL, args, actor)


def _reader_call(reg, fn, *args, **kwargs):
    with reg.work_reader() as reader:
        return fn(reader, *args, **kwargs)


async def _bounded_read(
    work: Callable[[], Any],
    *,
    deadline: float,
    admission_seconds: float,
    slots: BoundedSemaphore,
    executor: ThreadPoolExecutor,
    busy: str,
    timeout: Callable[[], RegistryError],
) -> Any:
    """Run ``work`` on ``executor`` under ``slots``, answering by ``deadline``."""
    started = time.monotonic()
    admitted_at = time.time()
    admission_deadline = min(deadline, started + admission_seconds)
    while not slots.acquire(blocking=False):
        remaining = admission_deadline - time.monotonic()
        if remaining <= 0:
            call_timing.refused_busy()
            raise RegistryError(busy)
        # The worker releases the process-wide slot. Suspend this caller without
        # using a thread or adding work to the executor.
        await asyncio.sleep(min(remaining, 0.025))
        if time.monotonic() >= admission_deadline:
            call_timing.refused_busy()
            raise RegistryError(busy)
    try:
        datadog.record_wait("mira.mcp.admission_wait", admitted_at)
        call_timing.waited("slot_wait", started)
        future = executor.submit(
            copy_context().run, _started, time.monotonic(), _timed_read, time.time(), work
        )
    except BaseException:
        slots.release()
        raise
    # An HTTP timeout or cancellation cannot stop a running thread. Hold its
    # slot until it exits so new callers cannot accumulate behind slow queries.
    # The thread's read connection stops at its next statement after the deadline.
    future.add_done_callback(lambda _: slots.release())
    result = asyncio.wrap_future(future)
    result.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    try:
        async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
            return await asyncio.shield(result)
    except TimeoutError as exc:
        raise timeout() from exc


def _jev_state(args: dict) -> str:
    """What Jev scores decisions against: the caller's intent, else its query.

    Only Jev reads the intent. It stays out of the word search and the filters
    hash, so an unusable one is ignored rather than refused.
    """
    intent = args.get("intent")
    if isinstance(intent, str) and intent.strip():
        return intent.strip()
    return str(args["query"])


async def _bounded_decision_search(
    reg: Any,
    args: dict,
    actor: Actor,
    access: Any,
    *,
    grouped: bool,
    keep_rulings: bool = False,
    beside_save: bool = False,
) -> _DecisionPage:
    """One ranked page. The startup pass gives way to a search ``beside_save``."""
    began = time.monotonic()
    deadline = began + SEARCH_SECONDS
    token = ""
    picks: list[str] | None = None
    word_ids: list[str] | None = None

    def read() -> _DecisionPage | jev.SearchPool:
        # A caller that gives up leaves its thread at work, which still counts.
        with readable_words.LOOKUPS.running() if beside_save else nullcontext():
            return read_page()

    def read_page() -> _DecisionPage | jev.SearchPool:
        nonlocal token
        side_reads.GROUPED.set(grouped)  # in this read's own copy of the context
        if picks is None and args.get("query") and args.get("cursor") is None:
            token = jev.key()
        with reg.decision_search_reader(deadline) as reader:
            page = _decision_search(
                reader,
                args,
                actor,
                access,
                grouped=grouped,
                picks=picks if token else [],
                ranked=word_ids,
                keep_rulings=keep_rulings,
            )
            if isinstance(page, jev.SearchPool):
                return page
            assert isinstance(page, _DecisionPage)
            page.total = reader.search_total
            page.payload = present(reader.db, page.payload, viewer_for_actor(actor))
            if not page.full and not grouped:
                ids = [
                    row["id"]
                    for row in page.payload["items"]
                    if row.get("status") not in LIVE_STATUSES
                ]
                if ids:
                    links = reader._live_links(ids, "target_id", "source_id", access)
                    page.replaced_by = {
                        record_id: [link["id"] for link in found]
                        for record_id, found in links.items()
                    }
            reader.db.check_search_deadline()
            return page

    async def load() -> _DecisionPage | jev.SearchPool:
        return await _bounded_read(
            read,
            deadline=deadline,
            admission_seconds=_SEARCH_SLOT_WAIT_SECONDS,
            slots=_grouped_search_slots if grouped else _search_slots,
            executor=_grouped_search_executor if grouped else _search_executor,
            busy="Decision search is busy. Retry with a narrower query.",
            timeout=DecisionSearchTimeout,
        )

    page = await load()
    if isinstance(page, jev.SearchPool):
        # The worker has returned its connection and released its search slot.
        started = time.monotonic()
        budget = min(jev.SEARCH_SECONDS, deadline - started)
        call, word_ids = jev.Call("search"), page.word_ids
        scores = await jev.rank_async(
            token, _jev_state(args), jev.SEARCH, page.public, budget, call
        )
        picks = scores[: jev.MAX_PROMOTED]
        deadline += time.monotonic() - started
        try:
            page = await load()
        finally:
            jev_records.search(reg, actor, call, word_ids, picks, began, started)
    assert isinstance(page, _DecisionPage)
    return page


async def _bounded_id_read(reg: Any, args: dict, actor: Actor, access: Any) -> _Presented:
    """Decisions by id, presented to the caller, all on a pooled read connection."""
    deadline = time.monotonic() + ID_READ_SECONDS

    def read() -> _Presented:
        try:
            with reg.decision_search_reader(deadline) as reader:
                payload = _decision_search(reader, args, actor, access, grouped=True)
                assert isinstance(payload, dict)
                shown = present(
                    reader.db, json.loads(json.dumps(payload, default=str)), viewer_for_actor(actor)
                )
                shown = _with_agent_names(reader, shown, actor)
                reader.db.check_search_deadline()
                return _Presented(shown)
        except DecisionSearchTimeout as exc:
            raise DecisionReadTimeout() from exc

    presented = await _bounded_read(
        read,
        deadline=deadline,
        admission_seconds=_ID_READ_SLOT_WAIT_SECONDS,
        slots=_id_read_slots,
        executor=_id_read_executor,
        busy="Decision reads are busy. Retry the read.",
        timeout=DecisionReadTimeout,
    )
    assert isinstance(presented, _Presented)
    jev_records.read(reg, actor, args["ids"])
    return presented


def _context(reg: Any, args: dict, access: Any) -> dict:
    offset = args.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    rows = reg.context_for_paths(
        str(args.get("repo") or ""),
        args.get("paths") or [],
        platform=str(args.get("platform") or ""),
        symbols=args.get("symbols") or [],
        concepts=args.get("concepts") or [],
        access=access,
        page=slice(offset, offset + _CONTEXT_PAGE + 1),
    )
    payload: dict = {"items": rows[:_CONTEXT_PAGE]}
    if len(rows) > _CONTEXT_PAGE:
        payload["next_offset"] = offset + _CONTEXT_PAGE
    return payload


def _work_context(
    reg: Any, args: dict, access: Any, actor: Actor, *, present_work: bool
) -> dict | _Presented:
    from mira.registry import freshness

    with reg.work_reader() as reader:
        # A ticket names its work whether Linear mirrors it or only Kory Source holds it.
        work_id = args.get("work_id") or reader.work_id_for(str(args["ticket"]), access)
        payload = reader.work_context(work_id, access)
        placed = process_map_place.ticket_jobs(reader.db, work_id, access)
        if placed:
            payload["map"] = placed
        if not present_work:
            return payload
        payload.update(freshness.for_context(reader, access))
        return _Presented(_present_for(reader, payload, actor))


class _AnswerTooLarge(Exception):
    """A question's whole answer would make a reply over the size limit."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


# Raises ``_AnswerTooLarge``. The optional second argument raises once the question's time is up.
_Fits = Callable[..., None]


async def call_tool(
    name: str, args: dict, actor: Actor, evidence: OwnerApproval | None = None
) -> Any:
    value = await _call_tool(name, args, actor, evidence)
    return value.payload if isinstance(value, (_DecisionPage, _Presented)) else value


def _is_machine_account(actor: Actor) -> bool:
    """Whether the signed ``owner`` is a recovered shared machine's own account.

    Only for ``get_review_status``, on a call the gateway signed (``gateway_call``).
    """
    return actor.kind == "agent" and agent_network.get_network().workstations.is_machine_account(
        actor.owner
    )


async def _call_tool(
    name: str,
    args: dict,
    actor: Actor,
    evidence: OwnerApproval | None,
    *,
    bytes_left: Callable[[dict], int] | None = None,
    present_work: bool = False,
    short_answer: bool = False,
    fits: _Fits | None = None,
    save: SaveBudget | None = None,
    gateway_call: bool = False,
    can_compare: bool = True,
) -> Any:
    """Run one tool. With ``short_answer`` a source question's answer holds only
    what ``compact_results.answer`` reads. ``fits`` refuses a question's
    answer that is over the reply limit, off the event loop."""
    from mira.registry import get_registry

    if name in agent_network.TOOL_NAMES:
        # Sessions and messages: identity from the token, no corpus access involved.
        # Blocking database work runs off the event loop that serves the streams.
        if name == agent_network.RENEW_TOOL:
            return await _renew(args, actor)
        return await _on_thread(agent_network.call_tool, name, args, actor)
    if actor.verified_workstation:
        raise Forbidden("this token is scoped to agent messaging")
    if name in workstations.TOOL_NAMES:
        return await _on_thread(workstations.call_tool, name, args, actor)
    if name in ticket_tools.TOOL_NAMES:
        return await _on_thread(ticket_tools.call_tool, name, args, actor)
    reg = get_registry()
    assert reg is not None
    if name in _OPERATOR_TOOLS:
        from mira.registry import decision_backfill

        # The signed token's subject must be named by the live operator policy.
        operator = operator_context(actor.sub)
        if name == "set_area_owners":
            return await _on_thread(
                area_authors.set_owners,
                reg,
                operator,
                str(args["source"]),
                str(args["repo"]),
                args["owners"],
                actor.sub,
            )
        if name == "list_missing_plain_summaries":
            return await _on_thread(
                decision_backfill.list_missing,
                reg,
                operator,
                after=args.get("after", ""),
                limit=args.get("limit", decision_backfill.MAX_PAGE),
            )
        return await _on_thread(
            decision_backfill.set_plain, reg, operator, args["decision_id"], args
        )
    # Re-derived per call from current policy, so a removed member's old token stops working.
    access = context_for_actor(actor)
    if name in process_map_tools.TOOL_NAMES:
        payload = await _on_thread(process_map_tools.call_tool, reg, name, args, actor, access)
        return _Presented(_present_for(reg, payload, actor))
    if name in roadmap_tools.TOOL_NAMES:
        payload = await _on_thread(roadmap_tools.call_tool, reg, name, args, actor, access)
        return _Presented(_present_for(reg, payload, actor))
    if name == "ask_source_question":
        return _Presented(
            await _ask_source_question(reg, args, actor, access, short=short_answer, fits=fits)
        )
    if name == "request_review":
        from mira.auto_review.requests import from_mcp

        return _Presented(await from_mcp(args, access))
    if name == "get_review_status":
        from mira.auto_review.requests import status_from_mcp

        async def machine_account() -> bool:
            return gateway_call and await _on_thread(_is_machine_account, actor)

        return _Presented(await status_from_mcp(args, access, machine_account=machine_account))
    if name == "explain_pr_decisions":
        from mira.registry.questions import QuestionService

        answer = await QuestionService(
            reg, present_answer=_answer_presenter(actor, fits=fits)
        ).explain_pr_decisions(
            str(args["repo"]),
            int(args["pr_number"]),
            access,
            expected_head_sha=args.get("expected_head_sha") or None,
        )
        return _Presented(answer)
    if name == "put_decision":
        chain = evidence if isinstance(evidence, Evidence) else None
        save = save or SaveBudget()
        if not args.get("scope") and (actor.owner or actor.is_human):
            # Nobody said who it is for, so it leaves everybody else alone. A token that
            # names no person has nobody to keep it for, and stores it as before.
            args = {**args, "scope": PERSONAL}
        held = await challenges.screen(
            reg,
            args,
            actor,
            chain,
            access,
            save,
            bytes_left=bytes_left,
            can_compare=can_compare,
        )
        if held is not None:
            if held.get("existing"):
                save.outcome = "existing"
                return held
            save.outcome = "challenged"
            return _Presented(held)
        return await reg.put_object(args, actor, evidence=chain, access=access, save=save)
    if name == "complete_text_decision_check" and challenges.is_challenge(args["job_id"]):
        chain = evidence if isinstance(evidence, Evidence) else None
        return await _challenge_reply(
            await challenges.compare(reg, args, actor, chain, access, bytes_left=bytes_left), actor
        )
    if name == "resolve_conflict" and challenges.is_challenge(args["id"]):
        return await _challenge_reply(
            await challenges.answer(
                reg, args["id"], str(args.get("choice") or ""), actor, evidence
            ),
            actor,
        )
    if name == "read_text_filing_findings":
        from mira.registry import text_checks

        chain = evidence if isinstance(evidence, Evidence) else None
        return await _on_thread(
            _reader_call, reg, text_checks.filing_findings, args, actor, chain, access
        )
    if name in _TEXT_CHECK_TOOLS:
        from mira.registry import text_checks

        handler = text_checks.submit if name == "check_text_decisions" else text_checks.work
        chain = evidence if isinstance(evidence, Evidence) else None
        return await _on_thread(handler, reg, args, actor, chain, access, bytes_left=bytes_left)
    if name in ("search_decisions", "get_live_decisions"):
        grouped = name == "get_live_decisions"
        if grouped and args.get("ids") is not None:
            # A read by id ignores the search filters, as before.
            return await _bounded_id_read(reg, args, actor, access)
        if _wants_work(args):
            # These paths return dicts. The standard MCP reply presents them
            # to the viewer; ranked pages are presented on their read connection.
            return await _on_thread(
                _timed_read,
                time.time(),
                _reader_call,
                reg,
                _decision_search,
                args,
                actor,
                access,
                grouped=grouped,
            )
        if grouped:
            return await _bounded_decision_search(reg, args, actor, access, grouped=True)
        # The search that runs beside a save. Agents and reviews send the grouped ones all
        # the time, so the startup pass would hardly run if it gave way to those as well.
        with readable_words.LOOKUPS.running():
            return await _bounded_decision_search(
                reg, args, actor, access, grouped=False, beside_save=True
            )
    if name == "get_pair_comparisons":
        return await _on_thread(get_pair_comparisons, reg, args.get("pairs"), access)
    if name == "save_pair_comparison":
        return await _on_thread(save_pair_comparison, reg, args, actor, access)
    if name == "supersede_decision":
        held = await challenges.screen_replacement(
            reg,
            args["new_id"],
            args["old_id"],
            actor,
            evidence,
            access,
            bytes_left=bytes_left,
            can_compare=can_compare,
        )
        if held is not None:
            return _Presented(held)
        return await _on_thread(
            functools.partial(
                reg.supersede, args["new_id"], args["old_id"], actor, access, owner=evidence
            )
        )
    if name == "retire_decision":
        reason = str(args.get("reason") or "")
        if evidence is None:
            # Everyone reads the reason, and there are no words of the person to check
            # it against. So whatever it quotes is hidden.
            reason = hide_quoted(reason)
        return await _on_thread(
            functools.partial(
                reg.retire,
                args["id"],
                actor,
                access,
                reason=reason,
                owner=evidence,
            )
        )
    if name == "get_decision_chain":
        return await _on_thread(_reader_call, reg, lambda reader: reader.chain(args["id"], access))
    if name == "link_anchor":
        anchor = {k: v for k, v in args.items() if k != "id"}
        return await _on_thread(
            functools.partial(reg.link_anchor, args["id"], anchor, actor, access, owner=evidence)
        )
    if name == "get_context":
        if args.get("work_id") or args.get("ticket"):
            return await _on_thread(
                _timed_read,
                time.time(),
                _work_context,
                reg,
                args,
                access,
                actor,
                present_work=present_work,
            )
        return await _on_thread(_timed_read, time.time(), _reader_call, reg, _context, args, access)
    if name == "resolve_conflict":
        return await _on_thread(
            functools.partial(
                reg.resolve_conflict,
                args["id"],
                str(args.get("choice") or ""),
                actor,
                access,
                owner=evidence,
            )
        )
    if name == "session_conflicts":
        return await _on_thread(
            reg.session_conflicts,
            str(args.get("session") or ""),
            access,
        )
    if name == "conflict_prompt_counts":
        return await _on_thread(reg.conflict_prompt_counts, access)
    if name == "put_work":
        if args.get("id"):
            if args.get("linear_issue") is not None:
                raise RegistryError("linear_issue stores a new ticket; leave out id")
            return await _on_thread(reg.update_work, args["id"], args, actor, access)
        written = await reg.put_object({**args, "kind": "work"}, actor, access=access, save=save)
        work = written["object"]
        return {**work, "existing": True} if written.get("existing") else work
    if name == "link_work":
        return await _on_thread(
            functools.partial(
                reg.link_work,
                args["work_id"],
                args["target_id"],
                str(args["type"]),
                actor,
                access,
                owner=evidence,
            )
        )
    if name == "put_evidence":
        return await _on_thread(reg.put_evidence, args, actor, access)
    raise RegistryError(f"unknown tool {name}")


def _present(payload: dict, actor: Actor) -> dict:
    """Every tool's output as the caller may read it: a person's hand-typed wording
    only for that person, or an agent whose token names them as its owner."""
    from mira.registry import get_registry

    reg = get_registry()
    if reg is None:
        return payload
    return _reader_call(reg, _present_for, payload, actor)


def _present_for(reg: Any, payload: dict, actor: Actor) -> dict:
    # In small pieces: an answer can be hundreds of megabytes, and one JSON pass
    # over it would stop every other request on the server.
    shown = present(reg.db, json_copy(payload), viewer_for_actor(actor))
    with datadog.span("mira.mcp.attribution"):
        return _with_agent_names(reg, shown, actor)


def _with_agent_names(reg: Any, payload: Any, actor: Actor) -> Any:
    """Add ``agent_attribution`` to each agent's record, as the dashboard lists do.

    ``who.name`` then reads the same agent label there and here.
    """
    from mira.registry.provenance import ProvenanceStore

    rows: list[dict] = []

    def walk(value: Any) -> None:
        if isinstance(value, SharedRow):
            return  # A fact about a source, never a decision's record.
        if isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            if (
                value.get("id")
                and "author_kind" in value
                and "agent_attribution" not in value
                and (
                    value.get("author_kind") == "agent"
                    or value.get("authority_tier") == "agent_authored"
                )
            ):
                rows.append(value)
            for item in value.values():
                walk(item)

    walk(payload)
    if rows:
        summaries = ProvenanceStore(reg).agent_summaries(rows, context_for_actor(actor))
        for row in rows:
            row["agent_attribution"] = summaries.get(row["id"])
    return payload


def _result(msg_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_evidence(
    name: str, params: Any, actor: Actor, claims: dict | None
) -> OwnerApproval | None:
    """Trusted evidence for this call. Raises when bound owner approval does not verify.

    ``put_decision`` uses the chain to label who said the record and
    ``check_text_decisions`` uses it to scope the check. On the owner
    tools a token that binds evidence can carry an owner event or a signed-in
    agent's quote. Verified evidence is stored as the approval. A token without the claim (a Kory chat
    confirmation, a dashboard session) is unchanged.
    """
    if name == "put_decision" or name in _TEXT_CHECK_TOOLS:
        return trusted_evidence(params, claims)
    if name not in OWNER_TOOLS or not (claims or {}).get(CLAIM):
        return None
    owner = owner_approval(trusted_evidence(params, claims), actor) or signed_in_quote_approval(
        params, claims, actor
    )
    if owner is None:
        raise Forbidden(f"{name} refused: the owner's quoted message did not verify")
    return owner


def _saved_without_text(name: str, payload: dict) -> dict:
    """The answer for a stored record whose full reply was not ready in time.

    Only its id and check status: nothing here was checked for private wording.
    """
    if name == "put_work":
        return {"id": payload["id"]}
    record = payload["object"]
    check = {"conflict_check": payload["conflict_check"]}
    if payload.get("conflict_check_reason"):
        check["conflict_check_reason"] = payload["conflict_check_reason"]
    return {"object": {"id": record["id"]}, **check}


async def _present_saved(name: str, payload: dict, actor: Actor, save: SaveBudget) -> dict:
    """Present a stored record. It is saved, so a slow or failed reply is no error."""
    save.request_step("reply")
    try:
        async with asyncio.timeout(REPLY_SECONDS):
            return await _on_thread(_present, payload, actor)
    except Exception as exc:
        logger.warning("%s reply sent without its text: %s", name, type(exc).__name__)
        return _saved_without_text(name, payload)


async def _challenge_reply(payload: dict, actor: Actor) -> _Presented:
    """A challenge's own words are public already. A decision it saved is presented."""
    if "new" in payload:  # a replacement that was made
        return _Presented(await _on_thread(_present, payload, actor))
    if "object" not in payload:
        return _Presented(payload)
    answer = {key: payload[key] for key in ("saved", "challenge")}
    shown = await _present_saved("put_decision", payload, actor, SaveBudget())
    return _Presented({**answer, **shown})


async def _call_tool_reply(
    msg_id: Any, name: str, params: dict, actor: Actor, claims: dict | None, limit: int
) -> dict:
    """Run one ``tools/call`` and build its JSON-RPC reply."""
    save = SaveBudget()
    if name != "put_decision":
        return await _tool_reply(msg_id, name, params, actor, claims, limit, save)
    try:
        return await _tool_reply(msg_id, name, params, actor, claims, limit, save)
    finally:
        emit(save)


def _refused_outcome(exc: Exception) -> str:
    if isinstance(exc, SaveTimedOut):
        return "timed_out"
    return "unconfirmed" if isinstance(exc, SaveUnconfirmed) else "refused"


async def _tool_reply(
    msg_id: Any,
    name: str,
    params: dict,
    actor: Actor,
    claims: dict | None,
    limit: int,
    save: SaveBudget,
) -> dict:

    if name in ticket_tools.TOOL_NAMES:
        return await _ticket_tool_reply(msg_id, name, params.get("arguments", {}), actor, claims)

    def bytes_left(payload: dict) -> int:
        return limit - len(JSONResponse(_tool_success(msg_id, payload)).body)

    def fits(payload: dict, check: Callable[[], None] = lambda: None) -> None:
        size = _reply_size(msg_id, _shape(name, args, payload), check)
        if size > limit:
            raise _AnswerTooLarge(size)

    try:
        evidence = _tool_evidence(name, params, actor, claims)
        args = params.get("arguments") or {}
        if name in roadmap_feed.TOOL_NAMES:
            # The sender rule reads the token's claims, which `_call_tool` does not take.
            from mira.registry import get_registry

            sent = await _on_thread(
                roadmap_feed.call_tool, get_registry(), name, args, actor, claims
            )
            return _tool_success(msg_id, sent)
        if name in _REVIEW_TOOLS and "repos" in (claims or {}):
            from mira.registry.agent_keys import repo_allowed

            if not repo_allowed((claims or {})["repos"], str(args.get("repo", ""))):
                raise AccessDenied()
        if name in _DETAIL_TOOLS:
            compact_results.wants_full(args)
        if name in _TEXT_CHECK_TOOLS:
            value = await _call_tool(name, args, actor, evidence, bytes_left=bytes_left)
        elif name == "get_context" and (args.get("work_id") or args.get("ticket")):
            value = await _call_tool(name, args, actor, evidence, present_work=True)
        elif name in ("put_decision", "put_work", "supersede_decision"):
            value = await _call_tool(
                name,
                args,
                actor,
                evidence,
                save=save,
                bytes_left=bytes_left,
                # `complete_text_decision_check` refuses a repository-scoped credential.
                can_compare="repos" not in (claims or {}),
            )
        elif name == "get_review_status":
            # A repository-scoped token is never the gateway's.
            signed = "repos" not in (claims or {}) and ticket_tools.proves_call(
                (claims or {}).get("gateway_proof"), name, args
            )
            value = await _call_tool(name, args, actor, evidence, gateway_call=signed)
        elif name == "ask_source_question":
            short = not compact_results.wants_full(args)
            value = await _call_tool(name, args, actor, evidence, short_answer=short, fits=fits)
        elif name == "explain_pr_decisions":
            value = await _call_tool(name, args, actor, evidence, fits=fits)
        else:
            value = await _call_tool(name, args, actor, evidence)
    except _AnswerTooLarge as exc:
        return _oversize_reply(msg_id, name, exc.size, limit)
    except (RegistryError, RegistryBusy, KeyError, ValueError) as exc:
        save.outcome = _refused_outcome(exc)
        if isinstance(exc, AccessDenied):
            text = "not found"  # uniform: says nothing about what exists
        elif isinstance(exc, (RegistryError, RegistryBusy)):
            text = str(exc)
        else:
            text = f"invalid or missing argument {exc}"
        return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
    call_timing.reply_begins()
    if isinstance(value, _DecisionPage):
        return await _in_pool(_reply_executor, _decision_page_reply, msg_id, value, limit)
    if isinstance(value, _Presented):
        payload = _shape(name, args, value.payload)
        if name == "get_context":
            return await _context_reply(msg_id, args, payload, actor, claims, limit)
        return _tool_success(msg_id, payload)
    payload = value if isinstance(value, dict) else {"items": value}
    if name == "put_decision" or (name == "put_work" and not args.get("id")):
        shown = await _present_saved(name, payload, actor, save)
        # An answer over the size limit would become an error; the record is stored.
        return _tool_success(
            msg_id, shown if bytes_left(shown) >= 0 else _saved_without_text(name, payload)
        )
    if name == "get_context":
        from mira.registry import freshness, get_registry

        payload.update(
            await _on_thread(
                _reader_call, get_registry(), freshness.for_context, context_for_actor(actor)
            )
        )
    if name == agent_network.RENEW_TOOL:
        payload = await _on_renew_thread(_present, payload, actor)
    elif name != "list_missing_plain_summaries" and name not in _TEXT_CHECK_TOOLS:
        payload = await _on_thread(_present, payload, actor)
    payload = _shape(name, params.get("arguments") or {}, payload)
    if name == "get_context":
        return await _context_reply(msg_id, args, payload, actor, claims, limit)
    return _tool_success(msg_id, payload)


async def _context_reply(
    msg_id: Any, args: dict, payload: dict, actor: Actor, claims: dict | None, limit: int
) -> dict:
    """Fit a repository page to the wire limit, then add guidance if it fits too."""
    from mira.registry import get_registry

    if "items" in payload and "work" not in payload and _reply_size(msg_id, payload) > limit:
        items = payload["items"]
        offset = args.get("offset", 0)
        # A full record can be large. Keep the largest prefix that fits and
        # calculate the continuation from the rows actually sent.
        low, high = 1, len(items) - 1
        fitted = None
        while low <= high:
            count = (low + high) // 2
            page = {**payload, "items": items[:count], "next_offset": offset + count}
            if _reply_size(msg_id, page) <= limit:
                fitted = page
                low = count + 1
            else:
                high = count - 1
        if fitted is None:
            first = {**payload, "items": items[:1]}
            if len(items) > 1 or "next_offset" in payload:
                first["next_offset"] = offset + 1
            if items and compact_results.wants_full(args):
                short = compact_results.repository_context(first)
                short["items"][0]["shortened"] = True
                if _reply_size(msg_id, short) <= limit:
                    fitted = short
            if fitted is None and items:
                identity = {**first, "items": [{"id": items[0]["id"], "shortened": True}]}
                if _reply_size(msg_id, identity) <= limit:
                    fitted = identity
            if fitted is None:
                return _oversize_reply(msg_id, "get_context", _reply_size(msg_id, first), limit)
        payload = fitted
    reply = _tool_success(msg_id, payload)
    try:
        summary = await _on_thread(
            guidance.for_context, get_registry(), args, payload, actor, claims
        )
    except Exception as exc:
        # Only the type: the message or traceback could quote the request.
        logger.warning("get_context guidance omitted: %s", type(exc).__name__)
        return reply
    if summary is None:
        return reply
    guided = _tool_success(msg_id, {**payload, "guidance": summary})
    return guided if len(JSONResponse(guided).body) <= limit else reply


async def _ticket_tool_reply(
    msg_id: Any, name: str, args: Any, actor: Actor, claims: dict | None
) -> dict:
    try:
        if "repos" in (claims or {}):
            raise Forbidden("A repository-scoped credential cannot use ticket dispatch")
        return _tool_success(msg_id, await _call_tool(name, args, actor, None))
    except workstations.StartRefused as exc:
        code, message = exc.code, str(exc)
    except NotFound as exc:
        code, message = "not_found", str(exc)
    except Forbidden as exc:
        code, message = "forbidden", str(exc)
    except RegistryError as exc:
        code, message = "invalid_request", str(exc)
    except RegistryBusy as exc:
        code, message = "busy", str(exc)
    return _tool_error(msg_id, _text({"code": code, "message": message}))


def _shape(name: str, args: dict, payload: dict) -> dict:
    """Short answers by default; whole records, with no text repeated, on request."""
    if name not in _DETAIL_TOOLS:
        return payload
    full = compact_results.wants_full(args)
    if name == "get_live_decisions" and "groups" in payload:
        if full or args.get("ids") is not None:
            return compact_results.dedupe_full(payload)
        return compact_results.live_groups(payload)
    if name == "get_context":
        if "work" in payload and "comments" in payload:
            return (
                compact_results.dedupe_full(payload)
                if full
                else compact_results.work_context(payload)
            )
        if "items" in payload and not full:
            return compact_results.repository_context(payload)
    if name == "ask_source_question":
        return payload if full else compact_results.answer(payload)
    return payload


def _answer_presenter(
    actor: Actor, *, short: bool = False, fits: _Fits | None = None
) -> Callable[[Any, dict], dict]:
    """How a question's worker makes its answer ready, while it holds its slot and deadline."""

    def present_answer(reader: Any, payload: dict) -> dict:
        parts = compact_results.answer_parts(payload) if short else payload
        shown = _present_for(reader, parts, actor)
        if fits is not None:
            fits(shown, reader.db.check_search_deadline)
        return shown

    return present_answer


async def _fitting(payload: dict, fits: _Fits | None) -> dict:
    """``payload``, measured off the event loop when no question worker measured all of it."""
    if fits is not None:
        await asyncio.to_thread(fits, payload)
    return payload


async def _ask_source_question(
    reg: Any,
    args: dict,
    actor: Actor,
    access: Any,
    *,
    short: bool = False,
    fits: _Fits | None = None,
) -> dict:
    """Answer a source question, with its decision matches and judging where asked."""
    from mira.registry.questions import QuestionService

    question = str(args.get("question") or "").strip()
    if args.get("judgment_token") is not None or args.get("judgments") is not None:
        QuestionService._require(access)
        return await _fitting(await _judged_question(reg, args, question, actor, access), fits)
    judge = args.get("judge") is True
    service = QuestionService(reg, present_answer=_answer_presenter(actor, short=short, fits=fits))
    repo, pr_number = service.resolve(
        question,
        args.get("repo") or None,
        int(args["pr_number"]) if args.get("pr_number") is not None else None,
    )
    as_of = str(args.get("as_of_commit") or "")
    paths, symbols = list(args.get("paths") or []), list(args.get("symbols") or [])
    ask = service.ask(
        question,
        access,
        repo=repo,
        pr_number=pr_number,
        paths=paths,
        symbols=symbols,
        as_of_commit=as_of or None,
    )
    history = service.reads_history(question, repo, pr_number, paths, symbols)
    if judge and history and access is not None and access.has_corpus:
        # Together, so the reply takes as long as the slower one, not both.
        answer, found = await asyncio.gather(
            ask, _question_matches(reg, question, repo, actor, access, judge=True, as_of=as_of)
        )
        # Not ``matches``: a reader may take those ids for part of this answer.
        found["unjudged_matches"] = found.pop("matches", [])
        return await _fitting({**answer, **found}, fits)
    answer = await ask
    if answer.get("kind") != "needs_context":
        return answer
    found = await _question_matches(
        reg, question, repo, actor, access, judge=judge and repo is not None, as_of=as_of
    )
    return await _fitting({**answer, **found, "detail": compact_results.DETAIL_SHORT}, fits)


async def _question_matches(
    reg: Any,
    question: str,
    repo: str | None,
    actor: Actor,
    access: Any,
    *,
    judge: bool,
    as_of: str = "",
) -> dict:
    """The best readable decisions for a question's words, from any repository.

    ``repo`` only puts its own and organization-wide matches first. With
    ``judge`` the caller also gets the task of judging them. A failed search says
    so and never fails the answer it is added to.
    """
    if not search_rank.query_terms(question):
        # No words to match: no arbitrary records.
        return {"judgment_status": question_judgments.NO_MATCH, "matches": []}
    try:
        page = await _bounded_decision_search(
            reg,
            {
                "query": question,
                "limit": question_judgments.MAX_OFFERED if judge else QUESTION_MATCHES,
            },
            actor,
            access,
            grouped=False,
            keep_rulings=judge,
        )
        rows = question_judgments.own_repo_first(page.payload["items"], repo or "")
        if not rows:
            return {"judgment_status": question_judgments.NO_MATCH, "matches": []}
        out: dict[str, Any] = {
            "judgment_status": question_judgments.UNJUDGED,
            "matches": [question_judgments.match_row(row) for row in rows],
        }
        if judge:
            left_out = {
                "count": max(0, page.total - len(rows)),
                "at_least": page.total >= question_judgments.COUNTED,
            }
            out["matches_left_out"] = left_out
            try:
                key = await asyncio.to_thread(question_judgments.signing_key)
            except Exception:
                # Another database holds the key. Its outage costs the task only.
                logger.warning("source question judging task not offered", exc_info=True)
                return out
            task = question_judgments.task(key, actor, question, repo or "", rows, left_out, as_of)
            if task is not None:
                out["judge_task"] = task
        return out
    except Exception:
        # The matches are an extra; the answer they join still stands.
        logger.warning("ask_source_question matches failed", exc_info=True)
        return {"judgment_status": question_judgments.SEARCH_FAILED}


async def _judged_question(reg: Any, args: dict, question: str, actor: Actor, access: Any) -> dict:
    """The cited answer for a caller's judgments, from the decisions as they are now."""
    key = await asyncio.to_thread(question_judgments.signing_key)
    try:
        payload = question_judgments.read_token(
            key, args.get("judgment_token"), actor, question, time.time()
        )
    except question_judgments.TokenExpired:
        return question_judgments.expired(question)
    offered = payload["offered"]
    judgments = question_judgments.parse_judgments(args.get("judgments"), offered)
    deadline = time.monotonic() + ID_READ_SECONDS

    def read() -> list[dict]:
        try:
            with reg.decision_search_reader(deadline) as reader:
                rows = []
                for record_id in offered:
                    try:
                        rows.append(reader.get_visible(record_id, access))
                    except NotFound:
                        continue
                shown = present(
                    reader.db, json.loads(json.dumps(rows, default=str)), viewer_for_actor(actor)
                )
                shown = _with_agent_names(reader, shown, actor)
                reader.db.check_search_deadline()
                return shown
        except DecisionSearchTimeout as exc:
            raise DecisionReadTimeout() from exc

    rows = await _bounded_read(
        read,
        deadline=deadline,
        admission_seconds=_ID_READ_SLOT_WAIT_SECONDS,
        slots=_id_read_slots,
        executor=_id_read_executor,
        busy="Decision reads are busy. Retry the read.",
        timeout=DecisionReadTimeout,
    )
    # Off the loop: the quotes are checked against whole statements.
    return await asyncio.to_thread(question_judgments.judged, payload, question, judgments, rows)


def _decision_page_reply(msg_id: Any, page: _DecisionPage, limit: int) -> dict:
    payload = page.payload
    if page.grouped:
        return _tool_success(
            msg_id,
            compact_results.dedupe_full(payload)
            if page.full
            else compact_results.live_groups(payload),
        )
    if page.full:
        payload = compact_results.dedupe_full(payload)
    else:
        payload = compact_results.search_items(payload, page.replaced_by)
    items = payload["items"]
    if len(items) < 2:
        return _tool_success(msg_id, payload)

    # Start with the actual empty envelopes, including the request ID. A trimmed
    # page's URL-safe cursor adds its length once to each copy of the payload.
    kept_keys = {k: payload[k] for k in ("jev_promoted",) if k in payload}
    full_base = len(JSONResponse(_tool_success(msg_id, {**payload, "items": []})).body)
    trimmed_base = len(
        JSONResponse(
            _tool_success(msg_id, {"items": [], "has_more": True, "next_cursor": "", **kept_keys})
        ).body
    )
    item_bytes = 0
    kept = 1  # Let the common size check reject a single record that cannot fit.
    cursor = page.cursor(page.offsets[1])
    for count, row in enumerate(items, 1):
        text = _text(row)
        item_bytes += len(json.dumps(text)) - 2  # Escape the text without adding outer quotes.
        item_bytes += len(JSONResponse(row).body)
        if count > 1:
            item_bytes += 2  # A comma in the text and a comma in structuredContent.
        if count == len(items) and full_base + item_bytes <= limit:
            return _tool_success(msg_id, payload)
        if min(full_base, trimmed_base) + item_bytes > limit:
            break
        if count < len(items):
            next_cursor = page.cursor(page.offsets[count])
            if trimmed_base + 2 * len(next_cursor) + item_bytes <= limit:
                kept, cursor = count, next_cursor
    return _tool_success(
        msg_id, {"items": items[:kept], "has_more": True, "next_cursor": cursor, **kept_keys}
    )


def _text(value: Any) -> str:
    """The text copy of a tool answer: the same JSON, without spaces between tokens."""
    return json.dumps(value, default=str, separators=(",", ":"))


def _tool_success(msg_id: Any, payload: dict) -> dict:
    return _result(
        msg_id,
        {
            "content": [{"type": "text", "text": _text(payload)}],
            "structuredContent": payload,
            "isError": False,
        },
    )


def _oversize_reply(msg_id: Any, name: str, size: int, limit: int) -> dict:
    logger.warning("MCP tool %s answer of %d bytes refused (limit %d)", name, size, limit)
    return _tool_error(msg_id, mcp_limits.oversize_text(name, size, limit))


def _reply_size(msg_id: Any, payload: dict, check: Callable[[], None] = lambda: None) -> int:
    """The bytes of a successful reply with ``payload``, without making it into JSON."""
    empty = len(JSONResponse(_tool_success(msg_id, {})).body)
    body, text = json_sizes(payload, check)
    return empty - 2 * len("{}") + body + text


def _tool_error(msg_id: Any, text: str) -> dict:
    return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})


async def _bounded_tool_reply(
    msg_id: Any, name: str, params: dict, actor: Actor, claims: dict | None
) -> dict:
    heavy = mcp_limits.heavy_slots.in_flight
    with call_timing.timed_call(name, heavy) as timer, tool_memory.measured(name) as measured:
        limit = mcp_limits.max_response_bytes()
        reply = await _call_tool_reply(msg_id, name, params, actor, claims, limit)
        with datadog.span("mira.mcp.serialize"):
            size = len(JSONResponse(reply).body)
        if size > limit:
            reply = _oversize_reply(msg_id, name, size, limit)
            size = len(JSONResponse(reply).body)
        measured.response_bytes = timer.reply_bytes = size
        if timer.outcome != "busy":
            timer.outcome = "error" if reply["result"]["isError"] else "ok"
    return reply


async def _heavy_tool_reply(
    msg_id: Any, name: str, params: dict, actor: Actor, claims: dict | None
) -> dict:
    slots = mcp_limits.heavy_slots
    if not slots.try_acquire():
        logger.warning("MCP tool %s refused: heavy call slots full", name)
        with call_timing.timed_call(name, slots.in_flight):
            call_timing.refused_busy()
        return _tool_error(msg_id, mcp_limits.busy_text(name))

    # Some heavy reads use a worker thread, which keeps running after cancellation.
    # Hold the slot until the work finishes, even if the caller has gone away.
    task = asyncio.create_task(_bounded_tool_reply(msg_id, name, params, actor, claims))

    def release_slot(done: asyncio.Task) -> None:
        slots.release()
        if not done.cancelled():
            done.exception()

    task.add_done_callback(release_slot)
    return await asyncio.shield(task)


async def handle_message(msg: Any, actor: Actor, claims: dict | None = None) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    method, msg_id = msg["method"], msg.get("id")
    if "id" not in msg:
        return None  # notification
    params = msg.get("params") or {}
    if actor.verified_workstation:
        if claims is not None and time.time() >= claims["exp"]:
            return _error(msg_id, -32001, "verified workstation token has expired")
        if not isinstance(params, dict):
            return _error(msg_id, -32602, "params must be an object")
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": "1"},
                "instructions": (
                    "Use the agent session and messaging tools with your pinned session."
                    if actor.verified_workstation
                    else guidance.mcp_instructions()
                ),
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        tools = agent_network.VERIFIED_WORKSTATION_TOOLS if actor.verified_workstation else _tools()
        return _result(msg_id, {"tools": tools})
    if method == "tools/call":
        name = str(params.get("name") or "")
        if actor.verified_workstation:
            if name not in agent_network.TOOL_NAMES:
                return _tool_error(msg_id, "this token is scoped to agent messaging")
            if not isinstance(params.get("arguments", {}), dict):
                return _error(msg_id, -32602, "arguments must be an object")
        if name not in {t["name"] for t in TOOLS}:
            return _error(msg_id, -32602, f"unknown tool {name}")
        try:
            actor = await github_access.admit(actor, history=name not in _NO_HISTORY_TOOLS)
        except github_access.GitHubAccessRefused as exc:
            return _tool_error(msg_id, str(exc))
        if name in workstations.TOOL_NAMES and "repos" in (claims or {}):
            text = "a repository-scoped credential cannot register a workstation"
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        if name in agent_network.TOOL_NAMES and "repos" in (claims or {}):
            text = "a repository-scoped credential cannot use the agent network"
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        if name in _TEXT_CHECK_TOOLS and "repos" in (claims or {}):
            text = "a repository-scoped credential cannot check session text"
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        if name in _OPERATOR_TOOLS and "repos" in (claims or {}):
            text = "a repository-scoped credential cannot use an import operator's tool"
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        # Decision searches and reads by id have their own slots and deadline:
        # a long question or context read never makes them wait or refuses them.
        # ``name`` is one of the fixed tool names checked above.
        with datadog.span("mira.mcp.tool", resource=name), naming.job(f"mcp {name}"):
            if name in mcp_limits.HEAVY_TOOLS and not _bounded_read_call(
                name, params.get("arguments") or {}
            ):
                return await _heavy_tool_reply(msg_id, name, params, actor, claims)
            return await _bounded_tool_reply(msg_id, name, params, actor, claims)
    return _error(msg_id, -32601, f"method not found: {method}")


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    try:
        actor, claims = verify_mcp_header(request.headers.get("authorization", ""))
    except ReceiveOnlyToken as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except AuthError as exc:
        return JSONResponse(
            {"error": str(exc)},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="kory-source"'},
        )
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(_error(None, -32700, "parse error"), status_code=400)
    if claims.get("aud") == TICKET_DISPATCH_AUDIENCE and not ticket_tools.matches_gateway_call(
        body, actor, claims.get("gateway_proof")
    ):
        return JSONResponse(
            {"error": "ticket dispatch token does not bind this call"}, status_code=403
        )
    if isinstance(body, list):
        replies = [
            r for r in [await handle_message(m, actor, claims) for m in body] if r is not None
        ]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await handle_message(body, actor, claims)
    return JSONResponse(reply) if reply is not None else Response(status_code=202)


@router.get("/mcp")
@router.delete("/mcp")
async def mcp_other() -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})
