"""Platform-neutral webhook handlers — shared by the GitHub and GitLab
webhook layers. Each takes a provider/auth and operates through the engine;
none is tied to a specific platform's payload shape."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from mira import decision_checks
from mira.config import load_config
from mira.core.engine import ReviewEngine
from mira.core.review_status import tracker as review_tracker
from mira.dashboard.models_config import llm_config_for
from mira.index.store import IndexStore
from mira.llm import create_llm
from mira.llm.kory import refuse_unrequested_seat
from mira.llm.prompts.review import build_conversation_prompt
from mira.llm.tool_schemas import SUBMIT_THREAD_REPLY_TOOL
from mira.llm.utils import strip_code_fences, strip_think_blocks
from mira.platforms.command_policy import is_command_allowed
from mira.platforms.mentions import strip_mentions
from mira.platforms.repository_work import check_webhook_work
from mira.review_text import any_ci_config, is_ci_config_path, strip_check_status

logger = logging.getLogger(__name__)

_REVIEW_KEYWORDS = {"review", "re-review", "review this", "review this pr"}

_REJECT_KEYWORDS = {"reject", "dismiss", "resolve", "ignore"}

_REVIEW_REST_KEYWORDS = {"review-rest", "review rest", "rest", "continue"}

_HELP_KEYWORDS = {"help", "?", "commands"}

_THREAD_REPLY_ENV = Environment(
    loader=FileSystemLoader(
        str(Path(__file__).resolve().parents[1] / "llm" / "prompts" / "templates")
    ),
    trim_blocks=True,
    lstrip_blocks=True,
)

_THREAD_REPLY_ENV.globals["when_undecided"] = decision_checks.when_undecided
_THREAD_REPLY_TEMPLATE = _THREAD_REPLY_ENV.get_template("thread_reply.jinja2")

# New pauses use this label. Older pauses used ``mira-paused``; that label
# still means paused, and resume removes it.
PAUSE_LABEL = "kory-source-paused"
LEGACY_PAUSE_LABEL = "mira-paused"
_PAUSE_LABELS = frozenset({PAUSE_LABEL, LEGACY_PAUSE_LABEL})

_PAUSE_KEYWORDS = {"pause"}

_RESUME_KEYWORDS = {"resume"}


def is_pause_label(name: str | None) -> bool:
    """True when a PR label should stop automatic review."""
    return name in _PAUSE_LABELS


async def clear_pause_labels(provider: Any, pr_info: Any) -> None:
    """Remove the current pause label and any label left by an older pause."""
    check_webhook_work()
    await provider.remove_label(pr_info, PAUSE_LABEL)
    check_webhook_work()
    await provider.remove_label(pr_info, LEGACY_PAUSE_LABEL)


def classify_command(text: str, names: list[str], *, inline: bool = False) -> str:
    """Map a comment body to the command key used by command authorization."""
    normalized = strip_mentions(text, names).lower().strip()
    first_word = normalized.split()[0] if normalized.split() else ""
    if inline:
        return "reject" if first_word in _REJECT_KEYWORDS else "ask"
    if normalized in _REVIEW_KEYWORDS:
        return "review"
    if normalized in _REVIEW_REST_KEYWORDS:
        return "review_rest"
    if normalized in _HELP_KEYWORDS:
        return "help"
    if first_word in _PAUSE_KEYWORDS:
        return "pause"
    if first_word in _RESUME_KEYWORDS:
        return "resume"
    return "ask"


def _open_store(owner: str, repo: str, platform: str = "github") -> IndexStore:
    """Open an IndexStore for the given owner/repo."""
    return IndexStore.open(owner, repo, platform=platform)


def _diff_paths(diff_text: str) -> list[str]:
    """Return the paths named by ``diff --git`` headers."""
    paths: list[str] = []
    marker = " b/"
    for line in (diff_text or "").splitlines():
        if not line.startswith("diff --git "):
            continue
        index = line.rfind(marker)
        if index == -1:
            continue
        paths.append(line[index + len(marker) :])
    return paths


def _help_message(bot_name: str) -> str:
    """Markdown help comment listing every command Kory Source understands."""
    return (
        f"### Kory Source commands\n\n"
        f"Mention `@{bot_name}` in a PR comment followed by one of these verbs:\n\n"
        f"| Command | What it does |\n"
        f"|---|---|\n"
        f"| `@{bot_name} review` | Re-run the full review on this PR. Useful after force-pushes or when you want a fresh pass. |\n"
        f"| `@{bot_name} review-rest` | Review files that were skipped on the first pass because the PR was too large. Aliases: `rest`, `continue`. |\n"
        f"| `@{bot_name} pause` | Pause Kory Source on this PR. No more reviews until you resume. Adds a `kory-source-paused` label. |\n"
        f"| `@{bot_name} resume` | Resume Kory Source on a paused PR and re-review the latest diff. |\n"
        f"| `@{bot_name} help` | Show this message. Aliases: `?`, `commands`. |\n"
        f"| `@{bot_name} <anything else>` | Ask a free-form question about the PR. Kory Source will reply inline using the PR diff as context. |\n\n"
        f"To skip a PR entirely, include `@{bot_name} ignore` in the PR body.\n"
    )


async def run_pr_review(
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    is_private: bool,
    bot_name: str,
    platform: str = "github",
    pr_title: str = "",
) -> None:
    """Platform-neutral review core: review a PR/MR and post the result.

    Shared by the GitHub and GitLab webhook handlers — everything here goes
    through the ``provider`` abstraction and the engine, so it's the same for
    every platform.
    """
    repo_full = f"{owner}/{repo}"

    # Atomically claim the slot — avoids stacking redundant runs when
    # two concurrent webhooks arrive. Returns False if already reviewing.
    if not review_tracker.try_start(repo_full, number, pr_title, pr_url):
        logger.info("Review already in progress for %s, skipping", pr_url)
        return

    config = load_config()
    from mira.dashboard.models_config import llm_config_for

    # Kory seats belong to the client that asked; a webhook
    # has none. Fail before review_pr can post a placeholder comment.
    try:
        refuse_unrequested_seat(config.llm, "webhook review")
    except Exception as exc:
        review_tracker.fail(repo_full, number, str(exc))
        raise

    llm = create_llm(llm_config_for("review", config.llm))
    indexing_llm = create_llm(llm_config_for("indexing", config.llm))
    security_llm = create_llm(llm_config_for("security", config.llm))
    engine = ReviewEngine(
        config=config,
        llm=llm,
        provider=provider,
        bot_name=bot_name,
        indexing_llm=indexing_llm,
        security_llm=security_llm,
    )

    from mira.dashboard.api import _app_db

    # Keep visibility current — the blast-radius filter relies on it to avoid
    # naming private repos in a public repo's review.
    try:
        _app_db.set_repo_visibility(owner, repo, is_private, platform=platform)
    except sqlite3.OperationalError as exc:
        logger.debug("set_repo_visibility failed (ignored): %s", exc)

    repo_record = _app_db.get_repo(owner, repo, platform=platform)
    is_indexed = bool(repo_record and repo_record.status == "ready")

    logger.info("Reviewing %s (indexed=%s)", pr_url, is_indexed)
    try:
        result = await engine.review_pr(pr_url)
        review_tracker.complete(repo_full, number)
    except Exception as exc:
        review_tracker.fail(repo_full, number, str(exc))
        raise

    # The walkthrough comment already carries the "more accurate after indexing"
    # nudge for unindexed repos, so we don't post a separate note here — that
    # would repeat on every push.

    logger.info("Review complete for %s", pr_url)

    from mira.models import Severity, build_review_stats
    from mira.outbound_webhooks import (
        REVIEW_COMPLETED,
        REVIEW_HIGH_SEVERITY,
        dispatch_event,
    )

    stats = build_review_stats(result.comments)
    event_data = {
        "repo": repo_full,
        "pr_url": pr_url,
        "number": number,
        "comments": len(result.comments),
        "key_issues": len(result.key_issues),
        "severities": {sev.name.lower(): n for sev, n in stats.items()},
    }
    check_webhook_work()
    await dispatch_event(REVIEW_COMPLETED, event_data)
    if any(sev >= Severity.WARNING for sev in stats):
        check_webhook_work()
        await dispatch_event(REVIEW_HIGH_SEVERITY, event_data)


async def run_pr_command(
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    question: str,
    actor: str,
    bot_name: str,
    platform: str = "github",
    pr_title: str = "",
    user_id: int | None = None,
) -> None:
    """Platform-neutral handler for an @-mention command on a PR/MR.

    Dispatches help / review / review-rest / free-form Q&A through the provider
    and engine. Shared by the GitHub and GitLab comment handlers.
    """
    repo_full = f"{owner}/{repo}"
    config = load_config()

    command = classify_command(question, [])
    if not await is_command_allowed(
        config,
        command,
        actor,
        provider=provider,
        owner=owner,
        repo=repo,
        user_id=user_id,
    ):
        return

    # Pause/resume/reject have dedicated handlers; never fall through to a
    # paid free-form answer if one is misrouted here.
    if command not in {"review", "review_rest", "help", "ask"}:
        logger.warning("Command %r cannot run through run_pr_command", command)
        return

    from mira.dashboard.models_config import llm_config_for

    if command != "help":
        refuse_unrequested_seat(config.llm, f"PR command {command}")

    llm = create_llm(llm_config_for("review", config.llm))
    indexing_llm = create_llm(llm_config_for("indexing", config.llm))
    security_llm = create_llm(llm_config_for("security", config.llm))

    is_review = command == "review"
    is_review_rest = command == "review_rest"
    is_help = command == "help"

    if is_help:
        pr_info_for_help = await provider.get_pr_info(pr_url)
        check_webhook_work()
        await provider.post_comment(pr_info_for_help, _help_message(bot_name))
        logger.info("Help requested on %s by @%s", pr_url, actor)
        return

    if is_review_rest:
        from mira.dashboard.api import _app_db

        progress = _app_db.get_pr_review_progress(owner, repo, number, platform=platform)
        if not progress or not progress.skipped_paths:
            pr_info_for_reply = await provider.get_pr_info(pr_url)
            check_webhook_work()
            await provider.post_comment(
                pr_info_for_reply,
                f"> @{actor}: nothing left to review — every file in this "
                "PR has already been covered. 🎉",
            )
            return
        engine = ReviewEngine(
            config=config,
            llm=llm,
            provider=provider,
            bot_name=bot_name,
            indexing_llm=indexing_llm,
            security_llm=security_llm,
        )
        engine._review_only_paths = set(progress.skipped_paths)  # type: ignore[attr-defined]
        if not review_tracker.try_start(repo_full, number, pr_title, pr_url):
            logger.info("Review already in progress for %s, skipping", pr_url)
            return
        logger.info(
            "review-rest on %s by @%s — %d file(s)", pr_url, actor, len(progress.skipped_paths)
        )
        try:
            await engine.review_pr(pr_url)
            review_tracker.complete(repo_full, number)
        except Exception as exc:
            review_tracker.fail(repo_full, number, str(exc))
            raise
    elif is_review:
        engine = ReviewEngine(
            config=config,
            llm=llm,
            provider=provider,
            bot_name=bot_name,
            indexing_llm=indexing_llm,
            security_llm=security_llm,
        )
        if not review_tracker.try_start(repo_full, number, pr_title, pr_url):
            logger.info("Review already in progress for %s, skipping", pr_url)
            return
        logger.info("Re-review triggered for %s by @%s", pr_url, actor)
        try:
            await engine.review_pr(pr_url)
            review_tracker.complete(repo_full, number)
        except Exception as exc:
            review_tracker.fail(repo_full, number, str(exc))
            raise
    else:
        pr_info = await provider.get_pr_info(pr_url)
        diff_text = await provider.get_pr_diff(pr_info)
        messages = build_conversation_prompt(
            question=question,
            diff_text=diff_text,
            pr_title=pr_info.title,
            pr_description=pr_info.description,
        )
        response = strip_check_status(
            await llm.complete(messages, json_mode=False),
            keep_file_defects=any_ci_config(_diff_paths(diff_text)),
        )
        if not response.strip():
            logger.info("Conversation reply on %s was only check status; not posting", pr_url)
            return
        check_webhook_work()
        await provider.post_comment(pr_info, f"> @{actor} asked: {question}\n\n{response}")
        logger.info("Replied to comment on %s", pr_url)


async def run_thread_reply(
    provider: Any,
    pr_info: Any,
    human_reply: str,
    comment_id: int,
    *,
    original_suggestion: str = "",
    thread_id: str | None = None,
    comment_node_id: str | None = None,
    comment_path: str = "",
    comment_line: int = 0,
    actor: str = "",
    bot_name: str = "miracodeai",
    platform: str = "github",
    user_id: int | None = None,
    failure_reply_to_id: int | None = None,
) -> None:
    """Platform-neutral free-form thread reply with intent classification.

    The LLM classifies the human's message and we respond accordingly:
    ``disagreement`` → reply + resolve the thread + record a ``rejected``
    feedback signal (same learning signal as an explicit reject); ``question``
    → answer, leave open; ``agreement`` / ``other`` → acknowledge, leave open.
    """
    config = load_config()
    if not await is_command_allowed(
        config,
        "ask",
        actor,
        provider=provider,
        owner=pr_info.owner,
        repo=pr_info.repo,
        user_id=user_id,
    ):
        return
    prompt = _THREAD_REPLY_TEMPLATE.render(
        user_reply=human_reply or "(empty)",
        original_suggestion=original_suggestion,
    )
    # Tool calling forces a schema-valid result — more reliable than parsing
    # free-form JSON. The provider's tenacity decorator retries transient fails.
    try:
        llm = create_llm(llm_config_for("indexing", config.llm))
        raw = await llm.complete_with_tools(
            messages=[{"role": "user", "content": prompt}],
            tools=[SUBMIT_THREAD_REPLY_TOOL],
            temperature=0.0,
        )
        data = json.loads(strip_think_blocks(strip_code_fences(raw))) if raw else {}
        intent = str(data.get("intent", "other")).lower()
        reply_text = strip_check_status(
            str(data.get("reply") or "").strip(),
            keep_file_defects=is_ci_config_path(comment_path),
        )
        if not reply_text:
            logger.warning("Free-form thread reply: empty reply (intent=%s)", intent)
    except Exception as exc:
        logger.warning("Free-form thread reply LLM call failed: %s", exc)
        intent, reply_text = "other", ""

    if not reply_text and failure_reply_to_id is not None:
        check_webhook_work()
    try:
        if reply_text:
            await provider.reply_to_review_comment(pr_info, comment_id, reply_text)
        elif failure_reply_to_id is not None:
            await provider.reply_to_review_comment(
                pr_info,
                failure_reply_to_id,
                "Could not generate a reply. This reply did not change the review.",
            )
    except Exception as exc:
        logger.warning("Failed to post thread reply: %s", exc)
        return
    if not reply_text:
        return

    # A free-form disagreement is an implicit ``reject``: resolving the thread
    # and recording feedback must honour the reject policy, not just ``ask``.
    if intent == "disagreement" and await is_command_allowed(
        config,
        "reject",
        actor,
        provider=provider,
        owner=pr_info.owner,
        repo=pr_info.repo,
        user_id=user_id,
    ):
        try:
            tid = thread_id
            if tid is None and comment_node_id:
                tid = await provider.get_thread_id_for_comment(comment_node_id, pr_info)
            if tid:
                check_webhook_work()
                await provider.resolve_threads(pr_info, [tid])
        except Exception as exc:
            logger.warning("Failed to resolve disagreement thread: %s", exc)
        try:
            store = _open_store(pr_info.owner, pr_info.repo, platform)
            try:
                store.record_feedback(
                    pr_number=pr_info.number,
                    pr_url=pr_info.url,
                    comment_path=comment_path,
                    comment_line=comment_line,
                    comment_category="",
                    comment_severity="",
                    comment_title="",
                    signal="rejected",
                    actor=actor,
                )
            finally:
                store.close()
        except Exception as fb_err:
            logger.debug("Failed to record disagreement feedback: %s", fb_err)

    logger.info("Thread reply (%s) on %s: %s", intent, pr_info.url, reply_text[:80])


async def run_pr_merged_learning(
    provider: Any,
    pr_info: Any,
    bot_name: str,
    merged_by: str,
    platform: str = "github",
) -> None:
    """Platform-neutral merge-time learning: record accept/reject + human-review
    signals and synthesize rules. Shared by GitHub and GitLab."""
    from mira.providers.formatting import parse_bot_comment_metadata

    owner, repo, number, pr_url = pr_info.owner, pr_info.repo, pr_info.number, pr_info.url
    store = _open_store(owner, repo, platform)
    accepted = 0
    human_recorded = 0
    deterministic_rules = 0
    llm_rules = 0
    try:
        existing = store.list_feedback(limit=2000)
        if any(
            e.signal in ("accepted", "human_review", "bot_review") and e.pr_number == number
            for e in existing
        ):
            logger.info("PR %s already processed for merge-time learning", pr_url)
            return
        rejected_locations = {
            (e.comment_path, e.comment_line)
            for e in existing
            if e.signal == "rejected" and e.pr_number == number
        }

        try:
            bot_threads = await provider.get_all_bot_threads(pr_info)
        except Exception as exc:
            logger.warning("Failed to fetch bot threads for %s: %s", pr_url, exc)
            bot_threads = []

        bot_events: list[dict] = []
        for thread in bot_threads:
            if (thread.path, thread.line) in rejected_locations:
                continue
            meta = parse_bot_comment_metadata(thread.body)
            if not meta["category"]:
                continue
            bot_events.append(
                {
                    "pr_number": number,
                    "pr_url": pr_url,
                    "comment_path": thread.path,
                    "comment_line": thread.line,
                    "comment_category": meta["category"],
                    "comment_severity": meta["severity"],
                    "comment_title": meta["title"],
                    "signal": "accepted",
                    "own_comment": True,
                    "actor": merged_by,
                    "pr_author": pr_info.author,
                }
            )

        try:
            human_comments = await provider.get_review_comments(pr_info, bot_name)
        except Exception as exc:
            logger.warning("Failed to fetch human review comments for %s: %s", pr_url, exc)
            human_comments = []

        from mira.providers.review_classification import classify_review_comment, is_own_review

        feedback_config = load_config().feedback
        human_events: list[dict] = []
        for hc in human_comments:
            body = (hc.body or "").strip()
            if not body:
                continue
            category = classify_review_comment(
                hc.author,
                body,
                account_type=hc.account_type,
                bot_login=bot_name,
                known_ai_reviewers=feedback_config.known_ai_reviewers,
            )
            if hc.own_comment:
                category = "bot_review"
            human_events.append(
                {
                    "pr_number": number,
                    "pr_url": pr_url,
                    "comment_path": hc.path,
                    "comment_line": hc.line,
                    "comment_category": category,
                    "comment_severity": "",
                    "comment_title": body[:2000],
                    "signal": category,
                    "account_type": hc.account_type,
                    "human_acted": hc.human_acted,
                    "own_comment": hc.own_comment or is_own_review(hc.author, bot_name),
                    "actor": hc.author,
                    "pr_author": pr_info.author,
                }
            )

        if bot_events:
            store.record_bulk_feedback(bot_events)
            accepted = len(bot_events)
        if human_events:
            store.record_bulk_feedback(human_events)
            human_recorded = len(human_events)

        from mira.analysis.feedback import synthesize_from_human_reviews, synthesize_rules

        deterministic_rules = synthesize_rules(store)

        if human_recorded > 0:
            try:
                config = load_config()
                from mira.dashboard.models_config import llm_config_for

                indexing_llm = create_llm(llm_config_for("indexing", config.llm))
                llm_rules = await synthesize_from_human_reviews(store, indexing_llm)
                # Apply changed weights/suppression to an existing registry
                # mirror now, rather than waiting for the hourly import job.
                from mira import registry as registry_module
                from mira.registry.learned import import_learned_rules

                if registry_module._registry is not None:
                    await asyncio.to_thread(
                        import_learned_rules,
                        registry_module._registry,
                        [(platform, owner, repo)],
                    )
            except Exception as exc:
                logger.warning("LLM rule synthesis failed for %s: %s", pr_url, exc)
    finally:
        store.close()

    logger.info(
        "PR merged %s: recorded %d accepted + %d review events; "
        "upserted %d deterministic + %d LLM rules",
        pr_url,
        accepted,
        human_recorded,
        deterministic_rules,
        llm_rules,
    )
