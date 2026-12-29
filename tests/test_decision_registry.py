"""Kory Source work and decision registry (HAI-11605)."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import jwt
import pytest

from mira.registry import Actor, Forbidden, RegistryError, set_registry
from mira.registry.conflicts import parse_judgment
from mira.registry.db import RegistryDB
from mira.registry.learned import SOURCE_SYSTEM, import_learned_rules
from mira.registry.model import compute_confidence
from mira.registry.prompt import (
    RegistryToolExecutor,
    registry_rule,
    render_block,
    search_approved,
)
from mira.registry.realization import observe_github
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.screening_steps import LARGE

REPO = "hickoryai/hickory-ai"
AGENT = Actor("agent", "claude-session-1", "claude-opus-5-5")
HUMAN = Actor("human", "zane")
OTHER_HUMAN = Actor("human", "pat")
DAY = 86400.0
ROOT = Path(__file__).resolve().parents[1]
FORK_BASE = "567ed7e98b0155448e3449477a58f58b453fcc2e"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class ScriptedJudge:
    """Narrows when the new statement mentions 'only admins', else none."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail

    async def __call__(self, new: dict, existing: dict) -> dict:
        self.calls.append((new["id"], existing["id"]))
        if self.fail:
            raise RuntimeError("seat unavailable")
        if "only admins" in new["body"]:
            verdict = {
                "relation": "narrows",
                "new_clause": "only admins may edit",
                "existing_clause": "engineers may edit",
            }
            return {**parse_judgment(json.dumps(verdict)), "screening": LARGE}
        return parse_judgment('{"relation": "none", "new_clause": "", "existing_clause": ""}')


def test_conflict_judge_validates_confidence_and_defaults_missing_confidence_to_zero():
    relation = {"relation": "narrows", "new_clause": "only admins", "existing_clause": "engineers"}
    assert parse_judgment(relation)["confidence"] == 0.0
    assert parse_judgment({**relation, "confidence": 0.95})["confidence"] == 0.95
    for invalid in (True, "0.95", None, -1, 2, float("nan")):
        with pytest.raises(ValueError, match="confidence"):
            parse_judgment({**relation, "confidence": invalid})


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def judge() -> ScriptedJudge:
    return ScriptedJudge()


@pytest.fixture
def reg(tmp_path, clock, judge) -> Registry:
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")), judge=judge, clock=clock)
    set_registry(registry)
    yield registry
    set_registry(None)


def claim(**extra) -> dict:
    fields = {
        "kind": "decision",
        "title": "Engineers can edit Apps",
        "body": "Engineers may edit Artifact-made Apps.",
        "repo": REPO,
        "session": "sess-1",
        "branch": "feat/apps",
        "anchors": [{"path": "src/apps/perm.py", "qualified_name": "can_edit"}],
    }
    fields.update(extra)
    return fields


async def approved(reg: Registry, **extra) -> dict:
    """A person's own record: live as soon as it is written.

    Its stored text reads as an agent's wording of what the person decided
    (``wording``), so every reader in these tests reads and finds it. A
    person's hand-typed wording is covered in ``test_decision_wording``.
    """
    out = await reg.put_object(claim(**extra), HUMAN)
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = 'bot_steering', typed_by = '' WHERE id = ?",
        (out["object"]["id"],),
    )
    return reg.get(out["object"]["id"])


def merge_event(branch: str, *, merged: bool = True, action: str = "closed") -> dict:
    return {
        "action": action,
        "repository": {"full_name": REPO},
        "pull_request": {
            "merged": merged,
            "html_url": "https://github.com/hickoryai/hickory-ai/pull/7",
            "merge_commit_sha": "abc123" if merged else None,
            # GitHub sends when a merged PR merged; later than any test clock.
            "merged_at": "2099-01-01T00:00:00Z" if merged else None,
            "head": {"ref": branch, "repo": {"full_name": REPO}},
        },
    }


# ── confidence ──────────────────────────────────────────────────────────


async def test_caller_confidence_and_provenance_are_ignored(reg):
    out = await reg.put_object(
        claim(confidence=0.99, status="approved", decided_by="ceo", pr="x", realization="merged"),
        AGENT,
    )
    obj = out["object"]
    assert obj["confidence"] == pytest.approx(0.40)
    assert obj["status"] == "recorded"
    assert obj["authority_tier"] == "agent_authored"
    assert obj["realization"] == "stated"
    # An agent's sub is its session id, not a name: its record names nobody (HAI-15623).
    assert (obj["author"], obj["decided_by"]) == ("", "")
    assert obj["model"] == AGENT.model
    assert obj["pr"] == ""
    assert set(out["ignored_fields"]) == {"confidence", "status", "decided_by", "pr", "realization"}


async def test_an_agent_cannot_name_another_author_through_its_fields(reg):
    out = await reg.put_object(claim(author=OTHER_HUMAN.sub, decided_by=OTHER_HUMAN.sub), AGENT)
    obj = reg.get(out["object"]["id"])
    assert (obj["author"], obj["decided_by"]) == ("", "")
    assert {"author", "decided_by"} <= set(out["ignored_fields"])
    # The person it tried to name can still answer the record's conflict.
    assert reg._wrote_record(OTHER_HUMAN, obj) is False


def test_every_persons_record_outranks_every_agents_record():
    """Only a human author at the explicit_human tier gets the person weight."""
    realizations = ("stated", "in_progress", "submitted", "merged", "merged_with_conflict")
    lowest_person = min(
        compute_confidence(
            status="recorded", author_kind="human", realization=r, authority_tier="explicit_human"
        )
        for r in realizations
    )
    not_a_person = [("agent", t) for t in ("agent_authored", "human_directed_agent", "inference")]
    not_a_person += [("agent", ""), ("agent", "explicit_human")]
    not_a_person += [("human", ""), ("human", "agent_authored"), ("human", "inference")]
    highest_agent = max(
        compute_confidence(status="recorded", author_kind=a, realization=r, authority_tier=t)
        for a, t in not_a_person
        for r in realizations
    )
    assert lowest_person > highest_agent
    assert compute_confidence(status="recorded", author_kind="agent", realization="stated") == (
        pytest.approx(0.40)
    )


async def test_claims_need_session_and_branch(reg):
    with pytest.raises(RegistryError, match="session and branch"):
        await reg.put_object(claim(session=""), AGENT)


# ── prompt block and search tool ────────────────────────────────────────


async def test_live_objects_reach_the_prompt_labelled_by_who_said_them(reg):
    proposal = (await reg.put_object(claim(title="Agent rule", body="x"), AGENT))["object"]
    decision = await approved(reg, title="Person rule", body="y")
    gone = await approved(reg, title="Retired rule", body="z")
    reg.retire(gone["id"], HUMAN, access=rp.page_admin())

    class PR:
        owner, repo = REPO.split("/")

    block = registry_rule(PR, ["src/apps/perm.py"])
    assert block is not None
    lines = block["content"].splitlines()
    assert any(decision["id"] in line and "said by a person" in line for line in lines)
    assert f"(registry: {decision['id']})" in block["content"]
    assert any(proposal["id"] in line and "said by an agent" in line for line in lines)
    assert gone["id"] not in block["content"]
    assert registry_rule(PR, ["unrelated.py"]) is None


async def test_only_live_rows_join_the_block():
    row = {
        "id": "reg_1",
        "kind": "rule",
        "title": "p",
        "summary": "",
        "body": "",
        "scope": "org",
        "confidence": 0.4,
    }
    for status in ("superseded", "retired"):
        assert render_block([{**row, "status": status}]) is None
    assert render_block([{**row, "status": "recorded"}]) is not None


