"""``GET /api/registry/plan/graph``: the reader filter, the finished window and the
left-out count of each group. Every ticket, person and company is made up."""

from __future__ import annotations

import asyncio

import pytest

from mira.registry import (
    plan_read,
    roadmap_inherit,
    roadmap_read,
    roadmap_signals,
    set_registry,
    wording,
)
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.wording import NOBODY
from tests.server_db import BACKENDS, fresh_database
from tests.test_process_map import PERSON, decide, make_file
from tests.test_process_map import load as load_map
from tests.test_roadmap import NOW, at, client
from tests.test_roadmap import load as load_roadmap

PRIVATE = AccessContext(corpus_ids=frozenset({"private"}))
OLD, RECENT = at("2029-06-01"), at("2031-04-10")


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path):
    NOW[0] = at("2031-04-20")

    def build(**kwargs):
        registry = Registry(RegistryDB(**kwargs), judge=None, clock=lambda: NOW[0])
        set_registry(registry)
        return registry

    if request.param == "sqlite":
        yield build(path=str(tmp_path / "r.db"))
    else:
        with fresh_database(request.param) as url:
            yield build(url=url)
    set_registry(None)


def ticket(reg, key, status="Todo", moved=RECENT, *, parent="", title="", corpus=""):
    fields = {"title": title or f"Ticket {key}", "scope": "org", "ticket": key}
    asyncio.run(reg.put_work(fields, PERSON))
    if parent:
        reg.link_work(parent.lower(), key.lower(), "parent_of", PERSON)
    reg.db.execute(
        "UPDATE registry_work SET status_name = ?, updated_at = ?, corpus_id = ? WHERE id = ?",
        [status, moved, corpus, key.lower()],
    )


def place(reg, key, job="j2", state="placed"):
    map_id, node = reg.db.execute(
        "SELECT map_id, id FROM map_nodes WHERE node_kind = 'job' AND ext_id = ?", [job]
    )[0]
    reg.db.execute(
        "INSERT INTO map_work_links (id, map_id, node_id, work_id, state) VALUES (?, ?, ?, ?, ?)",
        [f"l-{key}", map_id, node, key.lower(), state],
    )


def read(reg, window="90", access=None):
    with reg.db.transaction(snapshot=True):
        return plan_read.graph(reg.db, NOW[0], access or DENIED, NOBODY, window)


def by_key(rows, field="key"):
    return {r[field]: r for r in rows}


def world(reg):
    """An epic with an open, a recent and two old finished children, on a job and
    linked to roadmap items. ``LIB-9`` is in a corpus the reader is not in."""
    ticket(reg, "LIB-100", "In Progress", title="Lending epic")
    ticket(reg, "LIB-1", "Done", OLD, parent="LIB-100")
    ticket(reg, "LIB-2", "Canceled", OLD, parent="LIB-100")
    ticket(reg, "LIB-3", "Done", RECENT, parent="LIB-100")
    ticket(reg, "LIB-4", "Todo", OLD, parent="LIB-100")
    ticket(reg, "LIB-9", "Done", OLD, parent="LIB-100", corpus="private")
    load_map(reg, make_file())
    for key in ("LIB-1", "LIB-3", "LIB-4", "LIB-9"):
        place(reg, key)
    load_roadmap(reg)


