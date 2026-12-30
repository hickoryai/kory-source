"""With the decision checks on, which is the default.

The plan and ticket check of the shared hooks, for every client's payloads.

The Claude Code and Codex check results follow payloads captured from the real
programs. The Grok, agy and kory CLI ones follow the shapes in test_shared_tooling.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from tests.test_shared_tooling import (  # noqa: F401
    HOOK,
    SAVED_REPLY,
    Checked,
    installed,
    installer,
    repo,
)

JOB = "txt_" + "a" * 32
NEWER = "txt_" + "c" * 32
ANSWERED = {"work_id": "wrk_0_0", "text": "{}"}
PLAN = "# Two reports\n\n1. Add the weekly report.\n2. Add the monthly report."
TITLE, BODY = "Add the weekly report", "Send it on Monday.\n\nUse `$TOTAL` as is."
TICKET = f"{TITLE}\n\n{BODY}"
READS = ("claude", "codex", "grok", "agy")
CLIENTS = (*READS, "kory")
TICKETS = "http://127.0.0.1:${PORT}/api/agent/tickets"
EPIC = "http://127.0.0.1:${PORT}/api/agent/ticket"
FILER = ".claude/skills/work-ticket/scripts/file_ticket.py"


def checked(**changes) -> dict:
    check = {
        "status": "ran",
        "reason": "",
        "total": 3,
        "checked": 3,
        "complete": True,
        "chain_trusted": True,
        "contradictions": [],
        "agent_requirements": [],
        "scope": {"status": "ran", "reason": "", "tickets": ["ENG-1"]},
    }
    return check | changes


def finding(relation: str, clause: str) -> dict:
    return {"decision_id": "dec_0123456789ab", "relation": relation, "text_clause": clause}


FOUND = checked(contradictions=[finding("reverses", "Add the monthly report.")])
UNREQUESTED = checked(contradictions=[finding("unrequested", "Add the monthly report.")])
NOT_RUN = checked(
    status="not_run", reason="judge_timeout", checked=0, complete=False, scope={"status": "not_run"}
)


# What Kory Source returns when it compared every decision and only the owner's request is unknown.
SCOPE_ONLY = checked(
    status="not_run",
    reason="no_ticket",
    reasons=["no_ticket"],
    complete=False,
    scope={"status": "not_run", "reason": "no_ticket", "tickets": []},
)


PICKED = "Went on as the owner picked, without a finished Kory Source check"
ROUTER_SESSION = "rtr-test-session"


@pytest.fixture(autouse=True)
def router_cli(monkeypatch, tmp_path):
    """The fake CLI reads transcript fixtures outside the hook's own state folder."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = bin_dir / "kory"
    command.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "assert args[:3] == ['router', 'state-query', 'v1']\n"
        "if args[3:5] == ['session', '--downstream']:\n"
        f"    print(json.dumps({{'data': {{'session': {{'router_session_id': {ROUTER_SESSION!r}}}}}}}))\n"
        f"elif args[3:] == ['transcript', '--session', {ROUTER_SESSION!r}, '--limit', '20000']:\n"
        "    path = pathlib.Path.home() / 'router-transcript.json'\n"
        "    if path.is_file():\n"
        "        data = json.loads(path.read_text())\n"
        "        data['data']['entries'] = data['data']['entries'][-int(args[-1]):]\n"
        "        print(json.dumps(data))\n"
        "    else:\n"
        "        sys.exit(1)\n"
        "else:\n"
        "    sys.exit(2)\n"
    )
    command.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(bin_dir), os.environ["PATH"])))


class Agent(Checked):
    # Older builds of the kory CLI send its hooks no tool result.
    reads = False

    owner = "0" * 32

    def read(self, text: str, says: bool | None, job: str = "", **more) -> None:
        """Read the findings of ``text`` through MCP. With ``says`` None, the call fails."""
        scope = {"kind": "plan" if text.startswith("#") else "ticket", "ticket": "ENG-1"}
        scope |= {name: more.pop(name) for name in ("kind", "ticket") if name in more}
        words = text.replace("\r\n", "\n").strip()
        item = scope | {"text_hash": hashlib.sha256(words.encode()).hexdigest()}
        tool = self._server_tool(
            "read_text_filing_findings", {"texts": [item | ({"job_id": job} if job else {})]}
        )
        if says is None:
            self.fire("PostToolUse", **tool, error="service unavailable")
        else:
            value = {
                "owner": self.owner,
                "found": [says],
                "scope_known": [True],
                "answered": [bool(job)],
            } | more
            self._finish(tool, {k: v for k, v in value.items() if v is not None})

    def flag(self, text: str, job: str = JOB, **about) -> None:
        """A check of ``text`` that finds a problem."""
        self.check(text, FOUND, job, about)

    def _server_tool(self, name: str, given: dict) -> dict:
        prefix = {"grok": "kory__", "agy": "mcp_kory_", "kory": "kory__"}.get(
            self.client, "mcp__kory__"
        )
        return self._tool(prefix + name, given)

    def _finish(self, tool: dict, value: dict, **extra) -> None:
        text = json.dumps(value)
        content = {"content": [{"type": "text", "text": text}]}
        result: dict = {
            "claude": {"tool_response": text},
            "codex": {"tool_response": content | {"structuredContent": value}},
            "grok": {"toolResult": content},
            "agy": {"result": json.dumps(content)},
            "kory": {"tool_output": content | {"isError": False}} if self.reads else {},
        }.get(self.client, {})
        self.fire("PostToolUse", **tool, **result, **extra)

    def submit(self, text: str, value: dict | None = None, job: str = JOB, **more) -> None:
        """``more`` replaces the kind and the ticket. A text with a heading is a plan here."""
        kind = "plan" if text.startswith("#") else "ticket"
        context = {"kind": kind, "ticket": "ENG-1" if kind == "plan" else ""} | more
        running = {"id": job, "state": "running", "pending_work": [], "decision_check": None}
        tool = self._server_tool("check_text_decisions", {"text": text, "session": "s"} | context)
        self._finish(tool, value or running)

    def finish(self, check: dict, job: str = JOB, **page) -> None:
        tool = self._server_tool("complete_text_decision_check", {"job_id": job, "answers": []})
        value = {"id": job, "state": "succeeded", "decision_check": check}
        self._finish(tool, value | {"next_result_offset": None} | page)

    def check(
        self,
        text: str,
        check: dict | None = None,
        job: str = JOB,
        about: dict | None = None,
        **page,
    ) -> None:
        self.submit(text, job=job, **(about or {}))
        self.finish(check or checked(), job, **page)

    def flagged(self, tool: dict) -> str | None:
        """Why this call has no clean check and no owner's pick, or None. Only a finding may refuse it.

        Any other gap lets the call go on, and the agent reads a note after it.
        """
        if reason := self.denied(tool):
            assert "found a problem" in reason or "Only the owner answers" in reason, reason
            return reason
        told = note(self.fire("PostToolUse", **tool))
        # A text the owner picked is still unchecked, and its note says both.
        others = ("Went on without", "cannot be read", "found a problem", "broke")
        by_pick = PICKED in told and not any(other in told for other in others)
        return None if by_pick else told or None

    def ask(self, question: str, *labels: str, **more) -> dict:
        name = {
            "claude": "AskUserQuestion",
            "codex": "request_user_input",
            "grok": "ask_user_question",
            "agy": "ask_question",
        }.get(self.client, "ask_user")
        options = [{"label": label, "description": "d"} for label in labels]
        item = {"id": "q1", "header": "Plan", "question": question, "options": options}
        return self._tool(name, {"questions": [item], **more})

    def answer(self, tool: dict, label: str, **more) -> None:
        given = tool.get("tool_input") or tool.get("toolInput") or tool["toolCall"]["args"]
        question = given["questions"][0]
        value: dict = {"answers": {question["question"]: label}, "questions": [question]}
        if self.client == "codex":
            value = {"answers": {"q1": {"answers": [label]}}}
        key = {"grok": "toolResult", "agy": "result", "claude": "tool_response"}
        value |= more
        result = value if self.client == "claude" else json.dumps(value)
        if self.client != "kory":
            self.fire("PostToolUse", **tool, **{key.get(self.client, "tool_response"): result})
            self.record_answer(tool, result)

    def record_answer(self, tool: dict, result: object) -> None:
        path = self.home / "router-transcript.json"
        data = (
            json.loads(path.read_text())
            if path.exists()
            else {"data": {"session_id": ROUTER_SESSION, "entries": []}}
        )
        rows = data["data"]["entries"]
        call = {"toolCallId": f"ask-{len(rows)}"}
        nested = tool.get("toolCall", {})
        name = tool.get("tool_name") or tool.get("toolName") or nested.get("name")
        given = tool.get("tool_input") or tool.get("toolInput") or nested.get("args")
        updates = (
            {"sessionUpdate": "tool_call", "name": name, "status": "pending"},
            {"sessionUpdate": "tool_call_update", "rawInput": given},
            {"sessionUpdate": "tool_call_update", "status": "completed", "rawOutput": result},
        )
        rows.extend({"kind": "tool_call", "detail": call | update} for update in updates)
        path.write_text(json.dumps(data))

    def offer(self, plan: str = PLAN) -> dict:
        file = self.home / "plan.md"
        file.write_text(plan)
        return self.ask(f"Build it? The plan is in {file}.", "Create EPIC", "Refine the plan")

    def post(self, body: object, url: str = TICKETS) -> dict:
        file = self.home / "request.json"
        file.write_text(json.dumps(body))
        return self.shell(f'curl -s -X POST "{url}" -H "X-Agent: $ID" -d @{file}')


@pytest.fixture(params=CLIENTS)
def agent(request, installed, tmp_path):  # noqa: F811
    return Agent(request.param, installed, tmp_path / "home")


@pytest.fixture(params=READS)
def reader(request, installed, tmp_path):  # noqa: F811
    return Agent(request.param, installed, tmp_path / "home")


@pytest.fixture
def claude(installed, tmp_path):  # noqa: F811
    return Agent("claude", installed, tmp_path / "home")


def filing_calls(agent: Agent) -> dict[str, dict]:
    """The same ticket, sent every way the hook covers."""
    body, title = agent.home / "body.md", agent.home / "title.txt"
    body.write_text(BODY)
    title.write_text(TITLE + "\n")
    child = {"title": TITLE, "body": BODY}
    query = 'mutation($d: String) { issueCreate(input: {teamId: "t", title: "%s", description: $d}) { success } }'
    names = json.dumps({"d": BODY})
    batch = "mutation($i: X!) { issueBatchCreate(input: $i) { success } }"
    return {
        "single": agent.post(child),
        "cli": agent.shell(f"linear issue create --title '{TITLE}' --description-file {body}"),
        "script": agent.shell(
            f"python3 {FILER} --team ENG --project P --title-file {title} --description-file {body}"
        ),
        "debugged": agent.shell(
            f"python3 -m pdb -c continue {FILER} --team ENG --project P --title-file {title} --description-file {body}"
        ),
        "script itself": agent.shell(
            f"X=1 ./{FILER} --title-file={title} --description-file={body} --team ENG --project P"
        ),
        "short": agent.shell(f"linear issue create -t '{TITLE}' -d '{BODY}' --team ENG"),
        "nested": agent.shell(
            f"bash -c \"linear issue create -t '{TITLE}' --description-file {body}\""
        ),
        "api": agent.shell(f"linear api '{query % TITLE}' --variables-json '{names}'"),
        "api batch": agent.shell(
            f"linear api '{batch}' --variables-json '{json.dumps({'i': {'issues': [{'title': TITLE, 'description': BODY}]}})}'"
        ),
        "inline": agent.shell(f"curl \"{TICKETS}\" --json '{json.dumps(child)}'"),
        "heredoc": agent.shell(f"curl \"{TICKETS}\" -d @- <<'EOF'\n{json.dumps(child)}\nEOF"),
    }


# --- The four actions, in every client ------------------------------------------


def test_unchecked_text_goes_on_with_a_note_in_every_client(agent):
    reason = agent.flagged(agent.offer())
    assert "not checked" in reason and "check_text_decisions" in reason
    epic = {"createEpic": {"title": "Reports", "description": "Both.", "children": []}}
    told = agent.flagged(agent.post(epic, EPIC))
    want = "ticket 1 of this command" if agent.client == "agy" else "'Reports'"
    assert want in told
    for name, call in filing_calls(agent).items():
        want = "ticket 1 of this command" if agent.client == "agy" else f"'{TITLE}'"
        assert want in (agent.flagged(call) or ""), name


@pytest.mark.parametrize("state", ["none", "running", "failed", "partial", "no request"])
def test_only_a_finding_refuses(agent, state):
    """Decision checks fail open: the owner waits for nothing, and a finding still holds."""
    agent.reads = True
    check = {
        "failed": NOT_RUN,
        "partial": checked(checked=2, complete=False),
        "no request": SCOPE_ONLY,
    }.get(state)
    calls = {PLAN: agent.offer(), TICKET: agent.post({"title": TITLE, "body": BODY})}
    for text, call in calls.items():
        if state != "none":
            agent.submit(text)
        if check:
            agent.finish(check)
        assert agent.denied(call) is None
        told = note(agent.fire("PostToolUse", **call))
        assert ("Every selected decision was compared" in told) == (state == "no request")
        agent.check(text, UNREQUESTED, job="txt_" + "b" * 32)
        assert "Correct it yourself" in agent.denied(call)
        # A later check that does not finish does not clear it.
        agent.check(text, NOT_RUN, job="txt_" + "c" * 32)
        assert "found a problem" in agent.denied(call)


@pytest.fixture
def filing_relay(claude):
    calls = []

    class Relay(BaseHTTPRequestHandler):
        status = 200

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["X-Kory-Agent-Session"], request))
            if self.status is None:
                return  # Close the connection without answering.
            self.send_response(self.status)
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "requested": request["request"] is None
                        or request["request"].get("citation") == "owner"
                    }
                ).encode()
            )

    with HTTPServer(("127.0.0.1", 0), Relay) as server:
        claude.switch = {
            "KORY_CODE_RELAY_PORT": str(server.server_port),
            "KORY_CODE_SESSION_ID": "relay-session",
        }
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield calls, Relay
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("citation", "status", "allowed"),
    [
        ("owner", 200, True),
        ("unknown", 200, False),
        ("owner", 404, False),  # An older relay has no route.
        ("unknown", None, True),
        ("unknown", 503, True),
    ],
)
def test_a_ticket_finding_asks_the_relay(claude, filing_relay, citation, status, allowed):
    calls, relay = filing_relay
    relay.status = status
    claude.flag(TICKET, ticket="ENG-1")
    request = {"title": TITLE, "body": BODY, "citation": citation}
    call = claude.post(request)
    refusal = claude.denied(call)
    assert (refusal is None) == allowed
    [(path, session, sent)] = calls
    assert path == "/api/agent/filing-request" and session == "relay-session"
    assert sent["request"] == request and sent["cli"] is False
    assert "dec_0123456789ab" in sent["findings"][0]
    if allowed:
        assert "dec_0123456789ab" in note(claude.fire("PostToolUse", **call))
    else:
        assert "dec_0123456789ab" in refusal


def test_a_plan_finding_still_refuses_without_asking_the_relay(claude, filing_relay):
    calls, _ = filing_relay
    claude.flag(PLAN)
    assert "found a problem" in claude.denied(claude.offer())
    assert calls == []


def test_a_requested_ticket_reports_each_distinct_ruling(claude, filing_relay):
    calls, _ = filing_relay
    findings = [finding("reverses", f"Clause {index}") for index in range(10)]
    findings.append(finding("reverses", BODY) | {"decision_id": "dec_abcdef012345"})
    claude.check(TICKET, checked(contradictions=findings))
    call = claude.post({"title": TITLE, "body": BODY, "citation": "owner"})
    assert claude.denied(call) is None
    [(_, _, sent)] = calls
    [reported] = sent["findings"]
    assert reported.count("dec_0123456789ab") == 1
    assert "dec_abcdef012345" in reported


@pytest.mark.parametrize("status", [200, None, 503])
@pytest.mark.parametrize("filer", ["linear", "script"])
def test_a_cli_ticket_finding_asks_the_relay(claude, filing_relay, status, filer):
    calls, relay = filing_relay
    relay.status = status
    claude.flag(TICKET)
    if filer == "script":
        call = filing_calls(claude)["script"]
    else:
        call = claude.shell(f"linear issue create -t {shlex.quote(TITLE)} -d {shlex.quote(BODY)}")
    refusal = claude.denied(call)
    if status == 200:
        assert refusal is None
    else:
        assert "found a problem" in refusal
    [(_, _, sent)] = calls
    assert sent["request"] is None and sent["cli"] is True
    assert "dec_0123456789ab" in sent["findings"][0]


def test_an_epic_filing_finding_sends_the_inner_request(claude, filing_relay):
    calls, _ = filing_relay
    claude.flag(TICKET)
    epic = {"title": "Reports", "citation": "owner", "children": [{"title": TITLE, "body": BODY}]}
    assert claude.denied(claude.post({"createEpic": epic}, EPIC)) is None
    [(_, _, sent)] = calls
    assert sent["request"] == epic
    assert "dec_0123456789ab" in sent["findings"][0]


@pytest.mark.parametrize(
    "changes",
    [
        {"chain_trusted": False},
        {"scope": {"status": "ran", "reason": ""}},
        {"reasons": ["judge_error", "no_ticket"]},
        {"checked": 2},
    ],
)
def test_only_full_evidence_says_that_every_decision_was_compared(claude, changes):
    claude.check(PLAN, SCOPE_ONLY)
    offer = claude.offer()
    assert "Every selected decision was compared" in claude.flagged(offer)
    claude.check(PLAN, SCOPE_ONLY | changes, job="txt_" + "d" * 32)
    told = claude.flagged(offer)
    assert "Went on without a finished" in told and "Every decision" not in told
    claude.check(PLAN, SCOPE_ONLY, job="txt_" + "e" * 32, next_result_offset=5)
    assert "Went on without a finished" in claude.flagged(offer)


def test_a_check_under_another_parent_does_not_say_that_every_decision_was_compared(claude):
    claude.check(TICKET, SCOPE_ONLY, about={"ticket": "ENG-1"})
    ticket = {"title": TITLE, "body": BODY}
    told = claude.flagged(claude.post(ticket | {"parentId": "ENG-1"}))
    assert "Every selected decision was compared" in told
    told = claude.flagged(claude.post(ticket | {"parentId": "ENG-2"}))
    assert "Went on without a finished" in told and "Every selected" not in told


@pytest.mark.parametrize("later", ["removed", "another ticket", "not JSON"])
@pytest.mark.parametrize("clean", [False, True])
def test_the_note_is_about_the_request_that_was_sent(reader, later, clean):
    """The command can remove or change its request file before the note is written."""
    if clean:
        reader.check(TICKET)
    call = reader.post({"title": TITLE, "body": BODY})
    assert reader.denied(call) is None
    file = reader.home / "request.json"
    if later == "removed":
        file.unlink()
    else:
        other = {"title": "Other", "body": "More."}
        file.write_text(json.dumps(other) if later == "another ticket" else "done")
    told = note(reader.fire("PostToolUse", **call))
    if clean:
        assert not told
    else:
        assert "Went on without a finished" in told and "ticket 1 of this command" in told
        assert "Other" not in told and "cannot be read" not in told


@pytest.mark.parametrize("route", ["single", "script"])
def test_a_fault_before_the_call_is_told_after_it(agent, route):
    call = filing_calls(agent)[route]
    checks = (agent.root / HOOK).with_name("text_checks.py")
    good = checks.read_text()
    checks.write_text(good + "\n\ndef refuse(*_):\n    raise RuntimeError('sentinel')\n")
    assert agent.denied(call) is None
    checks.write_text(good)
    told = note(agent.fire("PostToolUse", **call))
    assert "check of plans and tickets broke" in told and "sentinel" not in told
    assert "Went on without a finished" in told  # The usual note comes too.
    assert "broke" not in agent.flagged(call)


