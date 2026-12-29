"""A person retires a decision that is theirs, and a replaced decision applies again (HAI-16643).

Every person, session, and source here is synthetic.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from mira.registry import Actor, Forbidden, install, set_registry
from mira.registry.access import AccessContext, context_for_actor
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Event, Evidence
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.screening_steps import LARGE
from tests.test_author_names import USER, _import, setup  # noqa: F401  (setup is a fixture)

REPO = "example/widget"
OWNER = Actor("human", "owner@example.test")
OTHER = Actor("human", "other@example.test")
ADMIN = Actor("human", "admin@example.test")
OWNERS_AGENT = Actor("agent", "agent-session-1", "model-x", owner="Owner@example.test")
NOBODYS_AGENT = Actor("agent", "agent-session-2", "model-x")
LINEAR_READER = AccessContext(principal="reader", legacy_sources=frozenset({"linear"}))


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


def put(reg: Registry, title: str, actor: Actor, **kwargs) -> str:
    fields = {
        "kind": "decision",
        "title": title,
        "body": f"{title}.",
        "repo": REPO,
        "session": "sess-1",
        "branch": "feat/own",
        **kwargs.pop("fields", {}),
    }
    return asyncio.run(reg.put_object(fields, actor, **kwargs))["object"]["id"]


def own(actor: Actor) -> AccessContext:
    return context_for_actor(actor)


def status(reg: Registry, object_id: str) -> str:
    return reg.get(object_id)["status"]


def client(person: Actor, *, admin: bool = False) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": person.sub, "is_admin": admin})()
        return await call_next(request)

    install(app)
    return TestClient(app)


# ── who may retire ─────────────────────────────────────────────────


def test_a_person_retires_a_decision_they_made(reg):
    made = put(reg, "Ship weekly", OWNER)
    out = reg.retire(made, OWNER, own(OWNER), reason="changed my mind")
    assert (out["status"], out["status_reason"]) == ("retired", "changed my mind")
    assert out["decided_by"] == OWNER.sub


def test_a_person_retires_a_decision_their_agent_recorded(reg):
    made = put(reg, "Cache the list", OWNERS_AGENT)
    assert reg.get(made)["author_kind"] == "agent"
    assert reg.retire(made, OWNER, own(OWNER))["status"] == "retired"


@pytest.mark.parametrize("writer", [OWNER, OWNERS_AGENT, NOBODYS_AGENT])
def test_an_admin_retires_any_decision_and_another_person_none(reg, writer):
    made = put(reg, "Ship weekly", writer)
    with pytest.raises(Forbidden):
        reg.retire(made, OTHER, own(OTHER))
    assert status(reg, made) == "recorded"
    assert reg.retire(made, ADMIN, rp.page_admin())["status"] == "retired"


def test_an_agent_token_cannot_retire_even_its_owners_decision(reg):
    made = put(reg, "Ship weekly", OWNERS_AGENT)
    with pytest.raises(Forbidden, match="only a person"):
        reg.retire(made, OWNERS_AGENT, own(OWNERS_AGENT))
    assert status(reg, made) == "recorded"


def test_a_person_token_named_by_user_id_stands_for_its_owner(reg):
    """A gateway's person token: ``sub`` is a user id and ``owner`` the email."""
    token = Actor("human", "user-id-1", owner=OWNER.sub)
    by_token, by_agent = put(reg, "Ship weekly", token), put(reg, "Cache it", OWNERS_AGENT)
    assert reg.may_retire(reg.get(by_token), own(OWNER))
    assert reg.may_retire(reg.get(by_agent), own(token))
    assert not reg.may_retire(reg.get(by_token), own(Actor("human", "user-id-2", owner=OTHER.sub)))


def test_a_quoted_persons_decision_is_theirs_not_the_recorders(reg):
    words = "Always ship the widget on Monday mornings"
    said = Evidence("sess-1", OTHER.sub, (Event("sess-1", "e1", words),))
    made = put(reg, "Ship on Monday", OWNERS_AGENT, fields={"quote": words}, evidence=said)
    assert reg.get(made)["author"] == OTHER.sub
    with pytest.raises(Forbidden):
        reg.retire(made, OWNER, own(OWNER))
    assert reg.retire(made, OTHER, own(OTHER))["status"] == "retired"


