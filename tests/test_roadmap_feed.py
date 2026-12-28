"""Proof of use and measured values sent to the Roadmap, on every database the
registry supports. The people, brands, dates and roadmap are made up."""

from __future__ import annotations

import asyncio
import itertools
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard.auth import AuthMiddleware, create_auth_router
from mira.dashboard.db import AppDatabase
from mira.registry import Actor, roadmap_feed
from mira.registry import roadmap_read as rr
from mira.registry.auth import mint_token
from mira.registry.model import Forbidden, NotFound, RegistryError
from tests.test_roadmap import NOW, at, client, load, reg, work  # noqa: F401
from tests.test_roadmap_write import LEADER, SPONSOR, call, edit, packet, review, roadmap_files

SECRET = "test-secret-of-adequate-length-123"
REPO = "example/repository"
CLAIMS = {"repos": ["example/*"]}
FEED = Actor("agent", "usage-feed")  # no owner and no session
BRANDS = ["North", "South", "East"]


@pytest.fixture
def road(reg):  # noqa: F811
    payloads = roadmap_files()
    payloads[1]["roadmap"]["brands"] = BRANDS
    load(reg, payloads)
    return reg


BATCH = itertools.count()


def send(road, name: str, records: list[dict], **more):
    args = {"roadmap": "library", "repo": REPO, "records": records, **more}
    args.setdefault("batch", f"b{next(BATCH)}")
    return roadmap_feed.call_tool(road, name, args, FEED, CLAIMS)


def use(brand: str, count: int, week: str = "2031-04-14", item: str = "cp-cards", **more):
    return {"item": item, "brand": brand, "week": week, "count": count, "source": "log", **more}


def proof(road, *records: dict):
    return send(road, "record_roadmap_proof", list(records))


def value(number: float, at_: str, initiative: str = "desk", source: str = "tally"):
    return {"initiative": initiative, "value": number, "at": at_, "source": source}


def values(road, *records: dict):
    return send(road, "record_roadmap_value", list(records))


def shipped(road, level: tuple[int, int] | None = (2, 5)) -> None:
    """``cp-cards`` shipped, its user test passed and, unless None, a level set."""
    if level:
        edit(road, LEADER, "cp-cards", 3, proof_brands=level[0], proof_uses=level[1])
    road.db.execute(
        "UPDATE roadmap_items SET shipped_at = ? WHERE item_key = ?",
        [at("2031-03-03"), "cp-cards"],
    )
    call(road, "record_user_test", LEADER, item="cp-cards", result="pass")


def state(road) -> dict:
    return packet(road, "cp-cards")["item"]


def shown(road) -> dict:
    return packet(road, "cp-cards")["parts"][7]["content"]


def test_a_week_counts_when_enough_brands_reach_the_uses_and_ages_out(road):
    shipped(road)
    assert proof(road, use("North", 5), use("south", 4)) == {
        "stored": 2,
        "unchanged": 0,
        "ignored": 0,
    }
    assert state(road)["state"] == "shipped"
    found = shown(road)
    assert (found["brands_passed"], found["brands_needed"], found["brands_total"]) == (1, 2, 3)
    assert found["brands_used"] == ["North", "South"]

    proof(road, use("South", 5))
    assert state(road)["state"] == "in_use"
    assert str(state(road)["last_proof"]) == "2031-04-20"
    NOW[0] = at("2031-05-20")  # 30 days on
    assert state(road)["state"] == "in_use"
    NOW[0] = at("2031-05-21")
    assert state(road)["state"] == "shipped"
    assert state(road)["stale"] is True


def test_a_late_record_is_dated_no_later_than_its_weeks_sunday(road):
    shipped(road, (1, 1))
    proof(road, use("North", 1, week="2031-03-03"))
    assert str(state(road)["last_proof"]) == "2031-03-09"


def test_a_resend_changes_nothing_and_a_new_count_replaces_the_old(road):
    shipped(road, (1, 5))
    proof(road, use("North", 5))
    NOW[0] = at("2031-04-25")
    assert proof(road, use("NORTH", 5))["unchanged"] == 1
    assert road.db.execute("SELECT COUNT(*) FROM roadmap_proofs")[0][0] == 1
    assert str(state(road)["last_proof"]) == "2031-04-20"
    assert proof(road, use("North", 0))["stored"] == 1
    assert state(road)["state"] == "shipped"


def test_sources_are_not_added_together(road):
    shipped(road, (1, 5))
    proof(road, use("North", 3), use("North", 3, source="other"))
    assert state(road)["state"] == "shipped"


