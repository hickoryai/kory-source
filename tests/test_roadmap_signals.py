"""What sets Building and Shipped: sessions, pull requests, tickets and releases.

Run on every database the registry supports. Everything here is made up."""

# ruff: noqa: F811 - helpers take the imported ``reg`` fixture's value by its name

from __future__ import annotations

import time

import pytest

from mira.core.repository_control import RepositoryKey
from mira.registry import Actor, access, roadmap_read, roadmap_signals, roadmap_state
from mira.registry.agent_network import AgentNetwork
from mira.registry.db import RegistryDB
from mira.registry.realization import observe_github, observe_merge
from mira.registry.roadmap_import import LOCK_KEY
from tests.registry_policy import policy, reader
from tests.test_roadmap import (  # noqa: F401 - ``reg`` is a fixture
    NOW,
    add,
    at,
    load,
    reg,
    row_id,
    view_of,
    work,
)

REPO = "example/library"
ITEM = "cp-cards"
NAME = f"library/{ITEM}"
TICKET = "LIB-900"
SHA, SHA2 = "a" * 40, "b" * 40


def briefed(reg, key: str = ITEM) -> None:
    """An approved brief with work packet parts 1 to 5 ready."""
    item = row_id(reg, key)
    then = at("2031-03-01")
    add(reg, "briefs", item_id=item, status="approved", approved_at=then)
    talk = '{"conversations": [{"role": "r", "topic": "t", "held_on": "2031-03-01"}]}'
    approved = '{"approved_at": "2031-03-01", "ready_at": "2031-03-01", "requirements": ["x"]}'
    for part, content in ((1, talk), (2, approved), (5, approved)):
        add(reg, "packet_parts", item_id=item, part=part, content_json=content, updated_at=then)
    reg.db.execute(
        "UPDATE roadmap_briefs SET builds_on = 'the list', lives_at = 'the desk', "
        "look = 'as now', result = 'r', journey = 'j', proof_check = 'p', proof_level = 'l', "
        "outcome_check = 'o' WHERE item_id = ?",
        [item],
    )


@pytest.fixture
def lib(reg):  # noqa: F811
    load(reg)
    briefed(reg)
    assert state(reg).state == roadmap_state.BRIEFED
    return reg


def state(reg, key: str = ITEM):
    return view_of(reg).rm.state(key)


def shipped_at(reg, key: str = ITEM) -> float:
    return reg.db.execute("SELECT shipped_at FROM roadmap_items WHERE id = ?", [row_id(reg, key)])[
        0
    ][0]


def pull(reg, number=7, *, action="opened", repo=REPO, head=None, branch="pat/LIB-900-cards",
         body="", merged=False, closed=False, sha=SHA, updated=None) -> None:  # fmt: skip
    payload = {
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "head": {"ref": branch, "repo": {"full_name": head or repo}},
            "body": body,
            "updated_at": updated,
            "state": "closed" if closed or merged else "open",
            "merged": merged,
            "merge_commit_sha": sha if merged else None,
            "merged_at": "2031-04-18T00:00:00Z" if merged else None,
        },
    }
    observe_github("pull_request", payload, registry=reg)


def merge(reg, number=7, **kwargs) -> None:
    pull(reg, number, action="closed", merged=True, **kwargs)


def deploy(reg, *shas, when="2031-04-19", repo=REPO) -> dict:
    return roadmap_signals.observe_deploy(reg.db, reg.clock(), repo, shas, at(when))


def link(reg, ticket: str = TICKET, key: str = ITEM, status: str = "Todo") -> None:
    work(reg, ticket, status)
    reg.db.execute(
        "INSERT INTO roadmap_work_links (id, item_id, work_id, origin) VALUES (?, ?, ?, 'file')",
        [f"t_{ticket}", row_id(reg, key), ticket.lower()],
    )


def test_a_pull_request_builds_then_ships_only_once_released(lib):
    link(lib)
    pull(lib)
    assert state(lib).state == roadmap_state.BUILDING
    merge(lib)
    assert state(lib).state == roadmap_state.BUILDING
    assert shipped_at(lib) == 0
    assert deploy(lib, SHA) == {"commits": 1, "pull_requests": 1, "shipped_items": 1}
    assert state(lib).state == roadmap_state.SHIPPED
    assert shipped_at(lib) == at("2031-04-19")
    assert deploy(lib, SHA) == {"commits": 0, "pull_requests": 0, "shipped_items": 0}


