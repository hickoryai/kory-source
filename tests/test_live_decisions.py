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
    obj.update(title=title, status="approved", authority_tier="explicit_human")
    obj.update(fields)
    return reg._write(obj, insert=True)


def test_groups_only_exact_normalized_text(reg):
    approved = record(reg, "ＦＯＯ", summary="Straße", body="same\t text.")
    proposal = record(
        reg,
        "foo",
        summary="STRASSE",
        body="SAME\ntext. ",
        status="proposed",
        actor=AGENT,
        authority_tier="bot_proposal",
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
    records = [
        record(reg, "copies", id="human-proposal", status="proposed", decided_at=10),
        record(reg, "copies", id="bot-approved", actor=AGENT, authority_tier="bot_proposal"),
        record(reg, "copies", id="old-human-approved", decided_at=1),
        record(reg, "copies", id="b-human-approved", decided_at=2),
        record(reg, "copies", id="a-human-approved", decided_at=2),
    ]
    [group] = reg.live_set(ids=[row["id"] for row in records])["groups"]
    assert [member["id"] for member in group["members"]] == [
        "a-human-approved",
        "b-human-approved",
        "old-human-approved",
        "bot-approved",
        "human-proposal",
    ]


def test_identical_text_of_different_kinds_stays_separate(reg):
    decision = record(reg, "Keep the receipt")
    rule = record(reg, "Keep the receipt", kind="rule")

    out = reg.live_set(ids=[decision["id"], rule["id"]])

    assert {group["representative"]["kind"] for group in out["groups"]} == {"decision", "rule"}
    assert all(group["count"] == 1 for group in out["groups"])


@pytest.mark.parametrize("tier", ["", "inference"])
def test_legacy_human_ranks_above_bot_copy(reg, tier):
    human = record(reg, "Keep the receipt", authority_tier=tier)
    bot = record(reg, "Keep the receipt", actor=AGENT, authority_tier="bot_proposal")
    human.update(confidence=None, decided_at=None)

    groups, _ = group_records([bot, human], {}, {})

    [group] = groups
    assert group["representative"]["id"] == human["id"]
    assert group["members"][0]["id"] == human["id"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_live_set_keeps_one_snapshot_during_approval(backend, tmp_path, monkeypatch):
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "snapshot.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        reader = Registry(stack.enter_context(closing(RegistryDB(**connection))))
        writer = Registry(stack.enter_context(closing(RegistryDB(**connection))))
        older = record(writer, "Snapshot policy")
        newer = record(writer, "Snapshot replacement", actor=AGENT, status="proposed")
        writer.supersede(newer["id"], older["id"], AGENT)
        original_links = reader._live_links

        def approve_between_reads(*args):
            monkeypatch.setattr(reader, "_live_links", original_links)
            writer.approve(newer["id"], HUMAN)
            return original_links(*args)

        monkeypatch.setattr(reader, "_live_links", approve_between_reads)
        before_approval = reader.live_set("Snapshot")
        by_status = {
            group["representative"]["status"]: group["members"][0]
            for group in before_approval["groups"]
        }
        assert by_status["approved"]["superseded_by"] == [
            {"id": newer["id"], "edge_status": "proposed"}
        ]
        assert by_status["proposed"]["supersedes"] == [
            {"id": older["id"], "edge_status": "proposed"}
        ]

        after_approval = reader.live_set(ids=[older["id"], newer["id"]])
        [historical] = after_approval["history"]
        assert historical["status"] == "superseded"
        assert historical["superseded_by"] == [{"id": newer["id"], "edge_status": "active"}]


def test_supersedes_proposal_and_approval(reg):
    older = record(reg, "copies")
    newer = record(reg, "copies", status="proposed", actor=AGENT, authority_tier="bot_proposal")
    reg.supersede(newer["id"], older["id"], AGENT)

    [group] = reg.live_set(ids=[older["id"], newer["id"]])["groups"]
    assert group["representative"]["id"] == older["id"]
    assert group["members"][0]["superseded_by"] == [{"id": newer["id"], "edge_status": "proposed"}]
    assert group["members"][1]["supersedes"] == [{"id": older["id"], "edge_status": "proposed"}]

    reg.approve(newer["id"], HUMAN)
    out = reg.live_set(ids=[older["id"]])
    assert out["groups"] == []
    [previous] = out["history"]
    assert previous["status"] == "superseded"
    assert previous["superseded_by"] == [{"id": newer["id"], "edge_status": "active"}]
    assert "body" not in previous


def test_retired_rejected_and_unrelated_links(reg):
    retired = record(reg, "retired", status="retired")
    rejected = record(reg, "rejected", status="rejected")
    live = record(reg, "live")
    reg._add_rel(rejected["id"], live["id"], "corrects", HUMAN)
    reg._add_rel(live["id"], retired["id"], "supersedes", HUMAN, status="rejected")
    out = reg.live_set(ids=[retired["id"], rejected["id"], live["id"]])
    # A rejected record no longer holds: it is history, never a live group.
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
    proposal = record(reg, "deploy chain rule proposed", status="proposed", actor=AGENT)
    inactive = [
        record(reg, "deploy chain rule retired", status="retired", status_reason="source_retired"),
        record(reg, "deploy chain rule superseded", status="superseded"),
        record(reg, "deploy chain rule expired", status="rejected", status_reason="expired"),
        record(reg, "deploy chain rule rejected", status="rejected"),
    ]
    inactive_ids = {row["id"] for row in inactive}
    found = {row["id"] for row in reg.search("deploy chain rule", match="any")}
    assert found == {live["id"], proposal["id"]}
    grouped = reg.live_set("deploy chain rule")
    assert {g["representative"]["id"] for g in grouped["groups"]} == {live["id"], proposal["id"]}
    assert not inactive_ids & {m["id"] for g in grouped["groups"] for m in g["members"]}
    # An explicit status still reads history, and the chain still shows it.
    history = reg.search("deploy chain rule", statuses=("retired", "superseded", "rejected"))
    assert {row["id"] for row in history} == inactive_ids
    newer = record(reg, "deploy chain rule newer")
    reg._add_rel(newer["id"], inactive[1]["id"], "supersedes", HUMAN)
    assert [row["id"] for row in reg.chain(newer["id"])] == [inactive[1]["id"], newer["id"]]


def test_search_and_id_scope_return_every_match(reg):
    records = [record(reg, "matching text", status="proposed") for _ in range(105)]
    page = reg.live_set("matching absent")
    assert page["scoped_by"] == "search"
    assert page["has_more"] is False
    assert page["groups"][0]["count"] == 105
    assert reg.live_set("matching")["groups"][0]["count"] == 105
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
    assert len(queries) == 3
    assert all(query.startswith("SELECT ") for query in queries)