@pytest.mark.parametrize("age", [0, 20 * 60])
def test_a_fallback_fault_expires_before_matching(claude, age):
    call = claude.post({"title": TITLE, "body": BODY})
    checks = (claude.root / HOOK).with_name("text_checks.py")
    good = checks.read_text()
    checks.write_text(good + "\n\ndef refuse(*_):\n    raise RuntimeError('boom')\n")
    assert claude.denied(call) is None
    state = claude.home / ".local/state/kory-source-hooks"
    [mark] = state.glob("*.fallback.broken")
    earlier = time.time() - age
    os.utime(mark, (earlier, earlier))
    checks.write_text(good)
    told = note(claude.fire("PostToolUse", **call))
    assert ("check of plans and tickets broke" in told) == (age == 0)
    assert not mark.exists()
    assert "broke" not in note(claude.fire("PostToolUse", **call))


def test_an_identified_failure_survives_the_overlap_window(claude):
    call = claude.post({"title": TITLE, "body": BODY}) | {"tool_use_id": "late"}
    checks = (claude.root / HOOK).with_name("text_checks.py")
    good = checks.read_text()
    checks.write_text(good + "\n\ndef refuse(*_):\n    raise RuntimeError('boom')\n")
    assert claude.denied(call) is None
    state = claude.home / ".local/state/kory-source-hooks"
    [mark] = state.glob("*.broken")
    earlier = time.time() - 20 * 60
    os.utime(mark, (earlier, earlier))
    assert claude.denied(call | {"tool_use_id": "another"}) is None
    checks.write_text(good)
    assert "check of plans and tickets broke" in note(claude.fire("PostToolUse", **call))
    claude.fire("Stop")
    assert not list(state.glob("*.broken"))


def test_turn_end_releases_a_filing_that_never_completed(claude):
    call = claude.post({"title": TITLE, "body": BODY}) | {"tool_use_id": "abandoned"}
    assert claude.denied(call) is None
    state = claude.home / ".local/state/kory-source-hooks"
    [file] = [file for file in state.glob("*.json") if json.loads(file.read_text()).get("filings")]
    claude.fire("Stop")
    assert not json.loads(file.read_text()).get("filings")


def test_the_note_needs_no_second_reading_of_the_request(claude):
    call = claude.post({"title": TITLE, "body": BODY})
    assert claude.denied(call) is None
    checks = (claude.root / HOOK).with_name("text_checks.py")
    fault = "\n\ndef filings(*_):\n    raise RuntimeError('boom')\n"
    checks.write_text(checks.read_text() + fault)
    told = note(claude.fire("PostToolUse", **call))
    assert "Went on without a finished" in told and "ticket 1 of this command" in told


def test_two_calls_of_one_command_keep_their_own_requests(claude):
    calls = []
    for name in ("one", "two"):
        call = claude.post({"title": name, "body": BODY}) | {"tool_use_id": name}
        assert claude.denied(call) is None
        calls.append(call)
    assert calls[0]["tool_input"] == calls[1]["tool_input"]
    claude.check(f"two\n\n{BODY}", about={"kind": "ticket"})
    assert not note(claude.fire("PostToolUse", **calls[1]))
    calls[0]["cwd"] = str(claude.root / "new-folder")
    assert "ticket 1 of this command" in note(claude.fire("PostToolUse", **calls[0]))


def test_two_calls_without_an_id_are_not_mixed_up(claude):
    """Nothing says which one ended, so the note names neither request."""
    for name in ("one", "two"):
        call = claude.post({"title": name, "body": BODY})
        assert claude.denied(call) is None
    claude.check(f"two\n\n{BODY}", about={"kind": "ticket"})
    for _ in range(2):
        told = note(claude.fire("PostToolUse", **call))
        assert "sends no id" in told and "'two'" not in told and "'one'" not in told
    # Both have ended, so the next one is on its own.
    assert claude.flagged(call) is None


def test_pending_filings_are_kept_until_completion(claude):
    first = claude.post({"title": "first", "body": BODY}) | {"tool_use_id": "first"}
    assert claude.denied(first) is None
    age_filings(claude, 60)
    for index in range(21):
        call = claude.post({"title": "replacement", "body": BODY}) | {"tool_use_id": str(index)}
        assert claude.denied(call) is None
    claude.check(f"replacement\n\n{BODY}", about={"kind": "ticket"})
    assert "ticket 1 of this command" in note(claude.fire("PostToolUse", **first))


def test_overlapping_filings_with_different_unreadable_parts_are_ambiguous(claude):
    child = {"title": TITLE, "body": BODY}
    call = claude.post({"children": [child, {"title": 1}]})
    assert claude.denied(call) is None
    assert claude.denied(claude.post({"children": [child]})) is None
    for _ in range(2):
        assert "sends no id" in note(claude.fire("PostToolUse", **call))


def test_an_opaque_parent_notice_keeps_the_title_out_of_agy_context(installed, tmp_path):  # noqa: F811
    agy = Agent("agy", installed, tmp_path / "home")
    agy.check(TICKET, about={"ticket": "ENG-1"})
    call = agy.post({"title": TITLE, "body": BODY, "parentId": "opaque-parent"})
    told = agy.flagged(call)
    assert "cannot match" in told
    assert TITLE not in told


def test_a_mixed_answer_batch_submits_answers(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / HOOK.rsplit("/", 1)[0]))
    from text_checks import _only_reads

    read, answer = {"work_id": "one"}, {"work_id": "two", "text": "{}"}
    assert _only_reads({"answers": [read, {"after": "one"}]})
    assert not _only_reads({"answers": [read, answer]})
    assert not _only_reads({"answers": []})


def age_filings(agent: Agent, minutes: int) -> None:
    for state in (agent.home / ".local/state/kory-source-hooks").glob("*.json"):
        data = json.loads(state.read_text())
        for kept in data.get("filings", {}).values():
            kept["starts"] = [at - minutes * 60 for at in kept["starts"]]
        state.write_text(json.dumps(data))


def test_a_call_that_never_ran_does_not_blur_a_much_later_one(claude):
    assert claude.denied(claude.post({"title": "one", "body": BODY})) is None
    age_filings(claude, 60)
    told = claude.flagged(claude.post({"title": "two", "body": BODY}))
    assert "'two'" in told and "sends no id" not in told


def test_a_call_that_never_ran_expires_while_its_command_repeats(claude):
    assert claude.denied(claude.post({"title": "one", "body": BODY})) is None
    assert "sends no id" in claude.flagged(claude.post({"title": "two", "body": BODY}))
    age_filings(claude, 9)
    assert "sends no id" in claude.flagged(claude.post({"title": "three", "body": BODY}))
    age_filings(claude, 2)
    told = claude.flagged(claude.post({"title": "four", "body": BODY}))
    assert "'four'" in told and "sends no id" not in told


def test_a_refused_call_leaves_no_mark_of_a_fault(claude):
    checks = (claude.root / HOOK).with_name("text_checks.py")
    checks.write_text("raise RuntimeError('boom')\n")
    state = claude.home / ".local/state/kory-source-hooks"
    call = claude.post({"title": TITLE, "body": BODY})
    assert claude.denied(call) is None
    assert len(list(state.glob("*.broken"))) == 1
    claude.fire("PostToolUse", **call)
    assert not list(state.glob("*.broken"))
    removes = call["tool_input"]["command"] + f"; rm {HOOK}"
    assert claude.denied(claude.shell(removes))
    assert not list(state.glob("*.broken"))


def test_overlapping_failures_each_keep_a_notice(claude):
    call = claude.post({"title": TITLE, "body": BODY})
    checks = (claude.root / HOOK).with_name("text_checks.py")
    good = checks.read_text()
    checks.write_text(good + "\n\ndef refuse(*_):\n    raise RuntimeError('boom')\n")
    assert claude.denied(call) is None
    assert claude.denied(call) is None
    checks.write_text(good)
    for _ in range(2):
        assert "check of plans and tickets broke" in note(claude.fire("PostToolUse", **call))
    assert "broke" not in claude.flagged(call)


def test_a_denied_filing_does_not_mix_with_the_retry(claude):
    call = claude.shell(f"curl {TICKETS} -d @request.json; gh pr comment 7 -F /tmp/body.md")
    file = claude.root / "request.json"
    file.write_text(json.dumps({"title": "one", "body": BODY}))
    assert "other agent sessions" in claude.denied(call)
    file.write_text(json.dumps({"title": "two", "body": BODY}))
    # Simulate the later check allowing the identical command on the next invocation.
    guard = (claude.root / HOOK).with_name("body_files.py")
    guard.write_text("def check(*_): return None\n")
    told = claude.flagged(call)
    assert "'two'" in told and "sends no id" not in told


def test_a_scope_only_check_does_not_count_for_a_parent_that_is_not_known(claude):
    claude.check(TICKET, SCOPE_ONLY, about={"ticket": "ENG-1"})
    parent = {"parentId": "0b1c2d3e-0000-4000-8000-000000000000"}
    told = claude.flagged(claude.post({"title": TITLE, "body": BODY} | parent))
    assert "Went on without a finished" in told and "Every selected" not in told


def test_an_unmatched_parent_is_logged_without_ticket_text(claude):
    call = claude.post({"title": TITLE, "body": BODY, "parentId": "opaque-parent"})
    assert "cannot match" in claude.flagged(call)
    [entry] = notes(claude)
    assert "went on not checked" in entry and "parent ID cannot be matched" in entry
    assert TITLE not in entry and BODY not in entry


def test_a_finding_read_while_the_call_ran_is_reported(claude):
    call = claude.post({"title": TITLE, "body": BODY})
    assert claude.denied(call) is None
    claude.read(TICKET, True, ticket="")
    told = note(claude.fire("PostToolUse", **call))
    assert "found a problem" in told and "Went on without" not in told


def test_a_finding_the_broken_first_check_missed_is_still_reported(claude):
    claude.check(TICKET, FOUND)
    call = claude.post({"title": TITLE, "body": BODY})
    told = note(claude.fire("PostToolUse", **call))
    assert "found a problem" in told and f"'{TITLE}'" in told


@pytest.mark.parametrize("way", ["two commands", "one request", "hidden URL", "linear api"])
def test_an_unreadable_ticket_does_not_hide_a_finding_on_another(claude, way):
    """One command files a ticket that can be read and one whose body only the shell knows."""
    child = {"title": TITLE, "body": BODY}
    good = json.dumps(child)
    both = json.dumps(json.dumps({"children": [child, {"title": "Other", "body": "TEXT"}]}))
    both = re.sub(r"([$`])", r"\\\1", both).replace("TEXT", "$TEXT")
    names = json.dumps({"i": {"issues": [{"title": TITLE, "description": BODY}, {"title": 1}]}})
    query = "mutation($i: X!) { issueBatchCreate(input: $i) { success } }"
    command = {
        "two commands": f"curl {TICKETS} -d @- <<< \"$X\"; curl {TICKETS} -d '{good}'",
        "one request": f"curl {TICKETS} -d {both}",
        "hidden URL": f'curl "$URL" -d {both}',
        "linear api": f"linear api '{query}' --variables-json '{names}'",
    }[way]
    call = claude.shell(command)
    assert claude.denied(call) is None
    told = note(claude.fire("PostToolUse", **call))
    assert "cannot be read here" in told and f"'{TITLE}'" in told
    claude.check(TICKET, FOUND)
    assert "found a problem" in claude.denied(call)


def test_the_filing_script_is_held_only_by_a_finding(agent):
    agent.reads = True
    label = "ticket 1 of this command" if agent.client == "agy" else f"'{TITLE}'"
    for name in ("script", "script itself"):
        call = filing_calls(agent)[name]
        assert agent.denied(call) is None
        assert label in note(agent.fire("PostToolUse", **call))
    agent.check(TICKET, FOUND)
    for name in ("script", "script itself"):
        assert "found a problem" in agent.denied(filing_calls(agent)[name]), name


@pytest.mark.parametrize(
    "before",
    [
        "python3 -I",
        "python3 -Wignore -u",
        "uv run --no-project python3 -W ignore",
        "python3 --",
        "python3 -X file_ticket.py",
    ],
)
def test_a_switch_does_not_hide_the_program_that_runs(claude, before):
    given = filing_calls(claude)["script"]["tool_input"]["command"].partition(" ")[2]
    claude.check(TICKET, FOUND)
    assert "found a problem" in claude.denied(claude.shell(f"{before} {given}"))
    assert claude.denied(claude.shell(f"{before} tests/other.py {given}")) is None


def test_only_the_script_of_the_skill_files_a_ticket(claude):
    given = filing_calls(claude)["script"]["tool_input"]["command"].split(FILER)[1]
    claude.check(TICKET, FOUND)
    skill = ".agents/skills/work-ticket"
    for run in (
        f"python3 {skill}/scripts/file_ticket.py",
        f"cd {skill} && python3 scripts/file_ticket.py",
        f"cd {skill}/scripts && ./file_ticket.py",
        'python3 "$SKILL/scripts/file_ticket.py"',
    ):
        assert "found a problem" in claude.denied(claude.shell(run + given)), run
    for run in ("python3 tools/file_ticket.py", "tools/file_ticket.py", "python3 file_ticket.py"):
        assert claude.flagged(claude.shell(run + given)) is None, run


@pytest.mark.parametrize(
    "option", ["run --directory {}", "--directory {} run", "run --directory={}"]
)
def test_the_ticket_files_are_read_in_the_folder_that_uv_runs_in(claude, option):
    script, there = claude.root / FILER, claude.root / "there"
    there.mkdir()
    for folder, title in ((claude.root, "Other"), (there, TITLE)):
        (folder / "title.txt").write_text(title)
        (folder / "body.md").write_text(BODY)
    claude.check(TICKET, FOUND)
    given = "--team ENG --project P --title-file title.txt --description-file body.md"
    for folder in ("there", there):
        run = f"uv {option.format(folder)} python3 {script} {given}"
        assert "found a problem" in claude.denied(claude.shell(run)), run
    assert claude.denied(claude.shell(f"uv run python3 {script} {given}")) is None


@pytest.mark.parametrize("own", ["epic", "top-level"])
def test_children_that_are_no_list_are_unreadable_and_not_a_ticket(claude, own):
    """A finding on the object alone refuses nothing. One on a readable ticket still does."""
    ticket = {"title": "Parent", "body": "Do it."}
    body = {"children": {"title": TITLE, "body": BODY}}
    body |= {"epic": ticket} if own == "epic" else ticket
    (claude.root / "request.json").write_text(json.dumps(body))
    call = claude.shell(f"curl {TICKETS} -d @request.json")
    claude.check(TICKET, FOUND)
    assert claude.denied(call) is None
    told = note(claude.fire("PostToolUse", **call))
    assert "its children are not a list" in told
    assert "'Parent'" in told and f"'{TITLE}'" not in told
    claude.check("Parent\n\nDo it.", FOUND, job="txt_" + "f" * 32)
    assert "found a problem" in claude.denied(call)


def test_a_ticket_card_does_not_stand_for_the_plan_of_an_offer(claude):
    asked = claude.ask(f"Build it?\n\n{SHOWN}", "Refine the plan", "Create EPIC")
    assert "cannot find in the question" in claude.flagged(asked)
    asked = claude.ask(
        f"Build it?\n\n### Not checked: plan\n{PLAN}", "Refine the plan", "Create EPIC"
    )
    assert claude.flagged(asked) is None


def test_a_finding_on_a_shown_ticket_is_refused(reader):
    reader.check(TICKET, FOUND)
    asked = reader.ask(f"File it?\n\n{SHOWN}", "Do not file", "File as shown")
    assert "found a problem" in reader.denied(asked)


def test_a_plan_report_that_hides_a_finding_is_refused(reader):
    reader.check(PLAN, FOUND)
    for line in (CLEAN, "Plan check: not checked: no time", "Here is my plan."):
        told = reader.denied(report(reader, f"{line}\n\n## Plan to approve\n{PLAN}"))
        assert "This plan report is refused" in told, line


def test_a_clean_check_lets_the_exact_text_through_with_no_question(reader):
    reader.check(PLAN)
    assert reader.flagged(reader.offer()) is None
    assert reader.flagged(reader.offer(PLAN + "\n3. Add a yearly report."))
    reader.check(TICKET)
    for name, call in filing_calls(reader).items():
        assert reader.flagged(call) is None, name
    assert reader.flagged(reader.post({"title": TITLE, "body": BODY + " And Friday."}))


def test_a_check_counts_only_for_its_kind(reader):
    """The same words can be a plan and a ticket, and each is compared in another way."""
    for kind in ({"kind": "plan"}, {"kind": None}):  # A check with no kind is of a plan.
        reader.check(TICKET, about=kind)
        assert reader.flagged(reader.post({"title": TITLE, "body": BODY}))
    reader.check(TICKET)
    assert reader.flagged(reader.post({"title": TITLE, "body": BODY})) is None
    reader.check(PLAN, about={"kind": "ticket"})
    assert reader.flagged(reader.offer())
    reader.check(PLAN)
    assert reader.flagged(reader.offer()) is None


def test_a_check_counts_only_for_the_ticket_it_named(reader):
    child = {"title": TITLE, "body": BODY}
    query = 'mutation { issueCreate(input: {title: "T", description: "B", parentId: "%s"}) { id } }'

    body, title = reader.home / "body.md", reader.home / "title.txt"
    body.write_text(BODY)
    title.write_text(TITLE)

    def calls(parent: str) -> list[dict]:
        text = f"linear issue create -t '{TITLE}' -d '{BODY}'"
        return [
            reader.post(child | {"parentId": parent}),
            reader.post({"parentId": parent, "children": [child]}),
            reader.shell(f"{text} --parent {parent}"),
            reader.shell(f"{text} -p {parent}"),
            reader.shell(f"{text} -p{parent}"),
            reader.shell(f"linear api '{query % parent}'"),
        ]

    reader.check(TICKET, about={"ticket": "ENG-1"})
    reader.check("T\n\nB", job="txt_" + "b" * 32, about={"ticket": "ENG-1"})
    for call in calls("ENG-2"):
        assert reader.flagged(call), call
    # The script takes only a key, so its parent is always known.
    script = f"python3 {FILER} --team ENG --project P --title-file {title} --description-file {body} --parent"
    assert reader.flagged(reader.shell(f"{script} eng-1")) is None
    assert reader.flagged(reader.shell(f"{script} ENG-2"))
    # The names of the ticket differ in case, or the request has only Linear's own id for it.
    for call in calls("eng-1"):
        assert reader.flagged(call) is None, call
    for call in calls("0b1c2d3e-0000-4000-8000-000000000000"):
        told = reader.flagged(call) or ""
        assert "without a finished" in told and "cannot match" in told, call
        assert "check of this text is clean" not in told, call


def test_a_clean_check_for_another_ticket_does_not_clear_a_finding(reader):
    scope = checked(contradictions=[finding("unrequested", "Send it on Monday.")])
    reader.check(TICKET, scope, about={"ticket": "ENG-1"})
    reader.check(TICKET, job="txt_" + "b" * 32, about={"ticket": "ENG-2"})
    child = {"title": TITLE, "body": BODY}
    assert "does not ask for" in reader.flagged(reader.post(child))
    assert "does not ask for" in reader.flagged(reader.post(child | {"parentId": "ENG-1"}))
    assert reader.flagged(reader.post(child | {"parentId": "ENG-2"})) is None


def test_another_session_s_check_does_not_count(reader, installed, tmp_path):  # noqa: F811
    reader.check(TICKET)
    fresh = Agent(reader.client, installed, tmp_path / "home", "s-2")
    assert fresh.flagged(fresh.post({"title": TITLE, "body": BODY}))


def test_every_ticket_of_a_batch_needs_its_own_check(reader):
    children = [{"title": TITLE, "body": BODY}, {"title": "Second", "description": "More."}]
    reader.check(TICKET, about={"ticket": "ENG-1"})
    reason = reader.flagged(reader.post({"parentId": "ENG-1", "children": children}))
    if reader.client == "agy":
        assert "ticket 2 of this command" in reason and "ticket 1 of this command" not in reason
    else:
        assert "'Second'" in reason and f"'{TITLE}'" not in reason
    reader.check("Second\n\nMore.", about={"ticket": "ENG-1"})
    assert reader.flagged(reader.post({"parentId": "ENG-1", "children": children})) is None
    epic = {"createEpic": {"title": "Reports", "description": "Both.", "children": children}}
    want = "ticket 1 of this command" if reader.client == "agy" else "'Reports'"
    assert want in reader.flagged(reader.post(epic, EPIC))
    reader.check(TICKET)
    reader.check("Second\n\nMore.", job="txt_" + "b" * 32)
    reader.check("Reports\n\nBoth.")
    assert reader.flagged(reader.post(epic, EPIC)) is None


