"""One yes from a person settles a decision finding, and findings carry between versions.

The registry and the review store are real. The reviewer seat is scripted. All data is invented.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from mira.auto_review.runner import _recorded_findings, execute_request
from mira.auto_review.store import AutoReviewStore
from mira.core.review_finish import finish_review
from mira.dashboard.db import AppDatabase
from mira.models import ReviewResult
from mira.registry import required_decisions as rd
from mira.registry import review_decisions
from mira.registry.db import RegistryDB
from mira.registry.decision_carry import CARRIED_NOTE, MARGIN, DiffLines, Place, place_of
from mira.registry.review_confirmations import for_pull_request
from mira.registry.review_decisions import UNCHECKED, attach_review_decisions
from mira.registry.service import Registry
from tests.screening_steps import ACCESS_RULE, LARGE
from tests.test_review_decisions import _Engine, _lookups, _Reader, _Seat, _snapshot, _submit

HEADS = ["a" * 40, "b" * 40, "d" * 40]
URL = "https://example.test/pull/12"
ADDITION = "New behavior nobody asked for"
CONFLICT = "This change departs from an earlier decision"
QUEUE = [
    "# one",
    "# two",
    "def save(row):",
    "    check(row)",
    "    events.insert(row)",
    "    return row",
    "# end",
]
INSERT = QUEUE[4]


@pytest.fixture(autouse=True)
def _checks_on(_decision_checks_off, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    monkeypatch.setattr(review_decisions, "RETRY_DELAY_SECONDS", 0)
    # The Python printer. The packaged script has its own parity tests.
    monkeypatch.setattr(review_decisions.shutil, "which", lambda _name: None)


def _diff(lines: list[str], *, start: int = 10, path: str = "app/store.py") -> str:
    """A diff that adds ``lines`` to ``path``."""
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -{start},1 +{start},{len(lines) + 1} @@\n context\n"
        + "".join(f"+{line}\n" for line in lines)
    )


def _place(lines: list[str], text: str, start: int = 10) -> str:
    return f"app/store.py:{start + 1 + lines.index(text)}"


def _addition(anchor: str, **extra: Any) -> dict[str, Any]:
    return {
        "verdict": "extrapolates",
        "behavior": "Every save is kept in a new events database.",
        "major_change": "data_store",
        "requested": False,
        "approval": "none",
        "file_anchor": anchor,
        "pr_clause": INSERT.strip(),
        "confidence": 0.8,
        **extra,
    }


def _conflict(anchor: str, decision: str, **extra: Any) -> dict[str, Any]:
    return {
        "verdict": "contradicted-without-approval",
        "behavior": "A save is no longer checked.",
        "decision_id": decision,
        "approval": "none",
        "file_anchor": anchor,
        "pr_clause": INSERT.strip(),
        "screening": LARGE,
        **extra,
    }


class Pull:
    """One pull request whose versions are reviewed one after the other."""

    def __init__(self, store: AutoReviewStore, registry: Registry, number: int = 12) -> None:
        self.store, self.registry, self.number = store, registry, number
        self.request = SimpleNamespace(
            platform="github", owner="acme", repo="demo", pr_number=number
        )
        self.meta: dict[str, Any] = {}
        # The id of the finding that ``_settled`` settled.
        self.first = ""

    async def review(
        self,
        head: str,
        diff: str,
        rows: list[dict[str, Any]] | None = None,
        *,
        answers: list[dict[str, Any]] | None = None,
        role: str = "gate",
        no_seat: bool = False,
        read_context: bool = True,
    ) -> ReviewResult:
        """Review and post one version. ``rows`` None is a seat that never answers."""
        base = _snapshot(diff)
        url = f"https://example.test/pull/{self.number}"
        meta = replace(
            base.meta,
            head_sha=head,
            number=self.number,
            url=url,
            **self.meta,
        )
        replies = [_lookups()] if read_context else []
        if rows is not None:
            payload = {
                "mode": "review",
                "repo": "acme/demo",
                "base": meta.base_sha,
                "head": head,
                "registry": "ok",
                "decision_changes": any(row["verdict"] != "compatible" for row in rows),
                "summary": "Reviewed.",
                "rows": rows,
                "earlier_findings": answers or [],
            }
            replies.append(_submit(payload))
        seat = _Seat(replies)
        result = ReviewResult(comments=[], summary="")
        await attach_review_decisions(
            _Engine(None if no_seat else seat),
            _Reader({}),
            replace(base, meta=meta),
            diff,
            result,
            recorded=partial(_recorded_findings, self.store, self.request, head),
        )
        self.input = json.loads(seat.prompts[0]) if seat.prompts else {}
        finish_review(result, diff)
        self._post(result, head, role, meta)
        return result

    def _post(self, result: ReviewResult, head: str, role: str, meta: Any) -> None:
        pull = {"owner": "acme", "repo": "demo", "pr_number": self.number}
        row, _ = self.store.enqueue(
            platform=self.request.platform, head_sha=head, base_sha="c" * 40, installation_id=1,
            role=role, skill="review-gate", **pull,
        )  # fmt: skip
        with self.store._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'posted', finished_at = "
                "(SELECT COUNT(*) + 1 FROM auto_review_requests WHERE state = 'posted') "
                "WHERE id = ?",
                (row.id,),
            )
        rd.record_posted(
            self.store,
            meta,
            result,
            SimpleNamespace(rendered=None),
            head_sha=head,
            base_sha="c" * 40,
            role=role,
            platform=self.request.platform,
        )

    def settle(self, head: str, key: str, decision: str) -> None:
        self.store.resolve_finding(
            "acme",
            "demo",
            self.number,
            head,
            key,
            decision,
            "It says so.",
            platform=self.request.platform,
        )


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Registry:
    found = Registry(RegistryDB(path=str(tmp_path / "registry.sqlite")))
    monkeypatch.setattr(review_decisions, "get_registry", lambda create=False: found)

    async def explain(_self, repo, number, access, *, expected_head_sha):
        return {
            "revision_bound": True,
            "pr": {"head_sha": expected_head_sha, "base_sha": _snapshot().meta.base_sha},
        }

    monkeypatch.setattr("mira.registry.questions.QuestionService.explain_pr_decisions", explain)
    return found


@pytest.fixture
def pull(tmp_path: Path, registry: Registry) -> Pull:
    return Pull(AutoReviewStore(AppDatabase(str(tmp_path / "app.db"))), registry)


_made = iter(range(1, 10_000))


def _record(registry: Registry, **fields: Any) -> str:
    """Store one decision as it is after its author was worked out. A person's by default."""
    number = next(_made)
    record = {
        "id": f"dec_{number:012x}",
        "title": "Keep an events database",
        "body": "Yes, add the events database.",
        "scope": "repo",
        "repo": "acme/demo",
        "status": "recorded",
        "author_kind": "human",
        "authority_tier": "explicit_human",
        "author": "ada@example.test",
        "wording_source": "bot_steering",
        "created_at": float(number),
        "updated_at": float(number),
        **fields,
    }
    names = ", ".join(record)
    marks = ", ".join("?" for _ in record)
    registry.db.execute(
        f"INSERT INTO registry_decisions ({names}) VALUES ({marks})",  # noqa: S608
        tuple(record.values()),
    )
    return record["id"]


