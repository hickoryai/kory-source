"""HAI-16421: account headroom reports and the personal reserve.

Every account, name and number here is synthetic.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from mira.registry import worker_pool
from mira.registry import workstation_pool as wp
from mira.registry.agent_network import AgentNetwork, Notifier
from mira.registry.db import RegistryDB
from mira.registry.model import Actor, Forbidden
from tests.server_db import BACKENDS, fresh_database
from tests.test_agent_network import Clock
from tests.test_workstations import (  # noqa: F401 - fixtures
    OTHER,
    OWNER,
    REPO,
    box_token,
    boxes,
    checkin,
    directory,
    events,
    fast_stream,
    frames_until,
    open_box,
    people,
    ready,
    register_box,
    source,
)

READ_AT = 1_800_000_000


def report(**fields) -> dict:
    return {
        "version": 1,
        "read_at": READ_AT,
        "overall": {
            "session": {"percent": 33.5, "estimated": True},
            "week": {"percent": 61, "estimated": False},
        },
        "accounts": [
            {
                "provider": "claude",
                "id": "acct-1",
                "label": "Main account",
                "plan": "Max",
                "signed_in": True,
                "models": ["example-model-1"],
                "reserve": {"session": 10, "weekly": 20},
                "windows": [
                    {
                        "id": "session",
                        "label": "Session",
                        "percent": 42,
                        "window_minutes": 300,
                        "resets_at": READ_AT + 3600,
                        "scope": None,
                        "reserve_kind": "session",
                    }
                ],
            }
        ],
        **fields,
    }


def send(ws, headroom) -> dict:
    ws.send_json({"type": "checkin", "repositories": [{"key": REPO}], "headroom": headroom})
    return frames_until(ws, "checkin_result")


def pool(browser, box: dict):
    return browser.get(f"/api/registry/workstations/{box['workstation_id']}/pool")


def reserve(browser, box: dict, percent):
    return browser.put(
        f"/api/registry/workstations/{box['workstation_id']}/reserve", json={"percent": percent}
    )


@pytest.fixture
def box(source):  # noqa: F811
    return register_box(source, box_token(source))


# ── who may see and change it ───────────────────────────────────────────


def test_only_the_owner_and_administrators_read_the_accounts(source, people, box):  # noqa: F811
    with open_box(source, box_token(source), box) as ws:
        ready(ws)
        assert send(ws, report())["headroom"] == {"accepted": True}
    for who in ("owner", "admin"):
        body = pool(people[who], box).json()
        assert body["report"] == {**report(), "received_at": source.clock.now}
        assert (body["reserve_percent"], body["dedicated"]) == (50, False)
        listed = boxes(people[who])[box["workstation_id"]]
        assert (listed["can_manage"], listed["dedicated"]) == (True, False)
    assert pool(people["other"], box).status_code == 403
    assert boxes(people["other"])[box["workstation_id"]]["can_manage"] is False
    # Nobody gets account data or the reserve from the list.
    for browser in people.values():
        text = json.dumps(directory(browser))
        assert "acct-1" not in text and "Main account" not in text and "reserve" not in text


def test_only_the_owner_and_administrators_set_the_reserve(source, people, box):  # noqa: F811
    assert reserve(people["owner"], box, 0).json()["reserve_percent"] == 0
    assert reserve(people["admin"], box, 100).json()["reserve_percent"] == 100
    assert reserve(people["admin"], box, 100).status_code == 200  # no change, no audit row
    assert reserve(people["other"], box, 10).status_code == 403
    assert pool(people["owner"], box).json()["reserve_percent"] == 100
    changes = [
        (e["requester"], e["outcome"])
        for e in reversed(source.net.workstations.audit_log())
        if e["event"] == "reserve_changed"
    ]
    assert changes == [(OWNER, "50% to 0%"), ("admin", "0% to 100%")]


def test_an_unknown_workstation_and_a_bad_reserve_are_refused(source, people, box):  # noqa: F811
    unknown = {"workstation_id": "w-none"}
    assert pool(people["owner"], unknown).status_code == 404
    assert reserve(people["admin"], unknown, 10).status_code == 404
    for bad in (-1, 101):
        assert reserve(people["owner"], box, bad).status_code == 400
    for bad in (2.5, "20", True, None):
        assert reserve(people["owner"], box, bad).status_code == 422
    assert pool(people["owner"], box).json()["reserve_percent"] == 50
    assert events(source) == []


def test_a_dedicated_pool_has_no_reserve(source, people, box, monkeypatch):  # noqa: F811
    assert reserve(people["owner"], box, 30).status_code == 200
    monkeypatch.setenv(wp.DEDICATED_ENV, f" w-other , {box['workstation_id']},")
    refused = reserve(people["admin"], box, 10)
    assert refused.status_code == 400 and "dedicated" in refused.json()["detail"]
    body = pool(people["owner"], box).json()
    assert (body["dedicated"], body["reserve_percent"]) == (True, None)
    assert boxes(people["other"])[box["workstation_id"]]["dedicated"] is True


# ── the check-in ────────────────────────────────────────────────────────


def test_a_checkin_without_a_report_works_and_keeps_the_last_one(source, people, box):  # noqa: F811
    with open_box(source, box_token(source), box) as ws:
        ready(ws)
        assert "headroom" not in checkin(ws)
        assert pool(people["owner"], box).json()["report"] is None
        reserve(people["owner"], box, 30)
        send(ws, report())
        received = source.clock.now
        source.clock.now += 20
        assert "headroom" not in checkin(ws)
        body = pool(people["owner"], box).json()
        # A report never resets the reserve, and an absent one lets the last age.
        assert body["reserve_percent"] == 30
        assert body["report"]["received_at"] == received == body["now"] - 20


def test_a_refused_report_still_counts_as_a_checkin(source, people, box):  # noqa: F811
    with open_box(source, box_token(source), box) as ws:
        ready(ws)
        send(ws, report())
        good = pool(people["owner"], box).json()["report"]
        source.clock.now += 20
        bad = report()
        bad["accounts"][0]["windows"][0]["percent"] = "sensitive-value"
        reply = send(ws, bad)["headroom"]
        assert reply["accepted"] is False
        assert "headroom.accounts[0].windows[0].percent" in reply["error"]
        assert "sensitive-value" not in reply["error"]
        reply = send(ws, report(padding="x" * wp.MAX_REPORT_BYTES))["headroom"]
        assert reply["accepted"] is False and "larger than" in reply["error"]
        assert pool(people["owner"], box).json()["report"] == good
        listed = boxes(people["owner"])[box["workstation_id"]]
        assert (listed["status"], listed["last_seen_at"]) == ("online", source.clock.now)


# ── validation ──────────────────────────────────────────────────────────


def test_unknown_fields_never_reach_storage():
    dirty = report(token="secret-1")
    dirty["accounts"][0]["access_token"] = "secret-2"
    dirty["accounts"][0]["windows"][0]["raw"] = {"cookie": "secret-3"}
    dirty["accounts"][0]["reserve"]["note"] = "secret-4"
    dirty["overall"]["session"]["raw"] = "secret-5"
    assert wp.parse_report(dirty) == report()


def test_optional_fields_have_defaults():
    parsed = wp.parse_report(
        {
            "version": 1,
            "read_at": READ_AT,
            "accounts": [
                {
                    "provider": "codex",
                    "id": "a",
                    "signed_in": False,
                    "windows": [{"id": "w", "percent": 100.5}],
                }
            ],
        }
    )
    assert parsed["overall"] == {"session": None, "week": None}
    (account,) = parsed["accounts"]
    assert (account["label"], account["plan"], account["models"]) == ("a", "", [])
    assert account["reserve"] == {"session": 0, "weekly": 0}
    assert account["windows"][0] == {
        "id": "w",
        "label": "w",
        "percent": 100.5,
        "window_minutes": None,
        "resets_at": None,
        "scope": None,
        "reserve_kind": None,
    }


def _set(path: str, value):
    def change(body: dict) -> None:
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        for key in parents:
            body = body[key]
        body[last] = value

    return change


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_set("version", 2), "headroom.version"),
        (_set("version", True), "headroom.version"),
        (_set("read_at", None), "headroom.read_at"),
        (_set("read_at", READ_AT * 1000), "headroom.read_at"),
        (_set("read_at", float("nan")), "headroom.read_at"),
        (_set("overall", []), "headroom.overall"),
        (_set("overall.week.percent", -1), "headroom.overall.week.percent"),
        (_set("overall.week.percent", 10**400), "headroom.overall.week.percent"),
        (_set("overall.week.estimated", "yes"), "headroom.overall.week.estimated"),
        (_set("accounts", None), "headroom.accounts"),
        (_set("accounts", [1]), "headroom.accounts[0]"),
        (_set("accounts.0.provider", "Not A Provider"), "accounts[0].provider"),
        (_set("accounts.0.id", " "), "accounts[0].id"),
        (_set("accounts.0.label", "x" * 201), "accounts[0].label"),
        (_set("accounts.0.label", "\ud800"), "accounts[0].label"),
        (_set("accounts.0.signed_in", None), "accounts[0].signed_in"),
        (_set("accounts.0.models", ["m"] * 65), "accounts[0].models"),
        (_set("accounts.0.reserve.weekly", 101), "accounts[0].reserve.weekly"),
        (_set("accounts.0.windows.0.window_minutes", 0), "windows[0].window_minutes"),
        (_set("accounts.0.windows.0.reserve_kind", ["session"]), "windows[0].reserve_kind"),
    ],
)
def test_a_malformed_report_names_the_field(change, named):
    body = copy.deepcopy(report())
    change(body)
    with pytest.raises(wp.ReportRefused) as refused:
        wp.parse_report(body)
    assert named in str(refused.value)


def test_counts_and_duplicates_are_bounded():
    account = report()["accounts"][0]
    window = account["windows"][0]
    many = [{**account, "id": str(i), "windows": []} for i in range(wp.MAX_ACCOUNTS + 1)]
    windows = [{**window, "id": str(i)} for i in range(wp.MAX_WINDOWS + 1)]
    assert len(wp.parse_report(report(accounts=many[:-1]))["accounts"]) == wp.MAX_ACCOUNTS
    for accounts in (
        many,
        [account, account],
        [{**account, "windows": windows}],
        [{**account, "windows": [window, window]}],
    ):
        with pytest.raises(wp.ReportRefused):
            wp.parse_report(report(accounts=accounts))
    with pytest.raises(wp.ReportRefused, match="object"):
        wp.parse_report(None)


# ── every database ──────────────────────────────────────────────────────


@pytest.fixture(params=BACKENDS)
def database(request, tmp_path):
    if request.param == "sqlite":
        db = RegistryDB(path=str(tmp_path / "r.db"))
        yield db
        db.close()
        return
    with fresh_database(request.param) as url:
        db = RegistryDB(url=url)
        try:
            yield db
        finally:
            db.close()


def test_the_reserve_and_the_report_are_saved_on_every_database(database):
    clock = Clock()
    net = AgentNetwork(database, clock=clock, members=lambda: {OWNER, OTHER}, notifier=Notifier())
    service = net.workstations
    actor = Actor("agent", "relay-1", "example-model-1", owner=OWNER)
    opened = service.register(actor, {"name": "devbox"})
    wid = opened["workstation_id"]
    connection = service.connect(actor, wid, opened["secret"])["connection_id"]

    def saved() -> dict:
        return wp.pool(service, OWNER, is_admin=False, workstation_id=wid)

    def save(percent: int) -> None:
        wp.set_reserve(service, OWNER, is_admin=False, workstation_id=wid, percent=percent)

    save(20)
    assert (saved()["reserve_percent"], saved()["report"]) == (20, None)
    full = report()
    full["accounts"] = [
        {**full["accounts"][0], "id": f"acct-{i}", "label": "Büro ☕" * 20} for i in range(32)
    ]
    service.checkin(wid, connection, {"headroom": full})
    service.checkin(wid, connection, {"headroom": report(read_at=READ_AT + 0.5)})
    save(35)
    assert saved()["reserve_percent"] == 35
    assert saved()["report"] == {**report(read_at=READ_AT + 0.5), "received_at": clock.now}
    with pytest.raises(Forbidden):
        wp.pool(service, OTHER, is_admin=False, workstation_id=wid)


# ── a corrected clock ───────────────────────────────────────────────────


@pytest.fixture
def pooled(database):
    """One workstation: ``send`` a reading and get back what is saved."""
    clock = Clock()
    net = AgentNetwork(database, clock=clock, members=lambda: {OWNER}, notifier=Notifier())
    service = net.workstations
    actor = Actor("agent", "relay-1", "example-model-1", owner=OWNER)
    opened = service.register(actor, {"name": "devbox"})
    wid = opened["workstation_id"]
    connection = service.connect(actor, wid, opened["secret"])["connection_id"]

    def send(read_at: float, percent: float) -> dict:
        overall = {"session": {"percent": percent}, "week": None}
        reply = service.checkin(
            wid, connection, {"headroom": report(read_at=read_at, overall=overall)}
        )
        assert reply["headroom"] == {"accepted": True}
        saved = wp.pool(service, OWNER, is_admin=False, workstation_id=wid)["report"]
        # The remembered time stays on the server.
        assert set(saved) == {*report(), "received_at"}
        return saved

    def usable() -> bool:
        return worker_pool.load_boxes(service, [wid])[0].report is not None

    return SimpleNamespace(db=database, clock=clock, send=send, usable=usable)


def test_an_old_reading_stays_old_after_the_clock_is_corrected(pooled):
    ahead = pooled.clock.now + 600
    assert pooled.send(ahead, 5)["read_at"] == ahead
    pooled.clock.now += worker_pool.READING_FRESH_SECONDS + 20
    corrected = pooled.send(pooled.clock.now, 90)
    assert corrected["overall"]["session"]["percent"] == 90
    pooled.clock.now += 30
    assert pooled.send(ahead, 5) == corrected
    assert pooled.send(ahead - 1, 5) == corrected
    # A second correction does not forget the first date either.
    again = pooled.send(pooled.clock.now, 91)
    assert pooled.send(ahead, 5) == again
    # The refused reading does not keep the workstation in the pool.
    pooled.clock.now += worker_pool.READING_FRESH_SECONDS + 1
    assert pooled.send(ahead, 5) == again
    assert not pooled.usable()


def test_new_readings_are_saved_before_and_after_the_remembered_time(pooled):
    ahead = pooled.clock.now + 600
    pooled.send(ahead, 5)
    pooled.clock.now += 200
    pooled.send(pooled.clock.now, 90)
    # The clock runs ahead again, past the remembered time.
    pooled.clock.now += 30
    newer = pooled.send(ahead + 60, 40)
    assert (newer["read_at"], newer["received_at"]) == (ahead + 60, pooled.clock.now)
    # The server's clock passes it, and a normal reading counts.
    pooled.clock.now = ahead + 1000
    normal = pooled.send(pooled.clock.now, 50)
    assert (normal["read_at"], normal["received_at"]) == (pooled.clock.now, pooled.clock.now)
    assert pooled.usable()


def test_a_reading_saved_before_the_upgrade_is_remembered(pooled):
    ahead = pooled.clock.now + 600
    pooled.send(ahead, 5)
    # A row from before migration 037 has the column's default.
    pooled.db.execute("UPDATE registry_workstation_pools SET ahead_read_at = 0")
    pooled.clock.now += 200
    corrected = pooled.send(pooled.clock.now, 90)
    pooled.clock.now += 30
    assert pooled.send(ahead, 5) == corrected


@pytest.mark.parametrize("corrected_first", [True, False])
def test_a_slightly_fast_clock_keeps_reporting_after_a_far_ahead_reading(pooled, corrected_first):
    ahead = pooled.clock.now + 86400
    pooled.send(ahead, 5)
    if corrected_first:
        pooled.clock.now += 60
        pooled.send(pooled.clock.now, 20)
    for percent in range(30, 40):
        pooled.clock.now += 60
        saved = pooled.send(pooled.clock.now + 5, percent)
        assert saved["overall"]["session"]["percent"] == percent
        assert saved["received_at"] == pooled.clock.now
    assert pooled.usable()
    # The far-ahead reading is still refused.
    assert pooled.send(ahead, 5) == saved


@pytest.mark.parametrize("corrected_first", [True, False])
def test_the_clock_allowance_ends_at_its_limit(pooled, corrected_first):
    before = pooled.send(pooled.clock.now + 86400, 5)
    pooled.clock.now += 60
    if corrected_first:
        before = pooled.send(pooled.clock.now, 20)
    limit = pooled.clock.now + wp.CLOCK_ALLOWANCE_SECONDS
    assert pooled.send(limit + 1, 30) == before
    assert pooled.send(limit, 40)["read_at"] == limit