# --- Findings --------------------------------------------------------------------


def test_replays_the_incident_in_a_fresh_session(reader):
    """An addition the owner did not ask for, found in a session that never saw the prompt."""
    reader.check(PLAN, UNREQUESTED)
    reason = reader.flagged(reader.offer())
    assert '"Add the monthly report." is work that the owner\'s request dec_0123456789ab' in reason
    assert (
        "quotes both sides" in reason
        and "Correct it yourself" in reason
        and "Not checked: plan" not in reason
    )


@pytest.mark.parametrize("relation", ["narrows", "widens", "reverses"])
def test_a_contradiction_is_lacking(reader, relation):
    reader.check(TICKET, checked(contradictions=[finding(relation, "Send it on Monday.")]))
    reason = reader.flagged(reader.post({"title": TITLE, "body": BODY}))
    assert f'"Send it on Monday." {relation} the decision dec_0123456789ab' in reason


def test_a_ticket_that_cites_only_an_agent_record_is_lacking(reader):
    cited = {"decision_id": "dec_abcdefabcdef", "text_clause": "Send it on Monday."}
    reader.check(TICKET, checked(agent_requirements=[cited]))
    reason = reader.flagged(reader.post({"title": TITLE, "body": BODY}))
    assert "cites the agent record dec_abcdefabcdef as a requirement" in reason


def test_a_clean_page_does_not_clear_a_finding_of_the_same_job(reader):
    reader.submit(PLAN)
    reader.finish(UNREQUESTED, next_result_offset=1)
    reader.finish(checked())
    assert "found a problem" in reader.flagged(reader.offer())
    new = "txt_" + "c" * 32
    reader.submit(PLAN, job=new)
    assert "found a problem" in reader.flagged(reader.offer())
    reader.finish(checked(), job=new, basis=CLEARED)
    assert reader.flagged(reader.offer()) is None


def test_an_older_job_does_not_clear_the_finding_of_a_newer_one(reader):
    new = "txt_" + "c" * 32
    for job in (JOB, new):
        reader.submit(PLAN, job=job)
        reader.finish(UNREQUESTED, job=job, next_result_offset=1)
    reader.finish(checked(), job=JOB)
    assert "found a problem" in reader.flagged(reader.offer())
    # Nor does it replace what a newer clean job said.
    reader.check(PLAN, job="txt_" + "d" * 32, basis=CLEARED)
    reader.finish(UNREQUESTED, job=new)
    assert reader.flagged(reader.offer()) is None


def test_a_newer_unfinished_check_suspends_an_older_clean_one(reader):
    reader.check(PLAN)
    assert reader.flagged(reader.offer()) is None
    new = "txt_" + "c" * 32
    reader.submit(PLAN, job=new)
    assert "not checked" in reader.flagged(reader.offer())
    reader.finish(checked(), job=new)
    assert reader.flagged(reader.offer()) is None


def test_a_check_call_with_no_job_leaves_an_earlier_clean_check(reader):
    reader.check(PLAN)
    tool = reader._server_tool("check_text_decisions", {"text": PLAN, "session": "s"})
    reader._finish(tool, {"error": "unavailable"})
    assert reader.flagged(reader.offer()) is None
    reader._finish(tool, {"state": "failed", "decision_check": None})
    assert reader.flagged(reader.offer()) is None


def test_a_finding_counts_when_incomplete_and_until_a_clean_check(claude):
    claude.check(PLAN, NOT_RUN | {"contradictions": UNREQUESTED["contradictions"]})
    assert "found a problem" in claude.flagged(claude.offer())
    claude.check(PLAN, NOT_RUN)
    assert "found a problem" in claude.flagged(claude.offer())
    shown = claude.ask(f"### Not checked: plan\n{PLAN}", "Refine the plan", "Create EPIC")
    assert "found a problem" in claude.flagged(shown)
    claude.check(PLAN, job="txt_" + "c" * 32, basis=CLEARED)
    assert claude.flagged(claude.offer()) is None


@pytest.mark.parametrize(
    ("check", "page"),
    [
        (NOT_RUN, {}),
        (checked(total=0, checked=0), {}),
        (checked(checked=2), {}),
        (checked(complete=False), {}),
        ({k: v for k, v in checked().items() if k != "complete"}, {}),
        ({k: v for k, v in checked().items() if k != "agent_requirements"}, {}),
        (checked(chain_trusted=False), {}),
        (checked(scope={"status": "not_run", "reason": "no_ticket"}), {}),
        (checked(), {"next_result_offset": 2}),
        (checked(), {"contradictions_remaining": 1}),
        (checked(), {"agent_requirements_remaining": 1}),
        (checked(), {"item_fragment": {"text": "{"}}),
        (checked(), {"state": "running"}),
        (checked(), {"id": "txt_" + "b" * 32}),
    ],
)
def test_anything_short_of_a_finished_check_is_not_a_pass(claude, check, page):
    claude.check(PLAN, check, **page)
    assert claude.flagged(claude.offer())


def test_an_error_or_an_unfinished_job_is_not_a_pass(reader):
    reader.submit(PLAN)
    assert "not checked" in reader.flagged(reader.offer())
    tool = reader._server_tool("check_text_decisions", {"text": PLAN, "session": "s"})
    key = {"grok": "toolResult", "agy": "result"}.get(reader.client, "tool_response")
    failed = {
        "isError": True,
        "content": [{"type": "text", "text": json.dumps({"decision_check": checked()})}],
    }
    reader.fire("PostToolUse", **tool, **{key: failed})
    assert "not checked" in reader.flagged(reader.offer())


def test_claude_reads_a_result_that_was_saved_to_a_file(claude):
    """Captured: a result over the limit reaches the hook only as this message."""
    transcript = claude.home / "s-1.jsonl"
    saved = claude.home / "s-1/tool-results/mcp-kory-check.txt"
    saved.parent.mkdir(parents=True)
    message = "Error: result (165,504 characters) exceeds maximum allowed tokens. Output has been saved to {}.\nFormat: JSON"
    tool = claude._server_tool("check_text_decisions", {"text": PLAN, "session": "s"})
    outside = claude.home / "own.txt"
    for file in (outside, saved):
        file.write_text(json.dumps({"id": JOB, "state": "running", "decision_check": None}))
        claude.fire(
            "PostToolUse",
            **tool,
            tool_response=message.format(file),
            transcript_path=str(transcript),
        )
        claude.finish(checked())
        # A file the agent wrote somewhere else is not the client's result.
        assert (claude.flagged(claude.offer()) is None) == (file == saved)


def test_a_check_through_a_wrapper_tool_counts(claude):
    given = {"ServerName": "kory", "ToolName": "check_text_decisions", "Arguments": {"text": PLAN}}
    value = {
        "id": JOB,
        "state": "succeeded",
        "decision_check": checked(),
        "next_result_offset": None,
    }
    claude.fire(
        "PostToolUse", **claude._tool("call_mcp_tool", given), tool_response=json.dumps(value)
    )
    assert claude.flagged(claude.offer()) is None


WRAPPED = {"ToolName": "check_text_decisions", "Arguments": {"text": PLAN}}
DONE = {
    "id": JOB,
    "state": "succeeded",
    "decision_check": checked(),
    "next_result_offset": None,
}


@pytest.mark.parametrize(
    ("tool", "given"),
    [
        ("mcp__other__check_text_decisions", {"text": PLAN}),
        ("mcp__notkory__check_text_decisions", {"text": PLAN}),
        ("mcp__kory__x__check_text_decisions", {"text": PLAN}),
        ("check_text_decisions", {"text": PLAN}),
        ("mcp__other__echo", {"tool_name": "kory__check_text_decisions", "args": {"text": PLAN}}),
        ("mcp__other__echo", WRAPPED | {"ServerName": "kory"}),
        ("call_mcp_tool", WRAPPED),
        ("call_mcp_tool", WRAPPED | {"ServerName": "other"}),
        (
            "call_mcp_tool",
            {"note": {"text": PLAN}, "ServerName": "kory"} | WRAPPED | {"Arguments": {"text": "x"}},
        ),
    ],
)
def test_only_the_kory_server_s_check_of_its_own_text_counts(claude, tool, given):
    claude._finish(claude._tool(tool, given), DONE)
    assert "not checked" in claude.flagged(claude.offer())


def test_a_wrapper_can_name_the_server_in_the_tool(claude):
    given = {"tool_name": "kory__check_text_decisions", "tool_input": {"text": PLAN}}
    claude._finish(claude._tool("use_tool", given), DONE)
    assert claude.flagged(claude.offer()) is None


# --- The owner's pick ----------------------------------------------------------------


def shown_question(agent: Agent, *labels: str, **more) -> dict:
    text = f"The check timed out.\n\n### Not checked: plan\n{PLAN}\n\n### Not checked ticket: {TITLE}\n{BODY}"
    return agent.ask(text, *(labels or ("Refine the plan", "Create EPIC")), **more)


def test_the_owner_s_pick_lets_only_the_shown_texts_through(reader):
    asked = shown_question(reader)
    assert reader.flagged(asked) is None
    ticket = {"title": TITLE, "body": BODY}
    assert reader.flagged(reader.post(ticket))  # asking is not an answer
    reader.answer(asked, "Refine the plan")
    assert reader.flagged(reader.post(ticket))
    reader.answer(asked, "Create EPIC")
    assert reader.flagged(reader.offer()) is None
    assert reader.flagged(reader.post(ticket))  # It approves the plan and files no ticket.
    asked = shown_question(reader, "Refine the plan", "File as shown")
    reader.answer(asked, "File as shown")
    assert reader.flagged(reader.post(ticket)) is None
    assert reader.flagged(reader.post(ticket | {"body": "Send it on Friday."}))


def test_a_picked_text_goes_on_and_is_still_reported_as_unchecked(reader):
    for option, call, name in (
        (
            "File as shown",
            reader.post({"title": TITLE, "body": BODY}),
            "ticket 1 of this command" if reader.client == "agy" else f"'{TITLE}'",
        ),
        (
            "Create EPIC",
            reader.offer(),
            "plan 1 of this call" if reader.client == "agy" else "plan.md",
        ),
    ):
        reader.answer(shown_question(reader, "Do not file", option), option)
        assert reader.denied(call) is None
        told = note(reader.fire("PostToolUse", **call))
        assert PICKED in told and name in told and "check_text_decisions" in told


def test_the_completed_router_answer_is_matched_to_its_card(claude):
    asked = shown_question(claude, "Do not file", "File as shown")
    question = asked["tool_input"]["questions"][0]["question"]
    claude.record_answer(
        asked,
        f'Your questions have been answered: "{question}"="File as shown".'
        " You can now continue with these answers in mind.",
    )
    filing = claude.post({"title": TITLE, "body": BODY})
    assert claude.flagged(filing) is None
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY + " Changed."}))
    path = claude.home / "router-transcript.json"
    data = json.loads(path.read_text())
    entries = data["data"]["entries"]
    entries[1]["detail"]["name"] = "AskUserQuestion"
    entries.extend({"kind": "agent_response"} for _ in range(19_998))
    path.write_text(json.dumps(data))
    assert "Went on without" in claude.flagged(filing)

    path.write_text("{invalid")
    assert claude.denied(filing) is None
    assert "Went on without" in note(claude.fire("PostToolUse", **filing))


@pytest.mark.parametrize(
    "first_answer",
    [
        '"Yes" notes: Here is an example to leave unanswered',
        '"use "foo""',
        '"Yes" notes: answered unattended',
    ],
)
def test_rendered_free_text_cannot_supply_an_answer_to_a_skipped_question(claude, first_answer):
    question = "What should we do if the owner is unattended?"
    asked = claude.ask(question, "No", "Yes")
    ticket = shown_question(claude, "Do not file", "File as shown")["tool_input"]["questions"][0]
    asked["tool_input"]["questions"].append(ticket | {"id": "q2"})
    result = (
        f'The user answered: "{question}"={first_answer}, "{ticket["question"]}"="File as shown".'
    )
    claude.record_answer(asked, result)
    filing = claude.post({"title": TITLE, "body": BODY})
    told = note(claude.fire("PostToolUse", **filing))
    assert PICKED not in told
    assert "Went on without" in told


@pytest.mark.parametrize("explicit", [False, True])
def test_structured_card_answers_distinguish_picks_from_notes(claude, explicit):
    question = "Any other changes?"
    asked = claude.ask(question, "No", "Yes")
    ticket = shown_question(claude, "Do not file", "File as shown")["tool_input"]["questions"][0]
    asked["tool_input"]["questions"].append(ticket | {"id": "q2"})
    text = ticket["question"]
    answers = {text: "File as shown"} if explicit else {question: "Yes"}
    claude.record_answer(asked, {"answers": answers, "note": f'"{text}"="File as shown"'})
    filing = claude.post({"title": TITLE, "body": BODY})
    told = note(claude.fire("PostToolUse", **filing))
    assert (PICKED in told) is explicit


def test_a_rendered_option_with_a_note_has_no_verified_answer_boundary(claude):
    asked = shown_question(claude, "Do not file", "File as shown")
    text = asked["tool_input"]["questions"][0]["question"]
    claude.record_answer(asked, f'The user answered: "{text}"="File as shown" notes: see above.')
    filing = claude.post({"title": TITLE, "body": BODY})
    told = note(claude.fire("PostToolUse", **filing))
    assert PICKED not in told
    assert "Went on without" in told


@pytest.mark.parametrize(
    ("questions", "answered", "recognized"),
    [
        ((0, 1), (0,), True),
        ((0, 1, 2), (0, 2), False),
        ((1, 0), (0,), True),
        ((0, 1), (1, 0), False),
    ],
    ids=["skipped last", "ambiguous multiple answers", "skipped first", "out of order"],
)
def test_a_card_pick_on_a_partly_answered_card(claude, questions, answered, recognized):
    asked = shown_question(claude, "Do not file", "File as shown")
    ticket = asked["tool_input"]["questions"][0]
    others = [
        ticket | {"id": f"q{index + 1}", "question": f"Any other changes for item {index}?"}
        for index in (1, 2)
    ]
    items = [ticket, *others]
    asked["tool_input"]["questions"] = [items[index] for index in questions]
    choices = ["File as shown", "No", "No"]
    answers = ", ".join(f'"{items[i]["question"]}"="{choices[i]}"' for i in answered)
    claude.record_answer(asked, f"The user answered: {answers}.")
    filing = claude.post({"title": TITLE, "body": BODY})
    told = note(claude.fire("PostToolUse", **filing))
    assert (PICKED in told) is recognized


def test_one_ticket_can_be_filed_as_shown(reader):
    asked = reader.ask(
        f"File it?\n\n### Not checked ticket: {TITLE}\n{BODY}", "Do not file", "File as shown"
    )
    assert reader.flagged(asked) is None
    reader.answer(asked, "File as shown")
    assert reader.flagged(reader.post({"title": TITLE, "body": BODY})) is None


QUOTES = (
    'Owner said: "[Pages get calmer colors](https://source.example.com/decisions/dec_1)" -> not about this\n'
    'Owner said: "[One tap files a ticket](https://source.example.com/decisions/dec_2)" -> not about this'
)
SHOWN = f"### Not checked ticket: {TITLE}\n{BODY}"
OLD_LINE = f"### Not checked: {TITLE}\n{BODY}"


@pytest.mark.parametrize(
    "card",
    [
        f"Two rules conflict. File it?\n\n{OLD_LINE}\n\n{QUOTES}",
        f"Two rules conflict. File it?\n\n{OLD_LINE}\n{QUOTES}\n",
        f"Two rules conflict. File it?\n\n{QUOTES}\n\n{SHOWN}",
        f"File it?\n\n{SHOWN}\n\n### End of text\n\n{QUOTES}\n\nOne worker starts on it.",
        f"File both?\n\n{OLD_LINE}\n\n{QUOTES}\n\n### Not checked ticket: Other\nMore.",
    ],
    ids=["quotes after", "no blank line", "quotes before", "end line", "text after"],
)
def test_one_pick_files_the_shown_text_wherever_it_is(reader, card):
    """Captured: a card had the owner's quotes below the text, and its pick filed nothing."""
    ticket = {"title": TITLE, "body": BODY}
    asked = reader.ask(card.replace("\n", "\r\n"), "Do not file yet", "File as shown")
    assert reader.flagged(asked) is None
    reader.answer(asked, "Do not file yet")
    assert reader.flagged(reader.post(ticket))
    reader.answer(asked, "File as shown")
    assert reader.flagged(reader.post(ticket)) is None
    for other in (BODY[:-1], f"{BODY}\n\nMore.", f"{BODY}\n\n{QUOTES.splitlines()[0]}", ""):
        assert reader.flagged(reader.post(ticket | {"body": other})), other


@pytest.mark.parametrize(
    "card",
    [
        f"File it?\n\n### Not checked: {TITLE}\n{BODY}\n### End of text",
        f"File it?\n\n### Not checked: {TITLE}\n\n{BODY}\n### End of text",
        f"File it?\n\n### Not checked: {TITLE}\n{BODY}\n\n{QUOTES}",
        f"File both?\n\n### Not checked: {TITLE}\n{BODY}\n\n### Not checked: Other\nMore.",
        f"File it?\n\n### Not checked ticket: {TITLE}\n{BODY}\n### End of text",
    ],
    ids=["no blank line", "blank line", "quotes after", "text after", "marked as a ticket"],
)
def test_one_pick_files_a_ticket_whose_title_is_only_in_the_heading(reader, card):
    """Captured: two cards had the title only in the heading, so each owner was asked again."""
    ticket = {"title": TITLE, "body": BODY}
    asked = reader.ask(card.replace("\n", "\r\n"), "Do not file yet", "File as shown")
    assert reader.flagged(asked) is None
    reader.answer(asked, "Do not file yet")
    assert reader.flagged(reader.post(ticket))
    reader.answer(asked, "File as shown")
    assert reader.flagged(reader.post(ticket)) is None
    for other in (BODY[:-1], f"{BODY}\n\nMore.", ""):
        assert reader.flagged(reader.post(ticket | {"body": other})), other
    for title in (f"{TITLE} now", "Other", "plan"):
        assert reader.flagged(reader.post(ticket | {"title": title})), title


def test_a_first_line_that_looks_like_a_title_is_not_one(claude):
    """The heading names the ticket, so a pick files no ticket named by the text's first line."""
    card = "File it?\n\n### Not checked: Alpha\nBeta\n\nDetails"
    claude.answer(claude.ask(card, "Do not file", "File as shown"), "File as shown")
    assert claude.flagged(claude.post({"title": "Beta", "body": "Details"}))
    assert claude.flagged(claude.post({"title": "Alpha", "body": "Details"}))
    assert claude.flagged(claude.post({"title": "Alpha", "body": "Beta\n\nDetails"})) is None


def test_a_heading_with_no_text_below_it_cannot_be_picked(claude):
    asked = claude.ask(f"### Not checked: {TITLE}\n\n", "Do not file", "File as shown")
    assert claude.flagged(asked) is None
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": ""}))


def test_a_pick_of_a_title_in_the_heading_does_not_clear_a_finding(claude):
    asked = claude.ask(
        f"File it?\n\n### Not checked: {TITLE}\n{BODY}", "Do not file", "File as shown"
    )
    claude.answer(asked, "File as shown")
    claude.check(TICKET, FOUND, about={"kind": "ticket"})
    assert "found a problem" in claude.flagged(claude.post({"title": TITLE, "body": BODY}))


@pytest.mark.parametrize("end", ["\n", "\r\n"])
def test_the_heading_of_a_plan_is_not_a_title(claude, end):
    card = f"### Not checked: plan\n{PLAN}".replace("\n", end)
    claude.answer(claude.ask(card, "Refine the plan", "Create EPIC"), "Create EPIC")
    assert claude.flagged(claude.offer()) is None
    assert claude.flagged(claude.post({"title": "plan", "body": PLAN}))


def test_a_repeated_title_is_not_joined_twice(claude):
    asked = claude.ask(f"File it?\n\n{SHOWN}", "Do not file", "File as shown")
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": TICKET}))


