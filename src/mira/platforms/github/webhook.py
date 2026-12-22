"""GitHub webhook: signature check, event dispatch, and GitHub-specific
handlers (PRs, comments, installations, push indexing)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from datetime import datetime
from functools import partial
from typing import Any, cast

from fastapi import BackgroundTasks

from mira.config import load_config
from mira.index.indexer import _should_index
from mira.index.store import IndexStore
from mira.models import PRInfo
from mira.platforms.command_policy import is_command_allowed
from mira.platforms.fetch import make_fetcher
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.handlers import (
    _PAUSE_KEYWORDS,
    _REJECT_KEYWORDS,
    _RESUME_KEYWORDS,
    PAUSE_LABEL,
    _open_store,
    clear_pause_labels,
    is_pause_label,
    run_pr_command,
    run_pr_merged_learning,
    run_pr_review,
    run_thread_reply,
)
from mira.platforms.index_handlers import _get_app_db, run_incremental_index
from mira.platforms.mentions import (
    author_is_filtered,
    command_after_mention,
    has_mention,
    mention_names,
    strip_mentions,
)
from mira.platforms.repository_work import check_webhook_work
from mira.providers import create_provider
from mira.providers.github import GitHubProvider

logger = logging.getLogger(__name__)

_PR_ACTIONS = {"opened", "synchronize", "reopened"}
_PR_MERGE_ACTIONS = {"closed"}


def _parse_iso(ts: str) -> float:
    """GitHub ISO-8601 timestamp ('...Z') → epoch seconds. Falls back to now."""
    if not ts:
        return time.time()
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def _is_bot_user(user: dict[str, Any]) -> bool:
    """Whether a GitHub user object is a bot account."""
    login = user.get("login") or ""
    return user.get("type") == "Bot" or login.endswith("[bot]")


def _record_pr_contribution(payload: dict[str, Any], kind: str) -> None:
    """Record a pr_opened / pr_merged contribution from a pull_request payload.

    Idempotent (keyed on pr/prm:<number>) so a `synchronize` re-fire or a
    backfill that overlaps this webhook never double-counts. Best-effort —
    swallows errors so analytics never breaks the review path.
    """
    try:
        pr = payload.get("pull_request", {})
        user = pr.get("user") or {}
        login = user.get("login") or ""
        if not login:
            return
        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = pr["number"]
        if kind == "pr_merged":
            external_key = f"prm:{number}"
            event_at = _parse_iso(pr.get("merged_at") or "")
            merged = True
        else:
            external_key = f"pr:{number}"
            event_at = _parse_iso(pr.get("created_at") or "")
            merged = False

        _get_app_db().record_contribution_for_login(
            "github",
            login,
            owner,
            repo,
            kind,
            external_key,
            event_at=event_at,
            external_id=int(user.get("id") or 0),
            avatar_url=user.get("avatar_url") or "",
            is_bot=_is_bot_user(user),
            pr_number=number,
            title=pr.get("title") or "",
            additions=int(pr.get("additions") or 0),
            deletions=int(pr.get("deletions") or 0),
            changed_files=int(pr.get("changed_files") or 0),
            merged=merged,
        )
    except Exception as exc:  # never let analytics break the webhook
        logger.debug("Failed to record %s contribution: %s", kind, exc)


def _pr_state(pr: dict[str, Any]) -> str:
    if pr.get("merged"):
        return "merged"
    if pr.get("state") == "closed":
        return "closed"
    return "open"


def _record_pr_lifecycle(payload: dict[str, Any]) -> None:
    """Upsert a PR's review-insights lifecycle row from any pull_request-shaped
    payload (pull_request, pull_request_review). Best-effort."""
    try:
        pr = payload.get("pull_request", {})
        repo = payload.get("repository", {})
        owner = repo.get("owner", {}).get("login", "")
        name = repo.get("name", "")
        number = pr.get("number")
        if not owner or not name or not number:
            return
        _get_app_db().upsert_pull_request(
            owner,
            name,
            number,
            author=(pr.get("user") or {}).get("login", ""),
            title=pr.get("title") or "",
            url=pr.get("html_url") or f"https://github.com/{owner}/{name}/pull/{number}",
            state=_pr_state(pr),
            draft=bool(pr.get("draft")),
            created_at=_parse_iso(pr.get("created_at") or ""),
            updated_at=_parse_iso(pr.get("updated_at") or "") or time.time(),
            merged_at=_parse_iso(pr["merged_at"]) if pr.get("merged_at") else 0.0,
            closed_at=_parse_iso(pr["closed_at"]) if pr.get("closed_at") else 0.0,
        )
    except Exception as exc:
        logger.debug("PR lifecycle record failed: %s", exc)


async def handle_pr_review_meta(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Track PR review lifecycle for any pull_request event: keep the PR row
    current and record review_requested / review_request_removed."""
    try:
        _record_pr_lifecycle(payload)
        action = payload.get("action", "")
        if action not in ("review_requested", "review_request_removed"):
            return
        pr = payload.get("pull_request", {})
        repo = payload.get("repository", {})
        owner = repo.get("owner", {}).get("login", "")
        name = repo.get("name", "")
        number = pr.get("number")
        reviewer = (payload.get("requested_reviewer") or {}).get("login", "")
        if not reviewer or not number:
            return  # team requests (requested_team) have no single login — skip
        app_db = _get_app_db()
        if action == "review_requested":
            app_db.upsert_pr_reviewer(owner, name, number, reviewer, requested_at=time.time())
        else:
            app_db.remove_pr_reviewer(owner, name, number, reviewer)
    except Exception:
        logger.exception("Error handling PR review meta")


