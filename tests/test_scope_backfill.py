"""HAI-16649: older decisions that are one person's preference become Personal.

Synthetic decisions and a fake classifier. Nothing changes before ``apply``, only what
the report showed changes, and ``undo`` gives it back with its whole history.
"""

from __future__ import annotations

import json
import pathlib
from contextlib import ExitStack, closing

import pytest

from mira.registry import Actor, migrations, set_registry
from mira.registry import scope_backfill as sb
from mira.registry.access import AccessDenied, context_for_dashboard_user
from mira.registry.db import RegistryDB
from mira.registry.model import Forbidden, NotFound, RegistryError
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
    return ScopeBackfill(
        reg, access=rp.operator(), classify=classify or Classify(), model="m-1", **kwargs
    )


def outcomes(reg: Registry) -> dict[str, tuple[str, str]]:
    rows = reg.db.execute("SELECT decision_id, outcome, reason FROM registry_scope_backfill")
    return {oid: (outcome, reason) for oid, outcome, reason in rows}


def says(reg: Registry, title: str, who: str = OWNER) -> str:
    """The go-ahead that ``who`` typed, as a decision of their own."""
    return put(reg, title, Actor("human", who, owner=who), scope="personal")


def approve(reg: Registry, run: str, who: str = OWNER) -> tuple[str, str, str]:
    """What ``apply`` needs, once ``who`` read the report of ``run`` and said yes."""
    report = backfill(reg).report(run, who)
    return run, report["confirm"], says(reg, report["approval_title"], who)


def applied(reg: Registry) -> tuple[str, dict]:
    """Preview, read the report, approve and apply it: the preview run and the result."""
    run = backfill(reg).preview()["preview_run"]
    return run, backfill(reg).apply(*approve(reg, run))


def undo(reg: Registry, apply_run: str) -> dict:
    return backfill(reg).undo(apply_run, says(reg, sb.undo_title(apply_run)))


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
    assert backfill(reg).apply(*approve(reg, run))["counts"] == {"applied": 1}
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

    def nonsense(shown):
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

    def classify(record):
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

    def knows_one(shown):
        if shown["id"] == bad:
            raise sb.Unanswered
        return {"label": "personal_preference", "confidence": 1.0}

    out = backfill(reg, knows_one).preview()
    assert out["status"] == "incomplete" and "1 decisions have no answer" in out["errors"][0]
    run = out["preview_run"]
    report = backfill(reg).report(run, OWNER)
    assert report["confirm"] is None and "not finished" in sb.markdown(report)
    kept = _receipts(reg)
    for call in (backfill(reg).apply, lambda run, *_: backfill(reg).undo("apply_" + run, "")):
        with pytest.raises(RegistryError, match="finish the preview"):
            call(run, "", "")
    assert _receipts(reg) == kept and len(kept) == 1
    classify = Classify()
    resumed = backfill(reg, classify).preview()
    assert (resumed["preview_run"], resumed["status"]) == (run, "complete")
    assert classify.seen == [bad]
    assert backfill(reg).report(run)["outcomes"] == {"candidate": 2}
    assert reg.get(good)["scope"] == "repo"


def test_the_questions_are_public_wording_and_their_answers_sort(reg):
    asked = put(reg, "I prefer the teal compass")
    put(reg, "I prefer code", anchors=[{"path": "a.py", "qualified_name": "run"}])
    put(reg, "I prefer the coral lantern", ps.PERSON)
    put(reg, "I prefer the ivory anchor", scope="personal")
    assert backfill(reg, sb._no_answer).preview()["status"] == "incomplete"
    before = records(reg), _receipts(reg)
    questions: list[dict] = []

    def emit(question):
        # Its lock is held, so it cannot become Personal before it is out.
        assert reg.db.in_transaction
        questions.append(question)

    assert backfill(reg).questions(emit) == 1
    assert (records(reg), _receipts(reg)) == before
    (question,) = questions
    assert question["decision_id"] == asked and "teal compass" in question["text"]
    assert reg.db.execute("SELECT id FROM registry_import_work") == []

    answer = {**question, "label": "personal_preference", "confidence": 0.95}
    stale = json.dumps({**answer, "shown": "0" * 64})
    assert backfill(reg, sb.answers([stale])).preview()["status"] == "incomplete"
    out = backfill(reg, sb.answers([json.dumps(answer), "\n"])).preview()
    assert out["status"] == "complete"
    assert outcomes(reg)[asked] == ("candidate", "clear_preference")
    assert backfill(reg).questions(emit) == 0
    for wrong in ("no json", "[]", "{}"):
        with pytest.raises(RegistryError, match="names no question"):
            sb.answers([wrong])


