"""HAI-15301: the dashboard Work page, and whose agent wrote each record.

The Work page lists work in pages, grouped by status, with filters, the
decisions each item records, and whose agent wrote it. Every write path
(put_decision, put_work, put_evidence) stores the owner, agent and client it
was told, and never guesses one it was not.

Every person, session, ticket and repository here is synthetic.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from mira.registry import Actor, NotFound, RegistryError, set_registry
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Event, Evidence
from mira.registry.provenance import ProvenanceStore
from mira.registry.service import (
    WORK_STATUSES,
    Registry,
    _work_status_sql,
    work_status,
    work_status_label,
)
from mira.registry.wording import HAND_TYPED
from tests.server_db import BACKENDS, fresh_database

REPO = "example/widget"
OTHER_REPO = "example/gadget"
PERSON = Actor("human", "pat@example.com")
OWNED_AGENT = Actor(
    "agent",
    "example-agent",
    "claude-opus-5-5",
    owner="Jordan Patel",
    client="Example Code",
    session="sess-owned",
)
BARE_AGENT = Actor("agent", "example-agent", "gpt-5")


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


_TICKETS = itertools.count(1000)


def work(reg: Registry, title: str, *, actor: Actor = PERSON, **fields) -> dict:
    """Work written by ``actor`` for its ticket (a fresh one unless named); Linear-style
    planning fields are set directly."""
    planning = {k: fields.pop(k) for k in ("status_name", "priority") if k in fields}
    fields.setdefault("ticket", f"TST-{next(_TICKETS)}")
    obj = asyncio.run(reg.put_work({"title": title, "scope": "org", **fields}, actor))
    if planning:
        sets = ", ".join(f"{k} = ?" for k in planning)
        reg.db.execute(
            f"UPDATE registry_work SET {sets} WHERE id = ?", (*planning.values(), obj["id"])
        )
    return reg.get(obj["id"])


def decision(reg: Registry, title: str, *, actor: Actor = BARE_AGENT, **fields) -> dict:
    body = {
        "kind": "decision",
        "title": title,
        "body": f"{title}.",
        "repo": REPO,
        "session": "sess-1",
        "branch": "feat/work",
        **fields,
    }
    return asyncio.run(reg.put_object(body, actor))["object"]


def make_persons(reg: Registry, object_id: str) -> None:
    """Make a record a verified person's, as a confirmation does."""
    reg.db.execute(
        "UPDATE registry_decisions SET author_kind = 'human', authority_tier = 'explicit_human' "
        "WHERE id = ?",
        (object_id,),
    )


def ids(items: list[dict]) -> list[str]:
    return [o["id"] for o in items]


def _client(username: str = "pat@example.com"):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": username, "is_admin": True})()
        return await call_next(request)

    install(app)
    return TestClient(app)


# ── status groups ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status_name", "delivery", "group"),
    [
        ("In Progress", "active", "progress"),
        ("In Review", "active", "review"),
        ("Code review", "planned", "review"),
        ("Todo", "planned", "todo"),
        ("Backlog", "planned", "backlog"),
        ("Triage", "planned", "backlog"),
        ("Done", "shipped", "done"),
        ("Canceled", "canceled", "canceled"),
        ("Duplicate", "canceled", "canceled"),
        # An unknown name falls back to the delivery state.
        ("QA", "active", "progress"),
        ("", "planned", "todo"),
        ("", "active", "progress"),
        ("", "shipped", "done"),
        ("", "archived", "done"),
        ("", "canceled", "canceled"),
    ],
)
def test_the_sql_status_group_matches_the_python_rule(reg, status_name, delivery, group):
    obj = work(reg, f"Item {status_name or delivery}", status_name=status_name)
    reg.db.execute(
        "UPDATE registry_work SET delivery_state = ? WHERE id = ?", (delivery, obj["id"])
    )
    obj = reg.get(obj["id"])
    [(sql_group,)] = reg.db.execute(
        f"SELECT {_work_status_sql()} FROM registry_work WHERE id = ?", (obj["id"],)
    )
    assert work_status(obj) == sql_group == group


def test_a_status_label_is_the_ticket_s_own_name_else_the_group_s():
    assert work_status_label({"status_name": "Ready for QA", "delivery_state": "active"}) == (
        "Ready for QA"
    )
    assert work_status_label({"status_name": "", "delivery_state": "active"}) == "In Progress"
    assert work_status_label({"status_name": "", "delivery_state": "archived"}) == "Archived"