def _listed(registry: Registry, **meta: Any) -> dict[str, dict[str, Any]]:
    rows, _more = for_pull_request(registry, replace(_snapshot().meta, **meta))
    return {row["id"]: row for row in rows}


# --- What people already said is read first ----------------------------------------------


def test_a_chat_yes_a_card_pick_and_a_recorded_decision_are_listed(registry: Registry) -> None:
    said = "session:worker#event:0-20"
    chat = _record(registry, branch="feature", session="worker", source_url=said)
    pick = _record(registry, branch="feature", session="worker", wording_source="prompt_answer")
    saved = _record(registry, pr=URL)
    listed = _listed(registry)
    assert {key: row["how"] for key, row in listed.items()} == {
        chat: "said in a session's chat",
        pick: "picked on a question card",
        saved: "recorded decision",
    }
    assert listed[pick]["text"] == "Yes, add the events database."


def test_typed_words_stay_hidden_and_their_plain_summary_is_read(registry: Registry) -> None:
    typed = _record(
        registry, branch="feature", wording_source="hand_typed", typed_by="ada@example.test",
        title="yes go for that thing", body="yes go for that thing, private aside",
        plain_title="Events database accepted", plain_summary="The new events database may stay.",
    )  # fmt: skip
    row = _listed(registry)[typed]
    assert row["title"] == "Events database accepted"
    assert row["summary"] == "The new events database may stay."
    assert "private aside" not in json.dumps(row)


def test_a_yes_in_the_session_that_spawned_the_worker_is_listed(registry: Registry) -> None:
    parent = _record(registry, session="lead", branch="main")
    _record(registry, session="stranger", branch="main")
    for session, above in (("worker", "lead"), ("lead", "")):
        registry.db.execute(
            "INSERT INTO registry_agent_sessions (id, principal, principal_key, sub, actor_kind, "
            "pr, parent_session) VALUES (?, 'p', 'k', 's', 'agent', ?, ?)",
            (session, URL if session == "worker" else "", above),
        )
    listed = _listed(registry)
    assert list(listed) == [parent]
    assert listed[parent]["linked_by"] == "a session that worked on this pull request"


@pytest.mark.parametrize(
    "other",
    [
        {"pr": "https://example.test/pull/13"},
        {"branch": "another-feature"},
        {"ticket": "ENG-2", "branch": "main"},
        {"repo": "acme/other", "branch": "main"},
    ],
    ids=["pull request", "branch", "ticket", "repository"],
)
def test_a_yes_for_other_work_of_the_same_session_is_not_listed(
    registry: Registry, other: dict[str, str]
) -> None:
    mine = _record(registry, branch="feature", session="worker")
    _record(registry, **{"session": "worker", **other})
    assert list(_listed(registry, title="ENG-1: Save rows")) == [mine]


def test_a_yes_on_the_ticket_is_listed_but_not_from_another_pull_request(
    registry: Registry,
) -> None:
    mine = _record(registry, ticket="ENG-1", session="planning", branch="main")
    _record(registry, ticket="ENG-1", pr="https://example.test/pull/13")
    _record(registry, ticket="ENG-11")
    assert list(_listed(registry, head_ref="eng-1-save-rows")) == [mine]


