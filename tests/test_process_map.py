"""The process map: tables, the import, the standard-and-variation rule, the gap
rules and the read routes. The company, roles, brands and tickets are made up."""

from __future__ import annotations

import asyncio
import copy
import sqlite3

import pytest

from mira.registry import Actor, RegistryError, set_registry
from mira.registry import process_map as pm
from mira.registry import process_map_read as pr
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.service import Registry

PERSON = Actor("human", "pat@example.com")


def make_file() -> dict:
    return {
        "map": {"key": "acme", "name": "Acme", "kind": "business", "system": "AcmeOS"},
        "variants": ["North", "South", "East"],
        "roles": [
            {"name": "Manager", "group": "Management", "people": 4},
            {"name": "Clerk", "group": "Floor", "people": 9},
            {"name": "Auditor", "group": "Finance", "people": 1},
        ],
        "groups": [{"name": "Core", "note": "One customer, left to right", "processes": ["Sales"]}],
        "jobs": [
            {
                "id": "j1",
                "process": "Sales",
                "activity": "Quote",
                "title": "Send the Quote",
                "said_by": "person",
                "system_state": "live",
                "system": "Quotes",
                "raci": [
                    {"role": "Manager", "letter": "A", "variants": ["North", "South", "East"]},
                    {"role": "Clerk", "letter": "R", "variants": ["North", "South"]},
                    {"role": "Auditor", "letter": "C", "variants": ["East"]},
                ],
                "refs": [
                    {
                        "kind": "standard",
                        "title": "Quote Turnaround",
                        "url": "https://example.test/s/1",
                    }
                ],
                "work": ["ACM-12"],
            },
            {
                "id": "j2",
                "process": "Sales",
                "activity": "Quote",
                "title": "Follow up",
                "said_by": "agent",
                "raci": [{"role": "Clerk", "letter": "R"}],
            },
            {"id": "j3", "process": "Support", "title": "Answer the phone", "raci": []},
        ],
    }


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


def ticket(reg: Registry, key: str, title: str = "A ticket") -> dict:
    return asyncio.run(reg.put_work({"title": title, "scope": "org", "ticket": key}, PERSON))


def decide(reg: Registry, fields: dict) -> dict:
    body = {
        "kind": "decision",
        "repo": "example/widget",
        "session": "s1",
        "branch": "feat/x",
        **fields,
    }
    return asyncio.run(reg.put_object(body, PERSON))["object"]


def snapshot(db: RegistryDB) -> dict:
    tables = (
        "map_maps",
        "map_nodes",
        "map_roles",
        "map_variants",
        "map_raci",
        "map_refs",
        "map_work_links",
    )
    return {t: sorted(db.execute(f"SELECT * FROM {t}")) for t in tables}


def load(reg, payload=None, **kw):
    return pm.import_map(
        reg.db, payload or make_file(), actor="admin@example.com", dry_run=False, **kw
    )


# ── the file ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda f: f["map"].update(key="Bad Key"), "map.key"),
        (lambda f: f["map"].update(kind="galaxy"), "map.kind"),
        (lambda f: f["jobs"][1].update(id="j1"), "listed twice"),
        (lambda f: f["jobs"][0]["raci"][0].update(role="Ghost"), "roles does not list"),
        (lambda f: f["jobs"][0]["raci"][0].update(letter="X"), "letter"),
        (lambda f: f["jobs"][0]["raci"][0].update(variants=["West"]), "variants omits"),
        (
            lambda f: f["jobs"][0]["raci"].append(
                {"role": "Clerk", "letter": "A", "variants": ["North"]}
            ),
            "letters",
        ),
        (lambda f: f["jobs"][0]["refs"][0].update(url="javascript:alert(1)"), "http"),
        (lambda f: f["jobs"][0].update(work=["not a key"]), "ticket key"),
        (lambda f: f["groups"][0].update(processes=["Nothing"]), "no job"),
        (lambda f: f["jobs"][0].update(said_by="robot"), "said_by"),
    ],
)
def test_a_bad_file_is_refused_before_anything_is_written(reg, edit, message):
    bad = make_file()
    edit(bad)
    with pytest.raises(RegistryError, match=message):
        load(reg, bad)
    assert reg.db.execute("SELECT COUNT(*) FROM map_maps") == [(0,)]


