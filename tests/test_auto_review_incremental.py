"""Pushes coalesce into one current-head review without reviewing old lines again."""

import asyncio
import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import MockTransport, Response

from mira.auto_review.config import review_preamble
from mira.auto_review.incremental import carry_findings
from mira.auto_review.poster import post_if_current
from mira.auto_review.result_codec import load_result
from mira.auto_review.runner import AutoReviewExecutor, execute_request
from mira.auto_review.store import AutoReviewStore
from mira.config import MiraConfig
from mira.core.engine import ReviewEngine
from mira.exceptions import StaleReviewError, UnanchoredReviewError
from mira.llm.kory import RouterTransportError
from mira.models import ReviewComment, ReviewResult, Severity
from mira.review_api import git_delta
from mira.review_api.snapshot import FrozenSnapshot, PullMeta, SnapshotError, SnapshotReader
from tests.review_render import rendered
from tests.server_db import BACKENDS, app_database

BASE = "0" * 40
HEADS = [str(i) * 40 for i in range(1, 5)]
FULL = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n x\n-y\n+z\n q\n"
DELTA = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n+new\n x\n-z\n+changed\n q\n"
OTHER = "diff --git a/other.py b/other.py\n--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n-old\n+base-change\n"


def finding(title, line, end=None, path="a.py"):
    return ReviewComment(path, line, end, Severity.WARNING, "bug", title, title, 0.95)


def frozen(head):
    return FrozenSnapshot(
        PullMeta(
            "example",
            "project",
            1,
            "change",
            "",
            "open",
            head,
            "feature",
            "example/project",
            BASE,
            "main",
            "https://github.com/example/project/pull/1",
            "author",
            1,
        ),
        BASE,
        FULL,
        ["a.py"],
    )


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "", admin_password="test") as db:
        monkeypatch.setattr("mira.dashboard.api._app_db", db)
        yield AutoReviewStore(db)


def enqueue(store, head):
    return store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=1,
        head_sha=head,
        base_sha=BASE,
        installation_id=1,
    )[0]


@pytest.mark.parametrize("failure", ["timeout", "workstation_outage"])
@pytest.mark.parametrize("outcome", ["posted", "exhausted", "superseded", "pull_failed"])
async def test_seat_failure_retries_same_head(store, monkeypatch, failure, outcome):
    clock = [time.time()]
    monkeypatch.setattr("mira.auto_review.store.time", SimpleNamespace(time=lambda: clock[0]))
    first = enqueue(store, HEADS[0])
    reader = SimpleNamespace(get_pull=AsyncMock(return_value=frozen(HEADS[0]).meta))
    monkeypatch.setattr("mira.auto_review.runner.capture", AsyncMock(return_value=frozen(HEADS[0])))
    error = RouterTransportError(f"seat worker reported {failure}", kind=failure)
    review = AsyncMock(side_effect=[error, ReviewResult()] if outcome == "posted" else error)
    writer = SimpleNamespace(post_review=AsyncMock(return_value=[]), last_review_id=17)
    monkeypatch.setattr("mira.auto_review.runner._posting_provider", lambda req: writer)

    async def run_next():
        job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
        assert job.id == first.id
        await execute_request(
            store,
            job,
            AsyncMock(return_value=reader),
            engine_factory=lambda *_: SimpleNamespace(review_snapshot=review, llm=None),
        )
        return store.get(job.id)

    queued = await run_next()
    assert queued.state == "queued"
    assert queued.seat_retry_count == 1
    assert queued.retry_at == clock[0] + 30
    assert failure in queued.error_message
    assert store.claim_next("early", lease_seconds=60, deadline_seconds=60) is None

    if outcome == "superseded":
        newer = enqueue(store, HEADS[1])
        clock[0] = queued.retry_at
        assert store.get(first.id).state == "superseded"
        assert store.claim_next("worker", lease_seconds=60, deadline_seconds=60).id == newer.id
        writer.post_review.assert_not_called()
        return

    clock[0] = queued.retry_at
    if outcome == "pull_failed":
        # GitHub unreadable on the retry uses a retry instead of skipping the head.
        reader.get_pull.side_effect = SnapshotError("github_unavailable", "GitHub unavailable")
        second = await run_next()
        assert second.state == "queued"
        assert second.seat_retry_count == 2
        assert second.retry_at == clock[0] + 60
        assert "pull_unavailable" in second.error_message
        assert review.await_count == 1
        writer.post_review.assert_not_called()
        return
    second = await run_next()
    if outcome == "posted":
        assert second.state == "posted"
        assert second.head_sha == first.head_sha
        writer.post_review.assert_awaited_once()
        return

    assert second.state == "queued"
    assert second.retry_at == clock[0] + 60
    clock[0] = second.retry_at
    exhausted = await run_next()
    assert exhausted.state == "skipped"
    assert exhausted.error_code == "seat_retry_exhausted"
    assert failure in exhausted.error_message
    assert exhausted.seat_retry_count == 2
    writer.post_review.assert_not_called()


