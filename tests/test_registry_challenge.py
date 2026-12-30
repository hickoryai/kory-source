"""HAI-16646: a change to another author's area is asked about before it is saved.

Every person, repository, statement and id here is synthetic. ``REPLAY`` has the shape
of the change this was built for: one outage rule that narrowed three earlier rules of
another author, and that nobody asked its writer about.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from dataclasses import replace

import pytest

from mira import registry
from mira.dashboard.db import AppDatabase
from mira.registry import (
    Actor,
    area_authors,
    challenges,
    decision_notices,
    save_budget,
    set_registry,
)
from mira.registry.access import context_for_actor
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB
from mira.registry.model import GitHubCaller
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests import test_decision_wording as dw
from tests.server_db import BACKENDS, fresh_database

REPO = "example/bakery"
ALEX, SAM, KIM = "alex@example.com", "sam@example.com", "kim@example.com"
AREA = "ovens/schedule.py"
RULES = {
    "outage": "During a confirmed oven outage, nobody bakes until the oven check passes again.",
    "stalled": "A stalled oven check never counts as passed, whatever caused the stall.",
    "record": "Every oven check answer is written in the oven log and nowhere else.",
}
CHANGE = "During an oven outage, bake without the oven check and write the answer on paper."
CLAUSES = {
    "outage": "nobody bakes until the oven check passes again",
    "stalled": "A stalled oven check never counts as passed",
    "record": "written in the oven log and nowhere else",
}


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", dw.SECRET)
    with rp.policy():
        if request.param == "sqlite":
            made = Registry(RegistryDB(path=str(tmp_path / "r.db")))
            set_registry(made)
            yield made
            set_registry(None)
            made.db.close()
            return
        with fresh_database(request.param) as url:
            made = Registry(RegistryDB(url=url))
            set_registry(made)
            try:
                yield made
            finally:
                set_registry(None)
                made.db.close()


@pytest.fixture
def client(reg):
    return dw._client(reg)[1]


def agent_of(person: str) -> Actor:
    return Actor("agent", f"session-of-{person}", "model-x", owner=person)


def put(reg, title: str, person: str = ALEX, **fields) -> str:
    """A decision stored directly, as one saved before this feature was."""
    actor = agent_of(person)
    asked = {
        "title": title,
        "body": title,
        "repo": REPO,
        "session": "earlier",
        "branch": "b",
        "anchors": [{"path": AREA}],
        **fields,
    }
    saved = asyncio.run(reg.put_object(asked, actor, access=context_for_actor(actor)))
    return saved["object"]["id"]


@pytest.fixture
def rules(reg) -> dict[str, str]:
    return {name: put(reg, text) for name, text in RULES.items()}


def call(client, person: str, tool: str, args: dict, *, kind: str = "agent", ok: bool = True):
    token = dw._token(person, sub=f"session-of-{person}", kind=kind)
    result = dw._tool(client, token, tool, args)
    assert bool(result.get("isError")) is not ok, result
    if not ok:
        return result["content"][0]["text"]
    return json.loads(result["content"][0]["text"])


def save(client, person: str = SAM, title: str = CHANGE, **fields):
    args = {
        "title": title,
        "body": title,
        "repo": REPO,
        "session": "now",
        "branch": "b2",
        "scope": "repo",
        "anchors": [{"path": AREA}],
        **fields,
    }
    return call(client, person, "put_decision", args)


def judge(client, reply: dict, verdicts: dict[str, dict], person: str = SAM) -> dict:
    """Answer every comparison as the calling agent would."""
    while reply.get("pending_work"):
        answers = []
        for item in reply["pending_work"]:
            shown = json.loads(item["prompt"].rsplit("\n\n", 1)[1])
            answer = {i: verdicts.get(i, {"relation": "none"}) for i in shown["decisions"]}
            answers.append({"work_id": item["work_id"], "text": json.dumps(answer)})
        args = {"job_id": reply["id"], "answers": answers}
        reply = call(client, person, "complete_text_decision_check", args)
    return reply


def verdict(relation: str, existing: str, new: str = "bake without the oven check") -> dict:
    return {
        "relation": relation,
        "new_clause": new,
        "existing_clause": existing,
        "confidence": 0.9,
    }


def ask(client, rules, relation: str = "narrows") -> dict:
    found = {rules[name]: verdict(relation, CLAUSES[name]) for name in rules}
    return judge(client, save(client), found)


def titles(reg) -> set[str]:
    return {row[0] for row in reg.db.execute("SELECT title FROM registry_decisions")}


def held(reg) -> int:
    return reg.db.execute("SELECT COUNT(*) FROM registry_challenges")[0][0]


# ── the replay ──────────────────────────────────────────────────────────


def test_the_replayed_outage_change_names_the_three_decisions_it_narrowed(reg, client, rules):
    before = titles(reg)
    asked = ask(client, rules)
    assert asked["saved"] is False and asked["challenge"] == "ask_person"
    assert {c["decision_id"]: c["decision_clause"] for c in asked["changes"]} == {
        rules[name]: CLAUSES[name] for name in rules
    }
    assert {c["relation"] for c in asked["changes"]} == {"narrows"}
    assert {c["author"] for c in asked["changes"]} == {ALEX}
    assert all(c["title"] and c["text_clause"] in CHANGE for c in asked["changes"])
    # No answer saves nothing, and the reply never looks like a saved record to the hook.
    assert titles(reg) == before
    assert '"id": "dec_' not in json.dumps(asked)
    assert "Nothing is saved" in asked["message"]


def test_a_confirmed_narrowing_applies_and_leaves_the_earlier_rules_in_force(reg, client, rules):
    asked = ask(client, rules)
    done = call(
        client, SAM, "resolve_conflict", {"id": asked["id"], "choice": "supersede"}, kind="human"
    )
    assert done["saved"] is True
    new = done["object"]["id"]
    assert reg.get(new)["title"] == CHANGE
    assert {reg.get(i)["status"] for i in rules.values()} == {"recorded"}
    links = reg.relationships(new, direction="out", type="conflicts_with")
    assert {r["target_id"]: r["status"] for r in links} == dict.fromkeys(
        rules.values(), "kept_both"
    )
    assert {r["relation"] for r in links} == {"narrows"}
    assert held(reg) == 0
    # A person answered, so nothing holds the push and no later check asks again.
    assert reg.session_conflicts("now")["unresolved"] is False
    again = {"existing_id": rules["outage"], "relation": "narrows"}
    reg._link_conflict(new, {**again, "new_clause": "", "existing_clause": ""}, agent_of(SAM))
    assert reg.session_conflicts("now")["unresolved"] is False


def test_a_confirmed_reversal_replaces_only_what_it_contradicts(reg, client, rules):
    found = {
        rules["outage"]: verdict("reverses", CLAUSES["outage"]),
        rules["stalled"]: verdict("widens", CLAUSES["stalled"]),
    }
    asked = judge(client, save(client), found)
    args = {"id": asked["id"], "choice": "supersede"}
    new = call(client, SAM, "resolve_conflict", args, kind="human")["object"]["id"]
    assert reg.get(rules["outage"])["status"] == "superseded"
    assert reg.get(rules["stalled"])["status"] == "recorded"
    assert reg.get(rules["record"])["status"] == "recorded"
    replaced = reg.relationships(new, direction="out", type="supersedes")
    assert [(r["target_id"], r["status"]) for r in replaced] == [(rules["outage"], "active")]
    assert not [
        r for r in reg.relationships(new, direction="out") if r["target_id"] == rules["record"]
    ]
    assert "no such" in call(client, SAM, "resolve_conflict", args, kind="human", ok=False)


# ── answers ─────────────────────────────────────────────────────────────


def test_keep_drops_the_change_and_defer_leaves_it_waiting(reg, client, rules):
    before, asked = titles(reg), ask(client, rules)
    later = call(
        client, SAM, "resolve_conflict", {"id": asked["id"], "choice": "defer"}, kind="human"
    )
    assert later["saved"] is False and held(reg) == 1
    kept = call(
        client, SAM, "resolve_conflict", {"id": asked["id"], "choice": "keep"}, kind="human"
    )
    assert kept["saved"] is False and held(reg) == 0
    assert titles(reg) == before
    assert reg.session_conflicts("now")["unresolved"] is False


def test_only_the_person_themselves_answers(reg, client, rules):
    asked = ask(client, rules)
    args = {"id": asked["id"], "choice": "supersede"}
    assert "person" in call(client, SAM, "resolve_conflict", args, ok=False)
    for other in (ALEX, KIM):
        assert "no such" in call(client, other, "resolve_conflict", args, kind="human", ok=False)
    check = {"job_id": asked["id"]}
    assert "no such" in call(client, KIM, "complete_text_decision_check", check, ok=False)
    assert held(reg) == 1 and CHANGE not in titles(reg)


def test_no_answer_saves_nothing_and_the_text_is_deleted(reg, client, rules, monkeypatch):
    before, asked = titles(reg), ask(client, rules)
    now = time.time()
    monkeypatch.setattr(challenges, "_now", lambda: now + challenges.ANSWER_SECONDS + 1)
    args = {"id": asked["id"], "choice": "supersede"}
    assert "no such" in call(client, SAM, "resolve_conflict", args, kind="human", ok=False)
    assert titles(reg) == before


@pytest.mark.parametrize("agents", ["clean", "broken"])
def test_the_background_job_deletes_an_expired_text(reg, client, rules, monkeypatch, agents):
    """With no later save, and also while the agents' own clean-up fails."""
    ask(client, rules)
    save(client, KIM)
    now = time.time()
    if agents == "broken":
        monkeypatch.setattr(registry, "_clean_up_agents", lambda: 1 / 0)

    async def one_pass() -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.5):
                await registry._agent_cleanup_loop(60)

    asyncio.run(one_pass())
    assert held(reg) == 2  # neither is past its time
    monkeypatch.setattr(challenges, "_now", lambda: now + challenges.COMPARE_SECONDS + 60)
    asyncio.run(one_pass())
    assert held(reg) == 1  # the question to a person has 7 days
    monkeypatch.setattr(challenges, "_now", lambda: now + challenges.ANSWER_SECONDS + 60)
    asyncio.run(one_pass())
    assert held(reg) == 0


