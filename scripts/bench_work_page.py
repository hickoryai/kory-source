"""Time the dashboard Work page reads on a synthetic database.

Usage::

    python scripts/bench_work_page.py [postgresql://... | mysql://...] [--tickets N]

With no URL it uses a temporary SQLite file. A server database must be empty
and disposable. The script fills it with synthetic imported tickets (every id,
name and text is generated): ``--tickets`` work items with markdown
descriptions, live decisions that name or are recorded by them, evidence, and
one epic with 60 relations (children, blockers, related tickets and
documents) and 20 comments. Then it times what the Work page asks the API for:

* ``GET /work`` (one page), ``GET /work-counts`` and a search;
* ``GET /work/{ticket}`` for the epic and for a ticket with no relations.

Each line gives the median wall time of ``--runs`` calls and the number of SQL
statements one call ran. ``--explain`` prints the query plans of the list
queries (PostgreSQL only).
"""

from __future__ import annotations

import argparse
import random
import statistics
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import Response

from mira.registry import Actor, set_registry
from mira.registry import api as registry_api
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.service import Registry

CORPUS = "cps_bench"
CTX = AccessContext(principal="bench@example.com", purpose="read", corpus_ids=frozenset({CORPUS}))
ACTOR = Actor("human", "bench@example.com")
STATUSES = ["Backlog", "Todo", "In Progress", "In Review", "Done", "Canceled"]
DELIVERY = {"Done": "shipped", "Canceled": "canceled", "In Progress": "in_progress"}
TEAMS = ["ENG", "OPS", "WEB", "API"]
PEOPLE = [f"person{i}@example.com" for i in range(30)]
REPOS = [f"example/repo{i}" for i in range(10)]
EPIC = "ENG-1"


def _markdown(rnd: random.Random, n: int) -> str:
    """A ticket description of roughly ``n`` paragraphs with a table and a diagram."""
    parts = [f"## Goal\n\nSynthetic ticket text {rnd.random():.6f}."]
    for i in range(n):
        parts.append(f"### Part {i}\n\n" + " ".join(f"word{rnd.randrange(999)}" for _ in range(80)))
        parts.append("| a | b |\n|---|---|\n| 1 | 2 |")
    parts.append("```mermaid\ngraph TD\n  A-->B\n```")
    return "\n\n".join(parts)