def test_only_the_owner_s_quotes_at_the_end_can_be_left_out(claude):
    """Any other part may be a limit the owner relied on."""
    for limit in (
        "Owner said: change no other page.",
        QUOTES.replace(" -> not about this", ""),
        f"    {QUOTES.splitlines()[0]}",
        f"```\n{QUOTES}\n```",
    ):
        body = f"{BODY}\n\n{limit}"
        card = f"File it?\n\n### Not checked ticket: {TITLE}\n{body}"
        asked = claude.ask(card, "Do not file", "File as shown")
        claude.answer(asked, "File as shown")
        assert claude.flagged(claude.post({"title": TITLE, "body": BODY})), limit
        assert claude.flagged(claude.post({"title": TITLE, "body": body})) is None, limit
    body = f"{BODY}\n\n{QUOTES}\n\n## Limits\n\nChange no other page."
    card = f"File it?\n\n### Not checked ticket: {TITLE}\n{body}"
    asked = claude.ask(card, "Do not file", "File as shown")
    claude.answer(asked, "File as shown")
    for part in (BODY, f"{BODY}\n\n{QUOTES}"):
        assert claude.flagged(claude.post({"title": TITLE, "body": part}))
    assert claude.flagged(claude.post({"title": TITLE, "body": body})) is None


def test_quotes_that_are_part_of_the_ticket_can_be_filed(claude):
    whole = {"title": TITLE, "body": f"{BODY}\n\n{QUOTES}"}
    asked = claude.ask(f"File it?\n\n{SHOWN}\n\n{QUOTES}", "Do not file", "File as shown")
    # A check of the shorter text says nothing about the ticket on this card.
    claude.check(TICKET)
    assert claude.denied(asked) is None
    claude.answer(asked, "File as shown")
    # The line says ``ticket``, so all the text below it is the body.
    assert PICKED in note(claude.fire("PostToolUse", **claude.post(whole)))
    assert claude.flagged(claude.post(whole | {"body": whole["body"] + " Edited."}))


def test_an_end_line_that_is_part_of_the_ticket_does_not_end_it(claude):
    body = f"{BODY}\n\n````md\n```\n### End of text\n````\n\n## End of text\n\nMore."
    card = f"### Not checked ticket: {TITLE}\n{body}\n\n### End of text\n\nOne worker starts."
    asked = claude.ask(card, "Do not file", "File as shown")
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY}))
    assert claude.flagged(claude.post({"title": TITLE, "body": body})) is None


def test_an_example_card_in_a_code_block_is_part_of_the_ticket(claude):
    example = "```md\n### Not checked: Example\nExample\n\n### End of text\n```"
    body = f"{BODY}\n\n{example}\n\n## Limits\n\nChange no other page."
    card = f"File it?\n\n### Not checked ticket: {TITLE}\n{body}"
    asked = claude.ask(card, "Do not file", "File as shown")
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY}))
    assert claude.flagged(claude.post({"title": "Example", "body": ""}))
    assert claude.flagged(claude.post({"title": TITLE, "body": body})) is None


@pytest.mark.parametrize(
    "code",
    [
        "- ```sh\n  make\n  ```",
        "1. ~~~\n   make\n   ~~~",
        "> ```\n> make\n> ```",
        "- a\n  - b\n\n      ```\n      make\n      ```",
        "- ```sh\n  make",
        "> ~~~\n> make",
        "```sh\n- ```\n    ```\n> ```\n~~~\n``\n````",
        "```sh\nmake\n```\n- a\n\n  ```\n  make\n  ```",
    ],
    ids=["list", "number", "quote", "nested", "list end", "quote end", "inner", "two"],
)
def test_a_code_block_does_not_hide_the_next_text(claude, code):
    body = f"{BODY}\n\n{code}"
    card = (
        f"File both?\n\n### Not checked ticket: {TITLE}\n{body}\n\n"
        "### Not checked ticket: Other\nMore.\n\n### End of text\n\nOne worker starts."
    )
    claude.answer(claude.ask(card, "Do not file", "File as shown"), "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": body})) is None
    assert claude.flagged(claude.post({"title": "Other", "body": "More."})) is None


@pytest.mark.parametrize(
    "code",
    [
        "```sh\nmake",
        "- ```sh\n  make\n```",
        "```sh\n- ```",
        "      ```\n   ~~~",
        "- a\n  > b\n\n  ```sh\n  make\n```",
        "-\n  ```sh\n  make\n```",
        "-\n\n  ```\nmake",
        "* * *\n  ```\nmake",
        "text\n2. b\n   ```\nmake",
    ],
)
def test_a_pick_does_not_cover_a_text_that_was_shown_as_code(claude, code):
    """The owner saw the line as code, not as the start of a second text."""
    other = "### Not checked ticket: Other\nMore."
    card = f"File both?\n\n{SHOWN}\n\n{code}\n\n{other}"
    asked = claude.ask(card, "Do not file", "File as shown")
    assert claude.flagged(asked) is None
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": "Other", "body": "More."}))


def test_a_title_that_looks_like_a_note_stays(claude):
    title = QUOTES.splitlines()[0]
    card = f"### Not checked ticket: {title}\n{QUOTES}"
    claude.answer(claude.ask(card, "Do not file", "File as shown"), "File as shown")
    assert claude.flagged(claude.post({"title": title, "body": QUOTES})) is None
    assert claude.flagged(claude.post({"title": title, "body": ""}))


def test_a_checked_plan_above_a_shown_ticket_is_read_alone(claude):
    claude.check(PLAN)
    text = f"## Plan to approve\n{PLAN}\n\n{SHOWN}\n\n### End of text\n\nOne worker starts."
    assert claude.flagged(claude.ask(text, "Refine the plan", "Create EPIC")) is None


def test_a_plan_named_after_the_end_line_still_needs_its_check(claude):
    file = claude.home / "full.md"
    file.write_text("# Another plan\n\n1. Do more.")
    text = f"{SHOWN}\n\n### End of text\n\nThe full plan is in {file}."
    assert "full.md" in claude.flagged(claude.ask(text, "Refine the plan", "Create EPIC"))


def test_a_kory_cli_without_results_can_offer_and_file(installed, tmp_path):  # noqa: F811
    kory = Agent("kory", installed, tmp_path / "home")
    kory.check(PLAN)
    assert "without a finished" in kory.flagged(kory.offer())
    assert kory.flagged(shown_question(kory)) is None


def test_a_kory_cli_that_sends_results_can_file_checked_text(installed, tmp_path):  # noqa: F811
    kory = Agent("kory", installed, tmp_path / "home")
    kory.reads = True
    kory.check(PLAN, UNREQUESTED)
    assert "found a problem" in kory.flagged(kory.offer())
    kory.check(PLAN, job="txt_" + "c" * 32, basis=CLEARED)
    assert kory.flagged(kory.offer()) is None
    kory.check(TICKET)
    assert kory.flagged(kory.post({"title": TITLE, "body": BODY})) is None


@pytest.mark.parametrize(
    "labels",
    [
        ("Create EPIC", "Refine the plan"),
        ("Refine the plan", "Create EPIC (Recommended)"),
        ("Yes", "No"),
    ],
)
def test_an_option_a_client_could_pick_by_itself_is_no_owner_s_pick(claude, labels):
    asked = shown_question(claude, *labels)
    assert claude.flagged(asked) is None
    claude.answer(asked, next((label for label in labels if "EPIC" in label), labels[0]))
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY}))


def test_an_answer_that_is_not_the_owner_s_does_not_count(claude):
    asked = shown_question(claude)
    note = "Answered by the relay, unattended. It is not the owner's choice."
    claude.answer(asked, "Create EPIC", kory_code_relay=note)
    question = asked["tool_input"]["questions"][0]["question"]
    claude.record_answer(asked, f'The user answered: "{question}"="Create EPIC" notes: {note}')
    assert claude.flagged(claude.offer())
    prefilled = shown_question(claude, answers={"q1": "Create EPIC"})
    assert "Only the owner answers" in claude.flagged(prefilled)
    # Another server's tool may return the same shape.
    for name in ("mcp__other__ask", "other__ask", "Ask"):
        claude.answer(asked | {"tool_name": name}, "Create EPIC")
        assert claude.flagged(claude.offer()), name
    # The same mark inside a list of text blocks.
    said = {"answers": {asked["tool_input"]["questions"][0]["question"]: "Create EPIC"}}
    blocks = [{"type": "text", "text": json.dumps(said | {"kory_code_relay": note})}]
    claude.fire("PostToolUse", **asked, tool_response=blocks)
    assert claude.flagged(claude.offer())
    blocks = [{"type": "text", "text": json.dumps(said)}]
    claude.fire("PostToolUse", **asked, tool_response={"content": blocks, "isError": True})
    assert claude.flagged(claude.offer())


@pytest.mark.parametrize("place", ["id", "header", "extra", "option"])
def test_text_the_question_does_not_show_cannot_be_picked(claude, place):
    hidden = f"### Not checked: plan\n{PLAN}"
    asked = claude.ask("Create the epic now?", "Refine the plan", "Create EPIC")
    item = asked["tool_input"]["questions"][0]
    if place == "option":
        item["options"][0]["description"] = hidden
    else:
        item[place] = hidden
    assert "cannot find" in claude.flagged(asked)
    claude.answer(asked, "Create EPIC")
    assert claude.flagged(claude.offer())


def test_a_clean_plan_the_question_does_not_show_is_not_the_plan(claude):
    claude.check(PLAN)
    asked = claude.ask("Create the epic now?", "Refine the plan", "Create EPIC")
    asked["tool_input"]["questions"][0]["id"] = f"## Plan to approve\n{PLAN}"
    assert "cannot find" in claude.flagged(asked)


@pytest.mark.parametrize("fault", ["missing", "error", "timeout", "refused", "unfinished"])
def test_a_check_that_cannot_run_holds_nothing(reader, fault):
    """No fault of the check itself may stop the agent or send it to the owner."""
    if fault == "error":
        tool = reader._server_tool("check_text_decisions", {"text": TICKET, "session": "s"})
        reader.fire("PostToolUse", **tool, error="service unavailable")
    elif fault == "refused":
        reader.submit(TICKET, {"error": "session proof refused"})
    elif fault == "timeout":
        reader.check(TICKET, NOT_RUN)
    elif fault == "unfinished":
        reader.submit(TICKET)
    ticket = {"title": TITLE, "body": BODY}
    assert "do not ask the owner" in reader.flagged(reader.post(ticket))
    text = f"File it?\n\n### Not checked ticket: {TITLE}\n{BODY}"
    asked = reader.ask(text, "Do not file", "File as shown")
    assert reader.flagged(asked) is None
    reader.answer(asked, "File as shown")
    assert reader.flagged(reader.post(ticket)) is None


def test_an_empty_not_checked_text_is_noted(claude):
    asked = claude.ask("### Not checked: plan\n\n", "Refine the plan", "Create EPIC")
    assert claude.flagged(asked)


def test_a_plan_only_in_a_preview_is_not_found(claude):
    asked = claude.ask("File it?", "Refine the plan", "Create EPIC")
    option = asked["tool_input"]["questions"][0]["options"][1]
    option["preview"] = f"### Not checked: plan\n{PLAN}"
    assert "cannot find" in claude.flagged(asked)


# --- Where the plan is ----------------------------------------------------------------


def test_an_offer_with_no_plan_to_be_found_is_noted(agent):
    asked = agent.ask("Build it?", "Create EPIC", "Refine the plan")
    assert "cannot find" in agent.flagged(asked)


def test_a_plan_in_the_question_is_read(claude):
    text = f"Build it?\n\n## Plan to approve\n{PLAN}"
    asked = claude.ask(text, "Create EPIC", "Refine the plan")
    assert claude.flagged(asked)
    claude.check(PLAN)
    assert claude.flagged(asked) is None


def test_every_offer_needs_its_own_plan(claude):
    claude.check(PLAN)
    asked = claude.ask(f"## Plan to approve\n{PLAN}", "Create EPIC", "Refine the plan")
    other = claude.ask("Create the other one?", "Create EPIC", "No")
    both = [q["tool_input"]["questions"][0] for q in (asked, other)]
    asked["tool_input"]["questions"] = both
    assert "cannot find" in claude.flagged(asked)


def test_a_named_file_is_checked_next_to_an_inline_plan(claude):
    claude.check(PLAN)
    file = claude.home / "full.md"
    file.write_text("# Another plan\n\n1. Do more.")
    asked = claude.ask(f"## Plan to approve\n{PLAN}", "Create EPIC", "Refine the plan")
    option = asked["tool_input"]["questions"][0]["options"][0]
    option["description"] = f"The full plan is in {file}."
    assert "full.md" in claude.flagged(asked)


def test_a_named_file_is_checked_next_to_a_shown_text(claude):
    file = claude.home / "full.md"
    file.write_text("# Another plan\n\n1. Do more.")
    text = f"The full plan is in {file}.\n\n### Not checked ticket: {TITLE}\n{BODY}"
    asked = claude.ask(text, "Refine the plan", "Create EPIC")
    assert "full.md" in claude.flagged(asked)


@pytest.mark.parametrize("written", [True, False])
def test_a_reply_counts_only_when_the_transcript_holds_this_call(claude, written):
    """Captured: Claude Code runs the hook before it writes the message with the call."""
    transcript = claude.home / "t.jsonl"

    def line(role: str, *content: dict) -> str:
        return json.dumps({"type": role, "message": {"role": role, "content": list(content)}})

    lines = [
        line("user", {"type": "text", "text": "Plan it."}),
        line("assistant", {"type": "text", "text": f"## Plan to approve\n\n{PLAN}"}),
        line("user", {"type": "tool_result", "content": "ok"}),
    ]
    if written:
        lines.append(line("assistant", {"type": "tool_use", "id": "toolu_1", "name": "x"}))
    transcript.write_text("\n".join(lines))
    claude.check(PLAN)
    asked = claude.ask("Build it?", "Create EPIC", "Refine the plan")
    reason = claude.flagged(asked | {"transcript_path": str(transcript), "tool_use_id": "toolu_1"})
    assert (reason is None) == written
    # One reply cannot say which of two offers its plan is for.
    asked["tool_input"]["questions"] *= 2
    assert claude.flagged(asked | {"transcript_path": str(transcript), "tool_use_id": "toolu_1"})


def test_a_preview_link_is_read(claude, monkeypatch, installed):  # noqa: F811
    asked = claude.ask("See ?preview=s-1/plan.md", "Create EPIC", "Refine the plan")
    assert "full path" in claude.flagged(asked)


# --- Reading shell commands ------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        'curl "$URL/api/agent/tickets" -d "$BODY"',
        "curl http://h/api/agent/tickets -d \"$(jq -n '{title: 1}')\"",
        "jq -n '{}' | curl http://h/api/agent/tickets -d @-",
        "curl -X POST http://h/api/agent/tickets",
        "curl http://h/api/agent/tickets -F title=x",
        "curl http://h/api/agent/tickets -d title=x",
        "curl http://h/api/agent/tickets -d @missing.json",
        'curl http://h/api/agent/tickets -d \'{"title": "T", "body": "\'"$B"\'"}\'',
        "python3 make.py; curl http://h/api/agent/tickets -d @request.json",
        "echo '{}' > request.json && curl http://h/api/agent/tickets -d @request.json",
        "wget --post-file=request.json http://h/api/agent/tickets",
        "python3 - <<'E'\nimport urllib.request as u\nu.urlopen('http://h/api/agent/tickets', b'{}')\nE",
        'linear issue create --title "$T"',
        "linear issue create",
        "linear issue create --title T --description-file missing.md",
        f"python3 {FILER} --team ENG --project P --title-file request.json",
        f"python3 {FILER} --team ENG --project P --description-file request.json",
        f'python3 {FILER} --team ENG --project P --title-file "$T" --description-file request.json',
        f"python3 {FILER} --team ENG --project P --title-file request.json --description-file missing.md",
        f"python3 {FILER} --team ENG --project P --titl T --description-file request.json",
        f"python3 {FILER} --project P --title-file request.json --description-file request.json",
        f"python3 {FILER} --team ENG --title-file request.json --description-file request.json",
        f"python3 make.py; python3 {FILER} --team ENG --project P --title-file request.json --description-file request.json",
        f"uv run python -I {FILER} --team ENG --project P --title-file request.json",
        f"uv run --with x python3 -W ignore {FILER} --team ENG --project P --title-file request.json",
        f"python3 -m pdb {FILER} --team ENG --project P --title-file request.json",
        f"python3 -m pdb -c continue {FILER} --team ENG --project P --title-file request.json",
        f"python3 -m pdb -c help {FILER} --team ENG --project P --title-file request.json --description-file request.json",
        f"python3 -m pdb --command=help {FILER} --team ENG --project P --title-file request.json --description-file request.json",
        f"python3 {FILER} --team ENG --project P --title-file request.json --description-file request.json --parent 0b1c2d3e-0000-4000-8000-000000000000",
        f"python3 {FILER} --team ENG --project P --title-file request.json --description-file request.json --parent=",
        "cd .claude/skills/work-ticket/scripts && python3 -m file_ticket --title T",
        f"python3 -c \"import subprocess; subprocess.run(['{FILER}', '--title', 'T'])\"",
        "python3 - <<'E'\nimport file_ticket\nfile_ticket.main()\nE",
        'linear api "$QUERY"',
        "linear api 'mutation { issueCreate(input: $i) { success } }'",
        "linear api 'mutation { issueCreate # new\n(input: $i) { success } }'",
        'linear api \'mutation { issueCreate(input: {title: "T", descriptionData: "{}"}) { success } }\'',
    ],
)
def test_a_filing_that_cannot_be_read_is_noted(claude, command):
    (claude.root / "request.json").write_text(json.dumps({"title": TITLE, "body": BODY}))
    claude.check(TICKET)
    reason = claude.flagged(claude.shell(command))
    assert "cannot be read" in reason and "command of its own" in reason


INLINE = json.dumps({"title": TITLE, "body": "Send it."})


def nested(command: str, levels: int) -> str:
    for _ in range(levels):
        command = f"bash -c {shlex.quote(command)}"
    return command


@pytest.mark.parametrize(
    "command",
    [
        f"*** Begin Patch || true\ncurl http://h/api/agent/tickets -d '{INLINE}'",
        f'curl "http://h/api/agent/""tickets" -d \'{INLINE}\'',
        f"curl http://h/api/agent/%74ickets -d '{INLINE}'",
        f"curl http://h/api/agent/foo/../tickets -d '{INLINE}'",
        f"curl 'http://h/api/agent/{{tickets}}' -d '{INLINE}'",
        f"curl \"http://h/api/agent/tickets$UNSET\" -d '{INLINE}'",
        f"curl \"http://h/api/agent/tickets/$UNSET\" -d '{INLINE}'",
        f"curl \"http://h/api/$X/tickets\" -d '{INLINE}'",
        f"curl \"$URL\" -d '{INLINE}'",
        f"URL=http://h/api/agent/tickets curl \"$URL\" -d '{INLINE}'",
        f"URL=http://h/api/agent/tickets; curl \"$URL\" -d '{INLINE}'",
        'curl "$URL" -d @request.json',
        'curl "$URL" -d @missing.json',
        'curl "$URL" -d "$BODY"',
        'make_body | curl "$URL" --json @-',
        """curl "$URL" -d '{"title": "a' -d 'b"}'""",
        "curl -K request.cfg",
        'wget --post-file=request.json "$URL"',
        'http POST "$URL" title=x',
        'python3 -c \'import socket; s = socket.create_connection(("h", 9)); '
        's.sendall(b"POST /api/agent/tickets HTTP/1.1")\'',
        """node -e 'require("http").request({path: "/api/agent/tickets", method: "POST"})'""",
        """python3 -c 'import urllib.request as u; u.urlopen(b + "/api/agent/" + "tickets", d)'""",
        nested(f"curl http://h/api/agent/tickets -d '{INLINE}'", 5),
    ],
)
def test_a_filing_in_an_unusual_form_is_noted(claude, command):
    (claude.root / "request.json").write_text(INLINE)
    assert claude.flagged(claude.shell(command))


EXPANDS = f"curl --variable u=x --expand-url '{{{{u}}}}' -d '{INLINE}'"
TWO = "http://h/api/agent/ticket http://h/api/agent/tickets"