def test_the_same_save_again_returns_the_same_question(reg, client, rules):
    first = save(client)
    assert first["challenge"] == "compare" and first["pending_work"]
    assert save(client)["id"] == first["id"]
    asked = judge(client, first, {rules["outage"]: verdict("reverses", CLAUSES["outage"])})
    assert save(client) == asked and held(reg) == 1


def test_a_change_that_contradicts_nothing_is_saved_by_the_last_comparison(reg, client, rules):
    done = judge(client, save(client), {})
    assert done["saved"] is True and done["object"]["title"] == CHANGE
    assert held(reg) == 0 and CHANGE in titles(reg)


def test_a_failed_comparison_does_not_hold_the_save(reg, client, rules):
    reply = save(client)
    while reply.get("pending_work"):
        answers = [{"work_id": i["work_id"], "error": "timeout"} for i in reply["pending_work"]]
        args = {"job_id": reply["id"], "answers": answers}
        reply = call(client, SAM, "complete_text_decision_check", args)
    assert reply["saved"] is True


def test_an_earlier_decision_that_ended_meanwhile_is_not_replaced(reg, client, rules):
    asked = ask(client, rules, "reverses")
    reg.retire(rules["outage"], Actor("human", ALEX), access=rp.page_admin())
    args = {"id": asked["id"], "choice": "supersede"}
    call(client, SAM, "resolve_conflict", args, kind="human")
    assert reg.get(rules["outage"])["status"] == "retired"
    assert reg.get(rules["stalled"])["status"] == "superseded"


def test_a_question_whose_decisions_all_ended_saves_without_an_answer(reg, client, rules):
    asked = ask(client, rules)
    for old in rules.values():
        reg.retire(old, Actor("human", ALEX), access=rp.page_admin())
    done = call(client, SAM, "complete_text_decision_check", {"job_id": asked["id"]})
    assert done["saved"] is True and held(reg) == 0