async def test_every_live_record_reaches_the_block_peoples_first():
    def row(i, who, confidence):
        return {
            "id": f"reg_{who}_{i}",
            "kind": "decision",
            "title": f"{who} {i}",
            "summary": "",
            "body": "",
            "scope": "repo",
            "confidence": confidence,
            "status": "recorded",
            "author_kind": who,
            "authority_tier": "explicit_human" if who == "human" else "agent_authored",
        }

    # Agents' records come first in the input and carry a higher confidence.
    agents = [row(i, "agent", 0.99) for i in range(10)]
    people = [row(i, "human", 0.5) for i in range(40)]
    block = render_block([*agents, *people])
    assert block is not None
    lines = [line for line in block["content"].splitlines() if line.startswith("- (registry:")]
    assert len(lines) == 50
    ids = [line.split("(registry: ")[1].split(")")[0] for line in lines]
    assert ids == [r["id"] for r in people] + [r["id"] for r in agents]


@pytest.mark.parametrize(
    "author_kind,tier,said",
    [
        ("human", "explicit_human", "a person"),
        ("human", "", "an agent"),
        ("human", "agent_authored", "an agent"),
        ("agent", "explicit_human", "an agent"),
        ("agent", "agent_authored", "an agent"),
    ],
)
async def test_only_a_human_author_at_explicit_human_is_labelled_a_person(author_kind, tier, said):
    """The review block uses the dashboard's who rule for a person's record."""
    row = {
        "id": "reg_1",
        "kind": "decision",
        "title": "t",
        "summary": "",
        "body": "",
        "scope": "repo",
        "confidence": 0.5,
        "status": "recorded",
        "author_kind": author_kind,
        "authority_tier": tier,
    }
    block = render_block([row])
    assert block is not None
    assert f"said by {said}," in block["content"]


async def test_refresh_confidence_rescores_rows_written_under_an_older_formula(reg):
    person = await approved(reg, title="Person record")
    agent = (await reg.put_object(claim(title="Agent record"), AGENT))["object"]
    # Scores an older formula stored, and an agent row at the explicit_human tier.
    reg.db.execute("UPDATE registry_decisions SET confidence = 0.2 WHERE id = ?", (person["id"],))
    reg.db.execute(
        "UPDATE registry_decisions SET authority_tier = 'explicit_human', confidence = 0.9 "
        "WHERE id = ?",
        (agent["id"],),
    )
    before = {i: reg.get(i)["updated_at"] for i in (person["id"], agent["id"])}
    assert reg.refresh_confidence(batch=1) == 2
    assert reg.get(person["id"])["confidence"] >= 0.85
    assert reg.get(agent["id"])["confidence"] <= 0.67
    # Only the score changes, never the write time.
    assert {i: reg.get(i)["updated_at"] for i in before} == before
    assert reg.refresh_confidence() == 0


async def test_search_decisions_tool_returns_live_records(reg):
    proposal = (await reg.put_object(claim(title="Agent record on perm"), AGENT))["object"]
    decision = await approved(reg, title="Person record on perm")

    class Inner:
        call_log: list = []

        async def execute(self, name, args):
            return "inner"

    executor = RegistryToolExecutor(Inner(), REPO)
    out = await executor.execute("search_decisions", {"path": "src/apps/perm.py"})
    assert decision["id"] in out
    assert proposal["id"] in out
    assert await executor.execute("read_file", {"path": "a"}) == "inner"


async def test_review_search_approved_keeps_every_match(reg):
    ids = [
        (await approved(reg, title=f"Approved rule {i} on perm", body=f"Statement {i}."))["id"]
        for i in range(25)
    ]
    out = search_approved(reg, REPO, {"path": "src/apps/perm.py"})
    assert all(i in out for i in ids)
    assert len(out.splitlines()) >= 25


def test_a_long_record_reaches_the_block_in_full():
    text = " ".join(f"word{i}" for i in range(120))
    assert len(text) > 400
    row = {
        "id": "reg_long",
        "kind": "decision",
        "title": "Long",
        "summary": "",
        "body": text,
        "scope": "repo",
        "confidence": 0.5,
        "status": "recorded",
    }
    block = render_block([row])
    assert block is not None
    assert text in block["content"]


# ── import idempotency (HAI-11606 seam) ─────────────────────────────────


async def test_import_replay_is_idempotent_and_versioned(reg):
    items = [
        {
            "source_id": "HAI-1",
            "source_version": 1,
            "kind": "work",
            "ticket": "HAI-1",
            "title": "Parent",
        },
        {
            "source_id": "HAI-2",
            "source_version": 1,
            "kind": "work",
            "ticket": "HAI-2",
            "title": "Child",
            "links": [{"type": "blocks", "target_source_id": "HAI-3"}],
        },
    ]
    first = reg.import_items("linear", items, HUMAN)
    assert [r["outcome"] for r in first] == ["created", "created"]
    assert first[1]["sync_status"] == "pending_links"

    # Replay with the missing target: same versions no-op but the pending link resolves.
    items.append(
        {
            "source_id": "HAI-3",
            "source_version": 1,
            "kind": "work",
            "ticket": "HAI-3",
            "title": "Dep",
        }
    )
    second = reg.import_items("linear", items, HUMAN)
    assert [r["outcome"] for r in second] == ["unchanged", "unchanged", "created"]
    assert second[1]["sync_status"] == "synced"
    child = reg.by_source("linear", "HAI-2")
    assert len(reg.relationships(child["id"], direction="out", type="blocks")) == 1

    # Exact replay: nothing changes, no duplicate objects or links.
    third = reg.import_items("linear", items, HUMAN)
    assert {r["outcome"] for r in third} == {"unchanged"}
    # Unclassified imported rows are denied to every caller (HAI-12825).
    assert reg.works() == []
    assert len(reg._select(kind="work")) == 3
    assert len(reg.relationships(child["id"], direction="out", type="blocks")) == 1

    # Older version ignored; newer updates the row and replaces its links.
    stale = reg.import_items("linear", [{**items[1], "source_version": 0, "title": "Old"}], HUMAN)
    assert stale[0]["outcome"] == "stale"
    newer = {
        **items[1],
        "source_version": 2,
        "title": "Child v2",
        "links": [{"type": "relates", "target_source_id": "HAI-1"}],
    }
    assert reg.import_items("linear", [newer], HUMAN)[0]["outcome"] == "updated"
    child = reg.get(child["id"])
    assert child["title"] == "Child v2"
    assert reg.relationships(child["id"], direction="out", type="blocks") == []
    assert len(reg.relationships(child["id"], direction="out", type="relates")) == 1
    assert reg.sync_status("linear") == {}


async def test_records_never_expire(reg, clock):
    """A record is what happened: neither imported history nor a live agent record expires."""

    def item(sid: str) -> dict:
        return {"source_id": sid, "source_version": 1, "kind": "decision", "title": sid}

    reg.import_items("linear", [item("HAI-9#d1") | {"status": "approved"}], AGENT)
    old = reg.by_source("linear", "HAI-9#d1")
    assert old["status"] == "recorded"  # an old status name on input means recorded
    reg.import_items("session_history", [item("sess-old#d1")], AGENT)
    session = reg.by_source("session_history", "sess-old#d1")
    live = (await reg.put_object(claim(), AGENT))["object"]
    assert not hasattr(reg, "expire")
    clock.now += 90 * DAY
    for obj in (old, session, live):
        assert reg.get(obj["id"])["status"] == "recorded"


def _expire(reg: Registry, obj: dict) -> dict:
    """What the former 14-day expiry did to a row."""
    obj = reg.get(obj["id"])
    obj.update(status="rejected", status_reason="expired")
    return reg._write(obj)