# ── standard and variation ──────────────────────────────────────────────


def test_the_lines_most_variants_share_become_the_standard():
    lines = make_file()["jobs"][0]["raci"]
    standard, overrides = pm.split_raci(lines, ["North", "South", "East"])
    assert standard == {"Manager": "A", "Clerk": "R"}
    assert overrides == {"East": {"Clerk": pm.NO_LINE, "Auditor": "C"}}


def test_a_tie_goes_to_the_variant_listed_first():
    lines = [
        {"role": "Clerk", "letter": "R", "variants": ["North"]},
        {"role": "Clerk", "letter": "A", "variants": ["South"]},
    ]
    standard, overrides = pm.split_raci(lines, ["North", "South"])
    assert standard == {"Clerk": "R"}
    assert overrides == {"South": {"Clerk": "A"}}


def test_with_no_variants_every_line_is_standard():
    standard, overrides = pm.split_raci([{"role": "Clerk", "letter": "R", "variants": []}], [])
    assert standard == {"Clerk": "R"} and overrides == {}


def test_overrides_rebuild_each_variant():
    standard, overrides = pm.split_raci(make_file()["jobs"][0]["raci"], ["North", "South", "East"])
    assert pm.apply_overrides(standard, overrides.get("East")) == {"Manager": "A", "Auditor": "C"}
    assert pm.apply_overrides(standard, overrides.get("North")) == standard


# ── a role with more than one letter ───────────────────────────────────


def two_letter_file() -> dict:
    f = make_file()
    f["jobs"][1]["raci"] = [{"role": "Clerk", "letters": ["R", "A"]}]
    return f


def test_a_line_may_hold_several_letters_strongest_first():
    data = pm.parse_file(two_letter_file())
    line = data["jobs"][1]["raci"][0]
    assert (line["letter"], line["letters"]) == ("A", "AR")
    old = pm.parse_file(make_file())["jobs"][0]["raci"][1]
    assert (old["letter"], old["letters"]) == ("R", "R")


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ({"letters": []}, "letters"),
        ({"letters": "AR"}, "letters"),
        ({"letters": ["A", "X"]}, "letters"),
        ({"letters": ["A", "A"]}, "twice"),
        ({"letters": ["R", "A"], "letter": "R"}, "disagree"),
    ],
)
def test_bad_letters_are_refused(line, message):
    f = make_file()
    f["jobs"][1]["raci"] = [{"role": "Clerk", **line}]
    with pytest.raises(RegistryError, match=message):
        pm.parse_file(f)


def test_letter_and_letters_that_agree_are_accepted():
    f = make_file()
    f["jobs"][1]["raci"] = [{"role": "Clerk", "letter": "A", "letters": ["R", "A"]}]
    assert pm.parse_file(f)["jobs"][1]["raci"][0]["letters"] == "AR"


def test_one_role_with_a_and_r_satisfies_both_rules_but_two_a_roles_still_flag():
    assert pm.gap_rules({"Clerk": "AR"}) == []
    assert pm.gap_rules({"Clerk": "AR", "Manager": "A"}) == ["many_accountable"]
    assert pm.gap_rules({"Clerk": "CI"}) == ["no_accountable", "no_responsible"]


def test_a_role_with_other_letters_in_the_same_variant_is_refused():
    lines = [
        {"role": "Clerk", "letters": "AR", "variants": ["North"]},
        {"role": "Clerk", "letter": "A", "variants": ["North"]},
    ]
    with pytest.raises(RegistryError, match="letters"):
        pm.effective(lines, ["North"])