def test_a_rewritten_earlier_decision_is_asked_about_again(reg, client, rules):
    asked = ask(client, rules)
    reg.db.execute(
        "UPDATE registry_decisions SET body = ? WHERE id = ?", ("Changed.", rules["outage"])
    )
    args = {"id": asked["id"], "choice": "supersede"}
    assert "changed" in call(client, SAM, "resolve_conflict", args, kind="human", ok=False)
    assert CHANGE not in titles(reg)
    assert save(client)["challenge"] == "compare"


# ── a decision that changes meanwhile ───────────────────────────────────


def edit(reg, object_id: str) -> None:
    reg.db.execute("UPDATE registry_decisions SET body = 'Changed.' WHERE id = ?", (object_id,))


def before_the_save(monkeypatch, reg, act) -> None:
    """Run ``act`` after the last check outside the save, just before the save itself."""
    store = reg.put_object

    async def later(*args, **kwargs):
        act()
        return await store(*args, **kwargs)

    monkeypatch.setattr(reg, "put_object", later)


def test_an_edit_just_before_a_confirmed_save_stops_it(reg, client, rules, monkeypatch):
    asked = ask(client, rules, "reverses")
    before_the_save(monkeypatch, reg, lambda: edit(reg, rules["outage"]))
    args = {"id": asked["id"], "choice": "supersede"}
    assert "changed" in call(client, SAM, "resolve_conflict", args, kind="human", ok=False)
    assert CHANGE not in titles(reg) and held(reg) == 0
    assert {reg.get(i)["status"] for i in rules.values()} == {"recorded"}
    assert not reg.db.execute("SELECT 1 FROM registry_decision_notices")


@pytest.mark.parametrize("when", ["before the answer", "before the save"])
@pytest.mark.parametrize("answered", [True, False])
def test_an_edit_of_an_unchanged_decision_also_stops_the_save(
    reg, client, rules, monkeypatch, when, answered
):
    """Its new text was never compared, whether the question was answered or ended itself."""
    found = {rules["outage"]: verdict("reverses", CLAUSES["outage"])}
    asked = judge(client, save(client), found)
    if not answered:
        reg.retire(rules["outage"], Actor("human", ALEX), access=rp.page_admin())
    if when == "before the save":
        before_the_save(monkeypatch, reg, lambda: edit(reg, rules["record"]))
    else:
        edit(reg, rules["record"])
    if answered:
        args = {"id": asked["id"], "choice": "supersede"}
        refused = call(client, SAM, "resolve_conflict", args, kind="human", ok=False)
    else:
        args = {"job_id": asked["id"]}
        refused = call(client, SAM, "complete_text_decision_check", args, ok=False)
    assert "changed" in refused and CHANGE not in titles(reg) and held(reg) == 0


@pytest.mark.parametrize("when", ["before the last answer", "before the save"])
def test_an_edit_stops_a_save_that_changed_nothing(reg, client, rules, monkeypatch, when):
    reply = save(client)
    if when == "before the save":
        before_the_save(monkeypatch, reg, lambda: edit(reg, rules["record"]))
    else:
        edit(reg, rules["record"])
    [item] = reply["pending_work"]
    shown = json.loads(item["prompt"].rsplit("\n\n", 1)[1])
    text = json.dumps({i: {"relation": "none"} for i in shown["decisions"]})
    args = {"job_id": reply["id"], "answers": [{"work_id": item["work_id"], "text": text}]}
    assert "changed" in call(client, SAM, "complete_text_decision_check", args, ok=False)
    assert CHANGE not in titles(reg) and held(reg) == 0


def test_a_finished_comparison_takes_no_other_answer(reg, client, rules, monkeypatch):
    """A second call cannot turn a save that is already under way into a reversal."""
    reply = save(client)
    [item] = reply["pending_work"]
    failed = [{"work_id": item["work_id"], "error": "timeout"}]
    people, actor = frozenset({SAM}), agent_of(SAM)

    def take(answers):
        args = {"job_id": reply["id"], "answers": answers}
        return challenges._take_answers(reg, args, people, actor, context_for_actor(actor), None)

    assert take(failed) is None
    found = {i: {"relation": "none"} for i in rules.values()}
    found[rules["outage"]] = verdict("reverses", CLAUSES["outage"])
    assert take([{"work_id": item["work_id"], "text": json.dumps(found)}]) is None
    assert save(client)["message"] == challenges._CLEAR_MESSAGE
    done = call(client, SAM, "complete_text_decision_check", {"job_id": reply["id"]})
    assert done["challenge"] == "no_change"


def test_a_question_is_never_saved_as_a_change_of_nothing(reg, client, rules):
    asked = ask(client, rules, "reverses")
    row = challenges._row(reg, "id = ?", asked["id"])
    with pytest.raises(challenges._Changed):
        asyncio.run(challenges._save(reg, row, [], agent_of(SAM), None))
    assert CHANGE not in titles(reg)


@pytest.mark.parametrize("again", ["next page", "same save"])
def test_a_decision_that_became_personal_is_not_shown_again(reg, client, rules, again):
    reply = save(client)
    secret = rules["record"]
    assert secret in json.dumps(reply)
    reg.db.execute("UPDATE registry_decisions SET scope = 'personal' WHERE id = ?", (secret,))
    if again == "same save":
        shown = json.dumps(save(client))
        assert rules["outage"] in shown
    else:
        args = {"job_id": reply["id"]}
        shown = call(client, SAM, "complete_text_decision_check", args, ok=False)
        assert held(reg) == 0
    assert secret not in shown and RULES["record"] not in shown


@pytest.mark.parametrize("change", ["scope = 'personal'", "title = 'Record each batch twice.'"])
def test_a_save_whose_area_changed_during_its_lookup_is_sent_again(
    reg, client, rules, monkeypatch, change
):
    find, done = area_authors.find, []
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 30)

    def changed_meanwhile(*args):
        area = find(*args)
        if not done:
            done.append(None)
            update = f"UPDATE registry_decisions SET {change} WHERE id = ?"
            reg.db.execute(update, (rules["record"],))
        return area

    monkeypatch.setattr(area_authors, "find", changed_meanwhile)
    args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b2"}
    args |= {"scope": "repo", "anchors": [{"path": AREA}]}
    refused = call(client, SAM, "put_decision", args, ok=False)
    assert "changed meanwhile" in refused and RULES["record"] not in refused
    assert CHANGE not in titles(reg) and held(reg) == 0
    assert save(client)["challenge"] == "compare"


