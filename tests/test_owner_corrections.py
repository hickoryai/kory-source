"""Owner corrections: a later owner statement supersedes the earlier record it reverses."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager

import pytest

from mira.registry.access import AccessDenied
from mira.registry.attribution import Attribution, github_account, linear_actor
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB
from mira.registry.import_work import (
    CORRECTION_EXTRACTOR,
    CORRECTION_SYSTEM,
    ImportWorkStore,
    correction_stream,
)
from mira.registry.imports import ImportRuns
from mira.registry.model import Actor, RegistryError
from mira.registry.owner_corrections import OwnerCorrections, OwnerIdentity, preview_counts
from mira.registry.provenance import ProvenanceStore, SourceRevision
from mira.registry.service import Registry
from tests import registry_policy as rp

OWNER_EMAIL = "owner@example.com"
MATE_EMAIL = "mate@example.com"
OWNER_LINEAR = "lin-owner"
OWNER_GITHUB = "U_owner"
MATE_LINEAR = "lin-mate"
IMPORTER = Actor("agent", "history-import")


def manifest(mode: str = "apply", **identities) -> dict:
    return rp.manifest(
        session_subjects=[OWNER_EMAIL, MATE_EMAIL],
        owner_corrections={
            "mode": mode,
            "identities": identities
            or {"session": [OWNER_EMAIL], "linear": [OWNER_LINEAR], "github": [OWNER_GITHUB]},
        },
    )


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    with rp.policy(manifest()):
        registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
        yield registry
        registry.db.close()


def _session_run(reg, subject: str) -> str:
    run = ImportRuns(reg).start(
        rp.operator(),
        source_system="session_history",
        stream=f"session:{subject}",
        importer="session_history",
        importer_version="1",
        scope={"subject": subject},
    )
    return run["run_id"]


def imported(
    reg,
    text: str,
    *,
    source: str,
    at: float,
    who: str = "",
    author_kind: str = "human",
    status: str = "recorded",
    ticket: str = "HAI-1",
    verified: bool = True,
    tier: str | None = None,
) -> dict:
    """A claim stored the way an importer stores it: object, statement evidence, account."""
    obj = reg._blank("decision", IMPORTER)
    obj.update(
        title=text,
        body=text,
        status=status,
        author_kind=author_kind,
        corpus_id=rp.CORPUS,
        policy_version="test-1",
        source_system=source,
        source_id=f"{source}:{text}",
        ticket=ticket,
        decided_at=at,
        authority_tier=tier
        if tier is not None
        else ("explicit_human" if author_kind == "human" else "agent_authored"),
    )
    obj = reg._write(obj, insert=True)
    store = ProvenanceStore(reg)
    run_id = _session_run(reg, who) if source == "kory_code_session" else ""
    eid, _ = store.record_revision(
        SourceRevision(source, "comment", f"{source}:{text}", text, source_created_at=at),
        corpus=rp.CORPUS_TAG,
        run_id=run_id,
    )
    store.add_decision_evidence(
        obj["id"], eid, role="statement", quote=text, start=0, end=len(text), corpus_id=rp.CORPUS
    )
    if source == "linear":
        user = {"email": f"{who}@example.com", "app": False}
        if verified:
            user["id"] = who
        account = linear_actor(eid, {"user": user})[0]
        store.record_attributions([account], corpus_id=rp.CORPUS)
    elif source == "github":
        user = {"login": who, "type": "User"}
        if verified:
            user["node_id"] = who
        store.record_attributions([github_account(eid, user)], corpus_id=rp.CORPUS)
    elif source == "kory_code_session":
        author = Attribution("decision_author", eid)
        author.set("actor_kind", "human", "stated", pointer="event.origin")
        store.record_attributions([author], corpus_id=rp.CORPUS)
    return reg.get(obj["id"])


class Judge:
    """Reverses whenever the new text says "not"; records every call."""

    def __init__(self, relation: str = "reverses", confidence: float = 0.95):
        self.calls: list[tuple[str, str]] = []
        self.relation = relation
        self.confidence = confidence

    async def __call__(self, new: dict, existing: dict) -> dict:
        self.calls.append((new["id"], existing["id"]))
        if " not " not in f" {new['body']} ":
            return {"relation": "none", "new_clause": "", "existing_clause": "", "confidence": 0.9}
        return {
            "relation": self.relation,
            "new_clause": new["body"],
            "existing_clause": existing["body"],
            "confidence": self.confidence,
        }


def run(reg, judge, **kwargs):
    return OwnerCorrections(reg, access=rp.operator(), judge=judge, model="m-1", **kwargs).run(
        apply=True
    )


def test_owner_correction_from_another_source_supersedes_with_no_click(reg):
    earlier = imported(
        reg,
        "Deploy on Fridays.",
        source="kory_code_session",
        who=OWNER_EMAIL,
        at=100,
        status="recorded",
    )
    later = imported(reg, "Do not deploy on Fridays.", source="linear", who=OWNER_LINEAR, at=200)
    out = run(reg, Judge())
    assert out["status"] == "complete"
    old = reg.get(earlier["id"])
    assert old["status"] == "superseded"
    rels = reg.relationships(later["id"], direction="out", type="supersedes")
    assert [(r["target_id"], r["status"]) for r in rels] == [(earlier["id"], "active")]
    # Nothing is deleted: the evidence stays, and the chain still shows it.
    assert (
        reg.db.execute(
            "SELECT COUNT(*) FROM registry_decision_evidence WHERE object_id = ?", (earlier["id"],)
        )[0][0]
        == 1
    )
    assert [r["id"] for r in reg.chain(later["id"], rp.reader())] == [earlier["id"], later["id"]]
    live = reg.live_set("deploy Fridays", access=rp.reader())
    assert earlier["id"] not in {m["id"] for g in live["groups"] for m in g["members"]}
    assert earlier["id"] not in {
        r["id"] for r in reg.search("deploy Fridays", match="any", access=rp.reader())
    }
    assert preview_counts(reg, rp.CORPUS) == {"apply": {"superseded": 1}}


def test_a_github_owner_correction_supersedes_an_earlier_agent_record(reg):
    agent = imported(
        reg,
        "Cache tokens for a day.",
        source="linear",
        who=OWNER_LINEAR,
        at=100,
        author_kind="agent",
    )
    later = imported(reg, "Do not cache tokens.", source="github", who=OWNER_GITHUB, at=200)
    run(reg, Judge())
    old = reg.get(agent["id"])
    assert (old["status"], old["status_reason"]) == ("superseded", "superseded")
    assert reg.get(later["id"])["status"] == "recorded"


def test_a_teammates_record_gets_a_conflict_link_not_a_retirement(reg):
    mate = imported(
        reg, "Use queue A.", source="linear", who=MATE_LINEAR, at=100, status="recorded"
    )
    later = imported(reg, "Do not use queue A.", source="linear", who=OWNER_LINEAR, at=200)
    run(reg, Judge())
    assert reg.get(mate["id"])["status"] == "recorded"
    [rel] = reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert (rel["target_id"], rel["status"], rel["relation"]) == (
        mate["id"],
        "active",
        "reverses",
    )
    assert not reg.relationships(later["id"], direction="out", type="supersedes")


@pytest.mark.parametrize(
    "later",
    [
        {"who": MATE_LINEAR},  # a teammate is not the owner
        {"who": OWNER_LINEAR, "author_kind": "agent"},  # agent-marked text on the owner's account
        {"who": OWNER_LINEAR, "verified": False},  # no stated account id
        {"who": "Owner Name"},  # a display name never maps to the owner
    ],
    ids=["non_owner", "agent_marked", "unverified", "display_name"],
)
def test_only_verified_owner_text_supersedes(reg, later):
    earlier = imported(
        reg, "Ship weekly.", source="kory_code_session", who=OWNER_EMAIL, at=100, status="recorded"
    )
    agent = imported(
        reg, "Ship daily.", source="linear", who=OWNER_LINEAR, at=50, author_kind="agent"
    )
    text = imported(reg, "Do not ship weekly.", source="linear", at=200, **later)
    judge = Judge()
    run(reg, judge)
    assert reg.get(earlier["id"])["status"] == "recorded"
    assert reg.get(agent["id"])["status"] == "recorded"
    assert text["id"] not in {new for new, _ in judge.calls}


def test_an_earlier_record_never_supersedes_a_later_one(reg):
    later = imported(reg, "Keep logs 30 days.", source="linear", who=MATE_LINEAR, at=300)
    imported(reg, "Do not keep logs.", source="linear", who=OWNER_LINEAR, at=100)
    run(reg, Judge())
    assert reg.get(later["id"])["status"] == "recorded"


def test_order_is_when_the_source_said_it_not_when_a_person_acted_on_it(reg):
    # The Linear record was said first and acted on by a person afterwards.
    first = imported(reg, "Do not shard the index.", source="linear", who=OWNER_LINEAR, at=100)
    row = reg.get(first["id"])  # a person acted on it after a later record was said
    row["decided_at"] = reg.clock()
    reg._write(row)
    assert reg.get(first["id"])["decided_at"] > 200
    second = imported(reg, "Shard the index.", source="github", who=OWNER_GITHUB, at=200)
    judge = Judge()
    run(reg, judge)
    # Only the later text is judged against the earlier one, never the reverse.
    assert judge.calls == [(second["id"], first["id"])]
    assert reg.get(first["id"])["status"] == "recorded"


def test_narrows_and_low_confidence_reversals_change_nothing(reg):
    earlier = imported(
        reg,
        "Retry three times.",
        source="kory_code_session",
        who=OWNER_EMAIL,
        at=100,
        status="recorded",
    )
    imported(reg, "Do not retry writes.", source="linear", who=OWNER_LINEAR, at=200)
    run(reg, Judge(relation="narrows"))
    assert reg.get(earlier["id"])["status"] == "recorded"
    assert preview_counts(reg, rp.CORPUS) == {"apply": {"below_threshold": 1}}


def test_preview_records_outcomes_and_changes_no_record(reg):
    rp.install(manifest("preview"))
    earlier = imported(
        reg,
        "Pin the base image.",
        source="kory_code_session",
        who=OWNER_EMAIL,
        at=100,
        status="recorded",
    )
    later = imported(reg, "Do not pin the base image.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()
    run(reg, judge)
    run(reg, judge)  # A rerun does not judge the same pair again.
    assert len(judge.calls) == 1
    assert reg.get(earlier["id"])["status"] == "recorded"
    assert not reg.relationships(later["id"], direction="out")
    assert preview_counts(reg, rp.CORPUS) == {"preview": {"superseded": 1}}


def test_off_mode_does_nothing_and_admits_no_work(reg):
    rp.install(manifest("off"))
    imported(reg, "Pin the base image.", source="kory_code_session", who=OWNER_EMAIL, at=100)
    judge = Judge()
    assert run(reg, judge)["mode"] == "off"
    assert judge.calls == []


def test_the_pass_pages_and_estimates_without_judging(reg):
    for n in range(3):
        imported(
            reg,
            f"Rule {n} holds.",
            source="kory_code_session",
            who=OWNER_EMAIL,
            at=n + 1,
            status="recorded",
        )
    imported(reg, "Rule 1 also holds.", source="linear", who=OWNER_LINEAR, at=10)
    passes = OwnerCorrections(reg, access=rp.operator(), judge=Judge(), model="m-1", page_size=1)
    assert passes.estimate()["owner_records"] == 4
    out = passes.run(apply=True)
    assert out["coverage"]["owner_records"] == 4
    # Each later record is judged against every earlier one on the ticket: 0+1+2+3.
    assert out["coverage"]["pairs_none"] == 6


def test_owner_identity_reads_ids_from_policy_only(reg):
    from mira.registry.access import current_policy

    identity = OwnerIdentity(reg, current_policy())
    owner = imported(reg, "A.", source="github", who=OWNER_GITHUB, at=1)
    named = imported(reg, "B.", source="github", who="owner", at=1, verified=True)
    assert identity.is_owner(owner) and not identity.is_owner(named)


def _correction_run(reg) -> dict:
    return ImportRuns(reg).start(
        rp.operator(),
        source_system=CORRECTION_SYSTEM,
        stream=correction_stream(rp.CORPUS),
        importer="owner_corrections",
        importer_version="1",
        scope={},
        extractor=CORRECTION_EXTRACTOR,
        extractor_model="m-1",
    )


def test_the_correction_run_uses_the_existing_worker_admission(reg):
    store, work_id, pair = _queued_pair(reg)
    claimed = store.claim()
    assert claimed and claimed["work_id"].startswith(work_id)
    rp.install(manifest("off"))
    assert not store.admitted(store.get(work_id))
    body = {"prompt": "judge", "model": "m-1", "timeout_seconds": 10}
    with pytest.raises(AccessDenied):
        store.enqueue(store.get(work_id)["run_id"], rp.CORPUS, body, time.time() + 100, pair)


def _queued_pair(reg) -> tuple[ImportWorkStore, str, list[str]]:
    """Work for a worker that holds the text of two shared decisions."""
    pair = [
        imported(reg, text, source="linear", who=OWNER_LINEAR, at=at)["id"]
        for text, at in (("Cache tokens.", 100), ("Do not cache tokens.", 200))
    ]
    body = {"prompt": "Cache tokens.", "model": "m-1", "timeout_seconds": 10}
    store, run_id = ImportWorkStore(reg), _correction_run(reg)["run_id"]
    return store, store.enqueue(run_id, rp.CORPUS, body, time.time() + 100, pair), pair


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("leased_before", [False, True])
def test_a_worker_gets_no_queued_text_of_a_decision_made_personal(reg, which, leased_before):
    store, work_id, pair = _queued_pair(reg)
    if leased_before:
        claimed = store.claim()
        assert claimed["body"]["prompt"] == "Cache tokens."
        assert not set(pair) & set(str(claimed).split("'"))  # The ids stay in the service.
        reg.db.execute("UPDATE registry_import_work SET lease_until = 1")
    _make_personal(reg, pair[which])
    assert store.claim() is None
    row = store.get(work_id)
    assert (row["state"], row["error_code"]) == ("failed", "became_personal")
    assert row["body_json"] == '{"model": "m-1"}'
    assert store.claim() is None


def _while_waiting(reg, monkeypatch, change) -> None:
    """``change`` happens while the next claim waits for the decisions' locks."""
    locks = reg._object_locks

    @contextmanager
    def slow(ids):
        with locks(ids):
            change()
            yield

    monkeypatch.setattr(reg, "_object_locks", slow)