@pytest.mark.parametrize(
    "fields",
    [
        {"author_kind": "agent", "authority_tier": "agent_authored"},
        {"author_kind": "human", "authority_tier": "agent_authored"},
        {"status": "retired"},
        {"status": "superseded"},
        {"scope": "personal", "scope_owner": "ada@example.test"},
    ],
    ids=["agent", "unproven", "retired", "superseded", "personal"],
)
def test_only_a_live_shared_decision_of_a_person_is_a_confirmation(
    registry: Registry, fields: dict[str, str]
) -> None:
    _record(registry, pr=URL, **fields)
    assert _listed(registry) == {}


def test_a_forks_branch_name_ties_nothing_to_its_pull_request(registry: Registry) -> None:
    _record(registry, branch="feature")
    assert _listed(registry, head_repo="stranger/demo") == {}


async def test_the_seat_gets_the_confirmations_before_the_diff(
    pull: Pull, registry: Registry
) -> None:
    yes = _record(registry, branch="feature")
    place = _place(QUEUE, INSERT)
    approved = _addition(place, verdict="changed-with-approval", approval="human", decision_id=yes)
    result = await pull.review(HEADS[0], _diff(QUEUE), [approved])
    assert result.comments == []
    keys = list(pull.input)
    assert [row["id"] for row in pull.input["confirmations"]] == [yes]
    assert keys.index("confirmations") < keys.index("earlier_findings") < keys.index("diff")


