#!/usr/bin/env python3
"""Measure decision search answer sizes and ranks on the synthetic corpus.

Runs the fixed query set from ``tests/decision_search_corpus.py`` through the
MCP endpoint of a throwaway SQLite registry and prints, per query and tool,
the reply bytes, the text copy's bytes, an estimate of its tokens (bytes / 4)
and where the owner's decision ranks.

    uv run python scripts/measure_decision_search.py
    uv run python scripts/measure_decision_search.py --src /path/to/other/checkout/src

``--src`` imports ``mira`` from another checkout, so the same corpus measures
the code before a change. Nothing leaves the machine.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET = "measurement-secret-of-adequate-length"
TOOLS = (
    ("search_decisions", {"limit": 10}),
    ("search_decisions", {}),
    ("get_live_decisions", {"limit": 10}),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", default=str(ROOT / "src"), help="directory that holds mira")
    parser.add_argument("--fillers", type=int, default=300)
    parser.add_argument("--json", action="store_true", help="print rows as JSON")
    args = parser.parse_args()
    sys.path[:0] = [args.src, str(ROOT)]
    os.environ["REGISTRY_JWT_SECRET"] = SECRET
    os.environ.setdefault("MIRA_DASHBOARD_URL", "https://source.example.com")

    import jwt
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tests import decision_search_corpus as corpus
    from tests import registry_policy as rp

    from mira.registry import Actor, install, set_registry
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    del Actor
    rows = []
    with tempfile.TemporaryDirectory() as tmp, rp.policy():
        reg = Registry(RegistryDB(path=f"{tmp}/registry.db"))
        set_registry(reg)
        ids = corpus.seed(reg, fillers=args.fillers)
        app = FastAPI()
        install(app)
        client = TestClient(app)
        tok = jwt.encode(
            {"kind": "agent", "sub": rp.READER_SUB, "model": "m", "exp": int(time.time() + 600)},
            SECRET,
            algorithm="HS256",
        )
        for query, key in corpus.QUERIES:
            for name, extra in TOOLS:
                response = client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": {"query": query, **extra}},
                    },
                    headers={"Authorization": f"Bearer {tok}"},
                )
                result = response.json()["result"]
                payload = result.get("structuredContent") or {}
                found = [i["id"] for i in payload.get("items") or []] or [
                    g["representative"]["id"] for g in payload.get("groups") or []
                ]
                text = result["content"][0]["text"].encode()
                rank = found.index(ids[key]) + 1 if ids[key] in found else None
                rows.append(
                    {
                        "query": query,
                        "tool": name + (f" limit={extra['limit']}" if extra else " default"),
                        "results": len(found),
                        "reply_bytes": len(response.content),
                        "text_bytes": len(text),
                        "tokens": len(text) // 4,
                        "tokens_per_result": len(text) // 4 // max(1, len(found)),
                        "owner_rank": rank,
                    }
                )
        set_registry(None)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print(
        f"{'tool':<28} {'n':>3} {'reply B':>8} {'text B':>7} {'tokens':>6} {'tok/row':>7} rank  query"
    )
    for r in rows:
        rank = r["owner_rank"] if r["owner_rank"] is not None else "-"
        print(
            f"{r['tool']:<28} {r['results']:>3} {r['reply_bytes']:>8} {r['text_bytes']:>7} "
            f"{r['tokens']:>6} {r['tokens_per_result']:>7} {rank!s:>4}  {r['query'][:60]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
