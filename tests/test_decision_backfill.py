"""Decision wording writes and the operator backfill on each registry backend."""

from __future__ import annotations

import pytest

from mira.registry import Actor
from mira.registry.access import AccessDenied
from mira.registry.db import RegistryDB
from mira.registry.decision_backfill import list_missing, set_plain
from mira.registry.model import NotFound
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database

ACTOR = Actor("agent", "synthetic-importer")
TITLE = "Keep the release schedule"
SUMMARY = "Use the same timing for each release."
PAIR = {"plain_title": TITLE, "plain_summary": SUMMARY}
ORIGINAL = "The violet harbor lantern protocol remains our policy."


@pytest.fixture(params=BACKENDS)
def registry(request, tmp_path):
    with rp.policy():
        if request.param == "sqlite":
            reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
            yield reg
            reg.db.close()
        else:
            with fresh_database(request.param) as url:
                reg = Registry(RegistryDB(url=url))
                yield reg
                reg.db.close()


def test_import_writes_pair_preserves_replays_and_rejects_private_copies(registry):
    source = {
        "kind": "decision",
        "source_id": "synthetic",
        "source_version": 1,
        "title": ORIGINAL,
        "body": ORIGINAL,
        "source_author": {"kind": "human", "identity": "person@example.com"},
    }

    def write(item):
        [result] = registry.import_items(
            "github", [item], ACTOR, basis="statement", corpus=rp.CORPUS_TAG
        )
        return result

    rejected = write(source | PAIR | {"plain_summary": "Violet HARBOR—lantern protocol."})
    assert rejected["outcome"] == "error"
    assert "four consecutive words" in rejected["error"]
    assert registry.by_source("github", "synthetic") is None

    created = write(source | PAIR)
    assert created["outcome"] == "created"
    oid = created["object_id"]
    assert registry.get(oid)["plain_title"] == TITLE
    assert registry.get(oid)["body"] == ORIGINAL

    assert write(source | PAIR | {"plain_title": "Ignore replay"})["outcome"] == "unchanged"
    assert registry.get(oid)["plain_title"] == TITLE
    assert write(source | {"source_version": 2})["outcome"] == "updated"
    assert registry.get(oid)["plain_summary"] == SUMMARY

    rejected = write(source | PAIR | {"source_version": 3, "plain_summary": "a" * 321})
    assert rejected["outcome"] == "error"
    assert registry.get(oid)["source_version"] == 2
    assert registry.get(oid)["plain_summary"] == SUMMARY

    assert write(source | {"source_version": 3, "body": "Revised wording."})["outcome"] == "updated"
    assert registry.get(oid)["plain_summary"] == ""
    assert registry.get(oid)["plain_title"] == ""
    assert (
        write(source | PAIR | {"source_version": 4, "body": "Revised wording."})["outcome"]
        == "updated"
    )
    assert registry.get(oid)["plain_summary"] == SUMMARY


def test_operator_only_sees_admitted_rows_and_updates_only_the_pair(registry):
    item = {"kind": "decision", "source_id": "synthetic", "title": ORIGINAL}
    [allowed] = registry.import_items("github", [item], ACTOR, corpus=rp.CORPUS_TAG)
    [elsewhere] = registry.import_items(
        "github", [item | {"source_id": "other"}], ACTOR, corpus=("another", "v1")
    )
    [unclassified] = registry.import_items("github", [item | {"source_id": "unknown"}], ACTOR)
    access = rp.operator()
    page = list_missing(registry, access, limit=1)
    assert [row["id"] for row in page["items"]] == [allowed["object_id"]]
    assert page["next_cursor"] is None
    for row in (elsewhere, unclassified):
        with pytest.raises(NotFound):
            set_plain(registry, access, row["object_id"], PAIR)

    oid = allowed["object_id"]
    original = registry.get(oid)
    assert set_plain(registry, access, oid, PAIR) == {"decision_id": oid, **PAIR}
    assert registry.get(oid) == original | PAIR
    assert not list_missing(registry, access)["items"]
    with pytest.raises(AccessDenied):
        list_missing(registry, rp.reader())
    rp.install(rp.manifest(import_operators=[]))
    with pytest.raises(AccessDenied):
        list_missing(registry, access)
