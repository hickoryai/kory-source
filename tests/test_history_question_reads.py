"""History questions read in batches and answer as one-by-one reads do (HAI-16500)."""

from __future__ import annotations

import json
from collections import deque
from contextlib import ExitStack

import pytest

from mira.registry import Actor, mcp, set_registry
from mira.registry import access as _access
from mira.registry.authority import pair_key
from mira.registry.db import RegistryDB
from mira.registry.history_graph import DECISION_RELATIONS, NODE_FIELDS, walk
from mira.registry.model import NotFound
from mira.registry.provenance import ANCHOR_COLS, QUOTE_COLS, ProvenanceStore
from mira.registry.questions import QuestionService
from mira.registry.service import Registry, new_id
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database
from tests.test_source_questions import REPO, _decision, snapshot

PATH = "src/app/auth.py"
TYPIST = "pat@example.com"
READERS = [Actor("human", TYPIST), Actor("human", "sam@example.com")]


@pytest.fixture(scope="module", params=BACKENDS)
def reg(request, tmp_path_factory):
    # One database for the module: creating a server's schema is the slow part.
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path_factory.mktemp("reads") / "registry.db")}
            if request.param == "sqlite"
            else {"url": stack.enter_context(fresh_database(request.param))}
        )
        registry = Registry(RegistryDB(**connection))
        stack.callback(registry.db.close)
        set_registry(registry)
        stack.callback(set_registry, None)
        stack.enter_context(rp.policy())
        yield registry


def _link(reg, source: str, target: str, type_: str, at: float, status: str = "active") -> None:
    """A stored link, also one the write path would refuse (a loop, a missing end)."""
    reg.db.execute(
        "INSERT INTO registry_relationships "
        "(id, source_id, target_id, type, status, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, 't', ?)",
        (new_id("rel_"), source, target, type_, status, at),
    )


def _hide(reg, oid: str) -> None:
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'closed' WHERE id = ?", (oid,))


def _type_by(reg, oid: str, who: str) -> None:
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = 'hand_typed', typed_by = ? WHERE id = ?",
        (who, oid),
    )


def _attribute(store, evidence_id: str, object_id: str, role: str, corpus: str = rp.CORPUS):
    store.db.execute(
        "INSERT INTO registry_attributions (attribution_id, evidence_id, object_id, role, "
        "actor_kind, original_identity, normalization_version, field_states, corpus_id, "
        "created_at) VALUES (?, ?, ?, ?, 'human', 'x', '1', '{}', ?, 1)",
        (new_id("att_"), evidence_id, object_id, role, corpus),
    )


# ── the former one-by-one reads ─────────────────────────────────────────


def _walk_one_by_one(registry, start, access, *, max_nodes=200, max_depth=8):
    nodes, depth, edges, hidden, truncated = {}, {}, {}, 0, []
    queue = deque()
    for oid in start:
        try:
            obj = registry.get_visible(oid, access)
        except NotFound:
            continue
        nodes[oid], depth[oid] = {k: obj.get(k) for k in NODE_FIELDS}, 0
        queue.append(oid)
    while queue:
        node = queue.popleft()
        if depth[node] >= max_depth:
            truncated.append(f"depth limit {max_depth} at {node}")
            continue
        for rel in registry.relationships(node):
            if rel["type"] not in DECISION_RELATIONS:
                continue
            other = rel["target_id"] if rel["source_id"] == node else rel["source_id"]
            try:
                obj = registry.get_visible(other, access)
            except NotFound:
                hidden += 1
                continue
            edges.setdefault(
                _pair(rel), (rel["id"], rel["source_id"], rel["target_id"], rel["status"])
            )
            if other not in nodes:
                if len(nodes) >= max_nodes:
                    truncated.append(f"node limit {max_nodes}")
                    continue
                nodes[other] = {k: obj.get(k) for k in NODE_FIELDS}
                depth[other] = depth[node] + 1
                queue.append(other)
    return list(nodes.items()), list(edges.values()), hidden, sorted(set(truncated))


def _pair(rel):
    return pair_key(rel["source_id"], rel["target_id"], rel["type"]) or rel["id"]


def _shape(graph):
    return (
        list(graph["nodes"].items()),
        [(e["id"], e["source_id"], e["target_id"], e["status"]) for e in graph["edges"]],
        graph["hidden_links"],
        graph["truncated"],
    )


