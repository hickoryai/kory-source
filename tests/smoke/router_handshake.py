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
            reader = selectors.DefaultSelector()
            reader.register(process.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if not reader.select(timeout=max(0.0, deadline - time.monotonic())):
                    break
                line = process.stdout.readline()
                if not line:
                    print("router exited before answering initialize", file=sys.stderr)
                    return 1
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
