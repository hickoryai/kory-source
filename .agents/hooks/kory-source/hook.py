#!/usr/bin/env python3
"""The one entry point of the shared Kory Source hooks: ``hook.py <event> [client]``.

Every agent CLI runs this file from its own settings, with the event's JSON on stdin.
Nothing here refuses a tool call, holds a turn or asks anyone anything. ``guard``,
``scratch_copies`` and ``saved_rules`` leave notes: a line in the log ``notes.jsonl`` in
the state folder, and the same text for the agent. ``text_checks`` saves the prompt of a
check the agent started. Codex sends the same JSON as Claude Code, so its settings name
it where the difference matters.
"""

from __future__ import annotations

import json
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
_SECONDS = 8
# No cache files in the repository.
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))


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
        if found := _call_note(payload):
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

            if note := text_checks.after_tool(payload):
                _context(payload.client, note, event)
    elif event == "UserPromptSubmit":
        if note := saved_rules.start_turn(payload):
            _context(payload.client, note, event)
    elif event == "Stop":
        saved_rules.end_turn(payload, ROOT)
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
