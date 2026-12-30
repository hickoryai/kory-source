"""Dashboard core routes"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import closing
from typing import Literal
from zoneinfo import ZoneInfo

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
from mira.dashboard.review_dates import MAX_EPOCH, Dates, bucket, dates
from mira.index.store import IndexStore, ReviewEvent
from mira.registry.jev_report import percentile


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


def _review_repos() -> set[tuple[str, str, str]]:
    db = _api._app_db
    disabled = db.disabled_repository_keys()
    repos = {(r.platform, r.owner, r.repo) for r in db.list_repos()}
    repos.update(AutoReviewStore(db).posted_repositories())
    return {key for key in repos if RepositoryKey(*key) not in disabled}


def _metrics(window: Dates, period: str, fill: bool = True):
    points: dict[str, TimeSeriesPoint] = {}
    last_sample = time.time()
    durations: dict[str, int] = {}
    review_times: dict[str, list[float]] = {}
    files = 0
    for platform, owner, repo in sorted(_review_repos()):
        with closing(IndexStore.open(owner, repo, platform=platform, strict=True)) as store:
            reviews = store.review_window(window.start, window.end)
            for slot in reviews.slots():
                last_sample = max(last_sample, slot.timestamp)
                key = bucket(window.day(slot.timestamp), period)
                point = points.setdefault(key, TimeSeriesPoint(date=key))
                point.reviews += slot.reviews
                point.comments += slot.comments
                point.blockers += slot.blockers
                point.warnings += slot.warnings
                point.suggestions += slot.suggestions
                point.lines_changed += slot.lines
                point.tokens_used += slot.tokens
                durations[key] = durations.get(key, 0) + slot.duration
                files += slot.files
            if fill:
                for timestamp, duration in reviews.durations():
                    key = bucket(window.day(timestamp), period)
                    review_times.setdefault(key, []).append(duration)
            for timestamp, category, count in reviews.categories():
                point = points[bucket(window.day(timestamp), period)]
                point.categories[category] = point.categories.get(category, 0) + count
    if fill:
        for key, times in review_times.items():
            points.setdefault(key, TimeSeriesPoint(date=key)).p95_review_ms = percentile(
                times, 0.95
            )
        waits: dict[str, list[float]] = {}
        disabled = _api._app_db.disabled_repository_keys()
        samples = AutoReviewStore(_api._app_db).wait_samples(window.start, window.end)
        for platform, owner, repo, timestamp, seconds in samples:
            if RepositoryKey(platform, owner, repo) in disabled:
                continue
            last_sample = max(last_sample, timestamp)
            waits.setdefault(bucket(window.day(timestamp), period), []).append(seconds * 1000)
        for key, times in waits.items():
            point = points.setdefault(key, TimeSeriesPoint(date=key))
            point.avg_wait_ms = sum(times) / len(times)
            point.p95_wait_ms = percentile(times, 0.95)

        # Keep gaps visible even with clock skew. A far-future end alone must
        # never allocate empty buckets beyond today.
        last_day = window.day(last_sample)
        for day in window.days():
            if day > last_day:
                break
            key = bucket(day, period)
            points.setdefault(key, TimeSeriesPoint(date=key))

    for point in points.values():
        if point.reviews:
            point.avg_review_ms = durations[point.date] / point.reviews
        missing = point.comments - sum(point.categories.values())
        if missing > 0:
            point.categories["Uncategorized"] = point.categories.get("Uncategorized", 0) + missing
    return [points[key] for key in sorted(points)], sum(durations.values()), files


ActivitySort = Literal[
    "repo",
    "pr_number",
    "reviews",
    "last_reviewed",
    "avg_wait",
    "avg_review",
    "last_queued",
    "comments",
    "severity",
]


def _live_identities(
    keys: list[ReviewPRKey], events: dict[ReviewPRKey, ActivityEventModel]
) -> dict[ReviewPRKey, ActivityEventModel]:
    """Get display fields for live PRs without counting out-of-window rounds."""
    missing: dict[tuple[str, str, str], list[int]] = {}
    for key in keys:
        if key not in events:
            missing.setdefault(key[:3], []).append(key[3])
    identities: dict[ReviewPRKey, ActivityEventModel] = {}
    for (p, o, r), numbers in missing.items():
        store = IndexStore.open(o, r, platform=p, create=False, strict=True)
        if store is None:
            continue
        with closing(store):
            history = store.review_window(0, MAX_EPOCH)
            for offset in range(0, len(numbers), 200):
                for row in history.latest(numbers[offset : offset + 200]):
                    e = ReviewEvent(*row)
                    identities[p, o, r, e.pr_number] = ActivityEventModel(
                        platform=p, owner=o, repo=r, author_username=e.author, **vars(e)
                    )
    return identities


def _activity_page(
    window: Dates,
    repos: set[tuple[str, str, str]],
    active: dict[ReviewPRKey, str],
    repo_slugs: list[str],
    terms: list[str],
    queue: AutoReviewStore,
    sort: ActivitySort,
    direction: str,
    page: int,
    limit: int,
) -> ActivityResponse:
    if page < 1 or limit < 1:
        raise HTTPException(422, "Page and page size must be positive")
    events: dict[ReviewPRKey, ActivityEventModel] = {}
    reviews: dict[ReviewPRKey, ActivityReviewSummaryModel] = {}
    for p, o, r in sorted(repos):
        with closing(IndexStore.open(o, r, platform=p, strict=True)) as store:
            selected = store.review_window(window.start, window.end)
            for row in selected.latest():
                e = ReviewEvent(*row)
                events[p, o, r, e.pr_number] = ActivityEventModel(
                    platform=p, owner=o, repo=r, author_username=e.author, **vars(e)
                )
            for stats in selected.rounds():
                reviews[p, o, r, stats.pr_number] = ActivityReviewSummaryModel(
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

    # Search the same identity that the row displays, before paging. Without a
    # search only the current page needs the additional history lookup.
    identities = _live_identities(list(active), events) if terms else {}
    keys = []
    for key in sorted(events.keys() | active.keys()):
        _, o, r, n = key
        event = events.get(key) or identities.get(key)
        haystack = f"{o}/{r} #{n} {active.get(key, '')}"
        if event:
            haystack += f" {event.pr_title} {event.author_username}"
        if key in reviews:
            haystack += " " + " ".join(reviews[key].categories)
        if all(term in haystack.lower() for term in terms):
            keys.append(key)
    queued = queue.queue_activity(keys, (window.start, window.end))

    def value(key: ReviewPRKey):
        _, o, r, n = key
        summary = reviews.get(key)
        status = queued.get(key)
        return {
            "repo": f"{o}/{r}".lower(),
            "pr_number": n,
            "reviews": summary.review_count if summary else 0,
            "last_reviewed": summary.last_reviewed_at if summary else None,
            "avg_review": summary.avg_review_ms if summary else None,
            "comments": summary.comments if summary else None,
            "severity": (summary.blockers, summary.warnings, summary.suggestions)
            if summary
            else None,
            "last_queued": status.last_queued_at if status else None,
            "avg_wait": status.avg_wait_ms if status else None,
        }[sort]

    # Stable PR identity breaks ties. Missing values stay last in either direction.
    # Repositories with no queue history still show the newest reviews first.
    keys.sort(key=lambda key: events[key].created_at if key in events else 0, reverse=True)
    values = {key: value(key) for key in keys}
    keys.sort(key=lambda key: (values[key] is not None, values[key]), reverse=direction == "desc")
    if direction == "asc":
        keys.sort(key=lambda key: values[key] is None)
    selected_keys = keys[(page - 1) * limit : page * limit]
    if not terms:
        identities = _live_identities(selected_keys, events)
    rows = []
    for key in selected_keys:
        p, o, r, n = key
        status = queued.get(key)
        rows.append(
            ActivityQueuePRModel(
                platform=p,
                owner=o,
                repo=r,
                pr_number=n,
                pr_title=active.get(key, ""),
                latest_review=identities.get(key),
                status=status.status if status else "Completed",
                last_queued_at=status.last_queued_at if status else None,
                wait_rounds=status.wait_rounds if status else 0,
                avg_wait_ms=status.avg_wait_ms if status else None,
            )
        )
    return ActivityResponse(
        total=len(keys),
        repos=repo_slugs,
        queue_prs=rows,
        events=[events[k] for k in selected_keys if k in events],
        review_summaries=[reviews[k] for k in selected_keys if k in reviews],
    )


@router.get("/api/activity", response_model=ActivityResponse)
def list_activity(
    limit: int = 200,
    repo: str = "",
    q: str = "",
    platform: str = "",
    start: float | None = None,
    end: float | None = None,
    timezone: str | None = None,
    page: int = 1,
    sort: ActivitySort = "last_queued",
    direction: Literal["asc", "desc"] = "desc",
) -> ActivityResponse:
    """Org-wide feed of completed reviews and currently queued or running PRs.

    Flattens per-repo review_events into a single list sorted by created_at
    (newest first), attaching owner/repo to each. Supports an optional repo
    filter ("owner/repo") and a case-insensitive search `q` matched across the
    PR title, PR number, repo slug, and categories (multi-word queries AND).
    """
    window = dates(start, end, timezone)
    terms = q.lower().split()
    queue = AutoReviewStore(_api._app_db)
    disabled = _api._app_db.disabled_repository_keys()
    repos = _review_repos()
    active = [
        (key, title)
        for key, title, _state in queue.active_rounds()
        if RepositoryKey(*key[:3]) not in disabled
    ]
    visible_repos = repos | {key[:3] for key, _title in active}
    repo_slugs = sorted({f"{owner}/{name}" for _platform, owner, name in visible_repos})

    def matches_repo(entry_platform: str, owner: str, name: str) -> bool:
        return (not repo or f"{owner}/{name}" == repo) and (
            not platform or platform == entry_platform
        )

    if window:
        return _activity_page(
            window,
            {entry for entry in repos if matches_repo(*entry)},
            {key: title for key, title in reversed(active) if matches_repo(*key[:3])},
            repo_slugs,
            terms,
            queue,
            sort,
            direction,
            page,
            limit,
        )

    # Preserve the event-level response for clients without a date selection.
    def matches_search(title: str, number: int, slug: str, categories: str = "") -> bool:
        haystack = f"{title} #{number} {slug} {categories}".lower()
        return all(term in haystack for term in terms)

    events: list[ActivityEventModel] = []
    for entry_platform, owner, name in sorted(repos):
        slug = f"{owner}/{name}"
        if not matches_repo(entry_platform, owner, name):
            continue
        with closing(IndexStore.open(owner, name, platform=entry_platform, strict=True)) as store:
            for e in store.list_review_events(limit=None):
                if matches_search(e.pr_title, e.pr_number, slug, e.categories):
                    events.append(
                        ActivityEventModel(
                            platform=entry_platform,
                            owner=owner,
                            repo=name,
                            author_username=e.author,
                            **vars(e),
                        )
                    )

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
        store = IndexStore.open(o, r, platform=p, create=False, strict=True)
        if store is None:
            continue
        with closing(store):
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

    return ActivityResponse(
        total=len(latest_matching.keys() | active_titles.keys()),
        events=events,
        repos=repo_slugs,
        queue_prs=queue_prs,
        review_summaries=review_summaries,
    )


def _visible_waits(start: float, end: float):
    disabled = _api._app_db.disabled_repository_keys()
    queue = AutoReviewStore(_api._app_db)
    for platform, owner, repo, timestamp, count, seconds in queue.wait_slots(start, end):
        if RepositoryKey(platform, owner, repo) not in disabled:
            yield timestamp, count, seconds


@router.get("/api/stats/review-queue", response_model=ReviewQueueStatsModel)
def get_review_queue_stats(
    start: float | None = None, end: float | None = None, timezone: str | None = None
) -> ReviewQueueStatsModel:
    queue = AutoReviewStore(_api._app_db)
    disabled = _api._app_db.disabled_repository_keys()
    waiting: set[ReviewPRKey] = set()
    running: set[ReviewPRKey] = set()
    for key, _title, state in queue.active_rounds():
        if RepositoryKey(*key[:3]) not in disabled:
            (running if state == "running" else waiting).add(key)

    count = 0
    total = 0.0
    now = time.time()
    window = dates(start, end, timezone)
    bounds = (window.start, window.end) if window else (now - 86400, now)
    for _, rounds, seconds in _visible_waits(*bounds):
        count += rounds
        total += seconds

    return ReviewQueueStatsModel(
        awaiting=len(waiting - running),
        in_flight=len(running),
        avg_wait_ms_24h=total * 1000 / count if count else None,
    )


@router.get("/api/stats", response_model=OrgStatsModel)
def get_org_stats(
    period: str = "",
    start: float | None = None,
    end: float | None = None,
    timezone: str | None = None,
) -> OrgStatsModel:
    """Aggregate stats across all repos, optionally filtered by period."""
    window = dates(start, end, timezone)
    bounds = window or Dates(_period_to_since(period) or 0, MAX_EPOCH, ZoneInfo("UTC"))
    points, duration, files = _metrics(bounds, "month", fill=False)
    count = sum(p.reviews for p in points)
    comments = sum(p.comments for p in points)
    categories: dict[str, int] = {}
    for point in points:
        for name, value in point.categories.items():
            categories[name] = categories.get(name, 0) + value
    agg_stats = ReviewStatsModel(
        total_reviews=count,
        total_comments=comments,
        total_blockers=sum(p.blockers for p in points),
        total_warnings=sum(p.warnings for p in points),
        total_suggestions=sum(p.suggestions for p in points),
        total_files_reviewed=files,
        total_lines_changed=sum(p.lines_changed for p in points),
        total_tokens=sum(p.tokens_used for p in points),
        avg_duration_ms=duration // count if count else 0,
        categories=categories,
        avg_comments_per_pr=round(comments / count, 1) if count else 0,
    )
    repos = _api._app_db.list_visible_repos()
    total_repos = len(repos)
    total_files = 0
    for record in repos:
        with closing(
            IndexStore.open(record.owner, record.repo, platform=record.platform, strict=True)
        ) as store:
            total_files += len(store.all_paths())

    try:
        with _open_relationships() as rs:
            edges = rs.resolve_edges(batch_refs=True)
            total_edges = len(edges)
            total_groups = len(rs.group_repos(rs.repos, edges=edges))
    except Exception:
        logger.warning("Failed to read repository relationships", exc_info=True)
        total_edges = total_groups = None

    return OrgStatsModel(
        total_repos=total_repos,
        total_files=total_files,
        total_edges=total_edges,
        total_groups=total_groups,
        review_stats=agg_stats,
    )


@router.get("/api/stats/timeseries", response_model=list[TimeSeriesPoint])
def get_timeseries(
    period: Literal["day", "week", "month"] = "day",
    start: float | None = None,
    end: float | None = None,
    timezone: str | None = None,
) -> list[TimeSeriesPoint]:
    window = dates(start, end, timezone)
    bounds = window or Dates(0, MAX_EPOCH, ZoneInfo("UTC"))
    return _metrics(bounds, period, fill=window is not None)[0]
