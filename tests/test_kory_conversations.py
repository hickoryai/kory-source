"""Kept relay sessions for agentic transcripts (HAI-12817 client side of HAI-13204)."""

from __future__ import annotations

import json

import pytest

from mira.config import LLMConfig
from mira.llm.kory import KoryProvider, RouterTransportError, attribution_key

_REVIEW = {"comments": [], "summary": "ok"}
_SYSTEM = [{"role": "system", "content": "SYSTEM-RULES"}, {"role": "user", "content": "THE-DIFF"}]


@pytest.fixture(autouse=True)
def _untraced(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    KoryProvider.call_log.clear()


async def _no_sleep(_seconds: float) -> None:
    return None


def _call(tool: str, **arguments) -> str:
    return json.dumps({"tool": tool, "arguments": arguments})


def _batch(*calls: str) -> str:
    return json.dumps({"calls": [json.loads(c) for c in calls]})


class _Relay:
    """A scripted relay: prompts get the next reply (or raise it), closes answer closed."""

    def __init__(self, replies: list) -> None:
        self.replies = list(replies)
        self.prompts: list[dict] = []
        self.closes: list[str] = []
        self.open: set[str] = set()
        self.forget_before: set[int] = set()  # prompt numbers whose session the relay lost

    async def __call__(self, request: dict) -> dict:
        body = request["body"]
        if body.get("close") is True:
            self.closes.append(body["conversation_id"])
            self.open.discard(body["conversation_id"])
            return {"state": "closed", "conversation_id": body["conversation_id"]}
        self.prompts.append(body)
        cid = body.get("conversation_id")
        if len(self.prompts) in self.forget_before:
            self.open.discard(cid)  # idle close, eviction or restart: the id reopens empty
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            self.open.discard(cid)  # a failed prompt closes the session
            raise reply
        payload = {"text": reply, "actual_model": "grok@x/grok-4.7"}
        if cid:
            payload["conversation"] = {"id": cid, "opened": cid not in self.open}
            self.open.add(cid)
        return payload


def _provider(relay: _Relay, conversations: bool = True, **kwargs) -> KoryProvider:
    config = LLMConfig(
        provider="kory",
        model="grok@x/grok-4.7",
        kory_conversations=conversations,
        kory_max_retries=2,
        **kwargs,
    )
    return KoryProvider(config, transport=relay, sleep=_no_sleep, relay=False)


class _Executor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.call_log: list[dict] = []

    async def execute(self, name: str, args: dict) -> str:
        self.calls.append((name, args))
        return f"RESULT-{len(self.calls)}"


async def _loop(provider, messages=None, executor=None) -> str:
    from mira.core.passes import agentic_review_loop

    return await agentic_review_loop(provider, list(messages or _SYSTEM), executor or _Executor())


async def test_later_steps_send_only_new_messages_on_one_kept_session():
    relay = _Relay(
        [
            _batch(_call("grep_repo", pattern="amount"), _call("read_file", path="a.py")),
            _batch(_call("read_file", path="b.py")),
            _call("submit_review", **_REVIEW),
        ]
    )
    provider = _provider(relay)
    assert json.loads(await _loop(provider)) == _REVIEW

    ids = {p["conversation_id"] for p in relay.prompts}
    assert len(relay.prompts) == 3 and len(ids) == 1
    first, second, third = (p["prompt"] for p in relay.prompts)
    assert "SYSTEM-RULES" in first and "THE-DIFF" in first and "### `read_file`" in first
    for later in (second, third):
        # Only the new turn: no system prompt, diff, or tool schemas again.
        assert "SYSTEM-RULES" not in later and "THE-DIFF" not in later
        assert "### `read_file`" not in later and "Arguments schema" not in later
        assert later.startswith("Kory Source's next messages in this review follow")
        assert "## Required output" in later
    assert "### Message 3: assistant" in second and "RESULT-1" in second and "RESULT-2" in second
    assert "RESULT-1" not in third and "RESULT-3" in third and "### Message 6: assistant" in third
    # The submission ends the transcript: its session is closed once.
    assert relay.closes == [next(iter(ids))]
    assert [e.get("conversation") for e in provider.call_log] == ["new", "kept", "kept"]


async def test_conversations_off_sends_no_id_and_no_close():
    relay = _Relay([_batch(_call("read_file", path="a.py")), _call("submit_review", **_REVIEW)])
    provider = _provider(relay, conversations=False)
    assert json.loads(await _loop(provider)) == _REVIEW
    assert all("conversation_id" not in p for p in relay.prompts)
    assert "THE-DIFF" in relay.prompts[1]["prompt"]
    assert relay.closes == []
    assert all("conversation" not in e for e in provider.call_log)


async def test_a_kept_turn_is_never_resent_and_reopens_once_with_the_transcript():
    busy = RouterTransportError("busy", kind="seat_exhausted", body={"state": "seat_exhausted"})
    relay = _Relay(
        [_batch(_call("read_file", path="a.py")), busy, _call("submit_review", **_REVIEW)]
    )
    provider = _provider(relay)
    assert json.loads(await _loop(provider)) == _REVIEW
    first, failed, reopened = relay.prompts
    assert failed["conversation_id"] == first["conversation_id"]
    # The relay closed the failed session; the same id would come back empty.
    assert reopened["conversation_id"] != first["conversation_id"]
    assert "THE-DIFF" in reopened["prompt"] and "RESULT-1" in reopened["prompt"]
    assert first["conversation_id"] in relay.closes
    states = [(e["state"], e.get("conversation"), e["attempts"]) for e in provider.call_log]
    assert states == [("ok", "new", 1), ("seat_exhausted", "kept", 1), ("ok", "new", 1)]


async def test_a_kept_turn_that_times_out_fails_visibly_and_closes():
    timeout = RouterTransportError("timed out", kind="timeout", body={"state": "timeout"})
    relay = _Relay([_batch(_call("read_file", path="a.py")), timeout])
    provider = _provider(relay)
    assert await _loop(provider) == ""  # the engine falls back to one forced review
    assert len(relay.prompts) == 2
    assert relay.closes == [relay.prompts[0]["conversation_id"]]
    assert provider.call_log[-1]["state"] == "timeout"


async def test_an_idle_session_is_not_reused(monkeypatch):
    import mira.llm.kory as kory_module

    clock = {"now": 1000.0}
    monkeypatch.setattr(kory_module, "_monotonic", lambda: clock["now"])
    executor = _Executor()

    async def slow_execute(name: str, args: dict) -> str:
        clock["now"] += 541  # past the 540 s client margin under the relay's 600 s idle close
        return await _Executor.execute(executor, name, args)

    executor.execute = slow_execute  # type: ignore[method-assign]
    relay = _Relay([_batch(_call("read_file", path="a.py")), _call("submit_review", **_REVIEW)])
    provider = _provider(relay)
    assert json.loads(await _loop(provider, executor=executor)) == _REVIEW
    first, second = relay.prompts
    assert first["conversation_id"] != second["conversation_id"]
    assert "THE-DIFF" in second["prompt"]
    assert relay.closes[0] == first["conversation_id"]


@pytest.mark.parametrize("failure", ["lost", "busy"])
async def test_an_idle_pause_does_not_give_back_a_used_reopen(monkeypatch, failure):
    import mira.llm.kory as kory_module

    clock = {"now": 1000.0}
    monkeypatch.setattr(kory_module, "_monotonic", lambda: clock["now"])
    executor = _Executor()

    async def pause_on_the_second_lookup(name: str, args: dict) -> str:
        if len(executor.calls) == 1:
            clock["now"] += 541
        return await _Executor.execute(executor, name, args)

    executor.execute = pause_on_the_second_lookup  # type: ignore[method-assign]
    lookups = [_batch(_call("read_file", path=f"{n}.py")) for n in range(5)]
    busy = RouterTransportError("busy", kind="seat_exhausted", body={"state": "seat_exhausted"})
    relay = _Relay(
        [
            lookups[0],
            lookups[1],  # lost: discarded
            lookups[1],  # the one kept reopen, then the pause
            lookups[2],  # a new kept session
            lookups[3] if failure == "lost" else busy,
            lookups[3],
            _call("submit_review", **_REVIEW),
        ]
    )
    relay.forget_before = {2, 5} if failure == "lost" else {2}
    provider = _provider(relay)
    assert json.loads(await _loop(provider, executor=executor)) == _REVIEW
    ids = [body.get("conversation_id") for body in relay.prompts]
    assert ids[0] == ids[1] and ids[3] == ids[4]
    assert len({ids[0], ids[2], ids[3]}) == 3  # the pause still opens a kept session
    if failure == "lost":
        assert ids[5:] == [None, None]  # no fourth kept session
    else:
        # A busy seat after the pause still reopens once, as it does without a loss.
        assert ids[5] == ids[6] and ids[5] not in {None, *ids[:5]}
    assert "THE-DIFF" in relay.prompts[5]["prompt"]
    assert sorted(relay.closes) == sorted({i for i in ids if i})
    assert provider._conversations == []


async def test_each_transcript_has_its_own_session():
    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            _batch(_call("read_file", path="b.py")),
            _call("submit_review", **_REVIEW),
            _call("submit_review", **_REVIEW),
        ]
    )
    provider = _provider(relay)
    from mira.llm.agentic_tools import AGENTIC_TOOLS
    from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

    tools = [*AGENTIC_TOOLS, SUBMIT_REVIEW_TOOL]
    review = [dict(m) for m in _SYSTEM]
    security = [{"role": "system", "content": "SECURITY"}, {"role": "user", "content": "THE-DIFF"}]
    await provider.complete_agentic(review, tools)
    await provider.complete_agentic(security, tools)
    assert relay.prompts[0]["conversation_id"] != relay.prompts[1]["conversation_id"]
    # A forced review restarting from the same messages is not a continuation.
    restarted = [dict(m) for m in _SYSTEM]
    await provider.complete_agentic(restarted, tools)
    assert relay.prompts[2]["conversation_id"] not in {
        relay.prompts[0]["conversation_id"],
        relay.prompts[1]["conversation_id"],
    }


