"""HAI-16797: a switch to shared on the page and a direct replacement are asked about too.

Both use the question that ``test_registry_challenge`` tests for a save. Every person,
repository, statement and id here is synthetic.
"""

# ruff: noqa: F401, F811 - an imported fixture is used as an argument of the same name

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from mira.dashboard import api as dashboard
from mira.dashboard.db import AppDatabase
from mira.registry import Actor, agent_network, area_authors, challenges, search_words
from mira.registry import access as access_rules
from tests import registry_policy as rp
from tests import test_decision_wording as dw
from tests.test_registry_challenge import (
    ALEX,
    CHANGE,
    CLAUSES,
    KIM,
    REPO,
    RULES,
    SAM,
    agent_of,
    call,
    client,
    held,
    judge,
    notices,
    put,
    reg,
    rules,
    verdict,
)

SECRET = "Alex likes the oven check answers in teal ink"


@pytest.fixture
def new(reg, client, rules) -> str:
    """Sam's shared decision, stored in Alex's area before anyone was asked."""
    return put(reg, CHANGE, SAM)


def supersede(client, new_id: str, old_id: str, person: str = SAM, **kwargs):
    args = {"new_id": new_id, "old_id": old_id}
    return call(client, person, "supersede_decision", args, **kwargs)


def resolve(client, asked: dict, choice: str, person: str = SAM, **kwargs):
    args = {"id": asked["id"], "choice": choice}
    return call(client, person, "resolve_conflict", args, kind="human", **kwargs)


def status(reg, object_id: str) -> str:
    return reg.get(object_id)["status"]


def retire(reg, object_id: str) -> None:
    """Alex, who made it, withdraws it."""
    reg.retire(object_id, Actor("human", ALEX), access=rp.page_admin())


def tables(reg) -> dict:
    """All that a held change must leave as it was."""
    return {
        table: sorted(map(repr, reg.db.execute(f"SELECT * FROM {table}")))  # noqa: S608
        for table in (
            "registry_decisions",
            "registry_relationships",
            "registry_decision_versions",
            "registry_decision_notices",
        )
    }


def expire(reg, monkeypatch, seconds: float) -> None:
    now = time.time()
    monkeypatch.setattr(challenges, "_now", lambda: now + seconds + 1)
    challenges.end_expired(reg)


# ── a direct replacement ─────────────────────────────────────────────────


def test_an_outsiders_replacement_waits_and_names_what_it_replaces(reg, client, rules, new):
    before = tables(reg)
    reply = supersede(client, new, rules["outage"])
    assert reply["saved"] is False and reply["challenge"] == "compare"
    assert "replaced" in reply["message"] and "saved yet" not in reply["message"]
    assert supersede(client, new, rules["outage"])["id"] == reply["id"]
    # The agent finds no contradiction, but the call itself replaces the decision.
    asked = judge(client, reply, {rules["record"]: verdict("narrows", CLAUSES["record"])})
    assert asked["challenge"] == "ask_person"
    assert {(c["decision_id"], c["relation"], c["author"]) for c in asked["changes"]} == {
        (rules["outage"], "reverses", ALEX),
        (rules["record"], "narrows", ALEX),
    }
    assert new not in json.dumps(asked["changes"])
    assert tables(reg) == before


def test_a_confirmed_replacement_applies_and_tells_the_earlier_author(reg, client, rules, new):
    decided = {key: reg.get(new)[key] for key in ("decided_by", "decided_at", "author")}
    asked = judge(client, supersede(client, new, rules["outage"]), {})
    done = resolve(client, asked, "supersede")
    assert done["saved"] is done["applied"] is True and done["challenge"] == "confirmed"
    assert (done["new"]["id"], done["old"]["id"]) == (new, rules["outage"])
    assert status(reg, rules["outage"]) == "superseded" and held(reg) == 0
    assert status(reg, rules["stalled"]) == status(reg, rules["record"]) == "recorded"
    assert {key: reg.get(new)[key] for key in decided} == decided
    [notice] = notices(client, ALEX)
    assert (notice["new_id"], notice["old_id"], notice["by"]) == (new, rules["outage"], SAM)


def test_a_confirmed_replacement_is_made_though_its_own_comparison_failed(reg, client, rules, new):
    reply = supersede(client, new, rules["outage"])
    [item] = reply["pending_work"]
    # The agent judges the others, one of them as narrowed, and never the replaced one.
    found = {rules["record"]: verdict("narrows", CLAUSES["record"])}
    found[rules["stalled"]] = {"relation": "none"}
    asked = reply
    for answer in ({"text": json.dumps(found)}, {"error": "timeout"}):
        args = {"job_id": reply["id"], "answers": [{"work_id": item["work_id"], **answer}]}
        asked = call(client, SAM, "complete_text_decision_check", args)
    assert {(c["decision_id"], c["relation"]) for c in asked["changes"]} == {
        (rules["outage"], "reverses"),
        (rules["record"], "narrows"),
    }
    done = resolve(client, asked, "supersede")
    assert done["applied"] is True and done["old"]["status"] == "superseded"
    assert status(reg, rules["outage"]) == "superseded"
    assert status(reg, rules["record"]) == "recorded"
    told = {(n["old_id"], n["relation"]) for n in notices(client, ALEX)}
    assert told == {(rules["outage"], "reverses"), (rules["record"], "narrows")}


def test_a_kept_or_unanswered_replacement_changes_nothing(reg, client, rules, new, monkeypatch):
    before = tables(reg)
    asked = judge(client, supersede(client, new, rules["outage"]), {})
    assert "replaced" in resolve(client, asked, "defer")["message"] and held(reg) == 1
    assert resolve(client, asked, "keep")["saved"] is False and held(reg) == 0
    assert tables(reg) == before
    judge(client, supersede(client, new, rules["outage"]), {})
    expire(reg, monkeypatch, challenges.ANSWER_SECONDS)
    assert held(reg) == 0 and tables(reg) == before
    supersede(client, new, rules["outage"])
    expire(reg, monkeypatch, 2 * challenges.ANSWER_SECONDS)
    assert held(reg) == 0 and tables(reg) == before  # nor when no agent compared it


