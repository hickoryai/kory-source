"""Dashboard core routes"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import UTC, datetime

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from mira.auto_review.store import AutoReviewStore, ReviewPRKey
from mira.core.repository_control import RepositoryKey
from mira.dashboard import api as _api
from mira.dashboard.api import (
    ActivityEventModel,
    ActivityQueuePRModel,
    ActivityResponse,
    ActivityReviewSummaryModel,
    CostEstimate,
    IndexStatusModel,
    OrgStatsModel,
    ReviewQueueStatsModel,
    ReviewStatsModel,
    TimeSeriesPoint,
    _open_relationships,
    _period_to_since,
    logger,
    router,
)
from mira.index.store import IndexStore


def _product_menu_url() -> str:
    """Address of the other product in the sidebar product menu, from the
    deployment's ``MIRA_PRODUCT_MENU_URL``. Empty (menu hidden) when unset or
    not an absolute http(s) address, so the public build has no dead control."""
    value = os.environ.get("MIRA_PRODUCT_MENU_URL", "").strip()
    return value if value.lower().startswith(("http://", "https://")) else ""


@router.get("/api/version")
def get_version() -> dict[str, str]:
    """Return the running Mira version and the bot's @mention handle. The
    dashboard renders the version next to the logo, and uses bot_name so help
    text shows the real handle instead of a hardcoded placeholder. bot_name is
    persisted by `mira serve` (env override, else the App's auto-detected slug);
    falls back to "miracodeai" before the server has recorded it."""
    from mira import __version__

    return {
        "version": __version__,
        "bot_name": _api._app_db.get_setting("bot_name") or "miracodeai",
        "product_menu_url": _product_menu_url(),
    }


@router.get("/api/indexing/status", response_model=list[IndexStatusModel])
def get_indexing_status() -> list[IndexStatusModel]:
    """Get current indexing status for all repos."""
    from mira.index.status import tracker

    disabled = _api._app_db.disabled_repository_keys()
    return [
        IndexStatusModel(
            repo=j.repo,
            platform=j.platform,
            status=j.status,
            files_total=j.files_total,
            files_done=j.files_done,
            started_at=j.started_at,
            finished_at=j.finished_at,
            error=j.error,
        )
        for j in tracker.get_all()
        if RepositoryKey(j.platform, *j.repo.rsplit("/", 1)) not in disabled
    ]


@router.get("/api/indexing/estimate", response_model=CostEstimate)
async def estimate_cost() -> CostEstimate:
    """Estimate the cost of indexing all pending repos with the current model."""
    from mira.config import DEFAULT_LLM_MODEL, load_config
    from mira.dashboard.models_config import (
        estimate_indexing_cost,
        get_indexing_model,
    )

    config = load_config()
    model = get_indexing_model(config.llm, _api._app_db.get_setting("indexing_model"))
    if model == DEFAULT_LLM_MODEL and config.llm.provider == "openai":
        from mira.exceptions import LLMError
        from mira.llm.stable_model import resolve_model

        try:
            model = (await resolve_model(config.llm, model)).id
        except LLMError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    # Sum file counts across all pending repos
    total_files = sum(
        r.file_count_estimate for r in _api._app_db.list_visible_repos() if r.status == "pending"
    )

    est = estimate_indexing_cost(total_files, model)
    return CostEstimate(
        estimated_usd=est["estimated_usd"],
        input_tokens=est["input_tokens"],
        output_tokens=est["output_tokens"],
        model=model,
        file_count=total_files,
    )


@router.get("/api/events")
async def events_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream for real-time dashboard updates."""
    from mira.dashboard.events import Event, bus, format_sse

    async def generate():
        q = await bus.subscribe()
        try:
            # Send a heartbeat immediately
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15.0)
                    if "repos" in event.data and event.type in {"install_created", "repos_added"}:
                        disabled = _api._app_db.disabled_repository_keys()
                        repos = [
                            slug
                            for slug in event.data["repos"]
                            if "/" in slug
                            and RepositoryKey("github", *slug.rsplit("/", 1)) not in disabled
                        ]
                        event = Event(event.type, {**event.data, "repos": repos})
                    yield format_sse(event)
                except TimeoutError:
                    # Heartbeat to keep connection alive
                    yield ": heartbeat\n\n"
        finally:
            await bus.unsubscribe(q)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/activity", response_model=ActivityResponse)
