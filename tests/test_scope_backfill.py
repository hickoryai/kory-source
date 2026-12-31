"""HAI-16649: older decisions that are one person's preference become Personal.

Synthetic decisions and a fake classifier. Nothing changes before ``apply``, only what
the owner approved changes, and ``undo`` gives it back with its whole history.
"""

from __future__ import annotations

import json
import pathlib
import threading
from contextlib import ExitStack, closing

import pytest

from mira.registry import Actor, scope_report, set_registry
from mira.registry import scope_backfill as sb
from mira.registry.access import AccessDenied, context_for_dashboard_user
from mira.registry.db import RegistryDB
from mira.registry.decision_backfill import set_plain
from mira.registry.model import Forbidden, NotFound, RegistryError
from mira.registry.provenance import ProvenanceStore
from mira.registry.scope_approval import apply_text, digest, undo_text
from mira.registry.scope_backfill import ScopeBackfill
from mira.registry.service import QUEUED, Registry
from tests import registry_policy as rp
from tests import test_registry_personal_scope as ps
from tests.server_db import BACKENDS, fresh_database

OWNER, OTHER = ps.OWNER, ps.OTHER
MINE = Actor("agent", "agent-1", "model-x", owner=OWNER)
THEIRS = Actor("agent", "agent-2", "model-x", owner=OTHER)
NOBODY = Actor("agent", "agent-3", "model-x")


class Classify:
    """Preference when the title says "prefer", product when it says "product"."""

    def __init__(self, confidence: float = 0.97):
        self.confidence = confidence
        self.seen: list[str] = []

    def __call__(self, shown: dict) -> dict:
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
    with rp.policy(rp.manifest()), ExitStack() as stack:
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
    return ScopeBackfill(reg, access=rp.operator(), classify=classify or Classify(), **kwargs)


def outcomes(preview: dict) -> dict[str, tuple[str, str]]:
    return {row["decision_id"]: (row["outcome"], row["reason"]) for row in preview["rows"]}


def says(reg: Registry, title: str, who: str = OWNER) -> str:
    """The go-ahead that ``who`` typed, as a decision of their own."""
    return put(reg, title, Actor("human", who, owner=who), scope="personal")


def approve(reg: Registry, preview: dict, who: str = OWNER) -> tuple[dict, str]:
    """What ``apply`` needs, once ``who`` read their report and said yes."""
    return preview, says(reg, backfill(reg).report(preview, who)["approve_with"], who)


def applied(reg: Registry) -> dict:
    return backfill(reg).apply(*approve(reg, backfill(reg).preview()))


def undo(reg: Registry, run: str, who: str = OWNER) -> dict:
    return backfill(reg).undo(run, says(reg, undo_text(run), who))["counts"]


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
        "registry_import_runs",
        "registry_import_work",
        "registry_sync_state",
        "registry_scope_backfill",
        "registry_write_keys",
    ]
    return {t: sorted(map(repr, reg.db.execute(f"SELECT * FROM {t}"))) for t in tables}


# ── preview ──────────────────────────────────────────────────────────────


def test_a_preview_changes_and_stores_nothing(reg):
    for title in ("I prefer short replies", "The product sends a receipt", "Later maybe"):
        put(reg, title)
    before = records(reg)
    out = backfill(reg).preview()
    assert out["unanswered"] == 0
    assert sorted(row["outcome"] for row in out["rows"]) == ["candidate", "product", "unclear"]
    assert "short replies" not in json.dumps(out)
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
    preview = backfill(reg, classify).preview()
    assert outcomes(preview) == {wanted: ("candidate", "clear_preference"), **others}
    # The fixed rules come first: the classifier never read those.
    asked = {wanted, *(o for o, (_, why) in others.items() if why.startswith("classified"))}
    assert set(classify.seen) == asked

    report = backfill(reg).report(preview)
    assert [u["decision_id"] for u in report["unclear"]] == [
        o for o, (outcome, _) in others.items() if outcome == "unclear"
    ]
    assert backfill(reg).apply(*approve(reg, preview))["counts"] == {"applied": 1}
    now = reg.get(wanted)
    assert (now["scope"], now["scope_owner"], now["status"]) == ("personal", OWNER, "recorded")
    assert {reg.get(oid)["scope"] for oid in others} == {"repo"}