def test_an_area_author_replaces_at_once(reg, client, rules):
    mine = put(reg, CHANGE, ALEX)
    assert supersede(client, mine, rules["outage"], ALEX)["applied"] is True
    assert held(reg) == 0
    owners = [{"path": "ovens/", "person": KIM}]
    area_authors.set_owners(reg, rp.operator(), "page", REPO, owners, "importer")
    theirs = put(reg, "Bake on paper.", KIM)
    assert supersede(client, theirs, rules["stalled"], KIM)["applied"] is True


def test_the_new_decision_itself_makes_no_author(reg, client, rules, new):
    assert supersede(client, new, rules["outage"])["challenge"] == "compare"
    another = put(reg, "Log oven checks twice.", SAM)
    assert supersede(client, another, rules["outage"])["applied"] is True  # ``new`` is Sam's


def test_an_area_with_no_named_author_asks_nobody(reg, client):
    nobody = Actor("agent", "old-session", "model-x")
    fields = {"title": RULES["outage"], "repo": REPO, "session": "s", "branch": "b"}
    old = asyncio.run(reg.put_object(fields, nobody))["object"]["id"]
    assert supersede(client, put(reg, CHANGE, SAM, anchors=[]), old)["applied"] is True


@pytest.mark.parametrize(
    ("tied", "same_words"),
    [(False, True), (False, False), (True, True)],
    ids=["word-overlap", "unrelated-word-match", "direct-tie"],
)
def test_a_word_match_does_not_waive_replacement_approval(reg, client, tied, same_words):
    old_title = (
        "Log the oven-temperature reading at closing."
        if same_words
        else "Only the morning shift bakes bread."
    )
    anchors = [{"path": "ovens/schedule.py"}] if tied else []
    old = put(reg, old_title, ALEX, anchors=anchors)
    title = "The overnight oven-temperature reading belongs in the kitchen log."
    person = Actor("human", SAM)
    access = access_rules.context_for_actor(person)
    fields = {"title": title, "body": title, "repo": REPO, "session": "older", "branch": "b"}
    asyncio.run(reg.put_object(fields, person, access=access))
    new = put(reg, title, SAM, anchors=anchors)
    assert supersede(client, new, old)["challenge"] == "compare"
    assert status(reg, old) == "recorded"
    assert not reg.relationships(new, direction="out", type="supersedes")


@pytest.mark.parametrize("index", ["ready", "stale", "plain"])
def test_indexed_word_matches_do_not_waive_replacement_approval(reg, client, monkeypatch, index):
    monkeypatch.setattr(area_authors, "MAX_CANDIDATES", 2)
    old = put(reg, "Log the oven-temperature reading at closing.", ALEX, anchors=[])
    title = "Write the kitchen reading in the overnight logbook."
    _typed_decision(reg, ALEX, "Write the kitchen overnight logbook.")
    statement = {
        "ready": "Save the reading.",
        "stale": "Save the kitchen note.",
        "plain": "Save the logbook.",
    }[index]
    own = _typed_decision(reg, SAM, statement)
    if index == "stale":
        current = "Save the reading."
        reg.db.execute(
            "UPDATE registry_decisions SET title = ?, body = ?, updated_at = updated_at + 1 "
            "WHERE id = ?",
            (current, current, own),
        )
    if index == "plain":
        reg.db.execute(
            "UPDATE registry_decisions SET plain_title = ? WHERE id = ?",
            ("Record the reading", own),
        )
        search_words.reindex(reg.db, [own])
    new = put(reg, title, SAM, anchors=[])
    assert supersede(client, new, old)["challenge"] == "compare"
    assert status(reg, old) == "recorded"


def _typed_decision(reg, person, title):
    actor = Actor("human", person)
    fields = {"title": title, "body": title, "repo": REPO, "session": "older", "branch": "b"}
    return asyncio.run(reg.put_object(fields, actor, access=access_rules.context_for_actor(actor)))[
        "object"
    ]["id"]


@pytest.mark.parametrize("typed", ["Record the sorrel reading.", "Record the cobalt reading."])
def test_hidden_words_do_not_count_for_replacement_authorship(reg, client, typed):
    old = _typed_decision(reg, ALEX, typed)
    _typed_decision(reg, SAM, "Sorrel has been recorded in the logbook.")
    new = put(reg, "Update the evening logbook.", SAM, anchors=[])
    assert supersede(client, new, old)["challenge"] == "compare"
    assert status(reg, old) == "recorded"


@pytest.mark.parametrize("why", ["slow", "broken"])
def test_a_check_that_cannot_run_does_not_hold_a_replacement(
    reg, client, rules, new, monkeypatch, why
):
    find = area_authors.find
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 0.3)
    slow = lambda *a: (time.sleep(1), find(*a))[1]  # noqa: E731
    monkeypatch.setattr(area_authors, "find", slow if why == "slow" else lambda *_: 1 / 0)
    reply = supersede(client, new, rules["outage"])
    assert reply["applied"] is True and status(reg, rules["outage"]) == "superseded"
    assert held(reg) == 0


@pytest.mark.parametrize("choice", ["supersede", "keep"])
def test_a_replacement_is_asked_about_though_the_agent_could_not_compare(
    reg, client, rules, new, choice
):
    reply = supersede(client, new, rules["outage"])
    failed = [{"work_id": i["work_id"], "error": "timeout"} for i in reply["pending_work"]]
    args = {"job_id": reply["id"], "answers": failed}
    asked = call(client, SAM, "complete_text_decision_check", args)
    assert asked["challenge"] == "ask_person"
    [change] = asked["changes"]
    assert (change["decision_id"], change["relation"]) == (rules["outage"], "reverses")
    assert status(reg, rules["outage"]) == "recorded"
    done = resolve(client, asked, choice)
    made = choice == "supersede"
    assert done["saved"] is made
    assert status(reg, rules["outage"]) == ("superseded" if made else "recorded")
    assert len(notices(client, ALEX)) == made