def test_the_window_drops_finished_tickets_only_and_each_group_counts_them(reg):
    world(reg)
    out = read(reg)
    tickets = by_key(out["tickets"])
    assert set(tickets) == {"LIB-100", "LIB-3", "LIB-4"}
    assert tickets["LIB-4"]["state"] == "todo" and tickets["LIB-4"]["parent"] == "LIB-100"
    assert tickets["LIB-4"]["jobs"] == ["acme/j2"]
    assert tickets["LIB-4"]["moved"] == int(OLD)
    [epic] = out["epics"]
    assert (epic["key"], epic["title"], epic["left_out"]) == ("LIB-100", "Lending epic", 2)
    [acme] = out["maps"]
    jobs, processes = by_key(acme["jobs"], "id"), by_key(acme["processes"], "id")
    assert jobs["acme/j2"]["left_out"] == 1 and jobs["acme/j3"]["left_out"] == 0
    assert jobs["acme/j2"]["activity"] == "Quote"
    assert processes[jobs["acme/j2"]["process"]]["left_out"] == 1
    [library] = [r for r in out["roadmaps"] if r["key"] == "library"]
    items, initiatives = by_key(library["items"]), by_key(library["initiatives"])
    assert items["library/cp-cards"]["left_out"] == 1  # LIB-1
    assert items["library/cp-guide"]["left_out"] == 1  # LIB-2
    assert initiatives["desk"]["left_out"] == 2
    assert initiatives["lending"]["left_out"] == 2  # its initiatives' too
    assert out["left_out"] == {"total": 2, "no_epic": 0, "no_job": 1, "no_item": 0}


@pytest.mark.parametrize(("window", "left"), [("30", 3), ("365", 2), ("all", 0)])
def test_each_window(reg, window, left):
    world(reg)
    ticket(reg, "LIB-5", "Done", NOW[0] - 45 * 86400, parent="LIB-100")
    out = read(reg, window)
    assert out["left_out"]["total"] == left
    assert len(out["tickets"]) + left == 6


def test_an_unreadable_ticket_appears_nowhere_and_in_no_count(reg):
    world(reg)
    ticket(reg, "LIB-6", "Todo", corpus="private", title="Secret plan")
    mine = decide(reg, {"title": "Open", "scope": "org", "ticket": "LIB-4", "body": "x"})
    theirs = decide(reg, {"title": "Closed", "scope": "org", "ticket": "LIB-4", "body": "y"})
    unread = decide(reg, {"title": "Under it", "scope": "org", "ticket": "LIB-9", "body": "z"})
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = 'private' WHERE id = ?", [theirs["id"]]
    )
    before = read(reg)
    assert before["decisions"] == {"LIB-4": [mine["id"]]}
    text = str(before)
    for secret in ("LIB-6", "LIB-9", "Secret plan", theirs["id"], unread["id"]):
        assert secret not in text

    reg.db.execute("DELETE FROM registry_work WHERE id IN ('lib-6', 'lib-9')")
    reg.db.execute("DELETE FROM map_work_links WHERE work_id = 'lib-9'")
    gone = read(reg)
    for part in ("tickets", "epics", "maps", "decisions", "left_out"):
        assert gone[part] == before[part]

    ticket(reg, "LIB-9", "Done", OLD, parent="LIB-100", corpus="private")
    assert read(reg, access=PRIVATE)["left_out"]["total"] == 3


def test_several_roadmaps_share_one_ticket_body_scan(reg, monkeypatch):
    world(reg)
    load_roadmap(
        reg,
        [
            {
                "format": "kory-roadmap/1",
                "roadmap": {"key": "archive", "name": "Archive"},
                "initiatives": [
                    {
                        "key": "stacks",
                        "name": "Stacks",
                        "owner": "pat@example.com",
                        "items": [{"key": "dl-index", "title": "Index", "date": "2031-06-13"}],
                    }
                ],
            }
        ],
    )
    reg.db.execute(
        "UPDATE registry_work SET body = 'Roadmap-Item: archive/dl-index' WHERE id = 'lib-4'"
    )
    scans, scan = [], roadmap_inherit.marked_work
    monkeypatch.setattr(roadmap_inherit, "marked_work", lambda db: scans.append(1) or scan(db))
    out = read(reg)
    assert len(out["roadmaps"]) == 3 and len(scans) == 1
    assert "archive/dl-index" in by_key(out["tickets"])["LIB-4"]["items"]


