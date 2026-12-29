#!/usr/bin/env python3
"""Time wide decision word searches on a production-sized synthetic Postgres database.

Usage::

    python scripts/bench_decision_search.py fill postgresql://user@host:port/db [--records N]
    python scripts/bench_decision_search.py time postgresql://user@host:port/db [--src DIR]

``fill`` needs an empty, disposable database. It writes ``N`` generated decisions
with their index rows and everything a search may follow from a decision to
people's words: evidence quotes, versions, source revisions, attributions and
relationships. A benchmark without those links cannot see what reading them costs.
Last it builds the indexes that a server builds after startup (``live_indexes``) and checks
them. Without them a full search with Jev on also scans every decision for its first rows,
which a server stops doing once they are built.

``time`` runs the word ranking of a search for topics of several lengths. It never builds
those indexes, but says when they are missing. It prints
the median and the slowest time of each step, the statements and kilobytes read, a
digest of the ranked ids, and the machine's load. Run it on two versions to compare:
equal digests mean equal results in the same order. It then runs four searches at
once, which share one interpreter as they do on a server: topics nobody asked before,
then the same ones again. Then it asks new topics while ``SAVERS`` threads save decisions,
which this changes in the database. Every line gives the median and the slowest time of
the count and of the whole search. Last it times one batch of the background check. It exits
with 1 when a topic of one of the lengths times out, or when a search whose answers
are all kept reads more than ``--max-kb`` of text, which does not depend on the load:
checking 1,000 decisions by reading them takes about 7 MB.
Every id and text is generated.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import os
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from itertools import accumulate
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
CORPUS = "bench"
# Common words of the generated vocabulary, so a topic matches most decisions.
TOPIC = (  # noqa: SIM905 - one word list reads better than forty strings
    "release audit queue window ticket label member report cache theme build merge panel review "
    "board status record import history deploy chart field table sync owner branch token budget"
).split()
LENGTHS = (5, 10, 15, 20, 25)
AT_ONCE = 4
SAVERS = 2
# The older part of the decisions was imported, this many from each source. The import
# also wrote an attribution to the source for each one.
IMPORTED = 0.45
FROM_ONE_SOURCE = 5_000
PEOPLE = [f"person{i}@example.com" for i in range(12)]


def _vocabulary() -> tuple[list[str], list[float]]:
    rng = random.Random(1)
    rare = sorted(
        {
            "".join(rng.choice("bcdfglmnprstvz") + rng.choice("aeiou") for _ in range(4))
            for _ in range(20_000)
        }
    )
    rng.shuffle(rare)
    words: list[str] = []
    topic = iter(TOPIC)
    for i, word in enumerate(rare):
        words.append(word)
        if i % 2 and (common := next(topic, "")):
            words.append(common)
    return words, list(accumulate(1 / (i + 8) for i in range(len(words))))


def _fill_shard(url: str, start: int, stop: int, total: int) -> int:
    import psycopg

    from mira.registry import tables
    from mira.registry.model import Actor
    from mira.registry.search_words import DOCS, WORDS, word_parts
    from mira.registry.service import Registry

    rng = random.Random(start)
    vocabulary, weights = _vocabulary()
    base = 1_700_000_000.0

    def text(low: int, high: int) -> str:
        return " ".join(rng.choices(vocabulary, cum_weights=weights, k=rng.randint(low, high)))

    columns = tables.columns("decision")
    blank = Registry.__new__(Registry)
    blank.clock = lambda: base
    out: dict[str, tuple[str, list[tuple]]] = {
        "registry_decisions": (", ".join(columns), []),
        WORDS: ("object_id, word, original, plain", []),
        DOCS: ("object_id, updated_at", []),
        "registry_source_revisions": (
            "evidence_id, source_system, source_type, source_id, source_labels, original_text, "
            "content_sha256, observation_sha256, corpus_id, policy_version",
            [],
        ),
        "registry_decision_evidence": (
            "id, object_id, evidence_id, evidence_role, quote, quote_start, quote_end, section, "
            "stated_or_inferred, corpus_id",
            [],
        ),
        "registry_attributions": (
            "attribution_id, evidence_id, object_id, role, actor_kind, normalized_identity, "
            "corpus_id",
            [],
        ),
        "registry_decision_versions": (
            "object_id, revision, claim_text, approval_status, approval_evidence, "
            "authority_tier, authority_policy_version, corpus_id",
            [],
        ),
        "registry_relationships": ("id, source_id, target_id, type, pair_key, corpus_id", []),
        "registry_relationship_evidence": (
            "id, relationship_id, relation_type, status, source_object_id, target_object_id, "
            "evidence_id, corpus_id",
            [],
        ),
    }

    def add(table: str, *row: object) -> None:
        out[table][1].append(row)

    for n in range(start, stop):
        hand = rng.random() < 0.07
        person = rng.choice(PEOPLE)
        row = blank._blank(
            "decision",
            Actor("human", person) if hand else Actor("agent", "agent", model="m"),
            object_id=f"dec_{n:012x}",
        )
        at = base + n * 200
        row.update(
            title=text(6, 12),
            summary=text(20, 40),
            body=text(60, 260),
            rationale=text(10, 60),
            plain_title=text(5, 9),
            plain_summary=text(20, 40),
            repo=f"example/repo{n % 14}",
            session=f"session-{n % 900}",
            confidence=rng.choice((0.4, 0.52, 0.85)),
            wording_source="hand_typed" if hand else "bot_steering",
            typed_by=person if hand else "",
            authority_tier="explicit_human" if hand else "agent_authored",
            created_at=at,
            updated_at=at,
            decided_at=at,
        )
        object_id = row["id"]
        if not hand and n % 25 == 0:
            # A bot's record that quotes a person.
            row["body"] += f' They said "{text(8, 20)}".'
        add(
            "registry_decisions",
            *(json.dumps(v) if isinstance(v, list | dict) else v for v in map(row.get, columns)),
        )
        for word, places in word_parts(
            row["title"], row["summary"], row["body"], row["plain_title"], row["plain_summary"]
        ).items():
            add(WORDS, object_id, word, *places)
        add(DOCS, object_id, at)
        evidence = [f"evd_{n:012x}{k}" for k in range(2)]
        first = n % FROM_ONE_SOURCE == 0
        if n < total * IMPORTED:
            evidence[0] = f"evd_import{n // FROM_ONE_SOURCE:06x}"
            add(
                "registry_attributions",
                *(f"{object_id}-extractor", evidence[0], object_id, "extractor"),
                *("automation", "importer", CORPUS),
            )
        for k, eid in enumerate(evidence):
            digest = hashlib.sha256(eid.encode()).hexdigest()
            shared = eid.startswith("evd_import")
            if first or not shared:
                add(
                    "registry_source_revisions",
                    *(eid, "github", "review_comment", eid, '{"repo": "example"}', text(300, 700)),
                    *(digest, digest, CORPUS, "1"),
                )
            quote = text(15, 60)
            add(
                "registry_decision_evidence",
                *(
                    f"{object_id}-q{k}",
                    object_id,
                    eid,
                    "supports",
                    quote,
                    0,
                    len(quote),
                    "",
                    "stated",
                ),
                CORPUS,
            )
            for role in ("decision_author", "source_account") if first or not shared else ():
                # One source in ten is a person's.
                kind = "human" if (n + k) % 10 == 0 else "agent"
                add(
                    "registry_attributions",
                    *(f"{eid}-{role}", eid, object_id, role, kind, person, CORPUS),
                )
        add(
            "registry_decision_versions",
            *(object_id, 1, row["title"], "approved", json.dumps(evidence[1:])),
            *(row["authority_tier"], "1", CORPUS),
        )
        other = f"dec_{rng.randrange(total):012x}"
        if n % 2 and other != object_id:
            add(
                "registry_relationships",
                *(f"rel_{n:012x}", object_id, other, "relates", f"{object_id}|{other}", CORPUS),
            )
            add(
                "registry_relationship_evidence",
                *(f"rev_{n:012x}", f"rel_{n:012x}", "relates", "active", object_id, other),
                *(evidence[0], CORPUS),
            )
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        for table, (names, rows) in out.items():
            with cur.copy(f"COPY {table} ({names}) FROM STDIN") as copy:
                for values in rows:
                    copy.write_row(values)
    return stop - start


def fill(url: str, records: int, workers: int) -> None:
    import psycopg

    from mira.registry.db import RegistryDB

    started = time.monotonic()
    RegistryDB(url=url).close()
    shard = 1_000
    with ProcessPoolExecutor(workers) as pool:
        jobs = [
            pool.submit(_fill_shard, url, at, min(at + shard, records), records)
            for at in range(0, records, shard)
        ]
        done = sum(job.result() for job in jobs)
    with psycopg.connect(url, autocommit=True) as conn:
        # The copied rows have index rows, but not the column that says so. An older
        # version has no such column.
        if conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
            "AND table_name = 'registry_decisions' AND column_name = 'search_indexed_at'"
        ).fetchone():
            conn.execute("UPDATE registry_decisions SET search_indexed_at = updated_at")
        conn.execute("VACUUM ANALYZE")
    print(f"wrote {done} decisions in {time.monotonic() - started:.0f}s")
    build_live_indexes(url)


def _live_indexes() -> ModuleType | None:
    """The module, or None in an older version, whose servers build no such indexes.

    Only a missing module means that. An error while it loads is raised.
    """
    name = "mira.registry.live_indexes"
    return importlib.import_module(name) if importlib.util.find_spec(name) else None


def build_live_indexes(url: str) -> None:
    """Build what a server builds in the background after startup, and check it."""
    live_indexes = _live_indexes()
    if live_indexes is None:
        print("live indexes: this version has none")
        return
    from mira.registry.db import RegistryDB

    db = RegistryDB(url=url)
    try:
        built = live_indexes.build(db)
    finally:
        db.close()
    if built is None:
        raise SystemExit(
            "live indexes: not built, because a server holds their lock. Stop every server "
            "that uses this database, then fill an empty one again."
        )
    if missing := missing_live_indexes(url):
        raise SystemExit(f"live indexes: not usable after the build: {', '.join(missing)}")
    print(f"live indexes: ready ({', '.join(built) or 'already built'})")


def missing_live_indexes(url: str) -> list[str]:
    """The live indexes and statistics that PostgreSQL cannot use here. Only reads."""
    live_indexes = _live_indexes()
    if live_indexes is None:
        return []
    import psycopg

    with psycopg.connect(url) as conn:
        # Set here and not in ``options``, which would replace those in the URL.
        conn.read_only = True
        # Both belong to the table that this connection's search path finds.
        missing = [
            name
            for name, target in live_indexes.INDEXES.items()
            if not conn.execute(
                "SELECT 1 FROM pg_index JOIN pg_class c ON c.oid = indexrelid WHERE c.relname = %s "
                "AND indrelid = to_regclass('registry_decisions') AND indisvalid AND indisready "
                "AND split_part(pg_get_indexdef(indexrelid), ' USING btree ', 2) = %s",
                (name, target[target.index("(") :]),
            ).fetchone()
        ]
        # The view also has a row, without values, before ANALYZE has filled the statistics.
        if not conn.execute(
            "SELECT 1 FROM pg_statistic_ext s JOIN pg_namespace n ON n.oid = s.stxnamespace "
            "JOIN pg_stats_ext_exprs v "
            "ON v.statistics_schemaname = n.nspname AND v.statistics_name = s.stxname "
            "WHERE s.stxrelid = to_regclass('registry_decisions') AND s.stxname = %s "
            "AND '(' || v.expr || ')' = %s AND v.n_distinct IS NOT NULL",
            (live_indexes.STATISTICS, live_indexes.STATISTICS_ON),
        ).fetchone():
            missing.append(live_indexes.STATISTICS)
    return missing


class _Meter:
    """Adds up the time, statements and bytes of the steps it wraps."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}
        self.statements = self.bytes = 0

    def wrap(self, owner: object, name: str) -> None:
        inner = getattr(owner, name)

        def timed(*args: object, **kwargs: object) -> object:
            started = time.perf_counter()
            try:
                return inner(*args, **kwargs)
            finally:
                spent = time.perf_counter() - started
                self.seconds[name] = self.seconds.get(name, 0) + spent

        setattr(owner, name, timed)

    def count(self, owner: type) -> None:
        inner = owner.execute

        def execute(db: object, sql: str, params: tuple | list = ()) -> list[tuple]:
            rows = inner(db, sql, params)
            self.statements += 1
            self.bytes += sum(len(v) for row in rows for v in row if isinstance(v, str))
            return rows

        owner.execute = execute