def scoped(client, new_id: str, old_id: str, person: str = SAM) -> dict:
    """The same call with a token for one repository, which may not answer a comparison."""
    token = dw._token(person, sub=f"session-of-{person}", repos=[REPO])
    result = dw._tool(client, token, "supersede_decision", {"new_id": new_id, "old_id": old_id})
    return json.loads(result["content"][0]["text"])


def test_a_scoped_tokens_replacement_is_asked_about_without_a_comparison(
    reg, client, rules, new, monkeypatch
):
    before = tables(reg)
    supersede(client, new, rules["outage"])  # one that waits for a comparison gives way
    prepared = []
    batches = challenges.text_checks._batches
    monkeypatch.setattr(
        challenges.text_checks, "_batches", lambda *a: (prepared.append(a), batches(*a))[1]
    )
    asked = scoped(client, new, rules["outage"])
    assert prepared == []
    assert asked["saved"] is False and asked["challenge"] == "ask_person"
    [change] = asked["changes"]
    assert (change["decision_id"], change["relation"]) == (rules["outage"], "reverses")
    assert scoped(client, new, rules["outage"])["id"] == asked["id"] and held(reg) == 1
    assert tables(reg) == before
    assert resolve(client, asked, "supersede")["applied"] is True
    assert status(reg, rules["outage"]) == "superseded"
    [notice] = notices(client, ALEX)
    assert notice["old_id"] == rules["outage"]
    own = put(reg, "Log the oven checks.", ALEX)
    assert scoped(client, own, rules["stalled"], ALEX)["applied"] is True


def test_overlapping_calls_leave_a_scoped_token_a_question_it_can_answer(
    reg, client, rules, new, monkeypatch
):
    """The unrestricted call stores its comparison after the scoped call looked for one."""
    find, first = area_authors.find, []
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 30)

    def overlapped(*args):
        if not first:
            first.append(None)
            first[0] = supersede(client, new, rules["outage"])
        return find(*args)

    monkeypatch.setattr(area_authors, "find", overlapped)
    asked = scoped(client, new, rules["outage"])
    assert first[0]["challenge"] == "compare" and asked["challenge"] == "ask_person"
    assert [c["decision_id"] for c in asked["changes"]] == [rules["outage"]]
    assert held(reg) == 1 and status(reg, rules["outage"]) == "recorded"
    # And a question that is there already is the one that both get.
    assert supersede(client, new, rules["outage"])["id"] == asked["id"]
    assert resolve(client, asked, "supersede")["applied"] is True


@pytest.mark.parametrize("edited", [False, True])
def test_a_comparison_that_ends_during_a_scoped_call_does_not_widen_its_question(
    reg, client, rules, new, monkeypatch, edited
):
    """``edited``: it was outdated at the lookup, until the edited decision was retired."""
    waiting = supersede(client, new, rules["outage"])
    if edited:
        change = "UPDATE registry_decisions SET body = 'Changed.' WHERE id = ?"
        reg.db.execute(change, (rules["stalled"],))
    find, asked = area_authors.find, []
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 30)

    def answered_meanwhile(*args):
        if not asked:
            if edited:
                retire(reg, rules["stalled"])
            found = {rules["record"]: verdict("narrows", CLAUSES["record"])}
            asked.append(judge(client, waiting, found))
        return find(*args)

    monkeypatch.setattr(area_authors, "find", answered_meanwhile)
    reply = scoped(client, new, rules["outage"])
    assert asked[0]["challenge"] == reply["challenge"] == "ask_person"
    assert waiting["id"] != reply["id"]
    assert {c["decision_id"] for c in asked[0]["changes"]} == {rules["outage"], rules["record"]}
    assert [c["decision_id"] for c in reply["changes"]] == [rules["outage"]]
    assert held(reg) == 1
    assert resolve(client, reply, "supersede")["applied"] is True
    assert status(reg, rules["record"]) == "recorded"
    assert not reg.relationships(new, direction="out", type="conflicts_with")


@pytest.mark.parametrize("changed", ["personal", "edited"])
@pytest.mark.parametrize(
    ("compares", "earlier"),
    [(False, "current"), (False, "stale"), (False, "none"), (True, "stale"), (True, "none")],
)
def test_a_replacement_whose_decision_changed_during_its_lookup_is_sent_again(
    reg, client, rules, new, monkeypatch, changed, earlier, compares
):
    """Whether or not a comparison waits, and whether or not that one is still current."""
    waiting = None if earlier == "none" else supersede(client, new, rules["outage"])
    edit = "UPDATE registry_decisions SET title = ? WHERE id = ?"
    if earlier == "stale":
        reg.db.execute(edit, ("Record each batch twice.", rules["record"]))
    find, done = area_authors.find, []
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 30)

    def changed_meanwhile(*args):
        area = find(*args)
        if not done:
            done.append(None)
            if changed == "edited":
                reg.db.execute(edit, ("Stop every oven in an outage.", rules["outage"]))
            else:
                now_personal = "UPDATE registry_decisions SET scope = 'personal' WHERE id = ?"
                reg.db.execute(now_personal, (rules["outage"],))
        return area

    monkeypatch.setattr(area_authors, "find", changed_meanwhile)
    before = tables(reg)["registry_relationships"]
    only = {} if compares else {"repos": [REPO]}
    token = dw._token(SAM, sub=f"session-of-{SAM}", **only)
    args = {"new_id": new, "old_id": rules["outage"]}
    reply = dw._tool(client, token, "supersede_decision", args)
    assert done and reply["isError"] and "changed meanwhile" in json.dumps(reply)
    assert rules["outage"] not in json.dumps(reply) and ALEX not in json.dumps(reply)
    assert tables(reg)["registry_relationships"] == before
    assert status(reg, rules["outage"]) == "recorded"
    left = reg.db.execute("SELECT id FROM registry_challenges")
    assert [row[0] for row in left] == ([waiting["id"]] if waiting else [])


