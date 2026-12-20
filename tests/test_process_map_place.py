# ruff: noqa: F811
"""Placing work on jobs, confirming agent-written jobs, the gaps and the agent tools.
The company, roles and tickets are made up."""

from __future__ import annotations

import asyncio

import pytest

from mira.registry import Actor, Forbidden, RegistryError
from mira.registry import process_map_place as pp
from mira.registry import process_map_read as pr
from mira.registry import process_map_tools as tools
from mira.registry.access import DENIED, AccessContext
from tests.test_process_map import client, decide, load, make_file, reg, ticket  # noqa: F401

PERSON = Actor("human", "pat@example.com")
AGENT = Actor("agent", "assistant")
ANY = AccessContext(corpus_ids=frozenset({""}))


def place(reg, key, job, state="placed", actor=PERSON, **kw):
    return pp.place_work(
        reg.db, reg, key, map_key="acme", job_id=job, state=state,
        reason=kw.pop("reason", ""), actor=actor, access=kw.pop("access", None), **kw,
    )  # fmt: skip


def link(reg, work="acm-30"):
    return reg.db.execute(
        "SELECT state, actor, on_behalf_of, reason FROM map_work_links WHERE work_id = ?", [work]
    )


def test_a_person_places_a_ticket_and_it_shows_on_the_job(reg):
    ticket(reg, "ACM-30")
    decide(reg, {"title": "A decision", "scope": "org", "ticket": "ACM-30", "body": "x"})
    load(reg)
    out = place(reg, "acm-30", "j2")
    assert out["state"] == "placed" and link(reg) == [("placed", "pat@example.com", "", "")]
    job = pr.read_job(reg.db, "acme", "j2", None)
    assert [w["ticket"] for w in job["work"]] == ["ACM-30"]
    assert [d["ticket"] for d in job["decisions"]] == ["ACM-30"]
    # Placing again moves it: one row per ticket per map.
    place(reg, "ACM-30", "j3")
    assert len(link(reg)) == 1
    assert pr.read_job(reg.db, "acme", "j2", None)["work"] == []


def test_a_suggestion_never_counts_as_placed(reg):
    ticket(reg, "ACM-30")
    load(reg)
    with pytest.raises(RegistryError):
        place(reg, "ACM-30", "j2", "suggested")  # a reason is required
    place(reg, "ACM-30", "j2", "suggested", AGENT, reason="Same customer step")
    assert link(reg)[0][0] == "suggested"
    assert pr.read_job(reg.db, "acme", "j2", None)["work"] == []
    assert pr.read_job(reg.db, "acme", "j2", None)["agent_brief"]["open_work"] == 0
    gaps = pp.read_gaps(reg.db, "acme", None)["work_on_no_job"]["items"]
    suggestion = next(i for i in gaps if i["ticket"] == "ACM-30")["suggested_job"]
    assert suggestion["id"] and suggestion["reason"] == "Same customer step"


def test_a_suggestion_cannot_undo_a_persons_decision(reg):
    ticket(reg, "ACM-30")
    load(reg)
    place(reg, "ACM-30", None, "none")
    assert place(reg, "ACM-30", "j2", "suggested", AGENT, reason="r")["changed"] is False
    assert link(reg)[0][0] == "none"
    assert all(
        i["ticket"] != "ACM-30"
        for i in pp.read_gaps(reg.db, "acme", None)["work_on_no_job"]["items"]
    )


def test_an_agent_places_only_when_it_names_a_person(reg):
    ticket(reg, "ACM-30")
    load(reg)
    for state in ("placed", "none"):
        with pytest.raises(Forbidden):
            place(reg, "ACM-30", "j2", state, AGENT)
        with pytest.raises(Forbidden):
            place(reg, "ACM-30", "j2", state, AGENT, on_behalf_of="  ")
    assert link(reg) == []
    place(reg, "ACM-30", "j2", "placed", AGENT, on_behalf_of="Sam Rivera")
    assert link(reg) == [("placed", "assistant", "Sam Rivera", "")]