def _evidence_one_by_one(store, object_ids, access):
    out = {}
    for asked in dict.fromkeys(object_ids):
        try:
            obj = store.registry.get_visible(asked, access)
        except NotFound:
            continue
        oid = obj["id"]
        quotes = store._rows(
            f"SELECT {', '.join(QUOTE_COLS)} FROM registry_decision_evidence "
            "WHERE object_id = ? ORDER BY decision_revision, created_at, id",
            (oid,),
            QUOTE_COLS,
            access,
        )
        revisions = {}
        for quote in quotes:
            try:
                revisions[quote["evidence_id"]] = store.source_revision(
                    quote["evidence_id"], access
                )
            except NotFound:
                continue
        quotes = [q for q in quotes if q["evidence_id"] in revisions]
        out[asked] = {
            "object_id": oid,
            "legacy": not quotes,
            "legacy_projection": None if quotes else store.legacy_projection(obj),
            "quotes": quotes,
            "revisions": list(revisions.values()),
            "attributions": store.attributions(oid, list(revisions), access),
            "anchors": store._rows(
                f"SELECT {', '.join(ANCHOR_COLS)} FROM registry_anchor_evidence "
                "WHERE object_id = ? ORDER BY observed_commit, path, line_start",
                (oid,),
                ANCHOR_COLS,
                access,
            ),
        }
    return out


