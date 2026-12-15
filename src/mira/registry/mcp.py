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
import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from mira.registry import agent_network, tool_memory
from mira.registry.access import AccessDenied, context_for_actor, operator_context
from mira.registry.auth import AuthError, ReceiveOnlyToken, verify_header
from mira.registry.decision_evidence import (
    CLAIM,
    OWNER_TOOLS,
    Evidence,
    owner_approval,
    trusted_evidence,
)
from mira.registry.model import (
    LIVE_STATUSES,
    STATUSES,
    Actor,
    Forbidden,
    RegistryError,
    normalize_status,
)
from mira.registry.pair_comparisons import (
    VERDICTS,
    get_pair_comparisons,
    save_pair_comparison,
)
from mira.registry.wording import viewer_for_actor

router = APIRouter()

SERVER_NAME = "kory-source"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

_STR = {"type": "string"}
_STRS = {"type": "array", "items": {"type": "string"}}
_BOOL = {"type": "boolean"}
_BACKFILL_TOOLS = {"list_missing_plain_summaries", "set_decision_plain_summary"}
# An efficiency target for pages. A record that exceeds it gets its own page.
_PAGE_TARGET_BYTES = 1_000_000
_CURSOR = {"type": "string", "description": "The previous page's next_cursor."}
_COLLECTION_PAGE = {
    "limit": {"type": "integer", "default": 200, "description": "Requested records per page."},
    "cursor": _CURSOR,
}
_DECISION_PAGE = {
    "kind": {"type": "string", "enum": ["decision", "work"]},
    "limit": {
        "type": "integer",
        "default": 20,
        "description": "Requested page size, from 1 to 200. Work searches default to 200.",
    },
    "cursor": _CURSOR,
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
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }


TOOLS = [
    _tool(
        "put_decision",
        "Record a decision. Needs the session and branch so PR events can realize it. Confidence, status, author, decided_by, "
        "pr, and merge_commit are derived; values you send for them are ignored. The "
        "server labels the record as a person's or as yours. Without source, it searches "
        "every quoted span in the title, summary, body, and rationale against what a "
        "person typed or picked in this session and the sessions that spawned it. With "
        "quote and source, it checks only that pair. Returns any conflict with a live "
        "object, with the quoted clause on each side.",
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
            "scope": {"type": "string", "enum": ["repo", "org"]},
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
        "search_decisions",
        "Search by concept, file path, or symbol (and optionally words). A word "
        "query matches any word and ranks by how many words match, then by "
        "confidence. Live records match unless status is set; each says whether a person "
        "or an agent said it. "
        "Decision searches default to 20 records per page and work searches to 200. "
        + _FOLLOW_CURSOR
        + "With work=true it "
        "searches work instead: each match has only id (the ticket key), ticket, title, "
        "status, status_name, team, updated_at and source_url; read full work items with "
        "get_live_decisions ids.",
        {
            "query": _STR,
            "concept": _STR,
            "repo": _STR,
            "path": _STR,
            "symbol": _STR,
            "work": _BOOL,
            "status": {"type": "array", "items": {"type": "string"}},
            **_DECISION_PAGE,
        },
        [],
    ),
    _tool(
        "get_live_decisions",
        "Read duplicate decision groups, history, and visible supersedes links. "
        "Pass ids to ignore search filters. A decision search groups one page at a time. "
        + _FOLLOW_CURSOR
        + "A work=true "
        "search returns compact items with id, ticket, title, "
        "status, status_name, team, updated_at and source_url. Pass ids for full "
        "work items. Explicit IDs page through complete groups and history.",
        {
            "ids": _STRS,
            "query": _STR,
            "concept": _STR,
            "repo": _STR,
            "path": _STR,
            "symbol": _STR,
            "work": _BOOL,
            "status": _STRS,
            **_DECISION_PAGE,
        },
        [],
    ),
    _tool(
        "get_pair_comparisons",
        "Read saved pair comparisons for this reader. Use comparison_revision from "
        "get_live_decisions for each id. Returns matching current revisions only. "
        "Any missing pair needs a fresh comparison. Needs approved complete-corpus access. "
        + _FOLLOW_CURSOR,
        {
            **_COLLECTION_PAGE,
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
        "session ask for it, a conflict is recorded instead for a person to answer.",
        {"new_id": _STR, "old_id": _STR},
        ["new_id", "old_id"],
    ),
    _tool(
        "get_decision_chain",
        "The supersession chain through an object, oldest first, retired ones included. "
        + _FOLLOW_CURSOR,
        {"id": _STR, **_COLLECTION_PAGE},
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
        "Call before the first source edit. With work_id, or ticket (a Linear key such as "
        "ENG-123): the plan, then decisions, children, dependencies, "
        "evidence, and the ticket's comments. With repo plus paths, symbols, or concepts: "
        "live claims in play with who said each (a person or an agent), realization, and "
        "confidence. Every answer adds stale and stale_sources: stale is true when an in-scope "
        "source input is behind its threshold or freshness could not be read. " + _FOLLOW_CURSOR,
        {
            **_COLLECTION_PAGE,
            "work_id": _STR,
            "ticket": _STR,
            "repo": _STR,
            "paths": _STRS,
            "symbols": _STRS,
            "concepts": _STRS,
        },
        [],
    ),
    _tool(
        "ask_source_question",
        "Read-only, cited answer about decision history: 'Does PR #12 override any prior "
        "decisions?', or the history behind a path or symbol. Cites the original source, "
        "exact quotes, and who authored, invoked and confirmed each decision, with unknowns "
        "marked. Returns needs_context instead of guessing a repository. Never imports "
        "or writes. Needs approved complete-corpus access.",
        {
            "question": _STR,
            "repo": {"type": "string", "description": "owner/name"},
            "pr_number": {"type": "integer"},
            "paths": _STRS,
            "symbols": _STRS,
            "as_of_commit": _STR,
        },
        ["question"],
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
        "A person answers an open conflict on one record. keep retires the new record "
        "(reason conflicts_with_existing). supersede replaces the existing record with "
        "it, with decided_by set to the person. defer leaves both as they are. The "
        "answer binds to that record's session only. Refused for agent tokens and for "
        "the author.",
        {
            "id": _STR,
            "choice": {"type": "string", "enum": ["keep", "supersede", "defer"]},
        },
        ["id", "choice"],
    ),
    _tool(
        "session_conflicts",
        "Does this session hold a conflict that still blocks push? True until this "
        "session's conflicting record is answered keep or supersede. Defer lets the session "
        "continue editing, but push and gh pr create stay blocked. A second session "
        "does not inherit the answer. Call before git push or gh pr create. " + _FOLLOW_CURSOR,
        {"session": _STR, **_COLLECTION_PAGE},
        ["session"],
    ),
    _tool(
        "conflict_prompt_counts",
        "How many conflict-judge prompts have run, per session, and the keep / supersede / "
        "defer split of answers recorded so far. " + _FOLLOW_CURSOR,
        _COLLECTION_PAGE,
        [],
    ),
    _tool(
        "put_work",
        "Create the work for a ticket (goal, scope, plan, owner, delivery_state), or update "
        "one by id. The ticket key (such as ENG-123) is required and is the work's id; "
        "putting a ticket that already has work returns that work unchanged.",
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
        },
        [],
    ),
    _tool(
        "link_work",
        "Link work: records (decision), parent_of (child work, one parent), blocks "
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
    *(
        _tool(
            tool["name"],
            tool["description"] + " " + _FOLLOW_CURSOR,
            {**tool["inputSchema"]["properties"], **_COLLECTION_PAGE},
            tool["inputSchema"]["required"],
        )
        if tool["name"] == "find_agent_sessions"
        else tool
        for tool in agent_network.TOOLS
    ),
]


def _wants_work(args: dict) -> bool:
    """A work search: ``work=true``, or ``kind=work`` as callers sent it before."""
    kind = args.get("kind")
    if kind not in (None, "decision", "work"):
        raise RegistryError(
            f"kind {kind} is retired; search kinds are decision and work (or work=true)"
        )
    return args.get("work") is True or kind == "work"


def _decode_cursor(cursor: Any, filters_hash: str, *, label: str) -> tuple[int, str | None]:
    if cursor is None:
        return 0, None
    if not isinstance(cursor, str) or len(cursor) > 256:
        raise RegistryError(f"invalid {label} cursor")
    try:
        payload = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
    except ValueError as exc:
        raise RegistryError(f"invalid {label} cursor") from exc
    if not isinstance(payload, dict) or set(payload) != {"offset", "filters", "view"}:
        raise RegistryError(f"invalid {label} cursor")
    offset = payload["offset"]
    if type(offset) is not int or not 0 < offset < 2**63:
        raise RegistryError(f"invalid {label} cursor")
    if payload["filters"] != filters_hash:
        raise RegistryError(f"{label} cursor does not match the search filters")
    view = payload["view"]
    if not isinstance(view, str) or len(view) != 64:
        raise RegistryError(f"invalid {label} cursor")
    return offset, view


def _encode_cursor(offset: int, filters_hash: str, view: str) -> str:
    payload = {"offset": offset, "filters": filters_hash, "view": view}
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


@dataclass
class _Page:
    payload: dict
    offsets: list[int] | range
    filters_hash: str
    view: str
    fields: tuple[tuple[str, ...], ...] = (("items",),)

    def cursor(self, offset: int) -> str:
        return _encode_cursor(offset, self.filters_hash, self.view)


def _decision_search(
    reg: Any, args: dict, actor: Actor, access: Any, *, grouped: bool
) -> dict | _Page:
    if grouped and (ids := args.get("ids")) is not None:
        if not isinstance(ids, list) or not all(isinstance(record_id, str) for record_id in ids):
            raise RegistryError("ids must be a list of strings")
        return reg.live_set(ids=ids, access=access)
    work = _wants_work(args)
    limit = _page_size(args, default=200 if work else 20)
    statuses = args.get("status")
    if statuses is not None and (
        not isinstance(statuses, list) or not all(isinstance(status, str) for status in statuses)
    ):
        raise RegistryError("status must be a list of strings")
    filters = {key: args.get(key) or None for key in ("concept", "repo", "path", "symbol")}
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
    kind = "work" if work else "decision"
    scope = [grouped, actor.kind, actor.sub, sorted(viewer.identities), filters]
    if work:
        scope.append(kind)
    filters_hash = _digest(scope)
    offset, expected_view = _decode_cursor(args.get("cursor"), filters_hash, label=f"{kind} search")
    result, next_offset, view, offsets = reg.ranked_search_page(
        **filters,
        limit=limit,
        offset=offset,
        access=access,
        viewer=viewer,
        expected_view=expected_view,
        grouped=grouped and not work,
        kind=kind,
    )
    result["next_cursor"] = (
        _encode_cursor(next_offset, filters_hash, view) if next_offset is not None else None
    )
    if grouped and work:
        result = {"scoped_by": "search", "omitted_count": 0, **result}
    return result if grouped and not work else _Page(result, offsets, filters_hash, view)


def _context(reg: Any, args: dict, access: Any) -> dict:
    if args.get("work_id"):
        return reg.work_context(args["work_id"], access)
    if args.get("ticket"):
        return reg.work_context(reg.work_by_ticket(str(args["ticket"]), access)["id"], access)
    return reg.context_for_paths(
        str(args.get("repo") or ""),
        args.get("paths") or [],
        symbols=args.get("symbols") or [],
        concepts=args.get("concepts") or [],
        access=access,
    )


async def call_tool(name: str, args: dict, actor: Actor, evidence: Evidence | None = None) -> Any:
    value = await _call_tool(name, args, actor, evidence)
    return value.payload if isinstance(value, _Page) else value


async def _call_tool(name: str, args: dict, actor: Actor, evidence: Evidence | None) -> Any:
    from mira.registry import get_registry

    if name in agent_network.TOOL_NAMES:
        # Sessions and messages: identity from the token, no corpus access involved.
        # Blocking database work runs off the event loop that serves the streams.
        return await asyncio.to_thread(agent_network.call_tool, name, args, actor)
    reg = get_registry()
    assert reg is not None
    if name in _BACKFILL_TOOLS:
        from mira.registry import decision_backfill

        # The signed token's subject must be named by the live operator policy.
        operator = operator_context(actor.sub)
        if name == "list_missing_plain_summaries":
            return await asyncio.to_thread(
                decision_backfill.list_missing,
                reg,
                operator,
                after=args.get("after", ""),
                limit=args.get("limit", decision_backfill.MAX_PAGE),
            )
        return await asyncio.to_thread(
            decision_backfill.set_plain, reg, operator, args["decision_id"], args
        )
    # Re-derived per call from current policy, so a removed member's old token stops working.
    access = context_for_actor(actor)
    if name == "ask_source_question":
        from mira.registry.questions import QuestionService

        return await QuestionService(reg).ask(
            str(args.get("question") or ""),
            access,
            repo=args.get("repo") or None,
            pr_number=int(args["pr_number"]) if args.get("pr_number") is not None else None,
            paths=list(args.get("paths") or []),
            symbols=list(args.get("symbols") or []),
            as_of_commit=args.get("as_of_commit") or None,
        )
    if name == "explain_pr_decisions":
        from mira.registry.questions import QuestionService

        return await QuestionService(reg).explain_pr_decisions(
            str(args["repo"]),
            int(args["pr_number"]),
            access,
            expected_head_sha=args.get("expected_head_sha") or None,
        )
    if name == "put_decision":
        return await reg.put_object(args, actor, evidence=evidence, access=access)
    if name in ("search_decisions", "get_live_decisions"):
        return await asyncio.to_thread(
            _decision_search, reg, args, actor, access, grouped=name == "get_live_decisions"
        )
    if name == "get_pair_comparisons":
        return await asyncio.to_thread(get_pair_comparisons, reg, args.get("pairs"), access)
    if name == "save_pair_comparison":
        return save_pair_comparison(reg, args, actor, access)
    if name == "supersede_decision":
        return reg.supersede(args["new_id"], args["old_id"], actor, access, owner=evidence)
    if name == "get_decision_chain":
        return await asyncio.to_thread(reg.chain, args["id"], access)
    if name == "link_anchor":
        anchor = {k: v for k, v in args.items() if k != "id"}
        return reg.link_anchor(args["id"], anchor, actor, access, owner=evidence)
    if name == "get_context":
        return await asyncio.to_thread(_context, reg, args, access)
    if name == "resolve_conflict":
        return reg.resolve_conflict(
            args["id"], str(args.get("choice") or ""), actor, access, owner=evidence
        )
    if name == "session_conflicts":
        return await asyncio.to_thread(
            reg.session_conflicts, str(args.get("session") or ""), access
        )
    if name == "conflict_prompt_counts":
        return await asyncio.to_thread(reg.conflict_prompt_counts)
    if name == "put_work":
        if args.get("id"):
            return reg.update_work(args["id"], args, actor, access)
        return await reg.put_work(args, actor)
    if name == "link_work":
        return reg.link_work(
            args["work_id"], args["target_id"], str(args["type"]), actor, access, owner=evidence
        )
    if name == "put_evidence":
        return reg.put_evidence(args, actor, access)
    raise RegistryError(f"unknown tool {name}")


def _present(payload: dict, actor: Actor) -> dict:
    """Every tool's output as the caller may read it: a person's hand-typed wording
    only for that person, or an agent whose token names them as its owner."""
    from mira.registry import get_registry
    from mira.registry.wording import present, viewer_for_actor

    reg = get_registry()
    if reg is None:
        return payload
    return present(reg.db, json.loads(json.dumps(payload, default=str)), viewer_for_actor(actor))


def _result(msg_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_evidence(name: str, params: Any, actor: Actor, claims: dict | None) -> Evidence | None:
    """Trusted evidence for this call. Raises when a bound owner message does not hold.

    ``put_decision`` uses the chain to label who said the record. On the owner
    tools a token that binds evidence is the gateway acting on the owner's own
    words: the change goes through only when that message verifies, and the
    message is stored as the approval. A token without the claim (a Kory chat
    confirmation, a dashboard session) is unchanged.
    """
    if name == "put_decision":
        return trusted_evidence(params, claims)
    if name not in OWNER_TOOLS or not (claims or {}).get(CLAIM):
        return None
    owner = owner_approval(trusted_evidence(params, claims), actor)
    if owner is None:
        raise Forbidden(f"{name} refused: the owner's quoted message did not verify")
    return owner


async def _call_tool_reply(
    msg_id: Any, name: str, params: dict, actor: Actor, claims: dict | None
) -> dict:
    """Run one ``tools/call`` and build its JSON-RPC reply."""
    try:
        evidence = _tool_evidence(name, params, actor, claims)
        args = params.get("arguments") or {}
        value = await _call_tool(name, args, actor, evidence)
        return await asyncio.to_thread(_present_reply, msg_id, name, args, value, actor)
    except (RegistryError, KeyError, ValueError) as exc:
        if isinstance(exc, AccessDenied):
            text = "not found"  # uniform: says nothing about what exists
        elif isinstance(exc, RegistryError):
            text = str(exc)
        else:
            text = f"invalid or missing argument {exc}"
        return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})