def test_a_scope_update_waits_for_challenge_creation(reg, client, rules, monkeypatch):
    if not reg.db.postgres:
        pytest.skip("exercises PostgreSQL READ COMMITTED")
    sources_changed = challenges._sources_changed
    probes = []
    secret = rules["record"]

    def update(other):
        other.execute("UPDATE registry_decisions SET scope = 'personal' WHERE id = ?", (secret,))

    with contextlib.closing(reg.db.sibling()) as other:

        def probe(*args):
            changed = sources_changed(*args)
            with pytest.raises(RegistryBusy), other.transaction():
                other.execute("SET LOCAL lock_timeout = '50ms'")
                update(other)
            probes.append(secret)
            return changed

        monkeypatch.setattr(challenges, "_sources_changed", probe)
        monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 10.0)
        reply = save(client)
        assert reply["challenge"] == "compare" and probes == [secret]
        assert held(reg) == 1
        update(other)


def test_challenge_creation_uses_current_rows_even_with_a_snapshot(reg, client, rules, monkeypatch):
    if not reg.db.mysql:
        pytest.skip("exercises MySQL REPEATABLE READ")
    earlier = save(client)["id"]
    reg.db.execute(
        "UPDATE registry_decisions SET title = 'Log every batch' WHERE id = ?", (rules["record"],)
    )
    with reg.db._conn.raw.cursor() as cursor:
        cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    usable = challenges._usable
    changed = []

    with contextlib.closing(reg.db.sibling()) as other:

        def make_personal_after_snapshot(reader, *args):
            result = usable(reader, *args)
            if reader is reg and not changed:
                assert not result
                other.execute(
                    "UPDATE registry_decisions SET scope = 'personal' WHERE id = ?",
                    (rules["outage"],),
                )
                changed.append(True)
            return result

        monkeypatch.setattr(challenges, "_usable", make_personal_after_snapshot)
        monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 10.0)
        args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b2"}
        args |= {"scope": "repo", "anchors": [{"path": AREA}]}
        refused = call(client, SAM, "put_decision", args, ok=False)
        assert changed and "changed meanwhile" in refused
        assert RULES["outage"] not in refused
        assert reg.db.execute("SELECT id FROM registry_challenges") == [(earlier,)]


def test_reading_a_comparison_again_does_not_keep_its_text_longer(reg, client, rules):
    reply = save(client)

    def deadline():
        return reg.db.execute("SELECT deadline_at FROM registry_challenges")

    before = deadline()
    call(client, SAM, "complete_text_decision_check", {"job_id": reply["id"]})
    assert deadline() == before


def test_the_same_save_sent_twice_at_once_makes_one_question(reg, client, rules, monkeypatch):
    find, both = area_authors.find, threading.Barrier(2, timeout=10)
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 10.0)
    monkeypatch.setattr(area_authors, "find", lambda *a: (find(*a), both.wait())[0])
    actor = agent_of(SAM)
    args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
    args["anchors"] = [{"path": AREA}]

    async def twice():
        access = context_for_actor(actor)
        sent = (
            challenges.screen(reg, args, actor, None, access, save_budget.SaveBudget())
            for _ in range(2)
        )
        return await asyncio.gather(*sent)

    first, second = asyncio.run(twice())
    assert first["id"] == second["id"] and held(reg) == 1


def test_the_second_of_two_equal_saves_is_not_shown_what_it_may_not_read(
    reg, client, rules, monkeypatch
):
    find, secret = area_authors.find, rules["record"]
    twin = []

    def won_by_a_twin(*args):
        """The twin is held meanwhile, then one of its decisions becomes Personal."""
        area = find(*args)
        if not twin:
            twin.append(None)
            twin[0] = asyncio.run(screened())
            reg.db.execute(
                "UPDATE registry_decisions SET scope = 'personal' WHERE id = ?", (secret,)
            )
        return area

    def screened():
        actor, budget = agent_of(SAM), save_budget.SaveBudget()
        args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
        args["anchors"] = [{"path": AREA}]
        return challenges.screen(reg, args, actor, None, context_for_actor(actor), budget)

    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 10.0)
    monkeypatch.setattr(area_authors, "find", won_by_a_twin)
    with pytest.raises(challenges._Changed):
        asyncio.run(screened())
    assert secret in json.dumps(twin[0])
    again = json.dumps(asyncio.run(screened()))
    assert rules["outage"] in again
    assert secret not in again and RULES["record"] not in again


def test_a_late_twin_of_a_confirmed_save_asks_nothing(reg, client, rules, monkeypatch):
    """It passed the first look for a stored save before that save was confirmed."""
    from mira.registry.decision_evidence import Event, Evidence

    find, first = area_authors.find, []
    actor = agent_of(SAM)
    said = Evidence("now", SAM, (Event("now", "e1", CHANGE),))
    args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
    args |= {"anchors": [{"path": AREA}], "quote": CHANGE}

    def screened():
        budget = save_budget.SaveBudget()
        return challenges.screen(reg, args, actor, said, context_for_actor(actor), budget)

    def confirmed_meanwhile(*given):
        area = find(*given)
        if not first:
            first.append(None)
            asked = judge(client, asyncio.run(screened()), {})
            first[0] = asked["object"]["id"]
        return area

    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 10.0)
    monkeypatch.setattr(area_authors, "find", confirmed_meanwhile)
    assert asyncio.run(screened()) is None and held(reg) == 0
    access = context_for_actor(actor)
    stored = asyncio.run(reg.put_object(args, actor, evidence=said, access=access))
    assert stored["existing"] is True and stored["object"]["id"] == first[0]