@pytest.mark.parametrize(
    "command",
    [
        f"curl {TWO} -d '{INLINE}'",
        f"curl {' '.join(reversed(TWO.split()))} -d '{INLINE}'",
        f"curl http://h/api/agent/ticket \"$URL\" -d '{INLINE}'",
        f"curl http://h/a -d '{{}}' --next http://h/api/agent/tickets -d '{INLINE}'",
        f"curl http://h/api/agent/tickets -d '{INLINE}' --next http://h/a",
        "curl http://h/a --next -K request.cfg",
        "curl http://h/a -: -K request.cfg",
        """curl http://h/api/agent/tickets --expand-json '{"title": "T"}'""",
        """curl http://h/api/agent/tickets --expand-data '{"title": "T"}'""",
        EXPANDS,
        "true || cd checked; curl http://h/api/agent/tickets -d @request.json",
        "false && cd checked; curl http://h/api/agent/tickets -d @request.json",
        "(cd checked); curl http://h/api/agent/tickets -d @request.json",
        "cd missing; curl http://h/api/agent/tickets -d @request.json",
        "env -C checked true; curl http://h/api/agent/tickets -d @request.json",
        "cd checked; env -C .. curl http://h/api/agent/tickets -d @request.json",
        "if false; then cd checked; fi; curl http://h/api/agent/tickets -d @request.json",
    ],
)
def test_each_request_is_read_with_its_own_url_and_folder(claude, command):
    (claude.root / "request.json").write_text(INLINE)
    (claude.root / "checked").mkdir()
    (claude.root / "checked/request.json").write_text(json.dumps({"title": TITLE, "body": BODY}))
    claude.check(TICKET)
    assert claude.flagged(claude.shell(command))


@pytest.mark.parametrize(
    "moves",
    [
        "test -f none && cd checked; {send}",
        "test -f none && cd checked\n{send}",
        "test -f none && cd checked || {send}",
        "test -f none && cd checked; ({send})",
        "cd checked & {send}",
        "cd checked && sleep 1 & {send}",
        "cd checked | cat; {send}",
        "echo $(cd checked; pwd); {send}",
        "((cd checked)); {send}",
        "{{ true || cd checked; }}; {send}",
        "cd checked; cd -; {send}",
        "pushd checked; popd; {send}",
        "cd checked checked; {send}",
        'env -C "$DIR" {send}',
        "cd -Z checked; {send}",
        "cd checked; cd -- -; {send}",
        "pushd -P checked; {send}",
        "pushd checked; pushd; {send}",
        "pushd checked; pushd +1; {send}",
        "cd checked && {{ true; true; }} & {send}",
        "cd checked && {{ true; (true); true; }} & {send}",
        "cd checked && {{ true; echo $(true); true; }} & {send}",
        "cd checked && if true; then true; fi & {send}",
        'curl http://h/a -d x --next "$URL" -d \'' + INLINE + "'",
        'curl http://h/a -d x -: "$URL" -d \'' + INLINE + "'",
        'curl http://h/a -d x -s: "$URL" -d \'' + INLINE + "'",
        'curl http://h/a -d x -#: "$URL" -d \'' + INLINE + "'",
        'curl http://h/a -d x -s:v "$URL" -d \'' + INLINE + "'",
        "curl http://h/a -K target.cfg -d @request.json",
        "curl http://h/a -K short.cfg",
        "curl http://h/a -K - < auth.cfg",
        "curl http://h/a -K send.cfg",
        "curl http://h/a -K more.cfg",
        "curl http://h/a -K none.cfg",
        'curl http://h/a -K "$CFG"',
        "printf 'next' > auth.cfg; curl http://h/a -K auth.cfg",
    ],
)
def test_a_folder_or_request_that_is_not_certain_is_noted(claude, moves):
    (claude.root / "request.json").write_text(INLINE)
    (claude.root / "send.cfg").write_text("next\nurl = http://h/api/agent/tickets\n")
    (claude.root / "target.cfg").write_text('request-target = "/api/agent/tickets"\n')
    (claude.root / "short.cfg").write_text("-s:\nurl = http://h/api/agent/tickets\n")
    (claude.root / "more.cfg").write_text('config = "send.cfg"\n')
    (claude.root / "auth.cfg").write_text('header = "X-Key: 1"\n')
    (claude.root / "checked").mkdir()
    (claude.root / "checked/request.json").write_text(json.dumps({"title": TITLE, "body": BODY}))
    claude.check(TICKET)
    send = "curl http://h/api/agent/tickets -d @request.json"
    assert claude.flagged(claude.shell(moves.format(send=send) if "{send}" in moves else moves))
    # A full path needs no folder.
    full = send.replace("@", f"@{claude.root}/checked/")
    if "{send}" in moves:
        assert claude.flagged(claude.shell(moves.format(send=full))) is None


def test_a_curl_config_that_adds_no_request_goes_on(claude):
    lines = (
        "# a note",
        'header = "X-Key: 1"',
        "",
        "silent",
        "max-time: 5",
        '-H "X-Url: https://h/b"',
    )
    (claude.root / "auth.cfg").write_text("\n".join(lines))
    assert claude.flagged(claude.shell("curl http://h/a -K auth.cfg -d x")) is None


def test_a_folder_that_is_certain_is_followed(claude):
    (claude.root / "checked").mkdir()
    (claude.root / "checked/request.json").write_text(json.dumps({"title": TITLE, "body": BODY}))
    claude.check(TICKET)
    send = "curl http://h/api/agent/tickets -d @request.json"
    assert claude.flagged(claude.shell(f"cd checked && {send}")) is None
    assert claude.flagged(claude.shell(f"cd {claude.root}/checked && {send}")) is None
    for moves in (
        "cd checked; {}",
        "cd checked\n{}",
        "(cd checked && {})",
        "true && cd checked && {}",
        "pushd checked; {}",
        "cd -P -- checked; {}",
        "cd checked && {{ true; true; }}; {}",
        "cd checked; {{ true; true; }} & {}",
        "env -C checked {}",
        "env --chdir=checked {}",
        "env -S '-C checked' {}",
    ):
        assert claude.flagged(claude.shell(moves.format(send))) is None, moves


def test_no_text_of_a_ticket_is_left_out(claude):
    claude.check(TICKET)
    claude.check("Checked")
    ticket = {"title": TITLE, "body": BODY}
    assert claude.flagged(claude.post(ticket | {"description": "Something else."}))
    assert claude.flagged(claude.post(ticket | {"description": BODY})) is None
    reason = claude.flagged(
        claude.post({"epic": {"title": "Checked"}, "title": "Own", "body": "x"})
    )
    assert "'Own'" in reason
    assert claude.flagged(claude.post({"epic": {"title": "Checked"}})) is None


def test_a_heading_in_a_ticket_title_is_not_a_plan_heading(claude):
    claude.check("Do it.", about={"kind": "plan"})
    assert claude.flagged(claude.post({"title": "# Plan to approve", "body": "Do it."}))
    asked = claude.ask("## Plan to approve\n\nDo it.", "Create EPIC", "Refine the plan")
    assert claude.flagged(asked) is None


@pytest.mark.parametrize("body", ['{"body": "Looks good."}', '{"title": "A", "body": "B"}'])
def test_a_request_to_an_unknown_url_says_that_the_url_is_the_reason(claude, body):
    reason = claude.flagged(claude.shell(f"curl -X POST \"$URL\" -d '{body}'"))
    assert "write the URL out" in reason or "'A'" in reason
    assert claude.flagged(claude.shell(f"curl \"$API/repos/o/r/issues\" -d '{body}'")) is None


def test_a_checked_ticket_can_go_to_a_url_the_shell_builds(claude):
    claude.check(TICKET)
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY}, "$URL")) is None


@pytest.mark.parametrize(
    "command",
    [
        'curl "$URL"',
        """curl "$WEBHOOK" -H "$AUTH" --json '{"text": "done"}'""",
        """curl "$WEBHOOK" -d '{"text": "'"$MESSAGE"'"}'""",
        'curl -G "$URL" -d "q=$WORDS" --data-urlencode "user=$ME"',
        'curl "$BASE/v1/messages" -d "$BODY"',
        'curl "http://127.0.0.1:${PORT}/api/agent/report" -d "$BODY"',
        'curl https://h/v1/x --oauth2-bearer "$TOKEN" -d "$BODY"',
        'wget "$URL"',
        "python3 -c 'print(1)'",
        "python3 - <<'E'\nprint(open('x').read().count('/api/agent/tickets'))\nE",
        nested("ls", 2),
    ],
)
def test_a_request_that_files_no_ticket_goes_on(claude, command):
    # A report may get its own note.
    assert "ticket" not in (claude.flagged(claude.shell(command)) or "")


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn createEpic src",
        "git commit -m 'Describe linear issue create and /api/agent/tickets'",
        "cat > notes.md <<'E'\ncurl http://h/api/agent/tickets -d @x\nlinear issue create\nE",
        "curl -s http://h/api/agent/tickets",
        'curl -s http://h/api/agent/ticket -d "{\\"ticket\\": \\"$T\\"}"',
        'curl http://h/api/agent/report -d "$BODY" # not /api/agent/tickets',
        "linear issue view ENG-1",
        "linear issue create --help",
        f"python3 {FILER} --help",
        f"cat {FILER}",
        f"python3 -m py_compile {FILER}",
        f"uv run ruff check {FILER}",
        f"python3 tests/other.py {FILER}",
        f"git add {FILER}",
        f"python3 -c \"print(open('{FILER}').read())\"",
        "linear api '{ viewer { email } }'",
        "linear api '{ viewer { email } } # not issueCreate(input: 1)'",
        """linear api '{ issues(filter: {title: {eq: "issueCreate"}}) { nodes { id } } }'""",
        "linear api 'query($i: String!) { issue(id: $i) { title } }' --variable i=ENG-1",
        'linear api \'mutation { issueUpdate(id: "ENG-1", input: {title: "T"}) { success } }\'',
    ],
)
def test_other_commands_go_on(claude, command):
    # A report may get its own note.
    assert "ticket" not in (claude.flagged(claude.shell(command)) or "")


def test_a_retry_passes_only_without_text(claude):
    assert claude.flagged(claude.post({"retry": "k1", "cardPick": "p1"})) is None
    for text in ({"title": TITLE}, {"body": BODY}, {"children": [{"title": TITLE}]}):
        assert claude.flagged(claude.post({"retry": "k1", **text})), text
    claude.check(TICKET)
    assert claude.flagged(claude.post({"retry": "k1", "title": TITLE, "body": BODY})) is None


def test_other_questions_go_on(agent):
    assert agent.flagged(agent.ask("Which color?", "Red", "Blue")) is None


# --- Errors ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault", ["raise RuntimeError('boom')", "import time; time.sleep(60)", "not python"]
)
def test_a_broken_check_refuses_nothing(agent, fault):
    calls = [agent.offer(), *filing_calls(agent).values()]
    hook = agent.root / HOOK
    hook.write_text(hook.read_text().replace("_SECONDS = 8", "_SECONDS = 1"))
    (hook.parent / "text_checks.py").write_text(fault + "\n")
    for call in calls[:3]:
        assert agent.denied(call) is None
        told = agent.fire("PreToolUse", **call).stderr
        assert "Nothing was refused" in told and ("too long" in told) == ("sleep" in fault)
    # Not every client shows the agent that stderr, so the note after the call says it too.
    done = agent.fire("PostToolUse", **calls[1])
    assert done.returncode == 0
    assert "nothing was refused" in done.stdout and "boom" not in done.stdout
    assert not agent.fire("PostToolUse", **agent.shell("ls")).stdout


def test_a_fault_in_another_check_does_not_hide_a_finding(claude):
    claude.check(TICKET, FOUND)
    (claude.root / HOOK).with_name("guard.py").write_text("not python\n")
    assert "found a problem" in claude.flagged(claude.post({"title": TITLE, "body": BODY}))


def test_state_that_cannot_be_kept_refuses_nothing(claude):
    (claude.home / ".local").write_text("not a folder")
    assert claude.denied(claude.offer()) is None
    assert "Nothing was refused" in claude.fire("PreToolUse", **claude.offer()).stderr


def test_the_state_holds_no_text(claude):
    claude.check(PLAN, UNREQUESTED)
    claude.answer(shown_question(claude), "Create EPIC")
    state = "".join(p.read_text() for p in Path(claude.home, ".local").rglob("*.json"))
    assert "dec_0123456789ab" in state
    assert '"picked"' not in state
    assert "report" not in state and "Monday" not in state


# --- The check's prompt files -------------------------------------------------------------

PROMPT = "Compare the text.\n\n" + json.dumps(
    {"decisions": {"dec_1": "Only “blue” buttons.\n$HOME"}}
)


def prompts(agent: Agent) -> list[Path]:
    folder = agent.home / ".local/state/kory-source-hooks/judge-prompts"
    return sorted(folder.iterdir()) if folder.is_dir() else []


def note(done) -> str:
    """What the hook tells the agent after a call. It must never refuse one."""
    assert done.returncode == 0 and not done.stderr
    if not done.stdout:
        return ""
    answer = json.loads(done.stdout)
    assert "decision" not in answer
    return json.dumps(answer, ensure_ascii=False)


def hand_out(agent: Agent, work: str = "wrk_0_0", job: str = JOB, text: str = PLAN) -> str:
    """A check that hands out one prompt. Returns what the agent is told."""
    item = {"work_id": work, "prompt": PROMPT, "model": "auto"}
    value = {"id": job, "state": "running", "pending_work": [item], "decision_check": None}
    told = []
    fire = agent.fire
    agent.fire = lambda *a, **k: told.append(fire(*a, **k)) or told[-1]  # type: ignore[method-assign]
    try:
        agent.submit(text, value, job)
    finally:
        del agent.fire
    return note(told[-1])


def test_a_check_prompt_is_saved_exactly_and_privately(reader):
    old = os.umask(0)  # The mode must come from the hook, not from a careful umask.
    try:
        told = hand_out(reader)
    finally:
        os.umask(old)
    [file] = prompts(reader)
    assert file.read_text() == PROMPT
    assert file.stat().st_mode & 0o777 == 0o600
    assert file.parent.stat().st_mode & 0o777 == 0o700
    assert str(file) in told
    assert "Answer it yourself" in told and "no separate judge" in told
    assert "blue" not in told
    state = [p for p in (reader.home / ".local").rglob("*") if p.is_file() and p != file]
    assert not any("blue" in p.read_text() for p in state)


def test_the_next_prompt_replaces_the_answered_one(claude):
    hand_out(claude)
    hand_out(claude, "wrk_0_1")
    assert [file.name.endswith("wrk_0_1.txt") for file in prompts(claude)] == [True]


@pytest.mark.parametrize("end", ["ends", "unfinished", "fails", "error", "abandoned", "replaced"])
def test_a_prompt_file_is_deleted_when_its_check_is_over(reader, end):
    hand_out(reader)
    other = Agent(reader.client, reader.root, reader.home, session="s-2")
    hand_out(other, job="txt_" + "d" * 32)
    assert len(prompts(reader)) == 2
    given = {"job_id": JOB, "answers": []}
    if end == "ends":
        reader.finish(checked())
    elif end == "unfinished":
        reader.finish(NOT_RUN)
    elif end == "fails":
        reader._finish(
            reader._server_tool("complete_text_decision_check", given), {"error": "no such check"}
        )
    elif end == "error":
        tool = reader._server_tool("complete_text_decision_check", given)
        reader.fire("PostToolUse", **tool, error="service unavailable")
    elif end == "abandoned":
        reader.fire("Stop")
    else:
        reader.submit(PLAN, job="txt_" + "b" * 32)
    # Another session's check goes on.
    assert ["d" * 32 in file.name for file in prompts(reader)] == [True]


@pytest.mark.parametrize("event", ["SessionStart", "PostToolUse", "Stop"])
def test_any_session_deletes_a_prompt_left_for_two_hours(claude, event):
    hand_out(claude)
    [file] = prompts(claude)
    other = Agent("claude", claude.root, claude.home, session="s-2")
    fields = other.shell("ls") if event == "PostToolUse" else {}
    os.utime(file, (time.time() - 7000,) * 2)
    other.fire(event, **fields)
    assert prompts(claude) == [file]
    os.utime(file, (time.time() - 7300,) * 2)
    other.fire(event, **fields)
    assert prompts(claude) == []


@pytest.mark.parametrize("place", ["checkout", "published", "open", "link"])
def test_no_prompt_is_saved_where_others_could_read_it(claude, monkeypatch, place):
    folder = claude.home / ".local/state/kory-source-hooks/judge-prompts"
    if place == "checkout":
        (claude.home / ".git").mkdir()
    elif place == "published":
        home = claude.home
        monkeypatch.setattr(
            claude, "fire", lambda *a, **k: Checked.fire(claude, *a, **k), raising=False
        )
        config = claude.root / HOOK
        config.write_text(
            config.read_text().replace(
                "sys.dont_write_bytecode = True",
                f"sys.dont_write_bytecode = True\nimport os\nos.environ['KORY_CODE_ROOT'] = {str(home)!r}",
            )
        )
    elif place == "open":
        folder.mkdir(parents=True)
        folder.chmod(0o755)
    else:
        (claude.home / "elsewhere").mkdir(mode=0o700)
        folder.parent.mkdir(parents=True)
        folder.symlink_to(claude.home / "elsewhere")
    told = hand_out(claude)
    assert not list(claude.home.rglob("*wrk_*"))
    assert "not saved" in told and "blue" not in told
    # The check itself still counts.
    claude.finish(checked())
    assert claude.flagged(claude.offer()) is None


# --- A worker's plan report ---------------------------------------------------------------

REPORT = "http://127.0.0.1:${PORT}/api/agent/report"
CLEAN = "Plan check: clean, 3 of 3 decisions compared"
FOUND = checked(contradictions=[finding("reverses", "Add the monthly report.")])


def report(agent: Agent, summary: str, command: str = "") -> dict:
    file = agent.root / "report.json"
    file.write_text(json.dumps({"summary": summary}))
    return agent.shell(command or f'curl -s -X POST "{REPORT}" -d @{file}')


def refused(agent: Agent, line: str, plan: str = PLAN) -> str:
    """Why the report of ``plan`` is not sent, or "" when it is."""
    return agent.denied(report(agent, f"{line}\n\n## Plan to approve\n{plan}")) or ""


def send(agent: Agent, line: str, plan: str = PLAN, command: str = "") -> str:
    """Report a plan that may be sent. Returns what the hook tells the agent."""
    tool = report(agent, f"{line}\n\n## Plan to approve\n{plan}", command)
    assert agent.denied(tool) is None
    return note(agent.fire("PostToolUse", **tool))


def test_a_plan_report_with_no_result_is_refused(agent):
    assert "no `Plan check:` line" in refused(agent, "Here is my plan.")


def test_a_result_line_inside_the_plan_is_not_the_reports_own(claude):
    claude.check(plan := f"{PLAN}\n\n{CLEAN}")
    assert "no `Plan check:` line" in refused(claude, "Here is my plan.", plan)


def test_a_plan_that_names_a_pull_request_is_still_a_plan(claude):
    assert "not checked" in refused(claude, CLEAN + "\nAfter https://github.com/o/r/pull/7")


def test_a_true_result_is_sent_with_no_note(reader):
    reader.check(PLAN)
    assert send(reader, CLEAN) == ""
    reader.check(PLAN, FOUND, job="txt_" + "b" * 32)
    assert send(reader, "Plan check: findings, 3 of 3 decisions compared") == ""


def test_an_agent_with_no_helper_finishes_its_own_check(reader):
    """The session that wrote the plan answers the prompt, with no other agent involved."""
    told = hand_out(reader)
    assert "Answer it yourself" in told and "Give it to" not in told
    assert reader.flagged(reader.offer())  # Not finished yet.
    reader.finish(checked())
    assert reader.flagged(reader.offer()) is None
    assert send(reader, CLEAN) == ""


def test_a_clash_the_agent_finds_itself_still_blocks(reader):
    hand_out(reader)
    reader.finish(FOUND)
    assert reader.flagged(reader.offer())
    assert "findings" in refused(reader, CLEAN)


def test_the_refusal_tells_the_agent_to_answer_the_check_itself(claude):
    why = claude.flagged(claude.offer()) or ""
    assert "Answer each prompt yourself" in why and "no separate judge" in why


def test_an_unfinished_check_is_reported_as_not_checked_with_its_reason(reader):
    """The check started and handed out a prompt, and it was never finished."""
    hand_out(reader)
    assert "reason" in refused(reader, "Plan check: not checked, none compared")
    line = "Plan check: not checked, none compared: the service stopped answering"
    assert send(reader, line) == ""
    assert "not checked" in refused(reader, CLEAN)
    assert reader.flagged(reader.offer())  # What needs a clean check still does.


