"""Import worker admission, leases, priority, and traced completion contracts."""

import asyncio
import json
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from mira.auto_review import routes
from mira.auto_review.store import AutoReviewStore
from mira.llm.kory import RouterTransportError
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB, is_unique_violation
from mira.registry.decision_llm import EXTRACTOR, DecisionClassifier
from mira.registry.import_work import ImportWorkStore
from mira.registry.imports import ImportRuns
from mira.registry.migrations import available
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import SERVERS, app_database, server_url


@pytest.fixture(params=["sqlite", *SERVERS])
def queue(tmp_path_factory, monkeypatch, request):
    with rp.policy():
        monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
        url = server_url(request.param) if request.param != "sqlite" else ""
        # Share SQLite too, so local tests exercise the same isolation contract as CI.
        registry = Registry(
            RegistryDB(
                url=url or None, path=str(tmp_path_factory.getbasetemp() / "import-work-shared.db")
            )
        )
        run = ImportRuns(registry).start(
            rp.operator(),
            source_system="git",
            stream="repository:acme/widgets",
            importer="repository-history",
            importer_version="1",
            scope={},
            extractor=EXTRACTOR,
            extractor_model="grok-4.7",
        )
        # Match the fixture's admitted repository rather than an organization default.
        policy = rp.manifest()
        repo = policy["repositories"][0]["full_name"]
        registry.db.execute(
            "UPDATE registry_import_runs SET stream = ? WHERE run_id = ?",
            ("repository:" + repo, run["run_id"]),
        )
        try:
            yield ImportWorkStore(registry), run
        finally:
            # Postgres cases share a disposable database. A revoked-admission
            # test deliberately leaves a lease, which must not block later cases.
            registry.db.execute(
                "DELETE FROM registry_import_work WHERE run_id = ?", (run["run_id"],)
            )
            registry.db.execute(
                "DELETE FROM registry_import_runs WHERE run_id = ?", (run["run_id"],)
            )
            registry.db.close()


def enqueue(queue, **body):
    store, run = queue
    return store.enqueue(
        run["run_id"],
        rp.CORPUS,
        {"prompt": "classify inert evidence", "model": "grok-4.7", "timeout_seconds": 10, **body},
        time.time() + 100,
    )


def test_admission_rechecked_for_poll_and_answer(queue):
    store, run = queue
    work_id = enqueue(queue)
    item = store.claim()
    rp.install(None)
    assert not store.answer(item["work_id"], {"text": "secret", "actual_model": "grok-4.7"})
    assert store.claim() is None
    assert store.get(work_id)["result_json"] == "{}"


def test_session_worker_claim_requires_listed_subject(queue):
    from mira.registry.access import AccessDenied

    store, run = queue
    subject = "owner@example.com"
    store.db.execute(
        "UPDATE registry_import_runs SET source_system = 'session_history', stream = ? WHERE run_id = ?",
        (f"session:{subject}", run["run_id"]),
    )
    with pytest.raises(AccessDenied):
        enqueue(queue)
    rp.install(rp.manifest(session_subjects=[subject]))
    work_id = enqueue(queue)
    assert store.claim()["work_id"] == f"{work_id}:1"
    rp.install(rp.manifest(session_subjects=["other@example.com"]))
    assert store.claim() is None
    assert not store.answer(f"{work_id}:1", {"text": "discarded after revocation"})


def test_other_corpus_and_non_import_parent_refused(queue):
    store, run = queue
    from mira.registry.access import AccessDenied

    with pytest.raises(AccessDenied):
        store.enqueue(
            run["run_id"],
            "other",
            {"prompt": "x", "model": "grok-4.7", "timeout_seconds": 10},
            time.time() + 60,
        )
    store.db.execute(
        "UPDATE registry_import_runs SET stream = 'arbitrary' WHERE run_id = ?", (run["run_id"],)
    )
    with pytest.raises(AccessDenied):
        enqueue(queue)


def test_timeout_requeues_once_and_fences_late_result(queue):
    store, _ = queue
    work_id = enqueue(queue)
    first = store.claim()
    assert store.claim() is None
    store.db.execute("UPDATE registry_import_work SET lease_until = 0 WHERE id = ?", (work_id,))
    second = store.claim()
    assert second["work_id"] != first["work_id"]
    assert not store.answer(first["work_id"], {"text": "late", "actual_model": "grok-4.7"})
    store.db.execute("UPDATE registry_import_work SET lease_until = 0 WHERE id = ?", (work_id,))
    assert store.claim() is None
    assert store.get(work_id)["state"] == "failed"
    assert store.get(work_id)["error_code"] == "timeout"


def test_worker_reported_timeout_requeues_only_once(queue):
    store, _ = queue
    work_id = enqueue(queue)
    assert store.answer(store.claim()["work_id"], {"error": "timeout"})
    assert store.get(work_id)["state"] == "pending"
    assert store.answer(store.claim()["work_id"], {"error": "timeout"})
    assert store.get(work_id)["state"] == "failed"