def test_placing_needs_a_real_ticket_job_and_map(reg):
    ticket(reg, "ACM-30")
    load(reg)
    with pytest.raises(Exception, match="no "):
        place(reg, "ACM-99", "j2")
    with pytest.raises(Exception, match="no job"):
        place(reg, "ACM-30", "nope")
    with pytest.raises(RegistryError):
        place(reg, "ACM-30", "j2", "bogus")
    with pytest.raises(RegistryError):
        place(reg, "ACM-30", None)


def test_a_ticket_the_caller_cannot_open_cannot_be_placed(reg):
    ticket(reg, "ACM-30")
    load(reg)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private-corpus' WHERE id = 'acm-30'")
    with pytest.raises(Exception, match="no work"):
        place(reg, "ACM-30", "j2", access=DENIED)
    assert link(reg) == []


def test_confirming_a_job_an_agent_wrote(reg):
    load(reg)
    first = pp.confirm_job(reg.db, "acme", "j2", "admin@example.com")
    assert first["changed"] is True and first["confirmed_by"] == "admin@example.com"
    again = pp.confirm_job(reg.db, "acme", "j2", "other@example.com")
    assert again["changed"] is False and again["confirmed_by"] == "admin@example.com"
    person = pp.confirm_job(reg.db, "acme", "j1", "admin@example.com")
    assert person["changed"] is False
    assert reg.db.execute("SELECT confirmed_by FROM map_nodes WHERE ext_id = 'j1'") == [("",)]
    with pytest.raises(Exception, match="no job"):
        pp.confirm_job(reg.db, "acme", "nope", "admin@example.com")


def test_the_gaps_count_the_four_rules_and_unplaced_work(reg):
    ticket(reg, "ACM-12")
    ticket(reg, "ACM-30")
    decide(reg, {"title": "On a job", "scope": "org", "ticket": "ACM-12", "body": "x"})
    decide(reg, {"title": "Off the map", "scope": "org", "ticket": "ACM-30", "body": "x"})
    load(reg)
    data = pp.read_gaps(reg.db, "acme", None)
    rules = {r["rule"]: r["jobs"] for r in data["rules"]}
    assert set(rules) == {"no_roles", "no_accountable", "many_accountable", "no_responsible"}
    assert rules["no_roles"] == 1 and rules["no_accountable"] >= 1
    assert data["jobs_with_gaps"] >= 2
    assert [i["ticket"] for i in data["work_on_no_job"]["items"]] == ["ACM-30"]
    assert [d["title"] for d in data["decisions_on_no_job"]["items"]] == ["Off the map"]


def test_the_gaps_never_list_what_the_reader_cannot_open(reg):
    ticket(reg, "ACM-30")
    decide(reg, {"title": "Off the map", "scope": "org", "ticket": "ACM-30", "body": "x"})
    load(reg)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private-corpus' WHERE id = 'acm-30'")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'private-corpus'")
    data = pp.read_gaps(reg.db, "acme", DENIED)
    assert data["work_on_no_job"]["total"] == 0 and data["decisions_on_no_job"]["total"] == 0
    allowed = AccessContext(corpus_ids=frozenset({"private-corpus"}))
    assert pp.read_gaps(reg.db, "acme", allowed)["work_on_no_job"]["total"] == 1


def test_a_tickets_jobs_for_context(reg):
    ticket(reg, "ACM-12")
    ticket(reg, "ACM-30")
    load(reg)
    placed = pp.ticket_jobs(reg.db, "acm-12", None)
    assert placed[0]["state"] == "placed" and placed[0]["job"]["id"] == "j1"
    assert placed[0]["agent_brief"]["accountable"] == ["Manager"]
    assert pp.ticket_jobs(reg.db, "acm-30", None) == []
    place(reg, "ACM-30", "j2", "suggested", AGENT, reason="r")
    sug = pp.ticket_jobs(reg.db, "acm-30", None)
    assert sug[0]["state"] == "suggested" and "agent_brief" not in sug[0]
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private-corpus' WHERE id = 'acm-12'")
    assert pp.ticket_jobs(reg.db, "acm-12", DENIED) == []


