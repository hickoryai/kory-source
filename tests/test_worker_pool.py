"""HAI-16422: one pool for reviews and dispatched tickets.

Every workstation, account and number here is synthetic.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import closing, nullcontext
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

import mira.auto_review.store as store_module
from mira.auto_review import runner
from mira.auto_review import worker as seat_worker
from mira.auto_review.reviewer_routing import prompt_models
from mira.auto_review.routes import router as review_router
from mira.auto_review.store import MAX_INTERRUPTIONS, AutoReviewStore
from mira.config import LLMConfig
from mira.core.passes import agentic_review_loop
from mira.dashboard.auth import ASSOCIATION_HEADER
from mira.dashboard.db import AppDatabase
from mira.llm.kory import KoryProvider, RouterTransportError
from mira.registry import worker_pool as pool
from mira.registry import workstation_pool as wp
from mira.registry.agent_network import AgentNetwork
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests.server_db import BACKENDS, fresh_database
from tests.test_agent_network import source  # noqa: F401 - fixture
from tests.test_decision_registry import Clock

REPO = "example/service"
TOKEN = "shared-seat-token"
LINE = "[router: skill=review-pr, prefer=opus|sol]\nreview this"


# ── reports ─────────────────────────────────────────────────────────────


def window(percent, *, kind="session", scope=None):
    return {
        "id": f"{kind}-{scope}",
        "percent": percent,
        "scope": scope,
        "reserve_kind": kind,
    }


def account(*windows, models=("opus-9",), reserve=None, signed_in=True, name="one"):
    return {
        "provider": "example",
        "id": name,
        "signed_in": signed_in,
        "models": list(models),
        "reserve": reserve or {},
        "windows": list(windows),
    }


def report(*accounts, session=0, week=0, read_at=1):
    return wp.parse_report(
        {
            "version": 1,
            "read_at": read_at,
            "overall": {
                "session": None if session is None else {"percent": session},
                "week": None if week is None else {"percent": week},
            },
            "accounts": list(accounts),
        }
    )


def box(name, used=None, *, dedicated=False, reserve=50, **fields):
    """A box whose one opus account has ``used`` percent used, or no reading."""
    return pool.Box(
        id=name,
        dedicated=dedicated,
        reserve=0 if dedicated else reserve,
        report=None if used is None else report(account(window(used)), session=used, week=used),
        **fields,
    )


def chosen(boxes, *models):
    choice = pool.choose(boxes, models)
    return choice and (choice.box.id, choice.model)


# ── selection ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("models", [(), ("opus",)])
def test_the_box_with_the_most_room_is_chosen(models):
    model = models[0] if models else pool.AUTO
    # 20% used with a 50% reserve is 30 points of room.
    assert pool.room(box("a", 20), model) == 30
    assert pool.room(box("d", 20, dedicated=True), model) == 80
    assert chosen([box("d", 60, dedicated=True), box("a", 20)], *models) == ("d", model)
    assert chosen([box("d", 80, dedicated=True), box("a", 20)], *models) == ("a", model)
    assert chosen([box("d", 100, dedicated=True), box("a", 50)], *models) is None


def test_ties_go_to_the_dedicated_pool_then_to_the_least_recent():
    dedicated = box("z", 70, dedicated=True)
    early, late = box("b", 20, last_job_at=5), box("a", 20, last_job_at=9)
    assert chosen([late, early, dedicated], "opus") == ("z", "opus")
    assert chosen([late, early], "opus") == ("b", "opus")


def test_ten_reviews_do_not_all_land_on_one_box():
    boxes = {"d": box("d", 60, dedicated=True), "a": box("a", 15)}
    taken = []
    for _ in range(10):
        name, _model = chosen(boxes.values(), "opus")
        taken.append(name)
        boxes[name] = replace(boxes[name], started=boxes[name].started + 1)
    assert {name: taken.count(name) for name in boxes} == {"d": 6, "a": 4}
    assert taken[:2] == ["d", "d"]


def test_the_next_model_is_used_only_when_no_box_has_room_for_the_first():
    full, free = window(99), window(10)
    a = replace(
        box("a", 0), report=report(account(full), account(free, models=["x-sol"], name="2"))
    )
    assert chosen([a], "opus", "sol") == ("a", "sol")
    assert chosen([a, box("b", 45)], "opus", "sol") == ("b", "opus")
    assert chosen([a], "opus") is None
    assert chosen([a], "grok") is None


@pytest.mark.parametrize(("used", "room"), [(49, 1), (50, 0), (51, -1)])
def test_a_box_exactly_at_the_line_is_not_chosen(used, room):
    assert pool.room(box("a", used), "opus") == pool.room(box("a", used)) == room
    assert (chosen([box("a", used)], "opus") is not None) == (room > 0)


def test_the_weekly_and_single_model_limits_count():
    def found(*windows, model="opus", **fields):
        reading = report(account(*windows, models=["opus-9", "sonnet-9"], **fields))
        return pool.room(replace(box("a", 0), report=reading), model)

    session, week = window(10), window(30, kind="weekly")
    assert found(session, week) == 20
    assert found(session, week, window(45, kind="weekly", scope="Opus")) == 5
    # Another model's limit does not count. One Source cannot read does.
    assert found(session, week, window(99, kind="weekly", scope="Sonnet")) == 20
    assert found(session, week, window(99, kind="weekly", scope="Sonnet"), model="opus-9") == 20
    assert found(session, week, window(45, kind="weekly", scope="special")) == 5
    # Money spent is not a plan limit.
    meter = {**window(99), "id": "spend", "reserve_kind": None}
    assert found(session, meter) == 40
    # The larger reserve wins, for each kind of window.
    assert found(session, week, reserve={"session": 80}) == 10
    assert found(session, week, reserve={"weekly": 20}) == 20


def test_only_a_signed_in_account_that_serves_the_model_counts():
    out = account(window(0), signed_in=False, name="out")
    reading = report(out, account(window(30)), account(window(10), name="best"))
    assert pool.room(replace(box("a", 0), report=reading), "opus") == 40
    assert pool.room(replace(box("a", 0), report=report(out)), "opus") == 0
    dedicated = replace(
        box("d", 0, dedicated=True), report=report(account(window(30), reserve={"session": 25}))
    )
    assert pool.room(dedicated, "opus") == 45


def test_a_missing_reading_and_a_full_reserve():
    for models in ((), ("opus",)):
        assert chosen([box("a")], *models) is None
        assert chosen([box("a", 0, reserve=100)], *models) is None
        # A dedicated box works without a reading, after every known room.
        assert chosen([box("d", dedicated=True)], *models) == ("d", pool.AUTO)
        assert chosen([box("d", dedicated=True), box("a", 49)], *models)[0] == "a"
    for reading in (report(session=None), report(week=None)):
        assert pool.room(replace(box("a", 0), report=reading)) is None


def test_the_models_come_from_what_the_router_follows():
    assert prompt_models(LINE, "") == prompt_models(LINE, "auto") == ("opus", "sol")
    assert prompt_models(LINE, "exact-model") == ("exact-model",)
    assert prompt_models("text\n" + LINE, "") == ()
    assert prompt_models("[router: skill=review-pr]\nx", "auto") == ()


@pytest.mark.parametrize(
    ("change", "allowed"),
    [
        ({}, True),
        ({"owner_login": "Author"}, False),
        ({"owner_login": ""}, False),
        ({"owner": ""}, False),
        ({"repositories": frozenset()}, False),
    ],
)
def test_the_author_and_repository_rules_fail_closed(change, allowed):
    known = replace(box("a", 0), owner="p", owner_login="reviewer", repositories=frozenset({REPO}))
    assert pool.may_review(replace(known, **change), REPO, "author") is allowed
    assert pool.may_review(replace(known, dedicated=True, **change), REPO, "author")
    for unknown in ("", " ", "helper[bot]"):
        assert not pool.may_review(known, REPO, unknown)


# ── boxes on a real registry ────────────────────────────────────────────


def join(net, owner, *, used=None, repo=REPO, free=4, reserve=None):
    """Register, connect and check in one box. Returns its id and its token."""
    actor = Actor("agent", f"relay-{owner}", owner=owner)
    made = net.workstations.register(actor, {"name": f"box of {owner}"})
    joined = {
        "id": made["workstation_id"],
        "connection": net.workstations.connect(actor, made["workstation_id"], made["secret"])[
            "connection_id"
        ],
    }
    if reserve is not None:
        wp.set_reserve(
            net.workstations, owner, is_admin=False, workstation_id=joined["id"], percent=reserve
        )
    return read(net, joined, used, repo=repo, free=free)


def read(net, joined, used=None, *, repo=REPO, free=4):
    frame = {"repositories": [{"key": repo}], "capacity": {"free": free, "total": 4}}
    if used is not None:
        frame["headroom"] = {
            "version": 1,
            "read_at": net.clock(),
            "overall": {"session": {"percent": used}, "week": {"percent": used}},
            "accounts": [account(window(used))],
        }
    ready = net.workstations.checkin(joined["id"], joined["connection"], frame)
    return {**joined, "token": ready["association"]["token"]}


def queue_review(store, number=1, *, author="author", prompt=LINE, role="opinion"):
    """A running review with one waiting call. Returns the review and the call id."""
    head = f"{number:040x}"
    review, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="service",
        pr_number=number,
        head_sha=head,
        base_sha="0" * 40,
        installation_id=1,
        role=role,
    )
    assert store.claim_next("executor", lease_seconds=9000, deadline_seconds=60).id == review.id
    if author is not None:
        store.set_author(review.id, author)
    return review.id, call(store, review.id, prompt=prompt)


def call(store, review_id, *, prompt=LINE, **fields):
    return store.create_work(review_id, prompt=prompt, model="", timeout_seconds=1800, **fields)


@pytest.fixture
def fleet(source, monkeypatch):  # noqa: F811
    """The service with both databases, one clock, and helpers to poll as a box."""
    monkeypatch.setattr("mira.dashboard.api._app_db", source.db)
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", TOKEN)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: source.clock.now))
    source.client.app.include_router(review_router)
    source.members.update({"ann", "ben", "dee"})
    for person, login in (("ann", "ann-gh"), ("ben", "ben-gh")):
        pool.set_github_login(source.net.workstations, person, login, by="admin")

    def headers(who):
        if isinstance(who, dict):
            return {ASSOCIATION_HEADER: who["token"]}
        return {"Authorization": f"Bearer {TOKEN}", "X-Kory-Source-Worker": who}

    claims = {}

    def poll(who, **body):
        answer = source.client.post("/api/auto-review/work", headers=headers(who), json=body)
        assert answer.status_code in (200, 204), answer.text
        if answer.status_code == 204:
            return None
        offer = answer.json()
        if isinstance(who, dict):
            claims[who["id"], offer["work_id"]] = offer["claim_id"]
        return offer

    def post(who, path, body):
        if isinstance(who, dict):
            # A box sends the newest claim it was given, unless the test names one.
            held = claims.get((who["id"], path.split("/")[0]), "")
            body = {"claim_id": held, **body}
        return source.client.post(f"/api/auto-review/work/{path}", headers=headers(who), json=body)

    return SimpleNamespace(
        net=source.net,
        clock=source.clock,
        db=source.db,
        client=source.client,
        store=AutoReviewStore(source.db),
        poll=poll,
        post=post,
        dedicate=lambda *boxes: monkeypatch.setenv(
            wp.DEDICATED_ENV, ",".join(b["id"] for b in boxes)
        ),
    )


ANSWER = {"text": "done", "actual_model": "example"}


def test_everything_stays_on_the_shared_token_until_a_box_reports(fleet):
    ann = join(fleet.net, "ann")
    for number in range(1, 4):
        _, work = queue_review(fleet.store, number)
        assert fleet.poll(ann) is None
        offer = fleet.poll("w1")
        assert offer["work_id"] == work
        assert set(offer) == {
            "work_id", "request_id", "close", "body", "timeout_seconds", "queue_wait_seconds",
        }  # fmt: skip
        assert fleet.post("w1", work, ANSWER).status_code == 200


def test_a_box_with_known_room_comes_before_a_pool_without_a_reading(fleet):
    ann = join(fleet.net, "ann", used=20)
    review, work = queue_review(fleet.store)
    assert fleet.poll(ann)["work_id"] == work
    again = call(fleet.store, review)
    # Later calls stay on that box, and the review counts once.
    assert fleet.poll("w1") is None
    assert fleet.poll(ann, exclude=[work])["work_id"] == again
    ((jobs,),) = fleet.net.db.execute("SELECT COUNT(*) FROM registry_pool_starts")
    assert jobs == 1
    assert fleet.post(ann, again, ANSWER).status_code == 200


def test_the_offer_carries_the_terms_a_personal_box_must_obey(fleet):
    ann = join(fleet.net, "ann", used=20, reserve=40)
    queue_review(fleet.store)
    assert fleet.poll(ann)["pool"] == {
        "workstation_id": ann["id"],
        "dedicated": False,
        "reserve_percent": 40,
        "model": "opus",
        "paid_usage": False,
    }


@pytest.mark.parametrize("shared_token", [True, False])
def test_a_named_dedicated_box_is_ranked_by_its_reading(fleet, shared_token):
    dee, ann = join(fleet.net, "dee", used=60), join(fleet.net, "ann", used=20)
    fleet.dedicate(dee)

    def poll_dee():
        if not shared_token:
            return fleet.poll(dee)
        both = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Kory-Source-Worker": "w1",
            ASSOCIATION_HEADER: dee["token"],
        }
        answer = fleet.client.post("/api/auto-review/work", headers=both, json={})
        return answer.json() if answer.status_code == 200 else None

    assert poll_dee() is None
    # 40 points against 30. The first review leaves 35, 30 is a tie, then 25.
    for number in (1, 2, 3):
        queue_review(fleet.store, number, author=None if number == 1 else "author")
        assert fleet.poll(ann) is None
        offer = poll_dee()
        who = "w1" if shared_token else dee
        assert fleet.post(who, offer["work_id"], ANSWER).status_code == 200
        if shared_token:
            assert "pool" not in offer
        else:
            assert offer["pool"] == {
                "workstation_id": dee["id"],
                "dedicated": True,
                "reserve_percent": 0,
                "model": "opus",
            }
    queue_review(fleet.store, 4)
    assert poll_dee() is None
    assert fleet.post(ann, fleet.poll(ann)["work_id"], ANSWER).status_code == 200
    # A new reading clears the count.
    fleet.clock.now += 5
    read(fleet.net, dee, 60)
    queue_review(fleet.store, 5)
    assert fleet.poll(ann) is None
    assert poll_dee()


def test_a_registry_outage_does_not_stop_the_shared_token(fleet, monkeypatch):
    ann = join(fleet.net, "ann", used=0)
    _, work = queue_review(fleet.store)

    def broken(*_args):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(pool, "load_boxes", broken)
    with pytest.raises(RuntimeError):
        fleet.poll(ann)
    assert fleet.poll("w1")["work_id"] == work


def test_a_shared_token_never_speaks_for_a_personal_box(fleet):
    ann = join(fleet.net, "ann", used=100)
    queue_review(fleet.store)
    headers = {"Authorization": f"Bearer {TOKEN}", ASSOCIATION_HEADER: ann["token"]}
    assert fleet.client.post("/api/auto-review/work", headers=headers, json={}).status_code == 200
    assert fleet.net.db.execute("SELECT * FROM registry_pool_starts") == []


@pytest.mark.parametrize("author", [None, "", "ANN-GH", "robot[bot]"])
def test_a_box_never_gets_its_owners_or_an_unknown_authors_review(fleet, author):
    ann, ben = join(fleet.net, "ann", used=0), join(fleet.net, "ben", used=45)
    fleet.poll(ben)
    queue_review(fleet.store, author=author)
    assert fleet.poll(ann) is None
    assert (fleet.poll(ben) is not None) == (author == "ANN-GH")


def test_an_owner_without_a_saved_login_gets_no_reviews(fleet):
    dee = join(fleet.net, "dee", used=0)
    queue_review(fleet.store)
    assert fleet.poll(dee) is None
    pool.set_github_login(fleet.net.workstations, "dee", "dee-gh", by="admin")
    assert fleet.poll(dee)


def test_a_box_gets_reviews_only_for_repositories_it_lists(fleet):
    ann = join(fleet.net, "ann", used=0, repo="example/other")
    review, work = queue_review(fleet.store)
    assert fleet.poll(ann) is None
    read(fleet.net, ann, 0)
    assert fleet.poll(ann)["work_id"] == work
    # It stops listing the repository while the review runs: another worker goes
    # on, with the call that was running too.
    second = call(fleet.store, review)
    read(fleet.net, ann, 0, repo="example/other")
    assert fleet.poll(ann, exclude=[work]) is None
    one = fleet.poll("w1")["work_id"]
    other = fleet.poll("w1", exclude=[one])["work_id"]
    assert {one, other} == {work, second}


@pytest.mark.parametrize("why", ["old", "offline", "none", "reserve"])
def test_a_box_without_a_usable_reading_gets_nothing(fleet, why):
    ann = join(fleet.net, "ann", used=None if why == "none" else 0)
    if why == "old":
        # Checking in, or sending the old numbers again, does not make them new.
        fleet.clock.now += pool.READING_FRESH_SECONDS + 1
        ann = read(fleet.net, ann)
    elif why == "offline":
        fleet.net.workstations.disconnect(ann["id"], ann["connection"])
    elif why == "reserve":
        wp.set_reserve(
            fleet.net.workstations, "ann", is_admin=False, workstation_id=ann["id"], percent=100
        )
    queue_review(fleet.store)
    assert fleet.poll(ann) is None
    assert fleet.poll("w1")


def test_a_reading_sent_again_stays_old(fleet):
    ann = join(fleet.net, "ann", used=0)
    ((raw,),) = fleet.net.db.execute("SELECT report_json FROM registry_workstation_pools")
    fleet.clock.now += pool.READING_FRESH_SECONDS + 1
    frame = {"headroom": wp.json.loads(raw)}
    fleet.net.workstations.checkin(ann["id"], ann["connection"], frame)
    (loaded,) = pool.load_boxes(fleet.net.workstations, [ann["id"]])
    assert loaded.report is None


def test_a_full_or_silent_worker_is_not_waited_for(fleet):
    ann, ben = join(fleet.net, "ann", used=0), join(fleet.net, "ben", used=40)
    fleet.poll(ann)
    queue_review(fleet.store, 1)
    assert fleet.poll(ben) is None
    # Its machine is full, so the next box gets the review at once.
    assert fleet.poll(ann, new_reviews=False) is None
    assert fleet.post(ben, fleet.poll(ben)["work_id"], ANSWER).status_code == 200
    fleet.poll(ann)
    queue_review(fleet.store, 2)
    assert fleet.poll(ben) is None
    fleet.clock.now += store_module.WORK_LEASE_SECONDS + 1
    assert fleet.poll(ben)


def test_reviews_wait_while_no_box_has_room(fleet):
    dee, ann = join(fleet.net, "dee", used=100), join(fleet.net, "ann", used=50)
    fleet.dedicate(dee)
    _, work = queue_review(fleet.store)
    assert fleet.poll(dee) is fleet.poll(ann) is None
    assert fleet.store.get_work(work).state == "pending"
    fleet.clock.now += 1
    read(fleet.net, dee, 90)
    assert fleet.poll(dee)["work_id"] == work


@pytest.mark.parametrize("gap", [1, 121])
@pytest.mark.parametrize("associated", [False, True])
def test_gate_calls_go_first_in_a_backlog_without_starving_old_opinions(fleet, gap, associated):
    dee = join(fleet.net, "dee", used=100)
    if associated:
        fleet.dedicate(dee)
    _, opinion = queue_review(fleet.store, 1)
    if associated:
        assert fleet.poll(dee) is None
    fleet.clock.now += gap
    _, gate = queue_review(fleet.store, 2, role="gate")
    worker = read(fleet.net, dee, 90) if associated else "legacy"
    first, second = (gate, opinion) if gap == 1 else (opinion, gate)
    assert fleet.poll(worker)["work_id"] == first
    assert fleet.post(worker, first, ANSWER).status_code == 200
    assert fleet.poll(worker)["work_id"] == second


def test_only_the_dedicated_pool_gets_calls_without_a_review_and_imports(fleet, monkeypatch):
    dee, ann = join(fleet.net, "dee", used=0), join(fleet.net, "ann", used=0)
    fleet.dedicate(dee)
    asked = []
    nothing_overdue = SimpleNamespace(execute=lambda *_: [])
    imports = SimpleNamespace(claim=lambda: asked.append(1), db=nothing_overdue)
    monkeypatch.setattr("mira.auto_review.routes._import_store", lambda: imports)
    judgment = fleet.store.create_work("", prompt="judge", model="", timeout_seconds=60)
    assert fleet.poll(ann, import_capacity=1) is None
    assert asked == []
    assert fleet.post(ann, judgment, ANSWER).status_code == 409
    assert fleet.post(ann, "iw_1:1", ANSWER).status_code == 404
    assert fleet.poll(dee, import_capacity=1)["work_id"] == judgment
    assert fleet.poll(dee, exclude=[judgment], import_capacity=1) is None
    assert asked == [1]


def test_one_box_cannot_answer_or_hand_back_anothers_review(fleet):
    ann, ben = join(fleet.net, "ann", used=0), join(fleet.net, "ben", used=0)
    _, work = queue_review(fleet.store)
    # Nobody has claimed it yet.
    assert fleet.post(ann, work, ANSWER).status_code == 409
    assert fleet.poll(ann)["work_id"] == work
    for path, body in ((work, ANSWER), (f"{work}/hand-back", {})):
        assert fleet.post(ben, path, body).status_code == 409
    assert fleet.post("w1", work, ANSWER).status_code == 409
    # A shared-token worker cannot take a box's name either.
    assert fleet.post(f"workstation/{ann['id']}", work, ANSWER).status_code == 409
    assert fleet.post("w1", f"{work}/hand-back", {}).status_code == 401
    assert fleet.poll(ben) is None
    assert fleet.post(ann, work, ANSWER).status_code == 200


def test_a_box_that_goes_offline_releases_its_review(fleet):
    ann = join(fleet.net, "ann", used=0)
    review, work = queue_review(fleet.store)
    assert fleet.poll(ann)["work_id"] == work
    fleet.clock.now += store_module.WORK_LEASE_SECONDS - 1
    assert fleet.poll("w1") is None
    fleet.clock.now += 2
    assert fleet.poll("w1")["work_id"] == work
    assert fleet.post(ann, work, ANSWER).status_code == 409
    assert fleet.post("w1", work, ANSWER).status_code == 200


def test_a_handed_back_review_moves_on_and_is_not_an_interruption(fleet):
    ann, ben = join(fleet.net, "ann", used=0), join(fleet.net, "ben", used=20)
    review, work = queue_review(fleet.store)
    fleet.clock.now += 1
    for _ in range(MAX_INTERRUPTIONS + 1):
        read(fleet.net, ann, 0)
        assert fleet.poll(ann)["work_id"] == work
        fleet.clock.now += 1
        assert fleet.post(ann, f"{work}/hand-back", {}).json() == {
            "work_id": work,
            "state": "queued",
        }
        # The numbers it had when it gave up do not win the review back.
        assert fleet.poll(ann) is None
        fleet.clock.now += 1
    assert fleet.post(ann, work, ANSWER).status_code == 409
    row = fleet.store.get(review)
    assert (row.state, row.interrupt_count, row.seat_retry_count) == ("running", 0, 0)
    assert fleet.store.get_work(work).deadline_at == fleet.clock.now - 1 + 1800
    assert fleet.poll(ben)["work_id"] == work


def test_only_the_current_claim_can_answer_or_hand_back(fleet):
    ann = join(fleet.net, "ann", used=0)
    _, work = queue_review(fleet.store)
    first = fleet.poll(ann)["claim_id"]
    fleet.clock.now += 1
    assert fleet.post(ann, f"{work}/hand-back", {}).status_code == 200
    fleet.clock.now += 1
    read(fleet.net, ann, 0)
    second = fleet.poll(ann)["claim_id"]
    assert second != first
    for stale in (first, ""):
        for path, body in ((work, ANSWER), (work, {"error": "timeout"}), (f"{work}/hand-back", {})):
            assert fleet.post(ann, path, {**body, "claim_id": stale}).status_code == 409
    assert fleet.store.get_work(work).state == "pending"
    assert fleet.post(ann, work, ANSWER).status_code == 200


@pytest.mark.parametrize("requeue", ["hand-back", "expired-lease"])
def test_pickup_metric_counts_only_the_first_claim(fleet, monkeypatch, requeue):
    samples = []
    monkeypatch.setattr(store_module.queue_metrics, "review_call_claimed", samples.append)
    ann = join(fleet.net, "ann", used=0)
    _, work = queue_review(fleet.store)
    fleet.clock.now += 1
    assert fleet.poll(ann)["work_id"] == work
    assert samples == [1.0]

    if requeue == "hand-back":
        assert fleet.post(ann, f"{work}/hand-back", {}).status_code == 200
        fleet.clock.now += 1
        read(fleet.net, ann, 0)
    else:
        fleet.clock.now += store_module.WORK_LEASE_SECONDS + 1

    assert fleet.poll(ann)["work_id"] == work
    assert samples == [1.0]


@pytest.mark.parametrize("late", ["lease", "deadline"])
def test_a_late_hand_back_changes_nothing(fleet, late):
    ann = join(fleet.net, "ann", used=0)
    _, work = queue_review(fleet.store)
    due = fleet.store.get_work(work).deadline_at
    assert fleet.poll(ann)["work_id"] == work
    if late == "lease":
        fleet.clock.now += store_module.WORK_LEASE_SECONDS + 1
    else:
        fleet.clock.now = due - 1
        ann = read(fleet.net, ann, 0)
        fleet.poll(ann, exclude=[work])
        fleet.clock.now += 2
    assert fleet.post(ann, f"{work}/hand-back", {}).status_code == 409
    assert fleet.store.get_work(work).deadline_at == due


def test_handing_back_cannot_keep_a_call_open_for_ever(fleet, monkeypatch):
    monkeypatch.setattr(store_module, "MAX_FULL_HAND_BACKS", 2)
    ann = join(fleet.net, "ann", used=0)
    _, work = queue_review(fleet.store)
    dues = []
    for _ in range(5):
        fleet.clock.now += 1
        read(fleet.net, ann, 0)
        assert fleet.poll(ann)["work_id"] == work
        fleet.clock.now += 1
        assert fleet.post(ann, f"{work}/hand-back", {}).status_code == 200
        dues.append(fleet.store.get_work(work).deadline_at)
    # The claim after the last full hand-back still gets its full time.
    assert dues[0] < dues[1] < dues[2] == dues[3] == dues[4]


def test_waiting_for_room_ends_with_the_last_full_hand_back(fleet, monkeypatch):
    monkeypatch.setattr(store_module, "MAX_FULL_HAND_BACKS", 1)
    dee, ann = join(fleet.net, "dee", used=100), join(fleet.net, "ann", used=0)
    fleet.dedicate(dee)
    _, work = queue_review(fleet.store)
    assert fleet.poll(ann)["work_id"] == work
    fleet.clock.now += 1
    assert fleet.post(ann, f"{work}/hand-back", {}).status_code == 200
    due = fleet.store.get_work(work).deadline_at
    for _ in range(3):
        fleet.clock.now += 60
        read(fleet.net, dee, 100)
        assert fleet.poll(dee) is None
        waiting = fleet.store.get_work(work)
        assert (waiting.deadline_at, waiting.room_wait_until) == (due, 0)


@pytest.mark.parametrize("why", ["hand-back", "lease"])
def test_a_kept_conversation_that_moves_starts_again(fleet, why):
    ann = join(fleet.net, "ann", used=0)
    review, first = queue_review(fleet.store)
    fleet.store.expire_work(first)
    opened = call(fleet.store, review, conversation_id="talk")
    assert fleet.poll(ann)["work_id"] == opened
    assert fleet.post(ann, opened, ANSWER).status_code == 200
    # Its next turn runs on the same box as usual.
    second = call(fleet.store, review, conversation_id="talk")
    assert fleet.poll(ann)["work_id"] == second
    if why == "hand-back":
        fleet.clock.now += 1
        assert fleet.post(ann, f"{second}/hand-back", {}).status_code == 200
    else:
        fleet.clock.now += store_module.WORK_LEASE_SECONDS + 1
    # Another worker never sees that turn. The review opens a new conversation
    # with the whole transcript, and that one is offered.
    assert fleet.poll("w1") is None
    moved = fleet.store.get_work(second)
    assert (moved.state, moved.error_code) == ("failed", "lost_context")
    fresh = call(fleet.store, review, conversation_id="talk-2")
    assert fleet.poll("w1")["work_id"] == fresh
    row = fleet.store.get(review)
    assert (row.state, row.interrupt_count, row.seat_retry_count) == ("running", 0, 0)


@pytest.mark.parametrize("why", ["hand-back", "lease"])
def test_the_runner_replays_a_moved_conversation(fleet, monkeypatch, why):
    """The real client, runner and routes: only the two workers are played."""
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.setattr(runner, "time", SimpleNamespace(time=fleet.clock, monotonic=time.monotonic))
    monkeypatch.setattr(runner, "WORK_POLL_SECONDS", 0.01)
    ann = join(fleet.net, "ann", used=0)
    review, first = queue_review(fleet.store)
    fleet.store.expire_work(first)
    turns, opened = [], set()

    def answer(who, offer, reply):
        if offer["close"]:
            assert fleet.post(who, offer["work_id"], {"state": "closed"}).status_code == 200
            return
        talk = offer["body"]["conversation_id"]
        body = {
            "text": reply,
            "actual_model": "example",
            "conversation": {"id": talk, "opened": talk not in opened},
        }
        opened.add(talk)
        assert fleet.post(who, offer["work_id"], body).status_code == 200

    async def offered(who):
        for _ in range(500):
            if offer := await asyncio.to_thread(fleet.poll, who):
                if not offer["close"]:
                    turns.append(offer["body"])
                return offer
            await asyncio.sleep(0.01)
        raise AssertionError("no call was offered")

    async def lookup(_name, _args):
        return "FOUND-IT"

    async def main():
        config = LLMConfig(provider="kory", model="auto", kory_conversations=True)
        provider = KoryProvider(
            config, transport=runner.seat_transport(fleet.store, review), relay=False
        )
        executor = SimpleNamespace(execute=lookup, call_log=[])
        messages = [
            {"role": "system", "content": "THE-RULES"},
            {"role": "user", "content": "THE-DIFF"},
        ]
        loop = asyncio.create_task(agentic_review_loop(provider, messages, executor))
        try:
            read_file = {"tool": "read_file", "arguments": {"path": "a.py"}}
            answer(ann, await offered(ann), json.dumps({"calls": [read_file]}))
            second = await offered(ann)
            if why == "hand-back":
                assert fleet.post(ann, f"{second['work_id']}/hand-back", {}).status_code == 200
            else:
                fleet.clock.now += store_module.WORK_LEASE_SECONDS + 1
            submit = {"tool": "submit_review", "arguments": {"comments": [], "summary": "ok"}}
            while not loop.done():
                if offer := await asyncio.to_thread(fleet.poll, "w1"):
                    if not offer["close"]:
                        turns.append(offer["body"])
                    answer("w1", offer, json.dumps(submit))
                await asyncio.sleep(0.01)
            return json.loads(await loop)
        finally:
            loop.cancel()

    assert asyncio.run(asyncio.wait_for(main(), 60)) == {"comments": [], "summary": "ok"}
    start, kept, replay = turns
    assert start["conversation_id"] == kept["conversation_id"] != replay["conversation_id"]
    assert "THE-DIFF" not in kept["prompt"]
    assert all(text in replay["prompt"] for text in ("THE-RULES", "THE-DIFF", "FOUND-IT"))
    row = fleet.store.get(review)
    assert (row.state, row.interrupt_count, row.seat_retry_count) == ("running", 0, 0)


def test_a_poll_from_before_a_hand_back_cannot_take_the_call(fleet, monkeypatch):
    ann = join(fleet.net, "ann", used=0)
    review, work = queue_review(fleet.store)
    worker, moved = f"workstation/{ann['id']}", AutoReviewStore._conversation_moved
    once = []

    def claimed_and_handed_back_meanwhile(self, cur, call, who):
        # The slow poll has read the call. Play the other poll's two writes.
        if not once:
            once.append(1)
            cur.execute(
                "UPDATE auto_review_work SET claim_owner = ?, claim_id = 'ac_x', "
                "claim_expires_at = ? WHERE id = ?",
                (worker, fleet.clock.now + 30, work),
            )
            with monkeypatch.context() as same_cursor:
                same_cursor.setattr(self, "_cursor", lambda: nullcontext(cur))
                assert self.hand_back_work(work, worker, "ac_x", ann["id"]) == review
        return moved(self, cur, call, who)

    with monkeypatch.context() as patch:
        patch.setattr(AutoReviewStore, "_conversation_moved", claimed_and_handed_back_meanwhile)
        view = pool.ReviewPool(fleet.net.workstations, ann["id"])
        assert fleet.store.claim_work(worker, pool=view, now=fleet.clock.now) is None
    assert once
    assert fleet.store.work_claim(work)[0] == ""


def test_an_old_eligibility_check_cannot_release_a_newer_claim(fleet, monkeypatch):
    ann = join(fleet.net, "ann", used=0)
    review, work = queue_review(fleet.store)
    assert fleet.poll(ann)["work_id"] == work
    worker = f"workstation/{ann['id']}"
    read(fleet.net, ann, 0, repo="example/other")
    view, check = pool.ReviewPool(fleet.net.workstations, ann["id"]), pool.ReviewPool.may_continue

    def replaced_meanwhile(self, repository, author):
        allowed = check(self, repository, author)
        with fleet.store._cursor() as cur:
            cur.execute("UPDATE auto_review_work SET claim_id = 'ac_new' WHERE id = ?", (work,))
        return allowed

    with monkeypatch.context() as patch:
        patch.setattr(pool.ReviewPool, "may_continue", replaced_meanwhile)
        assert fleet.store.release_barred(worker, view, (work,)) is False
    assert fleet.store.work_claim(work)[0] == worker
    with fleet.store._cursor() as cur:
        cur.execute("SELECT worker FROM auto_review_seat_owners WHERE request_id = ?", (review,))
        assert cur.fetchone()[0] == worker
    assert fleet.store.release_barred(worker, view, (work,)) is True


@pytest.mark.parametrize("operation", ["renew", "answer"])
def test_a_box_that_loses_the_repository_loses_the_call(fleet, operation):
    ann = join(fleet.net, "ann", used=0)
    _, work = queue_review(fleet.store)
    assert fleet.poll(ann)["work_id"] == work
    read(fleet.net, ann, 0, repo="example/other")
    if operation == "renew":
        assert fleet.poll(ann, exclude=[work], claim=False) is None
    else:
        assert fleet.post(ann, work, ANSWER).status_code == 409
    # Another worker gets it at once, without waiting for the lease.
    assert fleet.poll("w1")["work_id"] == work


def test_a_renewal_only_box_is_not_waited_for(fleet):
    ann, ben = join(fleet.net, "ann", used=0), join(fleet.net, "ben", used=40)
    fleet.poll(ann)
    _, work = queue_review(fleet.store)
    assert fleet.poll(ben) is None
    assert fleet.poll(ann, claim=False) is None
    assert fleet.poll(ben)["work_id"] == work


def test_a_dedicated_box_still_works_when_the_pool_cannot_be_read(fleet, monkeypatch):
    dee = join(fleet.net, "dee", used=0)
    fleet.dedicate(dee)
    _, work = queue_review(fleet.store)

    def broken(*_args):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(pool, "load_boxes", broken)
    offer = fleet.poll(dee)
    assert offer["work_id"] == work
    assert (offer["pool"]["dedicated"], offer["pool"]["reserve_percent"]) == (True, 0)
    assert fleet.post(dee, work, ANSWER).status_code == 200


def test_the_choice_and_the_offer_read_the_whole_router_line(fleet):
    ann, ben = join(fleet.net, "ann", used=40), join(fleet.net, "ben", used=45)
    # Ben has more room overall, and none on the model the review names.
    frame = {
        "headroom": {
            "version": 1,
            "read_at": fleet.net.clock(),
            "overall": {"session": {"percent": 0}, "week": {"percent": 0}},
            "accounts": [account(window(99))],
        }
    }
    fleet.clock.now += 1
    frame["headroom"]["read_at"] = fleet.clock.now
    fleet.net.workstations.checkin(ben["id"], ben["connection"], frame)
    fleet.poll(ann)
    fleet.poll(ben)
    line = f"[router: note={'x' * 1500}, prefer=opus|sol]\nreview this"
    _, work = queue_review(fleet.store, prompt=line)
    assert fleet.poll(ben) is None
    offer = fleet.poll(ann)
    assert (offer["work_id"], offer["pool"]["model"]) == (work, "opus")


def test_a_long_queue_needs_no_more_parameters(fleet):
    works = []
    for number in range(1, 61):
        fleet.clock.now += 1
        works.append(queue_review(fleet.store, number)[1])
    fleet.db._sqlite_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 40)
    assert fleet.poll("w1")["work_id"] == works[0]
    assert fleet.poll("w1", exclude=works[:1])["work_id"] == works[1]


def test_a_reading_from_a_fast_clock_does_not_stay_new(fleet):
    ann = join(fleet.net, "ann")
    frame = {
        "headroom": {
            "version": 1,
            "read_at": fleet.clock.now + 9000,
            "overall": {"session": {"percent": 0}, "week": {"percent": 0}},
            "accounts": [account(window(0))],
        }
    }
    seen = []
    for wait in (0, 60, pool.READING_FRESH_SECONDS):
        fleet.clock.now += wait
        fleet.net.workstations.checkin(ann["id"], ann["connection"], frame)
        (loaded,) = pool.load_boxes(fleet.net.workstations, [ann["id"]])
        seen.append((loaded.report is not None, loaded.read_at))
    assert seen[0][0] and seen[0] == seen[1]
    assert not seen[2][0]

    def send(read_at):
        frame["headroom"]["read_at"] = read_at
        fleet.net.workstations.checkin(ann["id"], ann["connection"], frame)
        (loaded,) = pool.load_boxes(fleet.net.workstations, [ann["id"]])
        return loaded.report is not None

    # A newer reading in between does not make the first one new again.
    first = frame["headroom"]["read_at"]
    assert send(first + 60)
    fleet.clock.now += pool.READING_FRESH_SECONDS + 1
    assert not send(first)
    # Once the clock is right, its readings count.
    assert send(fleet.clock.now)


@pytest.mark.parametrize("token", ["", "wsa1.w-x.1.bad", "x" * 300])
def test_a_box_needs_its_own_live_token(fleet, token):
    ann = join(fleet.net, "ann", used=0)
    queue_review(fleet.store)
    headers = {ASSOCIATION_HEADER: token}
    assert fleet.client.post("/api/auto-review/work", headers=headers, json={}).status_code == 401
    # The token opens the review work routes and nothing else.
    headers = {ASSOCIATION_HEADER: ann["token"]}
    for path in ("/api/auto-review/switch", "/api/auto-review/tickets", "/api/registry/agents"):
        assert fleet.client.get(path, headers=headers).status_code == 401
    fleet.clock.now += 16 * 60
    assert fleet.client.post("/api/auto-review/work", headers=headers, json={}).status_code == 401


def test_only_an_administrator_saves_a_github_login(fleet):
    def browser(name, admin):
        user = fleet.db.create_user(name, "pw", is_admin=admin)
        return {"Cookie": f"mira_session={fleet.db.create_session(user.id)}"}

    boss, ann = browser("boss", True), browser("ann", False)
    url = "/api/registry/github-logins"

    def put(who, person, login):
        body = {"github_login": login}
        return fleet.client.put(f"{url}/{person}", headers=who, json=body).status_code

    assert fleet.client.get(url, headers=ann).status_code == put(ann, "ann", "x") == 403
    assert (put(boss, "nobody", "x"), put(boss, "dee", "not a login")) == (404, 400)
    assert (put(boss, "nobody", ""), put(boss, "dee", "")) == (404, 200)
    assert (put(boss, "dee", "@Dee-GH"), put(boss, "ann", "")) == (200, 200)
    assert fleet.client.get(url, headers=boss).json() == {
        "logins": {"ben": "ben-gh", "dee": "Dee-GH"}
    }


def test_the_popups_overall_numbers_are_the_ones_the_pool_uses(fleet):
    ann = join(fleet.net, "ann", used=33, reserve=40)
    shown = wp.pool(fleet.net.workstations, "ann", is_admin=False, workstation_id=ann["id"])
    (used,) = pool.load_boxes(fleet.net.workstations, [ann["id"]])
    assert used.report["overall"] == shown["report"]["overall"]
    assert used.reserve == shown["reserve_percent"]
    worst = max(bar["percent"] for bar in shown["report"]["overall"].values())
    assert pool.room(used) == 100 - worst - shown["reserve_percent"] == 27


# ── every database ──────────────────────────────────────────────────────


@pytest.mark.parametrize("sure", [True, False], ids=["both-chosen", "pool-decides"])
@pytest.mark.parametrize("kind", BACKENDS)
def test_two_boxes_racing_for_one_review_make_one_claim(kind, sure, tmp_path, monkeypatch):
    """Each box has its own connections, as two service instances do."""
    clock = Clock()
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=clock))
    manager = nullcontext("") if kind == "sqlite" else fresh_database(kind)
    with manager as url:
        app_url = url or str(tmp_path / "app.db")
        registries = [RegistryDB(url=url, path=str(tmp_path / "registry.db")) for _ in range(2)]
        apps = [AppDatabase(url=app_url, admin_password="admin") for _ in range(2)]
        with closing(registries[0]), closing(registries[1]):
            Registry(registries[0])
            nets = [
                AgentNetwork(db, clock=clock, members=lambda: {"ann", "ben"}) for db in registries
            ]
            boxes = [join(nets[0], owner, used=20) for owner in ("ann", "ben")]
            for owner in ("ann", "ben"):
                pool.set_github_login(nets[0].workstations, owner, f"{owner}-gh", by="admin")
            stores = [AutoReviewStore(db) for db in apps]
            if sure:
                # Two instances can each see their own box as the best one.
                monkeypatch.setattr(
                    pool.ReviewPool,
                    "place",
                    lambda self, *_: pool.Choice(self._boxes[self.workstation_id], "opus"),
                )

            def claim(index):
                view = pool.ReviewPool(nets[index].workstations, boxes[index]["id"])
                return stores[index].claim_work(f"workstation/{index}", pool=view)

            assert [claim(0), claim(1)] == [None, None]
            for number in range(1, 6):
                review, work = queue_review(stores[0], number)
                barrier, results, errors = threading.Barrier(2), [None, None], []

                def run(index, barrier=barrier, results=results, errors=errors):
                    try:
                        barrier.wait()
                        results[index] = claim(index)
                    except Exception as exc:  # pragma: no cover - reported below
                        errors.append(exc)

                threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                assert errors == []
                (winner,) = [i for i, got in enumerate(results) if got is not None]
                assert results[winner].id == work
                assert registries[0].execute(
                    "SELECT workstation_id FROM registry_pool_starts WHERE job = ?",
                    (f"review:{review}",),
                ) == [(boxes[winner]["id"],)]
                worker = f"workstation/{winner}"
                claimed, box_id = results[winner].claim_id, boxes[winner]["id"]
                back = stores[winner].hand_back_work
                assert back(work, f"workstation/{1 - winner}", claimed, box_id) == ""
                assert back(work, worker, "ac_other", box_id) == ""
                assert back(work, worker, claimed, box_id) == review
                assert back(work, worker, claimed, box_id) == ""
                # The box that gave it up does not get it again from old numbers.
                if not sure:
                    assert claim(winner) is None
                stores[0].mark_skipped(review, "test", "cleared before the next round")
        for db in apps:
            if db._pg_conn is not None:
                db._pg_conn.close()


# ── waiting for room ────────────────────────────────────────────────────


@pytest.fixture
def waiting(fleet, monkeypatch):
    """Run one real seat call on the test clock while ``step`` plays the boxes."""
    monkeypatch.setattr(runner, "time", SimpleNamespace(time=fleet.clock, monotonic=time.monotonic))
    monkeypatch.setattr(runner, "WORK_POLL_SECONDS", 0.01)
    review, first = queue_review(fleet.store)
    fleet.store.expire_work(first)
    body = {"prompt": LINE, "model": "", "timeout_seconds": 1800}

    def run(step, *, budget=20.0):
        async def main():
            async with runner.ReviewBudget(budget):
                seat = asyncio.create_task(
                    runner.seat_transport(fleet.store, review)({"body": body})
                )
                try:
                    while not await asyncio.to_thread(call_of):
                        await asyncio.sleep(0.01)
                    await step(call_of()[0], seat)
                    return await seat
                finally:
                    seat.cancel()

        def call_of():
            return [w.id for w in fleet.store.work_for_request(review) if w.id != first]

        return asyncio.run(main())

    return SimpleNamespace(run=run, review=review)


@pytest.mark.parametrize("winner", ["dee", "ann"])
def test_a_review_waits_until_a_box_has_room(fleet, waiting, winner):
    boxes = {name: join(fleet.net, name, used=100) for name in ("dee", "ann")}
    fleet.dedicate(boxes["dee"])

    async def step(work, seat):
        begun = asyncio.get_running_loop().time()
        # 9000 seconds is five timeouts, and the wait outlasts the review's limit.
        for _ in range(9):
            fleet.clock.now += 1000
            for name in boxes:
                boxes[name] = read(fleet.net, boxes[name], 100)
                assert await asyncio.to_thread(fleet.poll, boxes[name]) is None
            await asyncio.sleep(0.4)
            assert not seat.done()
        assert asyncio.get_running_loop().time() - begun > 3
        fleet.clock.now += 20
        boxes[winner] = read(fleet.net, boxes[winner], 0)
        offer = await asyncio.to_thread(fleet.poll, boxes[winner])
        assert offer["work_id"] == work
        assert fleet.store.get_work(work).deadline_at == fleet.clock.now + 1800
        # Once claimed, polling does not move it again.
        fleet.clock.now += 20
        await asyncio.to_thread(fleet.poll, boxes[winner], exclude=[work])
        assert fleet.store.get_work(work).deadline_at == fleet.clock.now - 20 + 1800
        answer = await asyncio.to_thread(fleet.post, boxes[winner], work, ANSWER)
        assert answer.status_code == 200

    assert waiting.run(step, budget=3)["text"] == "done"
    row = fleet.store.get(waiting.review)
    assert (row.state, row.seat_retry_count, row.interrupt_count) == ("running", 0, 0)


@pytest.mark.parametrize("polls", ["nobody", "personal", "full-machine"])
def test_a_call_still_times_out_when_the_dedicated_pool_is_down(fleet, waiting, polls):
    dee = join(fleet.net, "dee", used=0)
    ann = join(fleet.net, "ann", used=100)
    fleet.dedicate(dee)

    async def step(work, seat):
        nonlocal dee, ann
        for _ in range(3):
            fleet.clock.now += 601
            if polls == "personal":
                ann = read(fleet.net, ann, 100)
                assert await asyncio.to_thread(fleet.poll, ann) is None
            elif polls == "full-machine":
                dee = read(fleet.net, dee, 0)
                assert await asyncio.to_thread(fleet.poll, dee, new_reviews=False) is None

    with pytest.raises(RouterTransportError) as failed:
        waiting.run(step)
    assert failed.value.kind == "timeout"


def test_the_review_limit_stops_between_polls_and_starts_again_after_the_last(fleet, waiting):
    dee = join(fleet.net, "dee", used=100)
    fleet.dedicate(dee)

    async def step(work, seat):
        assert await asyncio.to_thread(fleet.poll, dee) is None
        # One poll holds the limit for longer than all the time that is left.
        await asyncio.sleep(1.2)
        assert not seat.done()
        fleet.clock.now += store_module.WORK_LEASE_SECONDS + 1
        await seat

    with pytest.raises(TimeoutError):
        waiting.run(step, budget=0.8)


def test_parallel_calls_hold_the_review_limit_once():
    async def main():
        async with runner.ReviewBudget(0.4) as budget:
            budget.hold()
            budget.hold()
            await asyncio.sleep(0.5)
            budget.release()
            await asyncio.sleep(0.1)
            budget.release()
            await asyncio.sleep(5)

    begun = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(main())
    assert 0.9 < time.monotonic() - begun < 4


def test_a_call_for_a_model_no_box_serves_does_not_wait_for_room(fleet):
    dee = join(fleet.net, "dee", used=100)
    fleet.dedicate(dee)
    _, served = queue_review(fleet.store, 1)
    _, unserved = queue_review(
        fleet.store, 2, prompt="[router: skill=review-pr, prefer=grok]\nreview this"
    )
    due = fleet.store.get_work(unserved).deadline_at
    fleet.clock.now += 60
    read(fleet.net, dee, 100)
    assert fleet.poll(dee) is None
    assert fleet.store.get_work(served).deadline_at == fleet.clock.now + 1800
    assert fleet.store.get_work(unserved).deadline_at == due


@pytest.mark.parametrize("signed_in", [True, False])
def test_auto_mode_waits_for_room_only_with_a_signed_in_account(fleet, signed_in):
    dee = join(fleet.net, "dee")
    fleet.dedicate(dee)
    _, work = queue_review(fleet.store, prompt="review this")
    due = fleet.store.get_work(work).deadline_at
    for _ in range(2):
        fleet.clock.now += 60
        headroom = {
            "version": 1,
            "read_at": fleet.clock.now,
            "overall": {"session": {"percent": 100}, "week": {"percent": 100}},
            "accounts": [account(window(100), signed_in=signed_in)],
        }
        fleet.net.workstations.checkin(dee["id"], dee["connection"], {"headroom": headroom})
        assert fleet.poll(dee) is None
    found = fleet.store.get_work(work)
    assert (found.deadline_at > due) == (found.room_wait_until > 0) == signed_in


def test_the_review_limit_still_runs_while_nobody_polls(waiting):
    async def step(work, seat):
        await seat

    with pytest.raises(TimeoutError):
        waiting.run(step, budget=0.3)


def test_a_call_a_lost_box_had_keeps_its_deadline(fleet):
    dee, ann = join(fleet.net, "dee", used=100), join(fleet.net, "ann", used=0)
    fleet.dedicate(dee)
    _, work = queue_review(fleet.store)
    due = fleet.store.get_work(work).deadline_at
    assert fleet.poll(ann)["work_id"] == work
    fleet.clock.now += 60
    read(fleet.net, dee, 100)
    assert fleet.poll(dee) is None
    assert fleet.store.get_work(work).deadline_at == due
    read(fleet.net, dee, 0)
    assert fleet.poll(dee)["work_id"] == work
    assert fleet.store.get_work(work).deadline_at == due


# ── the seat worker names its workstation (HAI-16468) ───────────────────


@pytest.fixture
def seat(tmp_path, monkeypatch):
    """A seat worker with a relay data folder, and what each of its polls sent."""
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", TOKEN)
    monkeypatch.setenv("KORY_CODE_ROOT", str(tmp_path))
    # These tests count polls. tests/test_auto_review_tickets.py covers the ticket requests.
    monkeypatch.setenv("KORY_SOURCE_WORKER_TICKETS", "0")
    monkeypatch.setattr(seat_worker, "POLL_SECONDS", 0)
    monkeypatch.setattr(seat_worker, "PICKUP_POLL_SECONDS", 0)
    path = tmp_path / "workstation" / "association.json"
    path.parent.mkdir()

    def save(token="box-token", expires_at=None, raw=None):
        saved = {"token": token, "expires_at": expires_at or time.time() + 900}
        path.write_text(json.dumps(saved) if raw is None else raw)

    async def run(steps, *, answer=None, follow=False, **options):
        """Poll once per step, after running it. Returns every request sent."""
        steps, sent, done = list(steps), [], asyncio.Event()
        steps.pop(0)()

        async def handle(request):
            sent.append(request)
            if request.url.path != "/api/auto-review/work":
                return httpx.Response(200, json={"text": "ok", "actual_model": "example"})
            reply = answer(request) if answer else httpx.Response(204)
            if steps:
                steps.pop(0)()
                return reply
            done.set()
            return reply

        transport = httpx.MockTransport(handle)
        async with httpx.AsyncClient(transport=transport, follow_redirects=follow) as client:
            task = asyncio.create_task(seat_worker.run_worker(client=client, **options))
            try:
                await asyncio.wait_for(done.wait(), 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return sent

    return SimpleNamespace(path=path, save=save, run=run)


def nothing():
    pass


def named(requests):
    return [request.headers.get(ASSOCIATION_HEADER) for request in requests]


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


async def test_each_poll_names_the_workstation_with_the_newest_token(seat, caplog):
    sent = await seat.run([seat.save, nothing, lambda: seat.save("next-token")])
    assert named(sent)[:3] == ["box-token", "box-token", "next-token"]
    assert sent[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert warnings(caplog) == []


async def test_the_longest_token_the_service_reads_is_sent(seat, caplog):
    longest = "x" * 255
    assert set(named(await seat.run([lambda: seat.save(longest), nothing]))) == {longest}
    assert warnings(caplog) == []


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "missing"),
        ("folder", "cannot be read"),
        ("{", "malformed"),
        ("\u00ff", "malformed"),
        ("[]", "malformed"),
        ('{"token": "box-token"}', "malformed"),
        ('{"token": "", "expires_at": 9e12}', "malformed"),
        ('{"token": 5, "expires_at": 9e12}', "malformed"),
        ('{"token": "box-token\\n", "expires_at": 9e12}', "malformed"),
        ('{"token": "box-token\\u00e9", "expires_at": 9e12}', "malformed"),
        ('{"token": "box-token", "expires_at": "9e12"}', "malformed"),
        ('{"token": "box-token", "expires_at": true}', "malformed"),
        ('{"token": "box-token", "expires_at": 1}', "expired"),
        ('{"token": "box-token", "expires_at": NaN}', "malformed"),
        ('{"token": "box-token", "expires_at": 1e999}', "malformed"),
        (json.dumps({"token": "box-token".ljust(256, "x"), "expires_at": 9e12}), "malformed"),
        pytest.param("[" * 200_000, "malformed", id="nested-too-deep"),
    ],
)
async def test_a_file_it_cannot_use_never_stops_the_polls(seat, caplog, raw, reason):
    def damage():
        if raw == "folder":
            seat.path.mkdir()
        elif raw is not None:
            seat.path.write_text(raw, encoding="latin-1")

    sent = await seat.run([damage, nothing, nothing])
    assert set(named(sent)) == {None}
    assert len(sent) >= 3
    (warning,) = warnings(caplog)
    assert reason in warning
    assert str(seat.path) in warning
    assert "box-token" not in caplog.text


async def test_a_problem_is_logged_again_only_when_it_changes_or_returns(seat, caplog):
    def expire():
        seat.save(expires_at=1)

    sent = await seat.run([nothing, nothing, expire, expire, seat.save, expire, nothing])
    assert named(sent)[:7] == [None, None, None, None, "box-token", None, None]
    said = warnings(caplog)
    assert ["missing" in line for line in said] == [True, False, False]
    assert ["expired" in line for line in said] == [False, True, True]
    assert "box-token" not in caplog.text


@pytest.mark.parametrize("root", [None, "", " "])
async def test_without_a_relay_folder_it_polls_as_before_and_says_nothing(
    seat, caplog, monkeypatch, root
):
    if root is None:
        monkeypatch.delenv("KORY_CODE_ROOT")
    else:
        monkeypatch.setenv("KORY_CODE_ROOT", root)
    assert set(named(await seat.run([seat.save, nothing]))) == {None}
    assert warnings(caplog) == []


async def test_the_token_never_follows_a_redirect(seat, caplog):
    def redirect(request):
        return httpx.Response(307, headers={"Location": "https://other.test" + request.url.path})

    # Even a client that follows redirects elsewhere does not follow this one.
    sent = await seat.run([seat.save, nothing], answer=redirect, follow=True)
    assert {request.url.host for request in sent} == {"source.test"}
    assert set(named(sent)) == {"box-token"}
    assert "box-token" not in caplog.text


async def test_only_the_poll_carries_the_token(seat):
    def offer(request):
        if "c1" in json.loads(request.content)["exclude"] or offer.given:
            return httpx.Response(204)
        offer.given = True
        return httpx.Response(
            200, json={"work_id": "c1", "request_id": "r1", "body": {"prompt": "x"}}
        )

    offer.given = False
    sent = await seat.run([seat.save, *[nothing] * 20], answer=offer)
    others = [request for request in sent if request.url.path != "/api/auto-review/work"]
    assert {request.url.path for request in others} == {
        "/api/agent/llm-complete",
        "/api/auto-review/work/c1",
    }
    assert set(named(others)) == {None}


async def test_the_in_process_reviewer_names_no_workstation(seat, caplog):
    async def complete(_body, _timeout):
        raise AssertionError("no call was offered")

    sent = await seat.run([seat.save, nothing], source="http://local-reviewer", complete=complete)
    assert set(named(sent)) == {None}
    assert warnings(caplog) == []


@pytest.mark.parametrize("dedicated", [True, False])
async def test_source_ranks_the_worker_by_the_dedicated_box_it_names(fleet, seat, dedicated):
    dee, ann = join(fleet.net, "dee", used=60), join(fleet.net, "ann", used=20)
    fleet.dedicate(*([dee] if dedicated else []))
    # Both boxes are ready, so the reading alone decides.
    fleet.poll(dee)
    fleet.poll(ann)
    queue_review(fleet.store)
    replies = []

    def answer(request):
        reply = fleet.client.post(
            "/api/auto-review/work", headers=dict(request.headers), content=request.content
        )
        replies.append(reply.status_code)
        return httpx.Response(204)

    await seat.run([lambda: seat.save(dee["token"])], answer=answer)
    # 40 points against 30 when the name counts. An undedicated name is ignored,
    # so the worker has no reading and ann's known room comes first.
    assert replies[0] == (200 if dedicated else 204)