def test_workstation_outage_is_not_requeued(queue):
    store, _ = queue
    work_id = enqueue(queue)
    detail = "relay connection reset by peer"
    assert store.answer(
        store.claim()["work_id"],
        {"error": "workstation_outage", "detail": detail, "actual_model": "unknown"},
    )
    row = store.get(work_id)
    assert row["state"] == "failed"
    assert row["error_code"] == "workstation_outage"
    assert json.loads(row["result_json"])["detail"] == detail
    assert store.claim() is None


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ("timeout", "timeout"),
        ("workstation_outage", "workstation_outage"),
        ("model_mismatch", "router_failed"),
        ("seat_exhausted", "router_failed"),
    ],
)
async def test_worker_failure_kind_and_detail_reach_the_waiter(queue, monkeypatch, error, kind):
    monkeypatch.setattr("mira.registry.import_work.POLL_SECONDS", 0.01)
    store, run = queue
    body = {"prompt": "x", "model": "grok-4.7", "timeout_seconds": 10}
    if error == "timeout":
        subject = "owner@example.com"
        rp.install(rp.manifest(session_subjects=[subject]))
        store.db.execute(
            "UPDATE registry_import_runs SET source_system = 'session_history', stream = ? WHERE run_id = ?",
            (f"session:{subject}", run["run_id"]),
        )
        body["allow_model_fallback"] = True
    detail = "relay connection reset by peer"
    transport = store.transport(run["run_id"], rp.CORPUS, lambda: time.monotonic() + 30)

    async def answer():
        for _ in range(100):
            item = store.claim()
            if item:
                assert store.answer(
                    item["work_id"],
                    {"error": error, "detail": detail, "actual_model": "unknown"},
                )
                if error != "timeout" or item["work_id"].endswith(":2"):
                    return
            await asyncio.sleep(0.01)
        pytest.fail("import work was not enqueued")

    waiter = asyncio.create_task(answer())
    with pytest.raises(RouterTransportError) as caught:
        await transport({"body": body, "timeout": 10})
    await waiter
    assert caught.value.kind == kind
    assert f"import worker: {error}" in str(caught.value)
    assert detail in str(caught.value)


async def test_complete_item_keeps_http_and_transport_detail():
    from mira.auto_review.worker import _complete_item, relay_completer

    async def recorded(fail):
        captured = {}

        def handle(request):
            if request.url.path.endswith("llm-complete"):
                return fail()
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={})

        item = {"work_id": "iw_detail:1", "body": {"prompt": "classify"}, "timeout_seconds": 10}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await _complete_item(
                client, "https://source.test", relay_completer(client, "https://relay.test"), item
            )
        return captured["body"]

    def connect_error():
        raise httpx.ConnectError("relay connection reset by peer")

    transport_body = await recorded(connect_error)
    assert transport_body["error"] == "workstation_outage"
    assert transport_body["detail"] == "ConnectError: relay connection reset by peer"

    def http_error():
        return httpx.Response(
            503,
            json={
                "state": "workstation_outage",
                "error": "workstation_outage",
                "detail": "relay connection reset by peer",
            },
        )

    http_body = await recorded(http_error)
    assert http_body["error"] == "workstation_outage"
    assert http_body["detail"] == "http 503: relay connection reset by peer"


async def test_no_worker_deadline_is_visible(queue):
    store, run = queue
    transport = store.transport(run["run_id"], rp.CORPUS, lambda: time.monotonic() - 1)
    with pytest.raises(RouterTransportError, match="no_worker_before_deadline"):
        await transport(
            {"body": {"prompt": "x", "model": "grok-4.7", "timeout_seconds": 10}, "timeout": 10}
        )


@pytest.fixture
def app_settings(monkeypatch):
    """Keep the import turn out of the app database the test modules share."""
    kept = {}
    db = SimpleNamespace(get_setting=kept.get, set_setting=kept.__setitem__)
    monkeypatch.setattr(routes, "_db", lambda: db)