def test_a_scoped_tokens_question_needs_no_text_to_compare(reg, client, rules, new, monkeypatch):
    monkeypatch.setattr(challenges, "_readable_statement", lambda *_: 1 / 0)
    asked = scoped(client, new, rules["outage"])
    assert asked["challenge"] == "ask_person" and status(reg, rules["outage"]) == "recorded"


def test_the_replaced_decisions_files_name_its_owner(reg, client):
    """The new decision names another file, which nobody owns."""
    nobody = Actor("agent", "old-session", "model-x")
    fields = {"title": RULES["outage"], "repo": REPO, "session": "s", "branch": "b"}
    fields["anchors"] = [{"path": "ovens/bake.py"}]
    old = asyncio.run(reg.put_object(fields, nobody))["object"]["id"]
    owners = [{"path": "ovens/", "person": KIM}]
    area_authors.set_owners(reg, rp.operator(), "page", REPO, owners, "importer")
    other = put(reg, "Label every tray.", SAM, anchors=[{"path": "trays/label.py"}])
    assert supersede(client, other, old)["challenge"] == "compare"
    assert status(reg, old) == "recorded"


def test_a_new_decision_without_files_takes_those_of_its_whole_area(reg, client):
    """Kim owns the file of another decision on the same concept, so Kim is an area author."""
    concept = {"concepts": ["oven checks"]}
    old = put(reg, RULES["outage"], ALEX, anchors=[{"path": "ovens/bake.py"}], **concept)
    put(reg, "Label every tray.", ALEX, anchors=[{"path": "trays/label.py"}], **concept)
    owners = [{"path": "trays/", "person": KIM}]
    area_authors.set_owners(reg, rp.operator(), "page", REPO, owners, "importer")
    sams = put(reg, CHANGE, SAM, anchors=[], **concept)
    kims = put(reg, CHANGE + " Kim agrees.", KIM, anchors=[], **concept)
    assert supersede(client, sams, old)["challenge"] == "compare"
    assert supersede(client, kims, old, KIM)["applied"] is True


def hide(monkeypatch, object_id: str) -> None:
    """Take the reader's access to this one decision away."""
    seen = access_rules.visible
    monkeypatch.setattr(
        access_rules, "visible", lambda obj, ctx: obj["id"] != object_id and seen(obj, ctx)
    )


def test_a_replacement_ends_when_its_new_decision_may_not_be_read(
    reg, client, rules, new, monkeypatch
):
    before = tables(reg)
    waiting = supersede(client, new, rules["outage"])
    with monkeypatch.context() as patch:
        hide(patch, new)
        args = {"job_id": waiting["id"]}
        refused = call(client, SAM, "complete_text_decision_check", args, ok=False)
        assert "changed" in refused and CHANGE not in refused
    asked = judge(client, supersede(client, new, rules["outage"]), {})
    hide(monkeypatch, new)
    assert "changed" in resolve(client, asked, "supersede", ok=False)
    assert tables(reg) == before


@pytest.mark.parametrize("what", ["old ended", "new edited", "old personal"])
def test_a_replacement_whose_decisions_changed_is_not_made(reg, client, rules, new, what):
    asked = judge(client, supersede(client, new, rules["outage"]), {})
    if what == "old ended":
        retire(reg, rules["outage"])
    elif what == "new edited":
        reg.db.execute("UPDATE registry_decisions SET body = 'Changed.' WHERE id = ?", (new,))
    else:
        reg.db.execute(
            "UPDATE registry_decisions SET scope = 'personal' WHERE id = ?", (rules["outage"],)
        )
    ended = status(reg, rules["outage"])
    refused = resolve(client, asked, "supersede", ok=False)
    assert "changed" in refused or "access" in refused
    assert status(reg, rules["outage"]) == ended
    assert not reg.relationships(new, direction="out", type="supersedes")


def test_a_refused_replacement_is_refused_in_its_own_words(reg, client, rules, new):
    hidden = put(reg, SECRET, scope="personal")
    unknown = supersede(client, new, "dec_000000000000", ok=False)
    assert supersede(client, new, hidden, ok=False).replace(hidden, "") == unknown.replace(
        "dec_000000000000", ""
    )
    retire(reg, rules["outage"])
    assert "already retired" in supersede(client, new, rules["outage"], ok=False)
    assert held(reg) == 0


def test_a_personal_decision_leaves_no_trace_in_a_replacement(reg, client, rules, new):
    def shown() -> str:
        reply = supersede(client, new, rules["outage"])
        reg.db.execute("DELETE FROM registry_challenges")
        return json.dumps({k: v for k, v in reply.items() if k != "id"})

    before = shown()
    secret = put(reg, SECRET, scope="personal")
    own = put(reg, CHANGE + " Sam's own note.", SAM, scope="personal")
    after = shown()
    assert after == before and not any(s in after for s in (secret, own, "teal"))
    # Replacing one's own Personal decision concerns nobody else.
    assert supersede(client, new, own)["applied"] is True


def test_two_equal_calls_keep_another_persons_agent_out(reg, client, rules, new):
    reply = supersede(client, new, rules["outage"])
    args = {"job_id": reply["id"]}
    assert "no such" in call(client, KIM, "complete_text_decision_check", args, ok=False)
    asked = judge(client, reply, {})
    assert "no such" in resolve(client, asked, "supersede", KIM, ok=False)
    assert status(reg, rules["outage"]) == "recorded"


# ── a switch to shared on the page ───────────────────────────────────────


