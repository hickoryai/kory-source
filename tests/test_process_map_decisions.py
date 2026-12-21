# ruff: noqa: F811
"""Decisions by map job: the objects filters, the job lookup and the tile counts.
The company, roles and tickets are made up."""

from __future__ import annotations

import pytest

from mira.registry import Actor, RegistryError
from mira.registry import process_map_decisions as pd
from mira.registry import process_map_place as pp
from mira.registry.access import DENIED, AccessContext
from tests.test_process_map import client, decide, load, reg, ticket  # noqa: F401

PERSON = Actor("human", "pat@example.com")


def setup(reg):
    ticket(reg, "ACM-30")
    ticket(reg, "ACM-31")
    on = decide(reg, {"title": "On a job", "scope": "org", "ticket": "ACM-30", "body": "x"})
    off = decide(reg, {"title": "Off a job", "scope": "org", "ticket": "ACM-31", "body": "y"})
    bare = decide(reg, {"title": "No ticket", "scope": "org", "body": "z"})
    load(reg)
    pp.place_work(
        reg.db, reg, "acm-30", map_key="acme", job_id="j2", state="placed",
        reason="", actor=PERSON, access=None,
    )  # fmt: skip
    return on["id"], off["id"], bare["id"]


def ids(reg, **kw):
    return {o["id"] for o in reg.search_page("", limit=50, **kw)[0]}


def test_the_filters_follow_the_ticket(reg):
    on, off, bare = setup(reg)
    job = reg.db.execute("SELECT id FROM map_nodes WHERE ext_id = 'j2'")[0][0]
    other = reg.db.execute("SELECT id FROM map_nodes WHERE ext_id = 'j3'")[0][0]
    assert ids(reg, job=job) == {on}
    assert ids(reg, job=other) == set()
    assert ids(reg, on_job=True) == {on}
    assert ids(reg, on_job=False) == {off, bare}
    assert ids(reg) == {on, off, bare}
    assert reg.search_count("", on_job=False) == 2


def test_a_suggestion_is_not_on_a_job(reg):
    on, off, _ = setup(reg)
    pp.place_work(
        reg.db, reg, "acm-31", map_key="acme", job_id="j2", state="suggested",
        reason="Same step", actor=Actor("agent", "bot"), access=None,
    )  # fmt: skip
    assert ids(reg, on_job=True) == {on}


def test_the_filters_apply_only_to_decisions(reg):
    setup(reg)
    with pytest.raises(RegistryError):
        reg.search_page("", kind="concept", on_job=True)


def test_a_ticket_the_reader_cannot_open_puts_nothing_on_a_job(reg):
    on, off, bare = setup(reg)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private-corpus' WHERE id = 'acm-30'")
    assert ids(reg, on_job=True, access=DENIED) == set()
    assert ids(reg, on_job=False, access=DENIED) >= {on}
    assert pd.decision_jobs(reg.db, [on], DENIED) == {on: []}
    assert pd.job_counts(reg.db, DENIED)["on_job"] == 0
    assert (
        pd.job_counts(reg.db, AccessContext(corpus_ids=frozenset({"", "private-corpus"})))["on_job"]
        == 1
    )


def test_the_job_lookup_names_the_job_and_who_is_accountable(reg):
    on, off, _ = setup(reg)
    out = pd.decision_jobs(reg.db, [on, off, "nope"], None)
    assert set(out) == {on, off} and out[off] == []
    (hit,) = out[on]
    assert hit["map"]["key"] == "acme" and hit["job"]["ext_id"] == "j2"
    assert hit["ticket"] == "ACM-30" and isinstance(hit["accountable"], list)


def test_routes_keep_the_default_and_add_the_filters(reg):
    on, off, bare = setup(reg)
    web = client(False)
    base = web.get("/api/registry/objects").json()
    assert {o["id"] for o in base} == {on, off, bare}
    assert all("jobs" not in o for o in base)
    assert [o["id"] for o in web.get("/api/registry/objects?on_job=true").json()] == [on]
    assert web.get("/api/registry/objects?on_job=false").headers["X-Total-Count"] == "2"
    assert web.get("/api/registry/objects?on_job=maybe").status_code == 422
    counts = web.get("/api/registry/decision-counts").json()
    assert counts["on_job"] == 1 and counts["off_job"] == 2
    jobs = web.get(f"/api/registry/decision-jobs?ids={on},{off}").json()
    assert jobs[on][0]["job"]["ext_id"] == "j2" and jobs[off] == []
    assert client(None).get("/api/registry/decision-jobs").status_code == 401
    assert (
        web.get(
            "/api/registry/decision-jobs?ids=" + ",".join(str(i) for i in range(201))
        ).status_code
        == 400
    )


def test_with_no_map_the_counts_and_lookup_are_as_before(reg):
    ticket(reg, "ACM-30")
    decide(reg, {"title": "A", "scope": "org", "ticket": "ACM-30", "body": "x"})
    web = client(False)
    counts = web.get("/api/registry/decision-counts").json()
    assert "on_job" not in counts and "off_job" not in counts
    assert pd.job_counts(reg.db, None) is None