@pytest.mark.parametrize(
    "outcome",
    [
        "adopt",
        "post",
        "lookup_failed",
        "head_changed",
        "pull_failed",
        "capture_failed",
        "diff_unavailable",
        "pr_not_found",
    ],
)
async def test_expired_posting_lease_recovers_without_duplicate(store, monkeypatch, outcome):
    enqueue(store, HEADS[0])
    original = store.claim_next("departing", lease_seconds=60, deadline_seconds=60)
    posting = asyncio.Event()

    async def interrupted_write(*args, **kwargs):
        posting.set()
        await asyncio.Future()

    task = asyncio.create_task(
        post_if_current(
            store,
            original.id,
            SimpleNamespace(post_review=interrupted_write),
            frozen(HEADS[0]).pr_info(),
            ReviewResult(summary="finished before shutdown"),
            HEADS[0],
            lease_owner=original.lease_owner,
        )
    )
    await asyncio.wait_for(posting.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not store.requeue_unposted(original.id, lease_owner=original.lease_owner)
    assert store.interrupt_expired(now=original.lease_expires_at + 1, grace_seconds=60) == 0
    assert store.interrupt_expired(now=original.lease_expires_at + 61, grace_seconds=60) == 1

    retry = store.claim_next("replacement", lease_seconds=60, deadline_seconds=60)
    assert retry.id == original.id
    assert retry.verify_pending_post
    assert load_result(retry.retry_result_json).summary == "finished before shutdown"
    assert not store.begin_post(original.id, lease_owner=original.lease_owner)
    assert not store.mark_posted(original.id, 17, lease_owner=original.lease_owner)
    lookup = AsyncMock(
        return_value=17 if outcome == "adopt" else None,
        # Even an error outside the usual transient GitHub codes cannot authorize a write.
        side_effect=RuntimeError("lookup unavailable") if outcome == "lookup_failed" else None,
    )
    writer = SimpleNamespace(
        find_review_with_marker=lookup, post_review=AsyncMock(return_value=[]), last_review_id=31
    )
    live_head = HEADS[1] if outcome == "head_changed" else HEADS[0]
    reader = SimpleNamespace(
        get_pull=AsyncMock(
            return_value=frozen(live_head).meta,
            side_effect=SnapshotError("github_unavailable", "GitHub unavailable")
            if outcome == "pull_failed"
            else SnapshotError("pr_not_found", "gone")
            if outcome == "pr_not_found"
            else None,
        )
    )
    snapshot = AsyncMock(
        return_value=frozen(HEADS[0]),
        side_effect=SnapshotError("github_unavailable", "unavailable")
        if outcome == "capture_failed"
        else SnapshotError("diff_unavailable", "missing base or head sha")
        if outcome == "diff_unavailable"
        else None,
    )
    monkeypatch.setattr("mira.auto_review.runner.capture", snapshot)
    monkeypatch.setattr("mira.auto_review.runner._posting_provider", lambda req: writer)
    engine_factory = MagicMock()
    await execute_request(
        store, retry, AsyncMock(return_value=reader), engine_factory=engine_factory
    )
    engine_factory.assert_not_called()
    final = store.get(retry.id)
    if outcome == "head_changed":
        assert final.state == "superseded"
        lookup.assert_not_called()
        writer.post_review.assert_not_called()
        assert (
            store.claim_next("replacement", lease_seconds=60, deadline_seconds=60).head_sha
            == live_head
        )
        return
    if outcome in {"pull_failed", "capture_failed"}:
        # GitHub could not be read: the saved review waits for a later attempt.
        lookup.assert_not_called()
        writer.post_review.assert_not_called()
        assert final.state == "queued" and final.verify_pending_post
        assert final.retry_at > time.time()
        assert final.post_attempts == retry.post_attempts + 1
        assert load_result(final.retry_result_json).summary == "finished before shutdown"
        return
    if outcome in {"diff_unavailable", "pr_not_found"}:
        # A failure that repeats on every attempt skips the head with its own
        # code instead of waiting out the transient retry window.
        lookup.assert_not_called()
        writer.post_review.assert_not_called()
        assert final.state == "skipped"
        assert final.error_code == outcome
        return

    lookup.assert_awaited_once()
    assert lookup.await_args.args[1] == review_preamble(HEADS[0], original.role)
    if outcome == "post":
        assert final.state == "posted" and final.posted_review_id == "31"
        writer.post_review.assert_awaited_once()
    else:
        writer.post_review.assert_not_called()
        if outcome == "adopt":
            assert final.state == "posted" and final.posted_review_id == "17"
        else:
            assert final.state == "queued" and final.verify_pending_post
            assert final.retry_at > time.time()


def test_changed_deleted_ranges_and_insertions_remap_survivors():
    old = ReviewResult(
        comments=[
            finding("keep before", 1),
            finding("drop modified", 2),
            finding("keep after", 3),
            finding("drop range", 1, 3),
            finding("drop file", 1, path="gone.py"),
        ]
    )
    result = carry_findings(old, DELTA, {"a.py"})
    assert [(c.title, c.line) for c in result.comments] == [("keep before", 2), ("keep after", 4)]
    assert [c.line for c in old.comments] == [1, 2, 3, 1, 1]


def test_renamed_file_keeps_unchanged_line():
    delta = "diff --git a/a.py b/b.py\nsimilarity index 100%\nrename from a.py\nrename to b.py\n"
    result = carry_findings(ReviewResult(comments=[finding("keep", 3)]), delta, {"b.py"})
    assert [(c.path, c.line) for c in result.comments] == [("b.py", 3)]


@pytest.mark.parametrize("push_count", [1, 2])
@pytest.mark.parametrize("rewrite", [False, True])
async def test_push_during_review_posts_once_on_latest(store, push_count, rewrite, caplog):
    caplog.set_level("INFO", logger="mira.auto_review.runner")
    enqueue(store, HEADS[0])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    current = HEADS[0]
    calls, posts, carried_sets = [], [], []
    reader = SimpleNamespace()
    reader.get_pull = AsyncMock(side_effect=lambda _number: frozen(current).meta)
    reader.freeze = AsyncMock(side_effect=lambda meta: frozen(meta.head_sha))

    async def delta(meta, previous, *, paths, previous_paths):
        assert paths == ["a.py"]
        assert previous_paths == ["a.py"]
        assert previous == HEADS[0]
        if rewrite:
            raise SnapshotError("rewritten_history/git_object_http_404", "cannot compare commits")
        return replace(frozen(meta.head_sha), diff_text=DELTA + OTHER)

    reader.incremental = AsyncMock(side_effect=delta)

    async def review(pr, diff, **kwargs):
        nonlocal current
        calls.append((pr.head_sha, diff))
        if len(calls) == 1:
            for i in range(push_count):
                current = HEADS[i + 1]
                enqueue(store, current)
            return ReviewResult(
                comments=[finding("survivor", 1), finding("changed", 2)], reviewed_paths=["a.py"]
            )
        carry = kwargs.get("previous_result")
        if rewrite:
            assert carry is None
            assert diff == FULL
        else:
            assert [(c.title, c.line) for c in carry.comments] == [("survivor", 2)]
            assert "other.py" not in diff
            assert diff == DELTA
            assert kwargs["full_diff_text"] == FULL
        carried_sets.append(carry)
        return ReviewResult(comments=(carry.comments if carry else []) + [finding("new issue", 3)])

    def factory(provider, transport):
        return SimpleNamespace(
            review_snapshot=review, llm=SimpleNamespace(close_conversations=AsyncMock())
        )

    async def post(db, request_id, pr, result, head):
        assert head == current
        assert db.begin_post(request_id)
        posts.append((head, result))
        db.mark_posted(request_id, 17)
        return 17

    await execute_request(
        store, job, AsyncMock(return_value=reader), engine_factory=factory, poster=post
    )
    assert len(calls) == 2
    assert [p[0] for p in posts] == [HEADS[push_count]]
    assert store.get(job.id).state == "superseded"
    posted = store.get_by_head("example", "project", 1, current)
    assert posted.state == "posted"
    if rewrite:
        assert (
            f"full fallback request={posted.id} reason=rewritten_history/git_object_http_404 "
            f"previous={HEADS[0]} head={current}" in caplog.text
        )
    else:
        assert "full fallback" not in caplog.text
    assert store.claim_next("other", lease_seconds=60, deadline_seconds=60) is None


async def test_push_during_post_preparation_reuses_finished_result(store):
    enqueue(store, HEADS[0])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    current = HEADS[0]
    reader = SimpleNamespace(
        get_pull=AsyncMock(side_effect=lambda n: frozen(current).meta),
        freeze=AsyncMock(side_effect=lambda meta: frozen(meta.head_sha)),
        incremental=AsyncMock(return_value=replace(frozen(HEADS[1]), diff_text=DELTA)),
    )
    reviews = AsyncMock(return_value=ReviewResult(comments=[finding("keep", 1)]))
    writer = SimpleNamespace(last_review_id=99)
    written = []

    async def write(*args, **kwargs):
        nonlocal current
        if not written:
            written.append("rejected")
            current = HEADS[1]
            enqueue(store, current)
            raise StaleReviewError("push before submission")
        written.append(args[1].commit_sha)
        return []

    writer.post_review = write

    async def post(db, request_id, pr, result, head):
        return await post_if_current(db, request_id, writer, pr, result, head)

    await execute_request(
        store,
        job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_: SimpleNamespace(
            review_snapshot=reviews, llm=SimpleNamespace(close_conversations=AsyncMock())
        ),
        poster=post,
    )
    assert written == ["rejected", HEADS[1]]
    assert reviews.await_count == 2
    assert store.get_by_head("example", "project", 1, HEADS[1]).state == "posted"


@pytest.mark.parametrize(
    ("comparison", "expected_reason"),
    [
        ("rewrite", "rewritten_history"),
        ("missing_patch", "compare_missing_patch"),
        ("file_limit", "compare_file_limit"),
        ("unavailable", "diff_unavailable"),
    ],
)
async def test_recovers_exact_delta(caplog, comparison, expected_reason):
    previous, head, old_blob, new_blob = HEADS
    unrelated = "a" * 40
    requests = []
    caplog.set_level("INFO", logger="mira.review_api.snapshot")

    def respond(request):
        endpoint, sha = request.url.path.rsplit("/", 2)[-2:]
        requests.append((endpoint, sha))
        if endpoint == "trees":
            return Response(
                200,
                json={
                    "tree": [
                        {
                            "path": "a.py",
                            "mode": "100644",
                            "sha": old_blob if sha == previous else new_blob,
                        },
                        {"path": "unchanged.py", "mode": "100644", "sha": unrelated},
                        {"path": "unrelated.py", "mode": "100644", "sha": sha},
                    ]
                },
            )
        if endpoint == "blobs":
            assert sha in (old_blob, new_blob)
            assert request.headers["accept"] == "application/vnd.github.raw+json"
            return Response(200, content=b"reviewed\n" if sha == old_blob else b"new version")
        if comparison == "unavailable":
            return Response(404)
        if comparison == "rewrite":
            return Response(200, json={"merge_base_commit": {"sha": BASE}, "files": []})
        files = [{"filename": "a.py"}] * (300 if comparison == "file_limit" else 1)
        return Response(200, json={"merge_base_commit": {"sha": previous}, "files": files})

    reader = SnapshotReader(
        "example", "project", AsyncMock(return_value="test-token"), transport=MockTransport(respond)
    )
    delta = await reader.incremental(frozen(head).meta, previous, paths=["a.py", "unchanged.py"])
    assert delta.merge_base_sha == previous
    assert delta.changed_paths == ["a.py"]
    assert "-reviewed\n+new version\n\\ No newline at end of file\n" in delta.diff_text
    assert [(kind, sha) for kind, sha in requests if kind != "compare"] == [
        ("trees", previous),
        ("trees", head),
        ("blobs", old_blob),
        ("blobs", new_blob),
    ]
    assert f"exact Git comparison recovered reason={expected_reason}" in caplog.text


async def test_recovered_patch_carries_findings_in_repeated_lines():
    old = b"repeated\n" * 250
    hunks = await git_delta._git_hunks(old, b"new\n" + old)
    assert [line for line in hunks.splitlines() if line.startswith(("+", "-"))] == ["+new"]
    patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n" + hunks
    carried = carry_findings(ReviewResult(comments=[finding("keep", 125)]), patch, {"a.py"})
    assert [comment.line for comment in carried.comments] == [126]


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_recovered_rename_keeps_a_finding_on_its_new_path(ambiguous):
    previous, head, blob, _ = HEADS

    def respond(request):
        if "/compare/" in request.url.path:
            return Response(200, json={"merge_base_commit": {"sha": BASE}, "files": []})
        assert "/trees/" in request.url.path
        names = ["a.py"] if request.url.path.endswith(previous) else ["b.py"]
        if ambiguous and names == ["b.py"]:
            names.append("c.py")
        return Response(
            200, json={"tree": [{"path": path, "mode": "100644", "sha": blob} for path in names]}
        )

    reader = SnapshotReader(
        "example", "project", AsyncMock(return_value="test-token"), transport=MockTransport(respond)
    )
    if ambiguous:
        with pytest.raises(SnapshotError) as exc:
            await reader.incremental(
                frozen(head).meta, previous, paths=["b.py", "c.py"], previous_paths=["a.py"]
            )
        assert exc.value.code == "rewritten_history/git_rename_unresolved"
        return
    delta = await reader.incremental(
        frozen(head).meta, previous, paths=["b.py"], previous_paths=["a.py"]
    )
    carried = carry_findings(
        ReviewResult(comments=[finding("keep", 12)]), delta.diff_text, {"b.py"}
    )
    assert [(comment.path, comment.line) for comment in carried.comments] == [("b.py", 12)]


async def test_timed_out_patch_worker_is_reaped(monkeypatch):
    create_process = asyncio.create_subprocess_exec
    started = asyncio.Event()
    deadline_ready = asyncio.get_running_loop().create_future()
    workers = []

    async def slow_process(*args, **kwargs):
        proc = await create_process(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
        workers.append(proc)
        started.set()
        return proc

    monkeypatch.setattr(git_delta.asyncio, "create_subprocess_exec", slow_process)

    async def compare():
        async with asyncio.timeout(None) as deadline:
            deadline_ready.set_result(deadline)
            await git_delta._git_hunks(b"old\n", b"new\n")

    task = asyncio.create_task(compare())
    deadline = await deadline_ready
    await asyncio.wait_for(started.wait(), 5)
    assert not task.done()
    deadline.reschedule(asyncio.get_running_loop().time())
    with pytest.raises(TimeoutError):
        await task
    assert workers[0].returncode is not None


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("missing", "git_object_http_404"),
        ("size", "git_object_size_limit"),
        ("timeout", "git_compare_timeout"),
    ],
)
async def test_recovery_failures_keep_the_full_review_fallback(monkeypatch, failure, reason):
    async def respond(request):
        if "/compare/" in request.url.path:
            return Response(200, json={"merge_base_commit": {"sha": BASE}, "files": []})
        if failure == "size":
            return Response(200, content=b"x" * 10)
        if failure == "timeout":
            await asyncio.sleep(1)
        return Response(404)

    reader = SnapshotReader(
        "example", "project", AsyncMock(return_value="test-token"), transport=MockTransport(respond)
    )
    if failure == "size":
        monkeypatch.setattr(git_delta, "_MAX_TREE_BYTES", 8)
    if failure == "timeout":
        monkeypatch.setattr(git_delta, "_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(SnapshotError) as exc:
        await reader.incremental(frozen(HEADS[1]).meta, HEADS[0], paths=["a.py"])
    assert exc.value.code == f"rewritten_history/{reason}"


async def test_third_concurrent_recovery_falls_back_without_downloading():
    two_started = asyncio.Event()
    resume = asyncio.Event()
    tree_requests = 0

    async def respond(request):
        nonlocal tree_requests
        if "/compare/" in request.url.path:
            return Response(200, json={"merge_base_commit": {"sha": BASE}, "files": []})
        tree_requests += 1
        if tree_requests == 2:
            two_started.set()
        await resume.wait()
        return Response(200, json={"tree": []})

    reader = SnapshotReader(
        "example", "project", AsyncMock(return_value="test-token"), transport=MockTransport(respond)
    )
    meta = frozen(HEADS[1]).meta
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(reader.incremental(meta, HEADS[0], paths=["a.py"]))
        second = tasks.create_task(reader.incremental(meta, HEADS[0], paths=["a.py"]))
        await asyncio.wait_for(two_started.wait(), 2)
        try:
            with pytest.raises(SnapshotError, match="Cannot recover") as exc:
                await reader.incremental(meta, HEADS[0], paths=["a.py"])
            assert exc.value.code == "rewritten_history/git_recovery_busy"
            assert tree_requests == 2
        finally:
            resume.set()
    assert first.result().diff_text == second.result().diff_text == ""
    assert (await reader.incremental(meta, HEADS[0], paths=["a.py"])).diff_text == ""


@pytest.mark.parametrize("delta", [FULL, ""])
async def test_final_check_and_summary_see_combined_findings(delta, tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    config = MiraConfig()
    config.review.code_context = False
    config.review.walkthrough = False
    config.review.security_pass = False
    config.review.agentic_tools = False
    config.review.osv_scan = False
    config.review.secrets_scan = False
    config.review.self_critique = True
    config.review.include_summary = True
    llm = MagicMock()
    llm.usage = {}
    llm.count_tokens.return_value = 10
    llm.review = AsyncMock(
        return_value=json.dumps(
            {
                "comments": [
                    {
                        "path": "a.py",
                        "line": 2,
                        "severity": "warning",
                        "category": "security",
                        "title": "SQL injection through unescaped input",
                        "body": "SQL injection through unescaped input",
                        "confidence": 0.95,
                    }
                ],
                "key_issues": [],
                "summary": "",
            }
        )
    )
    old = ReviewResult(comments=[finding("real retained defect", 1)], reviewed_paths=["a.py"])
    check = AsyncMock(side_effect=lambda llm, comments, **kwargs: comments)
    summary = AsyncMock(return_value="combined summary")
    monkeypatch.setattr("mira.core.engine.self_critique", check)
    monkeypatch.setattr("mira.core.engine.regenerate_summary", summary)
    engine = ReviewEngine(config=config, llm=llm, dry_run=True, registry_context=False)
    result = await engine.review_snapshot(
        frozen(HEADS[1]).pr_info(), delta, previous_result=old, full_diff_text=FULL
    )
    expected = {"real retained defect"}
    if delta:
        expected.add("SQL injection through unescaped input")
    assert {c.title for c in check.call_args.args[1]} == expected
    assert [f.path for f in check.call_args.kwargs["diff_files"]] == ["a.py"]
    assert {c.title for c in summary.call_args.args[1]} == expected
    assert result.summary == "combined summary"
    assert result.reviewed_paths == ["a.py"]


async def test_github_guard_checks_live_head_and_does_not_fall_back(monkeypatch):
    from github import GithubException

    from mira.providers.github import GitHubProvider

    provider = GitHubProvider("test-token")
    pull = MagicMock()
    pull.head.sha = HEADS[1]
    repo = MagicMock()
    repo.get_pull.return_value = pull
    client = MagicMock()
    client.get_repo.return_value = repo
    monkeypatch.setattr(provider, "_make_single_post_client", lambda _token: client)
    with pytest.raises(StaleReviewError):
        await provider.post_review(
            frozen(HEADS[0]).pr_info(),
            rendered(
                ReviewResult(), commit_sha=HEADS[0], heading="ready", require_current_head=True
            ),
        )
    pull.create_review.assert_not_called()
    pull.head.sha = HEADS[0]
    pull.create_review.side_effect = GithubException(422, {"message": "invalid line"})
    with pytest.raises(UnanchoredReviewError):
        await provider.post_review(
            frozen(HEADS[0]).pr_info(),
            rendered(
                ReviewResult(), commit_sha=HEADS[0], heading="ready", require_current_head=True
            ),
        )
    pull.create_review.assert_called_once()
    pull.create_review_comment.assert_not_called()


async def test_push_during_each_round_keeps_latest_request_lease(store):
    enqueue(store, HEADS[0])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    current = HEADS[0]
    reviewed, posts, advanced = [], [], []
    reader = SimpleNamespace(
        get_pull=AsyncMock(side_effect=lambda n: frozen(current).meta),
        freeze=AsyncMock(side_effect=lambda meta: frozen(meta.head_sha)),
        incremental=AsyncMock(
            side_effect=lambda meta, old, *, paths, previous_paths: replace(
                frozen(meta.head_sha), diff_text=""
            )
        ),
    )

    async def review(pr, diff, **kwargs):
        nonlocal current
        reviewed.append(pr.head_sha)
        if len(reviewed) < 3:
            current = HEADS[len(reviewed)]
            enqueue(store, current)
        if len(reviewed) > 1:
            assert diff == ""
            assert kwargs["previous_result"].comments[0].title == "persistent defect"
        return ReviewResult(comments=[finding("persistent defect", 1)])

    def changed(req):
        advanced.append(req.id)
        assert store.heartbeat(req.id, "worker", 60)

    async def post(db, request_id, pr, result, head):
        assert db.begin_post(request_id)
        posts.append(head)
        db.mark_posted(request_id, 21)
        return 21

    await execute_request(
        store,
        job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_: SimpleNamespace(
            review_snapshot=review, llm=SimpleNamespace(close_conversations=AsyncMock())
        ),
        poster=post,
        on_request_changed=changed,
    )
    assert reviewed == HEADS[:3]
    assert posts == [HEADS[2]]
    assert len(advanced) == 2
    assert store.get(advanced[-1]).state == "posted"


async def test_push_while_loading_next_snapshot_skips_intermediate_head(store):
    enqueue(store, HEADS[0])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    current = HEADS[0]
    reviewed, posted = [], []

    async def freeze(meta):
        nonlocal current
        if meta.head_sha == HEADS[1]:
            current = HEADS[2]
            enqueue(store, current)
        return frozen(meta.head_sha)

    async def review(pr, diff, **kwargs):
        nonlocal current
        reviewed.append(pr.head_sha)
        if len(reviewed) == 1:
            current = HEADS[1]
            enqueue(store, current)
        return ReviewResult(comments=[finding("retained", 1)])

    reader = SimpleNamespace(
        get_pull=AsyncMock(side_effect=lambda n: frozen(current).meta),
        freeze=freeze,
        incremental=AsyncMock(
            side_effect=lambda meta, old, *, paths, previous_paths: replace(
                frozen(meta.head_sha), diff_text=""
            )
        ),
    )

    async def post(db, request_id, pr, result, head):
        assert db.begin_post(request_id)
        db.mark_posted(request_id, 22)
        posted.append(head)
        return 22

    await execute_request(
        store,
        job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_: SimpleNamespace(
            review_snapshot=review, llm=SimpleNamespace(close_conversations=AsyncMock())
        ),
        poster=post,
    )
    assert reviewed == [HEADS[0], HEADS[2]]
    assert posted == [HEADS[2]]


async def test_cancellation_requeues_the_latest_active_head(store):
    import asyncio

    enqueue(store, HEADS[0])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    current = HEADS[0]

    async def review(pr, diff, **kwargs):
        nonlocal current
        if pr.head_sha == HEADS[0]:
            current = HEADS[1]
            enqueue(store, current)
            return ReviewResult()
        raise asyncio.CancelledError()

    reader = SimpleNamespace(
        get_pull=AsyncMock(side_effect=lambda n: frozen(current).meta),
        freeze=AsyncMock(side_effect=lambda meta: frozen(meta.head_sha)),
        incremental=AsyncMock(
            side_effect=lambda meta, old, *, paths, previous_paths: replace(
                frozen(meta.head_sha), diff_text=""
            )
        ),
    )
    with pytest.raises(asyncio.CancelledError):
        await execute_request(
            store,
            job,
            AsyncMock(return_value=reader),
            engine_factory=lambda *_: SimpleNamespace(
                review_snapshot=review, llm=SimpleNamespace(close_conversations=AsyncMock())
            ),
            poster=AsyncMock(),
        )
    assert store.get(job.id).state == "superseded"
    assert store.get_by_head("example", "project", 1, HEADS[1]).state == "queued"


@pytest.mark.parametrize(
    "cause", ["stale_queue", "pending", "missing", "attempt_bound", "time_bound"]
)
async def test_refused_post_terminates_without_duplicate_delivery(store, monkeypatch, cause):
    import asyncio
    import time

    import mira.auto_review.runner as runner

    monkeypatch.setattr(runner, "POST_RETRY_MAX_ATTEMPTS", 3, raising=False)
    monkeypatch.setattr(runner, "POST_RETRY_BACKOFF_SECONDS", 0.001, raising=False)
    monkeypatch.setattr(runner, "POST_RETRY_TIMEOUT_SECONDS", 1, raising=False)
    delays = []
    real_sleep = asyncio.sleep

    async def backoff(delay):
        delays.append(delay)
        await real_sleep(delay)

    monkeypatch.setattr(runner.asyncio, "sleep", backoff)
    clock = [time.monotonic()]
    if cause == "time_bound":
        monkeypatch.setattr(
            runner, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0])
        )
    enqueue(store, HEADS[1])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    older = enqueue(store, HEADS[0]) if cause == "stale_queue" else None
    if cause == "pending":
        assert store.begin_post(job.id)
    reader = SimpleNamespace(get_pull=AsyncMock(return_value=frozen(HEADS[1]).meta))
    posts = []

    async def write(*args, **kwargs):
        posts.append(args[1].commit_sha)
        return []

    writer = SimpleNamespace(post_review=write, last_review_id=31)

    async def post(db, request_id, pr, result, head):
        if cause == "attempt_bound":
            return None
        if cause == "time_bound":
            clock[0] += 2
            return None
        if cause == "missing":
            with db._cursor() as cur:
                cur.execute("DELETE FROM auto_review_requests WHERE id = ?", (request_id,))
            return None
        return await post_if_current(db, request_id, writer, pr, result, head)

    monkeypatch.setattr(runner, "capture", AsyncMock(return_value=frozen(HEADS[1])))
    await asyncio.wait_for(
        execute_request(
            store,
            job,
            AsyncMock(return_value=reader),
            engine_factory=lambda *_: SimpleNamespace(
                review_snapshot=AsyncMock(return_value=ReviewResult(summary="ready")),
                llm=SimpleNamespace(close_conversations=AsyncMock()),
            ),
            poster=post,
        ),
        timeout=1,
    )
    assert reader.get_pull.await_count <= 3
    assert len(posts) <= 1
    assert all(head == HEADS[1] for head in posts)
    final = store.get(job.id)
    if cause == "stale_queue":
        assert posts == [HEADS[1]]
        assert store.get(older.id).state == "superseded"
        assert final.state == "posted"
    elif cause == "pending":
        assert final.state == "running"
        assert final.posted_review_id == "pending"
        assert posts == []
    elif cause == "missing":
        assert final is None
        assert delays == []
        assert reader.get_pull.await_count == 1
    else:
        assert final.state == "skipped"
        assert final.error_code == "post_retry_exhausted"
        assert "posting" in final.error_message.lower()
        assert reader.get_pull.await_count == (3 if cause == "attempt_bound" else 1)
        assert delays == ([0.001, 0.002] if cause == "attempt_bound" else [])