_COLLECTION_FIELDS = {
    "get_decision_chain": (("items",),),
    "get_pair_comparisons": (("items",),),
    "find_agent_sessions": (("items",),),
    "session_conflicts": (("conflicts",),),
    "conflict_prompt_counts": (("by_session",),),
}
_ID_FIELDS = (("groups",), ("history",))
_WORK_CONTEXT_FIELDS = (
    ("decisions",),
    ("children",),
    ("dependencies", "blocks"),
    ("dependencies", "blocked_by"),
    ("dependencies", "relates"),
    ("evidence",),
    ("comments",),
    ("documents",),
)


def _page_size(args: dict, *, default: int = 200) -> int:
    limit = args.get("limit", default)
    if type(limit) is not int:
        raise RegistryError("limit must be an integer")
    return max(1, min(limit, 200))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _collection_fields(name: str, payload: dict) -> tuple[tuple[str, ...], ...]:
    if name == "get_live_decisions" and payload["scoped_by"] == "ids":
        return _ID_FIELDS
    if name == "get_context":
        return _WORK_CONTEXT_FIELDS if "work" in payload else (("items",),)
    return _COLLECTION_FIELDS.get(name, ())


def _field(payload: dict, path: tuple[str, ...]) -> list:
    return (payload if len(path) == 1 else payload[path[0]])[path[-1]]