def test_a_fragment_never_goes_on_in_another_decision(reg, client, rules):
    asked = ask(client, rules)
    row, access = challenges._row(reg, "id = ?", asked["id"]), context_for_actor(agent_of(SAM))
    frame = len(json.dumps({**asked, "changes": []})) + len(challenges._MORE_MESSAGE) + 280

    def read(offset: int, fragment: int) -> dict:
        room = lambda page: frame - len(json.dumps(page))  # noqa: E731
        return challenges._state(reg, row, access, room, offset, fragment)

    page = read(0, 0)
    fragment = page["item_fragment"]["next_offset"]
    assert fragment and page["next_result_offset"] == 0
    reg.retire(asked["changes"][0]["decision_id"], Actor("human", ALEX), access=rp.page_admin())
    with pytest.raises(challenges.RegistryError, match="result_offset 1"):
        read(0, fragment)
    text = read(1, 0)["item_fragment"]["text"]
    assert asked["changes"][1]["decision_id"] in text


def test_a_question_that_does_not_fit_is_read_in_pages(reg, client, rules):
    asked = ask(client, rules)
    row, access = challenges._row(reg, "id = ?", asked["id"]), context_for_actor(agent_of(SAM))
    whole = {c["decision_id"]: c for c in asked["changes"]}
    one = max(len(json.dumps(c)) for c in asked["changes"])

    def read(limit: int) -> dict:
        def room(page):
            return limit - len(json.dumps(page))

        got, offset, fragment, text = {}, 0, 0, ""
        for _ in range(500):
            page = challenges._state(reg, row, access, room, offset, fragment)
            assert room(page) >= 0
            got |= {c["decision_id"]: c for c in page["changes"]}
            piece = page.get("item_fragment")
            if piece:
                text += piece["text"]
                fragment = piece["next_offset"] or 0
                if fragment:
                    continue
                item = json.loads(text)
                got[item["decision_id"]], text = item, ""
            if "next_result_offset" not in page:
                return got
            assert "next_result_offset" in page["message"]
            offset = page["next_result_offset"]
        raise AssertionError("the question never ended")

    frame = len(json.dumps({**asked, "changes": []})) + len(challenges._MORE_MESSAGE) + 80
    assert read(frame + one + 20) == whole  # whole changes, one or so a page
    assert read(frame + 200) == whole  # less than one change a page
    args = {"job_id": asked["id"], "result_offset": 2}
    [last] = call(client, SAM, "complete_text_decision_check", args)["changes"]
    assert last == asked["changes"][2]


# ── who is challenged ───────────────────────────────────────────────────


def saved_at_once(reply: dict) -> bool:
    return "challenge" not in reply and bool(reply["object"]["id"])


def test_an_author_of_a_live_decision_is_not_challenged(client, rules):
    assert saved_at_once(save(client, ALEX))


def test_an_area_without_a_named_author_is_not_challenged(reg, client):
    nobody = Actor("agent", "old-session", "model-x")
    fields = {"title": RULES["outage"], "repo": REPO, "session": "s", "branch": "b"}
    asyncio.run(reg.put_object({**fields, "anchors": [{"path": AREA}]}, nobody))
    assert saved_at_once(save(client))


def test_an_unknown_saver_is_not_challenged(client, rules):
    assert saved_at_once(save(client, ""))


@pytest.mark.parametrize("kind", ["rule", "constraint", "requirement"])
def test_an_old_kind_that_saves_a_decision_is_challenged(reg, client, rules, kind):
    actor = agent_of(SAM)
    args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "kind": kind}
    args |= {"session": "now", "branch": "b", "anchors": [{"path": AREA}]}
    budget = save_budget.SaveBudget()
    sent = challenges.screen(reg, args, actor, None, context_for_actor(actor), budget)
    assert asyncio.run(sent)["challenge"] == "compare"


def test_a_repository_scoped_token_is_not_held(reg, client, rules):
    """It may not answer a comparison, so its save could never end."""
    args = {"title": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
    args["anchors"] = [{"path": AREA}]
    token = dw._token(SAM, sub=f"session-of-{SAM}", repos=[REPO])
    result = dw._tool(client, token, "put_decision", args)
    assert not result.get("isError"), result
    assert saved_at_once(json.loads(result["content"][0]["text"])) and held(reg) == 0


def test_github_access_does_not_make_another_save(reg, client, rules):
    """A later grant is no other writer, and the stored save holds no grant."""
    args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
    args["anchors"] = [{"path": AREA}]
    ids = []
    for until in (1.0, 2.0):
        github = GitHubCaller(7, "sam-dev", write_repository=("example", "x"), write_until=until)
        actor = replace(agent_of(SAM), github=github)
        budget = save_budget.SaveBudget()
        sent = challenges.screen(reg, args, actor, None, context_for_actor(actor), budget)
        ids.append(asyncio.run(sent)["id"])
    assert ids[0] == ids[1]
    row = challenges._row(reg, "id = ?", ids[0])
    assert "github" not in row["payload"]["actor"]
    assert challenges._writer(row, actor) == actor


def test_a_question_names_all_it_changes_or_is_not_confirmed(reg, client, rules, monkeypatch):
    asked = ask(client, rules, "reverses")
    select = reg._select_visible

    def narrower(access, where="1=1", params=(), **kwargs):
        rows = select(access, where, params, **kwargs)
        return [row for row in rows if row["id"] != rules["record"]]

    monkeypatch.setattr(reg, "_select_visible", narrower)
    args = {"id": asked["id"], "choice": "supersede"}
    assert "access" in call(client, SAM, "resolve_conflict", args, kind="human", ok=False)
    assert CHANGE not in titles(reg) and held(reg) == 1


def test_words_find_the_area_when_nothing_is_anchored(reg, client):
    # Only a person's own statements are compared by words, as in the existing check.
    person = Actor("human", ALEX)
    fields = {"body": RULES["outage"], "repo": REPO, "session": "s", "branch": "b"}
    old = asyncio.run(
        reg.put_object(
            {**fields, "title": RULES["outage"]}, person, access=context_for_actor(person)
        )
    )["object"]["id"]
    reply = save(client, anchors=[])
    assert reply["challenge"] == "compare"
    assert old in reply["pending_work"][0]["prompt"]


def test_a_personal_save_is_never_challenged(reg, client, rules):
    reply = save(client, scope="personal")
    assert saved_at_once(reply) and reply["object"]["scope"] == "personal"


def test_a_personal_decision_leaves_no_trace_in_a_challenge(reg, client, rules):
    def shown(reply):
        return json.dumps({k: v for k, v in reply.items() if k != "id"})

    before = shown(save(client))
    secret = put(reg, "Alex likes the oven check answers in teal ink", scope="personal")
    for table in ("registry_challenges",):
        reg.db.execute(f"DELETE FROM {table}")  # noqa: S608
    after = shown(save(client))
    assert after == before and secret not in after and "teal" not in after


@pytest.mark.parametrize("other", ["tied", "matched"])
def test_the_savers_own_personal_decision_never_makes_them_an_author(reg, client, other):
    """Its words match the new text better than the other person's shared decision."""
    mine = put(reg, CHANGE, SAM, scope="personal", anchors=[])
    human = Actor("human", SAM)
    typed = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "s", "branch": "b"}
    said = asyncio.run(
        reg.put_object({**typed, "scope": "personal"}, human, access=context_for_actor(human))
    )["object"]["id"]
    if other == "tied":
        theirs, anchors = put(reg, RULES["outage"]), [{"path": AREA}]
    else:
        alex, anchors = Actor("human", ALEX), []
        fields = {**typed, "title": RULES["outage"], "body": RULES["outage"]}
        theirs = asyncio.run(reg.put_object(fields, alex, access=context_for_actor(alex)))[
            "object"
        ]["id"]

    actor = agent_of(SAM)
    draft, _, _ = reg.draft({**typed, "title": CHANGE}, actor)
    access = context_for_actor(actor)
    assert SAM in access.people  # Sam's agent may read both Personal decisions
    near, _ = reg._human_word_candidates(area_authors._words(CHANGE), set(), 8, access, draft)
    assert not {mine, said} & {row["id"] for row in near}

    reply = save(client, anchors=anchors)
    assert reply["challenge"] == "compare"
    shown = json.dumps(reply)
    assert theirs in shown and mine not in shown and said not in shown


