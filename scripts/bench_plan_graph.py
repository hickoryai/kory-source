"""Time ``GET /api/registry/plan/graph`` on a synthetic database.

Usage::

    python -m scripts.bench_plan_graph [postgresql://...] [--tickets N] [--explain]

With no URL it uses a temporary SQLite file. A server database must be empty and
disposable. It fills the database as ``bench_work_page`` does (every id, name
and text is generated), then adds what the graph reads: a map with placed
tickets, a roadmap with linked tickets, pull requests and decisions on tickets.
``--explain`` prints the plan of each of the read's own statements (PostgreSQL).
"""

from __future__ import annotations

import argparse
import random
import tempfile
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from scripts.bench_work_page import ACTOR, CORPUS, CTX, counting, seed, timed

from mira.registry import plan_api, plan_read, process_map, roadmap_import, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.wording import NOBODY

NOW = 1.9e9
JOBS, ITEMS, PULLS = 250, 200, 5000


def _map() -> dict:
    return {
        "map": {"key": "bench", "name": "Bench", "kind": "business", "system": "BenchOS"},
        "variants": [],
        "roles": [{"name": "Role", "group": "Group", "people": 1}],
        "groups": [{"name": "Core", "note": "", "processes": [f"Process {p}" for p in range(10)]}],
        "jobs": [
            {
                "id": f"j{i}",
                "process": f"Process {i % 10}",
                "activity": f"Activity {i % 50}",
                "title": f"Synthetic job {i}",
                "raci": [{"role": "Role", "letter": "A"}],
            }
            for i in range(JOBS)
        ],
    }