def list_activity(
    limit: int = 200, repo: str = "", q: str = "", platform: str = ""
) -> ActivityResponse:
    """Org-wide feed of completed reviews and currently queued or running PRs.

    Flattens per-repo review_events into a single list sorted by created_at
    (newest first), attaching owner/repo to each. Supports an optional repo
    filter ("owner/repo") and a case-insensitive search `q` matched across the
    PR title, PR number, repo slug, and categories (multi-word queries AND).
    """
    terms = q.lower().split()
    queue = AutoReviewStore(_api._app_db)
    disabled = _api._app_db.disabled_repository_keys()
    repos = {(r.platform, r.owner, r.repo) for r in _api._app_db.list_repos()}
    repos.update(queue.posted_repositories())
    active = [
        (key, title)
        for key, title, _state in queue.active_rounds()
        if RepositoryKey(*key[:3]) not in disabled
    ]
    repos = {entry for entry in repos if RepositoryKey(*entry) not in disabled}
    visible_repos = repos | {key[:3] for key, _title in active}
    repo_slugs = sorted({f"{owner}/{name}" for _platform, owner, name in visible_repos})

    def matches_repo(entry_platform: str, owner: str, name: str) -> bool:
        return (not repo or f"{owner}/{name}" == repo) and (
            not platform or platform == entry_platform
        )

    def matches_search(title: str, number: int, slug: str, categories: str = "") -> bool:
        haystack = f"{title} #{number} {slug} {categories}".lower()
        return all(term in haystack for term in terms)

    events: list[ActivityEventModel] = []
    for entry_platform, owner, name in sorted(repos):
        slug = f"{owner}/{name}"
        if not matches_repo(entry_platform, owner, name):
            continue
        try:
            store = IndexStore.open(owner, name, platform=entry_platform)
            try:
                for e in store.list_review_events(limit=500):
                    if not matches_search(e.pr_title, e.pr_number, slug, e.categories):
                        continue
                    events.append(
                        ActivityEventModel(
                            id=e.id,
                            pr_number=e.pr_number,
                            pr_title=e.pr_title,
                            pr_url=e.pr_url,
                            comments_posted=e.comments_posted,
                            blockers=e.blockers,
                            warnings=e.warnings,
                            suggestions=e.suggestions,
                            files_reviewed=e.files_reviewed,
                            lines_changed=e.lines_changed,
                            tokens_used=e.tokens_used,
                            duration_ms=e.duration_ms,
                            categories=e.categories,
                            created_at=e.created_at,
                            owner=owner,
                            repo=name,
                            platform=entry_platform,
                            author_username=e.author,
                            author_avatar_url=e.author_avatar_url,
                        )
                    )
            finally:
                store.close()
        except Exception:
            logger.warning("Failed to read activity for %s", slug, exc_info=True)

    events.sort(key=lambda ev: ev.created_at, reverse=True)
    latest_matching: dict[ReviewPRKey, ActivityEventModel] = {}
    for event in events:
        latest_matching.setdefault(
            (event.platform, event.owner, event.repo, event.pr_number), event
        )
    events = events[:limit]
    completed_keys = {(e.platform, e.owner, e.repo, e.pr_number) for e in events}
    active_titles: dict[ReviewPRKey, str] = {}
    for key, title in active:
        p, o, r, n = key
        if matches_repo(p, o, r) and (
            key in latest_matching or matches_search(title, n, f"{o}/{r}")
        ):
            active_titles.setdefault(key, title)

    summaries = queue.queue_activity(sorted(completed_keys | active_titles.keys()))
    queue_prs = [
        ActivityQueuePRModel(
            platform=p,
            owner=o,
            repo=r,
            pr_number=n,
            pr_title=active_titles.get((p, o, r, n), ""),
            status=summary.status,
            last_queued_at=summary.last_queued_at,
            wait_rounds=summary.wait_rounds,
            avg_wait_ms=summary.avg_wait_ms,
            pr_url=summary.pr_url,
            author_username=summary.author,
            author_avatar_url=summary.author_avatar_url,
            # Keep identity for a live PR outside the capped event feed.
            latest_review=latest_matching.get((p, o, r, n))
            if (p, o, r, n) not in completed_keys
            else None,
        )
        for (p, o, r, n), summary in summaries.items()
        if summary.status != "Completed" or (p, o, r, n) in completed_keys
    ]
    visible_keys = completed_keys | {
        (pr.platform, pr.owner, pr.repo, pr.pr_number) for pr in queue_prs
    }
    keys_by_repo: dict[tuple[str, str, str], list[int]] = {}
    for p, o, r, n in sorted(visible_keys):
        keys_by_repo.setdefault((p, o, r), []).append(n)

    review_summaries: list[ActivityReviewSummaryModel] = []
    for (p, o, r), numbers in keys_by_repo.items():
        try:
            store = IndexStore.open(o, r, platform=p, create=False)
            if store is None:
                continue
            try:
                for offset in range(0, len(numbers), 200):
                    for stats in store.review_round_stats(numbers[offset : offset + 200]):
                        review_summaries.append(
                            ActivityReviewSummaryModel(
                                platform=p,
                                owner=o,
                                repo=r,
                                pr_number=stats.pr_number,
                                review_count=stats.count,
                                avg_review_ms=stats.duration_ms / stats.count,
                                last_reviewed_at=stats.last_reviewed_at,
                                comments=stats.comments,
                                blockers=stats.blockers,
                                warnings=stats.warnings,
                                suggestions=stats.suggestions,
                                categories=sorted(stats.categories),
                            )
                        )
            finally:
                store.close()
        except Exception:
            logger.warning("Failed to aggregate review rounds for %s/%s", o, r, exc_info=True)

    return ActivityResponse(
        events=events, repos=repo_slugs, queue_prs=queue_prs, review_summaries=review_summaries
    )