def test_a_confirmed_decision_belongs_to_the_person_who_took_it(reg):
    made = put(reg, "Ship weekly", OWNERS_AGENT)
    reg.confirm(made, ADMIN)
    with pytest.raises(Forbidden):
        reg.retire(made, OWNER, own(OWNER))
    assert reg.retire(made, ADMIN, own(ADMIN))["status"] == "retired"


@pytest.mark.parametrize(
    ("identity", "allowed"), [("owner@example.test", True), ("owner", False), ("", False)]
)
def test_an_imported_author_counts_only_as_an_email(reg, identity, allowed):
    item = {
        "source_id": "EX-1#d1",
        "source_version": 1,
        "kind": "decision",
        "title": "Ship weekly",
        "source_author": {"kind": "human", "identity": identity},
    }
    reg.import_items("linear", [item], NOBODYS_AGENT)
    obj = reg.by_source("linear", "EX-1#d1")
    assert reg.may_retire(obj, own(Actor("human", identity or "owner"))) is allowed


def test_a_session_imported_agent_decision_belongs_to_the_sessions_owner(setup):  # noqa: F811
    tmp_path, _, registry, sources, transcript, _ = setup
    row = _import(tmp_path, registry, sources, transcript)
    registry.db.execute(
        "UPDATE registry_decisions SET author_kind = 'agent', author = '', "
        "authority_tier = 'agent_authored' WHERE id = ?",
        (row["id"],),
    )
    obj = registry.get(row["id"])
    assert registry.may_retire(obj, own(Actor("human", USER)))
    assert not registry.may_retire(obj, own(OTHER))


def test_only_decisions_have_an_owner(reg):
    reg.import_items(
        "linear",
        [
            {
                "source_id": "EX-2",
                "source_version": 1,
                "kind": "work",
                "title": "Work",
                "ticket": "EX-2",
                "source_author": {"kind": "human", "identity": OWNER.sub},
            }
        ],
        NOBODYS_AGENT,
    )
    assert reg.decision_owners(reg.by_source("linear", "EX-2")) == frozenset()


# ── the replaced decision ──────────────────────────────────────────


@pytest.mark.parametrize("link", ["supersede", "correct"])
def test_retiring_an_override_restores_the_decision_it_replaced(reg, link):
    old, new = put(reg, "Ship weekly", OTHER), put(reg, "Ship daily", OWNER)
    getattr(reg, link)(new, old, OWNER)
    assert status(reg, old) == "superseded"

    reg.retire(new, OWNER, own(OWNER))

    restored = reg.get(old)
    assert (restored["status"], restored["status_reason"]) == ("recorded", "")
    assert (restored["author"], restored["decided_by"]) == (OTHER.sub, OTHER.sub)
    [rel] = reg.relationships(new, direction="out")
    assert (rel["status"], rel["resolved_by"]) == ("withdrawn", OWNER.sub)
    [version] = reg.db.execute(
        "SELECT source_labels FROM registry_source_revisions WHERE source_id = ?",
        (f"{old}:restored",),
    )
    assert new in str(version[0])


def test_the_batch_action_restores_too(reg):
    old, new = put(reg, "Ship weekly", OTHER), put(reg, "Ship daily", OWNER)
    reg.supersede(new, old, OWNER)
    [done] = reg.batch_decision([new], "retire", OWNER, access=own(OWNER))
    assert done["ok"] and status(reg, old) == "recorded"


def test_an_earlier_decision_that_was_itself_retired_stays_retired(reg):
    old, new = put(reg, "Ship weekly", OTHER), put(reg, "Ship daily", OWNER)
    reg.supersede(new, old, OWNER)
    reg.db.execute("UPDATE registry_decisions SET status = 'retired' WHERE id = ?", (old,))
    reg.retire(new, OWNER, own(OWNER))
    assert status(reg, old) == "retired"