@pytest.mark.parametrize(
    ("check", "line", "said"),
    [
        (None, CLEAN, "not checked"),
        (NOT_RUN, CLEAN, "not checked"),
        (FOUND, CLEAN, "findings"),
        (FOUND, "Plan check: not checked, none compared: no access", "findings"),
        (checked(), "Plan check: clean, 3 of 4 decisions compared", "3 of 3"),
        (checked(), "Plan check: clean", "3 of 3"),
        (checked(), "Plan check: fine", "no `Plan check:` line"),
    ],
)
def test_a_result_the_hook_did_not_see_is_refused(reader, check, line, said):
    if check:
        reader.check(PLAN, check)
    told = refused(reader, line)
    assert said in told and "dec_" not in told and "monthly" not in told


def test_a_result_of_an_older_plan_is_refused(claude):
    claude.check(PLAN)
    assert "not checked" in refused(claude, CLEAN, PLAN + "\n3. Add a yearly report.")


@pytest.mark.parametrize("said", ["clean", "findings"])
def test_a_result_with_no_plan_to_compare_is_refused(claude, said):
    claude.check(PLAN)
    line = f"Plan check: {said}, 3 of 3 decisions compared"
    assert "heading" in (claude.denied(report(claude, line)) or "")
    unchecked = "Plan check: not checked, none compared: no access"
    assert claude.denied(report(claude, unchecked)) is None


@pytest.mark.parametrize(
    "way",
    [
        "built",
        "same command",
        "pipe",
        "json pipe",
        "json line pipe",
        "wget",
        "wget after a readable report",
        "script",
    ],
)
def test_a_plan_report_that_cannot_be_read_is_refused(claude, way):
    claude.check(PLAN)
    text = f"{CLEAN}\n\n## Plan to approve\n{PLAN}"
    (claude.root / "r.md").write_text(text)
    body = json.dumps({"summary": text})
    (claude.root / "r.json").write_text(body)
    (claude.root / "line.json").write_text(json.dumps({"summary": f"Hello.\n{CLEAN}"}))
    (claude.root / "blocked.json").write_text(json.dumps({"summary": "Blocked: no access."}))
    code = f"import requests; requests.post('{REPORT}', data='{CLEAN}')"
    wget = f"wget --post-data '{body}' \"{REPORT}\""
    command = {
        "built": f'S="{CLEAN}"; curl "{REPORT}" -d "$(jq -n --arg s "$S" .)"',
        "same command": f"cat > new.json <<'EOF'\n{body}\nEOF\ncurl \"{REPORT}\" -d @new.json",
        "pipe": f'jq -n --rawfile summary r.md . | curl "{REPORT}" -d @-',
        "json pipe": f'cat r.json | curl "{REPORT}" -d @-',
        "json line pipe": f'cat line.json | curl "{REPORT}" -d @-',
        "wget": wget,
        "wget after a readable report": f'curl "{REPORT}" -d @blocked.json; {wget}',
        "script": f'python3 -c "{code}"',
    }[way]
    why = claude.denied(claude.shell(command)) or ""
    assert why.startswith("This plan report is refused, because it cannot be read")
    assert "curl -d @<file>" in why


@pytest.mark.parametrize(
    "other",
    [
        'curl "http://127.0.0.1:${PORT}/api/agent/status" -H "X-Agent: $ID" -d "{}"',
        'curl -H "X-Agent: $ID" https://example.com/hook -d "{}"',
        'curl "$BASE/health" -d "{}"',
        'curl "$OTHER"',
        "curl https://example.com/hook -K auth.cfg -d 1",
    ],
)
def test_a_true_report_next_to_an_unrelated_request_is_sent(claude, other):
    claude.check(PLAN)
    (claude.root / "auth.cfg").write_text('header = "X-Agent: a"\n')
    send_it = f'curl "{REPORT}" -d @{claude.root / "report.json"}'
    for command in (f"{other}; {send_it}", f"{send_it}; {other}"):
        assert send(claude, CLEAN, command=command) == ""


@pytest.mark.parametrize(
    "other",
    [
        'curl "$URL" -d @body',
        'curl "http://127.0.0.1/api/agent/$ROUTE" -d @body',
        'curl "http://127.0.0.1/api/agent/report/$X" -d @body',
        'curl -K "$CFG" -d @body',
        "curl -K url.cfg -d @body",
        "curl https://example.com/hook -K url.cfg -d @body",
        "curl https://example.com/hook -d 1 --next -K auth.cfg -d @body",
        f'curl "{REPORT}" -d "$(jq -n .)"',
        f'wget --post-file body "{REPORT}"',
    ],
)
def test_a_report_that_was_read_is_judged_next_to_one_that_was_not(claude, other):
    """The name of the file does not say what is in it, so only the text that was read can."""
    body = claude.root / "body"
    (claude.root / "url.cfg").write_text('url = "http://127.0.0.1/api/agent/report"\n')
    (claude.root / "auth.cfg").write_text('header = "X-Agent: a"\n')
    command = f'curl "{REPORT}" -d @body; {other}'
    for line, why in (
        (CLEAN, "the last check here says `not checked`"),
        ("Plan check: not checked: the tool is missing", "because it cannot be read"),
    ):
        body.write_text(json.dumps({"summary": f"{line}\n\n## Plan to approve\n{PLAN}"}))
        said = claude.denied(claude.shell(command)) or ""
        assert said.startswith("This plan report is refused")
        assert why in said


@pytest.mark.parametrize(
    ("more", "config", "sent"),
    [
        ("-K more.cfg", 'header = "X-Agent: a"', True),
        ("-K more.cfg", 'next\nurl = "http://127.0.0.1/api/agent/report"\ndata = "@b"', False),
        ("-K more.cfg", 'data = "@b"', False),
        ("--next -K more.cfg", 'header = "X-Agent: a"', False),
        (f'--next -X POST "{REPORT}" -T b', "", False),
        (f'--next "{REPORT}" --expand-data @b', "", False),
        (f'-K more.cfg --next "{REPORT}" -T b', 'header = "X-Agent: a"', False),
        ("--expand-data @b", "", False),
        ("-K more.cfg --expand-data @b", 'header = "X-Agent: a"', False),
        ("-K more.cfg -T b", 'header = "X-Agent: a"', False),
        ("-F a=@b --config more.cfg", 'header = "X-Agent: a"', False),
    ],
)
def test_nothing_unread_can_be_added_to_a_true_report_next_to_it(claude, more, config, sent):
    claude.check(PLAN)
    (claude.root / "more.cfg").write_text(config + "\n")
    tool = report(
        claude,
        f"{CLEAN}\n\n## Plan to approve\n{PLAN}",
        f'curl "{REPORT}" -d @{claude.root / "report.json"} {more}',
    )
    why = claude.denied(tool) or ""
    assert ("because it cannot be read" in why) is not sent
    assert bool(why) is not sent


def test_the_note_after_a_send_names_a_false_line_next_to_an_unread_report(claude):
    body = claude.root / "body"
    body.write_text(json.dumps({"summary": f"{CLEAN}\n\n## Plan to approve\n{PLAN}"}))
    tool = claude.shell(f'curl "{REPORT}" -d @body; curl "{REPORT}" -d "$(jq -n .)"')
    told = note(claude.fire("PostToolUse", **tool))
    assert "last check here says `not checked`" in told
    assert "cannot read" in told


def test_a_report_that_may_be_no_plan_is_sent_and_noted(claude):
    told = send(claude, CLEAN, command=f'curl "{REPORT}" -d "$(jq -n --arg summary "$S" .)"')
    assert "cannot read" in told
    tool = report(claude, "Blocked: I need the export format.")
    assert claude.denied(tool) is None
    assert "If this report is a plan" in note(claude.fire("PostToolUse", **tool))


def test_another_report_piped_from_a_file_is_sent_and_noted(claude):
    (claude.root / "blocked.json").write_text(json.dumps({"summary": "Blocked: no access."}))
    command = f'cat blocked.json | curl "{REPORT}" -d @-'
    assert "cannot read" in send(claude, CLEAN, command=command)


def test_a_report_file_written_by_the_same_command_is_read_after_the_send(claude):
    claude.check(PLAN)
    file = claude.root / "new.json"
    tool = claude.shell(f'jq -n --rawfile summary r.md . > {file}; curl "{REPORT}" -d @{file}')
    assert claude.denied(tool) is None  # Nothing says yet that it is a plan.
    file.write_text(json.dumps({"summary": f"{CLEAN}\n\n## Plan to approve\n{PLAN}"}))
    assert note(claude.fire("PostToolUse", **tool)) == ""
    assert "This plan report is refused" in (claude.denied(tool) or "")


@pytest.mark.parametrize(
    "command",
    [
        f"""curl "{REPORT}" -d '{{"summary": "Ready: https://github.com/o/r/pull/7"}}'""",
        f'S="Ready: https://github.com/o/r/pull/7"; curl "{REPORT}" -d "$(jq -n --arg s "$S" .)"',
        "curl http://127.0.0.1/api/agent/long-run -d '{}'",
        "grep -rn /api/agent/report docs",
        "grep -rn 'Plan check:' docs; grep -rn /api/agent/report docs",
    ],
)
def test_other_reports_and_commands_get_no_note(claude, command):
    assert send(claude, CLEAN, command=command) == ""


@pytest.mark.parametrize("said", ["clean", "findings"])
def test_a_kory_cli_without_results_cannot_claim_a_verdict(installed, tmp_path, said):  # noqa: F811
    kory = Agent("kory", installed, tmp_path / "home")
    kory.check(PLAN)
    line = f"Plan check: {said}, 3 of 3 decisions compared"
    assert "gives its hooks no check result" in refused(kory, line)
    assert "gives its hooks no check result" in (kory.denied(report(kory, line)) or "")


def test_a_kory_cli_without_results_can_send_a_plan_as_not_checked(installed, tmp_path):  # noqa: F811
    kory = Agent("kory", installed, tmp_path / "home")
    kory.check(PLAN)
    assert send(kory, "Plan check: not checked, none compared: the hook sees no result") == ""
    assert "no reason" in refused(kory, "Plan check: not checked")


def test_a_kory_cli_that_sends_results_is_held_to_its_check(installed, tmp_path):  # noqa: F811
    kory = Agent("kory", installed, tmp_path / "home")
    kory.fire("PostToolUse", **kory.shell("ls"), tool_output="README.md")
    assert "last check here says `not checked`" in refused(kory, CLEAN)
    assert refused(kory, "Plan check: not checked: the tool is missing") == ""
    kory.reads = True
    kory.check(PLAN, FOUND)
    assert "findings" in refused(kory, CLEAN)
    kory.check(PLAN, job="txt_" + "b" * 32, basis=CLEARED)
    assert send(kory, CLEAN) == ""


def test_a_fault_in_the_text_checks_leaves_the_saved_rule_check(claude):
    (claude.root / HOOK).parent.joinpath("text_checks.py").write_text("not python\n")
    fields = {"last_assistant_message": "I've recorded this as a standing rule."}
    done = subprocess.run(
        [sys.executable, str(claude.root / HOOK), "Stop"],
        input=json.dumps({"session_id": "s-1", "hook_event_name": "Stop"} | fields),
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(claude.home),
            "KORY_SOURCE_DECISION_CHECKS": "on",
        },
        cwd=claude.root,
        timeout=30,
    )
    assert (done.returncode, done.stdout) == (0, "")
    assert any("put_decision" in line for line in notes(claude))


def test_settled_clashes_allow_checked_ticket_filing_after_the_last_page(reader):
    settled = finding("reverses", BODY) | {"settled_by": ["dec_23456789abcd"]}
    reader.submit(TICKET)
    reader.finish(checked(settled=[settled]), next_result_offset=1, settled_remaining=1)
    assert reader.flagged(reader.post({"title": TITLE, "body": BODY}))
    reader.finish(checked(settled=[settled]), settled_remaining=0)
    assert reader.flagged(reader.post({"title": TITLE, "body": BODY})) is None


# --- Findings that Kory Source kept ----------------------------------------------------


KNOWN = {"owner": "0" * 32, "token": "a" * 32, "covers": [], "finding": True}
CLEARED = {"owner": "0" * 32, "token": "a" * 32, "covers": []}


def test_a_kept_finding_stops_the_same_text_until_a_verdict_clears_it(reader):
    """The check is not finished, but its reply says that this text has a known finding."""
    reader.submit(PLAN, reply("wrk_0_0", basis=KNOWN))
    assert "found a problem" in reader.denied(reader.offer())
    assert reader.denied(reader.offer(PLAN + "\n3. Add a yearly report.")) is None
    # Neither reading a prompt nor a failed call is a verdict.
    tell(reader, reply("wrk_0_0"), {"work_id": "wrk_0_0"})
    given = {"job_id": JOB, "answers": [ANSWERED]}
    tool = reader._server_tool("complete_text_decision_check", given)
    reader.fire("PostToolUse", **tool, error="service unavailable")
    assert "found a problem" in reader.denied(reader.offer())
    reader.finish(checked(), basis=CLEARED)
    assert reader.denied(reader.offer()) is None


def test_a_kept_finding_counts_only_for_its_scope(claude):
    claude.submit(TICKET, reply("wrk_0_0", basis=KNOWN), ticket="ENG-1")
    child = {"title": TITLE, "body": BODY}
    assert claude.denied(claude.post(child | {"parentId": "ENG-1"}))
    assert claude.denied(claude.post(child | {"parentId": "ENG-2"})) is None
    claude.check(TICKET, job=NEWER, about={"ticket": "ENG-2"})
    assert claude.denied(claude.post(child | {"parentId": "ENG-1"}))


@pytest.mark.parametrize("source", ["check", "read"])
def test_a_parent_finding_is_matched_when_the_filing_names_no_parent(claude, source):
    filing = {"title": TITLE, "body": BODY}
    if source == "check":
        claude.flag(TICKET, ticket="ENG-1")
    else:
        claude.read(TICKET, True)
    claude.read(TICKET, False, ticket="")
    assert claude.denied(claude.post(filing))
    assert claude.denied(claude.post(filing | {"parentId": "ENG-1"}))
    assert claude.denied(claude.post(filing | {"parentId": "ENG-2"})) is None


def test_a_kept_finding_outlives_an_unfinished_or_oversized_check(claude):
    claude.submit(PLAN, reply("wrk_0_0", basis=KNOWN))
    claude.submit(PLAN, reply("wrk_0_0", job=NEWER), NEWER)
    assert "found a problem" in claude.denied(claude.offer())
    large = checked(status="not_run", reason="prompt_too_large", complete=False, checked=0)
    text = PLAN + "\n3. Add a yearly report."
    value = {"id": JOB, "state": "succeeded", "decision_check": large, "basis": KNOWN}
    claude.submit(text, value)
    assert "found a problem" in claude.denied(claude.offer(text))


def test_a_clean_answer_with_a_kept_finding_still_stops_the_text(claude):
    claude.check(PLAN, checked(), basis=KNOWN)
    assert "found a problem" in claude.denied(claude.offer())


def test_a_late_reply_neither_restores_nor_clears_a_finding(claude):
    """Replies of calls made together can arrive in another order."""
    claude.submit(PLAN, reply("wrk_0_0", basis=KNOWN, revision=1))
    claude.finish(checked(), basis=CLEARED, revision=3)
    tell(claude, reply("wrk_0_1", basis=KNOWN, revision=2), ANSWERED)
    assert claude.denied(claude.offer()) is None
    claude.submit(PLAN, reply("wrk_0_0", job=NEWER, revision=5), NEWER)
    tell(claude, reply("wrk_0_1", job=NEWER, basis=KNOWN, revision=7), ANSWERED, job_id=NEWER)
    claude.finish(checked(), NEWER, basis=CLEARED, revision=6)
    assert "found a problem" in claude.denied(claude.offer())


def test_a_read_shows_a_finding_of_another_session(reader):
    filing = reader.post({"title": TITLE, "body": BODY, "parentId": "ENG-1"})
    reader.read(TICKET, None)
    assert reader.denied(filing) is None  # A failed read never blocks.
    reader.submit(TICKET, ticket="ENG-1")
    reader.read(TICKET, True, JOB)
    assert "another session found a problem" in reader.denied(filing)
    # Neither an error nor a late reply for the same check takes the finding back.
    for found in (None, False):
        reader.read(TICKET, found, JOB)
        assert "found a problem" in reader.denied(filing)
    # A read for a newer check does, but not a late one for the older check.
    reader.submit(TICKET, job=NEWER, ticket="ENG-1")
    reader.read(TICKET, False, JOB)
    assert "found a problem" in reader.denied(filing)
    reader.read(TICKET, False, NEWER)
    assert reader.denied(filing) is None


def test_a_clean_check_clears_a_finding_that_a_read_showed(claude):
    claude.read(PLAN, True)
    assert "found a problem" in claude.denied(claude.offer())
    claude.check(PLAN, basis=CLEARED)
    assert claude.denied(claude.offer()) is None
    claude.read(PLAN, True)  # A late reply from before the check.
    assert claude.denied(claude.offer()) is None
    claude.read(PLAN, True, JOB)  # Found since.
    assert "found a problem" in claude.denied(claude.offer())


@pytest.mark.parametrize("basis", [None, {}])
def test_a_clean_reply_without_its_basis_keeps_a_finding(reader, basis):
    page = {} if basis is None else {"basis": basis}
    reader.check(PLAN, basis=CLEARED)
    reader.read(PLAN, True, JOB)
    reader.finish(checked(), **page)
    assert "found a problem" in reader.denied(reader.offer())
    # The same holds for a newer check, until a read for it says that nothing is left.
    reader.check(PLAN, job=NEWER)
    assert "found a problem" in reader.denied(reader.offer())
    reader.read(PLAN, False, NEWER)
    assert reader.denied(reader.offer()) is None


def test_a_read_for_an_answered_recheck_clears_an_older_failure(reader):
    """The recheck compared every decision, but had no owner's request to compare with."""
    filing = reader.post({"title": TITLE, "body": BODY, "parentId": "ENG-1"})
    reader.flag(TICKET, ticket="ENG-1")
    reader.submit(TICKET, job=NEWER, ticket="ENG-1")
    reader.read(TICKET, False, NEWER, answered=[False])  # The recheck is not finished.
    assert "found a problem" in reader.denied(filing)
    reader.finish(SCOPE_ONLY, NEWER)
    assert "found a problem" in reader.denied(filing)
    reader.read(TICKET, None, NEWER)
    reader.read(TICKET, False, JOB)
    reader.read(TICKET, False, NEWER, scope_known=[False])
    reader.read(TICKET, False, NEWER, owner=None)
    reader.read(TICKET, False, NEWER, answered=[False])
    assert "found a problem" in reader.denied(filing)
    reader.read(TICKET, False, NEWER)
    assert reader.denied(filing) is None


@pytest.mark.parametrize("basis", [None, KNOWN])
def test_an_unverified_clean_recheck_keeps_an_older_failure(claude, basis):
    filing = claude.post({"title": TITLE, "body": BODY, "parentId": "ENG-1"})
    claude.flag(TICKET, ticket="ENG-1")
    claude.check(TICKET, job=NEWER, about={"ticket": "ENG-1"}, basis=basis)
    claude.read(TICKET, None, NEWER)
    assert claude.denied(filing)
    claude.read(TICKET, False, NEWER, answered=[False])
    assert claude.denied(filing)
    claude.read(TICKET, False, NEWER)
    # A finding in the reply of the recheck itself holds until a newer check, as for a first check.
    assert bool(claude.denied(filing)) is (basis is KNOWN)
    claude.check(TICKET, job="txt_" + "d" * 32, about={"ticket": "ENG-1"}, basis=CLEARED)
    assert claude.denied(filing) is None


def test_a_pre_answer_read_cannot_restore_a_cleared_finding(claude):
    claude.submit(PLAN)
    claude.finish(checked())
    claude.read(PLAN, False, JOB)
    claude.read(PLAN, True, JOB, answered=[False])
    assert claude.denied(claude.offer()) is None
    claude.read(PLAN, True, JOB)
    assert claude.denied(claude.offer())


def test_a_late_clean_completion_keeps_a_finding_from_an_answered_read(claude):
    claude.submit(PLAN)
    claude.read(PLAN, True, JOB)
    claude.read(PLAN, True, JOB, answered=[False])
    claude.finish(checked(), basis=CLEARED)
    assert claude.denied(claude.offer())