# ── paging and order ──────────────────────────────────────────────────


def test_pages_are_grouped_by_status_then_priority_and_never_overlap(reg):
    made = [
        work(reg, "Done urgent", status_name="Done", priority=1),
        work(reg, "Todo low", status_name="Todo", priority=4),
        work(reg, "Progress none", status_name="In Progress", priority=0),
        work(reg, "Review high", status_name="In Review", priority=2),
        work(reg, "Progress urgent", status_name="In Progress", priority=1),
        work(reg, "Backlog medium", status_name="Backlog", priority=3),
        work(reg, "Todo urgent", status_name="Todo", priority=1),
    ]
    seen: list[dict] = []
    for offset in (0, 3, 6):
        page, total = reg.work_page(limit=3, offset=offset)
        assert total == 7
        seen += page
    assert len(set(ids(seen))) == 7 == len(made)
    assert [o["title"] for o in seen] == [
        "Progress urgent",
        "Progress none",
        "Review high",
        "Todo urgent",
        "Todo low",
        "Backlog medium",
        "Done urgent",
    ]
    assert [o["status_group"] for o in seen[:3]] == ["progress", "progress", "review"]
    assert reg.work_page(limit=3, offset=9) == ([], 7)


def test_retired_work_is_left_out(reg):
    kept = work(reg, "Kept")
    gone = work(reg, "Deleted at its source")
    reg.db.execute("UPDATE registry_work SET status = 'retired' WHERE id = ?", (gone["id"],))
    assert ids(reg.work_page()[0]) == [kept["id"]]


# ── filters ───────────────────────────────────────────────────────────


def test_views_filter_active_backlog_and_mine(reg):
    active = work(reg, "Started", status_name="In Progress", owner="pat@example.com")
    review = work(reg, "Reviewing", status_name="In Review", owner="sam@example.com")
    todo = work(reg, "Next", status_name="Todo", owner="PAT@example.com")
    backlog = work(reg, "Someday", status_name="Backlog")
    done = work(reg, "Shipped", status_name="Done", owner="pat@example.com")

    def view(name: str, user: str = "pat@example.com") -> set[str]:
        return set(ids(reg.work_page(view=name, user=user)[0]))

    assert view("all") == {active["id"], review["id"], todo["id"], backlog["id"], done["id"]}
    assert view("active") == {active["id"], review["id"], todo["id"]}
    assert view("backlog") == {backlog["id"]}
    # Owner matching ignores case; a signed-in name with no work matches nothing.
    assert view("mine") == {active["id"], todo["id"], done["id"]}
    assert view("mine", user="") == set()
    with pytest.raises(RegistryError):
        reg.work_page(view="everything")


def test_filters_narrow_by_team_status_priority_owner_repo_and_text(reg):
    a = work(
        reg,
        "Cache the scorecard",
        ticket="ENG-1",
        status_name="Todo",
        priority=2,
        owner="pat@example.com",
        repo=REPO,
        scope="repo",
    )
    b = work(reg, "Rotate keys", ticket="OPS-7", status_name="In Progress", priority=1)
    c = work(reg, "Cache warmup", ticket="ENG-2", status_name="Done", repo=OTHER_REPO, scope="repo")

    def page(**filters) -> set[str]:
        return set(ids(reg.work_page(**filters)[0]))

    assert page(team="eng") == {a["id"], c["id"]}
    assert page(status="progress") == {b["id"]}
    assert page(priority=2) == {a["id"]}
    assert page(owner="PAT@example.com") == {a["id"]}
    assert page(repo=REPO) == {a["id"]}
    assert page(q="cache") == {a["id"], c["id"]}
    assert page(q="ops-7") == {b["id"]}
    assert page(q=c["id"]) == {c["id"]}
    assert page(q="cache scorecard") == {a["id"]}
    with pytest.raises(RegistryError):
        reg.work_page(status="stuck")


