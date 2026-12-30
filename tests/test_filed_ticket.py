"""A ticket is stored in Kory Source as it is filed in Linear, and the sync then confirms it.

``put_work`` takes the issue as Linear returned it from the create.
"""

from __future__ import annotations

import json

import pytest

from mira.registry import Actor, mcp
from mira.registry import linear as lin
from mira.registry.access import DENIED
from mira.registry.model import NotFound
from tests import registry_policy as rp
from tests.test_linear_import import (  # noqa: F401
    AGENT,
    T0,
    client,
    clock,
    corpus_policy,
    fake,
    importer,
    reg,
    sleeps,
    small_pages,
)

READER = Actor("agent", rp.READER_SUB, "example-model")
# When Kory Source wrote the row, and Linear's version of it, are the only differences.
OWN = {"source_version", "synced_at", "created_at", "updated_at", "decided_at"}


NEW = "2030-01-01T00:00:00Z"


def node(fake, key: str, **fields) -> dict:  # noqa: F811
    fields = {"title": "Add the report", "description": "Send it.\n\nOn Monday."} | fields
    return fake._serve(fake.issue(key, t=T0 - 20, **fields))


async def put(issue: object, actor: Actor = READER, **more) -> dict:
    params = {"name": "put_work", "arguments": {"linear_issue": issue, **more}}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    reply = await mcp.handle_message(message, actor, {})
    return reply["result"]


def error(result: dict) -> str:
    assert result["isError"], result
    return result["content"][0]["text"]


def row(reg, key: str) -> dict:  # noqa: F811
    return reg.work_by_ticket(key, rp.reader())


def rows(reg) -> int:  # noqa: F811
    return reg.db.execute("SELECT COUNT(*) FROM registry_work")[0][0]


def links(reg) -> set:  # noqa: F811
    return set(reg.db.execute("SELECT source_id, target_id, type FROM registry_relationships"))


async def test_a_filed_ticket_equals_the_synced_one(reg, fake, client, clock):  # noqa: F811
    parent = node(fake, "HAI-1", title="Epic")
    child = node(
        fake,
        "HAI-2",
        parent={"id": "uuid-HAI-1"},
        assignee={"displayName": "Ada", "email": "ada@example.com"},
        priority=2,
        priorityLabel="High",
        dueDate="2027-01-15",
    )
    for issue in (parent, child):
        result = await put(issue)
        assert not result["isError"] and "existing" not in result["structuredContent"]
    stored = row(reg, "HAI-2")
    assert (stored["id"], stored["ticket"], stored["source_id"]) == ("hai-2", "HAI-2", "uuid-HAI-2")
    assert stored["body"] == "Send it.\n\nOn Monday." and stored["owner"] == "ada@example.com"
    assert (stored["corpus_id"], stored["policy_version"]) == rp.CORPUS_TAG
    # The ticket cache prefers a copy that is as new as Linear's.
    assert stored["source_updated_at"] == lin.to_epoch(child["updatedAt"])
    assert stored["sync_status"] == "synced" and links(reg) == {("hai-1", "hai-2", "parent_of")}
    with pytest.raises(NotFound):
        reg.work_by_ticket("HAI-2", DENIED)

    clock.now += 60
    importer(reg, client, clock).run(apply=True)
    synced = row(reg, "HAI-2")
    assert rows(reg) == 2 and links(reg) == {("hai-1", "hai-2", "parent_of")}
    assert synced["source_version"] == lin.version(child["updatedAt"])
    assert {k for k in synced if synced[k] != stored[k]} <= OWN


async def test_a_repeated_write_changes_nothing(reg, fake):  # noqa: F811
    issue = node(fake, "HAI-1")
    await put(issue)
    before = row(reg, "HAI-1")
    revisions = reg.db.execute("SELECT COUNT(*) FROM registry_source_revisions")
    for more in ({}, {"title": "Changed"}, {"title": "Old", "updatedAt": lin.to_iso(T0 - 30)}):
        again = await put(issue | more)
        assert again["structuredContent"]["existing"] is True
        assert row(reg, "HAI-1") == before and rows(reg) == 1
    assert reg.db.execute("SELECT COUNT(*) FROM registry_source_revisions") == revisions