def _events(reg: Registry, object_id: str) -> list[str]:
    rows = reg.db.execute(
        "SELECT source_id FROM registry_source_revisions WHERE source_type = "
        "'registry_lifecycle_event' AND source_id LIKE ?",
        (f"{object_id}:%",),
    )
    return [r[0].split(":", 1)[1] for r in rows]


async def test_expiry_recovery_restores_the_state_each_row_would_have_had(reg, clock):
    def item(sid: str, title: str, **extra) -> dict:
        return {"source_id": sid, "source_version": 1, "kind": "decision", "title": title} | extra

    person = await approved(reg, branch="feat/old")
    # Imported git history: a passage, and a later revision of the same passage.
    reg.import_items("git", [item("repo:docs/a.md:p1:0123456789abcdef", "Old text")], AGENT)
    replaced = reg.by_source("git", "repo:docs/a.md:p1:0123456789abcdef")
    clock.now += 1
    reg.import_items("git", [item("repo:docs/a.md:p1:fedcba9876543210", "New text")], AGENT)
    plain = reg.by_source("git", "repo:docs/a.md:p1:fedcba9876543210")
    # A person's own imported record, and an agent record a later one supersedes.
    reg.import_items(
        "linear",
        [item("HAI-9#d1", "Said by a person", source_author={"kind": "human", "identity": "pat"})],
        AGENT,
    )
    human = reg.by_source("linear", "HAI-9#d1")
    agent = (await reg.put_object(claim(title="Agent record", body="Log edits."), AGENT))["object"]
    newer = (await reg.put_object(claim(title="Newer", body="Log all edits."), AGENT))["object"]
    assert reg.supersede(newer["id"], agent["id"], AGENT)["applied"] is True
    # An agent record that conflicts with the person's decision.
    conflicting = (
        await reg.put_object(claim(body="From now on only admins may edit Apps."), AGENT)
    )["object"]
    assert reg.unresolved(conflicting) == [f"conflicts_with {person['id']}"]
    # A record a person rejected keeps its state.
    rejected = (await reg.put_object(claim(title="Rejected", body="Never."), AGENT))["object"]
    rejected = reg.retire(rejected["id"], HUMAN, reason="rejected", access=rp.page_admin())

    expired = [replaced, plain, human, agent, conflicting]
    for obj in expired:
        _expire(reg, obj)
    before = reg.expiry_recovery_counts()
    assert before["still_expired"] == {"git": 2, "linear": 1, "registry": 2}
    assert before["recovered"] == {}

    done = reg.recover_expired()
    assert (done["recorded"], done["superseded"]) == (3, 2)
    assert done["by_source"] == {"git": 2, "linear": 1, "registry": 2}
    states = {o["id"]: reg.get(o["id"]) for o in expired}
    assert states[replaced["id"]]["status"] == "superseded"
    assert states[agent["id"]]["status"] == "superseded"
    for obj in (plain, human, conflicting):
        assert (states[obj["id"]]["status"], states[obj["id"]]["status_reason"]) == ("recorded", "")
    # Authorship is unchanged.
    assert (states[human["id"]]["author_kind"], states[human["id"]]["author"]) == ("human", "pat")
    assert states[conflicting["id"]]["author_kind"] == "agent"
    # The conflict stays open in the conflict system.
    assert reg.unresolved(states[conflicting["id"]]) == [f"conflicts_with {person['id']}"]
    assert conflicting["id"] in [o["id"] for o in reg.queue()]
    # One history entry per row naming the recovery.
    for obj in expired:
        assert _events(reg, obj["id"]).count("recovered_from_expiry") == 1
    assert reg.get(rejected["id"])["status"] == "retired"

    # Repeat-safe.
    assert reg.recover_expired() == {"recorded": 0, "superseded": 0, "by_source": {}}
    for obj in expired:
        assert _events(reg, obj["id"]).count("recovered_from_expiry") == 1
    after = reg.expiry_recovery_counts()
    assert after["still_expired"] == {}
    assert after["recovered"] == {
        "git": {"recorded": 1, "superseded": 1},
        "linear": {"recorded": 1},
        "registry": {"recorded": 1, "superseded": 1},
    }


# ── realization and merge ───────────────────────────────────────────────


async def test_branch_events_drive_realization_and_a_merge_changes_no_authorship(reg):
    obj = (await reg.put_object(claim(title="Unrelated", body="Cache the list."), AGENT))["object"]
    assert obj["conflict_check"] == "done"
    observe_github("push", {"ref": "refs/heads/feat/apps", "repository": {"full_name": REPO}}, reg)
    assert reg.get(obj["id"])["realization"] == "in_progress"
    observe_github("pull_request", merge_event("feat/apps", merged=False, action="opened"), reg)
    assert reg.get(obj["id"])["realization"] == "submitted"
    observe_github("pull_request", merge_event("feat/apps"), reg)
    done = reg.get(obj["id"])
    # HAI-12825 authority policy: a merge is realization, never authority.
    assert (done["status"], done["realization"], done["basis"], done["author_kind"]) == (
        "recorded",
        "merged",
        "statement",
        "agent",
    )
    assert done["merge_commit"] == "abc123"
    assert done["pr"].endswith("/pull/7")


async def test_conflicted_merge_is_flagged_and_queued_for_a_person(reg):
    await approved(reg, branch="feat/old")
    clean = (
        await reg.put_object(claim(title="Other", body="Log edits.", branch="feat/other"), AGENT)
    )["object"]
    conflicted = await reg.put_object(
        claim(title="Admins only", body="From now on only admins may edit Apps."), AGENT
    )
    observe_github("pull_request", merge_event("feat/apps"), reg)
    obj = reg.get(conflicted["object"]["id"])
    assert obj["status"] == "recorded"
    assert obj["realization"] == "merged_with_conflict"
    assert [o["id"] for o in reg.queue()] == [obj["id"]]
    assert clean["id"] not in [o["id"] for o in reg.queue()]


async def test_a_persons_record_merges_as_recorded(reg):
    obj = (await reg.put_object(claim(body="Cache the list."), HUMAN))["object"]
    observe_github("pull_request", merge_event("feat/apps"), reg)
    after = reg.get(obj["id"])
    assert (after["status"], after["realization"]) == ("recorded", "merged")


async def test_closed_unmerged_pr_abandons(reg):
    obj = (await reg.put_object(claim(body="Cache the list."), AGENT))["object"]
    observe_github("pull_request", merge_event("feat/apps", merged=False), reg)
    assert reg.get(obj["id"])["realization"] == "abandoned"


async def test_failed_judge_flags_the_merge(reg, judge):
    await approved(reg, branch="feat/old")
    judge.fail = True
    out = await reg.put_object(claim(body="Cache the list."), AGENT)
    assert out["conflict_check"] == "failed"
    observe_github("pull_request", merge_event("feat/apps"), reg)
    assert reg.get(out["object"]["id"])["realization"] == "merged_with_conflict"


# ── contradiction contract ──────────────────────────────────────────────


async def test_narrows_returns_both_clauses_and_none_returns_nothing(reg):
    existing = await approved(reg, branch="feat/old")
    narrows = await reg.put_object(claim(body="From now on only admins may edit Apps."), AGENT)
    assert narrows["conflicts"] == [
        {
            "existing_id": existing["id"],
            "existing_title": existing["title"],
            "relation": "narrows",
            "new_clause": "only admins may edit",
            "existing_clause": "engineers may edit",
            "screening": LARGE,
            "action": "ask",
            "step": "large",
        }
    ]
    rel = reg.relationships(narrows["object"]["id"], direction="out", type="conflicts_with")[0]
    assert (rel["status"], rel["new_clause"], rel["existing_clause"]) == (
        "active",
        "only admins may edit",
        "engineers may edit",
    )

    unrelated = await reg.put_object(claim(title="Log", body="Log every edit."), AGENT)
    assert unrelated["conflicts"] == []
    assert unrelated["judgments"][0]["relation"] == "none"
    assert unrelated["conflict_check"] == "done"


