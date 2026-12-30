"""What people already said yes to for one pull request, for the review to read first.

A person's yes in a session's chat, a pick on a question card and a decision saved with
``put_decision`` are all the same kind of record here: a live decision of a person. This
module collects those that belong to one pull request:

* recorded for the pull request, its branch or its ticket;
* recorded in a session that worked on it, or in a session that spawned that one;
* already accepted for a finding on an earlier version of it.

A record tied to another pull request is never listed. One reached only through a session is
listed only when nothing ties it to another branch or ticket: one session can build several.

A listing approves nothing. The reviewer judges whether each one covers the change. The rows
go through ``wording.present`` like every other text a review reads, so words that a person
typed stay hidden and their plain summary is shown.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from mira.registry import access as _access
from mira.registry.access import reviewer_context
from mira.registry.model import LIVE_STATUSES
from mira.registry.repository_scope import record_visible
from mira.registry.wording import PROMPT_ANSWER, present

# The newest ones, those named for this pull request first. The rest stay in the searches.
MAX_CONFIRMATIONS = 60
_BODY_CHARS = 1200
# How far up the sessions that spawned one another are followed.
_MAX_PARENTS = 8
_TICKET = re.compile(r"(?<![A-Z0-9])[A-Z][A-Z0-9]+-\d+(?!\d)")
_PERSON = "author_kind = 'human' AND authority_tier = 'explicit_human'"


def _marks(values: Iterable[Any]) -> str:
    return ", ".join("?" for _ in values)


def _sessions(registry: Any, repo: str, branch: str, url: str) -> list[str]:
    """The sessions that worked on the pull request, then those that spawned them."""
    db = registry.db
    where, params = ["(pr <> '' AND pr = ?)"], [url]
    if branch:
        where.append("(LOWER(repo) = ? AND branch = ? AND pr IN ('', ?))")
        params += [repo.lower(), branch, url]
    found = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT session FROM registry_decisions "
            f"WHERE session <> '' AND ({' OR '.join(where)})",  # noqa: S608
            tuple(params),
        )
    ]
    if url:
        found += [
            row[0]
            for row in db.execute("SELECT id FROM registry_agent_sessions WHERE pr = ?", (url,))
        ]
    found = list(dict.fromkeys(found))
    level = found
    for _ in range(_MAX_PARENTS):
        if not level:
            break
        level = [
            parent
            for (parent,) in db.execute(
                "SELECT DISTINCT parent_session FROM registry_agent_sessions "
                f"WHERE parent_session <> '' AND id IN ({_marks(level)})",  # noqa: S608
                tuple(level),
            )
            if parent not in found
        ]
        found += level
    return found


def _how(row: dict[str, Any]) -> str:
    if row.get("wording_source") == PROMPT_ANSWER:
        return "picked on a question card"
    if str(row.get("source_url") or "").startswith("session:") or row.get("source_system") in (
        "kory_code_session",
        "offbox_session",
    ):
        return "said in a session's chat"
    return "recorded decision"


def readable(row: dict[str, Any]) -> bool:
    """Whether the review may read this person's record: the rule of ``context_groups``."""
    return (
        row["status"] in LIVE_STATUSES
        and row["author_kind"] == "human"
        and row["authority_tier"] == "explicit_human"
        and record_visible(row)
        and _access.personal_visible(row, reviewer_context())
    )


def bound_to_pull(row: dict[str, Any], url: str) -> bool:
    """An explicit pull request link takes precedence over other links."""
    return not row.get("pr") or row["pr"] == url


def for_pull_request(
    registry: Any, meta: Any, settled: Iterable[str] = ()
) -> tuple[list[dict[str, Any]], int]:
    """The rows for the reviewer, and how many more there are."""
    repo = f"{meta.owner}/{meta.repo}"
    # The branch name of a fork, or of the base, says nothing about this pull request.
    own = meta.head_repo.lower() == repo.lower() and meta.head_ref != meta.base_ref
    branch = meta.head_ref if own else ""
    tickets: list[str] = []
    for key in dict.fromkeys(_TICKET.findall(f"{meta.title}\n{meta.head_ref}".upper())):
        tickets += [key, *registry.ticket_lineage(key, reviewer_context())[0]]
    tickets = list(dict.fromkeys(key.upper() for key in tickets))
    settled = set(settled)
    of_tickets = registry.decisions_of_tickets(tickets)
    sessions = _sessions(registry, repo, branch, meta.url)

    clauses, params = ["(pr <> '' AND pr = ?)"], [meta.url]
    if branch:
        clauses.append("(LOWER(repo) = ? AND branch = ?)")
        params += [repo.lower(), branch]
    if sessions:
        clauses.append(f"session IN ({_marks(sessions)})")
        params += sessions
    if ids := sorted(of_tickets | settled):
        clauses.append(f"id IN ({_marks(ids)})")
        params += ids
    rows = registry._select(
        f"{_PERSON} AND status IN ({_marks(LIVE_STATUSES)}) AND ({' OR '.join(clauses)})",
        [*LIVE_STATUSES, *params],
    )

    def why(row: dict[str, Any]) -> str:
        """What ties the record to this pull request, or "" when it is about something else."""
        if row["id"] in settled:
            return "accepted for a finding on an earlier version of this pull request"
        if row["pr"]:
            return "this pull request" if row["pr"] == meta.url else ""
        same_repo = not row["repo"] or row["repo"].lower() == repo.lower()
        if branch and same_repo and row["repo"] and row["branch"] == branch:
            return "this branch"
        if row["id"] in of_tickets:
            return "this ticket or the work above it"
        elsewhere = (
            not same_repo
            or row["branch"] not in ("", meta.base_ref)
            or (row["ticket"] and row["ticket"].upper() not in tickets)
        )
        return "" if elsewhere else "a session that worked on this pull request"

    linked = [(why(row), row) for row in rows if readable(row) and bound_to_pull(row, meta.url)]
    linked = [(reason, row) for reason, row in linked if reason]
    linked.sort(
        key=lambda item: (
            item[0].startswith("a session"),
            -float(item[1]["decided_at"] or item[1]["created_at"] or 0),
            item[1]["id"],
        )
    )
    # Read before the wording is hidden, which can blank the source of a typed record.
    kinds = {row["id"]: (reason, _how(row)) for reason, row in linked}
    kept = [dict(row) for _, row in linked[:MAX_CONFIRMATIONS]]
    shown = present(registry.db, {"items": kept})["items"]
    return [
        {
            "id": row["id"],
            "how": kinds[row["id"]][1],
            "linked_by": kinds[row["id"]][0],
            "decided_at": row["decided_at"] or row["created_at"],
            "title": row.get("plain_title") or row["title"],
            "summary": row.get("plain_summary") or row["summary"],
            "text": row["body"][:_BODY_CHARS],
        }
        for row in shown
    ], len(linked) - len(kept)
