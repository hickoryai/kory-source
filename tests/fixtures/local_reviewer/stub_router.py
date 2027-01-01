#!/usr/bin/env python3
"""A stand-in for ``kory router`` that speaks just enough ACP for tests.

``router serve --config <path>`` reads newline-delimited JSON-RPC on stdin.
Any other command exits 2. Each
prompt is answered with a routing notice and ``turn N: <prompt>``, where N
counts the prompts this process has seen. A prompt containing HANG is never
answered, EMPTY returns only the notice, DIE exits, and QUOTA fails with a
usage-cap error. ``--version`` prints a version line. The notice starts
with ``kory · ``, or ``STUB_ROUTER_NOTICE`` (an older router's name) to
stand in for an older router.
"""

import json
import os
import sys
import time

MODEL = os.environ.get("STUB_ROUTER_MODEL", "grok@" + "ab" * 16 + "/grok-4.7")
NOTICE = os.environ.get("STUB_ROUTER_NOTICE", "kory")
CATALOG = json.loads(os.environ.get("STUB_ROUTER_CATALOG", "[]"))
SELECTED = os.environ.get("STUB_ROUTER_SELECTED")
EARLY = os.environ.get("STUB_ROUTER_EARLY")


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def update(session_id, text, candidate=""):
    send(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "_meta": {"router_acp": {"candidate": candidate}},
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        }
    )


def routing_notice():
    update("s-1", f"{NOTICE} · auto → {MODEL}\n> why: first match\n")
    if CATALOG:
        update("s-1", "", MODEL)


def main():
    if "--version" in sys.argv:
        print("kory 0.0.0-stub")
        return 0
    if sys.argv[1:3] != ["router", "serve"]:
        sys.stderr.write(f"stub router: unexpected arguments {sys.argv[1:]}\n")
        return 2
    config = sys.argv[sys.argv.index("--config") + 1]
    log = os.environ.get("STUB_ROUTER_LOG")
    if log:
        with (
            open(log, "a", encoding="utf-8") as handle,
            open(config, encoding="utf-8") as config_file,
        ):
            started = {
                "argv": sys.argv[1:],
                "config": config_file.read(),
                "env": dict(os.environ),
            }
            handle.write(json.dumps(started) + "\n")
    turns = 0
    pinned = ""
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            if os.environ.get("STUB_ROUTER_HANG_INITIALIZE"):
                continue
            send({"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": 1}})
        elif method == "session/new":
            if EARLY:
                routing_notice()
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "sessionId": "s-1",
                        "configOptions": [{"id": "router.candidate", "options": CATALOG}],
                    },
                }
            )
        elif method == "session/set_config_option":
            pinned = params.get("value", "")
            result = {}
            if SELECTED:
                result["configOptions"] = [
                    {"id": "router.candidate", "currentValue": SELECTED, "options": CATALOG}
                ]
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
        elif method == "session/prompt":
            turns += 1
            prompt = params["prompt"][0]["text"]
            if log:
                with open(log, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"prompt": prompt, "pinned": pinned}) + "\n")
            if "HANG" in prompt:
                continue
            if "DIE" in prompt:
                return 1
            if "QUOTA" in prompt:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32000, "message": "usage cap reached"},
                    }
                )
                continue
            if turns == 1 and not EARLY:
                routing_notice()
            if "STALL" in prompt:
                update("s-1", "started")
                continue
            if "STREAM" in prompt:
                for _ in range(8):
                    update("s-1", "streaming ")
                    time.sleep(0.04)
            if EARLY:
                update(
                    "different-session", "different session text", "claude@fixture/claude-opus-8-2"
                )
            if "FIXED_REVIEW" in prompt:
                update("s-1", json.dumps({"summary": "ok", "comments": []}))
            elif "EMPTY" not in prompt:
                update("s-1", f"turn {turns}: {prompt}")
            send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