async def test_resolve_conflict_keep(reg):
    existing = await approved(reg, branch="feat/old")
    a = (await reg.put_object(claim(body="only admins may edit"), AGENT))["object"]
    with pytest.raises(Forbidden):
        reg.resolve_conflict(a["id"], "supersede", AGENT)
    kept = reg.resolve_conflict(a["id"], "keep", HUMAN)
    assert (kept["status"], kept["status_reason"]) == ("retired", "conflicts_with_existing")
    assert reg.get(existing["id"])["status"] == "recorded"
    # Nobody knows whose work this is, so the answer stays with that record.
    again = await reg.put_object(claim(body="only admins may edit", branch="feat/b"), AGENT)
    assert [c["action"] for c in again["conflicts"]] == ["ask"]


async def test_a_kept_answer_covers_the_same_words_of_the_same_person(reg):
    await approved(reg, branch="feat/old")
    agent = Actor("agent", "worker", owner="pat@example.com")
    a = (await reg.put_object(claim(body="only admins may edit"), agent))["object"]
    reg.resolve_conflict(a["id"], "keep", HUMAN)
    again = await reg.put_object(claim(body="only admins may edit", branch="feat/b"), agent)
    assert again["conflicts"] == []
    assert again["judgments"][0]["action"] == "note"


async def test_resolve_conflict_supersede(reg):
    existing = await approved(reg, branch="feat/old")
    b = (await reg.put_object(claim(body="only admins may edit", branch="feat/b"), HUMAN))["object"]
    with pytest.raises(Forbidden, match="author"):
        reg.resolve_conflict(b["id"], "supersede", HUMAN)
    won = reg.resolve_conflict(b["id"], "supersede", OTHER_HUMAN)
    assert (won["status"], won["decided_by"]) == ("recorded", OTHER_HUMAN.sub)
    assert reg.get(existing["id"])["status"] == "superseded"
    assert [o["id"] for o in reg.chain(b["id"])] == [existing["id"], b["id"]]


async def test_the_writer_of_an_agent_record_cannot_resolve_its_conflict(reg):
    await approved(reg, branch="feat/old")
    a = (await reg.put_object(claim(body="only admins may edit"), AGENT))["object"]
    assert reg.get(a["id"])["author"] == ""
    with pytest.raises(Forbidden):
        reg.resolve_conflict(a["id"], "keep", AGENT)
    # A person token whose subject is the writing agent's is still the writer.
    with pytest.raises(Forbidden, match="author"):
        reg.resolve_conflict(a["id"], "keep", Actor("human", AGENT.sub))
    assert reg.get(a["id"])["status"] == "recorded"
    kept = reg.resolve_conflict(a["id"], "keep", OTHER_HUMAN)
    assert kept["status"] == "retired"


async def test_an_agent_record_supersedes_an_agent_record_at_once(reg):
    old = (await reg.put_object(claim(body="v1"), AGENT))["object"]
    new = (await reg.put_object(claim(body="v2", branch="feat/v2"), AGENT))["object"]
    out = reg.supersede(new["id"], old["id"], AGENT)
    assert out["applied"] is True
    assert (out["old"]["status"], out["old"]["status_reason"]) == ("superseded", "superseded")
    [rel] = reg.relationships(new["id"], direction="out", type="supersedes")
    assert rel["status"] == "active"
    assert [o["id"] for o in reg.chain(old["id"])] == [old["id"], new["id"]]


async def test_an_agent_never_supersedes_a_persons_record_it_records_a_conflict(reg):
    old = await approved(reg, branch="feat/old")
    new = (await reg.put_object(claim(body="Cache.", branch="feat/new"), AGENT))["object"]
    out = reg.supersede(new["id"], old["id"], AGENT)
    assert out["applied"] is False
    assert reg.get(old["id"])["status"] == "recorded"
    assert reg.relationships(new["id"], direction="out", type="supersedes") == []
    assert f"conflicts_with {old['id']}" in reg.unresolved(reg.get(new["id"]))
    # A person answers it through the conflict system.
    reg.resolve_conflict(new["id"], "supersede", OTHER_HUMAN)
    assert reg.get(old["id"])["status"] == "superseded"


async def test_a_person_supersedes_and_confirm_moves_ownership(reg):
    old = await approved(reg, branch="feat/old")
    new = (await reg.put_object(claim(body="Cache.", branch="feat/new"), AGENT))["object"]
    with pytest.raises(Forbidden):
        reg.confirm(new["id"], AGENT)
    mine = reg.confirm(new["id"], OTHER_HUMAN)
    assert (mine["author_kind"], mine["author"], mine["authority_tier"]) == (
        "human",
        OTHER_HUMAN.sub,
        "explicit_human",
    )
    assert (mine["status"], mine["realization"]) == (new["status"], new["realization"])
    with pytest.raises(RegistryError, match="already a person"):
        reg.confirm(new["id"], HUMAN)
    out = reg.supersede(new["id"], old["id"], AGENT)
    assert out["applied"] is True
    assert reg.get(old["id"])["status"] == "superseded"


# ── work, evidence, context ─────────────────────────────────────────────


async def test_work_context_order_and_view(reg):
    work = await reg.put_work(
        {
            "title": "Registry",
            "goal": "One record",
            "plan": "1. schema",
            "scope": "org",
            "ticket": "ABC-1",
        },
        HUMAN,
    )
    child = await reg.put_work({"title": "Child", "scope": "org", "ticket": "ABC-2"}, HUMAN)
    dep = await reg.put_work({"title": "Dep", "scope": "org", "ticket": "ABC-3"}, HUMAN)
    req = (
        await reg.put_object(claim(kind="requirement", title="Edits are logged", body="log"), AGENT)
    )["object"]
    dec = (await reg.put_object(claim(title="Use JSON", body="json", branch="feat/json"), AGENT))[
        "object"
    ]
    # A requirement is a decision; the old addresses link records it.
    assert req["kind"] == "decision"
    reg.link_work(work["id"], req["id"], "addresses", HUMAN)
    reg.link_work(work["id"], dec["id"], "records", HUMAN)
    reg.link_work(work["id"], child["id"], "parent_of", HUMAN)
    reg.link_work(dep["id"], work["id"], "blocks", HUMAN)

    with pytest.raises(RegistryError, match="parent"):
        reg.link_work(dep["id"], child["id"], "parent_of", HUMAN)
    with pytest.raises(RegistryError, match="cycle"):
        reg.link_work(work["id"], dep["id"], "blocks", HUMAN)
    with pytest.raises(RegistryError):
        reg.link_work(work["id"], dep["id"], "records", HUMAN)
    assert {r["type"] for r in reg.relationships(work["id"], direction="out")} == {
        "records",
        "parent_of",
    }

    observe_github("pull_request", merge_event("feat/apps"), reg)
    view = reg.work_view(work["id"])
    assert view["verification"] == []  # a merge is not evidence
    assert view["evidence"] == []
    assert view["delivery_state"] == "planned"
    # The other decision the ticket's work records follows the merged PR.
    assert view["implementation"]["realization_counts"] == {"merged": 2}

    ev = reg.put_evidence(
        {
            "requirement_ids": [req["id"]],
            "tested_revision": "abc123",
            "method": "pytest",
            "result": "pass",
        },
        AGENT,
    )
    ctx = reg.work_context(work["id"])
    assert list(ctx) == [
        "work",
        "decisions",
        "children",
        "dependencies",
        "evidence",
        "comments",
        "documents",
    ]
    assert ctx["documents"] == []
    assert ctx["work"]["plan"] == "1. schema"
    # Linked in the same clock tick: the order between them is not defined.
    assert sorted(o["id"] for o in ctx["decisions"]) == sorted([req["id"], dec["id"]])
    assert [o["id"] for o in ctx["children"]] == [child["id"]]
    assert [o["id"] for o in ctx["dependencies"]["blocked_by"]] == [dep["id"]]
    assert [o["id"] for o in ctx["evidence"]] == [ev["id"]]
    [verified] = reg.work_view(work["id"])["verification"]
    assert verified["decision"]["id"] == req["id"]
    assert verified["latest_revision"] == "abc123"