def _replace_fields(payload: dict, fields: dict[tuple[str, ...], list]) -> dict:
    result = dict(payload)
    for path, rows in fields.items():
        if len(path) == 1:
            result[path[0]] = rows
        else:
            result[path[0]] = {**result[path[0]], path[1]: rows}
    return result


def _slice_collection(
    name: str, args: dict, payload: dict, actor: Actor, fields: tuple[tuple[str, ...], ...]
) -> _Page:
    filters = {key: value for key, value in args.items() if key not in {"cursor", "limit"}}
    if name == "get_live_decisions":
        filters = {"ids": args["ids"]}
    filters_hash = _digest(
        [name, actor.kind, actor.sub, sorted(viewer_for_actor(actor).identities), filters]
    )
    offset, expected_view = _decode_cursor(args.get("cursor"), filters_hash, label=name)
    # Hash the presented rows in order without making another full copy of the reply.
    view_hash = hashlib.sha256()
    for field in fields:
        view_hash.update(bytes.fromhex(_digest(field)))
        for row in _field(payload, field):
            view_hash.update(bytes.fromhex(_digest(row)))
    view = view_hash.hexdigest()
    if expected_view is not None and expected_view != view:
        raise RegistryError(f"{name} results changed; restart without a cursor")
    end = offset + _page_size(args)
    kept = {}
    seen = 0
    for field in fields:
        rows = _field(payload, field)
        kept[field] = rows[max(0, offset - seen) : max(0, end - seen)]
        seen += len(rows)
    if offset and offset >= seen:
        raise RegistryError(f"invalid {name} cursor")
    payload = _replace_fields(payload, kept)
    payload["has_more"] = end < seen
    payload["next_cursor"] = _encode_cursor(end, filters_hash, view) if end < seen else None
    return _Page(payload, range(offset, min(end, seen)), filters_hash, view, fields)