def test_two_letters_are_stored_read_and_reimported_without_change(reg):
    load(reg, two_letter_file())
    row = reg.db.execute(
        "SELECT x.letter, x.letters FROM map_raci x JOIN map_nodes n ON n.id = x.node_id "
        "WHERE n.ext_id = 'j2'"
    )
    assert row == [("A", "AR")]
    job = pr.read_job(reg.db, "acme", "j2", DENIED)
    assert job["raci"]["standard"] == [{"role": "Clerk", "letter": "A", "letters": ["A", "R"]}]
    assert job["gaps"] == []
    brief = job["agent_brief"]
    assert brief["accountable"] == ["Clerk"] and brief["responsible"] == ["Clerk"]
    again = load(reg, two_letter_file())
    assert again["counts"]["raci"] == {"added": 0, "changed": 0, "removed": 0}


def test_a_row_from_before_the_letters_column_reads_as_its_one_letter(reg):
    load(reg)
    reg.db.execute("UPDATE map_raci SET letters = ''")
    job = pr.read_job(reg.db, "acme", "j1", DENIED)
    assert job["raci"]["standard"][1] == {"role": "Clerk", "letter": "R", "letters": ["R"]}
    again = load(reg)
    assert again["counts"]["raci"] == {"added": 0, "changed": 0, "removed": 0}


def test_an_older_release_changing_only_letter_wins_over_stale_letters(reg):
    load(reg, two_letter_file())
    reg.db.execute("UPDATE map_raci SET letter = 'C' WHERE letters = 'AR'")
    job = pr.read_job(reg.db, "acme", "j2", DENIED)
    assert job["raci"]["standard"] == [{"role": "Clerk", "letter": "C", "letters": ["C"]}]
    assert {g["rule"] for g in job["gaps"]} >= {"no_accountable", "no_responsible"}


def test_letters_are_put_in_strength_order_whatever_the_input_order():
    assert pm.line_letters({"letters": ["R", "A"], "letter": "R"}) == "AR"
    assert pm.line_letters({"letters": "RA", "letter": "R"}) == "AR"
    assert pm.line_letters({"letter": "-"}) == "-"
    pm.effective(
        [
            {"role": "Clerk", "letter": "R", "letters": ["R", "A"], "variants": []},
            {"role": "Clerk", "letter": "A", "letters": "AR", "variants": []},
        ],
        ["North"],
    )


# ── gap rules ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raci", "broken"),
    [
        ({}, ["no_roles"]),
        ({"Clerk": "R"}, ["no_accountable"]),
        ({"Clerk": "R", "Manager": "A", "Auditor": "A"}, ["many_accountable"]),
        ({"Manager": "A", "Auditor": "C"}, ["no_responsible"]),
        ({"Manager": "A", "Clerk": "R"}, []),
    ],
)
def test_each_gap_rule_on_a_standard(raci, broken):
    assert pm.gap_rules(raci) == broken


def test_a_variant_can_break_a_rule_the_standard_keeps():
    standard = {"Manager": "A", "Clerk": "R"}
    found = pm.job_gaps(standard, {"East": {"Clerk": pm.NO_LINE}}, ["North", "East"])
    assert found == [{"rule": "no_responsible", "variant": "East"}]
    found = pm.job_gaps(standard, {"East": {"Auditor": "A"}}, ["North", "East"])
    assert found == [{"rule": "many_accountable", "variant": "East"}]
    found = pm.job_gaps(standard, {"East": {"Manager": pm.NO_LINE, "Clerk": pm.NO_LINE}}, ["East"])
    assert [g["rule"] for g in found] == ["no_roles"]
    found = pm.job_gaps(standard, {"East": {"Manager": pm.NO_LINE}}, ["East"])
    assert found == [{"rule": "no_accountable", "variant": "East"}]


# ── the import ──────────────────────────────────────────────────────────


def test_a_dry_run_reports_and_writes_nothing(reg):
    report = pm.import_map(reg.db, make_file(), actor="admin@example.com")
    assert report["dry_run"] is True and report["created"] is True
    assert report["counts"]["jobs"] == {"total": 3, "kept": 0}
    assert report["counts"]["nodes"]["added"] == 2 + 1 + 3
    assert all(not rows for rows in snapshot(reg.db).values())
    assert reg.db.execute("SELECT COUNT(*) FROM map_imports") == [(0,)]