@pytest.mark.usefixtures("app_settings")
async def test_routes_review_first_opt_in_and_no_unadmitted_answers(queue, monkeypatch):
    store, run = queue
    work_id = enqueue(queue)
    review = SimpleNamespace(
        id="aw_review",
        request_id="review",
        is_close=False,
        seat_body=lambda: {"prompt": "review"},
        timeout_seconds=10,
        created_at=time.time(),
    )
    reviews = SimpleNamespace(
        claim_work=lambda worker, exclude=(), **_pool: review, get_work=lambda _: None
    )
    monkeypatch.setattr(routes, "_store", lambda: reviews)
    monkeypatch.setattr(routes, "_import_store", lambda: store)
    app = FastAPI()

    @app.middleware("http")
    async def worker(request, call_next):
        request.state.auto_review_worker = True
        return await call_next(request)

    app.include_router(routes.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/auto-review/work?import_capacity=1")
        assert response.json()["work_id"] == "aw_review"
        reviews.claim_work = lambda worker, exclude=(), **_pool: None
        assert (await client.get("/api/auto-review/work")).status_code == 204
        item = (await client.get("/api/auto-review/work?import_capacity=1")).json()
        assert item["kind"] == "corpus_import"
        assert (await client.get("/api/auto-review/work?import_capacity=1")).status_code == 204
        rp.install(None)
        response = await client.post(
            "/api/auto-review/work/" + item["work_id"],
            json={"text": "private", "actual_model": "grok-4.7"},
        )
        assert response.status_code == 409
        assert store.get(work_id)["result_json"] == "{}"


@pytest.mark.usefixtures("app_settings")
async def test_route_keeps_worker_detail_on_an_import_failure(queue, monkeypatch):
    store, _run = queue
    work_id = enqueue(queue)
    reviews = SimpleNamespace(
        claim_work=lambda worker, exclude=(), **_pool: None, get_work=lambda _: None
    )
    monkeypatch.setattr(routes, "_store", lambda: reviews)
    monkeypatch.setattr(routes, "_import_store", lambda: store)
    app = FastAPI()

    @app.middleware("http")
    async def worker(request, call_next):
        request.state.auto_review_worker = True
        return await call_next(request)

    app.include_router(routes.router)
    detail = "http 502: model grok-9 is not routeable"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        item = (await client.get("/api/auto-review/work?import_capacity=1")).json()
        response = await client.post(
            "/api/auto-review/work/" + item["work_id"],
            json={"error": "workstation_outage", "actual_model": "unknown", "detail": detail},
        )
    assert response.status_code == 200
    row = store.get(work_id)
    assert row["error_code"] == "workstation_outage"
    assert json.loads(row["result_json"])["detail"] == detail


@pytest.mark.usefixtures("app_settings")
async def test_in_flight_review_does_not_block_an_import_claim(queue, monkeypatch):
    store, _run = queue
    work_id = enqueue(queue)
    review = SimpleNamespace(
        id="aw_review",
        request_id="review",
        is_close=False,
        seat_body=lambda: {"prompt": "review"},
        timeout_seconds=10,
        created_at=time.time(),
    )

    def next_pending(worker, exclude=(), **_pool):
        if "aw_review" in exclude:
            return None
        return review

    reviews = SimpleNamespace(claim_work=next_pending, get_work=lambda _: None)
    monkeypatch.setattr(routes, "_store", lambda: reviews)
    monkeypatch.setattr(routes, "_import_store", lambda: store)
    app = FastAPI()

    @app.middleware("http")
    async def worker(request, call_next):
        request.state.auto_review_worker = True
        return await call_next(request)

    app.include_router(routes.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/auto-review/work", params={"import_capacity": 1})
        assert response.status_code == 200
        assert response.json()["work_id"] == "aw_review"
        assert store.get(work_id)["state"] == "pending"
        response = await client.get("/api/auto-review/work", params={"exclude": "aw_review"})
        assert response.status_code == 204
        assert store.get(work_id)["state"] == "pending"
        item = (
            await client.get(
                "/api/auto-review/work",
                params={"exclude": "aw_review", "import_capacity": 1},
            )
        ).json()
        assert item["kind"] == "corpus_import"
        assert store.get(work_id)["state"] == "leased"
        response = await client.get(
            "/api/auto-review/work",
            params={"exclude": "aw_review", "import_capacity": 1},
        )
        assert response.status_code == 204


@pytest.fixture
async def busy(queue, tmp_path, monkeypatch):
    """Polls against a review queue that never empties, unless a test empties it."""
    imports, _run = queue
    kind = "sqlite" if not imports.db.server else "mysql" if imports.db.mysql else "postgres"
    with app_database(kind, str(tmp_path / "app.db")) as db:
        reviews = AutoReviewStore(db)
        reviews.enqueue(
            platform="github",
            owner="example",
            repo="project",
            pr_number=1,
            head_sha="a" * 40,
            base_sha="b" * 40,
            installation_id=1,
        )
        job = reviews.claim_next("executor", lease_seconds=600, deadline_seconds=600)
        monkeypatch.setattr("mira.dashboard.api._app_db", db)
        monkeypatch.setattr(routes, "_store", lambda: reviews)
        monkeypatch.setattr(routes, "_import_store", lambda: imports)
        app = FastAPI()

        @app.middleware("http")
        async def worker(request, call_next):
            request.state.auto_review_worker = True
            return await call_next(request)

        app.include_router(routes.router)

        def review(**fields):
            return reviews.create_work(
                job.id, prompt="review", model="", timeout_seconds=1800, **fields
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def poll(*running, import_capacity=1):
                response = await client.post(
                    "/api/auto-review/work",
                    json={"exclude": list(running), "import_capacity": import_capacity},
                )
                return response.json()["work_id"] if response.status_code == 200 else None

            yield SimpleNamespace(
                poll=poll, review=review, reviews=reviews, imports=imports, client=client
            )


def _age(store, work_id, seconds):
    store.db.execute(
        "UPDATE registry_import_work SET created_at = ? WHERE id = ?",
        (time.time() - seconds, work_id),
    )


async def test_failed_supersession_lookup_leaves_the_import_unclaimed(queue, busy, monkeypatch):
    store, _ = queue
    work_id = enqueue(queue)

    def unreadable(*_args):
        raise RuntimeError("could not check superseded work")

    monkeypatch.setattr(busy.reviews, "superseded_work", unreadable)
    with pytest.raises(RuntimeError, match="could not check superseded work"):
        await busy.poll("aw_previous", import_capacity=1)

    row = store.get(work_id)
    assert (row["state"], row["attempt"]) == ("pending", 0)


async def test_failed_supersession_lookup_preserves_heartbeat_renewal(busy, monkeypatch):
    running = busy.review()
    assert await busy.poll() == running
    cutoff = time.time()
    with busy.reviews._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_work SET claim_expires_at = ? WHERE id = ?", (cutoff, running)
        )

    def unreadable(*_args):
        raise RuntimeError("could not check superseded work")

    monkeypatch.setattr(busy.reviews, "superseded_work", unreadable)
    with pytest.raises(RuntimeError, match="could not check superseded work"):
        await busy.client.post("/api/auto-review/work", json={"exclude": [running], "claim": False})

    _owner, expires_at = busy.reviews.work_claim(running)
    assert expires_at > cutoff


async def test_an_overdue_import_goes_ahead_of_a_full_review_queue(queue, busy):
    for _ in range(3):
        busy.review()
    work_id = enqueue(queue)
    _age(busy.imports, work_id, routes.IMPORT_WAIT_SECONDS)
    assert await busy.poll() == f"{work_id}:1"


async def test_a_fresh_import_waits_behind_reviews(queue, busy):
    first, second = busy.review(), busy.review()
    work_id = enqueue(queue)
    _age(busy.imports, work_id, routes.IMPORT_WAIT_SECONDS - 5)
    assert await busy.poll() == first
    assert await busy.poll(first) == second
    assert await busy.poll(first, second) == f"{work_id}:1"


async def test_a_waiting_review_goes_out_between_two_overdue_imports(queue, busy):
    reviews = [busy.review() for _ in range(2)]
    imports = [enqueue(queue) for _ in range(3)]
    for age, work_id in zip((300, 250, 200), imports, strict=True):
        _age(busy.imports, work_id, age)
    order = []
    for _ in range(5):
        item = await busy.poll(*(name for name in order if name.startswith("aw_")))
        order.append(item)
        if item.startswith("iw_"):
            assert busy.imports.answer(item, {"text": "{}", "actual_model": "grok-4.7"})
    first, second, third = (f"{work_id}:1" for work_id in imports)
    assert order == [first, reviews[0], second, reviews[1], third]


async def test_an_import_sent_to_an_idle_worker_counts_as_a_turn(queue, busy):
    first, second = enqueue(queue), enqueue(queue)
    assert await busy.poll() == f"{first}:1"
    assert busy.imports.answer(f"{first}:1", {"text": "{}", "actual_model": "grok-4.7"})
    _age(busy.imports, second, 300)
    review = busy.review()
    assert await busy.poll() == review
    assert await busy.poll(review) == f"{second}:1"


async def test_closing_a_conversation_is_not_the_review_between_two_imports(queue, busy):
    first, second = enqueue(queue), enqueue(queue)
    assert await busy.poll() == f"{first}:1"
    assert busy.imports.answer(f"{first}:1", {"text": "{}", "actual_model": "grok-4.7"})
    _age(busy.imports, second, 300)
    close = busy.review(conversation_id="conv", close=True)
    review = busy.review()
    assert await busy.poll() == close
    assert await busy.poll(close) == review


async def test_a_review_claimed_before_an_import_does_not_end_its_turn(queue, busy, monkeypatch):
    first, second = enqueue(queue), enqueue(queue)
    earlier, waiting = busy.review(), busy.review()
    claim_work = busy.reviews.claim_work

    def claim_then_another_instance_sends_an_import(*args, **kwargs):
        monkeypatch.setattr(busy.reviews, "claim_work", claim_work)
        work = claim_work(*args, **kwargs)
        assert routes._claim_import(busy.imports, "")["work_id"] == f"{first}:1"
        return work

    monkeypatch.setattr(busy.reviews, "claim_work", claim_then_another_instance_sends_an_import)
    assert await busy.poll() == earlier
    assert busy.imports.answer(f"{first}:1", {"text": "{}", "actual_model": "grok-4.7"})
    _age(busy.imports, second, 300)
    assert await busy.poll(earlier) == waiting
    assert await busy.poll(earlier, waiting) == f"{second}:1"


async def test_a_poll_that_missed_another_import_sends_the_review(queue, busy, monkeypatch):
    first, second = enqueue(queue), enqueue(queue)
    _age(busy.imports, first, 400)
    _age(busy.imports, second, 300)
    review = busy.review()
    claim = busy.imports.claim

    def claim_after_another_instance():
        # The other instance's import goes out and is answered before this claim.
        monkeypatch.setattr(busy.imports, "claim", claim)
        assert routes._claim_import(busy.imports, "")["work_id"] == f"{first}:1"
        assert busy.imports.answer(f"{first}:1", {"text": "{}", "actual_model": "grok-4.7"})
        return claim()

    monkeypatch.setattr(busy.imports, "claim", claim_after_another_instance)
    assert await busy.poll() == review
    row = busy.imports.get(second)
    assert (row["state"], row["attempt"]) == ("pending", 0)
    assert await busy.poll(review) == f"{second}:1"


@pytest.mark.parametrize("step", ["admitted", "claim"])
async def test_a_busy_registry_does_not_hold_a_review(queue, busy, monkeypatch, step):
    _age(busy.imports, enqueue(queue), 300)
    review = busy.review()

    def refuse(*_):
        raise RegistryBusy

    monkeypatch.setattr(busy.imports, step, refuse)
    assert await busy.poll() == review


async def test_an_import_whose_turn_cannot_be_recorded_is_put_back(queue, busy, monkeypatch):
    work_id = enqueue(queue)
    _age(busy.imports, work_id, 300)
    review = busy.review()

    def refuse(*_):
        raise RuntimeError("settings are read-only")

    with monkeypatch.context() as patch:
        patch.setattr(busy.reviews._db, "set_setting", refuse)
        assert await busy.poll() == review
    row = busy.imports.get(work_id)
    assert (row["state"], row["attempt"]) == ("pending", 0)
    assert await busy.poll(review) == f"{work_id}:1"


async def test_a_claimed_import_is_not_sent_once_its_decision_is_personal(queue, busy, monkeypatch):
    """The decision becomes Personal after the claim commits and before the reply."""
    store, run = queue
    db, oid = store.db, "dec_00000000c1a1"
    db.execute(
        "INSERT INTO registry_decisions (id, title, scope) VALUES (?, 'Ours', 'org')", (oid,)
    )
    try:
        body = {"prompt": "what it says", "model": "grok-4.7", "timeout_seconds": 10}
        work_id = store.enqueue(run["run_id"], rp.CORPUS, body, time.time() + 100, [oid])
        record = busy.reviews._db.set_setting

        def meanwhile(*args):
            db.execute(
                "UPDATE registry_decisions SET scope = 'personal', scope_owner = 'pat' WHERE id = ?",
                (oid,),
            )
            return record(*args)

        monkeypatch.setattr(busy.reviews._db, "set_setting", meanwhile)
        assert await busy.poll() is None
        assert (store.get(work_id)["state"], store.get(work_id)["attempt"]) == ("pending", 0)
        # The next claim ends it and erases the text.
        assert await busy.poll() is None
        row = store.get(work_id)
        assert (row["state"], row["error_code"]) == ("failed", "became_personal")
        assert "what it says" not in row["body_json"]
    finally:
        db.execute("DELETE FROM registry_decisions WHERE id = ?", (oid,))


@pytest.mark.parametrize("cause", ["admission", "error", "lease", "deadline"])
async def test_import_handoff_returns_an_unsent_claim(queue, busy, monkeypatch, cause):
    store, run = queue
    work_id = enqueue(queue)
    sending = store.sending

    @contextmanager
    def interrupted(wire_id):
        if cause == "error":
            raise RuntimeError("connection lost before handoff")
        if cause == "admission":
            store.db.execute(
                "UPDATE registry_import_runs SET status = 'failed' WHERE run_id = ?",
                (run["run_id"],),
            )
        else:
            column = "lease_until" if cause == "lease" else "deadline_at"
            store.db.execute(
                f"UPDATE registry_import_work SET {column} = ? WHERE id = ?",  # noqa: S608
                (time.time() - 1, work_id),
            )
        with sending(wire_id) as deadline:
            yield deadline

    monkeypatch.setattr(store, "sending", interrupted)
    reply = await busy.client.post("/api/auto-review/work", json={"import_capacity": 1})
    assert reply.status_code == 204
    row = store.get(work_id)
    assert (row["state"], row["attempt"]) == ("pending", 0)


async def test_expired_import_response_cannot_deliver_a_prompt(queue):
    store, _ = queue
    work_id = enqueue(queue)
    response = routes._ImportResponse(store, store.claim())
    reached_body = asyncio.Event()
    sent = []

    async def send(message):
        if message["type"] == "http.response.body":
            reached_body.set()
            await asyncio.Future()
        sent.append(message)

    with closing(store.db.sibling()) as db:
        next_store = ImportWorkStore(Registry(db))
        store.db.execute(
            "UPDATE registry_import_work SET lease_until = ? WHERE id = ?",
            (time.time() + 1, work_id),
        )
        task = asyncio.create_task(response({"type": "http"}, None, send))
        await asyncio.wait_for(reached_body.wait(), timeout=3)
        with pytest.raises(TimeoutError):
            await task
        next_item = await asyncio.to_thread(next_store.claim)
    assert [message["type"] for message in sent] == ["http.response.start"]
    assert next_item["work_id"] == f"{work_id}:2"


@pytest.mark.parametrize("expiry", ["policy", "operator", "headers", "cancelled"])
async def test_import_returns_claim_if_headers_fail_before_prompt(queue, monkeypatch, expiry):
    from mira.registry import import_work

    store, _ = queue
    work_id = enqueue(queue)
    response = routes._ImportResponse(store, store.claim())
    policy = import_work.current_policy()
    wall, monotonic = time.time(), time.monotonic()
    if expiry in ("policy", "operator"):
        deadline = wall + 1.0
        if expiry == "policy":
            policy = replace(policy, expires_at=deadline)
        else:
            grants = tuple(
                replace(member, expires_at=deadline) for member in policy.import_operators
            )
            policy = replace(policy, import_operators=grants)
        monkeypatch.setattr(import_work, "current_policy", lambda _now: policy)
        clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: monotonic)
        monkeypatch.setattr(import_work, "time", clock)
        monkeypatch.setattr(routes, "time", clock)
        with store.sending(response.work_id) as expires_at:
            assert expires_at == monotonic + 1.0

    offered = []

    async def send(message):
        nonlocal wall, monotonic
        offered.append(message["type"])
        if expiry == "headers":
            raise OSError("client disconnected before headers")
        if expiry == "cancelled":
            raise asyncio.CancelledError
        wall += 1.5
        monotonic += 1.5

    expected = {"headers": OSError, "cancelled": asyncio.CancelledError}.get(expiry, TimeoutError)
    with pytest.raises(expected):
        await response({"type": "http"}, None, send)
    assert offered == ["http.response.start"]
    row = store.get(work_id)
    assert (row["state"], row["attempt"]) == ("pending", 0)


async def test_cancelling_import_request_twice_waits_for_claim_cleanup(queue, monkeypatch):
    store, _ = queue
    work_id = enqueue(queue)
    response = routes._ImportResponse(store, store.claim())
    reached_headers = asyncio.Event()
    cleaning_up = asyncio.Event()
    finish_cleanup = threading.Event()
    loop = asyncio.get_running_loop()
    hand_back = store.hand_back

    def paused_hand_back(wire_id):
        loop.call_soon_threadsafe(cleaning_up.set)
        assert finish_cleanup.wait(timeout=5), "test never released the claim cleanup"
        hand_back(wire_id)

    monkeypatch.setattr(store, "hand_back", paused_hand_back)

    async def send(message):
        assert message["type"] == "http.response.start"
        reached_headers.set()
        await asyncio.Future()

    task = asyncio.create_task(response({"type": "http"}, None, send))
    try:
        await asyncio.wait_for(reached_headers.wait(), timeout=3)
        task.cancel()
        await asyncio.wait_for(cleaning_up.wait(), timeout=3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish_cleanup.set()
        if not task.done() and not task.cancelling():
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    row = store.get(work_id)
    assert (row["state"], row["attempt"]) == ("pending", 0)


async def test_import_deadline_does_not_extend_when_wall_clock_sampling_pauses(queue, monkeypatch):
    from mira.registry import import_work

    store, _ = queue
    work_id = enqueue(queue)
    response = routes._ImportResponse(store, store.claim())
    wall, monotonic = time.time(), time.monotonic()
    policy = replace(import_work.current_policy(), expires_at=wall + 1.0)

    def wall_time():
        nonlocal monotonic
        monotonic += 1.5
        return wall

    monkeypatch.setattr(import_work, "current_policy", lambda _now: policy)
    monkeypatch.setattr(
        import_work, "time", SimpleNamespace(time=wall_time, monotonic=lambda: monotonic)
    )
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: monotonic))
    messages = []

    async def send(message):
        messages.append(message)

    await response({"type": "http"}, None, send)
    assert messages[0]["status"] == 204
    assert messages[-1]["body"] == b""
    assert store.get(work_id)["attempt"] == 0


