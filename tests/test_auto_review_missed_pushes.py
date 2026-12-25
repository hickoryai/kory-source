"""A push whose webhook was refused still gets its reviews."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import MockTransport, Request, Response

from mira.auto_review import missed_pushes, runner
from mira.auto_review.config import jobs_for, set_paused
from mira.auto_review.missed_pushes import LOCK_KEY, MissedPushSweep
from mira.auto_review.runner import AutoReviewExecutor
from mira.auto_review.store import AutoReviewStore
from mira.core.repository_control import RepositoryKey
from mira.dashboard.db import AppDatabase
from mira.review_api.snapshot import SnapshotReader
from tests.server_db import BACKENDS, app_database

OLD, MISSED, NEWER = "a" * 40, "b" * 40, "d" * 40
BASE = "c" * 40
HOUR = 3600.0
PULL = {"owner": "example", "repo": "project", "pr_number": 7}


class GitHub:
    """The two reads the sweep makes. ``on_get`` runs before a single pull is answered."""

    def __init__(self) -> None:
        self.pulls: dict[tuple[str, int], dict] = {}
        self.down: set[str] = set()
        self.unreadable: set[int] = set()
        self.lists: list[str] = []
        self.on_get: Callable[[], None] = lambda: None

    def pull(self, sha: str, *, number: int = 7, repo: str = "project", age: float = HOUR) -> None:
        changed = datetime.fromtimestamp(time.time() - age, UTC)
        self.pulls[repo, number] = {
            "number": number,
            "title": "Add a widget",
            "state": "open",
            "updated_at": changed.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "head": {"sha": sha, "ref": "feature"},
            "base": {
                "sha": BASE,
                "ref": "main",
                "repo": {"name": repo, "owner": {"login": "example"}},
            },
        }

    def answer(self, request: Request) -> Response:
        _, _, _, repo, _, *number = request.url.path.split("/")
        if repo in self.down:
            return Response(502)
        if number:
            self.on_get()
            if int(number[0]) in self.unreadable:
                return Response(502)
            return Response(200, json=self.pulls[repo, int(number[0])])
        self.lists.append(repo)
        params = request.url.params
        assert (params["state"], params["sort"], params["direction"]) == ("open", "updated", "desc")
        rows = [p for (name, _), p in self.pulls.items() if name == repo and p["state"] == "open"]
        rows.sort(key=lambda p: p["updated_at"], reverse=True)
        size = int(params["per_page"])
        start = (int(params["page"]) - 1) * size
        return Response(200, json=rows[start : start + size])

    async def reader(self, owner: str, repo: str, installation_id: int) -> SnapshotReader:
        async def token() -> str:
            return "token"

        return SnapshotReader(owner, repo, token, transport=MockTransport(self.answer))


@pytest.fixture(params=BACKENDS)
def db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AppDatabase]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        database.register_repo("example", "project", installation_id=42)
        yield database


@pytest.fixture
def store(db: AppDatabase) -> AutoReviewStore:
    return AutoReviewStore(db)


@pytest.fixture
def github() -> GitHub:
    return GitHub()


@pytest.fixture
def sweep(store: AutoReviewStore, github: GitHub) -> MissedPushSweep:
    return _sweep(store, github)


def _sweep(store: AutoReviewStore, github: GitHub, holder: str = "one") -> MissedPushSweep:
    return MissedPushSweep(store, holder, github.reader, lambda: None)


def _push(store: AutoReviewStore, sha: str) -> None:
    assert store.enqueue_head(
        **PULL, head_sha=sha, base_sha=BASE, installation_id=42, title="Add a widget"
    )


def _post(store: AutoReviewStore, sha: str) -> None:
    _push(store, sha)
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET state = 'posted', posted_review_id = '1', "
            "posted_confidence = 5, finished_at = ? WHERE head_sha = ?",
            (time.time(), sha),
        )


def _enable(db: AppDatabase, enabled: bool) -> None:
    with db.repository_transaction() as execute:
        db.write_repository_control(
            execute, RepositoryKey("github", "example", "project"), enabled, 1
        )


def _states(store: AutoReviewStore, sha: str, **where) -> set[tuple[str, str, str]]:
    pull = PULL | where
    rows = store.list_for_head(pull["owner"], pull["repo"], pull["pr_number"], sha)
    return {(row.role, row.skill, row.state) for row in rows}


def _queued(has_posted: bool) -> set[tuple[str, str, str]]:
    return {(role, skill, "queued") for role, skill in jobs_for(has_posted)}


async def test_a_refused_push_gets_the_reviews_of_a_push_once(store, github, sweep, caplog):
    _post(store, OLD)
    github.pull(MISSED)
    github.pull(NEWER, number=8)
    caplog.set_level(logging.INFO)

    await sweep.run()

    assert _states(store, MISSED) == _queued(has_posted=True)
    assert _states(store, NEWER, pr_number=8) == _queued(has_posted=False)
    row = store.get_by_head("example", "project", 7, MISSED)
    assert (row.base_sha, row.title, row.installation_id) == (BASE, "Add a widget", 42)
    assert "auto review recovered missed pushes count=2" in caplog.text

    caplog.clear()
    await sweep.run()
    assert "recovered" not in caplog.text
    assert len(store.list_for_head("example", "project", 7, MISSED)) == 2


async def test_a_commit_on_record_is_left_alone(store, github, sweep):
    _post(store, OLD)
    github.pull(OLD)
    # Someone asked for a fresh review, so the posted gate moved to the history.
    store.request_review(
        **PULL,
        head_sha=OLD,
        base_sha=BASE,
        installation_id=42,
        title="",
        delivery_key="k",
        role="gate",
        skill="review-gate",
    )
    before = {row.id for row in store.list_for_head("example", "project", 7, OLD)}
    await sweep.run()
    assert {row.id for row in store.list_for_head("example", "project", 7, OLD)} == before


async def test_a_young_commit_waits_even_when_the_pull_request_stays_busy(
    store, github, sweep, monkeypatch
):
    github.pull(MISSED, age=0)
    await sweep.run()
    assert not _states(store, MISSED)

    now = time.time()
    monkeypatch.setattr(missed_pushes.time, "time", lambda: now + 599)
    github.pull(MISSED, age=0)
    await sweep.run()
    assert not _states(store, MISSED)

    # A comment just now does not make the commit look new.
    monkeypatch.setattr(missed_pushes.time, "time", lambda: now + 601)
    github.pull(MISSED, age=0)
    await sweep.run()
    assert _states(store, MISSED) == _queued(has_posted=False)


async def test_a_push_during_the_sweep_wins_when_github_already_shows_it(store, github, sweep):
    github.pull(MISSED)
    github.on_get = lambda: github.pull(NEWER, age=0)
    await sweep.run()
    assert not _states(store, MISSED)
    assert not _states(store, NEWER)


async def test_a_push_recorded_after_github_answered_keeps_its_place(store, github, sweep):
    _push(store, OLD)
    github.pull(MISSED)
    github.on_get = lambda: _push(store, NEWER)
    await sweep.run()
    assert not _states(store, MISSED)
    assert _states(store, NEWER) == _queued(has_posted=False)


async def test_a_pull_request_closed_during_the_sweep_is_not_queued(store, github, sweep):
    github.pull(MISSED)
    github.on_get = lambda: github.pulls["project", 7].update(state="closed")
    await sweep.run()
    assert not _states(store, MISSED)


async def test_paused_reviews_and_disabled_repositories_are_left_alone(db, store, github, sweep):
    github.pull(MISSED)
    set_paused(db, True)
    await sweep.run()
    set_paused(db, False)
    _enable(db, False)
    await sweep.run()
    assert github.lists == []

    _enable(db, True)
    github.on_get = lambda: set_paused(db, True)
    await sweep.run()
    assert github.lists == ["project"]
    assert not _states(store, MISSED)


async def test_pull_requests_unchanged_for_a_day_are_not_read(store, github, sweep):
    for number in range(1, 102):
        github.pull(MISSED, number=number)
    for number in range(102, 302):
        github.pull(MISSED, number=number, age=25 * HOUR)
    await sweep.run()
    assert _states(store, MISSED, pr_number=101)
    assert not _states(store, MISSED, pr_number=102)
    assert github.lists == ["project", "project"]


async def test_one_failing_repository_does_not_stop_the_others(db, store, github, sweep, caplog):
    db.register_repo("example", "broken", installation_id=42)
    github.down.add("broken")
    github.pull(MISSED)
    await sweep.run()
    assert "missed push sweep skipped example/broken" in caplog.text
    assert _states(store, MISSED) == _queued(has_posted=False)


async def test_one_failing_pull_request_does_not_stop_the_others(store, github, sweep, caplog):
    github.pull(NEWER, number=8, age=HOUR / 2)
    github.unreadable.add(8)
    github.pull(MISSED)
    await sweep.run()
    assert "missed push sweep skipped example/project#8" in caplog.text
    assert not _states(store, NEWER, pr_number=8)
    assert _states(store, MISSED) == _queued(has_posted=False)


async def test_a_commit_queued_halfway_is_queued_whole_by_the_next_sweep(
    store, github, sweep, monkeypatch, caplog
):
    _push(store, OLD)
    github.pull(MISSED)
    insert, roles = store._enqueue, []

    def fail_second(cur, **row):
        roles.append(row["role"])
        if len(roles) == 2:
            raise RuntimeError("database went away")
        return insert(cur, **row)

    monkeypatch.setattr(store, "_enqueue", fail_second)
    await sweep.run()
    assert "missed push sweep skipped example/project#7" in caplog.text
    assert len(roles) == 2
    assert not _states(store, MISSED)
    # The older commit keeps its place until the new one is queued.
    assert _states(store, OLD) == _queued(has_posted=False)

    await sweep.run()
    assert _states(store, MISSED) == _queued(has_posted=False)


async def test_one_instance_sweeps_at_a_time(store, github, sweep):
    await sweep.run()
    other = _sweep(store, github, "two")
    await other.run()
    assert github.lists == ["project"]
    sweep.release()
    await other.run()
    assert github.lists == ["project", "project"]


async def test_an_instance_of_an_older_release_hands_over(store, github, sweep):
    store.register_runner("one", "1.0")
    await sweep.run()
    store.register_runner("two", "2.0", time.time() + 5)
    await sweep.run()
    assert github.lists == ["project"]
    assert store.acquire_publication_lock(LOCK_KEY, "two", 60)


async def test_the_executor_sweeps_at_start_and_lets_go_when_it_stops(store, github, monkeypatch):
    github.pull(MISSED)
    monkeypatch.setattr(runner, "_app_auth", object())
    monkeypatch.setattr(runner.ReviewCheckPublisher, "kick", lambda self, auth: None)
    started = asyncio.Event()

    async def execute(store, job, reader_factory, **_kwargs):
        started.set()

    monkeypatch.setattr(runner, "execute_request", execute)
    executor = AutoReviewExecutor(store, github.reader)
    await executor.start()
    try:
        async with asyncio.timeout(10):
            await started.wait()
    finally:
        await executor.stop()
    assert store.acquire_publication_lock(LOCK_KEY, "another", 60)