async def test_get_context_ranks_a_persons_record_above_an_agents(reg):
    merged = (await reg.put_object(claim(title="Merged", body="Cache."), HUMAN))["object"]
    observe_github("pull_request", merge_event("feat/apps"), reg)
    stated = (await reg.put_object(claim(title="Stated", body="Log.", branch="feat/2"), AGENT))[
        "object"
    ]
    ctx = reg.context_for_paths(REPO, ["src/apps/perm.py"])
    assert [o["id"] for o in ctx] == [merged["id"], stated["id"]]
    assert [o["author_kind"] for o in ctx] == ["human", "agent"]
    by_symbol = reg.context_for_paths(REPO, symbols=["can_edit"])
    assert [o["id"] for o in by_symbol] == [merged["id"], stated["id"]]


async def test_org_rules_follow_include_agent_records(reg):
    def org_rule(title: str) -> dict:
        return {
            "kind": "rule",
            "scope": "org",
            "title": title,
            "body": f"{title}.",
            "session": "sess-1",
            "branch": "feat/rules",
            "repo": REPO,
        }

    by_agent = (await reg.put_object(org_rule("Agent org rule"), AGENT))["object"]
    rule = (await reg.put_object(org_rule("Person org rule"), HUMAN))["object"]
    assert by_agent["status"] == "recorded" and rule["status"] == "recorded"
    live = {o["id"] for o in reg.context_for_paths(REPO, ["unrelated.py"])}
    assert live == {by_agent["id"], rule["id"]}
    people_only = reg.context_for_paths(REPO, ["unrelated.py"], include_agent_records=False)
    assert [o["id"] for o in people_only] == [rule["id"]]


_OWNER_BODY = (
    "Historical scorecards stay fresh by on-demand reloading. "
    "Viewing a historical scorecard corrects its data, while current "
    "scorecards stay fresh via jobs."
)


async def test_any_word_search_ranks_replay_queries_and_keeps_every_word_mode(reg, clock):
    """The agent search matches either replay query. The review search still needs every word."""
    owner = await approved(reg, title="Historical scorecards", body=_OWNER_BODY)
    clock.now += 10
    await approved(
        reg,
        title="Week notes",
        body="Only the week is discussed here.",
        branch="feat/week",
        session="sess-week",
    )
    clock.now += 10
    only_scorecard = await approved(
        reg,
        title="Scorecard blank",
        body="A scorecard.",
        branch="feat/scorecard",
        session="sess-scorecard",
    )
    clock.now += 10
    only_current = await approved(
        reg,
        title="Current blank",
        body="It is current.",
        branch="feat/current",
        session="sess-current",
    )

    replay = "scorecard refresh current week"
    any_hits = reg.search(replay, match="any")
    assert any_hits[0]["id"] == owner["id"]
    assert only_scorecard["id"] in {row["id"] for row in any_hits}
    assert reg.search(replay, match="any", limit=1)[0]["id"] == owner["id"]
    assert reg.search(replay) == []
    assert reg.search("purple widget", match="any") == []

    viewed = reg.search("first view hourly refresher", match="any")
    assert owner["id"] in {row["id"] for row in viewed}
    assert reg.search("first view hourly refresher") == []

    repeated = reg.search("scorecard scorecard current", match="any")
    ids = [row["id"] for row in repeated]
    assert ids[0] == owner["id"]
    assert ids.index(only_current["id"]) < ids.index(only_scorecard["id"])

    assert search_approved(reg, REPO, {"query": replay}) == "[no registry entries match]"
    assert owner["id"] in search_approved(reg, REPO, {"query": "scorecard current"})

    seen: list[str] = []
    original = reg.db.execute

    def spy(sql, params=()):
        seen.append(sql)
        return original(sql, params)

    reg.db.execute = spy
    reg.search(replay, match="any", limit=5)
    reg.db.execute = original
    assert any(" LIMIT ?" in sql for sql in seen)
    with pytest.raises(RegistryError, match="match must be all or any"):
        reg.search(replay, match="most")


async def test_agent_search_tool_matches_any_replay_word(mcp_client, reg):
    owner = await approved(reg, title="Historical scorecards", body=_OWNER_BODY)
    await approved(
        reg,
        title="Week notes",
        body="Only the week is discussed here.",
        branch="feat/week-tool",
        session="sess-week-tool",
    )
    agent = token("agent", "codex-session-9", "gpt-5.5")

    def ask(query: str) -> list[dict]:
        result = rpc(
            mcp_client,
            agent,
            "tools/call",
            {"name": "search_decisions", "arguments": {"query": query}},
        ).json()["result"]
        assert result["isError"] is False
        return result["structuredContent"]["items"]

    assert ask("scorecard refresh current week")[0]["id"] == owner["id"]
    assert ask("purple widget") == []
    assert owner["id"] in {row["id"] for row in ask("first view hourly refresher")}


def decision_search_rpc(client, tool, **arguments):
    return rpc(
        client,
        token("agent", "example-session", "example-model"),
        "tools/call",
        {"name": tool, "arguments": arguments},
    )


def seed_garden_decisions(reg, count, *, body=""):
    records = []
    with reg.db.transaction():
        for index in range(count):
            actor = AGENT if index % 3 else HUMAN
            record = reg._blank("decision", actor, object_id=f"dec_{index:012x}")
            record.update(
                repo="example/garden",
                title=f"Garden plot {index}" + (" irrigation" if index % 2 else ""),
                body=body,
                wording_source="bot_steering",
                authority_tier="agent_authored" if actor == AGENT else "explicit_human",
                created_at=record["created_at"] - index % 5,
            )
            records.append(reg._write(record, insert=True))
    return records


def test_decision_search_defaults_to_five_ranked_short_results(mcp_client, reg):
    records = seed_garden_decisions(reg, 41)
    for arguments in ({"query": "garden garden irrigation"}, {}):
        ranked = sorted(
            records,
            key=lambda row: (
                -("irrigation" in row["title"] and bool(arguments)),
                # At an equal match a person's record ranks first.
                -(row["authority_tier"] == "explicit_human" and bool(arguments)),
                -row["confidence"],
                -row["created_at"],
                row["id"],
            ),
        )
        result = decision_search_rpc(mcp_client, "search_decisions", **arguments).json()["result"]
        assert result["isError"] is False
        payload = result["structuredContent"]
        assert set(payload) == {"items", "has_more", "next_cursor"}
        assert [row["id"] for row in payload["items"]] == [row["id"] for row in ranked[:5]]
        assert payload["has_more"] is True and payload["next_cursor"]
        assert json.loads(result["content"][0]["text"]) == payload
        assert all("body" not in row for row in payload["items"])