def test_has_decisions_counts_linked_and_ticket_named_live_claims(reg):
    linked = work(reg, "Linked work", ticket="ENG-10")
    named = work(reg, "Named by ticket", ticket="ENG-11")
    bare = work(reg, "No decisions", ticket="ENG-12")
    stale = work(reg, "Only a retired one", ticket="ENG-13")
    d1 = decision(reg, "Use one queue")
    make_persons(reg, d1["id"])
    reg.link_work(linked["id"], d1["id"], "records", PERSON)
    decision(reg, "Cache for a week", ticket="ENG-11")
    rejected = decision(reg, "Drop the cache", ticket="ENG-13")
    reg.db.execute(
        "UPDATE registry_decisions SET status = 'retired' WHERE id = ?", (rejected["id"],)
    )

    with_decisions = set(ids(reg.work_page(has_decisions=True)[0]))
    without = set(ids(reg.work_page(has_decisions=False)[0]))
    assert with_decisions == {linked["id"], named["id"]}
    assert without == {bare["id"], stale["id"]}

    counts = {o["id"]: o["decision_counts"] for o in reg.work_page()[0]}
    assert counts[linked["id"]] == {"by_person": 1, "by_agent": 0}
    assert counts[named["id"]] == {"by_person": 0, "by_agent": 1}
    assert counts[stale["id"]] == {"by_person": 0, "by_agent": 0}


def test_blocked_means_an_unfinished_blocker(reg):
    blocker = work(reg, "Blocker", status_name="In Progress")
    blocked = work(reg, "Blocked")
    freed = work(reg, "Freed")
    finished = work(reg, "Finished blocker", status_name="Done")
    reg.link_work(blocker["id"], blocked["id"], "blocks", PERSON)
    reg.link_work(finished["id"], freed["id"], "blocks", PERSON)
    flags = {o["id"]: o["blocked"] for o in reg.work_page()[0]}
    assert flags[blocked["id"]] is True
    assert flags[freed["id"]] is False
    assert flags[blocker["id"]] is False


def test_links_no_longer_in_force_do_not_count(reg):
    item = work(reg, "Was blocked and recorded")
    blocker = work(reg, "Old blocker", status_name="In Progress")
    d = decision(reg, "Withdrawn link")
    reg.link_work(blocker["id"], item["id"], "blocks", PERSON)
    reg.link_work(item["id"], d["id"], "records", PERSON)
    row = next(o for o in reg.work_page()[0] if o["id"] == item["id"])
    assert row["blocked"] is True and row["decision_counts"]["by_agent"] == 1
    reg.db.execute(
        "UPDATE registry_relationships SET status = 'withdrawn' WHERE type IN ('blocks', 'records')"
    )
    row = next(o for o in reg.work_page()[0] if o["id"] == item["id"])
    assert row["blocked"] is False
    assert row["decision_counts"] == {"by_person": 0, "by_agent": 0}
    assert item["id"] not in ids(reg.work_page(has_decisions=True)[0])


def test_search_words_are_literal_not_like_wildcards(reg):
    under = work(reg, "Rename user_id")
    work(reg, "Rename userXid")
    work(reg, "Plain title")
    # As a wildcard, "r_i" would also match "userXid". (Every id has a literal "_".)
    assert ids(reg.work_page(q="r_i")[0]) == [under["id"]]
    assert ids(reg.work_page(q="user_id")[0]) == [under["id"]]
    assert reg.work_page(q="%")[0] == []


def test_counts_cover_every_page_and_list_the_filter_choices(reg):
    for i in range(3):
        work(reg, f"Done {i}", status_name="Done", ticket=f"ENG-{i}", owner="pat@example.com")
    work(reg, "Started", status_name="In Progress", ticket="OPS-1", repo=REPO, scope="repo")
    counts = reg.work_counts(status="progress")  # status never narrows the group counts
    assert counts["by_status"]["done"] == 3 and counts["by_status"]["progress"] == 1
    assert counts["total"] == 4
    assert set(counts["by_status"]) == set(WORK_STATUSES)
    assert counts["teams"] == ["ENG", "OPS"]
    assert counts["owners"] == ["pat@example.com"]
    assert counts["repos"] == [REPO]
    assert reg.work_counts(team="OPS")["total"] == 1


# ── routes ────────────────────────────────────────────────────────────


def test_work_route_pages_with_a_total_header_and_keeps_a_list_body(reg):
    for i in range(5):
        work(reg, f"Work {i}", owner="pat@example.com" if i % 2 else "")
    client = _client()
    first = client.get("/api/registry/work", params={"limit": 2})
    assert first.status_code == 200
    assert isinstance(first.json(), list) and len(first.json()) == 2
    assert first.headers["X-Total-Count"] == "5"
    item = first.json()[0]
    for key in ("status_group", "status_label", "decision_counts", "blocked", "agent_attribution"):
        assert key in item
    mine = client.get("/api/registry/work", params={"view": "mine"})
    assert mine.headers["X-Total-Count"] == "2"
    assert client.get("/api/registry/work", params={"view": "nope"}).status_code == 400
    assert client.get("/api/registry/work", params={"priority": 9}).status_code == 422
    counts = client.get("/api/registry/work-counts").json()
    assert counts["total"] == 5


