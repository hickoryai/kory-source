"""Time the registry table split on a production-sized synthetic database.

Usage::

    python scripts/bench_registry_split.py postgresql://user@host:port/db [--objects N]

The database must be empty and disposable: the script builds the registry
schema as it was before migration 016, fills it with synthetic records and
references (every id and text is generated), then times

* startup: opening the registry (``RegistryDB``), which applies 016;
* the copy: :func:`mira.registry.split.run_batches` to completion, with the
  per-batch transaction times.

Reference tables are filled at a fixed ratio to the record count; the defaults
give 250,000 records and more than a million rows in each of relationships,
relationship evidence and attributions.
"""

from __future__ import annotations

import argparse
import statistics
import time

from mira.registry import split
from mira.registry.db import RegistryDB

_NEW = (
    "registry_decisions",
    "registry_work",
    "registry_concepts",
    "registry_evidence",
    "registry_documents",
    "registry_id_aliases",
    "registry_split_state",
)


def _before_016(url: str) -> None:
    db = RegistryDB(url=url)
    try:
        with db.transaction():
            db.execute("DELETE FROM registry_schema_migrations WHERE version >= 16")
            db.execute("DROP INDEX IF EXISTS registry_comments_parent_id")
            db.execute("ALTER TABLE registry_comments DROP COLUMN IF EXISTS parent_id")
            for name in _NEW:
                db.execute(f"DROP TABLE IF EXISTS {name}")
    finally:
        db.close()


def _fill(url: str, n: int) -> dict[str, int]:
    import psycopg

    oid = "'reg_' || lpad(to_hex(i), 12, '0')"
    pick = f"'reg_' || lpad(to_hex(1 + (i * 7919) % {n}), 12, '0')"
    other = f"'reg_' || lpad(to_hex(1 + (i * 104729) % {n}), 12, '0')"
    # Kinds by id: 4% work, 2% evidence, 1% documents, 1% concepts, the rest
    # decisions (a quarter of them under the retired kind names).
    kind = (
        "CASE WHEN i % 25 = 0 THEN 'work' WHEN i % 50 = 1 THEN 'verification_evidence' "
        "WHEN i % 100 = 2 THEN 'document' WHEN i % 100 = 3 THEN 'concept' "
        "WHEN i % 4 = 0 THEN 'rule' WHEN i % 8 = 1 THEN 'constraint' "
        "WHEN i % 8 = 5 THEN 'requirement' ELSE 'decision' END"
    )
    # Work: one ticket in 40 has a second copy, one in 50 has no ticket.
    ticket = (
        "CASE WHEN i % 25 <> 0 THEN '' WHEN i % 1250 = 0 THEN '' "
        "ELSE 'ENG-' || (CASE WHEN i % 1000 = 0 THEN i - 25 ELSE i END) END"
    )
    statements = {
        "registry_objects": (
            "INSERT INTO registry_objects (id, kind, title, body, status, author_kind, "
            "authority_tier, basis, repo, scope, ticket, source_system, source_id, "
            "created_at, updated_at) "
            f"SELECT {oid}, {kind}, 'Synthetic record ' || i, repeat('body text ', 40), "
            "'recorded', CASE WHEN i % 3 = 0 THEN 'human' ELSE 'agent' END, 'inference', "
            "'statement', 'example/repo-' || (i % 20), 'repo', "
            f"{ticket}, CASE WHEN i % 2 = 0 THEN 'linear' ELSE '' END, "
            "CASE WHEN i % 2 = 0 THEN 'src-' || i ELSE '' END, 1000 + i, 1000 + i "
            f"FROM generate_series(1::bigint, {n}) AS i"
        ),
        "registry_relationships": (
            "INSERT INTO registry_relationships (id, source_id, target_id, type, status, created_at) "
            f"SELECT 'rel_' || i, {pick}, "
            f"'reg_' || lpad(to_hex(1 + (i * 104729 + i / {n}) % {n}), 12, '0'), "
            "(ARRAY['supersedes','derived_from','records','relates','addresses','constrains'])"
            "[1 + i % 6], 'active', 1000 + i "
            f"FROM generate_series(1::bigint, {n * 5}) AS i ON CONFLICT DO NOTHING"
        ),
        "registry_relationship_evidence": (
            "INSERT INTO registry_relationship_evidence (id, relationship_id, relation_type, "
            "status, source_object_id, target_object_id, corpus_id) "
            f"SELECT 'rev_' || i, 'rel_' || i, 'relates', 'active', {pick}, {other}, '' "
            f"FROM generate_series(1::bigint, {n * 5}) AS i"
        ),
        "registry_attributions": (
            "INSERT INTO registry_attributions (attribution_id, evidence_id, object_id, role, "
            "corpus_id) "
            f"SELECT 'att_' || i, 'ev_' || i, {pick}, 'author', '' "
            f"FROM generate_series(1::bigint, {n * 5}) AS i"
        ),
        "registry_anchors": (
            "INSERT INTO registry_anchors (object_id, repo, path, qualified_name, created_at) "
            f"SELECT {oid}, 'example/repo', 'src/f' || i || '.py', 'f', 1000 "
            f"FROM generate_series(1::bigint, {n}) AS i"
        ),
        "registry_decision_evidence": (
            "INSERT INTO registry_decision_evidence (id, object_id, evidence_id, evidence_role, "
            "quote, quote_start, quote_end, stated_or_inferred, corpus_id) "
            f"SELECT 'de_' || i, {pick}, 'ev_' || i, 'statement', 'quoted text', 0, 11, "
            "'stated', '' "
            f"FROM generate_series(1::bigint, {n * 2}) AS i"
        ),
        "registry_decision_versions": (
            "INSERT INTO registry_decision_versions (object_id, revision, claim_text, "
            "approval_status, authority_tier, authority_policy_version, corpus_id) "
            f"SELECT {oid}, 1, 'claim ' || i, 'approved', 'inference', 'v1', '' "
            f"FROM generate_series(1::bigint, {n}) AS i"
        ),
        "registry_pair_comparisons": (
            "INSERT INTO registry_pair_comparisons (access_key, first_id, first_revision, "
            "second_id, second_revision, subject_id, verdict, reason, model, compared_at) "
            f"SELECT 'k', {pick}, 'r' || i, {other}, 'r' || i, {pick}, 'compatible', 'ok', "
            f"'model-x', 1000 FROM generate_series(1::bigint, {n}) AS i ON CONFLICT DO NOTHING"
        ),
        "registry_comments": (
            "INSERT INTO registry_comments (id, source_system, source_id, parent_source_id, "
            "author, body) "
            "SELECT 'cmt_' || i, 'linear', 'c-' || i, 'src-' || (50 * (1 + i % "
            f"{max(n // 50, 1)})), 'Sam', 'synthetic comment' "
            f"FROM generate_series(1::bigint, {n}) AS i"
        ),
    }
    counts = {}
    with psycopg.connect(url, autocommit=True) as conn:
        for name, sql in statements.items():
            conn.execute(sql)
            counts[name] = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        conn.execute("ANALYZE")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--objects", type=int, default=250_000)
    args = parser.parse_args()

    RegistryDB(url=args.url).close()
    _before_016(args.url)
    started = time.monotonic()
    counts = _fill(args.url, args.objects)
    print(f"filled in {time.monotonic() - started:.1f}s:")
    for name, count in counts.items():
        print(f"  {name:32} {count:>10,}")

    started = time.monotonic()
    db = RegistryDB(url=args.url)
    print(f"startup (opening the registry, applying 016): {time.monotonic() - started:.2f}s")
    try:
        _time_copy(db, args.objects)
    finally:
        db.close()