@pytest.mark.parametrize("tool", ["search_decisions", "get_live_decisions"])
def test_agent_decision_search_cursor_walk(mcp_client, reg, tool):
    records = seed_garden_decisions(reg, 130)
    expected = [
        row["id"]
        for row in sorted(
            records, key=lambda row: (-row["confidence"], -row["created_at"], row["id"])
        )
    ]
    cursor = None
    for start in range(0, len(records), 19):
        result = decision_search_rpc(
            mcp_client,
            tool,
            query="Garden" if start == 0 else " garden garden ",
            repo="Example/Garden",
            status=["approved", "recorded"],
            limit=19,
            cursor=cursor,
        ).json()["result"]
        assert result["isError"] is False
        payload = result["structuredContent"]
        page = expected[start : start + 19]
        if tool == "search_decisions":
            assert [row["id"] for row in payload["items"]] == page
        else:
            found = [member["id"] for group in payload["groups"] for member in group["members"]]
            assert sorted(found) == sorted(page)
        assert payload["has_more"] is (start + 19 < len(records))
        cursor = payload["next_cursor"]
        assert bool(cursor) is payload["has_more"]
    assert cursor is None


@pytest.mark.parametrize("tool", ["search_decisions", "get_live_decisions"])
def test_agent_decision_search_rejects_mismatched_or_invalid_cursors(mcp_client, reg, tool):
    seed_garden_decisions(reg, 2)
    result = decision_search_rpc(mcp_client, tool, query="garden", limit=1).json()["result"]
    cursor = result["structuredContent"]["next_cursor"]
    for changed_filter in (
        {"query": "irrigation"},
        {"repo": "example/garden"},
        {"path": "garden.py"},
        {"symbol": "irrigate"},
        {"concept": "irrigation"},
        {"status": ["retired"]},
    ):
        arguments = {"query": "garden", "cursor": cursor, **changed_filter}
        rejected = decision_search_rpc(mcp_client, tool, **arguments).json()["result"]
        assert rejected["isError"] is True
        assert "does not match the search filters" in rejected["content"][0]["text"]
    for work in ({"work": True}, {"kind": "work"}):
        rejected = decision_search_rpc(mcp_client, tool, cursor=cursor, **work).json()["result"]
        assert rejected["isError"] is True
        assert "cannot be used for work searches" in rejected["content"][0]["text"]
    for invalid in ("", "not a cursor", "bnVsbA==", {"offset": 1}):
        rejected = decision_search_rpc(mcp_client, tool, cursor=invalid).json()["result"]
        assert rejected["isError"] is True
        assert rejected["content"][0]["text"] == "invalid decision search cursor"


def test_decision_cursor_requires_restart_after_a_ranked_record_is_retired(mcp_client, reg):
    seed_garden_decisions(reg, 3)
    args = {"query": "garden", "limit": 1}
    first = decision_search_rpc(mcp_client, "search_decisions", **args).json()["result"]
    page = first["structuredContent"]
    reg.retire(page["items"][0]["id"], HUMAN, access=rp.page_admin())
    result = decision_search_rpc(
        mcp_client, "search_decisions", **args, cursor=page["next_cursor"]
    ).json()["result"]
    assert result["isError"] is True
    assert "restart without a cursor" in result["content"][0]["text"]


def test_live_decision_id_reads_ignore_search_filters(mcp_client, reg):
    ids = [row["id"] for row in seed_garden_decisions(reg, 2)]
    direct = decision_search_rpc(mcp_client, "get_live_decisions", ids=ids).json()["result"]
    filtered = decision_search_rpc(
        mcp_client,
        "get_live_decisions",
        ids=ids,
        kind="rule",
        cursor="invalid",
        limit=1,
    ).json()["result"]
    assert direct == filtered
    assert sum(group["count"] for group in direct["structuredContent"]["groups"]) == 2


@pytest.mark.parametrize("tool", ["search_decisions", "get_live_decisions"])
@pytest.mark.parametrize("kind", ["rule", "constraint", "requirement", "document"])
def test_agent_decision_search_rejects_retired_and_unknown_kinds(mcp_client, tool, kind):
    result = decision_search_rpc(mcp_client, tool, kind=kind).json()["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"] == (
        f"kind {kind} is retired; search kinds are decision and work (or work=true)"
    )


def test_production_sized_decision_search_returns_a_bounded_page(mcp_client, reg):
    body = ("Rotate the sprinklers between beds every morning. " * 43).strip()
    seed_garden_decisions(reg, 1_800, body=body)
    for arguments, count in (({"limit": 20}, 20), ({"limit": -5}, 1)):
        arguments["detail"] = "full"
        response = decision_search_rpc(mcp_client, "search_decisions", query="garden", **arguments)
        result = response.json()["result"]
        assert result["isError"] is False
        payload = result["structuredContent"]
        assert len(payload["items"]) == count
        assert payload["has_more"] is True and payload["next_cursor"]
        assert all(item["body"] == body for item in payload["items"])
        assert len(response.content) < count * 20_000


def test_a_decision_page_ends_before_the_answer_size_limit(mcp_client, reg):
    """The largest page shrinks to fit the answer limit; its cursor resumes at the
    first record left out, so a walk sees every record once."""
    body = ("Rotate the sprinklers between beds every morning. " * 43).strip()
    seed_garden_decisions(reg, 450, body=body)
    seen = []
    cursor = None
    sizes = []
    while True:
        arguments = {"limit": 500, "detail": "full"} | ({"cursor": cursor} if cursor else {})
        response = decision_search_rpc(mcp_client, "search_decisions", query="garden", **arguments)
        result = response.json()["result"]
        assert result["isError"] is False
        payload = result["structuredContent"]
        assert 0 < len(payload["items"]) <= 200
        sizes.append(len(response.content))
        seen.extend(item["id"] for item in payload["items"])
        if not payload["has_more"]:
            break
        cursor = payload["next_cursor"]
    assert len(sizes) > 2  # the 200-record limit alone would need 3 pages; size made more
    assert max(sizes) <= 1_000_000
    assert len(seen) == len(set(seen)) == 450


def test_decision_page_budgets_the_rpc_envelope_and_resumes_at_the_omitted_record(
    mcp_client, reg, monkeypatch
):
    seed_garden_decisions(reg, 3, body='Set the label to "arrosage d’été".')
    arguments = {"query": "garden", "limit": 2}

    def search(**args):
        return rpc(
            mcp_client,
            token("agent", "example-session", "example-model"),
            "tools/call",
            {"name": "search_decisions", "arguments": args},
            msg_id="garden-request-" * 100,
        )

    full = search(**arguments)
    original = full.json()["result"]["structuredContent"]
    expected = [row["id"] for row in original["items"]]
    last = search(**arguments, cursor=original["next_cursor"])
    expected += [row["id"] for row in last.json()["result"]["structuredContent"]["items"]]
    budget = len(full.content) - 1
    monkeypatch.setenv("MIRA_MCP_MAX_RESPONSE_BYTES", str(budget))

    seen = []
    cursor = None
    while True:
        response = search(**arguments, cursor=cursor)
        result = response.json()["result"]
        assert result["isError"] is False, result["content"]
        assert len(response.content) <= budget
        page = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == page
        if not seen:
            assert len(page["items"]) == 1
        seen.extend(row["id"] for row in page["items"])
        cursor = page["next_cursor"]
        assert bool(cursor) is page["has_more"]
        if not cursor:
            break
        assert len(seen) < len(expected)
    assert seen == expected


