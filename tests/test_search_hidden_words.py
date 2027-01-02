"""HAI-16480: words a reader may not see change nothing about their search.

Each case builds the same registry twice. Only the words a bot's record quotes
from a person differ, so any difference in what another reader's search answers
is a leak. Every person and phrase here is synthetic.
"""

from __future__ import annotations

import asyncio
import queue
import random
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from types import SimpleNamespace

import psycopg
import pytest

from mira.registry import (
    Actor,
    live_indexes,
    mcp,
    readable_words,
    search_rank,
    search_words,
    set_registry,
    side_reads,
    wording,
)
from mira.registry.db import DecisionSearchTimeout, RegistryDB
from mira.registry.prompt import search_approved
from mira.registry.question_judgments import COUNTED
from mira.registry.review_decisions import _DecisionReads
from mira.registry.service import Registry
from mira.registry.wording import BOT_STEERING, HAND_TYPED, HIDDEN, NOBODY, Viewer
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database

REPO = "example/widget"
TYPIST = "pat@example.com"
READERS = {
    "typist": Viewer(frozenset({TYPIST})),
    "someone else": Viewer(frozenset({"sam@example.com"})),
    "nobody": NOBODY,
}
OTHER = READERS["someone else"]
AGENT = Actor("agent", "example-agent", model="example-model")
# A person's words, and the words that stand in their place in the twin registry.
SAID = "always keep the zeppelin lantern beside copper kettles"
ELSE = "always keep the ordinary bucket beside garden fences"
FILLER = [(f"Filler {i}", "Nothing to see.") for i in range(150)]


@pytest.fixture(params=BACKENDS)
def make(request, tmp_path):
    """Build a registry from ``(title, body)`` bot records, newest last."""
    with ExitStack() as stack:
        stack.enter_context(rp.policy())

        def build(rows, said=SAID, *, indexed=True) -> Registry:
            number = build.count = getattr(build, "count", 0) + 1
            where = (
                {"path": str(tmp_path / f"{number}.db")}
                if request.param == "sqlite"
                else {"url": stack.enter_context(fresh_database(request.param))}
            )
            reg = Registry(RegistryDB(**where))
            stack.callback(reg.db.close)
            build.where = where
            with reg.db.transaction():
                add(reg, 0, "Kept", said, wording_source=HAND_TYPED, typed_by=TYPIST)
                for i, (title, body) in enumerate(rows, 1):
                    add(reg, i, title, body.replace("{said}", said))
            if not indexed:
                reg.db.execute(
                    "DELETE FROM registry_split_state WHERE name = ?", (search_words.READY,)
                )
                search_words._ready_cache.clear()
                assert not search_words.ready(reg.db)
            return reg

        yield build


def add(reg: Registry, number: int, title: str, body: str, **fields) -> str:
    row = reg._blank("decision", AGENT)
    row.update(
        {
            "id": f"dec_{number:012x}",
            "title": title,
            "body": body,
            "repo": REPO,
            "wording_source": BOT_STEERING,
            "created_at": 1000.0 + number,
            **fields,
        }
    )
    reg._write(row, insert=True)
    return row["id"]


def ranked(reg: Registry, query: str, viewer: Viewer, limit: int = 10, **options) -> tuple:
    page, next_offset, view, offsets, _ = reg.decision_search_page(
        query,
        concept=None,
        repo=None,
        path=None,
        symbol=None,
        statuses=["recorded"],
        access=None,
        viewer=viewer,
        limit=limit,
        offset=0,
        expected_view=None,
        grouped=False,
        promoted=[],
        **options,
    )
    return [r["title"] for r in page["items"]], page["has_more"], next_offset, view, offsets


def listed(reg: Registry, query: str, viewer: Viewer, match: str = "any") -> tuple:
    rows, more = reg.search_page(query, match=match, viewer=viewer)
    return [r["title"] for r in rows], more, reg.search_count(query, match=match, viewer=viewer)


CASES = {
    "order": ("gauge zeppelin", [("Gauge A", "Plain."), ("Gauge B", 'Pat: "{said}".')]),
    "order, unquoted copy": ("gauge zeppelin", [("Gauge A", "Plain."), ("Gauge B", "So {said}.")]),
    "matches": (
        "common zeppelin",
        [*[(f"Common {i}", "Plain.") for i in range(20)], ("Common Q", 'Pat: "{said}".')],
    ),
    "count": ("zeppelin", [(f"Note {i}", 'Pat: "{said}".') for i in range(405)]),
}


@pytest.mark.parametrize("indexed", [True, False], ids=["index", "scan"])
@pytest.mark.parametrize("case", CASES)
def test_hidden_words_change_nothing_for_another_reader(make, case, indexed):
    query, rows = CASES[case]
    rows = [*rows, *FILLER]
    said, other = make(rows, SAID, indexed=indexed), make(rows, ELSE, indexed=indexed)
    for name in ("someone else", "nobody"):
        viewer = READERS[name]
        for search in (ranked, listed):
            assert search(said, query, viewer) == search(other, query, viewer), name
    # The person who typed them still finds them, in a copy that is not a quotation.
    if case == "order, unquoted copy":
        assert ranked(said, query, READERS["typist"])[0][0] == "Gauge B"
        assert listed(said, query, READERS["typist"])[0][0] == "Gauge B"


def question_total(reg: Registry, query: str, viewer: Viewer) -> tuple:
    """The page and match total an asking agent is given to judge."""
    with reg.decision_search_reader(time.monotonic() + 60) as reader:
        page = ranked(reader, query, viewer, limit=8, keep_rulings=True)
        return page, reader.search_total


@pytest.mark.parametrize("indexed", [True, False], ids=["index", "scan"])
@pytest.mark.parametrize("plain, total", [(12, 12), (COUNTED + 5, COUNTED)])
def test_hidden_words_do_not_change_a_questions_match_total(make, plain, total, indexed):
    """Hidden matches neither add to the total nor push it to "at least"."""
    rows = [(f"Gauge release {i}", "Plain.") for i in range(plain)]
    rows += [(f"Note {i}", 'Pat: "{said}".') for i in range(COUNTED + 30)]
    said, other = make(rows, SAID, indexed=indexed), make(rows, ELSE, indexed=indexed)
    for viewer in (OTHER, NOBODY):
        found = question_total(said, "gauge release zeppelin", viewer)
        assert found == question_total(other, "gauge release zeppelin", viewer)
        assert found[1] == total


@pytest.mark.parametrize("indexed", [True, False], ids=["index", "scan"])
def test_the_hidden_marker_is_not_searchable(make, indexed):
    reg = make([("Release rule", 'Pat: "the exact words are ours".')], indexed=indexed)
    for viewer in (OTHER, NOBODY):
        for word in ("exact", "words", "hidden"):
            assert ranked(reg, word, viewer)[0] == []
            for match in ("all", "any"):
                assert listed(reg, word, viewer, match) == ([], False, 0)


@pytest.mark.parametrize("indexed", [True, False], ids=["index", "scan"])
def test_a_search_with_no_viewer_reads_every_word(make, indexed):
    reg = make([("Gauge A", "Plain."), ("Gauge B", "So {said}.")], indexed=indexed)
    assert set(ranked(reg, "zeppelin", None)[0]) == {"Kept", "Gauge B"}


@pytest.mark.parametrize("indexed", [True, False], ids=["index", "scan"])
@pytest.mark.parametrize(
    "text, query",
    [
        ("Zürich audit", "zürich"),
        ("A naïve plan", "naïve"),
        ("The re-check step", "re-check"),
        ("x" * search_words.MAX_WORD, "x" * search_words.MAX_WORD),
    ],
    ids=["accent", "accent inside", "hyphen", "longest indexed word"],
)
def test_hiding_something_else_loses_no_readable_word(make, text, query, indexed):
    """A record that hides a quote matches its other words as its twin without one does."""
    rows = [("Twin", f"{text}."), ("Quotes", f'{text}. Pat: "{{said}}".'), (f"{text} Q", "{said}")]
    reg = make([*rows, *FILLER], indexed=indexed)
    for viewer in (OTHER, NOBODY):
        assert set(ranked(reg, query, viewer)[0]) == {"Twin", "Quotes", f"{text} Q"}


def corpus(seed: int, size: int = 120) -> list[tuple[str, str]]:
    rng = random.Random(seed)
    vocabulary = [*SAID.split(), "gauge", "release", "audit", "review", "window", "ledger"]
    rows = []
    for _ in range(size):
        body = " ".join(rng.choices(vocabulary, k=rng.randint(4, 14)))
        body += rng.choice(["", "", " so {said}", ' Pat: "{said}"', "\n> {said}\n"])
        rows.append((" ".join(rng.choices(vocabulary, k=3)), body))
    return rows


def expected(reg: Registry, terms: list[str], viewer: Viewer, cap: int, indexed: bool) -> list[str]:
    """The ranking worked out from every record as this reader is shown it."""
    rows = reg._select("status = 'recorded'", [], kind="decision")
    found = []
    for row, seen in zip(
        rows, wording.present(reg.db, [dict(r) for r in rows], viewer), strict=True
    ):
        readable = seen["wording_source"] != HAND_TYPED or seen["wording"]["visible"]
        title = seen["title"].replace(HIDDEN, " ") if readable else ""
        text = f"{title} {seen['body'].replace(HIDDEN, ' ') if readable else ''}".lower()
        words = search_rank.words(text)
        hits = sum(any(w.startswith(t) for w in words) if indexed else t in text for t in terms)
        if hits:
            key = (-hits, -row["confidence"], -row["created_at"], row["id"])
            found.append(
                (
                    key,
                    search_rank.Candidate(
                        row["id"], title, text, False, row["confidence"], row["created_at"]
                    ),
                )
            )
    found.sort(key=lambda f: f[0])
    return search_rank.rank([c for _, c in found[:cap]], terms, len(rows))


@pytest.mark.parametrize("indexed", [True, False], ids=["index", "scan"])
@pytest.mark.parametrize("cap", [7, 40, 1000])
def test_the_ranking_equals_one_made_from_what_the_reader_is_shown(make, monkeypatch, cap, indexed):
    """Also when hidden words would have pushed records into the cut."""
    monkeypatch.setattr(search_rank, "CANDIDATE_CAP", cap)
    monkeypatch.setattr(search_words, "_CHUNK", 5)
    monkeypatch.setattr(search_words, "_SPARE", 5)
    reg = make(corpus(cap), indexed=indexed)
    # Records the index does not hold yet are read from their text.
    reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id LIKE ?", ("%5",))
    for viewer in READERS.values():
        for query in ("zeppelin", "gauge zeppelin", "copper kettles release audit", "always keep"):
            terms = search_rank.query_terms(query)
            reader = readable_words.Reader(reg.db, viewer)
            scope = {
                "kind": "decision",
                "kinds": None,
                "concept": None,
                "repo": None,
                "path": None,
                "symbol": None,
                "statuses": ["recorded"],
                "who": None,
                "access": None,
                "match": "any",
                "viewer": viewer,
            }
            where, params, order, order_params, _ = reg._search_where(
                "" if indexed else " ".join(terms), **scope
            )
            got = (
                reg._indexed_ranked_ids(terms, where, params, viewer, reader)
                if indexed
                else reg._ranked_ids(
                    terms, where, params, (order, order_params), scope, viewer, reader
                )
            )
            assert got == expected(reg, terms, viewer, cap, indexed), query