async def test_the_step_cap_closes_the_session():
    relay = _Relay([_batch(_call("read_file", path=f"{i}.py")) for i in range(6)])
    provider = _provider(relay)
    assert await _loop(provider) == ""
    assert len({p["conversation_id"] for p in relay.prompts}) == 1
    assert relay.closes == [relay.prompts[0]["conversation_id"]]
    assert provider._conversations == []


async def test_a_plan_closes_the_session_and_is_not_a_review():
    relay = _Relay(["I will grep for amount, then read a.py, then submit."])
    provider = _provider(relay)
    assert await _loop(provider) == ""
    assert relay.closes == [relay.prompts[0]["conversation_id"]]
    assert [e["state"] for e in provider.call_log] == ["ok", "bad_response"]


async def test_close_conversations_ends_only_that_unit():
    relay = _Relay([_batch(_call("read_file", path="a.py"))] * 2)
    provider = _provider(relay)
    from mira.llm.agentic_tools import AGENTIC_TOOLS

    ids = {}
    for unit in ("review|u1", "review|u2"):
        token = attribution_key.set(unit)
        try:
            await provider.complete_agentic([dict(m) for m in _SYSTEM], list(AGENTIC_TOOLS))
        finally:
            attribution_key.reset(token)
        ids[unit] = relay.prompts[-1]["conversation_id"]
    await provider.close_conversations("review|u1")
    assert relay.closes == [ids["review|u1"]]
    await provider.close_conversations()
    assert relay.closes == [ids["review|u1"], ids["review|u2"]]


