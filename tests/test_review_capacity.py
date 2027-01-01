"""The relay worker's limit on review calls, and what the queue offers a full worker."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, ConnectError, MockTransport, Request, Response

from mira.auto_review import capacity, routes, worker
from mira.auto_review.capacity import ReviewPlaces, review_limit
from mira.auto_review.store import AutoReviewStore
from tests.server_db import BACKENDS, app_database

GIB = 1024**3


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request) -> Iterator[AutoReviewStore]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "") as db:
        yield AutoReviewStore(db)


def _running(store: AutoReviewStore, number: int = 1) -> str:
    store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=number,
        head_sha="a" * 40,
        base_sha="b" * 40,
        installation_id=1,
    )
    job = store.claim_next("executor", lease_seconds=600, deadline_seconds=600)
    assert job is not None
    return job.id


def _call(store: AutoReviewStore, request_id: str, conversation: str = "", close=False) -> str:
    return store.create_work(
        request_id,
        prompt="" if close else "review",
        model="",
        timeout_seconds=60,
        conversation_id=conversation,
        close=close,
    )


def _item(work_id: str, conversation: str = "", request_id: str = "review", **extra) -> dict:
    body = {"prompt": work_id}
    if conversation:
        body["conversation_id"] = conversation
    return {"work_id": work_id, "request_id": request_id, "body": body, **extra}


# ── sizing ──


@pytest.mark.parametrize(
    ("memory", "expected"),
    [(64 * GIB, 32), (65_841_348 * 1024, 31), (3 * GIB, 1), (GIB, 1), (0, 1)],
)
def test_limit_follows_memory(monkeypatch, memory, expected):
    monkeypatch.delenv(capacity.ENV_REVIEW_LIMIT, raising=False)
    monkeypatch.setattr(capacity, "total_memory_bytes", lambda: memory)
    assert review_limit() == expected


@pytest.mark.parametrize(
    ("raw", "expected"), [("5", 5), (" 40 ", 40), ("0", 4), ("-2", 4), ("many", 4), ("", 4)]
)
def test_limit_override_must_be_a_positive_integer(monkeypatch, raw, expected):
    monkeypatch.setenv(capacity.ENV_REVIEW_LIMIT, raw)
    monkeypatch.setattr(capacity, "total_memory_bytes", lambda: 8 * GIB)
    assert review_limit() == expected


# ── counting ──


def test_places_count_processes_not_calls():
    places = ReviewPlaces(3, 600)
    places.start(_item("one-off"))
    places.start(_item("turn-1", "conv"))
    assert places.used() == 2
    places.finish("one-off")
    places.finish("turn-1")
    places.finish("turn-1")
    assert places.used() == 1  # the conversation's process still runs
    places.start(_item("turn-2", "conv"))
    assert places.used() == 1
    places.close("conv")
    assert places.used() == 1  # closed, but its call has not returned
    places.finish("turn-2")
    assert places.used() == 0


def test_standalone_calls_imports_and_closes_take_no_place():
    places = ReviewPlaces(1, 600)
    places.start(_item("judgment", request_id=""))
    places.start(_item("iw_1", kind="corpus_import"))
    places.start(
        {
            "work_id": "close",
            "request_id": "review",
            "body": {"conversation_id": "conv", "close": True},
        }
    )
    assert places.used() == 0


def test_idle_conversation_expires_but_a_busy_one_does_not():
    now = [0.0]
    places = ReviewPlaces(2, 600, monotonic=lambda: now[0])
    places.start(_item("turn", "busy"))
    places.start(_item("other", "idle"))
    places.finish("other")
    now[0] = 599
    assert places.used() == 2
    now[0] = 5000
    assert places.conversations() == ["busy"]
    places.finish("turn")
    now[0] = 5599
    assert places.used() == 1
    now[0] = 5600
    assert places.used() == 0


def test_a_dropped_connection_frees_the_conversation():
    places = ReviewPlaces(1, 600)
    places.start(_item("turn", "conv"))
    places.finish("turn", dropped=True)
    assert places.used() == 0


def test_logs_once_when_calls_wait_and_once_when_none_do(caplog):
    caplog.set_level(logging.INFO, logger="mira.auto_review.capacity")
    places = ReviewPlaces(1, 600)
    for number in range(3):
        places.start(_item(f"call-{number}"))
        assert places.poll_fields()["new_reviews"] is False
        places.nothing_offered()
        places.finish(f"call-{number}")
        assert places.poll_fields()["new_reviews"] is True
    assert len(caplog.records) == 1
    assert "places=1 limit=1 running=1 conversations=0" in caplog.text
    places.nothing_offered()
    places.nothing_offered()
    assert len(caplog.records) == 2


# ── what the queue offers a full worker ──


def test_full_worker_gets_only_work_that_needs_no_new_process(store):
    review = _running(store)
    new_call = _call(store, review)
    new_conversation = _call(store, review, "new")
    follow_up = _call(store, review, "held")
    close = _call(store, review, "held", close=True)
    judgment = _call(store, "")
    taken: list[str] = []
    while (
        work := store.claim_work("seat", tuple(taken), only_conversations=("held",))
    ) is not None:
        taken.append(work.id)
    assert taken == [follow_up, close, judgment]
    assert store.work_claim(new_call) == ("", 0)
    # With room again, the oldest waiting call is first.
    assert store.claim_work("seat", tuple(taken)).id == new_call
    assert store.claim_work("seat", (*taken, new_call)).id == new_conversation


def test_full_poll_renews_leases_and_keeps_the_review(store):
    review = _running(store)
    held = _call(store, review)
    start = store.get_work(held).created_at
    assert store.claim_work("seat", now=start).id == held
    waiting = _call(store, review)
    assert store.claim_work("seat", (held,), now=start + 20, only_conversations=()) is None
    assert store.work_claim(held) == ("seat", start + 50)
    # The full worker still counts as polling, so its review stays with it.
    assert store.claim_work("other", now=start + 40) is None
    assert store.claim_work("seat", (held,), now=start + 41).id == waiting


def test_waiting_calls_stay_in_the_queue_metrics(store):
    review = _running(store)
    waiting = _call(store, review)
    created = store.get_work(waiting).created_at
    assert store.claim_work("seat", only_conversations=()) is None
    snapshot = store.queue_snapshot(created + 30)
    assert snapshot.waiting_calls == 1
    assert snapshot.oldest_call_wait_seconds == pytest.approx(30)


# ── the worker against the real work routes ──


class _Relay:
    """A relay that holds every prompt until the test releases it."""

    def __init__(self, service: AsyncClient) -> None:
        self.service = service
        self.running: list[str] = []
        self.closed: list[str] = []
        self.peak = 0
        self.release: dict[str, asyncio.Event] = {}
        self.fail: set[str] = set()

    async def handle(self, request: Request) -> Response:
        if request.url.host == "source.test":
            return await self.service.request(
                request.method,
                request.url.path,
                headers=dict(request.headers),
                content=request.content,
            )
        body = json.loads(request.content)
        conversation = body.get("conversation_id")
        if body.get("close"):
            self.closed.append(conversation)
            return Response(200, json={"state": "closed", "conversation_id": conversation})
        prompt = body["prompt"]
        self.running.append(prompt)
        self.peak = max(self.peak, len(self.running))
        await self.release.setdefault(prompt, asyncio.Event()).wait()
        self.running.remove(prompt)
        if prompt in self.fail:
            raise ConnectError("relay is down")
        return Response(
            200,
            json={
                "text": "done",
                "actual_model": "model",
                **({"conversation": {"id": conversation, "opened": True}} if conversation else {}),
            },
        )


async def _until(check) -> None:
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.01)


@pytest.fixture
async def relay(store, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "secret")
    monkeypatch.setenv(capacity.ENV_REVIEW_LIMIT, "2")
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(worker, "PICKUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr(routes, "_store", lambda: store)
    monkeypatch.setattr(routes, "_import_store", lambda: None)
    app = FastAPI()

    @app.middleware("http")
    async def mark(request, call_next):
        request.state.auto_review_worker = True
        return await call_next(request)

    app.include_router(routes.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as service:
        fake = _Relay(service)
        async with AsyncClient(transport=MockTransport(fake.handle)) as client:
            task = asyncio.create_task(worker.run_worker(client=client))
            try:
                yield fake
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _prompt(store, request_id: str, prompt: str, conversation: str = "") -> str:
    return store.create_work(
        request_id, prompt=prompt, model="", timeout_seconds=60, conversation_id=conversation
    )


async def test_worker_never_runs_more_than_its_limit(store, relay):
    review = _running(store)
    calls = [_prompt(store, review, f"call-{number}") for number in range(5)]
    for number in range(5):
        expected = {f"call-{n}" for n in range(number, min(number + 2, 5))}
        await _until(lambda expected=expected: set(relay.running) == expected)
        relay.release.setdefault(f"call-{number}", asyncio.Event()).set()
    await _until(lambda: all(store.get_work(call).state == "answered" for call in calls))
    assert relay.peak == 2


async def test_full_worker_runs_follow_ups_judgments_and_closes(store, relay):
    review = _running(store)
    first = _prompt(store, review, "turn-1", "conv")
    _prompt(store, review, "one-off")
    await _until(lambda: len(relay.running) == 2)
    waiting = _prompt(store, review, "waiting")
    relay.release["turn-1"].set()
    await _until(lambda: store.get_work(first).state == "answered")
    _prompt(store, review, "turn-2", "conv")
    _prompt(store, "", "judgment")
    await _until(lambda: {"turn-2", "judgment"} <= set(relay.running))
    assert store.work_claim(waiting) == ("", 0)
    relay.release["turn-2"].set()
    await _until(lambda: "turn-2" not in relay.running)
    _call(store, review, "conv", close=True)
    await _until(lambda: "waiting" in relay.running)
    assert relay.closed == ["conv"]


async def test_lost_relay_connection_gives_the_place_back(store, relay):
    review = _running(store)
    relay.fail.add("turn")
    failed = _prompt(store, review, "turn", "conv")
    _prompt(store, review, "one-off")
    await _until(lambda: len(relay.running) == 2)
    _prompt(store, review, "next")
    relay.release["turn"].set()
    await _until(lambda: "next" in relay.running)
    assert store.get_work(failed).error_code == "workstation_outage"


async def test_conversation_of_an_ended_review_is_closed(store, relay):
    review = _running(store)
    turn = _prompt(store, review, "turn", "conv")
    other = _running(store, 2)
    _prompt(store, other, "one-off")
    await _until(lambda: len(relay.running) == 2)
    _prompt(store, other, "next")
    store.expire_work(turn)
    relay.release["turn"].set()
    await _until(lambda: "next" in relay.running)
    assert relay.closed == ["conv"]


async def test_worker_with_its_own_completer_has_no_limit(monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv(capacity.ENV_REVIEW_LIMIT, "1")
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.01)
    polls: list[dict] = []
    started: list[str] = []

    async def handle(request: Request) -> Response:
        polls.append(json.loads(request.content))
        work_id = next((f"c{n}" for n in range(3) if f"c{n}" not in polls[-1]["exclude"]), None)
        return Response(200, json=_item(work_id)) if work_id else Response(204)

    async def complete(body, _timeout):
        started.append(body["prompt"])
        await asyncio.Event().wait()

    async with AsyncClient(transport=MockTransport(handle)) as client:
        task = asyncio.create_task(
            worker.run_worker(client=client, source="http://local", complete=complete)
        )
        try:
            await _until(lambda: len(started) == 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert all(set(poll) == {"exclude", "import_capacity"} for poll in polls)