# ── the kept answers ─────────────────────────────────────────────────


def kept(reg: Registry) -> readable_words._Kept:
    return readable_words._KEPT[getattr(reg.db, "wording_cache_key", None) or reg.db]


def test_one_readers_answer_is_never_given_to_another(make):
    reg = make([("Gauge B", "So {said}.")])
    typist = READERS["typist"]
    for viewer, titles in [(typist, ["Gauge B", "Kept"]), (OTHER, []), (NOBODY, [])] * 2:
        assert sorted(ranked(reg, "zeppelin", viewer)[0]) == titles
    # Whoever typed the words has an answer apart from everyone else's.
    assert set(kept(reg).own) == {((typist.identities, typist.is_agent), "dec_000000000001")}
    answers = {entry[2] for entry in kept(reg).shared.values()}
    assert "zeppelin" in repr(kept(reg).own) and "zeppelin" not in repr(answers)


def test_kept_answers_hold_no_hidden_word(make):
    reg = make([("Gauge B", "So {said}."), ("Gauge C", 'Pat: "{said}".'), ("Gauge D", "Zeppelin.")])
    for viewer in (OTHER, NOBODY):
        ranked(reg, "gauge zeppelin", viewer)
    answers = [entry[2] for entry in kept(reg).shared.values()]
    assert None in answers and len(set(answers)) > 1
    everything = repr(list(kept(reg).shared.items()))
    assert not kept(reg).own
    assert not any(word in everything for word in ("zeppelin", "lantern", "kettles"))


def test_kept_answers_are_bounded_and_reused(make, monkeypatch):
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(30)])
    scrubs = []
    scrub = wording.Redactor.searchable
    monkeypatch.setattr(
        wording.Redactor,
        "searchable",
        lambda self, info: scrubs.append(info.id) or scrub(self, info),
    )
    first = ranked(reg, "gauge", OTHER)
    assert len(scrubs) == 30
    # A full rebuild that finds the same private wording keeps every answer.
    wording._install(reg.db, wording._full_build(reg.db))
    assert ranked(reg, "gauge", OTHER) == first and len(scrubs) == 30
    monkeypatch.setattr(readable_words, "KEPT_SHARED", 10)
    assert ranked(reg, "gauge", OTHER) == first
    assert len(kept(reg).shared) == 10


CHANGES = {
    # A second person's record now holds the words, so they are private.
    "private wording": lambda reg: add(
        reg, 9000, "Typed", ELSE, wording_source=HAND_TYPED, typed_by="lee@example.com"
    ),
    # The bot's text now quotes them.
    "the record": lambda reg: reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE title = ?",
        (f'Pat: "{ELSE}".', "Gauge B"),
    ),
}


@pytest.mark.parametrize("instance", ["same server", "another server"])
@pytest.mark.parametrize("change", CHANGES)
def test_a_change_is_noticed_by_the_next_search(make, change, instance):
    reg = make([("Gauge B", f"So {ELSE}."), ("Gauge A", "Plain."), *FILLER])
    assert ranked(reg, "bucket", OTHER)[0] == ["Gauge B"]
    writer = reg
    if instance == "another server":
        writer = Registry(RegistryDB(**make.where))
    try:
        CHANGES[change](writer)
    finally:
        if writer is not reg:
            writer.db.close()
    assert ranked(reg, "bucket", OTHER)[0] == []


def typed_during_a_read(reg, monkeypatch, *, halfway: bool) -> None:
    """Read a record while someone's typed copy of its words is saved."""
    check = wording.Redactor.hides_nothing

    def slow(self, info):
        monkeypatch.setattr(wording.Redactor, "hides_nothing", check)
        answer = check(self, info)
        assert answer
        CHANGES["private wording"](reg)
        if halfway:
            # The new wording is being counted: some of its runs are in already.
            state = wording._INDEX[reg.db]
            state._count(hash(tuple(ELSE.split()[:6])), "lee@example.com", 1)
        else:
            wording.hand_index(reg.db, OTHER)
        return answer

    monkeypatch.setattr(wording.Redactor, "hides_nothing", slow)
    readable_words.Reader(reg.db, OTHER).words(["dec_000000000001", "dec_000000000002"])


def test_an_answer_made_during_a_change_is_not_used_after_it(make, monkeypatch):
    reg = make([("Gauge A", f"So {ELSE}."), ("Gauge B", "Plain.")])
    typed_during_a_read(reg, monkeypatch, halfway=False)
    seen = checks(monkeypatch)
    assert ranked(reg, "bucket", OTHER)[0] == []
    ranked(reg, "gauge", OTHER)
    # The one the change cannot touch is still kept.
    assert "Gauge A" in seen and "Gauge B" not in seen


def test_nothing_is_kept_while_a_change_is_half_made(make, monkeypatch):
    reg = make([("Gauge A", f"So {ELSE}."), ("Gauge B", "Plain.")])
    typed_during_a_read(reg, monkeypatch, halfway=True)
    assert not kept(reg).shared and not kept(reg).own


def checks(monkeypatch) -> list[str]:
    """The records checked for hidden words from now on."""
    seen = []
    check = wording.Redactor.hides_nothing
    monkeypatch.setattr(
        wording.Redactor,
        "hides_nothing",
        lambda self, info: seen.append(info.title) or check(self, info),
    )
    return seen


def test_new_private_wording_rechecks_only_records_that_share_its_words(make, monkeypatch):
    reg = make([("Gauge A", "Plain."), ("Gauge B", f"So {ELSE}."), ("Gauge C", "So {said}.")])
    ranked(reg, "gauge", OTHER)
    seen = checks(monkeypatch)
    CHANGES["private wording"](reg)
    assert ranked(reg, "bucket", OTHER)[0] == []
    ranked(reg, "gauge", OTHER)
    assert set(seen) == {"Gauge B", "Typed"}
    # Taking the wording away again brings the match back.
    reg.db.execute("DELETE FROM registry_decisions WHERE title = 'Typed'")
    assert ranked(reg, "bucket", OTHER)[0] == ["Gauge B"]


def test_a_kept_answer_goes_when_a_run_with_the_same_hash_becomes_private(make, monkeypatch):
    """HAI-16787: runs are kept as hashes, so a kept answer has to follow the hash too."""
    other = "seven quiet harbors open before dawn"
    same = {tuple(ELSE.split()[:6]), tuple(other.split())}
    monkeypatch.setattr(wording, "hash", lambda v: 7 if v in same else hash(v), raising=False)
    reg = make([("Gauge B", f"Plan: {ELSE}.")])
    assert ranked(reg, "bucket", OTHER)[0] == ["Gauge B"]
    typed = add(reg, 9000, "Typed", other, wording_source=HAND_TYPED, typed_by=TYPIST)
    assert ranked(reg, "bucket", OTHER)[0] == []
    # The same person's record now holds the other run, so the index looks the same.
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (" ".join(ELSE.split()[:6]), typed),
    )
    assert ranked(reg, "bucket", OTHER)[0] == []


def test_a_kept_answer_goes_when_distinct_run_hashes_have_equal_signed_half_hashes(
    make, monkeypatch
):
    old = "seven quiet harbors open before dawn"
    new = "an ordinary bucket stands beside fences"
    run_hashes = {tuple(old.split()): -0xFFFFFFFF, tuple(new.split()): -0x1FFFFFFFF}
    monkeypatch.setattr(
        wording, "hash", lambda value: run_hashes.get(value, hash(value)), raising=False
    )
    reg = make([("Gauge B", new)])
    typed = add(reg, 9000, "Typed", old, wording_source=HAND_TYPED, typed_by=TYPIST)
    assert ranked(reg, "bucket", OTHER)[0] == ["Gauge B"]
    assert "dec_000000000001" in kept(reg).shared

    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, updated_at = updated_at + 1 WHERE id = ?",
        (new, typed),
    )
    assert ranked(reg, "bucket", OTHER)[0] == []


def test_changes_too_old_to_know_recheck_everything(make, monkeypatch):
    monkeypatch.setattr(wording, "_CHANGES", 3)
    reg = make([("Gauge A", "Plain.")])
    ranked(reg, "gauge", OTHER)
    state = wording._INDEX[reg.db]
    before = state.mark
    for i in range(wording._CHANGES + 1):
        words = " ".join(f"word{i}n{n}" for n in range(8))
        add(reg, 9000 + i, "Typed", words, wording_source=HAND_TYPED, typed_by=TYPIST)
        wording.hand_index(reg.db, OTHER)
    assert before not in state.changed(state.mark)[0]
    seen = checks(monkeypatch)
    ranked(reg, "gauge", OTHER)
    assert seen == ["Gauge A"]


def test_one_check_serves_every_reader(make, monkeypatch):
    reg = make([(f"Gauge {i}", "Plain.") for i in range(5)] + [("Gauge B", "So {said}.")])
    seen = checks(monkeypatch)
    for viewer in READERS.values():
        assert len(ranked(reg, "gauge", viewer)[0]) == 6
    assert sorted(seen) == [*(f"Gauge {i}" for i in range(5)), "Gauge B"]


def test_a_started_server_has_checked_every_record(make, monkeypatch):
    reg = make([*corpus(3), *FILLER])
    readable_words.warm(reg.db)
    assert set(kept(reg).shared) == {r["id"] for r in reg._select("1 = 1", [])}
    seen = checks(monkeypatch)
    for viewer in READERS.values():
        for query in ("zeppelin", "gauge release", "filler 7"):
            assert ranked(reg, query, viewer, limit=200)[0]
    assert not seen