def test_a_release_reported_before_the_merge_still_ships(lib):
    link(lib)
    deploy(lib, SHA)
    merge(lib)
    assert shipped_at(lib) == at("2031-04-19")


def test_every_linked_pull_request_must_be_released_but_a_closed_one_is_ignored(lib):
    link(lib)
    pull(lib, 7)
    pull(lib, 8)
    pull(lib, 9, action="closed", closed=True)
    merge(lib, 7)
    deploy(lib, SHA)
    assert state(lib).state == roadmap_state.BUILDING
    merge(lib, 8, sha=SHA2)
    deploy(lib, SHA2, when="2031-04-20")
    assert shipped_at(lib) == at("2031-04-20")


def test_an_open_ticket_does_not_hold_shipped_back(lib):
    link(lib, status="In Progress")
    merge(lib)
    deploy(lib, SHA)
    assert state(lib).state == roadmap_state.SHIPPED


def test_shipped_stays_when_later_work_opens(lib):
    link(lib)
    merge(lib, 7)
    deploy(lib, SHA)
    pull(lib, 8)
    assert state(lib).state == roadmap_state.SHIPPED


def test_without_an_approved_brief_work_is_not_building_but_can_ship(reg):  # noqa: F811
    load(reg)
    link(reg)
    pull(reg)
    assert state(reg).state == roadmap_state.TO_COME
    merge(reg)
    deploy(reg, SHA)
    assert state(reg).state == roadmap_state.SHIPPED


def test_a_body_names_its_item_and_an_edit_takes_it_back(lib):
    pull(lib, branch="tidy", body=f"Words.\n\nRoadmap-Item: {NAME}\n")
    assert state(lib).state == roadmap_state.BUILDING
    pull(lib, action="edited", branch="tidy", body="Words.")
    assert state(lib).state == roadmap_state.BRIEFED


def test_a_ticket_body_names_its_item_and_child_work_counts(lib):
    work(lib, "LIB-901", "Todo")
    lib.db.execute(
        "UPDATE registry_work SET body = ? WHERE id = 'lib-901'", [f"Roadmap-Item: {NAME}"]
    )
    work(lib, "LIB-902", "In Progress")
    lib.link_work("lib-901", "lib-902", "parent_of", Actor("human", "pat@example.com"))
    assert state(lib).state == roadmap_state.BUILDING


def test_a_child_that_names_another_item_counts_only_there(lib):
    link(lib)
    work(lib, "LIB-903", "In Progress")
    lib.db.execute(
        "UPDATE registry_work SET body = ? WHERE id = 'lib-903'",
        ["Roadmap-Item: library/dl-shelf"],
    )
    lib.link_work(TICKET.lower(), "lib-903", "parent_of", Actor("human", "pat@example.com"))
    assert "lib-903" not in view_of(lib).work[ITEM]
    assert "lib-903" in view_of(lib).work["dl-shelf"]


def test_a_fork_pull_request_is_ignored(lib):
    pull(lib, head="someone/library", body=f"Roadmap-Item: {NAME}")
    assert state(lib).state == roadmap_state.BRIEFED


def test_a_merge_report_links_by_its_sessions(lib):
    net = AgentNetwork(lib.db, clock=lib.clock)
    who = Actor("agent", "box-1", owner="pat@example.com")
    said = net.register(who, {"roadmap_item": NAME, "repo": REPO, "pr": "#12"})
    pull(lib, 12, branch="tidy")
    observe_merge(
        {
            "repo": REPO,
            "target_branch": "main",
            "merge_sha": SHA,
            "pr_number": 12,
            "session_ids": [said["session_id"]],
        },
        registry=lib,
    )
    deploy(lib, SHA)
    assert state(lib).state == roadmap_state.SHIPPED


def test_a_live_session_builds_and_its_links_outlive_it(lib):
    net = AgentNetwork(lib.db, clock=lib.clock)
    who = Actor("agent", "box-1", owner="pat@example.com")
    said = net.register(who, {"ticket": TICKET, "repo": REPO})
    assert state(lib).state == roadmap_state.BRIEFED
    held = {"session_id": said["session_id"], "lease": said["lease"]}
    net.renew(who, {**held, "roadmap_item": NAME, "pr": "#7"})
    view = view_of(lib)
    assert view.rm.state(ITEM).state == roadmap_state.BUILDING
    assert TICKET.lower() in view.work[ITEM]
    assert view.session_items({"roadmap_item": NAME}) == {ITEM}
    pull(lib, branch="tidy")
    NOW[0] += 7 * 86400
    assert [p["number"] for p in view_of(lib).pulls[ITEM]] == [7]
    load(lib)
    assert TICKET.lower() in view_of(lib).work[ITEM]


