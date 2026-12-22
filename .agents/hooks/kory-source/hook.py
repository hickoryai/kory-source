#!/usr/bin/env python3
"""The one entry point of the shared Kory Source hooks: ``hook.py <event>``.

Every agent CLI runs this file from its own settings, with the event's JSON on
stdin. ``guard`` checks a tool call before it runs. ``saved_rules`` checks a turn
before it ends. Any error lets the agent go on.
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


def _deny(client: str, reason: str) -> int:
    print(json.dumps({"decision": "deny", "reason": reason}))
    if client == "agy":
        return 0  # agy reads the answer, and treats any other exit code as a broken hook.
    print(f"BLOCKED: {reason}", file=sys.stderr)
    return 2


def _context(client: str, text: str) -> None:
    if client == "agy":
        answer: dict = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    elif client == "kory":
        answer = {"banner": text}
    else:
        output = {"hookEventName": "SessionStart", "additionalContext": text}
        answer = {"hookSpecificOutput": output}
    print(json.dumps(answer))


def run(event: str, data: dict) -> int:
    import guard
    import install_state
    import saved_rules
    from payload import Payload

    payload = Payload(data)
    if event == "PreToolUse":
        reason = guard.check(payload, str(ROOT))
        return _deny(payload.client, reason) if reason else 0
    if event == "PostToolUse":
        saved_rules.after_tool(payload, ROOT)
    elif event == "UserPromptSubmit":
        saved_rules.start_turn(payload)
    elif event == "Stop":
        if reason := saved_rules.end_turn(payload, ROOT):
            decision = "continue" if payload.client == "agy" else "block"
            print(json.dumps({"decision": decision, "reason": reason}))
    elif event == "SessionStart" and (found := install_state.problems(ROOT)):
        _context(
            payload.client,
            "The shared Kory Source files in this repository are missing or old:\n"
            + "\n".join(f"- {problem}" for problem in found)
            + "\nDo not repair them by hand. Run `"
            + install_state.INSTALLER
            + " --target <this repository>` from an up-to-date Kory Source checkout, and tell the "
            "person that these checks may not work until then.",
        )
    return 0


def main() -> int:
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, lambda *_: sys.exit(0))
        signal.alarm(_SECONDS)
    try:
        data = json.load(sys.stdin)
        return run(sys.argv[1], data) if isinstance(data, dict) else 0
    except Exception as exc:  # A broken check must never stop the agent.
        print(f"kory-source hook skipped: {exc!r}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