def test_a_decision_belongs_to_a_ticket_by_its_field_in_any_case_or_its_link(reg):
    world(reg)
    linked = decide(reg, {"title": "Linked only", "scope": "org", "body": "a"})
    lower = decide(reg, {"title": "Lower case", "scope": "org", "ticket": "LIB-4", "body": "b"})
    dropped = decide(reg, {"title": "Link withdrawn", "scope": "org", "body": "c"})
    reg.db.execute("UPDATE registry_decisions SET ticket = 'lib-4' WHERE id = ?", [lower["id"]])
    for decision in (linked, dropped):
        reg.link_work("lib-4", decision["id"], "records", PERSON)
    reg.db.execute(
        "UPDATE registry_relationships SET status = 'withdrawn' WHERE target_id = ?",
        [dropped["id"]],
    )
    out = read(reg)
    assert set(out["decisions"]["LIB-4"]) == {linked["id"], lower["id"]}
    [acme] = out["maps"]
    assert by_key(acme["jobs"], "id")["acme/j2"]["decisions"] == 2


def test_a_link_counts_from_a_work_id_that_is_not_the_ticket_key(reg):
    world(reg)
    ticket(reg, "LIB-5")
    reg.db.execute("UPDATE registry_work SET id = 'w-5' WHERE id = 'lib-5'")
    place(reg, "w-5")
    linked = decide(reg, {"title": "Linked only", "scope": "org", "body": "a"})
    reg.link_work("w-5", linked["id"], "records", PERSON)
    out = read(reg)
    assert out["decisions"]["LIB-5"] == [linked["id"]]
    [acme] = out["maps"]
    assert by_key(acme["jobs"], "id")["acme/j2"]["decisions"] == 1


def test_a_work_id_wins_over_another_tickets_key(reg):
    """``LIB-5`` is stored as ``lib-6`` and ``LIB-6`` as ``w-6``."""
    world(reg)
    for key, work in (("LIB-6", "w-6"), ("LIB-5", "lib-6")):
        ticket(reg, key)
        reg.db.execute("UPDATE registry_work SET id = ? WHERE id = ?", [work, key.lower()])
    place(reg, "lib-6")
    linked = decide(reg, {"title": "Linked only", "scope": "org", "body": "a"})
    reg.link_work("lib-6", linked["id"], "records", PERSON)
    out = read(reg)
    assert out["decisions"] == {"LIB-5": [linked["id"]]}
    [acme] = out["maps"]
    assert by_key(acme["jobs"], "id")["acme/j2"]["decisions"] == 1


def test_a_link_counts_only_on_the_job_of_the_work_item_it_comes_from(reg):
    """``lib-6`` names no ticket and ``w-6`` names ``LIB-6``: one key, two items."""
    world(reg)
    ticket(reg, "LIB-6")
    ticket(reg, "LIB-7")
    reg.db.execute("UPDATE registry_work SET ticket = '' WHERE id = 'lib-6'")
    reg.db.execute("UPDATE registry_work SET id = 'w-6', ticket = 'LIB-6' WHERE id = 'lib-7'")
    place(reg, "lib-6", "j2")
    place(reg, "w-6", "j3")
    linked = decide(reg, {"title": "Linked only", "scope": "org", "body": "a"})
    reg.link_work("lib-6", linked["id"], "records", PERSON)
    out = read(reg)
    assert out["decisions"] == {"lib-6": [linked["id"]]}
    jobs = by_key(out["maps"][0]["jobs"], "id")
    assert (jobs["acme/j2"]["decisions"], jobs["acme/j3"]["decisions"]) == (1, 0)


def test_a_left_out_work_item_sends_no_decision_under_a_shared_key(reg):
    world(reg)
    ticket(reg, "LIB-6", "Done", OLD)
    ticket(reg, "LIB-7")
    reg.db.execute("UPDATE registry_work SET ticket = '' WHERE id = 'lib-6'")
    reg.db.execute("UPDATE registry_work SET id = 'w-6', ticket = 'LIB-6' WHERE id = 'lib-7'")
    place(reg, "lib-6")
    linked = decide(reg, {"title": "Linked only", "scope": "org", "body": "a"})
    reg.link_work("lib-6", linked["id"], "records", PERSON)
    out = read(reg)
    [shown] = [r for r in out["tickets"] if r["key"] == "LIB-6"]
    assert shown["id"] == "w-6" and out["decisions"] == {}
    assert by_key(out["maps"][0]["jobs"], "id")["acme/j2"]["decisions"] == 1
    every = read(reg, "all")
    assert sorted(r["id"] for r in every["tickets"] if r["key"] == "LIB-6") == ["lib-6", "w-6"]
    assert every["decisions"] == {"lib-6": [linked["id"]]}
    assert [r for r in every["tickets"] if r["key"] != "LIB-6" and "id" in r] == []