async def test_close_skips_the_harness_wrappers_and_survives_errors():
    relay = _Relay([_batch(_call("read_file", path="a.py"))])
    provider = _provider(relay)
    metered: list[dict] = []
    inner = provider._transport

    async def meter(request):
        metered.append(request["body"])
        return await inner(request)

    provider._transport = meter  # what SeatMeter.guard does
    from mira.llm.agentic_tools import AGENTIC_TOOLS

    await provider.complete_agentic([dict(m) for m in _SYSTEM], list(AGENTIC_TOOLS))

    async def broken(_request):
        raise RouterTransportError("relay gone", kind="workstation_outage")

    provider._base_transport = broken
    await provider.close_conversations()  # logged, not raised
    assert len(metered) == 1 and "close" not in metered[0]
    assert provider._conversations == []


async def test_probe_answers_whether_the_relay_keeps_sessions():
    provider = _provider(_Relay([]))
    assert await provider.probe_conversations() is True

    async def old_relay(request):
        raise RouterTransportError("prompt is required", kind="router_failed")

    old = KoryProvider(
        LLMConfig(provider="kory", model="grok@x/grok-4.7"), transport=old_relay, relay=False
    )
    with pytest.raises(RouterTransportError):
        await old.probe_conversations()

    async def ignores_close(request):
        return {"text": "hello", "actual_model": "grok@x/grok-4.7"}

    lenient = KoryProvider(
        LLMConfig(provider="kory", model="grok@x/grok-4.7"),
        transport=ignores_close,
        relay=False,
    )
    assert await lenient.probe_conversations() is False


