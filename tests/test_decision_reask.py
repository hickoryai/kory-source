"""A decision pass whose seat replies with no usable JSON is asked again."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.config import LLMConfig
from mira.llm.kory import KoryProvider
from mira.models import DecisionReviewReceipt, ReviewResult
from mira.registry import review_decisions
from mira.registry.review_decisions import MAX_REASKS, attach_review_decisions
from mira.review_api.snapshot import FrozenSnapshot, PullMeta

HEAD, BASE = "b" * 40, "a" * 40
DIFF = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new line\n"
NARRATION = "The request was cut off. I will read the tool schemas first."
LOOKUPS = json.dumps(
    {
        "calls": [
            {"tool": "explain_pr_decisions", "arguments": {}},
            {"tool": "get_context", "arguments": {"paths": ["app.py"]}},
        ]
    }
)
WRONG_ARGUMENT = json.dumps(
    {"calls": [{"tool": "get_decision_chain", "arguments": {"decision_id": "dec_example"}}]}
)
SUBMISSION = json.dumps(
    {
        "tool": "submit_decisions",
        "arguments": {
            "mode": "review",
            "repo": "acme/demo",
            "base": BASE,
            "head": HEAD,
            "registry": "ok",
            "decision_changes": False,
            "summary": "No decision changes",
            "rows": [],
        },
    }
)


class _Relay:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[dict[str, Any]] = []
        self.closes: list[str] = []

    async def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        body = request["body"]
        if body.get("close"):
            self.closes.append(body["conversation_id"])
            return {"state": "closed"}
        opened = body.get("conversation_id") not in {p.get("conversation_id") for p in self.prompts}
        self.prompts.append(body)
        payload: dict[str, Any] = {"text": self.replies.pop(0), "actual_model": "example/model"}
        if "conversation_id" in body:
            payload["conversation"] = {"id": body["conversation_id"], "opened": opened}
        return payload


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    registry = MagicMock()
    registry.context_groups.return_value = {
        "linked": [{"id": "dec_example", "title": "Rule"}],
        "concepts": [],
        "company": [],
    }
    registry.unresolved.return_value = []
    monkeypatch.setattr(
        "mira.registry.review_decisions.get_registry", lambda create=False: registry
    )
    monkeypatch.setattr("mira.registry.review_decisions.present", lambda _db, payload: payload)
    monkeypatch.setattr(
        "mira.registry.questions.QuestionService.explain_pr_decisions",
        AsyncMock(
            return_value={
                "revision_bound": True,
                "pr": {"head_sha": HEAD, "base_sha": BASE},
                "verdict": "compatible",
            }
        ),
    )


async def _review(
    relay: _Relay, *, conversations: bool = True, required: bool = False
) -> ReviewResult:
    meta = PullMeta(
        owner="acme",
        repo="demo",
        number=12,
        title="Change a line",
        description="The body.",
        state="open",
        head_sha=HEAD,
        head_ref="feature",
        head_repo="acme/demo",
        base_sha=BASE,
        base_ref="main",
        url="https://example.test/pull/12",
        author="dev",
        changed_files=1,
    )
    snapshot = FrozenSnapshot(
        meta=meta, merge_base_sha=BASE, diff_text=DIFF, changed_paths=["app.py"]
    )
    config = LLMConfig(provider="kory", model="auto", kory_conversations=conversations)
    engine = MagicMock()
    engine.llm = KoryProvider(config, transport=relay, relay=False)
    result = ReviewResult(summary="s")
    await attach_review_decisions(engine, None, snapshot, DIFF, result, required=required)
    return result


@pytest.mark.parametrize("conversations", [True, False])
@pytest.mark.parametrize(
    "replies",
    [
        [NARRATION, LOOKUPS, SUBMISSION],
        [LOOKUPS, NARRATION, SUBMISSION],
        [NARRATION, LOOKUPS, NARRATION, SUBMISSION],
        [LOOKUPS, WRONG_ARGUMENT, SUBMISSION],
    ],
    ids=["first step", "after lookups", "both", "invalid lookup"],
)
async def test_an_unusable_reply_is_asked_again(replies: list[str], conversations: bool) -> None:
    relay = _Relay(replies)
    result = await _review(relay, conversations=conversations)
    assert result.decision_review == DecisionReviewReceipt("v1", HEAD, "checked")
    assert not result.required_check_incomplete
    assert len(relay.prompts) == len(replies)


async def test_the_second_ask_is_a_short_turn_on_the_same_session() -> None:
    relay = _Relay([LOOKUPS, NARRATION, SUBMISSION])
    await _review(relay)
    assert len({p["conversation_id"] for p in relay.prompts}) == 1
    assert relay.closes == [relay.prompts[0]["conversation_id"]]
    again = relay.prompts[2]["prompt"]
    assert "## Your previous reply was rejected" in again and "> " + NARRATION in again
    assert "the lookups you still need, or the final answer" in again
    assert "### `submit_decisions`" in again and "## Required output" in again
    assert "+new line" not in again and "dec_example" not in again


async def test_repeated_unusable_replies_leave_decisions_unchecked() -> None:
    relay = _Relay([NARRATION] * (MAX_REASKS + 5))
    result = await _review(relay)
    assert result.decision_review == DecisionReviewReceipt("v1", HEAD, "unchecked", "no_submission")
    assert not result.required_check_incomplete
    assert len(relay.prompts) == 1 + MAX_REASKS
    assert relay.closes == [relay.prompts[0]["conversation_id"]]


async def test_a_second_ask_does_not_replace_the_registry_evidence() -> None:
    result = await _review(_Relay([NARRATION, SUBMISSION]))
    assert result.decision_review is not None
    assert result.decision_review.reason == "missing_registry_evidence"
    assert not result.required_check_incomplete


async def test_tools_and_format_come_before_evidence_that_reads_line_by_line() -> None:
    relay = _Relay([LOOKUPS, SUBMISSION])
    await _review(relay)
    first, second = (p["prompt"] for p in relay.prompts)
    evidence = first.index("## Kory Source messages")
    assert first.index("### `submit_decisions`") < evidence
    assert first.index("## Required output") < evidence < first.rindex("## Required output")
    assert '\n    "+new line",\n' in first
    assert '\n{"group": "linked", "id": "dec_example", ' in second
    assert "Arguments schema:" not in second
    assert "## Required output" in second


@pytest.mark.parametrize("stall_at", [0, 1], ids=["before lookups", "after lookups"])
async def test_a_stalled_turn_is_retried_with_its_evidence(
    stall_at: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(review_decisions, "MODEL_TURN_SECONDS", 0.05)

    class StallingRelay(_Relay):
        async def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
            body = request["body"]
            if not body.get("close") and len(self.prompts) == stall_at:
                self.prompts.append(body)
                await asyncio.Event().wait()
            return await super().__call__(request)

    relay = StallingRelay([LOOKUPS, SUBMISSION])
    with caplog.at_level(logging.INFO, logger=review_decisions.__name__):
        result = await _review(relay)
    assert result.decision_review == DecisionReviewReceipt("v1", HEAD, "checked")
    stalled, retry = relay.prompts[stall_at : stall_at + 2]
    assert stalled["conversation_id"] != retry["conversation_id"]
    assert stalled["conversation_id"] in relay.closes
    assert "+new line" in retry["prompt"]
    assert ("tool result for" in retry["prompt"]) == (stall_at == 1)
    assert sum("decision check read tool=get_context" in m for m in caplog.messages) == 1
    assert any("model_turns=3 model_turn_timeouts=1" in m for m in caplog.messages)


@pytest.mark.parametrize("required", [False, True])
async def test_a_repeated_turn_timeout_leaves_an_unchecked_reason(
    required: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(review_decisions, "MODEL_TURN_SECONDS", 0.01)
    monkeypatch.setattr(review_decisions, "RETRY_DELAY_SECONDS", 0)

    class UnresponsiveRelay(_Relay):
        async def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
            if not request["body"].get("close"):
                self.prompts.append(request["body"])
                await asyncio.Event().wait()
            return await super().__call__(request)

    relay = UnresponsiveRelay([])
    with caplog.at_level(logging.INFO, logger=review_decisions.__name__):
        result = await _review(relay, required=required)
    assert result.decision_review == DecisionReviewReceipt(
        "v1", HEAD, "unchecked", "model_turn_timed_out"
    )
    turns = 2 * (review_decisions.MAX_ATTEMPTS if required else 1)
    assert len(relay.prompts) == turns
    assert relay.closes == [prompt["conversation_id"] for prompt in relay.prompts]
    assert any(f"model_turns={turns} model_turn_timeouts={turns}" in m for m in caplog.messages)


async def test_a_required_pass_can_recover_after_two_turn_timeouts(monkeypatch) -> None:
    monkeypatch.setattr(review_decisions, "MODEL_TURN_SECONDS", 0.05)
    monkeypatch.setattr(review_decisions, "RETRY_DELAY_SECONDS", 0)

    class Relay(_Relay):
        async def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
            if not request["body"].get("close") and len(self.prompts) < 2:
                self.prompts.append(request["body"])
                await asyncio.Event().wait()
            return await super().__call__(request)

    relay = Relay([LOOKUPS, SUBMISSION])
    result = await _review(relay, required=True)
    assert result.decision_review == DecisionReviewReceipt("v1", HEAD, "checked")
    first, second, restarted, submitted = [prompt["conversation_id"] for prompt in relay.prompts]
    assert len({first, second, restarted}) == 3
    assert restarted == submitted
    assert relay.closes == [first, second, restarted]


@pytest.mark.parametrize("stall_at", [0, 1], ids=["new session", "kept session"])
async def test_slow_close_does_not_hold_the_retry(monkeypatch, stall_at: int) -> None:
    monkeypatch.setattr(review_decisions, "MODEL_TURN_SECONDS", 0.05)
    monkeypatch.setattr(review_decisions, "_CLOSE_SECONDS", 0.02)
    unwinding = asyncio.Event()
    release_close = asyncio.Event()
    close_done = asyncio.Event()
    retry_started = asyncio.Event()

    class Relay(_Relay):
        async def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
            body = request["body"]
            if body.get("close"):
                if body["conversation_id"] == self.prompts[stall_at]["conversation_id"]:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        unwinding.set()
                        await release_close.wait()
                    finally:
                        close_done.set()
                return await super().__call__(request)
            if len(self.prompts) == stall_at:
                self.prompts.append(body)
                await asyncio.Event().wait()
            if len(self.prompts) == stall_at + 1:
                retry_started.set()
            return await super().__call__(request)

    relay = Relay([LOOKUPS, SUBMISSION])
    task = asyncio.create_task(_review(relay))
    try:
        async with asyncio.timeout(2):
            await unwinding.wait()
            await retry_started.wait()
            result = await task
            assert not close_done.is_set()
    finally:
        release_close.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(close_done.wait(), 2)
    assert result.decision_review == DecisionReviewReceipt("v1", HEAD, "checked")
    expired = relay.prompts[stall_at]["conversation_id"]
    retried = relay.prompts[stall_at + 1]["conversation_id"]
    assert expired != retried
    assert relay.closes == [retried, expired]


async def test_many_lookup_turns_fit_the_default_text_budget() -> None:
    registry = review_decisions.get_registry(create=False)
    registry.chain.side_effect = lambda decision_id, _access: [
        {"id": decision_id, "body": "evidence " * 900}
    ]
    chains = [
        json.dumps({"calls": [{"tool": "get_decision_chain", "arguments": {"id": f"dec_{index}"}}]})
        for index in range(30)
    ]
    relay = _Relay([LOOKUPS, *chains, SUBMISSION])
    result = await _review(relay)
    assert result.decision_review == DecisionReviewReceipt("v1", HEAD, "checked")
    assert registry.chain.call_count == len(chains)
    assert len(relay.prompts) == len(chains) + 2
    assert len({prompt["conversation_id"] for prompt in relay.prompts}) == 1