def test_an_old_finished_epic_keeps_its_place_and_is_not_counted_as_left_out(reg):
    ticket(reg, "LIB-10", "In Progress")
    ticket(reg, "LIB-20", "Done", OLD, parent="LIB-10")
    ticket(reg, "LIB-21", parent="LIB-20")
    load_map(reg, make_file())
    place(reg, "LIB-20")
    load_roadmap(reg)
    mine = decide(reg, {"title": "On the epic", "scope": "org", "ticket": "LIB-20", "body": "x"})
    reg.db.execute(
        "UPDATE registry_work SET body = 'Roadmap-Item: library/dl-holds' WHERE id = 'lib-20'"
    )
    out = read(reg)
    assert set(by_key(out["tickets"])) == {"LIB-10", "LIB-21"}
    epics = by_key(out["epics"])
    assert epics["LIB-20"]["parent"] == "LIB-10"
    assert epics["LIB-20"]["jobs"] == ["acme/j2"]
    assert "library/dl-holds" in epics["LIB-20"]["items"]
    assert epics["LIB-10"]["left_out"] == 0
    assert out["decisions"]["LIB-20"] == [mine["id"]]
    assert by_key(out["maps"][0]["jobs"], "id")["acme/j2"]["left_out"] == 0
    assert out["left_out"] == {"total": 0, "no_epic": 0, "no_job": 0, "no_item": 0}


def test_a_child_of_two_parents_counts_under_each_and_once_in_total(reg):
    ticket(reg, "LIB-10")
    ticket(reg, "LIB-11")
    ticket(reg, "LIB-20", "Done", OLD, parent="LIB-10")
    # ``link_work`` refuses a second parent; stored rows can still hold one.
    cols = "type, status, created_at"
    reg.db.execute(
        f"INSERT INTO registry_relationships (id, source_id, target_id, {cols}) "  # noqa: S608
        f"SELECT 'second', 'lib-11', target_id, {cols} FROM registry_relationships "
        "WHERE target_id = 'lib-20' AND type = 'parent_of'"
    )
    out = read(reg)
    assert {e["key"]: e["left_out"] for e in out["epics"]} == {"LIB-10": 1, "LIB-11": 1}
    assert out["left_out"]["total"] == 1


def test_a_retired_ticket_and_a_suggested_job_are_not_in_the_graph(reg):
    world(reg)
    ticket(reg, "LIB-7")
    ticket(reg, "LIB-8")
    place(reg, "LIB-7", state="suggested")
    reg.db.execute("UPDATE registry_work SET status = 'retired' WHERE id = 'lib-8'")
    tickets = by_key(read(reg)["tickets"])
    assert "jobs" not in tickets["LIB-7"] and "LIB-8" not in tickets


def test_a_finished_ticket_with_no_known_last_move_is_sent(reg):
    ticket(reg, "LIB-1", "Done", OLD)
    reg.db.execute("UPDATE registry_work SET source_system = 'linear', corpus_id = 'private'")
    [row] = read(reg, access=PRIVATE)["tickets"]
    assert "moved" not in row and "age" not in row


def test_item_state_is_the_roadmaps_own(reg):
    world(reg)
    view = roadmap_read.View(reg.db, "library", NOW[0])
    [library] = [r for r in read(reg)["roadmaps"] if r["key"] == "library"]
    assert {i["key"]: i["state"] for i in library["items"]} == {
        f"library/{k}": view.rm.state(k).state for k in view.rm.items
    }
    [desk] = [i for i in library["initiatives"] if i["key"] == "desk"]
    assert desk["track"] == view.rm.track("desk").as_dict()
    assert desk["jobs"] == ["library/j1"]
    assert by_key(read(reg)["tickets"])["LIB-3"]["items"] == ["library/dl-holds"]