class StartupPass:
    """``warm`` on a thread of its own. It tells when it is blocked and when it ended."""

    def __init__(self, reg, monkeypatch, stop=None) -> None:
        self.checked = checks(monkeypatch)
        self.steps: queue.Queue[str] = queue.Queue()
        self.woken: list[bool] = []  # for each wait that is over: by a signal, not by time
        self.condition = readable_words.LOOKUPS._none_runs
        wait = self.condition.wait

        def noted(timeout=None):
            self.steps.put("blocked")
            self.woken.append(wait(timeout))
            return self.woken[-1]

        def run():
            try:
                readable_words.warm(reg.db, stop)
            finally:
                self.steps.put("ended")

        monkeypatch.setattr(self.condition, "wait", noted)
        self.thread = threading.Thread(target=run, daemon=True)

    def next_step(self) -> str:
        step = self.steps.get(timeout=20)
        # A blocked pass holds this lock until it really waits.
        with self.condition:
            return step


def lookup_beside_the_startup_pass(reg, monkeypatch, tool: str) -> tuple[str, int, StartupPass]:
    """What the pass came to during one ``tool`` call, and the decisions it had checked."""
    startup = StartupPass(reg, monkeypatch)
    during = []

    async def search(*_args, **_kwargs):
        startup.thread.start()
        step = await asyncio.to_thread(startup.next_step)
        during.append((step, len(startup.checked)))

    monkeypatch.setattr(mcp, "_bounded_decision_search", search)
    monkeypatch.setattr(mcp, "context_for_actor", lambda _actor: None)
    set_registry(reg)
    try:
        asyncio.run(mcp._call_tool(tool, {"query": "gauge"}, Actor("agent", "a"), None))
    finally:
        set_registry(None)
    return *during[0], startup


def test_the_startup_pass_gives_way_to_a_lookup_beside_a_save(make, monkeypatch):
    """Both need the interpreter, and each statement of the lookup waited for it (HAI-17016)."""
    reg = make([(f"Gauge {i}", "Plain.") for i in range(20)])
    monkeypatch.setattr(readable_words, "_GIVE_WAY_SECONDS", 600.0)
    step, checked, startup = lookup_beside_the_startup_pass(reg, monkeypatch, "search_decisions")
    assert (step, checked) == ("blocked", 0)
    # The end of the lookup wakes it, long before its time is up, and it does all its work.
    assert startup.next_step() == "ended"
    assert startup.woken == [True]
    assert len(startup.checked) == len(kept(reg).shared) == 21


def test_the_startup_pass_goes_on_beside_the_searches_of_agents_and_reviews(make, monkeypatch):
    """They never stop on a busy server, so the pass would hardly run."""
    reg = make([(f"Gauge {i}", "Plain.") for i in range(20)])
    monkeypatch.setattr(readable_words, "_GIVE_WAY_SECONDS", 600.0)
    step, checked, _ = lookup_beside_the_startup_pass(reg, monkeypatch, "get_live_decisions")
    assert (step, checked) == ("ended", 21)


def test_the_startup_pass_stays_blocked_until_the_last_of_overlapping_lookups_ends(
    make, monkeypatch
):
    reg = make([(f"Gauge {i}", "Plain.") for i in range(20)])
    monkeypatch.setattr(readable_words, "_GIVE_WAY_SECONDS", 600.0)
    startup = StartupPass(reg, monkeypatch)
    first, second = ExitStack(), ExitStack()
    with second:
        with first:
            first.enter_context(readable_words.LOOKUPS.running())
            startup.thread.start()
            assert startup.next_step() == "blocked"
            second.enter_context(readable_words.LOOKUPS.running())
        with startup.condition:
            startup.condition.notify_all()  # even a pass that wakes up now has to wait again
        assert startup.next_step() == "blocked"
        assert not startup.checked
    assert startup.next_step() == "ended"
    assert len(kept(reg).shared) == 21


def test_the_startup_pass_waits_two_seconds_at_most_in_each_batch(make, monkeypatch):
    """The lookup begins within the first batch and never ends."""
    reg = make([(f"Gauge {i}", "Plain.") for i in range(20)])
    monkeypatch.setattr(readable_words, "_WARM_BATCH", 7)
    clock = SimpleNamespace(wall=0.0)
    waited: list[tuple[int, float]] = []
    seen = checks(monkeypatch)
    check = wording.Redactor.hides_nothing

    def wait(timeout=None):
        # It wakes up often, for no reason. That must not give it more time.
        spent = min(timeout, 0.75)
        waited.append((len(seen), spent))
        clock.wall += spent
        return False

    with ExitStack() as lookup:

        def begins(self, info):
            if not seen:
                lookup.enter_context(readable_words.LOOKUPS.running())
            return check(self, info)

        monkeypatch.setattr(wording.Redactor, "hides_nothing", begins)
        monkeypatch.setattr(readable_words.LOOKUPS._none_runs, "wait", wait)
        monkeypatch.setattr(
            readable_words,
            "time",
            SimpleNamespace(
                monotonic=lambda: clock.wall, thread_time=lambda: 0.0, sleep=lambda _: None
            ),
        )
        readable_words.warm(reg.db)
    assert waited == [(at, spent) for at in (1, 7, 14) for spent in (0.75, 0.75, 0.5)]
    assert len(kept(reg).shared) == 21


def test_the_startup_pass_ends_however_long_lookups_run(make, monkeypatch):
    reg = make([(f"Gauge {i}", "Plain.") for i in range(20)])
    monkeypatch.setattr(readable_words, "_GIVE_WAY_SECONDS", 0.05)
    with readable_words.LOOKUPS.running():
        readable_words.warm(reg.db)
        assert len(kept(reg).shared) == 21


def test_a_lookup_that_fails_no_longer_holds_up_the_startup_pass():
    with pytest.raises(ValueError), readable_words.LOOKUPS.running():
        with readable_words.LOOKUPS.running():
            pass
        assert readable_words.LOOKUPS.wait(0.01) == 0.0  # one of two still runs
        raise ValueError
    assert readable_words.LOOKUPS.wait(5.0) == 5.0


def test_the_startup_pass_stays_stopped_when_the_next_lookup_begins_at_once(monkeypatch):
    lookups = readable_words._Lookups()
    first, second = lookups.running(), lookups.running()
    waits: queue.Queue[None] = queue.Queue()
    wait = lookups._none_runs.wait

    def noted(timeout=None):
        waits.put(None)
        return wait(timeout)

    monkeypatch.setattr(lookups._none_runs, "wait", noted)
    first.__enter__()
    with ThreadPoolExecutor(1) as pool:
        left = pool.submit(lookups.wait, 60.0)
        try:
            waits.get(timeout=20)
            with lookups._none_runs:  # so the waiting thread cannot wake up in between
                first.__exit__(None, None, None)
                second.__enter__()
            waits.get(timeout=20)  # it woke up, saw the second and waits again
            assert not left.done()
        finally:
            second.__exit__(None, None, None)
        assert left.result(20) > 0


def test_a_startup_pass_told_to_end_does_not_wait_for_a_lookup(make, monkeypatch):
    reg = make([("Gauge A", "Plain.")])
    monkeypatch.setattr(readable_words, "_GIVE_WAY_SECONDS", 600.0)
    stop = threading.Event()
    startup = StartupPass(reg, monkeypatch, stop)
    with readable_words.LOOKUPS.running():
        startup.thread.start()
        assert startup.next_step() == "blocked"
        stop.set()
        startup.thread.join(20)
        assert not startup.thread.is_alive()
    assert not startup.checked


@pytest.mark.parametrize("lookup", [True, False], ids=["blocked by a lookup", "at work"])
def test_a_startup_pass_told_to_end_leaves_the_rest_of_its_batch(make, monkeypatch, lookup):
    reg = make([(f"Gauge {i}", "Plain.") for i in range(20)])
    monkeypatch.setattr(readable_words, "_GIVE_WAY_SECONDS", 600.0)
    stop = threading.Event()
    startup = StartupPass(reg, monkeypatch, stop)
    check, prepare = wording.Redactor.hides_nothing, readable_words.Reader.prepare
    used = []

    def noted(self, *args):
        used.append(self.db)
        return prepare(self, *args)

    monkeypatch.setattr(readable_words.Reader, "prepare", noted)
    with ExitStack() as running:

        def third(self, info):
            if len(startup.checked) == 2:
                if lookup:
                    running.enter_context(readable_words.LOOKUPS.running())
                else:
                    stop.set()
            return check(self, info)

        monkeypatch.setattr(wording.Redactor, "hides_nothing", third)
        startup.thread.start()
        if lookup:
            assert startup.next_step() == "blocked"
            stop.set()
        startup.thread.join(20)
        assert not startup.thread.is_alive()
        assert len(startup.checked) == 3
    # Its connection had settings of its own, so no other reader gets it.
    assert len(used) == 1
    assert all(idle is not used[0] for idle, _ in reg.db._readers)
    # The next pass does all the work.
    readable_words.warm(reg.db)
    assert len(kept(reg).shared) == 21


def test_a_startup_pass_told_to_end_prepares_no_more_answers_for_agents(make, monkeypatch):
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(5)])
    stop, made = threading.Event(), []
    answer = readable_words._answer

    def second(redactor, info):
        if redactor.viewer != NOBODY:
            made.append(info.id)
            if len(made) == 2:
                stop.set()
        return answer(redactor, info)

    monkeypatch.setattr(readable_words, "_answer", second)
    readable_words.warm(reg.db, stop)
    assert len(made) == 2
    readable_words.warm(reg.db)
    assert len(kept(reg).own) == 5


def same_stamps(reg, monkeypatch) -> None:
    """Kept answers hold here as they do on PostgreSQL, the only one with row versions."""
    if not reg.db.postgres:
        stamps = lambda db, ids: db.execute("SELECT 1") and dict.fromkeys(ids, ("same",))  # noqa: E731
        monkeypatch.setattr(wording, "text_stamps", stamps)


def work_after(monkeypatch, stop) -> list[str]:
    """The statements and the writes of kept answers that began once ``stop`` was set."""
    late: list[str] = []

    def noted(owner, name):
        step = getattr(owner, name)

        def run(*args, **kwargs):
            if stop.is_set():
                late.append(name)
            return step(*args, **kwargs)

        monkeypatch.setattr(owner, name, run)

    noted(RegistryDB, "execute")
    noted(readable_words, "_store")
    noted(readable_words, "_store_spare")
    return late


@pytest.mark.parametrize(
    ("step", "agents", "at"),
    [
        ("changed_since", False, 1),
        ("changed_since", False, 6),
        ("_current", False, 1),
        ("_current", True, 1),
    ],
)
def test_a_startup_pass_told_to_end_checks_no_more_kept_answers(
    make, monkeypatch, step, agents, at
):
    """New private wording makes the next pass look at each of the six kept answers again."""
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(5)])
    same_stamps(reg, monkeypatch)
    readable_words.warm(reg.db)
    assert (len(kept(reg).shared), len(kept(reg).own)) == (6, 5)
    CHANGES["private wording"](reg)
    stop, looked = threading.Event(), []
    owner = readable_words.Reader if step == "_current" else wording.HandRuns
    before = getattr(owner, step)

    def noted(self, *args):
        if step == "changed_since" or (self.viewer != NOBODY) == agents:
            looked.append(args)
            if len(looked) == at:
                stop.set()
        return before(self, *args)

    monkeypatch.setattr(owner, step, noted)
    late = work_after(monkeypatch, stop)
    readable_words.warm(reg.db, stop)
    assert len(looked) == at
    assert not late