def test_imported_history_stays_shared(reg):
    """Everyone who may read it keeps it, so it is not even asked about."""
    kept = put(reg, "I prefer tea")
    foreign, session = put(reg, "I prefer coffee"), put(reg, "I prefer cocoa")
    for oid, corpus, system in ((foreign, rp.CORPUS, "linear"), (session, "", "session")):
        reg.db.execute(
            "UPDATE registry_decisions SET corpus_id = ?, source_system = ? WHERE id = ?",
            (corpus, system, oid),
        )
    classify = Classify()
    assert outcomes(backfill(reg, classify).preview()) == {kept: ("candidate", "clear_preference")}
    assert classify.seen == [kept]
    # Nor does a file that names it change it.
    preview = backfill(reg).preview()
    preview["rows"][0]["decision_id"] = foreign
    approval = says(reg, apply_text(digest(preview["rows"])))
    assert backfill(reg).apply(preview, approval)["counts"] == {"skipped_changed": 1}
    # The registry refuses it whatever its caller tests.
    for oid in (foreign, session):
        rows = [{**preview["rows"][0], "decision_id": oid}]
        approval = says(reg, apply_text(digest(rows)))
        assert not reg.backfill_scope(oid, rows, approval, sb.ACTOR, still=lambda obj: True)
        assert reg.get(oid)["scope"] == "repo"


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
    assert outcomes(backfill(reg, classify).preview()) == {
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
    assert outcomes(backfill(reg).preview()) == {shared: ("candidate", "clear_preference")}


def test_an_unsure_or_unreadable_answer_is_unclear(reg):
    oid = put(reg, "I prefer short replies")
    preview = backfill(reg, Classify(0.89)).preview()
    assert outcomes(preview)[oid] == ("unclear", "low_confidence")
    wrong = {"label": "personal_preference", "confidence": "high"}
    preview = backfill(reg, lambda shown: wrong).preview()
    assert outcomes(preview)[oid] == ("unclear", "unreadable_answer")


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

    def classify(record):
        shown.append(record)
        return {"label": "personal_preference", "confidence": 1.0}

    preview = backfill(reg, classify).preview()
    assert outcomes(preview)[hidden] == ("unclear", "no_public_wording")
    assert [record["id"] for record in shown] == [plain]
    assert "teal compass" not in json.dumps(shown, default=str)
    report = backfill(reg).report(preview)
    assert "teal compass" not in json.dumps(report) + sb.markdown(report)
    assert "One person likes their icons" in sb.markdown(report)


def test_the_questions_are_public_wording_and_their_answers_sort(reg):
    asked = put(reg, "I prefer the teal compass")
    put(reg, "I prefer code", anchors=[{"path": "a.py", "qualified_name": "run"}])
    put(reg, "I prefer the coral lantern", ps.PERSON)
    put(reg, "I prefer the ivory anchor", scope="personal")
    before = records(reg)
    questions: list[dict] = []

    def emit(question):
        # Its lock is held, so it cannot become Personal before it is out.
        assert reg.db.in_transaction
        questions.append(question)

    assert backfill(reg, sb._no_answer).questions(emit) == 1
    (question,) = questions
    assert question["decision_id"] == asked and "teal compass" in question["text"]

    answer = {**question, "label": "personal_preference", "confidence": 0.95}
    stale = backfill(reg, sb.answers([json.dumps({**answer, "shown": "0" * 64})])).preview()
    assert stale["unanswered"] == 1 and asked not in outcomes(stale)
    report = backfill(reg).report(stale, OWNER)
    assert report["approve_with"] is None
    assert "1 decisions have no answer" in sb.markdown(backfill(reg).report(stale))
    with pytest.raises(RegistryError, match="finish the preview"):
        backfill(reg).apply(stale, "dec_any")

    given = backfill(reg, sb.answers([json.dumps(answer), "\n"]))
    preview = given.preview()
    assert preview["unanswered"] == 0
    assert outcomes(preview)[asked] == ("candidate", "clear_preference")
    assert given.questions(emit) == 0 and records(reg) == before
    for wrong in ("no json", "[]", "{}"):
        with pytest.raises(RegistryError, match="names no question"):
            sb.answers([wrong])


def test_the_same_public_wording_by_another_is_found_whatever_was_typed(reg):
    plain = {"plain_title": "Prefers one icon color", "plain_summary": "One color for icons."}
    typed = [
        put(reg, f"I prefer {words}", Actor("human", who, owner=who), **plain)
        for words, who in (("teal icons all over", OWNER), ("my icons in one hue", OTHER))
    ]
    assert outcomes(backfill(reg).preview()) == dict.fromkeys(
        typed, ("unclear", "same_text_by_another")
    )


def test_the_same_hidden_wording_by_another_is_not_told(reg):
    for who, title in ((OWNER, "Prefers one icon color"), (OTHER, "Likes quiet icons")):
        put(
            reg,
            "I prefer teal icons all over",
            Actor("human", who, owner=who),
            plain_title=title,
            plain_summary=f"{title}, that is all.",
        )
    # Both without any public wording share only a stand-in, which says nothing.
    for who in (OWNER, OTHER):
        put(reg, "Keep the coral lantern lit", Actor("human", who, owner=who))
    found = outcomes(backfill(reg).preview())
    assert "same_text_by_another" not in {reason for _, reason in found.values()}


def test_a_duplicate_the_operator_may_not_know_of_changes_nothing(reg, monkeypatch):
    mine = put(reg, "I prefer tea")
    foreign, away = put(reg, "I prefer tea", THEIRS), put(reg, "I prefer tea", THEIRS)
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = 'other', source_system = 'linear' WHERE id = ?",
        (foreign,),
    )
    monkeypatch.setattr(sb, "record_visible", lambda obj: obj["id"] != away)
    assert outcomes(backfill(reg).preview()) == {mine: ("candidate", "clear_preference")}