def test_work_routes_read_while_the_writer_lock_is_held(reg):
    item = work(reg, "Work in progress", actor=OWNED_AGENT)
    private = "The draft wording uses the amber notebook."
    typist = Actor("human", "writer@example.com")
    linked = decision(reg, "Published heading", actor=typist, body=private)
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = ?, typed_by = ? WHERE id = ?",
        (HAND_TYPED, typist.sub, linked["id"]),
    )
    reg.link_work(item["id"], linked["id"], "records", PERSON)
    client = _client()
    author = _client(typist.sub)
    detail_path = f"/api/registry/work/{item['id']}"
    with ThreadPoolExecutor() as executor, reg.db._locked():
        page = executor.submit(client.get, "/api/registry/work").result(timeout=3)
        counts = executor.submit(client.get, "/api/registry/work-counts").result(timeout=3)
        detail = executor.submit(client.get, detail_path).result(timeout=3)
        own_detail = executor.submit(author.get, detail_path).result(timeout=3)
    assert (
        page.status_code
        == counts.status_code
        == detail.status_code
        == own_detail.status_code
        == 200
    )
    assert page.headers["X-Total-Count"] == "1"
    assert page.json()[0]["agent_attribution"]["owner"] == "Jordan Patel"
    assert counts.json()["total"] == 1
    assert detail.json()["work"]["agent_attribution"]["owner"] == "Jordan Patel"
    assert detail.json()["decisions"][0]["id"] == linked["id"]
    assert private not in detail.text
    assert own_detail.json()["decisions"][0]["body"] == private


def test_work_view_lists_ticket_decisions_and_who_wrote_each(reg):
    item = work(
        reg, "Decisions page", ticket="ENG-20", status_name="In Progress", actor=OWNED_AGENT
    )
    linked = decision(reg, "Paging shows a total", actor=OWNED_AGENT)
    reg.link_work(item["id"], linked["id"], "records", PERSON)
    named = decision(reg, "Agents show a robot", ticket="ENG-20")
    # Putting work for the same ticket again returns the one there.
    assert work(reg, "Another ticket item", ticket="ENG-20")["id"] == item["id"]

    view = _client().get(f"/api/registry/work/{item['id']}").json()
    assert [d["id"] for d in view["decisions"]] == [linked["id"], named["id"]]
    assert view["work"]["status_group"] == "progress"
    assert view["work"]["decision_counts"] == {"by_person": 0, "by_agent": 2}
    assert view["work"]["agent_attribution"] == {
        "owner": "Jordan Patel",
        "agent": "Claude",
        "where": "Example Code",
    }
    by_id = {d["id"]: d["agent_attribution"] for d in view["decisions"]}
    assert by_id[linked["id"]]["owner"] == "Jordan Patel"
    # No owner on the token: the record says so instead of guessing.
    assert by_id[named["id"]] == {"owner": None, "agent": "OpenAI", "where": None}


def test_work_view_leaves_out_ticket_claims_that_are_no_longer_live(reg):
    item = work(reg, "Only a retired decision", ticket="ENG-13")
    rejected = decision(reg, "Drop the cache", ticket="ENG-13")
    reg.db.execute(
        "UPDATE registry_decisions SET status = 'retired' WHERE id = ?", (rejected["id"],)
    )
    view = _client().get(f"/api/registry/work/{item['id']}").json()
    assert view["decisions"] == []
    assert view["work"]["decision_counts"] == {"by_person": 0, "by_agent": 0}


def test_work_view_is_addressed_by_its_ticket_key_in_any_case(reg):
    """HAI-15374: ``/work/eng-21`` opens ticket ENG-21; the id still works for old links."""
    item = work(reg, "Ticketed work", ticket="ENG-21")
    client = _client()
    for key in ("eng-21", "ENG-21", "Eng-21", item["id"]):
        view = client.get(f"/api/registry/work/{key}")
        assert view.status_code == 200
        assert view.json()["work"]["id"] == item["id"]
    missing = client.get("/api/registry/work/eng-404")
    assert missing.status_code == 404
    assert "ENG-404" in missing.json()["detail"]


