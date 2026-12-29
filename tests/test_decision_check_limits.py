"""The decision check stays inside its limits and never holds a review back."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.config import LLMConfig
from mira.llm.kory import KoryProvider, SendBudget, send_budget
from mira.models import ReviewComment, ReviewResult, Severity
from mira.registry import review_decisions
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.review_decisions import (
    EXTRA_BYTES_ENV,
    SECONDS_ENV,
    UNCHECKED,
    _DecisionReads,
    attach_review_decisions,
)
from mira.registry.service import Registry
from mira.tracing import review_usage
from tests.screening_steps import PROHIBITION
from tests.test_review_decisions import (
    BASE,
    DIFF,
    HEAD,
    _review_body,
    _snapshot,
    contradiction,
    review,
)

RECORDS = 5_000
# People's records: company-wide, on the changed files, and on a named concept.
COMPANY_PEOPLE, LINKED_PEOPLE, CONCEPT_PEOPLE = 60, 25, 15
PEOPLE = COMPANY_PEOPLE + LINKED_PEOPLE + CONCEPT_PEOPLE
CONCEPT = "folder rights"
PERSON = Actor("human", "Ada Example")
AGENT = Actor("agent", "example-agent", session="example-session")
WORDS = "A synthetic rule about shared folders, long enough to look like a real record. " * 4


@pytest.fixture(scope="module")
def large(tmp_path_factory: pytest.TempPathFactory) -> Registry:
    """A registry of 5,000 live decisions, copied in SQL from a few real writes."""
    registry = Registry(RegistryDB(path=str(tmp_path_factory.mktemp("large") / "r.sqlite")))
    db = registry.db

    def seed(actor: Actor, **extra: Any) -> str:
        fields = {
            "kind": "decision",
            "title": f"{actor.sub} rule {sorted(extra)}",
            "body": WORDS,
            "summary": WORDS,
            "session": "example-session",
            "branch": "example-branch",
            "repo": "acme/demo",
            "repo_platform": "github",
            **extra,
        }
        return asyncio.run(registry.put_object(fields, actor))["object"]["id"]

    # Records that stay inside one repository are in the company group too.
    anchored = {"anchors": [{"path": "app/policy.py"}]}
    groups = [
        (seed(PERSON, scope="org"), COMPANY_PEOPLE),
        (seed(PERSON, **anchored), LINKED_PEOPLE),
        (seed(PERSON, scope="org", concepts=[CONCEPT]), CONCEPT_PEOPLE),
        (seed(AGENT, **anchored), 900),
        (seed(AGENT, scope="org"), 1_000),
        (seed(AGENT, scope="repo"), RECORDS - PEOPLE - 1_900),
    ]
    tables = {
        "registry_decisions": "id",
        "registry_anchors": "object_id",
        "registry_relationships": "source_id",
    }
    columns = {
        table: [row[1] for row in db.execute(f"PRAGMA table_info({table})")] for table in tables
    }
    with db.transaction():
        for number, (source, count) in enumerate(groups):
            for table, key in tables.items():
                names = columns[table]
                rows = db.execute(
                    f"SELECT {', '.join(names)} FROM {table} WHERE {key} = ?", (source,)
                )
                for row in rows:
                    for copy in range(1, count):
                        value = dict(zip(names, row, strict=True))
                        if table != "registry_decisions" and "id" in value:
                            value["id"] = f"{value['id']}_{copy}"
                        value[key] = f"dec_copy{number}_{copy:04x}"
                        marks = ", ".join("?" for _ in names)
                        db.execute(
                            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})",
                            tuple(value[name] for name in names),
                        )
    [[total]] = db.execute("SELECT COUNT(*) FROM registry_decisions")
    assert total == RECORDS
    return registry


@pytest.fixture(autouse=True)
def _evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.setattr(
        "mira.registry.questions.QuestionService.explain_pr_decisions",
        AsyncMock(
            return_value={"revision_bound": True, "pr": {"head_sha": HEAD, "base_sha": BASE}}
        ),
    )


def _use(monkeypatch: pytest.MonkeyPatch, registry: Any) -> None:
    monkeypatch.setattr(review_decisions, "get_registry", lambda create=False: registry)


def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    return {"tool": tool, "arguments": arguments}


class _Model:
    """A seat behind the real provider: one page list per step, then the answer.

    ``lose_at`` is the request at which its session is lost. ``pages`` limits how
    many pages it reads, and ``greedy`` makes it read full records for ever.
    """

    def __init__(
        self,
        *,
        lose_at: int = 0,
        pages: int | None = None,
        greedy: str = "",
        rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.lose_at, self.pages, self.greedy = lose_at, pages, greedy
        self.rows = rows or []
        self.sizes: list[int] = []
        self.told_to_finish = False
        self.refused = 0
        self.seen: set[str] = set()
        self.next_page = 1
        self.last_page = 1
        self.open: set[str] = set()

    def reply(self, prompt: str) -> str:
        self.seen.update(re.findall(r'"group": "\w+", "id": "([^"]+)"', prompt))
        self.told_to_finish |= "nearly used the text" in prompt
        self.refused += prompt.count("not accepted yet")
        if found := re.findall(r'"pages": (\d+)', prompt):
            self.last_page = int(found[-1])
        if self.greedy and not self.told_to_finish:
            return json.dumps(_call("get_decision_chain", id=self.greedy))
        last = min(self.last_page, self.pages or self.last_page)
        if self.next_page > last:
            return json.dumps(_call("submit_decisions", **review(self.rows)))
        pages = range(self.next_page, min(last, self.next_page + 2) + 1)
        calls = [
            _call("get_context", concepts=[CONCEPT], made_by="person", page=page) for page in pages
        ]
        if self.next_page == 1:
            calls.append(_call("explain_pr_decisions"))
        self.next_page = pages[-1] + 1
        return json.dumps({"calls": calls})

    async def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        body = request["body"]
        if body.get("close"):
            return {"state": "closed"}
        self.sizes.append(len(body["prompt"].encode()))
        key = body.get("conversation_id")
        opened = key not in self.open
        if '"mode": "review"' in body["prompt"] and "tool result for" not in body["prompt"]:
            self.next_page = self.last_page = 1  # a new attempt
        self.open.add(key)
        if len(self.sizes) == self.lose_at:
            # Another process answers, without the earlier turns.
            opened, text = True, "{}"
        else:
            text = self.reply(body["prompt"])
        answer: dict[str, Any] = {"text": text, "actual_model": "example/model"}
        if key:
            answer["conversation"] = {"id": key, "opened": opened}
        return answer


async def _check(transport: Any, *, required: bool = True) -> ReviewResult:
    config = LLMConfig(provider="kory", model="auto", kory_conversations=True)
    engine = MagicMock()
    engine.llm = KoryProvider(config, transport=transport, relay=False)
    result = ReviewResult(summary="s", comments=[_finding()])
    await attach_review_decisions(engine, None, _snapshot(), DIFF, result, required=required)
    return result


def _finding(severity: Severity = Severity.BLOCKER) -> ReviewComment:
    return ReviewComment(
        path="app/policy.py",
        line=40,
        end_line=None,
        severity=severity,
        category="bug",
        title="A bug in the code",
        body="It breaks.",
        confidence=0.9,
    )


@pytest.mark.parametrize("lose_at", [0, 2, 3])
async def test_a_check_on_a_large_registry_reads_every_person_inside_its_budget(
    large: Registry, monkeypatch: pytest.MonkeyPatch, lose_at: int
) -> None:
    _use(monkeypatch, large)
    model = _Model(lose_at=lose_at)
    result = await _check(model)
    assert (result.decision_review.outcome, result.decision_review.reason) == ("checked", "")
    assert len(model.seen) == PEOPLE
    # Counted here from what was sent, not from the budget's own total.
    assert sum(model.sizes) <= 2 * model.sizes[0] + review_decisions.DEFAULT_EXTRA_BYTES
    assert sum(model.sizes) / len(model.sizes) < 135_000


async def test_a_check_that_keeps_reading_is_told_to_finish_and_never_goes_over(
    large: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, large)
    read = _DecisionReads._execute_sync
    monkeypatch.setattr(
        _DecisionReads,
        "_execute_sync",
        lambda self, name, args: (
            "x" * 60_000 if name == "get_decision_chain" else read(self, name, args)
        ),
    )
    model = _Model(greedy="dec_long")
    await _check(model)
    assert model.told_to_finish
    assert sum(model.sizes) <= 2 * model.sizes[0] + review_decisions.DEFAULT_EXTRA_BYTES


async def test_over_budget_ends_unchecked_and_the_limit_is_a_setting(
    large: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, large)
    monkeypatch.setenv(EXTRA_BYTES_ENV, "1000")
    model = _Model(lose_at=2)
    result = await _check(model)
    assert result.decision_review.reason == "over_budget"
    assert sum(model.sizes) <= 2 * model.sizes[0] + 1000
    assert result.decisions_section == UNCHECKED


async def test_a_check_cannot_pass_before_every_person_is_listed(
    large: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, large)
    model = _Model(pages=2)
    result = await _check(model, required=False)
    assert model.refused == review_decisions.MAX_REASKS
    # Its session went on: no later request repeated the first one.
    assert max(model.sizes[1:]) < model.sizes[0] + 1_000
    assert result.decision_review.reason == "records_not_listed"
    assert "## Decisions" not in result.decisions_section


async def test_pages_are_short_grouped_and_say_what_is_left(large: Registry) -> None:
    reads = _DecisionReads(large, _snapshot(), frozen_base=BASE, list_people=True)
    reads.changed_paths = ("app/policy.py",)
    text = await reads.execute("get_context", {"concepts": [CONCEPT]})
    page = json.loads(text)
    assert len(text) < 12_000
    assert len(page["items"]) == 20
    assert {(row["group"], row["who"]["kind"]) for row in page["items"]} == {("linked", "person")}
    assert "body" not in page["items"][0]
    assert page["total"]["linked"] == {"people": LINKED_PEOPLE, "agents": 900}
    assert page["total"]["concepts"]["people"] == CONCEPT_PEOPLE
    assert page["total"]["company"] == {"people": COMPANY_PEOPLE, "agents": 1_000}
    assert page["after_this_page"]["linked"] == {"people": LINKED_PEOPLE - 20, "agents": 900}
    assert page["people_left"] == reads.unlisted() == PEOPLE - 20
    # Agents' records come by page too, and never count as people listed.
    agents = json.loads(
        await reads.execute("get_context", {"concepts": [CONCEPT], "made_by": "agent"})
    )
    assert {row["who"]["kind"] for row in agents["items"]} == {"agent"}
    assert reads.unlisted() == PEOPLE - 20
    order = [
        row["group"]
        for number in range(1, 6)
        for row in json.loads(
            await reads.execute(
                "get_context", {"concepts": [CONCEPT], "made_by": "person", "page": number}
            )
        )["items"]
    ]
    assert order == ["linked"] * 25 + ["concepts"] * 15 + ["company"] * 60
    assert reads.unlisted() == 0


@pytest.mark.parametrize("args", [{"page": 0}, {"page": "2"}, {"page": True}, {"made_by": "x"}])
async def test_a_wrong_page_request_is_refused_and_reads_nothing(
    large: Registry, args: dict[str, Any]
) -> None:
    reads = _DecisionReads(large, _snapshot(), frozen_base=BASE, list_people=True)
    assert "must be" in json.loads(await reads.execute("get_context", args))["error"]
    assert not reads.context_read and not reads.failure


async def _never(request: dict[str, Any]) -> dict[str, Any]:
    if request["body"].get("close"):
        await asyncio.sleep(60)
    await asyncio.sleep(3600)
    return {}


async def _down(_request: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("no seat")


async def _prose(request: dict[str, Any]) -> dict[str, Any]:
    body = request["body"]
    if body.get("close"):
        return {"state": "closed"}
    return {"text": "I am done.", "actual_model": "example/model"}


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("never answers", "timed_out"),
        ("model down", "model_failure"),
        ("prose", "model_failure"),
        ("no registry", "no_registry"),
        ("registry error", "registry_read_failed"),
        ("bad package", "invalid_package"),
        ("printer", "renderer_failed"),
        ("crash", "internal_error"),
    ],
)
@pytest.mark.parametrize("severity", [Severity.BLOCKER, Severity.WARNING])
async def test_every_failure_posts_the_review_in_time_and_keeps_its_findings(
    monkeypatch: pytest.MonkeyPatch, failure: str, reason: str, severity: Severity
) -> None:
    registry = MagicMock()
    registry.context_groups.return_value = {"linked": [], "concepts": [], "company": []}
    transport: Any = _Model()
    monkeypatch.setenv(SECONDS_ENV, "2")
    if failure == "never answers":
        transport = _never
    elif failure == "model down":
        transport = _down
    elif failure == "prose":
        transport = _prose
    elif failure == "no registry":
        registry = None
    elif failure == "registry error":
        registry.context_groups.side_effect = RuntimeError("database unavailable")
    elif failure == "bad package":
        monkeypatch.setattr(review_decisions, "_load_package", MagicMock(side_effect=OSError))
    elif failure == "printer":
        monkeypatch.setattr(review_decisions, "_print", MagicMock(side_effect=OSError))
    else:
        monkeypatch.setattr(
            review_decisions, "_repository_context", AsyncMock(side_effect=ValueError)
        )
    _use(monkeypatch, registry)
    started = time.monotonic()
    config = LLMConfig(provider="kory", model="auto", kory_conversations=True)
    engine = MagicMock()
    engine.llm = KoryProvider(config, transport=transport, relay=False)
    result = ReviewResult(summary="s", comments=[_finding(severity)])
    await attach_review_decisions(engine, None, _snapshot(), DIFF, result)
    assert time.monotonic() - started < 4
    assert (result.decision_review.outcome, result.decision_review.reason) == ("unchecked", reason)
    # The main review, not a withheld one, with its own findings.
    assert not result.required_check_incomplete
    assert [c.title for c in result.comments] == ["A bug in the code"]
    body = _review_body(result, HEAD, "gate")
    assert "Role: gate" in body
    assert UNCHECKED in body
    assert "## Decisions" not in body and "No decision changes" not in body


async def test_a_conflict_already_proved_still_blocks_when_the_check_cannot_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = MagicMock()
    registry.context_groups.return_value = {"linked": [], "concepts": [], "company": []}
    registry.get_visible.return_value = None
    _use(monkeypatch, registry)
    monkeypatch.setattr(review_decisions, "_print", MagicMock(side_effect=OSError))
    result = await _check(_Model(rows=[contradiction()]), required=False)
    assert result.decision_review.outcome == "unchecked"
    assert result.decisions_section.startswith(UNCHECKED)
    [_code, conflict] = result.comments
    assert conflict.decision_required and conflict.severity == Severity.BLOCKER


async def test_a_proved_conflict_still_blocks_when_the_owner_s_answers_come_too_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = MagicMock()
    registry.context_groups.return_value = {"linked": [], "concepts": [], "company": []}
    registry.get_visible.return_value = None
    _use(monkeypatch, registry)
    monkeypatch.setenv(review_decisions.SECONDS_ENV, "2")
    monkeypatch.setattr(review_decisions, "_apply_owner", lambda *_: time.sleep(3))
    result = await _check(_Model(rows=[contradiction()]), required=False)
    assert result.decision_review.outcome == "unchecked"
    [_code, conflict] = result.comments
    assert conflict.decision_required and conflict.severity == Severity.BLOCKER


async def test_a_conflict_named_in_a_refused_answer_still_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its rows name a contradiction, and its own summary says that nothing changes."""
    registry = MagicMock()
    registry.context_groups.return_value = {"linked": [], "concepts": [], "company": []}
    registry.get_visible.return_value = None
    _use(monkeypatch, registry)
    valid = review
    monkeypatch.setitem(
        globals(), "review", lambda rows: {**valid(rows), "decision_changes": False}
    )
    result = await _check(_Model(rows=[contradiction()]), required=False)
    assert result.decision_review.reason == "invalid_submission"
    [conflict] = [c for c in result.comments if c.source_pass == "decisions"]
    assert conflict.decision_required and conflict.severity == Severity.BLOCKER