def test_without_a_level_records_are_stored_and_none_counts(road):
    shipped(road, None)
    proof(road, use("North", 100))
    assert state(road)["state"] == "shipped"
    assert shown(road)["brands_needed"] is None
    assert shown(road)["brands_used"] == ["North"]
    edit(road, LEADER, "cp-cards", 3, proof_brands=1, proof_uses=100)
    assert state(road)["state"] == "in_use"  # worked out on read


def test_a_level_needs_both_numbers_within_the_brand_list_and_clears_approval(road):
    with pytest.raises(RegistryError, match="together"):
        edit(road, LEADER, "cp-cards", 3, proof_brands=1)
    with pytest.raises(RegistryError, match="roadmap's 3 brands"):
        edit(road, LEADER, "cp-cards", 3, proof_brands=4, proof_uses=1)
    edit(road, LEADER, "cp-cards", 3, result="Cards in use")
    review(road, SPONSOR, "cp-cards", "brief")
    stale = packet(road, "cp-cards")["parts"][2]["version"]
    edit(road, LEADER, "cp-cards", 3, proof_brands=1, proof_uses=1)
    assert state(road)["brief"] == "waiting"
    with pytest.raises(RegistryError, match="read it again"):
        call(
            road,
            "review_work_brief",
            LEADER,
            item="cp-cards",
            what="brief",
            verdict="approve",
            version=stale,
        )


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (use("West", 1), "not one of the roadmap's brands"),
        (use("North", 1, week="2031-04-15"), "Monday"),
        (use("North", 1, week="2031-04-21"), "has not started"),
        (use("North", -1), "0 or more"),
        (use("North", 1, item="nope"), "no item"),
    ],
)
def test_one_refused_record_stores_nothing(road, record, message):
    with pytest.raises((RegistryError, NotFound), match=message):
        proof(road, use("South", 1), record)
    assert road.db.execute("SELECT COUNT(*) FROM roadmap_proofs")[0][0] == 0


def test_the_latest_time_of_a_day_wins_and_a_load_keeps_it(road):
    assert values(road, value(70, "2031-04-04T10:00:00+12:00"))["stored"] == 1
    assert values(road, value(60, "2031-04-04T09:00:00+12:00"))["ignored"] == 1
    assert values(road, value(70, "2031-04-04T10:00:00+12:00"))["unchanged"] == 1
    payloads = roadmap_files()
    payloads[1]["roadmap"]["brands"] = BRANDS
    load(road, payloads)
    rows = road.db.execute("SELECT measured_value, origin, sender FROM roadmap_measure_values")
    assert [list(r) for r in rows] == [[70, "api", "usage-feed"]]


def test_a_value_reaches_the_target_verdict_and_met(road):
    shipped(road, (1, 1))
    proof(road, use("North", 1))
    assert state(road)["state"] == "in_use"
    values(road, value(100, "2031-04-18T10:00:00Z"))
    assert state(road)["state"] == "met"


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (value(1, "2031-04-04T10:00:00"), "offset"),
        (value(1, "2031-06-01T10:00:00Z"), "has passed"),
        (value(float("nan"), "2031-04-04T10:00:00Z"), "a number"),
        (value(1, "2031-04-04T10:00:00Z", initiative="lending"), "has no measure"),
    ],
)
def test_a_refused_value_stores_nothing(road, record, message):
    with pytest.raises(RegistryError, match=message):
        values(road, value(5, "2031-04-05T10:00:00Z"), record)
    assert road.db.execute("SELECT COUNT(*) FROM roadmap_measure_values")[0][0] == 1


@pytest.mark.parametrize(
    ("claims", "repo"),
    [
        (None, REPO),
        ({}, REPO),
        ({"repos": []}, REPO),
        (CLAIMS, "other/repository"),
        (CLAIMS, None),
    ],
)
def test_a_sender_needs_a_token_that_covers_the_named_repository(road, claims, repo):
    args = {"roadmap": "library", "repo": repo, "batch": "b", "records": [use("North", 1)]}
    with pytest.raises(Forbidden):
        roadmap_feed.call_tool(road, "record_roadmap_proof", args, FEED, claims)


def test_one_history_row_for_each_item_a_call_changed(road):
    proof(road, use("North", 1), use("South", 2))
    proof(road, use("North", 1), use("South", 2))
    rows = road.db.execute("SELECT action, person, agent, via, after_json FROM roadmap_events")
    assert len(rows) == 1
    assert list(rows[0][:4]) == ["proof of use", "usage-feed", "usage-feed", "agent"]
    assert len(json.loads(rows[0][4])) == 2