def start(client, person: str = SAM) -> dict:
    return call(client, person, "register_agent_session", {})


def inbox(client, session: dict, person: str = SAM) -> list[str]:
    args = {"session_id": session["session_id"], "lease": session["lease"]}
    items = call(client, person, "receive_agent_messages", args)["items"]
    return [item["body"] for item in items]


@pytest.fixture
def accounts(tmp_path, monkeypatch) -> AppDatabase:
    """The dashboard's accounts. Sam's has the id that the test client signs in with."""
    db = AppDatabase(f"sqlite:///{tmp_path}/accounts.db", "synthetic-password")
    for user in db.list_users():
        db.delete_user(user.id)
    db._sqlite_conn.executemany(
        "INSERT INTO users (id, username, password_hash, is_admin) VALUES (?, ?, 'x', ?)",
        [(1, SAM, 0), (2, ALEX, 0), (3, KIM, 1)],
    )
    db._sqlite_conn.commit()
    monkeypatch.setattr(dashboard, "_app_db", db)
    return db


@pytest.fixture
def mine(reg, client, rules, accounts) -> str:
    return put(reg, CHANGE, SAM, scope="personal")


def page(client, object_id: str, what: str = "scope", person: str = SAM, code=200, **body):
    users = dashboard._app_db.list_users()
    user_id = next((user.id for user in users if user.username == person), 1)
    url = f"/api/registry/objects/{object_id}/{what}"
    headers = {"x-test-user": person, "x-test-user-id": str(user_id)}
    sent = (
        client.post(url, json=body, headers=headers) if body else client.get(url, headers=headers)
    )
    assert sent.status_code == code, sent.text
    return sent.json()


def question(client, object_id: str, person: str = SAM):
    return page(client, object_id, "scope-question", person)["held"]


def compared(client, object_id: str, found: dict, scope: str = "repo") -> dict:
    """The switch, and the comparison by the agent that was sent it."""
    session = start(client)
    shown = page(client, object_id, scope=scope)["held"]
    [message] = inbox(client, session)
    assert shown["id"] in message and object_id not in message and CHANGE not in message
    reply = call(client, SAM, "complete_text_decision_check", {"job_id": shown["id"]})
    return judge(client, reply, found)


def narrowed(rules) -> dict:
    return {rules["outage"]: verdict("narrows", CLAUSES["outage"])}


def test_an_outsiders_switch_waits_for_their_agent_then_for_them(reg, client, rules, mine):
    before = tables(reg)
    asked = compared(client, mine, narrowed(rules))
    assert asked["challenge"] == "ask_person" and "not shared" in asked["message"]
    shown = question(client, mine)
    assert shown["challenge"] == "ask_person" and shown["scope"] == "repo"
    assert [(c["decision_id"], c["author"]) for c in shown["changes"]] == [(rules["outage"], ALEX)]
    assert tables(reg) == before and reg.get(mine)["scope"] == "personal"


@pytest.mark.parametrize("where", ["page", "agent"])
def test_a_confirmed_switch_shares_it_and_tells_the_earlier_author(reg, client, rules, mine, where):
    asked = compared(client, mine, narrowed(rules), "org")
    assert notices(client, ALEX) == []
    if where == "page":
        body = {"id": asked["id"], "choice": "supersede"}
        done = page(client, mine, "scope-question", **body)
        assert done == {"saved": True, "challenge": "confirmed"}  # none of its words
    else:
        done = resolve(client, asked, "supersede")
        assert done["object"]["id"] == mine
    assert done["saved"] is True
    assert reg.get(mine)["scope"] == "org" and held(reg) == 0
    [link] = reg.relationships(mine, direction="out", type="conflicts_with")
    assert (link["target_id"], link["status"]) == (rules["outage"], "kept_both")
    assert status(reg, rules["outage"]) == "recorded"
    [notice] = notices(client, ALEX)
    assert (notice["new_id"], notice["old_id"], notice["by"]) == (mine, rules["outage"], SAM)
    assert question(client, mine) is None


def test_a_confirmed_switch_replaces_only_what_it_reverses(reg, client, rules, mine):
    found = {rules["outage"]: verdict("reverses", CLAUSES["outage"])}
    asked = compared(client, mine, found)
    page(client, mine, "scope-question", id=asked["id"], choice="supersede")
    assert status(reg, rules["outage"]) == "superseded"
    assert status(reg, rules["stalled"]) == "recorded"


def test_a_kept_or_unanswered_switch_stays_personal(reg, client, rules, mine, monkeypatch):
    before = tables(reg)
    asked = compared(client, mine, narrowed(rules))
    done = page(client, mine, "scope-question", id=asked["id"], choice="keep")
    assert done["saved"] is False and "not shared" in done["message"]
    assert question(client, mine) is None and tables(reg) == before
    compared(client, mine, narrowed(rules))
    expire(reg, monkeypatch, challenges.ANSWER_SECONDS)
    assert held(reg) == 0 and question(client, mine) is None and tables(reg) == before


def test_a_switch_that_changes_nothing_is_made_by_the_last_comparison(reg, client, rules, mine):
    done = compared(client, mine, {})
    assert done["saved"] is True and done["object"]["scope"] == "repo"
    assert held(reg) == 0 and question(client, mine) is None


def test_a_switch_is_not_held_when_no_agent_can_compare_it(reg, client, rules, mine):
    start(client, ALEX)  # another person's agent is never handed it
    assert page(client, mine, scope="repo")["scope"] == "repo"
    assert held(reg) == 0 and not reg.db.execute("SELECT 1 FROM registry_agent_messages")


def test_a_switch_whose_agent_never_answers_is_made(reg, client, rules, mine, monkeypatch):
    start(client)
    page(client, mine, scope="org")
    challenges.end_expired(reg)
    assert reg.get(mine)["scope"] == "personal" and held(reg) == 1
    now = time.time() + challenges.PAGE_COMPARE_SECONDS + 1
    monkeypatch.setattr(challenges, "_now", lambda: now)
    assert question(client, mine)["challenge"] == "compare"  # until the job has run
    challenges.end_expired(reg)
    assert reg.get(mine)["scope"] == "org" and held(reg) == 0
    assert question(client, mine) is None