def test_the_budget_counts_every_send() -> None:
    budget = SendBudget(10)
    budget.charge("a" * 100)
    assert (budget.limit, budget.left) == (210, 110)
    budget.charge("é" * 55)
    assert budget.left == 0
    with pytest.raises(Exception, match="1 bytes to send, 0 left"):
        budget.charge("a")
    assert send_budget.get() is None


async def test_a_lost_session_counts_as_a_resend(
    large: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, large)
    usage = review_usage.ReviewUsage()
    token = review_usage.current.set(usage)
    try:
        await _check(_Model(lose_at=2))
    finally:
        review_usage.current.reset(token)
    assert usage.resends == 1
    assert set(usage.lookup_bytes) == {"get_context", "explain_pr_decisions"}


@pytest.mark.parametrize("switch", ["on", "off"])
async def test_a_protected_conflict_stays_when_the_lookup_of_answers_never_ends(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    monkeypatch.setenv(SECONDS_ENV, "2")
    registry = MagicMock()
    registry.context_groups.return_value = {"linked": [], "concepts": [], "company": []}
    _use(monkeypatch, registry)
    monkeypatch.setattr(review_decisions, "_apply_owner", lambda *_: time.sleep(3))
    # An earlier answer can clear the second one, so it is not certain yet.
    rows = [contradiction(), contradiction(decision_id="reg_other", screening=PROHIBITION)]
    result = await _check(_Model(rows=rows), required=False)
    assert result.decision_review.reason == "timed_out"
    assert [c.decision_id for c in result.comments if c.source_pass == "decisions"] == ["reg_human"]
