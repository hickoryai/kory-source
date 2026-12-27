"""Derive realization from the GitHub events Mira already receives.

``pull_requests`` rows carry no head branch, so this reads the webhook payload
directly. GitLab and Forgejo are not wired yet. ``observe_merge`` applies the
same merge transition to a merge a CI job reports instead of a webhook.

A decision also follows its ticket's pull request when the ticket has exactly
one (``Registry.follow_ticket``).
``python -m mira.registry.realization follow-tickets [--ticket KEY] [--apply]``
repairs decisions recorded before that: without ``--apply`` it only reports.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from mira.registry import busy
from mira.tracing import datadog

logger = logging.getLogger(__name__)

_PR_ACTIONS = ("opened", "reopened", "ready_for_review", "synchronize", "closed")


def merge_time(value: Any) -> float | None:
    """An ISO-8601 merge time (GitHub's ``merged_at``) as epoch seconds, or ``None``.

    A time with no offset is read as UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


@busy.patience(math.inf)  # GitHub does not send a failed event again
def observe_github(event: str, payload: dict[str, Any], registry: Any = None) -> list[str]:
    """Apply one GitHub webhook to the registry. Never raises."""
    from mira.registry.repository_scope import record_visible

    repo = (payload.get("repository") or {}).get("full_name") or ""
    if not record_visible({"repo": repo, "repo_platform": "github"}):
        return []
    if event == "push":
        # Repository rules follow the default branch with or without a registry.
        from mira.registry.repo_rules.mirror import on_push as sync_repository_rules

        sync_repository_rules(payload)
    try:
        if registry is None:
            from mira.registry import get_registry

            registry = get_registry(create=False)
            if registry is None:
                return []
        if event == "push":
            ref = str(payload.get("ref") or "")
            if payload.get("deleted") or not ref.startswith("refs/heads/") or not repo:
                return []
            _sync_agent_rules(registry, repo, ref, payload)
            changed = registry.on_push(repo, ref.removeprefix("refs/heads/"))
            from mira.registry.shared_tooling_jobs import on_push as request_shared_updates

            request_shared_updates(payload)
            return changed
        if event == "pull_request" and payload.get("action") in (*_PR_ACTIONS, "edited"):
            _roadmap_pull(registry, repo, payload)
        if event == "pull_request" and payload.get("action") in _PR_ACTIONS:
            pr = payload.get("pull_request") or {}
            head = pr.get("head") or {}
            head_repo = (head.get("repo") or {}).get("full_name") or repo
            branch = head.get("ref") or ""
            if not (head_repo and branch):
                return []
            if not record_visible({"repo": head_repo, "repo_platform": "github"}):
                return []
            return registry.on_pull_request(
                head_repo,
                branch,
                action=payload["action"],
                merged=bool(pr.get("merged")),
                pr_url=pr.get("html_url") or "",
                merge_commit=pr.get("merge_commit_sha") or "",
                merged_at=merge_time(pr.get("merged_at")),
            )
    except Exception as exc:
        logger.warning("Registry realization skipped %s event: %s", event, exc)
    return []


def _roadmap_pull(registry: Any, repo: str, payload: dict[str, Any]) -> None:
    """Keep the pull request for the Roadmap. One from a fork is ignored. Never raises."""
    from mira.registry import roadmap_signals

    pr = payload.get("pull_request") or {}
    head = pr.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name") or ""
    number = pr.get("number")
    if not repo or not head_repo or not isinstance(number, int):
        return  # With no head repository there is no saying whether it is a fork.
    if head_repo.lower() != repo.lower():
        try:
            roadmap_signals.observe_fork(registry.db, registry.clock(), repo, number)
        except Exception as exc:
            logger.warning("Roadmap skipped a fork pull request: %s", type(exc).__name__)
        return
    merged = bool(pr.get("merged"))
    closed = pr.get("state") == "closed" or payload.get("action") == "closed"
    try:
        roadmap_signals.observe_pull(
            registry.db,
            registry.clock(),
            repo,
            number,
            action=payload.get("action") or "",
            state="merged" if merged else "closed" if closed else "open",
            url=pr.get("html_url") or "",
            branch=head.get("ref") or "",
            body=pr.get("body") or "",
            merge_sha=(pr.get("merge_commit_sha") or "") if merged else "",
            merged_at=merge_time(pr.get("merged_at")),
            revised_at=merge_time(pr.get("updated_at")) or 0.0,
        )
    except Exception as exc:
        logger.warning("Roadmap skipped a pull request event: %s", type(exc).__name__)


def observe_merge(payload: dict[str, Any], registry: Any = None) -> dict[str, Any]:
    """Apply one CI-reported merge (``POST /api/registry/observe-merge``).

    Unlike ``observe_github`` this raises: the caller waits for the answer.
    """
    if registry is None:
        from mira.registry import get_registry

        registry = get_registry()
    result: dict[str, Any] = registry.observe_merge(
        payload["repo"],
        merge_sha=payload["merge_sha"],
        head_sha=payload.get("head_sha") or "",
        commit_shas=payload.get("commit_shas") or (),
        session_ids=payload.get("session_ids") or (),
        merged_at=payload.get("merged_at"),
    )
    if payload.get("pr_number"):
        from mira.registry import roadmap_signals

        # A failure reaches the caller, whose retry is safe: the merge above is applied once.
        roadmap_signals.observe_merge(
            registry.db,
            registry.clock(),
            payload["repo"],
            payload["pr_number"],
            merge_sha=payload["merge_sha"],
            merged_at=payload.get("merged_at"),
            session_ids=payload.get("session_ids") or (),
        )
    logger.info(
        "Registry merge observed: %s %s -> %s at %s (pr %s): %d changed by %s",
        payload["repo"],
        str(payload.get("head_sha") or "")[:12],
        payload.get("target_branch") or "",
        payload["merge_sha"][:12],
        payload.get("pr_number") or "-",
        len(result["changed"]),
        ",".join(result["matched_by"]),
    )
    return result


def _sync_agent_rules(registry: Any, repo: str, ref: str, payload: dict[str, Any]) -> None:
    """A default-branch push re-reads that repository's AGENTS.md rules, if configured.

    The same ``sync_repo`` the hourly job runs. Needs the GitHub App to be
    subscribed to push events; without them the hourly check alone keeps up.
    """
    try:
        from mira.registry.agent_rules import on_push

        default_branch = str((payload.get("repository") or {}).get("default_branch") or "")
        on_push(registry, repo, ref, default_branch)
    except Exception as exc:
        logger.warning("AGENTS.md rule sync on push skipped: %s", type(exc).__name__)


def follow_tickets(tickets: list[str] | None = None, *, apply: bool = False) -> dict[str, Any]:
    """Run the ticket-follow repair. A dry run opens the registry read-only."""
    if apply:
        from mira.registry import get_registry
        from mira.registry.model import RegistryError

        registry = get_registry()
        if registry is None:
            raise RegistryError("registry is unavailable")
        return registry.follow_tickets(tickets, apply=True)
    from mira.registry.db import RegistryDB, default_location
    from mira.registry.service import Registry

    url, path = default_location()
    with closing(RegistryDB(url=url, path=path, read_only=True)) as db:
        return Registry(db).follow_tickets(tickets)


@datadog.command("registry.realization")
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.realization")
    commands = parser.add_subparsers(dest="command", required=True)
    follow = commands.add_parser(
        "follow-tickets",
        help="move decisions to their ticket's pull request state (a dry run without --apply)",
    )
    follow.add_argument("--ticket", action="append", metavar="KEY", help="only this ticket")
    follow.add_argument("--apply", action="store_true", help="write the changes")
    args = parser.parse_args(argv)
    out = follow_tickets(args.ticket, apply=args.apply)
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