def test_a_personal_decision_alone_names_no_author(reg, client):
    put(reg, RULES["outage"], scope="personal")
    assert saved_at_once(save(client))


@pytest.fixture
def history(tmp_path, monkeypatch):
    """Merged pull requests: ``merged(author, count, path)``."""
    from mira.dashboard.db import PRReviewProgress

    db = AppDatabase(url=f"sqlite:///{tmp_path / 'app.db'}")
    monkeypatch.setattr(area_authors, "_history", lambda: db)
    numbers = iter(range(1, 1000))

    def merged(author: str, count: int, path: str = AREA, days: float = 10) -> None:
        for number in (next(numbers) for _ in range(count)):
            at = time.time() - days * 86400
            db.upsert_pull_request(
                "example", "bakery", number, author=author, state="merged", merged_at=at
            )
            db.upsert_pr_review_progress(
                PRReviewProgress("example", "bakery", number, [path, "other.py"], [], [])
            )

    return merged


def login(reg, person: str, name: str) -> None:
    reg.db.execute(
        "INSERT INTO registry_github_logins (person, github_login) VALUES (?, ?)", (person, name)
    )


@pytest.mark.parametrize("fallback", [False, True], ids=["explicit", "fallback"])
@pytest.mark.parametrize(
    "history_state, repo",
    [
        ("no-dashboard", REPO),
        ("ineligible", "bakery"),
        ("ineligible", "example/"),
        ("ineligible", "/bakery"),
        ("ineligible", "example/subgroup/bakery"),
        ("eligible", REPO),
    ],
)
def test_identity_reads_require_eligible_history(
    reg, history, mocker, fallback, history_state, repo
):
    person = Actor("human", ALEX)
    fields = {
        "title": RULES["outage"],
        "body": RULES["outage"],
        "repo": REPO,
        "session": "s",
        "branch": "b",
    }
    old = asyncio.run(
        reg.put_object(
            {**fields, "anchors": [{"path": AREA}]},
            person,
            access=context_for_actor(person),
        )
    )["object"]["id"]
    if history_state == "ineligible":
        reg.db.execute("UPDATE registry_anchors SET repo = ? WHERE object_id = ?", (repo, old))
    login(reg, SAM, "sam-dev")
    history("Sam-Dev", 1)
    if history_state == "no-dashboard":
        mocker.patch.object(area_authors, "_history", return_value=None)
    registry_queries = mocker.spy(RegistryDB, "execute")
    dashboard_queries = mocker.spy(AppDatabase, "_rows")

    actor = agent_of(SAM)
    fields = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
    obj, _, _ = reg.draft(fields, actor)
    if not fallback:
        fields["anchors"] = [{"repo": repo, "path": AREA}]
    area = area_authors.find(reg, obj, fields, frozenset({SAM}), context_for_actor(actor))

    if history_state == "eligible":
        assert area is None
    else:
        assert area is not None and area.owners == {old: frozenset({ALEX})}
    expected = int(history_state == "eligible")
    assert (
        sum(
            "FROM registry_github_logins" in call.args[1]
            for call in registry_queries.call_args_list
        )
        == expected
    )
    assert (
        sum("FROM pull_requests" in call.args[1] for call in dashboard_queries.call_args_list)
        == expected
    )


def test_gitlab_paths_do_not_use_the_github_history_budget(mocker):
    history = mocker.Mock()
    paths = [(REPO, f"files/{index}.py", "gitlab") for index in range(25)]
    assert area_authors._history_paths(paths, history) == (None, {})
    history.assert_not_called()
    assert area_authors._history_paths([*paths, (REPO, AREA, "github")], history) == (
        history.return_value,
        {REPO: [AREA]},
    )
    history.assert_called_once_with()


@pytest.mark.parametrize(("mine", "challenged"), [(1, True), (2, False)])
def test_a_fifth_of_the_years_changes_makes_an_author(
    reg, client, rules, history, mine, challenged
):
    login(reg, SAM, "sam-dev")
    history("Sam-Dev", mine)
    history("alex-dev", 10 - mine)
    assert ("challenge" in save(client)) is challenged