PHASES = ["index", "shared", "typed in", "index", "index", "own", "own"]


@pytest.mark.parametrize("count", range(1, len(PHASES) + 1))
def test_a_startup_pass_told_to_end_begins_no_next_phase(make, monkeypatch, count):
    """The stop comes as one phase is done: the next reads nothing and keeps nothing."""
    reg = make([("Gauge A", "So {said}."), ("Gauge B", f"So {ELSE}.")])
    CHANGES["private wording"](reg)
    same_stamps(reg, monkeypatch)
    readable_words.warm(reg.db)
    assert len(kept(reg).own) == 2
    # Every shared answer is kept, so the texts for the agents' answers are not read yet.
    kept(reg).own.clear()
    stop, done = threading.Event(), []

    def ends(name, step):
        def run(*args):
            out = step(*args)
            done.append(name)
            if len(done) == count:
                stop.set()
            return out

        return run

    reader = readable_words.Reader
    with monkeypatch.context() as patch:
        patch.setattr(wording, "hand_index", ends("index", wording.hand_index))
        patch.setattr(reader, "_shared", ends("shared", reader._shared))
        patch.setattr(reader, "_typed_in", staticmethod(ends("typed in", reader._typed_in)))
        patch.setattr(reader, "_own", ends("own", reader._own))
        late = work_after(patch, stop)
        readable_words.warm(reg.db, stop)
        assert done == PHASES[:count]
        assert not late and not kept(reg).own
    readable_words.warm(reg.db)
    assert len(kept(reg).own) == 2


class StopWhileWaiting:
    """The lock of the kept answers. The stop comes while the pass waits for it, the ``at``-th time."""

    def __init__(self, stop, at) -> None:
        self.lock, self.stop, self.at, self.taken = threading.Lock(), stop, at, 0

    def __enter__(self) -> None:
        self.lock.acquire()
        self.taken += 1
        if self.taken == self.at:
            self.stop.set()

    def __exit__(self, *_error) -> None:
        self.lock.release()


@pytest.fixture
def stopped(make, monkeypatch):
    """Five decisions with a person's words, and how to check a pass that was told to end."""
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(5)])
    same_stamps(reg, monkeypatch)
    readable_words.warm(reg.db)
    whole = dict(kept(reg).shared), dict(kept(reg).own)
    assert (len(whole[0]), len(whole[1])) == (6, 5)
    kept(reg).shared.clear()
    kept(reg).own.clear()

    def check(patch, stop, shared, own):
        late = work_after(patch, stop)
        readable_words.warm(reg.db, stop)
        assert stop.is_set() and not late
        assert not readable_words._LOCK.lock.locked()
        assert (len(kept(reg).shared), len(kept(reg).own)) == (shared, own)
        # What it kept is right, and the next pass adds the rest.
        assert kept(reg).shared.items() <= whole[0].items()
        assert kept(reg).own.items() <= whole[1].items()
        patch.undo()
        readable_words.warm(reg.db)
        assert (dict(kept(reg).shared), dict(kept(reg).own)) == whole

    return SimpleNamespace(reg=reg, check=check)


@pytest.mark.parametrize(
    ("at", "shared"), [(1, 0), (2, 0), (3, 6)], ids=["known", "shared", "agents"]
)
def test_a_startup_pass_told_to_end_while_it_waits_for_the_lock_keeps_nothing_more(
    stopped, at, shared
):
    stop = threading.Event()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable_words, "_LOCK", StopWhileWaiting(stop, at))
        stopped.check(patch, stop, shared, 0)


def agents_picked_for(patch, stop, at=None) -> list[str]:
    """The decisions whose agents were looked for. The stop comes with the ``at``-th."""
    looked: list[str] = []
    typed_in = readable_words.Reader._typed_in

    class Looked(dict):
        def get(self, object_id):
            looked.append(object_id)
            if len(looked) == at:
                stop.set()
            return super().get(object_id)

    def picks(kept, shared, *args):
        return typed_in(kept, Looked(shared), *args)

    patch.setattr(readable_words.Reader, "_typed_in", staticmethod(picks))
    return looked


@pytest.mark.parametrize("at", [1, 3, 6])
def test_a_startup_pass_told_to_end_keeps_no_more_shared_answers(stopped, at):
    stop = threading.Event()

    class Shared(OrderedDict):
        def __setitem__(self, key, entry):
            super().__setitem__(key, entry)
            if len(self) == at:
                stop.set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable_words, "_LOCK", StopWhileWaiting(stop, None))
        looked = agents_picked_for(patch, stop)
        kept(stopped.reg).shared = Shared()
        stopped.check(patch, stop, at, 0)
    assert not looked


@pytest.mark.parametrize("at", [1, 3])
def test_a_startup_pass_told_to_end_picks_no_more_agents(stopped, at):
    stop = threading.Event()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable_words, "_LOCK", StopWhileWaiting(stop, None))
        looked = agents_picked_for(patch, stop, at)
        stopped.check(patch, stop, 6, 0)
    assert len(looked) == at


@pytest.mark.parametrize("at", [1, 3])
def test_a_startup_pass_told_to_end_keeps_no_more_answers_for_agents(stopped, at):
    stop, stored = threading.Event(), []
    store = readable_words._store_spare

    def noted(*args):
        store(*args)
        stored.append(args)
        if len(stored) == at:
            stop.set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable_words, "_LOCK", StopWhileWaiting(stop, None))
        patch.setattr(readable_words, "_store_spare", noted)
        stopped.check(patch, stop, 6, at)
    assert len(stored) == at


def test_kept_answers_stay_within_their_bound_when_a_stop_ends_the_writes():
    class Stop(threading.Event):
        looks = 0

        def is_set(self):
            self.looks += 1
            return self.looks > 2

    answers = OrderedDict.fromkeys("abc", "old")
    readable_words._store(answers, dict.fromkeys("defg", "new"), 3, Stop())
    assert list(answers.items()) == [("c", "old"), ("d", "new"), ("e", "new")]


def test_a_startup_pass_told_to_end_does_not_rest_first(make, monkeypatch):
    reg = make([("Gauge A", "Plain."), ("Gauge B", "Plain.")])
    monkeypatch.setattr(readable_words, "_WARM_BATCH", 1)
    seen, rests = checks(monkeypatch), []

    class Stop(threading.Event):
        def wait(self, timeout=None):
            rests.append(timeout)
            self.set()  # as if another thread did it meanwhile
            return super().wait(timeout)

    used = iter([0.0, 600.0])
    monkeypatch.setattr(
        readable_words,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, thread_time=lambda: next(used)),
    )
    readable_words.warm(reg.db, Stop())
    assert rests == [1200.0] and len(seen) == 1


@pytest.mark.parametrize("beside_save", [True, False])
def test_a_lookup_whose_caller_gave_up_counts_until_its_thread_ends(monkeypatch, beside_save):
    started, end = threading.Event(), threading.Event()

    class Reg:
        @contextmanager
        def decision_search_reader(self, _deadline):
            started.set()
            assert end.wait(20)
            raise DecisionSearchTimeout
            yield

    async def give_up():
        search = asyncio.create_task(
            mcp._bounded_decision_search(
                Reg(), {}, Actor("agent", "a"), None, grouped=False, beside_save=beside_save
            )
        )
        assert await asyncio.to_thread(started.wait, 20)
        search.cancel()
        with pytest.raises(asyncio.CancelledError):
            await search

    try:
        asyncio.run(give_up())
        assert readable_words.LOOKUPS.wait(0.05) == (0.0 if beside_save else 0.05)
    finally:
        end.set()
    assert readable_words.LOOKUPS.wait(20.0) > 0


def own_answers_made(monkeypatch) -> list[str]:
    """The ids that a search has to work out a reader's own answer for."""
    made: list[str] = []
    answer = readable_words._answer

    def spy(redactor, info):
        if redactor.viewer != NOBODY:
            made.append(info.id)
        return answer(redactor, info)

    monkeypatch.setattr(readable_words, "_answer", spy)
    return made


AGENT_OF_TYPIST = Viewer(frozenset({TYPIST}), is_agent=True)


def test_a_started_server_has_the_answers_of_those_whose_words_are_quoted(make, monkeypatch):
    """Their first search on a topic made each one, in no logged step (HAI-16766)."""
    reg = make([*((f"Gauge {i}", "So {said}.") for i in range(5)), ("Gauge B", "Plain.")])
    readable_words.warm(reg.db)
    who = (AGENT_OF_TYPIST.identities, True)
    assert set(kept(reg).own) == {(who, f"dec_{i:012x}") for i in range(1, 6)}
    made = own_answers_made(monkeypatch)
    got = {v: ranked(reg, "gauge zeppelin", v) for v in (AGENT_OF_TYPIST, OTHER, NOBODY)}
    assert not made
    # The same answers as a server that prepared none.
    readable_words._KEPT.clear()
    assert got == {v: ranked(reg, "gauge zeppelin", v) for v in got}
    assert len(made) == 5
    # Nobody else is given them.
    assert "zeppelin" not in repr([e[2] for e in kept(reg).shared.values()])
    assert ranked(reg, "zeppelin", OTHER)[0] == []


def test_preparing_answers_pushes_out_none_that_a_search_made(make, monkeypatch):
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(6)])
    monkeypatch.setattr(readable_words, "KEPT_OWN", 4)
    typist = READERS["typist"]
    readable_words.Reader(reg.db, typist).words([f"dec_{i:012x}" for i in (1, 2, 3)])
    searched = set(kept(reg).own)
    readable_words.warm(reg.db)
    newest = ((AGENT_OF_TYPIST.identities, True), "dec_000000000006")
    assert len(searched) == 3 and set(kept(reg).own) == {*searched, newest}
    # Full: a second pass checks those again and adds none.
    readable_words.warm(reg.db)
    assert set(kept(reg).own) == {*searched, newest}


def before_prepared_answers_are_kept(monkeypatch, act) -> list[int]:
    """Run ``act`` once, after the startup pass made answers and before it stores them."""
    prepare, own, ran = readable_words.Reader.prepare, readable_words.Reader._own, []
    preparing: list[int] = []

    def watched(self, *args):
        preparing.append(1)
        prepare(self, *args)
        preparing.clear()

    def race(self, *args):
        made = own(self, *args)
        if preparing and not ran:
            ran.append(1)
            assert readable_words._LOCK.acquire(blocking=False), "held over reads"
            readable_words._LOCK.release()
            act()
        return made

    monkeypatch.setattr(readable_words.Reader, "prepare", watched)
    monkeypatch.setattr(readable_words.Reader, "_own", race)
    return ran