def test_a_decision_changed_while_it_is_read_is_not_recorded(reg):
    oid = put(reg, "I prefer tea")

    def meanwhile(shown):
        reg.retire(oid, ps.PERSON, ps.mine())
        return {"label": "personal_preference", "confidence": 1.0}

    assert backfill(reg, meanwhile).preview()["status"] == "incomplete"
    assert outcomes(reg) == {}


def test_one_preview_writes_at_a_time(reg):
    oid = put(reg, "I prefer tea")

    def meanwhile(shown):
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

    def slow(shown):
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


def test_a_preview_that_lost_its_lock_opens_and_reopens_no_run(reg, monkeypatch):
    put(reg, "I prefer tea")

    run = backfill(reg, sb._no_answer).preview()["preview_run"]
    late = backfill(reg)
    make, start, kept, fenced = late._lock, late.runs.start, [], []

    def runs() -> list:
        return reg.db.execute("SELECT run_id, status, updated_at FROM registry_import_runs")

    def stalls(corpus):
        """It claims the lock, then stalls until another preview finished the run."""
        lock = make(corpus)
        claim = lock.claim

        def claim_and_stall():
            claim()
            reg.clock.now += 1e5
            assert backfill(reg).preview()["preview_run"] == run
            kept.extend(runs())

        lock.claim = claim_and_stall
        return lock

    monkeypatch.setattr(late, "_lock", stalls)
    with pytest.raises(RegistryError, match="another preview"):
        late.preview()
    assert runs() == kept and [row[:2] for row in kept] == [(run, "complete")]

    # The lookup and the update of a run are one transaction with the lock's renewal, so a
    # stall between them lets nobody take the lock over.
    def spy(*args, **kwargs):
        fenced.append(reg.db.in_transaction)
        return start(*args, **kwargs)

    monkeypatch.setattr(late, "_lock", make)
    monkeypatch.setattr(late.runs, "start", spy)
    assert late.preview()["status"] == "complete" and fenced == [True]


@pytest.mark.parametrize("change", ["personal", "hidden", "retired"])
def test_what_was_withdrawn_while_another_was_sorted_is_not_classified(reg, change):
    ids = [put(reg, "I prefer the teal compass"), put(reg, "I prefer the coral lantern")]
    first, second = sorted(ids)
    secret = reg.get(second)["title"]
    sent: list[dict] = []

    def classify(shown):
        sent.append(shown)
        if change == "personal":
            reg.set_scope(second, "personal", ps.PERSON, ps.mine())
        elif change == "retired":
            reg.retire(second, ps.PERSON, ps.mine())
        else:
            reg.db.execute(
                "UPDATE registry_decisions SET wording_source = 'hand_typed', typed_by = ? "
                "WHERE id = ?",
                (OWNER, second),
            )
        return {"label": "personal_preference", "confidence": 1.0}

    assert backfill(reg, classify).preview()["status"] == "complete"
    assert [record["id"] for record in sent] == [first]
    assert secret not in json.dumps(sent, default=str)
    hidden = {second: ("unclear", "no_public_wording")} if change == "hidden" else {}
    assert outcomes(reg) == {first: ("candidate", "clear_preference"), **hidden}


