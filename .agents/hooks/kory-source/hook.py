#!/usr/bin/env python3
"""The one entry point of the shared Kory Source hooks: ``hook.py <event> [client]``.

Every agent CLI runs this file from its own settings, with the event's JSON on
stdin. ``guard``, ``scratch_copies`` and ``body_files`` check a tool call before it runs.
``saved_rules`` checks a turn before it ends. ``text_checks`` refuses a plan or ticket
only while its check has a finding, and a plan report without its true check result.
``area_questions`` refuses a question for a decision's scope.
An error in any of them lets the agent go on. Codex sends the same JSON as Claude Code, so
its settings name it where the difference matters.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
_SECONDS = 8
# Questions that may offer or file a plan or ticket.
_FILES = re.compile(
    r"create\s+epic|createEpic|/api/agent/ticket|issue(?:Batch)?Create|not checked:|file as shown"
    r"|\blinear\b.*\b(?:create|api)\b",
    re.I | re.S,
)
_SAVES = re.compile(r"put_decision|complete_text_decision_check|resolve_conflict", re.I)
_ASKS = re.compile(r'"(?:questions|options|choices)"', re.I)

# No cache files in the repository.
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))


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
    return "\n\n".join(parts)


def _asks_or_files(payload) -> bool:  # noqa: ANN001 - payload loads later
    """Whether this call looks like one that offers or files a plan or ticket."""
    if payload.command is not None:
        return bool(_FILES.search(payload.command))
    asked = json.dumps(payload.input)
    return bool(_ASKS.search(asked) and _FILES.search(asked))


# Fixed words: an error can quote private text, and some clients show a note as a system message.
_BROKE = (
    "Kory Source hook: the check of plans and tickets broke, so nothing was refused. This plan or "
    "ticket went on without it. Go on with the work, say so in your report, and tell the person "
    "that the hook is broken."
)


def _broke(exc: BaseException) -> None:
    """Say on stderr why the check of plans and tickets broke."""
    why = "it took too long" if isinstance(exc, SystemExit) else repr(exc)
    print(
        f"Kory Source hook: the check of plans and tickets broke: {why}. Nothing was refused.",
        file=sys.stderr,
    )


def _broken_mark(payload) -> Path:  # noqa: ANN001 - payload loads later
    """A file that says that the check before this call broke. It needs no lock, which may hang."""
    import saved_rules

    key = hashlib.sha256(f"{payload.session}\n{payload.call}".encode("utf-8", "replace"))
    return saved_rules._state_folder() / f"{key.hexdigest()[:32]}.broken"


def _refuse_text(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """Why a question or filing must not go on. An error lets it go on."""
    asked = payload.command
    if asked is None:
        if not _ASKS.search(json.dumps(payload.input)):
            return None
    elif "patch" in payload.tool.lower() and asked.startswith("*** Begin Patch"):
        return None  # A patch tool runs no command. A shell runs what follows such a line.
    try:
        import text_checks

        files = asked is not None or _asks_or_files(payload)
        if files and (reason := text_checks.refuse(payload, str(ROOT))):
            return reason
        import area_questions

        return area_questions.refuse(payload)
    except (Exception, SystemExit) as exc:
        # A decision check only warns. When it breaks, the work goes on.
        _broke(exc)
        with contextlib.suppress(Exception):
            if _asks_or_files(payload):
                mark = _broken_mark(payload)
                mark.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                mark.touch()
        return None


def _note_after(payload) -> str | None:  # noqa: ANN001 - payload loads later
    """What the agent must know after a call. Not every client shows it the hook's stderr."""
    looks, broke, note = _asks_or_files(payload), False, None
    if looks:
        with contextlib.suppress(Exception):
            _broken_mark(payload).unlink()
            broke = True
    try:
        import text_checks

        note = text_checks.after_tool(payload, str(ROOT))
    except (Exception, SystemExit) as exc:
        _broke(exc)
        broke = looks
    return " ".join(filter(None, (_BROKE if broke else None, note))) or None


def _about_save(payload) -> tuple[str | None, str | None, bool]:  # noqa: ANN001 - payload loads later
    """What ``area_questions`` says about a call that saves a decision. A fault says nothing."""
    if payload.command is None and _SAVES.search(f"{payload.tool} {json.dumps(payload.input)}"):
        try:
            import area_questions

            return area_questions.after_tool(payload)
        except Exception as exc:
            print(f"Kory Source hook: the look at a saved decision broke: {exc!r}", file=sys.stderr)
    return None, None, False


def run(event: str, data: dict, client: str = "") -> int:
    from payload import Payload

    payload = Payload(data)
    if event == "PreToolUse":
        # First and on its own, so that a fault in another check cannot hide a finding.
        if reason := _refuse_text(payload):
            return _deny(payload.client, reason)
        import guard

        reason = guard.check(payload, str(ROOT))
        if not reason:
            import scratch_copies

            reason = scratch_copies.check(payload, str(ROOT))
        if not reason:
            import body_files

            reason = body_files.check(payload, str(ROOT))
        if not reason:
            return 0
        with contextlib.suppress(Exception):
            _broken_mark(payload).unlink()  # No note follows a call that does not run.
        return _deny(payload.client, reason)
    import saved_rules

    if event == "PostToolUse":
        told, stored, held = _about_save(payload)
        try:
            saved_rules.after_tool(payload, ROOT, stored, held)
        finally:
            if notes := " ".join(filter(None, (told, _note_after(payload)))):
                _context(payload.client, notes, event)
    elif event == "UserPromptSubmit":
        saved_rules.start_turn(payload)
    elif event == "Stop":
        if reason := saved_rules.end_turn(payload, ROOT):
            decision = "continue" if payload.client == "agy" else "block"
            print(json.dumps({"decision": decision, "reason": reason}))
    elif event == "SessionStart" and (report := _start_report(ROOT, client or payload.client)):
        _context(payload.client, report)
    if event in ("SessionStart", "Stop"):
        import text_checks  # Last, so that a fault in it cannot stop the checks above.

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