# ── the records ─────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def world(reg):
    """Loops, forks, a long chain, hidden and missing records, old ids and private words."""
    store = ProvenanceStore(reg)
    ids, evidence = [], []
    for n in range(24):
        oid, eid = _decision(
            reg,
            store,
            f"{REPO}#{100 + n}",
            f"We decided that sessions of kind {n} last {n + 1} full days for everyone.",
            path=PATH if n < 6 else None,
        )
        ids.append(oid)
        evidence.append(eid)
    d = ids
    links = [
        # A supersedes chain longer than the depth limit, from an anchored decision.
        *((d[n], d[n + 1], "supersedes") for n in range(5, 16)),
        # A loop, and the same pair linked from both ends.
        (d[0], d[1], "relates"),
        (d[1], d[2], "relates"),
        (d[2], d[0], "relates"),
        (d[0], d[1], "conflicts_with"),
        (d[1], d[0], "conflicts_with"),
        # A fork, and two decisions that replace the same one.
        (d[17], d[3], "supersedes"),
        (d[18], d[3], "supersedes"),
        (d[3], d[19], "corrects"),
        # Records this reader may not see, or that do not exist.
        (d[4], d[20], "relates"),
        (d[1], d[20], "constrains"),
        (d[4], "dec_00000000ffff", "relates"),
        # Not a decision relation.
        (d[4], d[21], "belongs_to"),
    ]
    for at, (source, target, type_) in enumerate(links):
        _link(reg, source, target, type_, at=float(at // 3), status="active")
    _hide(reg, d[20])
    _type_by(reg, d[2], TYPIST)
    _type_by(reg, d[7], TYPIST)
    _type_by(reg, d[17], "someone.else@example.com")
    # An anchor that still names the decision by an id it had before.
    reg.db.execute(
        "INSERT INTO registry_id_aliases (old_id, new_id, kind) VALUES (?, ?, 'decision')",
        ("reg_0000000000aa", d[22]),
    )
    store.add_anchor_evidence(
        "reg_0000000000aa",
        corpus_id=rp.CORPUS,
        repository=REPO,
        observed_commit="old2",
        path=PATH,
        qualified_name="logout",
        resolution_status="exact",
        evidence_id=evidence[22],
    )
    # Decisions that share evidence, evidence nobody here may read, and rows
    # about the decision mixed with rows about its evidence.
    store.add_decision_evidence(
        d[0], evidence[1], role="support", quote="We", start=0, end=2, corpus_id=rp.CORPUS
    )
    store.add_decision_evidence(
        d[3], evidence[23], role="support", quote="We", start=0, end=2, corpus_id=rp.CORPUS
    )
    reg.db.execute(
        "UPDATE registry_source_revisions SET corpus_id = 'closed' WHERE evidence_id IN (?, ?)",
        (evidence[23], evidence[19]),
    )
    for role in ("Author", "author", "approver", "importer", "source_account"):
        _attribute(store, evidence[0], d[0], role)
        _attribute(store, evidence[1], "", role)
    _attribute(store, evidence[1], d[1], "approver", corpus="closed")
    _attribute(store, evidence[1], d[23], "approver")
    # Pull request 7 states a decision that replaces an anchored one.
    stated, _ = _decision(reg, store, f"{REPO}#7", "We decided on one day only.")
    _link(reg, stated, d[0], "supersedes", at=9.0)
    return {"ids": d, "old": "reg_0000000000aa", "evidence": evidence}


# ── the same answers ────────────────────────────────────────────────────


@pytest.mark.parametrize("limits", [{}, {"max_nodes": 7}, {"max_nodes": 1}, {"max_depth": 2}])
def test_a_walk_by_levels_finds_what_a_walk_by_records_finds(reg, world, limits):
    d = world["ids"]
    starts = [sorted(d[:6]), [d[5]], [d[2], d[20], d[8]], [world["old"], d[22]], ["dec_none"], []]
    for start in starts:
        for access in (rp.reader(), _access.DENIED):
            graph = walk(reg, start, access, **limits)
            assert _shape(graph) == _walk_one_by_one(reg, start, access, **limits)
    assert walk(reg, sorted(d[:6]), rp.reader())["hidden_links"] == 3
    assert walk(reg, [d[5]], rp.reader())["truncated"] == [f"depth limit 8 at {d[13]}"]


@pytest.mark.parametrize("batch", [500, 2])
def test_batched_evidence_is_the_evidence_of_each_decision(reg, world, batch, monkeypatch):
    monkeypatch.setattr("mira.registry.provenance._IN_BATCH", batch)
    store = ProvenanceStore(reg)
    asked = [world["old"], *world["ids"], "dec_none"]
    for access in (rp.reader(), _access.DENIED):
        many = store.evidence_for_many(asked, access)
        assert list(many.items()) == list(_evidence_one_by_one(store, asked, access).items())
    many = store.evidence_for_many(asked, rp.reader())
    d = world["ids"]
    assert many[world["old"]] == many[d[22]]
    assert d[20] not in many
    assert many[d[19]]["legacy"] and many[d[19]]["legacy_projection"]
    assert {a["object_id"] for a in many[d[0]]["attributions"]} == {d[0], ""}
    alone = store.evidence_for(d[0], rp.reader())
    assert "versions" in alone and {**many[d[0]], "versions": alone["versions"]} == alone


async def test_whole_answers_match_the_one_by_one_reads_for_each_reader(reg, world, monkeypatch):
    async def answers() -> list[str]:
        service = QuestionService(reg, snapshot=snapshot())
        got = [
            service.decision_history(REPO, [PATH], [], rp.reader()),
            await service.explain_pr_decisions(REPO, 7, rp.reader()),
        ]
        return [
            json.dumps(mcp._present_for(reg, answer, actor), default=str)
            for answer in got
            for actor in READERS
        ]

    batched = await answers()

    def one_by_one(self, ids):
        found = {}
        for i in dict.fromkeys(ids):
            try:
                found[i] = self.get(i)
            except NotFound:
                continue
        return found

    monkeypatch.setattr(Registry, "_get_many", one_by_one)
    monkeypatch.setattr(ProvenanceStore, "evidence_for_many", _evidence_one_by_one)
    assert await answers() == batched
    # The typist reads their own words; the other reader does not.
    assert "sessions of kind 2 " in batched[0] and "sessions of kind 2 " not in batched[1]
    assert world["ids"][20] not in "".join(batched)


# ── the number of reads ─────────────────────────────────────────────────


def _reads(reg, monkeypatch, work) -> int:
    seen: list[str] = []
    execute = reg.db.execute
    with monkeypatch.context() as patch:
        patch.setattr(
            reg.db, "execute", lambda sql, params=(): (seen.append(sql), execute(sql, params))[1]
        )
        work()
    return len(seen)


def test_a_question_reads_as_often_for_forty_decisions_as_for_ten(reg, monkeypatch):
    store = ProvenanceStore(reg)
    counts = {}
    made = 0
    for size in (10, 40):
        while made < size:
            new, _ = _decision(
                reg, store, f"{REPO}#{made}", f"We decided on rule {made}.", path="src/app/rules.py"
            )
            old, _ = _decision(reg, store, f"{REPO}#o{made}", f"We decided on old rule {made}.")
            _link(reg, new, old, "supersedes", at=float(made))
            if made % 5 == 0:
                hidden, _ = _decision(reg, store, f"{REPO}#h{made}", f"Closed rule {made}.")
                _hide(reg, hidden)
                _link(reg, new, hidden, "relates", at=float(made))
            if made % 4 == 0:
                _type_by(reg, new, TYPIST)
            made += 1

        def ask(made: int = made) -> None:
            answer = QuestionService(reg).decision_history(
                REPO, ["src/app/rules.py"], [], rp.reader()
            )
            assert len(answer["graph"]["nodes"]) == 2 * made
            assert len(answer["citations"]) == 2 * made

        ask()
        counts[size] = _reads(reg, monkeypatch, ask)
    assert counts[10] == counts[40]
