"""Plans and tickets go out with no check, and a judge's prompt is kept in a private file.

The Claude Code and Codex check results follow payloads captured from the real
programs. The Grok, agy and kory CLI ones follow the shapes in test_shared_tooling.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from tests.test_shared_tooling import HOOK, Session, installed, installer, repo  # noqa: F401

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


NOT_RUN = checked(
    status="not_run", reason="judge_timeout", checked=0, complete=False, scope={"status": "not_run"}
)
FOUND = checked(
    contradictions=[
        {"decision_id": "dec_0123456789ab", "relation": "reverses", "text_clause": "Add"}
    ]
)


class Agent(Session):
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
    body = agent.home / "body.md"
    body.write_text(BODY)
    child = {"title": TITLE, "body": BODY}
    query = 'mutation($d: String) { issueCreate(input: {teamId: "t", title: "%s", description: $d}) { success } }'
    names = json.dumps({"d": BODY})
    batch = "mutation($i: X!) { issueBatchCreate(input: $i) { success } }"
    return {
        "single": agent.post(child),
        "cli": agent.shell(f"linear issue create --title '{TITLE}' --description-file {body}"),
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


# --- Nothing holds a plan, a ticket or a report ---------------------------------------


def calls_of_a_project(agent: Agent) -> dict[str, dict]:
    """Every call between "look into it" and the first worker, as an agent sends them."""
    epic = {"createEpic": {"title": "Reports", "description": "Both.", "children": []}}
    card = f"### Not checked: {TITLE}\n{BODY}\n### End of text"
    summary = f"Plan check: not checked\n\n## Plan to approve\n{PLAN}"
    report = agent.home / "report.json"
    report.write_text(json.dumps({"summary": summary}))
    return {
        "findings card": agent.ask("Which of these should be fixed?", "Both", "Only the first"),
        "plan offer": agent.offer(),
        "offer with no plan": agent.ask("Build it?", "Create EPIC", "Refine the plan"),
        "file as shown first": agent.ask(card, "File as shown", "Do not file"),
        "epic": agent.post(epic, EPIC),
        "unreadable request": agent.shell(f'curl -s "{TICKETS}" -d "$BODY"'),
        "worker report": agent.shell(
            f'curl -s "http://127.0.0.1:$PORT/api/agent/report" -d @{report}'
        ),
        **filing_calls(agent),
    }


@pytest.mark.parametrize("check", [None, NOT_RUN, FOUND], ids=["none", "not_run", "found"])
def test_nothing_holds_a_plan_a_ticket_or_a_report(agent, check):
    """With no check, with one that did not finish and with one that found something."""
    if check:
        agent.check(PLAN, check)
        agent.check(TICKET, check, job="txt_" + "b" * 32)
    for name, call in calls_of_a_project(agent).items():
        assert agent.denied(call) is None, name
        done = agent.fire("PostToolUse", **call)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", ""), name
    assert agent.stop() is None


def test_nothing_refuses_a_filing_after_the_owner_s_pick(claude):
    """A text that the owner saw is filed, also when its card had other words or no title line."""
    card = claude.ask(f"File this ticket? {TITLE}", "File as shown", "Do not file")
    assert claude.denied(card) is None
    claude.answer(card, "File as shown")
    for name, call in filing_calls(claude).items():
        assert claude.denied(call) is None, name


def test_the_state_holds_no_text(claude):
    claude.check(PLAN, FOUND)
    state = "".join(p.read_text() for p in Path(claude.home, ".local").rglob("*.json"))
    assert JOB in state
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
            claude, "fire", lambda *a, **k: Session.fire(claude, *a, **k), raising=False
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