async def test_a_kept_turn_from_another_model_is_refused_not_reopened():
    relay = _Relay([_batch(_call("read_file", path="a.py"))])

    async def transport(request):
        if request["body"].get("close") or not relay.prompts:
            return await relay(request)
        relay.prompts.append(request["body"])
        return {"text": _call("submit_review", **_REVIEW), "actual_model": "claude@y/fable"}

    provider = _provider(relay)
    provider._transport = provider._base_transport = transport
    assert await _loop(provider) == ""
    assert provider.call_log[-1]["state"] == "model_mismatch"
    assert len(relay.prompts) == 2  # no reopen after a substitution
    assert relay.closes == [relay.prompts[0]["conversation_id"]]


async def test_a_kept_turn_on_a_reopened_session_is_discarded_and_resent_whole():
    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            _call("submit_review", **_REVIEW),  # answered without the transcript: discarded
            _call("submit_review", comments=[], summary="whole"),
        ]
    )
    relay.forget_before = {2}
    provider = _provider(relay)
    assert json.loads(await _loop(provider)) == {"comments": [], "summary": "whole"}
    first, lost, resent = relay.prompts
    assert lost["conversation_id"] == first["conversation_id"]
    assert "THE-DIFF" not in lost["prompt"]
    assert resent["conversation_id"] != first["conversation_id"]
    assert "THE-DIFF" in resent["prompt"] and "RESULT-1" in resent["prompt"]
    assert relay.closes == [first["conversation_id"], resent["conversation_id"]]
    entries = [(e["state"], e.get("conversation"), e.get("session")) for e in provider.call_log]
    assert entries == [
        ("ok", "new", None),
        ("lost_context", "kept", "reopened_lost"),
        ("ok", "new", None),
    ]


async def test_after_a_second_loss_every_later_step_sends_the_whole_transcript_unkept():
    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            _batch(_call("read_file", path="b.py")),  # lost: discarded
            _batch(_call("read_file", path="b.py")),  # the one kept reopen
            _batch(_call("read_file", path="c.py")),  # lost again: discarded
            _batch(_call("read_file", path="c.py")),
            _batch(_call("read_file", path="d.py")),
            _call("submit_review", **_REVIEW),
        ]
    )
    relay.forget_before = {2, 4}
    provider = _provider(relay)
    executor = _Executor()
    assert json.loads(await _loop(provider, executor=executor)) == _REVIEW
    assert len(executor.calls) == 4  # the discarded replies' lookups never ran
    first, _lost, reopened, _lost_again, *unkept = relay.prompts
    assert len(unkept) == 3 and all("conversation_id" not in p for p in unkept)
    for count, body in enumerate(unkept, 2):
        assert "SYSTEM-RULES" in body["prompt"] and "THE-DIFF" in body["prompt"]
        assert all(f"RESULT-{n}" in body["prompt"] for n in range(1, count + 1))
    # Two kept sessions in total, each closed once.
    assert relay.closes == [first["conversation_id"], reopened["conversation_id"]]
    assert [(e.get("conversation"), e.get("session")) for e in provider.call_log] == [
        ("new", None),
        ("kept", "reopened_lost"),
        ("new", None),
        ("kept", "reopened_lost"),
        *[(None, "unkept_after_loss")] * 3,
    ]
    assert provider._conversations == []


@pytest.mark.parametrize(
    ("limit", "finishes"),
    [
        pytest.param(250_000, True, id="replay-fits-once"),
        pytest.param(140_000, False, id="replay-never-fits"),
    ],
)
async def test_one_loss_resends_a_large_transcript_only_once(limit, finishes):
    """The whole transcript fits at the loss but not after the next answers."""

    class _LargeAnswers(_Executor):
        async def execute(self, name: str, args: dict) -> str:
            return await super().execute(name, args) + "x" * 100_000

    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            _batch(_call("read_file", path="b.py")),  # lost: discarded
            _batch(_call("read_file", path="b.py")),
            _batch(_call("read_file", path="c.py")),
            _call("submit_review", **_REVIEW),
        ]
    )
    relay.forget_before = {2}
    refused = []

    async def limited(request):
        size = len(request["body"].get("prompt", ""))
        if size > limit:
            refused.append(size)
            raise RouterTransportError(
                "too large", kind="prompt_too_large", body={"state": "prompt_too_large"}
            )
        return await relay(request)

    provider = _provider(relay)
    provider._transport = provider._base_transport = limited
    messages = [*_SYSTEM, {"role": "user", "content": "y" * 60_000}]
    reply = await _loop(provider, messages, _LargeAnswers())
    assert provider._conversations == []
    if finishes:
        assert json.loads(reply) == _REVIEW and refused == []
        # Together the answers are larger than one request may be.
        assert sum(len(p["prompt"]) for p in relay.prompts[2:]) > limit
    else:
        assert reply == "" and len(refused) == 1  # refused once, no other reopen
        assert provider.call_log[-1]["state"] == "prompt_too_large"
        assert len(relay.prompts) == 2


