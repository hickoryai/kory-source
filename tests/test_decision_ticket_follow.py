"""A decision's build status follows its ticket's pull request."""

from __future__ import annotations

import json

import pytest

from mira.registry import realization, set_registry
from mira.registry.db import RegistryDB
from mira.registry.realization import observe_github
from mira.registry.service import Registry, ticket_decisions_sql
from tests.test_decision_registry import (
    AGENT,
    HUMAN,
    Clock,
    ScriptedJudge,
    _events,
    approved,
    claim,
)

REPO = "example/repository"
PR = "https://github.com/example/repository/pull/1"
PR2 = "https://github.com/example/repository/pull/2"
SHA = "a" * 40
SHA2 = "b" * 40


@pytest.fixture
def reg(tmp_path):
    registry = Registry(
        RegistryDB(path=str(tmp_path / "registry.db")), judge=ScriptedJudge(), clock=Clock()
    )
    set_registry(registry)
    yield registry
    set_registry(None)


def decision(**extra) -> dict:
    return claim(repo=REPO, **extra)


def pr_event(
    branch: str, *, action: str = "closed", merged: bool = True, url: str = PR, sha: str = SHA
) -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "pull_request": {
            "merged": merged,
            "html_url": url,
            "merge_commit_sha": sha if merged else None,
            "head": {"ref": branch, "repo": {"full_name": REPO}},
        },
    }


async def put(reg: Registry, **extra) -> dict:
    return (await reg.put_object(decision(**extra), AGENT))["object"]


def test_ticket_predicate_is_shared_and_empty_without_a_key():
    assert ticket_decisions_sql(["", "  "]) is None
    where, params = ticket_decisions_sql(["abc-1"], operative=True)
    assert params == ["ABC-1", "abc-1"]
    assert "r.status NOT IN" in where


async def test_a_merged_pr_moves_the_tickets_other_decisions_to_merged(reg):
    built = await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    other = await put(reg, title="Other", body="Log edits.", branch="feat/b", ticket="abc-1")
    unrelated = await put(reg, title="Elsewhere", body="Page the list.", branch="feat/c")
    changed = observe_github("pull_request", pr_event("feat/a"), reg)
    assert set(changed) == {built["id"], other["id"]}
    after = reg.get(other["id"])
    assert (after["realization"], after["pr"], after["merge_commit"]) == ("merged", PR, SHA)
    assert any("realization_merged" in e for e in _events(reg, other["id"]))
    assert reg.get(unrelated["id"])["realization"] == "stated"


