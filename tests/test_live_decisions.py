"""The read-only live set and its MCP response."""

import json
from contextlib import ExitStack, closing

import pytest

from mira import registry
from mira.registry import Actor
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.live_set import group_records
from mira.registry.mcp import handle_message
from mira.registry.service import Registry
from tests.server_db import BACKENDS, fresh_database

HUMAN = Actor("human", "reviewer")
AGENT = Actor("agent", "assistant")


@pytest.fixture
def reg(tmp_path):
    return Registry(RegistryDB(path=str(tmp_path / "registry.db")))


def record(reg, title="", *, actor=HUMAN, **fields):
    obj = reg._blank("decision", actor)
    obj.update(title=title, status="recorded", authority_tier="explicit_human")
    obj.update(fields)
    return reg._write(obj, insert=True)


def test_groups_only_exact_normalized_text(reg):
    approved = record(reg, "ＦＯＯ", summary="Straße", body="same\t text.")
    proposal = record(
        reg,
        "foo",
        summary="STRASSE",
        body="SAME\ntext. ",
        actor=AGENT,
        authority_tier="agent_authored",
    )
    punctuated = record(reg, "foo", summary="strasse", body="same text!")
    blank = record(reg)
    whitespace = record(reg, " \t ")

    out = reg.live_set(
        ids=[approved["id"], proposal["id"], punctuated["id"], blank["id"], whitespace["id"]]
    )
    assert out["scoped_by"] == "ids"
    assert len(out["groups"]) == 4
    copies = next(group for group in out["groups"] if group["count"] == 2)
    assert copies["representative"]["id"] == approved["id"]
    assert copies["representative"]["body"] == "same\t text."
    assert copies["members"][1]["id"] == proposal["id"]
    assert {group["text_hash"] for group in out["groups"]} >= {blank["id"], whitespace["id"]}
    for member in copies["members"]:
        assert {
            "author",
            "author_kind",
            "authority_tier",
            "decided_by",
            "decided_at",
        } <= member.keys()
        assert not {"title", "summary", "body"} & member.keys()


def test_representative_order(reg):
    """A person's record first, then the newer one, then by id; an agent's record last."""
    records = [
        record(reg, "copies", id="dec_newest-human", decided_at=10),
        record(
            reg,
            "copies",
            id="dec_agent",
            actor=AGENT,
            authority_tier="agent_authored",
            decided_at=20,
        ),
        record(reg, "copies", id="dec_old-human", decided_at=1),
        record(reg, "copies", id="dec_b-human", decided_at=2),
        record(reg, "copies", id="dec_a-human", decided_at=2),
    ]
    [group] = reg.live_set(ids=[row["id"] for row in records])["groups"]
    assert [member["id"] for member in group["members"]] == [
        "dec_newest-human",
        "dec_a-human",
        "dec_b-human",
        "dec_old-human",
        "dec_agent",
    ]


def test_identical_text_of_different_kinds_stays_separate(reg):
    decision = record(reg, "Keep the receipt")
    concept = reg._blank("concept", HUMAN)
    concept.update(title="Keep the receipt", scope="org")
    concept = reg._write(concept, insert=True)

    out = reg.live_set(ids=[decision["id"], concept["id"]])

    assert {group["representative"]["kind"] for group in out["groups"]} == {"decision", "concept"}
    assert all(group["count"] == 1 for group in out["groups"])