@pytest.mark.parametrize("stored", ["filed", "imported", "imported without a version"])
async def test_a_stored_ticket_takes_only_a_newer_priority_and_due_date(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
    stored,
):
    parent = node(fake, "HAI-9")
    issue = node(fake, "HAI-1", priority=2, priorityLabel="High")
    if stored == "filed":
        await put(parent)
        await put(issue)
    elif stored == "imported":
        importer(reg, client, clock).run(apply=True)
    else:
        items = [lin.issue_item(n) | {"source_version": 0} for n in (parent, issue)]
        reg.import_items("linear", items, lin.IMPORT_ACTOR, corpus=rp.CORPUS_TAG)
    before, linked = row(reg, "HAI-1"), links(reg)
    other = {"title": "Changed", "description": "Changed", "parent": {"id": "uuid-HAI-9"}}
    other |= {"state": {"name": "Done", "type": "completed"}, "archivedAt": lin.to_iso(T0)}
    urgent = {"priority": 1, "priorityLabel": "Urgent", "dueDate": "2027-01-15"}
    for stamp in (T0 - 20, T0 - 30):  # Equal and older.
        await put(issue | other | urgent | {"updatedAt": lin.to_iso(stamp)})
        assert row(reg, "HAI-1") == before

    done = await put(issue | other | urgent | {"updatedAt": lin.to_iso(T0 - 5)})
    assert done["structuredContent"]["existing"] is True
    after = row(reg, "HAI-1")
    new = {"priority": 1, "priority_label": "Urgent", "due_date": "2027-01-15"}
    assert {k: after[k] for k in new} == new and links(reg) == linked
    changed = {k for k in after if after[k] != before[k]}
    assert changed <= {*new, "source_refs", "updated_at"}  # Not its version or text's time.
    # A call that is older than those values comes late.
    await put(issue | {"priority": 4, "updatedAt": lin.to_iso(T0 - 8)})
    assert row(reg, "HAI-1") == after
    # The same values again, but newer. Then one from in between.
    await put(issue | urgent | {"updatedAt": lin.to_iso(T0 - 3)})
    await put(issue | {"priority": 4, "updatedAt": lin.to_iso(T0 - 4)})
    assert row(reg, "HAI-1")["priority"] == 1
    await put(issue | urgent | {"dueDate": None, "updatedAt": lin.to_iso(T0 - 2)})
    last = row(reg, "HAI-1")
    assert (last["due_date"], last["title"], last["body"]) == ("", before["title"], before["body"])
    assert links(reg) == linked
    # Another issue may not take its key either.
    assert "already imported" in error(await put(issue | {"id": "uuid-other", "updatedAt": NEW}))
    assert row(reg, "HAI-1") == last


async def test_a_stored_ticket_keeps_the_values_that_are_not_given(reg, fake):  # noqa: F811
    held = {"priority": 2, "priorityLabel": "High", "dueDate": "2027-01-15"}
    issue = node(fake, "HAI-1", **held)
    await put(issue)

    def values() -> tuple:
        return tuple(row(reg, "HAI-1")[k] for k in ("priority", "priority_label", "due_date"))

    # Linear holds another date too, but only the priority was asked for.
    new = {"priority": 1, "priorityLabel": "Urgent", "dueDate": "2027-03-01"}
    before = row(reg, "HAI-1")
    await put(issue | new | {"updatedAt": lin.to_iso(T0 - 9)}, linear_values=[])
    assert row(reg, "HAI-1") == before
    await put(issue | new | {"updatedAt": lin.to_iso(T0 - 8)}, linear_values=["priority"])
    assert values() == (1, "Urgent", "2027-01-15")
    await put(issue | new | {"updatedAt": lin.to_iso(T0 - 8)}, linear_values=["dueDate"])
    await put(issue | {"updatedAt": lin.to_iso(T0 - 9)}, linear_values=["priority"])
    assert values() == (1, "Urgent", "2027-03-01")
    # A field that the issue leaves out is not cleared, also when it is asked for.
    part = {k: v for k, v in issue.items() if k not in ("dueDate", "priority", "priorityLabel")}
    await put(part | {"updatedAt": lin.to_iso(T0 - 7)})
    await put(part | {"updatedAt": lin.to_iso(T0 - 6)}, linear_values=["dueDate"])
    assert values() == (1, "Urgent", "2027-03-01")
    await put(issue | {"dueDate": None, "updatedAt": lin.to_iso(T0 - 5)}, linear_values=["dueDate"])
    assert values() == (1, "Urgent", "")
    for bad in (["title"], "priority", [["priority"]]):
        assert "linear_values is a list of" in error(await put(issue, linear_values=bad))
    # A ticket that is not stored yet is stored whole.
    await put(node(fake, "HAI-2", **held), linear_values=[])
    assert row(reg, "HAI-2")["due_date"] == "2027-01-15"