def test_the_same_public_wording_by_another_is_found_whatever_was_typed(reg):
    plain = {"plain_title": "Prefers one icon color", "plain_summary": "One color for icons."}
    typed = [
        put(reg, f"I prefer {words}", Actor("human", who, owner=who), **plain)
        for words, who in (("teal icons all over", OWNER), ("my icons in one hue", OTHER))
    ]
    backfill(reg).preview()
    assert outcomes(reg) == dict.fromkeys(typed, ("unclear", "same_text_by_another"))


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
    backfill(reg).preview()
    assert "same_text_by_another" not in {reason for _, reason in outcomes(reg).values()}


def test_a_failed_preview_frees_its_lock(reg):
    put(reg, "I prefer tea")

    def stopped(shown):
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
        rp.install({**rp.manifest(), "corpus_id": "another-corpus"})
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

    def classify(shown):
        return {"label": "personal_preference", "confidence": 0.9 + ids[shown["id"]] / 1000}

    report = backfill(reg).report(backfill(reg, classify).preview()["preview_run"])
    assert report["candidates_by_owner"] == {OWNER: 7, OTHER: 7}
    assert [ids[e["decision_id"]] for e in report["examples"]] == [13, 12, 11, 10, 9, 4, 3, 2, 1, 0]
    assert report["examples"][0]["title"] == titles[13]
    text = sb.markdown(report)
    assert report["confirm"] is None and "candidate: 14" in text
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
    run = backfill(reg).preview()["preview_run"]
    whole = backfill(reg).report(run)
    assert whole["outcomes"]["candidate"] == 2 and whole["confirm"] is None
    digests = set()
    for who, foreign in ((OWNER, (OTHER, "coral lantern")), (OTHER, (OWNER, "teal compass"))):
        report = backfill(reg).report(run, who)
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
        candidates = backfill(reg)._rows(run, "candidate")
        own = [row for row in candidates if row["owner"] == who]
        assert report["confirm"] == ScopeBackfill.digest(own)
        digests.add(report["confirm"])
        assert backfill(reg).apply(*approve(reg, run, who))["counts"] == {"applied": 1}
    assert len(digests) == 2
    nobody = backfill(reg).report(run, "someone@example.com")
    assert nobody["outcomes"] == {} and nobody["confirm"] is None
    for empty in ("", " "):
        with pytest.raises(RegistryError, match="names nobody"):
            backfill(reg).report(run, empty)


def test_a_report_after_apply_says_nothing_of_a_personal_decision(reg):
    oid = put(reg, "I prefer the teal compass")
    put(reg, "Later maybe")
    waits = put(reg, "I prefer tea", THEIRS)
    run, out = applied(reg)
    assert out["counts"] == {"applied": 1}
    report = backfill(reg).report(run)
    text = json.dumps(report) + sb.markdown(report)
    assert oid not in text and "teal compass" not in text
    assert report["outcomes"] == {"unclear": 1, "candidate": 1} and waits in text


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


def test_a_report_leaves_out_what_becomes_personal_while_it_reads_the_rest(reg, monkeypatch):
    monkeypatch.setattr(sb, "_REPORT_CHUNK", 1)
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    run = backfill(reg).preview()["preview_run"]
    passes = backfill(reg)
    read = reg._get_many

    def meanwhile(ids):
        ids = list(ids)
        if ids == [second] and reg.get(first)["scope"] == "repo":
            reg.set_scope(first, "personal", ps.PERSON, ps.mine())
        return read(ids)

    monkeypatch.setattr(reg, "_get_many", meanwhile)
    with passes.reporting(run) as report:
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
    text = sb.markdown(backfill(reg).report(backfill(reg).preview()["preview_run"]))
    assert "<b>" not in text and "<script>" not in text and "](" not in text
    assert "\n# Heading" not in text and "&lt;b&gt;bold" in text


# ── apply ────────────────────────────────────────────────────────────────


