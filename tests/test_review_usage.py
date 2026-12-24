"""What a review sent and got: counted once, sent to Datadog, and written to the log."""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator

import pytest

from mira.auto_review import queue_metrics
from mira.auto_review.local_seat import reply_usage
from mira.auto_review.runner import seat_transport
from mira.auto_review.store import AutoReviewStore
from mira.dashboard.db import AppDatabase
from mira.tracing import review_usage, statsd
from mira.tracing.review_usage import HIGH_INPUT_TOKENS, METRICS, ReviewUsage
from tests.test_auto_review import (
    _backoff_over,
    _Engine,
    _execute,
    _FlakyProvider,
    _gate_running,
    _store,
    db,  # noqa: F401  (fixture)
)

REPORTED = {"input_tokens": 1200, "cached_tokens": 900, "output_tokens": 50}


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[socket.socket]:
    """A Datadog Agent's UDP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        server.settimeout(2)
        monkeypatch.setattr("mira.tracing.datadog.requested", lambda: True)
        monkeypatch.setenv("DD_DOGSTATSD_URL", f"udp://127.0.0.1:{server.getsockname()[1]}")
        monkeypatch.setenv("DD_ENV", "example")
        yield server


def _received(server: socket.socket) -> list[str]:
    lines: list[str] = []
    while True:
        try:
            lines += server.recv(65_535).decode().splitlines()
        except TimeoutError:
            return lines
        server.settimeout(0.2)


def _lines(text: str) -> list[dict]:
    found = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    return [line for line in found if line.get("event") == "review_usage"]


def _used(**extra) -> ReviewUsage:
    usage = ReviewUsage(input_tokens=1200, output_tokens=50, model_calls=2, sent_bytes=4000)
    usage.lookup("get_context", 700)
    for name, value in extra.items():
        setattr(usage, name, value)
    return usage


def test_an_ended_review_sends_every_metric_with_fixed_tags(agent: socket.socket) -> None:
    usage = _used(input_tokens=1_234_567, decisions="checked")
    usage.lookup("a tool name a model wrote", 5)
    line = review_usage.publish(usage, role="gate", outcome="posted")
    received = _received(agent)
    assert {text.split(":")[0] for text in received} == METRICS
    for text in received:
        tags = dict(tag.split(":", 1) for tag in text.split("|#")[1].split(","))
        assert set(tags) <= {
            "env", "service", "version", "role", "outcome", "decisions", "tokens", "tool",
        }  # fmt: skip
        assert (tags["env"], tags["role"], tags["outcome"]) == ("example", "gate", "posted")
        assert (tags["decisions"], tags["tokens"]) == ("checked", "reported")
        assert tags.get("tool", "other") in {"get_context", "other"}
    assert any(text.startswith("kory_source.review.count:1|c") for text in received)
    assert any(text.startswith("kory_source.review.input_tokens:1234567|d") for text in received)
    assert line["lookup_bytes"] == {"get_context": 700, "other": 5}


def test_a_review_at_the_limit_is_not_high(agent: socket.socket) -> None:
    review_usage.publish(_used(input_tokens=HIGH_INPUT_TOKENS), role="gate", outcome="posted")
    assert not any("high_input" in text for text in _received(agent))


def test_nothing_is_sent_when_datadog_is_off_or_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mira.tracing.datadog.requested", lambda: False)
    monkeypatch.setattr(statsd.socket, "socket", lambda *_a, **_k: pytest.fail("sent"))
    review_usage.publish(_used(), role="gate", outcome="posted")
    monkeypatch.setattr("mira.tracing.datadog.requested", lambda: True)

    def refused(*_args, **_kwargs):
        raise OSError("no route")

    monkeypatch.setattr(statsd.socket, "socket", refused)
    review_usage.publish(_used(), role="gate", outcome="posted")


@pytest.mark.parametrize(
    "usage", [None, {}, {"input_tokens": 5}, {"input_tokens": "5", "output_tokens": 1}]
)
def test_a_call_without_real_numbers_marks_the_review_estimated(usage: object) -> None:
    used = ReviewUsage()
    used.answered("p" * 400, "t" * 40, REPORTED)
    assert (used.input_tokens, used.cached_tokens, used.tokens) == (1200, 900, "reported")
    used.answered("p" * 400, "t" * 40, usage)
    assert (used.input_tokens, used.output_tokens, used.tokens) == (1300, 60, "estimated")


async def test_every_attempt_is_counted_and_published_once(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first attempt cannot finish a required rule. The second posts."""
    attempts: list[int] = []

    class _Calls(_Engine):
        async def review_snapshot(self, pr_info, diff_text, **kwargs):
            result = await super().review_snapshot(pr_info, diff_text, **kwargs)
            attempts.append(1)
            usage = review_usage.current.get()
            usage.sent("p" * 400)
            usage.answered("p" * 400, "t", REPORTED)
            result.required_check_incomplete = len(attempts) == 1
            return result

    monkeypatch.setattr("tests.test_auto_review._Engine", _Calls)
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = _store(db)
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, _FlakyProvider([]))
    assert store.get(job.id).state == "queued"
    assert _lines(capsys.readouterr().out) == []

    _backoff_over(store, job.id)
    again = store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60, keep_gate=True)
    await _execute(store, again, monkeypatch, _FlakyProvider([]))
    assert store.get(job.id).state == "posted"
    [line] = _lines(capsys.readouterr().out)
    assert (line["role"], line["outcome"], line["model_calls"]) == ("gate", "posted", 2)
    assert (line["input_tokens"], line["cached_tokens"], line["sent_bytes"]) == (2400, 1800, 800)
    assert line["tokens"] == "reported"
    # No name, number or text of the pull request is in the line.
    assert set(line) == {
        "event", "role", "outcome", "decisions", "tokens", "input_tokens", "cached_tokens",
        "output_tokens", "model_calls", "sent_bytes", "resends", "lookup_bytes",
    }  # fmt: skip
    store.publish_usage(job.id, role="gate", outcome="posted")
    assert _lines(capsys.readouterr().out) == []