def test_a_ticket_has_one_work_item_and_its_key_is_its_id(reg):
    first = work(reg, "First", ticket="ENG-22")
    again = asyncio.run(reg.put_work({"title": "Second", "ticket": "eng-22"}, PERSON))
    assert first["id"] == again["id"] == "eng-22"
    assert reg.get("eng-22")["title"] == "First"
    assert reg.work_id_for("ENG-22") == "eng-22"
    with pytest.raises(NotFound):
        reg.work_id_for("reg_0123456789ab")


def test_work_needs_a_ticket(reg):
    with pytest.raises(RegistryError, match="ticket"):
        asyncio.run(reg.put_work({"title": "No ticket", "scope": "org"}, PERSON))


# ── whose agent wrote it: every write path ────────────────────────────


def _rows(reg: Registry, object_id: str) -> dict[str, dict]:
    store = ProvenanceStore(reg)
    return {a["role"]: a for a in store.attributions(object_id, [], None)}


def test_put_decision_stores_owner_agent_client_and_session(reg):
    obj = decision(reg, "Batch the writes", actor=OWNED_AGENT)
    rows = _rows(reg, obj["id"])
    author, owner = rows["decision_author"], rows["invoking_actor"]
    assert author["actor_kind"] == "bot"
    assert author["original_identity"] == "example-agent"
    assert author["original_model"] == "claude-opus-5-5"
    assert author["provider_family"] == "anthropic"
    assert author["original_client"] == "Example Code"
    assert author["source_session_id"] == "sess-owned"
    assert owner["actor_kind"] == "human" and owner["original_identity"] == "Jordan Patel"
    summary = ProvenanceStore(reg).agent_summaries([reg.get(obj["id"])], None)[obj["id"]]
    assert summary == {"owner": "Jordan Patel", "agent": "Claude", "where": "Example Code"}


def test_put_work_and_put_evidence_store_whose_agent_wrote_them(reg):
    item = work(reg, "Ship the page", actor=OWNED_AGENT)
    req = asyncio.run(
        reg.put_object(
            {
                "kind": "requirement",
                "title": "Pages have a total",
                "repo": REPO,
                "session": "sess-1",
                "branch": "feat/work",
            },
            PERSON,
        )
    )["object"]
    ev = reg.put_evidence(
        {
            "requirement_ids": [req["id"]],
            "tested_revision": "a" * 40,
            "method": "pytest",
            "result": "pass",
        },
        OWNED_AGENT,
    )
    store = ProvenanceStore(reg)
    summaries = store.agent_summaries([reg.get(item["id"]), reg.get(ev["id"])], None)
    for object_id in (item["id"], ev["id"]):
        assert summaries[object_id] == {
            "owner": "Jordan Patel",
            "agent": "Claude",
            "where": "Example Code",
        }
        assert _rows(reg, object_id)["decision_author"]["source_session_id"] == "sess-owned"
    # A person's own write records the person, and no invoking agent owner.
    person_rows = _rows(reg, req["id"])
    assert person_rows["decision_author"]["actor_kind"] == "human"
    assert person_rows["decision_author"]["original_identity"] == "pat@example.com"
    assert "invoking_actor" not in person_rows


def test_an_agent_with_no_owner_claim_is_never_given_one(reg):
    obj = decision(reg, "Prefer small PRs", actor=BARE_AGENT)
    rows = _rows(reg, obj["id"])
    assert "invoking_actor" not in rows
    assert rows["decision_author"]["original_client"] is None
    summary = ProvenanceStore(reg).agent_summaries([reg.get(obj["id"])], None)[obj["id"]]
    assert summary["owner"] is None


def test_a_trusted_session_chain_names_the_owner_when_the_token_does_not(reg):
    evidence = Evidence(
        "sess-chain", "pat@example.com", (Event("sess-chain", "e1", "Please ship it today."),)
    )
    obj = asyncio.run(
        reg.put_object(
            {
                "kind": "decision",
                "title": "Ship on Fridays",
                "body": "Ship on Fridays.",
                "repo": REPO,
                "session": "sess-chain",
                "branch": "feat/work",
            },
            BARE_AGENT,
            evidence=evidence,
        )
    )["object"]
    rows = _rows(reg, obj["id"])
    assert rows["invoking_actor"]["original_identity"] == "pat@example.com"
    assert rows["decision_author"]["source_session_id"] == "sess-chain"


# ── the token carries the owner, client and session ──────────────────