def test_partial_answers_do_not_extend_the_page_comparison(reg, client, rules, mine, monkeypatch):
    now = time.time()
    monkeypatch.setattr(challenges, "_now", lambda: now)
    monkeypatch.setattr(
        challenges.text_checks,
        "_batches",
        lambda statements, _: [{i: t} for i, t in statements.items()],
    )
    start(client)
    shown = page(client, mine, scope="org")["held"]
    args = {"job_id": shown["id"]}
    reply = call(client, SAM, "complete_text_decision_check", args)
    work = reply["pending_work"]
    assert reply["pending_work_remaining"] > 0
    now += challenges.PAGE_COMPARE_SECONDS - 10
    partial = {**args, "answers": [{"work_id": work[0]["work_id"], "text": "{}"}]}
    assert call(client, SAM, "complete_text_decision_check", partial)["challenge"] == "compare"
    now += 11
    challenges.end_expired(reg)
    assert reg.get(mine)["scope"] == "org" and held(reg) == 0


def test_a_switch_is_not_made_for_an_account_that_was_removed(
    reg, client, rules, mine, accounts, monkeypatch
):
    start(client)
    page(client, mine, scope="org")
    accounts.delete_user(1)
    expire(reg, monkeypatch, challenges.PAGE_COMPARE_SECONDS)
    assert reg.get(mine)["scope"] == "personal" and held(reg) == 0


def test_a_removed_accounts_question_is_not_confirmed_by_its_agent(
    reg, client, rules, mine, accounts
):
    asked = compared(client, mine, narrowed(rules))
    accounts.delete_user(1)
    before = tables(reg)
    resolve(client, asked, "supersede", ok=False)
    assert tables(reg) == before and reg.get(mine)["scope"] == "personal"


def test_a_failed_look_at_the_accounts_leaves_the_switch_for_the_next_pass(
    reg, client, rules, mine, accounts, monkeypatch
):
    start(client)
    page(client, mine, scope="org")
    with monkeypatch.context() as patch:
        patch.setattr(accounts, "user_for_scope", lambda _: 1 / 0)
        expire(reg, patch, challenges.PAGE_COMPARE_SECONDS)
        assert reg.get(mine)["scope"] == "personal" and held(reg) == 1
    expire(reg, monkeypatch, challenges.PAGE_COMPARE_SECONDS)
    assert reg.get(mine)["scope"] == "org" and held(reg) == 0


def test_a_switch_is_handed_to_no_account_that_differs_only_by_case(
    reg, client, rules, mine, accounts
):
    other = SAM.capitalize()
    accounts.create_user(other, "synthetic-password")
    own, others = start(client), start(client, other)  # the other one is newer
    shown = page(client, mine, scope="repo")["held"]
    assert inbox(client, others, other) == []
    [message] = inbox(client, own)
    assert shown["id"] in message


def test_case_distinct_accounts_cannot_read_or_answer_the_same_switch(
    reg, client, mine, accounts, rules
):
    other = SAM.capitalize()
    accounts.create_user(other, "synthetic-password")
    start(client)
    shown = page(client, mine, scope="org")["held"]
    assert question(client, mine, other) is None
    args = {"job_id": shown["id"]}
    assert "no such" in call(client, other, "complete_text_decision_check", args, ok=False)
    reply = call(client, SAM, "complete_text_decision_check", args)
    asked = judge(client, reply, narrowed(rules))
    page(client, mine, "scope-question", other, 404, id=asked["id"], choice="keep")
    assert "no such" in resolve(client, asked, "keep", other, ok=False)
    assert question(client, mine)["id"] == asked["id"]


def test_no_session_fallback_rejects_a_removed_account(reg, client, mine, accounts, monkeypatch):
    screen = challenges.screen_share

    async def remove_account(*args):
        result = await screen(*args)
        assert result is None
        accounts.delete_user(1)
        return result

    monkeypatch.setattr(challenges, "screen_share", remove_account)
    page(client, mine, code=403, scope="org")
    assert reg.get(mine)["scope"] == "personal" and held(reg) == 0


def test_no_session_fallback_serializes_account_removal(reg, client, mine, accounts, monkeypatch):
    set_scope = reg.set_scope
    removing, removed = threading.Event(), threading.Event()
    scope_at_removal = []

    def remove():
        removing.set()
        accounts.delete_user(1)
        scope_at_removal.append(reg.get(mine)["scope"])
        removed.set()

    worker = threading.Thread(target=remove, daemon=True)

    def apply(*args):
        worker.start()
        assert removing.wait(5)
        assert not removed.wait(0.2)
        return set_scope(*args)

    monkeypatch.setattr(reg, "set_scope", apply)
    assert page(client, mine, scope="org")["scope"] == "org"
    worker.join(5)
    assert removed.is_set() and scope_at_removal == ["org"]


def test_a_recreated_account_can_start_its_own_switch(reg, client, rules, mine, accounts):
    earlier = compared(client, mine, narrowed(rules))
    accounts.delete_user(1)
    successor = accounts.create_user(SAM, "synthetic-password")
    assert successor.id != 1
    assert question(client, mine) is None
    start(client)
    current = page(client, mine, scope="org")["held"]
    assert current["id"] != earlier["id"] and held(reg) == 1
    assert question(client, mine)["id"] == current["id"]