async def test_import_response_locks_its_run_without_holding_the_claim_lock(queue, monkeypatch):
    from mira.registry.import_work import _CLAIM_LOCK

    store, run = queue
    if not store.db.server:
        pytest.skip("SQLite holds the write lock for both operations")
    monkeypatch.setattr(routes, "IMPORT_SEND_SECONDS", 8.0)
    enqueue(queue)
    response = routes._ImportResponse(store, store.claim())
    reached_body = asyncio.Event()
    resume_body = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.body":
            reached_body.set()
            await resume_body.wait()

    with closing(store.db.sibling()) as db:
        db.limit_lock_waits(0.15)
        other = ImportWorkStore(Registry(db))

        def stop_run():
            with db.transaction():
                db.execute(
                    "UPDATE registry_import_runs SET status = 'incomplete' WHERE run_id = ?",
                    (run["run_id"],),
                )

        def poll():
            with db.transaction():
                db.execute("SELECT pg_advisory_xact_lock(?)", (_CLAIM_LOCK,))
            return other.claim()

        task = asyncio.create_task(response({"type": "http"}, None, send))
        try:
            await asyncio.wait_for(reached_body.wait(), timeout=3)
            with pytest.raises(RegistryBusy):
                await asyncio.to_thread(stop_run)
            assert await asyncio.wait_for(asyncio.to_thread(poll), timeout=2) is None
            assert not task.done()
        finally:
            resume_body.set()
            await task
        stop_run()
        assert not other.admitted(store.get(response.work_id.partition(":")[0]))


