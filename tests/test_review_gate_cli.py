"""``mira review-gate`` (HAI-15191): one server-run review, one exit code.

The server is an ``httpx.MockTransport``. Exit 1 needs a real Blocker
finding; contradicted decisions are notes and exit 0; anything that is not a
verdict exits 2.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from mira.cli import main
from mira.review_api import gate_client

SERVER = "https://kory-source.example.com"
REPO = "acme/widgets"
BASE = "b" * 40
HEAD = "a" * 40
DIFF = "diff --git a/x.py b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
BLOCKER = {
    "id": "f1",
    "path": "x.py",
    "line": 1,
    "severity": "blocker",
    "title": "Division by zero",
}
HIT = {
    "relation": "narrows",
    "approved_id": "reg_aaaaaaaaaaaa",
    "existing_clause": "handlers stay sync",
    "new_clause": "divide before returning",
    "path": "x.py",
    "line": 1,
}


def _job(state: str = "succeeded", **extra: Any) -> dict[str, Any]:
    return {
        "id": "rev_1",
        "state": state,
        "base_sha": BASE,
        "findings": [] if state == "succeeded" else None,
        "decision_check": {"status": "ran", "hits": []} if state == "succeeded" else None,
        "error": None,
        "report_url": f"{SERVER}/api/reviews/rev_1/report",
        **extra,
    }


class FakeServer:
    def __init__(self, submit: httpx.Response, polls: list[dict[str, Any]] | None = None) -> None:
        self.submit = submit
        self.polls = list(polls or [])
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.headers.append(request.headers.get("authorization", ""))
        if request.method == "POST":
            self.bodies.append(json.loads(request.content))
            return self.submit
        return httpx.Response(200, json=self.polls.pop(0))


@pytest.fixture
def serve(monkeypatch):
    def install(fake: FakeServer) -> FakeServer:
        real = httpx.Client
        monkeypatch.setattr(
            gate_client.httpx,
            "Client",
            lambda **kw: real(transport=httpx.MockTransport(fake.handler)),
        )
        monkeypatch.setattr(gate_client.time, "sleep", lambda _s: None)
        return fake

    return install


def _run(*extra: str, token: str = "kst_test") -> Any:
    args = [
        "review-gate",
        "--server",
        SERVER,
        "--repo",
        REPO,
        "--base-sha",
        BASE,
        "--head-sha",
        HEAD,
        "--diff-stdin",
        *extra,
    ]
    return CliRunner().invoke(main, args, input=DIFF, env={"KORY_SOURCE_REVIEW_TOKEN": token})


def test_blocker_exits_1_and_prints_the_contradiction_note(serve):
    done = _job(findings=[BLOCKER], decision_check={"status": "ran", "hits": [HIT]})
    fake = serve(FakeServer(httpx.Response(202, json=_job("queued")), [_job("running"), done]))
    result = _run()
    assert result.exit_code == 1, result.output
    assert "BLOCK" in result.output
    assert "[blocker] x.py:1 Division by zero" in result.output
    assert "reg_aaaaaaaaaaaa" in result.output and "never block" in result.output
    assert f"Report: {SERVER}/api/reviews/rev_1/report" in result.output
    [body] = fake.bodies
    assert body == {
        "repo": REPO,
        "base_sha": BASE,
        "head_sha": HEAD,
        "diff": DIFF,
        "role": "gate",
        "execution_mode": "server",
    }
    assert set(fake.headers) == {"Bearer kst_test"}


def test_contradiction_only_exits_0(serve):
    warning = {**BLOCKER, "severity": "warning"}
    done = _job(findings=[warning], decision_check={"status": "ran", "hits": [HIT]})
    serve(FakeServer(httpx.Response(202, json=_job("queued")), [done]))
    result = _run()
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output and "reg_aaaaaaaaaaaa" in result.output


def test_decision_check_not_run_is_a_note_not_a_failure(serve):
    done = _job(decision_check={"status": "not_run", "hits": []})
    serve(FakeServer(httpx.Response(202, json=_job("queued")), [done]))
    result = _run()
    assert result.exit_code == 0
    assert "did not run. This is not a pass." in result.output


def test_http_error_exits_2(serve):
    error = {"error": {"code": "server_execution_unavailable", "message": "off"}}
    serve(FakeServer(httpx.Response(503, json=error)))
    result = _run()
    assert result.exit_code == 2
    assert "ERROR" in result.output and "server_execution_unavailable" in result.output


def test_unreachable_server_exits_2(monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    real = httpx.Client
    monkeypatch.setattr(
        gate_client.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(refuse))
    )
    assert _run().exit_code == 2


@pytest.mark.parametrize("state", ["failed", "interrupted"])
def test_failed_or_interrupted_job_exits_2(serve, state):
    done = _job(state, error={"code": "seat_exhausted", "message": "busy"})
    serve(FakeServer(httpx.Response(202, json=_job("queued")), [done]))
    result = _run()
    assert result.exit_code == 2
    assert "seat_exhausted" in result.output


def test_deduplicated_job_on_another_base_exits_2(serve):
    other = _job("running", base_sha="c" * 40, deduplicated=True)
    serve(FakeServer(httpx.Response(202, json=other)))
    result = _run()
    assert result.exit_code == 2
    assert "c" * 40 in result.output


def test_deduplicated_job_on_the_same_base_is_followed(serve):
    same = _job("running", deduplicated=True)
    serve(FakeServer(httpx.Response(202, json=same), [_job(findings=[BLOCKER])]))
    assert _run().exit_code == 1


def test_deduplicated_job_with_another_role_exits_2(serve):
    other = _job("running", role="opinion", deduplicated=True)
    serve(FakeServer(httpx.Response(202, json=other)))
    result = _run()
    assert result.exit_code == 2
    assert "role opinion" in result.output


@pytest.mark.parametrize(
    "submit",
    [
        httpx.Response(202, text="<html>proxy</html>"),
        httpx.Response(202, json=["not", "a", "job"]),
        httpx.Response(202, json={"state": "queued"}),
    ],
)
def test_a_response_that_is_not_a_job_exits_2(serve, submit):
    serve(FakeServer(submit))
    assert _run().exit_code == 2


def test_a_poll_that_is_not_a_job_exits_2(serve, monkeypatch):
    fake = serve(FakeServer(httpx.Response(202, json=_job("queued"))))
    fake.handler = lambda request: (  # type: ignore[method-assign]
        fake.submit if request.method == "POST" else httpx.Response(200, text="<html>")
    )
    assert _run().exit_code == 2


def test_an_unexpected_error_exits_2_not_1(monkeypatch):
    def boom(_request: Any) -> dict[str, Any]:
        raise KeyError("id")

    monkeypatch.setattr(gate_client, "run_gate", boom)
    result = _run()
    assert result.exit_code == 2
    assert "unexpected error" in result.output


def test_timeout_exits_2():
    fake = FakeServer(httpx.Response(202, json=_job("queued")), [_job("running")] * 10)
    ticks = iter(range(0, 1000, 10))
    request = gate_client.GateRequest(
        server=SERVER, token="t", repo=REPO, base_sha=BASE, head_sha=HEAD, diff=DIFF, timeout=25
    )
    with (
        httpx.Client(transport=httpx.MockTransport(fake.handler)) as client,
        pytest.raises(gate_client.GateError, match="did not finish within 25 seconds"),
    ):
        gate_client.run_gate(
            request, client=client, sleep=lambda _s: None, clock=lambda: next(ticks)
        )


@pytest.mark.parametrize(
    "args,token",
    [
        (["--base-sha", "nothex"], "t"),
        ([], ""),
    ],
)
def test_bad_input_exits_2_without_a_request(serve, args, token):
    fake = serve(FakeServer(httpx.Response(202, json=_job())))
    result = CliRunner().invoke(
        main,
        [
            "review-gate",
            "--server",
            SERVER,
            "--repo",
            REPO,
            "--base-sha",
            BASE,
            "--head-sha",
            HEAD,
            "--diff-stdin",
            *args,
        ],
        input=DIFF,
        env={"KORY_SOURCE_REVIEW_TOKEN": token},
    )
    assert result.exit_code == 2
    assert fake.bodies == []


def test_missing_diff_stdin_exits_2(serve):
    fake = serve(FakeServer(httpx.Response(202, json=_job())))
    result = CliRunner().invoke(
        main,
        ["review-gate", "--server", SERVER, "--repo", REPO, "--base-sha", BASE,
         "--head-sha", HEAD],
        env={"KORY_SOURCE_REVIEW_TOKEN": "t"},
    )  # fmt: skip
    assert result.exit_code == 2
    assert fake.bodies == []


def test_json_output(serve):
    done = _job(findings=[BLOCKER], decision_check={"status": "ran", "hits": [HIT]})
    serve(FakeServer(httpx.Response(202, json=_job("queued")), [done]))
    result = _run("--json")
    assert result.exit_code == 1
    out = json.loads(result.output)
    assert (out["verdict"], out["exit_code"], out["error"]) == ("block", 1, None)
    assert out["job"]["decision_check"]["hits"] == [HIT]


def test_json_output_on_error(serve):
    serve(FakeServer(httpx.Response(403, json={"error": {"code": "token_required"}})))
    result = _run("--json")
    assert result.exit_code == 2
    out = json.loads(result.output)
    assert out["verdict"] == "error" and "token_required" in out["error"]
    assert out["job"] is None