def test_a_workstation_of_a_canonical_owner_in_another_case_gets_no_message(
    reg, client, rules, mine
):
    """Its owner is used as signed, though only Sam's account differs from it by case."""
    session = start(client, SAM.capitalize())
    principal = json.dumps(
        [agent_network._WORKSTATION_PRINCIPAL, "machine", SAM.capitalize()], separators=(",", ":")
    )
    changed = "UPDATE registry_agent_sessions SET principal = ? WHERE id = ?"
    assert reg.db.execute_rowcount(changed, (principal, session["session_id"])) == 1
    assert page(client, mine, scope="repo")["scope"] == "repo"  # no session can compare it
    assert not reg.db.execute("SELECT 1 FROM registry_agent_messages")


def test_the_account_of_a_held_switch_is_read_by_its_id(
    reg, client, rules, mine, accounts, monkeypatch
):
    start(client)
    page(client, mine, scope="org")
    monkeypatch.setattr(accounts, "list_users", lambda: 1 / 0)
    expire(reg, monkeypatch, challenges.PAGE_COMPARE_SECONDS)
    assert reg.get(mine)["scope"] == "org"
    assert accounts.get_user(1).username == SAM and accounts.get_user(99) is None


def test_a_session_signed_in_another_case_is_still_the_accounts_own(reg, client, rules, mine):
    session = start(client, SAM.capitalize())
    shown = page(client, mine, scope="repo")["held"]
    [message] = inbox(client, session, SAM.capitalize())
    assert shown["id"] in message


def test_keep_still_counts_until_a_late_switch_is_made(reg, client, rules, mine, monkeypatch):
    start(client)
    shown = page(client, mine, scope="org")["held"]
    now = time.time() + challenges.PAGE_COMPARE_SECONDS + 1
    monkeypatch.setattr(challenges, "_now", lambda: now)
    page(client, mine, "scope-question", id=shown["id"], choice="keep")
    challenges.end_expired(reg)
    assert reg.get(mine)["scope"] == "personal" and held(reg) == 0


def test_an_agent_confirms_only_a_switch_whose_changes_it_may_read(
    reg, client, rules, mine, monkeypatch
):
    asked = compared(client, mine, narrowed(rules))
    reads = challenges.context_for_actor
    live = challenges._live
    token = []

    def for_actor(actor, **kwargs):
        token.append(reads(actor, **kwargs))
        return token[-1]

    def less(reg, ids, access):
        rows = live(reg, ids, access)
        return {} if any(access is ctx for ctx in token) else rows

    with monkeypatch.context() as patch:
        patch.setattr(challenges, "context_for_actor", for_actor)
        patch.setattr(challenges, "_live", less)
        assert "access" in resolve(client, asked, "supersede", ok=False)
        assert reg.get(mine)["scope"] == "personal" and held(reg) == 1
        body = {"id": asked["id"], "choice": "supersede"}
        assert page(client, mine, "scope-question", **body)["saved"] is True


def test_a_switch_is_compared_as_its_owner_reads_and_not_as_an_admin(
    reg, client, rules, mine, monkeypatch
):
    start(client)
    find, seen = area_authors.find, []
    monkeypatch.setattr(area_authors, "find", lambda *a: (seen.append(a[4]), find(*a))[1])
    page(client, mine, scope="repo")
    row = challenges._row(reg, "person = ?", SAM)
    assert [ctx.all_personal for ctx in seen] == [False]
    assert seen[0].people == challenges._reads(row, Actor("human", SAM)).people


def test_a_late_answer_keeps_a_switch_from_being_made_unasked(
    reg, client, rules, mine, monkeypatch
):
    """The agent's answer is stored between the job's look and its write."""
    start(client)
    shown = page(client, mine, scope="org")["held"]
    now = time.time() + challenges.PAGE_COMPARE_SECONDS + 1
    monkeypatch.setattr(challenges, "_now", lambda: now)
    carry = challenges._carry_out

    def answered_first(*args, **kwargs):
        until = (now + 60, shown["id"])
        reg.db.execute("UPDATE registry_challenges SET deadline_at = ? WHERE id = ?", until)
        return carry(*args, **kwargs)

    monkeypatch.setattr(challenges, "_carry_out", answered_first)
    challenges.end_expired(reg)
    assert held(reg) == 1 and reg.get(mine)["scope"] == "personal"


def test_an_area_author_shares_at_once(reg, client, rules, accounts):
    start(client, ALEX)
    own = put(reg, CHANGE, ALEX, scope="personal")
    assert page(client, own, person=ALEX, scope="repo")["scope"] == "repo"
    assert held(reg) == 0


def test_an_admin_who_corrects_anothers_scope_is_not_asked(reg, client, rules, mine):
    start(client, KIM)
    assert page(client, mine, person=KIM, scope="repo")["scope"] == "repo"
    assert held(reg) == 0


def test_other_scope_changes_are_not_asked_about(reg, client, rules, new, mine):
    start(client)
    assert page(client, new, scope="org")["scope"] == "org"  # it was shared already
    assert page(client, new, scope="personal")["scope"] == "personal"
    assert held(reg) == 0


def test_another_target_scope_takes_the_first_ones_place(reg, client, rules, mine):
    start(client)
    first = page(client, mine, scope="repo")["held"]
    assert page(client, mine, scope="repo")["held"] == first
    second = page(client, mine, scope="org")["held"]
    assert second["id"] != first["id"] and held(reg) == 1
    assert question(client, mine)["scope"] == "org"


def test_overlapping_switches_to_two_scopes_leave_the_question_they_show(
    reg, client, rules, mine, monkeypatch
):
    start(client)
    find, first = area_authors.find, []
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 30)

    def overlapped(*args):
        if not first:
            first.append(None)
            first[0] = page(client, mine, scope="repo")["held"]
        return find(*args)

    monkeypatch.setattr(area_authors, "find", overlapped)
    shown = page(client, mine, scope="org")["held"]
    assert first[0]["scope"] == "repo" and first[0]["id"] != shown["id"]
    now = question(client, mine)
    assert (now["id"], now["scope"]) == (shown["id"], shown["scope"]) == (shown["id"], "org")
    assert held(reg) == 1


