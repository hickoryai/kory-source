#!/usr/bin/env python3
"""Check that ``kory router serve`` answers an ACP ``initialize`` request.

    python router_handshake.py <router.yaml> [<kory binary>]

Starts the router in a new empty directory with the given configuration,
sends one ``initialize`` request, and waits up to 60 seconds for the reply
with the same id. Exits 0 on a result and 1 otherwise. No account is needed
and no model is called.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import tempfile
import time

TIMEOUT_SECONDS = 60.0


def main() -> int:
    config = sys.argv[1]
    binary = sys.argv[2] if len(sys.argv) > 2 else "kory"
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
        },
    }
    with tempfile.TemporaryDirectory() as workdir:
        process = subprocess.Popen(  # noqa: S603
            [binary, "router", "serve", "--config", config],
            cwd=workdir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write((json.dumps(request) + "\n").encode())
            process.stdin.flush()
            # Read the raw descriptor, not the buffered pipe: a buffered
            # readline can pull the reply into user space where select no
            # longer sees it. Every complete line is parsed before waiting.
            raw_out = process.stdout.fileno()
            os.set_blocking(raw_out, False)
            pending = b""
            deadline = time.monotonic() + TIMEOUT_SECONDS
            with selectors.DefaultSelector() as reader:
                reader.register(raw_out, selectors.EVENT_READ)
                while time.monotonic() < deadline:
                    newline = pending.find(b"\n")
                    if newline < 0:
                        if not reader.select(timeout=max(0.0, deadline - time.monotonic())):
                            break
                        try:
                            chunk = os.read(raw_out, 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            print("router exited before answering initialize", file=sys.stderr)
                            return 1
                        pending += chunk
                        continue
                    line, pending = pending[:newline], pending[newline + 1 :]
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and message.get("id") == 1:
                        if "result" in message:
                            print("router answered initialize")
                            return 0
                        print(f"router refused initialize: {message}", file=sys.stderr)
                        return 1
            print("router did not answer initialize in time", file=sys.stderr)
            return 1
        finally:
            process.kill()
            process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
