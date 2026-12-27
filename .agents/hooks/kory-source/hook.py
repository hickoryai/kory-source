#!/usr/bin/env python3
"""The one entry point of the shared Kory Source hooks: ``hook.py <event> [client]``.

Every agent CLI runs this file from its own settings, with the event's JSON on stdin.
Nothing here refuses a tool call, holds a turn or asks anyone anything. ``guard``,
``scratch_copies`` and ``saved_rules`` leave notes: a line in the log ``notes.jsonl`` in
the state folder, and the same text for the agent. ``text_checks`` saves the prompt of a
check the agent started. Codex sends the same JSON as Claude Code, so its settings name
it where the difference matters.

One switch changes that. With ``KORY_SOURCE_DECISION_CHECKS=on`` in the environment, the
first two refuse, ``saved_rules`` holds a turn once, and ``text_checks`` holds an unchecked
plan or ticket and a plan report without its true check result. An error in ``text_checks``
then refuses the offer or filing it looked at. Any other error lets the agent go on.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
_SECONDS = 8
SWITCH = "KORY_SOURCE_DECISION_CHECKS"
# Calls that may offer or file a plan or ticket. Known here, so that a broken check still refuses.
_FILES = re.compile(
    r"create\s+epic|createEpic|/api/agent/ticket|issue(?:Batch)?Create|not checked:|file as shown"
    r"|\blinear\b.*\b(?:create|api)\b",
    re.I | re.S,
)
# A request whose URL or body only the shell or curl knows.
_SENDS = re.compile(
    r"\bcurl\b(?:(?=.*[$`]).*\s(?:-\w*[dFT]|--(?:data|json|form|upload|next))"
    r"|.*\s(?:-\w*K|--(?:config|expand)))",
    re.S,
)
_ASKS = re.compile(r'"(?:questions|options|choices)"', re.I)

# No cache files in the repository.
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))


def checks_on() -> bool:
    """Whether the switch is on. It is off by default, for everyone and everywhere."""
    return os.environ.get(SWITCH, "").strip().lower() == "on"


def _may_file(command: str) -> bool:
    """Whether ``command`` can be a filing, also with quotes or codes inside its words."""
    from urllib.parse import unquote

    plain = unquote(re.sub(r"['\"\\]", "", command))
    return any(map(_FILES.search, (command, plain))) or bool(_SENDS.search(command))


def _deny(client: str, reason: str) -> int:
    print(json.dumps({"decision": "deny", "reason": reason}))
    if client == "agy":
        return 0  # agy reads the answer, and treats any other exit code as a broken hook.
    print(f"BLOCKED: {reason}", file=sys.stderr)
    return 2


def _context(client: str, text: str, event: str = "SessionStart") -> None:
    if client == "agy":
        answer: dict = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    elif client == "kory":
        answer = {"banner": text}
    else:
        output = {"hookEventName": event, "additionalContext": text}
        answer = {"hookSpecificOutput": output}
    print(json.dumps(answer))


def _start_report(root: Path, client: str) -> str:
    """What a new session must know about this installation, or nothing."""
    import install_state as state

    parts = []
    problems = state.problems(root)
    by_hand = [problem for problem in problems if state.BY_HAND in problem]
    if by_hand:
        parts.append(
            "Kory Source cannot use its entries in these files, and its installer cannot repair "
            "them:\n"
            + "\n".join(f"- {problem}" for problem in by_hand)
            + "\nRepair only the fault each line names, keep the Kory Source entries as they are, and "
            "tell the person."
            + (
                f" Delete only the extra definition or keys of the `{state.SERVER}` server."
                if any(state.TWICE in problem for problem in by_hand)
                else ""
            )
        )
    if found := [problem for problem in problems if problem not in by_hand]:
        parts.append(
            "The shared Kory Source files in this repository are missing or old:\n"
            + "\n".join(f"- {problem}" for problem in found)
            + f"\nDo not repair them by hand. Run `{state.INSTALLER} --target <this repository>` "
            "from an up-to-date Kory Source checkout, and tell the person that these checks may "
            "not work until then."
        )
    if why := state.no_connection(root, client):
        parts.append(
            f"{why} Kory Source tools such as `put_decision` are available here only if the "
            "person's own client settings add the server."
        )
    if checks_on():
        parts.append(
            "The Kory Source decision checks are switched on here, so the rule that asked-for work "
            "needs no decision check does not apply. Before you offer `Create EPIC`, "
            "file a ticket or report a plan, follow references/plan-check.md of the create-plan "
            "skill."
        )
    return "\n\n".join(parts)


def _refuse_unchecked(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """Why an unchecked plan or ticket must not go on. An error here is a refusal too."""
    asked = payload.command
    if asked is None:
        asked = json.dumps(payload.input)
        if not _ASKS.search(asked) or not _FILES.search(asked):
            return None
    elif "patch" in payload.tool.lower() and asked.startswith("*** Begin Patch"):
        return None  # A patch tool runs no command. A shell runs what follows such a line.
    try:
        import text_checks

        return text_checks.refuse(payload, str(ROOT))
    except (Exception, SystemExit) as exc:
        # Every command is read above, because a filing can be written in many ways. A broken
        # check must not stop all of them, so here only one that looks like a filing is refused.
        if not _may_file(asked):
            return None
        why = "it took too long" if isinstance(exc, SystemExit) else repr(exc)
        return (
            f"The Kory Source check of plans and tickets broke: {why}. This text therefore counts "
            "as not checked and cannot be offered or filed. Tell the person, and do not work "
            "around it."
        )


def _call_note(payload) -> tuple[str, str] | None:  # noqa: ANN001 - payload loads later
    """What the agent should know about a tool call that is about to run, and which part says so."""
    import guard

    if note := guard.check(payload, str(ROOT)):
        return "installed_files", note
    import scratch_copies

    note = scratch_copies.check(payload, str(ROOT))
    return ("scratch_copies", note) if note else None


def run(event: str, data: dict, client: str = "") -> int:
    from payload import Payload

    payload = Payload(data)
    if event == "PreToolUse":
        # First and on its own, so that a fault in another check cannot let a filing through.
        if checks_on() and (reason := _refuse_unchecked(payload)):
            return _deny(payload.client, reason)
        if found := _call_note(payload):
            if checks_on():
                return _deny(payload.client, f"{found[1]}\nDo not work around this check.")
            import saved_rules

            saved_rules.log(payload, *found)
            if payload.client == "claude":
                _context(payload.client, found[1], event)
            else:
                print(found[1], file=sys.stderr)
        return 0
    import saved_rules

    if event == "PostToolUse":
        try:
            saved_rules.after_tool(payload, ROOT)
        finally:
            import text_checks

            if note := text_checks.after_tool(payload, str(ROOT), holds=checks_on()):
                _context(payload.client, note, event)
    elif event == "UserPromptSubmit":
        if note := saved_rules.start_turn(payload):
            _context(payload.client, note, event)
    elif event == "Stop":
        if reason := saved_rules.end_turn(payload, ROOT, hold=checks_on()):
            decision = "continue" if payload.client == "agy" else "block"
            print(json.dumps({"decision": decision, "reason": reason}))
    elif event == "SessionStart" and (report := _start_report(ROOT, client or payload.client)):
        _context(payload.client, report)
    if event in ("SessionStart", "Stop"):
        import text_checks

        # A check whose turn ended is abandoned. Reading it again saves its prompt again.
        text_checks.drop_prompts(payload.session if event == "Stop" else "")
    return 0


def main() -> int:
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, lambda *_: sys.exit(0))
        signal.alarm(_SECONDS)
    try:
        data = json.load(sys.stdin)
        return run(*sys.argv[1:2], data, *sys.argv[2:3]) if isinstance(data, dict) else 0
    except Exception as exc:  # A broken check must never stop the agent.
        print(f"kory-source hook skipped: {exc!r}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
