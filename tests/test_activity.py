"""/api/activity flattens review events across all repos, newest first, and
supports repo + search filtering."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

from mira.auto_review.store import AutoReviewStore
from mira.core.repository_control import RepositoryKey
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers import core
from mira.index.review_window import ReviewWindow
from mira.index.store import IndexStore
from tests.server_db import BACKENDS, fresh_database


@pytest.fixture
def patched_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppDatabase:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(url="", admin_password="admin")
    monkeypatch.setattr(api, "_app_db", db)
    return db


def _seed(db: AppDatabase) -> None:
    db.register_repo("acme", "web")
    db.register_repo("acme", "api")

    web = IndexStore.open("acme", "web")
    web.record_review(
        pr_number=1,
        pr_title="Fix auth redirect loop",
        pr_url="https://github.com/acme/web/pull/1",
        comments_posted=3,
        blockers=1,
        warnings=2,
        suggestions=0,
        categories="bug,security",
        created_at=100.0,
    )
    web.record_review(
        pr_number=2,
        pr_title="Add dark mode",
        pr_url="https://github.com/acme/web/pull/2",
        comments_posted=1,
        blockers=0,
        warnings=0,
        suggestions=1,
        categories="style",
        created_at=300.0,
    )
    web.close()

    apirepo = IndexStore.open("acme", "api")
    apirepo.record_review(
        pr_number=7,
        pr_title="Rate limit login endpoint",
        pr_url="https://github.com/acme/api/pull/7",
        comments_posted=2,
        blockers=1,
        warnings=1,
        suggestions=0,
        categories="security,performance",
        created_at=200.0,
    )
    apirepo.close()


def test_lists_all_repos_newest_first(patched_db: AppDatabase):
    _seed(patched_db)
    out = core.list_activity()

    assert [(e.repo, e.pr_number) for e in out.events] == [
        ("web", 2),  # created_at 300
        ("api", 7),  # created_at 200
        ("web", 1),  # created_at 100
    ]
    # owner/repo are attached to each flattened event
    assert all(e.owner == "acme" for e in out.events)
    assert set(out.repos) == {"acme/web", "acme/api"}


def test_repo_filter_narrows_results(patched_db: AppDatabase):
    _seed(patched_db)
    out = core.list_activity(repo="acme/api")
    assert [e.pr_number for e in out.events] == [7]
    # repo dropdown still lists every repo, not just the filtered one
    assert set(out.repos) == {"acme/web", "acme/api"}


def test_search_matches_title_repo_and_category(patched_db: AppDatabase):
    _seed(patched_db)

    by_title = core.list_activity(q="dark")
    assert [e.pr_number for e in by_title.events] == [2]

    by_category = core.list_activity(q="security")
    assert {e.pr_number for e in by_category.events} == {1, 7}

    by_repo = core.list_activity(q="api")
    assert [e.pr_number for e in by_repo.events] == [7]


def test_search_ands_multiple_terms(patched_db: AppDatabase):
    _seed(patched_db)
    # "security" matches PRs 1 and 7; adding "web" narrows to just PR 1.
    out = core.list_activity(q="security web")
    assert [e.pr_number for e in out.events] == [1]


def _round(
    queue: AutoReviewStore,
    number: int,
    state: str,
    created: float,
    started: float = 0,
    *,
    repo: str = "web",
    platform: str = "github",
    title: str = "Update example",
) -> str:
    round_id = f"{platform}:{repo}:{number}:{created}"
    with queue._cursor() as cur:
        cur.execute(
            "INSERT INTO auto_review_requests (id, platform, owner, repo, pr_number, head_sha, "
            "title, state, created_at, updated_at, started_at, run_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                round_id,
                platform,
                "acme",
                repo,
                number,
                round_id,
                title,
                state,
                created,
                created,
                started,
                round_id if started else "",
            ),
        )
        if started:
            cur.execute(
                "INSERT INTO auto_review_attempts "
                "(run_id, request_id, requested_at, started_at) VALUES (?, ?, ?, ?)",
                (round_id, round_id, created, started),
            )
    return round_id


def _disable(db: AppDatabase, repo: str) -> None:
    with db.repository_transaction() as execute:
        db.write_repository_control(execute, RepositoryKey("github", "acme", repo), False, 1)


def test_queue_aggregates_include_rounds_older_than_the_completed_feed(patched_db: AppDatabase):
    _seed(patched_db)
    queue = AutoReviewStore(patched_db)
    _round(queue, 2, "posted", 5, 7)
    _round(queue, 2, "running", 150, 154)
    _round(queue, 2, "queued", 310)
    _round(queue, 2, "posted", 325)  # Legacy row with no start timestamp.
    _round(queue, 2, "superseded", 330, 500)
    _round(queue, 2, "skipped", 340, 500)

    out = core.list_activity(limit=1)

    assert [event.pr_number for event in out.events] == [2]
    (pr,) = out.queue_prs
    assert (pr.status, pr.avg_wait_ms, pr.wait_rounds, pr.last_queued_at) == (
        "In-Flight",
        3000,
        2,
        340,
    )


def test_queue_only_prs_are_filtered_before_the_completed_limit(patched_db: AppDatabase):
    queue = AutoReviewStore(patched_db)
    _round(queue, 3, "queued", 100, repo="external", title="Update scanner")
    _round(queue, 4, "running", 110, 112, repo="external", title="Fix scanner")
    _round(queue, 3, "running", 120, 125, repo="external", platform="gitlab", title="Merge scanner")
    _round(queue, 5, "queued", 130, repo="disabled", title="Update scanner")
    _disable(patched_db, "disabled")

    out = core.list_activity(limit=1, repo="acme/external", platform="github", q="SCANNER external")
    assert not out.events
    assert out.repos == ["acme/external"]
    assert [(pr.pr_number, pr.pr_title, pr.status, pr.avg_wait_ms) for pr in out.queue_prs] == [
        (3, "Update scanner", "Waiting", None),
        (4, "Fix scanner", "In-Flight", 2000),
    ]
    assert not core.list_activity(q="unrelated").queue_prs
    assert not core.list_activity(repo="acme/disabled").queue_prs


def test_active_pr_can_match_review_categories_beyond_the_completed_limit(patched_db: AppDatabase):
    _seed(patched_db)
    _round(AutoReviewStore(patched_db), 1, "queued", 400)

    out = core.list_activity(limit=1, q="security")
    assert [event.pr_number for event in out.events] == [7]
    (queued,) = out.queue_prs
    assert (queued.pr_number, queued.status) == (1, "Waiting")
    assert queued.latest_review is not None
    assert queued.latest_review.categories == "bug,security"


def test_round_summaries_include_history_outside_completed_feed_limit(patched_db: AppDatabase):
    patched_db.register_repo("acme", "web")
    store = IndexStore.open("acme", "web")
    for number, created_at, duration_ms in [(1, 100, 1000), (1, 200, 7000), (2, 300, 5000)]:
        older_round = created_at == 100
        store.record_review(
            pr_number=number,
            pr_title=f"PR {number}",
            pr_url=f"https://github.com/acme/web/pull/{number}",
            comments_posted=6 if older_round else 2,
            blockers=3 if older_round else 1,
            warnings=2 if older_round else 0,
            suggestions=1 if older_round else 0,
            categories=" earlier, shared " if older_round else "shared",
            duration_ms=duration_ms,
            created_at=created_at,
        )
    store.close()
    _round(AutoReviewStore(patched_db), 1, "queued", 400)

    for limit, event_numbers in ((1, [2]), (2, [2, 1])):
        out = core.list_activity(limit=limit)
        assert [event.pr_number for event in out.events] == event_numbers
        assert [(pr.pr_number, pr.status) for pr in out.queue_prs] == [(1, "Waiting")]
        assert [
            (pr.pr_number, pr.review_count, pr.avg_review_ms, pr.last_reviewed_at)
            for pr in out.review_summaries
        ] == [(1, 2, 4000, 200), (2, 1, 5000, 300)]
        older_and_newer = out.review_summaries[0]
        assert (older_and_newer.comments, older_and_newer.blockers) == (8, 4)
        assert (older_and_newer.warnings, older_and_newer.suggestions) == (2, 1)
        assert older_and_newer.categories == ["earlier", "shared"]
        if limit == 1:
            latest = out.queue_prs[0].latest_review
            assert latest is not None and latest.created_at == 200
        else:
            assert out.queue_prs[0].latest_review is None
    detail = api.get_activity_detail("acme", "web", 1, "github")
    assert [review.duration_ms for review in detail.reviews] == [7000, 1000]


def test_unregistered_active_pr_can_open_its_completed_history(patched_db: AppDatabase):
    store = IndexStore.open("acme", "external")
    for n in (7, 8):
        store.record_review(
            pr_number=n,
            pr_title="Example",
            pr_url=f"https://github.com/acme/external/pull/{n}",
            comments_posted=0,
            blockers=0,
            warnings=0,
            duration_ms=1000,
        )
    store.close()
    _round(AutoReviewStore(patched_db), 7, "queued", 400, repo="external")

    out = core.list_activity(limit=1)
    assert not out.events
    assert [(pr.pr_number, pr.review_count) for pr in out.review_summaries] == [(7, 1)]
    assert len(api.get_activity_detail("acme", "external", 7, "github").reviews) == 1
    with pytest.raises(api.HTTPException, match="Repository not found"):
        api.get_activity_detail("acme", "external", 8, "github")


@pytest.mark.parametrize("pr_count", [1, 500])
def test_completed_round_lookups_are_batched_and_indexed(
    patched_db: AppDatabase, monkeypatch, pr_count
):
    patched_db.register_repo("acme", "web")
    store = IndexStore.open("acme", "web")
    path = store._db_path
    store._conn.executemany(
        "INSERT INTO review_events (pr_number, duration_ms, created_at) VALUES (?, ?, ?)",
        [
            (number, duration_ms, created_at)
            for number in range(pr_count)
            for duration_ms, created_at in ((2000, number + 1000), (4000, number + 1))
        ],
    )
    store._conn.commit()
    store.close()

    statements: list[str] = []
    original = IndexStore.open

    def traced_open(*args, **kwargs):
        store = original(*args, **kwargs)
        store._conn.set_trace_callback(statements.append)
        return store

    monkeypatch.setattr(IndexStore, "open", traced_open)
    out = core.list_activity(limit=pr_count)
    assert len(out.events) == len(out.review_summaries) == pr_count
    assert all(pr.review_count == 2 and pr.avg_review_ms == 3000 for pr in out.review_summaries)

    lookups = [sql for sql in statements if "SUM(duration_ms)" in sql]
    assert len(lookups) == (pr_count + 199) // 200
    with closing(sqlite3.connect(path)) as conn:
        for sql in lookups:
            plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]  # noqa: S608
            assert any("SEARCH" in line and "idx_review_events_pr" in line for line in plan), plan
            assert all("SCAN review_events" not in line for line in plan), plan


def test_requeued_round_stops_contributing_wait_until_its_next_start(patched_db: AppDatabase):
    queue = AutoReviewStore(patched_db)
    round_id = _round(queue, 3, "running", 100, 103)
    assert core.list_activity().queue_prs[0].avg_wait_ms == 3000

    assert queue.requeue_unposted(round_id)
    pr = core.list_activity().queue_prs[0]
    assert (pr.status, pr.avg_wait_ms, pr.wait_rounds, pr.last_queued_at) == (
        "Waiting",
        None,
        0,
        100,
    )

    assert queue.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    pr = core.list_activity().queue_prs[0]
    assert pr.status == "In-Flight"
    assert pr.wait_rounds == 1


def test_dashboard_queue_counts_distinct_prs_and_recent_rounds(
    patched_db: AppDatabase, monkeypatch
):
    monkeypatch.setattr(core.time, "time", lambda: 186400)
    queue = AutoReviewStore(patched_db)
    _round(queue, 1, "queued", 100)
    _round(queue, 1, "running", 99996, 100000)  # Exactly 24 hours ago.
    _round(queue, 1, "posted", 109994, 110000)
    _round(queue, 2, "queued", 120000)
    _round(queue, 2, "queued", 120001)
    _round(queue, 3, "posted", 99990, 99999)  # Older than the window.
    _round(queue, 4, "skipped", 120010, 120030)
    _round(queue, 5, "superseded", 120020, 120050)
    _round(queue, 6, "running", 120010, 120030, repo="disabled")
    _disable(patched_db, "disabled")

    assert core.get_review_queue_stats().model_dump() == {
        "awaiting": 1,
        "in_flight": 1,
        "avg_wait_ms_24h": 5000,
    }
    monkeypatch.setattr(core.time, "time", lambda: 286400)
    assert core.get_review_queue_stats().avg_wait_ms_24h is None


@pytest.mark.parametrize("pr_count", [1, 500])
def test_queue_activity_queries_use_indexes_and_batch_by_pr(patched_db: AppDatabase, pr_count: int):
    queue = AutoReviewStore(patched_db)
    for number in range(pr_count):
        _round(queue, number, "running", number + 1, number + 2, repo=f"repo-{number % 3}")

    statements: list[str] = []
    conn = patched_db._sqlite_conn
    assert conn is not None
    conn.set_trace_callback(statements.append)
    try:
        assert len(core.list_activity().queue_prs) == pr_count
        core.get_review_queue_stats()
    finally:
        conn.set_trace_callback(None)

    live = [sql for sql in statements if "state IN ('queued', 'running')" in sql]
    aggregates = [sql for sql in statements if "MAX(created_at)" in sql]
    recent = [sql for sql in statements if "WHERE started_at >=" in sql]
    assert len(live) == 2  # One per endpoint.
    assert len(aggregates) == (pr_count + 199) // 200
    assert len(recent) == 1

    for queries, index in (
        (live, "auto_review_requests_state_idx"),
        (aggregates, "sqlite_autoindex_auto_review_requests_2"),
        (recent, "auto_review_requests_started_at_idx"),
    ):
        for sql in queries:
            plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]  # noqa: S608
            assert any("SEARCH" in line and index in line for line in plan), plan
            assert all("SCAN auto_review_requests" not in line for line in plan), plan


def test_window_covers_all_repositories_and_pages(patched_db):
    for repo in ("api", "web"):
        patched_db.register_repo("acme", repo)
        with closing(IndexStore.open("acme", repo)) as store:
            store._conn.executemany(
                "INSERT INTO review_events (pr_number,created_at,comments_posted,duration_ms,lines_changed,tokens_used) VALUES (?,?,?,?,?,?)",
                [(n, 86400 if n < 500 else 172800, 2, 50, 10, 100) for n in range(601)]
                + [(0, 86401, 1, 100, 5, 20), (0, 259200, 5, 200, 100, 500)],
            )
            store._conn.commit()
            store.add_review_comments(1, 0, "", [{"category": "bug"}, {"category": "bug"}])
    bounds = {"start": 86400, "end": 345600, "timezone": "UTC"}
    series = core.get_timeseries(**bounds)
    assert [(p.reviews, p.comments) for p in series] == [(1002, 2002), (202, 404), (2, 10)]
    assert series[0].categories["bug"] == 4
    bounds["end"] = 259200
    stats = core.get_org_stats(**bounds).review_stats
    assert stats.total_reviews == 1204
    assert stats.total_lines_changed == 12030
    assert stats.total_tokens == 120240
    assert stats.total_comments == 2406
    assert stats.categories["bug"] == 4
    last = core.list_activity(**bounds, sort="pr_number", direction="desc", limit=100, page=13)
    assert last.total == 1202
    assert [e.pr_number for e in last.events] == [0, 0]
    assert [s.review_count for s in last.review_summaries] == [2, 2]
    assert last.review_summaries[0].avg_review_ms == 75
    assert core.list_activity(**bounds, q="api #0").total == 1
    assert core.get_timeseries(start=345600, end=432000, timezone="UTC")[0].reviews == 0


def test_window_queue_stays_live_and_wait_is_scoped(patched_db):
    queue = AutoReviewStore(patched_db)
    _round(queue, 1, "queued", 100)
    _round(queue, 2, "running", 190, 200)
    _round(queue, 2, "posted", 340, 400)
    bounds = {"start": 200, "end": 400, "timezone": "UTC"}
    rows = core.list_activity(**bounds)
    assert rows.total == 2
    assert [r.avg_wait_ms for r in rows.queue_prs] == [10000, None]
    assert core.get_review_queue_stats(**bounds).avg_wait_ms_24h == 10000


def test_live_identity_and_full_detail_outside_the_window(patched_db):
    _seed(patched_db)
    _round(AutoReviewStore(patched_db), 1, "queued", 400)
    selected = core.list_activity(start=400, end=500, timezone="UTC")
    assert selected.total == 1
    assert not selected.events and not selected.review_summaries
    assert selected.queue_prs[0].latest_review.pr_title == "Fix auth redirect loop"
    assert len(api.get_activity_detail("acme", "web", 1, "github").reviews) == 1


def test_no_partial_metrics_when_a_repository_read_fails(patched_db, monkeypatch):
    _seed(patched_db)
    original = IndexStore.open

    def fail(owner, repo, **kwargs):
        if repo == "web":
            raise RuntimeError("offline")
        return original(owner, repo, **kwargs)

    monkeypatch.setattr(IndexStore, "open", fail)
    for read in [core.get_org_stats, core.get_timeseries, core.list_activity]:
        with pytest.raises(RuntimeError, match="offline"):
            read(start=1, end=500, timezone="UTC")


def test_live_search_uses_displayed_identity_without_counting_old_reviews(patched_db):
    patched_db.register_repo("acme", "web")
    with closing(IndexStore.open("acme", "web")) as store:
        store.record_review(1, "Improve navigation", "", 1, 0, 1, author="alice", created_at=100)
    queue = AutoReviewStore(patched_db)
    _round(queue, 1, "running", 400, 410)
    _round(queue, 2, "queued", 420)
    result = core.list_activity(start=300, end=500, timezone="UTC", q="alice navigation", limit=1)
    assert result.total == 1
    assert result.queue_prs[0].latest_review.author_username == "alice"
    assert not result.review_summaries
    assert not result.events


def test_relationship_error_keeps_review_totals(patched_db, monkeypatch):
    _seed(patched_db)

    def unavailable():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(core, "_open_relationships", unavailable)
    result = core.get_org_stats(start=1, end=500, timezone="UTC")
    assert result.review_stats.total_reviews == 3
    assert result.total_edges is None and result.total_groups is None


def test_timing_lines_weight_samples_by_local_day(patched_db):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    zone = "America/Denver"
    start = datetime(2026, 1, 5, tzinfo=ZoneInfo(zone)).timestamp()
    midnight = start + 86400
    queue = AutoReviewStore(patched_db)
    for number, wait in enumerate((60, 60, 240), 1):
        # All three starts are on the previous local day, including the last second.
        repo = "web" if number < 3 else "api"
        at = midnight - (3 - number) * 900 - 1
        _round(queue, number, "posted", at - wait, at, repo=repo)
        with closing(IndexStore.open("acme", repo)) as store:
            store.record_review(
                number, "Example", "", 0, 0, 0, duration_ms=wait * 2000, created_at=at
            )
    _round(queue, 4, "running", midnight - 30, midnight)
    _round(queue, 5, "running", midnight - 900, midnight, repo="disabled")
    _disable(patched_db, "disabled")
    bounds = {"start": start, "end": midnight + 2 * 86400, "timezone": zone}
    points = core.get_timeseries(**bounds)
    assert [(p.avg_review_ms, p.avg_wait_ms) for p in points] == [
        (240000, 120000),
        (None, 30000),
        (None, None),
    ]
    [week] = core.get_timeseries(period="week", **bounds)
    assert week.avg_wait_ms == core.get_review_queue_stats(**bounds).avg_wait_ms_24h == 97500
    assert week.avg_review_ms == core.get_org_stats(**bounds).review_stats.avg_duration_ms == 240000


def test_timing_p95_ranks_individual_times_across_repositories(patched_db):
    day = 86400
    queue = AutoReviewStore(patched_db)
    # Twenty reviews in one quarter hour. The nearest rank is the 19th.
    for number in range(1, 21):
        repo = "web" if number % 2 else "api"
        _round(queue, number, "posted", day + 100 - number, day + 100, repo=repo)
        with closing(IndexStore.open("acme", repo)) as store:
            store.record_review(
                number, "Example", "", 0, 0, 0, duration_ms=number * 1000, created_at=day + 100
            )
    # One slow review on the next day sets that day, not the week.
    _round(queue, 21, "posted", 2 * day, 2 * day + 500)
    with closing(IndexStore.open("acme", "web")) as store:
        store.record_review(
            21, "Example", "", 0, 0, 0, duration_ms=900_000, created_at=2 * day + 500
        )
    _round(queue, 22, "posted", day, day + 800, repo="disabled")
    _disable(patched_db, "disabled")
    bounds = {"start": day, "end": 4 * day, "timezone": "UTC"}
    points = core.get_timeseries(**bounds)
    assert [(p.p95_review_ms, p.p95_wait_ms) for p in points] == [
        (19_000, 19_000),
        (900_000, 500_000),
        (None, None),
    ]
    [week] = core.get_timeseries(period="week", **bounds)
    assert (week.p95_review_ms, week.p95_wait_ms) == (20_000, 20_000)


def test_timing_uses_the_exact_local_day(patched_db):
    # Monrovia's day began at 00:44:30 UTC in 1970, inside a quarter hour.
    midnight = 86400 + 44 * 60 + 30
    queue = AutoReviewStore(patched_db)
    patched_db.register_repo("acme", "web")
    for number, at in ((1, midnight - 1), (2, midnight + 1)):
        _round(queue, number, "posted", at - number * 10, at)
        with closing(IndexStore.open("acme", "web")) as store:
            event = store.record_review(
                number, "Example", "", 1, 0, 1, duration_ms=number * 1000, created_at=at
            )
            store.add_review_comments(event.id, number, "", [{"category": f"kind-{number}"}])
    points = core.get_timeseries(
        start=midnight - 86400, end=midnight + 86400, timezone="Africa/Monrovia"
    )
    assert [
        (p.date, p.reviews, p.avg_review_ms, p.p95_review_ms, p.p95_wait_ms, p.categories)
        for p in points
    ] == [
        ("1970-01-01", 1, 1000, 1000, 10_000, {"kind-1": 1}),
        ("1970-01-02", 1, 2000, 2000, 20_000, {"kind-2": 1}),
    ]


def test_timing_just_before_midnight_stays_on_the_day(patched_db):
    at = math.nextafter(86400.0, 0.0)
    patched_db.register_repo("acme", "web")
    _round(AutoReviewStore(patched_db), 1, "posted", at - 10, at)
    with closing(IndexStore.open("acme", "web")) as store:
        event = store.record_review(1, "Example", "", 1, 0, 1, duration_ms=1000, created_at=at)
        store.add_review_comments(event.id, 1, "", [{"category": "bug"}])
    first, second = core.get_timeseries(start=0, end=2 * 86400, timezone="UTC")
    assert (first.date, first.reviews, first.categories) == ("1970-01-01", 1, {"bug": 1})
    assert (first.p95_review_ms, first.p95_wait_ms) == (1000, 10_000)
    assert (second.reviews, second.p95_review_ms, second.p95_wait_ms) == (0, None, None)


def test_dated_totals_and_p95_read_the_reviews_once(patched_db, monkeypatch):
    patched_db.register_repo("acme", "web")
    with closing(IndexStore.open("acme", "web")) as store:
        for second in range(20):
            store.record_review(
                second, "Example", "", 0, 0, 0, duration_ms=second * 1000, created_at=second + 1
            )
    queries = []
    original = ReviewWindow.__init__

    def traced(self, fetch, *args, **kwargs):
        def run(sql, params):
            queries.append(sql)
            return fetch(sql, params)

        original(self, run, *args, **kwargs)

    monkeypatch.setattr(ReviewWindow, "__init__", traced)
    [point] = core.get_timeseries(start=0, end=86400, timezone="UTC")
    assert (point.reviews, point.avg_review_ms, point.p95_review_ms) == (20, 9500, 18_000)
    assert len([sql for sql in queries if "review_comments" not in sql]) == 1


@pytest.mark.parametrize("kind", BACKENDS)
def test_wait_samples_skip_disabled_repositories(kind, tmp_path):
    with nullcontext(str(tmp_path / "app.db")) if kind == "sqlite" else fresh_database(kind) as url:
        db = AppDatabase(url=url, admin_password="admin")
        assert db._backend == kind
        try:
            _check_wait_samples(AutoReviewStore(db))
        finally:
            if db._pg_conn is not None:
                db._pg_conn.close()


def _check_wait_samples(queue: AutoReviewStore) -> None:
    for number in range(1, 6):
        _round(queue, number, "posted", 100, 105, repo="Hidden")
    # Same name on another platform, and a repository that was never registered.
    _round(queue, 6, "posted", 100, 107, repo="Hidden", platform="gitlab")
    _round(queue, 7, "posted", 100, 109, repo="unknown")
    assert len(queue.wait_samples(0, 500)) == 7
    # More disabled repositories than one Postgres query can take as parameters.
    names = ["hidden", *(f"other-{n}" for n in range(21_845))]
    with queue._cursor() as cur:
        for at in range(0, len(names), 1000):
            batch = names[at : at + 1000]
            cur.execute(
                "INSERT INTO repository_controls (platform, owner, repo, enabled) VALUES "
                + ", ".join(["('github', 'acme', ?, 0)"] * len(batch)),
                tuple(batch),
            )
    assert sorted(queue.wait_samples(0, 500)) == [(107, 7), (109, 9)]