def _roadmap(keys: list[str], rnd: random.Random) -> dict:
    first = date(2030, 1, 1)
    return {
        "format": "kory-roadmap/1",
        "roadmap": {
            "key": "bench",
            "name": "Bench",
            "timezone": "UTC",
            "starts_on": first.isoformat(),
            "leader": "person0@example.com",
        },
        "people": [{"id": "person0@example.com", "name": "Person"}],
        "initiatives": [
            {
                "key": f"ini{n}",
                "name": f"Initiative {n}",
                "goal": "Synthetic goal",
                "owner": "person0@example.com",
                "items": [
                    {
                        "key": f"item{n}-{i}",
                        "kind": "deliverable",
                        "title": f"Item {n}-{i}",
                        "date": (first + timedelta(days=i * 7)).isoformat(),
                        "work": rnd.sample(keys, min(10, len(keys))),
                    }
                    for i in range(ITEMS // 10)
                ],
            }
            for n in range(10)
        ],
    }


def fill(reg: Registry, tickets: int) -> None:
    seed(reg, tickets)
    rnd = random.Random(11)
    process_map.import_map(reg.db, _map(), actor="bench", dry_run=False)
    keys = [r[0] for r in reg.db.execute("SELECT ticket FROM registry_work ORDER BY id")]
    roadmap_import.load(
        reg.db, [_roadmap(keys, rnd)], actor="operator:bench", dry_run=False, now=lambda: NOW
    )
    nodes = reg.db.execute("SELECT map_id, id FROM map_nodes WHERE node_kind = 'job' ORDER BY id")
    with reg.db.transaction():
        for i, key in enumerate(keys):
            work = key.lower()
            # Last moves spread over two years.
            reg.db.execute(
                "UPDATE registry_work SET source_updated_at = ? WHERE id = ?",
                [NOW - rnd.random() * 730 * 86400, work],
            )
            if i % 5 < 3:
                map_id, node = nodes[rnd.randrange(len(nodes))]
                reg.db.execute(
                    "INSERT INTO map_work_links (id, map_id, node_id, work_id, state) "
                    "VALUES (?, ?, ?, ?, 'placed') ON CONFLICT (map_id, work_id) DO NOTHING",
                    [f"bench-{i}", map_id, node, work],
                )
        for i in range(tickets // 2):
            obj = reg._blank("decision", ACTOR)
            obj.update(
                title=f"Ticket decision {i}",
                scope="org",
                corpus_id=CORPUS,
                source_system="linear",
                source_id=f"plan-dec-{i}",
                ticket=keys[rnd.randrange(len(keys))],
            )
            reg._write(obj, insert=True)
        for n in range(1, PULLS + 1):
            state = ("open", "merged", "closed")[n % 3]
            reg.db.execute(
                "INSERT INTO roadmap_pull_requests (repo, pr_number, url, state, confirmed) "
                "VALUES ('example/repo0', ?, ?, ?, 1)",
                [n, f"https://example.test/pull/{n}", state],
            )
            reg.db.execute(
                "INSERT INTO roadmap_pr_refs (repo, pr_number, kind, ref, origin) "
                "VALUES ('example/repo0', ?, 'work', ?, 'branch')",
                [n, keys[rnd.randrange(len(keys))].lower()],
            )
    if reg.db.postgres:
        reg.db.execute("ANALYZE")


def _route(reg: Registry):
    """One whole request: the read, its JSON and the route's presentation."""
    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = SimpleNamespace(id=1, username="bench", is_admin=False)
        return await call_next(request)

    app.include_router(plan_api.router)
    plan_api._access = lambda request: CTX  # type: ignore[assignment]
    client = TestClient(app)
    return lambda: client.get("/api/registry/plan/graph").raise_for_status()


def _occupied(db: RegistryDB) -> bool:
    return any(
        db.execute(f"SELECT 1 FROM {table} LIMIT 1")  # noqa: S608
        for table in (
            "registry_work",
            "registry_decisions",
            "map_maps",
            "roadmap_roadmaps",
            "roadmap_pull_requests",
            "roadmap_pr_refs",
        )
    )


def _measure(db: RegistryDB, args: argparse.Namespace) -> None:
    reg = Registry(db, judge=None, clock=lambda: NOW)
    set_registry(reg)
    fill(reg, args.tickets)

    def read(window: str) -> dict:
        with db.transaction(snapshot=True):
            return plan_read.graph(db, NOW, CTX, NOBODY, window)

    print(f"backend: {'postgres' if db.postgres else 'sqlite'}, {args.tickets} tickets")
    print(
        f"{'window':8} {'median ms':>10} {'queries':>8} {'rows':>7} {'left':>7} {'KB':>7} gzip KB"
    )
    for window in plan_read.WINDOWS:
        ms, queries = timed(db, args.runs, lambda w=window: read(w))
        out = read(window)
        body, packed = (
            plan_api._sent(SimpleNamespace(headers={"accept-encoding": accept}), out).body
            for accept in ("identity", "gzip")
        )
        print(
            f"{window:8} {ms:10.0f} {queries:8d} {len(out['tickets']):7d} "
            f"{out['left_out']['total']:7d} {len(body) // 1024:7d} {len(packed) // 1024}"
        )

    ms, _ = timed(db, args.runs, _route(reg))
    print(f"\nGET /api/registry/plan/graph, end to end (90 days): {ms:.0f} ms")

    slow: list = []
    with counting(db, slow):
        read("90")
    print("\nslowest statements (90 days):")
    for ms, sql in sorted(slow, reverse=True)[:8]:
        print(f"  {ms:8.1f} ms  {sql}")

    if args.explain and db.postgres:
        seen: list[tuple[str, list]] = []
        original = db.execute

        def execute(sql: str, params=()):
            seen.append((sql, list(params)))
            return original(sql, params)

        db.execute = execute  # type: ignore[method-assign]
        with db.transaction(snapshot=True):
            tickets = plan_read._tickets(db, CTX)
            plan_read._family(db, tickets)
            plan_read._placements(db)
            plan_read._decisions(db, CTX, tickets, plan_read._free_aliases(db, tickets))
            plan_read._pulls(db, CTX, tickets)
        db.execute = original  # type: ignore[method-assign]
        for sql, params in seen:
            print(f"\n{' '.join(sql.split())[:120]}")
            for (line,) in db.execute(f"EXPLAIN (ANALYZE, BUFFERS OFF) {sql}", params):
                if not line.lstrip().startswith(("Filter:", "Output:")):
                    print("  " + line[:160])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("url", nargs="?", default="")
    parser.add_argument("--tickets", type=int, default=13000)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--explain", action="store_true")
    args = parser.parse_args()
    if args.tickets < 1 or args.runs < 1:
        parser.error("--tickets and --runs must be positive")

    with tempfile.TemporaryDirectory() as tmp:
        db = RegistryDB(url=args.url) if args.url else RegistryDB(path=str(Path(tmp) / "r.db"))
        try:
            # ``fill`` rewrites every ticket's last move, so it takes no database with data.
            if _occupied(db):
                parser.error("the database holds data; give an empty, disposable one")
            _measure(db, args)
        finally:
            db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