def test_a_slow_first_look_at_the_decision_does_not_hold_the_switch(
    reg, client, rules, mine, monkeypatch
):
    start(client)
    look, go_on = challenges._own_personal, threading.Event()
    monkeypatch.setattr(challenges, "LOOKUP_SECONDS", 0.3)
    monkeypatch.setattr(challenges, "_own_personal", lambda *a: (go_on.wait(20), look(*a))[1])
    try:
        started = time.monotonic()
        assert page(client, mine, scope="repo")["scope"] == "repo"
        assert time.monotonic() - started < 15
    finally:
        go_on.set()


def test_a_switch_and_its_answer_must_be_sent_as_json(reg, client, rules, mine):
    asked = compared(client, mine, narrowed(rules))
    before = tables(reg)
    for what, body in (
        ("scope", {"scope": "repo"}),
        ("scope-question", {"id": asked["id"], "choice": "supersede"}),
    ):
        url = f"/api/registry/objects/{mine}/{what}"
        sent = client.post(url, content=json.dumps(body), headers={"x-test-user": SAM})
        assert sent.status_code == 415, sent.text
    assert tables(reg) == before and question(client, mine)["id"] == asked["id"]


def test_an_agent_that_may_not_read_the_decision_does_not_compare_it(
    reg, client, rules, mine, monkeypatch
):
    start(client)
    shown = page(client, mine, scope="repo")["held"]
    hide(monkeypatch, mine)
    args = {"job_id": shown["id"]}
    refused = call(client, SAM, "complete_text_decision_check", args, ok=False)
    assert "no such" in refused and CHANGE not in refused
    assert held(reg) == 1  # it waits for another agent


def test_a_switch_is_nobody_elses_to_see_or_answer(reg, client, rules, mine):
    asked = compared(client, mine, narrowed(rules))
    assert question(client, mine, KIM) is None  # an admin on the page, as every test user
    body = {"id": asked["id"], "choice": "supersede"}
    page(client, mine, "scope-question", KIM, 404, **body)
    page(client, rules["outage"], "scope-question", SAM, 404, **body)
    args = {"job_id": asked["id"]}
    assert "no such" in call(client, KIM, "complete_text_decision_check", args, ok=False)
    assert "no such" in resolve(client, asked, "supersede", KIM, ok=False)
    assert reg.get(mine)["scope"] == "personal"


def test_a_switch_shows_no_trace_of_another_personal_decision(reg, client, rules, mine):
    session = start(client)

    def shown() -> str:
        waiting = page(client, mine, scope="repo")["held"]
        [message] = inbox(client, session)
        args = {"job_id": waiting["id"]}
        reply = call(client, SAM, "complete_text_decision_check", args)
        reg.db.execute("DELETE FROM registry_challenges")
        reg.db.execute("DELETE FROM registry_agent_messages")
        return json.dumps([waiting, message, reply]).replace(waiting["id"], "")

    before = shown()
    secret = put(reg, SECRET, scope="personal")
    own = put(reg, CHANGE + " Sam's own note.", SAM, scope="personal")
    after = shown()
    assert after == before and not any(s in after for s in (secret, own, mine, "teal"))
    # And until it is shared, nobody else finds a trace of the switch itself.
    page(client, mine, scope="repo")
    listed = call(client, KIM, "search_decisions", {"query": "oven", "detail": "full"})
    assert mine not in json.dumps(listed) and notices(client, ALEX) == []


def test_confirmation_uses_current_rows_even_with_a_snapshot(reg, client, rules, mine, monkeypatch):
    if not reg.db.mysql:
        pytest.skip("exercises MySQL REPEATABLE READ")
    asked = compared(client, mine, narrowed(rules))
    with reg.db._conn.raw.cursor() as cursor:
        cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    ends = reg._replacement_ends
    edits = []
    other = reg.db.sibling()
    try:

        def edit_after_snapshot(object_id):
            found = ends(object_id)
            if not edits:
                other.execute(
                    "UPDATE registry_decisions SET title = 'Bake every batch twice' WHERE id = ?",
                    (rules["outage"],),
                )
                edits.append(True)
            return found

        monkeypatch.setattr(reg, "_replacement_ends", edit_after_snapshot)
        refused = resolve(client, asked, "supersede", ok=False)
        assert edits and "changed meanwhile" in refused
        assert reg.get(mine)["scope"] == "personal"
        assert status(reg, rules["outage"]) == "recorded"
    finally:
        other.close()


def test_a_decision_edited_meanwhile_is_not_shared(reg, client, rules, mine):
    asked = compared(client, mine, narrowed(rules))
    reg.db.execute("UPDATE registry_decisions SET body = 'Changed.' WHERE id = ?", (mine,))
    assert question(client, mine) is None
    body = {"id": asked["id"], "choice": "supersede"}
    refused = page(client, mine, "scope-question", SAM, 400, **body)
    assert "changed" in refused["detail"] and reg.get(mine)["scope"] == "personal"


def test_an_edited_area_ends_a_switch_that_is_being_compared(reg, client, rules, mine):
    start(client)
    shown = page(client, mine, scope="repo")["held"]
    reg.db.execute(
        "UPDATE registry_decisions SET body = 'Changed.' WHERE id = ?", (rules["record"],)
    )
    args = {"job_id": shown["id"]}
    assert "changed" in call(client, SAM, "complete_text_decision_check", args, ok=False)
    assert question(client, mine) is None and reg.get(mine)["scope"] == "personal"
    assert page(client, mine, scope="repo")["held"]["id"] != shown["id"]


def test_a_failed_message_does_not_hold_the_switch(reg, client, rules, mine, monkeypatch):
    from mira.registry.agent_network import AgentNetwork

    start(client)
    monkeypatch.setattr(AgentNetwork, "send", lambda *_: 1 / 0)
    assert page(client, mine, scope="repo")["scope"] == "repo"
    assert held(reg) == 0