async def test_an_import_whose_worker_was_lost_is_overdue_too(queue, busy):
    work_id = enqueue(queue)
    _age(busy.imports, work_id, 300)
    assert await busy.poll() == f"{work_id}:1"
    first = busy.review()
    assert await busy.poll() == first
    busy.review()
    busy.imports.db.execute(
        "UPDATE registry_import_work SET lease_until = 1 WHERE id = ?", (work_id,)
    )
    assert await busy.poll(first) == f"{work_id}:2"


async def test_an_overdue_import_keeps_the_claims_on_running_reviews(queue, busy):
    running = busy.review()
    assert await busy.poll() == running
    busy.review()
    with busy.reviews._cursor() as cur:
        cur.execute("UPDATE auto_review_work SET claim_expires_at = 1 WHERE id = ?", (running,))
    work_id = enqueue(queue)
    _age(busy.imports, work_id, 300)
    assert await busy.poll(running) == f"{work_id}:1"
    with busy.reviews._cursor() as cur:
        cur.execute("SELECT claim_expires_at FROM auto_review_work WHERE id = ?", (running,))
        assert cur.fetchone()[0] > time.time()


async def test_an_overdue_import_needs_import_capacity_and_admission(queue, busy):
    first, second = busy.review(), busy.review()
    _age(busy.imports, enqueue(queue), 300)
    assert await busy.poll(import_capacity=0) == first
    rp.install(None)
    assert await busy.poll(first) == second