def test_a_search_that_takes_the_last_room_keeps_its_answers(make, monkeypatch):
    """The search runs after the startup pass counted the room and before it stores."""
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(6)])
    monkeypatch.setattr(readable_words, "KEPT_OWN", 3)
    typist, ids = READERS["typist"], [f"dec_{i:012x}" for i in (1, 2, 3)]
    ran = before_prepared_answers_are_kept(
        monkeypatch, lambda: readable_words.Reader(reg.db, typist).words(ids)
    )
    readable_words.warm(reg.db)
    assert ran
    assert set(kept(reg).own) == {((typist.identities, typist.is_agent), i) for i in ids}


def test_the_newest_answers_get_the_room_a_search_leaves(make, monkeypatch):
    """Whoever's words they hold: one person's older answer never goes before another's."""
    reg = make([("Gauge 1", "So {said}."), ("Gauge 2", f"So {ELSE}."), ("Gauge 3", "So {said}.")])
    sam = "sam@example.com"
    add(reg, 9, "Kept too", ELSE, wording_source=HAND_TYPED, typed_by=sam)
    monkeypatch.setattr(readable_words, "KEPT_OWN", 3)
    typist = READERS["typist"]
    ran = before_prepared_answers_are_kept(
        monkeypatch, lambda: readable_words.Reader(reg.db, typist).words(["dec_000000000001"])
    )
    readable_words.warm(reg.db)
    assert ran
    assert set(kept(reg).own) == {
        ((typist.identities, False), "dec_000000000001"),
        ((frozenset({sam}), True), "dec_000000000002"),
        ((AGENT_OF_TYPIST.identities, True), "dec_000000000003"),
    }


@pytest.mark.parametrize("again", [False, True], ids=["first pass", "later pass"])
def test_a_newer_answer_that_a_search_made_is_not_replaced(make, monkeypatch, again):
    reg = make([("Gauge A", "So {said}."), ("Gauge B", "So {said}.")])
    first = "dec_000000000001"
    if again:
        readable_words.warm(reg.db)
        reg._write({**reg.get(first), "body": f"Once, {SAID}."})

    def edit_and_search():
        reg._write({**reg.get(first), "body": f"Now with a walrus, {SAID}."})
        assert ranked(reg, "walrus", AGENT_OF_TYPIST)[0] == ["Gauge A"]
        newer.append(kept(reg).own[(AGENT_OF_TYPIST.identities, True), first])

    newer: list[tuple] = []

    def elsewhere():
        with ThreadPoolExecutor(1) as pool:
            pool.submit(edit_and_search).result(timeout=30)

    before_prepared_answers_are_kept(monkeypatch, elsewhere)
    readable_words.warm(reg.db)
    assert newer and kept(reg).own[(AGENT_OF_TYPIST.identities, True), first] is newer[0]
    made = own_answers_made(monkeypatch)
    assert ranked(reg, "walrus", AGENT_OF_TYPIST)[0] == ["Gauge A"]
    assert not made


def test_the_startup_pass_reads_no_more_for_more_people(make, monkeypatch):
    """One read of the stamps and one of the texts, however many people it prepares for."""
    people = [f"person{i}@example.com" for i in range(5)]
    said = [f"always keep the {w} lantern beside {w} kettles" for w in ("red", "tin", "old", "big")]
    said.append("never lend the narrow ladder to passing travellers")
    counts, reads = [], []
    execute = RegistryDB.execute

    def watched(self, sql, params=()):
        if "alternatives FROM registry_decisions" in sql or " quote, section FROM" in sql:
            reads.append("text")
        elif "WITH links AS MATERIALIZED" in sql:
            reads.append("stamp")
        return execute(self, sql, params)

    for owners in (1, 5):
        # The last record holds the words of two people when there are more than one.
        rows = [(f"Gauge {i}", f"So {said[i % owners]}.") for i in range(5)]
        rows.append(("Gauge Q", f"So {said[0]}. And {said[owners - 1]}."))
        reg = make(rows)
        for i in range(owners):
            typed = {"wording_source": HAND_TYPED, "typed_by": people[i]}
            add(reg, 20 + i, f"Kept {i}", said[i], **typed)
        monkeypatch.setattr(RegistryDB, "execute", watched)
        for state in ("nothing kept", "shared kept", "older wording"):
            if state == "shared kept":
                kept(reg).own.clear()
            if state == "older wording":
                # Private wording that none of them holds: the kept answers are looked at again.
                typed = {"wording_source": HAND_TYPED, "typed_by": people[0]}
                add(reg, 30, "Kept last", "every harbour pilot whistles before dawn", **typed)
            reads.clear()
            readable_words.warm(reg.db)
            counts.append(sorted(reads))
            assert len(kept(reg).own) == (6 if owners == 1 else 7)
        monkeypatch.setattr(RegistryDB, "execute", execute)
        prepared = {key: entry[2] for key, entry in kept(reg).own.items()}
        readable_words._KEPT.clear()
        for ((who, agent), object_id), words in prepared.items():
            fresh = readable_words.Reader(reg.db, Viewer(who, is_agent=agent)).words([object_id])
            assert fresh == {object_id: words}
    assert counts[:3] == counts[3:]


def test_preparing_looks_up_only_each_persons_own_decisions(make, monkeypatch):
    """Copying the batch's texts for each person grows with people times decisions."""
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(4)])
    own, asked = readable_words.Reader._own, []

    class LookupOnly:
        def __init__(self, infos):
            self.infos = infos

        def __contains__(self, object_id):
            return object_id in self.infos

        def __getitem__(self, object_id):
            return self.infos[object_id]

        def get(self, object_id):
            asked.append(object_id)
            return self.infos.get(object_id)

    monkeypatch.setattr(
        readable_words.Reader,
        "_own",
        lambda self, known, infos, stamps: own(self, known, LookupOnly(infos), stamps),
    )
    readable_words.warm(reg.db)
    # Not the fifth, which nobody quotes.
    assert sorted(asked) == [f"dec_{i:012x}" for i in range(1, 5)]
    assert len(kept(reg).own) == 4


def test_searches_push_out_prepared_answers_first(make, monkeypatch):
    reg = make([(f"Gauge {i}", "So {said}.") for i in range(6)])
    monkeypatch.setattr(readable_words, "KEPT_OWN", 4)
    typist = READERS["typist"]
    readable_words.Reader(reg.db, typist).words(["dec_000000000001", "dec_000000000002"])
    searched = set(kept(reg).own)
    readable_words.warm(reg.db)
    assert len(kept(reg).own) == 4
    readable_words.Reader(reg.db, typist).words(["dec_000000000003", "dec_000000000004"])
    assert len(kept(reg).own) == 4 and searched < set(kept(reg).own)


def test_a_prepared_answer_is_made_again_after_a_change(make, monkeypatch):
    reg = make([("Gauge A", "So {said}."), ("Gauge B", "So {said}.")])
    readable_words.warm(reg.db)
    row = reg.get("dec_000000000001")
    reg._write({**row, "body": f"Now with a walrus, {SAID}."})
    made = own_answers_made(monkeypatch)
    assert ranked(reg, "walrus", AGENT_OF_TYPIST)[0] == ["Gauge A"]
    assert set(made) <= {"dec_000000000001"} and made


def test_a_started_server_prepares_as_many_answers_as_it_keeps(make, monkeypatch):
    """Any other limit in the startup query leaves decisions for each search to read."""
    # It was 100,000 when there were 130,000 decisions.
    assert readable_words.KEPT_SHARED == 300_000
    reg = make([(f"Gauge {i}", "Plain.") for i in range(6)])
    rows = reg.db.execute("SELECT id FROM registry_decisions ORDER BY created_at DESC")
    newest = [row[0] for row in rows]
    asked: list[str] = []
    shared = readable_words.Reader._shared

    def spy(self, ids):
        asked.extend(ids)
        return shared(self, ids)

    monkeypatch.setattr(readable_words.Reader, "_shared", spy)
    monkeypatch.setattr(readable_words, "KEPT_SHARED", 4)
    readable_words.warm(reg.db)
    assert len(newest) == 7 and asked == newest[:4]
    assert set(kept(reg).shared) == set(newest[:4])


def test_the_background_check_notices_a_change_between_batches(make, monkeypatch):
    reg = make([("Gauge A", f"So {ELSE}."), ("Gauge B", "Plain."), ("Gauge C", "Plain.")])
    monkeypatch.setattr(readable_words, "_WARM_BATCH", 1)
    pauses = []

    def pause(_):
        pauses.append(1)
        if len(pauses) == 3:
            CHANGES["private wording"](reg)

    monkeypatch.setattr(readable_words.time, "sleep", pause)
    readable_words.warm(reg.db)
    assert len(pauses) == 4
    monkeypatch.undo()
    assert ranked(reg, "bucket", OTHER)[0] == []


@pytest.mark.parametrize("seed", range(3))
def test_kept_answers_equal_fresh_ones_after_any_changes(make, seed):
    rng = random.Random(seed)
    rows = corpus(seed)
    reg = make(rows)
    ids = [f"dec_{i:012x}" for i in range(len(rows) + 1)]
    typed: list[str] = []
    for step in range(12):
        if typed and rng.random() < 0.35:
            gone = typed.pop(rng.randrange(len(typed)))
            reg.db.execute("DELETE FROM registry_decisions WHERE id = ?", (gone,))
        else:
            # Part of a record's text, so it becomes private for some reader.
            words = rng.choice(rows)[1].replace("{said}", SAID).split()
            start = rng.randrange(max(1, len(words) - 6))
            text, who = " ".join(words[start : start + 8]), rng.choice([TYPIST, "sam@example.com"])
            number = 9000 + step
            typed.append(add(reg, number, "Typed", text, wording_source=HAND_TYPED, typed_by=who))
        for viewer in rng.sample(list(READERS.values()), 2):
            some = rng.sample(ids, 60)
            old = readable_words.Reader(reg.db, viewer).words(some)
            saved = readable_words._KEPT.pop(reg.db)
            assert old == readable_words.Reader(reg.db, viewer).words(some)
            readable_words._KEPT[reg.db] = saved


# Words of SAID, too few for the index of private wording: only a link hides them.
QUOTED = "zeppelin lantern beside copper"
LINKED = "dec_000000000001"
RELATED = "dec_000000000002"