@pytest.mark.parametrize(
    ("status", "idle"),
    [
        ("Done", True),
        ("Canceled", True),
        ("Todo", False),
        ("Backlog", False),
        ("In Progress", False),
    ],
)
def test_an_item_is_idle_when_its_linked_tickets_are_all_finished(reg, status, idle):
    world(reg)
    reg.db.execute("UPDATE registry_work SET status_name = ? WHERE id = 'lib-3'", [status])
    [library] = [r for r in read(reg)["roadmaps"] if r["key"] == "library"]
    items = by_key(library["items"])
    held = items["library/dl-holds"]  # LIB-3's item
    assert held.get("idle", False) is idle
    assert "unlinked" not in held
    view = roadmap_read.View(reg.db, "library", NOW[0])
    for key, row in items.items():
        z = view.rm.state(key.split("/")[1])
        assert (row.get("idle", False), row.get("unlinked", False)) == (z.idle, not z.linked)
    assert any(row.get("unlinked") and "idle" not in row for row in items.values())


@pytest.mark.parametrize("with_ticket", [False, True])
def test_a_switched_off_repositorys_pull_request_changes_neither_idle_nor_unlinked(
    reg, monkeypatch, with_ticket
):
    world(reg)
    reg.db.execute("UPDATE registry_work SET status_name = 'Done' WHERE id = 'lib-3'")
    if not with_ticket:
        reg.db.execute("DELETE FROM roadmap_work_links WHERE work_id = 'lib-3'")
    monkeypatch.setattr(roadmap_signals, "record_visible", lambda record, disabled: False)

    def flags():
        [library] = [r for r in read(reg)["roadmaps"] if r["key"] == "library"]
        row = by_key(library["items"])["library/dl-holds"]
        return row.get("idle", False), row.get("unlinked", False)

    before = flags()
    pull(reg, 7, "open", "lib-3")
    reg.db.execute(
        "INSERT INTO roadmap_pr_refs (repo, pr_number, kind, ref, origin) "
        "VALUES ('example/widget', 7, 'item', 'library/dl-holds', 'body')"
    )
    assert before == flags() == ((True, False) if with_ticket else (False, True))


def pull(reg, number, state, *works, deployed=0):
    reg.db.execute(
        "INSERT INTO roadmap_pull_requests (repo, pr_number, url, state, deployed_at, confirmed, "
        "updated_at) VALUES ('example/widget', ?, ?, ?, ?, 1, ?)",
        [number, f"https://example.test/pull/{number}", state, deployed, RECENT],
    )
    for work in works:
        reg.db.execute(
            "INSERT INTO roadmap_pr_refs (repo, pr_number, kind, ref, origin) "
            "VALUES ('example/widget', ?, 'work', ?, 'branch')",
            [number, work],
        )


def test_a_ticket_shows_one_pull_request_unless_it_names_unreadable_work(reg):
    world(reg)
    pull(reg, 1, "merged", "lib-4", deployed=RECENT)
    pull(reg, 2, "open", "lib-4")
    pull(reg, 3, "open", "lib-3", "lib-9")
    tickets = by_key(read(reg)["tickets"])
    assert tickets["LIB-4"]["pr"] == {"url": "https://example.test/pull/2", "state": "open"}
    assert "pr" not in tickets["LIB-3"]


def test_the_route_needs_a_session_and_a_known_window(reg):
    world(reg)
    assert client(reg, signed_in=False).get("/api/registry/plan/graph").status_code == 401
    api = client(reg)
    assert api.get("/api/registry/plan/graph?window=7").status_code == 400
    out = api.get("/api/registry/plan/graph").json()
    assert out["window"] == "90" and "LIB-9" not in str(out)
    assert {r["key"] for r in out["tickets"]} == {"LIB-100", "LIB-3", "LIB-4"}