@router.get("/api/stats/review-queue", response_model=ReviewQueueStatsModel)
def get_review_queue_stats() -> ReviewQueueStatsModel:
    queue = AutoReviewStore(_api._app_db)
    disabled = _api._app_db.disabled_repository_keys()
    waiting = set()
    running = set()
    for key, _title, state in queue.active_rounds():
        if RepositoryKey(*key[:3]) not in disabled:
            (running if state == "running" else waiting).add(key)

    count = 0
    total = 0.0
    now = time.time()
    for platform, owner, repo, rounds, seconds in queue.recent_wait_totals(now - 86400, now):
        if RepositoryKey(platform, owner, repo) not in disabled:
            count += rounds
            total += seconds

    return ReviewQueueStatsModel(
        awaiting=len(waiting - running),
        in_flight=len(running),
        avg_wait_ms_24h=total * 1000 / count if count else None,
    )


@router.get("/api/stats", response_model=OrgStatsModel)
def get_org_stats(period: str = "") -> OrgStatsModel:
    """Aggregate stats across all repos, optionally filtered by period."""
    since = _period_to_since(period) if period else None

    repos = _api._app_db.list_visible_repos()
    total_repos = len(repos)
    total_files = 0
    agg_stats: dict = {
        "total_reviews": 0,
        "total_comments": 0,
        "total_blockers": 0,
        "total_warnings": 0,
        "total_suggestions": 0,
        "total_files_reviewed": 0,
        "total_lines_changed": 0,
        "total_tokens": 0,
        "avg_duration_ms": 0,
        "categories": {},
        "avg_comments_per_pr": 0.0,
    }
    duration_sum = 0
    review_count = 0

    for repo_record in repos:
        try:
            store = IndexStore.open(
                repo_record.owner, repo_record.repo, platform=repo_record.platform
            )
            total_files += len(store.all_paths())
            stats = store.get_review_stats(since=since)
            agg_stats["total_reviews"] += stats["total_reviews"]
            agg_stats["total_comments"] += stats["total_comments"]
            agg_stats["total_blockers"] += stats["total_blockers"]
            agg_stats["total_warnings"] += stats["total_warnings"]
            agg_stats["total_suggestions"] += stats["total_suggestions"]
            agg_stats["total_files_reviewed"] += stats["total_files_reviewed"]
            agg_stats["total_lines_changed"] += stats["total_lines_changed"]
            agg_stats["total_tokens"] += stats["total_tokens"]
            for cat, cnt in stats.get("categories", {}).items():
                agg_stats["categories"][cat] = agg_stats["categories"].get(cat, 0) + cnt
            if stats["total_reviews"] > 0:
                duration_sum += stats["avg_duration_ms"] * stats["total_reviews"]
                review_count += stats["total_reviews"]
            store.close()
        except Exception:
            logger.warning(
                "Failed to read stats for %s/%s", repo_record.owner, repo_record.repo, exc_info=True
            )

    agg_stats["avg_duration_ms"] = int(duration_sum / review_count) if review_count > 0 else 0
    agg_stats["avg_comments_per_pr"] = (
        round(agg_stats["total_comments"] / review_count, 1) if review_count > 0 else 0.0
    )

    # Get relationship counts
    total_edges = 0
    total_groups = 0
    try:
        with _open_relationships() as rs:
            edges = rs.resolve_edges(batch_refs=True)
            total_edges = len(edges)
            total_groups = len(rs.group_repos(rs.repos, edges=edges))
    except Exception:
        pass

    return OrgStatsModel(
        total_repos=total_repos,
        total_files=total_files,
        total_edges=total_edges,
        total_groups=total_groups,
        review_stats=ReviewStatsModel(**agg_stats),
    )