def test_an_imported_decision_of_the_corpus_counts_as_a_duplicate(reg):
    mine, imported = put(reg, "I prefer tea"), put(reg, "I prefer tea", THEIRS)
    reg.db.execute(
        "UPDATE registry_decisions SET corpus_id = ?, source_system = 'linear' WHERE id = ?",
        (rp.CORPUS, imported),
    )
    assert outcomes(backfill(reg).preview()) == {mine: ("unclear", "same_text_by_another")}


def test_a_preview_reads_the_corpus_once_however_many_pages(reg, monkeypatch):
    for n in range(5):
        put(reg, f"I prefer number {n}")
    loads, load = [], sb._PublicTexts.load
    monkeypatch.setattr(sb._PublicTexts, "load", lambda self: (loads.append(1), load(self)))
    assert len(backfill(reg, page_size=2).preview()["rows"]) == 5
    assert len(loads) == 1


@pytest.mark.parametrize(
    "raw", ["", "[]", "{}", '{"version": 1, "corpus_id": "c", "unanswered": 0, "rows": [{}]}']
)
def test_a_file_that_is_no_preview_is_refused(raw):
    with pytest.raises(RegistryError, match="no scope backfill preview"):
        sb.load_preview(raw)


def test_a_preview_of_other_rules_or_another_corpus_is_refused(reg):
    put(reg, "I prefer tea")
    preview = backfill(reg).preview()
    assert sb.load_preview(json.dumps(preview)) == preview
    for wrong in ({"version": 2}, {"rows": preview["rows"] * 2}):
        with pytest.raises(RegistryError):
            sb.load_preview(json.dumps({**preview, **wrong}))
    with pytest.raises(RegistryError, match="another corpus"):
        backfill(reg).report({**preview, "corpus_id": "other"})


# ── the report ───────────────────────────────────────────────────────────


def test_the_report_counts_and_shows_both_ends_of_the_candidates(reg):
    titles = [f"I prefer number {n}" for n in range(14)]
    ids = {put(reg, t, MINE if n % 2 else THEIRS): n for n, t in enumerate(titles)}

    def classify(shown):
        return {"label": "personal_preference", "confidence": 0.9 + ids[shown["id"]] / 1000}

    report = backfill(reg).report(backfill(reg, classify).preview())
    assert report["candidates_by_owner"] == {OWNER: 7, OTHER: 7}
    assert [ids[e["decision_id"]] for e in report["examples"]] == [13, 12, 11, 10, 9, 4, 3, 2, 1, 0]
    assert report["examples"][0]["title"] == titles[13]
    text = sb.markdown(report)
    assert report["approve_with"] is None and "candidate: 14" in text
    assert "For the operator only" in text


def test_an_owner_reads_only_their_own_decisions(reg):
    """What is sent to one candidate owner names nobody else, and nothing of theirs."""
    ids: dict[str, dict[str, str]] = {}
    for actor, words in ((MINE, "teal compass"), (THEIRS, "coral lantern")):
        ids[actor.owner] = {
            "candidate": put(reg, f"I prefer the {words}", actor),
            "unclear": put(reg, f"Later the {words}", actor),
            "product": put(reg, f"The product has a {words}", actor),
        }
    ids[""] = {"no_known_owner": put(reg, "I prefer the ivory anchor", NOBODY)}
    preview = backfill(reg).preview()
    whole = backfill(reg).report(preview)
    assert whole["outcomes"]["candidate"] == 2 and whole["approve_with"] is None
    digests = set()
    for who, foreign in ((OWNER, (OTHER, "coral lantern")), (OTHER, (OWNER, "teal compass"))):
        report = backfill(reg).report(preview, who)
        text = json.dumps(report) + sb.markdown(report)
        others = {oid for owner, found in ids.items() if owner != who for oid in found.values()}
        for word in (*foreign, sb._literal(foreign[0]), "ivory anchor", *others):
            assert word not in text
        assert report["outcomes"] == {"candidate": 1, "unclear": 1, "product": 1}
        assert sum(report["reasons"].values()) == 3
        assert report["candidates_by_owner"] == {who: 1}
        assert [e["decision_id"] for e in report["examples"]] == [ids[who]["candidate"]]
        assert [u["decision_id"] for u in report["unclear"]] == [ids[who]["unclear"]]
        # Its digest is of exactly what this person can authorize.
        own = [r for r in preview["rows"] if (r["owner"], r["outcome"]) == (who, "candidate")]
        assert report["approve_with"] == apply_text(digest(own))
        digests.add(digest(own))
        assert backfill(reg).apply(*approve(reg, preview, who))["counts"] == {"applied": 1}
    assert len(digests) == 2
    nobody = backfill(reg).report(preview, "someone@example.com")
    assert nobody["outcomes"] == {} and nobody["approve_with"] is None
    for empty in ("", " "):
        with pytest.raises(RegistryError, match="names nobody"):
            backfill(reg).report(preview, empty)


