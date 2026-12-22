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

``--jev`` runs the paired benchmark instead: the same labelled searches and
decision proposals with Jev off and with Jev on.

    uv run python scripts/measure_decision_search.py --jev replay
    JEV_API_KEY=... uv run python scripts/measure_decision_search.py --jev live

``replay`` reads the saved answers in ``tests/fixtures/jev_answers.json`` and
makes no network call. With no saved answers it prints the Jev-off arm and the
pool numbers only. ``live`` asks Jev for every answer the file does not have
and saves them. It sends only the synthetic corpus and never writes the key.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SECRET = "measurement-secret-of-adequate-length"
TOOLS = (
    ("search_decisions", {"limit": 10}),
    ("search_decisions", {}),
    ("get_live_decisions", {"limit": 10}),
)
ANSWERS = ROOT / "tests" / "fixtures" / "jev_answers.json"
KEY_ENV = "JEV_API_KEY"
# Live answers get longer than production allows, so a slow answer is saved
# with its time. Replay then applies the production limit to that time.
LIVE_SECONDS = 10.0
SEARCH_ROWS = 50


# ── Jev transports ───────────────────────────────────────────────────────────


def request_digest(state: str, instruction: str, texts: list[str]) -> str:
    """Identifies one Jev request by everything it sends except the key."""
    return hashlib.sha256(json.dumps([state, instruction, texts]).encode()).hexdigest()


class Transport:
    """Stands in for ``jev.request_scores`` while the Jev-on arm runs."""

    def __init__(self, answers: dict[str, dict], *, ignore_limits: bool = False) -> None:
        self.answers = answers
        self.ignore_limits = ignore_limits
        self.missing: dict[str, tuple[str, str, list[str]]] = {}
        # The last request's texts, outcome and seconds, until ``take`` reads them.
        self.last: tuple[list[str], str, float | None] | None = None

    def __call__(
        self, token: str, state: str, instruction: str, texts: list[str], timeout: float
    ) -> list[float]:
        # Raised errors are ones ``jev`` already treats as "Jev is unavailable".
        digest = request_digest(state, instruction, texts)
        answer = self.answers.get(digest)
        if answer is None:
            self.missing[digest] = (state, instruction, list(texts))
            self.last = list(texts), "missing", None
            raise LookupError("no saved Jev answer")
        late = answer["seconds"] > timeout and not self.ignore_limits
        if late or "scores" not in answer:
            self.last = list(texts), "timeout", answer["seconds"]
            raise TimeoutError("the saved Jev answer took longer than the limit")
        self.last = list(texts), "ok", answer["seconds"]
        return list(answer["scores"])

    def take(self) -> tuple[list[str], str, float | None]:
        """The request just made, or an empty one if Jev was not asked."""
        last, self.last = self.last, None
        return last or ([], "not asked", None)


@contextlib.contextmanager
def jev_arm(jev: Any, transport: Callable | None) -> Iterator[None]:
    """Turn Jev on through ``transport``, or off when it is None.

    The key is a constant held in memory: no key file is read or written.
    """
    saved = jev.key, jev.request_scores
    jev.key = lambda: "benchmark" if transport else ""
    if transport:
        jev.request_scores = transport
    try:
        yield
    finally:
        jev.key, jev.request_scores = saved


def load_answers(path: Path) -> dict[str, dict]:
    return json.loads(path.read_text())["answers"] if path.exists() else {}


def fetch_answers(
    ask: Callable,
    token: str,
    missing: dict[str, tuple[str, str, list[str]]],
    answers: dict[str, dict],
) -> None:
    """Ask Jev each missing request once, into ``answers``. Any error but a timeout stops."""
    import httpx

    for digest, (state, instruction, texts) in missing.items():
        started = time.monotonic()
        try:
            answer: dict[str, Any] = {"scores": ask(token, state, instruction, texts, LIVE_SECONDS)}
        except httpx.TimeoutException:
            answer = {"error": "timeout"}
        answer["seconds"] = round(time.monotonic() - started, 3)
        answers[digest] = answer


# ── the paired run ───────────────────────────────────────────────────────────