def test_the_route_compresses_its_answer_for_a_client_that_accepts_it(reg):
    world(reg)
    web = client(reg)
    url = "/api/registry/plan/graph"
    packed = web.get(url, headers={"accept-encoding": "br, gzip"})
    assert packed.headers["content-encoding"] == "gzip"
    assert packed.headers["vary"] == "Accept-Encoding"
    assert (
        web.get(url, headers={"accept-encoding": "identity;q=0, *;q=1"}).headers["content-encoding"]
        == "gzip"
    )
    for header in ("identity", "gzip;q=0", "gzip;q=0., *;q=1", "*;q=0"):
        plain = web.get(url, headers={"accept-encoding": header})
        assert "content-encoding" not in plain.headers
        assert plain.json() == packed.json()


def test_the_route_reads_every_accept_encoding_line(reg):
    world(reg)
    web = client(reg)
    url = "/api/registry/plan/graph"
    lines = [("accept-encoding", "*;q=1"), ("accept-encoding", "gzip;q=0")]
    assert "content-encoding" not in web.get(url, headers=lines).headers
    lines = [("accept-encoding", "br"), ("accept-encoding", "gzip")]
    assert web.get(url, headers=lines).headers["content-encoding"] == "gzip"


def test_a_work_id_used_as_a_row_id_never_matches_another_rows_key(reg):
    """``lib-6`` and ``lib-7`` share ``LIB-6``; ``w-7`` has the ticket key ``lib-7``."""
    world(reg)
    for key in ("LIB-6", "LIB-7", "LIB-8"):
        ticket(reg, key)
    ticket(reg, "LIB-20", parent="LIB-7")
    reg.db.execute("UPDATE registry_work SET ticket = 'LIB-6' WHERE id = 'lib-7'")
    reg.db.execute("UPDATE registry_work SET id = 'w-7', ticket = 'lib-7' WHERE id = 'lib-8'")
    mine = {}
    for work in ("lib-7", "w-7"):
        mine[work] = decide(reg, {"title": f"On {work}", "scope": "org", "body": work})["id"]
        reg.link_work(work, mine[work], "records", PERSON)
    out = read(reg)
    assert out["decisions"] == {"lib-7": [mine["lib-7"]], "w-7": [mine["w-7"]]}
    rows = by_key(out["tickets"])
    assert rows["lib-7"]["id"] == "w-7"
    assert rows["LIB-20"]["parent"] == "lib-7"


def test_each_sent_decision_has_a_list_row_the_reader_may_read(reg):
    world(reg)
    mine, theirs = (
        decide(reg, {"title": title, "scope": "org", "ticket": "LIB-4", "body": title})["id"]
        for title in ("Lend for two weeks", "Closed matter")
    )
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'private' WHERE id = ?", [theirs])
    out = read(reg)
    assert set(out["decision_rows"]) == {mine}
    row = out["decision_rows"][mine]
    assert row["created_at"] and row["author_kind"] and "Closed matter" not in str(out)
    with reg.db.transaction(snapshot=True):
        listed = wording.present(reg.db, [{**reg.get(mine)}], NOBODY)[0]
    assert (row["plain_title"], row["plain_title_written"]) == (
        listed["plain_title"],
        listed["plain_title_written"],
    )
    assert set(read(reg, access=PRIVATE)["decision_rows"]) == {mine, theirs}


def linked(reg, decision, access=DENIED, window="90"):
    assert "linked" not in read(reg, window, access)
    with reg.db.transaction(snapshot=True):
        out = plan_read.graph(reg.db, NOW[0], access, NOBODY, window, decision)
    assert out["linked"]["decision"] == decision
    return out["linked"]["row"]


def made(reg, ticket_key="", *works):
    fields = {"title": f"Made {ticket_key} {works}", "scope": "org", "body": "x"}
    decision = decide(reg, fields | ({"ticket": ticket_key} if ticket_key else {}))["id"]
    for source in works:
        # A source may be a ticket key that no item has as its id, so link and move.
        if not reg.db.execute("SELECT 1 FROM registry_work WHERE id = 'spare-1'"):
            ticket(reg, "SPARE-1")
        reg.link_work("spare-1", decision, "records", PERSON)
        reg.db.execute(
            "UPDATE registry_relationships SET source_id = ? WHERE source_id = 'spare-1'", [source]
        )
    return decision