def test_a_report_after_apply_says_nothing_of_a_personal_decision(reg):
    oid = put(reg, "I prefer the teal compass")
    put(reg, "Later maybe")
    waits = put(reg, "I prefer tea", THEIRS)
    preview = backfill(reg).preview()
    assert backfill(reg).apply(*approve(reg, preview))["counts"] == {"applied": 1}
    report = backfill(reg).report(preview)
    text = json.dumps(report) + sb.markdown(report)
    assert oid not in text and "teal compass" not in text
    assert report["outcomes"] == {"unclear": 1, "candidate": 1} and waits in text


def test_a_report_leaves_out_what_becomes_personal_while_it_reads_the_rest(reg, monkeypatch):
    monkeypatch.setattr(scope_report, "_REPORT_CHUNK", 1)
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    preview = backfill(reg).preview()
    passes = backfill(reg)
    read = reg._get_many

    def meanwhile(ids):
        ids = list(ids)
        if ids == [second] and reg.get(first)["scope"] == "repo":
            reg.set_scope(first, "personal", ps.PERSON, ps.mine())
        return read(ids)

    monkeypatch.setattr(reg, "_get_many", meanwhile)
    with passes.reporting(preview) as report:
        # The locks that a scope change needs are held until it is printed.
        assert reg.db.in_transaction
        assert first not in json.dumps(report)
        assert [item["decision_id"] for item in report["examples"]] == [second]
        assert report["outcomes"] == {"candidate": 1}


def test_a_report_shows_record_text_literally(reg):
    link = "[Approve](https://evil.example)"
    put(
        reg,
        f"I prefer {link} <img src=x>",
        plain_title=f"Prefers {link} <b>bold</b>",
        plain_summary=f"One person likes <script>x</script> and {link}\n# Heading",
    )
    text = sb.markdown(backfill(reg).report(backfill(reg).preview()))
    assert "<b>" not in text and "<script>" not in text and "](" not in text
    assert "\n# Heading" not in text and "&lt;b&gt;bold" in text


@pytest.mark.parametrize("change", ["personal", "words"])
def test_an_owner_approves_only_what_their_report_counts(reg, change):
    gone, kept = put(reg, "I prefer tea"), put(reg, "I prefer coffee")
    preview = backfill(reg).preview()
    if change == "personal":
        reg.set_scope(gone, "personal", ps.PERSON, ps.mine())
    else:
        reg.db.execute("UPDATE registry_decisions SET body = 'Other.' WHERE id = ?", (gone,))
    report = backfill(reg).report(preview, OWNER)
    assert report["outcomes"] == {"candidate": 1} and report["approve_with"] is None
    assert "out of date" in sb.markdown(report)
    # A new preview has only what is left.
    preview = backfill(reg).preview()
    assert outcomes(preview).get(kept) == ("candidate", "clear_preference")
    if change == "personal":
        assert backfill(reg).apply(*approve(reg, preview))["counts"] == {"applied": 1}


# ── apply ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("change", ["words", "public", "anchor", "scope", "retired", "conflict"])
def test_apply_leaves_a_decision_that_changed_since_the_preview(reg, change):
    oid = put(reg, "I prefer tea")
    approved = approve(reg, backfill(reg).preview())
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
    assert backfill(reg).apply(*approved)["counts"] == {"skipped_changed": 1}
    assert reg.get(oid) == before


def test_apply_sees_the_same_text_recorded_since_without_reading_everything(reg, monkeypatch):
    for n in range(6):
        put(reg, f"I prefer number {n}")
    first, *_, last = sorted(row["id"] for row in reg._select())
    text = reg.get(last)["title"]
    approved = approve(reg, backfill(reg).preview())
    apply_one, loads, load = ScopeBackfill._apply_one, [], sb._PublicTexts.load
    monkeypatch.setattr(sb._PublicTexts, "load", lambda self: (loads.append(1), load(self)))
    seen: list = []

    def meanwhile(self, *args):
        reg.clock.now += 1e4
        if not seen:
            seen.append(put(reg, text, THEIRS))
        return apply_one(self, *args)

    monkeypatch.setattr(ScopeBackfill, "_apply_one", meanwhile)
    out = backfill(reg).apply(*approved)
    assert out["counts"] == {"applied": 5, "skipped_changed": 1}
    assert reg.get(last)["scope"] == "repo" and reg.get(first)["scope"] == "personal"
    # Once at the start, and once for the new one, not for each candidate.
    assert len(loads) == 2