def test_the_agent_tools(reg):
    ticket(reg, "ACM-30")
    load(reg)
    call = lambda n, a, actor=AGENT: tools.call_tool(reg, n, a, actor, None)  # noqa: E731
    job = call("get_map_job", {"map": "acme", "job": "j1"})
    assert job["agent_brief"]["accountable"] == ["Manager"]
    assert [j["job"] for j in call("search_map", {"query": "quote"})["jobs"]] == ["j1", "j2"]
    assert [j["job"] for j in call("search_map", {"role": "auditor"})["jobs"]] == ["j1"]
    assert [j["job"] for j in call("search_map", {"process": "support"})["jobs"]] == ["j3"]
    base = {"ticket": "ACM-30", "map": "acme", "job": "j2"}
    with pytest.raises(Forbidden):
        call("place_work", {**base, "state": "placed"})
    sug = call("place_work", {**base, "state": "suggested", "reason": "Follow up"})
    assert sug["state"] == "suggested"
    done = call("place_work", {**base, "state": "placed", "on_behalf_of": "Sam Rivera"})
    assert done["state"] == "placed"
    assert link(reg) == [("placed", "assistant", "Sam Rivera", "")]


def test_the_tools_are_listed_and_get_context_carries_the_job(reg):
    from mira.registry import mcp

    names = {t["name"] for t in mcp.TOOLS}
    assert {"get_map_job", "search_map", "place_work"} <= names
    ticket(reg, "ACM-12")
    load(reg)
    out = asyncio.run(mcp.call_tool("get_context", {"work_id": "acm-12"}, AGENT))
    assert out["map"][0]["job"]["id"] == "j1"
    assert out["map"][0]["agent_brief"]["accountable"] == ["Manager"]
    ticket(reg, "ACM-31")
    assert "map" not in asyncio.run(mcp.call_tool("get_context", {"work_id": "acm-31"}, AGENT))


def test_the_routes(reg):
    ticket(reg, "ACM-30")
    load(reg)
    body = {"map": "acme", "job": "j2", "state": "placed"}
    assert client(None).put("/api/registry/work/acm-30/job", json=body).status_code == 401
    member = client(False)
    assert member.put("/api/registry/work/acm-30/job", json=body).json()["state"] == "placed"
    assert member.put("/api/registry/work/acm-99/job", json=body).status_code == 404
    assert member.put("/api/registry/work/acm-30/job", json={**body, "job": "x"}).status_code == 404
    assert (
        member.put("/api/registry/work/acm-30/job", json={**body, "state": "q"}).status_code == 400
    )
    gaps = member.get("/api/registry/maps/acme/gaps")
    assert gaps.status_code == 200 and len(gaps.json()["rules"]) == 4
    assert member.get("/api/registry/maps/nope/gaps").status_code == 404
    assert client(None).get("/api/registry/maps/acme/gaps").status_code == 401
    url = "/api/registry/maps/acme/jobs/j2/confirm"
    assert client(None).post(url).status_code == 401
    assert member.post(url).status_code == 403
    assert reg.db.execute("SELECT confirmed_by FROM map_nodes WHERE ext_id = 'j2'") == [("",)]
    admin = client(True)
    assert admin.post(url).json()["changed"] is True
    assert admin.post(url).json()["changed"] is False
    assert admin.post("/api/registry/maps/acme/jobs/nope/confirm").status_code == 404


def test_a_human_kind_token_on_the_tool_path_must_name_a_person(reg):
    ticket(reg, "ACM-30")
    load(reg)
    call = lambda a: tools.call_tool(reg, "place_work", a, PERSON, None)  # noqa: E731
    base = {"ticket": "ACM-30", "map": "acme", "job": "j2"}
    for state in ("placed", "none"):
        with pytest.raises(Forbidden):
            call({**base, "state": state})
    assert link(reg) == []
    call({**base, "state": "suggested", "reason": "Follow up"})
    assert link(reg)[0][0] == "suggested"
    call({**base, "state": "placed", "on_behalf_of": "Sam Rivera"})
    assert link(reg) == [("placed", "pat@example.com", "Sam Rivera", "")]
    call({**base, "state": "none", "on_behalf_of": "Sam Rivera"})
    assert link(reg)[0][:3] == ("none", "pat@example.com", "Sam Rivera")


def test_a_human_places_without_a_name_off_the_tool_path(reg):
    ticket(reg, "ACM-30")
    load(reg)
    place(reg, "ACM-30", "j2")
    assert link(reg) == [("placed", "pat@example.com", "", "")]