async def test_worker_reserves_review_capacity_during_import(monkeypatch):
    from mira.auto_review.worker import run_worker

    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "synthetic")
    monkeypatch.setattr("mira.auto_review.worker.POLL_SECONDS", 0.001)
    import_started = asyncio.Event()
    review_started = asyncio.Event()
    release = asyncio.Event()
    polls = 0

    async def handle(request):
        nonlocal polls
        if request.url.path == "/api/auto-review/work":
            polls += 1
            body = json.loads(request.content)
            if polls == 1:
                assert body["import_capacity"] == 1
                return httpx.Response(
                    200,
                    json={
                        "work_id": "iw_one:1",
                        "kind": "corpus_import",
                        "body": {"prompt": "import"},
                        "timeout_seconds": 10,
                    },
                )
            if polls == 2:
                assert body["import_capacity"] == 0
                assert body["exclude"] == ["iw_one:1"]
                return httpx.Response(
                    200,
                    json={"work_id": "aw_one", "body": {"prompt": "review"}, "timeout_seconds": 10},
                )
            return httpx.Response(204)
        if request.url.path.endswith("llm-complete"):
            prompt = json.loads(request.content)["prompt"]
            if prompt == "import":
                import_started.set()
            else:
                review_started.set()
            await release.wait()
            return httpx.Response(200, json={"text": "ok", "actual_model": "grok-4.7"})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        task = asyncio.create_task(run_worker(client=client))
        try:
            await asyncio.wait_for(import_started.wait(), 2)
            await asyncio.wait_for(review_started.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("supplied", "scenario", "expected_calls"),
    [
        (False, "pinned", 1),
        (True, "pinned", 1),
        (False, "workstation_outage", 2),
        (False, "other_model", 1),
        (False, "seat_exhausted", 2),
        (False, "persistent_outage", 7),
        (False, "short_deadline", 2),
    ],
)
async def test_classifier_worker_transport_keeps_required_tracing(
    queue, monkeypatch, supplied, scenario, expected_calls
):
    from mira.registry.decision_passages import Passage

    store, run = queue
    fallback = scenario in {"other_model", "seat_exhausted", "persistent_outage", "short_deadline"}
    if fallback:
        subject = "owner@example.com"
        rp.install(rp.manifest(session_subjects=[subject]))
        store.db.execute(
            "UPDATE registry_import_runs SET source_system = 'session_history', stream = ? WHERE run_id = ?",
            (f"session:{subject}", run["run_id"]),
        )
    monkeypatch.setenv("REGISTRY_EXTRACTION_TRANSPORT", "worker")
    monkeypatch.delenv("MIRA_KORY_URL", raising=False)
    monkeypatch.setattr("mira.registry.import_work.POLL_SECONDS", 0.01)
    traced_models = []

    async def trace(call, **kwargs):
        assert kwargs["metadata"]["requested_model"] == "grok-4.7"
        result = await call()
        traced_models.append(result["model"])
        return result

    monkeypatch.setattr("mira.llm.kory._shared_tracer", lambda: trace)
    from mira.config import LLMConfig
    from mira.llm.kory import KoryProvider

    async def refuse(_request):
        pytest.fail("supplied transport bypassed import admission")

    provider = (
        KoryProvider(LLMConfig(model="grok-4.7"), transport=refuse, tracer=trace, relay=False)
        if supplied
        else None
    )
    classifier = DecisionClassifier(
        store.registry,
        corpus_id=rp.CORPUS,
        model="grok-4.7",
        provider=provider,
        allow_model_fallback=fallback,
    )
    classifier.import_run_id = run["run_id"]
    # A deadline shorter than the first backoff still reaches the unpinned attempt.
    classifier.deadline = time.monotonic() + (3 if scenario == "short_deadline" else 180)
    classifier.validate_configuration()
    sleep = asyncio.sleep

    async def skip_backoff(delay):
        await sleep(0 if delay >= 5 else delay)

    monkeypatch.setattr("mira.registry.decision_llm.asyncio.sleep", skip_backoff)

    actual_model = "grok-4.6" if fallback else "grok-4.7"

    async def answer():
        attempts = 0
        for _ in range(300):
            item = store.claim()
            if not item:
                await asyncio.sleep(0.01)
                continue
            attempts += 1
            if fallback and attempts > 1:
                assert item["body"]["model"] == "auto"
                assert item["body"]["requested_model"] == "grok-4.7"
            else:
                assert item["body"]["model"] == "grok-4.7"
            if attempts < expected_calls:
                error = (
                    "seat_exhausted"
                    if scenario in {"seat_exhausted", "short_deadline"}
                    else "workstation_outage"
                )
                assert store.answer(item["work_id"], {"error": error})
                continue
            text = json.dumps(
                {
                    "results": [
                        {
                            "id": "0",
                            "is_decision": False,
                            "statement": "",
                            "quote": "",
                            "rationale": "",
                            "confidence": 0.8,
                        }
                    ]
                }
            )
            assert store.answer(item["work_id"], {"text": text, "actual_model": actual_model})
            return
        pytest.fail("classifier did not enqueue")

    classification = classifier._classify_batch([Passage(0, 30, "Use one pool because capacity.")])
    result, _ = await asyncio.gather(classification, answer())
    assert len(result) == 1
    assert traced_models == [actual_model]
    assert classifier.stats["llm_calls"] == expected_calls
    assert next(iter(result.values()))["actual_model"] == actual_model