def test_only_the_decision_replaced_directly_comes_back(reg):
    first, second, third = (put(reg, t, OWNER) for t in ("Weekly", "Daily", "Hourly"))
    reg.supersede(second, first, OWNER)
    reg.supersede(third, second, OWNER)
    reg.retire(third, OWNER, own(OWNER))
    assert [status(reg, i) for i in (first, second)] == ["superseded", "recorded"]
    reg.retire(second, OWNER, own(OWNER))
    assert status(reg, first) == "recorded"


def test_a_decision_two_records_replace_waits_for_both(reg):
    old, one, two = (put(reg, t, OWNER) for t in ("Weekly", "Daily", "Hourly"))
    reg.supersede(one, old, OWNER)
    reg._add_rel(two, old, "corrects", OWNER)
    reg.retire(one, OWNER, own(OWNER))
    assert status(reg, old) == "superseded"
    reg.retire(two, OWNER, own(OWNER))
    assert status(reg, old) == "recorded"


def test_a_restored_decision_can_be_replaced_again(reg):
    old, one, two = (put(reg, t, OWNER) for t in ("Weekly", "Daily", "Hourly"))
    reg.supersede(one, old, OWNER)
    reg.retire(one, OWNER, own(OWNER))
    reg.supersede(two, old, OWNER)
    assert status(reg, old) == "superseded"
    # The history follows the link in force, not the withdrawn one.
    assert [n["id"] for n in reg.chain(old)] == [old, two]


def test_the_history_follows_a_live_replacement_before_one_retired_long_ago(reg):
    """Retiring did not end the replacement's link before this behavior existed."""
    old, gone, live = (put(reg, t, OWNER) for t in ("Weekly", "Daily", "Hourly"))
    reg.supersede(gone, old, OWNER)
    reg.db.execute("UPDATE registry_decisions SET status = 'retired' WHERE id = ?", (gone,))
    assert [n["id"] for n in reg.chain(old)] == [old, gone]
    reg._add_rel(live, old, "supersedes", OWNER)
    assert [n["id"] for n in reg.chain(old)] == [old, live]


async def test_a_restored_decision_is_checked_against_what_came_meanwhile(reg, monkeypatch):
    woken = []
    monkeypatch.setattr(
        "mira.registry.service._wake_recheck",
        lambda: woken.append(reg.db.in_transaction),
    )

    async def record(title: str) -> str:
        fields = {"kind": "decision", "title": title, "repo": REPO, "session": "s", "branch": "b"}
        return (await reg.put_object(fields, OWNER))["object"]["id"]

    old = await record("Every shelf holds twelve widgets")
    new = await record("Every shelf holds twenty widgets")
    reg.supersede(new, old, OWNER)
    meanwhile = await record("Only the lower shelf holds twelve widgets")
    assert not reg.relationships(meanwhile, direction="out")

    async def judge(mine: dict, existing: dict) -> dict:
        clauses = {"new_clause": mine["title"], "existing_clause": existing["title"]}
        return {"relation": "narrows", "confidence": 0.9, **clauses, "screening": LARGE}

    reg.judge = judge
    woken.clear()
    reg.retire(new, OWNER, own(OWNER))

    assert reg.get(old)["conflict_check"] == "pending"
    assert reg.conflict_check_reason(old) == "queued"
    assert woken == [False]  # after the commit
    await reg.recheck_conflicts()
    assert reg.get(old)["conflict_check"] == "done"
    links = reg.relationships(old, direction="out", type="conflicts_with")
    assert [r["target_id"] for r in links] == [meanwhile]


def test_with_no_judge_a_restored_decision_says_its_check_did_not_run(reg):
    old, new = put(reg, "Ship weekly", OTHER), put(reg, "Ship daily", OWNER)
    reg.supersede(new, old, OWNER)
    reg.retire(new, OWNER, own(OWNER))
    assert reg.get(old)["conflict_check"] == "not_run"
    assert reg.conflict_check_reason(old) == "no_model_available"