def _present_reply(msg_id: Any, name: str, args: dict, value: Any, actor: Actor) -> dict:
    if isinstance(value, _Page):
        value.payload = _present(value.payload, actor)
        return _page_reply(msg_id, value)
    payload = value if isinstance(value, dict) else {"items": value}
    if name == "get_context":
        from mira.registry import freshness, get_registry

        payload.update(freshness.for_context(get_registry(), context_for_actor(actor)))
    if name != "list_missing_plain_summaries":
        payload = _present(payload, actor)
    fields = _collection_fields(name, payload)
    if fields:
        return _page_reply(msg_id, _slice_collection(name, args, payload, actor, fields))
    return _tool_success(msg_id, payload)


def _page_reply(msg_id: Any, page: _Page) -> dict:
    payload = page.payload
    if len(page.offsets) < 2:
        return _tool_success(msg_id, payload)

    # Measure the actual envelopes, including the request ID and both payload
    # copies. URL-safe cursors add their length once to each copy.
    empty = _replace_fields(payload, dict.fromkeys(page.fields, []))
    continuation = {**empty, "has_more": True, "next_cursor": ""}
    full_base = len(JSONResponse(_tool_success(msg_id, empty)).body)
    continuation_base = len(JSONResponse(_tool_success(msg_id, continuation)).body)
    rows = (
        (index, row) for field in page.fields for index, row in enumerate(_field(payload, field))
    )
    row_bytes = 0
    kept = 1  # Even a record larger than the target is delivered whole.
    cursor = page.cursor(page.offsets[1])
    for count, (index, row) in enumerate(rows, 1):
        encoded = json.dumps(row, default=str)
        row_bytes += len(json.dumps(encoded)) - 2  # Escape the embedded text.
        row_bytes += len(JSONResponse(row).body)
        if index:
            row_bytes += 3  # Two separator bytes in text and one in structuredContent.
        if count == len(page.offsets) and full_base + row_bytes <= _PAGE_TARGET_BYTES:
            return _tool_success(msg_id, payload)
        if min(full_base, continuation_base) + row_bytes > _PAGE_TARGET_BYTES:
            break
        if count < len(page.offsets):
            next_cursor = page.cursor(page.offsets[count])
            if continuation_base + 2 * len(next_cursor) + row_bytes <= _PAGE_TARGET_BYTES:
                kept, cursor = count, next_cursor
    trimmed = {}
    for field in page.fields:
        trimmed[field] = _field(payload, field)[:kept]
        kept -= len(trimmed[field])
    payload = _replace_fields(payload, trimmed)
    return _tool_success(msg_id, {**payload, "has_more": True, "next_cursor": cursor})