@pytest.fixture
def server(road, tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    monkeypatch.delenv("REGISTRY_JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    db = AppDatabase(url="", admin_password="admin-password-for-tests")
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(create_auth_router(db))
    from mira.registry import install

    install(app)
    return TestClient(app, base_url="https://testserver")


def bearer(**claims) -> dict:
    token = mint_token("agent", "usage-feed", model="m", ttl=60, key=SECRET, **claims)
    return {"Authorization": f"Bearer {token}"}


def test_the_routes_take_a_repository_token_without_a_dashboard_session(server):
    body = {"roadmap": "library", "repo": REPO, "batch": "one", "records": [use("North", 1)]}
    path = "/api/registry/roadmap-proof"
    assert server.post(path, json=body).status_code == 401
    assert server.post(path, json=body, headers=bearer()).status_code == 403
    scoped = bearer(repos=(REPO,))
    assert server.post(path, json=body, headers=scoped).json()["stored"] == 1
    assert (
        server.post(
            path, json={**body, "roadmap": "x", "batch": "three"}, headers=scoped
        ).status_code
        == 404
    )
    sent = {**body, "batch": "two", "records": [value(9, "2031-04-04T10:00:00Z")]}
    assert server.post("/api/registry/roadmap-values", json=sent, headers=scoped).status_code == 200
    plain = TestClient(server.app, base_url="http://kory-source.example.com")
    assert plain.post(path, json=body, headers=scoped).status_code == 403


def test_the_tools_are_served_over_mcp_to_a_repository_token(road):
    from mira.registry.mcp import TOOLS, handle_message

    assert {t["name"] for t in TOOLS} >= roadmap_feed.TOOL_NAMES
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "record_roadmap_proof",
            "arguments": {
                "roadmap": "library",
                "repo": REPO,
                "batch": "one",
                "records": [use("North", 1)],
            },
        },
    }
    actor = Actor("agent", "usage-feed", model="m")
    refused = asyncio.run(handle_message(message, actor, {"exp": 4e9}))
    assert refused["result"]["isError"] is True
    done = asyncio.run(handle_message(message, actor, {"exp": 4e9, "repos": [REPO]}))
    assert '"stored": 1' in done["result"]["content"][0]["text"].replace('":1', '": 1')


@pytest.mark.parametrize(
    "name,records",
    [
        ("record_roadmap_proof", [use("North", 5), use("north", 3)]),
        (
            "record_roadmap_value",
            [value(40, "2031-04-14T09:00:00+00:00"), value(41, "2031-04-14T09:00:00+00:00")],
        ),
    ],
)
def test_a_batch_that_names_a_record_twice_stores_nothing(road, name, records):
    table = "roadmap_proofs" if name == "record_roadmap_proof" else "roadmap_measure_values"
    before = road.db.execute(f"SELECT COUNT(*) FROM {table}")
    with pytest.raises(RegistryError, match=r"records\[1\] repeats"):
        send(road, name, records)
    assert road.db.execute(f"SELECT COUNT(*) FROM {table}") == before


def test_history_holds_only_what_was_stored_before_the_call(road):
    values(
        road,
        value(40, "2031-04-14T09:00:00+00:00"),
        value(41, "2031-04-14T10:00:00+00:00"),
    )
    held = road.db.execute(
        "SELECT before_json, after_json FROM roadmap_events WHERE action = 'measure value'"
    )
    assert [(json.loads(b), json.loads(a)) for b, a in held] == [({}, {"2031-04-14": 41.0})]


def test_a_needed_item_of_another_roadmap_keeps_its_own_brands(reg):  # noqa: F811
    payloads = roadmap_files()
    payloads[0]["roadmap"]["brands"] = ["West"]
    payloads[1]["roadmap"]["brands"] = BRANDS
    other = payloads[0]["initiatives"][0]["initiatives"][0]["items"][0]
    other["needs"] = [{"item": "library/cp-cards"}]
    load(reg, payloads)
    # The needing roadmap lists other brands than the one that owns cp-cards.
    needing = payloads[0]["roadmap"]["key"]
    shipped(reg, (1, 1))
    proof(reg, use("North", 1))

    def seen(roadmap: str, key: str) -> str:
        with reg.db.transaction(snapshot=True):
            return rr.View(reg.db, roadmap, reg.clock()).rm.state(key).state

    assert seen("library", "cp-cards") == "in_use"
    assert seen(needing, "library/cp-cards") == "in_use"


def test_a_brand_name_the_reader_may_not_see_is_hidden_in_the_list(reg):  # noqa: F811
    work(reg, "LIB-1", "Done")
    payloads = roadmap_files()
    payloads[1]["roadmap"]["brands"] = ["North", "LIB-1"]
    load(reg, payloads)
    reg.db.execute("UPDATE registry_work SET corpus_id = 'private'")
    api = client(reg)
    # The packet hides all of part 8; other pages hide only the listed free-text fields.
    path = "/api/registry/roadmaps/library/initiatives/desk"
    found = api.get(path)
    assert found.status_code == 200
    assert '["North","[hidden]"]' in found.text and "LIB-1" not in found.text