@pytest.mark.parametrize("tier", ["", "inference"])
def test_legacy_human_ranks_above_bot_copy(reg, tier):
    human = record(reg, "Keep the receipt", authority_tier=tier)
    bot = record(reg, "Keep the receipt", actor=AGENT, authority_tier="agent_authored")
    human.update(confidence=None, decided_at=None)

    groups, _ = group_records([bot, human], {}, {})

    [group] = groups
    assert group["representative"]["id"] == human["id"]
    assert group["members"][0]["id"] == human["id"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_live_set_keeps_one_snapshot_during_a_supersession(backend, tmp_path, monkeypatch):
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "snapshot.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        reader = Registry(stack.enter_context(closing(RegistryDB(**connection))))
        writer = Registry(stack.enter_context(closing(RegistryDB(**connection))))
        older = record(writer, "Snapshot policy", actor=AGENT, authority_tier="agent_authored")
        newer = record(writer, "Snapshot replacement", actor=AGENT, authority_tier="agent_authored")
        original_links = reader._live_links

        def supersede_between_reads(*args):
            monkeypatch.setattr(reader, "_live_links", original_links)
            writer.supersede(newer["id"], older["id"], AGENT)
            return original_links(*args)

        monkeypatch.setattr(reader, "_live_links", supersede_between_reads)
        before = reader.live_set("Snapshot")
        by_id = {group["representative"]["id"]: group["members"][0] for group in before["groups"]}
        # One snapshot: both records still live, and no half-written link shows.
        assert set(by_id) == {older["id"], newer["id"]}
        assert by_id[older["id"]]["superseded_by"] == []
        assert by_id[newer["id"]]["supersedes"] == []

        after = reader.live_set(ids=[older["id"], newer["id"]])
        [historical] = after["history"]
        assert historical["status"] == "superseded"
        assert historical["superseded_by"] == [{"id": newer["id"], "edge_status": "active"}]


def test_an_agent_cannot_supersede_a_persons_record_but_a_person_can(reg):
    older = record(reg, "copies")
    newer = record(reg, "copies", actor=AGENT, authority_tier="agent_authored")
    assert reg.supersede(newer["id"], older["id"], AGENT)["applied"] is False

    [group] = reg.live_set(ids=[older["id"], newer["id"]])["groups"]
    assert group["representative"]["id"] == older["id"]
    assert group["members"][0]["superseded_by"] == []
    assert group["members"][1]["supersedes"] == []

    assert reg.supersede(newer["id"], older["id"], HUMAN)["applied"] is True
    out = reg.live_set(ids=[older["id"]])
    assert out["groups"] == []
    [previous] = out["history"]
    assert previous["status"] == "superseded"
    assert previous["superseded_by"] == [{"id": newer["id"], "edge_status": "active"}]
    assert "body" not in previous


def test_retired_and_unrelated_links(reg):
    retired = record(reg, "retired", status="retired")
    rejected = record(reg, "rejected", status="retired", status_reason="rejected")
    live = record(reg, "live")
    reg._add_rel(rejected["id"], live["id"], "corrects", HUMAN)
    reg._add_rel(live["id"], retired["id"], "supersedes", HUMAN, status="rejected")
    out = reg.live_set(ids=[retired["id"], rejected["id"], live["id"]])
    # A retired record no longer holds: it is history, never a live group.
    assert {row["id"] for row in out["history"]} == {retired["id"], rejected["id"]}
    [group] = out["groups"]
    assert group["representative"]["id"] == live["id"]
    assert group["members"][0]["superseded_by"] == []
    assert group["members"][0]["supersedes"] == []
    history = {row["id"]: row for row in out["history"]}
    assert history[rejected["id"]]["supersedes"] == []
    assert history[retired["id"]]["superseded_by"] == []


def test_inactive_records_never_count_as_live(reg):
    live = record(reg, "deploy chain rule live")
    proposal = record(reg, "deploy chain rule by an agent", actor=AGENT)
    inactive = [
        record(reg, "deploy chain rule retired", status="retired", status_reason="source_retired"),
        record(reg, "deploy chain rule superseded", status="superseded"),
        record(reg, "deploy chain rule rejected", status="retired", status_reason="rejected"),
    ]
    inactive_ids = {row["id"] for row in inactive}
    found = {row["id"] for row in reg.search("deploy chain rule", match="any")}
    assert found == {live["id"], proposal["id"]}
    grouped = reg.live_set("deploy chain rule")
    assert {g["representative"]["id"] for g in grouped["groups"]} == {live["id"], proposal["id"]}
    assert not inactive_ids & {m["id"] for g in grouped["groups"] for m in g["members"]}
    # An explicit status still reads history, and the chain still shows it.
    # "rejected" is an old name for retired, still accepted on input.
    history = reg.search("deploy chain rule", statuses=("retired", "superseded", "rejected"))
    assert {row["id"] for row in history} == inactive_ids
    newer = record(reg, "deploy chain rule newer")
    reg._add_rel(newer["id"], inactive[1]["id"], "supersedes", HUMAN)
    assert [row["id"] for row in reg.chain(newer["id"])] == [inactive[1]["id"], newer["id"]]


def test_search_groups_within_each_page_and_id_scope_returns_every_match(reg):
    records = [record(reg, "matching text") for _ in range(105)]
    page = reg.live_set("matching absent", limit=20)
    assert page["scoped_by"] == "search"
    assert page["has_more"] is True
    assert page["groups"][0]["count"] == 20
    tail = reg.live_set("matching absent", limit=20, offset=100)
    assert tail["has_more"] is False
    assert tail["groups"][0]["count"] == 5
    out = reg.live_set("unmatched", limit=1, ids=[row["id"] for row in records])
    assert out["groups"][0]["count"] == 105
    assert out["has_more"] is False
    assert out["omitted_count"] == 0
    assert reg.live_set("matching", ids=[])["groups"] == []


def test_hidden_records_and_links_are_omitted(reg):
    visible = record(reg, "visible")
    hidden = record(reg, "hidden", corpus_id="private")
    reg._add_rel(hidden["id"], visible["id"], "supersedes", HUMAN)
    reg._add_rel(visible["id"], hidden["id"], "supersedes", HUMAN, status="rejected")
    ids = [visible["id"], hidden["id"], "absent"]
    denied = reg.live_set(ids=ids)
    assert denied["omitted_count"] == 2
    assert hidden["id"] not in json.dumps(denied)
    assert "absent" not in json.dumps(denied)
    granted = reg.live_set(ids=ids, access=AccessContext(corpus_ids=frozenset({"private"})))
    assert granted["omitted_count"] == 1
    assert granted["groups"][0]["count"] == 1
    assert {group["representative"]["id"] for group in granted["groups"]} == set(ids[:2])


async def test_mcp_discovery_and_read_only_response(reg, monkeypatch):
    visible = record(reg, "visible")
    monkeypatch.setattr(registry, "get_registry", lambda: reg)
    queries = []
    execute = reg.db.execute

    def capture(sql, params=()):
        queries.append(sql)
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", capture)
    listed = await handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, AGENT)
    [tool] = [entry for entry in listed["result"]["tools"] if entry["name"] == "get_live_decisions"]
    assert tool["inputSchema"]["properties"]["ids"]["items"]["type"] == "string"
    reply = await handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "get_live_decisions",
                "arguments": {"ids": [visible["id"]], "query": "absent"},
            },
        },
        AGENT,
    )
    assert reply["result"]["isError"] is False
    payload = reply["result"]["structuredContent"]
    assert payload["groups"][0]["representative"]["id"] == visible["id"]
    assert json.loads(reply["result"]["content"][0]["text"]) == payload
    # Three reads for the live set, then a fixed number of batched reads that
    # present the result to its reader (``wording``); all of them read only.
    assert len(queries) <= 12
    assert all(query.startswith("SELECT ") for query in queries)