async def test_search_by_concept_and_symbol_without_prose(reg):
    obj = (
        await reg.put_object(claim(title="Zzz", body="Qqq", concepts=["App permissions"]), AGENT)
    )["object"]
    assert [o["id"] for o in reg.search(concept="app permissions")] == [obj["id"]]
    assert [o["id"] for o in reg.search(repo=REPO, symbol="can_edit")] == [obj["id"]]
    assert reg.search(repo=REPO, symbol="other") == []


async def test_anchor_follows_rename_through_index(reg):
    reg.anchor_lookup = lambda repo, aid: (
        {
            "path": "src/apps/renamed.py",
            "qualified_name": "can_edit",
            "resolution_status": "resolved",
        }
        if aid == "anc_1"
        else None
    )
    obj = await approved(
        reg,
        anchors=[{"path": "src/apps/perm.py", "qualified_name": "can_edit", "anchor_id": "anc_1"}],
    )
    assert [
        o["id"]
        for o in reg.context_for_paths(REPO, ["src/apps/renamed.py"], include_agent_records=False)
    ] == [obj["id"]]


# ── learned rules ───────────────────────────────────────────────────────


def test_learned_rule_import_is_read_only_and_idempotent(reg, tmp_path, monkeypatch):
    from mira.index.store import IndexStore

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "indexes"))
    store = IndexStore.open("hickoryai", "hickory-ai", platform="github")
    store.create_learned_rule("Prefer early returns", "style", "src/**", created_by="zane")
    store.create_learned_rule("Pending rule", "style", status="pending")
    before = store._conn.execute("SELECT * FROM learned_rules ORDER BY id").fetchall()
    store.close()

    repos = [("github", "hickoryai", "hickory-ai")]
    assert import_learned_rules(reg, repos)["created"] == 1
    assert import_learned_rules(reg, repos)["unchanged"] == 1

    [rule] = reg._select("source_system = ?", (SOURCE_SYSTEM,))
    assert (rule["kind"], rule["basis"], rule["status"]) == (
        "decision",
        "review_learning",
        "recorded",
    )
    assert rule["source_url"].startswith("mira://github/hickoryai/hickory-ai/learned-rules/")
    assert rule["body"] == "Prefer early returns"

    store = IndexStore.open("hickoryai", "hickory-ai", platform="github")
    after = store._conn.execute("SELECT * FROM learned_rules ORDER BY id").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
    for row in store.list_learned_rules():
        store.set_learned_rule_active(row.id, False)
    store.close()
    assert import_learned_rules(reg, repos)["retired"] == 1
    assert reg.get(rule["id"])["status"] == "retired"


# ── MCP and JWT ─────────────────────────────────────────────────────────


@pytest.fixture
def mcp_client(reg, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mira.registry import install

    monkeypatch.setenv("REGISTRY_JWT_SECRET", "test-secret-of-adequate-length-123")
    app = FastAPI()
    install(app)
    return TestClient(app)


def token(kind: str, sub: str, model: str = "", exp: float | None = None) -> str:
    claims = {"kind": kind, "sub": sub, "exp": int(exp or time.time() + 600)}
    if model:
        claims["model"] = model
    return jwt.encode(claims, "test-secret-of-adequate-length-123", algorithm="HS256")


def rpc(client, tok: str, method: str, params: dict | None = None, msg_id: int | str = 1):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {tok}"},
    )


def test_mcp_requires_a_valid_jwt(mcp_client):
    assert mcp_client.post("/mcp", json={}).status_code == 401
    expired = token("agent", "a", "m", exp=time.time() - 10)
    assert rpc(mcp_client, expired, "ping").status_code == 401
    assert rpc(mcp_client, token("agent", "a"), "ping").status_code == 401  # agent needs model
    assert mcp_client.get("/mcp").status_code == 405


def test_mcp_tools_and_put_decision(mcp_client, reg):
    agent = token("agent", "codex-session-9", "gpt-5.5")
    init = rpc(mcp_client, agent, "initialize", {"protocolVersion": "2025-06-18"}).json()
    assert init["result"]["serverInfo"]["name"] == "kory-source"
    names = {t["name"] for t in rpc(mcp_client, agent, "tools/list").json()["result"]["tools"]}
    assert names == {
        "put_decision",
        "list_missing_plain_summaries",
        "set_area_owners",
        "set_decision_plain_summary",
        "check_text_decisions",
        "complete_text_decision_check",
        "read_text_filing_findings",
        "search_decisions",
        "get_live_decisions",
        "get_pair_comparisons",
        "save_pair_comparison",
        "supersede_decision",
        "retire_decision",
        "get_decision_chain",
        "link_anchor",
        "get_context",
        "resolve_conflict",
        "session_conflicts",
        "conflict_prompt_counts",
        "put_work",
        "link_work",
        "put_evidence",
        "ask_source_question",
        "request_review",
        "get_review_status",
        "explain_pr_decisions",
        "register_agent_session",
        "renew_agent_session",
        "close_agent_session",
        "find_agent_sessions",
        "send_agent_message",
        "receive_agent_messages",
        "ack_agent_message",
        "get_agent_message_status",
        "register_workstation",
        "poll_ticket_dispatch",
        "claim_ticket_dispatch",
        "check_ticket_dispatch_policy",
        "report_ticket_dispatch_receipt",
        "report_ticket_dispatch_progress",
        "record_roadmap_proof",
        "record_roadmap_value",
        "get_map_job",
        "search_map",
        "place_work",
        "get_roadmap",
        "get_roadmap_decision_contexts",
        "get_roadmap_milestone",
        "get_work_packet",
        "set_roadmap_owner",
        "move_roadmap_date",
        "edit_work_packet",
        "review_work_brief",
        "review_new_system",
        "record_user_test",
        "record_milestone_decision",
        "set_roadmap_measure",
    }
    res = rpc(
        mcp_client,
        agent,
        "tools/call",
        {
            "name": "put_decision",
            "arguments": {**claim(), "decided_by": "someone-else", "confidence": 1},
        },
    ).json()["result"]
    obj = res["structuredContent"]["object"]
    assert res["isError"] is False
    assert (obj["decided_by"], obj["model"], obj["author_kind"]) == ("", "gpt-5.5", "agent")
    assert obj["confidence"] == pytest.approx(0.40)

    refused = rpc(
        mcp_client,
        agent,
        "tools/call",
        {"name": "resolve_conflict", "arguments": {"id": obj["id"], "choice": "supersede"}},
    ).json()["result"]
    assert refused["isError"] is True

    missing = rpc(
        mcp_client,
        agent,
        "tools/call",
        {"name": "put_decision", "arguments": {**claim(), "branch": ""}},
    ).json()["result"]
    assert missing["isError"] is True
    assert "session and branch" in missing["content"][0]["text"]

    ctx = rpc(
        mcp_client,
        agent,
        "tools/call",
        {"name": "get_context", "arguments": {"repo": REPO, "paths": ["src/apps/perm.py"]}},
    ).json()["result"]["structuredContent"]["items"]
    assert ctx[0]["id"] == obj["id"] and ctx[0]["author_kind"] == "agent"


def test_mcp_notification_gets_202(mcp_client):
    tok = token("human", "zane")
    res = mcp_client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert res.status_code == 202


# ── upstream drift caps ─────────────────────────────────────────────────