def test_a_review_that_failed_to_publish_never_raises(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(db)
    store.add_usage("ar_example", _used())

    def fail(*_args, **_kwargs):
        raise RuntimeError("stdout is closed")

    monkeypatch.setattr(queue_metrics, "review_usage", fail)
    store.publish_usage("ar_example", role="gate", outcome="posted")


@pytest.mark.parametrize("reported", [True, False])
async def test_the_seat_transport_counts_what_the_worker_reports(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    reported: bool,
) -> None:
    store: AutoReviewStore = _store(db)
    job = _gate_running(store)
    create = store.create_work

    def answered(*args, **kwargs):
        work_id = create(*args, **kwargs)
        assert store.claim_work("worker-a").id == work_id
        assert store.answer_work(
            work_id,
            text="t" * 40,
            actual_model="example/model",
            usage=REPORTED if reported else None,
            worker="worker-a",
        )
        return work_id

    monkeypatch.setattr(store, "create_work", answered)
    usage = ReviewUsage()
    token = review_usage.current.set(usage)
    try:
        send = seat_transport(store, job.id)
        payload = await send({"body": {"prompt": "p" * 400, "model": "auto"}, "timeout": 30})
    finally:
        review_usage.current.reset(token)
    assert payload["text"] == "t" * 40
    assert (usage.model_calls, usage.sent_bytes) == (1, 400)
    expected = (1200, 900, 50, "reported") if reported else (100, 0, 10, "estimated")
    assert (
        usage.input_tokens, usage.cached_tokens, usage.output_tokens, usage.tokens,
    ) == expected  # fmt: skip


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            {"usage": {"inputTokens": 100, "outputTokens": 7, "cachedReadTokens": 80,
                       "cachedWriteTokens": 20}},
            {"input_tokens": 120, "cached_tokens": 80, "output_tokens": 7},
        ),
        (
            {"_meta": {"usage": {"inputTokens": 100, "outputTokens": 7}}},
            {"input_tokens": 100, "output_tokens": 7},
        ),
        ({"usage": {"inputTokens": 100}}, {}),
        ({"stopReason": "end_turn"}, {}),
        (None, {}),
    ],
)  # fmt: skip
def test_the_router_reply_gives_real_token_counts(reply: object, expected: dict) -> None:
    assert reply_usage(reply) == expected
