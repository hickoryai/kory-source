"""HAI-16646: a change to another author's area is asked about before it is saved.

Every person, repository, statement and id here is synthetic. ``REPLAY`` has the shape
of the change this was built for: one outage rule that narrowed three earlier rules of
another author, and that nobody asked its writer about.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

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
from mira.registry.db import RegistryDB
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
    reg.retire(rules["outage"], Actor("human", ALEX))
    args = {"id": asked["id"], "choice": "supersede"}
    call(client, SAM, "resolve_conflict", args, kind="human")
    assert reg.get(rules["outage"])["status"] == "retired"
    assert reg.get(rules["stalled"])["status"] == "superseded"


def test_a_question_whose_decisions_all_ended_saves_without_an_answer(reg, client, rules):
    asked = ask(client, rules)
    for old in rules.values():
        reg.retire(old, Actor("human", ALEX))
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
    assert area_authors.listed(reg.db, [(REPO, AREA)]) == {SAM}
    changed = {**args, "owners": [{"path": AREA, "person": KIM}]}
    assert not dw._tool(client, token, "set_area_owners", changed).get("isError")
    assert area_authors.listed(reg.db, [(REPO, AREA)]) == {KIM}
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


def test_the_lookup_is_part_of_the_saves_own_limit(client, rules, monkeypatch):
    """A save whose time went to the lookup stores nothing and says so."""
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 0.5)
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 0.6)
    monkeypatch.setattr(area_authors, "find", lambda *_: time.sleep(1))
    token = dw._token(SAM, sub=f"session-of-{SAM}")
    args = {"title": CHANGE, "repo": REPO, "session": "now", "branch": "b"}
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


def test_a_notice_that_fails_never_stops_a_session(client, rules, monkeypatch):
    confirmed(client, rules)
    monkeypatch.setattr(decision_notices, "_waiting", lambda *_: 1 / 0)
    assert call(client, ALEX, "register_agent_session", {})["session_id"]