def test_tokens_carry_owner_client_and_session_claims(monkeypatch):
    import jwt

    from mira.registry.auth import AuthError, mint_token, verify_token

    monkeypatch.setenv("REGISTRY_JWT_SECRET", "s" * 32)
    token = mint_token(
        "agent",
        "example-agent",
        model="m-1",
        ttl=60,
        key="s" * 32,
        owner="Pat",
        client="Example CLI",
    )
    actor, claims = verify_token(token)
    assert (actor.owner, actor.client, actor.session) == ("Pat", "Example CLI", "")
    assert claims["owner"] == "Pat"
    plain = mint_token("agent", "example-agent", model="m-1", ttl=60, key="s" * 32)
    assert "owner" not in jwt.decode(plain, options={"verify_signature": False})
    assert verify_token(plain)[0].owner == ""
    bad = jwt.encode(
        {"kind": "agent", "sub": "a", "model": "m", "exp": 4_000_000_000, "owner": ["x"]},
        "s" * 32,
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        verify_token(bad)


def test_an_agent_key_names_its_owner_and_client(tmp_path, monkeypatch):
    import hashlib

    import jwt

    from mira.registry import agent_keys

    key = "k" * 40
    entry = {
        "sha256": hashlib.sha256(key.encode()).hexdigest(),
        "sub": "example-build-agent",
        "kind": "agent",
        "repos": [REPO],
        "owner": "Pat",
        "client": "Example CLI",
    }
    path = tmp_path / "keys.json"
    path.write_text(json.dumps([entry]))
    monkeypatch.setenv(agent_keys.KEYS_FILE_ENV, str(path))
    found = agent_keys.authenticate(key)
    assert found is not None and (found.owner, found.client) == ("Pat", "Example CLI")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mira.registry.token_api import router

    monkeypatch.setenv("REGISTRY_JWT_SECRET", "s" * 32)
    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app, base_url="https://testserver").post(
        "/api/registry/token",
        headers={"Authorization": f"Bearer {key}", "X-Kory-Agent-Model": "m-1"},
    )
    assert resp.status_code == 200, resp.text
    claims = jwt.decode(resp.json()["token"], options={"verify_signature": False})
    assert (claims["owner"], claims["client"]) == ("Pat", "Example CLI")


# ── every database backend ────────────────────────────────────────


@pytest.mark.parametrize("backend", BACKENDS)
def test_work_page_queries_agree_on_every_backend(backend, tmp_path):
    """The status CASE, the decision EXISTS, the blockers and paging run on each backend."""
    from contextlib import nullcontext

    location = nullcontext(None) if backend == "sqlite" else fresh_database(backend)
    with location as url:
        registry = Registry(
            RegistryDB(url=url, path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9
        )
        set_registry(registry)
        try:
            a = work(
                registry,
                "Cache the scorecard",
                ticket="ENG-1",
                status_name="In Review",
                priority=2,
                owner="Pat@example.com",
            )
            b = work(registry, "Rotate keys", ticket="OPS-7", priority=1)
            c = work(registry, "Someday", ticket="ENG-2", status_name="Backlog")
            decision(registry, "Cache for a week", ticket="ENG-1")
            registry.link_work(b["id"], c["id"], "blocks", PERSON)

            page, total = registry.work_page(limit=2)
            assert total == 3
            assert ids(page) == [a["id"], b["id"]]
            assert [o["status_group"] for o in page] == ["review", "todo"]
            assert ids(registry.work_page(limit=2, offset=2)[0]) == [c["id"]]
            assert ids(registry.work_page(view="mine", user="pat@example.com")[0]) == [a["id"]]
            assert ids(registry.work_page(view="backlog")[0]) == [c["id"]]
            assert ids(registry.work_page(team="eng", q="cache")[0]) == [a["id"]]
            assert ids(registry.work_page(has_decisions=True)[0]) == [a["id"]]
            assert set(ids(registry.work_page(has_decisions=False)[0])) == {b["id"], c["id"]}
            flags = {
                o["id"]: (o["blocked"], o["decision_counts"]["by_agent"])
                for o in registry.work_page()[0]
            }
            assert flags == {a["id"]: (False, 1), b["id"]: (False, 0), c["id"]: (True, 0)}
            counts = registry.work_counts()
            assert (counts["by_status"]["review"], counts["by_status"]["todo"]) == (1, 1)
            assert counts["teams"] == ["ENG", "OPS"]
        finally:
            set_registry(None)