def _diff_lines(path: str) -> int | None:
    if shutil.which("git") is None:
        return None
    probe = subprocess.run(
        ["git", "cat-file", "-e", f"{FORK_BASE}^{{commit}}"], cwd=ROOT, capture_output=True
    )
    if probe.returncode != 0:
        return None
    out = subprocess.run(
        ["git", "diff", "--numstat", FORK_BASE, "--", path],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return int(out[0]) + int(out[1]) if out else 0


# Measured against 567ed7e: engine.py is 45. HAI-12286 set the cap at 47 when
# review_snapshot (28) sat beside the registry block. HAI-12196 moved the
# contradiction check into that same block and the measured total is 45.
# 46 is the next integer, so another edit still fails. HAI-12775 adds 2 lines
# so a PR with no reviewable file still gets the uncited-decision comment: 47,
# and the cap moves by exactly those 2, to 48. server.py is 15.
# HAI-14442 changes one upstream line in server.py (+1/-1) so the health check
# also probes a MySQL DATABASE_URL: server.py measures 26, and its cap moves by
# exactly those 2, to 27.
# The Kory Source OpenAPI title changes one upstream line (+1/-1).
# server.py now measures 28, so the cap moves to 29.
# HAI-15193 changes one upstream line (+1/-1): the health check imports its
# connection from the fork-owned mira.db.health, which reuses the application
# database's connection. server.py measures 30, and the cap moves by exactly
# those 2, to 31.
# Model attribution, HAI-14053, and HAI-14384 edited engine.py without moving
# this cap. At b6e2dc3 the file measures 131 (122 insertions, 9 deletions).
# HAI-14718 adds 7 lines so the review reads an author self-review for the
# snapshot head and passes that section into the review prompt: 138
# (129 insertions, 9 deletions). The cap moves to 139, one past that
# measurement, so the next edit still fails.
# HAI-15305 changes one upstream line (+1/-1): the PR progress keeps only
# reviewed and skipped paths in the latest diff's total_paths. engine.py
# measures 140 (125 insertions, 15 deletions), and the cap moves by exactly
# those 2, to 141.
# HAI-15612 makes review_pr finish and publish through the one review route
# (mira.review_publish), so engine.py loses its own body and post code. The
# owner ruled: "The fact that there are two paths to post a review is a major
# problem. This could never possibly work correctly." engine.py measures 632
# (238 insertions, 394 deletions), and the cap moves to 633, one past that
# measurement, so the next edit still fails. FORK.md lists what was removed.
# The HAI-15612 gate review asked review_pr's walkthrough extras to close the
# relationship store when edge resolution fails (try/finally). engine.py
# measures 633 (239 insertions, 394 deletions), and the cap moves by exactly
# that 1, to 634.
# HAI-15772 reviews with the rules merged in Git: engine.py pins one
# default-branch revision per review, gives each chunk and the critic the Git
# rule blocks for their files, reads the rule pack at that revision, drops
# dashboard rules once a repository is Git-only, and prints the rules note. The
# logic lives in mira.registry.repo_rules; engine.py carries 9 call sites.
# engine.py measures 647 (249 insertions, 398 deletions), and the cap moves to
# 648, one past that measurement, so the next edit still fails.
# Required decisions keep a finding a person must decide out of the noise filter, the
# dedupe against older threads and the critic: one import and two lines, with
# the logic in mira.registry.required_decisions. engine.py measures 650
# (252 insertions, 398 deletions), and the cap moves to 651.
# The Git rules change (HAI-15772) was later reverted in full.
# HAI-16065 moves review context and rule loading into registry.review_context.
# Replacing the inline blocks with one call leaves 734 changed lines
# (211 insertions, 523 deletions). The cap moves to 735.
# HAI-16149 adds 4 lines to server.py (one import, a base-path lookup and a
# two-line call) so the dashboard can run under a URL prefix; the logic lives in
# mira.base_path. server.py measures 34, and the cap moves by exactly those 4,
# to 35.
# Scheduled installation recovery replaces the one-shot startup task and
# awaits cancellation on shutdown. server.py measures 45 (+35/-10).
@pytest.mark.parametrize(
    ("path", "cap"), [("src/mira/core/engine.py", 735), ("src/mira/platforms/server.py", 46)]
)
def test_upstream_edit_stays_under_cap(path, cap):
    changed = _diff_lines(path)
    if changed is None:
        pytest.skip("fork base commit not available in this checkout")
    assert changed < cap


def test_learned_rule_mirror_preserves_weight_and_suppression(reg, tmp_path):
    from mira.index.store import IndexStore

    store = IndexStore(str(tmp_path / "feedback.db"))
    rule = store.create_learned_rule("Keep transactions explicit", "bot_review")
    store.set_learned_rule_evidence(
        rule.id, confidence=0.1, source_event_ids=[1, 2], provenance="bot"
    )

    class Proxy:
        def __getattr__(self, name):
            return getattr(store, name)

        def close(self):
            pass

    repos = [("github", "example", "project")]
    open_store = lambda *args: Proxy()  # noqa: E731
    import_learned_rules(reg, repos, open_store=open_store)
    [obj] = reg._select("source_system = ?", (SOURCE_SYSTEM,))
    weighted = obj["confidence"]
    assert 0 < weighted < 0.1
    reg._write(obj)
    assert reg.get(obj["id"])["confidence"] == weighted

    store.set_learned_rule_evidence(
        rule.id, confidence=0.1, source_event_ids=[1, 2], provenance="bot", suppressed=True
    )
    assert import_learned_rules(reg, repos, open_store=open_store)["retired"] == 1
    assert reg.get(obj["id"])["status"] == "retired"
    assert reg.get(obj["id"])["status_reason"] == "source_suppressed"
    store.set_learned_rule_evidence(
        rule.id, confidence=1.0, source_event_ids=[1, 2], provenance="human corroborated"
    )
    import_learned_rules(reg, repos, open_store=open_store)
    restored = reg.get(obj["id"])
    assert restored["status"] == "recorded"
    assert restored["confidence"] == pytest.approx(weighted * 10)
    # A person's retirement stands, with the rule still there and with it suppressed.
    reg.retire(obj["id"], HUMAN, rp.page_admin(), reason="source_suppressed")
    import_learned_rules(reg, repos, open_store=open_store)
    assert reg.get(obj["id"])["status"] == "retired"
    store.set_learned_rule_evidence(
        rule.id, confidence=0.1, source_event_ids=[1, 2], provenance="bot", suppressed=True
    )
    assert import_learned_rules(reg, repos, open_store=open_store)["retired"] == 0
    assert reg.get(obj["id"])["status_reason"] == "source_suppressed"
    store.close()


async def test_links_that_waited_for_approval_settle_by_who_said_the_older_record(reg):
    """HAI-15354: migration 015 parks them; agent -> agent applies, agent -> person conflicts."""
    person = await approved(reg, branch="feat/old")
    agent_old = (await reg.put_object(claim(title="Old", body="Log edits."), AGENT))["object"]
    newer = (await reg.put_object(claim(title="New", body="Cache.", branch="feat/n"), AGENT))[
        "object"
    ]
    for target in (person["id"], agent_old["id"]):
        reg._add_rel(newer["id"], target, "supersedes", AGENT, status="withdrawn")
        reg.db.execute(
            "UPDATE registry_relationships SET relation = 'awaiting_person' "
            "WHERE source_id = ? AND target_id = ?",
            (newer["id"], target),
        )
    assert reg.settle_waiting_links() == 2
    assert reg.get(agent_old["id"])["status"] == "superseded"
    assert reg.get(person["id"])["status"] == "recorded"
    assert f"conflicts_with {person['id']}" in reg.unresolved(reg.get(newer["id"]))
    rels = {
        (r["target_id"], r["type"]): r["status"]
        for r in reg.relationships(newer["id"], direction="out")
    }
    assert rels[(agent_old["id"], "supersedes")] == "active"
    assert rels[(person["id"], "supersedes")] == "withdrawn"
    assert reg.settle_waiting_links() == 0