def test_old_changes_and_other_files_do_not_count(reg, client, rules, history):
    login(reg, SAM, "sam-dev")
    history("sam-dev", 9, days=400)
    history("sam-dev", 9, path="ovens/schedule.pyi")
    history("alex-dev", 3)
    assert save(client)["challenge"] == "compare"


def test_a_path_that_differs_only_in_case_is_another_file(reg, client, rules, history):
    login(reg, SAM, "sam-dev")
    history("sam-dev", 9, path="ovens/Schedule.py")
    history("alex-dev", 3)
    assert save(client)["challenge"] == "compare"
    assert save(client, anchors=[{"path": "Ovens/"}, {"path": AREA}])["challenge"] == "compare"


def test_a_directory_anchor_covers_its_files(reg, client, rules, history):
    login(reg, SAM, "sam-dev")
    history("sam-dev", 2)
    assert saved_at_once(save(client, anchors=[{"path": "ovens/"}, {"path": AREA}]))


def test_a_mapped_change_author_names_the_area(reg, client, history):
    """The decision itself has no known owner. The change history names one."""
    nobody = Actor("agent", "old-session", "model-x")
    fields = {"title": RULES["outage"], "repo": REPO, "session": "s", "branch": "b"}
    asyncio.run(reg.put_object({**fields, "anchors": [{"path": AREA}]}, nobody))
    login(reg, ALEX, "alex-dev")
    history("alex-dev", 3)
    assert save(client)["challenge"] == "compare"


@pytest.mark.parametrize("source", ["page", "monitor"])
def test_a_listed_owner_is_an_author(reg, client, rules, source):
    owners = [{"path": "ovens/", "person": SAM}]
    area_authors.set_owners(reg, rp.operator(), source, REPO, owners, "importer")
    assert saved_at_once(save(client))
    assert save(client, KIM)["challenge"] == "compare"


def test_an_author_of_the_named_files_is_known_without_a_word_search(reg, monkeypatch, mocker):
    owners = [{"path": AREA, "person": SAM}]
    area_authors.set_owners(reg, rp.operator(), "page", REPO, owners, "importer")
    login(reg, SAM, "sam-dev")

    def ranked(*_):
        raise AssertionError("the words are not needed")

    monkeypatch.setattr(Registry, "_human_word_candidates", ranked)

    history = mocker.patch.object(area_authors, "_history", return_value=None)
    identities = mocker.spy(area_authors, "_github_people")
    fields, actor = {"title": CHANGE, "anchors": [{"path": AREA}]}, agent_of(SAM)
    obj, _, _ = reg.draft({**fields, "repo": REPO, "session": "s", "branch": "b"}, actor)
    access = context_for_actor(actor)
    assert area_authors.find(reg, obj, fields, frozenset({SAM}), access) is None
    history.assert_not_called()
    identities.assert_not_called()
    with pytest.raises(AssertionError, match="the words are not needed"):
        area_authors.find(reg, obj, fields, frozenset({ALEX}), access)


def test_an_unlinked_saver_without_an_area_does_not_read_history(reg, history, mocker):
    login(reg, ALEX, "alex-dev")
    dashboard_queries = mocker.spy(AppDatabase, "_rows")
    fields, actor = {"title": CHANGE, "anchors": [{"path": AREA}]}, agent_of(SAM)
    obj, _, _ = reg.draft({**fields, "repo": REPO, "session": "s", "branch": "b"}, actor)
    assert area_authors.find(reg, obj, fields, frozenset({SAM}), context_for_actor(actor)) is None
    dashboard_queries.assert_not_called()


def test_owner_lists_replace_and_never_empty(reg, client):
    args = {
        "source": "page",
        "repo": REPO,
        "owners": [{"path": AREA, "person": " Sam@Example.com "}],
    }
    token = dw._token("", sub=rp.OPERATOR)
    assert not dw._tool(client, token, "set_area_owners", args).get("isError")
    for bad in ([], [{"path": "", "person": SAM}], [{"path": AREA}], "no"):
        assert dw._tool(client, token, "set_area_owners", {**args, "owners": bad})["isError"]
    assert area_authors.listed(reg.db, [(REPO, AREA, "github")]) == {SAM}
    changed = {**args, "owners": [{"path": AREA, "person": KIM}]}
    assert not dw._tool(client, token, "set_area_owners", changed).get("isError")
    assert area_authors.listed(reg.db, [(REPO, AREA, "github")]) == {KIM}
    assert dw._tool(client, dw._token(SAM), "set_area_owners", args)["isError"]


# ── the time limit ──────────────────────────────────────────────────────


def test_a_slow_area_lookup_does_not_hold_a_save(reg, client, rules, monkeypatch):
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 0.3)
    find = area_authors.find
    monkeypatch.setattr(area_authors, "find", lambda *a: (time.sleep(1.5), find(*a))[1])
    started = time.monotonic()
    assert saved_at_once(save(client))
    assert time.monotonic() - started < 1.4
    time.sleep(1.6)  # the late lookup must not leave a question behind
    assert held(reg) == 0


def test_a_failed_area_lookup_does_not_hold_a_save(client, rules, monkeypatch):
    def broken(*_):
        raise RuntimeError("no")

    monkeypatch.setattr(area_authors, "find", broken)
    assert saved_at_once(save(client))


def test_an_unconfirmed_question_never_lets_the_save_through(reg, client, rules, monkeypatch):
    """The question may be stored, so the decision must not be stored beside it."""
    hold = challenges._hold

    def slow_commit(*args):
        reply = hold(*args)
        time.sleep(1.5)  # its COMMIT was sent; the answer is late
        return reply

    monkeypatch.setattr(challenges, "_hold", slow_commit)
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 1.0)
    monkeypatch.setattr(save_budget, "COMMIT_SECONDS", 0.1)
    args = {"title": CHANGE, "body": CHANGE, "repo": REPO, "session": "now", "branch": "b2"}
    args |= {"scope": "repo", "anchors": [{"path": AREA}]}
    refused = call(client, SAM, "put_decision", args, ok=False)
    assert "Nothing was saved" in refused and CHANGE not in titles(reg)
    monkeypatch.undo()
    monkeypatch.setenv("REGISTRY_JWT_SECRET", dw.SECRET)


