"""The Roadmap's loader, read routes and snapshots, on every database the
registry supports. The companies, people, dates and tickets are made up."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from mira.registry import Actor, RegistryError, roadmap_import, roadmap_read, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from tests.server_db import BACKENDS, fresh_database

PERSON = Actor("human", "pat@example.com")
FIXTURES = Path(__file__).parent / "fixtures" / "roadmap"
TABLES = (
    "roadmaps",
    "initiatives",
    "items",
    "milestones",
    "needs",
    "work_links",
    "map_links",
    "measure_values",
    "conflict_notes",
    "imports",
)


def at(day: str) -> float:
    return (
        datetime.fromisoformat(f"{day}T12:00:00")
        .replace(tzinfo=ZoneInfo("Pacific/Auckland"))
        .timestamp()
    )


NOW = [at("2031-04-20")]


def files() -> list[dict]:
    # shared first: library needs one of its items.
    return [json.loads((FIXTURES / f"{n}.json").read_text()) for n in ("shared", "library")]


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path):
    NOW[0] = at("2031-04-20")

    def build(**kwargs):
        registry = Registry(RegistryDB(**kwargs), judge=None, clock=lambda: NOW[0])
        set_registry(registry)
        return registry

    if request.param == "sqlite":
        yield build(path=str(tmp_path / "r.db"))
    else:
        with fresh_database(request.param) as url:
            yield build(url=url)
    set_registry(None)


def load(reg, payloads=None, *, dry_run=False):
    return roadmap_import.load(
        reg.db, payloads or files(), actor="operator:test", dry_run=dry_run, now=reg.clock
    )


def count(reg, table: str) -> int:
    return reg.db.execute(f"SELECT COUNT(*) FROM roadmap_{table}")[0][0]


def row_id(reg, key: str) -> str:
    return reg.db.execute("SELECT id FROM roadmap_items WHERE item_key = ?", [key])[0][0]


def add(reg, table: str, **values) -> None:
    """A state fact, as a later write path would record it."""
    values = {"id": f"t_{table}_{values['item_id']}_{values.get('part', 0)}", **values}
    marks = ", ".join("?" for _ in values)
    reg.db.execute(
        f"INSERT INTO roadmap_{table} ({', '.join(values)}) VALUES ({marks})",
        list(values.values()),
    )


def facts(reg) -> None:
    """One item Building, one In use."""
    cards, shelf = row_id(reg, "cp-cards"), row_id(reg, "dl-shelf")
    reg.db.execute(
        "UPDATE roadmap_items SET shipped_at = ? WHERE id = ?", [at("2031-02-12"), cards]
    )
    add(reg, "user_tests", item_id=cards, result="pass", tested_at=at("2031-02-13"))
    add(reg, "proofs", item_id=cards, seen_at=at("2031-04-18"), met=1, used_by="2 shops")
    add(
        reg,
        "briefs",
        item_id=shelf,
        status="approved",
        result="One shelf list",
        drafted_at=at("2031-03-10"),
        approved_by="sam@example.com",
        approved_at=at("2031-03-20"),
    )
    talk = {"role": "lead", "planned_on": "2031-03-10", "held_on": "2031-03-11"}
    for part, content in (
        (1, {"conversations": [talk]}),
        (2, {"requirements": ["One list"], "approved_at": "2031-03-14"}),
        (5, {"repository": "example/widget", "ready_at": "2031-03-15"}),
    ):
        add(reg, "packet_parts", item_id=shelf, part=part, content_json=json.dumps(content))
    reg.db.execute("UPDATE roadmap_items SET proposed = 0 WHERE id = ?", [shelf])


def work(reg, key: str, status: str) -> None:
    asyncio.run(reg.put_work({"title": f"Ticket {key}", "scope": "org", "ticket": key}, PERSON))
    reg.db.execute("UPDATE registry_work SET status_name = ? WHERE id = ?", [status, key.lower()])


def test_a_dry_run_reports_and_writes_nothing(reg):
    reports = load(reg, dry_run=True)
    assert [r["roadmap"] for r in reports] == ["shared", "library"]
    assert reports[1]["counts"]["items"]["added"] == 8
    assert reports[1]["work_not_found"] == ["LIB-1", "LIB-2", "LIB-3"]
    assert reports[1]["map_jobs_not_found"] == ["library/j1"]
    assert [count(reg, t) for t in TABLES] == [0] * len(TABLES)


def test_a_second_load_changes_nothing(reg):
    load(reg)
    before = {t: count(reg, t) for t in TABLES}
    for report in load(reg):
        assert all(v == 0 for c in report["counts"].values() for v in c.values()), report
    assert {t: count(reg, t) for t in TABLES if t != "imports"} == {
        t: n for t, n in before.items() if t != "imports"
    }


def test_a_reload_moves_only_what_the_file_moved_and_keeps_facts(reg):
    load(reg)
    facts(reg)
    # The app moved a date and set an owner; the file has not changed them.
    reg.db.execute(
        "UPDATE roadmap_items SET due_on = '2031-02-24', owner = 'sam@example.com' "
        "WHERE item_key = 'cp-cards'"
    )
    load(reg)
    kept = reg.db.execute(
        "SELECT due_on, owner, shipped_at FROM roadmap_items WHERE item_key = 'cp-cards'"
    )[0]
    assert kept == ("2031-02-24", "sam@example.com", at("2031-02-12"))
    assert count(reg, "proofs") == 1

    changed = files()
    desk = changed[1]["initiatives"][0]["initiatives"][0]
    desk["items"][0]["date"] = "2031-03-14"
    desk["owner"] = "sam@example.com"
    report = load(reg, changed)[1]
    assert report["moved_dates"] == [{"item": "cp-cards", "from": "2031-02-24", "to": "2031-03-14"}]
    assert reg.db.execute("SELECT plan_on, due_on FROM roadmap_items WHERE item_key = 'cp-cards'")[
        0
    ] == ("2031-02-14", "2031-03-14")
    assert reg.db.execute("SELECT previous_owner, owner FROM roadmap_owner_history") == [
        ("pat@example.com", "sam@example.com")
    ]


def test_a_dropped_row_with_history_is_kept_and_reported(reg):
    load(reg)
    facts(reg)
    changed = files()
    desk = changed[1]["initiatives"][0]["initiatives"][0]
    desk["items"] = [i for i in desk["items"] if i["key"] not in ("cp-cards", "cp-weekend")]
    report = load(reg, changed)[1]
    assert report["kept_items"] == ["cp-cards"]
    assert report["counts"]["items"]["removed"] == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda f: f.update(format="other"), "format must be"),
        (lambda f: f["roadmap"].update(timezone="Mars/Base"), "time zone"),
        (
            lambda f: f["initiatives"][0].update(items=[{}]),
            "has no items and no measure",
        ),
        (
            lambda f: f["initiatives"][0]["initiatives"][1]["items"][0].update(date="June 1"),
            "must be a date",
        ),
        (
            lambda f: f["initiatives"][0]["initiatives"][1]["items"][0].update(
                needs=[{"item": "nowhere"}]
            ),
            "which is not loaded",
        ),
        (
            lambda f: f["initiatives"][0]["initiatives"][0]["items"][3].update(
                needs=[{"item": "dl-van"}]
            ),
            "needs cycle",
        ),
    ],
)
def test_a_refused_file_writes_nothing(reg, change, message):
    payloads = files()
    change(payloads[1])
    with pytest.raises(RegistryError, match=message):
        load(reg, payloads)
    assert count(reg, "items") == 0


def client(reg, *, signed_in=True):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def who(request: Request, call_next):
        if signed_in:
            user = {"id": 1, "username": "pat@example.com", "is_admin": False}
            request.state.user = type("U", (), user)()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_the_routes_return_the_fixture_roadmap(reg):
    work(reg, "LIB-1", "Done")
    work(reg, "LIB-3", "In Progress")
    load(reg)
    facts(reg)
    api = client(reg)

    def get(path: str) -> dict:
        response = api.get(f"/api/registry/roadmaps{path}")
        assert response.status_code == 200, (path, response.text)
        return response.json()

    assert [r["key"] for r in get("")] == ["library", "shared"]

    over = get("/library/overview")
    goals = over["answers"]["goals"]
    assert (goals["on_target"], goals["total"], goals["no_measure"]) == (1, 3, 2)
    assert (goals["measured"], goals["below"], goals["not_started"]) == (1, 0, 0)
    pace = over["answers"]["pace"]
    assert pace["total"] == sum(pace[k] for k in ("on_track", "behind", "off_track", "not_started"))
    assert over["answers"]["launch"] is None
    desk = over["groups"][0]["initiatives"][0]
    assert (desk["starts_on"], desk["ends_on"]) == ("2031-02-03", "2032-01-30")
    assert desk["track_rank"] >= 0
    months = over["year"]["months"]
    assert sum(m["due"] for m in months) == over["year"]["items"]
    assert over["year"]["used"][-1]["on"] == over["as_of"]
    assert {r["item_kind"] for r in over["needs_you"] if r.get("item")} <= {
        "checkpoint",
        "deliverable",
    }
    assert over["answers"]["next_milestone"]["key"] == "M1"
    assert [g["key"] for g in over["groups"]] == ["lending", "reach"]
    assert [i["key"] for i in over["groups"][0]["initiatives"]] == ["desk", "shelves"]
    assert [m["key"] for m in over["timeline"]] == ["M1", "M2"]
    assert over["changes"]["available"] is False
    assert {p["person"]["name"] for p in over["fleets"]} == {"Pat", "Sam"}
    assert over["needs_you"][0]["type"] == "Late"

    day = get("/library/today?person=pat@example.com&since=friday")
    assert {r["owner"]["id"] for r in day["needs_you"]} == {"pat@example.com"}

    page = get("/library/initiatives/desk")
    states = {i["key"]: i["state"] for i in page["items"]}
    assert states["cp-cards"] == "in_use"
    assert page["initiative"]["sponsor"]["id"] == "pat@example.com"
    assert page["initiative"]["company"] == {"key": "lending", "name": "Easy borrowing"}
    (value,) = page["initiative"]["measure"]["values"]
    assert (value["on"], value["value"]) == ("2031-04-04", 40.0)
    assert 0 < value["expected"] < 100
    assert page["neighbors"]["next"]["key"] == "shelves"
    assert page["initiative"]["map_jobs"] == [{"map": "library", "job": "j1", "title": None}]
    assert page["items"][0]["tickets"][0]["ticket"] == "LIB-1"

    found = get("/library/initiatives?filter=no_owner")
    assert [i["key"] for g in found["groups"] for i in g["initiatives"]] == ["shelves"]
    assert (found["counts"]["all"], found["counts"]["no_owner"]) == (3, 1)
    assert {o["id"]: o["count"] for o in found["owners"]} == {
        "pat@example.com": 1,
        "sam@example.com": 1,
    }

    own = get("/library/overview?person=sam@example.com")
    assert own["person"]["name"] == "Sam"
    assert [i["key"] for g in own["groups"] for i in g["initiatives"]] == ["rounds"]
    assert own["answers"]["goals"]["total"] == 1
    assert [p["person"]["id"] for p in own["fleets"]] == ["sam@example.com"]

    assert [m["key"] for m in get("/library/milestones")["milestones"]] == ["M1", "M2"]
    stone = get("/library/milestones/M1")
    assert [s["title"] for s in stone["journey"]] == ["A book is found", "A delivery is planned"]
    assert stone["critical_path"] == ["shared/dl-card", "dl-van"]

    packet = get("/library/items/dl-shelf/packet")
    assert [p["status"] for p in packet["parts"]] == ["ready"] * 5 + ["missing"] * 3
    assert packet["item"]["state"] == "briefed"
    assert [e["item"] for e in packet["unblocks"]] == ["dl-van"]
    assert packet["unblocks"][0]["initiative"]["key"] == "rounds"
    assert packet["journey_step"] == {"number": 1, "title": "A book is found"}
    assert packet["forecast"] == "2031-05-16"

    dates = get("/library/calendar?start=2031-04-04&end=2031-05-16")
    assert {i["key"] for i in dates["items"]} == {"cp-guide", "dl-shelf", "dl-van"}
    assert [m["key"] for m in dates["milestones"]] == ["M1"]

    graph = get("/library/graph?milestone=M1")
    outside = [n["key"] for n in graph["nodes"] if n["outside"]]
    assert outside == ["shared/dl-card"]
    assert {(e["from"], e["to"]) for e in graph["edges"]} == {
        ("dl-shelf", "dl-van"),
        ("shared/dl-card", "dl-van"),
    }

    people = {p["person"]["id"]: p for p in get("/library/team")["people"]}
    assert [i["key"] for i in people["pat@example.com"]["initiatives"]] == ["desk"]
    mine = get("/library/people/sam@example.com")
    assert [r["key"] for r in mine["rows"]] == ["rounds"]
    assert mine["next_item"]["key"] == "dl-van"
    assert mine["history"] is False
    assert [i["key"] for i in mine["next_items"]] == [
        i["key"] for i in mine["items"] if i["state"] not in ("in_use", "met")
    ][:5]
    assert len(mine["next_items"][0]["ready"]) == 5
    assert mine["next_items"][0]["next"]["text"]


def test_team_counts_briefs_due_soon_and_graph_counts_agents(reg, monkeypatch):
    work(reg, "LIB-1", "In Progress")
    load(reg)
    fake_agents(monkeypatch, SESSION)
    api = client(reg)

    def briefs() -> dict:
        team = api.get("/api/registry/roadmaps/library/team").json()
        return {p["person"]["id"]: p["briefs_to_write"] for p in team["people"]}

    before = briefs()
    reg.db.execute("UPDATE roadmap_items SET due_on = '2031-12-01' WHERE item_key = 'dl-van'")
    assert briefs()["sam@example.com"] == before["sam@example.com"] - 1

    reg.db.execute("UPDATE roadmap_items SET item_kind = 'deliverable' WHERE item_key = 'cp-cards'")
    nodes = api.get("/api/registry/roadmaps/library/graph").json()["nodes"]
    agents = {n["key"]: n["agents"] for n in nodes}
    assert agents["cp-cards"] == 1 and agents["dl-shelf"] == 0


def test_the_graph_has_a_box_for_every_step_of_the_deciding_path(reg):
    load(reg)
    # dl-holds needs cp-guide, which needs cp-cards: the path reaches past the direct need.
    # The other deliverables of M1 are shipped, so the path runs through dl-holds.
    reg.db.execute(
        "UPDATE roadmap_items SET shipped_at = ? WHERE item_key IN ('dl-van', 'dl-shelf')",
        [at("2031-04-01")],
    )
    reg.db.execute("DELETE FROM roadmap_needs WHERE target_item_id = ?", [row_id(reg, "dl-holds")])
    for number, (source, target) in enumerate([("cp-guide", "dl-holds"), ("cp-cards", "cp-guide")]):
        reg.db.execute(
            "INSERT INTO roadmap_needs (id, source_item_id, target_item_id) VALUES (?, ?, ?)",
            [f"t_need_{number}", row_id(reg, source), row_id(reg, target)],
        )
    graph = client(reg).get("/api/registry/roadmaps/library/graph?milestone=M1").json()
    path = graph["critical_path"]
    assert path == ["cp-cards", "cp-guide", "dl-holds"]
    assert set(path) <= {n["key"] for n in graph["nodes"]}
    assert set(zip(path, path[1:], strict=False)) <= {(e["from"], e["to"]) for e in graph["edges"]}


def test_a_box_shows_another_persons_agent_only_when_it_proved_the_box(reg, monkeypatch):
    work(reg, "LIB-1", "In Progress")
    load(reg)
    box = {"id": "w1", "name": "box", "owner": "sam@example.com", "capacity": None}
    named = {**SESSION, "id": "s2"}
    fake_agents(monkeypatch, {**SESSION, "workstation_id": "w1"}, named, boxes=[box])
    team = client(reg).get("/api/registry/roadmaps/library/team").json()
    seen = {p["person"]["id"]: [s["id"] for s in p["sessions"]] for p in team["people"]}
    assert seen["sam@example.com"] == ["s1"]
    assert seen["pat@example.com"] == ["s1", "s2"]


def test_work_in_progress_makes_a_briefed_item_building(reg):
    load(reg)
    facts(reg)
    shelf = reg.db.execute("SELECT id FROM roadmap_items WHERE item_key = 'dl-shelf'")[0][0]
    reg.db.execute(
        "INSERT INTO roadmap_work_links (id, item_id, work_id, origin) VALUES ('w', ?, 'lib-9', 'x')",
        [shelf],
    )
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert view.rm.state("dl-shelf").state == "briefed"
    work(reg, "LIB-9", "In Review")
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert view.rm.state("dl-shelf").state == "building"
    # A reload keeps a link it did not make.
    load(reg)
    assert reg.db.execute("SELECT 1 FROM roadmap_work_links WHERE work_id = 'lib-9'")


def test_hidden_work_still_counts_and_is_not_named(reg):
    work(reg, "LIB-1", "Done")
    load(reg)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private'")
    page = client(reg).get("/api/registry/roadmaps/library/initiatives/desk").json()
    assert page["items"][0]["tickets"] == []


def test_snapshots_answer_what_changed_since(reg):
    load(reg)
    NOW[0] = at("2031-04-17")  # a Thursday
    assert roadmap_read.write_snapshots(reg.db, NOW[0]) == 2
    roadmap_read.write_snapshots(reg.db, NOW[0])  # the same day replaces its rows
    assert count(reg, "snapshots") == 4
    facts(reg)
    NOW[0] = at("2031-04-20")
    view = roadmap_read.View(reg.db, "library", NOW[0])
    found = roadmap_read.changes(view, "friday")
    assert found["available"] and str(found["from"]) == "2031-04-17"
    by_item = {(r["type"], r.get("item")) for r in found["rows"]}
    assert ("In use", "cp-cards") in by_item
    assert ("Briefed", "dl-shelf") in by_item
    page = client(reg).get("/api/registry/roadmaps/library/initiatives/desk").json()
    assert [h["week"] for h in page["history"]] == ["2031-04-14"]


@pytest.mark.parametrize(
    ("today", "since", "day"),
    [
        ("2030-03-10", "friday", "2030-03-08"),  # Sunday
        ("2030-03-08", "friday", "2030-03-01"),  # Friday looks a week back
        ("2030-03-09", "friday", "2030-03-08"),
        ("2030-03-09", "yesterday", "2030-03-08"),
    ],
)
def test_the_day_changes_are_counted_from(today, since, day):
    found = roadmap_read.baseline_day(datetime.fromisoformat(today).date(), since)
    assert found.isoformat() == day


def test_the_routes_need_a_session_and_refuse_unknown_names(reg):
    load(reg)
    assert client(reg, signed_in=False).get("/api/registry/roadmaps").status_code == 401
    api = client(reg)
    for path, status in (
        ("/nope/overview", 404),
        ("/library/initiatives/nope", 404),
        ("/library/milestones/nope", 404),
        ("/library/items/nope/packet", 404),
        ("/library/graph?milestone=nope", 404),
        ("/library/people/nobody", 404),
        ("/library/today?since=monday", 400),
        ("/library/initiatives?filter=x", 400),
        ("/library/calendar?start=2031-03-02&end=2031-03-01", 400),
    ):
        assert api.get(f"/api/registry/roadmaps{path}").status_code == status, path


def test_the_command_needs_an_approved_operator(reg, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("REGISTRY_CORPUS_ACCESS_POLICY", raising=False)
    path = tmp_path / "library.json"
    path.write_text(json.dumps(copy.deepcopy(files()[0])))
    assert roadmap_import.main([str(path), "--dry-run"]) == 1
    assert "refused" in capsys.readouterr().out
    assert count(reg, "roadmaps") == 0


# ── edges of the loader, the read layer and the jobs ──────────────────


def one(reg, sql: str, *params):
    return reg.db.execute(sql, list(params))[0][0]


def view_of(reg, key="library"):
    return roadmap_read.View(reg.db, key, NOW[0])


def test_the_docs_example_is_loadable_and_uses_the_fixture_words():
    text = (Path(__file__).parents[1] / "docs" / "roadmap.md").read_text()
    example = json.loads(text.split("```json\n")[1].split("```")[0])
    found = roadmap_import.parse_file(example)
    titles = {i["title"] for data in map(roadmap_import.parse_file, files()) for i in data["items"]}
    assert {i["title"] for i in found["items"]} <= titles


def test_today_is_the_day_in_the_roadmaps_time_zone(reg):
    load(reg)
    NOW[0] = datetime.fromisoformat("2031-04-20T13:00:00+00:00").timestamp()
    assert view_of(reg).today.isoformat() == "2031-04-21"


def test_the_leader_comes_from_the_file(reg):
    load(reg)
    assert view_of(reg).rm.leader == "sam@example.com"
    changed = files()
    changed[1]["roadmap"]["leader"] = "nobody@example.com"
    with pytest.raises(RegistryError, match="roadmap.leader"):
        load(reg, changed)


def test_snapshot_totals_are_the_page_totals(reg):
    load(reg)
    view = view_of(reg)
    saved = roadmap_read.snapshot_data(view)["initiatives"]
    for key in view.rm.initiatives:
        assert saved[key]["counts"] == view.initiative(key, [], {}, None)["counts"], key


def test_a_load_committed_during_a_read_is_not_seen(reg, monkeypatch):
    load(reg)
    url, path = reg.db._url, reg.db._path
    other = RegistryDB(url=url) if url else RegistryDB(path=path)
    changed = files()
    changed[1]["initiatives"][0]["initiatives"].append(
        {
            "key": "late-hours",
            "name": "Late hours",
            "items": [{"key": "cp-lamps", "title": "Lamps fitted", "date": "2031-05-02"}],
        }
    )
    real = roadmap_read.View._item_rows
    wrote = []

    def writing(view, where, ids):
        if not wrote:  # initiatives are read; a second connection now adds one
            wrote.append(roadmap_import.load(other, changed, actor="operator:two", dry_run=False))
        return real(view, where, ids)

    monkeypatch.setattr(roadmap_read.View, "_item_rows", writing)
    response = client(reg).get("/api/registry/roadmaps/library/calendar")
    assert response.status_code == 200 and wrote
    assert "cp-lamps" not in response.text
    other.close()


def test_linked_tickets_are_read_with_one_query(reg, monkeypatch):
    work(reg, "LIB-1", "Done")
    work(reg, "LIB-2", "Done")
    load(reg)
    seen = []
    real = RegistryDB.execute

    def counting(db, sql, params=()):
        if "FROM registry_work w" in sql and "w.title" in sql:
            seen.append(sql)
        return real(db, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", counting)
    assert client(reg).get("/api/registry/roadmaps/library/initiatives/desk").status_code == 200
    assert len(seen) == 1


def test_a_need_across_roadmaps_shows_from_both_sides(reg):
    load(reg)
    api = client(reg)
    packet = api.get("/api/registry/roadmaps/shared/items/dl-card/packet").json()
    assert [e["item"] for e in packet["unblocks"]] == ["library/dl-van"]
    packet = api.get("/api/registry/roadmaps/library/items/dl-van/packet").json()
    assert "shared/dl-card" in [e["item"] for e in packet["needs"]]


def fake_agents(monkeypatch, *sessions, boxes=()):
    """The agent directory, returning more fields than the roadmap may pass on."""
    from mira.registry import agents_api

    class Network:
        workstations = SimpleNamespace(directory=lambda who, *, is_admin: list(boxes))

        def find(self, actor, filters):
            return {"items": [dict(s) for s in sessions]}

    monkeypatch.setattr(agents_api, "get_network", Network)


SESSION = {
    "id": "s1",
    "owner": "pat@example.com",
    "workstation": "box",
    "repo": "example/widget",
    "ticket": "LIB-1",
    "pr": "7",
    "task": "Cards for LIB-1",
    "client": "agent",
    "secret": "not for the roadmap",
}


def test_sessions_match_items_and_carry_only_listed_fields(reg, monkeypatch):
    work(reg, "LIB-1", "In Progress")
    load(reg)
    fake_agents(monkeypatch, SESSION)
    page = client(reg).get("/api/registry/roadmaps/library/initiatives/desk").json()
    [found] = page["sessions"]
    assert found["items"] == ["cp-cards"] and found["ticket"] == "LIB-1"
    assert "secret" not in found
    assert page["initiative"]["agents_working"] == 1


def decision(reg, ticket: str) -> str:
    body = {"kind": "decision", "title": f"About {ticket}", "body": "Use it.", "ticket": ticket}
    body |= {"scope": "org", "session": "s1", "branch": "main", "repo": "example/widget"}
    return asyncio.run(reg.put_object(body, PERSON))["object"]["id"]


def test_hidden_tickets_and_decisions_are_not_named_in_packets_or_sessions(reg, monkeypatch):
    work(reg, "LIB-1", "In Progress")
    work(reg, "LIB-2", "Done")
    load(reg)
    open_id, hidden_id = decision(reg, "LIB-2"), decision(reg, "LIB-2")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'private' WHERE id = ?", [hidden_id])
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private' WHERE id = 'lib-1'")
    shelf = row_id(reg, "dl-shelf")
    notes = f"After LIB-1 and LIB-2, per {hidden_id} and {open_id}, using SHA-256"
    for part, content in (
        (2, {"requirements": [notes], "ticket": "LIB-1"}),
        (5, {"decisions": [hidden_id, open_id], "ticket": "LIB-2"}),
    ):
        add(reg, "packet_parts", item_id=shelf, part=part, content_json=json.dumps(content))
    fake_agents(monkeypatch, SESSION)
    api = client(reg)

    parts = api.get("/api/registry/roadmaps/library/items/dl-shelf/packet").json()["parts"]
    assert parts[1]["content"] == {
        "requirements": [f"After [hidden] and LIB-2, per [hidden] and {open_id}, using SHA-256"],
        "ticket": "[hidden]",
    }
    assert parts[4]["content"] == {"decisions": ["[hidden]", open_id], "ticket": "LIB-2"}

    team = api.get("/api/registry/roadmaps/library/team").json()
    [found] = [s for p in team["people"] for s in p["sessions"]]
    assert (found["ticket"], found["pr"], found["task"]) == ("", "", "")
    assert found["items"] == ["cp-cards"]

    page = api.get("/api/registry/roadmaps/library/initiatives/desk").json()
    assert open_id in page["decisions"] and hidden_id not in page["decisions"]


def test_a_trial_run_creates_no_file_and_applies_no_migration(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with pytest.raises(RegistryError, match="do not exist yet"):
        roadmap_import._open_unchanged()
    assert not (tmp_path / "registry.db").exists()


@pytest.mark.parametrize("kind", ["postgres", "mysql"])
def test_a_trial_run_applies_no_migration_on_a_server(kind, monkeypatch):
    with fresh_database(kind) as url:
        monkeypatch.setenv("DATABASE_URL", url)
        with pytest.raises(RegistryError, match="do not exist yet"):
            roadmap_import._open_unchanged()
        db = RegistryDB(url=url, migrate_schema=False)
        with pytest.raises(Exception, match="registry_work"):
            db.execute("SELECT 1 FROM registry_work")
        db.close()


def test_a_reload_keeps_rows_something_else_wrote(reg):
    load(reg)
    van, weekend = row_id(reg, "dl-van"), row_id(reg, "cp-weekend")
    desk = one(reg, "SELECT id FROM roadmap_initiatives WHERE initiative_key = 'desk'")
    reg.db.execute(
        "UPDATE roadmap_measure_values SET measured_value = 55, origin = 'feed' "
        "WHERE initiative_id = ?",
        [desk],
    )
    add_note = "INSERT INTO roadmap_conflict_notes (id, item_id, note, origin) VALUES (?, ?, ?, ?)"
    reg.db.execute(add_note, ["n1", van, "a person wrote this", "person"])
    reg.db.execute(
        "INSERT INTO roadmap_work_links (id, item_id, work_id, origin) "
        "VALUES ('l1', ?, 'lib-9', 'person')",
        [weekend],
    )
    changed = files()
    desk_file = changed[1]["initiatives"][0]["initiatives"][0]
    desk_file["items"] = [i for i in desk_file["items"] if i["key"] != "cp-weekend"]
    report = load(reg, changed)[1]
    assert one(reg, "SELECT measured_value FROM roadmap_measure_values") == 55
    assert one(reg, "SELECT note FROM roadmap_conflict_notes WHERE item_id = ?", van)
    assert report["counts"]["values"]["kept"] == 1
    assert report["counts"]["conflicts"]["kept"] == 1
    assert report["kept_items"] == ["cp-weekend"]
    assert one(reg, "SELECT work_id FROM roadmap_work_links WHERE item_id = ?", weekend)
    # A dropped initiative keeps the values another source recorded, and so stays.
    changed[1]["initiatives"][0]["initiatives"].pop(0)
    changed[1]["initiatives"][1]["initiatives"][0]["items"][0]["needs"].pop(0)
    changed[1]["milestones"][0]["journey"][0]["items"] = ["dl-holds"]
    report = load(reg, changed)[1]
    assert "desk" in report["kept_initiatives"]
    assert one(reg, "SELECT measured_value FROM roadmap_measure_values") == 55


def test_dropping_a_needed_item_names_the_other_roadmaps_items(reg):
    load(reg)
    changed = files()
    changed[0]["initiatives"][0]["initiatives"][0]["items"] = []
    report = load(reg, changed[:1])[0]
    assert report["removed_needs"] == [{"item": "dl-card", "needed_by": "library/dl-van"}]


def test_owner_changes_and_milestone_moves_leave_history(reg):
    load(reg)
    changed = files()
    changed[1]["initiatives"][0]["initiatives"][0]["items"][0]["owner"] = "sam@example.com"
    changed[1]["milestones"][0]["date"] = "2031-05-23"
    report = load(reg, changed)[1]
    assert report["moved_dates"] == [{"milestone": "M1", "from": "2031-05-16", "to": "2031-05-23"}]
    assert reg.db.execute("SELECT previous_owner, owner FROM roadmap_owner_history") == [
        ("", "sam@example.com")
    ]
    assert reg.db.execute("SELECT from_on, to_on FROM roadmap_date_moves") == [
        ("2031-05-16", "2031-05-23")
    ]
    # A date moved elsewhere stays until the file's own date changes.
    reg.db.execute("UPDATE roadmap_milestones SET due_on = '2031-06-01' WHERE milestone_key = 'M1'")
    load(reg, changed)
    assert one(reg, "SELECT due_on FROM roadmap_milestones WHERE milestone_key = 'M1'") == (
        "2031-06-01"
    )


def test_a_load_waits_for_a_load_already_running(reg):
    url, path = reg.db._url, reg.db._path
    other = RegistryDB(url=url) if url else RegistryDB(path=path)
    done = threading.Event()
    thread = threading.Thread(target=lambda: (load(reg), done.set()))
    with other.transaction():
        if other.server:
            other.execute("SELECT pg_advisory_xact_lock(?)", (roadmap_import.LOCK_KEY,))
        thread.start()
        assert not done.wait(0.7)
    assert done.wait(30)
    thread.join()
    other.close()


def test_a_needs_cycle_across_two_roadmaps_is_refused(reg):
    load(reg)
    changed = files()
    changed[0]["initiatives"][0]["initiatives"][0]["items"][0]["needs"] = [
        {"item": "library/dl-van"}
    ]
    with pytest.raises(RegistryError, match="needs cycle"):
        load(reg, changed[:1])


def test_one_bad_roadmap_does_not_stop_the_others_snapshots(reg):
    load(reg)
    reg.db.execute("UPDATE roadmap_roadmaps SET timezone = 'No/Where' WHERE roadmap_key = 'shared'")
    assert roadmap_read.write_snapshots(reg.db, NOW[0]) == 1
    assert count(reg, "snapshots") == 2


def test_the_snapshot_job_runs_last_and_never_raises(monkeypatch):
    from mira import registry

    stages = re.findall(r'_stage\(\s*"(\w+)"', inspect.getsource(registry))
    assert stages[stages.index("sync_agent_rules") + 1] == "roadmap_snapshots"

    def broken(db, now):
        raise ValueError("no")

    monkeypatch.setattr(roadmap_read, "write_snapshots", broken)
    fake = type("R", (), {"db": None, "clock": staticmethod(lambda: 0.0)})()
    assert registry._roadmap_snapshots(fake) == 0


def test_changes_name_late_moved_and_newly_owned(reg):
    load(reg)
    NOW[0] = at("2031-04-03")  # cp-guide is due the next day
    roadmap_read.write_snapshots(reg.db, NOW[0])
    changed = files()
    desk = changed[1]["initiatives"][0]["initiatives"][0]
    desk["items"][2]["date"] = "2031-07-18"
    desk["owner"] = "sam@example.com"
    load(reg, changed)
    NOW[0] = at("2031-04-06")
    rows = roadmap_read.changes(view_of(reg), "friday")["rows"]
    found = {(r["type"], r.get("item") or r["initiative"]) for r in rows}
    assert {("Late", "cp-guide"), ("Date moved", "cp-weekend"), ("New owner", "desk")} <= found


def test_the_behind_filter_includes_off_track(reg):
    load(reg)
    view = view_of(reg)
    assert view.rm.track("desk").word == "Off track"
    found = roadmap_read.initiatives(view, {}, "behind", "")
    assert "desk" in [i["key"] for g in found["groups"] for i in g["initiatives"]]


def test_new_this_week_counts_only_what_due_in_use_counts(reg):
    load(reg)
    NOW[0] = at("2031-04-17")
    roadmap_read.write_snapshots(reg.db, NOW[0])
    facts(reg)
    early = row_id(reg, "cp-weekend")  # in use, though not due until July
    reg.db.execute(
        "UPDATE roadmap_items SET shipped_at = ? WHERE id = ?", [at("2031-04-18"), early]
    )
    add(reg, "user_tests", item_id=early, result="pass", tested_at=at("2031-04-18"))
    add(reg, "proofs", item_id=early, seen_at=at("2031-04-19"), met=1, used_by="1 shop")
    NOW[0] = at("2031-04-20")
    answer = client(reg).get("/api/registry/roadmaps/library/overview").json()["answers"]
    assert answer["due_in_use"]["in_use"] == 1
    assert answer["due_in_use"]["new_this_week"] == 1


def test_a_reload_removes_the_values_the_file_no_longer_lists(reg):
    load(reg)
    reg.db.execute(
        "INSERT INTO roadmap_measure_values (id, initiative_id, measured_on, measured_value, "
        "source, origin, recorded_at) SELECT 'rdv_feed', initiative_id, '2031-03-01', 10, "
        "'Feed', 'feed', recorded_at FROM roadmap_measure_values"
    )
    changed = files()
    desk = changed[1]["initiatives"][0]["initiatives"][0]
    desk["measure"]["values"] = [{"on": "2031-04-01", "value": 30}]
    report = load(reg, changed)[1]
    assert report["counts"]["values"] == {"added": 1, "changed": 0, "removed": 1, "kept": 1}
    stored = reg.db.execute("SELECT measured_on FROM roadmap_measure_values ORDER BY 1")
    assert [r[0] for r in stored] == ["2031-03-01", "2031-04-01"]
    del desk["measure"]["values"]
    assert load(reg, changed)[1]["counts"]["values"]["removed"] == 1
    assert count(reg, "measure_values") == 1  # the feed's value stays


@pytest.mark.parametrize("number", [float("nan"), float("inf"), -float("inf"), 10**400])
@pytest.mark.parametrize("field", ["start", "target", "value"])
def test_a_number_that_cannot_be_stored_is_refused(field, number):
    library = files()[1]
    measure = library["initiatives"][0]["initiatives"][0]["measure"]
    (measure["values"][0] if field == "value" else measure)[field] = number
    with pytest.raises(RegistryError, match="finite number"):
        roadmap_import.parse_file(library)


@pytest.mark.parametrize(("origin", "left"), [("file", 0), ("person", 1)])
def test_a_kept_item_loses_the_conflict_note_the_file_made(reg, origin, left):
    load(reg)
    holds = row_id(reg, "dl-holds")
    reg.db.execute(
        "UPDATE roadmap_conflict_notes SET origin = ? WHERE item_id = ?", [origin, holds]
    )
    reg.db.execute(
        "INSERT INTO roadmap_date_moves (id, subject_id, from_on, to_on, moved_by, moved_at) "
        "VALUES ('t_move', ?, '2031-08-01', '2031-09-01', 'operator:test', ?)",
        [holds, reg.clock()],
    )
    changed = files()
    for top in changed[1]["initiatives"]:
        for initiative in top.get("initiatives", []):
            initiative["items"] = [i for i in initiative["items"] if i["key"] != "dl-holds"]
    for milestone in changed[1]["milestones"]:
        for step in milestone.get("journey", []):
            step["items"] = [k for k in step.get("items", []) if k != "dl-holds"]
    changed[1]["conflicts"] = []
    report = load(reg, changed)[1]
    assert report["kept_items"] == ["dl-holds"]
    assert one(reg, "SELECT COUNT(*) FROM roadmap_conflict_notes WHERE item_id = ?", holds) == left


def without(payloads: list[dict], key: str) -> list[dict]:
    """``payloads`` with one library item gone from the plan."""
    changed = copy.deepcopy(payloads)
    for top in changed[1]["initiatives"]:
        for initiative in top.get("initiatives", []):
            initiative["items"] = [i for i in initiative.get("items", []) if i["key"] != key]
            for item in initiative["items"]:
                item["needs"] = [n for n in item.get("needs", []) if n["item"] != key]
    for milestone in changed[1]["milestones"]:
        for step in milestone.get("journey", []):
            step["items"] = [k for k in step.get("items", []) if k != key]
    changed[1]["conflicts"] = [c for c in changed[1].get("conflicts", []) if c["item"] != key]
    return changed


def test_a_dropped_item_with_history_leaves_the_plan_until_listed_again(reg):
    load(reg)
    moved = files()
    next(
        i
        for top in moved[1]["initiatives"]
        for ini in top.get("initiatives", [])
        for i in ini["items"]
        if i["key"] == "dl-shelf"
    )["date"] = "2031-03-01"
    load(reg, moved)
    assert "dl-shelf" in roadmap_read.View(reg.db, "library", NOW[0]).rm.items

    report = load(reg, without(moved, "dl-shelf"))[1]
    assert report["kept_items"] == ["dl-shelf"]
    assert one(reg, "SELECT dropped FROM roadmap_items WHERE item_key = 'dl-shelf'") == 1
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert "dl-shelf" not in view.rm.all_items
    assert "dl-shelf" not in [r.get("item") for r in view.rm.needs_you()]
    assert count(reg, "date_moves") >= 1 and row_id(reg, "dl-shelf")
    api = client(reg)
    assert api.get("/api/registry/roadmaps/library/items/dl-shelf/packet").status_code == 404
    for path in ("overview", "graph", "calendar", "initiatives/desk", "milestones/M1"):
        response = api.get(f"/api/registry/roadmaps/library/{path}")
        assert response.status_code == 200 and "dl-shelf" not in response.text, path

    again = load(reg, without(moved, "dl-shelf"))[1]
    assert again["kept_items"] == ["dl-shelf"]
    assert again["counts"]["items"]["changed"] == 0
    load(reg, moved)
    assert "dl-shelf" in roadmap_read.View(reg.db, "library", NOW[0]).rm.items


def test_hidden_ticket_keys_are_not_named_in_free_text(reg):
    work(reg, "LIB-1", "Done")
    changed = files()
    changed[1]["conflicts"][0]["text"] = "waits for LIB-1, then UTF-8"
    load(reg, changed)
    reg.db.execute("UPDATE roadmap_items SET exit_sentence = 'LIB-1' WHERE item_key = 'dl-holds'")
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private'")
    api = client(reg)
    for path in ("today", "overview"):
        rows = api.get(f"/api/registry/roadmaps/library/{path}").json()["needs_you"]
        [row] = [r for r in rows if r["type"] == "Conflict" and r["item"] == "dl-holds"]
        assert row["detail"] == "waits for [hidden], then UTF-8", path
    found = api.get("/api/registry/roadmaps/library/items/dl-holds/packet").json()["item"]
    assert found["exit"] == "[hidden]" and found["key"] == "dl-holds"


@pytest.mark.parametrize(("hidden", "task"), [(True, ""), (False, "LIB-2")])
def test_a_session_task_that_is_only_a_hidden_key_is_blank(reg, monkeypatch, hidden, task):
    work(reg, "LIB-1", "In Progress")
    work(reg, "LIB-2", "Done")
    load(reg)
    if hidden:
        reg.db.execute("UPDATE registry_work SET corpus_id = 'private' WHERE id = 'lib-2'")
    fake_agents(monkeypatch, SESSION | {"task": "LIB-2"})
    page = client(reg).get("/api/registry/roadmaps/library/initiatives/desk").json()
    assert [(s["ticket"], s["task"]) for s in page["sessions"]] == [("LIB-1", task)]


def test_a_need_through_another_roadmap_appears_once(reg):
    changed = files()
    card = next(
        i
        for ini in changed[0]["initiatives"]
        for i in ini.get("items", [])
        + [i for below in ini.get("initiatives", []) for i in below.get("items", [])]
        if i["key"] == "dl-card"
    )
    card["needs"] = [{"item": "library/dl-shelf"}]
    load(reg, changed)
    needs = roadmap_read.View(reg.db, "library", NOW[0]).rm.needs
    pairs = [(n.source, n.target) for n in needs]
    assert ("dl-shelf", "shared/dl-card") in pairs
    assert len(pairs) == len(set(pairs))


@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b", "\udfff"])
def test_text_that_cannot_be_stored_is_refused(bad):
    library = files()[1]
    library["roadmap"]["name"] = bad
    with pytest.raises(RegistryError, match="cannot be stored"):
        roadmap_import.parse_file(library)


def test_a_calendar_past_the_last_day_is_refused(reg):
    load(reg)
    response = client(reg).get("/api/registry/roadmaps/library/calendar?start=9999-12-31")
    assert response.status_code == 400


def without_initiative(payloads: list[dict], key: str) -> list[dict]:
    """``payloads`` with one library initiative and its items gone from the plan."""
    changed = copy.deepcopy(payloads)
    gone = []
    for top in changed[1]["initiatives"]:
        below = top.get("initiatives", [])
        gone += [i["key"] for ini in below if ini["key"] == key for i in ini.get("items", [])]
        top["initiatives"] = [ini for ini in below if ini["key"] != key]
    assert gone
    for item in gone:
        changed = without(changed, item)
    return changed


def test_a_kept_initiative_leaves_the_plan_until_listed_again(reg):
    load(reg)
    facts(reg)

    report = load(reg, without_initiative(files(), "desk"))[1]
    assert report["kept_initiatives"] == ["desk"]
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert "desk" not in view.rm.initiatives
    assert "desk" not in [r.get("initiative") for r in view.rm.needs_you()]
    api = client(reg)
    assert api.get("/api/registry/roadmaps/library/initiatives/desk").status_code == 404
    again = load(reg, without_initiative(files(), "desk"))[1]
    assert again["counts"]["initiatives"]["changed"] == 0

    load(reg)
    assert "desk" in roadmap_read.View(reg.db, "library", NOW[0]).rm.initiatives


def test_a_kept_milestone_leaves_the_plan_until_listed_again(reg):
    load(reg)
    reg.db.execute(
        "UPDATE roadmap_milestones SET decision_result = 'Go' WHERE milestone_key = 'M1'"
    )
    changed = files()
    changed[1]["milestones"] = [m for m in changed[1]["milestones"] if m["key"] != "M1"]
    for top in changed[1]["initiatives"]:
        for ini in top.get("initiatives", []):
            for item in ini["items"]:
                if item.get("milestone") == "M1":
                    del item["milestone"]

    report = load(reg, changed)[1]
    assert report["kept_milestones"] == ["M1"]
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert [m.key for m in view.rm.milestones] == ["M2"]
    assert view.rm.next_milestone().key == "M2"
    assert load(reg, changed)[1]["counts"]["milestones"]["changed"] == 0

    load(reg)
    assert [m.key for m in roadmap_read.View(reg.db, "library", NOW[0]).rm.milestones] == [
        "M1",
        "M2",
    ]


def test_the_roadmap_list_does_not_name_hidden_tickets(reg):
    work(reg, "LIB-1", "Done")
    changed = files()
    changed[1]["roadmap"]["name"] = "Libraries after LIB-1"
    load(reg, changed)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private'")
    names = {r["key"]: r["name"] for r in client(reg).get("/api/registry/roadmaps").json()}
    assert "LIB-1" not in names["library"] and names["library"].startswith("Libraries after")


def test_every_route_is_presented_through_a_read_only_connection():
    from mira.registry import roadmap_api
    from mira.registry.api import WorkPresentedRoute

    assert roadmap_api.router.routes
    assert all(isinstance(r, WorkPresentedRoute) for r in roadmap_api.router.routes)


def test_today_lists_what_is_due_after_the_week(reg):
    load(reg)
    view = roadmap_read.View(reg.db, "library", NOW[0])
    found = roadmap_read.today(view, "", "yesterday")
    soon = {i["key"] for i in found["next_7_days"]}
    horizon = view.today + timedelta(days=7)
    assert found["later"]
    assert all(i["date"] > horizon and i["key"] not in soon for i in found["later"])
    assert [i["date"] for i in found["later"]] == sorted(i["date"] for i in found["later"])


def test_before_the_start_the_overview_counts_what_must_be_settled(reg):
    load(reg)
    view = roadmap_read.View(reg.db, "library", datetime(2031, 1, 6, tzinfo=UTC).timestamp())
    launch = roadmap_read.overview(view, {})["answers"]["launch"]
    assert launch["days"] == 28
    assert launch["companies"] == 2
    assert launch["first_milestone"]["key"] == "M1"


def test_a_persons_changes_are_those_on_rows_they_own(reg, monkeypatch):
    load(reg)
    view = view_of(reg)
    person = view.rm.items[next(iter(view.rm.items))].initiative
    owner = view.rm.initiatives[person].owner
    rows = [
        {"type": "Late", "item": "a", "initiative": person, "owner": {"id": "someone-else"}},
        {"type": "Late", "item": "b", "initiative": "elsewhere", "owner": {"id": owner}},
    ]
    monkeypatch.setattr(roadmap_read, "changes", lambda *_: {"available": True, "rows": rows})
    monkeypatch.setattr(roadmap_read, "_groups", lambda *_: [])
    found = roadmap_read.overview(view, {}, owner)
    assert [r["item"] for r in found["changes"]["rows"]] == ["b"]


def test_past_days_are_read_once_and_count_what_was_in_use(reg, monkeypatch):
    load(reg)
    facts(reg)
    roadmap_read.write_snapshots(reg.db, at("2031-04-18"))
    view = roadmap_read.View(reg.db, "library", at("2031-04-20"))
    live = sum(1 for k in view.rm.items if view.rm.state(k).live)
    first = roadmap_read.year(view)["used"]
    assert [u["on"].isoformat() for u in first] == ["2031-04-18", "2031-04-20"]
    assert first[-1]["in_use"] == live

    def again(*_):
        raise AssertionError("parsed again")

    monkeypatch.setattr(roadmap_read.json, "loads", again)
    assert roadmap_read.year(view)["used"] == first


def test_a_cache_cleared_mid_read_loses_no_past_day(reg, monkeypatch):
    load(reg)
    facts(reg)
    roadmap_read.write_snapshots(reg.db, at("2031-04-18"))
    view = roadmap_read.View(reg.db, "library", at("2031-04-21"))
    roadmap_read.year(view)
    roadmap_read.write_snapshots(reg.db, at("2031-04-19"))
    execute = view.db.execute

    def clearing(sql, *args):
        if "data_json" in sql and "WHERE id IN" in sql:
            roadmap_read._USED.clear()
        return execute(sql, *args)

    monkeypatch.setattr(view.db, "execute", clearing)
    days = [u["on"].isoformat() for u in roadmap_read.year(view)["used"]]
    assert days == ["2031-04-18", "2031-04-19", "2031-04-21"]


def marks(reg) -> list:
    return [
        reg.db.execute("SELECT proposed FROM roadmap_items WHERE item_key = 'cp-weekend'")[0][0],
        reg.db.execute("SELECT proposed FROM roadmap_milestones WHERE milestone_key = 'M1'")[0][0],
    ]


def proposed_files(flag: bool) -> list[dict]:
    changed = files()
    for top in changed[1]["initiatives"]:
        for ini in top.get("initiatives", []):
            for item in ini["items"]:
                if item["key"] == "cp-weekend":
                    item["proposed"] = flag
    changed[1]["milestones"][0]["proposed"] = flag
    return changed


def clear_marks(reg) -> None:
    reg.db.execute("UPDATE roadmap_items SET proposed = 0 WHERE item_key = 'cp-weekend'")
    reg.db.execute("UPDATE roadmap_milestones SET proposed = 0 WHERE milestone_key = 'M1'")


def test_a_reload_leaves_a_proposed_mark_cleared_in_place(reg):
    load(reg, proposed_files(True))
    clear_marks(reg)
    counts = load(reg, proposed_files(True))[1]["counts"]
    assert marks(reg) == [0, 0]
    assert counts["items"]["changed"] == counts["milestones"]["changed"] == 0

    # The file's own flag still counts when it changes.
    load(reg, proposed_files(False))
    load(reg, proposed_files(True))
    assert marks(reg) == [1, 1]


def test_a_row_from_before_the_file_flag_was_stored_can_only_lose_its_mark(reg):
    load(reg, proposed_files(True))
    clear_marks(reg)
    for table in ("items", "milestones"):
        reg.db.execute(f"UPDATE roadmap_{table} SET file_proposed = -1")
    load(reg, proposed_files(True))
    assert marks(reg) == [0, 0]

    for table in ("items", "milestones"):
        reg.db.execute(f"UPDATE roadmap_{table} SET proposed = 1, file_proposed = -1")
    load(reg, proposed_files(False))
    assert marks(reg) == [0, 0]


@pytest.mark.parametrize("asked", [True, False], ids=["had_a_question", "had_none"])
def test_an_old_decision_result_does_not_settle_a_new_question(reg, asked):
    first = files()[1]["milestones"][0]["decision"]["question"] if asked else ""

    def shown(question: str) -> str:
        changed = files()
        changed[1]["milestones"][0]["decision"]["question"] = question
        load(reg, changed)
        return read()

    def record(result: str) -> None:
        reg.db.execute(
            "UPDATE roadmap_milestones SET decision_result = ? WHERE milestone_key = 'M1'",
            [result],
        )

    def read() -> str:
        view = roadmap_read.View(reg.db, "library", NOW[0])
        return next(m for m in view.rm.milestones if m.key == "M1").decision_result

    assert shown(first) == ""
    record("Go")
    assert shown(first) == "Go"
    assert shown("Buy a second van?") == ""
    assert shown("Buy a third van?") == ""
    stored = "SELECT decision_result FROM roadmap_milestones WHERE milestone_key = 'M1'"
    assert one(reg, stored) == ""
    assert shown(first) == "Go"

    # The same words answer a new question, and each question keeps its own.
    assert shown("Buy a second van?") == ""
    record("Go")
    assert read() == "Go"
    assert shown(first) == "Go"
    assert shown("Buy a second van?") == "Go"
    record("No")
    assert shown("Buy a third van?") == ""
    assert shown("Buy a second van?") == "No"


@pytest.mark.parametrize("table", ["items", "milestones"])
def test_a_proposed_flag_changed_under_a_moved_date_applies_once_it_returns(reg, table):
    key, row = {"items": ("item_key", "cp-weekend"), "milestones": ("milestone_key", "M1")}[table]
    where = f"FROM roadmap_{table} WHERE {key} = '{row}'"  # noqa: S608
    load(reg, proposed_files(True))
    due = one(reg, f"SELECT due_on {where}")  # noqa: S608
    move = f"UPDATE roadmap_{table} SET due_on = ? WHERE {key} = '{row}'"  # noqa: S608
    reg.db.execute(move, ["2031-12-31"])
    load(reg, proposed_files(False))
    assert one(reg, f"SELECT proposed {where}") == 1  # noqa: S608
    reg.db.execute(move, [due])
    load(reg, proposed_files(False))
    assert one(reg, f"SELECT proposed {where}") == 0  # noqa: S608


def test_tests_stored_at_the_same_time_read_in_one_order(reg):
    load(reg)
    cards = row_id(reg, "cp-cards")
    for results in (("fail", "pass"), ("pass", "fail")):
        reg.db.execute("DELETE FROM roadmap_user_tests")
        for i, result in enumerate(results):
            reg.db.execute(
                "INSERT INTO roadmap_user_tests (id, item_id, result, tested_at) "
                "VALUES (?, ?, ?, ?)",
                [f"t{i}", cards, result, at("2031-02-13")],
            )
        view = roadmap_read.View(reg.db, "library", NOW[0])
        assert [t.passed for t in view.rm.all_items["cp-cards"].tests] == [True, False]


def child_of(reg, parent: str, key: str, status: str, day: str) -> None:
    """A ticket filed under another on ``day``."""
    NOW[0] = at(day)
    work(reg, key, status)
    reg.link_work(parent.lower(), key.lower(), "parent_of", PERSON)
    NOW[0] = at("2031-04-20")


def steps(reg, key: str) -> dict:
    page = client(reg).get(f"/api/registry/roadmaps/library/items/{key}/packet")
    return page.json()["parts"][5]["content"]


def test_child_tickets_count_on_their_parents_item_unless_linked_elsewhere(reg):
    work(reg, "LIB-1", "Done")
    load(reg)
    child_of(reg, "LIB-1", "LIB-10", "Done", "2031-04-21")
    child_of(reg, "LIB-1", "LIB-11", "Backlog", "2031-04-22")
    child_of(reg, "LIB-11", "LIB-12", "In Review", "2031-04-23")
    child_of(reg, "LIB-1", "LIB-13", "Duplicate", "2031-04-24")
    # LIB-2 is linked to cp-guide: it and its child stay there.
    child_of(reg, "LIB-1", "LIB-2", "Todo", "2031-04-25")
    child_of(reg, "LIB-2", "LIB-20", "Todo", "2031-04-26")

    found = steps(reg, "cp-cards")
    assert [(t["ticket"], t["inherited_from"]) for t in found["tickets"]] == [
        ("LIB-1", None),
        ("LIB-13", "LIB-1"),
        ("LIB-12", "LIB-11"),
        ("LIB-11", "LIB-1"),
        ("LIB-10", "LIB-1"),
    ]
    assert found["counts"] == {"done": 2, "open": 2}
    assert [t["ticket"] for t in steps(reg, "cp-guide")["tickets"]] == ["LIB-2", "LIB-20"]
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert view.session_items({"ticket": "LIB-12"}) == {"cp-cards"}


def test_a_ticket_made_after_the_link_is_marked_added_later(reg):
    work(reg, "LIB-1", "Todo")
    child_of(reg, "LIB-1", "LIB-10", "Todo", "2031-04-19")
    load(reg)
    child_of(reg, "LIB-1", "LIB-11", "Todo", "2031-04-21")
    NOW[0] = at("2031-04-22")
    load(reg)  # keeps the time of the first link

    def marks() -> dict:
        return {t["ticket"]: t["added_later"] for t in steps(reg, "cp-cards")["tickets"]}

    assert marks() == {"LIB-1": False, "LIB-11": True, "LIB-10": False}
    # A link made before times were recorded marks nothing.
    reg.db.execute("UPDATE roadmap_work_links SET linked_at = 0")
    assert not any(marks().values())


def test_an_imported_ticket_with_no_source_time_is_not_marked(reg):
    work(reg, "LIB-1", "Todo")
    load(reg)
    child_of(reg, "LIB-1", "LIB-10", "Todo", "2031-04-21")
    reg.db.execute(
        "UPDATE registry_work SET source_system = 'mira_learned_rule', source_id = 'x' WHERE id = 'lib-10'"
    )
    assert [t["added_later"] for t in steps(reg, "cp-cards")["tickets"]] == [False, False]


def test_a_child_in_progress_makes_a_briefed_item_building(reg):
    load(reg)
    facts(reg)
    shelf = row_id(reg, "dl-shelf")
    work(reg, "LIB-9", "Todo")
    add(reg, "work_links", item_id=shelf, work_id="lib-9", origin="x")
    child_of(reg, "LIB-9", "LIB-90", "In Progress", "2031-04-20")
    view = roadmap_read.View(reg.db, "library", NOW[0])
    assert view.rm.state("dl-shelf").state == "building"


def test_a_reader_is_not_shown_or_counted_a_hidden_child(reg):
    work(reg, "LIB-1", "Done")
    load(reg)
    child_of(reg, "LIB-1", "LIB-10", "Todo", "2031-04-21")
    child_of(reg, "LIB-10", "LIB-11", "Done", "2031-04-22")
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private' WHERE id = 'lib-10'")
    found = steps(reg, "cp-cards")
    assert [(t["ticket"], t["inherited_from"]) for t in found["tickets"]] == [
        ("LIB-1", None),
        ("LIB-11", ""),
    ]
    assert found["counts"] == {"done": 2, "open": 0}


def context(reg, ticket: str, key: str = "library") -> dict:
    response = client(reg).get(f"/api/registry/roadmaps/{key}/decisions/{ticket}/context")
    assert response.status_code == 200, response.text
    return response.json()


NO_CONTEXT = {"steps": [], "sets_free": [], "more": 0}


def link(reg, item: str, ticket: str) -> None:
    add(reg, "work_links", item_id=row_id(reg, item), work_id=ticket, linked_at=0)


def test_a_decisions_ticket_names_every_layer_above_it_and_what_waits(reg):
    work(reg, "LIB-3", "In Progress")
    load(reg)
    link(reg, "dl-shelf", "lib-3")
    reg.db.execute("DELETE FROM roadmap_work_links WHERE item_id = ?", [row_id(reg, "dl-holds")])

    found = context(reg, "LIB-3")

    assert [(s["layer"], s["title"]) for s in found["steps"]] == [
        ("Company Initiative", "Easy borrowing"),
        ("Initiative", "Quick front desk"),
        ("Milestone", "Borrow at any branch"),
        ("Deliverable", "Shared shelf list"),
    ]
    assert found["sets_free"] == [{"key": "dl-van", "title": "Book van route"}]
    assert found["more"] == 0


def test_a_shipped_item_no_longer_waits(reg):
    work(reg, "LIB-4", "In Progress")
    load(reg)
    link(reg, "dl-shelf", "lib-4")
    reg.db.execute(
        "UPDATE roadmap_items SET shipped_at = ? WHERE id = ?",
        [at("2031-04-01"), row_id(reg, "dl-van")],
    )
    assert context(reg, "LIB-4")["sets_free"] == []


def test_an_item_without_a_milestone_has_no_milestone_layer(reg):
    work(reg, "LIB-1", "Done")
    load(reg)
    assert [s["layer"] for s in context(reg, "LIB-1")["steps"]] == [
        "Company Initiative",
        "Initiative",
        "Checkpoint",
    ]


def test_a_ticket_no_item_counts_has_no_layers(reg):
    work(reg, "LIB-9", "Done")
    load(reg)
    for ticket in ("LIB-9", "LIB-404", "not-a-ticket-at-all"):
        assert context(reg, ticket) == NO_CONTEXT


def test_a_hidden_ticket_reads_like_an_unrecorded_one(reg):
    work(reg, "LIB-1", "Done")
    load(reg)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private' WHERE id = 'lib-1'")
    assert context(reg, "LIB-1") == NO_CONTEXT


def test_a_child_ticket_sits_where_its_parent_does_unless_linked_itself(reg):
    work(reg, "LIB-1", "Done")
    load(reg)
    child_of(reg, "LIB-1", "LIB-7", "In Progress", "2031-04-10")
    assert context(reg, "LIB-7")["steps"][-1]["key"] == "cp-cards"

    link(reg, "dl-shelf", "lib-7")
    assert context(reg, "LIB-7")["steps"][-1]["key"] == "dl-shelf"


def test_several_tickets_are_answered_in_one_read(reg, monkeypatch):
    work(reg, "LIB-1", "Done")
    work(reg, "LIB-2", "Done")
    load(reg)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private' WHERE id = 'lib-2'")
    reads = []
    visible = roadmap_read._visible_tickets
    monkeypatch.setattr(
        roadmap_read, "_visible_tickets", lambda *a: reads.append(a[1]) or visible(*a)
    )

    response = client(reg).get(
        "/api/registry/roadmaps/library/decision-contexts",
        params={"ticket": ["LIB-1", "LIB-2", "LIB-404"]},
    )

    assert response.status_code == 200, response.text
    found = response.json()
    assert list(found) == ["LIB-1", "LIB-2", "LIB-404"]
    assert found["LIB-1"]["steps"][-1]["key"] == "cp-cards"
    assert found["LIB-2"] == found["LIB-404"] == NO_CONTEXT
    assert reads == [["lib-1", "lib-2", "lib-404"]]


def test_more_counts_each_item_behind_the_first_ones_once(reg, monkeypatch):
    work(reg, "LIB-5", "Done")
    load(reg)
    link(reg, "cp-cards", "lib-5")
    # cards -> guide -> weekend -> walk, and cards -> weekend as well.
    for source, target in (
        ("cp-cards", "cp-guide"),
        ("cp-guide", "cp-weekend"),
        ("cp-cards", "cp-weekend"),
        ("cp-weekend", "cp-walk"),
    ):
        reg.db.execute(
            "INSERT INTO roadmap_needs (id, source_item_id, target_item_id) VALUES (?, ?, ?)",
            [f"n_{source}_{target}", row_id(reg, source), row_id(reg, target)],
        )
    read_again = []  # item rows whose waiting items the walk asked the database for
    rows = roadmap_read._rows

    def spy(db, sql, ids, cols):
        if "FROM roadmap_needs n " in sql:
            read_again.extend(ids)
        return rows(db, sql, ids, cols)

    monkeypatch.setattr(roadmap_read, "_rows", spy)
    found = context(reg, "LIB-5")
    assert [i["key"] for i in found["sets_free"]] == ["cp-guide", "cp-weekend"]
    assert found["more"] == 1
    assert read_again == []  # one roadmap's chain is all in the view already


def test_more_counts_what_waits_past_another_roadmaps_first_items(reg):
    work(reg, "LIB-6", "Done")
    load(reg)
    link(reg, "dl-card", "lib-6")
    # The library's van needs the shared card; nothing shared loads what needs the van.
    for source, target in (("dl-van", "cp-rota"), ("cp-rota", "cp-walk")):
        reg.db.execute(
            "INSERT INTO roadmap_needs (id, source_item_id, target_item_id) VALUES (?, ?, ?)",
            [f"n_{source}_{target}", row_id(reg, source), row_id(reg, target)],
        )
    found = context(reg, "LIB-6", key="shared")
    assert [i["key"] for i in found["sets_free"]] == ["library/dl-van"]
    assert found["more"] == 2


def test_tickets_on_one_item_share_one_walk(reg, monkeypatch):
    work(reg, "LIB-1", "Done")
    load(reg)
    child_of(reg, "LIB-1", "LIB-7", "In Progress", "2031-04-10")
    child_of(reg, "LIB-1", "LIB-8", "In Progress", "2031-04-10")
    walked = []
    one = roadmap_read._decision_context
    monkeypatch.setattr(
        roadmap_read, "_decision_context", lambda *a: walked.append(a[1]) or one(*a)
    )

    found = (
        client(reg)
        .get(
            "/api/registry/roadmaps/library/decision-contexts",
            params={"ticket": ["LIB-1", "LIB-7", "LIB-8"]},
        )
        .json()
    )

    assert list(found) == ["LIB-1", "LIB-7", "LIB-8"]
    assert found["LIB-1"] == found["LIB-7"] == found["LIB-8"]
    assert found["LIB-1"]["steps"][-1]["key"] == "cp-cards"
    assert walked == ["cp-cards"]


@pytest.mark.parametrize("corpus_reader", [True, False])
def test_the_tool_and_the_route_answer_a_reader_the_same(reg, monkeypatch, corpus_reader):
    from mira.registry import mcp, roadmap_api, roadmap_tools
    from mira.registry.access import DENIED, AccessContext

    work(reg, "LIB-1", "Done")
    work(reg, "LIB-3", "In Progress")
    load(reg)
    link(reg, "dl-shelf", "lib-3")
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private' WHERE id = 'lib-1'")
    access = (
        AccessContext(principal="reader", purpose="read", corpus_ids=frozenset({"private"}))
        if corpus_reader
        else DENIED
    )
    monkeypatch.setattr(mcp, "context_for_actor", lambda actor: access)
    monkeypatch.setattr(roadmap_api, "_access", lambda request: access)
    tickets = ["LIB-1", "LIB-3", "LIB-404"]

    listed = [t["name"] for t in mcp.TOOLS if t["name"] in roadmap_tools.TOOL_NAMES]
    assert "get_roadmap_decision_contexts" in listed
    args = {"roadmap": "library", "tickets": tickets}
    actor = Actor("agent", "agent-1", owner="kim@example.com", session="sess-1")
    by_tool = asyncio.run(mcp.call_tool("get_roadmap_decision_contexts", args, actor))
    by_route = client(reg).get(
        "/api/registry/roadmaps/library/decision-contexts", params={"ticket": tickets}
    )

    assert by_route.status_code == 200, by_route.text
    assert by_tool == by_route.json()
    assert list(by_tool) == tickets
    assert bool(by_tool["LIB-1"]["steps"]) is corpus_reader
    assert by_tool["LIB-3"]["steps"]
    assert by_tool["LIB-404"] == NO_CONTEXT


@pytest.mark.parametrize("count", [0, roadmap_read.MAX_CONTEXT_TICKETS])
def test_a_ticket_list_up_to_the_cap_is_answered_whole(reg, count):
    from mira.registry import roadmap_tools
    from mira.registry.access import DENIED

    load(reg)
    tickets = [f"LIB-{n}" for n in range(1, count + 1)]
    args = {"roadmap": "library", "tickets": tickets}
    by_tool = roadmap_tools.call_tool(reg, "get_roadmap_decision_contexts", args, PERSON, DENIED)
    by_route = client(reg).get(
        "/api/registry/roadmaps/library/decision-contexts", params={"ticket": tickets}
    )

    assert by_route.status_code == 200, by_route.text
    assert list(by_tool) == list(by_route.json()) == tickets


@pytest.mark.parametrize("repeated", [False, True])
def test_a_ticket_list_over_the_cap_is_refused(reg, monkeypatch, repeated):
    from mira.registry import roadmap_tools
    from mira.registry.access import DENIED

    load(reg)
    cap = roadmap_read.MAX_CONTEXT_TICKETS
    tickets = ["LIB-1" if repeated else f"LIB-{n}" for n in range(1, cap + 2)]
    refusal = f"ask for at most {cap} tickets in one call; you sent {cap + 1}"
    web = client(reg)
    built = []
    monkeypatch.setattr(roadmap_read, "View", lambda *a: built.append(a))
    # An unknown roadmap gets the same refusal: the list is checked before anything is read.
    for key in ("library", "no-such-roadmap"):
        args = {"roadmap": key, "tickets": tickets}
        with pytest.raises(RegistryError, match=refusal):
            roadmap_tools.call_tool(reg, "get_roadmap_decision_contexts", args, PERSON, DENIED)
        by_route = web.get(
            f"/api/registry/roadmaps/{key}/decision-contexts", params={"ticket": tickets}
        )

        assert by_route.status_code == 400, by_route.text
        assert by_route.json() == {"detail": refusal}
    assert not built


@pytest.mark.parametrize("tickets", [None, "LIB-1", [1]])
def test_the_context_tool_takes_only_a_list_of_ticket_ids(reg, monkeypatch, tickets):
    from mira.registry import roadmap_tools
    from mira.registry.access import DENIED

    opened = []
    monkeypatch.setattr(reg, "work_reader", lambda: opened.append(True))
    args = {"roadmap": "no-such-roadmap", "tickets": tickets}
    with pytest.raises(RegistryError, match="list of ticket ids"):
        roadmap_tools.call_tool(reg, "get_roadmap_decision_contexts", args, PERSON, DENIED)
    assert not opened