async def test_lagging_head_read_can_adopt_a_discarded_queue_row(store, monkeypatch):
    import mira.auto_review.runner as runner

    monkeypatch.setattr(runner, "POST_RETRY_BACKOFF_SECONDS", 0.001)
    enqueue(store, HEADS[0])
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    newer = enqueue(store, HEADS[1])
    # The first API read lags the push; the final provider check sees it.
    heads = iter([HEADS[0], HEADS[1], HEADS[1]])
    reader = SimpleNamespace(
        get_pull=AsyncMock(side_effect=lambda n: frozen(next(heads)).meta),
        freeze=AsyncMock(side_effect=lambda meta: frozen(meta.head_sha)),
        incremental=AsyncMock(return_value=replace(frozen(HEADS[1]), diff_text=DELTA)),
    )
    monkeypatch.setattr(runner, "capture", AsyncMock(return_value=frozen(HEADS[0])))
    posts = []

    async def write(*args, **kwargs):
        if args[1].commit_sha == HEADS[0]:
            assert store.get(newer.id).state == "superseded"
            raise StaleReviewError("head advanced")
        posts.append(args[1].commit_sha)
        return []

    writer = SimpleNamespace(post_review=write, last_review_id=33)

    async def post(db, request_id, pr, result, head):
        return await post_if_current(db, request_id, writer, pr, result, head)

    await execute_request(
        store,
        job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_: SimpleNamespace(
            review_snapshot=AsyncMock(return_value=ReviewResult(summary="ready")),
            llm=SimpleNamespace(close_conversations=AsyncMock()),
        ),
        poster=post,
    )
    assert reader.get_pull.await_count == 3
    assert posts == [HEADS[1]]
    assert store.get(newer.id).state == "posted"


