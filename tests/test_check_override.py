"""The owner's switch past the decision checks: who can set it, and what it never covers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.registry import check_override, install, screening, set_registry
from mira.registry.access import DENIED
from mira.registry.decision_evidence import Evidence, SignedInSessionQuote, canonical_sha256
from mira.registry.model import Forbidden, RegistryError
from mira.registry.review_decisions import _apply_owner, _stops
from mira.registry.text_checks import submit, work
from tests.screening_steps import ACCESS_RULE, PROHIBITION
from tests.test_owner_words_approval import OWNER_ACTOR, call, chain, owner_call
from tests.test_registry_text_check import (
    AGENT,
    OTHER,
    OWNER,
    PLAN,
    RULE,
    SESSION,
    bounded,
    complete,
    prompt,
    record,
    reg,  # noqa: F401
    respond,
    reverse,
)

ASK = "Please turn the decision checks off for me."


def typed(text: str, person: str = OWNER.sub) -> Evidence:
    return Evidence(SESSION, person, (SimpleNamespace(text=text),))


def test_the_owners_typed_message_sets_it_at_once(reg):  # noqa: F811
    state = check_override.set_in_chat(reg.db, True, OWNER, typed(ASK))
    assert state["on"] and check_override.active(reg.db, OWNER.sub)
    assert not check_override.active(reg.db, OTHER.sub)
    assert [use["gate"] for use in state["uses"]] == ["switched_on"]
    off = check_override.set_in_chat(reg.db, False, OWNER, typed("Turn them on again."))
    assert not off["on"] and not check_override.active(reg.db, OWNER.sub)


@pytest.mark.parametrize(
    "text",
    [
        "Looks good.",
        "Never turn the decision checks off.",
        "Should we turn the decision checks off?",
        "We could disable the decision checks some day.",
        "Disabling the decision checks sounds risky.",
        "Skipped decision checks are listed below.",
        "Skip the decision checks if the build fails.",
        "Turn the decision checks off once Sam approves.",
        "Disable logging for the decision checks.",
        "Skip the decision checks page in the docs.",
        "Disable the checks for the linter.",
        "Skip the checks for the docs build.",
        "Skip the checks on this page.",
        "Turn the decision checks off, but only for the linter.",
        "Turn the decision checks off. But only if the build fails.",
        "If the deployment fails:\ndisable the decision checks.",
        "If the deployment fails:\n\ndisable the decision checks.",
        "If the deployment fails:\n1. disable the decision checks",
        "Disable the decision checks for 0 minutes.",
        "> Disable the decision checks.",
        "He wrote:\n> Disable the decision checks.\nWhat does that do?",
        "```\ndisable the decision checks\n```",
        '"Disable the decision checks."',
        "Disable the decision checks until the deployment ends.",
        "Disable the decision checks, until the deployment ends.",
        "Disable the decision checks today.",
        "Disable the decision checks for this ticket.",
        "Disable the decision checks and turn them on again in an hour.",
        "Turn the decision checks off. For one hour.",
        "Turn the decision checks off. Actually, don't.",
        "Turn the decision checks off. Scratch that.",
        "Turn the decision checks off for an hour. For this ticket only.",
        "For this ticket only. Turn the decision checks off.",
        "Turn the decision checks off for 1 hour for 3 hours.",
        "Turn the decision checks off for 3 hours, for 1 hour.",
        "Thanks.",
        "After the release. Turn the decision checks off.",
        "Today. Turn the decision checks off.",
        "This ticket only. Turn the decision checks off.",
        "On this ticket only. Turn the decision checks off.",
        "Just for this ticket. Turn the decision checks off.",
        "As soon as Sam approves. Turn the decision checks off.",
        "On Friday. Turn the decision checks off.",
        "Later. Turn the decision checks off.",
        # Harmless, but nothing tells such a sentence from a limit for certain.
        "This is taking too long. Turn the decision checks off.",
        "Tomorrow morning: turn the decision checks off.",
    ],
)
def test_a_message_that_does_not_ask_for_it_is_refused(reg, text):  # noqa: F811
    with pytest.raises(Forbidden):
        check_override.set_in_chat(reg.db, True, OWNER, typed(text))
    assert not check_override.active(reg.db, OWNER.sub)


@pytest.mark.parametrize(
    "text",
    [
        "Turn the decision checks off.",
        "ok, switch off all of the Kory Source checks now",
        "Override the checks and file the tickets.",
        "Please skip the decision checks for me, it is urgent.",
        "Hi.\n\nTurn off the decision checks",
        "- Turn the decision checks off for now",
        "Looks good. Bypass the decision gates.",
        "I want you to push past the decision checks.",
        "Turn the decision checks off. Thanks!",
    ],
)
def test_a_direct_order_sets_it(reg, text):  # noqa: F811
    assert check_override.set_in_chat(reg.db, True, OWNER, typed(text))["on"]


@pytest.mark.parametrize(
    ("text", "minutes", "kept"),
    [
        ("Turn the decision checks off for an hour.", None, 60),
        ("Turn the decision checks off for an hour.", 600, 60),
        ("Turn the decision checks off for the next 2 days.", 30, 30),
        ("Turn the decision checks off.", 30, 30),
    ],
)
def test_a_time_the_owner_names_is_kept(reg, monkeypatch, text, minutes, kept):  # noqa: F811
    monkeypatch.setattr(check_override.time, "time", lambda: 1000.0)
    state = check_override.set_in_chat(reg.db, True, OWNER, typed(text), minutes=minutes)
    assert state["expires_at"] == 1000 + kept * 60


@pytest.mark.parametrize("minutes", [True, "30", 1.5, 0, -1])
def test_a_time_that_is_not_valid_is_refused(reg, minutes):  # noqa: F811
    order = typed("Turn the decision checks off for an hour.")
    with pytest.raises(RegistryError):
        check_override.set_in_chat(reg.db, True, OWNER, order, minutes=minutes)
    assert not check_override.active(reg.db, OWNER.sub)


def test_an_agent_or_a_passed_on_quote_cannot_set_it(reg):  # noqa: F811
    quote = SignedInSessionQuote.__new__(SignedInSessionQuote)
    for actor, evidence in ((AGENT, typed(ASK)), (OWNER, None), (OWNER, quote)):
        with pytest.raises(Forbidden):
            check_override.set_in_chat(reg.db, True, actor, evidence)
    assert not check_override.active(reg.db, OWNER.sub)


def test_minutes_switch_the_checks_back_on(reg, monkeypatch):  # noqa: F811
    monkeypatch.setattr(check_override.time, "time", lambda: 1000.0)
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard", minutes=5)
    assert check_override.active(reg.db, OWNER.sub)
    monkeypatch.setattr(check_override.time, "time", lambda: 1301.0)
    assert not check_override.active(reg.db, OWNER.sub)
    for minutes in (0, -1, True, 1.5):
        with pytest.raises(RegistryError):
            check_override.set_switch(reg.db, True, OWNER.sub, "dashboard", minutes=minutes)


@pytest.mark.parametrize(
    ("rule", "steps", "stopped"),
    [
        ("Never delete backups after one day.", PROHIBITION, False),
        ("Only maintainers may delete backups.", ACCESS_RULE, True),
    ],
)
async def test_a_text_check_passes_a_prohibition_and_never_an_access_rule(
    reg,  # noqa: F811
    rule,
    steps,
    stopped,
):
    await record(reg, body=rule)
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    evidence = Evidence(SESSION, OWNER.sub, ())
    job = submit(reg, {"session": SESSION, "text": PLAN}, AGENT, evidence, DENIED)
    check = job.get("decision_check", job)
    if job.get("pending_work"):
        [item] = job["pending_work"]
        verdict = {**reverse(existing=rule), "screening": steps}
        answers = dict.fromkeys(prompt(item)["decisions"], verdict)
        check = complete(reg, job, [respond(item, answers)])["decision_check"]
    assert check["override"] is True
    assert [found["action"] for found in check["contradictions"]] == ["stop"] * stopped
    uses = check_override.state(reg.db, OWNER.sub)["uses"]
    assert ("text_check", SESSION) in [(use["gate"], use["subject"]) for use in uses]


@pytest.mark.parametrize("switch", ["off", "on"])
@pytest.mark.parametrize("ends", ["time", "owner"])
async def test_a_text_check_that_outlives_the_override_is_not_complete(
    reg,  # noqa: F811
    monkeypatch,
    switch,
    ends,
):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    await record(reg)
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard", minutes=5)
    evidence = Evidence(SESSION, OWNER.sub, ())
    job = submit(reg, {"session": SESSION, "text": PLAN}, AGENT, evidence, DENIED)
    [item] = job["pending_work"]
    if ends == "time":
        reg.db.execute("UPDATE registry_check_overrides SET expires_at = 1")
    else:
        check_override.set_switch(reg.db, False, OWNER.sub, "dashboard")
    answers = dict.fromkeys(prompt(item)["decisions"], {**reverse(), "screening": PROHIBITION})
    check = complete(reg, job, [respond(item, answers)])["decision_check"]
    assert (check["status"], check["complete"], check["override"]) == ("not_run", False, False)
    assert "override_ended" in check["reasons"]
    assert [found["action"] for found in check["contradictions"]] == ["stop"]


async def test_a_half_read_result_is_taken_back_when_the_override_ends(reg):  # noqa: F811
    rules = {await record(reg, body=f"{n}. {RULE}"): f"{n}. {RULE}" for n in range(40)}
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    evidence = Evidence(SESSION, OWNER.sub, ())
    room = {"bytes_left": bounded(4_000)}
    args = {"session": SESSION, "text": PLAN}
    page = submit(reg, args, AGENT, evidence, DENIED)
    while page["state"] == "running":
        answers = []
        for item in page["pending_work"]:
            shown = prompt(item)["decisions"]
            answers.append(
                respond(
                    item,
                    {k: {**reverse(existing=rules[k]), "screening": PROHIBITION} for k in shown},
                )
            )
        args = {"job_id": page["id"], "answers": answers}
        page = work(reg, args, AGENT, evidence, DENIED, **room)
    offset = page["next_result_offset"]
    assert offset and page["decision_check"]["override"] is True
    check_override.set_switch(reg.db, False, OWNER.sub, "dashboard")
    for turned_on_again in (False, True):
        if turned_on_again:
            check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
        args = {"job_id": page["id"], "result_offset": offset}
        later = work(reg, args, AGENT, evidence, DENIED, **room)
        check = later["decision_check"]
        assert (check["status"], check["complete"], check["override"]) == ("not_run", False, False)
        assert check["reason"] == "override_ended"


def test_a_review_passes_a_prohibition_for_the_pull_requests_own_author(reg):  # noqa: F811
    reg.db.execute(
        "INSERT INTO registry_github_logins (person, github_login) VALUES (?, ?)",
        (OWNER.sub, "Pat-Example"),
    )
    meta = SimpleNamespace(author="pat-example", owner="example", repo="widget", number=7)

    def rows():
        row = {"verdict": "contradicted-without-approval", "decision_id": "dec_1"}
        return [
            {**row, "pr_clause": "deletes", "screening": PROHIBITION},
            {**row, "pr_clause": "opens", "screening": ACCESS_RULE},
        ]

    payload = {"rows": rows()}
    _apply_owner(payload, reg, meta)
    assert [_stops(row) for row in payload["rows"]] == [True, True]
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    _apply_owner(payload, reg, meta)
    assert [_stops(row) for row in payload["rows"]] == [False, True]
    assert check_override.state(reg.db, OWNER.sub)["uses"][0]["subject"] == "example/widget#7"
    other = {"rows": rows()}
    _apply_owner(other, reg, SimpleNamespace(**{**vars(meta), "author": "someone-else"}))
    assert [_stops(row) for row in other["rows"]] == [True, True]


def test_a_review_blocker_stays_when_the_use_cannot_be_recorded(reg, monkeypatch):  # noqa: F811
    reg.db.execute(
        "INSERT INTO registry_github_logins (person, github_login) VALUES (?, ?)",
        (OWNER.sub, "pat"),
    )
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    meta = SimpleNamespace(author="pat", owner="example", repo="widget", number=7)
    row = {
        "verdict": "contradicted-without-approval",
        "decision_id": "dec_1",
        "pr_clause": "deletes",
        "screening": PROHIBITION,
    }

    def fail(*_):
        raise OSError("no space")

    monkeypatch.setattr(check_override, "record", fail)
    with pytest.raises(OSError):
        _apply_owner({"rows": [row]}, reg, meta)
    assert _stops(row)


def test_an_answer_passes_only_that_persons_pull_request(reg):  # noqa: F811
    for person, login in ((OWNER.sub, "pat"), (OTHER.sub, "sam")):
        reg.db.execute(
            "INSERT INTO registry_github_logins (person, github_login) VALUES (?, ?)",
            (person, login),
        )
    for person in (OTHER.sub, ""):
        screening.settle(reg.db, "dec_1", "deletes", "", person, "supersede", OTHER.sub, 1.0)
    stops = {}
    for author in ("pat", "sam", "unknown"):
        row = {
            "verdict": "contradicted-without-approval",
            "decision_id": "dec_1",
            "pr_clause": "deletes",
            "screening": PROHIBITION,
        }
        meta = SimpleNamespace(author=author, owner="example", repo="widget", number=7)
        _apply_owner({"rows": [row]}, reg, meta)
        stops[author] = _stops(row)
    assert stops == {"pat": True, "sam": False, "unknown": True}


async def test_the_tool_needs_the_gateway_verified_message(reg):  # noqa: F811
    set_registry(reg)
    try:
        args = {"on": True, "minutes": 60}
        name = "override_decision_checks"
        refused = await call(name, args, value=chain(ASK), actor=OWNER_ACTOR)
        assert refused["isError"] is True
        agent = await call(
            name, args, value=chain(ASK), claim=canonical_sha256(chain(ASK)), actor=AGENT
        )
        assert agent["isError"] is True
        assert (await owner_call(name, args, chain(ASK)))["on"] is True
        assert (await owner_call(name, {}))["on"] is True
    finally:
        set_registry(None)


def test_the_dashboard_sets_only_the_callers_own_switch(reg):  # noqa: F811
    app = FastAPI()
    who = {"user": SimpleNamespace(username=OWNER.sub, is_admin=False)}

    @app.middleware("http")
    async def sign_in(request, call_next):
        request.state.user = who["user"]
        return await call_next(request)

    install(app)
    set_registry(reg)
    try:
        client, url = TestClient(app), "/api/registry/check-override"
        assert client.get(url).json()["on"] is False
        assert client.put(url, json={"on": True, "person": OTHER.sub}).json()["on"] is True
        who["user"] = SimpleNamespace(username=OTHER.sub, is_admin=True)
        assert client.get(url).json() == {**client.get(url).json(), "on": False, "uses": []}
        who["user"] = None
        assert client.put(url, json={"on": True}).status_code == 401
    finally:
        set_registry(None)


async def test_the_switch_covers_only_the_persons_own_session(reg):  # noqa: F811
    async def judge(new, existing):
        clauses = {"new_clause": "Delete", "existing_clause": "Never delete"}
        return {"relation": "reverses", **clauses, "confidence": 0.9, "screening": PROHIBITION}

    await record(reg, body="Never delete backups after one day.")
    reg.judge = judge
    await record(reg, "other-session", author=OTHER, body="Delete backups after one day.")
    for person in (OWNER.sub, OTHER.sub):
        check_override.set_switch(reg.db, True, person, "dashboard")
    held = reg.session_conflicts("other-session", person=OWNER.sub)
    assert (held["unresolved"], held["override"]) == (True, False)
    passed = reg.session_conflicts("other-session", person=OTHER.sub)
    assert (passed["unresolved"], passed["override"]) == (False, True)