def test_a_claim_does_not_revive_work_whose_waiter_ended(reg, monkeypatch):
    store, work_id, _ = _queued_pair(reg)
    ended = "UPDATE registry_import_work SET state = 'failed', error_code = 'waiter_ended'"
    _while_waiting(reg, monkeypatch, lambda: reg.db.execute(ended))
    assert store.claim() is None
    row = store.get(work_id)
    assert (row["state"], row["error_code"], row["attempt"]) == ("failed", "waiter_ended", 0)


def test_text_made_personal_is_erased_also_when_its_waiter_ended(reg, monkeypatch):
    store, work_id, pair = _queued_pair(reg)

    def both():
        reg.db.execute(
            "UPDATE registry_import_work SET state = 'failed', error_code = 'waiter_ended'"
        )
        _make_personal(reg, pair[0])

    _while_waiting(reg, monkeypatch, both)
    assert store.claim() is None
    row = store.get(work_id)
    assert (row["state"], row["error_code"]) == ("failed", "waiter_ended")
    assert row["body_json"] == '{"model": "m-1"}'


def test_a_refused_retry_keeps_nothing_of_the_first_answer(reg):
    store, work_id, pair = _queued_pair(reg)
    assert store.answer(store.claim()["work_id"], {"error": "timeout", "detail": "slow seat"})
    assert store.get(work_id)["state"] == "pending"
    _make_personal(reg, pair[0])
    assert store.claim() is None
    row = store.get(work_id)
    assert (row["error_code"], row["result_json"]) == ("became_personal", "{}")