def test_loading_twice_gives_the_same_rows(reg):
    ticket(reg, "ACM-12")
    first = load(reg)
    before = snapshot(reg.db)
    second = load(reg)
    assert snapshot(reg.db) == before
    for kind in ("variants", "roles", "nodes", "raci", "refs"):
        assert second["counts"][kind] == {"added": 0, "changed": 0, "removed": 0}
    assert first["counts"]["work"]["placed"] == 1 and second["counts"]["work"]["unchanged"] == 1
    assert reg.db.execute("SELECT COUNT(*) FROM map_imports") == [(2,)]
    assert (
        reg.db.execute("SELECT actor, file_sha256 FROM map_imports")[0][1] == first["file_sha256"]
    )


def test_a_second_load_updates_by_job_id(reg):
    load(reg)
    ids = dict(reg.db.execute("SELECT ext_id, id FROM map_nodes WHERE node_kind = 'job'"))
    changed = make_file()
    changed["jobs"][0]["title"] = "Send the Estimate"
    changed["jobs"][0]["raci"] = [
        {"role": "Manager", "letter": "A"},
        {"role": "Clerk", "letter": "R"},
    ]
    changed["jobs"][0]["refs"] = []
    report = load(reg, changed)
    assert dict(reg.db.execute("SELECT ext_id, id FROM map_nodes WHERE node_kind = 'job'")) == ids
    assert reg.db.execute("SELECT title FROM map_nodes WHERE ext_id = 'j1'") == [
        ("Send the Estimate",)
    ]
    assert report["counts"]["refs"]["removed"] == 1
    assert reg.db.execute("SELECT COUNT(*) FROM map_raci WHERE variant_id <> ''") == [(0,)]


def test_a_job_with_placed_work_is_never_deleted(reg):
    ticket(reg, "ACM-12")
    load(reg)
    smaller = make_file()
    smaller["jobs"] = smaller["jobs"][1:]  # j1 goes, j1 holds placed work
    report = pm.import_map(reg.db, smaller, actor="a", dry_run=False)
    assert report["kept_jobs"] == [{"id": "j1", "title": "Send the Quote", "work": ["acm-12"]}]
    assert reg.db.execute("SELECT COUNT(*) FROM map_nodes WHERE ext_id = 'j1'") == [(1,)]
    assert (
        reg.db.execute(
            "SELECT COUNT(*) FROM map_raci r JOIN map_nodes n ON n.id = r.node_id WHERE n.ext_id = 'j1'"
        )[0][0]
        > 0
    )
    # and a job without placed work does go
    smaller["jobs"] = smaller["jobs"][:1]
    pm.import_map(reg.db, smaller, actor="a", dry_run=False)
    assert reg.db.execute("SELECT COUNT(*) FROM map_nodes WHERE ext_id = 'j3'") == [(0,)]
    assert reg.db.execute(
        "SELECT COUNT(*) FROM map_nodes WHERE node_kind = 'process' AND title = 'Support'"
    ) == [(0,)]


def test_a_removed_role_takes_its_lines_with_it(reg):
    load(reg)
    smaller = make_file()
    smaller["roles"] = [r for r in smaller["roles"] if r["name"] != "Auditor"]
    smaller["jobs"][0]["raci"] = [x for x in smaller["jobs"][0]["raci"] if x["role"] != "Auditor"]
    load(reg, smaller)
    assert reg.db.execute(
        "SELECT COUNT(*) FROM map_raci WHERE role_id NOT IN (SELECT id FROM map_roles)"
    ) == [(0,)]