class Bench:
    """One seeded throwaway registry behind its MCP endpoint."""

    def __init__(self, path: str, *, fillers: int) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from tests import decision_search_corpus as corpus
        from tests import registry_policy as rp

        from mira.registry import install, jev, set_registry, wording
        from mira.registry.db import RegistryDB
        from mira.registry.service import Registry

        self.jev, self.corpus = jev, corpus
        self.access = rp.reader()
        self.reader_sub = rp.READER_SUB
        self.reg = Registry(RegistryDB(path=path))
        set_registry(self.reg)
        app = FastAPI()
        install(app)
        self.client = TestClient(app)
        self.ids = corpus.seed_benchmark(self.reg, fillers=fillers)
        self.proposals = [
            (corpus.write_proposal(self.reg, title, summary), gold)
            for title, summary, gold in corpus.CONFLICT_PROPOSALS
        ]
        # What Jev would read of each decision, to find a decision in a request.
        rows = wording.public_records(self.reg.db, [self.reg.get(i) for i in self.ids.values()])
        self.texts = {row["id"]: jev.excerpt(row) for row in rows}
        self.blank = {text for text in self.texts.values() if wording.PLACEHOLDER_SUMMARY in text}

    def call(self, name: str, arguments: dict) -> dict:
        import jwt

        token = jwt.encode(
            {"kind": "agent", "sub": self.reader_sub, "model": "m", "exp": int(time.time() + 600)},
            os.environ["REGISTRY_JWT_SECRET"],
            algorithm="HS256",
        )
        response = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        result = response.json()["result"]
        if result.get("isError"):
            raise RuntimeError(result["content"][0]["text"])
        return result

    def search(self, query: str) -> list[str]:
        result = self.call("search_decisions", {"query": query, "limit": SEARCH_ROWS})
        return [row["id"] for row in result["structuredContent"]["items"]]

    def run(self, transport: Transport | None) -> dict[str, list[dict]]:
        """Every search and proposal once, with Jev on through ``transport`` or off."""
        out: dict[str, list[dict]] = {"search": [], "conflict": []}
        with jev_arm(self.jev, transport):
            for name, queries in self.corpus.SEARCH_CLASSES.items():
                for query, key in queries:
                    found = self.search(query)
                    self._add(out["search"], transport, name, query, self.ids[key], found)
            for proposal, key in self.proposals:
                found = [r["id"] for r in self.reg.conflict_candidates(proposal, self.access)[0]]
                gold = self.ids[key] if key else None
                name = "contradicts" if key else "compatible"
                self._add(out["conflict"], transport, name, proposal["title"], gold, found)
        return out

    def _add(
        self,
        rows: list[dict],
        transport: Transport | None,
        name: str,
        text: str,
        gold: str | None,
        found: list[str],
    ) -> None:
        pool, outcome, seconds = transport.take() if transport else ([], "off", None)
        rows.append(
            {
                "class": name,
                "input": text,
                "gold": gold,
                "found": found,
                "outcome": outcome,
                "seconds": seconds,
                "pool": len(pool),
                "pool_blank": sum(t in self.blank for t in pool),
                "pool_has_gold": gold is not None and self.texts[gold] in pool,
            }
        )


# ── measures ─────────────────────────────────────────────────────────────────


def _rank(row: dict) -> int | None:
    return row["found"].index(row["gold"]) + 1 if row["gold"] in row["found"] else None


def _share(part: float, whole: float) -> float | None:
    return round(part / whole, 4) if whole else None


def search_measures(rows: list[dict]) -> dict:
    ranks = [_rank(r) for r in rows]
    found = [r for r in ranks if r]
    return {
        "queries": len(rows),
        "recall_at_5": _share(sum(r <= 5 for r in found), len(rows)),
        "recall_at_10": _share(sum(r <= 10 for r in found), len(rows)),
        "not_found": len(rows) - len(found),
        "median_rank_when_found": statistics.median(found) if found else None,
    }


def displacement(off: list[dict], on: list[dict]) -> dict:
    """What interleaving Jev's picks does to the word matches of the same query."""
    pushed = [
        len(set(a["found"][:10]) - set(b["found"][:10])) for a, b in zip(off, on, strict=True)
    ]
    return {
        "top_result_changed": sum(
            bool(a["found"]) and a["found"][:1] != b["found"][:1]
            for a, b in zip(off, on, strict=True)
        ),
        "queries_with_a_word_match_pushed_out_of_top_10": sum(n > 0 for n in pushed),
        "word_matches_pushed_out_of_top_10": sum(pushed),
    }


def pool_measures(off: list[dict], rows: list[dict]) -> dict:
    """How often the labelled decision is among the records Jev reads.

    A conflict pool leaves out decisions the word match already found, so
    ``missed`` counts the ones only Jev could add.
    """
    missed = [b for a, b in zip(off, rows, strict=True) if b["gold"] and _rank(a) is None]
    asked = [r for r in rows if r["pool"]]
    labelled = [r for r in asked if r["gold"]]
    records = sum(r["pool"] for r in asked)
    return {
        "inputs": len(rows),
        "jev_asked": len(asked),
        "gold_in_pool": sum(r["pool_has_gold"] for r in labelled),
        "gold_in_pool_share_of_asked": _share(
            sum(r["pool_has_gold"] for r in labelled), len(labelled)
        ),
        "gold_in_pool_share_of_all": _share(
            sum(r["pool_has_gold"] for r in labelled), sum(bool(r["gold"]) for r in rows)
        ),
        "missed_by_words": len(missed),
        "missed_by_words_in_pool": sum(r["pool_has_gold"] for r in missed),
        "pool_records": records,
        "blank_share": _share(sum(r["pool_blank"] for r in asked), records),
    }