# ── the page ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("person", "admin", "allowed"),
    [(OWNER, False, True), (ADMIN, True, True), (OTHER, False, False)],
)
@pytest.mark.parametrize("writer", [OWNER, OWNERS_AGENT])
def test_the_routes_follow_the_service(reg, writer, person, admin, allowed):
    one, two = put(reg, "Ship weekly", writer), put(reg, "Cache the list", writer)
    http = client(person, admin=admin)
    assert http.get(f"/api/registry/objects/{one}").json()["can_retire"] is allowed

    res = http.post(f"/api/registry/objects/{one}/retire", json={})
    assert res.status_code == (200 if allowed else 403)
    body = {"ids": [two], "action": "retire"}
    res = http.post("/api/registry/objects/batch-decision", json=body)
    assert res.status_code == 200
    assert res.json()["results"][0]["ok"] is allowed

    expected = "retired" if allowed else "recorded"
    assert [status(reg, one), status(reg, two)] == [expected, expected]
    assert http.get(f"/api/registry/objects/{one}").json()["can_retire"] is False


def test_a_hidden_record_reads_as_missing_to_someone_who_is_not_its_owner(reg):
    item = {"source_id": "EX-3#d1", "source_version": 1, "kind": "decision", "title": "Hidden"}
    reg.import_items("linear", [item], NOBODYS_AGENT)
    hidden = reg.by_source("linear", "EX-3#d1")["id"]
    assert client(OTHER).post(f"/api/registry/objects/{hidden}/retire", json={}).status_code == 404
    with pytest.raises(Forbidden):
        reg.retire(hidden, OTHER, LINEAR_READER)


@pytest.mark.parametrize(
    "sent",
    [
        {},
        {"data": {"reason": "x"}},
        {"content": '{"reason": "x"}', "headers": {"content-type": "text/plain"}},
        {"content": '{"reason": "x"}'},
    ],
    ids=["no-body", "form", "text", "no-type"],
)
def test_a_page_of_another_origin_cannot_retire_with_the_owners_session(reg, sent):
    """Each of these is what a browser sends across origins without a preflight."""
    old, new = put(reg, "Ship weekly", OTHER), put(reg, "Ship daily", OWNER)
    reg.supersede(new, old, OWNER)
    http = client(OWNER)
    url = f"/api/registry/objects/{new}/retire"
    assert http.post(url, **sent).status_code == 415
    if "content" in sent:
        batch = {**sent, "content": json.dumps({"ids": [new], "action": "retire"})}
        res = http.post("/api/registry/objects/batch-decision", **batch)
        assert res.status_code == 422
    assert [status(reg, old), status(reg, new)] == ["superseded", "recorded"]
    assert http.post(url, json={}).status_code == 200
    assert [status(reg, old), status(reg, new)] == ["recorded", "retired"]


# ── a person's retirement stands ───────────────────────────────────


@pytest.mark.parametrize("person", [True, False], ids=["a person", "the source"])
@pytest.mark.parametrize("job", ["import", "passage"])
def test_a_source_brings_back_only_what_it_retired(reg, job, person):
    """Also when the person's reason is the word the job itself uses."""
    reason = "source_deleted" if job == "import" else "source_retired"

    def imported(version: int, **fields) -> None:
        item = {"source_id": "d1", "source_version": version, "kind": "decision"}
        reg.import_items("git", [item | {"title": "Ship weekly"} | fields], OWNERS_AGENT)

    imported(1)
    made = reg.by_source("git", "d1")["id"]
    if person:
        reader = AccessContext(principal="reader", legacy_sources=frozenset({"git"}))
        reg.retire(made, ADMIN, rp.page_admin(reader), reason=reason)
    elif job == "import":
        imported(2, status="retired", status_reason=reason)
    else:
        reg._settle_passages("git", {made}, set())
    assert (status(reg, made), reg.get(made)["status_reason"]) == ("retired", reason)
    if job == "import":
        imported(3, status="recorded")
    else:
        reg._settle_passages("git", {made}, {made})
    assert status(reg, made) == ("retired" if person else "recorded")
    assert reg.get(made)["status_reason"] == (reason if person else "")