def measure(url: str, runs: int, reader_name: str, max_kb: int) -> int:
    from tests import registry_policy

    import mira
    from mira.registry import search_rank, search_words, wording
    from mira.registry.access import DENIED
    from mira.registry.db import DecisionSearchTimeout, RegistryDB
    from mira.registry.service import Registry

    if missing := missing_live_indexes(url):
        print(f"live indexes: MISSING {', '.join(missing)}. A server builds them after startup.")
    registry_policy.install(registry_policy.manifest())
    db = RegistryDB(url=url)
    reg = Registry(db)
    viewer = wording.Viewer(frozenset({reader_name} if reader_name else ()))
    meter = _Meter()
    meter.count(RegistryDB)
    for name in ("scope_counts", "candidates", "_top_matches", "_details"):
        meter.wrap(search_words, name)
    # Every count's milliseconds, kept apart because searches run at the same time.
    counted: list[float] = []
    count = search_words.scope_counts

    def scope_counts(*args: object) -> tuple:
        started = time.perf_counter()
        try:
            return count(*args)
        finally:
            counted.append((time.perf_counter() - started) * 1000)

    search_words.scope_counts = scope_counts
    try:
        from mira.registry import readable_words
    except ImportError:  # a version that did not check each reader's words
        readable_words = None
    else:
        meter.wrap(readable_words.Reader, "words")

    def search(terms: list[str]) -> list[str]:
        with reg.decision_search_reader(time.monotonic() + 60) as reader:
            extra = (readable_words.Reader(reader.db, viewer),) if readable_words else ()
            with reader.db.transaction(snapshot=True):
                where, params, *_ = reader._search_where(
                    "",
                    **dict.fromkeys(
                        ("kinds", "concept", "repo", "path", "symbol", "statuses", "who")
                    ),
                    kind="decision",
                    access=DENIED,
                    match="any",
                    viewer=viewer,
                )
                return reader._indexed_ranked_ids(terms, where, params, viewer, *extra)

    def timed_out(terms: list[str]) -> bool:
        try:
            search(terms)
        except DecisionSearchTimeout:
            return True
        return False

    # As on a server that has started. The first search of each topic, not timed, keeps
    # the answers that ``readable_words.warm`` would.
    wording.warm_index(db)
    print(f"{Path(mira.__file__).parent}; load {os.getloadavg()[0]:.0f} on {os.cpu_count()} cores")
    most = 0
    unfinished: list[int] = []
    for length in LENGTHS:
        terms = search_rank.query_terms(" ".join(TOPIC[:length]))
        if timed_out(terms):
            print(f"{length:>2} words: timed out")
            unfinished.append(length)
            continue
        times: dict[str, list[float]] = {}
        for _ in range(runs):
            meter.seconds, meter.statements, meter.bytes = {}, 0, 0
            started = time.perf_counter()
            ids = search(terms)
            meter.seconds["whole"] = time.perf_counter() - started
            for name, spent in meter.seconds.items():
                times.setdefault(name, []).append(spent * 1000)
        steps = "  ".join(
            f"{k} {statistics.median(v):.0f} ({max(v):.0f})" for k, v in sorted(times.items())
        )
        digest = hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:10]
        print(
            f"{length:>2} words: {steps} ms; {meter.statements} statements, "
            f"{meter.bytes // 1024} KB; {len(ids)} ids {digest}",
            flush=True,
        )
        most = max(most, meter.bytes // 1024)

    # Topics nobody asked before on a server that has checked no decision yet, which is
    # the worst case, then the same topics again. Each search has its own topic.
    rng = random.Random(7)
    topics = [
        search_rank.query_terms(" ".join(rng.sample(TOPIC, rng.choice(LENGTHS))))
        for _ in range(AT_ONCE * runs)
    ]

    def timed(terms: list[str]) -> float | None:
        started = time.perf_counter()
        try:
            search(terms)
        except DecisionSearchTimeout:
            return None
        return (time.perf_counter() - started) * 1000

    ended = threading.Event()
    saved: list[float] = []

    def save(seed: int) -> None:
        """Save one decision after another, as fast as the database takes them."""
        order = random.Random(seed)
        own = Registry(db.sibling())
        try:
            while not ended.is_set():
                record = own.get(f"dec_{order.randrange(records):012x}")
                record["summary"] = f"{record['summary'][:200]} {order.choice(TOPIC)}"
                started = time.perf_counter()
                with own.db.transaction():
                    own._write(record)
                saved.append((time.perf_counter() - started) * 1000)
        finally:
            own.db.close()

    records = int(db.execute("SELECT COUNT(*) FROM registry_decisions")[0][0])
    fresh = [rng.sample(terms, len(terms)) for terms in topics]
    for name, asked in (("first time", topics), ("repeat", topics), ("saves running", fresh)):
        if name == "first time" and readable_words:
            readable_words._KEPT.clear()
        counted.clear()
        ended.clear()
        began = time.perf_counter()
        with ThreadPoolExecutor(SAVERS) as savers:
            saving = [
                savers.submit(save, seed)
                for seed in range(SAVERS if name == "saves running" else 0)
            ]
            try:
                with ThreadPoolExecutor(AT_ONCE) as pool:
                    spent = list(pool.map(timed, asked))
            finally:
                ended.set()
        took = time.perf_counter() - began
        for saver in saving:
            saver.result()  # a saver that failed ends the run, with no figures printed
        done = sorted(v for v in spent if v is not None)
        middle = f"{statistics.median(done):.0f} ({done[-1]:.0f}) ms" if done else "none finished"
        print(
            f"{AT_ONCE} at once, {name}: count {statistics.median(counted):.0f} "
            f"({max(counted):.0f}) ms, whole {middle}; {len(spent) - len(done)} timed out"
        )
        if saving:
            if not saved:
                raise SystemExit("No decision was saved while the searches ran")
            print(
                f"  {len(saved)} saves, {len(saved) / took:.0f} a second: "
                f"{statistics.median(saved):.0f} ({max(saved):.0f}) ms each"
            )

    if hasattr(wording, "text_stamps"):
        # What the background check asks for each batch, newest and oldest decisions.
        for name, order in (("newest", "DESC"), ("oldest", "ASC")):
            ids = [
                row[0]
                for row in db.execute(
                    f"SELECT id FROM registry_decisions ORDER BY created_at {order} LIMIT 250"  # noqa: S608
                )
            ]
            started = time.perf_counter()
            wording.text_stamps(db, ids)
            print(f"stamps of the 250 {name}: {(time.perf_counter() - started) * 1000:.0f} ms")
    print(f"load {os.getloadavg()[0]:.0f}")
    db.close()
    if unfinished:
        print(f"FAILED: searches of {', '.join(map(str, unfinished))} words timed out")
    if most > max_kb:
        print(f"FAILED: a search read {most} KB of text; at most {max_kb} KB is allowed")
    return int(bool(unfinished) or most > max_kb)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("fill", "time"))
    parser.add_argument("url")
    parser.add_argument("--src", default=str(ROOT / "src"), help="directory that holds mira")
    parser.add_argument("--records", type=int, default=130_000)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--reader", default="", help="who searches, such as person1@example.com")
    parser.add_argument("--max-kb", type=int, default=1_500)
    args = parser.parse_args()
    sys.path[:0] = [args.src, str(Path(args.src).parent)]
    if args.command == "fill":
        fill(args.url, args.records, args.workers)
    else:
        return measure(args.url, args.runs, args.reader, args.max_kb)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