def conflict_measures(off: list[dict], on: list[dict] | None) -> dict:
    """Recall of the contradicted decision, and judge turns that end compatible.

    A judged candidate that is not the labelled contradiction counts as ending
    compatible. The label stands in for the judge, so no model turn is spent.
    """

    def turns(rows: list[dict]) -> dict:
        judged = sum(len(r["found"]) for r in rows)
        hits = sum(_rank(r) is not None for r in rows)
        return {
            "recall": _share(hits, sum(bool(r["gold"]) for r in rows)),
            "contradictions_found": hits,
            "judge_turns": judged,
            "turns_ending_compatible": judged - hits,
            "compatible_rate": _share(judged - hits, judged),
        }

    out: dict[str, Any] = {"off": turns(off)}
    if on is not None:
        out["on"] = turns(on)
        extra = [
            {**b, "found": [i for i in b["found"] if i not in a["found"]]}
            for a, b in zip(off, on, strict=True)
        ]
        out["jev_only"] = turns(extra)
    return out


def _percentile(values: list[float], share: float) -> float | None:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)] if ordered else None


def jev_health(rows: list[dict]) -> dict:
    asked = [r["outcome"] for r in rows if r["pool"]]
    seconds = [r["seconds"] for r in rows if r["seconds"] is not None]
    return {
        "calls": len(asked),
        "timeouts": asked.count("timeout"),
        "timeout_share": _share(asked.count("timeout"), len(asked)),
        "p50_seconds": _percentile(seconds, 0.5),
        "p95_seconds": _percentile(seconds, 0.95),
    }


def paired_report(bench: Bench, answers: dict[str, dict], *, ignore_limits: bool = False) -> dict:
    """Run both arms and return every measure. ``on`` is None while answers are missing."""
    off = bench.run(None)
    transport = Transport(answers, ignore_limits=ignore_limits)
    on = bench.run(transport)
    complete = not transport.missing
    report: dict[str, Any] = {
        "missing_answers": len(transport.missing),
        "production_limits_applied": not ignore_limits,
        "search": {},
        "conflict": conflict_measures(off["conflict"], on["conflict"] if complete else None),
        "conflict_pool": pool_measures(off["conflict"], on["conflict"]),
    }
    for name in bench.corpus.SEARCH_CLASSES:
        a = [r for r in off["search"] if r["class"] == name]
        b = [r for r in on["search"] if r["class"] == name]
        report["search"][name] = {
            "off": search_measures(a),
            "on": search_measures(b) if complete else None,
            "displacement": displacement(a, b) if complete else None,
            "pool": pool_measures(a, b),
        }
    if complete:
        report["jev"] = {k: jev_health(on[k]) for k in ("search", "conflict")}
    report["rows"] = {"off": off, "on": on if complete else None}
    return report


def paired(args: argparse.Namespace) -> int:
    """The ``--jev`` modes."""
    from tests import registry_policy as rp

    from mira.registry import set_registry

    token = os.environ.get(KEY_ENV, "").strip()
    if args.jev == "live" and not token:
        print(f"--jev live needs a key in {KEY_ENV}", file=sys.stderr)
        return 2
    answers = load_answers(args.answers)
    with tempfile.TemporaryDirectory() as tmp, rp.policy():
        try:
            bench = Bench(f"{tmp}/registry.db", fillers=args.fillers)
            if args.jev == "live":
                ask = bench.jev.request_scores
                transport = Transport(answers)
                bench.run(transport)
                try:
                    fetch_answers(ask, token, transport.missing, answers)
                finally:
                    # Keep the answers already paid for when a later one fails.
                    if answers:
                        saved = {"model": "jev-latest", "answers": answers}
                        args.answers.write_text(json.dumps(saved, indent=1) + "\n")
            report = paired_report(bench, answers, ignore_limits=args.ignore_limits)
        finally:
            set_registry(None)
    if not args.json:
        report.pop("rows")
        if report["missing_answers"]:
            print(
                f"{report['missing_answers']} Jev answers are not saved, so the Jev-on arm "
                "is left out. Run --jev live with a key to record them.",
                file=sys.stderr,
            )
    print(json.dumps(report, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", default=str(ROOT / "src"), help="directory that holds mira")
    parser.add_argument("--fillers", type=int, default=300)
    parser.add_argument("--json", action="store_true", help="print rows as JSON")
    parser.add_argument("--jev", choices=("replay", "live"), help="run the paired benchmark")
    parser.add_argument("--answers", type=Path, default=ANSWERS, help="saved Jev answers")
    parser.add_argument(
        "--ignore-limits",
        action="store_true",
        help="use saved answers that production would have cut off as too slow",
    )
    args = parser.parse_args()
    sys.path[:0] = [args.src, str(ROOT)]
    os.environ["REGISTRY_JWT_SECRET"] = SECRET
    os.environ.setdefault("MIRA_DASHBOARD_URL", "https://source.example.com")
    if args.jev:
        return paired(args)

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