async def test_executor_expires_lease_on_abandoned_reservation(store, monkeypatch):
    executor = AutoReviewExecutor(store, AsyncMock())
    enqueue(store, HEADS[0])
    job = store.claim_next(executor.worker_id, lease_seconds=600, deadline_seconds=600)
    assert store.begin_post(job.id, lease_owner=executor.worker_id)

    async def leave_reservation(*args, **kwargs):
        return None

    monkeypatch.setattr("mira.auto_review.runner.execute_request", leave_reservation)
    await executor._run(job)
    left = store.get(job.id)
    assert left.state == "running" and left.posted_review_id == "pending"
    assert left.lease_expires_at <= time.time()
    # The sweep can now verify the GitHub outcome instead of waiting out the lease.
    assert store.interrupt_expired(now=time.time() + 1) == 1
    assert store.get(job.id).verify_pending_post


async def test_executor_keeps_lease_without_reservation(store, monkeypatch):
    executor = AutoReviewExecutor(store, AsyncMock())
    enqueue(store, HEADS[0])
    job = store.claim_next(executor.worker_id, lease_seconds=600, deadline_seconds=600)

    async def stay_running(*args, **kwargs):
        return None

    monkeypatch.setattr("mira.auto_review.runner.execute_request", stay_running)
    await executor._run(job)
    assert store.get(job.id).lease_expires_at > time.time() + 500