def rename(reg, work, new="", **columns):
    columns |= {"id": new} if new else {}
    sets = ", ".join(f"{name} = ?" for name in columns)
    reg.db.execute(f"UPDATE registry_work SET {sets} WHERE id = ?", [*columns.values(), work])


def test_a_link_opens_the_named_ticket_or_the_one_that_records_the_decision(reg):
    for key in ("LIB-1", "LIB-2", "LIB-3"):
        ticket(reg, key)
    ticket(reg, "LIB-4", "Done", OLD)  # left out of the window, and still named
    assert linked(reg, made(reg, "lib-1")) == "LIB-1"
    assert linked(reg, made(reg, "", "lib-2")) == "LIB-2"
    assert linked(reg, made(reg, "LIB-4")) == "LIB-4"
    assert linked(reg, made(reg, "LIB-1", "lib-2")) == "LIB-1"
    assert linked(reg, made(reg, "LIB-99", "lib-2")) == ""
    assert linked(reg, "dec_missing") == ""

    gone = made(reg, "LIB-1", "lib-3")  # recorded by a retired item of another ticket
    only = made(reg, "", "lib-3")
    rename(reg, "lib-3", status="retired")
    assert linked(reg, gone) == "LIB-1"
    assert linked(reg, only) == ""

    hidden = made(reg, "LIB-1")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'private' WHERE id = ?", [hidden])
    assert linked(reg, hidden) == "" and linked(reg, hidden, PRIVATE) == "LIB-1"


def test_a_link_tells_apart_two_tickets_with_one_key(reg):
    ticket(reg, "LIB-7", "Done", OLD)
    rename(reg, "lib-7", "work_b")
    ticket(reg, "LIB-7")
    rename(reg, "lib-7", "work_a")
    # Its own id comes before the key that both rows use.
    assert linked(reg, made(reg, "LIB-7", "lib-7", "work_b")) == "work_b"
    assert linked(reg, made(reg, "", "work_a")) == "work_a"
    # The key alone does not say which of the two rows is meant.
    assert linked(reg, made(reg, "LIB-7")) == ""
    assert linked(reg, made(reg, "LIB-7", "lib-7")) == ""
    assert linked(reg, made(reg, "", "lib-7")) == ""

    ticket(reg, "LIB-7")
    rename(reg, "lib-7", "work_c")
    missing = made(reg, "LIB-7", "work_c")
    rename(reg, "work_c", status="retired")
    assert linked(reg, missing) == ""  # no other row of the key stands in for it
    ticket(reg, "LIB-8")
    other = made(reg, "LIB-8", "work_c")
    rename(reg, "work_c", corpus_id="private")
    assert linked(reg, other) == "LIB-8"  # a link the reader cannot open is not there

    # A retired item of the named key: no live ticket of that key replaces it.
    rename(reg, "work_c", corpus_id="")
    assert linked(reg, made(reg, "LIB-7", "lib-7", "work_c")) == ""
    assert linked(reg, made(reg, "LIB-7", "work_a", "work_c")) == ""


def test_a_private_records_link_does_not_change_what_a_link_opens(reg):
    ticket(reg, "LIB-1")
    ticket(reg, "LIB-2", corpus="private")
    decision = made(reg, "LIB-1")
    without = linked(reg, decision)
    reg.link_work("lib-2", decision, "records", PERSON, access=PRIVATE)
    assert linked(reg, decision) == without == "LIB-1"


def test_a_link_reads_a_lower_case_key_as_the_graph_does(reg):
    ticket(reg, "LIB-1")
    rename(reg, "lib-1", "work_one")
    ticket(reg, "LIB-1", corpus="private")  # it owns ``lib-1``, unread by this reader
    decision = made(reg, "", "lib-1")
    assert read(reg)["decisions"] == {}
    assert linked(reg, decision) == ""