def _time_copy(db: RegistryDB, objects: int) -> None:
    from mira.registry.model import NotFound
    from mira.registry.service import Registry

    reg = Registry(db, judge=None)
    waits = []
    # Twenty records spread over the ids this run generated.
    for i in range(1, objects + 1, max(objects // 20, 1)):
        started = time.monotonic()
        try:
            reg.get("reg_" + format(i, "012x"))
        except NotFound:
            continue  # work with no ticket is not moved
        waits.append(time.monotonic() - started)
    print(
        f"read by id before the copy (moves the record): median "
        f"{statistics.median(waits) * 1000:.0f} ms, max {max(waits) * 1000:.0f} ms"
    )

    batches: list[float] = []
    steps: dict[str, list[float]] = {}
    moved: dict[str, int] = {}
    started = time.monotonic()
    for step, seconds, counts in split.run_batches(db, now=time.time()):
        batches.append(seconds)
        name = step.removeprefix("references:")
        steps.setdefault(name, []).append(seconds)
        moved[name] = moved.get(name, 0) + int(counts.get("copied", counts.get("moved", 0)))
    total = time.monotonic() - started
    print(f"copy: {total:.1f}s in {len(batches)} committed batches")
    print(
        f"  per batch: median {statistics.median(batches) * 1000:.0f} ms, "
        f"p99 {sorted(batches)[int(len(batches) * 0.99)] * 1000:.0f} ms, "
        f"max {max(batches) * 1000:.0f} ms"
    )
    print(f"  {'step':32} {'rows moved':>10} {'batches':>8} {'total s':>8} {'max ms':>7}")
    for name, times in steps.items():
        print(
            f"  {name:32} {moved[name]:>10,} {len(times):>8} {sum(times):>8.1f} "
            f"{max(times) * 1000:>7.0f}"
        )
    print(f"left in registry_objects: {len(split.unmoved(db))} work items with no ticket")

    started = time.monotonic()
    split.run(db, now=time.time())
    print(f"repeat pass (the hourly catch-up, nothing new): {time.monotonic() - started:.1f}s")
    left = sum(
        db.execute(
            f"SELECT COUNT(*) FROM {name} WHERE {column} IN "
            "(SELECT old_id FROM registry_id_aliases)"
        )[0][0]
        for name, column, _ in split.REFERENCES
    )
    print(f"reference values still naming an old id: {left}")


if __name__ == "__main__":
    main()