def test_work_is_placed_only_when_the_ticket_exists_and_is_not_placed(reg):
    ticket(reg, "ACM-12")
    ticket(reg, "ACM-13")
    payload = make_file()
    payload["jobs"][0]["work"] = ["ACM-12", "ACM-404"]
    payload["jobs"][1]["work"] = ["ACM-12", "ACM-13"]
    report = load(reg, payload)
    assert report["work_placed"] == [
        {"work": "acm-12", "job": "j1"},
        {"work": "acm-13", "job": "j2"},
    ]
    assert {s["reason"] for s in report["work_skipped"]} == {"no_ticket", "already_placed"}
    # Already placed on another job in this map: the file never moves it.
    moved = make_file()
    moved["jobs"][1]["work"] = ["ACM-12"]
    again = load(reg, moved)
    assert again["work_skipped"] == [{"work": "acm-12", "job": "j2", "reason": "already_placed"}]
    assert reg.db.execute(
        "SELECT n.ext_id FROM map_work_links l JOIN map_nodes n ON n.id = l.node_id WHERE l.work_id = 'acm-12'"
    ) == [("j1",)]


def test_a_job_an_agent_wrote_stays_unconfirmed_until_a_person_confirms(reg):
    load(reg)
    reg.db.execute(
        "UPDATE map_nodes SET confirmed_by = 'pat', confirmed_at = 5 WHERE ext_id = 'j2'"
    )
    load(reg)
    assert reg.db.execute("SELECT confirmed_by FROM map_nodes WHERE ext_id = 'j2'") == [("pat",)]
    person = make_file()
    person["jobs"][1]["said_by"] = "person"
    load(reg, person)
    assert reg.db.execute("SELECT confirmed_by FROM map_nodes WHERE ext_id = 'j2'") == [("",)]


def test_a_second_map_does_not_touch_the_first(reg):
    load(reg)
    other = copy.deepcopy(make_file())
    other["map"]["key"] = "other"
    load(reg, other)
    assert reg.db.execute("SELECT COUNT(*) FROM map_maps") == [(2,)]
    assert reg.db.execute("SELECT COUNT(*) FROM map_nodes WHERE node_kind = 'job'") == [(6,)]


# ── reads ───────────────────────────────────────────────────────────────


def test_there_are_no_maps_before_an_import(reg):
    assert pr.list_maps(reg.db, DENIED) == []


def test_the_map_read_lists_structure_roles_raci_and_counts(reg):
    ticket(reg, "ACM-12")
    load(reg)
    listing = pr.list_maps(reg.db, DENIED)
    assert [(m["key"], m["jobs"], m["roles"], m["variants"], m["open_work"]) for m in listing] == [
        ("acme", 3, 3, 3, 1)
    ]
    data = pr.read_map(reg.db, "acme", DENIED)
    assert data["map"]["key"] == "acme" and data["variants"] == ["North", "South", "East"]
    assert [g["name"] for g in data["groups"]] == ["Core", ""]
    jobs = {n["ext_id"]: n for n in data["nodes"] if n["kind"] == "job"}
    assert jobs["j1"]["open_work"] == 1 and jobs["j1"]["gaps"] == 1 and jobs["j2"]["gaps"] == 1
    assert jobs["j3"]["gaps"] == 1
    assert jobs["j1"]["raci"]["variants"] == {
        "East": [
            {"role": "Clerk", "letter": "-", "letters": ["-"]},
            {"role": "Auditor", "letter": "C", "letters": ["C"]},
        ]
    }
    assert data["last_import"]["actor"] == "admin@example.com"
    with pytest.raises(RegistryError):
        pr.read_map(reg.db, "missing", DENIED)