@pytest.mark.parametrize("real", [True, False])
async def test_the_next_import_restores_what_linear_holds(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
    real,
):
    """Also when Linear never had the change, so that its version is the one already stored."""
    issue = node(fake, "HAI-1", priority=2, priorityLabel="High")
    importer(reg, client, clock).run(apply=True)
    before = row(reg, "HAI-1")
    await put(issue | {"priority": 1, "priorityLabel": "Urgent", "updatedAt": lin.to_iso(T0 - 5)})
    assert row(reg, "HAI-1")["priority"] == 1
    held = dict(issue)
    if real:
        held |= {"priority": 1, "title": "Renamed", "updatedAt": lin.to_iso(T0 - 5)}
    [result] = reg.import_items(
        "linear", [lin.issue_item(held)], lin.IMPORT_ACTOR, corpus=rp.CORPUS_TAG
    )
    assert result["outcome"] == "updated"
    work = row(reg, "HAI-1")
    assert (work["priority"], work["title"]) == ((1, "Renamed") if real else (2, before["title"]))
    assert work["source_version"] == lin.version(held["updatedAt"]) and work["source_refs"] == {}


async def test_the_sync_corrects_content_that_linear_does_not_hold(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    """Also at Linear's exact version, and when the filer named a later one."""
    for key, stamp in (("HAI-1", None), ("HAI-2", "2099-01-01T00:00:00Z")):
        issue = node(fake, key)
        await put(
            issue
            | {"title": "Wrong", "description": "Wrong", "updatedAt": stamp or issue["updatedAt"]}
        )
        assert row(reg, key)["title"] == "Wrong"
    importer(reg, client, clock).run(apply=True)
    for key in ("HAI-1", "HAI-2"):
        work = row(reg, key)
        assert (work["title"], work["body"]) == ("Add the report", "Send it.\n\nOn Monday.")
        assert work["source_updated_at"] == T0 - 20


async def test_an_issue_that_the_sync_would_not_read_is_refused(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    """Nothing would ever confirm or correct such a copy."""
    stored = node(fake, "HAI-1")
    importer(reg, client, clock).run(apply=True)
    old = node(fake, "HAI-2")
    assert not (await put(node(fake, "HAI-3")))["isError"]  # The next pass still reads it.
    clock.now += 10 * lin.WATERMARK_OVERLAP
    importer(reg, client, clock).run(apply=True, incremental_only=True)
    clock.now += 10 * lin.WATERMARK_OVERLAP
    importer(reg, client, clock).run(apply=True, incremental_only=True)
    count = rows(reg)
    late = old | {"id": "uuid-HAI-4", "identifier": "HAI-4"}
    assert "last pass" in error(await put(late)) and rows(reg) == count
    # The same holds for new values of a stored ticket. A call with nothing new is no error.
    before = row(reg, "HAI-1")
    newer = stored | {"priority": 1, "updatedAt": lin.to_iso(T0 + 1)}
    assert "last pass" in error(await put(newer))
    assert not (await put(stored))["isError"] and row(reg, "HAI-1") == before
    fresh = late | {"createdAt": lin.to_iso(clock.now), "updatedAt": lin.to_iso(clock.now)}
    assert not (await put(fresh))["isError"]


async def test_a_link_to_a_ticket_not_stored_yet_waits_for_the_sync(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    node(fake, "HAI-1")
    node(fake, "HAI-2")
    blocks = {"nodes": [{"type": "blocks", "relatedIssue": {"id": "uuid-HAI-2"}}]}
    await put(node(fake, "HAI-3", parent={"id": "uuid-HAI-1"}, relations=blocks))
    assert row(reg, "HAI-3")["sync_status"] == "pending_links" and links(reg) == set()
    importer(reg, client, clock).run(apply=True)
    assert row(reg, "HAI-3")["sync_status"] == "synced"
    assert links(reg) == {("hai-1", "hai-3", "parent_of"), ("hai-3", "hai-2", "blocks")}


async def test_only_the_import_takes_over_work_recorded_by_hand(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    await reg.put_work({"ticket": "HAI-1", "title": "Note", "goal": "Ship", "scope": "org"}, AGENT)
    before = reg.get("hai-1")
    result = await put(node(fake, "HAI-1"))
    assert result["structuredContent"]["existing"] is True and reg.get("hai-1") == before
    importer(reg, client, clock).run(apply=True)
    work = row(reg, "HAI-1")
    assert (work["title"], work["goal"], rows(reg)) == ("Add the report", "Ship", 1)


@pytest.mark.parametrize("filed_first", [True, False])
async def test_what_people_record_under_a_wrong_key_stays_there(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
    filed_first,
):
    note = {"title": "Note", "scope": "org"}
    issue = node(fake, "HAI-1")
    if filed_first:
        await put(issue | {"identifier": "HAI-999"})
        reg.update_work("hai-999", {"goal": "Ship"}, AGENT, rp.reader())
    else:
        await reg.put_work({**note, "ticket": "HAI-999", "goal": "Ship"}, AGENT)
        await put(issue | {"identifier": "HAI-999"})
    await reg.put_work({**note, "ticket": "ENG-5"}, AGENT)
    reg.link_work("hai-999", "eng-5", "blocks", AGENT, rp.reader())
    importer(reg, client, clock).run(apply=True)
    real, local = row(reg, "HAI-1"), reg.get("hai-999")
    assert (real["source_id"], real["title"], real["goal"]) == ("uuid-HAI-1", "Add the report", "")
    assert (local["source_system"], local["goal"]) == ("", "Ship")
    assert links(reg) == {("hai-999", "eng-5", "blocks")} and rows(reg) == 3


async def test_the_same_link_under_both_keys_stays_with_its_evidence(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    note = {"title": "Note", "scope": "org"}
    issue = node(fake, "HAI-1")
    await put(issue | {"identifier": "HAI-999"})
    for key in ("HAI-1", "ENG-5"):
        await reg.put_work({**note, "ticket": key}, AGENT)
    for source, target in (("hai-999", "eng-5"), ("hai-1", "eng-5")):
        reg.link_work(source, target, "blocks", AGENT, rp.reader())
    query = (
        "SELECT id, source_id, target_id, type, pair_key FROM registry_relationships ORDER BY id"
    )
    proof = "SELECT * FROM registry_relationship_evidence ORDER BY 1, 2"
    before, evidence = reg.db.execute(query), reg.db.execute(proof)
    assert len(before) == 2
    importer(reg, client, clock).run(apply=True)
    assert row(reg, "HAI-1")["source_id"] == "uuid-HAI-1"
    assert reg.db.execute(query) == before and reg.db.execute(proof) == evidence


@pytest.mark.parametrize("winner", ["sync", "filer"])
async def test_a_filing_that_loses_a_race_changes_nothing(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    winner,
):
    issue = node(fake, "HAI-1")
    parent = node(fake, "HAI-2")
    await put(parent)
    if winner == "sync":
        importer(reg, client, clock).run(apply=True)
    else:
        await put(issue)
    before = row(reg, "HAI-1")
    revisions = reg.db.execute("SELECT COUNT(*) FROM registry_source_revisions")
    found, reads = reg.by_source, []

    def misses_once(system, source_id, kind=None):
        reads.append(source_id)
        return None if len(reads) == 1 else found(system, source_id, kind)

    monkeypatch.setattr(reg, "by_source", misses_once)
    late = await put(issue | {"title": "Late", "parent": {"id": "uuid-HAI-2"}})
    assert late["structuredContent"]["existing"] is True and len(reads) > 1
    assert row(reg, "HAI-1") == before and links(reg) == set()
    assert reg.db.execute("SELECT COUNT(*) FROM registry_source_revisions") == revisions


async def test_work_the_filer_cannot_see_is_neither_shown_nor_changed(reg, fake):  # noqa: F811
    await reg.put_work(
        {"ticket": "HAI-1", "title": "Note", "goal": "Secret", "scope": "org"}, AGENT
    )
    reg.db.execute("UPDATE registry_work SET corpus_id = 'another'")
    before = reg.get("hai-1")
    assert "Secret" not in error(await put(node(fake, "HAI-1")))
    assert reg.get("hai-1") == before and rows(reg) == 1


async def test_a_stored_linear_id_does_not_answer_for_another_key(reg, fake):  # noqa: F811
    issue = node(fake, "HAI-1")
    await put(issue)
    before = row(reg, "HAI-1")
    assert "already stored as HAI-1" in error(await put(issue | {"identifier": "HAI-2"}))
    assert row(reg, "HAI-1") == before and rows(reg) == 1


async def test_only_a_confirmed_key_keeps_resolving_after_a_move(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    issue = node(fake, "HAI-1")
    await put(issue | {"identifier": "HAI-999"})
    importer(reg, client, clock).run(apply=True)
    assert row(reg, "HAI-1")["source_id"] == "uuid-HAI-1" and rows(reg) == 1
    for name in ("hai-999", "HAI-999"):
        with pytest.raises(NotFound):
            reg.get(name)
    with pytest.raises(NotFound):
        row(reg, "HAI-999")
    work = reg.get("hai-1")
    with reg.db.transaction():
        reg._move_work(work, "hai-7", "linear")  # Linear moved a ticket that is confirmed.
    assert reg.get("hai-1")["id"] == "hai-7"


async def test_a_team_outside_the_policy_is_refused(reg, fake):  # noqa: F811
    outside = node(fake, "SEC-1")
    assert "team" in error(await put(outside))
    # Neither the key nor the id of an admitted team opens it for another one.
    assert "team" in error(await put(outside | {"team": {"id": "team-HAI", "key": "HAI"}}))
    assert "team" in error(await put(node(fake, "HAI-1") | {"team": {"id": "x", "key": "HAI"}}))
    assert rows(reg) == 0


async def test_only_a_reader_of_the_corpus_may_add_to_it(reg, fake):  # noqa: F811
    issue = node(fake, "HAI-1")
    assert error(await put(issue, AGENT)) == "not found"
    with rp.policy(rp.manifest(enabled=False)):
        assert error(await put(issue)) == "not found"
    assert rows(reg) == 0


async def test_an_issue_that_is_not_whole_is_refused(reg, fake):  # noqa: F811
    issue = node(fake, "HAI-1")
    for name in ("id", "identifier", "title", "url", "createdAt", "updatedAt", "team"):
        assert name in error(await put({k: v for k, v in issue.items() if k != name}))
    assert "description" in error(await put({k: v for k, v in issue.items() if k != "description"}))
    for bad in (
        {"updatedAt": "soon"},
        {"parent": {"key": 1}},
        {"state": "Todo"},
        {"relations": [1]},
    ):
        assert "form that Linear returns" in error(await put(issue | bad)), bad
    more = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
    assert "more relations" in error(await put(issue | {"relations": more}))
    assert "object" in error(await put(json.dumps(issue)))
    assert "leave out title" in error(await put(issue, title="Mine"))
    assert "leave out id" in error(await put(issue, id="hai-1"))
    assert "different tickets" in error(await put(issue, ticket="HAI-2"))
    assert rows(reg) == 0
    assert not (await put(issue | {"description": None}, ticket="hai-1"))["isError"]
    assert row(reg, "HAI-1")["body"] == ""


async def test_who_filed_it_is_recorded_and_no_decision_is_read_from_it(reg, fake):  # noqa: F811
    await put(node(fake, "HAI-1", description="## Decision\n\nDecision: we ship on Monday."))
    [(labels,)] = reg.db.execute(
        "SELECT source_labels FROM registry_source_revisions WHERE source_type = 'registry_write'"
    )
    assert json.loads(labels)["actor"] == f"agent:{rp.READER_SUB}"
    assert reg.db.execute("SELECT COUNT(*) FROM registry_decisions")[0][0] == 0


async def test_a_wrong_linear_id_never_blocks_the_import_of_its_key(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    await put(node(fake, "HAI-1"))
    real = node(fake, "HAI-2")
    await put(real | {"id": "uuid-wrong", "title": "Wrong", "parent": {"id": "uuid-HAI-1"}})
    assert links(reg) == {("hai-1", "hai-2", "parent_of")}
    # Another filer may not take the key. Only the import may.
    assert "already imported" in error(await put(real))
    out = importer(reg, client, clock).run(apply=True)
    assert "already imported" not in json.dumps(out)
    work = row(reg, "HAI-2")
    assert (work["source_id"], work["title"]) == ("uuid-HAI-2", "Add the report")
    assert work["source_version"] == lin.version(real["updatedAt"])
    assert rows(reg) == 2 and links(reg) == set()


async def test_a_child_follows_its_parent_and_not_the_parent_s_wrong_key(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    """The parent was filed under HAI-2, which is another issue's key."""
    parent, other = node(fake, "HAI-1", title="Parent"), node(fake, "HAI-2", title="Other")
    child = node(fake, "HAI-3", parent={"id": "uuid-HAI-1"})
    await put(parent | {"identifier": "HAI-2"})
    who = Actor("agent", "linear-import", "")
    reg.import_items("linear", [lin.issue_item(child)], who, corpus=rp.CORPUS_TAG)
    assert links(reg) == {("hai-2", "hai-3", "parent_of")}
    reg.import_items("linear", [lin.issue_item(other)], who, corpus=rp.CORPUS_TAG)
    assert row(reg, "HAI-2")["title"] == "Other" and links(reg) == set()
    assert row(reg, "HAI-3")["sync_status"] == "pending_links"
    importer(reg, client, clock).run(apply=True)
    assert links(reg) == {("hai-1", "hai-3", "parent_of")}
    assert row(reg, "HAI-3")["sync_status"] == "synced"


async def test_each_key_keeps_its_own_plan_when_a_copy_moves(
    reg,  # noqa: F811
    fake,  # noqa: F811
    client,  # noqa: F811
    clock,  # noqa: F811
):
    issue = node(fake, "HAI-1")
    await put(issue | {"identifier": "HAI-999"})
    reg.update_work("hai-999", {"goal": "Nines", "plan": "Old"}, AGENT, rp.reader())
    await reg.put_work({"ticket": "HAI-1", "title": "Note", "goal": "One", "scope": "org"}, AGENT)
    importer(reg, client, clock).run(apply=True)
    real, local = row(reg, "HAI-1"), reg.get("hai-999")
    assert (real["goal"], real["plan"]) == ("One", "")
    assert (local["goal"], local["plan"]) == ("Nines", "Old")


async def test_a_wrong_key_is_corrected_by_the_import(reg, fake, client, clock):  # noqa: F811
    """Two copies with each other's key end as Linear has them."""
    first, second = node(fake, "HAI-1", title="One"), node(fake, "HAI-2", title="Two")
    await put(first | {"identifier": "HAI-2"})
    await put(second | {"identifier": "HAI-1"})
    importer(reg, client, clock).run(apply=True)
    for key, title in (("HAI-1", "One"), ("HAI-2", "Two")):
        assert (row(reg, key)["title"], row(reg, key)["source_id"]) == (title, f"uuid-{key}")
    assert rows(reg) == 2


def test_the_tool_names_every_field_that_the_import_reads():
    [tool] = [tool for tool in mcp.TOOLS if tool["name"] == "put_work"]
    named = tool["inputSchema"]["properties"]["linear_issue"]["description"]
    wanted = " ".join(lin.ISSUES_QUERY.split("nodes {", 1)[1].split())
    assert set(named.split("create: ")[1].rstrip(".").split()) == set(wanted.split())