def test_a_claim_that_meets_a_held_decision_leaves_the_work_for_later(reg, monkeypatch):
    store, work_id, _ = _queued_pair(reg)

    def held():
        raise RegistryBusy

    with monkeypatch.context() as patch:
        _while_waiting(reg, patch, held)
        assert store.claim() is None
    assert (store.get(work_id)["state"], store.get(work_id)["attempt"]) == ("pending", 0)
    assert store.claim()["work_id"] == f"{work_id}:1"


def test_a_claim_reads_the_admission_after_its_wait(reg, monkeypatch):
    store, work_id, _ = _queued_pair(reg)
    _while_waiting(reg, monkeypatch, lambda: rp.install(manifest("off")))
    assert store.claim() is None
    assert store.get(work_id)["attempt"] == 0


def test_a_correction_queued_without_its_decisions_is_refused(reg):
    """As an older release queued it. Nothing tells whether its text may still go out."""
    store, run_id = ImportWorkStore(reg), _correction_run(reg)["run_id"]
    body = {"prompt": "Cache tokens.", "model": "m-1", "timeout_seconds": 10}
    work_id = store.enqueue(run_id, rp.CORPUS, body, time.time() + 100)
    assert store.claim() is None
    row = store.get(work_id)
    assert (row["state"], row["error_code"]) == ("failed", "decisions_unknown")
    assert "Cache" not in row["body_json"]


