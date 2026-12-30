#!/usr/bin/env python3
"""The one entry point of the shared Kory Source hooks: ``hook.py <event> [client]``.

Every agent CLI runs this file from its own settings, with the event's JSON on
stdin. ``guard`` always refuses a change to the installed files, and
``body_files`` a pull request text of another session. By default ``text_checks``
refuses a plan, a ticket or a message to a worker only while its check has a finding, and a plan
report without its true check result. ``area_questions`` refuses a question for a decision's
scope, whatever the switch says, because it compares nothing. An error in any of them lets
the agent go on. Codex sends the same JSON as Claude Code, so its settings name it where
the difference matters.

``scratch_copies`` and ``saved_rules`` only leave notes: a line in the log ``notes.jsonl`` in
the state folder, and the same text for the agent. With ``KORY_SOURCE_DECISION_CHECKS=off`` in the
environment, ``text_checks`` refuses nothing either. It then only saves the prompt of a check the
agent started.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import signal
import sys
import tempfile
import time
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
_WORK_TICKET = re.compile(r"\bfile_ticket\.py\b")
_SAVES = re.compile(r"put_decision|complete_text_decision_check|resolve_conflict", re.I)
# A command that may send a message to a worker. No note follows one, so its gap goes in the log.
_MESSAGE = re.compile(r"[^\s/]/message(?![\w.-])")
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


def _asks_or_files(payload) -> bool:  # noqa: ANN001 - payload loads later
    """Whether this call looks like one that offers or files a plan or ticket."""
    if payload.command is not None:
        return bool(_FILES.search(payload.command) or _WORK_TICKET.search(payload.command))
    asked = json.dumps(payload.input)
    return bool(_ASKS.search(asked) and _FILES.search(asked))


# Fixed words: an error can quote private text, and some clients show a note as a system message.
_BROKE = (
    "Kory Source hook: the check of plans and tickets broke, so nothing was refused. This plan or "
    "ticket went on without it. Go on with the work, say so in your report, and tell the person "
    "that the hook is broken."
)


_time_is_up = False


def _why_broken(exc: BaseException) -> str:
    """What broke. Only the kind of error is named: its words can hold a part of the text."""
    why = "it took too long" if isinstance(exc, SystemExit) else type(exc).__name__
    return (
        f"Kory Source hook: the check of plans, tickets and messages broke: {why}. "
        "Nothing was refused."
    )


def _broke(exc: BaseException) -> None:
    """Say on stderr why the check of plans, tickets and messages broke."""
    global _time_is_up
    _time_is_up = _time_is_up or isinstance(exc, SystemExit)
    print(_why_broken(exc), file=sys.stderr)


def _fault_scope(session: str) -> tuple[Path, str]:
    """Locate a session's faults without depending on the text check's state lock."""
    import saved_rules

    key = hashlib.sha256(session.encode("utf-8", "replace")).hexdigest()[:32]
    return saved_rules._state_folder(), f"{key}-"


def _fault_prefix(payload) -> tuple[Path, str]:  # noqa: ANN001 - payload loads later
    folder, session_key = _fault_scope(payload.session)
    key = hashlib.sha256(payload.call.encode("utf-8", "replace")).hexdigest()[:32]
    return folder, f"{session_key}{key}-"


def _reap_fallback_faults(folder: Path) -> None:
    cutoff = time.time() - 600
    for mark in folder.glob("*.fallback.broken"):
        with contextlib.suppress(OSError):
            if mark.stat().st_mtime < cutoff:
                mark.unlink()


def _remember_fault(payload) -> None:  # noqa: ANN001 - payload loads later
    folder, prefix = _fault_prefix(payload)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _reap_fallback_faults(folder)
    # Calls without client IDs can overlap. Each failure is consumed once.
    suffix = ".identified.broken" if payload.call_id else ".fallback.broken"
    fd, _ = tempfile.mkstemp(dir=folder, prefix=prefix, suffix=suffix)
    os.close(fd)


def _consume_fault(payload) -> bool:  # noqa: ANN001 - payload loads later
    folder, prefix = _fault_prefix(payload)
    _reap_fallback_faults(folder)
    for mark in folder.glob(f"{prefix}*.broken"):
        with contextlib.suppress(FileNotFoundError):
            mark.unlink()
            return True
    return False


def _drop_faults(session: str) -> None:
    if session:
        folder, prefix = _fault_scope(session)
        for mark in folder.glob(f"{prefix}*.broken"):
            with contextlib.suppress(OSError):
                mark.unlink()


def _refuse_finding(payload) -> tuple[str | None, bool]:  # noqa: ANN001 - payload loads later
    """Why a plan or ticket whose check has a finding must not go on. An error lets it go on."""
    asked = payload.command
    if asked is None:
        if not _asks_or_files(payload):
            return None, False
    elif "patch" in payload.tool.lower() and asked.startswith("*** Begin Patch"):
        return None, False  # A patch tool runs no command. A shell runs what follows such a line.
    try:
        import text_checks

        return text_checks.refuse(payload, str(ROOT)), False
    except (Exception, SystemExit) as exc:
        # A decision check only warns. When it breaks, the work goes on.
        _broke(exc)
        with contextlib.suppress(Exception):
            if _MESSAGE.search(payload.command or ""):
                import saved_rules

                saved_rules.log(payload, "text_checks", _why_broken(exc))
        return None, _asks_or_files(payload)


def _note_after(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """What the agent must know after a call. Not every client shows it the hook's stderr."""
    # With the switch off nothing checks a plan or a ticket, so nothing can be missing.
    looks, broke, note = checks_on() and _asks_or_files(payload), False, None
    if looks:
        with contextlib.suppress(Exception):
            broke = _consume_fault(payload)
    try:
        import text_checks

        note = text_checks.after_tool(payload, str(ROOT), holds=checks_on())
    except (Exception, SystemExit) as exc:
        _broke(exc)
        broke = looks
    return " ".join(filter(None, (_BROKE if broke else None, note))) or None


