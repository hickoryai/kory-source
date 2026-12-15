"""HAI-15298: the dashboard Decisions page pages, counts and filters by who decided.

Every person, session, and repository here is synthetic.
"""

from __future__ import annotations

import asyncio

import pytest

from mira.registry import Actor, RegistryError, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import Registry

REPO = "example/widget"
OTHER_REPO = "example/gadget"
AGENT = Actor("agent", "agent-session-1", "model-x")


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


def put(
    reg: Registry, title: str, *, kind: str = "decision", repo: str = REPO, concepts=()
) -> dict:
    fields = {
        "concepts": list(concepts),
        "kind": kind,
        "title": title,
        "body": f"{title}.",
        "repo": repo,
        "session": "sess-1",
        "branch": "feat/decisions",
    }
    return asyncio.run(reg.put_object(fields, AGENT))["object"]


def label(reg: Registry, object_id: str, *, author_kind: str, tier: str, status: str = "") -> None:
    """Set who wrote a record directly, so each who-rule case is exact."""
    reg.db.execute(
        "UPDATE registry_decisions SET author_kind = ?, authority_tier = ? WHERE id = ?",
        (author_kind, tier, object_id),
    )
    if status:
        reg.db.execute("UPDATE registry_decisions SET status = ? WHERE id = ?", (status, object_id))


def _client():
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": "person", "is_admin": True})()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_offset_pages_do_not_overlap_and_cover_every_match(reg):
    made = {put(reg, f"Decision number {i}")["id"] for i in range(7)}
    seen: list[str] = []
    for offset in (0, 3, 6):
        page, more = reg.search_page(limit=3, offset=offset)
        seen += [o["id"] for o in page]
        assert more is (offset + 3 < 7)
    assert len(seen) == len(set(seen)) == 7
    assert set(seen) == made
    assert reg.search_page(limit=3, offset=9) == ([], False)
    assert len(reg.search_page(offset=5)[0]) == 2
    assert reg.search_count() == 7


def test_count_matches_the_filters_not_the_page(reg):
    for i in range(4):
        put(reg, f"Cache weekly {i}")
    put(reg, "Unrelated choice")
    put(reg, "Cache in the gadget", repo=OTHER_REPO)
    assert reg.search_count("cache") == 5
    assert reg.search_count("cache", repo=OTHER_REPO) == 1
    assert len(reg.search_page("cache", limit=2)[0]) == 2


def test_who_filter_follows_the_who_rules(reg):
    person = put(reg, "Person choice")
    label(reg, person["id"], author_kind="human", tier="explicit_human")
    agent = put(reg, "Agent choice")
    label(reg, agent["id"], author_kind="agent", tier="agent_authored")
    # A human author at the agent_authored tier is an agent, never a person.
    bot_human = put(reg, "Human-labelled agent record")
    label(reg, bot_human["id"], author_kind="human", tier="agent_authored")
    # An agent author at the explicit_human tier is still an agent.
    agent_explicit = put(reg, "Agent at explicit tier")
    label(reg, agent_explicit["id"], author_kind="agent", tier="explicit_human")
    unknown = put(reg, "Directed choice")
    label(reg, unknown["id"], author_kind="human", tier="human_directed_agent")

    def ids(who: str) -> set[str]:
        return {o["id"] for o in reg.search(who=who)}

    assert ids("person") == {person["id"]}
    assert ids("agent") == {agent["id"], bot_human["id"], agent_explicit["id"]}
    assert ids("unknown") == {unknown["id"]}
    assert reg.search_count(who="agent") == 3
    with pytest.raises(RegistryError):
        reg.search(who="robot")


def test_rules_constraints_and_requirements_are_decisions(reg):
    put(reg, "A decision")
    put(reg, "A rule", kind="rule")
    put(reg, "A requirement", kind="requirement")
    found = reg.search(kinds=["decision", "rule"])
    assert {o["kind"] for o in found} == {"decision"}
    assert all(o["id"].startswith("dec_") for o in found)
    assert reg.search_count(kinds=["decision", "rule", "constraint", "requirement"]) == 3
    assert reg.search_count(kind="rule") == 3


def test_decision_counts_feed_the_tiles(reg):
    # Label both after writing them: a live person's record that shares words
    # with a later write is a conflict candidate (HAI-15563).
    a = put(reg, "Person one")
    b = put(reg, "Person two", repo=OTHER_REPO)
    label(reg, a["id"], author_kind="human", tier="explicit_human")
    label(reg, b["id"], author_kind="human", tier="explicit_human")
    c = put(reg, "Old one")
    label(reg, c["id"], author_kind="agent", tier="agent_authored", status="superseded")
    put(reg, "Agent one")
    pending = put(reg, "Agent with a conflict check pending")
    reg.db.execute(
        "UPDATE registry_decisions SET conflict_check = 'pending' WHERE id = ?", (pending["id"],)
    )
    counts = reg.decision_counts()
    assert counts["recorded"] == 4  # every live record
    assert (counts["by_person"], counts["by_agent"]) == (2, 2)
    assert counts["superseded"] == 1
    assert counts["by_status"]["recorded"] == 4
    assert "proposed" not in counts and "in_effect" not in counts
    assert counts["open_conflicts"] == 1
    assert counts["repos"] == [OTHER_REPO, REPO]