def _tool_success(msg_id: Any, payload: dict) -> dict:
    return _result(
        msg_id,
        {
            "content": [{"type": "text", "text": json.dumps(payload, default=str)}],
            "structuredContent": payload,
            "isError": False,
        },
    )


async def _measured_tool_reply(
    msg_id: Any, name: str, params: dict, actor: Actor, claims: dict | None
) -> dict:
    with tool_memory.measured(name) as measured:
        reply = await _call_tool_reply(msg_id, name, params, actor, claims)
        measured.response_bytes = len(JSONResponse(reply).body)
    return reply


async def handle_message(msg: Any, actor: Actor, claims: dict | None = None) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    method, msg_id = msg["method"], msg.get("id")
    if "id" not in msg:
        return None  # notification
    params = msg.get("params") or {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": "1"},
                "instructions": "Call get_context before the first source edit. Record "
                "decisions with put_decision before announcing them.",
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        name = str(params.get("name") or "")
        if name not in {t["name"] for t in TOOLS}:
            return _error(msg_id, -32602, f"unknown tool {name}")
        if name in agent_network.TOOL_NAMES and "repos" in (claims or {}):
            text = "a repository-scoped credential cannot use the agent network"
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        if name in _BACKFILL_TOOLS and "repos" in (claims or {}):
            text = "a repository-scoped credential cannot backfill decision wording"
            return _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
        return await _measured_tool_reply(msg_id, name, params, actor, claims)
    return _error(msg_id, -32601, f"method not found: {method}")


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    try:
        actor, claims = verify_header(request.headers.get("authorization", ""))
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