async def test_an_unreadable_confirmation_list_raises_no_finding(
    pull: Pull, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review must not ask again for a yes that it could not read."""
    monkeypatch.setattr(
        review_decisions.review_confirmations, "for_pull_request", Mock(side_effect=OSError)
    )
    result = await pull.review(HEADS[0], _diff(QUEUE), [_addition(_place(QUEUE, INSERT))])
    assert result.comments == [] and result.decisions_section == UNCHECKED
    assert result.decision_review.reason == "registry_read_failed"


# --- Settled findings --------------------------------------------------------------------

MOVED = ["import events", "", *QUEUE]
CHANGED = [line.replace("insert(row)", "insert(row, forever=True)") for line in QUEUE]


async def _settled(pull: Pull, registry: Registry, row: dict[str, Any]) -> str:
    """Review the first version with ``row`` as its finding, and settle that. The decision."""
    first = await pull.review(HEADS[0], _diff(QUEUE), [row])
    [comment] = first.comments
    pull.first = comment.decision_key
    yes = _record(registry, branch="feature")
    pull.settle(HEADS[0], pull.first, yes)
    return yes


async def test_a_settled_finding_is_not_raised_again_while_its_lines_hold(
    pull: Pull, registry: Registry
) -> None:
    yes = await _settled(pull, registry, _addition(_place(QUEUE, INSERT)))
    # Other line numbers and a version in between.
    again = _addition(_place(MOVED, INSERT))
    for head in HEADS[1:]:
        result = await pull.review(head, _diff(MOVED), [{**again, "repeats": pull.first}])
        assert result.comments == []
        assert result.decisions_section == "## Decisions\n\nNo decision changes."
        [told] = pull.input["earlier_findings"]
        assert (told["state"], told["settled_by"]) == ("settled", yes)
        assert told["file_anchor"] == _place(MOVED, INSERT)


@pytest.mark.parametrize("settled", [False, True])
async def test_a_multiline_quote_and_single_line_anchor_keep_the_same_finding(
    pull: Pull, registry: Registry, settled: bool
) -> None:
    row = _addition(_place(QUEUE, INSERT), pr_clause=f"{INSERT.strip()}\n{QUEUE[5]}")
    [original] = (await pull.review(HEADS[0], _diff(QUEUE), [row])).comments
    key = original.decision_key
    assert original.decision_basis["last"] - original.decision_basis["first"] == 1
    if settled:
        pull.settle(HEADS[0], key, _record(registry, branch="feature"))
    result = await pull.review(HEADS[1], _diff(QUEUE), [{**row, "repeats": key}])
    assert [comment.decision_key for comment in result.comments] == ([] if settled else [key])


@pytest.mark.parametrize("settled", [False, True])
async def test_repeated_quotes_with_the_same_range_keep_the_same_finding(
    pull: Pull, registry: Registry, settled: bool
) -> None:
    lines = [*QUEUE[:5], INSERT, *QUEUE[5:]]
    first_call = _place(lines, INSERT)
    row = _addition(f"{first_call}-16")
    diff = _diff(lines)
    [original] = (await pull.review(HEADS[0], diff, [row])).comments
    key = original.decision_key
    if settled:
        pull.settle(HEADS[0], key, _record(registry, branch="feature"))
    result = await pull.review(HEADS[1], diff, [{**row, "repeats": key}])
    assert [comment.decision_key for comment in result.comments] == ([] if settled else [key])


@pytest.mark.parametrize("settled", [False, True])
async def test_a_quote_elsewhere_in_the_hunk_does_not_change_the_finding(
    pull: Pull, registry: Registry, settled: bool
) -> None:
    row = _addition(_place(QUEUE, INSERT), pr_clause="events.insert")
    [original] = (await pull.review(HEADS[0], _diff(QUEUE), [row])).comments
    key = original.decision_key
    if settled:
        pull.settle(HEADS[0], key, _record(registry, branch="feature"))
    elsewhere = [*QUEUE, "    prepare(other)", "    events.insert(other)"]
    result = await pull.review(HEADS[1], _diff(elsewhere), [{**row, "repeats": key}])
    assert [comment.decision_key for comment in result.comments] == ([] if settled else [key])


@pytest.mark.parametrize("clause", ["", "events.insert(other)"], ids=["missing", "incorrect"])
async def test_a_repeat_without_a_verified_quote_cannot_reuse_approval(
    pull: Pull, registry: Registry, clause: str
) -> None:
    row = _addition(_place(QUEUE, INSERT))
    await _settled(pull, registry, row)
    repeat = {**row, "pr_clause": clause, "repeats": pull.first}
    result = await pull.review(HEADS[1], _diff(QUEUE), [repeat])
    assert [comment.title for comment in result.comments] == [ADDITION]


async def test_a_settled_finding_is_judged_again_when_its_lines_change(
    pull: Pull, registry: Registry
) -> None:
    yes = await _settled(pull, registry, _addition(_place(QUEUE, INSERT)))
    result = await pull.review(
        HEADS[1], _diff(CHANGED), [_addition(_place(CHANGED, CHANGED[4]), repeats=pull.first)]
    )
    assert [comment.title for comment in result.comments] == [ADDITION]
    assert pull.input["earlier_findings"] == []
    # The person's answer is still read first.
    assert yes in [row["id"] for row in pull.input["confirmations"]]


async def test_a_retired_answer_settles_nothing(pull: Pull, registry: Registry) -> None:
    row = _addition(_place(QUEUE, INSERT))
    yes = await _settled(pull, registry, row)
    registry.db.execute("UPDATE registry_decisions SET status = 'retired' WHERE id = ?", (yes,))
    again = {**row, "repeats": pull.first}
    result = await pull.review(HEADS[1], _diff(QUEUE), [again])
    assert [comment.title for comment in result.comments] == [ADDITION]


async def test_another_finding_on_the_settled_lines_is_still_raised(
    pull: Pull, registry: Registry
) -> None:
    place = _place(QUEUE, INSERT)
    rule = _record(registry, title="Always check a row", pr="https://example.test/pull/1")
    await _settled(pull, registry, _addition(place))
    others = [
        _conflict(place, rule, screening=ACCESS_RULE),
        _addition(place, major_change="credential", behavior="Saves use a new password."),
        _addition("app/other.py:12", behavior="Reads are kept in a new database too."),
    ]
    # Also when the review wrongly names the settled one.
    others = [{**row, "repeats": pull.first} for row in others]
    result = await pull.review(HEADS[1], _diff(QUEUE), others)
    assert sorted(c.title for c in result.comments) == [ADDITION, ADDITION, CONFLICT]


async def test_a_settled_conflict_covers_only_its_own_decision(
    pull: Pull, registry: Registry
) -> None:
    place = _place(QUEUE, INSERT)
    rules = [_record(registry, pr="https://example.test/pull/1") for _ in range(2)]
    await _settled(pull, registry, _conflict(place, rules[0]))
    rows = [_conflict(place, rule) for rule in rules]
    rows[0]["repeats"] = pull.first
    result = await pull.review(HEADS[1], _diff(QUEUE), rows)
    assert [comment.decision_id for comment in result.comments] == [rules[1]]


async def test_nothing_carries_to_another_pull_request(pull: Pull, registry: Registry) -> None:
    row = _addition(_place(QUEUE, INSERT))
    yes = await _settled(pull, registry, row)
    registry.db.execute("UPDATE registry_decisions SET pr = ? WHERE id = ?", (URL, yes))
    other = Pull(pull.store, registry, number=13)
    again = {**row, "repeats": pull.first}
    result = await other.review(HEADS[1], _diff(QUEUE), [again])
    assert [comment.title for comment in result.comments] == [ADDITION]
    assert other.input["earlier_findings"] == other.input["confirmations"] == []


# Two separate new services, two lines apart, in lines that never change.
SERVICES = ["# start", "start(mailer); start(cleaner)", "# then", "start(cleaner)", "# end"]
MAILER = _addition(
    _place(SERVICES, SERVICES[1]),
    major_change="service",
    behavior="A new mail service runs.",
    pr_clause="start(mailer)",
)
CLEANER = _addition(
    _place(SERVICES, SERVICES[3]),
    major_change="service",
    behavior="A new cleaning service runs.",
    pr_clause="start(cleaner)",
)
SAME_LINE = {**CLEANER, "file_anchor": MAILER["file_anchor"]}


@pytest.mark.parametrize("claims", [False, True], ids=["names none", "names the settled one"])
async def test_an_approval_does_not_cover_a_second_service_next_to_it(
    pull: Pull, registry: Registry, claims: bool
) -> None:
    first = await pull.review(HEADS[0], _diff(SERVICES), [MAILER])
    key = first.comments[0].decision_key
    pull.settle(HEADS[0], key, _record(registry, branch="feature"))
    row = {**CLEANER, "repeats": key if claims else "none"}
    [comment] = (await pull.review(HEADS[1], _diff(SERVICES), [row])).comments
    assert "A new cleaning service runs." in comment.body
    assert comment.decision_key != key


@pytest.mark.parametrize("repeats", ["none", "", "wrong", "wrong quote", "both"])
async def test_an_approval_does_not_cover_a_second_service_on_its_line(
    pull: Pull, registry: Registry, repeats: str
) -> None:
    first = await pull.review(HEADS[0], _diff(SERVICES), [MAILER])
    key = first.comments[0].decision_key
    pull.settle(HEADS[0], key, _record(registry, branch="feature"))
    rows = [{**SAME_LINE, "repeats": key if repeats.startswith("wrong") else repeats}]
    if repeats == "wrong quote":
        rows[0]["pr_clause"] = MAILER["pr_clause"]
    if repeats == "both":  # Nothing tells which of the two the person approved.
        rows = [{**MAILER, "repeats": key}, {**SAME_LINE, "repeats": key}]
    result = await pull.review(HEADS[1], _diff(SERVICES), rows)
    assert any("A new cleaning service runs." in comment.body for comment in result.comments)


@pytest.mark.parametrize("second", [CLEANER, SAME_LINE], ids=["next to it", "same line"])
@pytest.mark.parametrize("raised", [False, True], ids=["left out", "raised again"])
async def test_two_open_findings_keep_their_own_ids_and_settle_one_by_one(
    pull: Pull, registry: Registry, second: dict[str, Any], raised: bool
) -> None:
    first = await pull.review(HEADS[0], _diff(SERVICES), [MAILER, second])
    mail, clean = (comment.decision_key for comment in first.comments)
    assert mail != clean
    # Named in the other order, so that position in the list decides nothing.
    rows = [{**second, "repeats": clean}, {**MAILER, "repeats": mail}] if raised else []
    result = await pull.review(HEADS[1], _diff(SERVICES), rows)
    bodies = {comment.decision_key: comment.body for comment in result.comments}
    assert set(bodies) == {mail, clean}
    assert "mail service" in bodies[mail] and "cleaning service" in bodies[clean]

    pull.settle(HEADS[1], mail, _record(registry, branch="feature"))
    result = await pull.review(HEADS[2], _diff(SERVICES), rows)
    assert [comment.decision_key for comment in result.comments] == [clean]


async def test_a_new_service_next_to_an_open_one_does_not_take_its_id(pull: Pull) -> None:
    first = await pull.review(HEADS[0], _diff(SERVICES), [MAILER])
    key = first.comments[0].decision_key
    result = await pull.review(HEADS[1], _diff(SERVICES), [{**CLEANER, "repeats": key}])
    bodies = {comment.decision_key: comment.body for comment in result.comments}
    assert len(bodies) == 2 and "mail service" in bodies[key]


NEARBY = [line.replace("check(row)", "check(row, strict=True)") for line in QUEUE]


async def test_an_edit_next_to_the_lines_keeps_a_settled_and_an_open_finding(
    pull: Pull, registry: Registry
) -> None:
    row = _addition(_place(QUEUE, INSERT))
    first = await pull.review(HEADS[0], _diff(QUEUE), [row])
    key = first.comments[0].decision_key
    result = await pull.review(HEADS[1], _diff(NEARBY), [])
    assert [comment.decision_key for comment in result.comments] == [key]
    assert pull.input["earlier_findings"][0]["edited_nearby"] is True
    pull.settle(HEADS[1], key, _record(registry, branch="feature"))
    result = await pull.review(HEADS[2], _diff(NEARBY), [{**row, "repeats": key}])
    assert result.comments == []
    assert pull.input["earlier_findings"][0]["state"] == "settled"


# --- Open findings -----------------------------------------------------------------------


async def _open(pull: Pull) -> str:
    first = await pull.review(HEADS[0], _diff(QUEUE), [_addition(_place(QUEUE, INSERT))])
    return first.comments[0].decision_key


@pytest.mark.parametrize("settled", [False, True])
async def test_push_during_review_preserves_earlier_decision_findings(
    pull: Pull, registry: Registry, settled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if settled:
        yes = await _settled(pull, registry, _addition(_place(QUEUE, INSERT)))
        key = pull.first
    else:
        key = await _open(pull)
    store = pull.store
    diff = _diff(MOVED)
    base = _snapshot(diff)
    live = replace(base.meta, number=pull.number, url=URL)
    reader = SimpleNamespace(
        get_pull=AsyncMock(side_effect=lambda _number: live),
        freeze=AsyncMock(side_effect=lambda meta: replace(base, meta=meta)),
        incremental=AsyncMock(return_value=base),
        pull_commits=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr("mira.auto_review.runner.load_author_self_review", AsyncMock())
    monkeypatch.setattr("mira.auto_review.runner.WORK_POLL_SECONDS", 0.01)

    def claim(head):
        nonlocal live
        live = replace(live, head_sha=head)
        row, _ = store.enqueue(
            platform="github",
            owner="acme",
            repo="demo",
            pr_number=pull.number,
            head_sha=head,
            base_sha=live.base_sha,
            installation_id=1,
            role="gate",
        )
        job = store.claim_next(head, lease_seconds=60, deadline_seconds=60)
        assert job.id == row.id
        return job

    old = claim(HEADS[1])
    entered = asyncio.Event()

    def old_engine(_provider, transport):
        async def review(*_args, **_kwargs):
            entered.set()
            await transport({"body": {"prompt": "waiting for the old review"}})
            pytest.fail("the old call should be canceled")

        return SimpleNamespace(review_snapshot=review, llm=None)

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        old_run = group.create_task(
            execute_request(store, old, AsyncMock(return_value=reader), engine_factory=old_engine)
        )
        await entered.wait()
        while (work := store.claim_work("seat")) is None:
            await asyncio.sleep(0.01)

        new = claim(HEADS[2])
        assert store.get(old.id).state == "running"
        seat = _Seat(
            [
                _lookups(),
                _submit(
                    {
                        "mode": "review",
                        "repo": "acme/demo",
                        "base": live.base_sha,
                        "head": new.head_sha,
                        "registry": "ok",
                        "decision_changes": False,
                        "summary": "Reviewed.",
                        "rows": [],
                        "earlier_findings": [],
                    }
                ),
            ]
        )
        engine = _Engine(seat)
        engine.review_snapshot = AsyncMock(return_value=ReviewResult())
        poster = AsyncMock(return_value=True)
        await execute_request(
            store,
            new,
            AsyncMock(return_value=reader),
            engine_factory=lambda *_: engine,
            poster=poster,
        )

    assert old_run.cancelled()
    assert (store.get(old.id).state, store.get(old.id).error_message) == (
        "superseded",
        new.head_sha,
    )
    assert store.superseded_work("seat", (work.id,)) == [work.id]
    assert not store.answer_work(work.id, worker="seat", text="obsolete")
    [earlier] = json.loads(seat.prompts[0])["earlier_findings"]
    assert earlier["state"] == ("settled" if settled else "open")
    result = poster.await_args.args[3]
    if settled:
        assert earlier["settled_by"] == yes
        assert result.comments == []
    else:
        assert [comment.decision_key for comment in result.comments] == [key]


async def test_changed_behavior_description_cannot_take_an_open_findings_id(pull: Pull) -> None:
    key = await _open(pull)
    text = "Saved rows go to a new store."
    again = _addition(_place(MOVED, INSERT), behavior=text, repeats=key)
    new, old = (await pull.review(HEADS[1], _diff(MOVED), [again])).comments
    assert old.decision_key == key != new.decision_key
    assert "Saved rows go to a new store." in new.body


async def test_an_open_finding_the_review_leaves_out_stays_open(pull: Pull) -> None:
    key = await _open(pull)
    for head in HEADS[1:]:
        result = await pull.review(head, _diff(MOVED), [])
        [comment] = result.comments
        assert comment.decision_key == key
        assert f"app/store.py:{comment.line}" == _place(MOVED, INSERT)
        assert comment.body.count(CARRIED_NOTE) == 1
        assert f"{ADDITION} (blocks the merge until settled)" in result.decisions_section
        assert "No decision changes." not in result.decisions_section


async def test_an_open_finding_stays_open_when_the_check_cannot_finish(pull: Pull) -> None:
    key = await _open(pull)
    result = await pull.review(HEADS[1], _diff(QUEUE), None)
    assert [comment.decision_key for comment in result.comments] == [key]
    assert result.decisions_section.startswith(UNCHECKED)
    assert "stays open" in result.decisions_section


async def test_renderer_failure_cannot_apply_a_proposed_approval(
    pull: Pull, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _open(pull)
    yes = _record(registry, branch="feature")
    judge = AsyncMock(return_value="")
    monkeypatch.setattr(rd, "judge_citation", judge)
    monkeypatch.setattr(review_decisions, "_print", Mock(side_effect=ValueError))
    answer = {"id": key, "state": "approved", "decision_id": yes, "why": "It accepts the store."}
    result = await pull.review(HEADS[1], _diff(QUEUE), [], answers=[answer])
    assert result.decision_review.reason == "renderer_failed"
    assert result.decision_settlements == []
    assert [comment.decision_key for comment in result.comments] == [key]
    judge.assert_not_awaited()


@pytest.mark.parametrize("rows", [[], None], ids=["omitted", "unfinished"])
async def test_open_findings_carry_on_a_rerun_of_the_same_head(pull: Pull, rows) -> None:
    key = await _open(pull)
    result = await pull.review(HEADS[0], _diff(QUEUE), rows)
    assert [comment.decision_key for comment in result.comments] == [key]


async def test_approval_timeout_keeps_completed_findings(
    pull: Pull, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    key = await _open(pull)
    yes = _record(registry, branch="feature")

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(60)

    judge = AsyncMock(side_effect=slow)
    monkeypatch.setattr(rd, "judge_citation", judge)
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECK_SECONDS", "2")
    new = _addition(_place(QUEUE, INSERT), behavior="An independent pipeline runs.")
    answer = {"id": key, "state": "approved", "decision_id": yes, "why": "It accepts the store."}
    result = await pull.review(HEADS[1], _diff(QUEUE), [new], answers=[answer])
    assert result.decision_review.reason == "timed_out"
    assert len(result.comments) == 2
    assert any(comment.decision_key == key for comment in result.comments)
    assert any("An independent pipeline runs." in comment.body for comment in result.comments)
    judge.assert_awaited_once()


async def test_an_open_finding_does_not_carry_when_its_lines_change(pull: Pull) -> None:
    await _open(pull)
    assert (await pull.review(HEADS[1], _diff(CHANGED), [])).comments == []


async def test_a_yes_ends_an_open_finding(
    pull: Pull, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = await _open(pull)
    yes = _record(registry, branch="feature")

    async def judge(*_args, finding, decision_id, **_kwargs):
        assert finding["pr_clause"] == INSERT.strip()
        return "" if decision_id == yes else "Unrelated."

    monkeypatch.setattr(rd, "judge_citation", judge)
    answer = {"id": key, "state": "approved", "decision_id": yes, "why": "It accepts the store."}
    assert (await pull.review(HEADS[1], _diff(QUEUE), [], answers=[answer])).comments == []
    repeat = _addition(_place(QUEUE, INSERT), repeats=key)
    assert (await pull.review(HEADS[2], _diff(QUEUE), [repeat])).comments == []
    assert [(item["id"], item["state"]) for item in pull.input["earlier_findings"]] == [
        (key, "settled")
    ]


@pytest.mark.parametrize("read_context", [True, False])
async def test_unsupported_removal_keeps_the_finding_open(pull: Pull, read_context: bool) -> None:
    key = await _open(pull)
    answer = {"id": key, "state": "removed", "why": "The events client now writes nothing."}
    result = await pull.review(
        HEADS[1], _diff(QUEUE), [], answers=[answer], read_context=read_context
    )
    assert [comment.decision_key for comment in result.comments] == [key]
    if not read_context:
        assert result.decision_review.reason == "missing_registry_evidence"


@pytest.mark.parametrize("source", ["confirmations", "seat"])
async def test_an_open_finding_survives_a_missing_review_dependency(
    pull: Pull, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    key = await _open(pull)
    if source == "confirmations":
        monkeypatch.setattr(
            review_decisions.review_confirmations, "for_pull_request", Mock(side_effect=OSError)
        )
    result = await pull.review(HEADS[1], _diff(QUEUE), [], no_seat=source == "seat")
    assert result.decisions_section.startswith(UNCHECKED)
    assert [comment.decision_key for comment in result.comments] == [key]


async def test_a_request_cannot_close_a_protected_conflict(
    pull: Pull, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = _record(registry, title="Require access checks", body="Always check access on save.")
    ask = _record(registry, body="Skip the check on save.", branch="feature")
    override = _record(
        registry, body="The access-check rule no longer applies to saves.", branch="feature"
    )
    row = _conflict(_place(QUEUE, INSERT), rule, screening=ACCESS_RULE)
    [finding] = (await pull.review(HEADS[0], _diff(QUEUE), [row])).comments

    async def judge(*_args, finding, decision_id, **_kwargs):
        assert finding["earlier_decision_ids"] == [rule]
        return "" if decision_id == override else "The request does not rule on access."

    monkeypatch.setattr(rd, "judge_citation", judge)
    answer = {
        "id": finding.decision_key,
        "state": "approved",
        "decision_id": ask,
        "why": "It approves skipping the access check.",
    }
    result = await pull.review(HEADS[1], _diff(QUEUE), [], answers=[answer])
    assert [comment.decision_key for comment in result.comments] == [finding.decision_key]
    answer["decision_id"] = override
    assert (await pull.review(HEADS[2], _diff(QUEUE), [], answers=[answer])).comments == []


async def test_a_foreign_approval_cannot_settle_even_when_the_history_names_it(
    pull: Pull, registry: Registry
) -> None:
    row = _addition(_place(QUEUE, INSERT))
    yes = await _settled(pull, registry, row)
    registry.db.execute(
        "UPDATE registry_decisions SET pr = ? WHERE id = ?", ("https://example.test/pull/99", yes)
    )
    result = await pull.review(HEADS[1], _diff(QUEUE), [{**row, "repeats": pull.first}])
    assert [comment.title for comment in result.comments] == [ADDITION]
    assert pull.input["earlier_findings"] == pull.input["confirmations"] == []


async def test_providers_with_identical_pull_numbers_do_not_share_findings(
    pull: Pull, registry: Registry
) -> None:
    row = _addition(_place(QUEUE, INSERT))
    other = Pull(pull.store, registry)
    other.request.platform = "gitlab"
    await _settled(pull, registry, row)
    result = await other.review(HEADS[0], _diff(QUEUE), [row])
    assert pull.first == result.comments[0].decision_key
    assert other.input["earlier_findings"] == []
    result = await other.review(HEADS[1], _diff(QUEUE), [])
    assert [comment.decision_key for comment in result.comments] == [pull.first]
    result = await pull.review(HEADS[1], _diff(QUEUE), [])
    assert result.comments == []


async def test_a_partially_overlapping_range_cannot_reuse_approval(
    pull: Pull, registry: Registry
) -> None:
    row = _addition(_place(QUEUE, INSERT))
    await _settled(pull, registry, row)
    end = _place(QUEUE, QUEUE[-2]).rsplit(":", 1)[-1]
    overlap = {**row, "file_anchor": f"{row['file_anchor']}-{end}", "repeats": pull.first}
    result = await pull.review(HEADS[1], _diff(QUEUE), [overlap])
    assert [comment.title for comment in result.comments] == [ADDITION]


@pytest.mark.parametrize("case", ["agent", "unknown", "no reason", "still open"])
async def test_an_answer_without_its_evidence_ends_nothing(
    pull: Pull, registry: Registry, case: str
) -> None:
    key = await _open(pull)
    answer = {"id": key, "state": "approved", "decision_id": "dec_unknown", "why": "It says so."}
    if case == "agent":
        answer["decision_id"] = _record(
            registry, author_kind="agent", authority_tier="agent_authored"
        )
    elif case == "no reason":
        answer = {"id": key, "state": "removed"}
    elif case == "still open":
        answer = {"id": key, "state": "open", "why": "It is still there."}
    result = await pull.review(HEADS[1], _diff(QUEUE), [], answers=[answer])
    assert [comment.decision_key for comment in result.comments] == [key]


async def test_a_citation_on_the_old_version_settles_the_newer_one(
    pull: Pull, registry: Registry
) -> None:
    key = await _open(pull)
    await pull.review(HEADS[1], _diff(QUEUE), [])
    pull.settle(HEADS[0], key, _record(registry, branch="feature"))
    assert (await pull.review(HEADS[2], _diff(QUEUE), [])).comments == []


async def test_with_the_checks_off_only_what_this_review_finds_blocks(
    pull: Pull, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open(pull)
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    assert (await pull.review(HEADS[1], _diff(QUEUE), [])).comments == []


# --- The lines of a finding --------------------------------------------------------------


def _at(lines: list[str], index: int) -> Place:
    return Place("app/store.py", 11 + index, 11 + index)


@pytest.mark.parametrize(
    ("clause", "line", "verified"),
    [
        ("events.insert", "events.insert(row); archived_events.insert(row)", True),
        ("events.insert", "archived_events.insert(row)", False),
        ("events.insert", "events.insert_many(rows)", False),
        ("events.insert", "events.insert\u0301(row)", False),
        ("events.insert", "a\u0301events.insert(row)", False),
        ("events.insert\u0301", "events.insert\u0301(row)", True),
        ("events.insert\u0301", "events.insert\u0301_many(rows)", False),
    ],
)
def test_a_quote_must_respect_identifier_boundaries(clause: str, line: str, verified: bool) -> None:
    lines = [line]
    place = _at(lines, 0)
    assert DiffLines(_diff(lines)).anchor(place, clause) == (place, clause if verified else "")


def test_overlapping_quotes_that_expand_the_anchor_in_different_directions_are_ambiguous() -> None:
    lines = ["send()"] * 3
    place = _at(lines, 1)
    assert DiffLines(_diff(lines)).anchor(place, "send()\nsend()") == (place, "")


def test_a_long_quote_with_a_repeated_prefix_is_found() -> None:
    clause = "." * 30_000 + "abc"
    lines = ["." * 60_000 + "abc"]
    place = _at(lines, 0)
    assert DiffLines(_diff(lines)).anchor(place, clause) == (place, clause)


def test_dense_overlapping_quotes_on_the_same_line_are_verified() -> None:
    clause = "abc;" * 15_000
    lines = ["abc;" * 30_000]
    place = _at(lines, 0)
    assert DiffLines(_diff(lines)).anchor(place, clause) == (place, clause)


def test_lines_that_occur_twice_cannot_carry() -> None:
    block = ["a", "b", "c", "target", "d", "e", "f"]
    once, twice = DiffLines(_diff(block)), DiffLines(_diff([*block, "x", *block]))
    basis = once.basis(_at(block, 3))
    assert once.find(basis) == _at(block, 3)
    assert twice.find(basis) is None
    assert twice.basis(_at(block, 3)) == {}


def test_lines_that_are_unique_carry_through_an_edit_on_each_side() -> None:
    lines = [f"line {i}" for i in range(20)]
    basis = DiffLines(_diff(lines)).basis(_at(lines, 10))
    edited = ["new", *lines]
    edited[10] = edited[12] = "edited"
    assert DiffLines(_diff(edited)).find(basis) == _at(edited, 11)
    edited[11] = "edited too"
    assert DiffLines(_diff(edited)).find(basis) is None


def test_a_new_copy_does_not_inherit_a_finding_when_the_original_line_changes() -> None:
    basis = DiffLines(_diff(QUEUE)).basis(_at(QUEUE, QUEUE.index(INSERT)))
    changed = [*CHANGED, "", "def import_event(row):", INSERT, "    finish(row)"]
    assert DiffLines(_diff(changed)).find(basis) is None

    inserted = [*QUEUE[:4], "    log(row)", *QUEUE[4:]]
    assert DiffLines(_diff(inserted)).find(basis) == _at(inserted, inserted.index(INSERT))


@pytest.mark.parametrize("own", ["    run(job)", "}"], ids=["repeated", "a lone bracket"])
def test_lines_that_are_not_unique_need_the_lines_around_them(own: str) -> None:
    lines = [f"line {i}" for i in range(20)]
    lines[10] = own
    if own != "}":
        lines[2] = own
    basis = DiffLines(_diff(lines)).basis(_at(lines, 10))
    for distance, found in ((MARGIN, False), (MARGIN + 1, True)):
        edited = list(lines)
        edited[10 + distance] = "edited"
        assert (DiffLines(_diff(edited)).find(basis) is not None) is found
    # The other copy is never taken for it.
    assert DiffLines(_diff(["line 1", own, "line 3"])).find(basis) is None


@pytest.mark.parametrize(
    ("anchor", "place"),
    [
        ("app/a.py:4", Place("app/a.py", 4, 4)),
        ("app/a.py:4-9", Place("app/a.py", 4, 9)),
        ("app/a.py", None),
        (None, None),
    ],
)
def test_place_of(anchor: str | None, place: Place | None) -> None:
    assert place_of(anchor) == place


def test_a_diff_that_cannot_be_read_carries_nothing() -> None:
    assert DiffLines("@@ -1,2 +1,2 @@ broken\n").files == {}