def test_the_job_read_has_who_gaps_work_decisions_refs_and_a_brief(reg):
    ticket(reg, "ACM-12", "Fix the quote email")
    decide(
        reg,
        {
            "title": "Quotes expire after 30 days",
            "scope": "org",
            "ticket": "ACM-12",
            "body": "Quotes expire.",
        },
    )
    load(reg)
    job = pr.read_job(reg.db, "acme", "j1", DENIED)
    assert [w["ticket"] for w in job["work"]] == ["ACM-12"]
    assert [d["title"] for d in job["decisions"]] == ["Quotes expire after 30 days"]
    assert job["raci"]["standard"] == [
        {"role": "Manager", "letter": "A", "letters": ["A"]},
        {"role": "Clerk", "letter": "R", "letters": ["R"]},
    ]
    assert job["raci"]["variants"]["East"] == [
        {"role": "Manager", "letter": "A", "letters": ["A"]},
        {"role": "Auditor", "letter": "C", "letters": ["C"]},
    ]
    assert job["raci"]["differs"] == ["East"]
    assert job["gaps"] == [{"rule": "no_responsible", "variant": "East"}]
    assert job["refs"] == [
        {"kind": "standard", "title": "Quote Turnaround", "url": "https://example.test/s/1"}
    ]
    assert job["job"]["context"] == [
        {"kind": "activity", "title": "Quote"},
        {"kind": "process", "title": "Sales"},
    ]
    brief = job["agent_brief"]
    assert brief["accountable"] == ["Manager"] and brief["responsible"] == ["Clerk"]
    assert brief["decisions"] == 1 and brief["open_work"] == 1 and "Manager" in brief["text"]
    assert pr.read_job(reg.db, "acme", "j2", DENIED)["agent_brief"]["unconfirmed"] is True
    assert [g["rule"] for g in pr.read_job(reg.db, "acme", "j3", DENIED)["gaps"]] == ["no_roles"]
    with pytest.raises(RegistryError):
        pr.read_job(reg.db, "acme", "nope", DENIED)


def test_a_count_never_includes_a_ticket_the_reader_cannot_open(reg):
    ticket(reg, "ACM-12")
    decide(reg, {"title": "A decision", "scope": "org", "ticket": "ACM-12", "body": "x"})
    load(reg)
    open_reader = lambda: pr.read_map(reg.db, "acme", DENIED)  # noqa: E731
    job = lambda data: next(n for n in data["nodes"] if n["ext_id"] == "j1")  # noqa: E731
    assert (job(open_reader())["open_work"], job(open_reader())["decisions"]) == (1, 1)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private-corpus' WHERE id = 'acm-12'")
    data = open_reader()
    assert (job(data)["open_work"], job(data)["decisions"]) == (0, 0)
    assert pr.list_maps(reg.db, DENIED)[0]["open_work"] == 0
    assert pr.read_job(reg.db, "acme", "j1", DENIED)["work"] == []
    allowed = AccessContext(corpus_ids=frozenset({"private-corpus"}))
    assert job(pr.read_map(reg.db, "acme", allowed))["open_work"] == 1
    # A decision the reader cannot open is not counted, even on a ticket they can.
    reg.db.execute("UPDATE registry_work SET corpus_id = '' WHERE id = 'acm-12'")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'private-corpus'")
    data = open_reader()
    assert (job(data)["open_work"], job(data)["decisions"]) == (1, 0)
    assert pr.read_job(reg.db, "acme", "j1", DENIED)["decisions"] == []


def test_done_work_is_not_open(reg):
    ticket(reg, "ACM-12")
    load(reg)
    reg.db.execute("UPDATE registry_work SET status_name = 'Done' WHERE id = 'acm-12'")
    data = pr.read_map(reg.db, "acme", DENIED)
    assert next(n for n in data["nodes"] if n["ext_id"] == "j1")["open_work"] == 0
    assert [w["status"] for w in pr.read_job(reg.db, "acme", "j1", DENIED)["work"]] == ["done"]


# ── routes ──────────────────────────────────────────────────────────────


def client(admin: bool | None):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        if admin is not None:
            request.state.user = type("U", (), {"username": "pat@example.com", "is_admin": admin})()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_the_routes_need_a_session_and_the_import_needs_an_admin(reg):
    assert client(None).get("/api/registry/maps").status_code == 401
    assert client(None).get("/api/registry/maps/acme").status_code == 401
    assert (
        client(False).post("/api/registry/maps/import", json={"file": make_file()}).status_code
        == 403
    )
    assert client(False).get("/api/registry/maps").json() == []