async def test_an_open_pr_moves_stated_decisions_to_submitted(reg):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    other = await put(reg, title="Other", body="Log edits.", branch="feat/b", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a", action="opened", merged=False), reg)
    after = reg.get(other["id"])
    assert (after["realization"], after["pr"]) == ("submitted", PR)
    late = await put(reg, title="Late", body="Add logs.", branch="feat/c", ticket="ABC-1")
    assert (late["realization"], late["pr"], late["conflict_check"]) == ("submitted", PR, "done")


async def test_a_closed_unmerged_pr_is_not_an_open_one(reg):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a", action="opened", merged=False), reg)
    observe_github("pull_request", pr_event("feat/a", merged=False), reg)
    late = await put(reg, title="Late", body="Log edits.", branch="feat/b", ticket="ABC-1")
    assert reg.ticket_pull_request("ABC-1")["state"] == "closed"
    assert reg.get(late["id"])["realization"] == "stated"


async def test_a_ticket_with_no_pr_leaves_its_decisions_stated(reg):
    obj = await put(reg, body="Cache the list.", ticket="ABC-1")
    result = reg.follow_ticket("ABC-1")
    assert (result["pull_request"], result["decisions"], result["changes"]) == (None, 1, [])
    assert reg.get(obj["id"])["realization"] == "stated"


async def test_a_decision_with_an_open_conflict_follows_as_merged_with_conflict(reg):
    await approved(reg, repo=REPO, branch="feat/old")
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    conflicted = (
        await reg.put_object(
            decision(
                title="Admins",
                body="From now on only admins may edit.",
                branch="feat/b",
                ticket="ABC-1",
            ),
            AGENT,
        )
    )["object"]
    assert reg.unresolved(conflicted)
    observe_github("pull_request", pr_event("feat/a"), reg)
    assert reg.get(conflicted["id"])["realization"] == "merged_with_conflict"


async def test_a_status_never_moves_backward(reg):
    done = await put(reg, title="Done", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    dropped = await put(reg, title="Dropped", body="Page it.", branch="feat/x", ticket="ABC-2")
    observe_github("pull_request", pr_event("feat/x", merged=False), reg)
    reg.db.execute("UPDATE registry_decisions SET ticket = 'ABC-1' WHERE id = ?", (dropped["id"],))
    await put(reg, title="Next", body="Log edits.", branch="feat/b", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/b", action="opened", merged=False), reg)
    assert reg.get(done["id"])["realization"] == "merged"
    assert reg.follow_ticket("ABC-1")["changes"] == []
    assert reg.get(dropped["id"])["realization"] == "abandoned"


async def test_a_decision_recorded_on_a_merged_ticket_stays_stated(reg):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    reg.clock.now += 60
    out = await reg.put_object(
        decision(title="Later", body="Log edits.", branch="feat/b", ticket="ABC-1"), AGENT
    )
    assert (out["object"]["realization"], out["object"]["merge_commit"]) == ("stated", "")
    result = reg.follow_ticket("ABC-1", apply=False)
    assert [(s["decision_id"], s["reason"]) for s in result["skipped"]] == [
        (out["object"]["id"], "recorded_after_merge")
    ]


async def test_linking_a_decision_to_merged_work_moves_it(reg):
    await reg.put_work({"ticket": "ABC-1", "title": "Ship it", "repo": REPO}, HUMAN)
    loose = await put(reg, title="Loose", body="Log edits.", branch="feat/b")
    reg.clock.now += 60
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    assert reg.get(loose["id"])["realization"] == "stated"
    reg.link_work("abc-1", loose["id"], "records", HUMAN)
    assert reg.get(loose["id"])["realization"] == "merged"


async def test_linking_a_decision_recorded_after_the_merge_leaves_it(reg):
    await reg.put_work({"ticket": "ABC-1", "title": "Ship it", "repo": REPO}, HUMAN)
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    reg.clock.now += 60
    late = await put(reg, title="Late", body="Log edits.", branch="feat/b")
    reg.link_work("abc-1", late["id"], "records", HUMAN)
    assert reg.get(late["id"])["realization"] == "stated"


async def test_a_ci_reported_merge_moves_the_tickets_decisions(reg):
    await reg.put_work(
        {"ticket": "ABC-1", "title": "Ship it", "repo": REPO, "session": "s-9"}, HUMAN
    )
    other = await put(reg, title="Other", body="Log edits.", branch="feat/b", session="s-2")
    reg.link_work("abc-1", other["id"], "records", HUMAN)
    await put(reg, title="Built", body="Cache the list.", session="s-9", ticket="ABC-1")
    reg.clock.now += 60
    result = reg.observe_merge(REPO, merge_sha=SHA, session_ids=["s-9"])
    assert "abc-1" in result["changed"] and other["id"] in result["changed"]
    after = reg.get(other["id"])
    assert (after["realization"], after["merge_commit"]) == ("merged", SHA)
    found = reg.ticket_pull_request("ABC-1")
    assert (found["state"], found["merge_commit"], found["merged_at"]) == (
        "merged",
        SHA,
        reg.clock.now,
    )


async def test_a_ci_reported_merge_without_a_merged_decision_moves_nothing(reg):
    await reg.put_work(
        {"ticket": "ABC-1", "title": "Ship it", "repo": REPO, "session": "s-9"}, HUMAN
    )
    other = await put(reg, title="Other", body="Log edits.", branch="feat/b", ticket="ABC-1")
    reg.clock.now += 60
    assert reg.observe_merge(REPO, merge_sha=SHA, session_ids=["s-9"])["changed"] == ["abc-1"]
    assert reg.get(other["id"])["realization"] == "stated"
    result = reg.follow_ticket("ABC-1", apply=False)
    assert [(s["decision_id"], s["reason"]) for s in result["skipped"]] == [
        (other["id"], "no_merge_time")
    ]


async def test_a_ticket_with_two_merged_prs_moves_nothing(reg):
    waiting = await put(reg, title="Wait", body="Log edits.", branch="feat/c", ticket="EPIC-1")
    first = await put(reg, title="One", body="Cache the list.", branch="feat/a")
    second = await put(reg, title="Two", body="Page the list.", branch="feat/b")
    reg.clock.now += 60
    observe_github("pull_request", pr_event("feat/a"), reg)
    observe_github("pull_request", pr_event("feat/b", url=PR2, sha=SHA2), reg)
    # Both were recorded on the epic: the stored data of a ticket with many PRs.
    reg.db.execute(
        "UPDATE registry_decisions SET ticket = 'EPIC-1' WHERE id IN (?, ?)",
        (first["id"], second["id"]),
    )
    found = reg.ticket_pull_request("EPIC-1")
    assert (found["state"], found["pull_requests"]) == ("several", [PR, PR2])
    await reg.put_work({"ticket": "EPIC-1", "title": "Epic", "repo": REPO}, HUMAN)
    reg.link_work("epic-1", waiting["id"], "records", HUMAN)
    assert reg.get(waiting["id"])["realization"] == "stated"
    reg.clock.now += 60
    observe_github("pull_request", pr_event("feat/c", action="synchronize", merged=False), reg)
    assert reg.follow_ticket("EPIC-1")["changes"] == []
    assert reg.get(waiting["id"])["realization"] == "submitted"  # its own branch's PR event
    assert reg.ticket_pull_request("EPIC-1")["state"] == "several"


async def test_a_merged_pr_and_an_open_one_move_nothing(reg):
    waiting = await put(reg, title="Wait", body="Name it.", ticket="EPIC-1")
    await put(reg, title="One", body="Cache the list.", branch="feat/a", ticket="EPIC-1")
    await put(reg, title="Two", body="Page the list.", branch="feat/b", ticket="EPIC-1")
    reg.clock.now += 60
    observe_github("pull_request", pr_event("feat/b", action="opened", merged=False, url=PR2), reg)
    observe_github("pull_request", pr_event("feat/a"), reg)
    opened = reg._select("branch = 'feat/b'")[0]
    assert (opened["realization"], opened["pr"]) == ("submitted", PR2)
    assert reg.get(waiting["id"])["realization"] == "submitted"
    later = await put(reg, title="New", body="Log edits.", branch="feat/c", ticket="EPIC-1")
    assert reg.get(later["id"])["realization"] == "stated"
    assert reg.ticket_pull_request("EPIC-1")["state"] == "several"


async def test_a_merge_commit_on_work_that_no_decision_carries_is_another_pr(reg):
    await reg.put_work(
        {"ticket": "ABC-1", "title": "Ship it", "repo": REPO, "session": "s-9"}, HUMAN
    )
    reg.observe_merge(REPO, merge_sha=SHA2, session_ids=["s-9"])
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    stated = await put(reg, title="Other", body="Log edits.", branch="feat/b", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    assert reg.ticket_pull_request("ABC-1")["pull_requests"] == sorted([PR, SHA2])
    assert reg.get(stated["id"])["realization"] == "stated"


async def test_the_repair_previews_applies_and_then_changes_nothing(reg, tmp_path, monkeypatch):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    stale = await put(reg, title="Stale", body="Log edits.", branch="feat/b", ticket="ABC-1")
    reg.clock.now += 60
    observe_github("pull_request", pr_event("feat/a"), reg)
    reg.clock.now += 60
    late = await put(reg, title="Late", body="Name it.", branch="feat/d", ticket="ABC-1")
    await put(reg, title="Waiting", body="Page it.", branch="feat/c", ticket="ABC-2")
    epic_open = await put(reg, title="E3", body="Trim the rows.", ticket="EPIC-1")
    e1 = await put(reg, title="E1", body="Cache the rows.", branch="feat/e")
    e2 = await put(reg, title="E2", body="Sort the rows.", branch="feat/f")
    observe_github("pull_request", pr_event("feat/e"), reg)
    observe_github("pull_request", pr_event("feat/f", url=PR2, sha=SHA2), reg)
    reg.db.execute(
        "UPDATE registry_decisions SET ticket = 'EPIC-1' WHERE id IN (?, ?)", (e1["id"], e2["id"])
    )
    # A decision a PR event never reached, as before this change.
    reg.db.execute(
        "UPDATE registry_decisions SET realization = 'stated', merge_commit = '', pr = '' "
        "WHERE id = ?",
        (stale["id"],),
    )

    preview = reg.follow_tickets()
    assert preview["apply"] is False and preview["tickets_checked"] == 3
    assert [(c["decision_id"], c["before"], c["after"], c["pr"]) for c in preview["changes"]] == [
        (stale["id"], "stated", "merged", PR)
    ]
    assert [(s["decision_id"], s["reason"]) for s in preview["skipped"]] == [
        (late["id"], "recorded_after_merge")
    ]
    assert preview["tickets_without_pr"] == [{"ticket": "ABC-2", "decisions": 1}]
    assert preview["tickets_with_several_prs"] == [
        {"ticket": "EPIC-1", "decisions": 3, "pull_requests": [PR, PR2]}
    ]
    assert reg.get(stale["id"])["realization"] == "stated"
    assert reg.get(epic_open["id"])["realization"] == "stated"

    applied = reg.follow_tickets(["abc-1"], apply=True)
    assert [c["decision_id"] for c in applied["changes"]] == [stale["id"]]
    assert reg.get(stale["id"])["realization"] == "merged"
    assert reg.follow_tickets(apply=True)["changes"] == []


async def test_the_repair_command_dry_run_reads_the_registry_only(
    reg, tmp_path, monkeypatch, capsys
):
    db_dir = tmp_path / "indexes"
    db_dir.mkdir()
    clock = reg.clock
    store = Registry(
        RegistryDB(path=str(db_dir / "registry.db")), judge=ScriptedJudge(), clock=clock
    )

    async def put_in_store(**extra) -> dict:
        return (await store.put_object(decision(**extra), AGENT))["object"]

    def merge(branch: str, url: str, sha: str) -> None:
        store.on_pull_request(
            REPO, branch, action="closed", merged=True, pr_url=url, merge_commit=sha
        )

    def set_ticket(object_id: str, ticket: str) -> None:
        store.db.execute(
            "UPDATE registry_decisions SET ticket = ? WHERE id = ?", (ticket, object_id)
        )

    await put_in_store(body="Cache the list.", ticket="ABC-1")
    early = await put_in_store(body="Log edits.", ticket="ABC-3")
    built = await put_in_store(body="Sort it.", branch="feat/a")
    one = await put_in_store(body="Trim it.", branch="feat/b")
    two = await put_in_store(body="Name it.", branch="feat/c")
    clock.now += 60
    merge("feat/a", PR, SHA)
    merge("feat/b", PR2, SHA2)
    merge("feat/c", PR.replace("/1", "/3"), "c" * 40)
    set_ticket(built["id"], "ABC-3")
    set_ticket(one["id"], "EPIC-1")
    set_ticket(two["id"], "EPIC-1")
    clock.now += 60
    late = await put_in_store(body="Page it.", ticket="ABC-3")
    store.db.execute(  # as before this change: no PR event reached it
        "UPDATE registry_decisions SET realization = 'stated', pr = '', merge_commit = '' "
        "WHERE id = ?",
        (early["id"],),
    )
    store.db.close()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(db_dir))
    assert realization.main(["follow-tickets"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["apply"] is False
    assert out["tickets_without_pr"] == [{"ticket": "ABC-1", "decisions": 1}]
    assert [(c["decision_id"], c["after"]) for c in out["changes"]] == [(early["id"], "merged")]
    assert [(s["decision_id"], s["reason"]) for s in out["skipped"]] == [
        (late["id"], "recorded_after_merge")
    ]
    assert out["tickets_with_several_prs"] == [
        {"ticket": "EPIC-1", "decisions": 2, "pull_requests": [PR2, PR.replace("/1", "/3")]}
    ]
    check = Registry(RegistryDB(path=str(db_dir / "registry.db")))
    assert check.get(early["id"])["realization"] == "stated"  # the dry run wrote nothing
    check.db.close()


async def test_a_dry_run_takes_no_lock_and_writes_nothing(reg, monkeypatch):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    stale = await put(reg, title="Stale", body="Log edits.", branch="feat/b", ticket="ABC-1")
    reg.clock.now += 60
    observe_github("pull_request", pr_event("feat/a"), reg)
    reg.db.execute(
        "UPDATE registry_decisions SET realization = 'stated', merge_commit = '', pr = '' "
        "WHERE id = ?",
        (stale["id"],),
    )

    def counts() -> list:
        return [
            reg.db.execute(f"SELECT COUNT(*) FROM {t}")[0][0]  # noqa: S608
            for t in ("registry_decision_versions", "registry_source_revisions")
        ]

    before, row = counts(), reg.get(stale["id"])

    def no_lock(object_id):
        raise AssertionError(f"dry run locked {object_id}")

    monkeypatch.setattr(reg, "_object_lock", no_lock)
    monkeypatch.setattr(reg, "_write", lambda *a, **k: pytest.fail("dry run wrote"))
    assert [c["decision_id"] for c in reg.follow_ticket("ABC-1", apply=False)["changes"]] == [
        stale["id"]
    ]
    assert counts() == before and reg.get(stale["id"]) == row


async def test_a_ci_reported_merge_on_a_ticket_with_another_pr_moves_nothing(reg):
    await reg.put_work({"ticket": "EPIC-1", "title": "Epic", "repo": REPO, "session": "s-9"}, HUMAN)
    waiting = await put(reg, title="Wait", body="Log edits.", ticket="EPIC-1")
    await put(reg, title="Built", body="Cache the list.", session="s-9", ticket="EPIC-1")
    other = await put(reg, title="Other", body="Page it.", branch="feat/b")
    reg.clock.now += 60
    observe_github("pull_request", pr_event("feat/b", url=PR2, sha=SHA2), reg)
    reg.db.execute("UPDATE registry_decisions SET ticket = 'EPIC-1' WHERE id = ?", (other["id"],))
    reg.observe_merge(REPO, merge_sha=SHA, session_ids=["s-9"])
    assert reg.get(waiting["id"])["realization"] == "stated"
    assert reg.ticket_pull_request("EPIC-1")["pull_requests"] == sorted([PR2, SHA])


async def test_the_work_items_merge_commit_alone_reads_merged(reg):
    await reg.put_work(
        {"ticket": "ABC-1", "title": "Ship it", "repo": REPO, "session": "s-9"}, HUMAN
    )
    assert reg.observe_merge(REPO, merge_sha=SHA, session_ids=["s-9"])["changed"] == ["abc-1"]
    assert reg.ticket_pull_request("abc-1") == {
        "state": "merged",
        "pr": "",
        "merge_commit": SHA,
        "source": "abc-1",
        "merged_at": None,
        "pull_requests": [SHA],
    }