def test_slack_work_admission_checks_current_channel(queue):
    store, run = queue
    channel = "CEXAMPLE"
    rp.install(rp.manifest(slack_channels=[channel]))
    store.db.execute(
        "UPDATE registry_import_runs SET source_system = 'slack', stream = ? WHERE run_id = ?",
        (f"{rp.CORPUS}:TEXAMPLE:{channel}", run["run_id"]),
    )
    assert enqueue(queue).startswith("iw_")
    rp.install(rp.manifest(slack_channels=[]))
    from mira.registry.access import AccessDenied

    with pytest.raises(AccessDenied):
        enqueue(queue)


def test_concurrent_claims_have_one_winner(queue):
    """Each worker holds its own registry connection; one claim wins."""
    store, _run = queue
    work_id = enqueue(queue)
    db = store.db
    workers = [ImportWorkStore(Registry(RegistryDB(url=db._url, path=db._path))) for _ in range(4)]
    barrier = threading.Barrier(len(workers))
    results: list = []

    def claim(worker: ImportWorkStore) -> None:
        barrier.wait()
        results.append(worker.claim())

    threads = [threading.Thread(target=claim, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        assert winners[0]["work_id"] == f"{work_id}:1"
    finally:
        for w in workers:
            w.db.close()


@pytest.mark.parametrize("queue", SERVERS, indirect=True)
def test_a_claim_and_an_ancestry_check_do_not_block_each_other(queue):
    store, _ = queue
    other = Registry(RegistryDB(url=store.db._url, migrate_schema=False))
    other.db.limit_lock_waits(0.5)
    try:
        work_id = enqueue(queue)
        with store.registry._ancestry_guard():
            item = ImportWorkStore(other).claim()
        assert item["work_id"] == f"{work_id}:1"
        store.hand_back(item["work_id"])
        with store.db.transaction():
            assert store.claim()
            with other._ancestry_guard():
                pass
    finally:
        other.db.close()


@pytest.mark.parametrize("queue", SERVERS, indirect=True)
def test_a_claim_under_the_former_key_cannot_lease_a_second_item(queue):
    """A release from before the claim had its own key runs beside this one."""
    store, _ = queue
    enqueue(queue)
    taken = enqueue(queue, prompt="second")
    former = RegistryDB(url=store.db._url, migrate_schema=False)
    claimed: list = []
    claimer = threading.Thread(target=lambda: claimed.append(store.claim()))
    try:
        with former.transaction():
            former.execute("SELECT pg_advisory_xact_lock(?)", (1282_5002,))
            # A real claim's lease ends later; an expired one would be taken back.
            former.execute(
                "UPDATE registry_import_work SET state = 'leased', attempt = 1, lease_until = ? "
                "WHERE id = ?",
                (time.time() + 60, taken),
            )
            claimer.start()
            # It cannot see the open lease, and it waits for this transaction:
            # PostgreSQL at the index, MySQL at the locked row or the index.
            claimer.join(1)
            assert claimer.is_alive()
        claimer.join(20)
        assert claimed == [None]
        rows = store.db.execute("SELECT id FROM registry_import_work WHERE state = 'leased'")
        assert [r[0] for r in rows] == [taken]
    finally:
        former.close()


def test_the_lease_index_migration_returns_extra_leases(queue):
    store, _ = queue
    ids = sorted([enqueue(queue), enqueue(queue, prompt="second")])
    (migration,) = [m for m in available() if m.name == "one_import_lease"]
    if store.db.mysql:
        # There the index is a generated column and two indexes; drop all three.
        with store.db._conn.raw.cursor() as cur:
            cur.execute(
                "ALTER TABLE registry_import_work "
                "DROP INDEX registry_import_work_one_lease, "
                "DROP INDEX registry_import_work_one_lease_lookup, "
                "DROP COLUMN mira_ux_registry_import_work_one_lease"
            )
    else:
        store.db.execute("DROP INDEX registry_import_work_one_lease")
    store.db.execute("UPDATE registry_import_work SET state = 'leased'")
    for _ in range(2):
        for statement in migration.statements():
            store.db.execute(statement)
    rows = store.db.execute("SELECT id, state FROM registry_import_work ORDER BY id")
    assert rows == [(ids[0], "leased"), (ids[1], "pending")]
    with pytest.raises(Exception) as refused:
        store.db.execute("UPDATE registry_import_work SET state = 'leased'")
    assert is_unique_violation(refused.value)
