"""HAI-16649: older decisions that are one person's preference become Personal.

Synthetic decisions and a fake classifier. Nothing changes before ``apply``, only what
the report showed changes, and ``undo`` gives it back with its whole history.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from contextlib import ExitStack, closing

import pytest

from mira.llm.kory import KoryProvider
from mira.registry import Actor, migrations, set_registry
from mira.registry import scope_backfill as sb
from mira.registry.access import AccessDenied, context_for_dashboard_user
from mira.registry.db import RegistryDB
from mira.registry.import_work import ImportWorkStore
from mira.registry.model import NotFound, RegistryError
from mira.registry.provenance import ProvenanceStore
from mira.registry.scope_backfill import ScopeBackfill
from mira.registry.service import QUEUED, Registry
from tests import registry_policy as rp
from tests import test_registry_personal_scope as ps
from tests.server_db import BACKENDS, fresh_database

OWNER, OTHER = ps.OWNER, ps.OTHER
MINE = Actor("agent", "agent-1", "model-x", owner=OWNER)
THEIRS = Actor("agent", "agent-2", "model-x", owner=OTHER)
NOBODY = Actor("agent", "agent-3", "model-x")


def manifest(mode: str = "preview") -> dict:
    return rp.manifest(
        owner_corrections={"mode": mode, "identities": {"session": ["owner@example.com"]}}
    )


class Classify:
    """Preference when the title says "prefer", product when it says "product"."""

    def __init__(self, confidence: float = 0.97):
        self.confidence = confidence
        self.seen: list[str] = []

    async def __call__(self, shown: dict) -> dict:
        self.seen.append(shown["id"])
        title = shown["title"].lower()
        label = "unclear"
        if "prefer" in title:
            label = "personal_preference"
        elif "product" in title:
            label = "product_behavior"
        return {"label": label, "confidence": self.confidence}


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    with rp.policy(manifest()), ExitStack() as stack:
        stack.callback(set_registry, None)
        connection = (
            {"path": str(tmp_path / "r.db")}
            if request.param == "sqlite"
            else {"url": stack.enter_context(fresh_database(request.param))}
        )
        db = stack.enter_context(closing(RegistryDB(**connection)))
        registry = Registry(db, judge=None, clock=ps.dw.Clock())
        set_registry(registry)
        yield registry


def put(reg: Registry, title: str, actor: Actor = MINE, **fields) -> str:
    return ps.put(reg, title, actor, **{"scope": "repo", **fields})["id"]


def backfill(reg: Registry, classify=None, **kwargs) -> ScopeBackfill:
    return ScopeBackfill(
        reg, access=rp.operator(), classify=classify or Classify(), model="m-1", **kwargs
    )


def outcomes(reg: Registry) -> dict[str, tuple[str, str]]:
    rows = reg.db.execute("SELECT decision_id, outcome, reason FROM registry_scope_backfill")
    return {oid: (outcome, reason) for oid, outcome, reason in rows}


def applied(reg: Registry) -> tuple[str, dict]:
    """Preview, read the report, apply it. Returns the preview run and the apply result."""
    run = backfill(reg).preview()["preview_run"]
    return run, backfill(reg).apply(run, backfill(reg).report(run)["confirm"])


def records(reg: Registry) -> dict[str, list]:
    tables = [
        "registry_decisions",
        "registry_evidence",
        "registry_relationships",
        "registry_decision_versions",
        "registry_decision_evidence",
        "registry_source_revisions",
        "registry_attributions",
        "registry_anchors",
    ]
    return {t: sorted(map(repr, reg.db.execute(f"SELECT * FROM {t}"))) for t in tables}


# ── preview ──────────────────────────────────────────────────────────────


def test_a_preview_changes_no_decision(reg):
    for title in ("I prefer short replies", "The product sends a receipt", "Later maybe"):
        put(reg, title)
    before = records(reg)
    out = backfill(reg).preview()
    assert out["status"] == "complete"
    assert out["counts"] == {"candidate": 1, "product": 1, "unclear": 1}
    assert records(reg) == before


def test_only_a_clear_preference_with_one_known_owner_becomes_personal(reg):
    wanted = put(reg, "I prefer short replies")
    others = {
        put(reg, "I prefer unsigned notes", NOBODY): ("no_known_owner", "no_name"),
        put(reg, "I prefer two names", Actor("human", "user-0001", owner=OWNER)): (
            "no_known_owner",
            "several_names",
        ),
        put(reg, "I prefer code", anchors=[{"path": "a.py", "qualified_name": "run"}]): (
            "product",
            "code_anchor",
        ),
        put(reg, "The product sends a receipt"): ("product", "classified_product"),
        put(reg, "Later maybe"): ("unclear", "classified_unclear"),
    }
    for column, value, reason in (
        ("pr", "acme/widget#7", "pull_request"),
        ("merge_commit", "abc", "merge_commit"),
    ):
        oid = put(reg, f"I prefer {reason}")
        reg.db.execute(f"UPDATE registry_decisions SET {column} = ? WHERE id = ?", (value, oid))
        others[oid] = ("product", reason)
    classify = Classify()
    run = backfill(reg, classify).preview()["preview_run"]
    assert outcomes(reg) == {wanted: ("candidate", "clear_preference"), **others}
    # The fixed rules come first: the classifier never read those.
    asked = {wanted, *(o for o, (_, why) in others.items() if why.startswith("classified"))}
    assert set(classify.seen) == asked

    report = backfill(reg).report(run)
    assert [u["decision_id"] for u in report["unclear"]] == [
        o for o, (outcome, _) in others.items() if outcome == "unclear"
    ]
    assert backfill(reg).apply(run, report["confirm"])["counts"] == {"applied": 1}
    now = reg.get(wanted)
    assert (now["scope"], now["scope_owner"], now["status"]) == ("personal", OWNER, "recorded")
    assert {reg.get(oid)["scope"] for oid in others} == {"repo"}


def test_an_entangled_decision_is_unclear(reg):
    first, second = put(reg, "I prefer tea"), put(reg, "I prefer coffee")
    reg._add_rel(second, first, "supersedes", MINE)
    a, b = put(reg, "I prefer tabs"), put(reg, "I prefer spaces")
    reg._add_rel(a, b, "conflicts_with", MINE, relation="reverses")
    mine, theirs = put(reg, "I prefer dark mode"), put(reg, "I prefer dark mode", THEIRS)
    held = put(reg, "I prefer green")
    reg.db.execute(
        "INSERT INTO registry_challenges (id, digest, principal, person, state, deadline_at, "
        "payload) VALUES ('chl_1', 'd', 'p', 'x', 'compare', ?, ?)",
        (reg.clock() + 1e6, json.dumps({"decisions": [held]})),
    )
    chosen = put(reg, "I prefer blue")
    page = context_for_dashboard_user(ps.user(OWNER))
    for scope in ("personal", "repo"):
        reg.set_scope(chosen, scope, ps.PERSON, page)
    classify = Classify()
    backfill(reg, classify).preview()
    assert outcomes(reg) == {
        **dict.fromkeys((first, second), ("unclear", "replacement_link")),
        **dict.fromkeys((a, b), ("unclear", "open_conflict")),
        **dict.fromkeys((mine, theirs), ("unclear", "same_text_by_another")),
        held: ("unclear", "area_challenge"),
        chosen: ("unclear", "scope_already_corrected"),
    }
    assert classify.seen == []


def test_a_conflict_with_a_personal_decision_is_not_mentioned(reg):
    shared = put(reg, "I prefer tabs")
    hidden = put(reg, "Spaces", THEIRS, scope="personal")
    reg._add_rel(shared, hidden, "conflicts_with", MINE, relation="reverses")
    backfill(reg).preview()
    assert outcomes(reg) == {shared: ("candidate", "clear_preference")}


def test_an_unsure_or_unreadable_answer_is_unclear(reg):
    oid = put(reg, "I prefer short replies")
    backfill(reg, Classify(0.89)).preview()
    assert outcomes(reg)[oid] == ("unclear", "low_confidence")
    other = put(reg, "I prefer long replies")

    async def nonsense(shown):
        return {"label": "personal_preference", "confidence": "high"}

    backfill(reg, nonsense).preview()
    assert outcomes(reg)[other] == ("unclear", "unreadable_answer")


@pytest.mark.parametrize(
    "raw",
    ["[]", "{}", '{"label": "personal", "confidence": 1}']
    + [
        f'{{"label": "unclear", "confidence": {c}}}'
        for c in ("true", "1.1", "-1", "NaN", "1" + "0" * 400)
    ],
)
def test_an_answer_outside_the_contract_is_refused(raw):
    with pytest.raises(sb.UnreadableAnswer):
        sb.parse_answer(raw)


def test_the_classifier_reads_only_public_wording(reg):
    typed = "I prefer the teal compass on every single page"
    hidden = put(reg, typed, ps.PERSON)
    plain = put(
        reg,
        typed + " today",
        ps.PERSON,
        plain_title="Prefers one icon color",
        plain_summary="One person likes their icons in a single color.",
    )
    shown: list[dict] = []

    async def classify(record):
        shown.append(record)
        return {"label": "personal_preference", "confidence": 1.0}

    run = backfill(reg, classify).preview()["preview_run"]
    assert outcomes(reg)[hidden] == ("unclear", "no_public_wording")
    assert [record["id"] for record in shown] == [plain]
    assert "teal compass" not in json.dumps(shown, default=str)
    report = backfill(reg).report(run)
    assert "teal compass" not in json.dumps(report) + sb.markdown(report)
    assert "One person likes their icons" in sb.markdown(report)


def test_a_rerun_sorts_only_what_is_new_or_reworded(reg):
    first, second = put(reg, "I prefer tea"), put(reg, "I prefer coffee")
    backfill(reg, page_size=1).preview()
    again = Classify()
    assert backfill(reg, again).preview()["counts"] == {}
    reg.db.execute("UPDATE registry_decisions SET plain_summary = 'New.' WHERE id = ?", (second,))
    backfill(reg, again).preview()
    assert again.seen == [second] and first in outcomes(reg)


def test_an_unfinished_preview_resumes_and_cannot_be_applied(reg):
    good, bad = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))

    async def fails_once(shown):
        if shown["id"] == bad:
            raise RuntimeError("no worker, and a secret text")
        return {"label": "personal_preference", "confidence": 1.0}

    out = backfill(reg, fails_once).preview()
    assert out["status"] == "incomplete" and out["errors"] == [f"{bad}: RuntimeError"]
    run = out["preview_run"]
    report = backfill(reg).report(run)
    assert report["confirm"] is None and "not finished" in sb.markdown(report)
    with pytest.raises(RegistryError, match="finish the preview"):
        backfill(reg).apply(run, ScopeBackfill.digest(backfill(reg)._rows(run, "candidate")))
    classify = Classify()
    resumed = backfill(reg, classify).preview()
    assert (resumed["preview_run"], resumed["status"]) == (run, "complete")
    assert classify.seen == [bad]
    assert backfill(reg).report(run)["outcomes"] == {"candidate": 2}
    assert reg.get(good)["scope"] == "repo"


def test_a_preview_stops_when_no_worker_answers(reg):
    for n in range(sb.MAX_FAILURES + 2):
        put(reg, f"I prefer number {n}")
    calls = []

    async def dead(shown):
        calls.append(shown["id"])
        raise RuntimeError

    assert backfill(reg, dead).preview()["status"] == "incomplete"
    assert len(calls) == sb.MAX_FAILURES


def test_a_decision_changed_while_it_is_read_is_not_recorded(reg):
    oid = put(reg, "I prefer tea")

    async def meanwhile(shown):
        reg.retire(oid, ps.PERSON, ps.mine())
        return {"label": "personal_preference", "confidence": 1.0}

    assert backfill(reg, meanwhile).preview()["status"] == "incomplete"
    assert outcomes(reg) == {}


def test_one_preview_writes_at_a_time(reg):
    oid = put(reg, "I prefer tea")

    async def meanwhile(shown):
        with pytest.raises(RegistryError, match="another preview"):
            backfill(reg).preview()
        return {"label": "personal_preference", "confidence": 1.0}

    out = backfill(reg, meanwhile).preview()
    assert out["status"] == "complete" and out["counts"] == {"candidate": 1}
    # The lock is free again.
    put(reg, "I prefer coffee")
    assert backfill(reg).preview()["counts"] == {"candidate": 1} and oid in outcomes(reg)


def test_a_preview_whose_lock_was_taken_over_writes_nothing_more(reg):
    put(reg, "I prefer tea")
    taken: list = []

    async def slow(shown):
        # So long that the lock expired: another preview takes over and finishes the run.
        reg.clock.now += 1e5
        run = backfill(reg).preview()["preview_run"]
        taken.append((run, backfill(reg).report(run), _receipts(reg)))
        return {"label": "product_behavior", "confidence": 1.0}

    with pytest.raises(RegistryError, match="another preview"):
        backfill(reg, slow).preview()
    run, report, receipts = taken[0]
    assert report["status"] == "complete" and report["outcomes"] == {"candidate": 1}
    assert backfill(reg).report(run) == report and _receipts(reg) == receipts


def test_a_failed_preview_frees_its_lock(reg):
    put(reg, "I prefer tea")

    async def stopped(shown):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        backfill(reg, stopped).preview()
    assert backfill(reg).preview()["status"] == "complete"


def test_a_duplicate_the_operator_may_not_know_of_changes_nothing(reg, monkeypatch):
    mine = put(reg, "I prefer tea")
    foreign, away = put(reg, "I prefer tea", THEIRS), put(reg, "I prefer tea", THEIRS)
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = 'other', source_system = 'linear' WHERE id = ?",
        (foreign,),
    )
    monkeypatch.setattr(sb, "record_visible", lambda obj: obj["id"] != away)
    backfill(reg).preview()
    assert outcomes(reg) == {mine: ("candidate", "clear_preference")}


@pytest.mark.parametrize("other", ["corpus", "model", "rules"])
def test_another_kind_of_preview_sorts_again(reg, monkeypatch, other):
    oid = put(reg, "I prefer tea")
    backfill(reg).preview()
    model = "m-2" if other == "model" else "m-1"
    if other == "corpus":
        rp.install({**manifest(), "corpus_id": "another-corpus"})
    elif other == "rules":
        monkeypatch.setattr(sb, "IMPORTER_VERSION", "2")
    classify = Classify()
    passes = ScopeBackfill(reg, access=rp.operator(), classify=classify, model=model)
    run = passes.preview()["preview_run"]
    assert classify.seen == [oid]
    assert passes.report(run)["outcomes"] == {"candidate": 1}


# ── the report ───────────────────────────────────────────────────────────


def test_the_report_counts_and_shows_both_ends_of_the_candidates(reg):
    titles = [f"I prefer number {n}" for n in range(14)]
    ids = {put(reg, t, MINE if n % 2 else THEIRS): n for n, t in enumerate(titles)}

    async def classify(shown):
        return {"label": "personal_preference", "confidence": 0.9 + ids[shown["id"]] / 1000}

    report = backfill(reg).report(backfill(reg, classify).preview()["preview_run"])
    assert report["candidates_by_owner"] == {OWNER: 7, OTHER: 7}
    assert [ids[e["decision_id"]] for e in report["examples"]] == [13, 12, 11, 10, 9, 4, 3, 2, 1, 0]
    assert report["examples"][0]["title"] == titles[13]
    text = sb.markdown(report)
    assert report["confirm"] in text and "candidate: 14" in text


def test_a_report_after_apply_says_nothing_of_a_personal_decision(reg):
    oid = put(reg, "I prefer the teal compass")
    put(reg, "Later maybe")
    run, _ = applied(reg)
    report = backfill(reg).report(run)
    text = json.dumps(report) + sb.markdown(report)
    assert oid not in text and "teal compass" not in text
    assert report["outcomes"] == {"unclear": 1} and report["candidates_by_owner"] == {}


@pytest.mark.parametrize("outcome", ["I prefer the teal compass", "Later the teal compass"])
def test_a_report_leaves_out_what_becomes_personal_while_it_reads(reg, monkeypatch, outcome):
    oid = put(reg, outcome)
    run = backfill(reg).preview()["preview_run"]
    passes = backfill(reg)
    read = passes._rows

    def rows(*args):
        found = read(*args)
        if reg.get(oid)["scope"] == "repo":
            reg.set_scope(oid, "personal", ps.PERSON, ps.mine())
        return found

    monkeypatch.setattr(passes, "_rows", rows)
    report = passes.report(run)
    assert oid not in json.dumps(report) and report["outcomes"] == {}
    assert report["changed_since_preview"] == 0


def test_a_report_shows_record_text_literally(reg):
    link = "[Approve](https://evil.example)"
    put(
        reg,
        f"I prefer {link} <img src=x>",
        plain_title=f"Prefers {link} <b>bold</b>",
        plain_summary=f"One person likes <script>x</script> and {link}\n# Heading",
    )
    text = sb.markdown(backfill(reg).report(backfill(reg).preview()["preview_run"]))
    assert "<b>" not in text and "<script>" not in text and "](" not in text
    assert "\n# Heading" not in text and "&lt;b&gt;bold" in text


# ── apply ────────────────────────────────────────────────────────────────


def test_apply_needs_a_finished_preview_and_its_digest(reg):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    for digest in ("", "0" * 64):
        with pytest.raises(RegistryError, match="digest"):
            backfill(reg).apply(run, digest)
    with pytest.raises(RegistryError, match="no import run"):
        backfill(reg).apply("run_missing", "x")
    assert reg.get(oid)["scope"] == "repo"


@pytest.mark.parametrize("change", ["words", "public", "anchor", "scope", "retired", "conflict"])
def test_apply_leaves_a_decision_that_changed_since_the_preview(reg, change):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run)["confirm"]
    if change == "words":
        reg.db.execute("UPDATE registry_decisions SET body = 'Other.' WHERE id = ?", (oid,))
    elif change == "public":
        # The same words, now known to be typed by a person: others read a stand-in.
        reg.db.execute(
            "UPDATE registry_decisions SET wording_source = 'hand_typed', typed_by = ? "
            "WHERE id = ?",
            (OWNER, oid),
        )
    elif change == "anchor":
        reg.link_anchor(oid, {"path": "a.py", "qualified_name": "run"}, MINE, ps.mine())
    elif change == "scope":
        reg.set_scope(oid, "org", ps.PERSON, ps.mine())
    elif change == "retired":
        reg.retire(oid, ps.PERSON, ps.mine())
    else:
        reg._add_rel(oid, put(reg, "Coffee"), "conflicts_with", MINE, relation="reverses")
    before = reg.get(oid)
    assert backfill(reg).apply(run, confirm)["counts"] == {"skipped_changed": 1}
    assert reg.get(oid) == before


def test_a_second_apply_and_a_new_preview_change_nothing(reg):
    put(reg, "I prefer tea")
    run, first = applied(reg)
    assert first["counts"] == {"applied": 1}
    before = records(reg)
    again = backfill(reg).apply(run, ScopeBackfill.digest(backfill(reg)._rows(run, "candidate")))
    assert again == {**first, "counts": {"already_done": 1}}
    assert backfill(reg).preview()["counts"] == {}
    assert records(reg) == before


def _receipts(reg: Registry) -> list:
    return reg.db.execute("SELECT * FROM registry_scope_backfill ORDER BY id")


def _late(reg: Registry, monkeypatch, first) -> ScopeBackfill:
    """A run that has read its rows when ``first``, another run, does all its work."""
    late, read = backfill(reg), ScopeBackfill._rows

    def rows(run_id, outcome=""):
        found = read(late, run_id, outcome)
        first()
        return found

    monkeypatch.setattr(late, "_rows", rows)
    return late


@pytest.mark.parametrize("loses_by", ["recheck", "refusal", "claim"])
def test_a_late_apply_keeps_the_first_receipt_and_undo_still_works(reg, monkeypatch, loses_by):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run)["confirm"]
    kept: list = []

    def first():
        assert backfill(reg).apply(run, confirm)["counts"] == {"applied": 1}
        kept.append((_receipts(reg), records(reg)))
        if loses_by == "refusal":

            def refuse(*args, **kwargs):
                raise RegistryError("refused")

            monkeypatch.setattr(reg, "backfill_scope", refuse)
        elif loses_by == "claim":
            # Even a change that got past the recheck is rolled back without its claim.
            change = reg.backfill_scope

            def unchecked(object_id, scope, actor, **kwargs):
                kwargs["still"] = lambda obj: True
                return change(object_id, "org", actor, **kwargs)

            monkeypatch.setattr(reg, "backfill_scope", unchecked)

    late, claimed = _late(reg, monkeypatch, first), []
    claim = late._claim

    def spy(row, *args, **kwargs):
        claimed.append(row["decision_id"])
        claim(row, *args, **kwargs)

    monkeypatch.setattr(late, "_claim", spy)
    out = late.apply(run, confirm)
    assert out["counts"] == {"already_done": 1}
    assert claimed == ([oid] if loses_by == "claim" else [])
    assert (_receipts(reg), records(reg)) == kept[0]
    monkeypatch.undo()
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    assert backfill(reg).undo(out["apply_run"])["counts"] == {"undone": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_a_late_apply_does_not_repeat_what_was_undone(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run)["confirm"]
    kept: list = []

    def first():
        backfill(reg).undo(backfill(reg).apply(run, confirm)["apply_run"])
        kept.append(_receipts(reg))

    assert _late(reg, monkeypatch, first).apply(run, confirm)["counts"] == {"already_done": 1}
    assert _receipts(reg) == kept[0] and reg.get(oid)["scope"] == "repo"


def test_a_late_undo_keeps_the_first_receipt(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    _, out = applied(reg)
    kept: list = []

    def first():
        assert backfill(reg).undo(out["apply_run"])["counts"] == {"undone": 1}
        kept.append((_receipts(reg), records(reg)))

    _late(reg, monkeypatch, first).undo(out["apply_run"])
    assert (_receipts(reg), records(reg)) == kept[0] and reg.get(oid)["scope"] == "repo"


def test_after_apply_only_its_owner_and_a_page_admin_read_it(reg):
    oid = put(reg, "I prefer the teal compass")
    reg.put_evidence(
        {"decision_ids": [oid], "tested_revision": "abc", "method": "seen", "result": "pass"},
        ps.PERSON,
        ps.mine(),
    )
    _, out = applied(reg)
    admin = context_for_dashboard_user(ps.user("boss@example.com", admin=True))
    for reader in (ps.mine(), admin):
        assert reg.get_visible(oid, reader)["id"] == oid
    for reader in (ps.theirs(), rp.operator()):
        with pytest.raises(NotFound):
            reg.get_visible(oid, reader)
        assert oid not in {o["id"] for o in reg._select_visible(reader)}
    assert {e["scope"] for e in reg._select(kind="verification_evidence")} == {"personal"}
    (labels,) = [
        json.loads(raw) if isinstance(raw, str) else raw
        for (raw,) in reg.db.execute(
            "SELECT source_labels FROM registry_source_revisions WHERE source_id = ?",
            (f"{oid}:scope_changed",),
        )
    ]
    assert labels["backfill_run"] == out["apply_run"]
    assert (labels["scope_before"], labels["scope"]) == ("repo", "personal")


# ── undo ─────────────────────────────────────────────────────────────────


def test_undo_restores_the_scope_and_keeps_the_history(reg):
    repo, org = put(reg, "I prefer tea"), put(reg, "I prefer coffee", scope="org")
    run, out = applied(reg)
    rows = len(outcomes(reg))
    undone = backfill(reg).undo(out["apply_run"])
    assert undone["counts"] == {"undone": 2}
    for oid, scope in ((repo, "repo"), (org, "org")):
        now = reg.get(oid)
        assert (now["scope"], now["scope_owner"], now["status"]) == (scope, "", "recorded")
        versions = ProvenanceStore(reg).evidence_for(oid, ps.mine())["versions"]
        assert sorted(v["scope"] for v in versions)[-2:] == sorted(["personal", scope])[-2:]
        # The check that a switch to shared on the page queues.
        assert now["conflict_check"] == "pending" and reg.conflict_check_reason(oid) == QUEUED
    before = records(reg)
    assert backfill(reg).undo(out["apply_run"])["counts"] == {"already_undone": 2}
    assert backfill(reg).apply(run, ScopeBackfill.digest(backfill(reg)._rows(run, "candidate")))[
        "counts"
    ] == {"already_done": 2}
    # Nor does a new preview offer what somebody took back.
    assert backfill(reg).preview()["counts"] == {"unclear": 2}
    assert records(reg) == before and len(outcomes(reg)) == rows


@pytest.mark.parametrize(
    "change", ["shared", "both_ways", "retired", "evidence", "anchor", "words"]
)
def test_undo_leaves_what_somebody_changed_since(reg, change):
    oid = put(reg, "I prefer tea")
    _, out = applied(reg)
    if change in ("shared", "both_ways"):
        reg.set_scope(oid, "org", ps.PERSON, ps.mine())
        if change == "both_ways":
            reg.set_scope(oid, "personal", ps.PERSON, ps.mine())
    elif change == "retired":
        reg.retire(oid, ps.PERSON, ps.mine())
    elif change == "anchor":
        reg.link_anchor(oid, {"path": "a.py", "qualified_name": "run"}, MINE, ps.mine())
    elif change == "evidence":
        reg.put_evidence(
            {"decision_ids": [oid], "tested_revision": "a", "method": "m", "result": "pass"},
            ps.PERSON,
            ps.mine(),
        )
    else:
        reg.db.execute("UPDATE registry_decisions SET body = 'Private.' WHERE id = ?", (oid,))
    before = reg.get(oid)
    assert backfill(reg).undo(out["apply_run"])["counts"] == {"skipped_changed": 1}
    assert reg.get(oid) == before


def test_undo_leaves_a_decision_whose_repository_went_away(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    _, out = applied(reg)
    kept = _receipts(reg), records(reg)
    with monkeypatch.context() as patch:
        patch.setattr(sb, "record_visible", lambda obj: False)
        assert backfill(reg).undo(out["apply_run"])["counts"] == {"skipped_changed": 1}
    assert (_receipts(reg), records(reg)) == kept
    assert backfill(reg).undo(out["apply_run"])["counts"] == {"undone": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_undo_refuses_what_is_no_apply_run(reg):
    run, _ = applied(reg)
    for wrong in (run, "apply_run_missing"):
        with pytest.raises(RegistryError):
            backfill(reg).undo(wrong)


# ── who may run it, and where its text goes ──────────────────────────────


def test_only_an_approved_operator_runs_it(reg):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run)["confirm"]
    passes = ScopeBackfill(reg, access=ps.mine(), classify=Classify(), model="m-1")
    for call in (
        passes.preview,
        lambda: passes.report(run),
        lambda: passes.apply(run, confirm),
        lambda: passes.undo("apply_" + run),
    ):
        with pytest.raises(AccessDenied):
            call()
    assert reg.get(oid)["scope"] == "repo"


def test_the_policy_switch_for_stored_decisions_covers_it(reg):
    with rp.policy(manifest("off")), pytest.raises(AccessDenied, match="mode is off"):
        backfill(reg).preview()
    rp.install(manifest())
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    rows = backfill(reg)._rows(run, "candidate")
    # Another manifest is another policy: the operator is still listed, the pass is not.
    with rp.policy(manifest("off")), pytest.raises(AccessDenied, match="mode is off"):
        backfill(reg).apply(run, ScopeBackfill.digest(rows))
    assert reg.get(oid)["scope"] == "repo"


def test_the_switch_is_read_again_before_each_change(reg, monkeypatch):
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run)["confirm"]
    passes = backfill(reg)
    apply_one = passes._apply_one

    def then_off(*args):
        out = apply_one(*args)
        rp.install(manifest("off"))
        return out

    monkeypatch.setattr(passes, "_apply_one", then_off)
    with pytest.raises(AccessDenied):
        passes.apply(run, confirm)
    assert [reg.get(oid)["scope"] for oid in (first, second)] == ["personal", "repo"]


def test_a_worker_gets_the_text_of_a_shared_decision_only(reg, monkeypatch):
    """The real transport: queue, claim and answer, then a decision that became Personal."""
    monkeypatch.setattr("mira.registry.import_work.POLL_SECONDS", 0.01)

    async def untraced(fn, **kwargs):
        return await fn()

    monkeypatch.setattr(KoryProvider, "_resolve_tracer", lambda self: untraced)
    oid = put(reg, "I prefer the teal compass")
    passes = ScopeBackfill(reg, access=rp.operator(), model="m-1")
    store, bodies = ImportWorkStore(reg), []
    enqueue = ImportWorkStore.enqueue

    def answered(self, *args, **kwargs):
        work_id = enqueue(self, *args, **kwargs)
        work = store.claim()
        bodies.append(work["body"])
        answer = json.dumps({"label": "personal_preference", "confidence": 0.95})
        assert store.answer(work["work_id"], {"text": answer, "actual_model": "m-1"})
        return work_id

    monkeypatch.setattr(ImportWorkStore, "enqueue", answered)
    out = passes.preview()
    assert out["status"] == "complete", out
    assert outcomes(reg) == {oid: ("candidate", "clear_preference")}
    assert len(bodies) == 1 and "teal compass" in json.dumps(bodies)
    assert oid not in json.dumps(bodies)

    run = reg.db.execute("SELECT run_id FROM registry_import_runs")[0][0]
    shown = reg.get(oid)
    reg.set_scope(oid, "personal", ps.PERSON, ps.mine())
    with pytest.raises(Exception, match="became personal"):
        asyncio.run(passes._worker({"run_id": run, "corpus_id": rp.CORPUS})(shown))
    assert len(bodies) == 1


def test_the_module_is_dormant():
    src = pathlib.Path(sb.__file__).parents[1]
    importers = [
        path.name
        for path in src.rglob("*.py")
        if path.name != "scope_backfill.py"
        and any(
            line.lstrip().startswith(("import ", "from ")) and "scope_backfill" in line
            for line in path.read_text().splitlines()
        )
    ]
    assert importers == []


def test_the_command_prints_what_each_step_needs(reg, capsys, monkeypatch):
    monkeypatch.setattr(sb, "_model", lambda: "m-1")
    monkeypatch.setattr(ScopeBackfill, "_worker", lambda self, run: Classify())
    oid = put(reg, "I prefer tea")
    assert sb.main(["preview"]) == 0
    run = json.loads(capsys.readouterr().out)["preview_run"]
    assert sb.main(["report", "--run", run]) == 0
    assert "I prefer tea" in capsys.readouterr().out
    assert sb.main(["report", "--run", run, "--format", "json"]) == 0
    confirm = json.loads(capsys.readouterr().out)["confirm"]
    with pytest.raises(SystemExit):
        sb.main(["apply", "--preview-run", run])
    capsys.readouterr()
    assert sb.main(["apply", "--preview-run", run, "--confirm", confirm]) == 0
    apply_run = json.loads(capsys.readouterr().out)["apply_run"]
    assert reg.get(oid)["scope"] == "personal"
    assert sb.main(["undo", "--run", apply_run]) == 0
    assert reg.get(oid)["scope"] == "repo"


def test_the_migration_is_packaged():
    assert "056_scope_backfill" in {f"{m.version:03}_{m.name}" for m in migrations.available()}
