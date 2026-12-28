"""Test helpers for the HAI-12825 corpus access policy."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from mira.registry import access
from mira.registry.access import POLICY_ENV, PolicySource

FIXTURE = Path(__file__).parent / "fixtures" / "decision_history" / "access_policy.json"
CORPUS = "hickory-complete-history"
READER_SUB = "reader-uuid-1"
OPERATOR = "importer@test.iam"


def manifest(**overrides) -> dict:
    data = json.loads(FIXTURE.read_text())
    for key, value in overrides.items():
        data[key] = value
    return copy.deepcopy(data)


def install(data: dict | str | None) -> None:
    raw = "" if data is None else (data if isinstance(data, str) else json.dumps(data))
    access.set_policy_source(PolicySource(env={POLICY_ENV: raw}))


@contextmanager
def policy(data: dict | str | None = None) -> Iterator[None]:
    install(manifest() if data is None else data)
    try:
        yield
    finally:
        access.set_policy_source(PolicySource())


def reader(sub: str = READER_SUB) -> access.AccessContext:
    return access.reader_context("registry-jwt", sub)


def page_admin(ctx: access.AccessContext = access.DENIED) -> access.AccessContext:
    """``ctx`` for an admin signed in to the dashboard."""
    return replace(ctx, all_personal=True)


def operator(identity: str = OPERATOR) -> access.AccessContext:
    return access.operator_context(identity)


CORPUS_TAG = (CORPUS, "test-1")


# The process map's tables belong to the registry migrations but are not named registry_*.
MAP_TABLES = (
    "map_maps",
    "map_nodes",
    "map_roles",
    "map_variants",
    "map_raci",
    "map_refs",
    "map_work_links",
    "map_imports",
)


ROADMAP_TABLES = (
    "roadmap_roadmaps",
    "roadmap_initiatives",
    "roadmap_measure_values",
    "roadmap_owner_history",
    "roadmap_milestones",
    "roadmap_items",
    "roadmap_date_moves",
    "roadmap_needs",
    "roadmap_map_links",
    "roadmap_work_links",
    "roadmap_briefs",
    "roadmap_proofs",
    "roadmap_user_tests",
    "roadmap_packet_parts",
    "roadmap_conflict_notes",
    "roadmap_snapshots",
    "roadmap_imports",
    "roadmap_events",
    "roadmap_feed_receipts",
    "roadmap_pull_requests",
    "roadmap_pr_refs",
    "roadmap_deploys",
    "roadmap_pending_links",
)


def drop_registry_tables(db) -> None:
    """Drop every registry table, ledger included, from a disposable server database."""
    if db.mysql:
        raw = db._conn.raw
        with raw.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name LIKE 'registry\\_%'"
            )
            tables = [r[0] for r in cur.fetchall()]
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            for table in [*tables, *MAP_TABLES, *ROADMAP_TABLES]:
                cur.execute(f"DROP TABLE IF EXISTS `{table}`")
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        return
    rows = db.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
        "AND left(tablename, 9) = 'registry_'"
    )
    for table in [*(t for (t,) in rows), *MAP_TABLES, *ROADMAP_TABLES]:
        db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