def _refuse_scope(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """Why a question must not ask for a decision's scope. A fault lets it go on."""
    if _time_is_up:  # The alarm rings once, so nothing would stop another slow check.
        return None
    if payload.command is None and _ASKS.search(json.dumps(payload.input)):
        try:
            import area_questions

            return area_questions.refuse(payload)
        except Exception as exc:
            print(f"Kory Source hook: the look at a question broke: {exc!r}", file=sys.stderr)
    return None


def _about_save(payload) -> tuple[str | None, str | None]:  # noqa: ANN001 - payload loads later
    """What ``area_questions`` says about a call that saves a decision. A fault says nothing."""
    if payload.command is None and _SAVES.search(f"{payload.tool} {json.dumps(payload.input)}"):
        try:
            import area_questions

            return area_questions.after_tool(payload)
        except Exception as exc:
            print(f"Kory Source hook: the look at a saved decision broke: {exc!r}", file=sys.stderr)
    return None, None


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
    reason, broke = _refuse_finding(payload) if checks_on() else (None, False)
    if reason:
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
    if reason := body_files.check(payload, str(ROOT)):
        return reason
    if reason := _refuse_scope(payload):
        return reason
    if broke:
        with contextlib.suppress(Exception):
            _remember_fault(payload)
    return None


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
        told, stored = _about_save(payload)
        try:
            saved_rules.after_tool(payload, ROOT, stored)
        finally:
            if notes := " ".join(filter(None, (told, _note_after(payload)))):
                _context(payload.client, notes, event)
    elif event == "UserPromptSubmit":
        if note := saved_rules.start_turn(payload):
            _context(payload.client, note, event)
    elif event == "Stop":
        try:
            saved_rules.end_turn(payload, ROOT)
        finally:  # A log that cannot be written must not leave calls or prompts behind.
            _drop_faults(payload.session)
            import text_checks

            # A check whose turn ended is abandoned. Reading it again saves its prompt again.
            text_checks.drop_prompts(payload.session)
            text_checks.drop_filings(payload.session)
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
