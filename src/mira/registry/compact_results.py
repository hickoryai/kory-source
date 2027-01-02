"""Short MCP answers for decision reads, with the full record only on request.

An agent searches before every question, so the default answer is a short
row per decision: what it says, who decided it, when, its status, its ticket
and a ready-made page link. Body, original wording, rationale, alternatives
and revision hashes come only with ``detail: "full"`` or a read by ids.

Rows are built from the already-presented payload (``wording.present``), so
they carry only text this reader may read. Ids stay where callers read them:
``items[].id``, ``groups[].representative.id``, ``groups[].members[].id``
and ``findings[].decision.id``.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
from typing import Any

from mira.registry.provenance import agent_name
from mira.registry.service import work_status_label

DASHBOARD_URL_ENV = "MIRA_DASHBOARD_URL"
DETAIL_SHORT = "short"
DETAIL_FULL = "full"
DETAILS = (DETAIL_SHORT, DETAIL_FULL)
TITLE_CHARS = 100
SUMMARY_CHARS = 160
COMMENT_CHARS = 500
CONTEXT_COMMENTS = 20
ANSWER_FINDINGS = 20
QUOTE_CHARS = 200
# A bare session id stored where a person's name belongs.
SESSION_ID = re.compile(r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$", re.I)
UNNAMED_PERSON = "A person (name not recorded)"
UNKNOWN_AUTHOR = "Unknown author"


def wants_full(args: dict) -> bool:
    detail = args.get("detail", DETAIL_SHORT)
    if detail not in DETAILS:
        raise ValueError(f"detail must be one of {', '.join(DETAILS)}")
    return detail == DETAIL_FULL


def page_url(record_id: str) -> str:
    """The record's dashboard page, or "" when this deployment names no dashboard."""
    base = os.environ.get(DASHBOARD_URL_ENV, "").strip().rstrip("/")
    return f"{base}/decisions/{record_id}" if base and record_id else ""