def test_the_import_route_defaults_to_a_dry_run_and_loads_on_request(reg):
    admin = client(True)
    dry = admin.post("/api/registry/maps/import", json={"file": make_file()})
    assert dry.status_code == 200 and dry.json()["dry_run"] is True
    assert admin.get("/api/registry/maps").json() == []
    loaded = admin.post("/api/registry/maps/import", json={"dry_run": False, "file": make_file()})
    assert loaded.status_code == 200 and loaded.json()["counts"]["jobs"]["total"] == 3
    member = client(False)
    assert [m["key"] for m in member.get("/api/registry/maps").json()] == ["acme"]
    assert member.get("/api/registry/maps/acme").json()["map"]["name"] == "Acme"
    assert member.get("/api/registry/maps/acme/jobs/j1").json()["job"]["title"] == "Send the Quote"
    assert member.get("/api/registry/maps/nope").status_code == 404
    assert member.get("/api/registry/maps/acme/jobs/nope").status_code == 404
    bad = admin.post(
        "/api/registry/maps/import", json={"dry_run": False, "file": {"map": {"key": "X Y"}}}
    )
    assert bad.status_code == 400


def test_migrations_apply_on_a_database_already_at_026(tmp_path):
    path = tmp_path / "r.db"
    RegistryDB(path=str(path)).close()
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM registry_schema_migrations WHERE version >= 27")
        for table in (
            "map_maps",
            "map_nodes",
            "map_roles",
            "map_variants",
            "map_raci",
            "map_refs",
            "map_work_links",
            "map_imports",
        ):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("ALTER TABLE registry_jev_calls DROP COLUMN after_first_ms")
        for column in ("started_at", "released_by", "release_count", "retry_at"):
            conn.execute(f"ALTER TABLE registry_ticket_assignments DROP COLUMN {column}")
        conn.execute("ALTER TABLE registry_workstation_pools DROP COLUMN ahead_read_at")
        conn.execute("ALTER TABLE registry_conflict_rechecks DROP COLUMN jev_candidates")
        conn.execute("ALTER TABLE roadmap_items DROP COLUMN file_proposed")
        conn.execute("ALTER TABLE roadmap_work_links DROP COLUMN linked_at")
        for column in ("brands_json",):
            conn.execute(f"ALTER TABLE roadmap_roadmaps DROP COLUMN {column}")
        for column in ("week_on", "uses", "sender", "sender_owner"):
            conn.execute(f"ALTER TABLE roadmap_proofs DROP COLUMN {column}")
        for column in ("measured_at", "sender", "sender_owner"):
            conn.execute(f"ALTER TABLE roadmap_measure_values DROP COLUMN {column}")
        for column in ("proof_brands", "proof_uses"):
            conn.execute(f"ALTER TABLE roadmap_briefs DROP COLUMN {column}")
        conn.execute("ALTER TABLE registry_agent_sessions DROP COLUMN roadmap_item")
        for column in ("file_proposed", "decided_question", "decided_result"):
            conn.execute(f"ALTER TABLE roadmap_milestones DROP COLUMN {column}")
        for column in ("note", "system_approved_by", "system_approved_at"):
            conn.execute(f"ALTER TABLE roadmap_briefs DROP COLUMN {column}")
        conn.execute("ALTER TABLE roadmap_initiatives DROP COLUMN file_measure_json")
        conn.execute("ALTER TABLE roadmap_user_tests DROP COLUMN recorded_by")
        conn.execute("ALTER TABLE registry_workstation_recovery_bindings DROP COLUMN machine_owner")
        for index in ("scope", "stale"):
            conn.execute(f"DROP INDEX registry_decisions_search_{index}")
        conn.execute("ALTER TABLE registry_decisions DROP COLUMN search_indexed_at")
        for table in ("decisions", "work", "concepts", "evidence", "documents"):
            conn.execute(f"ALTER TABLE registry_{table} DROP COLUMN scope_owner")
    db = RegistryDB(path=str(path))
    assert db.execute("SELECT COUNT(*) FROM map_maps") == [(0,)]
    assert db.execute("SELECT MAX(version) FROM registry_schema_migrations")[0][0] >= 28
    db.close()