def seed(reg: Registry, tickets: int) -> None:
    rnd = random.Random(7)
    keys = [f"{TEAMS[i % len(TEAMS)]}-{i + 1}" for i in range(tickets)]
    keys[0] = EPIC
    with reg.db.transaction():
        for i, ticket in enumerate(keys):
            obj = reg._blank("work", ACTOR, object_id=ticket.lower())
            status = STATUSES[i % len(STATUSES)]
            obj.update(
                title=f"Synthetic ticket {i}",
                body=_markdown(rnd, 1 + i % 8),
                ticket=ticket,
                scope="org",
                source_system="linear",
                source_id=f"issue-{i:06d}",
                source_version=1,
                corpus_id=CORPUS,
                owner=PEOPLE[i % len(PEOPLE)] if i % 3 else "",
                repo=REPOS[i % len(REPOS)] if i % 2 else "",
                status_name=status,
                delivery_state=DELIVERY.get(status, "planned"),
                priority=i % 5,
                created_at=1e9 + i,
            )
            reg._write(obj, insert=True)
        decisions = []
        for i in range(tickets // 4):
            obj = reg._blank("decision", ACTOR)
            obj.update(
                title=f"Synthetic decision {i}",
                scope="org",
                corpus_id=CORPUS,
                source_system="linear",
                source_id=f"dec-src-{i}",
                ticket=keys[rnd.randrange(tickets)] if i % 2 else "",
            )
            reg._write(obj, insert=True)
            decisions.append(obj["id"])
        epic = EPIC.lower()
        others = [k.lower() for k in keys[1:]]
        for child in others[:30]:
            reg._add_rel(epic, child, "parent_of", ACTOR, corpus_id=CORPUS)
        for target in others[30:40]:
            reg._add_rel(epic, target, "blocks", ACTOR, corpus_id=CORPUS)
        for source in others[40:50]:
            reg._add_rel(source, epic, "blocks", ACTOR, corpus_id=CORPUS)
        for target in others[50:60]:
            reg._add_rel(epic, target, "relates", ACTOR, corpus_id=CORPUS)
        for dec in decisions[:40]:
            reg._add_rel(epic, dec, "records", ACTOR, corpus_id=CORPUS)
        # Every other ticket has a parent, as a real tracker's tree does.
        for i in range(100, len(others), 2):
            reg._add_rel(others[i - 50], others[i], "parent_of", ACTOR, corpus_id=CORPUS)
        for i, dec in enumerate(decisions[:20]):
            ev = reg._blank("verification_evidence", ACTOR)
            ev.update(
                title=f"Check {i}",
                scope="org",
                corpus_id=CORPUS,
                source_system="linear",
                source_id=f"ev-src-{i}",
                tested_revision="0" * 40,
                method="pytest",
                result="pass",
            )
            reg._write(ev, insert=True)
            reg._add_rel(ev["id"], dec, "verifies", ACTOR, corpus_id=CORPUS)
        for i in range(20):
            reg.db.execute(
                "INSERT INTO registry_comments (id, source_system, source_id, parent_source_id, "
                "parent_id, author, author_kind, body, source_created_at) "
                "VALUES (?, 'linear', ?, 'issue-000000', ?, ?, 'human', ?, ?)",
                (f"cmt_{i:012x}", f"c-{i}", epic, PEOPLE[i], f"Comment {i}", i),
            )


@contextmanager
def counting(db: RegistryDB, slow: list | None = None):
    seen = {"n": 0}
    original = db.execute

    def execute(sql: str, params: Any = ()) -> Any:
        seen["n"] += 1
        start = time.perf_counter()
        try:
            return original(sql, params)
        finally:
            if slow is not None:
                slow.append(((time.perf_counter() - start) * 1000, " ".join(sql.split())[:150]))

    db.execute = execute  # type: ignore[method-assign]
    try:
        yield seen
    finally:
        db.execute = original  # type: ignore[method-assign]


def timed(
    db: RegistryDB, runs: int, fn: Callable[[], Any], slow: list | None = None
) -> tuple[float, int]:
    fn()  # warm caches, as a second visit would
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    with counting(db, slow) as seen:
        fn()
    return statistics.median(times) * 1000, seen["n"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("url", nargs="?", default="")
    parser.add_argument("--tickets", type=int, default=20000)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--slowest", type=int, default=0, help="print each call's N slowest SQL")
    parser.add_argument(
        "--rtt-ms",
        type=float,
        default=1.0,
        help="network round trip to a managed database, for the estimate column",
    )
    parser.add_argument("--reuse", action="store_true", help="skip seeding (already filled)")
    args = parser.parse_args()

    tmp = tempfile.TemporaryDirectory()
    db = RegistryDB(url=args.url) if args.url else RegistryDB(path=str(Path(tmp.name) / "r.db"))
    reg = Registry(db, judge=None)
    set_registry(reg)
    registry_api._access = lambda request: CTX  # type: ignore[assignment]
    request: Any = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(username="bench")))
    if not args.reuse:
        start = time.perf_counter()
        seed(reg, args.tickets)
        print(f"seeded {args.tickets} tickets in {time.perf_counter() - start:.1f}s")

    def page(**kw: Any) -> Any:
        query: dict[str, Any] = {
            "q": "",
            "view": "all",
            "team": None,
            "status": None,
            "priority": None,
            "owner": None,
            "has_decisions": None,
            "repo": None,
            "limit": 50,
            "offset": 0,
        }
        query.update(kw)
        return registry_api.works(request, Response(), **query)

    def counts(**kw: Any) -> Any:
        query: dict[str, Any] = {
            "q": "",
            "view": "all",
            "team": None,
            "priority": None,
            "owner": None,
            "has_decisions": None,
            "repo": None,
        }
        query.update(kw)
        return registry_api.work_counts(request, **query)

    lonely = f"{TEAMS[(args.tickets - 1) % len(TEAMS)]}-{args.tickets}".lower()
    cases = {
        "GET /work (first page)": lambda: page(),
        "GET /work-counts": lambda: counts(),
        "GET /work?q=word42": lambda: page(q="word42"),
        "GET /work-counts?q=word42": lambda: counts(q="word42"),
        "GET /work/eng-1 (60 relations)": lambda: registry_api.work_view(EPIC.lower(), request),
        f"GET /work/{lonely} (no relations)": lambda: registry_api.work_view(lonely, request),
    }
    print(f"backend: {'postgres' if db.postgres else 'mysql' if db.mysql else 'sqlite'}")
    rtt = args.rtt_ms
    print(f"{'call':42} {'median ms':>10} {'queries':>8} {f'+{rtt:g}ms RTT':>12}")
    for name, fn in cases.items():
        slow: list = []
        ms, n = timed(db, args.runs, fn, slow)
        print(f"{name:42} {ms:10.1f} {n:8d} {ms + n * rtt:12.1f}")
        for q_ms, sql in sorted(slow, reverse=True)[: args.slowest]:
            print(f"    {q_ms:8.1f} ms  {sql}")
    if args.explain and db.postgres:
        where, params = reg._work_where(access=CTX)
        for label, sql in (
            ("count", f"SELECT COUNT(*) FROM registry_work WHERE {where}"),
            (
                "filter choices",
                f"SELECT DISTINCT ticket, owner, repo FROM registry_work WHERE {where}",
            ),
        ):
            print(f"\nEXPLAIN ANALYZE {label}:")
            for (line,) in db.execute(f"EXPLAIN ANALYZE {sql}", params):
                print("  " + line)
    db.close()
    tmp.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