async def _classify_bare_approval(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    owner: str,
    name: str,
    number: int,
    review: dict[str, Any],
) -> int:
    """1 if this approval is a rubber-stamp (no substantive body or inline
    comments), else 0. Best-effort — any failure returns 0 and the next backfill
    reclassifies."""
    from mira.platforms.github.review_signals import is_bare_approval, is_substantive

    body = review.get("body") or ""
    # A substantive summary already disqualifies it — no API call needed.
    if is_substantive(body):
        return 0
    try:
        installation_id = payload.get("installation", {}).get("id", 0)
        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )
        pr_info = PRInfo(
            title="",
            description="",
            base_branch="",
            head_branch="",
            url=f"https://github.com/{owner}/{name}/pull/{number}",
            number=number,
            owner=owner,
            repo=name,
        )
        comments = await cast(GitHubProvider, provider).get_review_inline_comments(
            pr_info, int(review.get("id") or 0)
        )
    except Exception as exc:
        logger.debug("Could not fetch review comments for bare-approval check: %s", exc)
        comments = []
    return int(is_bare_approval("approved", body, comments))


async def handle_pull_request_review(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle a submitted human review: record responsiveness + the review
    contribution, and stamp the PR's first-review time."""
    try:
        if payload.get("action") != "submitted":
            return
        review = payload.get("review", {})
        user = review.get("user") or {}
        reviewer = user.get("login", "")
        if not reviewer or _is_bot_user(user):
            return  # ignore Mira's own and other bot reviews
        from mira.auto_review.author_self_review import is_author_self_review

        if is_author_self_review(review.get("body") or ""):
            return  # an author self-review is not an independent review
        pr = payload.get("pull_request", {})
        author = (pr.get("user") or {}).get("login", "")
        if reviewer == author:
            return  # a self-review isn't a review of someone else's work
        repo = payload.get("repository", {})
        owner = repo.get("owner", {}).get("login", "")
        name = repo.get("name", "")
        number = pr.get("number")
        if not number:
            return
        submitted = _parse_iso(review.get("submitted_at") or "")
        state = (review.get("state") or "").lower()

        # Classify rubber-stamp approvals (best-effort; backfill is the source of
        # truth). Only approvals can be bare, and a substantive body short-circuits
        # before we spend an API call fetching inline comments.
        bare = 0
        if state == "approved":
            bare = await _classify_bare_approval(payload, app_auth, owner, name, number, review)

        _record_pr_lifecycle(payload)
        app_db = _get_app_db()
        app_db.upsert_pr_reviewer(
            owner, name, number, reviewer, responded_at=submitted, state=state, bare_approval=bare
        )
        app_db.set_pr_first_review(owner, name, number, submitted)
        # Also count it as a review contribution for the heatmap.
        app_db.record_contribution_for_login(
            "github",
            reviewer,
            owner,
            name,
            "review",
            f"review:{review.get('id')}",
            event_at=submitted,
            external_id=int(user.get("id") or 0),
            avatar_url=user.get("avatar_url") or "",
            pr_number=number,
            title=pr.get("title") or "",
        )
    except Exception:
        logger.exception("Error handling pull_request_review")


def _record_push_commits(payload: dict[str, Any]) -> None:
    """Record per-commit contributions from a push to the default branch.

    Mirrors GitHub's contribution graph (default-branch commits). Keyed on
    commit:<sha> so the same commit arriving via push and later via backfill
    is counted once. Best-effort — never breaks the indexing path.
    """
    try:
        repository = payload.get("repository", {})
        default_branch = repository.get("default_branch", "main")
        if payload.get("ref", "") != f"refs/heads/{default_branch}":
            return
        owner = repository["owner"]["login"]
        repo = repository["name"]
        app_db = _get_app_db()
        for commit in payload.get("commits", []):
            sha = commit.get("id") or ""
            author = commit.get("author") or {}
            login = author.get("username") or ""
            if not sha or not login:
                # No GitHub login (only an email) → can't attribute; skip.
                continue
            ts = commit.get("timestamp") or ""
            try:
                event_at = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except ValueError:
                event_at = time.time()
            app_db.record_contribution_for_login(
                "github",
                login,
                owner,
                repo,
                "commit",
                f"commit:{sha}",
                event_at=event_at,
                title=(commit.get("message") or "").split("\n", 1)[0][:200],
            )
    except Exception as exc:
        logger.debug("Failed to record push commits: %s", exc)


def _schedule_contributor_backfill(
    app_auth: GitHubAppAuth, installation_id: int, repos: list[dict[str, Any]]
) -> None:
    """Kick off a one-time historical contributor backfill for newly added
    repos. Runs in the background, one repo at a time to spare the API budget."""
    import asyncio

    from mira.platforms.github.contributor_backfill import backfill_repo_contributions

    pairs: list[tuple[str, str]] = []
    for repo_info in repos:
        full_name = repo_info.get("full_name", "")
        if "/" in full_name:
            owner, repo = full_name.split("/", 1)
            pairs.append((owner, repo))
    if not pairs:
        return

    async def _run() -> None:
        for owner, repo in pairs:
            try:
                await backfill_repo_contributions(
                    owner, repo, app_auth, installation_id=installation_id
                )
            except Exception:
                logger.exception("Auto-backfill failed for %s/%s", owner, repo)

    asyncio.create_task(_run())


def _record_human_reply(owner: str, repo: str, number: int, pr_url: str, comment: dict) -> None:
    """Persist a human reply for the activity conversation timeline.

    Best-effort: any failure is swallowed so it never breaks reply handling.
    """
    try:
        user = comment.get("user", {}) or {}
        store = IndexStore.open(owner, repo)
        try:
            store.record_reply(
                pr_number=number,
                pr_url=pr_url,
                author=user.get("login", ""),
                author_avatar_url=user.get("avatar_url", ""),
                body=comment.get("body", ""),
                comment_path=comment.get("path", ""),
                comment_line=comment.get("original_line", 0) or comment.get("line", 0),
                github_comment_id=comment.get("id", 0) or 0,
                in_reply_to_id=comment.get("in_reply_to_id", 0) or 0,
            )
        finally:
            store.close()
    except Exception:
        logger.debug("Failed to record human reply", exc_info=True)


async def _handle_thread_freeform_reply(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """GitHub adapter for the free-form thread reply (see run_thread_reply)."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    try:
        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )

        comment = payload["comment"]
        comment_id: int = comment["id"]
        in_reply_to_id: int | None = comment.get("in_reply_to_id")

        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = payload["pull_request"]["number"]
        pr_info = PRInfo(
            title="",
            description="",
            base_branch="",
            head_branch="",
            url=f"https://github.com/{owner}/{repo}/pull/{number}",
            number=number,
            owner=owner,
            repo=repo,
        )

        # Record the human reply for the activity conversation timeline
        # (best-effort — never let bookkeeping break the reply handler).
        _record_human_reply(owner, repo, number, pr_info.url, comment)

        names = mention_names(bot_name, await app_auth.get_bot_identity())
        user_reply = strip_mentions(comment["body"], names)
        original_suggestion = (
            await provider.get_comment_body(pr_info, in_reply_to_id) if in_reply_to_id else ""
        )

        await run_thread_reply(
            provider,
            pr_info,
            user_reply,
            comment_id,
            original_suggestion=original_suggestion,
            comment_node_id=comment["node_id"],
            comment_path=comment.get("path", ""),
            comment_line=comment.get("original_line", 0) or comment.get("line", 0),
            actor=comment["user"]["login"],
            bot_name=bot_name,
            user_id=comment["user"].get("id"),
        )
    except Exception:
        logger.exception("Error handling free-form thread reply")


def _auto_review_status(payload: dict[str, Any]) -> str | None:
    """Queue this head's reviews, or leave today's reviewer in place.

    ``None`` means the flag is off, so the caller keeps the existing path.
    While the flag is on, a delivery is queued or ignored and the unlabeled
    reviewer does not run. The flag is read before any head sha, so
    deliveries that omit ``head.sha`` stay valid while the path is off.
    Drafts are included. ``ready_for_review`` for a sha that is already
    queued, running, or posted inserts nothing. A sha whose review was
    skipped without posting is queued again. Any event other than a push
    queues nothing for a sha that already has a posted 5/5 review. A first head queues an opinion and a gate.
    A head after a posted review of another head queues a gate and a
    Grok-only opinion. A posted role of this head does not count.
    """
    from mira.auto_review.config import flag_on, jobs_for, ownership

    if not flag_on():
        return None
    repository = payload.get("repository") or {}
    owner = str((repository.get("owner") or {}).get("login") or "")
    repo = str(repository.get("name") or "")
    pr = payload.get("pull_request") or {}
    number = int(pr.get("number") or 0)
    installation_id = int((payload.get("installation") or {}).get("id") or 0)
    decision = ownership(_get_app_db(), owner, repo, installation_id)
    if decision != "enqueue":
        logger.info(
            "auto review ignored %s/%s#%s installation=%s",
            owner,
            repo,
            number,
            installation_id,
        )
        return "ignored"
    head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    base_sha = str((pr.get("base") or {}).get("sha") or "").strip()
    if not head_sha or number <= 0:
        logger.info("auto review skipped %s/%s#%s — missing head", owner, repo, number)
        return "ignored"
    from mira.auto_review.runner import wake_executor
    from mira.auto_review.store import AutoReviewStore

    store = AutoReviewStore(_get_app_db())
    previous_head_sha = (
        str(payload.get("before") or "").strip()
        if str(payload.get("action") or "") == "synchronize"
        else ""
    )
    # The push time keeps a redelivered older push from reviving its head. A
    # missing or malformed time is 0, which keeps the newer-head guard closed.
    event_at = 0.0
    if previous_head_sha:
        try:
            event_at = datetime.fromisoformat(
                str(pr.get("updated_at") or "").replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            event_at = 0.0
    prior = store.latest_posted_head("github", owner, repo, number, exclude_sha=head_sha)
    inserted_any = False
    for role, skill in jobs_for(prior is not None):
        _row, inserted = store.enqueue(
            platform="github",
            owner=owner,
            repo=repo,
            pr_number=number,
            head_sha=head_sha,
            base_sha=base_sha,
            installation_id=installation_id,
            title=str(pr.get("title") or ""),
            role=role,
            skill=skill,
            # A head whose review was skipped without posting gets a fresh
            # request on the next pull request event instead of staying unreviewed.
            revive_unposted=True,
            # A push names the head it replaced. When that is the newest head on
            # record, a force-push went back to this head and it is current.
            previous_head_sha=previous_head_sha,
            event_at=event_at,
            # An unchanged head with a posted 5/5 review is final. Only a push
            # changes the head, so only a push is reviewed again.
            unless_final=str(payload.get("action") or "") != "synchronize",
        )
        inserted_any = inserted_any or inserted
    if inserted_any:
        wake_executor()
        logger.info("auto review queued %s/%s#%s %s", owner, repo, number, head_sha)
    return "processing"


def _verify_signature(payload_bytes: bytes, signature_header: str, secret: str) -> bool:
    """Verify the X-Hub-Signature-256 HMAC signature (timing-safe)."""
    if not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), payload_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", signature_header)


async def dispatch_github_event(
    event: str,
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
    background_tasks: BackgroundTasks,
) -> str:
    """Route a verified GitHub webhook to a handler. Returns a status string.

    Mirrors ``dispatch_gitlab_event`` — self-authored events are ignored to
    avoid review loops.
    """
    from mira.platforms.repository_work import RepositoryWork, add_repository_task

    work = None
    if event in (
        "pull_request",
        "pull_request_review",
        "issue_comment",
        "pull_request_review_comment",
        "push",
    ):
        work = RepositoryWork.from_slug(
            "github", payload.get("repository", {}).get("full_name", "")
        )
        if work is not None and not work.allowed():
            return "ignored"

    action = payload.get("action", "")
    cfg = load_config()

    # Track PR review lifecycle for every pull_request event (open/close/
    # ready/review_requested/...), independent of the review-trigger logic
    # below — so review-insights data stays current even for paused/ignored
    # PRs. Doesn't return; falls through to the review-trigger branches.
    if event == "pull_request" and payload.get("sender", {}).get("login", "") != f"{bot_name}[bot]":
        add_repository_task(
            background_tasks, work, handle_pr_review_meta, payload, app_auth, bot_name
        )

    # A human submitted a review — capture responsiveness + the review event.
    if event == "pull_request_review" and action == "submitted":
        if payload.get("sender", {}).get("login", "") != f"{bot_name}[bot]":
            add_repository_task(
                background_tasks, work, handle_pull_request_review, payload, app_auth, bot_name
            )
        return "processing"

    if (
        event == "pull_request"
        and action in _PR_MERGE_ACTIONS
        and payload.get("pull_request", {}).get("merged")
    ):
        if payload.get("sender", {}).get("login", "") == f"{bot_name}[bot]":
            return "ignored"
        add_repository_task(background_tasks, work, handle_pr_merged, payload, app_auth, bot_name)
        return "processing"

    if event == "pull_request" and action in (_PR_ACTIONS | {"ready_for_review"}):
        sender = payload.get("sender", {}).get("login", "")
        if sender == f"{bot_name}[bot]":
            logger.debug("Ignoring pull_request event from self (%s)", sender)
            return "ignored"

        auto_status = _auto_review_status(payload)
        if auto_status is not None:
            return auto_status
        if action not in _PR_ACTIONS:
            return "ignored"

        # Opt out of per-push reviews: only open/reopen auto-review, later
        # commits wait for an explicit `@bot review` comment.
        if action == "synchronize" and not cfg.review.review_on_synchronize:
            logger.info(
                "PR %s#%s push skipped — review.review_on_synchronize is off",
                payload.get("repository", {}).get("full_name", "?"),
                payload.get("pull_request", {}).get("number", 0),
            )
            return "ignored"

        if author_is_filtered(sender, cfg.filter.allowed_authors, cfg.filter.blocked_authors):
            owner = payload.get("repository", {}).get("owner", {}).get("login", "?")
            repo = payload.get("repository", {}).get("name", "?")
            number = payload.get("pull_request", {}).get("number", 0)
            logger.info(
                "PR %s/%s#%s skipped — author %s filtered by author filter",
                owner,
                repo,
                number,
                sender,
            )
            return "ignored"
        names = mention_names(bot_name, await app_auth.get_bot_identity())
        pr_body = payload.get("pull_request", {}).get("body", "") or ""
        if any(re.search(rf"@{re.escape(n)}[ \t]+ignore\b", pr_body, re.IGNORECASE) for n in names):
            logger.info("PR ignored via @%s ignore in description", bot_name)
            return "ignored"
        pr_labels = payload.get("pull_request", {}).get("labels", [])
        if any(is_pause_label(lbl.get("name")) for lbl in pr_labels):
            logger.info("PR paused via label")
            return "paused"
        add_repository_task(
            background_tasks, work, handle_pull_request, payload, app_auth, bot_name
        )
        return "processing"

    if event == "issue_comment" and action == "created":
        comment_body = payload.get("comment", {}).get("body", "")
        comment_user = payload.get("comment", {}).get("user", {}).get("login", "")
        comment_user_type = payload.get("comment", {}).get("user", {}).get("type", "")
        # A coding agent's bot may cite a decision on a required-decision
        # finding by its finding id. Kory Source's own comments are ignored.
        citing = comment_user != f"{bot_name}[bot]" and _cites_decision(payload)
        if (comment_user_type == "Bot" or comment_user == f"{bot_name}[bot]") and not citing:
            logger.debug("Ignoring comment from bot (%s)", comment_user)
            return "ignored"
        names = mention_names(bot_name, await app_auth.get_bot_identity())
        if "pull_request" in payload.get("issue", {}) and has_mention(comment_body, names):
            cmd_word = command_after_mention(comment_body, names)
            if cmd_word in _PAUSE_KEYWORDS | _RESUME_KEYWORDS:
                add_repository_task(
                    background_tasks,
                    work,
                    handle_pause_resume,
                    payload,
                    app_auth,
                    bot_name,
                    cmd_word,
                )
                return "processing"
            add_repository_task(background_tasks, work, handle_comment, payload, app_auth, bot_name)
            return "processing"

    if event == "pull_request_review_comment" and action == "created":
        rc_body = payload.get("comment", {}).get("body", "")
        rc_user = payload.get("comment", {}).get("user", {}).get("login", "")
        rc_user_type = payload.get("comment", {}).get("user", {}).get("type", "")
        # A coding agent's bot may cite a decision on a required-decision
        # finding. Kory Source's own comments are always ignored.
        citing = rc_user != f"{bot_name}[bot]" and _cites_decision(payload)
        if (rc_user_type == "Bot" or rc_user == f"{bot_name}[bot]") and not citing:
            logger.debug("Ignoring review comment from bot (%s)", rc_user)
            return "ignored"
        names = mention_names(bot_name, await app_auth.get_bot_identity())
        if has_mention(rc_body, names):
            add_repository_task(
                background_tasks, work, handle_thread_reject, payload, app_auth, bot_name
            )
            return "processing"

    if event == "installation" and action == "created":
        background_tasks.add_task(handle_installation, payload, app_auth, bot_name)
        return "processing"
    if event == "installation" and action == "deleted":
        background_tasks.add_task(handle_installation_deleted, payload, app_auth, bot_name)
        return "processing"
    if event == "installation_repositories" and action == "added":
        background_tasks.add_task(handle_repos_added, payload, app_auth, bot_name)
        return "processing"
    if event == "installation_repositories" and action == "removed":
        background_tasks.add_task(handle_repos_removed, payload, app_auth, bot_name)
        return "processing"

    if event == "push":
        ref = payload.get("ref", "")
        default_branch = payload.get("repository", {}).get("default_branch", "main")
        if ref == f"refs/heads/{default_branch}":
            sender = payload.get("sender", {}).get("login", "")
            if author_is_filtered(sender, cfg.filter.allowed_authors, cfg.filter.blocked_authors):
                logger.info("push to %s skipped — author %s filtered", ref, sender)
                return "ignored"
            add_repository_task(
                background_tasks, work, handle_push_index, payload, app_auth, bot_name
            )
            return "processing"

    return "ignored"


async def handle_pull_request(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle a pull_request event by running a full review."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    pr_url = ""
    repo_full = ""
    try:
        pr = payload["pull_request"]
        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = pr["number"]
        pr_url = f"https://github.com/{owner}/{repo}/pull/{number}"
        repo_full = f"{owner}/{repo}"

        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )
        is_private = bool(payload["repository"].get("private", False))

        # Record the authoring contribution before review so it lands even if
        # the review itself fails. Idempotent on every synchronize re-fire.
        _record_pr_contribution(payload, "pr_opened")

        await run_pr_review(
            provider,
            owner,
            repo,
            number,
            pr_url,
            is_private,
            bot_name,
            pr_title=pr.get("title", ""),
        )
    except Exception as exc:
        logger.exception("Error handling pull_request event")
        if pr_url:
            from mira.outbound_webhooks import REVIEW_FAILED, dispatch_event

            check_webhook_work()
            await dispatch_event(
                REVIEW_FAILED,
                {"repo": repo_full, "pr_url": pr_url, "error": str(exc)},
            )


async def handle_comment(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle an issue_comment event mentioning the bot."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    try:
        # A comment that cites a decision on a finding id is a citation, never
        # a question or a command.
        if await _handle_required_decision(payload, app_auth, bot_name):
            return
        comment_body: str = payload["comment"]["body"]
        comment_user: str = payload["comment"]["user"]["login"]
        names = mention_names(bot_name, await app_auth.get_bot_identity())
        question = strip_mentions(comment_body, names)

        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = payload["issue"]["number"]
        pr_url = f"https://github.com/{owner}/{repo}/pull/{number}"

        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )
        from mira.auto_review.config import flag_on
        from mira.auto_review.requests import RequestError, request_review

        if flag_on() and question.strip().lower() in {"review", "re-review"}:
            if not await is_command_allowed(
                load_config(),
                "review",
                comment_user,
                provider=provider,
                owner=owner,
                repo=repo,
                user_id=payload["comment"]["user"].get("id"),
            ):
                return
            check_webhook_work()
            comment_id = int(payload["comment"]["id"])
            try:
                await request_review(
                    f"{owner}/{repo}",
                    number,
                    delivery=f"github:{comment_id}",
                    installation_id=installation_id,
                )
            except RequestError as exc:
                info = await provider.get_pr_info(pr_url)
                check_webhook_work()
                await provider.post_comment(info, f"@{comment_user} {exc}")
            else:
                check_webhook_work()
                await cast(GitHubProvider, provider).acknowledge_review(
                    owner, repo, number, comment_id
                )
            return
        await run_pr_command(
            provider,
            owner,
            repo,
            number,
            pr_url,
            question,
            comment_user,
            bot_name,
            pr_title=payload["issue"].get("title", ""),
            user_id=payload["comment"]["user"].get("id"),
        )
    except Exception:
        logger.exception("Error handling comment event")


def _cites_decision(payload: dict[str, Any]) -> bool:
    """A thread reply, or a pull request comment naming a finding id, that names a decision."""
    from mira.registry.required_decisions import finding_key_in, parse_citation

    comment = payload.get("comment", {}) or {}
    body = comment.get("body", "") or ""
    if parse_citation(body) is None:
        return False
    return bool(comment.get("in_reply_to_id")) or bool(finding_key_in(body))


async def _handle_required_decision(
    payload: dict[str, Any], app_auth: GitHubAppAuth, bot_name: str
) -> bool:
    """Judge a citation on a required-decision finding. False when it is not one.

    A reply on the finding's inline comment, or a pull request comment that
    names its finding id (a finding in the review body, or a review-API job's).
    """
    from mira.registry.required_decisions import (
        disposition_store,
        finding_key_in,
        handle_pr_comment,
        handle_thread_reply,
    )

    comment = payload.get("comment", {}) or {}
    reply_to = int(comment.get("in_reply_to_id") or 0)
    body = comment.get("body", "") or ""
    store = disposition_store()
    if store is None:
        return False
    owner = payload["repository"]["owner"]["login"]
    repo = payload["repository"]["name"]
    number = (payload.get("pull_request") or payload.get("issue") or {}).get("number")
    if not number:
        return False
    if reply_to:
        if store.disposition_by_comment(owner, repo, number, reply_to) is None:
            return False
    else:
        key = finding_key_in(body)
        if not key or not store.dispositions_by_key(owner, repo, number, key):
            return False
    installation_id: int = payload.get("installation", {}).get("id", 0)
    provider = create_provider("github", partial(app_auth.get_installation_token, installation_id))
    pr_info = PRInfo(
        title="",
        description="",
        base_branch="",
        head_branch="",
        url=f"https://github.com/{owner}/{repo}/pull/{number}",
        number=number,
        owner=owner,
        repo=repo,
    )
    names = mention_names(bot_name, await app_auth.get_bot_identity())
    text = strip_mentions(body, names)
    if reply_to:
        return await handle_thread_reply(store, provider, pr_info, reply_to, text)
    return await handle_pr_comment(store, provider, pr_info, text)


async def handle_thread_reject(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle a pull_request_review_comment that rejects a review thread."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    try:
        # A reply on a required-decision finding is a citation, never a reject:
        # only an accepted decision clears that Blocker.
        if await _handle_required_decision(payload, app_auth, bot_name):
            return
        comment_body: str = payload["comment"]["body"]
        comment_node_id: str = payload["comment"]["node_id"]

        # The first word after the mention (either the configured name or the
        # bot's real login), e.g. "@mira reject" → "reject".
        names = mention_names(bot_name, await app_auth.get_bot_identity())
        command = command_after_mention(comment_body, names)

        # No explicit reject/dismiss keyword → fall through to the
        # free-form LLM reply path. The bot reads the human's message,
        # classifies intent, and either acknowledges + resolves (if the
        # human refuted) or just replies (questions, agreements).
        if command not in _REJECT_KEYWORDS:
            await _handle_thread_freeform_reply(payload, app_auth, bot_name)
            return

        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = payload["pull_request"]["number"]

        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )

        actor = payload["comment"]["user"]["login"]
        if not await is_command_allowed(
            load_config(),
            "reject",
            actor,
            provider=provider,
            owner=owner,
            repo=repo,
            user_id=payload["comment"]["user"].get("id"),
        ):
            return

        # Capture the human reply for the activity conversation timeline.
        _record_human_reply(
            owner,
            repo,
            number,
            f"https://github.com/{owner}/{repo}/pull/{number}",
            payload["comment"],
        )

        from mira.models import PRInfo as _PRInfo

        _pr_info_for_lookup = _PRInfo(
            title="",
            description="",
            base_branch="",
            head_branch="",
            url=f"https://github.com/{owner}/{repo}/pull/{number}",
            number=number,
            owner=owner,
            repo=repo,
        )
        thread_id = await provider.get_thread_id_for_comment(
            comment_node_id,
            _pr_info_for_lookup,
        )
        if not thread_id:
            logger.info(
                "Thread not found or already resolved for comment %s on PR %s/%s#%d",
                comment_node_id,
                owner,
                repo,
                number,
            )
            return

        from mira.models import PRInfo

        pr_info = PRInfo(
            title="",
            description="",
            base_branch="",
            head_branch="",
            url=f"https://github.com/{owner}/{repo}/pull/{number}",
            number=number,
            owner=owner,
            repo=repo,
        )
        try:
            check_webhook_work()
            resolved = await provider.resolve_threads(pr_info, [thread_id])
        except Exception as resolve_err:
            logger.warning(
                "Failed to resolve thread %s on PR %s/%s#%d: %s",
                thread_id,
                owner,
                repo,
                number,
                resolve_err,
            )
            try:
                check_webhook_work()
                await provider.post_comment(
                    pr_info,
                    "Sorry, I couldn't dismiss this suggestion. "
                    "Please try again or resolve the thread manually.",
                )
            except Exception:
                logger.warning(
                    "Failed to post reject failure reply on PR %s/%s#%d", owner, repo, number
                )
            return

        logger.info(
            "Reject command '%s': resolved %d thread(s) on PR %s/%s#%d",
            command,
            resolved,
            owner,
            repo,
            number,
        )

        # Record feedback for learning
        try:
            store = _open_store(owner, repo)
            try:
                store.record_feedback(
                    pr_number=number,
                    pr_url=f"https://github.com/{owner}/{repo}/pull/{number}",
                    comment_path=payload["comment"].get("path", ""),
                    comment_line=payload["comment"].get("original_line", 0)
                    or payload["comment"].get("line", 0),
                    comment_category="",
                    comment_severity="",
                    comment_title="",
                    signal="rejected",
                    actor=payload["comment"]["user"]["login"],
                )
            finally:
                store.close()
        except Exception as fb_err:
            logger.debug("Failed to record feedback: %s", fb_err)

    except Exception:
        logger.exception("Error handling thread reject event")


async def handle_pr_merged(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Learn from a merged PR by extracting accept/reject + human-review signals."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    pr_url = ""
    try:
        pr = payload.get("pull_request", {})
        if not pr.get("merged"):
            return

        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = pr["number"]
        pr_url = f"https://github.com/{owner}/{repo}/pull/{number}"

        # Record the merge contribution (idempotent on prm:<number>).
        _record_pr_contribution(payload, "pr_merged")

        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )

        from mira.models import PRInfo

        pr_info = PRInfo(
            title=pr.get("title", ""),
            description=pr.get("body") or "",
            base_branch=pr["base"]["ref"],
            head_branch=pr["head"]["ref"],
            url=pr_url,
            number=number,
            owner=owner,
            repo=repo,
            head_sha=pr["head"].get("sha") or "",
            author=(pr.get("user") or {}).get("login", ""),
        )
        merged_by = (pr.get("merged_by") or {}).get("login", "")
        await run_pr_merged_learning(provider, pr_info, bot_name, merged_by)
    except Exception:
        logger.exception("Error handling pr_merged event on %s", pr_url)


async def handle_pause_resume(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
    command: str,
) -> None:
    """Handle a pause or resume command from an issue comment."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    try:
        owner = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        number = payload["issue"]["number"]

        from mira.models import PRInfo

        pr_info = PRInfo(
            title="",
            description="",
            base_branch="",
            head_branch="",
            url=f"https://github.com/{owner}/{repo}/pull/{number}",
            number=number,
            owner=owner,
            repo=repo,
        )

        provider = create_provider(
            "github", partial(app_auth.get_installation_token, installation_id)
        )

        actor = payload.get("comment", {}).get("user", {})
        if not await is_command_allowed(
            load_config(),
            command,
            actor.get("login", ""),
            provider=provider,
            owner=owner,
            repo=repo,
            user_id=actor.get("id"),
        ):
            return

        if command in _PAUSE_KEYWORDS:
            check_webhook_work()
            await provider.add_label(pr_info, PAUSE_LABEL)
            check_webhook_work()
            await provider.post_comment(
                pr_info,
                f"Automatic reviews paused. You can still request a manual review "
                f"by commenting `@{bot_name} review`.",
            )
            logger.info("Paused automatic reviews on PR %s/%s#%d", owner, repo, number)
        elif command in _RESUME_KEYWORDS:
            await clear_pause_labels(provider, pr_info)
            check_webhook_work()
            await provider.post_comment(
                pr_info,
                "Automatic reviews resumed.",
            )
            logger.info("Resumed automatic reviews on PR %s/%s#%d", owner, repo, number)

    except Exception:
        logger.exception("Error handling pause/resume event")


async def _count_files_for_repos(
    app_auth: GitHubAppAuth,
    installation_id: int,
    repos: list[dict],
) -> None:
    """Count indexable files per repo via GitHub API and cache to DB."""
    try:
        token = await app_auth.get_installation_token(installation_id)
    except Exception as exc:
        logger.warning(
            "Cannot count files for installation %s — token fetch failed (%s). "
            "This usually means MIRA_GITHUB_APP_ID/MIRA_GITHUB_PRIVATE_KEY don't "
            "match the installed App, or the installation has been revoked.",
            installation_id,
            exc,
        )
        return

    app_db = _get_app_db()
    exclude_patterns = load_config().filter.exclude_patterns
    fetcher = make_fetcher("github", token)
    for repo_info in repos:
        full_name = repo_info.get("full_name", "")
        if "/" not in full_name:
            continue
        owner, repo = full_name.split("/", 1)
        try:
            # Resolve the repo's actual default branch — hardcoding "main"
            # 404s on repos whose default is "master" (or anything else).
            branch = await fetcher.default_branch(owner, repo)
            tree_paths = await fetcher.repo_tree(owner, repo, branch)
            indexable = [p for p in tree_paths if _should_index(p, exclude_patterns)]
            app_db.set_repo_file_count(owner, repo, len(indexable))
            logger.info("Counted %d indexable files in %s", len(indexable), full_name)
        except Exception as exc:
            logger.warning("Failed to count files for %s: %s", full_name, exc)


def _queue_initial_index(only: set[tuple[str, str, str]] | None = None) -> None:
    """Start a background first index for repos that still need one.

    Every connected repository indexes on its own; nobody has to click Index.
    ``only`` limits the run to ``(platform, owner, repo)`` keys; ``None``
    covers every pending repo. Repos already indexing, ready, or opted out
    with ``index_mode='none'`` are skipped by the job itself.
    """
    import asyncio

    from mira.dashboard.api import _run_initial_indexing

    task = asyncio.create_task(_run_initial_indexing("full", only=only, queued_at=time.time()))
    _INDEX_TASKS.add(task)
    task.add_done_callback(_INDEX_TASKS.discard)


# Strong references so fire-and-forget index runs aren't garbage collected.
_INDEX_TASKS: set[Any] = set()


async def handle_installation(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle installation.created — register all repos and start indexing them."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    repos = payload.get("repositories", [])

    if not repos:
        try:
            repos_from_api = await app_auth.list_installation_repos(installation_id)
            repos = [
                {"full_name": r.get("full_name", ""), "private": r.get("private", False)}
                for r in repos_from_api
            ]
        except Exception as exc:
            logger.warning("Failed to list repos via API: %s", exc)

    logger.info("handle_installation: registering %d repos", len(repos))

    try:
        app_db = _get_app_db()
        registered: set[tuple[str, str, str]] = set()
        for repo_info in repos:
            full_name = repo_info.get("full_name", "")
            if "/" not in full_name:
                continue
            owner, repo = full_name.split("/", 1)
            app_db.register_repo(owner, repo, installation_id)
            if "private" in repo_info:
                app_db.set_repo_visibility(owner, repo, bool(repo_info["private"]))
            registered.add(("github", owner, repo))
            logger.info("Registered repo %s (queued for indexing)", full_name)

        # Count files in background — no LLM, just GitHub API
        import asyncio

        asyncio.create_task(_count_files_for_repos(app_auth, installation_id, repos))
        _schedule_contributor_backfill(app_auth, installation_id, repos)
        _queue_initial_index(registered)

        # Notify connected clients
        from mira.dashboard.events import bus

        bus.emit(
            "install_created",
            {
                "installation_id": installation_id,
                "repos": [r.get("full_name", "") for r in repos],
            },
        )

    except Exception:
        logger.exception("Error registering repos from installation")


async def handle_installation_deleted(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle installation.deleted — queue pending uninstall (keep data until user decides)."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    account = payload.get("installation", {}).get("account", {})
    owner = str(account.get("login", "unknown"))
    logger.info(
        "handle_installation_deleted: queuing uninstall for installation %d (%s)",
        installation_id,
        owner,
    )

    try:
        app_db = _get_app_db()
        app_db.add_pending_uninstall(installation_id, owner)

        from mira.dashboard.events import bus

        bus.emit("uninstall_pending", {"installation_id": installation_id, "owner": owner})
    except Exception:
        logger.exception("Error handling installation.deleted")


async def handle_repos_removed(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle installation_repositories.removed — remove specific repos."""
    repos = payload.get("repositories_removed", [])
    logger.info("handle_repos_removed: removing %d repos", len(repos))

    try:
        app_db = _get_app_db()
        for repo_info in repos:
            full_name = repo_info.get("full_name", "")
            if "/" not in full_name:
                continue
            owner, repo = full_name.split("/", 1)
            app_db.delete_repo(owner, repo)
            logger.info("Removed repo %s", full_name)
    except Exception:
        logger.exception("Error handling repos_removed")


async def handle_repos_added(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle installation_repositories.added — register newly added repos and index them."""
    installation_id: int = payload.get("installation", {}).get("id", 0)
    repos = payload.get("repositories_added", [])

    logger.info("handle_repos_added: registering %d repos", len(repos))

    try:
        app_db = _get_app_db()
        registered: set[tuple[str, str, str]] = set()
        for repo_info in repos:
            full_name = repo_info.get("full_name", "")
            if "/" not in full_name:
                continue
            owner, repo = full_name.split("/", 1)
            app_db.register_repo(owner, repo, installation_id)
            if "private" in repo_info:
                app_db.set_repo_visibility(owner, repo, bool(repo_info["private"]))
            registered.add(("github", owner, repo))
            logger.info("Registered repo %s (queued for indexing)", full_name)

        import asyncio

        asyncio.create_task(_count_files_for_repos(app_auth, installation_id, repos))
        _schedule_contributor_backfill(app_auth, installation_id, repos)
        _queue_initial_index(registered)

        from mira.dashboard.events import bus

        bus.emit(
            "repos_added",
            {
                "installation_id": installation_id,
                "repos": [r.get("full_name", "") for r in repos],
            },
        )
    except Exception:
        logger.exception("Error registering repos_added")


async def handle_push_index(
    payload: dict[str, Any],
    app_auth: GitHubAppAuth,
    bot_name: str,
) -> None:
    """Handle push to default branch — incremental index of changed files.

    If the push touches more than _INCREMENTAL_FILE_CAP files (e.g. a large
    rebase), queues a full re-index instead of inline incremental updates.
    """
    installation_id: int = payload.get("installation", {}).get("id", 0)

    try:
        token = await app_auth.get_installation_token(installation_id)

        owner = payload["repository"]["owner"]["login"]
        repo_name = payload["repository"]["name"]
        default_branch = payload.get("repository", {}).get("default_branch", "main")

        # Record commit contributions first — independent of index status, so
        # contributor analytics covers repos that aren't indexed for review.
        _record_push_commits(payload)

        # Check repo status — only re-index repos that are already indexed
        app_db = _get_app_db()
        repo_record = app_db.get_repo(owner, repo_name)
        if not repo_record or repo_record.status not in ("ready", "indexing"):
            logger.debug(
                "Push to %s/%s skipped — repo status is %s",
                owner,
                repo_name,
                repo_record.status if repo_record else "not registered",
            )
            return

        # Extract changed and removed paths from commits
        changed_paths: set[str] = set()
        removed_paths: set[str] = set()
        for commit in payload.get("commits", []):
            changed_paths.update(commit.get("added", []))
            changed_paths.update(commit.get("modified", []))
            removed_paths.update(commit.get("removed", []))

        # Files that were removed shouldn't be re-indexed
        changed_paths -= removed_paths

        if not changed_paths and not removed_paths:
            logger.debug("Push to %s/%s had no file changes", owner, repo_name)
            return

        await run_incremental_index(
            owner,
            repo_name,
            make_fetcher("github", token),
            list(changed_paths),
            list(removed_paths),
            default_branch,
        )
    except Exception:
        logger.exception("Error handling push indexing")


def _index_is_populated(owner: str, repo: str) -> bool:
    """Check whether a repo has a non-empty index."""
    index_dir = os.environ.get("MIRA_INDEX_DIR", "/data/indexes")
    db_path = os.path.join(index_dir, owner, f"{repo}.db")
    if not os.path.isfile(db_path):
        return False
    # DB file exists but might be empty (created then interrupted)
    try:
        store = IndexStore(db_path)
        has_files = len(store.all_paths()) > 0
        store.close()
        return has_files
    except Exception:
        return False


def _reconcile_repo_statuses() -> None:
    """Heal any 'indexing' rows left over from a crashed/restarted indexing job.

    If the actual IndexStore has files for a repo whose row says 'indexing',
    promote the row to 'ready' with the real file count. If the store is
    empty, demote to 'pending' so the startup pass indexes it again.
    """
    app_db = _get_app_db()
    for r in app_db.list_repos():
        if r.status != "indexing":
            continue
        try:
            store = IndexStore.open(r.owner, r.repo, platform=r.platform)
            count = len(store.all_paths())
            store.close()
        except Exception:
            count = 0
        if count > 0:
            app_db.set_repo_status(
                r.owner, r.repo, "ready", files_indexed=count, platform=r.platform
            )
            logger.info("Reconciled %s/%s: indexing → ready (%d files)", r.owner, r.repo, count)
        else:
            app_db.set_repo_status(r.owner, r.repo, "pending", platform=r.platform)
            logger.info("Reconciled %s/%s: indexing → pending (no files)", r.owner, r.repo)


async def backfill_missing_indexes(
    app_auth: GitHubAppAuth,
) -> None:
    """Register all repos from GitHub App installations, then index pending ones.

    Called at server startup. After healing crashed ``indexing`` rows and
    registering every installation repo, queues one first index for every
    repo still ``pending``. Ready and indexing repos are left alone.
    """
    try:
        # Reconcile any stale 'indexing' rows left over from a previous run
        # that crashed or was restarted mid-flight.
        _reconcile_repo_statuses()

        installations = await app_auth.list_installations()
        logger.info("Startup: found %d installation(s)", len(installations))

        app_db = _get_app_db()
        registered = 0

        for inst in installations:
            raw_id = inst.get("id", 0)
            installation_id = int(raw_id) if isinstance(raw_id, (int, str)) else 0
            if not installation_id:
                continue

            try:
                repos = await app_auth.list_installation_repos(installation_id)
            except Exception as exc:
                logger.warning("Failed to list repos for installation %d: %s", installation_id, exc)
                continue

            for repo_info in repos:
                full_name = str(repo_info.get("full_name", ""))
                if "/" not in full_name:
                    continue
                owner, repo = full_name.split("/", 1)
                app_db.register_repo(owner, repo, installation_id)
                # Refresh visibility every startup so the blast-radius privacy
                # filter has current data — backfills existing rows after upgrade.
                app_db.set_repo_visibility(owner, repo, bool(repo_info.get("private", False)))
                registered += 1

            # Count files in background
            import asyncio

            asyncio.create_task(_count_files_for_repos(app_auth, installation_id, repos))

        logger.info("Startup: registered %d repo(s)", registered)
    except Exception:
        logger.exception("Error during startup repo registration")

    # Runs even when listing installations failed: repos registered on an
    # earlier start still need their first index.
    try:
        _queue_initial_index()
    except Exception:
        logger.exception("Error queuing startup indexing")
