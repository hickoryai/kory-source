#!/usr/bin/env python3
"""The one entry point of the shared Kory Source hooks: ``hook.py <event> [client]``.

Every agent CLI runs this file from its own settings, with the event's JSON on
stdin. ``guard`` always refuses a change to the installed files, and
``body_files`` a pull request text of another session. By default ``text_checks``
refuses a plan, a ticket or a message to a worker only while its check has a finding, asks once
for the check of a message that has none, and refuses a plan report without its true check
result. An error in any of them lets the agent go on. Codex sends the same JSON as Claude Code,
so its settings name it where the difference matters.

``scratch_copies`` and ``saved_rules`` only leave notes: a line in the log ``notes.jsonl`` in
the state folder, and the same text for the agent. With ``KORY_SOURCE_DECISION_CHECKS=off`` in the
environment, ``text_checks`` refuses nothing either. It then only saves the prompt of a check the
agent started.
"""

from __future__ import annotations

import contextlib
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
# Questions that may offer or file a plan or ticket.
_FILES = re.compile(
    r"create\s+epic|createEpic|/api/agent/ticket|issue(?:Batch)?Create|not checked(?:[ \t]+ticket)?:"
    r"|file as shown|\blinear\b.*\b(?:create|api)\b",
    re.I | re.S,
)
_ASKS = re.compile(r'"(?:questions|options|choices)"', re.I)

# No cache files in the repository.
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))


def checks_on() -> bool:
    """Whether the decision checks hold work. Only the value ``off`` turns them off."""
    return os.environ.get(SWITCH, "").strip().lower() != "off"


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
            "file a ticket, report a plan or send a worker a correction, follow "
            "references/plan-check.md of the create-plan skill."
        )
    return "\n\n".join(parts)


def _refuse_finding(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """Why a plan or ticket whose check has a finding must not go on. An error lets it go on."""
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
        # A decision check only warns. When it breaks, the work goes on. Only the kind of error
        # is named: its words can hold a part of the text.
        why = "it took too long" if isinstance(exc, SystemExit) else type(exc).__name__
        note = (
            f"Kory Source hook: the check of plans, tickets and messages broke: {why}. "
            "Nothing was refused."
        )
        print(note, file=sys.stderr)
        with contextlib.suppress(Exception):
            import saved_rules

            saved_rules.log(payload, "text_checks", note)
        return None


def _names_check(payload) -> bool:  # noqa: ANN001 - payload loads later
    """Whether a call is to the check of a text. Only the names are read, not the whole input."""
    from payload import WRAPPERS

    names = [payload.tool]
    if payload.tool in WRAPPERS:
        fields = ("toolname", "tool_name", "name")
        names += [value for key, value in payload.input.items() if key.lower() in fields]
    return any(isinstance(n, str) and "check_text_decisions" in n.lower() for n in names)


def _refuse_call(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """Why this tool call must not run, or None."""
    # First and on its own, so that a fault in another check cannot hide a finding.
    if checks_on() and (reason := _refuse_finding(payload)):
        return reason
    if _names_check(payload):
        with contextlib.suppress(Exception):
            import text_checks

            text_checks.before_tool(payload)
    import guard

    # Not behind the switch: it protects the hooks themselves.
    if reason := guard.check(payload, str(ROOT)):
        return reason
    import body_files

    # Not behind the switch either: it is no decision check.
    return body_files.check(payload, str(ROOT))


def run(event: str, data: dict, client: str = "") -> int:
    from payload import Payload

    payload = Payload(data)
    if event == "PreToolUse":
        reason = None
        try:
            reason = _refuse_call(payload)
        finally:  # A call also goes on when a check breaks.
            if used := sys.modules.get("text_checks"):
                with contextlib.suppress(Exception):
                    used.settle(payload, refused=bool(reason))
        if reason:
            return _deny(payload.client, reason)
        import scratch_copies

        if note := scratch_copies.check(payload, str(ROOT)):
            import saved_rules

            saved_rules.log(payload, "scratch_copies", note)
            if payload.client == "claude":
                _context(payload.client, note, event)
            else:
                print(note, file=sys.stderr)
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
        try:
            saved_rules.end_turn(payload, ROOT)
        finally:  # A log that cannot be written must not leave the prompts behind.
            import text_checks

            # A check whose turn ended is abandoned. Reading it again saves its prompt again.
            text_checks.drop_prompts(payload.session)
    elif event == "SessionStart" and (report := _start_report(ROOT, client or payload.client)):
        _context(payload.client, report)
    if event == "SessionStart":
        import text_checks

        text_checks.drop_prompts("")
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