def test_the_waiter_is_told_that_a_decision_became_personal(reg):
    from mira.llm.kory import RouterTransportError

    store, _, pair = _queued_pair(reg)
    reg.db.execute("DELETE FROM registry_import_work")
    [(run_id,)] = reg.db.execute(
        "SELECT run_id FROM registry_import_runs WHERE source_system = ?", (CORRECTION_SYSTEM,)
    )
    body = {"prompt": "Cache tokens.", "model": "m-1", "timeout_seconds": 10}
    ask = store.transport(run_id, rp.CORPUS, lambda: time.monotonic() + 100, pair)

    async def waits():
        waiter = asyncio.create_task(ask({"timeout": 10, "body": body}))
        await asyncio.sleep(0.05)
        _make_personal(reg, pair[0])
        assert store.claim() is None
        await waiter

    with pytest.raises(RouterTransportError, match="became_personal"):
        asyncio.run(waits())


def test_the_wait_for_a_decisions_lock_counts_against_the_import_deadline(reg, monkeypatch):
    from mira.llm.kory import RouterTransportError

    store, _, pair = _queued_pair(reg)
    reg.db.execute("DELETE FROM registry_import_work")
    end, locks = [time.monotonic() + 100], reg._object_locks

    @contextmanager
    def slow(ids):
        with locks(ids):
            end[0] = time.monotonic() - 1  # The deadline passed during the wait.
            yield

    monkeypatch.setattr(reg, "_object_locks", slow)
    [(run_id,)] = reg.db.execute(
        "SELECT run_id FROM registry_import_runs WHERE source_system = ?", (CORRECTION_SYSTEM,)
    )
    ask = store.transport(run_id, rp.CORPUS, lambda: end[0], pair)
    body = {"prompt": "Cache tokens.", "model": "m-1", "timeout_seconds": 10}
    with pytest.raises(RouterTransportError):
        asyncio.run(ask({"timeout": 10, "body": body}))
    [(deadline, attempt)] = reg.db.execute("SELECT deadline_at, attempt FROM registry_import_work")
    assert deadline <= time.time() and attempt == 0
    assert store.claim() is None


@pytest.mark.parametrize("author_kind", ["", "unknown"])
def test_a_record_of_unknown_author_gets_a_conflict_link_not_a_retirement(reg, author_kind):
    unknown = imported(
        reg,
        "Use region east.",
        source="linear",
        who=MATE_LINEAR,
        at=100,
        author_kind=author_kind,
    )
    later = imported(reg, "Do not use region east.", source="linear", who=OWNER_LINEAR, at=200)
    run(reg, Judge())
    assert reg.get(unknown["id"])["status"] == "recorded"
    [rel] = reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert (rel["target_id"], rel["status"]) == (unknown["id"], "active")
    assert not reg.relationships(later["id"], direction="out", type="supersedes")


def test_the_preview_report_counts_narrows_and_widens_apart(reg):
    from mira.registry.owner_corrections import relation_counts

    rp.install(manifest("preview"))
    for n, relation in enumerate(("narrows", "widens")):
        imported(
            reg,
            f"Allow {relation}.",
            source="kory_code_session",
            who=OWNER_EMAIL,
            at=1,
            status="recorded",
            ticket=f"T-{n}",
        )
        imported(
            reg,
            f"Do not allow {relation}.",
            source="linear",
            who=OWNER_LINEAR,
            at=2,
            ticket=f"T-{n}",
        )
    judge = Judge()

    async def by_text(new, existing):
        judge.relation = "narrows" if "narrows" in new["body"] else "widens"
        return await Judge.__call__(judge, new, existing)

    run(reg, by_text)
    assert relation_counts(reg, rp.CORPUS) == {"preview": {"narrows_at_0.8": 1, "widens_at_0.8": 1}}
    assert preview_counts(reg, rp.CORPUS) == {"preview": {"below_threshold": 2}}