def test_apply_needs_a_finished_preview_and_its_digest(reg):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    for digest in ("", "0" * 64):
        with pytest.raises(RegistryError, match="digest"):
            backfill(reg).apply(run, digest, says(reg, sb.approval_title(digest)))
    with pytest.raises(RegistryError, match="no import run"):
        backfill(reg).apply("run_missing", "x", "")
    assert reg.get(oid)["scope"] == "repo"


def test_apply_sees_the_same_text_recorded_since_without_reading_everything(reg, monkeypatch):
    for n in range(6):
        put(reg, f"I prefer number {n}")
    first, *_, last = sorted(row["id"] for row in reg._select())
    text = reg.get(last)["title"]
    approved = approve(reg, backfill(reg).preview()["preview_run"])
    passes = backfill(reg)
    apply_one, update, seen = passes._apply_one, passes._texts.update, []

    def meanwhile(*args):
        reg.clock.now += 1e4
        if not seen:
            put(reg, text, THEIRS)
        return apply_one(*args)

    def counted():
        since = passes._texts._mark - passes._texts._OVERLAP
        ((n,),) = reg.db.execute(
            "SELECT COUNT(*) FROM registry_decisions WHERE updated_at >= ?", (since,)
        )
        seen.append(n)
        update()

    monkeypatch.setattr(passes, "_apply_one", meanwhile)
    monkeypatch.setattr(passes._texts, "update", counted)
    assert passes.apply(*approved)["counts"] == {"applied": 5, "skipped_changed": 1}
    assert reg.get(last)["scope"] == "repo" and reg.get(first)["scope"] == "personal"
    # After the first, only what was written since is read, not the corpus.
    assert len(seen) == 6 and max(seen[1:]) <= 2


def test_a_preview_sees_the_same_text_recorded_while_it_sorts(reg):
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    text = reg.get(second)["title"]

    def meanwhile(shown):
        put(reg, text, THEIRS)
        return {"label": "personal_preference", "confidence": 1.0}

    backfill(reg, meanwhile).preview()
    found = outcomes(reg)
    assert found[first] == ("candidate", "clear_preference")
    assert found[second] == ("unclear", "same_text_by_another")


def test_an_owners_digest_is_of_the_candidates_their_report_counts(reg):
    gone = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    reg.set_scope(gone, "personal", ps.PERSON, ps.mine())
    report = backfill(reg).report(run, OWNER)
    assert report["confirm"] is report["approval_title"] is None
    assert report["outcomes"] == {} and "Approve" not in sb.markdown(report)

    changed, kept = put(reg, "I prefer coffee"), put(reg, "I prefer cocoa")
    run = backfill(reg).preview()["preview_run"]
    reg.db.execute("UPDATE registry_decisions SET body = 'Other.' WHERE id = ?", (changed,))
    approved = approve(reg, run)
    assert backfill(reg).report(run, OWNER)["outcomes"] == {"candidate": 1}
    rows = backfill(reg)._rows(run, "candidate")
    assert [row["decision_id"] for row in rows] == [kept]
    assert approved[1] == ScopeBackfill.digest(rows)
    assert backfill(reg).apply(*approved)["counts"] == {"applied": 1}
    assert reg.get(changed)["scope"] == "repo"


def test_somebody_without_candidates_cannot_approve_what_waits(reg):
    oid = put(reg, "I prefer tea")
    run, confirm, _ = approve(reg, backfill(reg).preview()["preview_run"])
    with pytest.raises(RegistryError, match="this person's report"):
        backfill(reg).apply(run, confirm, says(reg, sb.approval_title(confirm), OTHER))
    assert reg.get(oid)["scope"] == "repo"


def test_the_registry_checks_the_owners_approval_itself(reg):
    """No caller of the write can leave it out."""
    oid = put(reg, "I prefer tea")
    for approval in ("", "dec_missing", says(reg, "Yes", OTHER), put(reg, "Yes")):
        with pytest.raises(Forbidden):
            reg.backfill_scope(
                oid,
                "personal",
                sb.ACTOR,
                still=lambda obj: True,
                approval=approval,
                says="Yes",
                labels={},
                record=lambda obj: None,
            )
    assert reg.get(oid)["scope"] == "repo"