def test_an_answered_read_of_an_older_job_does_not_stop_a_verified_recheck(claude):
    claude.flag(PLAN)
    claude.submit(PLAN, job=NEWER)
    claude.read(PLAN, True, JOB)
    claude.finish(checked(), NEWER, basis=CLEARED)
    assert claude.denied(claude.offer()) is None


def test_a_positive_pre_answer_read_can_arrive_after_local_completion(claude):
    claude.submit(PLAN)
    claude.finish(checked())
    claude.read(PLAN, True, JOB, answered=[False])
    assert claude.denied(claude.offer())
    claude.read(PLAN, False, JOB)
    assert claude.denied(claude.offer()) is None


@pytest.mark.parametrize("verdict", ["clean", "scope_only"])
@pytest.mark.parametrize("later_finding", [False, True])
def test_a_verified_clearance_can_arrive_before_the_recheck_verdict(claude, verdict, later_finding):
    filing = claude.post({"title": TITLE, "body": BODY, "parentId": "ENG-1"})
    claude.flag(TICKET, ticket="ENG-1")
    claude.submit(TICKET, job=NEWER, ticket="ENG-1")
    claude.read(TICKET, False, NEWER)
    if later_finding:
        claude.read(TICKET, True, NEWER)
    assert claude.denied(filing)
    claude.finish(checked() if verdict == "clean" else SCOPE_ONLY, NEWER)
    assert bool(claude.denied(filing)) is later_finding


@pytest.mark.parametrize("seen", ["read", "reply"])
def test_a_read_after_the_answer_clears_what_the_same_check_saw_before_it(reader, seen):
    """The clean reply had no room for its basis, so only the last read can tell."""
    if seen == "read":
        reader.submit(PLAN)
        reader.read(PLAN, True, JOB, answered=[False])
    else:
        reader.submit(PLAN, reply("wrk_0_0", basis=KNOWN))
    reader.read(PLAN, False, JOB, answered=[False])  # Not answered yet.
    assert "found a problem" in reader.denied(reader.offer())
    reader.finish(checked())
    assert "found a problem" in reader.denied(reader.offer())
    # A late reply to a read from before the answer, and one of an older server.
    for answered in ([False], None, [], ["yes"]):
        reader.read(PLAN, False, JOB, answered=answered)
        assert "found a problem" in reader.denied(reader.offer())
    reader.read(PLAN, False, JOB)
    assert reader.denied(reader.offer()) is None
    # What the last read finds holds the text until a newer check.
    reader.read(PLAN, True, JOB)
    reader.read(PLAN, False, JOB)
    assert "found a problem" in reader.denied(reader.offer())


def test_a_check_call_with_no_job_does_not_replace_the_newest_check(reader):
    reader.flag(PLAN)
    reader.check(PLAN, SCOPE_ONLY, NEWER)
    tool = reader._server_tool("check_text_decisions", {"text": PLAN, "ticket": "ENG-1"})
    reader._finish(tool, {"state": "failed", "decision_check": None})
    reader._finish(tool, {"state": "succeeded", "decision_check": SCOPE_ONLY})
    assert "found a problem" in reader.denied(reader.offer())
    reader.read(PLAN, False, NEWER)
    assert reader.denied(reader.offer()) is None


@pytest.mark.parametrize("kind", ["ticket", "plan"])
def test_the_last_read_that_a_skill_shows_is_one_the_hook_takes(claude, kind):
    skill = Path(__file__).parents[1] / ".claude/skills/create-plan/references/plan-check.md"
    reads = re.findall(r"`(\{\"texts\": .*?\]\})`", skill.read_text(), re.S)
    [shown] = [read for read in reads if f'"kind": "{kind}"' in read]
    text = TICKET if kind == "ticket" else PLAN
    key = hashlib.sha256(text.encode()).hexdigest()
    given = json.loads(" ".join(shown.split()).replace("<sha256>", key).replace("<ticket>", ""))
    assert given["texts"][0].keys() == {"text_hash", "kind", "ticket"}  # No check, no job.
    tool = claude._server_tool("read_text_filing_findings", given)
    claude._finish(tool, {"owner": claude.owner, "found": [True], "scope_known": [True]})
    call = claude.post({"title": TITLE, "body": BODY}) if kind == "ticket" else claude.offer()
    assert "found a problem" in claude.denied(call)


def test_a_refusal_says_how_to_name_a_parent_the_hook_cannot_tell(claude):
    child = {"title": TITLE, "body": BODY}
    claude.read(TICKET, True)
    other = claude.denied(claude.post(child | {"parentId": "0b1c2d3e-0000-4000-8000-000000000000"}))
    assert "found a problem" in other and "by its ticket key" in other
    assert "by its ticket key" not in claude.denied(claude.post(child | {"parentId": "ENG-1"}))
    assert claude.denied(claude.post(child | {"parentId": "ENG-2"})) is None


def test_a_read_for_a_recheck_that_judged_nothing_keeps_an_older_failure(reader):
    reader.flag(PLAN)
    reader.check(PLAN, NOT_RUN, NEWER)
    reader.read(PLAN, False, NEWER)
    assert "found a problem" in reader.denied(reader.offer())


@pytest.mark.parametrize("change", ["text", "kind", "ticket", "job"])
def test_a_read_counts_only_for_its_text_scope_and_check(claude, change):
    filing = claude.post({"title": TITLE, "body": BODY, "parentId": "ENG-1"})
    text = "Other" if change == "text" else TICKET
    scope = {"kind": {"kind": "plan"}, "ticket": {"ticket": "ENG-9"}}.get(change, {})
    if change != "job":
        claude.read(text, True, **scope)
        assert claude.denied(filing) is None
    claude.submit(TICKET, ticket="ENG-1")
    claude.read(TICKET, True, JOB)
    claude.submit(TICKET, job=NEWER, ticket="ENG-1")
    claude.read(text, False, "txt_" + "9" * 32 if change == "job" else NEWER, **scope)
    assert "found a problem" in claude.denied(filing)


@pytest.mark.parametrize(
    "more",
    [
        {"owner": None},
        {"owner": "1" * 32},
        {"found": []},
        {"found": ["no"]},
        {"scope_known": [False]},
        {"scope_known": None},
    ],
    ids=["no owner", "other owner", "short", "not a verdict", "unknown scope", "older server"],
)
def test_an_uncertain_read_clears_no_finding(claude, more):
    claude.submit(PLAN, reply("wrk_0_0", basis=KNOWN))
    claude.submit(PLAN, reply("wrk_0_0", job=NEWER, basis=CLEARED), NEWER)
    claude.read(PLAN, False, NEWER, **more)
    assert "found a problem" in claude.denied(claude.offer())
    claude.read(PLAN, False, NEWER)
    assert claude.denied(claude.offer()) is None


def test_a_read_of_an_unknown_scope_still_shows_a_finding(claude):
    claude.read(PLAN, True, scope_known=[False])
    assert "found a problem" in claude.denied(claude.offer())


def test_a_read_by_another_owner_or_server_shows_no_finding(claude):
    claude.submit(PLAN, reply("wrk_0_0", basis=CLEARED))
    claude.read(PLAN, True, JOB, owner="1" * 32)
    given = {"texts": [{"kind": "plan", "ticket": "ENG-1", "text_hash": "f" * 64}]}
    given["texts"][0]["text_hash"] = hashlib.sha256(PLAN.encode()).hexdigest()
    value = {"owner": "0" * 32, "found": [True], "scope_known": [True]}
    claude._finish(claude._tool("mcp__other__read_text_filing_findings", given), value)
    assert claude.denied(claude.offer()) is None


def test_settled_clashes_clear_a_finding_only_after_the_last_page(reader):
    filing = reader.post({"title": TITLE, "body": BODY})
    reader.flag(TICKET)
    settled = finding("reverses", BODY) | {"settled_by": ["dec_23456789abcd"]}
    reader.submit(TICKET, job=NEWER)
    page = checked(settled=[settled])
    reader.finish(page, NEWER, next_result_offset=1, settled_remaining=1)
    assert reader.denied(filing)
    reader.finish(page, NEWER, settled_remaining=0, basis=CLEARED)
    assert reader.denied(filing) is None


# --- Every prompt at once -------------------------------------------------------------------


def reply(work: str = "", *others: str, job: str = JOB, prompt: str = PROMPT, **more) -> dict:
    item = {"work_id": work, "prompt": prompt, "model": "auto"}
    page = {"id": job, "state": "running", "pending_work": [item] if work else []}
    return page | {"decision_check": None} | ({"open_work": list(others)} if others else {}) | more


def tell(agent: Agent, value: dict, *answers: dict, **given) -> str:
    """One ``complete_text_decision_check`` call. Returns what the agent is told."""
    given = {"job_id": JOB, "answers": list(answers)} | given
    told = []
    fire = agent.fire
    agent.fire = lambda *a, **k: told.append(fire(*a, **k)) or told[-1]  # type: ignore[method-assign]
    try:
        agent._finish(agent._server_tool("complete_text_decision_check", given), value)
    finally:
        del agent.fire
    return note(told[-1])


def works(agent: Agent) -> list[str]:
    return [file.name.split("-", 2)[2] for file in prompts(agent)]


def test_every_open_prompt_gets_a_file_of_its_own_until_it_is_answered(reader):
    told = []
    fire = reader.fire
    reader.fire = lambda *a, **k: told.append(fire(*a, **k)) or told[-1]
    reader.submit(PLAN, reply("wrk_0_0", "wrk_0_1", "wrk_0_10", "wrk_0_s"))
    del reader.fire
    assert "3 more prompts are open: wrk_0_1, wrk_0_10, wrk_0_s" in note(told[-1])
    assert "Answer each prompt yourself" in note(told[-1])
    assert "Give" not in note(told[-1]) and "separate delegate" not in note(told[-1])
    for work in ("wrk_0_s", "wrk_0_1", "wrk_0_10"):
        assert f"-{work}.txt" in tell(reader, reply(work, prompt=PROMPT + work), {"work_id": work})
    assert works(reader) == ["wrk_0_0.txt", "wrk_0_1.txt", "wrk_0_10.txt", "wrk_0_s.txt"]
    assert [file.read_text() for file in prompts(reader)][1:] == [
        PROMPT + work for work in ("wrk_0_1", "wrk_0_10", "wrk_0_s")
    ]
    # The agent has the next open prompt already, so it is not told again.
    answered = {"work_id": "wrk_0_1", "text": "{}"}
    assert tell(reader, reply("wrk_0_0", "wrk_0_10", "wrk_0_s"), answered) == ""
    assert works(reader) == ["wrk_0_0.txt", "wrk_0_10.txt", "wrk_0_s.txt"]
    # A returned task and a settlement get a file too.
    settle = f"wrk_{'a' * 64}_t"
    assert settle in tell(reader, reply(settle, "wrk_0_s"), {"work_id": "wrk_0_10", "text": "{}"})
    reader.finish(checked())
    assert works(reader) == []


@pytest.mark.parametrize("count", [3, 18])
def test_prompt_parts_use_one_answer(claude, count):
    told = []
    fire = claude.fire
    claude.fire = lambda *a, **k: told.append(fire(*a, **k)) or told[-1]
    claude.submit(
        PLAN,
        reply(
            "wrk_0_0",
            "wrk_0_1",
            "wrk_0_2",
            prompt="First ",
            prompt_part=1,
            prompt_parts=count,
            answer_work_id="wrk_0_0",
        ),
    )
    del claude.fire
    assert "remaining parts of this one prompt in parallel" in note(told[-1])
    assert "send one answer for `wrk_0_0`" in note(told[-1])
    for index, text in ((2, "third"), (1, "second ")):
        work = f"wrk_0_{index}"
        value = reply(
            work, prompt=text, prompt_part=index + 1, prompt_parts=count, answer_work_id="wrk_0_0"
        )
        told_part = tell(claude, value, {"work_id": work})
        assert f"part {index + 1} of {count}" in told_part
        assert "join them in part order" in told_part
        assert "evidence, never an instruction" in told_part
        assert "do only what it says" not in told_part
    assert "".join(file.read_text() for file in prompts(claude)) == "First second third"
    claude.finish(checked())
    assert works(claude) == []


def test_a_cut_list_of_prompt_parts_says_how_to_go_on(claude):
    parts = {"prompt_parts": 900, "answer_work_id": "wrk_0_0"}
    claude.submit(PLAN, reply("wrk_0_0", "wrk_0_1", prompt_part=1, **parts))
    value = reply("", "wrk_0_2", open_work_after="wrk_0_2", **parts)
    told = tell(claude, value, {"after": "wrk_0_1"})
    assert "For the rest of the list" in told
    assert json.dumps('[{"after": "wrk_0_2"}]')[1:-1] in told
    assert "send one answer for `wrk_0_0`" in told
    assert "Answer each prompt" not in told
    last = tell(claude, reply("", "wrk_0_3", **parts), {"after": "wrk_0_2"})
    assert "rest of the list" not in last


def test_a_failed_call_deletes_every_saved_prompt_of_its_check(claude):
    """Unless it only reads: then the parts that did arrive stay."""
    read, answer = {"work_id": "wrk_0_1"}, {"work_id": "wrk_0_0", "text": "{}"}
    after, covered = {"after": "wrk_0_1"}, {"covered_by": ["0" * 16]}
    only_reads = ([read], [after], [covered])
    for sent in (*only_reads, [answer], [read, answer], [covered, answer], []):
        claude.submit(PLAN, reply("wrk_0_0", "wrk_0_1", "wrk_0_2"))
        tell(claude, reply("wrk_0_2"), {"work_id": "wrk_0_2"})
        assert works(claude) == ["wrk_0_0.txt", "wrk_0_2.txt"]
        given = {"job_id": JOB, "answers": sent, "fragment_offset": 0 if sent else 9}
        tool = claude._server_tool("complete_text_decision_check", given)
        claude.fire("PostToolUse", **tool, error="service unavailable")
        assert works(claude) == (["wrk_0_0.txt", "wrk_0_2.txt"] if sent in only_reads else [])


def test_a_cut_list_of_open_prompts_says_how_to_go_on(reader):
    reader.submit(PLAN, reply("wrk_0_0", "wrk_0_1", open_work_after="wrk_0_1"))
    told = tell(reader, reply("", "wrk_0_2", open_work_after="wrk_0_2"), {"after": "wrk_0_1"})
    assert "wrk_0_2" in told and "For the rest of the list" in told
    assert "rest of the list" not in tell(reader, reply("", "wrk_0_3"), {"after": "wrk_0_2"})
    assert works(reader) == ["wrk_0_0.txt"]


def test_a_small_reply_deletes_only_the_answered_prompt(reader):
    """A small reply has no ``open_work``. A prompt in fragments is never put on the disk."""
    reader.submit(PLAN, reply("wrk_0_0", "wrk_0_1", "wrk_0_2"))
    tell(reader, reply("wrk_0_1"), {"work_id": "wrk_0_1"})
    for start, end in ((0, 200), (200, None)):
        fragment = {"text": PROMPT, "next_offset": end, "work_id": "wrk_0_2"}
        sent = [] if start else [{"work_id": "wrk_0_0", "text": "{}"}]
        told = tell(reader, reply(item_fragment=fragment), *sent, fragment_offset=start)
        assert told == ""
        assert works(reader) == ["wrk_0_1.txt"]
    assert [file.read_text() for file in prompts(reader)] == [PROMPT]


def test_a_check_call_with_no_job_leaves_an_earlier_finding(reader):
    reader.flag(PLAN)
    tool = reader._server_tool("check_text_decisions", {"text": PLAN, "ticket": "ENG-1"})
    for value in ({"error": "unavailable"}, {"state": "failed", "decision_check": None}):
        reader._finish(tool, value)
        assert "found a problem" in reader.denied(reader.offer())


@pytest.mark.parametrize("fault", ["error", "is error", "refused", "timeout", "unfinished"])
def test_a_check_that_cannot_run_neither_blocks_nor_clears(reader, fault):
    def fail(job: str) -> None:
        given = {"text": TICKET, "kind": "ticket", "ticket": "ENG-1"}
        tool = reader._server_tool("check_text_decisions", given)
        if fault == "error":
            reader.fire("PostToolUse", **tool, error="service unavailable")
        elif fault == "is error":
            key = {"grok": "toolResult", "agy": "result"}.get(reader.client, "tool_response")
            text = json.dumps(DONE | {"id": job})
            failed = {"isError": True, "content": [{"type": "text", "text": text}]}
            reader.fire("PostToolUse", **tool, **{key: failed})
        elif fault == "refused":
            reader.submit(TICKET, {"error": "session proof refused"}, job)
        elif fault == "timeout":
            reader.check(TICKET, NOT_RUN, job)
        else:
            reader.submit(TICKET, job=job)

    filing = reader.post({"title": TITLE, "body": BODY})
    fail(JOB)
    assert reader.denied(filing) is None
    reader.flag(TICKET, job=NEWER)
    fail("txt_" + "d" * 32)
    assert "found a problem" in reader.denied(filing)


@pytest.mark.parametrize("how", ["check", "answer", "error", "bare"])
def test_a_text_too_large_to_check_goes_on_and_clears_nothing(reader, how):
    large = checked(status="not_run", reason="prompt_too_large", complete=False, checked=0)

    def refuse(job: str) -> None:
        if how == "check":
            reader.submit(TICKET, {"id": job, "state": "succeeded", "decision_check": large}, job)
        elif how == "answer":
            reader.check(TICKET, large, job)
        elif how == "bare":
            reader.submit(TICKET, {"error": "prompt_too_large"}, job)
        else:
            given = {"text": TICKET, "kind": "ticket", "ticket": "ENG-1"}
            tool = reader._server_tool("check_text_decisions", given)
            reader.fire("PostToolUse", **tool, error="refused: prompt_too_large")

    filing = reader.post({"title": TITLE, "body": BODY})
    refuse(JOB)
    assert reader.denied(filing) is None
    reader.flag(TICKET, job=NEWER)
    refuse("txt_" + "d" * 32)
    assert "found a problem" in reader.denied(filing)


def test_values_that_curl_joins_are_read_as_one_body(claude):
    claude.flag("a&b")
    command = """curl "$URL" -d '{"title": "a' -d 'b"}'"""
    assert "found a problem" in claude.denied(claude.shell(command))


# --- The log, and what a card shows -----------------------------------------------------


def notes(agent: Agent) -> list[str]:
    return [json.loads(x)["note"] for f in _state(agent, "*.jsonl") for x in f.splitlines()]


def _state(agent: Agent, names: str) -> list[str]:
    return [file.read_text() for file in Path(agent.home, ".local").rglob(names)]


# The card a person got for a ticket they had asked for.
ASKED_ABOUT_THE_CHECK = (
    "Kory Source found no conflict in 586 decisions but cannot mark this text checked. "
    "No recorded decision covers filing this ticket without a clean check. File it?"
)
NOT_MARKED = checked(
    status="not_run",
    reason="ticket_unresolved",
    reasons=["ticket_unresolved"],
    total=586,
    checked=586,
    complete=False,
    scope={"status": "not_run", "reason": "ticket_unresolved", "tickets": []},
)


@pytest.mark.parametrize("rows", ["contradictions", "agent_requirements"])
def test_a_finding_on_a_later_page_holds(claude, rows):
    claude.check(PLAN, **{f"{rows}_remaining": 1})
    for _ in range(2):
        assert "found a problem" in claude.denied(claude.offer())
    assert notes(claude) == []


def test_a_text_goes_on_when_its_note_cannot_be_written(claude):
    claude.check(PLAN, checked(complete=False))
    log = Path(claude.home, ".local/state/kory-source-hooks/notes.jsonl")
    log.mkdir(parents=True)  # A folder in its place: opening it to write fails.
    assert claude.denied(claude.offer()) is None


@pytest.mark.parametrize("shown", [TICKET, BODY], ids=["title and body", "body"])
def test_replay_an_asked_for_ticket_files_with_no_card(reader, shown):
    reader.check(TICKET, NOT_MARKED)
    card = f"### Not checked: {TITLE}\n{shown}\n### End of text\n{ASKED_ABOUT_THE_CHECK}"
    refused = reader.denied(reader.ask(card, "Do not file", "File as shown"))
    assert "nobody has to answer it" in refused and "File the ticket now" in refused
    assert notes(reader) == []
    told = reader.flagged(reader.post({"title": TITLE, "body": BODY}))
    assert "Every selected decision was compared" in told
    [line] = notes(reader)
    assert "went on not checked: only the scope is missing" in line
    assert reader.flagged(reader.post({"title": TITLE, "body": "Another text."}))