def put(reg: Registry, table: str, **row) -> None:
    reg.db.execute(
        f"INSERT INTO registry_{table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        list(row.values()),
    )


def source(reg: Registry, evidence_id: str, *, kind: str = "comment", human: bool = False) -> None:
    put(
        reg,
        "source_revisions",
        evidence_id=evidence_id,
        source_system="github",
        source_type=kind,
        source_id=evidence_id,
        source_labels='{"subject": "pat@example.com"}',
        original_text=QUOTED,
        content_sha256=evidence_id,
        observation_sha256=evidence_id,
        corpus_id="c",
        policy_version="1",
    )
    if human:
        author(reg, evidence_id)


def author(reg: Registry, evidence_id: str) -> None:
    put(
        reg,
        "attributions",
        attribution_id=f"{evidence_id}-author",
        evidence_id=evidence_id,
        role="decision_author",
        actor_kind="human",
        normalized_identity=TYPIST,
        corpus_id="c",
    )


def quote(reg: Registry, evidence_id: str) -> None:
    put(
        reg,
        "decision_evidence",
        id=f"{evidence_id}-quote",
        object_id=LINKED,
        evidence_id=evidence_id,
        evidence_role="supports",
        quote=QUOTED,
        quote_start=0,
        quote_end=len(QUOTED),
        section="",
        stated_or_inferred="stated",
        corpus_id="c",
    )


def version(reg: Registry, approved_by: str) -> None:
    put(
        reg,
        "decision_versions",
        object_id=LINKED,
        revision=1,
        claim_text="",
        approval_status="approved",
        approval_evidence=approved_by,
        authority_tier="",
        authority_policy_version="1",
        corpus_id="c",
    )


def relate(reg: Registry, first: str, second: str) -> None:
    put(
        reg,
        "relationships",
        id="rel_1",
        source_id=first,
        target_id=second,
        type="relates",
        pair_key="p",
        corpus_id="c",
    )


def approve_link(reg: Registry, first: str, second: str) -> None:
    put(
        reg,
        "relationship_evidence",
        id="rev_1",
        relationship_id="rel_1",
        relation_type="relates",
        status="active",
        source_object_id=first,
        target_object_id=second,
        evidence_id="ev_x",
        approving_evidence_id="ev_1",
        corpus_id="c",
    )


def type_related(reg: Registry) -> None:
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, wording_source = ?, typed_by = ? WHERE id = ?",
        (QUOTED, HAND_TYPED, TYPIST, RELATED),
    )


# What is there before the kept answer is made, and the one write that then hides
# the words. ``updated_at`` of the record itself moves in none of them.
LINKS = {
    "a quote is added": (lambda r: source(r, "ev_1", human=True), lambda r: quote(r, "ev_1")),
    "a quote's source arrives": (
        lambda r: (quote(r, "ev_1"), author(r, "ev_1")),
        lambda r: source(r, "ev_1"),
    ),
    "a quote's author arrives": (
        lambda r: (source(r, "ev_1"), quote(r, "ev_1")),
        lambda r: author(r, "ev_1"),
    ),
    "a quote's author is corrected": (
        lambda r: (
            source(r, "ev_1", human=True),
            quote(r, "ev_1"),
            r.db.execute("UPDATE registry_attributions SET actor_kind = 'automation'"),
        ),
        lambda r: r.db.execute("UPDATE registry_attributions SET actor_kind = 'human'"),
    ),
    "a quote's source gets its author's role": (
        lambda r: (
            source(r, "ev_1", human=True),
            quote(r, "ev_1"),
            r.db.execute("UPDATE registry_attributions SET role = 'reviewer'"),
        ),
        lambda r: r.db.execute("UPDATE registry_attributions SET role = 'decision_author'"),
    ),
    "a quote's source is corrected": (
        lambda r: (source(r, "ev_1"), quote(r, "ev_1")),
        lambda r: r.db.execute(
            "UPDATE registry_source_revisions SET source_type = 'owner_message'"
        ),
    ),
    "an approval is added": (
        lambda r: source(r, "ev_1", kind="owner_message"),
        lambda r: version(r, '["", "ev_0", "ev_1"]'),
    ),
    "an approval's message arrives": (
        lambda r: version(r, '["", "ev_0", "ev_1"]'),
        lambda r: source(r, "ev_1", kind="owner_message"),
    ),
    "an approval with an escaped id": (
        lambda r: version(r, '["ev\\u005f1"]'),
        lambda r: source(r, "ev_1", kind="owner_message"),
    ),
    "a relationship from it is approved": (
        lambda r: source(r, "ev_1", kind="owner_message"),
        lambda r: approve_link(r, LINKED, RELATED),
    ),
    "a relationship to it is approved": (
        lambda r: source(r, "ev_1", kind="owner_message"),
        lambda r: approve_link(r, RELATED, LINKED),
    ),
    "a relationship's approval arrives": (
        lambda r: approve_link(r, RELATED, LINKED),
        lambda r: source(r, "ev_1", kind="owner_message"),
    ),
    "a relationship from it is added": (type_related, lambda r: relate(r, LINKED, RELATED)),
    "a relationship to it is added": (type_related, lambda r: relate(r, RELATED, LINKED)),
    "the related record is typed": (lambda r: relate(r, LINKED, RELATED), type_related),
    "the related record is typed, other way": (
        lambda r: relate(r, RELATED, LINKED),
        type_related,
    ),
    "the related record's old id is mapped": (
        lambda r: (type_related(r), relate(r, "reg_1", LINKED)),
        lambda r: put(r, "id_aliases", old_id="reg_1", new_id=RELATED, kind="decision"),
    ),
    "the related record behind an old id is typed": (
        lambda r: (
            relate(r, "reg_1", LINKED),
            put(r, "id_aliases", old_id="reg_1", new_id=RELATED, kind="decision"),
        ),
        type_related,
    ),
}


@pytest.mark.parametrize("beside", [False, True], ids=["own connection", "side reads"])
@pytest.mark.parametrize("change", LINKS)
def test_a_changed_link_is_noticed_by_the_next_search(make, monkeypatch, change, beside):
    if beside:
        monkeypatch.setattr(readable_words, "_AHEAD_MIN", 1)
    reg = make([("Gauge B", f"So {QUOTED}."), ("Gauge A", "Plain."), *FILLER], said=ELSE)
    before, write = LINKS[change]
    before(reg)
    for _ in range(2):
        assert ranked(reg, "zeppelin", OTHER)[0] == ["Gauge B"]
    write(reg)
    assert ranked(reg, "zeppelin", OTHER)[0] == []


def texts_read(monkeypatch) -> list[str]:
    """The statements from now on that check records and return their text."""
    seen = []
    execute = RegistryDB.execute

    def watched(self, sql, params=()):
        if "alternatives FROM registry_decisions" in sql or " quote, section FROM" in sql:
            seen.append(sql)
        return execute(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", watched)
    return seen


def test_kept_answers_are_checked_without_reading_texts(make, monkeypatch):
    reg = make([(f"Gauge {i}", "Plain.") for i in range(40)] + [("Gauge B", "So {said}.")])
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL has row versions")
    ids = [f"dec_{i:012x}" for i in range(42)]
    # The first check for the typist adds an answer of their own.
    first = {name: readable_words.Reader(reg.db, v).words(ids) for name, v in READERS.items()}
    assert set(wording.text_stamps(reg.db, ids)) == set(ids)
    readers = {name: readable_words.Reader(reg.db, v) for name, v in READERS.items()}
    seen = texts_read(monkeypatch)
    assert {name: reader.words(ids) for name, reader in readers.items()} == first
    assert not seen
    # One changed record is read again, alone.
    reg.db.execute("UPDATE registry_decisions SET body = 'New.' WHERE title = 'Gauge 7'")
    readable_words.Reader(reg.db, NOBODY).words(ids)
    assert sum("quote" in sql for sql in seen) == 1
    assert all(sql.count("'dec_") == 1 for sql in seen)


def test_a_source_many_records_quote_is_stamped_once(make, monkeypatch):
    """HAI-16605: reading it again for each record took the search over its limit."""
    reg = make([(f"Gauge {i}", "Plain.") for i in range(40)])
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL has row versions")
    source(reg, "ev_1", human=True)
    ids = [f"dec_{i:012x}" for i in range(1, 41)]
    for n, object_id in enumerate(ids):
        put(
            reg,
            "decision_evidence",
            id=f"q{n}",
            object_id=object_id,
            evidence_id="ev_1",
            evidence_role="supports",
            quote="Plain.",
            quote_start=0,
            quote_end=6,
            stated_or_inferred="stated",
            corpus_id="c",
        )
    asked = []
    execute = RegistryDB.execute

    def watched(self, sql, params=()):
        asked.append((sql, params))
        return execute(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", watched)
    assert set(wording.text_stamps(reg.db, ids)) == set(ids)
    [(sql, params)] = asked
    [(plan,)] = execute(reg.db, f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params)
    loops = dict.fromkeys(("registry_attributions", "registry_source_revisions"), 0)

    def walk(node: dict) -> None:
        if node.get("Relation Name") in loops:
            loops[node["Relation Name"]] += node["Actual Loops"]
        for child in node.get("Plans", ()):
            walk(child)

    walk(plan[0]["Plan"])
    assert loops == {"registry_attributions": 1, "registry_source_revisions": 1}


def test_a_stamp_skips_the_import_rows_of_a_source(make):
    """HAI-17033: reading thousands of them for each source took lookups over their limit."""
    reg = make([("Gauge 0", "Plain.")])
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL has row versions")
    source(reg, "ev_1", human=True)
    [(object_id,)] = reg.db.execute("SELECT id FROM registry_decisions WHERE title = 'Gauge 0'")
    put(
        reg,
        "decision_evidence",
        id="q0",
        object_id=object_id,
        evidence_id="ev_1",
        evidence_role="supports",
        quote="Plain.",
        quote_start=0,
        quote_end=6,
        stated_or_inferred="stated",
        corpus_id="c",
    )
    reg.db.execute(
        "INSERT INTO registry_attributions "
        "(attribution_id, evidence_id, object_id, role, actor_kind, corpus_id) "
        "SELECT 'import' || n, 'ev_1', 'dec_other' || n, 'extractor', 'automation', 'c' "
        "FROM generate_series(1, 3000) n"
    )
    reg.db.execute("ANALYZE registry_attributions")

    def rows_read() -> int:
        """Attribution rows that a stamp reads, with those it drops."""
        asked = []
        with pytest.MonkeyPatch.context() as patch:
            execute = RegistryDB.execute
            patch.setattr(RegistryDB, "execute", lambda db, *a: asked.append(a) or execute(db, *a))
            wording.text_stamps(reg.db, [object_id])
        [(sql, params)] = asked
        [(plan,)] = reg.db.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params)

        def count(node: dict) -> int:
            mine = node.get("Relation Name") == "registry_attributions"
            here = node["Actual Rows"] + node.get("Rows Removed by Filter", 0) if mine else 0
            return here + sum(count(child) for child in node.get("Plans", ()))

        return count(plan[0]["Plan"])

    before = wording.text_stamps(reg.db, [object_id])
    assert rows_read() > 3000
    live_indexes.build(reg.db)
    assert rows_read() == 1
    assert wording.text_stamps(reg.db, [object_id]) == before
    # Whose words the source holds still changes the stamp.
    reg.db.execute(
        "UPDATE registry_attributions SET normalized_identity = 'other@example.com' "
        "WHERE evidence_id = 'ev_1' AND role <> 'extractor'"
    )
    changed = wording.text_stamps(reg.db, [object_id])
    assert changed != before
    put(
        reg,
        "attributions",
        attribution_id="late",
        evidence_id="ev_1",
        role="source_account",
        actor_kind="human",
        normalized_identity="late@example.com",
        corpus_id="c",
    )
    assert wording.text_stamps(reg.db, [object_id]) not in (before, changed)


def test_stamp_indexes_find_approvals_from_either_endpoint(make, monkeypatch):
    reg = make([("Gauge A", "Plain."), ("Gauge B", "Plain.")])
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL has row versions")
    ids = [
        oid
        for (oid,) in reg.db.execute(
            "SELECT id FROM registry_decisions WHERE title IN ('Gauge A', 'Gauge B') ORDER BY id"
        )
    ]
    source(reg, "ev_1", human=True)
    approve_link(reg, *ids)
    reg.db.execute(
        "INSERT INTO registry_relationship_evidence "
        "(id, relationship_id, relation_type, status, source_object_id, target_object_id, "
        "approving_evidence_id, corpus_id) "
        "SELECT 'history' || n, 'rel' || n, 'relates', 'active', 'dec_left' || n, "
        "'dec_right' || n, CASE WHEN n <= 1000 THEN 'ev_1' ELSE '' END, 'c' "
        "FROM generate_series(1, 20000) n"
    )
    reg.db.execute("ANALYZE registry_relationship_evidence")
    before = wording.text_stamps(reg.db, ids)
    live_indexes.build(reg.db)

    execute = RegistryDB.execute
    queries = []

    def capture(db, sql, params=()):
        queries.append((sql, params))
        return execute(db, sql, params)

    with monkeypatch.context() as patch:
        patch.setattr(RegistryDB, "execute", capture)
        assert wording.text_stamps(reg.db, ids) == before
    [(sql, params)] = queries
    [(plan,)] = reg.db.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)

    def evidence_rows(node: dict) -> int:
        here = 0
        if node.get("Relation Name") == "registry_relationship_evidence":
            here = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
        return here + sum(evidence_rows(child) for child in node.get("Plans", ()))

    assert evidence_rows(plan[0]["Plan"]) == 1

    reg.db.execute(
        "UPDATE registry_relationship_evidence SET approving_evidence_id = '' WHERE id = 'rev_1'"
    )
    after = wording.text_stamps(reg.db, ids)
    assert all(after[oid] != before[oid] for oid in ids)