@pytest.mark.parametrize("step", ["apply", "undo"])
def test_an_approval_taken_back_at_the_last_moment_leaves_the_row_waiting(reg, monkeypatch, step):
    put(reg, "I prefer tea")
    approved = approve(reg, backfill(reg).preview()["preview_run"])
    call = lambda: backfill(reg).apply(*approved)  # noqa: E731
    approval = approved[2]
    if step == "undo":
        apply_run = call()["apply_run"]
        approval = says(reg, sb.undo_title(apply_run))
        call = lambda: backfill(reg).undo(apply_run, approval)  # noqa: E731
    kept, change = _receipts(reg), reg.backfill_scope

    def retired_first(*args, **kwargs):
        reg.retire(approval, ps.PERSON, ps.mine())
        return change(*args, **kwargs)

    monkeypatch.setattr(reg, "backfill_scope", retired_first)
    with pytest.raises(Forbidden, match="no person approved"):
        call()
    assert _receipts(reg) == kept


def test_cleanup_leaves_a_preview_that_goes_on_alone(reg, monkeypatch):
    put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    kept = _receipts(reg)
    reg.clock.now += (sb.RETENTION_DAYS + 1) * 86400
    # A preview runs: it dropped what had expired when it started.
    running = backfill(reg)._lock(rp.CORPUS)
    running.claim()
    backfill(reg).report(run)
    assert _receipts(reg) == kept
    # One that took the lock over from a discard is safe from it.
    late = backfill(reg)
    lock = late._lock(rp.CORPUS)
    lock.held = "lost@0"
    monkeypatch.setattr(lock, "claim", lambda: None)
    monkeypatch.setattr(late, "_lock", lambda corpus: lock)
    monkeypatch.setattr(late, "_tidy", lambda corpus: None)
    with pytest.raises(RegistryError, match="another preview"):
        late.discard(run)
    assert _receipts(reg) == kept
    running.release()
    assert backfill(reg).report(run)["outcomes"] == {} and _receipts(reg) == []


@pytest.mark.parametrize("change", ["words", "public", "anchor", "scope", "retired", "conflict"])
def test_apply_leaves_a_decision_that_changed_since_the_preview(reg, change):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    approved = approve(reg, run)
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
    assert reg.get(oid) == before and _receipts(reg) == []