def test_a_teammates_human_record_with_a_bot_tier_is_not_retired(reg):
    mate = imported(
        reg, "Use queue B.", source="linear", who=MATE_LINEAR, at=100, tier="agent_authored"
    )
    later = imported(reg, "Do not use queue B.", source="linear", who=OWNER_LINEAR, at=200)
    run(reg, Judge())
    assert reg.get(mate["id"])["status"] == "recorded"
    [rel] = reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert (rel["target_id"], rel["status"]) == (mate["id"], "active")
    assert not reg.relationships(later["id"], direction="out", type="supersedes")


def test_a_failed_judge_call_is_retried_by_the_next_run(reg):
    earlier = imported(
        reg,
        "Keep backups.",
        source="kory_code_session",
        who=OWNER_EMAIL,
        at=100,
        status="recorded",
    )
    imported(reg, "Do not keep backups.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()
    failed = []

    async def flaky(new, existing):
        if not failed:
            failed.append(True)
            raise RuntimeError("seat timeout")
        return await judge(new, existing)

    assert run(reg, flaky)["status"] == "incomplete"
    assert reg.get(earlier["id"])["status"] == "recorded"
    assert run(reg, flaky)["status"] == "complete"
    assert len(judge.calls) == 1
    assert reg.get(earlier["id"])["status"] == "superseded"


def _flat(reg, new):
    return [c["id"] for chunk in reg.live_candidate_chunks(new) for c in chunk]


def test_ticket_candidates_are_every_live_claim_only(reg, monkeypatch):
    from mira.registry import service

    monkeypatch.setattr(service, "CANDIDATE_CHUNK", 2)
    live = [
        imported(reg, f"Live rule {n}.", source="linear", who=MATE_LINEAR, at=1) for n in range(5)
    ]
    for n in range(7):
        imported(reg, f"Old rule {n}.", source="linear", who=MATE_LINEAR, at=1, status="rejected")
    new = imported(reg, "Do not apply the live rules.", source="linear", who=OWNER_LINEAR, at=2)
    found = _flat(reg, new)
    # Every live claim, each once, in chunks; no rejected record and no cap.
    assert sorted(found) == sorted(c["id"] for c in live)


def test_inactive_path_records_never_hide_a_ticket_claim(reg, monkeypatch):
    from mira.registry import service

    monkeypatch.setattr(service, "CANDIDATE_CHUNK", 2)
    rejected = [
        imported(
            reg,
            f"Old path rule {n}.",
            source="linear",
            who=MATE_LINEAR,
            at=1,
            status="rejected",
            ticket="HAI-9",
        )["id"]
        for n in range(9)
    ]
    live = imported(reg, "Ticket rule.", source="linear", who=MATE_LINEAR, at=1)
    new = imported(reg, "Do not apply the ticket rule.", source="linear", who=OWNER_LINEAR, at=2)
    anchor = {"repo": "acme/app", "path": "app.py", "qualified_name": ""}
    monkeypatch.setattr(reg, "anchors", lambda oid: [anchor] if oid == new["id"] else [])
    monkeypatch.setattr(reg, "objects_on_paths", lambda *a, **k: [*rejected, live["id"]])
    assert _flat(reg, new) == [live["id"]]


def test_every_earlier_candidate_is_judged_with_no_cap(reg, monkeypatch):
    from mira.registry import service

    monkeypatch.setattr(service, "CANDIDATE_CHUNK", 3)
    earlier = {
        imported(
            reg, f"Agent rule {n}.", source="linear", who=OWNER_LINEAR, at=100, author_kind="agent"
        )["id"]
        for n in range(20)
    }
    imported(reg, "Rotate keys weekly.", source="linear", who=MATE_LINEAR, at=300)
    new = imported(reg, "Do not apply agent rules.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()
    run(reg, judge)
    # All twenty earlier records are judged and superseded; the later one is never judged.
    assert {old for nid, old in judge.calls if nid == new["id"]} == earlier
    assert {reg.get(oid)["status"] for oid in earlier} == {"superseded"}


def test_judged_pairs_and_source_times_are_one_lookup_per_chunk(reg, monkeypatch):
    from mira.registry import service

    monkeypatch.setattr(service, "CANDIDATE_CHUNK", 5)
    for n in range(20):
        imported(reg, f"Rule {n}.", source="linear", who=MATE_LINEAR, at=100)
    new = imported(reg, "Do not apply the rules.", source="linear", who=OWNER_LINEAR, at=200)
    chunks = len(list(reg.live_candidate_chunks(new)))
    assert 4 <= chunks < 20
    execute = reg.db.execute
    sql: list[str] = []

    def counting(statement, params=()):
        sql.append(statement)
        return execute(statement, params)

    monkeypatch.setattr(reg.db, "execute", counting)
    oc = OwnerCorrections(reg, access=rp.operator(), judge=Judge(), model="m-1")
    batches = list(oc.pair_batches(new, "apply"))
    assert sum(len(b) for b in batches) == 20
    judged = [s for s in sql if "FROM registry_owner_corrections" in s]
    said = [s for s in sql if "MIN(s.source_created_at)" in s]
    assert len(judged) == chunks  # One per chunk, never one per candidate.
    assert len(said) == chunks + 1  # The new record once, then one per chunk.


def test_a_judge_failure_is_rejudged_after_a_later_page_raises(reg, monkeypatch):
    first = imported(
        reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200, ticket="HAI-1"
    )
    second = imported(
        reg, "Do not shard logs.", source="linear", who=OWNER_LINEAR, at=200, ticket="HAI-2"
    )
    first, second = sorted((first, second), key=lambda r: r["id"])  # page order
    old_first = imported(
        reg,
        "Cache tokens.",
        source="github",
        who=OWNER_GITHUB,
        at=100,
        author_kind="agent",
        ticket=first["ticket"],
    )
    judge = Judge()
    calls = []

    async def flaky(new, existing):
        calls.append(new["id"])
        if new["id"] == first["id"] and len(calls) == 1:
            raise RuntimeError("seat timeout")
        return await judge(new, existing)

    batches = OwnerCorrections.pair_batches

    def explode(self, new, mode, counts=None):
        if new["id"] == second["id"]:
            raise RegistryError("page 2 failed")
        return batches(self, new, mode, counts)

    monkeypatch.setattr(OwnerCorrections, "pair_batches", explode)
    with pytest.raises(RegistryError):
        run(reg, flaky, page_size=1)
    assert reg.get(old_first["id"])["status"] == "recorded"
    monkeypatch.setattr(OwnerCorrections, "pair_batches", batches)
    run(reg, flaky, page_size=1)
    # The page-1 pair whose judge call failed is judged again, not skipped.
    assert (first["id"], old_first["id"]) in judge.calls
    assert reg.get(old_first["id"])["status"] == "superseded"


def test_one_statement_from_another_account_is_not_the_owners(reg):
    earlier = imported(
        reg, "Cache tokens.", source="linear", who=OWNER_LINEAR, at=100, author_kind="agent"
    )
    later = imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    store = ProvenanceStore(reg)
    eid, _ = store.record_revision(
        SourceRevision("linear", "comment", "linear:other", "Do not cache.", source_created_at=150),
        corpus=rp.CORPUS_TAG,
    )
    store.add_decision_evidence(
        later["id"], eid, role="statement", quote="Do not", start=0, end=6, corpus_id=rp.CORPUS
    )
    policy = rp.operator()
    from mira.registry.access import require_import

    assert not OwnerIdentity(reg, require_import(policy)).is_owner(reg.get(later["id"]))
    judge = Judge()
    run(reg, judge)
    assert judge.calls == []
    assert reg.get(earlier["id"])["status"] == "recorded"


def test_acting_on_an_older_session_record_never_makes_it_later(reg):
    session = imported(reg, "Shard the index.", source="kory_code_session", who=OWNER_EMAIL, at=100)
    row = reg.get(session["id"])  # a person acted on it after a later record was said
    row["decided_at"] = reg.clock()
    reg._write(row)
    assert reg.get(session["id"])["decided_at"] > 200
    linear = imported(reg, "Do not shard the index.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()
    run(reg, judge)
    assert judge.calls == [(linear["id"], session["id"])]
    assert reg.get(session["id"])["status"] == "superseded"
    assert reg.get(linear["id"])["status"] == "recorded"


def test_a_record_that_changes_author_while_judged_is_not_retired(reg):
    agent = imported(
        reg, "Cache tokens.", source="linear", who=MATE_LINEAR, at=100, author_kind="agent"
    )
    later = imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()

    async def becomes_human(new, existing):
        # A re-import while the judge runs says a person wrote it after all.
        reg.db.execute(
            "UPDATE registry_decisions SET author_kind = 'human' WHERE id = ?", (existing["id"],)
        )
        return await judge(new, existing)

    run(reg, becomes_human)
    assert reg.get(agent["id"])["status"] == "recorded"
    assert not reg.relationships(later["id"], direction="out", type="supersedes")
    assert preview_counts(reg, rp.CORPUS) == {}  # Not recorded: the next run judges it again.
    run(reg, judge)
    [rel] = reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert (rel["target_id"], rel["status"]) == (agent["id"], "active")


def _make_personal(reg, object_id: str) -> None:
    reg.db.execute(
        "UPDATE registry_decisions SET scope = 'personal', scope_owner = ? WHERE id = ?",
        (OWNER_EMAIL, object_id),
    )


@pytest.mark.parametrize("which", ["new", "old"])
@pytest.mark.parametrize("mode", ["apply", "preview"])
@pytest.mark.parametrize("author_kind", ["agent", "human"])
def test_a_record_made_personal_while_judged_changes_nothing(reg, which, mode, author_kind):
    rp.install(manifest(mode))
    old = imported(
        reg, "Cache tokens.", source="linear", who=MATE_LINEAR, at=100, author_kind=author_kind
    )
    new = imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()

    async def becomes_personal(later, existing):
        _make_personal(reg, {"new": new, "old": old}[which]["id"])
        return await judge(later, existing)

    run(reg, becomes_personal)
    assert len(judge.calls) == 1
    assert reg.get(old["id"])["status"] == "recorded"
    assert not reg.relationships(new["id"], direction="out")
    assert preview_counts(reg, rp.CORPUS) == {}
    run(reg, judge)
    assert len(judge.calls) == 1  # The next run does not read it.


def test_a_record_made_personal_after_its_page_was_read_is_not_judged(reg, monkeypatch):
    imported(reg, "Cache tokens.", source="linear", who=OWNER_LINEAR, at=100)
    new = imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    pages = OwnerCorrections._pages

    def then_personal(self, *args):
        for page in pages(self, *args):
            _make_personal(reg, new["id"])
            yield page

    monkeypatch.setattr(OwnerCorrections, "_pages", then_personal)
    judge = Judge()
    run(reg, judge)
    assert not judge.calls


def test_a_refused_conflict_link_is_recorded_and_the_pass_goes_on(reg, monkeypatch):
    mate = imported(
        reg, "Use queue A.", source="linear", who=MATE_LINEAR, at=100, status="recorded"
    )
    agent = imported(
        reg, "Use queue B.", source="linear", who=OWNER_LINEAR, at=100, author_kind="agent"
    )
    later = imported(reg, "Do not use queues A or B.", source="linear", who=OWNER_LINEAR, at=200)
    add_rel = reg._add_rel

    def refuse(source, target, type, *args, **kwargs):
        if type == "conflicts_with":
            raise RegistryError("cycle")
        return add_rel(source, target, type, *args, **kwargs)

    monkeypatch.setattr(reg, "_add_rel", refuse)
    assert run(reg, Judge())["status"] == "complete"
    assert reg.get(mate["id"])["status"] == "recorded"
    assert not reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert reg.get(agent["id"])["status"] == "superseded"
    assert preview_counts(reg, rp.CORPUS) == {"apply": {"refused": 1, "superseded": 1}}


def test_a_policy_change_while_judging_stops_the_batch_before_any_write(reg):
    agent = imported(
        reg, "Cache tokens.", source="linear", who=MATE_LINEAR, at=100, author_kind="agent"
    )
    mate = imported(reg, "Cache keys.", source="linear", who=MATE_LINEAR, at=100)
    imported(reg, "Do not cache tokens or keys.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()

    async def switch_to_preview(new, existing):
        rp.install(manifest("preview"))
        return await judge(new, existing)

    with pytest.raises(AccessDenied):
        run(reg, switch_to_preview)
    assert reg.get(agent["id"])["status"] == "recorded"
    assert not reg.relationships(agent["id"], direction="in")
    assert not reg.relationships(mate["id"], direction="in")
    assert preview_counts(reg, rp.CORPUS) == {}


def test_a_policy_change_is_checked_inside_the_write_boundary(reg, monkeypatch):
    """Even if a new manifest kept its hash, a new mode stops the batch."""
    from mira.registry import owner_corrections as oc

    agent = imported(
        reg, "Cache tokens.", source="linear", who=MATE_LINEAR, at=100, author_kind="agent"
    )
    imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()
    real = oc.require_import
    calls = []

    def preview_after_start(ctx):
        policy = real(ctx)
        calls.append(1)
        return (
            policy
            if len(calls) < 2
            else oc.CorpusPolicy(**{**policy.__dict__, "owner_corrections": "preview"})
        )

    monkeypatch.setattr(oc, "require_import", preview_after_start)
    with pytest.raises(AccessDenied):
        run(reg, judge)
    assert judge.calls  # judged, then refused to write
    assert reg.get(agent["id"])["status"] == "recorded"
    assert preview_counts(reg, rp.CORPUS) == {}


def test_a_conflict_link_waits_for_records_edited_while_judged(reg):
    mate = imported(reg, "Use queue A.", source="linear", who=MATE_LINEAR, at=100)
    later = imported(reg, "Do not use queue A.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()

    async def edits(new, existing):
        reg.db.execute(
            "UPDATE registry_decisions SET body = 'Use queue A for jobs.', "
            "decision_revision = decision_revision + 1 WHERE id = ?",
            (existing["id"],),
        )
        return await judge(new, existing)

    run(reg, edits)
    assert not reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert preview_counts(reg, rp.CORPUS) == {}  # Not recorded: judged again next run.
    run(reg, judge)
    [rel] = reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert rel["target_id"] == mate["id"]
    assert rel["existing_clause"] == "Use queue A for jobs."


def test_a_conflict_link_is_not_proposed_against_a_record_that_stopped_holding(reg):
    mate = imported(reg, "Use queue A.", source="linear", who=MATE_LINEAR, at=100)
    later = imported(reg, "Do not use queue A.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()

    async def rejects(new, existing):
        reg.db.execute(
            "UPDATE registry_decisions SET status = 'rejected' WHERE id = ?", (mate["id"],)
        )
        return await judge(new, existing)

    run(reg, rejects)
    assert not reg.relationships(later["id"], direction="out", type="conflicts_with")
    assert preview_counts(reg, rp.CORPUS) == {"apply": {"stale": 1}}


@pytest.mark.parametrize("undated", ["owner", "earlier"])
def test_an_undated_import_never_decides_which_came_first(reg, undated):
    agent = imported(
        reg,
        "Cache tokens.",
        source="linear",
        who=MATE_LINEAR,
        at=0 if undated == "earlier" else 100,
        author_kind="agent",
    )
    imported(
        reg,
        "Do not cache tokens.",
        source="linear",
        who=OWNER_LINEAR,
        at=0 if undated == "owner" else 200,
    )
    judge = Judge()
    out = run(reg, judge)
    assert judge.calls == []
    assert reg.get(agent["id"])["status"] == "recorded"
    assert out["coverage"]["pairs_undated"] == 1
    oc = OwnerCorrections(reg, access=rp.operator(), judge=judge, model="m-1")
    assert oc.estimate()["pairs_undated"] == 1


def test_a_registry_native_record_is_dated_by_when_it_was_stored(reg):
    native = reg._blank("decision", Actor("agent", "claude"))
    native.update(
        title="Cache tokens.",
        body="Cache tokens.",
        author_kind="agent",
        corpus_id=rp.CORPUS,
        ticket="HAI-1",
        created_at=100,
    )
    native = reg._write(native, insert=True)
    later = imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    judge = Judge()
    run(reg, judge)
    assert judge.calls == [(later["id"], native["id"])]
    assert reg.get(native["id"])["status"] == "superseded"


def test_a_changed_pair_is_rejudged_after_a_later_page_raises(reg, monkeypatch):
    first = imported(
        reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200, ticket="HAI-1"
    )
    second = imported(
        reg, "Do not shard logs.", source="linear", who=OWNER_LINEAR, at=200, ticket="HAI-2"
    )
    first, second = sorted((first, second), key=lambda r: r["id"])  # page order
    old_first = imported(
        reg,
        "Cache tokens.",
        source="github",
        who=OWNER_GITHUB,
        at=100,
        author_kind="agent",
        ticket=first["ticket"],
    )
    judge = Judge()
    edited = []

    async def edits_once(new, existing):
        if not edited:
            edited.append(existing["id"])
            reg.db.execute(
                "UPDATE registry_decisions SET decision_revision = decision_revision + 1 "
                "WHERE id = ?",
                (existing["id"],),
            )
        return await judge(new, existing)

    batches = OwnerCorrections.pair_batches

    def explode(self, new, mode, counts=None):
        if new["id"] == second["id"]:
            raise RegistryError("page 2 failed")
        return batches(self, new, mode, counts)

    monkeypatch.setattr(OwnerCorrections, "pair_batches", explode)
    with pytest.raises(RegistryError):
        run(reg, edits_once, page_size=1)
    assert reg.get(old_first["id"])["status"] == "recorded"
    monkeypatch.setattr(OwnerCorrections, "pair_batches", batches)
    run(reg, edits_once, page_size=1)
    # The pair that changed on page 1 is judged again at its new revision.
    assert judge.calls.count((first["id"], old_first["id"])) == 2
    assert reg.get(old_first["id"])["status"] == "superseded"


def test_the_judge_provider_gets_the_kory_timeout_and_no_retries(reg, monkeypatch):
    import mira.llm.kory as kory

    seen = {}

    class Capture:
        def __init__(self, config, **kwargs):
            seen["config"] = config
            raise RuntimeError("stop here")

    monkeypatch.setattr(kory, "KoryProvider", Capture)
    oc = OwnerCorrections(reg, access=rp.operator(), model="m-1")
    judge = oc._transport_judge({"run_id": "run_x", "corpus_id": rp.CORPUS})
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(judge({"id": "dec_1"}, {"id": "dec_2"}))
    config = seen["config"]
    assert (config.provider, config.model) == ("kory", "m-1")
    assert (config.kory_timeout_seconds, config.kory_max_retries) == (300, 0)


def test_an_incomplete_run_fails_the_invoking_job(reg, monkeypatch, capsys):
    from mira.registry import owner_corrections as oc

    monkeypatch.setattr("mira.registry.get_registry", lambda: reg)
    for status, code in (("incomplete", 1), ("complete", 0)):
        monkeypatch.setattr(
            oc.OwnerCorrections, "run", lambda self, apply=False, s=status: {"status": s}
        )
        assert oc.main(["run", "--apply"]) == code
        assert f'"status": "{status}"' in capsys.readouterr().out


def test_a_run_resumes_only_under_the_same_policy_version(reg):
    imported(reg, "Cache tokens.", source="linear", who=MATE_LINEAR, at=100, author_kind="agent")
    imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)

    async def fails(new, existing):
        raise RuntimeError("seat timeout")

    first = run(reg, fails)
    assert first["status"] == "incomplete"
    data = manifest()
    data["policy_version"] = "test-2"
    rp.install(data)
    second = run(reg, Judge())
    assert second["run_id"] != first["run_id"]
    assert second["status"] == "complete"


def test_candidates_from_overlapping_sources_are_yielded_once_and_live_only(reg):
    concept = reg._blank("concept", IMPORTER)
    concept.update(title="tokens", body="tokens", corpus_id=rp.CORPUS)
    concept = reg._write(concept, insert=True)
    new = imported(reg, "Do not cache tokens.", source="linear", who=OWNER_LINEAR, at=200)
    same_ticket = imported(reg, "Cache tokens.", source="linear", who=MATE_LINEAR, at=100)
    other = imported(
        reg, "Cache tokens daily.", source="linear", who=MATE_LINEAR, at=100, ticket="HAI-9"
    )
    gone = imported(
        reg, "Tokens live forever.", source="linear", who=MATE_LINEAR, at=100, ticket="HAI-9"
    )
    reg.db.execute("UPDATE registry_decisions SET status = 'rejected' WHERE id = ?", (gone["id"],))
    for oid in (new["id"], same_ticket["id"], other["id"], gone["id"]):
        reg._add_rel(oid, concept["id"], "belongs_to", IMPORTER, status="active")
    ids = [o["id"] for chunk in reg.live_candidate_chunks(new) for o in chunk]
    assert sorted(ids) == sorted([same_ticket["id"], other["id"]])