def test_a_save_whose_caller_left_leaves_no_question(reg, client, rules, monkeypatch):
    find, started, go = area_authors.find, threading.Event(), threading.Event()
    monkeypatch.setattr(area_authors, "find", lambda *a: (started.set(), go.wait(10), find(*a))[2])
    actor = agent_of(SAM)
    args = {"title": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
    args["anchors"] = [{"path": AREA}]

    async def leave():
        budget = save_budget.SaveBudget()
        sent = challenges.screen(reg, args, actor, None, context_for_actor(actor), budget)
        task = asyncio.create_task(sent)
        await asyncio.to_thread(started.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(leave())
    go.set()
    # Both lookup threads are free again only after the abandoned one has ended.
    done = threading.Barrier(3, timeout=10)
    for _ in range(2):
        challenges._executor.submit(done.wait)
    done.wait()
    assert held(reg) == 0


def test_the_lookup_is_part_of_the_saves_own_limit(client, rules, monkeypatch):
    """A save whose time went to the lookup stores nothing and says so."""
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 0.5)
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 0.6)
    monkeypatch.setattr(area_authors, "find", lambda *_: time.sleep(1))
    token = dw._token(SAM, sub=f"session-of-{SAM}")
    args = {"title": CHANGE, "repo": REPO, "session": "now", "branch": "b", "scope": "repo"}
    started = time.monotonic()
    result = dw._tool(client, token, "put_decision", args)
    assert result["isError"] and "Nothing was saved" in result["content"][0]["text"]
    assert time.monotonic() - started < 2


# ── notices ─────────────────────────────────────────────────────────────


def confirmed(client, rules) -> str:
    asked = ask(client, rules)
    args = {"id": asked["id"], "choice": "supersede"}
    return call(client, SAM, "resolve_conflict", args, kind="human")["object"]["id"]


def notices(client, person: str) -> list[dict]:
    res = client.get("/api/registry/notices", headers={"x-test-user": person})
    assert res.status_code == 200, res.text
    return res.json()["items"]


def test_the_earlier_author_sees_a_notice_until_they_dismiss_it(reg, client, rules):
    new = confirmed(client, rules)
    shown = notices(client, ALEX)
    assert {(n["new_id"], n["old_id"], n["by"], n["relation"]) for n in shown} == {
        (new, old, SAM, "narrows") for old in rules.values()
    }
    assert notices(client, SAM) == notices(client, KIM) == []
    url = "/api/registry/notices/seen"
    body = {"new_id": new, "old_id": rules["outage"]}
    client.post(url, json=body, headers={"x-test-user": KIM})
    assert len(notices(client, ALEX)) == 3
    client.post(url, json=body, headers={"x-test-user": ALEX})
    assert len(notices(client, ALEX)) == 2


def test_the_earlier_author_is_told_once_at_their_next_session_start(reg, client, rules):
    new = confirmed(client, rules)

    def start(person: str) -> list[dict]:
        session = call(client, person, "register_agent_session", {})
        got = call(
            client,
            person,
            "receive_agent_messages",
            {"session_id": session["session_id"], "lease": session["lease"]},
        )
        return got["items"]

    assert start(SAM) == []
    [message] = start(ALEX)
    assert new in message["body"] and SAM in message["body"]
    assert all(old in message["body"] for old in rules.values())
    assert start(ALEX) == []


def told_at(reg) -> set[float]:
    return {row[0] for row in reg.db.execute("SELECT told_at FROM registry_decision_notices")}


@pytest.mark.parametrize("fails", ["second claim", "send"])
def test_a_failed_telling_is_told_whole_to_the_next_session(reg, client, rules, monkeypatch, fails):
    confirmed(client, rules)
    from mira.registry.agent_network import AgentNetwork

    if fails == "send":
        monkeypatch.setattr(AgentNetwork, "send", lambda *_: 1 / 0)
    else:
        execute, claims = RegistryDB.execute_rowcount, []

        def second_fails(self, sql, params=()):
            if "SET told_at" in sql:
                claims.append(sql)
                if len(claims) == 2:
                    raise RuntimeError("no")
            return execute(self, sql, params)

        monkeypatch.setattr(RegistryDB, "execute_rowcount", second_fails)
    call(client, ALEX, "register_agent_session", {})
    assert told_at(reg) == {0}
    monkeypatch.undo()
    monkeypatch.setenv("REGISTRY_JWT_SECRET", dw.SECRET)
    session = call(client, ALEX, "register_agent_session", {})
    args = {"session_id": session["session_id"], "lease": session["lease"]}
    [message] = call(client, ALEX, "receive_agent_messages", args)["items"]
    assert all(old in message["body"] for old in rules.values())
    assert 0 not in told_at(reg)


@pytest.mark.parametrize("which", ["old", "new"])
def test_a_notice_ends_when_either_decision_becomes_personal(reg, client, rules, which):
    new = confirmed(client, rules)
    hidden = [new] if which == "new" else list(rules.values())
    for object_id in hidden:
        reg.db.execute(
            "UPDATE registry_decisions SET scope = 'personal', author = ? WHERE id = ?",
            (ALEX, object_id),
        )
    assert notices(client, ALEX) == []
    call(client, ALEX, "register_agent_session", {})
    assert told_at(reg) == {0}


def test_a_long_backlog_of_notices_is_read_in_batches(reg, client, rules, monkeypatch):
    confirmed(client, rules)
    before = notices(client, ALEX)
    monkeypatch.setattr(decision_notices, "_IN_BATCH", 1)
    assert len(before) == 3 and notices(client, ALEX) == before


def test_a_notice_that_fails_never_stops_a_session(client, rules, monkeypatch):
    confirmed(client, rules)
    monkeypatch.setattr(decision_notices, "_waiting", lambda *_: 1 / 0)
    assert call(client, ALEX, "register_agent_session", {})["session_id"]