async def test_a_loss_after_a_busy_reopen_also_finishes_unkept():
    busy = RouterTransportError("busy", kind="seat_exhausted", body={"state": "seat_exhausted"})
    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            busy,
            _batch(_call("read_file", path="b.py")),  # the one kept reopen
            _call("submit_review", **_REVIEW),  # lost: discarded
            _call("submit_review", comments=[], summary="whole"),
        ]
    )
    relay.forget_before = {4}
    provider = _provider(relay)
    assert json.loads(await _loop(provider))["summary"] == "whole"
    assert "conversation_id" not in relay.prompts[4]
    assert provider._conversations == []


async def test_a_second_busy_failure_still_raises():
    busy = RouterTransportError("busy", kind="seat_exhausted", body={"state": "seat_exhausted"})
    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            busy,
            _batch(_call("read_file", path="b.py")),
            busy,
        ]
    )
    provider = _provider(relay)
    assert await _loop(provider) == ""
    assert len(relay.prompts) == 4
    assert provider._conversations == []


async def test_an_unkept_step_has_bounded_retries():
    busy = RouterTransportError("busy", kind="seat_exhausted", body={"state": "seat_exhausted"})
    relay = _Relay(
        [
            *[_batch(_call("read_file", path="a.py"))] * 3,
            _call("submit_review", **_REVIEW),  # the reopened session is lost too
            *[busy] * 3,
        ]
    )
    relay.forget_before = {2, 4}
    provider = _provider(relay)  # kory_max_retries=2
    assert await _loop(provider) == ""
    assert len(relay.prompts) == 7
    last = provider.call_log[-1]
    assert (last["state"], last["attempts"]) == ("seat_exhausted", 3)
    assert last["session"] == "unkept_after_loss"
    assert provider._conversations == []


@pytest.mark.parametrize("later_step", [False, True])
async def test_a_failed_unkept_step_forgets_the_transcript(later_step):
    from mira.exceptions import LLMError
    from mira.llm.agentic_tools import AGENTIC_TOOLS

    timeout = RouterTransportError("timed out", kind="timeout", body={"state": "timeout"})
    lookup = _batch(_call("read_file", path="a.py"))
    relay = _Relay([*[lookup] * (5 if later_step else 4), timeout])
    relay.forget_before = {2, 4}
    provider = _provider(relay)
    messages = [dict(m) for m in _SYSTEM]
    for _ in range(3 if later_step else 2):
        await provider.complete_agentic(messages, list(AGENTIC_TOOLS))
        messages.append({"role": "user", "content": "RESULT"})
    # Called directly: no loop closes the transcript afterwards.
    with pytest.raises(LLMError):
        await provider.complete_agentic(messages, list(AGENTIC_TOOLS))
    assert provider._conversations == []
    assert relay.closes == [relay.prompts[n]["conversation_id"] for n in (0, 2)]