def test_apply_sees_plain_wording_that_an_older_decision_got_since(reg, monkeypatch):
    """Writing it leaves ``updated_at`` alone."""
    hidden = put(reg, "Keep the coral lantern lit", Actor("human", OTHER, owner=OTHER))
    reg.clock.now += 1e5
    oid = put(reg, "Prefers one icon color", body="")
    approved = approve(reg, backfill(reg).preview())
    apply_one = ScopeBackfill._apply_one

    def meanwhile(self, *args):
        fields = {"plain_title": "Prefers one icon color", "plain_summary": "One hue for icons."}
        set_plain(reg, rp.operator(), hidden, fields)
        return apply_one(self, *args)

    monkeypatch.setattr(ScopeBackfill, "_apply_one", meanwhile)
    assert backfill(reg).apply(*approved)["counts"] == {"skipped_changed": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_a_second_apply_changes_nothing(reg):
    put(reg, "I prefer tea")
    approved = approve(reg, backfill(reg).preview())
    first = backfill(reg).apply(*approved)
    assert first["counts"] == {"applied": 1}
    before = records(reg)
    assert backfill(reg).apply(*approved) == {**first, "counts": {"already_done": 1}}
    assert "candidate" not in {o for o, _ in outcomes(backfill(reg).preview()).values()}
    assert records(reg) == before


def test_overlapping_applies_leave_one_event_and_undo_still_works(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    approved = approve(reg, backfill(reg).preview())
    apply_one, first = ScopeBackfill._apply_one, []

    def late(self, *args):
        """It found nothing done yet, and then another run did all of it."""
        if not first:
            first.append(True)
            assert backfill(reg).apply(*approved)["counts"] == {"applied": 1}
            first.append(records(reg))
        return apply_one(self, *args)

    monkeypatch.setattr(ScopeBackfill, "_apply_one", late)
    out = backfill(reg).apply(*approved)
    assert out["counts"] == {"skipped_changed": 1} and records(reg) == first[1]
    assert undo(reg, out["run"]) == {"undone": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_after_apply_only_its_owner_and_a_page_admin_read_it(reg):
    oid = put(reg, "I prefer the teal compass")
    reg.put_evidence(
        {"decision_ids": [oid], "tested_revision": "abc", "method": "seen", "result": "pass"},
        ps.PERSON,
        ps.mine(),
    )
    out = applied(reg)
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
    assert labels["backfill_run"] == out["run"]
    assert (labels["scope_before"], labels["scope"]) == ("repo", "personal")


# ── the owner's go-ahead ─────────────────────────────────────────────────


def test_a_go_ahead_covers_only_the_decisions_of_the_person_who_gave_it(reg):
    mine, theirs = put(reg, "I prefer tea"), put(reg, "I prefer coffee", THEIRS)
    preview = backfill(reg).preview()
    text = backfill(reg).report(preview, OTHER)["approve_with"]
    with pytest.raises(Forbidden):
        backfill(reg).apply(preview, says(reg, text, OWNER))
    assert (reg.get(mine)["scope"], reg.get(theirs)["scope"]) == ("repo", "repo")
    first = backfill(reg).apply(*approve(reg, preview))
    assert first["counts"] == {"applied": 1}
    assert (reg.get(mine)["scope"], reg.get(theirs)["scope"]) == ("personal", "repo")
    second = backfill(reg).apply(*approve(reg, preview, OTHER))
    assert second["counts"] == {"applied": 1} and second["run"] != first["run"]
    assert reg.get(theirs)["scope_owner"] == OTHER
    with pytest.raises(Forbidden):
        undo(reg, first["run"], OTHER)
    assert undo(reg, first["run"]) == {"undone": 1}
    assert (reg.get(mine)["scope"], reg.get(theirs)["scope"]) == ("repo", "personal")


def test_a_shared_go_ahead_from_an_account_id_counts_for_its_person(reg):
    oid = put(reg, "I prefer tea")
    preview = backfill(reg).preview()
    text = backfill(reg).report(preview, OWNER)["approve_with"]
    approval = put(reg, text, Actor("human", "user-0001", owner=OWNER))
    assert len(reg.decision_owners(reg.get(approval))) == 2
    assert backfill(reg).apply(preview, approval)["counts"] == {"applied": 1}
    assert reg.get(oid)["scope_owner"] == OWNER


FLAWS = ["missing", "agent", "agent_words", "unrelated", "retired"]


def _flawed(reg: Registry, text: str, flaw: str) -> str:
    if flaw == "missing":
        return "dec_missing"
    if flaw == "agent":
        return put(reg, text)
    approval = says(reg, "Yes, go on" if flaw == "unrelated" else text)
    if flaw == "agent_words":
        # A person's record, but its text is what an agent wrote for them.
        reg.db.execute(
            "UPDATE registry_decisions SET wording_source = 'bot_steering', typed_by = '' "
            "WHERE id = ?",
            (approval,),
        )
    elif flaw == "retired":
        reg.retire(approval, ps.PERSON, ps.mine())
    return approval


@pytest.mark.parametrize("flaw", FLAWS)
def test_nothing_else_is_a_go_ahead(reg, flaw):
    """Neither for the command, nor for the registry's own write."""
    oid = put(reg, "I prefer tea")
    preview = backfill(reg).preview()
    rows = preview["rows"]
    approval = _flawed(reg, apply_text(digest(rows)), flaw)
    with pytest.raises(Forbidden):
        backfill(reg).apply(preview, approval)
    with pytest.raises(Forbidden):
        reg.backfill_scope(oid, rows, approval, sb.ACTOR, still=lambda obj: True)
    assert reg.get(oid)["scope"] == "repo"

    run = backfill(reg).apply(*approve(reg, preview))["run"]
    approval = _flawed(reg, undo_text(run), flaw)
    with pytest.raises(Forbidden):
        backfill(reg).undo(run, approval)
    with pytest.raises(Forbidden):
        reg.undo_backfill_scope(oid, run, approval, sb.ACTOR, still=lambda obj: True)
    assert reg.get(oid)["scope"] == "personal"


def test_an_approval_covers_no_decision_outside_its_set(reg):
    put(reg, "I prefer tea")
    preview, approval = approve(reg, backfill(reg).preview())
    other = put(reg, "I prefer coffee")
    rows = preview["rows"]
    for candidates in (rows, [*rows, {**rows[0], "decision_id": other}]):
        with pytest.raises(Forbidden):
            reg.backfill_scope(other, candidates, approval, sb.ACTOR, still=lambda obj: True)
    run = backfill(reg).apply(preview, approval)["run"]
    with pytest.raises(Forbidden, match="did not change"):
        reg.undo_backfill_scope(
            other, run, says(reg, undo_text(run)), sb.ACTOR, still=lambda obj: True
        )
    assert reg.get(other)["scope"] == "repo"


def test_a_go_ahead_taken_back_stops_the_rest(reg, monkeypatch):
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    approved = approve(reg, backfill(reg).preview())
    apply_one = ScopeBackfill._apply_one

    def then_retired(self, *args):
        out = apply_one(self, *args)
        reg.retire(approved[1], ps.PERSON, ps.mine())
        return out

    monkeypatch.setattr(ScopeBackfill, "_apply_one", then_retired)
    with pytest.raises(Forbidden, match="did not approve"):
        backfill(reg).apply(*approved)
    assert [reg.get(oid)["scope"] for oid in (first, second)] == ["personal", "repo"]


def test_an_approval_cannot_be_retired_while_the_change_is_written(reg, monkeypatch):
    """The retirement of another connection waits for the change, or comes before it."""
    oid = put(reg, "I prefer tea")
    preview, approval = approve(reg, backfill(reg).preview())
    approves, threads, order = reg.approves, [], []

    def retire():
        reg.retire(approval, ps.PERSON, ps.mine())
        order.append(("retired", reg.get(oid)["scope"]))

    def then_retire(*args):
        found = approves(*args)
        if reg.db.in_transaction and not threads:
            threads.append(threading.Thread(target=retire))
            threads[0].start()
            threads[0].join(0.3)
            order.append(("checked", threads[0].is_alive()))
        return found

    monkeypatch.setattr(reg, "approves", then_retire)
    assert backfill(reg).apply(preview, approval)["counts"] == {"applied": 1}
    threads[0].join(30)
    assert order == [("checked", True), ("retired", "personal")]


# ── undo ─────────────────────────────────────────────────────────────────


def test_undo_restores_the_scope_and_keeps_the_history(reg):
    repo, org = put(reg, "I prefer tea"), put(reg, "I prefer coffee", scope="org")
    approved = approve(reg, backfill(reg).preview())
    run = backfill(reg).apply(*approved)["run"]
    assert undo(reg, run) == {"undone": 2}
    for oid, scope in ((repo, "repo"), (org, "org")):
        now = reg.get(oid)
        assert (now["scope"], now["scope_owner"], now["status"]) == (scope, "", "recorded")
        versions = ProvenanceStore(reg).evidence_for(oid, ps.mine())["versions"]
        assert sorted(v["scope"] for v in versions)[-2:] == sorted(["personal", scope])[-2:]
        # The check that a switch to shared on the page queues.
        assert now["conflict_check"] == "pending" and reg.conflict_check_reason(oid) == QUEUED
    assert undo(reg, run) == {"already_undone": 2}
    before = records(reg)
    assert backfill(reg).apply(*approved)["counts"] == {"already_done": 2}
    # Nor does a new preview offer what somebody took back.
    found = outcomes(backfill(reg).preview())
    assert {found[repo], found[org]} == {("unclear", "scope_already_corrected")}
    assert records(reg) == before


@pytest.mark.parametrize(
    "change", ["shared", "both_ways", "retired", "evidence", "anchor", "words"]
)
def test_undo_leaves_what_somebody_changed_since(reg, change):
    oid = put(reg, "I prefer tea")
    out = applied(reg)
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
    assert undo(reg, out["run"]) == {"skipped_changed": 1}
    assert reg.get(oid) == before


@pytest.mark.parametrize("clock", [1e5, -1e5])
def test_an_undo_approval_cannot_be_used_again_after_a_later_choice(reg, clock):
    oid = put(reg, "I prefer tea")
    run = applied(reg)["run"]
    approval = says(reg, undo_text(run))
    # The order of the changes counts, not the time that a clock gave them.
    reg.clock.now += clock

    def again() -> bool:
        return reg.undo_backfill_scope(oid, run, approval, sb.ACTOR, still=lambda obj: True)

    assert again() and reg.get(oid)["scope"] == "repo"
    assert not again()
    reg.set_scope(oid, "personal", ps.PERSON, ps.mine())
    assert not again() and reg.get(oid)["scope"] == "personal"
    assert backfill(reg).undo(run, approval)["counts"] == {"already_undone": 1}


def test_an_apply_approval_cannot_be_used_again_after_an_undo(reg):
    oid = put(reg, "I prefer tea")
    preview, approval = approve(reg, backfill(reg).preview())
    rows = preview["rows"]
    assert undo(reg, backfill(reg).apply(preview, approval)["run"]) == {"undone": 1}
    assert not reg.backfill_scope(oid, rows, approval, sb.ACTOR, still=lambda obj: True)
    assert reg.get(oid)["scope"] == "repo"


@pytest.mark.parametrize("since", [False, True])
def test_undo_knows_new_evidence_from_old_without_the_clock(reg, since):
    """Evidence that was there when it was applied does not stop an undo."""
    oid = put(reg, "I prefer tea")

    def evidence() -> None:
        proof = {"decision_ids": [oid], "tested_revision": "a", "method": "m", "result": "pass"}
        reg.put_evidence(proof, ps.PERSON, ps.mine())

    evidence()
    run = applied(reg)["run"]
    reg.clock.now += -1e5 if since else 1e5
    if since:
        evidence()
    assert undo(reg, run) == {"skipped_changed" if since else "undone": 1}


def test_a_run_is_found_by_an_index_not_by_reading_the_history(reg, monkeypatch):
    if reg.db.mysql or reg.db.postgres:
        pytest.skip("reads SQLite's own query plan")
    oid = put(reg, "I prefer tea")
    run = applied(reg)["run"]
    execute, plans = reg.db.execute, []

    def explained(sql, params=()):
        plans.append(str(execute("EXPLAIN QUERY PLAN " + sql, params)))
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", explained)
    (event,) = reg.scope_backfill_events(run)
    assert event["object_id"] == oid and event["backfill_run"] == run
    assert reg.scope_backfill_events("%") == []
    assert reg._scope_events(oid) == [event]
    assert len(plans) == 3 and all("SEARCH" in plan and "SCAN" not in plan for plan in plans)
    assert "registry_source_rev_parent" in plans[0]


def test_undo_leaves_a_decision_whose_repository_went_away(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    run = applied(reg)["run"]
    approval = says(reg, undo_text(run))
    before = records(reg)
    with monkeypatch.context() as patch:
        patch.setattr(sb, "record_visible", lambda obj: False)
        assert backfill(reg).undo(run, approval)["counts"] == {"skipped_changed": 1}
    assert records(reg) == before
    assert backfill(reg).undo(run, approval)["counts"] == {"undone": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_undo_refuses_what_is_no_apply_run(reg):
    for wrong in ("", "%", "0" * 64):
        for dry_run in (True, False):
            with pytest.raises(RegistryError, match="no apply run"):
                backfill(reg, dry_run=dry_run).undo(wrong, "")


# ── dry run ──────────────────────────────────────────────────────────────


def rehearsed(reg: Registry, change) -> dict:
    """What the dry run of ``change`` prints: it writes nothing, and the real one agrees."""
    before = records(reg)
    dry = change(backfill(reg, dry_run=True))
    assert records(reg) == before
    assert change(backfill(reg)) == dry
    return dry


def test_a_dry_run_counts_what_the_real_run_then_does(reg):
    ids = [put(reg, f"I prefer {drink}") for drink in ("tea", "coffee", "cocoa", "water")]
    preview, approval = approve(reg, backfill(reg).preview())
    reg.set_scope(ids[0], "org", ps.PERSON, ps.mine())

    def apply(passes: ScopeBackfill) -> dict:
        return passes.apply(preview, approval)

    done = rehearsed(reg, apply)
    assert done["counts"] == {"applied": 3, "skipped_changed": 1}
    assert rehearsed(reg, apply)["counts"] == {"already_done": 3, "skipped_changed": 1}

    # One is edited after the apply, and a Personal decision replaced another.
    reg.db.execute("UPDATE registry_decisions SET body = 'Private.' WHERE id = ?", (ids[1],))
    reg._add_rel(put(reg, "Milk", scope="personal"), ids[2], "supersedes", MINE)
    approval = says(reg, done["undo_with"])

    def undo(passes: ScopeBackfill) -> dict:
        return passes.undo(done["run"], approval)

    left = {"skipped_changed": 1, "refused": 1}
    assert rehearsed(reg, undo) == {"run": done["run"], "counts": {**left, "undone": 1}}
    assert rehearsed(reg, undo)["counts"] == {**left, "already_undone": 1}


@pytest.mark.parametrize("replacement_first", [True, False])
def test_a_dry_run_counts_an_earlier_change_of_the_same_run(reg, replacement_first):
    """A shared replacement lets the decision that it replaced be shared after it."""
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    run = applied(reg)["run"]
    ends = (first, second) if replacement_first else (second, first)
    reg._add_rel(*ends, "supersedes", MINE)
    approval = says(reg, undo_text(run))
    counts = rehearsed(reg, lambda passes: passes.undo(run, approval))["counts"]
    assert counts == ({"undone": 2} if replacement_first else {"undone": 1, "refused": 1})


@pytest.mark.parametrize("command", ["apply", "undo"])
def test_a_dry_run_creates_no_registry(tmp_path, monkeypatch, capsys, command):
    path = tmp_path / "none" / "registry.db"
    monkeypatch.setattr("mira.registry.default_location", lambda: (None, str(path)))
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    set_registry(None)
    with rp.policy(rp.manifest()):
        assert sb.main([command, "--run", "r", "--approval", "d", "--dry-run"]) == 1
    said = capsys.readouterr()
    assert (said.out, said.err) == ("", "there is no registry here, and a dry run creates none\n")
    assert not path.parent.exists()


@pytest.mark.parametrize("flaw", [*FLAWS, "someone_else"])
def test_a_dry_run_refuses_what_the_real_run_refuses(reg, flaw):
    put(reg, "I prefer tea")
    preview = backfill(reg).preview()

    def flawed(text: str) -> str:
        return says(reg, text, OTHER) if flaw == "someone_else" else _flawed(reg, text, flaw)

    def both_refuse(change) -> None:
        before, said = records(reg), []
        for dry_run in (True, False):
            with pytest.raises(Forbidden) as refusal:
                change(backfill(reg, dry_run=dry_run))
            said.append(str(refusal.value))
        assert said[0] == said[1] and records(reg) == before

    approval = flawed(apply_text(digest(preview["rows"])))
    both_refuse(lambda passes: passes.apply(preview, approval))
    run = backfill(reg).apply(*approve(reg, preview))["run"]
    approval = flawed(undo_text(run))
    both_refuse(lambda passes: passes.undo(run, approval))


# ── who may run it ───────────────────────────────────────────────────────


def test_only_an_approved_operator_runs_it(reg):
    oid = put(reg, "I prefer tea")
    preview, approval = approve(reg, backfill(reg).preview())
    passes = ScopeBackfill(reg, access=ps.mine(), classify=Classify())
    for call in (
        passes.preview,
        lambda: passes.questions(print),
        lambda: passes.report(preview),
        lambda: passes.apply(preview, approval),
        lambda: passes.undo("0" * 64, approval),
    ):
        with pytest.raises(AccessDenied):
            call()
    assert reg.get(oid)["scope"] == "repo"


def test_the_operator_is_checked_again_before_each_change(reg, monkeypatch):
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    approved = approve(reg, backfill(reg).preview())
    apply_one = ScopeBackfill._apply_one

    def then_revoked(self, *args):
        out = apply_one(self, *args)
        rp.install(rp.manifest(import_operators=[]))
        return out

    monkeypatch.setattr(ScopeBackfill, "_apply_one", then_revoked)
    with pytest.raises(AccessDenied):
        backfill(reg).apply(*approved)
    assert [reg.get(oid)["scope"] for oid in (first, second)] == ["personal", "repo"]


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


def test_the_command_prints_what_each_step_needs(reg, capsys, tmp_path):
    oid = put(reg, "I prefer tea")

    def run(*args: str) -> tuple[int, str]:
        code = sb.main(list(args))
        return code, capsys.readouterr().out

    def keep(name: str, text: str) -> str:
        (tmp_path / name).write_text(text)
        return str(tmp_path / name)

    assert run("preview")[0] == 1
    code, out = run("questions")
    instructions, question = map(json.loads, out.splitlines())
    assert code == 0 and "personal_preference" in instructions["instructions"]
    answer = {**question, "label": "personal_preference", "confidence": 1}
    code, out = run("preview", "--answers", keep("answers", json.dumps(answer)))
    file = keep("preview", out)
    assert code == 0
    assert "I prefer tea" in run("report", "--preview", file)[1]
    report = json.loads(
        run("report", "--preview", file, "--owner", OWNER.upper(), "--format", "json")[1]
    )
    with pytest.raises(SystemExit):
        sb.main(["apply", "--preview", file])
    capsys.readouterr()
    approval = says(reg, report["approve_with"])
    done = json.loads(run("apply", "--preview", file, "--approval", approval)[1])
    assert reg.get(oid)["scope"] == "personal"
    approval = says(reg, done["undo_with"])
    assert run("undo", "--run", done["run"], "--approval", approval)[0] == 0
    assert reg.get(oid)["scope"] == "repo"