def test_a_reload_keeps_the_shipped_time(lib):
    pull(lib, branch="tidy", body=f"Roadmap-Item: {NAME}")
    merge(lib, branch="tidy", body=f"Roadmap-Item: {NAME}")
    deploy(lib, SHA)
    load(lib)
    assert shipped_at(lib) == at("2031-04-19")


def test_these_signals_never_record_use(lib):
    def recorded() -> list[int]:
        return [
            lib.db.execute(f"SELECT COUNT(*) FROM {table}")[0][0]
            for table in ("roadmap_proofs", "roadmap_user_tests", "roadmap_measure_values")
        ]

    before = recorded()
    link(lib)
    merge(lib)
    deploy(lib, SHA)
    assert state(lib).state == roadmap_state.SHIPPED
    assert recorded() == before


def test_a_switched_off_repository_is_not_named_in_the_packet(lib, monkeypatch):
    link(lib)
    pull(lib)

    def packet() -> dict:
        view = view_of(lib)
        return roadmap_read.packet(view, ITEM, reader(), {})["parts"][5]["content"]

    (ticket,) = [t for t in packet()["tickets"] if t["ticket"] == TICKET]
    assert [(p["number"], p["state"]) for p in ticket["pull_requests"]] == [(7, "open")]
    # Under a corpus policy, only a reader of the corpus sees pull requests.
    with policy():
        (mine,) = [t for t in packet()["tickets"] if t["ticket"] == TICKET]
        assert [p["number"] for p in mine["pull_requests"]] == [7]
        denied = roadmap_read.packet(view_of(lib), ITEM, access.DENIED, {})["parts"][5]["content"]
        assert denied["pull_requests"] == []
        assert all(not t["pull_requests"] for t in denied["tickets"])
    monkeypatch.setattr(roadmap_read, "record_visible", lambda obj, disabled=None: False)
    assert all(not t["pull_requests"] for t in packet()["tickets"])
    monkeypatch.setattr(roadmap_signals, "record_visible", lambda obj, disabled=None: False)
    assert state(lib).state == roadmap_state.BRIEFED


def test_a_session_that_changes_items_leaves_the_old_work_behind(lib):
    net = AgentNetwork(lib.db, clock=lib.clock)
    who = Actor("agent", "box-1", owner="pat@example.com")
    first = {"ticket": TICKET, "repo": REPO, "pr": "#7", "roadmap_item": NAME}
    said = net.register(who, first)
    held = {"session_id": said["session_id"], "lease": said["lease"]}
    net.renew(who, {**held, "roadmap_item": "library/dl-shelf"})
    pull(lib, branch="tidy")
    assert TICKET.lower() not in view_of(lib).work["dl-shelf"]
    assert view_of(lib).pulls["dl-shelf"] == []


@pytest.mark.parametrize("alone", [False, True])
@pytest.mark.parametrize("through", [["library/dl-shelf"], ["", "library/dl-shelf"]])
@pytest.mark.parametrize("later", [{"pr": "#9"}, {"ticket": "LIB-901"}])
def test_a_later_renewal_links_nothing_from_the_item_left(lib, alone, through, later):
    net = AgentNetwork(lib.db, clock=lib.clock)
    who = Actor("agent", "box-1", owner="pat@example.com")
    first = {"ticket": TICKET, "repo": REPO, "pr": "#7", "roadmap_item": NAME}
    said = net.register(who, first)
    held = {"session_id": said["session_id"], "lease": said["lease"]}

    def renew(fields):
        args = {**held, **fields}
        if not (alone and net.renew_alone(who, args)):
            net.renew(who, args)

    for item in through:
        renew({"roadmap_item": item})
    renew(later)
    pull(lib, branch="tidy")
    assert TICKET.lower() not in view_of(lib).work["dl-shelf"]
    assert view_of(lib).pulls["dl-shelf"] == []


def test_a_full_merge_sha_replaces_a_reported_short_one(lib):
    link(lib)
    pull(lib)
    observe_merge(
        {"repo": REPO, "target_branch": "main", "merge_sha": SHA[:7], "pr_number": 7},
        registry=lib,
    )
    merge(lib)
    deploy(lib, SHA)
    assert shipped_at(lib) == at("2031-04-19")