async def test_an_unkept_decision_pass_still_asks_again_after_a_rejected_reply():
    from mira.llm.agentic_tools import AGENTIC_TOOLS

    submit = {
        "type": "function",
        "function": {"name": "submit_decisions", "parameters": {"type": "object"}},
    }
    relay = _Relay(
        [
            _batch(_call("read_file", path="a.py")),
            _call("submit_decisions"),  # lost: discarded
            _batch(_call("read_file", path="b.py")),  # the one kept reopen
            _call("submit_decisions"),  # lost again: discarded
            "I will look at the decisions next.",
            _call("submit_decisions"),
        ]
    )
    relay.forget_before = {2, 4}
    provider = _provider(relay)
    messages = [dict(m) for m in _SYSTEM]
    tools = [*AGENTIC_TOOLS, submit]
    for result in ("RESULT-1", "RESULT-2"):
        step = await provider.complete_agentic(messages, tools)
        messages += [
            {"role": "assistant", "content": "", "tool_calls": step["tool_calls"]},
            {"role": "tool", "tool_call_id": step["tool_calls"][0]["id"], "content": result},
        ]
    step = await provider.complete_agentic(messages, tools)
    assert step["tool_calls"] == [] and "was rejected" in step["rejected"]
    messages.append({"role": "user", "content": step["rejected"]})
    step = await provider.complete_agentic(messages, tools)
    assert [c["function"]["name"] for c in step["tool_calls"]] == ["submit_decisions"]
    again = relay.prompts[5]
    assert "conversation_id" not in again
    assert "THE-DIFF" in again["prompt"] and "RESULT-1" in again["prompt"]
    assert "RESULT-2" in again["prompt"]
    assert "was rejected" in again["prompt"]
    # The check can refuse this answer, so the check itself ends the session.
    assert len(provider._conversations) == 1
    await provider.end_agentic(messages)
    assert provider._conversations == []


async def test_an_unkept_step_from_another_model_is_refused():
    relay = _Relay(
        [*[_batch(_call("read_file", path="a.py"))] * 3, _call("submit_review", **_REVIEW)]
    )
    relay.forget_before = {2, 4}

    async def transport(request):
        if request["body"].get("close") or len(relay.prompts) < 4:
            return await relay(request)
        relay.prompts.append(request["body"])
        return {"text": _call("submit_review", **_REVIEW), "actual_model": "claude@y/fable"}

    config = LLMConfig(provider="kory", model="grok@x/grok-4.7", kory_conversations=True)
    provider = KoryProvider(
        config, transport=transport, sleep=_no_sleep, relay=False, allow_model_fallback=True
    )
    assert await _loop(provider) == ""
    # A transcript that began on the pinned model never asks for a substitute.
    assert "allow_model_fallback" not in relay.prompts[4]
    assert provider.call_log[-1]["state"] == "model_mismatch"
    assert len(relay.prompts) == 5


async def test_a_new_session_that_claims_to_be_kept_fails():
    relay = _Relay([_call("submit_review", **_REVIEW)])

    async def claims_kept(request):
        payload = await relay(request)
        if "conversation" in payload:
            payload["conversation"]["opened"] = False
        return payload

    provider = _provider(relay)
    provider._transport = provider._base_transport = claims_kept
    assert await _loop(provider) == ""
    assert [e["state"] for e in provider.call_log] == ["lost_context"]
    assert len(relay.prompts) == 1
    assert provider._conversations == []


@pytest.mark.parametrize(
    "conversation",
    [None, {"opened": False}, {"id": "someone-else", "opened": False}, {"id": "", "opened": None}],
)
async def test_a_kept_reply_without_its_conversation_is_not_trusted(conversation):
    relay = _Relay([_batch(_call("read_file", path="a.py")), _call("submit_review", **_REVIEW)])
    provider = _provider(relay)
    original = relay.__call__

    async def transport(request):
        payload = await original(request)
        if len(relay.prompts) == 2 and not request["body"].get("close"):
            if conversation is None:
                payload.pop("conversation", None)
            else:
                payload["conversation"] = dict(conversation)
        return payload

    provider._transport = transport
    relay.replies.append(_call("submit_review", **_REVIEW))
    assert json.loads(await _loop(provider)) == _REVIEW
    assert [e["state"] for e in provider.call_log] == ["ok", "lost_context", "ok"]
    assert "THE-DIFF" in relay.prompts[2]["prompt"]


async def test_check_conversation_needs_opened_then_kept():
    relay = _Relay(['{"preflight": "ok"}', '{"preflight": "ok"}'])
    provider = _provider(relay)
    assert await provider.check_conversation("ping") == ['{"preflight": "ok"}'] * 2
    assert relay.prompts[0]["conversation_id"] == relay.prompts[1]["conversation_id"]
    assert relay.closes == [relay.prompts[0]["conversation_id"]]

    forgetful = _Relay(['{"preflight": "ok"}', '{"preflight": "ok"}'])
    forgetful.forget_before = {2}
    provider = _provider(forgetful)
    with pytest.raises(Exception) as raised:
        await provider.check_conversation("ping")
    assert getattr(raised.value, "code", "") == "kory_lost_context"
    assert forgetful.closes == [forgetful.prompts[0]["conversation_id"]]