@router.get("/api/stats/timeseries", response_model=list[TimeSeriesPoint])
def get_timeseries(period: str = "day") -> list[TimeSeriesPoint]:
    """Aggregate review metrics over time. Period: day, week, month."""
    all_events: list[dict] = []

    for repo_record in _api._app_db.list_visible_repos():
        try:
            store = IndexStore.open(
                repo_record.owner, repo_record.repo, platform=repo_record.platform
            )
            for e in store.list_review_events(limit=500):
                all_events.append(
                    {
                        "created_at": e.created_at,
                        "comments": e.comments_posted,
                        "blockers": e.blockers,
                        "warnings": e.warnings,
                        "suggestions": e.suggestions,
                        "lines": e.lines_changed,
                        "tokens": e.tokens_used,
                        "categories": e.categories,
                    }
                )
            store.close()
        except Exception:
            pass

    if not all_events:
        return []

    # Bucket by period
    from collections import defaultdict

    buckets: dict[str, dict] = defaultdict(
        lambda: {
            "reviews": 0,
            "comments": 0,
            "blockers": 0,
            "warnings": 0,
            "suggestions": 0,
            "lines_changed": 0,
            "tokens_used": 0,
            "categories": {},
        }
    )

    for ev in all_events:
        dt = datetime.fromtimestamp(ev["created_at"], tz=UTC)
        if period == "month":
            key = dt.strftime("%Y-%m")
        elif period == "week":
            iso_year, iso_week, _ = dt.isocalendar()
            key = f"{iso_year}-W{iso_week:02d}"
        else:
            key = dt.strftime("%Y-%m-%d")

        b = buckets[key]
        b["reviews"] += 1
        b["comments"] += ev["comments"]
        b["blockers"] += ev["blockers"]
        b["warnings"] += ev["warnings"]
        b["suggestions"] += ev["suggestions"]
        b["lines_changed"] += ev["lines"]
        b["tokens_used"] += ev["tokens"]
        for c in (ev["categories"] or "").split(","):
            c = c.strip()
            if c:
                b["categories"][c] = b["categories"].get(c, 0) + 1

    return [TimeSeriesPoint(date=k, **v) for k, v in sorted(buckets.items())]
