"""A finding in a message to a worker holds it and a gap never delays it, for every client's payloads.

The relay takes a message on one route, whether it reaches the worker now or waits in a
queue. All texts, ids and decisions here are made up.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tests.test_shared_text_checks_on import CLIENTS, JOB, NOT_RUN, Agent, checked, finding, note
from tests.test_shared_tooling import HOOK, installed, installer, repo  # noqa: F401

WORKER, OTHER = "0a1b2c3d-worker", "4e5f6a7b-worker"
SESSIONS = "http://127.0.0.1:${KORY_CODE_RELAY_PORT}/api/agent/sessions"
ROUTE = f"{SESSIONS}/{WORKER}/message"
SHIP = "/ship-pr https://github.com/example/widgets/pull/7"
TEXT = "Keep the weekly report.\n\nInvestigated: weekly report -> dec_0123456789ab"
WRONG = "Replace the weekly report with a daily one."
LIST = f'curl -s "{SESSIONS}" -H "X-Session: $ID"'
# Both answers of the relay: the worker has it now, or it waits until the worker rests.
QUEUED, DELIVERED = {"queued": True, "fingerprint": "f"}, {"ok": True}
NO_CHECK = "no check of it has a result"
UNREAD = "the hook could not read it"
LATE = "Went on without a clean Kory Source check"
JOBS = [f"txt_{number:032x}" for number in range(1, 9)]
CONTRADICTS = checked(contradictions=[finding("reverses", "Replace the weekly report")])
UNREQUESTED = checked(contradictions=[finding("unrequested", "with a daily one")])


class Coordinator(Agent):
    reads = True  # A kory CLI build that sends its hooks each tool result.

    def submit(self, text: str, value: dict | None = None, job: str = JOB, **more) -> None:
        super().submit(text, value, job, **({"kind": "plan", "ticket": "ENG-1"} | more))

    def ran(self, command: str | dict, output: str = "{}", **extra) -> str:
        """The command ran and printed ``output``, in the shape each client reports it.

        Returns what the hook then tells the agent.
        """
        result: dict = {
            "claude": {"tool_response": {"stdout": output, "stderr": "", "interrupted": False}},
            "codex": {"tool_response": f"Exit code: 0\nOutput:\n{output}"},
            "grok": {"toolResult": {"output": output}},
            "agy": {"result": json.dumps({"content": [{"type": "text", "text": output}]})},
            "kory": {"tool_output": {"content": [{"type": "text", "text": output}]}},
        }[self.client]
        tool = self.shell(command) if isinstance(command, str) else command
        return self.told(self.fire("PostToolUse", **tool, **result, **extra))

    def told(self, done: subprocess.CompletedProcess[str]) -> str:
        """The note in the answer of the hook, in the shape this client takes."""
        if not done.stdout:
            return ""
        answer = json.loads(done.stdout)
        if self.client == "agy":
            return answer["injectSteps"][0]["systemMessage"]["systemMessage"]
        if self.client == "kory":
            return answer["banner"]
        return answer["hookSpecificOutput"]["additionalContext"]

    def workers(self, command: str = LIST, **tickets: str) -> None:
        rows = [
            {"id": worker, "title": "A worker", "ticket": {"id": ticket, "url": "u"}}
            for worker, ticket in (tickets or {WORKER: "ENG-1"}).items()
        ]
        self.ran(command, json.dumps({"sessions": rows}, indent=2))

    def gaps(self) -> list[str]:
        """What the log says about messages that went on without a clean check."""
        return [line["note"] for line in self._log()]

    def command(self, text: str, url: str = ROUTE, key: str = "message", **more) -> str:
        file = self.home / "message.json"
        file.write_text(json.dumps({key: text} | more))
        return f'curl -s -X POST "{url}" -H "X-Session: $ID" -d @{file}'

    def lacks(self, command: str | dict, answer: dict | None = None) -> str | None:
        """Why the command is refused, or what the note after it says. None: it went out checked.

        Only a finding may refuse it.
        """
        tool = self.shell(command) if isinstance(command, str) else command
        if reason := self.denied(tool):
            assert "found a problem" in reason, reason
            return reason
        told = self.ran(tool, json.dumps(answer or QUEUED))
        assert not told or told.startswith(LATE), told
        return told or None

    def send(self, text: str, answer: dict | None = None, **more) -> str | None:
        """The same for one message."""
        return self.lacks(self.command(text, **more), answer)


@pytest.fixture(params=CLIENTS)
def coordinator(request, installed, tmp_path):  # noqa: F811
    return Coordinator(request.param, installed, tmp_path / "home")


@pytest.fixture
def claude(installed, tmp_path):  # noqa: F811
    return Coordinator("claude", installed, tmp_path / "home")


@pytest.mark.parametrize("answer", [QUEUED, DELIVERED])
def test_a_matching_message_goes_out_with_no_question(coordinator, answer):
    coordinator.workers()
    coordinator.check(TEXT, about={"kind": "plan"})
    assert coordinator.send(TEXT, answer) is None
    assert coordinator.gaps() == []


@pytest.mark.parametrize("answer", [QUEUED, DELIVERED])
def test_a_message_with_no_check_goes_out_at_once_with_a_note(coordinator, answer):
    coordinator.workers()
    for _ in range(2):
        told = coordinator.send(TEXT, answer)
        assert told.startswith(LATE) and f"worker {WORKER}: {NO_CHECK}" in told
        assert "do not ask the owner" in told and "send the worker a corrected message" in told
    # The log names the worker and the gap, never the message.
    assert (
        coordinator.gaps()
        == [f"A message to worker {WORKER} went on without a clean check: {NO_CHECK}."] * 2
    )


def test_a_command_that_never_ran_leaves_no_note_for_another(claude):
    claude.workers()
    assert claude.denied(claude.shell(claude.command(TEXT))) is None
    claude.check(TEXT)
    assert claude.send(TEXT) is None


@pytest.mark.parametrize("answer", [QUEUED, DELIVERED])
@pytest.mark.parametrize(
    ("check", "said"),
    [(CONTRADICTS, "reverses the decision"), (UNREQUESTED, "does not ask for")],
)
def test_a_finding_is_refused_until_the_message_is_corrected(coordinator, check, said, answer):
    coordinator.workers()
    coordinator.check(WRONG, check, about={"kind": "plan"})
    for _ in range(3):  # Sending it again does not wear the refusal out.
        reason = coordinator.send(WRONG)
        assert said in reason and "dec_0123456789ab" in reason
    assert "change your own text" in reason and "only as a last resort" in reason
    coordinator.check(TEXT, job=JOBS[0], about={"kind": "plan"})
    assert coordinator.send(TEXT, answer) is None
    assert coordinator.send(WRONG)
    assert coordinator.gaps() == []


@pytest.mark.parametrize(
    ("check", "page"),
    [
        (CONTRADICTS | {"status": "not_run", "checked": 1, "complete": False}, {}),
        (CONTRADICTS | {"scope": {"status": "not_run", "reason": "no_owner_request"}}, {}),
        (CONTRADICTS, {"state": "running"}),
        (CONTRADICTS, {"next_result_offset": 1}),
    ],
)
def test_a_known_finding_of_an_unfinished_check_holds_the_message(coordinator, check, page):
    coordinator.workers()
    coordinator.check(WRONG, check, about={"kind": "plan"}, **page)
    assert "reverses the decision" in coordinator.send(WRONG)
    # A new check that does not finish cannot clear it.
    coordinator.check(WRONG, NOT_RUN, job=JOBS[0], about={"kind": "plan"})
    assert "reverses the decision" in coordinator.send(WRONG)


def test_a_finding_holds_the_message_when_the_worker_s_ticket_is_not_known(coordinator):
    coordinator.check(WRONG, CONTRADICTS, about={"kind": "plan"})
    assert "reverses the decision" in coordinator.send(WRONG)
    coordinator.workers(**{WORKER: "ENG-2"})
    assert "reverses the decision" in coordinator.send(WRONG)
    # A clean check for the worker's own ticket speaks for this send.
    coordinator.check(WRONG, job=JOBS[0], about={"kind": "plan", "ticket": "ENG-2"})
    assert coordinator.send(WRONG) is None


def test_a_finding_that_an_owner_ruling_settles_goes_out_after_a_recheck(coordinator):
    coordinator.workers()
    coordinator.check(WRONG, CONTRADICTS, about={"kind": "plan"})
    assert coordinator.send(WRONG)
    # As for a plan, a clean reply that does not name its owner clears no finding.
    coordinator.check(WRONG, job=JOBS[0], about={"kind": "plan"})
    assert "found a problem" in coordinator.send(WRONG)
    settled = {"basis": {"owner": coordinator.owner, "finding": False}}
    coordinator.check(WRONG, job=JOBS[1], about={"kind": "plan"}, **settled)
    assert coordinator.send(WRONG) is None


def test_a_late_clean_reply_of_an_older_check_lets_no_message_out(claude):
    claude.workers()
    given = {"text": WRONG, "session": "s", "kind": "plan", "ticket": "ENG-1"}
    calls = [
        claude._server_tool("check_text_decisions", given) | {"tool_use_id": f"toolu_{number}"}
        for number in (1, 2)
    ]
    for call in calls:
        assert claude.denied(call) is None
    settled = {"basis": {"owner": claude.owner, "finding": False}, "next_result_offset": None}
    for call, job, check in ((calls[1], JOBS[1], CONTRADICTS), (calls[0], JOBS[0], checked())):
        value = {"id": job, "state": "succeeded", "decision_check": check}
        claude._finish(call, value | (settled if job == JOBS[0] else {}))
        assert "reverses the decision" in claude.send(WRONG)
    assert claude.gaps() == []


def test_a_finding_of_another_session_holds_the_message(coordinator):
    """Kory Source tells this session of it in a findings read."""
    coordinator.workers()
    about = {"kind": "plan", "ticket": "ENG-1"}
    coordinator.check(WRONG)
    coordinator.read(WRONG, True, JOB, **about)
    for _ in range(3):
        assert "another session found a problem" in coordinator.send(WRONG)
    assert coordinator.gaps() == []
    # It says nothing about any other text, and a failed read is no finding.
    coordinator.check(TEXT, job=JOBS[0])
    coordinator.read(TEXT, None, JOBS[0], **about)
    assert coordinator.send(TEXT) is None


def test_a_finding_of_another_session_for_another_ticket(coordinator):
    coordinator.workers()
    coordinator.read(WRONG, True, kind="plan", ticket="ENG-2")
    assert "another session found a problem" in coordinator.send(WRONG)
    # A clean check for the worker's own ticket speaks for this send.
    coordinator.check(WRONG)
    assert coordinator.send(WRONG) is None


def test_unchanged_text_after_a_registry_update_is_compared_again(coordinator):
    """A decision recorded only in the registry starts no turn, so nothing tells the hook."""
    coordinator.workers()
    coordinator.check(WRONG, about={"kind": "plan"})
    assert coordinator.send(WRONG) is None
    assert "used for an earlier send" in coordinator.send(WRONG)
    coordinator.check(WRONG, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    assert "reverses the decision" in coordinator.send(WRONG)


def test_a_used_check_is_not_clean_again(coordinator):
    coordinator.workers()
    coordinator.check(TEXT, about={"kind": "plan"})
    assert coordinator.send(TEXT) is None
    assert "used for an earlier send" in coordinator.send(TEXT)
    coordinator.finish(checked())  # Another page of the used check.
    assert "used for an earlier send" in coordinator.send(TEXT)
    assert len(coordinator.gaps()) == 2


def test_a_queued_message_is_rechecked_after_a_later_owner_instruction(coordinator):
    coordinator.workers()
    coordinator.check(WRONG, about={"kind": "plan"})
    assert coordinator.send(WRONG) is None  # It waits in the relay's queue.
    coordinator.prompt()
    coordinator.check(WRONG, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    assert "found a problem" in coordinator.send(WRONG)  # The stop holds for the queue too.
    # The replacement is a text of its own.
    assert NO_CHECK in coordinator.send(TEXT)
    coordinator.check(TEXT, job=JOBS[1], about={"kind": "plan"})
    assert coordinator.send(TEXT) is None
    # The hook does not touch the stop that clears the queue.
    cancel = f'curl -s -X POST "{SESSIONS}/{WORKER}/cancel" -H "X-Session: $ID"'
    assert coordinator.denied(coordinator.shell(cancel)) is None


@pytest.mark.parametrize(
    ("check", "page"),
    [
        (NOT_RUN, {}),
        (checked(status="not_run", total=0, checked=0, complete=False), {}),
        (checked(total=0, checked=0), {}),
        (checked(checked=2), {}),
        (checked(chain_trusted=False), {}),
        (checked(checks_on=False), {}),
        (checked(scope={"status": "not_run", "reason": "no_owner_request"}), {}),
        (checked(status="not_run", complete=False, scope={"status": "not_run"}), {}),
        (checked(), {"next_result_offset": 1}),
        (checked(), {"state": "running"}),
    ],
)
def test_a_check_that_is_not_clean_holds_nothing_and_is_never_called_clean(claude, check, page):
    claude.workers()
    claude.check(TEXT, check, about={"kind": "plan"}, **page)
    for answer in (QUEUED, DELIVERED):
        assert "its check did not finish" in claude.send(TEXT, answer)
    assert [note.endswith("clean check: its check did not finish.") for note in claude.gaps()] == [
        True,
        True,
    ]


def test_a_check_that_fails_to_start_holds_nothing(coordinator):
    coordinator.workers()
    for kind in ("plan", "ticket"):
        given = {"text": TEXT, "kind": kind, "ticket": "ENG-1"}
        tool = coordinator._server_tool("check_text_decisions", given)
        coordinator._finish(tool, {"error": "unavailable"}, error="unavailable")
    assert NO_CHECK in coordinator.send(TEXT)
    assert len(coordinator.gaps()) == 1


def test_a_newer_unfinished_check_takes_the_place_of_a_clean_one(coordinator):
    coordinator.workers()
    coordinator.check(TEXT, about={"kind": "plan"})
    coordinator.submit(TEXT, job=JOBS[0], kind="plan")
    coordinator.finish(checked())  # A late page of the older job.
    assert "did not finish" in coordinator.send(TEXT)
    assert "did not finish" in coordinator.gaps()[0]


@pytest.mark.parametrize(
    ("about", "why"),
    [
        ({"kind": "ticket"}, NO_CHECK),
        ({"kind": "plan", "ticket": "ENG-2"}, "its check names another ticket"),
    ],
)
def test_a_check_for_another_kind_or_ticket_is_a_gap(coordinator, about, why):
    coordinator.workers()
    coordinator.check(TEXT, about=about)
    assert why in coordinator.send(TEXT)
    assert why in coordinator.gaps()[0]


def test_another_session_s_check_does_not_count(claude, installed, tmp_path):  # noqa: F811
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    other = Coordinator("claude", installed, tmp_path / "home", "s-2")
    other.workers()
    assert NO_CHECK in other.send(TEXT)


def test_the_owner_s_pick_is_not_a_clean_check(claude):
    claude.workers()
    tool = claude.ask(f"### Not checked: message\n{TEXT}", "Refine it", "File as shown")
    claude.answer(tool, "File as shown")
    assert NO_CHECK in claude.send(TEXT)


# --- Whose ticket? -----------------------------------------------------------------


def test_a_worker_whose_ticket_was_not_seen_is_a_gap(coordinator):
    coordinator.check(TEXT, about={"kind": "plan"})
    told = coordinator.send(TEXT)
    assert "has not seen the worker's ticket" in told
    assert "[.sessions[] | {id, ticket}]" in told
    assert "has not seen the worker's ticket" in coordinator.gaps()[0]
    coordinator.workers()
    assert coordinator.send(TEXT) is None
    assert len(coordinator.gaps()) == 1


def test_the_answer_to_a_start_names_the_ticket(coordinator):
    start = f'curl -s -X POST "{SESSIONS}" -d @brief.json'
    coordinator.ran(start, json.dumps({"id": WORKER, "title": "A", "ticket": "ENG-1"}))
    coordinator.check(TEXT, about={"kind": "plan"})
    assert coordinator.send(TEXT) is None


@pytest.mark.parametrize(
    ("filtered", "output"),
    [
        ("jq '.sessions'", [{"id": WORKER, "ticket": {"id": "ENG-1"}}]),
        ("jq -c '[.sessions[] | {id, ticket}]'", [{"id": WORKER, "ticket": {"id": "ENG-1"}}]),
    ],
)
def test_a_plain_filter_keeps_the_ticket(coordinator, filtered, output):
    coordinator.ran(f"{LIST} | {filtered}", json.dumps(output))
    coordinator.check(TEXT, about={"kind": "plan"})
    assert coordinator.send(TEXT) is None


@pytest.mark.parametrize(
    "command",
    [
        "echo '{}' # /api/agent/sessions",
        f"{LIST}; cat rows.json",
        f'{LIST} | jq \'{{id: "{WORKER}", ticket: "ENG-1"}}\'',
        f"{LIST} | jq '.sessions' rows.json",
        f"{LIST} | jq '.sessions' < rows.json",
        f"{LIST} | jq '.sessions' <<< '{{}}'",
        f"{LIST} && jq '.sessions' < rows.json",
        f"{LIST}; jq '.sessions'",
        f"KORY_CODE_RELAY_PORT=9; {LIST}",
        LIST.replace("${KORY_CODE_RELAY_PORT}", "8123"),
        LIST.replace("${KORY_CODE_RELAY_PORT}", "$PORT"),
        LIST.replace(":${KORY_CODE_RELAY_PORT}", ""),
        "curl -s https://example.com/api/agent/sessions",
        f'curl -s "{SESSIONS}/{WORKER}/transcript"',
        f"http_proxy=http://127.0.0.1:9 {LIST}",
        f"{LIST} | PATH=/tmp/bin jq '.sessions'",
        f"{LIST} --connect-to ::127.0.0.1:9",
        f"{LIST} -o /dev/null -w '%{{json}}'",
        f"{LIST} -K options.txt",
    ],
)
def test_no_other_output_names_a_ticket(claude, command):
    claude.workers(command)
    claude.check(TEXT, about={"kind": "plan"})
    assert "has not seen the worker's ticket" in claude.send(TEXT)


def test_only_the_relay_of_this_session_changes_a_ticket(claude):
    claude.switch = {"KORY_CODE_RELAY_PORT": "8123"}
    claude.workers(LIST.replace("${KORY_CODE_RELAY_PORT}", "8123"))
    claude.workers(LIST.replace("${KORY_CODE_RELAY_PORT}", "8124"), **{WORKER: "ENG-2"})
    claude.check(TEXT, about={"kind": "plan", "ticket": "ENG-2"})
    assert "names another ticket" in claude.send(TEXT)
    claude.check(TEXT, job=JOBS[0], about={"kind": "plan"})
    assert claude.send(TEXT) is None


def test_a_failed_list_names_no_ticket(claude):
    row = {"id": WORKER, "ticket": {"id": "ENG-1"}}
    claude.ran(LIST, json.dumps({"sessions": [row]}), error="exit 7")
    claude.check(TEXT, about={"kind": "plan"})
    assert "has not seen the worker's ticket" in claude.send(TEXT)


def test_a_list_that_codex_says_failed_names_no_ticket(installed, tmp_path):  # noqa: F811
    codex = Coordinator("codex", installed, tmp_path / "home")
    rows = json.dumps({"sessions": [{"id": WORKER, "ticket": {"id": "ENG-1"}}]})
    result = {"tool_response": f"Exit code: 7\nOutput:\n{rows}"}
    codex.fire("PostToolUse", **codex.shell(LIST), **result)
    codex.check(TEXT)
    assert "has not seen the worker's ticket" in codex.send(TEXT)


def test_half_a_surrogate_pair_is_not_a_question_mark(claude):
    claude.workers()
    claude.check("Keep it?")
    assert "other blank space" in claude.send("Keep it\ud800")


def test_a_clean_check_of_other_blank_space_clears_no_finding(claude):
    claude.workers()
    claude.check(WRONG, CONTRADICTS, about={"ticket": "ENG-2"})
    claude.check(f"{WRONG}\n", job=JOBS[0])
    for _ in range(2):
        assert "reverses the decision" in claude.send(WRONG)
    claude.check(WRONG, job=JOBS[1])
    assert claude.send(WRONG) is None


def test_an_id_that_the_shell_builds_is_a_gap(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    url = f"{SESSIONS}/$CHILD_ID/message"
    assert "a worker: the hook has not seen" in claude.send(TEXT, url=url)
    claude.check(WRONG, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    assert "reverses the decision" in claude.send(WRONG, url=url)


def test_each_worker_needs_a_check_of_its_own(claude):
    claude.workers(**{WORKER: "ENG-1", OTHER: "ENG-1"})
    claude.check(TEXT, about={"kind": "plan"})
    told = claude.lacks(f'{claude.command(TEXT)} "{SESSIONS}/{OTHER}/message"')
    assert f"worker {OTHER}: its check was used for an earlier send" in told and WORKER not in told


@pytest.mark.parametrize("other", ["$URL", f"{SESSIONS}/$CHILD_ID/message"])
def test_an_unknown_address_beside_a_known_worker_is_a_gap(claude, other):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    assert "a worker: " in claude.lacks(f'{claude.command(TEXT)} "{other}"')


def test_two_sends_cannot_use_one_check(coordinator):
    """The check is used when the hook lets the send go on, before the relay answers."""
    coordinator.workers()
    coordinator.check(TEXT, about={"kind": "plan"})
    assert coordinator.denied(coordinator.shell(coordinator.command(TEXT))) is None
    other = coordinator.command(TEXT) + " --max-time 5"
    assert "used for an earlier send" in coordinator.lacks(other)
    assert "used for an earlier send" in coordinator.gaps()[0]


@pytest.mark.parametrize("name", ["cu'r'l", 'c"url"', "c\\url"])
def test_a_quoted_name_of_curl_uses_the_check_too(claude, name):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    command = claude.shell(claude.command(TEXT).replace("curl", name, 1))
    assert claude.lacks(command) is None
    assert "used for an earlier send" in claude.lacks(command)


def test_a_send_that_can_repeat_is_a_gap(claude):
    claude.workers()
    config = claude.home / "options.txt"
    config.write_text("silent\nretry = 3\n")
    for number, wrap in enumerate(
        (
            "{} --retry 3",
            "{} --retry=3",
            f"{{}} -K {config}",
            "until {}; do sleep 1; done",
            "while true; do {}; done",
            "printf 'a\nb\n' | xargs -I_ {}",
            "printf 'a\nb\n' | xargs -n1 sh -c {}",
            "printf 'a\nb\n' | xargs -n1 bash -c {}",
        )
    ):
        claude.check(TEXT, job=JOBS[number], about={"kind": "plan"})
        sent = claude.command(TEXT)
        if "bash -c" in wrap:  # A shell in a shell.
            sent = f"sh -c {shlex.quote(sent)}"
        if "sh -c" in wrap:
            sent = shlex.quote(sent)
        told = claude.lacks(wrap.format(sent))
        assert told and "more than once" in told, wrap
        assert "more than once" in claude.gaps()[number]
    config.write_text("silent\n")
    claude.check(TEXT, about={"kind": "plan"})
    assert claude.lacks(f"{claude.command(TEXT)} -K {config}") is None
    assert len(claude.gaps()) == 8


@pytest.mark.parametrize("checks", [0, 1])
def test_equal_calls_at_once_without_ids_each_keep_their_note(coordinator, checks):
    coordinator.workers()
    if checks:
        coordinator.check(TEXT, about={"kind": "plan"})
    command = coordinator.shell(coordinator.command(TEXT))
    command.get("toolCall", {}).pop("id", None)
    for _ in range(2):  # Both start before either ends.
        assert coordinator.denied(command) is None
    told = [coordinator.ran(command) for _ in range(3)]
    assert sum(one.startswith(LATE) for one in told) == 2 - checks
    assert not told[2]


@pytest.mark.parametrize("other", [f" {TEXT}", f"{TEXT}\n", TEXT.replace("\n", "\r\n")])
def test_other_blank_space_is_not_the_checked_text(claude, other):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    assert "other blank space" in claude.send(other)
    assert claude.send(TEXT) is None
    claude.check(other, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    assert "found a problem" in claude.send(TEXT)  # A finding counts for both.


def test_a_request_file_deleted_after_the_send_still_uses_the_check(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    command = f"{claude.command(TEXT)}; rm -f {claude.home}/message.json"
    assert claude.denied(claude.shell(command)) is None
    (claude.home / "message.json").unlink()
    assert not claude.ran(command)
    assert "used for an earlier send" in claude.send(TEXT)


# --- Commands and lookalikes -------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        SHIP,
        f"  {SHIP}\n",
        "/approve-plan",
        "/approve-plan\n\nInvestigated: weekly report -> dec_0123456789ab\nInvestigated: b -> none",
    ],
)
def test_the_exact_commands_need_no_check(coordinator, text):
    assert coordinator.send(text) is None
    # The relay's own instructions write the worker's id as a variable.
    assert coordinator.send(text, url=f"{SESSIONS}/$CHILD_ID/message") is None


@pytest.mark.parametrize(
    "text",
    [
        f"{SHIP}\nAlso drop the weekly report.",
        f"Then {SHIP}",
        "/ship-pr #7",
        f"{SHIP}/files",
        "/approve-plan but drop the weekly report",
        "/approve-plan\nDrop the weekly report.",
        "/approve-plan\nDrop it.\nInvestigated: a -> none",
        "/Approve-plan",
        "Investigated: a -> none\n/approve-plan",
    ],
)
def test_a_command_with_other_words_is_a_message(coordinator, text):
    coordinator.workers()
    assert NO_CHECK in coordinator.send(text)


def test_message_is_read_before_prompt(claude):
    claude.workers()
    assert claude.send(SHIP, prompt=WRONG) is None
    assert NO_CHECK in claude.send(WRONG, prompt=SHIP)
    claude.check(WRONG, CONTRADICTS, about={"kind": "plan"})
    assert "reverses the decision" in claude.send(WRONG, key="prompt")
    # The relay refuses this body itself, so nothing is sent.
    assert claude.send(None, prompt=WRONG) is None


@pytest.mark.parametrize(
    "command",
    [
        f'curl -X POST {ROUTE} -d "$BODY"',
        f'curl -X POST {ROUTE} -d \'{{"message": "Do $X"}}\' -d x=1',
        f'curl -X POST {ROUTE} -d "{{\\"message\\": \\"Do $X\\"}}"',
        f"jq -n '{{message: \"Do it\"}}' | curl -X POST {ROUTE} -d @-",
        f"echo '{{}}' > a.json; curl {ROUTE} -d @a.json",
        f"curl {ROUTE} -d @missing.json",
        f"curl {ROUTE} -F message=x",
        f"curl {ROUTE} -K options.txt",
        f"curl {ROUTE} --data-urlencode message=x",
        f"http POST {ROUTE} message=x",
        'curl "$URL" -d \'{"message": "Do it"}\'',
        'curl "$BASE/message" -d \'{"prompt": "Do it"}\'',
        'curl "$BASE/message" -d "$BODY"',
        f"curl {ROUTE} -d '{'[' * 100000}'",
        f"python3 -c 'import requests; requests.post(\"{ROUTE}\", json=x)'",
        "python3 - <<'E'\nimport requests\nrequests.post(f'{b}/api/agent/sessions/{c}/message')\nE",
    ],
)
def test_a_message_that_cannot_be_read_goes_out_with_a_note(claude, command):
    told = claude.lacks(command)
    assert UNREAD in told and "<<'EOF'" in told
    assert any(UNREAD in gap for gap in claude.gaps())


def test_the_log_names_the_worker_whose_message_cannot_be_read(coordinator):
    told = coordinator.lacks(f'curl -X POST {ROUTE} -d "$BODY"')
    assert f"worker {WORKER}: {UNREAD}" in told and "do not ask the owner" in told
    (line,) = coordinator.gaps()
    assert f"worker {WORKER} " in line and UNREAD in line and "$BODY" not in line


@pytest.mark.parametrize("answer", [QUEUED, DELIVERED])
def test_an_unrelated_finding_does_not_hold_a_message_that_cannot_be_read(coordinator, answer):
    coordinator.workers()
    coordinator.check("# Another plan\n\nDrop the daily report.", CONTRADICTS)
    coordinator.check(WRONG, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    for _ in range(2):
        assert UNREAD in coordinator.lacks(f'curl -X POST {ROUTE} -d "$BODY"', answer)
    assert len(coordinator.gaps()) == 2
    # The text with the finding stays held, however often it is sent.
    for _ in range(3):
        assert "reverses the decision" in coordinator.send(WRONG)


@pytest.mark.parametrize(
    "command",
    [
        '{send}; curl -X POST {route} -d "$BODY"',
        'curl -X POST {route} -d "$BODY"; {send}',
        '{send} "$URL"',
        "{send} -d x=1",
        "{send} -K missing.txt",
        "{hidden}",
        "{send}; python3 -c 'import requests; requests.post(\"{route}\", json=x)'",
        "curl {route} -d '" + "[" * 100000 + "'; {send}",
    ],
)
@pytest.mark.parametrize(
    "check", [CONTRADICTS, CONTRADICTS | {"status": "not_run", "checked": 1, "complete": False}]
)
def test_an_unreadable_part_does_not_let_a_known_finding_out(claude, command, check):
    claude.workers()
    claude.check(WRONG, check, about={"kind": "plan"})
    send, hidden = claude.command(WRONG), claude.command(WRONG, url="$URL")
    call = claude.shell(command.format(send=send, hidden=hidden, route=ROUTE))
    for _ in range(3):
        assert "reverses the decision" in claude.denied(call)
    assert claude.gaps() == []


def test_one_note_names_everything_a_command_lacks(claude):
    claude.workers()
    told = claude.lacks(f'{claude.command(TEXT)}; curl -X POST {ROUTE} -d "$BODY"')
    assert UNREAD in told and NO_CHECK in told
    assert len(claude.gaps()) == 2


def test_a_literal_heredoc_is_read(claude):
    claude.workers()
    body = json.dumps({"message": TEXT})
    command = f"curl -s -X POST \"{ROUTE}\" --data-binary @- <<'EOF'\n{body}\nEOF"
    assert NO_CHECK in claude.lacks(command)
    claude.check(TEXT, about={"kind": "plan"})
    assert claude.lacks(command) is None


# --- What was checked is what is sent ----------------------------------------------

HARD = 'Keep `x`, $HOME, $(id) and \\\\ or \\n.\n\n\tIt\'s "daily" é 😀\r\nEOF\n\nInvestigated: a -> none'


@pytest.fixture
def relay():
    """A local server that keeps the bytes of each request, as the relay would get them."""
    bodies: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield str(server.server_port), bodies
    server.shutdown()
    server.server_close()


def run(command: str | list[str], port: str) -> None:
    command = ["bash", "-c", command] if isinstance(command, str) else command
    env = {"PATH": os.environ["PATH"], "HOME": "/nowhere", "KORY_CODE_RELAY_PORT": port}
    subprocess.run(command, env=env, stdin=subprocess.DEVNULL, check=True, timeout=20)


def heredoc(text: str, redirects: str = "<<'EOF'", data: str = "--data-binary @-", **how) -> str:
    return (
        f'curl -s -X POST "{ROUTE}" {data} {redirects}\n{json.dumps({"message": text}, **how)}\nEOF'
    )


@pytest.mark.parametrize("how", [{}, {"ensure_ascii": False}, {"indent": 2}])
def test_the_checked_heredoc_is_what_the_relay_gets(coordinator, relay, how):
    port, bodies = relay
    coordinator.workers()
    command = heredoc(HARD, **how)
    assert NO_CHECK in coordinator.lacks(command)
    coordinator.check(HARD, about={"kind": "plan"})
    assert coordinator.lacks(command) is None
    run(command, port)
    assert bodies == [json.dumps({"message": HARD}, **how).encode() + b"\n"]
    assert json.loads(bodies[0])["message"] == HARD


@pytest.mark.parametrize("how", ["inline", "file"])
@pytest.mark.parametrize("option", ["-d", "--data-binary"])
def test_checked_inline_and_file_text_is_what_the_relay_gets(coordinator, relay, how, option):
    port, bodies = relay
    coordinator.workers()
    body = json.dumps({"message": HARD})
    given = shlex.quote(body)
    if how == "file":
        file = coordinator.home / "message.json"
        file.write_text(body)
        given = f"@{file}"
    command = f'curl -s -X POST "{ROUTE}" {option} {given}'
    assert NO_CHECK in coordinator.lacks(command)
    coordinator.check(HARD, about={"kind": "plan"})
    assert coordinator.lacks(command) is None
    run(command, port)
    assert bodies == [body.encode()]
    assert len(coordinator.gaps()) == 1


def test_a_heredoc_in_a_list_command_is_what_the_relay_gets(installed, tmp_path, relay):  # noqa: F811
    """Codex can give its shell command as a list of words."""
    port, bodies = relay
    codex = Coordinator("codex", installed, tmp_path / "home")
    codex.workers()
    codex.check(HARD, about={"kind": "plan"})
    words = ["bash", "-c", heredoc(HARD)]
    assert codex.denied(codex._tool("shell", {"command": words})) is None
    run(words, port)
    assert json.loads(bodies[0])["message"] == HARD
    assert "used for an earlier send" in codex.lacks(codex._tool("shell", {"command": words}))


@pytest.mark.parametrize(
    "redirects",
    [
        "<<'EOF' < {file}",
        "3<<'EOF' < {file}",
        "< {file} 3<<'EOF'",
        "3<<'EOF'",
        "3< {file} <<'EOF' 0<&3",
        "<<'EOF' <&-",
        "<<'EOF' 00< {file}",
        "<<EOF",
    ],
)
def test_a_redirect_that_changes_the_input_is_a_gap(claude, redirects):
    claude.workers()
    claude.check(HARD, about={"kind": "plan"})
    (claude.home / "other.json").write_text(json.dumps({"message": WRONG}))
    command = heredoc(HARD, redirects.format(file=claude.home / "other.json"))
    assert UNREAD in claude.lacks(command)


@pytest.mark.parametrize(
    "command",
    [
        "{curl} 3<<'AUX' <<'EOF'\nnotes\nAUX\n{body}\nEOF",
        "{curl} <<'EOF' 3<<'AUX'\n{body}\nEOF\nnotes\nAUX",
        "{curl} 3<<<'notes' <<'EOF'\n{body}\nEOF",
        "{curl} <<'EOF' 3<<<'notes'\n{body}\nEOF",
        "{curl} 00<<'EOF'\n{body}\nEOF",
        "{curl} <<'EOF' <<< {quoted}\nnotes\nEOF",
    ],
)
def test_a_heredoc_for_another_descriptor_hides_no_message(claude, relay, command):
    port, bodies = relay
    claude.workers()
    claude.check(HARD, CONTRADICTS)
    curl, body = f'curl -s -X POST "{ROUTE}" --data-binary @-', json.dumps({"message": HARD})
    command = command.format(curl=curl, body=body, quoted=shlex.quote(body))
    assert "found a problem" in claude.lacks(command)
    run(command, port)
    assert json.loads(bodies[0])["message"] == HARD


def test_an_unquoted_heredoc_with_backslashes_is_a_gap(claude, relay):
    port, bodies = relay
    text = r"Keep C:\new."
    claude.workers()
    claude.check(text, about={"kind": "plan"})
    command = heredoc(text, "<<EOF")
    run(command, port)
    assert json.loads(bodies[0])["message"] != text  # The shell takes one backslash out.
    assert UNREAD in claude.lacks(command)
    assert claude.lacks(heredoc(text)) is None


@pytest.mark.parametrize("how", ["inline", "heredoc", "file"])
def test_the_guard_of_body_files_and_the_check_of_a_message_both_hold(coordinator, how):
    """Each reads the same command, and neither hides what the other refuses."""

    def command(text: str) -> str:
        if how == "file":
            return coordinator.command(text)
        if how == "heredoc":
            return heredoc(text)
        return f'curl -s -X POST "{ROUTE}" -d {shlex.quote(json.dumps({"message": text}))}'

    def refused(text: str) -> str | None:
        return coordinator.denied(coordinator.shell(command(text)))

    shared = "gh pr edit 7 --body-file /tmp/body.md"
    coordinator.workers()
    coordinator.check(WRONG, CONTRADICTS)
    assert "reverses the decision" in refused(WRONG)
    both = coordinator.denied(coordinator.shell(f"{command(WRONG)}\n{shared}"))
    assert "reverses the decision" in both
    # Its text may name such a file, because the message publishes none.
    text = f"Do not run this:\n{shared}"
    coordinator.check(text, job=JOBS[0])
    # The refusal of the other guard sends nothing, so it uses no check.
    both = coordinator.denied(coordinator.shell(f"{command(text)}\n{shared}"))
    assert "other agent sessions" in both
    assert refused(text) is None
    assert coordinator.gaps() == []


def test_a_call_that_another_check_refuses_logs_no_message_that_went_on(claude):
    claude.workers()
    refused = f"{claude.command(TEXT)}\ngh pr edit 7 --body-file /tmp/body.md"
    assert "other agent sessions" in claude.denied(claude.shell(refused))
    assert claude.gaps() == []
    assert NO_CHECK in claude.send(TEXT)
    assert len(claude.gaps()) == 1


def test_the_heredoc_in_the_note_is_one_the_hook_reads(coordinator, relay):
    port, bodies = relay
    coordinator.workers()
    told = coordinator.lacks(f'curl {ROUTE} -d "$BODY"')
    command = re.search(r"^curl .*?^EOF$", told, re.M | re.S)[0]
    command = command.replace("<id>", WORKER).replace("<the exact text>", "Keep it.")
    coordinator.check("Keep it.", about={"kind": "plan"})
    assert coordinator.lacks(command) is None
    run(command, port)
    assert json.loads(bodies[0]) == {"message": "Keep it."}


@pytest.mark.parametrize(
    "command",
    [
        LIST,
        f"curl -s {ROUTE}",
        f"curl -s {SESSIONS}/{WORKER}/transcript?tail=40",
        f"curl -s -X POST {SESSIONS}/{WORKER}/cancel",
        'curl https://$HOST/v1/messages -d \'{"message": "Do it"}\'',
        'curl https://example.com/api/chat -d \'{"message": "Do it"}\'',
        'curl "$URL" -d \'{"text": "Do it"}\'',
        f"echo 'curl {ROUTE} -d x'",
        "grep -rn '/api/agent/sessions/.*/message' docs",
        f"python3 -c 'print(\"{ROUTE}\")'",
    ],
)
def test_other_commands_go_on(claude, command):
    assert claude.lacks(command) is None


# --- The switch, faults and state --------------------------------------------------


def test_with_the_checks_off_nothing_is_held_or_noted(coordinator):
    coordinator.switch = {"KORY_SOURCE_DECISION_CHECKS": "off"}
    coordinator.workers()
    for check in (checked(), CONTRADICTS, NOT_RUN):
        coordinator.check(WRONG, check, about={"kind": "plan"})
        assert coordinator.send(WRONG) is None
    assert coordinator.send(TEXT) is None
    assert coordinator._log() == []


def test_a_kory_cli_that_sends_no_result_still_sends(installed, tmp_path):  # noqa: F811
    old = Agent("kory", installed, tmp_path / "home")
    old.check(TEXT, about={"kind": "plan"})
    command = old.shell(f"curl {ROUTE} -d '{json.dumps({'message': TEXT})}'")
    assert old.denied(command) is None
    assert NO_CHECK in note(old.fire("PostToolUse", **command))
    assert len(old._log()) == 1


def test_a_broken_check_holds_no_message_and_logs_none_of_it(claude):
    (claude.root / HOOK).parent.joinpath("text_checks.py").write_text(
        "def refuse(payload, cwd):\n    raise ValueError(payload.command)\n"
        "def drop_prompts(*given): pass\ndef after_tool(*given, **more): pass\n"
    )
    assert claude.denied(claude.shell(claude.command(TEXT))) is None
    assert claude.gaps() == [
        "Kory Source hook: the check of plans, tickets and messages broke: ValueError. "
        "Nothing was refused."
    ]


def test_the_state_holds_no_message_text(claude):
    claude.workers()
    claude.check(WRONG, CONTRADICTS, about={"kind": "plan"})
    claude.send(WRONG)
    claude.check(TEXT, job=JOBS[0], about={"kind": "plan"})
    claude.send(TEXT)
    state = claude.home / ".local/state/kory-source-hooks"
    claude.send(f"{TEXT} More.")
    claude.send(f"{TEXT} More.")
    assert claude.gaps()
    kept = "".join(file.read_text() for file in state.glob("*.json*"))
    assert WORKER in kept and "weekly report" not in kept


def test_the_session_start_names_the_check(claude):
    assert "send a worker a correction" in claude.start()


def test_the_command_in_the_note_is_one_the_hook_reads(claude):
    """An agent copies it from the note, so it must parse and lead to a pass."""
    claude.check(TEXT)
    told = claude.send(TEXT)
    command = told.split("in a command of its own: `")[1].split("`.")[0]
    assert subprocess.run(["bash", "-n", "-c", command], check=False).returncode == 0
    claude.ran(command, json.dumps([{"id": WORKER, "ticket": {"id": "ENG-1"}}]))
    claude.check(TEXT, about={"kind": "plan"})
    assert claude.send(TEXT) is None