def test_a_second_apply_and_a_new_preview_change_nothing(reg):
    put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    approved = approve(reg, run)
    first = backfill(reg).apply(*approved)
    assert first["counts"] == {"applied": 1}
    before = records(reg)
    again = backfill(reg).apply(*approved)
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
    approved = approve(reg, run)
    kept: list = []

    def first():
        assert backfill(reg).apply(*approved)["counts"] == {"applied": 1}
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
    out = late.apply(*approved)
    assert out["counts"] == {"already_done": 1}
    assert claimed == ([oid] if loses_by == "claim" else [])
    assert (_receipts(reg), records(reg)) == kept[0]
    monkeypatch.undo()
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    assert undo(reg, out["apply_run"])["counts"] == {"undone": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_a_late_apply_does_not_repeat_what_was_undone(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    approved = approve(reg, run)
    kept: list = []

    def first():
        undo(reg, backfill(reg).apply(*approved)["apply_run"])
        kept.append(_receipts(reg))

    assert _late(reg, monkeypatch, first).apply(*approved)["counts"] == {"already_done": 1}
    assert _receipts(reg) == kept[0] and reg.get(oid)["scope"] == "repo"


def test_a_late_undo_keeps_the_first_receipt(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    _, out = applied(reg)
    approval = says(reg, sb.undo_title(out["apply_run"]))
    kept: list = []

    def first():
        assert backfill(reg).undo(out["apply_run"], approval)["counts"] == {"undone": 1}
        kept.append((_receipts(reg), records(reg)))

    _late(reg, monkeypatch, first).undo(out["apply_run"], approval)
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


# ── the owner's go-ahead ─────────────────────────────────────────────────


def test_a_go_ahead_covers_only_the_decisions_of_the_person_who_gave_it(reg):
    mine, theirs = put(reg, "I prefer tea"), put(reg, "I prefer coffee", THEIRS)
    run = backfill(reg).preview()["preview_run"]
    # Each owner's report has its own digest, which only their own yes covers.
    _, confirm, _ = approve(reg, run, OTHER)
    with pytest.raises(RegistryError, match="this person's report"):
        backfill(reg).apply(run, confirm, says(reg, sb.approval_title(confirm)))
    assert (reg.get(mine)["scope"], reg.get(theirs)["scope"]) == ("repo", "repo")
    out = backfill(reg).apply(*approve(reg, run))
    assert out["counts"] == {"applied": 1}
    assert (reg.get(mine)["scope"], reg.get(theirs)["scope"]) == ("personal", "repo")
    # The other owner says yes later, to their own report.
    out = backfill(reg).apply(*approve(reg, run, OTHER))
    assert out["counts"] == {"applied": 1}
    assert reg.get(theirs)["scope_owner"] == OTHER
    assert undo(reg, out["apply_run"])["counts"] == {"undone": 1}
    assert (reg.get(mine)["scope"], reg.get(theirs)["scope"]) == ("repo", "personal")


def test_a_shared_go_ahead_from_an_account_id_counts_for_its_person(reg):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run, OWNER)["confirm"]
    by_id = Actor("human", "user-0001", owner=OWNER)
    approval = put(reg, sb.approval_title(confirm), by_id)
    assert len(reg.decision_owners(reg.get(approval))) == 2
    assert backfill(reg).apply(run, confirm, approval)["counts"] == {"applied": 1}
    assert reg.get(oid)["scope_owner"] == OWNER


@pytest.mark.parametrize("flaw", ["missing", "agent", "agent_words", "other_run", "retired"])
def test_nothing_else_is_a_go_ahead(reg, flaw):
    oid = put(reg, "I prefer tea")
    run, confirm, approval = approve(reg, backfill(reg).preview()["preview_run"])
    title = sb.approval_title(confirm)
    if flaw == "missing":
        approval = "dec_missing"
    elif flaw == "agent":
        approval = put(reg, title)
    elif flaw == "agent_words":
        # A person's record, but its text is what an agent wrote for them.
        reg.db.execute(
            "UPDATE registry_decisions SET wording_source = 'bot_steering', typed_by = '' "
            "WHERE id = ?",
            (approval,),
        )
    elif flaw == "other_run":
        approval = says(reg, sb.approval_title("0" * 64))
    else:
        reg.retire(approval, ps.PERSON, ps.mine())
    with pytest.raises(Forbidden, match="no person approved"):
        backfill(reg).apply(run, confirm, approval)
    assert reg.get(oid)["scope"] == "repo"
    with pytest.raises(Forbidden, match="no person approved"):
        backfill(reg).undo("apply_" + run, approval)


def test_a_go_ahead_taken_back_stops_the_rest(reg, monkeypatch):
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    approved = approve(reg, backfill(reg).preview()["preview_run"])
    passes = backfill(reg)
    apply_one = passes._apply_one

    def then_retired(*args):
        out = apply_one(*args)
        reg.retire(approved[2], ps.PERSON, ps.mine())
        return out

    monkeypatch.setattr(passes, "_apply_one", then_retired)
    with pytest.raises(Forbidden, match="no person approved"):
        passes.apply(*approved)
    assert [reg.get(oid)["scope"] for oid in (first, second)] == ["personal", "repo"]


# ── what is kept ─────────────────────────────────────────────────────────


def test_a_finished_apply_keeps_only_the_receipts_of_what_changed(reg):
    changed = put(reg, "I prefer tea")
    left = put(reg, "I prefer coffee")
    for title in ("The product sends a receipt", "Later maybe"):
        put(reg, title)
    put(reg, "I prefer unsigned notes", NOBODY)
    run = backfill(reg).preview()["preview_run"]
    assert len(outcomes(reg)) == 5
    approved = approve(reg, run)
    reg.retire(left, ps.PERSON, ps.mine())
    out = backfill(reg).apply(*approved)
    assert out["counts"] == {"applied": 1, "skipped_changed": 1}
    assert list(outcomes(reg)) == [changed]
    assert undo(reg, out["apply_run"])["counts"] == {"undone": 1}
    assert _receipts(reg) == [] and reg.get(changed)["scope"] == "repo"


def test_a_preview_can_be_discarded(reg):
    mine, theirs = put(reg, "I prefer tea"), put(reg, "I prefer coffee", THEIRS)
    run, out = applied(reg)
    assert len(outcomes(reg)) == 2
    before = records(reg)
    assert backfill(reg).discard(run) == {"preview_run": run, "dropped": 1}
    assert list(outcomes(reg)) == [mine] and records(reg) == before
    report = backfill(reg).report(run, OTHER)
    assert report["confirm"] is None and theirs not in json.dumps(report)
    assert undo(reg, out["apply_run"])["counts"] == {"undone": 1}
    # A later preview sorts it again.
    backfill(reg).preview()
    assert outcomes(reg)[theirs] == ("candidate", "clear_preference")


def test_a_preview_is_not_discarded_while_one_writes(reg):
    put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    put(reg, "I prefer coffee")

    def meanwhile(shown):
        with pytest.raises(RegistryError, match="another preview"):
            backfill(reg).discard(run)
        return {"label": "personal_preference", "confidence": 1.0}

    assert backfill(reg, meanwhile).preview()["status"] == "complete"
    assert len(outcomes(reg)) == 2


def test_an_abandoned_preview_expires_but_its_receipts_stay(reg):
    mine, theirs = put(reg, "I prefer tea"), put(reg, "I prefer coffee", THEIRS)
    run, out = applied(reg)
    reg.clock.now += (sb.RETENTION_DAYS - 1) * 86400
    backfill(reg).report(run)
    assert set(outcomes(reg)) == {mine, theirs}
    reg.clock.now += 2 * 86400
    assert backfill(reg).report(run)["outcomes"] == {}
    assert list(outcomes(reg)) == [mine]
    assert undo(reg, out["apply_run"])["counts"] == {"undone": 1}


# ── undo ─────────────────────────────────────────────────────────────────


def test_undo_restores_the_scope_and_keeps_the_history(reg):
    repo, org = put(reg, "I prefer tea"), put(reg, "I prefer coffee", scope="org")
    run = backfill(reg).preview()["preview_run"]
    approved = approve(reg, run)
    out = backfill(reg).apply(*approved)
    undone = undo(reg, out["apply_run"])
    assert undone["counts"] == {"undone": 2}
    for oid, scope in ((repo, "repo"), (org, "org")):
        now = reg.get(oid)
        assert (now["scope"], now["scope_owner"], now["status"]) == (scope, "", "recorded")
        versions = ProvenanceStore(reg).evidence_for(oid, ps.mine())["versions"]
        assert sorted(v["scope"] for v in versions)[-2:] == sorted(["personal", scope])[-2:]
        # The check that a switch to shared on the page queues.
        assert now["conflict_check"] == "pending" and reg.conflict_check_reason(oid) == QUEUED
    # The history says who changed it and why, so nothing else is kept.
    assert _receipts(reg) == []
    assert undo(reg, out["apply_run"])["counts"] == {}
    before = records(reg)
    assert backfill(reg).apply(*approved)["counts"] == {}
    # Nor does a new preview offer what somebody took back.
    assert backfill(reg).preview()["counts"] == {"unclear": 2}
    assert records(reg) == before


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
    assert undo(reg, out["apply_run"])["counts"] == {"skipped_changed": 1}
    assert reg.get(oid) == before


def test_undo_leaves_a_decision_whose_repository_went_away(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    _, out = applied(reg)
    approval = says(reg, sb.undo_title(out["apply_run"]))
    kept = _receipts(reg), records(reg)
    with monkeypatch.context() as patch:
        patch.setattr(sb, "record_visible", lambda obj: False)
        skipped = backfill(reg).undo(out["apply_run"], approval)["counts"]
        assert skipped == {"skipped_changed": 1}
    assert (_receipts(reg), records(reg)) == kept
    assert undo(reg, out["apply_run"])["counts"] == {"undone": 1}
    assert reg.get(oid)["scope"] == "repo"


def test_undo_refuses_what_is_no_apply_run(reg):
    put(reg, "I prefer tea")
    run, _ = applied(reg)
    for wrong in (run, "apply_run_missing"):
        with pytest.raises(RegistryError):
            backfill(reg).undo(wrong, "")


# ── who may run it, and where its text goes ──────────────────────────────


def test_only_an_approved_operator_runs_it(reg):
    oid = put(reg, "I prefer tea")
    run = backfill(reg).preview()["preview_run"]
    confirm = backfill(reg).report(run, OWNER)["confirm"]
    passes = ScopeBackfill(reg, access=ps.mine(), classify=Classify(), model="m-1")
    for call in (
        passes.preview,
        lambda: passes.report(run),
        lambda: passes.apply(run, confirm, ""),
        lambda: passes.undo("apply_" + run, ""),
        lambda: passes.discard(run),
    ):
        with pytest.raises(AccessDenied):
            call()
    assert reg.get(oid)["scope"] == "repo"


def test_the_operator_is_checked_again_before_each_change(reg, monkeypatch):
    first, second = sorted((put(reg, "I prefer tea"), put(reg, "I prefer coffee")))
    run = backfill(reg).preview()["preview_run"]
    approved = approve(reg, run)
    passes = backfill(reg)
    apply_one = passes._apply_one

    def then_revoked(*args):
        out = apply_one(*args)
        rp.install(rp.manifest(import_operators=[]))
        return out

    monkeypatch.setattr(passes, "_apply_one", then_revoked)
    with pytest.raises(AccessDenied):
        passes.apply(*approved)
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
    assert sb.main(["preview", "--model", "m-1"]) == 1
    capsys.readouterr()
    assert sb.main(["questions", "--model", "m-1"]) == 0
    instructions, question = map(json.loads, capsys.readouterr().out.splitlines())
    assert "personal_preference" in instructions["instructions"]
    answer = {**question, "label": "personal_preference", "confidence": 1}
    (tmp_path / "answers").write_text(json.dumps(answer))
    preview = ["preview", "--model", "m-1", "--answers", str(tmp_path / "answers")]
    assert sb.main(preview) == 0
    run = json.loads(capsys.readouterr().out)["preview_run"]
    assert sb.main(["report", "--run", run]) == 0
    assert "I prefer tea" in capsys.readouterr().out
    assert sb.main(["report", "--run", run, "--owner", OWNER.upper(), "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    apply = ["apply", "--preview-run", run, "--confirm", report["confirm"]]
    with pytest.raises(SystemExit):
        sb.main(apply)
    capsys.readouterr()
    assert sb.main([*apply, "--approval", says(reg, report["approval_title"])]) == 0
    apply_run = json.loads(capsys.readouterr().out)["apply_run"]
    assert reg.get(oid)["scope"] == "personal"
    approval = says(reg, sb.undo_title(apply_run))
    assert sb.main(["undo", "--run", apply_run, "--approval", approval]) == 0
    assert reg.get(oid)["scope"] == "repo"
    assert sb.main(["discard", "--run", run]) == 0


def test_the_migration_is_packaged():
    assert "056_scope_backfill" in {f"{m.version:03}_{m.name}" for m in migrations.available()}
