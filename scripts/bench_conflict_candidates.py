"""Time the write-time conflict candidate lookup on a production-sized synthetic database.

Usage::

    python scripts/bench_conflict_candidates.py postgresql://user@host:port/db \
        [--records N] [--humans H] [--runs R]

The database must be empty and disposable. The script opens the registry
(applying every migration), fills ``registry_decisions`` with ``N`` synthetic
live records, ``H`` of them at the explicit_human tier, then times
``search_words.catch_up`` (the registry job that fills the decision word
index, migration 020) until the index is ready, then
``Registry.conflict_candidates`` for new agent
decisions with no anchor and no concept, so only the word-overlap paths run.
Each timed call is the whole lookup: the stale-record check, the ranking
statement and the winners' row reads. The script then prints ``EXPLAIN`` for
each word-index statement one representative call issued, with its binds.
Every id and text is generated.
"""

from __future__ import annotations

import argparse
import statistics
import time

from mira.registry import access as _access
from mira.registry import search_words
from mira.registry.conflicts import MAX_CANDIDATES
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import _WRITE_CHECK_SECONDS, Registry

_WORDS = [
    "export",
    "ledger",
    "payments",
    "nightly",
    "gateway",
    "cache",
    "retry",
    "queue",
    "schema",
    "review",
    "release",
    "deploy",
    "branch",
    "token",
    "session",
    "import",
    "label",
    "owner",
    "budget",
    "index",
]


def _fill(url: str, records: int, humans: int) -> None:
    import psycopg

    words = "(ARRAY[" + ", ".join(f"'{w}'" for w in _WORDS) + "])"
    pick = f"{words}[1 + (i * {{k}} + i / 7) % {len(_WORDS)}]"
    title = " || ' ' || ".join(pick.format(k=k) for k in (7, 11, 13))
    step = max(records // max(humans, 1), 1)
    human = f"i % {step} = 0 AND i / {step} <= {humans}"
    sql = (
        "INSERT INTO registry_decisions (id, title, summary, body, status, author_kind, "
        "authority_tier, basis, scope, repo, corpus_id, source_system, source_id, session, "
        "confidence, created_at, updated_at) "
        f"SELECT 'dec_' || lpad(to_hex(i), 12, '0'), {title} || ' ' || i, "
        "'Synthetic summary ' || i, repeat('synthetic body text ', 30), "
        f"CASE WHEN i % 10 = 3 THEN 'retired' ELSE 'recorded' END, "
        f"CASE WHEN {human} THEN 'human' ELSE 'agent' END, "
        f"CASE WHEN {human} THEN 'explicit_human' ELSE 'agent_authored' END, "
        "'statement', CASE WHEN i % 50 = 0 THEN 'org' ELSE 'repo' END, "
        "'example/repo-' || (i % 20), '', '', 'src-' || i, 'sess-' || (i % 5000), "
        "(i % 100) / 100.0, 1000 + i, 1000 + i "
        f"FROM generate_series(1::bigint, {records}) AS i"
    )
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql)
        conn.execute("ANALYZE registry_decisions")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--records", type=int, default=250_000)
    parser.add_argument("--humans", type=int, default=10_000)
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()

    db = RegistryDB(url=args.url)
    try:
        started = time.monotonic()
        _fill(args.url, args.records, args.humans)
        print(f"fill: {time.monotonic() - started:.1f}s")
        reg = Registry(db, judge=None)
        agent = Actor("agent", "bench-agent", "example/model")
        access = _access.AccessContext()
        live_humans = db.execute(
            "SELECT COUNT(*) FROM registry_decisions "
            "WHERE status = 'recorded' AND authority_tier = 'explicit_human'"
        )[0][0]
        print(f"records: {args.records}, live explicit_human: {live_humans}")
        started = time.monotonic()
        indexed = passes = 0
        while True:
            done = search_words.catch_up(db)
            indexed += done.get("indexed", 0)
            passes += 1
            if not done.get("pending"):
                break
        assert search_words.ready(db)
        print(
            f"word index job: {indexed} records in {passes} passes, "
            f"{time.monotonic() - started:.1f}s"
        )
        times = []
        sizes = set()
        for run in range(args.runs):
            obj = reg._blank("decision", agent)
            obj.update(
                title=f"{_WORDS[run % len(_WORDS)]} {_WORDS[(run * 3) % len(_WORDS)]} change",
                body=f"Turn the {_WORDS[(run * 5) % len(_WORDS)]} setting on for run {run}.",
            )
            t0 = time.monotonic()
            ranked, _ = reg.conflict_candidates(obj, access)
            times.append(time.monotonic() - t0)
            sizes.add(len(ranked))
        times.sort()
        p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
        print(
            f"conflict_candidates runs={len(times)} p50={statistics.median(times):.3f}s "
            f"p95={p95:.3f}s max={times[-1]:.3f}s candidates={sorted(sizes)} "
            f"cap={MAX_CANDIDATES} budget={_WRITE_CHECK_SECONDS}s"
        )
        # EXPLAIN the statements one representative call issues, with its binds.
        issued: list[tuple[str, tuple]] = []
        real = db.execute

        def capture(sql, params=()):
            issued.append((sql, tuple(params)))
            return real(sql, params)

        obj = reg._blank("decision", agent)
        obj.update(title=f"{_WORDS[0]} {_WORDS[1]} change", body=f"Turn the {_WORDS[2]} on.")
        db.execute = capture
        try:
            reg.conflict_candidates(obj, access)
        finally:
            db.execute = real
        for sql, params in issued:
            if sql.lstrip().upper().startswith("SELECT") and (
                search_words.WORDS in sql or search_words.DOCS in sql
            ):
                plan = db.execute(f"EXPLAIN {sql}", params)
                print("statement:", " ".join(sql.split())[:300])
                print("plan:", " | ".join(row[0].strip() for row in plan))
    finally:
        db.close()


if __name__ == "__main__":
    main()