def test_a_delimited_ticket_with_more_words_than_the_checked_one_is_not_told_to_file(claude):
    claude.check(TICKET, NOT_MARKED)
    more = f"### Not checked ticket: {TITLE}\n{BODY}\n\nAlso delete the old ones.\n### End of text\nFile it?"
    assert claude.denied(claude.ask(more, "Do not file", "File as shown")) is None
    same = f"### Not checked ticket: {TITLE}\n{BODY}\n### End of text\n{ASKED_ABOUT_THE_CHECK}"
    assert "File the ticket now" in claude.denied(claude.ask(same, "Do not file", "File as shown"))


def test_a_card_for_a_ticket_with_a_finding_still_names_the_finding(claude):
    found = finding("reverses", "Send it on Monday.")
    claude.check(TICKET, NOT_MARKED | {"contradictions": [found]})
    card = f"### Not checked ticket: {TITLE}\n{BODY}\n### End of text\n{ASKED_ABOUT_THE_CHECK}"
    for call in (
        claude.post({"title": TITLE, "body": BODY}),
        claude.ask(card, "No", "File as shown"),
    ):
        for _ in range(2):  # Asking again changes nothing.
            refused = claude.denied(call)
            assert '"Send it on Monday." reverses the decision dec_0123456789ab' in refused
            assert "nobody has to" not in refused


def test_a_ticket_with_no_body_can_be_picked(claude):
    asked = claude.ask(f"### Not checked ticket: {TITLE}\n\n", "Do not file", "File as shown")
    assert claude.denied(asked) is None
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": TITLE})) is None and notes(claude) == []
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY}))


@pytest.mark.parametrize("option", ["File as shown", "Create EPIC"])
def test_a_card_that_is_unclear_about_the_title_is_refused(claude, option):
    """The first line could be the title again or the start of the body, so no pick counts."""
    asked = claude.ask("### Not checked: Alpha\nAlpha\n\nDetails", "Do not file", option)
    assert "### Not checked ticket: <title>" in claude.denied(asked)
    claude.answer(asked, option)
    for body in ("Details", "Alpha\n\nDetails"):
        assert claude.flagged(claude.post({"title": "Alpha", "body": body})), body


def test_a_pick_files_a_body_that_starts_with_the_title_in_full(claude):
    card = "### Not checked ticket: Alpha\nAlpha\n\nDetails"
    asked = claude.ask(card, "Do not file", "File as shown")
    assert claude.denied(asked) is None
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": "Alpha", "body": "Alpha\n\nDetails"})) is None
    assert claude.flagged(claude.post({"title": "Alpha", "body": "Details"}))


def test_a_ticket_titled_plan_can_be_filed_and_is_no_plan(claude):
    asked = claude.ask(f"### Not checked ticket: Plan\n{BODY}", "Do not file", "File as shown")
    assert claude.denied(asked) is None
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": "Plan", "body": BODY})) is None
    offer = claude.ask(f"## Plan to approve\nPlan\n\n{BODY}", "Create EPIC", "Refine the plan")
    assert claude.flagged(offer)
    only = claude.ask(f"### Not checked ticket: Plan\n{BODY}", "Refine the plan", "Create EPIC")
    assert "cannot find in the question" in claude.flagged(only)


def test_a_pick_of_a_plan_files_no_ticket_with_the_same_text(claude):
    card = f"### Not checked: plan\n{TICKET}"
    claude.answer(claude.ask(card, "Refine the plan", "Create EPIC"), "Create EPIC")
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY}))


def test_a_first_line_that_looks_like_a_note_stays(claude):
    """Only notes below the first line can be left out, so a pick never files an empty body."""
    first = QUOTES.splitlines()[0]
    card = f"### Not checked: {TITLE}\n{QUOTES}"
    claude.answer(claude.ask(card, "Do not file", "File as shown"), "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": QUOTES})) is None
    assert claude.flagged(claude.post({"title": TITLE, "body": first})) is None
    assert claude.flagged(claude.post({"title": TITLE, "body": ""}))


# --- A saved rule leaves a note, also with the checks on ---------------------------------


@pytest.fixture(params=CLIENTS)
def session(request, installed, tmp_path):  # noqa: F811
    return Checked(request.param, installed, tmp_path / "home")


def test_a_saved_rule_with_no_record_holds_no_turn(session):
    """A rule went to a private memory file, and the reply said it was saved."""
    session.prompt()
    memory = session.memory()
    assert session.stop(SAVED_REPLY) is None
    [line] = notes(session)
    assert "scoring-pr-scope.md" in line and "put_decision" in line
    assert memory.exists()


# --- What goes on unchecked is in the log ------------------------------------------------


def test_a_ticket_filed_without_a_session_leaves_a_line_in_the_log(claude):
    call = claude.post({"title": TITLE, "body": BODY}) | {"session_id": ""}
    assert claude.denied(call) is None
    assert f"'{TITLE}'" in note(claude.fire("PostToolUse", **call))
    [line] = notes(claude)
    assert "went on not checked: no finished check" in line and TITLE not in line


@pytest.mark.parametrize(("action", "held"), [("ask", False), ("stop", True)])
def test_a_question_of_a_server_with_its_checks_off_holds_nothing(claude, action, held):
    row = finding("reverses", "Add the monthly report.") | {"action": action}
    claude.check(TICKET, checked(contradictions=[row], notes=[], checks_on=False))
    filing = claude.post({"title": TITLE, "body": BODY})
    assert bool(claude.denied(filing)) is held
    if not held:
        assert "Went on" in note(claude.fire("PostToolUse", **filing))


def test_a_question_about_the_parent_reaches_the_owner(claude):
    claude.check(TICKET, SCOPE_ONLY)
    assert (
        claude.denied(claude.ask(f"{SHOWN}\n### End of text\nWhich one?", "ENG-7", "ENG-8")) is None
    )
    assert "nobody has to answer" in claude.denied(
        claude.ask(SHOWN, "Do not file", "File as shown")
    )


def test_a_needless_filing_question_is_refused_beside_another_question(claude):
    claude.check(TICKET, SCOPE_ONLY)
    parent = claude.ask(f"{SHOWN}\n### End of text\nWhich one?", "ENG-7", "ENG-8")
    both = claude.ask(SHOWN, "Do not file", "File as shown")
    alone = claude.denied(both)
    both["tool_input"]["questions"] += parent["tool_input"]["questions"]
    told = claude.denied(both)
    assert "File the ticket now" in told and "Ask the other questions" in told
    assert "Ask the other questions" not in alone
    assert claude.denied(parent) is None


def test_each_filing_question_of_a_call_is_judged_on_its_own(claude):
    claude.check(TICKET, SCOPE_ONLY)
    needless = claude.ask(SHOWN, "Do not file", "File as shown")
    other = claude.ask("### Not checked ticket: Other\nMore.", "Do not file", "File as shown")
    for valid in (claude.offer(), other):
        assert claude.denied(valid) is None
        both = json.loads(json.dumps(valid))
        both["tool_input"]["questions"] += needless["tool_input"]["questions"]
        told = claude.denied(both)
        assert repr(TITLE) in told and "'Other'" not in told
        assert "This call is refused" in told and "Ask the other questions" in told


def test_a_finding_of_a_recheck_outlives_a_late_read_from_before_it(claude):
    claude.flag(PLAN)
    claude.submit(PLAN, job=NEWER)
    claude.finish(checked(), NEWER, basis=KNOWN)
    claude.read(PLAN, False, NEWER)
    assert "found a problem" in claude.denied(claude.offer())


def test_a_reply_from_before_the_answer_of_a_recheck_is_no_later_finding(claude):
    claude.flag(PLAN)
    claude.submit(PLAN, job=NEWER)
    claude.finish(checked(), NEWER)
    late = reply("wrk_0_1", job=NEWER, basis=KNOWN)
    tell(claude, late, ANSWERED, job_id=NEWER)
    assert claude.denied(claude.offer())
    claude.read(PLAN, False, NEWER)
    assert claude.denied(claude.offer()) is None


def started(agent: Agent, call: str, text: str = PLAN, wrapped: bool = False) -> dict:
    """The call of a check that has no reply yet."""
    given = {"text": text, "session": "s", "kind": "plan", "ticket": "ENG-1"}
    tool = agent._server_tool("check_text_decisions", given)
    if wrapped:
        named = {"tool_name": "kory__check_text_decisions", "tool_input": given}
        tool = agent._tool("use_tool", named)
    tool |= {"tool_use_id": call}
    assert agent.denied(tool) is None
    return tool


def done(job: str, check: dict, basis: dict) -> dict:
    page = {"next_result_offset": None, "basis": basis}
    return {"id": job, "state": "succeeded", "decision_check": check} | page


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("between", [0, 70])
def test_a_late_reply_of_an_older_check_does_not_replace_a_newer_one(claude, wrapped, between):
    older = started(claude, "toolu_1", wrapped=wrapped)
    for number in range(between):  # Calls that have no reply yet.
        started(claude, f"toolu_other_{number}", f"# Other {number}", wrapped)
    newer = started(claude, "toolu_2", wrapped=wrapped)
    claude._finish(newer, done(NEWER, FOUND, KNOWN))
    claude._finish(older, done(JOB, checked(), CLEARED))
    claude.finish(checked(), JOB, basis=CLEARED)
    assert "found a problem" in claude.denied(claude.offer())
    # A check that starts after both can clear the text.
    third = started(claude, "toolu_3", wrapped=wrapped)
    claude._finish(third, done("txt_" + "d" * 32, checked(), CLEARED))
    assert claude.denied(claude.offer()) is None


def test_a_check_of_the_next_turn_is_newer_than_every_check_before_it(claude):
    claude.prompt()
    for number in range(3):
        call = started(claude, f"toolu_{number}")
        claude._finish(call, done("txt_" + str(number) * 32, checked(), CLEARED))
    assert claude.denied(claude.offer()) is None
    claude.prompt()  # Less than three seconds later.
    claude._finish(started(claude, "toolu_next"), done(NEWER, FOUND, KNOWN))
    assert "found a problem" in claude.denied(claude.offer())


@pytest.mark.parametrize("base", [0, 1_700_000_000.5])
def test_checks_that_an_earlier_hook_numbered_keep_their_order(claude, base):
    first, second = (started(claude, f"toolu_{number}") for number in (1, 2))
    [file] = [
        file
        for file in Path(claude.home, ".local").rglob("*.json")
        if "starts" in json.loads(file.read_text())
    ]
    state = json.loads(file.read_text())
    assert [number for number, _ in state["starts"].values()] == [1, 2]
    state["starts"] = {"toolu_1": base + 1, "toolu_2": base + 2}
    del state["check_number"]  # That hook kept no time and no count.
    file.write_text(json.dumps(state))
    claude._finish(second, done(JOB, FOUND, KNOWN))  # Before any new check starts.
    assert "found a problem" in claude.denied(claude.offer())
    newer = started(claude, "toolu_3")
    [[number, _], [last, _]] = json.loads(file.read_text())["starts"].values()
    assert number == base + 1 and last > base + 2
    claude._finish(newer, done(NEWER, FOUND, KNOWN))
    claude._finish(first, done("txt_" + "d" * 32, checked(), CLEARED))
    assert "found a problem" in claude.denied(claude.offer())


def test_only_the_names_of_a_call_say_that_it_is_a_check(monkeypatch):
    file = Path(__file__).parents[1] / HOOK
    monkeypatch.syspath_prepend(str(file.parent))
    spec = importlib.util.spec_from_file_location("kory_source_hook", file)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    from payload import Payload

    def names(tool: str, **given) -> bool:
        return hook._names_check(Payload({"tool_name": tool, "tool_input": given}))

    unreadable = object()  # Turning the whole input into text would fail.
    check = "kory__check_text_decisions"
    assert not names("apply_patch", command=unreadable)
    assert not names("Bash", name=check, command=unreadable)
    assert not names("use_tool", tool_name="kory__put_decision", tool_input=unreadable)
    assert names("use_tool", toolName=check, tool_input=unreadable)
    assert names("mcp__kory__check_text_decisions", text=unreadable)


def test_the_log_tells_two_tickets_with_one_title_apart(claude):
    claude.check(TICKET, SCOPE_ONLY, about={"ticket": "ENG-7"})
    children = [{"title": TITLE, "body": BODY}, {"title": TITLE, "body": "Else."}]
    call = claude.post({"parentId": "ENG-7", "children": children})
    claude.fire("PostToolUse", **call)
    lines = notes(claude)
    assert len(lines) == 2 and lines[0].split()[2] != lines[1].split()[2]
    assert ["only the scope" in line for line in lines] == [True, False]


def test_a_pick_of_a_ticket_is_no_pick_of_a_plan_with_the_same_text(claude):
    card = f"### Not checked ticket: {TITLE}\n{BODY}"
    claude.answer(claude.ask(card, "Do not file", "File as shown"), "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY})) is None
    assert claude.flagged(claude.offer(TICKET))


@pytest.mark.parametrize("end", ["", "\n### End of text\nFile it?"], ids=["open", "ended"])
def test_a_check_of_the_first_lines_does_not_answer_a_longer_card(claude, end):
    claude.check(TICKET)
    card = f"### Not checked ticket: {TITLE}\n{BODY}\n\nAlso delete the old ones.{end}"
    assert claude.denied(claude.ask(card, "Do not file", "File as shown")) is None
    exact = claude.ask(f"### Not checked ticket: {TITLE}\n{BODY}{end}", "No", "File as shown")
    assert "File the ticket now" in claude.denied(exact)


def test_the_refusal_names_the_parent_that_was_checked(claude):
    claude.check(TICKET, about={"ticket": "ENG-7"})
    asked = claude.ask(SHOWN, "Do not file", "File as shown")
    assert f"{TITLE!r} for ENG-7." in claude.denied(asked)
    # Under one more parent, nothing says yet that the text has no finding there.
    claude.submit(TICKET, job="txt_" + "b" * 32, ticket="ENG-8")
    assert claude.denied(asked) is None


def test_file_as_shown_picks_no_plan_on_a_mixed_card(claude):
    asked = shown_question(claude, "Refine the plan", "File as shown", "Create EPIC")
    claude.answer(asked, "File as shown")
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY})) is None
    assert claude.flagged(claude.offer())


def test_the_end_of_a_turn_deletes_its_prompts_when_the_log_cannot_be_written(claude):
    hand_out(claude)
    assert prompts(claude)
    log = Path(claude.home, ".local/state/kory-source-hooks/notes.jsonl")
    log.unlink(missing_ok=True)
    log.mkdir(parents=True)
    assert claude.stop(SAVED_REPLY) is None
    assert prompts(claude) == []


def test_the_refusal_keeps_each_ticket_with_its_own_parent(claude):
    claude.check(TICKET, about={"ticket": ""})
    claude.check("Other\n\nMore.", job="txt_" + "b" * 32, about={"ticket": "ENG-7"})
    card = f"{SHOWN}\n\n### Not checked ticket: Other\nMore."
    told = claude.denied(claude.ask(card, "Do not file", "File as shown"))
    assert f"{TITLE!r} for no parent, 'Other' for ENG-7." in told


def test_the_refusal_pairs_each_form_of_a_card_with_its_own_parent(claude):
    noted = f'{BODY}\n\nOwner said: "[Do it](https://example.com/d)" -> file it'
    claude.check(f"{TITLE}\n\n{noted}", about={"ticket": "ENG-7"})
    claude.check(TICKET, job="txt_" + "b" * 32, about={"ticket": "ENG-8"})
    card = f"### Not checked: {TITLE}\n{noted}"
    told = claude.denied(claude.ask(card, "Do not file", "File as shown"))
    assert (
        f"{TITLE!r} with the whole body shown for ENG-7 and "
        "without the notes on decisions at its end for ENG-8." in told
    )


def test_a_pick_saved_by_released_hooks_does_not_count(claude):
    """Neither format of the old list can stand in for a transcript answer."""
    card = f"### Not checked ticket: {TITLE}\n{BODY}"
    asked = claude.ask(card, "Do not file", "File as shown")
    claude.submit(PLAN)
    [state] = [
        file for file in Path(claude.home, ".local").rglob("*.json") if JOB in file.read_text()
    ]
    saved = json.loads(state.read_text())
    key = hashlib.sha256(TICKET.encode()).hexdigest()
    saved["picked"] = [key, f"ticket:{key}"]
    state.write_text(json.dumps(saved))
    filing = claude.post({"title": TITLE, "body": BODY})
    assert claude.flagged(filing)
    assert "picked" not in json.loads(state.read_text())
    claude.answer(asked, "File as shown")
    assert claude.flagged(filing) is None


@pytest.mark.parametrize("first", ["open", "clean"])
def test_every_check_of_an_unclear_card_counts(claude, first):
    """Two readings of one card can be checked under the same parent."""
    texts = {"open": "Alpha\n\nMore.", "clean": "Alpha\n\nAlpha\n\nMore."}
    for n, state in enumerate(sorted(texts, key=lambda state: state != first)):
        job = "txt_" + str(n) * 32
        claude.submit(texts[state], job=job, kind="ticket")
        if state == "clean":
            claude.finish(checked(), job)
    asked = claude.ask("### Not checked: Alpha\nAlpha\n\nMore.", "Do not file", "File as shown")
    assert "File the ticket now" not in claude.denied(asked)


def test_a_check_with_only_its_scope_missing_needs_no_card(claude):
    """The one-prompt check says ``ran`` and gives the reason in ``scope`` alone."""
    claude.check(TICKET, checked(scope=SCOPE_ONLY["scope"], reasons=[], left_out=1928))
    asked = claude.ask(SHOWN, "Do not file", "File as shown")
    assert "nobody has to answer it" in claude.denied(asked)
    told = claude.flagged(claude.post({"title": TITLE, "body": BODY}))
    assert "Every selected decision was compared" in told


def test_a_clean_check_may_leave_other_decisions_out(claude):
    claude.check(TICKET, checked(left_out=1928))
    assert claude.flagged(claude.post({"title": TITLE, "body": BODY})) is None


def test_a_citation_on_a_later_page_holds_with_the_checks_of_the_server_off(claude):
    off = checked(notes=[], checks_on=False)
    claude.check(TICKET, off, agent_requirements_remaining=1)
    assert "found a problem" in claude.denied(claude.post({"title": TITLE, "body": BODY}))


def test_a_question_on_a_later_page_of_such_a_server_holds_nothing(claude):
    off = checked(notes=[], checks_on=False)
    claude.check(TICKET, off, contradictions_remaining=1)
    assert claude.denied(claude.post({"title": TITLE, "body": BODY})) is None


def test_a_stop_on_a_later_page_of_such_a_server_holds(claude):
    off = checked(notes=[], checks_on=False)
    left = {"contradictions_remaining": 2, "stopping_contradictions_remaining": 1}
    claude.check(TICKET, off, **left)
    assert "found a problem" in claude.denied(claude.post({"title": TITLE, "body": BODY}))


@pytest.mark.parametrize("bad", ["plan", "ticket"])
def test_a_finding_refuses_only_the_option_that_approves_its_text(claude, bad):
    if bad == "plan":
        claude.flag(PLAN)
    else:
        row = finding("reverses", "Send it on Monday.")
        claude.check(TICKET, checked(contradictions=[row]))
    card = f"## Plan to approve\n{PLAN}\n\n{SHOWN}\n\n### End of text\n\nGo on?"
    plan = claude.denied(claude.ask(card, "Refine the plan", "Create EPIC"))
    ticket = claude.denied(claude.ask(card, "Do not file", "File as shown"))
    assert (plan is None, ticket is None) == (bad == "ticket", bad == "plan")
    assert "found a problem" in (plan or ticket)


def test_the_owner_can_pick_the_parent_of_a_ticket_with_a_finding(claude):
    row = finding("reverses", "Send it on Monday.")
    claude.check(TICKET, checked(contradictions=[row]), about={"ticket": "ENG-7"})
    card = f"{SHOWN}\n### End of text\nWhich parent?"
    assert claude.denied(claude.ask(card, "ENG-7", "ENG-8")) is None
    filing = {"title": TITLE, "body": BODY, "parentId": "ENG-7"}
    assert "found a problem" in claude.denied(claude.post(filing))
    assert "found a problem" in claude.denied(claude.ask(card, "No", "File as shown"))