def _cut(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _date(value: Any) -> str:
    try:
        stamp = float(value or 0)
    except (TypeError, ValueError):
        return str(value or "")[:10]
    if stamp <= 0:
        return ""
    return _dt.datetime.fromtimestamp(stamp, _dt.UTC).date().isoformat()


def who(row: dict) -> dict:
    """Who decided: a person only by ``is_person_record``'s rule, never upgraded."""
    kind_ = row.get("author_kind")
    tier = row.get("authority_tier")
    if kind_ == "human" and tier == "explicit_human":
        label = "person"
    elif kind_ == "agent" or tier == "agent_authored":
        label = "agent"
    else:
        label = "unknown"
    if label == "agent":
        # The label the Decisions list shows; an agent's session id is not a name.
        return {"kind": label, "name": agent_name(row.get("agent_attribution"))}
    # A session id is never a name: the first stored value that is not one.
    names = (str(row.get(f) or "").strip() for f in ("decided_by", "author"))
    name = next((n for n in names if n and not SESSION_ID.match(n)), "")
    if not name:
        name = UNNAMED_PERSON if label == "person" else UNKNOWN_AUTHOR
    return {"kind": label, "name": name}


def decision_row(row: dict, replaced_by: list[str] | None = None) -> dict:
    """One decision as a short row. Each text appears once."""
    title = _cut(row.get("plain_title") or row.get("title"), TITLE_CHARS)
    summary = _cut(row.get("plain_summary") or row.get("summary"), SUMMARY_CHARS)
    if summary == title:
        summary = ""
    out = {
        "id": row.get("id", ""),
        "title": title,
        "summary": summary,
        "who": who(row),
        "date": _date(row.get("decided_at") or row.get("created_at")),
        "status": row.get("status", ""),
        "ticket": row.get("ticket", ""),
    }
    if url := page_url(str(row.get("id") or "")):
        out["url"] = url
    if replaced_by:
        out["replaced_by"] = replaced_by
    return out


def _member(row: dict) -> dict:
    out = {"id": row.get("id", ""), "status": row.get("status", "")}
    if url := page_url(str(row.get("id") or "")):
        out["url"] = url
    return out


def repository_context(payload: dict) -> dict:
    return {
        **payload,
        "items": [
            {
                **decision_row(row),
                **{
                    field: row[field]
                    for field in (
                        "kind",
                        "repo",
                        "repo_platform",
                        "author_kind",
                        "realization",
                        "confidence",
                        "anchors",
                        "unresolved",
                    )
                    if field in row
                },
            }
            for row in payload["items"]
        ],
    }


def _replaced(row: dict) -> list[str]:
    return [link["id"] for link in row.get("superseded_by") or [] if link.get("id")]


def search_items(payload: dict, replaced_by: dict[str, list[str]] | None = None) -> dict:
    replaced_by = replaced_by or {}
    return {
        **payload,
        "items": [
            decision_row(row, replaced_by.get(row.get("id", ""))) for row in payload["items"]
        ],
    }


def live_groups(payload: dict) -> dict:
    """Groups as one short representative plus member ids; history as short rows."""
    groups = []
    for group in payload.get("groups") or []:
        members = group.get("members") or []
        replaced = sorted({i for m in members for i in _replaced(m)})
        groups.append(
            {
                "count": group.get("count", len(members)),
                "representative": decision_row(group["representative"], replaced),
                "members": [_member(m) for m in members],
            }
        )
    out = {k: v for k, v in payload.items() if k not in ("groups", "history")}
    out["groups"] = groups
    out["history"] = [decision_row(h, _replaced(h)) for h in payload.get("history") or []]
    return out


def dedupe_full(value: Any) -> Any:
    """Full records with no text repeated inside one record.

    A plain title or summary equal to the title or summary is dropped, and a
    ``wording.text`` equal to the body, summary or title is replaced by
    ``same_as`` naming that field.
    """
    if isinstance(value, list):
        return [dedupe_full(v) for v in value]
    if not isinstance(value, dict):
        return value
    row = {k: dedupe_full(v) for k, v in value.items()}
    for plain, base in (("plain_title", "title"), ("plain_summary", "summary")):
        if plain in row and base in row and row[plain] == row[base]:
            del row[plain]
            row.pop(f"{plain}_written", None)
    if "summary" in row and "body" in row and row["summary"] and row["summary"] == row["body"]:
        row["body"] = ""
        row["body_same_as"] = "summary"
    wording = row.get("wording")
    if isinstance(wording, dict) and wording.get("text"):
        for field in ("body", "summary", "title"):
            if row.get(field) and wording["text"] == row[field]:
                row["wording"] = {
                    **{k: v for k, v in wording.items() if k != "text"},
                    "same_as": field,
                }
                break
    return row


def _any_row(row: dict) -> dict:
    if not isinstance(row, dict):
        return row
    if row.get("kind") == "work":
        # The id is the ticket key in lower case; the work search has the long form.
        return {
            "id": row.get("id", ""),
            "title": _cut(row.get("title"), TITLE_CHARS),
            "status": work_status_label(row),
        }
    if row.get("kind") == "document":
        out = {k: row.get(k, "") for k in ("id", "kind", "title", "source_url")}
        out["title"] = _cut(out["title"], TITLE_CHARS)
        return out
    return decision_row(row)


def work_context(payload: dict) -> dict:
    """``get_context`` for a ticket: short rows and the newest comments, each cut."""
    out = dict(payload)
    for key in ("decisions", "children", "documents"):
        if isinstance(out.get(key), list):
            out[key] = [_any_row(r) for r in out[key]]
    deps = out.get("dependencies")
    if isinstance(deps, dict):
        out["dependencies"] = {
            k: (_any_row(v) if isinstance(v, dict) else [_any_row(r) for r in v or []])
            for k, v in deps.items()
        }
    if isinstance(out.get("evidence"), list):
        out["evidence"] = [
            {
                **{
                    k: e.get(k, "")
                    for k in ("id", "decision_id", "result", "tested_revision", "artifact_url")
                },
                "summary": _cut(e.get("summary"), SUMMARY_CHARS),
            }
            for e in out["evidence"]
        ]
    comments = out.get("comments")
    if isinstance(comments, list):
        newest = comments[-CONTEXT_COMMENTS:]
        out["comments"] = [
            {
                **{k: c.get(k, "") for k in ("id", "author", "author_kind", "created_at")},
                "body": _cut(c.get("body"), COMMENT_CHARS),
                "source_url": c.get("source_url", ""),
            }
            for c in newest
        ]
        out["comments_total"] = len(comments)
        out["comments_has_more"] = len(comments) > len(newest)
    out["detail"] = DETAIL_SHORT
    return out


def _first_quote(citations: dict, record_id: str) -> str:
    for quote in (citations.get(record_id) or {}).get("quotes") or []:
        if quote.get("quote"):
            return _cut(quote["quote"], QUOTE_CHARS)
    return ""


def _source(citations: dict, record_id: str) -> str:
    for revision in (citations.get(record_id) or {}).get("revisions") or []:
        if revision.get("source_url"):
            return str(revision["source_url"])
    return ""


def _cited(record_id: str, title: str, citations: dict) -> dict:
    out = {"id": record_id, "title": _cut(title, TITLE_CHARS)}
    if url := page_url(record_id):
        out["url"] = url
    if quote := _first_quote(citations, record_id):
        out["quote"] = quote
    if source := _source(citations, record_id):
        out["source_url"] = source
    return out


def _quotes_read(quotes: list[dict]) -> list[dict]:
    """Up to the first quote with words, where ``_first_quote`` stops reading."""
    for count, quote in enumerate(quotes, 1):
        if quote.get("quote"):
            return quotes[:count]
    return quotes


def answer_parts(payload: dict) -> dict:
    """The parts of a source question's answer that ``answer`` reads, in the same shape.

    Taken before the answer is presented to its reader, so a short reply does not
    pay for copying and redacting a whole one. No text is cut here: hiding a
    person's words needs all of the text they may be in.
    """
    if payload.get("kind") not in ("pr_decisions", "decision_history"):
        return payload
    out = {k: v for k, v in payload.items() if k not in ("receipts", "coverage")}
    out["narrative"] = [{"text": s.get("text")} for s in payload.get("narrative") or []]
    if payload["kind"] == "pr_decisions":
        findings = payload.get("findings") or []
        out["findings_total"] = len(findings)
        out["findings"] = [
            {k: f[k] for k in ("decision", "verdict", "reasons") if k in f}
            for f in findings[:ANSWER_FINDINGS]
        ]
        out.pop("graph", None)
        shown = [f["decision"]["id"] for f in out["findings"]]
    else:
        graph = payload.get("graph") or {}
        order = list(graph.get("history_order") or [])
        shown = order[:ANSWER_FINDINGS]
        nodes = graph.get("nodes") or {}
        out["decisions_total"] = len(order)
        out["graph"] = {"history_order": shown, "nodes": {i: nodes[i] for i in shown if i in nodes}}
    citations = payload.get("citations") or {}
    out["citations"] = {
        i: {
            "quotes": _quotes_read(citations[i].get("quotes") or []),
            "revisions": citations[i].get("revisions") or [],
        }
        for i in shown
        if i in citations
    }
    return out


def answer(payload: dict) -> dict:
    """``ask_source_question``: a short cited answer. The graph comes with detail=full."""
    if payload.get("kind") not in ("pr_decisions", "decision_history"):
        return payload
    citations = payload.get("citations") or {}
    out: dict[str, Any] = {
        k: payload[k]
        for k in ("kind", "question", "repo", "paths", "symbols", "verdict", "read_only")
        if k in payload
    }
    pr = payload.get("pr")
    if isinstance(pr, dict):
        out["pr"] = {k: pr.get(k, "") for k in ("number", "url", "title", "head_sha")}
    out["answer"] = [s["text"] for s in payload.get("narrative") or [] if s.get("text")]
    if payload.get("kind") == "pr_decisions":
        findings = payload.get("findings") or []
        out["findings"] = [
            {
                "decision": _cited(f["decision"]["id"], f["decision"].get("title", ""), citations),
                "verdict": f.get("verdict", ""),
                "reasons": list(f.get("reasons") or [])[:2],
            }
            for f in findings[:ANSWER_FINDINGS]
        ]
        out["findings_total"] = payload.get("findings_total", len(findings))
    else:
        graph = payload.get("graph") or {}
        nodes = graph.get("nodes") or {}
        order = list(graph.get("history_order") or [])
        out["decisions"] = [
            {
                **_cited(oid, (nodes.get(oid) or {}).get("title", ""), citations),
                "status": (nodes.get(oid) or {}).get("status", ""),
            }
            for oid in order[:ANSWER_FINDINGS]
        ]
        out["decisions_total"] = payload.get("decisions_total", len(order))
    out["limits"] = list(payload.get("limits") or [])
    for key in ("judgment_status", "unjudged_matches", "matches_left_out", "judge_task"):
        if key in payload:
            out[key] = payload[key]
    out["detail"] = DETAIL_SHORT
    return out
