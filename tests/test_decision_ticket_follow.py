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
SHA = "a" * 40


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


def pr_event(branch: str, *, action: str = "closed", merged: bool = True) -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "pull_request": {
            "merged": merged,
            "html_url": PR,
            "merge_commit_sha": SHA if merged else None,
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


async def test_a_closed_unmerged_pr_is_not_an_open_one(reg):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a", action="opened", merged=False), reg)
    observe_github("pull_request", pr_event("feat/a", merged=False), reg)
    late = await put(reg, title="Late", body="Log edits.", branch="feat/b", ticket="ABC-1")
    assert reg.ticket_pull_request("ABC-1") is None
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


async def test_a_decision_recorded_on_a_merged_ticket_reads_merged(reg):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    out = await reg.put_object(
        decision(title="Later", body="Log edits.", branch="feat/b", ticket="ABC-1"), AGENT
    )
    assert out["object"]["realization"] == "merged"
    assert out["object"]["merge_commit"] == SHA


async def test_linking_a_decision_to_merged_work_moves_it(reg):
    await reg.put_work({"ticket": "ABC-1", "title": "Ship it", "repo": REPO}, HUMAN)
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    loose = await put(reg, title="Loose", body="Log edits.", branch="feat/b")
    assert reg.get(loose["id"])["realization"] == "stated"
    reg.link_work("abc-1", loose["id"], "records", HUMAN)
    assert reg.get(loose["id"])["realization"] == "merged"


async def test_a_ci_reported_merge_moves_the_tickets_decisions(reg):
    await reg.put_work(
        {"ticket": "ABC-1", "title": "Ship it", "repo": REPO, "session": "s-9"}, HUMAN
    )
    other = await put(reg, title="Other", body="Log edits.", branch="feat/b", session="s-2")
    reg.link_work("abc-1", other["id"], "records", HUMAN)
    result = reg.observe_merge(REPO, merge_sha=SHA, session_ids=["s-9"])
    assert "abc-1" in result["changed"] and other["id"] in result["changed"]
    after = reg.get(other["id"])
    assert (after["realization"], after["merge_commit"]) == ("merged", SHA)
    found = reg.ticket_pull_request("ABC-1")
    assert (found["state"], found["merge_commit"]) == ("merged", SHA)


async def test_the_repair_previews_applies_and_then_changes_nothing(reg, tmp_path, monkeypatch):
    await put(reg, title="Built", body="Cache the list.", branch="feat/a", ticket="ABC-1")
    observe_github("pull_request", pr_event("feat/a"), reg)
    stale = await put(reg, title="Stale", body="Log edits.", branch="feat/b", ticket="ABC-1")
    reg.db.execute(
        "UPDATE registry_decisions SET realization = 'stated', merge_commit = '', pr = '' "
        "WHERE id = ?",
        (stale["id"],),
    )
    await put(reg, title="Waiting", body="Page it.", branch="feat/c", ticket="ABC-2")

    preview = reg.follow_tickets()
    assert preview["apply"] is False and preview["tickets_checked"] == 2
    assert [(c["decision_id"], c["before"], c["after"], c["pr"]) for c in preview["changes"]] == [
        (stale["id"], "stated", "merged", PR)
    ]
    assert preview["tickets_without_pr"] == [{"ticket": "ABC-2", "decisions": 1}]
    assert reg.get(stale["id"])["realization"] == "stated"

    applied = reg.follow_tickets(["abc-1"], apply=True)
    assert [c["decision_id"] for c in applied["changes"]] == [stale["id"]]
    assert reg.get(stale["id"])["realization"] == "merged"
    assert reg.follow_tickets(apply=True)["changes"] == []


async def test_the_repair_command_dry_run_reads_the_registry_only(
    reg, tmp_path, monkeypatch, capsys
):
    db_dir = tmp_path / "indexes"
    db_dir.mkdir()
    store = Registry(RegistryDB(path=str(db_dir / "registry.db")))
    await store.put_object(decision(body="Cache the list.", ticket="ABC-1"), AGENT)
    store.db.close()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(db_dir))
    assert realization.main(["follow-tickets", "--ticket", "ABC-1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["apply"] is False
    assert out["tickets_without_pr"] == [{"ticket": "ABC-1", "decisions": 1}]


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
    }