def test_open_conflicts_count_an_agent_record_against_a_persons_record(reg):
    held = put(reg, "Held decision")
    label(reg, held["id"], author_kind="human", tier="explicit_human")
    challenger = put(reg, "Challenger")
    reg.db.execute(
        "INSERT INTO registry_relationships (id, source_id, target_id, type, status, "
        "relation, new_clause, existing_clause, origin, created_by, created_at) "
        "VALUES ('rel_t1', ?, ?, 'conflicts_with', 'active', 'reverses', '', '', '', "
        "'agent', 0)",
        (challenger["id"], held["id"]),
    )
    assert reg.decision_counts()["open_conflicts"] == 1


def test_route_pages_with_a_total_header_and_keeps_a_list_body(reg):
    for i in range(5):
        put(reg, f"Route decision {i}")
    rule = put(reg, "Route rule", kind="rule", concepts=["auto review"])
    label(reg, rule["id"], author_kind="human", tier="explicit_human")
    client = _client()

    res = client.get("/api/registry/objects", params={"limit": 2, "offset": 2})
    assert res.status_code == 200
    assert isinstance(res.json(), list) and len(res.json()) == 2
    assert res.headers["X-Total-Count"] == "6"

    res = client.get("/api/registry/objects", params={"who": "person"})
    assert [o["id"] for o in res.json()] == [rule["id"]]
    assert res.json()[0]["concepts"] == ["auto review"]
    assert res.headers["X-Total-Count"] == "1"

    res = client.get("/api/registry/objects", params=[("kind", "rule"), ("kind", "decision")])
    assert res.headers["X-Total-Count"] == "6"

    # An old call naming a kind still works: every decision matches it.
    res = client.get("/api/registry/objects", params={"kind": "rule"})
    assert res.headers["X-Total-Count"] == "6"

    assert client.get("/api/registry/objects", params={"who": "robot"}).status_code == 400
    assert client.get("/api/registry/objects", params={"offset": -1}).status_code == 422

    counts = client.get("/api/registry/decision-counts").json()
    assert (counts["recorded"], counts["by_person"], counts["by_agent"]) == (6, 1, 5)
    assert counts["repos"] == [REPO]


OWNER = "Owner One"
WHERE = "Sample Runner"


def _attr(reg: Registry, object_id: str, role: str, actor_kind: str, **values) -> None:
    cols = ["attribution_id", "evidence_id", "object_id", "role", "actor_kind", "corpus_id"]
    vals = [f"att_{object_id}_{role}", "ev-1", object_id, role, actor_kind, ""]
    for key, value in values.items():
        cols.append(key)
        vals.append(value)
    reg.db.execute(
        f"INSERT INTO registry_attributions ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        vals,
    )


def test_agent_summary_picks_the_oldest_row_whatever_the_insert_order(reg):
    from mira.registry.provenance import ProvenanceStore

    obj = put(reg, "Two owners recorded")
    for att_id, owner, created in (("att_z", "Later Owner", 20.0), ("att_a", OWNER, 10.0)):
        reg.db.execute(
            "INSERT INTO registry_attributions (attribution_id, evidence_id, object_id, role, "
            "actor_kind, original_identity, corpus_id, created_at) "
            "VALUES (?, 'ev-1', ?, 'invoking_actor', 'human', ?, '', ?)",
            (att_id, obj["id"], owner, created),
        )
    summary = ProvenanceStore(reg).agent_summaries([obj], None)[obj["id"]]
    assert summary["owner"] == OWNER


def test_agent_summary_names_whose_agent_and_where_it_ran():
    from mira.registry.provenance import summarize_agent

    rows = [
        {
            "role": "decision_author",
            "actor_kind": "bot",
            "provider_family": "anthropic",
            "original_client": WHERE,
        },
        {"role": "invoking_actor", "actor_kind": "human", "original_identity": OWNER},
    ]
    assert summarize_agent(rows) == {"owner": OWNER, "agent": "Claude", "where": WHERE}


def test_agent_summary_never_guesses_a_missing_owner():
    from mira.registry.provenance import summarize_agent

    # A bot account's display name is not an owner, and a bot invoker is not a person.
    rows = [
        {"role": "source_account", "actor_kind": "bot", "original_bot": "helper-bot"},
        {"role": "invoking_actor", "actor_kind": "bot", "original_identity": "helper-bot"},
    ]
    assert summarize_agent(rows) == {"owner": None, "agent": "helper-bot", "where": None}
    assert summarize_agent([], "sonnet-model claude-sonnet-4") == {
        "owner": None,
        "agent": "Claude",
        "where": None,
    }
    assert summarize_agent([]) == {"owner": None, "agent": None, "where": None}


def test_routes_carry_agent_attribution(reg):
    with_rows = put(reg, "Attributed choice")
    _attr(
        reg,
        with_rows["id"],
        "decision_author",
        "bot",
        original_model="claude-sonnet-4",
        original_environment=WHERE,
    )
    _attr(reg, with_rows["id"], "invoking_actor", "human", normalized_identity=OWNER)
    bare = put(reg, "Bare choice")
    client = _client()

    items = {o["id"]: o for o in client.get("/api/registry/objects").json()}
    assert items[with_rows["id"]]["agent_attribution"] == {
        "owner": OWNER,
        "agent": "Claude",
        "where": WHERE,
    }
    # The record's own model names the agent; nobody recorded an owner.
    assert items[bare["id"]]["agent_attribution"] == {
        "owner": None,
        "agent": "model-x",
        "where": None,
    }
    detail = client.get(f"/api/registry/objects/{with_rows['id']}").json()
    assert detail["agent_attribution"]["owner"] == OWNER
    chain = client.get(f"/api/registry/objects/{bare['id']}/chain").json()
    assert chain[0]["agent_attribution"]["owner"] is None