def test_a_search_logs_where_its_time_went(make, caplog):
    reg = make([("Gauge B", "So {said}."), *FILLER])
    with caplog.at_level("INFO", logger=search_words.logger.name):
        ranked(reg, "gauge", OTHER)
    [line] = [r.getMessage() for r in caplog.records if "word search" in r.getMessage()]
    assert "kept=0, read=1; candidates: matches " in line
    for part in ("words", "stamps", "kept", "texts", "check"):
        assert f"{part} 0." in line
    assert "gauge" not in line.lower()


# ── the quick tests agree with the slow ones ─────────────────────────


def test_quick_words_equal_the_placed_ones():
    rng = random.Random(1)
    alphabet = [*map(chr, range(128)), *"éßİıſ’“”—\u00a0\u2028ﬁ٣"]
    for _ in range(20_000):
        text = "".join(rng.choices(alphabet, k=20))
        assert wording._norms(text) == [t[2] for t in wording._tokens(text)], repr(text)


# ── judges keep every candidate ──────────────────────────────────────


def judged(reg: Registry, query: str) -> tuple[list[str], list[str]]:
    """The titles each of a review's two searches returns, in order."""
    meta = SimpleNamespace(owner="example", repo="widget", number=1, head_sha="0" * 40)
    check = _DecisionReads(reg, SimpleNamespace(meta=meta))
    items = check._search({"query": query})["items"]
    rows: list[dict] = []
    search = reg.search
    reg.search = lambda *a, **k: rows.extend(search(*a, **k)) or rows
    shown = search_approved(reg, REPO, {"query": query})
    del reg.search
    assert "zeppelin lantern" not in shown
    return [r["title"] for r in items], [r["title"] for r in rows]


def test_a_reviews_judge_keeps_its_rows_and_order(make):
    """What both searches returned before readers' searches stopped counting hidden words."""
    reg = make([("Gauge A", "Plain."), ("Gauge B", 'Pat: "{said}".'), ("Gauge C", "Plain too.")])
    # Another reader's search does not lift Gauge B; the judge's still does.
    assert listed(reg, "gauge zeppelin", OTHER)[0] == ["Gauge C", "Gauge B", "Gauge A"]
    # The prompt's search needs every word, so it finds none, as before.
    assert judged(reg, "gauge zeppelin") == (["Gauge B", "Gauge C", "Gauge A"], [])
    assert judged(reg, "gauge") == (["Gauge C", "Gauge B", "Gauge A"],) * 2


@pytest.fixture
def wide(make, monkeypatch):
    """A registry whose searches make side reads, however few decisions match."""
    reg = make([("Gauge B", "So {said}."), ("Gauge A", "Plain."), *FILLER])
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL shares snapshots")
    monkeypatch.setattr(readable_words, "_AHEAD_MIN", 1)
    monkeypatch.setattr(search_words, "_DETAILS", 40)
    return reg


def answers(reg: Registry) -> dict:
    return {
        (query, name): ranked(reg, query, viewer, limit=50)
        for query in ("gauge zeppelin", "filler gauge")
        for name, viewer in READERS.items()
    }


def test_a_wide_search_reads_stamps_and_words_at_the_same_time(wide, monkeypatch):
    """HAI-16745: one after the other, they took half of a wide search."""
    monkeypatch.setattr(readable_words, "_AHEAD_MIN", 10_000)
    monkeypatch.setattr(search_words, "_DETAILS", 10_000)
    expected = answers(wide)
    monkeypatch.setattr(readable_words, "_AHEAD_MIN", 100)
    monkeypatch.setattr(search_words, "_DETAILS", 100)
    batch, stamps = search_words._batch, wording.text_stamps
    # Two halves of the stamps and the first words: each waits until all three have begun.
    together, stamped, own = threading.Barrier(3, timeout=20), [], []

    def text_stamps(db, ids):
        if len(stamped) < 2:
            stamped.append(db)
            together.wait()
        return stamps(db, ids)

    def words(db, *args, **options):
        if not own:
            own.append(db)
            together.wait()
        return batch(db, *args, **options)

    monkeypatch.setattr(wording, "text_stamps", text_stamps)
    monkeypatch.setattr(search_words, "_batch", words)
    assert ranked(wide, "filler gauge", OTHER, limit=50) == expected["filler gauge", "someone else"]
    assert len({id(db) for db in (*stamped, *own)}) == 3
    assert answers(wide) == expected


def test_a_first_search_reads_the_texts_beside_the_stamps(wide, monkeypatch):
    """HAI-17000: after a start, reading them last took over a second of a search."""
    expected = answers(wide)
    readable_words._KEPT.clear()
    load, own, loaded = wording.Redactor.load, threading.current_thread(), []

    def watched(self, ids):
        ids = list(ids)
        loaded.append((threading.current_thread(), ids))
        return load(self, ids)

    monkeypatch.setattr(wording.Redactor, "load", watched)
    assert ranked(wide, "filler gauge", OTHER, limit=50) == expected["filler gauge", "someone else"]
    texts = [i for thread, ids in loaded if thread is not own for i in ids]
    assert len(texts) == len(set(texts)) == 152
    assert not [ids for thread, ids in loaded if thread is own and ids]
    # Every answer is kept now, so the next search begins no such read.
    loaded.clear()
    assert ranked(wide, "filler gauge", OTHER, limit=50) == expected["filler gauge", "someone else"]
    assert not [ids for _, ids in loaded if ids]
    assert answers(wide) == expected


def test_texts_read_ahead_answer_only_for_the_decisions_asked_about(wide):
    readable_words._KEPT.clear()
    ids = [f"dec_{i:012x}" for i in range(1, 40)]
    with wide.db.reader(deadline=time.monotonic() + 30) as db:
        reader = readable_words.Reader(db, OTHER)
        with db.transaction(snapshot=True), side_reads.SideReads(db) as side:
            reader.ahead(ids, side)
            assert set(reader.words(ids[:1])) == {ids[0]}
    assert set(kept(wide).shared) == {ids[0]}


def test_a_schema_change_that_waits_does_not_hold_up_a_first_search(wide, monkeypatch):
    """The search has the lock the change waits for, and must not wait behind it."""
    ids = [f"dec_{i:012x}" for i in range(1, 40)]
    expected = readable_words.Reader(wide.db, OTHER).words(ids)
    readable_words._KEPT.clear()
    refused, all_refused, execute = [], threading.Event(), RegistryDB.execute

    def noted(db, sql, params=()):
        try:
            return execute(db, sql, params)
        except psycopg.errors.LockNotAvailable:
            refused.append(db)
            if len(refused) == 3:
                all_refused.set()
            raise

    with (
        closing(psycopg.connect(wide.db._url)) as other,
        wide.db.reader(deadline=time.monotonic() + 30) as db,
    ):
        change = threading.Thread(
            target=other.execute,
            args=("LOCK TABLE registry_decisions IN ACCESS EXCLUSIVE MODE",),
            daemon=True,
        )
        reader = readable_words.Reader(db, OTHER)
        with db.transaction(snapshot=True), side_reads.SideReads(db) as side:
            db.execute("SELECT COUNT(*) FROM registry_decisions")
            change.start()
            queued = f"SELECT 1 FROM pg_locks WHERE pid = {other.info.backend_pid} AND NOT granted"
            until = time.monotonic() + 20
            while not wide.db.execute(queued):
                assert time.monotonic() < until
                time.sleep(0.01)
            monkeypatch.setattr(RegistryDB, "execute", noted)
            reader.ahead(ids, side)
            # Both halves of the stamps, and the texts.
            assert all_refused.wait(20)
            assert reader.words(ids) == expected
            assert change.is_alive()
        change.join(20)
        assert not change.is_alive()