def test_a_shortened_brand_list_does_not_block_a_text_edit(road):
    edit(road, LEADER, "cp-cards", 3, proof_brands=3, proof_uses=1)
    road.db.execute("UPDATE roadmap_roadmaps SET brands_json = ?", [json.dumps(BRANDS[:2])])
    assert edit(road, LEADER, "cp-cards", 3, result="Staff use the cards")["changed"]
    with pytest.raises(RegistryError, match="more than"):
        edit(road, LEADER, "cp-cards", 3, proof_uses=2)


def test_clearing_a_level_that_was_never_set_changes_nothing(road):
    road.db.execute("DELETE FROM roadmap_briefs")
    assert not edit(road, LEADER, "cp-cards", 3, proof_brands=0, proof_uses=0)["changed"]
    assert road.db.execute("SELECT COUNT(*) FROM roadmap_briefs") == [(0,)]


def test_a_retry_cannot_undo_a_later_correction(road):
    shipped(road, (1, 5))
    send(road, "record_roadmap_proof", [use("North", 5)], batch="first")
    proof(road, use("North", 0))
    events = road.db.execute("SELECT COUNT(*) FROM roadmap_events")
    again = send(road, "record_roadmap_proof", [use("North", 5)], batch="first")
    assert again == {"stored": 0, "unchanged": 1, "ignored": 0}
    assert road.db.execute("SELECT uses FROM roadmap_proofs")[0][0] == 0
    assert road.db.execute("SELECT COUNT(*) FROM roadmap_events") == events
    with pytest.raises(RegistryError, match="already used"):
        send(road, "record_roadmap_proof", [use("North", 9)], batch="first")


def test_a_second_value_at_the_same_instant_is_refused(road):
    at_ = "2031-04-14T09:00:00+00:00"
    values(road, value(40, at_))
    assert values(road, value(40, at_))["unchanged"] == 1
    with pytest.raises(RegistryError, match="another value"):
        values(road, value(41, at_))
    assert road.db.execute("SELECT measured_value FROM roadmap_measure_values")[0][0] == 40


def test_names_that_hold_the_separator_keep_their_own_history_entry(road):
    road.db.execute("UPDATE roadmap_roadmaps SET brands_json = ''")
    week = ", week of 2031-04-14, "
    first = use("a", 1, source=f"b{week}c")
    second = use(f"a{week}b", 1, source="c")
    proof(road, first, second)
    [held] = road.db.execute("SELECT after_json FROM roadmap_events")
    assert len(json.loads(held[0])) == 2


@pytest.mark.parametrize("brand", ["x" * 201, "North [hidden]"])
def test_a_brand_the_feed_refuses_is_refused_at_load(reg, brand):  # noqa: F811
    payloads = roadmap_files()
    payloads[1]["roadmap"]["brands"] = [brand]
    with pytest.raises(RegistryError, match="at most 200"):
        load(reg, payloads)


def test_another_roadmaps_proof_ages_in_its_own_calendar(reg):  # noqa: F811
    payloads = roadmap_files()
    payloads[0]["roadmap"]["timezone"] = "Pacific/Pago_Pago"
    payloads[1]["roadmap"]["timezone"] = "Pacific/Kiritimati"
    other = payloads[0]["initiatives"][0]["initiatives"][0]["items"][0]
    other["needs"] = [{"item": "library/cp-cards"}]
    load(reg, payloads)
    needing = payloads[0]["roadmap"]["key"]
    shipped(reg, (1, 1))
    proof(reg, use("North", 1))
    # The week's proof is dated by the owner's calendar, a day ahead of the other.
    for day in ("2031-05-18", "2031-05-19", "2031-05-20", "2031-05-21"):
        with reg.db.transaction(snapshot=True):
            own = rr.View(reg.db, "library", at(day)).rm.state("cp-cards")
            seen = rr.View(reg.db, needing, at(day)).rm.state("library/cp-cards")
        assert (seen.state, seen.last_seen) == (own.state, own.last_seen), day


def test_a_history_entry_keeps_non_ascii_names_as_written(road):
    road.db.execute("UPDATE roadmap_roadmaps SET brands_json = ''")
    proof(road, use("Café", 1))
    [held] = road.db.execute("SELECT after_json FROM roadmap_events")
    assert any("Café" in name for name in json.loads(held[0]))