def reported_merge(reg, number=12, *sessions, seen=True) -> None:
    if seen:
        pull(reg, number, branch="tidy")
    observe_merge(
        {
            "repo": REPO,
            "target_branch": "main",
            "merge_sha": SHA,
            "pr_number": number,
            "session_ids": list(sessions),
        },
        registry=reg,
    )


def session(reg, **fields) -> dict:
    net = AgentNetwork(reg.db, clock=reg.clock)
    who = Actor("agent", "box-1", owner="pat@example.com")
    said = net.register(who, fields)
    return {"session_id": said["session_id"], "lease": said["lease"]}


def test_a_merge_report_cannot_make_a_fork_pull_request_count(lib):
    held = session(lib, roadmap_item=NAME, repo=REPO)
    pull(lib, 12, head="someone/library")
    reported_merge(lib, 12, held["session_id"])
    deploy(lib, SHA)
    assert shipped_at(lib) == 0
    assert view_of(lib).pulls[ITEM] == []


def test_a_merge_report_ignores_another_repositorys_session(lib):
    held = session(lib, roadmap_item=NAME, repo="example/other")
    reported_merge(lib, 12, held["session_id"])
    deploy(lib, SHA)
    assert shipped_at(lib) == 0


@pytest.mark.parametrize("pr", ["#12", ""])
def test_a_merge_report_does_not_follow_a_session_to_its_next_item(lib, pr):
    held = session(lib, roadmap_item=NAME, repo=REPO, pr=pr or "#12")
    net = AgentNetwork(lib.db, clock=lib.clock)
    who = Actor("agent", "box-1", owner="pat@example.com")
    net.renew(who, {**held, "roadmap_item": "library/dl-shelf", "pr": pr and "#99"})
    reported_merge(lib, 12, held["session_id"])
    deploy(lib, SHA)
    assert view_of(lib).pulls["dl-shelf"] == []
    assert shipped_at(lib, "dl-shelf") == 0


def test_a_renewal_that_adds_the_repository_resolves_the_number(lib):
    held = session(lib, roadmap_item=NAME, pr="#7")
    net = AgentNetwork(lib.db, clock=lib.clock)
    net.renew(Actor("agent", "box-1", owner="pat@example.com"), {**held, "repo": REPO})
    pull(lib, branch="tidy")
    assert [p["number"] for p in view_of(lib).pulls[ITEM]] == [7]


def test_an_old_delivery_does_not_bring_back_a_removed_link(lib):
    marker = f"Roadmap-Item: {NAME}"
    early, later = "2031-04-01T00:00:00Z", "2031-04-02T00:00:00Z"
    pull(lib, branch="tidy", body=marker, updated=early)
    pull(lib, branch="tidy", body="", action="edited", updated=later)
    pull(lib, branch="tidy", body=marker, updated=early)
    assert view_of(lib).pulls[ITEM] == []


def test_shipped_is_shown_only_once_stored(lib):
    pull(lib)
    merge(lib)
    deploy(lib, SHA)
    link(lib)
    assert state(lib).state != roadmap_state.SHIPPED
    roadmap_signals.settle(lib.db, lib.clock())
    assert state(lib).state == roadmap_state.SHIPPED


