"""A message to a worker needs a clean check of its exact text, for every client's payloads.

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

from tests.test_shared_text_checks_on import CLIENTS, NOT_RUN, Agent, checked, finding
from tests.test_shared_tooling import HOOK, installed, installer, repo  # noqa: F401

WORKER, OTHER = "0a1b2c3d-worker", "4e5f6a7b-worker"
SESSIONS = "http://127.0.0.1:${KORY_CODE_RELAY_PORT}/api/agent/sessions"
ROUTE = f"{SESSIONS}/{WORKER}/message"
SHIP = "/ship-pr https://github.com/example/widgets/pull/7"
TEXT = "Keep the weekly report.\n\nInvestigated: weekly report -> dec_0123456789ab"
WRONG = "Replace the weekly report with a daily one."
LIST = f'curl -s "{SESSIONS}" -H "X-Session: $ID"'
JOBS = [f"txt_{number:032x}" for number in range(1, 9)]
CONTRADICTS = checked(contradictions=[finding("reverses", "Replace the weekly report")])
UNREQUESTED = checked(contradictions=[finding("unrequested", "with a daily one")])


class Coordinator(Agent):
    reads = True  # A kory CLI build that sends its hooks each tool result.

    def ran(self, command: str, output: str = "{}", **extra) -> None:
        """The command ran and printed ``output``, in the shape each client reports it."""
        result: dict = {
            "claude": {"tool_response": {"stdout": output, "stderr": "", "interrupted": False}},
            "codex": {"tool_response": f"Exit code: 0\nOutput:\n{output}"},
            "grok": {"toolResult": {"output": output}},
            "agy": {"result": json.dumps({"content": [{"type": "text", "text": output}]})},
            "kory": {"tool_output": {"content": [{"type": "text", "text": output}]}},
        }[self.client]
        self.fire("PostToolUse", **self.shell(command), **result, **extra)

    def workers(self, command: str = LIST, **tickets: str) -> None:
        rows = [
            {"id": worker, "title": "A worker", "ticket": {"id": ticket, "url": "u"}}
            for worker, ticket in (tickets or {WORKER: "ENG-1"}).items()
        ]
        self.ran(command, json.dumps({"sessions": rows}, indent=2))

    def later(self, seconds: int) -> None:
        """Let time pass for the sends that have not returned."""
        for file in (self.home / ".local/state/kory-source-hooks").glob("*.json"):
            state = json.loads(file.read_text())
            for held in state.get("sending", {}).values():
                held["at"] -= seconds
            file.write_text(json.dumps(state))

    def command(self, text: str, url: str = ROUTE, key: str = "message", **more) -> str:
        file = self.home / "message.json"
        file.write_text(json.dumps({key: text} | more))
        return f'curl -s -X POST "{url}" -H "X-Session: $ID" -d @{file}'

    def send(self, text: str, **more) -> str | None:
        """Why the message is refused, or None when it went out."""
        command = self.command(text, **more)
        reason = self.denied(self.shell(command))
        if reason is None:
            # Both answers of the relay: delivered now, or waiting in the queue.
            self.ran(command, json.dumps({"queued": True, "fingerprint": "f"}))
        return reason


@pytest.fixture(params=CLIENTS)
def coordinator(request, installed, tmp_path):  # noqa: F811
    return Coordinator(request.param, installed, tmp_path / "home")


@pytest.fixture
def claude(installed, tmp_path):  # noqa: F811
    return Coordinator("claude", installed, tmp_path / "home")


def test_a_matching_message_goes_out_with_no_question(coordinator):
    coordinator.workers()
    assert "no clean check of this exact text" in coordinator.send(TEXT)
    coordinator.check(TEXT, about={"kind": "plan"})
    assert coordinator.send(TEXT) is None


@pytest.mark.parametrize(
    ("check", "said"),
    [(CONTRADICTS, "reverses the decision"), (UNREQUESTED, "does not ask for")],
)
def test_a_finding_is_refused_until_the_message_is_corrected(coordinator, check, said):
    coordinator.workers()
    coordinator.check(WRONG, check, about={"kind": "plan"})
    reason = coordinator.send(WRONG)
    assert said in reason and "dec_0123456789ab" in reason
    coordinator.check(TEXT, job=JOBS[0], about={"kind": "plan"})
    assert coordinator.send(TEXT) is None
    assert coordinator.send(WRONG)


def test_a_finding_that_an_owner_ruling_settles_goes_out_after_a_recheck(coordinator):
    coordinator.workers()
    coordinator.check(WRONG, CONTRADICTS, about={"kind": "plan"})
    assert coordinator.send(WRONG)
    coordinator.check(WRONG, job=JOBS[0], about={"kind": "plan"})
    assert coordinator.send(WRONG) is None


def test_unchanged_text_after_a_registry_update_is_compared_again(coordinator):
    """A decision recorded only in the registry starts no turn, so nothing tells the hook."""
    coordinator.workers()
    coordinator.check(WRONG, about={"kind": "plan"})
    assert coordinator.send(WRONG) is None
    assert "used for an earlier send" in coordinator.send(WRONG)
    coordinator.finish(checked())  # Another page of the used check.
    assert "used for an earlier send" in coordinator.send(WRONG)
    coordinator.check(WRONG, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    assert "reverses the decision" in coordinator.send(WRONG)


def test_a_queued_message_is_rechecked_after_a_later_owner_instruction(coordinator):
    coordinator.workers()
    coordinator.check(WRONG, about={"kind": "plan"})
    assert coordinator.send(WRONG) is None  # It waits in the relay's queue.
    coordinator.prompt()
    coordinator.check(WRONG, CONTRADICTS, job=JOBS[0], about={"kind": "plan"})
    assert "found a problem" in coordinator.send(WRONG)
    # The replacement needs a check of its own.
    assert "no clean check" in coordinator.send(TEXT)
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
        (checked(left_out=1), {}),
        (checked(checks_on=False), {}),
        (checked(scope={"status": "not_run", "reason": "no_owner_request"}), {}),
        (checked(status="not_run", complete=False, scope={"status": "not_run"}), {}),
        (checked(), {"next_result_offset": 1}),
        (checked(), {"state": "running"}),
    ],
)
def test_anything_short_of_a_clean_check_is_refused(claude, check, page):
    claude.workers()
    claude.check(TEXT, check, about={"kind": "plan"}, **page)
    assert "no clean check" in claude.send(TEXT)


def test_a_newer_unfinished_check_takes_the_place_of_a_clean_one(coordinator):
    coordinator.workers()
    coordinator.check(TEXT, about={"kind": "plan"})
    coordinator.submit(TEXT, job=JOBS[0], kind="plan")
    coordinator.finish(checked())  # A late page of the older job.
    assert "no clean check" in coordinator.send(TEXT)


@pytest.mark.parametrize("about", [{"kind": "ticket"}, {"kind": "plan", "ticket": "ENG-2"}])
def test_a_check_for_another_kind_or_ticket_does_not_count(coordinator, about):
    coordinator.workers()
    coordinator.check(TEXT, about=about)
    assert "no clean check" in coordinator.send(TEXT)


def test_another_session_s_check_does_not_count(claude, installed, tmp_path):  # noqa: F811
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    other = Coordinator("claude", installed, tmp_path / "home", "s-2")
    other.workers()
    assert "no clean check" in other.send(TEXT)


def test_the_owner_s_pick_does_not_replace_the_check(claude):
    claude.workers()
    tool = claude.ask(f"### Not checked: message\n{TEXT}", "Refine it", "File as shown")
    claude.answer(tool, "File as shown")
    assert "no clean check" in claude.send(TEXT)


# --- Whose ticket? -----------------------------------------------------------------


def test_a_worker_whose_ticket_was_not_seen_is_refused(coordinator):
    coordinator.check(TEXT, about={"kind": "plan"})
    reason = coordinator.send(TEXT)
    assert "has not shown the hook its ticket" in reason
    assert "[.sessions[] | {id, ticket}]" in reason
    coordinator.workers()
    assert coordinator.send(TEXT) is None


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
    ],
)
def test_no_other_output_names_a_ticket(claude, command):
    claude.workers(command)
    claude.check(TEXT, about={"kind": "plan"})
    assert "has not shown the hook its ticket" in claude.send(TEXT)


def test_only_the_relay_of_this_session_changes_a_ticket(claude):
    claude.switch = {"KORY_CODE_RELAY_PORT": "8123"}
    claude.workers(LIST.replace("${KORY_CODE_RELAY_PORT}", "8123"))
    claude.workers(LIST.replace("${KORY_CODE_RELAY_PORT}", "8124"), **{WORKER: "ENG-2"})
    claude.check(TEXT, about={"kind": "plan", "ticket": "ENG-2"})
    assert "ticket ENG-1: no clean check" in claude.send(TEXT)
    claude.check(TEXT, job=JOBS[0], about={"kind": "plan"})
    assert claude.send(TEXT) is None


def test_a_failed_list_names_no_ticket(claude):
    row = {"id": WORKER, "ticket": {"id": "ENG-1"}}
    claude.ran(LIST, json.dumps({"sessions": [row]}), error="exit 7")
    claude.check(TEXT, about={"kind": "plan"})
    assert "has not shown the hook its ticket" in claude.send(TEXT)


def test_an_id_that_the_shell_builds_is_refused(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    reason = claude.send(TEXT, url=f"{SESSIONS}/$CHILD_ID/message")
    assert "its id is built by the shell" in reason


def test_each_worker_needs_a_check_of_its_own(claude):
    claude.workers(**{WORKER: "ENG-1", OTHER: "ENG-1"})
    claude.check(TEXT, about={"kind": "plan"})
    both = f'{claude.command(TEXT)} "{SESSIONS}/{OTHER}/message"'
    assert "used for an earlier send" in claude.denied(claude.shell(both))
    # A refused command uses no check.
    assert claude.send(TEXT) is None


def test_an_unknown_address_beside_a_known_worker_is_refused(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    for other in ("$URL", f"{SESSIONS}/$CHILD_ID/message"):
        both = f'{claude.command(TEXT)} "{other}"'
        assert "is refused" in claude.denied(claude.shell(both))
    assert claude.send(TEXT) is None


def test_two_sends_cannot_hold_one_check(coordinator):
    coordinator.workers()
    coordinator.check(TEXT, about={"kind": "plan"})
    first = coordinator.shell(coordinator.command(TEXT))
    assert coordinator.denied(first) is None
    # Neither the same command nor another one may go out before the first has returned.
    assert "has not returned" in coordinator.denied(first)
    other = coordinator.shell(coordinator.command(TEXT) + " --max-time 5")
    assert "has not returned" in coordinator.denied(other)


def test_a_command_that_never_ran_frees_its_check_later(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    assert claude.denied(claude.shell(claude.command(TEXT))) is None
    claude.later(9 * 60)
    assert "has not returned" in claude.send(TEXT)
    claude.later(2 * 60)
    assert claude.send(TEXT) is None


def test_a_client_may_ask_twice_about_one_call(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    call = claude.shell(claude.command(TEXT))
    assert claude.denied(call | {"tool_use_id": "toolu_1"}) is None
    assert claude.denied(call | {"tool_use_id": "toolu_1"}) is None
    assert "has not returned" in claude.denied(call | {"tool_use_id": "toolu_2"})


@pytest.mark.parametrize("name", ["cu'r'l", 'c"url"', "c\\url"])
def test_a_quoted_name_of_curl_uses_the_check_too(claude, name):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    command = claude.command(TEXT).replace("curl", name, 1)
    assert claude.denied(claude.shell(command)) is None
    claude.ran(command)
    assert "used for an earlier send" in claude.denied(claude.shell(command))


def test_a_send_that_can_repeat_is_refused(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    send = claude.command(TEXT)
    config = claude.home / "options.txt"
    config.write_text("silent\nretry = 3\n")
    for command in (
        f"{send} --retry 3",
        f"{send} --retry=3",
        f"{send} -K {config}",
        f"until {send}; do sleep 1; done",
        f"while true; do {send}; done",
    ):
        assert "more than once" in claude.denied(claude.shell(command)), command
    config.write_text("silent\n")
    assert claude.denied(claude.shell(f"{send} -K {config}")) is None


@pytest.mark.parametrize("other", [f" {TEXT}", f"{TEXT}\n", TEXT.replace("\n", "\r\n")])
def test_other_blank_space_needs_a_check_of_its_own(claude, other):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    assert "no clean check of this exact text" in claude.send(other)
    assert claude.send(TEXT) is None
    claude.check(other, job=JOBS[0], about={"kind": "plan"})
    assert claude.send(other) is None


def test_a_request_file_deleted_after_the_send_still_uses_the_check(claude):
    claude.workers()
    claude.check(TEXT, about={"kind": "plan"})
    command = f"{claude.command(TEXT)}; rm -f {claude.home}/message.json"
    assert claude.denied(claude.shell(command)) is None
    (claude.home / "message.json").unlink()
    claude.ran(command)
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
    assert "no clean check" in coordinator.send(text)


def test_message_is_read_before_prompt(claude):
    claude.workers()
    assert claude.send(SHIP, prompt=WRONG) is None
    assert "no clean check" in claude.send(WRONG, prompt=SHIP)
    assert "no clean check" in claude.send(WRONG, key="prompt")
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
        f"python3 -c 'import requests; requests.post(\"{ROUTE}\", json=x)'",
        "python3 - <<'E'\nimport requests\nrequests.post(f'{b}/api/agent/sessions/{c}/message')\nE",
    ],
)
def test_a_message_that_cannot_be_read_is_refused(claude, command):
    assert "is refused" in claude.denied(claude.shell(command))


def test_a_literal_heredoc_is_read(claude):
    claude.workers()
    body = json.dumps({"message": TEXT})
    command = f"curl -s -X POST \"{ROUTE}\" --data-binary @- <<'EOF'\n{body}\nEOF"
    assert "no clean check" in claude.denied(claude.shell(command))
    claude.check(TEXT, about={"kind": "plan"})
    assert claude.denied(claude.shell(command)) is None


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
    assert "no clean check" in coordinator.denied(coordinator.shell(command))
    coordinator.check(HARD, about={"kind": "plan"})
    assert coordinator.denied(coordinator.shell(command)) is None
    run(command, port)
    assert bodies == [json.dumps({"message": HARD}, **how).encode() + b"\n"]
    assert json.loads(bodies[0])["message"] == HARD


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
    codex.ran(shlex.join(words))
    assert "used for an earlier send" in codex.denied(codex._tool("shell", {"command": words}))


@pytest.mark.parametrize(
    "redirects",
    [
        "<<'EOF' < {file}",
        "3<<'EOF' < {file}",
        "< {file} 3<<'EOF'",
        "3<<'EOF'",
        "3< {file} <<'EOF' 0<&3",
        "<<'EOF' <&-",
        "<<'EOF' <<< '{{}}'",
        "<<EOF",
    ],
)
def test_a_redirect_that_changes_the_input_is_refused(claude, redirects):
    claude.workers()
    claude.check(HARD, about={"kind": "plan"})
    (claude.home / "other.json").write_text(json.dumps({"message": WRONG}))
    command = heredoc(HARD, redirects.format(file=claude.home / "other.json"))
    assert "cannot be read" in claude.denied(claude.shell(command))


def test_an_unquoted_heredoc_with_backslashes_is_refused(claude, relay):
    port, bodies = relay
    text = r"Keep C:\new."
    claude.workers()
    claude.check(text, about={"kind": "plan"})
    command = heredoc(text, "<<EOF")
    run(command, port)
    assert json.loads(bodies[0])["message"] != text  # The shell takes one backslash out.
    assert "cannot be read" in claude.denied(claude.shell(command))
    assert claude.denied(claude.shell(heredoc(text))) is None


def test_the_heredoc_in_the_refusal_is_one_the_hook_reads(coordinator, relay):
    port, bodies = relay
    coordinator.workers()
    reason = coordinator.denied(coordinator.shell(f'curl {ROUTE} -d "$BODY"'))
    command = re.search(r"^curl .*?^EOF$", reason, re.M | re.S)[0]
    command = command.replace("<id>", WORKER).replace("<the exact text>", "Keep it.")
    coordinator.check("Keep it.", about={"kind": "plan"})
    assert coordinator.denied(coordinator.shell(command)) is None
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
    assert claude.denied(claude.shell(command)) is None


# --- The switch, faults and state --------------------------------------------------


def test_with_the_checks_off_nothing_is_held_or_noted(coordinator):
    coordinator.switch = {"KORY_SOURCE_DECISION_CHECKS": "off"}
    coordinator.workers()
    for check in (checked(), CONTRADICTS, NOT_RUN):
        coordinator.check(WRONG, check, about={"kind": "plan"})
        assert coordinator.send(WRONG) is None
    assert coordinator.send(TEXT) is None
    assert coordinator._log() == []


def test_a_kory_cli_that_sends_no_result_cannot_show_a_check(installed, tmp_path):  # noqa: F811
    old = Agent("kory", installed, tmp_path / "home")
    old.check(TEXT, about={"kind": "plan"})
    command = f"curl {ROUTE} -d '{json.dumps({'message': 'Do it'})}'"
    assert "gives its hooks no results" in old.denied(old.shell(command))
    assert old.denied(old.shell(f"curl {ROUTE} -d '{json.dumps({'message': SHIP})}'")) is None


def test_a_broken_check_refuses_a_message(claude):
    (claude.root / HOOK).parent.joinpath("text_checks.py").write_text("not python\n")
    reason = claude.denied(claude.shell(claude.command(TEXT)))
    assert "broke" in reason and "sent" in reason
    assert claude.denied(claude.shell(LIST)) is None


def test_the_state_holds_no_message_text(claude):
    claude.workers()
    claude.check(WRONG, CONTRADICTS, about={"kind": "plan"})
    claude.send(WRONG)
    claude.check(TEXT, job=JOBS[0], about={"kind": "plan"})
    claude.send(TEXT)
    state = claude.home / ".local/state/kory-source-hooks"
    kept = "".join(file.read_text() for file in state.glob("*.json"))
    assert WORKER in kept and "weekly report" not in kept


def test_the_session_start_names_the_check(claude):
    assert "send a worker a correction" in claude.start()


def test_the_command_in_the_refusal_is_one_the_hook_reads(claude):
    """An agent copies it from the refusal, so it must parse and lead to a pass."""
    reason = claude.send(TEXT)
    command = reason.split("read their tickets: `")[1].split("`.")[0]
    assert subprocess.run(["bash", "-n", "-c", command], check=False).returncode == 0
    claude.ran(command, json.dumps([{"id": WORKER, "ticket": {"id": "ENG-1"}}]))
    claude.check(TEXT, about={"kind": "plan"})
    assert claude.send(TEXT) is None