@pytest.mark.parametrize("prepared", [False, True], ids=["cold", "warm"])
def test_a_wide_search_after_a_start_shows_no_newly_private_word(wide, prepared):
    """The answers of the startup pass and of a first search follow every later change."""
    said = "nothing to see beside the old harbour wall"
    copy = add(wide, 8000, "Filler copy", f"So {said}.")
    if prepared:
        readable_words.warm(wide.db)
    assert ranked(wide, "harbour", OTHER)[0] == ["Filler copy"]
    if not prepared:
        readable_words._KEPT.clear()
    add(wide, 9000, "Typed", said, wording_source=HAND_TYPED, typed_by=TYPIST)
    # Among all matches, so the stamps and texts are read beside each other.
    assert "Filler copy" in ranked(wide, "filler", OTHER, limit=200)[0]
    shown = readable_words.Reader(wide.db, OTHER).words([copy])[copy]
    assert shown is not None and "harbour" not in shown[1]
    assert ranked(wide, "harbour", OTHER)[0] == []
    assert "Filler copy" in ranked(wide, "harbour", READERS["typist"])[0]


def test_matches_that_hidden_words_push_out_take_no_further_round(make, monkeypatch):
    """HAI-17000: each round after the first read stamps again with nothing beside it."""
    quoting = [(f"Gauge {i}", "So {said}.") for i in range(20)]
    reg = make([*[(f"Gauge zeppelin {i}", "Plain.") for i in range(60)], *quoting])
    if not reg.db.postgres:
        pytest.skip("other databases read the texts of every match")
    monkeypatch.setattr(search_rank, "CANDIDATE_CAP", 40)
    monkeypatch.setattr(search_words, "_CHUNK", 5)
    rounds, recount = [], readable_words.Reader.recount

    def counted(self, rows):
        rounds.append(len(rows))
        return recount(self, rows)

    monkeypatch.setattr(readable_words.Reader, "recount", counted)
    found = {}
    for spare in (0, 30):
        rounds.clear()
        monkeypatch.setattr(search_words, "_SPARE", spare)
        found[spare] = ranked(reg, "gauge zeppelin", OTHER, limit=60), len(rounds)
    assert found[0][0] == found[30][0]
    assert found[0][1] > 1 and found[30][1] == 1


def test_the_startup_pass_rests_only_for_the_processor_time_it_used(make, monkeypatch):
    """HAI-17000: it rested as long as it had waited for the database as well."""
    reg = make([("Gauge A", "Plain."), ("Gauge B", "Plain.")])
    monkeypatch.setattr(readable_words, "_WARM_BATCH", 1)
    clock = SimpleNamespace(wall=0.0, used=0.0)
    steps, rests = iter([(1.0, 0.25), (1.0, 0.5), (1.0, 0.75)]), []
    prepare = readable_words.Reader.prepare

    def worked(self, *args):
        prepare(self, *args)
        wall, used = next(steps)
        clock.wall += wall
        clock.used += used

    monkeypatch.setattr(readable_words.Reader, "prepare", worked)
    monkeypatch.setattr(
        readable_words,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.wall, thread_time=lambda: clock.used, sleep=rests.append
        ),
    )
    readable_words.warm(reg.db)
    assert rests == [0.0, 0.0, 0.5]


def test_the_startup_pass_compiles_nothing_and_gives_the_setting_back(make, monkeypatch):
    reg = make([("Gauge A", "Plain.")])
    if not reg.db.postgres:
        pytest.skip("only PostgreSQL compiles statements")
    setting = "SELECT current_setting('jit')"
    with reg.db.reader() as reader:
        reader.execute("SET jit = on")
    stamps, seen = wording.text_stamps, []

    def watched(db, ids):
        seen.extend(db.execute(setting)[0])
        return stamps(db, ids)

    monkeypatch.setattr(wording, "text_stamps", watched)
    readable_words.warm(reg.db)
    assert set(seen) == {"off"}
    with reg.db.reader() as again:
        assert again is reader and again.execute(setting) == [("on",)]


def test_side_reads_see_the_searchs_own_snapshot(wide):
    """A save between two reads must not give an old answer a new stamp."""

    def bodies(db):
        return db.execute("SELECT id, body FROM registry_decisions ORDER BY id")

    with wide.db.reader(deadline=time.monotonic() + 30) as db, db.transaction(snapshot=True):
        ids = [row[0] for row in bodies(db)]
        before = bodies(db), wording.text_stamps(db, ids)
        used, began, go = [], threading.Event(), threading.Event()

        def read(other):
            used.append(other)
            began.set()
            assert go.wait(20)
            return bodies(other), wording.text_stamps(other, ids)

        with side_reads.SideReads(db) as side:
            result = side.begin(read)
            try:
                assert began.wait(20)
                wide.db.execute(
                    "UPDATE registry_decisions SET body = 'New.' WHERE title = 'Gauge B'"
                )
            finally:
                go.set()
            assert result() == before
        assert used != [db]
    assert wording.text_stamps(wide.db, ids) != before[1]


@pytest.mark.parametrize("trouble", ["no connection", "no thread"])
def test_a_search_answers_when_side_reads_cannot_run(wide, monkeypatch, trouble):
    expected = answers(wide)
    if trouble == "no connection":

        def refused(self):
            def beside():
                raise OSError("too many connections")

            return beside

        monkeypatch.setattr(RegistryDB, "share_snapshot", refused)
        assert answers(wide) == expected
        return
    with ThreadPoolExecutor(1) as busy:
        done = threading.Event()
        busy.submit(done.wait, 60)
        monkeypatch.setattr(side_reads, "_pool", busy)
        try:
            assert answers(wide) == expected
        finally:
            done.set()


def test_a_search_waits_for_a_side_read_only_until_its_deadline(wide):
    began, go = threading.Event(), threading.Event()

    def stuck(db):
        began.set()
        go.wait(60)

    try:
        with wide.db.reader(deadline=time.monotonic() + 2) as db, db.transaction(snapshot=True):
            result = side_reads.SideReads(db).begin(stuck)
            assert began.wait(20)
            with pytest.raises(DecisionSearchTimeout):
                result()
            assert not go.is_set()
    finally:
        go.set()


def test_the_log_times_each_read_where_it_runs(wide, monkeypatch):
    """As before side reads, ``words`` and ``stamps`` are what the statements took."""
    part, active, scopes, reads = search_words.Timer.part, threading.local(), [], []

    @contextmanager
    def scoped(self, name):
        scopes.append(scope := (name, object()))
        active.scope = scope
        try:
            with part(self, name):
                yield
        finally:
            active.scope = None

    def seen(name, read):
        def wrapped(*args, **options):
            reads.append((name, getattr(active, "scope", None), threading.current_thread().name))
            return read(*args, **options)

        return wrapped

    monkeypatch.setattr(search_words.Timer, "part", scoped)
    monkeypatch.setattr(search_words, "_batch", seen("words", search_words._batch))
    monkeypatch.setattr(wording, "text_stamps", seen("stamps", wording.text_stamps))
    ranked(wide, "filler gauge", OTHER, limit=50)
    for kind in ("words", "stamps"):
        mine = [(scope, thread) for name, scope, thread in reads if name == kind]
        assert len(mine) > 1
        # Each read has a scope of its own, and there is no other scope of its name.
        assert {scope for scope, _ in mine} == {scope for scope in scopes if scope[0] == kind}
        assert len({scope for scope, _ in mine}) == len(mine)
        assert any(thread.startswith("search-side") for _, thread in mine)


def test_a_late_side_read_frees_the_slot_it_took(wide, monkeypatch):
    first, second = threading.Semaphore(1), threading.Semaphore(0)
    began, go = threading.Event(), threading.Event()

    def read(db):
        began.set()
        return go.wait(20)

    monkeypatch.setattr(side_reads, "_free", first)
    with (
        wide.db.reader(deadline=time.monotonic() + 30) as db,
        db.transaction(snapshot=True),
        side_reads.SideReads(db) as side,
    ):
        result = side.begin(read)
        try:
            assert began.wait(20)
            monkeypatch.setattr(side_reads, "_free", second)
        finally:
            go.set()
        assert result()
    assert first.acquire(timeout=20)
    assert not second.acquire(blocking=False)


def test_a_side_reads_own_timeout_ends_the_search(wide):
    def late(db):
        raise DecisionSearchTimeout()

    with wide.db.reader(deadline=time.monotonic() + 30) as db, db.transaction(snapshot=True):
        result = side_reads.SideReads(db).begin(late)
        with pytest.raises(DecisionSearchTimeout):
            result()


def test_a_read_that_finds_no_free_thread_is_not_queued(wide, monkeypatch):
    expected = answers(wide)
    monkeypatch.setattr(side_reads, "_free", threading.Semaphore(0))
    for owner, name in ((RegistryDB, "share_snapshot"), (side_reads._pool, "submit")):
        monkeypatch.setattr(owner, name, lambda *a, name=name: pytest.fail(name))
    assert answers(wide) == expected


def test_a_failed_search_leaves_no_side_read_behind(wide, monkeypatch):
    """A read that starts after its search ended could not join the snapshot."""
    slots = threading.Semaphore(4)
    monkeypatch.setattr(side_reads, "_free", slots)
    opened, share = [], RegistryDB.share_snapshot

    def counted(self):
        beside = share(self)

        def opening():
            opened.append(self)
            return beside()

        return opening

    def broken(db, *args, **options):
        raise RuntimeError("first words")

    monkeypatch.setattr(RegistryDB, "share_snapshot", counted)
    monkeypatch.setattr(search_words, "_batch", broken)
    done = threading.Event()
    with ThreadPoolExecutor(1) as busy:
        busy.submit(done.wait, 60)
        monkeypatch.setattr(side_reads, "_pool", busy)
        try:
            with pytest.raises(RuntimeError, match="first words"):
                ranked(wide, "filler gauge", OTHER, limit=50)
            # The search handed reads over, and gave every slot back.
            assert busy._work_queue.qsize() > 0
            assert slots._value == 4
        finally:
            done.set()
    assert opened == []


def test_a_user_who_may_not_share_a_snapshot_still_gets_answers(wide, monkeypatch):
    expected = answers(wide)
    execute, asked = RegistryDB.execute, []

    def refused(self, sql, params=()):
        assert "SELECT pg_export_snapshot" not in sql
        if "has_function_privilege" in sql:
            asked.append(execute(self, sql, params))
            return [(False,)]
        return execute(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", refused)
    assert answers(wide) == expected
    assert asked and all(rows == [(True,)] for rows in asked)