def test_a_failed_roadmap_write_fails_the_merge_report(lib, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("busy")

    monkeypatch.setattr(roadmap_signals, "observe_merge", fail)
    with pytest.raises(RuntimeError):
        reported_merge(lib)


def test_marked_bodies_are_read_once_however_deep_the_tree(lib, monkeypatch):
    link(lib)
    parent = TICKET.lower()
    for key in ("LIB-904", "LIB-905", "LIB-906"):
        work(lib, key, "Todo")
        lib.link_work(parent, key.lower(), "parent_of", Actor("human", "pat@example.com"))
        parent = key.lower()
    calls = []
    real = lib.db.execute

    def spy(sql, *args):
        calls.extend([sql] if "LOWER(body) LIKE" in sql else [])
        return real(sql, *args)

    monkeypatch.setattr(lib.db, "execute", spy)
    item = row_id(lib, ITEM)
    found = roadmap_signals.links(lib.db, {item: NAME}, lib.clock())
    assert parent in found[item].works
    assert len(calls) == 1


def test_a_busy_lock_holds_no_session_and_loses_no_link(lib, monkeypatch):
    monkeypatch.setattr(roadmap_signals, "_try_lock", lambda db: False)
    held = session(lib, roadmap_item=NAME, ticket=TICKET, repo=REPO)
    net = AgentNetwork(lib.db, clock=lib.clock)
    net.renew(Actor("agent", "box-1", owner="pat@example.com"), {**held, "pr": "#7"})
    pull(lib, branch="tidy")
    monkeypatch.undo()
    roadmap_signals.settle(lib.db, lib.clock())
    assert TICKET.lower() in view_of(lib).work[ITEM]
    assert [p["number"] for p in view_of(lib).pulls[ITEM]] == [7]
    assert lib.db.execute("SELECT COUNT(*) FROM roadmap_pending_links")[0][0] == 0


def test_register_and_renew_return_while_the_lock_is_held(lib):
    if not lib.db.server:
        pytest.skip("SQLite has no roadmap lock to hold")
    other = RegistryDB(url=lib.db._url)
    try:
        with other.transaction():
            other.execute("SELECT pg_advisory_xact_lock(?)", (LOCK_KEY,))
            started = time.monotonic()
            held = session(lib, roadmap_item=NAME, repo=REPO)
            net = AgentNetwork(lib.db, clock=lib.clock)
            net.renew(Actor("agent", "box-1", owner="pat@example.com"), {**held, "pr": "#7"})
            assert time.monotonic() - started < 3
    finally:
        other.close()
    pull(lib, branch="tidy")
    assert [p["number"] for p in view_of(lib).pulls[ITEM]] == [7]


@pytest.mark.parametrize(
    ("pr", "linked"),
    [
        ("#12", False),
        (f"https://github.com/{REPO}/pull/12", True),
        ("https://github.com/example/other/pull/12", False),
        ("", False),
    ],
)
def test_a_session_with_no_repository_links_only_by_its_pull_request(lib, pr, linked):
    held = session(lib, roadmap_item=NAME, pr=pr)
    lib.db.execute("DELETE FROM roadmap_pr_refs")
    reported_merge(lib, 12, held["session_id"])
    assert bool(view_of(lib).pulls[ITEM]) is linked


def test_an_old_closed_delivery_does_not_close_a_reopened_pull_request(lib):
    link(lib)
    pull(lib, 7)
    merge(lib, 7)
    deploy(lib, SHA)
    lib.db.execute("UPDATE roadmap_items SET shipped_at = 0")
    early, later = "2031-04-01T00:00:00Z", "2031-04-02T00:00:00Z"
    pull(lib, 8, action="reopened", updated=later)
    pull(lib, 8, action="closed", closed=True, updated=early)
    roadmap_signals.settle(lib.db, lib.clock())
    assert shipped_at(lib) == 0


def test_a_new_repository_does_not_take_over_a_bare_number(lib):
    held = session(lib, roadmap_item=NAME, repo="example/first", pr="#7")
    net = AgentNetwork(lib.db, clock=lib.clock)
    net.renew(Actor("agent", "box-1", owner="pat@example.com"), {**held, "repo": REPO})
    pull(lib, branch="tidy")
    assert view_of(lib).pulls[ITEM] == []


def test_another_sessions_link_does_not_drop_a_reported_session(lib):
    first = session(lib, roadmap_item=NAME, repo=REPO, pr="#12")
    second = session(lib, roadmap_item="library/dl-shelf", repo=REPO)
    net = AgentNetwork(lib.db, clock=lib.clock)
    net.renew(Actor("agent", "box-1", owner="pat@example.com"), {**second, "pr": "#12"})
    lib.db.execute("DELETE FROM roadmap_pr_refs WHERE ref = 'library/dl-shelf'")
    reported_merge(lib, 12, first["session_id"], second["session_id"])
    for key in (ITEM, "dl-shelf"):
        assert [p["number"] for p in view_of(lib).pulls[key]] == [12]


def test_a_merge_report_alone_ships_nothing(lib):
    held = session(lib, roadmap_item=NAME, repo=REPO, pr="#12")
    deploy(lib, SHA)
    reported_merge(lib, 12, held["session_id"], seen=False)
    assert shipped_at(lib) == 0
    pull(lib, 12, head="someone/library")
    roadmap_signals.settle(lib.db, lib.clock())
    assert shipped_at(lib) == 0


def test_an_event_with_no_head_repository_does_not_mark_a_fork(lib):
    link(lib)
    observe_github(
        "pull_request",
        {
            "action": "opened",
            "repository": {"full_name": REPO},
            "pull_request": {"number": 7, "head": {"ref": "x", "repo": None}, "state": "open"},
        },
        registry=lib,
    )
    pull(lib)
    assert [p["number"] for p in view_of(lib).pulls[ITEM]] == [7]


def test_a_newer_open_snapshot_reopens_before_the_reopen_arrives(lib):
    link(lib)
    early, later = "2031-04-01T00:00:00Z", "2031-04-02T00:00:00Z"
    pull(lib, action="closed", closed=True, updated=early)
    pull(lib, action="synchronize", updated=later)
    assert [p["state"] for p in view_of(lib).pulls[ITEM]] == ["open"]


def test_a_report_put_by_while_settling_is_read_before_the_stamp(lib, monkeypatch):
    link(lib)
    pull(lib)
    pull(lib, 8, branch="tidy")
    real, queued = roadmap_signals.links, []

    def racing(db, *args, **kwargs):
        found = real(db, *args, **kwargs)
        if not queued:
            queued.append(True)
            db.execute(
                "INSERT INTO roadmap_pending_links (id, item, ticket, repo, pr, linked_at) "
                "VALUES ('p', ?, '', ?, '#8', 0)",
                [NAME, REPO],
            )
        return found

    merge(lib)
    monkeypatch.setattr(roadmap_signals, "links", racing)
    deploy(lib, SHA)
    assert shipped_at(lib) == 0


def test_the_switch_leaves_status_to_tickets(lib, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_ROADMAP_SIGNALS", "off")
    link(lib)
    session(lib, roadmap_item=NAME, repo=REPO)
    pull(lib)
    merge(lib)
    deploy(lib, SHA)
    assert state(lib).state == roadmap_state.BRIEFED
    assert shipped_at(lib) == 0
    monkeypatch.delenv("KORY_SOURCE_ROADMAP_SIGNALS")
    roadmap_signals.settle(lib.db, lib.clock())
    assert state(lib).state == roadmap_state.SHIPPED


def test_a_ticket_reported_while_off_counts_once_on(lib, monkeypatch):
    work(lib, TICKET, "In Progress")
    monkeypatch.setenv("KORY_SOURCE_ROADMAP_SIGNALS", "off")
    session(lib, roadmap_item=NAME, ticket=TICKET, repo=REPO)
    assert TICKET.lower() not in view_of(lib).work[ITEM]
    assert state(lib).state == roadmap_state.BRIEFED
    monkeypatch.delenv("KORY_SOURCE_ROADMAP_SIGNALS")
    assert TICKET.lower() in view_of(lib).work[ITEM]
    assert state(lib).state == roadmap_state.BUILDING


def test_a_first_link_put_by_while_settling_ships_in_the_same_pass(lib, monkeypatch):
    pull(lib, branch="tidy")
    merge(lib, branch="tidy")
    real, queued = roadmap_signals.links, []

    def racing(db, *args, **kwargs):
        found = real(db, *args, **kwargs)
        if not queued:
            queued.append(True)
            db.execute(
                "INSERT INTO roadmap_pending_links (id, item, ticket, repo, pr, linked_at) "
                "VALUES ('p', ?, '', ?, '#7', 0)",
                [NAME, REPO],
            )
        return found

    monkeypatch.setattr(roadmap_signals, "links", racing)
    deploy(lib, SHA)
    assert shipped_at(lib) == at("2031-04-19")


def test_a_switched_off_repository_builds_nothing_but_holds_shipped(lib, monkeypatch):
    from mira.registry import repository_scope

    link(lib)
    pull(lib)
    merge(lib)
    pull(lib, 8, repo="example/off")
    merge(lib, 8, repo="example/off", sha=SHA2)
    session(lib, roadmap_item="library/dl-shelf", repo="example/off")
    key = RepositoryKey("github", "example", "off")
    for module in (repository_scope, roadmap_signals):
        monkeypatch.setattr(module, "disabled_repositories", lambda: {key})
    assert not view_of(lib).rm.items["dl-shelf"].in_flight
    deploy(lib, SHA)
    assert shipped_at(lib) == 0
    deploy(lib, SHA2, when="2031-04-20", repo="example/off")
    assert shipped_at(lib) == at("2031-04-20")