def test_a_slash_in_a_name_does_not_merge_two_activities(reg):
    payload = make_file()
    payload["jobs"] = [
        {"id": "a", "process": "a/b", "activity": "c", "title": "One"},
        {"id": "b", "process": "a", "activity": "b/c", "title": "Two"},
    ]
    payload["groups"] = []
    load(reg, payload)
    data = pr.read_map(reg.db, "acme", DENIED)
    nodes = {n["id"]: n for n in data["nodes"]}
    activities = [n for n in nodes.values() if n["kind"] == "activity"]
    assert len(activities) == 2
    jobs = {n["ext_id"]: n for n in nodes.values() if n["kind"] == "job"}
    for job_id, process in (("a", "a/b"), ("b", "a")):
        assert nodes[nodes[jobs[job_id]["parent"]]["parent"]]["title"] == process


def test_the_brief_counts_the_whole_job_not_the_capped_lists(reg):
    load(reg)
    job = reg.db.execute("SELECT id FROM map_nodes WHERE ext_id = 'j1'")[0][0]
    cap = pm.MAX_JOB_WORK
    for i in range(cap + 1):
        key = f"cap-{i}"
        ticket(reg, key.upper())
        status = "Todo" if i == 0 else "Done"
        reg.db.execute(
            "UPDATE registry_work SET status_name = ?, updated_at = ? WHERE id = ?",
            (status, i, key),
        )
        reg.db.execute(
            "INSERT INTO map_work_links (id, map_id, node_id, work_id, state, created_at, updated_at) "
            "SELECT ?, map_id, id, ?, 'placed', 0, 0 FROM map_nodes WHERE id = ?",
            (f"l{i}", key, job),
        )
    one = pr.read_job(reg.db, "acme", "j1", DENIED)
    assert one["work_truncated"] is True
    assert len(one["work"]) == cap
    assert (
        one["work_total"]
        == reg.db.execute(
            "SELECT COUNT(*) FROM map_work_links WHERE node_id = ? AND state = 'placed'", [job]
        )[0][0]
    )
    assert one["work_total"] > cap
    assert one["agent_brief"]["open_work"] == 1
    data = pr.read_map(reg.db, "acme", DENIED)
    assert next(n for n in data["nodes"] if n["ext_id"] == "j1")["open_work"] == 1


def test_a_dry_run_counts_the_lines_of_a_job_the_file_drops(reg):
    ticket(reg, "ACM-12")
    load(reg)
    base = make_file()
    base["jobs"][2]["raci"] = [{"role": "Manager", "letter": "A"}]
    base["jobs"][2]["refs"] = [{"kind": "term", "title": "Callback", "url": ""}]
    load(reg, base)
    drop = make_file()
    drop["jobs"] = drop["jobs"][:2]
    before = snapshot(reg.db)
    dry = pm.import_map(reg.db, drop, actor="a", dry_run=True)
    assert dry["counts"]["raci"]["removed"] > 0 and dry["counts"]["refs"]["removed"] > 0
    assert snapshot(reg.db) == before
    done = pm.import_map(reg.db, drop, actor="a", dry_run=False)
    assert done["counts"]["raci"] == dry["counts"]["raci"]
    assert reg.db.execute(
        "SELECT COUNT(*) FROM map_raci WHERE node_id NOT IN (SELECT id FROM map_nodes)"
    ) == [(0,)]
    # A kept job keeps its lines.
    keep = make_file()
    keep["jobs"] = keep["jobs"][1:]
    pm.import_map(reg.db, keep, actor="a", dry_run=False)
    assert (
        reg.db.execute(
            "SELECT COUNT(*) FROM map_raci r JOIN map_nodes n ON n.id = r.node_id WHERE n.ext_id = 'j1'"
        )[0][0]
        > 0
    )
