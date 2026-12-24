"""HAI-15930: the workstation directory, presence and remote start requests.

Every identity here is synthetic. Each test builds its own Source instance,
as ``test_agent_network`` does.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.websockets import WebSocketDisconnect

from mira.registry import set_registry, workstation_stream, workstations
from mira.registry.auth import STREAM_AUDIENCE, WORKSTATION_STREAM_AUDIENCE
from mira.registry.workstations import (
    ASSOCIATION_TTL_SECONDS,
    CHECKIN_INTERVAL_SECONDS,
    INACTIVE_AFTER_SECONDS,
    REGISTRATION_KEY_SECONDS,
    START_CLAIM_SECONDS,
    UNCONFIRMED_AFTER_SECONDS,
)
from tests.test_agent_network import (
    ADMIN_PASSWORD,
    SECRET_A,
    SECRET_B,
    Source,
    build_source,
    frames_until,
    register,
)

OWNER = "owner@example.com"
OTHER = "other@example.com"
REPO = "example/service"
PROMPT = "Please fix the importer. zebra-quartz-prompt"


@pytest.fixture(autouse=True)
def fast_stream(monkeypatch):
    monkeypatch.setattr(workstation_stream, "POLL_SECONDS", 0.02)


def wire_admins(src: Source) -> None:
    src.net.workstations.admins = lambda: {
        u.username for u in src.db.list_users() if u.is_admin and u.username in src.members
    }


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    src = build_source(tmp_path, monkeypatch, "a", SECRET_A)
    wire_admins(src)
    set_registry(src.reg)
    yield src
    set_registry(None)


def box_token(src: Source, owner: str = OWNER, sub: str = "relay-1") -> str:
    return src.token("agent", sub, owner=owner)


@pytest.fixture(scope="module")
def gateway_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def workstation_token(gateway_key, monkeypatch):
    public_key = gateway_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public_key.decode())

    def issue(box, **overrides):
        now = int(time.time())
        claims = {
            "kind": "agent",
            "sub": "relay-1",
            "model": "example-model-1",
            "owner": OWNER,
            "iat": now,
            "exp": now + 300,
            "aud": WORKSTATION_STREAM_AUDIENCE,
            "workstation": box["workstation_id"],
        }
        return jwt.encode({**claims, **overrides}, gateway_key, algorithm="RS256")

    return issue


def box_tool(src: Source, tok: str, arguments: dict) -> dict:
    """``register_workstation``; its ``name`` argument collides with ``Source.tool``'s."""
    reply = src.client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "register_workstation", "arguments": arguments},
        },
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]


def register_box(src: Source, tok: str, name: str = "devbox", **extra) -> dict:
    result = box_tool(src, tok, {"name": name, **extra})
    assert not result["isError"], result
    return result["structuredContent"]


def register_err(src: Source, tok: str, **arguments) -> str:
    result = box_tool(src, tok, arguments)
    assert result["isError"], result
    return result["content"][0]["text"]


def open_box(src: Source, tok: str, box: dict, secret: str | None = None):
    return src.client.websocket_connect(
        workstation_stream.STREAM_PATH,
        headers={
            "Authorization": f"Bearer {tok}",
            "X-Kory-Workstation": box["workstation_id"],
            "X-Kory-Workstation-Secret": box["secret"] if secret is None else secret,
        },
    )


def checkin(ws, repositories=None, capacity=None) -> dict:
    frame: dict = {
        "type": "checkin",
        "repositories": [{"key": REPO}] if repositories is None else repositories,
    }
    if capacity is not None:
        frame["capacity"] = capacity
    ws.send_json(frame)
    return frames_until(ws, "checkin_result")


def pass_time(src: Source, ws, seconds: float) -> dict:
    """Move the clock on while the workstation keeps checking in. Returns the last result.

    The stream polls all the time, and closes a connection whose last check-in is
    too old. After one long jump it can do so before the next check-in arrives.
    """
    while True:
        step = min(seconds, CHECKIN_INTERVAL_SECONDS)
        src.clock.now += step
        result = checkin(ws)
        seconds -= step
        if seconds <= 0:
            return result


def ready(ws) -> dict:
    frame = ws.receive_json()
    assert frame["type"] == "ready", frame
    return frame


def directory(browser) -> dict:
    reply = browser.get("/api/registry/agents")
    assert reply.status_code == 200, reply.text
    return reply.json()


def boxes(browser) -> dict[str, dict]:
    return {w["id"]: w for w in directory(browser)["workstations"]}


def submit(browser, box: dict, *, request_id: str = "ui-1", repository: str = REPO, message=PROMPT):
    return browser.post(
        f"/api/registry/workstations/{box['workstation_id']}/starts",
        json={"repository": repository, "message": message, "request_id": request_id},
    )


def start_status(browser, request_id: str):
    return browser.get(f"/api/registry/workstation-starts/{request_id}")


def eventually(check, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.02)


def claim(ws, request_id: str) -> dict:
    ws.send_json({"type": "claim", "request_id": request_id})
    return frames_until(ws, "claim_result")


def events(src: Source) -> list[tuple[str, str]]:
    return [(e["event"], e["code"]) for e in reversed(src.net.workstations.audit_log())]


@pytest.fixture
def people(source):
    """The owner, an unrelated member and the administrator, each signed in."""
    return {
        "owner": source.add_member(OWNER),
        "other": source.add_member(OTHER),
        "admin": source.login("admin", ADMIN_PASSWORD),
    }


# ── registration and identity ───────────────────────────────────────────


def test_a_workstation_registers_once_and_is_reused_after_a_restart(source, people):
    tok = box_token(source)
    first = register_box(source, tok)
    assert first["workstation_id"].startswith("w-") and first["secret"]
    assert first["owner"] == OWNER
    assert first["checkin_interval_seconds"] == 20 and first["inactive_after_seconds"] == 60

    # After a restart: the same row, a new name, and no secret returned again.
    again = register_box(
        source,
        box_token(source),
        name="devbox-renamed",
        workstation_id=first["workstation_id"],
        secret=first["secret"],
    )
    assert again["workstation_id"] == first["workstation_id"] and "secret" not in again
    listed = boxes(people["other"])
    assert [w["name"] for w in listed.values()] == ["devbox-renamed"]
    # Only a digest of the secret is stored.
    stored = source.reg.db.execute("SELECT secret_sha256 FROM registry_workstations")
    assert first["secret"] not in str(stored)


def test_two_workstations_with_one_name_stay_two_and_an_empty_one_is_listed(source, people):
    one = register_box(source, box_token(source), name="shared-name")
    two = register_box(source, box_token(source, OTHER, "relay-2"), name="shared-name")
    assert one["workstation_id"] != two["workstation_id"]
    listed = boxes(people["owner"])
    assert {w["name"] for w in listed.values()} == {"shared-name"} and len(listed) == 2
    assert listed[one["workstation_id"]]["owner"] == OWNER
    assert listed[two["workstation_id"]]["owner"] == OTHER
    # Never connected: listed, inactive, and no session anywhere.
    assert {w["status"] for w in listed.values()} == {"inactive"}
    assert directory(people["owner"])["items"] == []


KEY = "k" * 43
OTHER_KEY = "K" * 43


def box_count(src: Source) -> int:
    return src.reg.db.execute("SELECT COUNT(*) FROM registry_workstations")[0][0]


def test_a_retry_after_a_lost_reply_gets_the_same_workstation_and_secret(source, people):
    tok = box_token(source)
    lost = register_box(source, tok, registration_key=KEY)
    assert lost["registration"] == "created"
    before = source.reg.db.execute("SELECT * FROM registry_workstations")

    source.clock.now += 5
    retry = register_box(source, tok, name="renamed", registration_key=KEY)
    assert retry == {**lost, "registration": "resumed"}
    # The retry changed nothing, and one entry is listed.
    assert source.reg.db.execute("SELECT * FROM registry_workstations") == before
    assert list(boxes(people["owner"])) == [lost["workstation_id"]]
    with open_box(source, tok, retry) as ws:
        ready(ws)
    # Neither the key nor the secret is stored.
    stored = str(before) + str(
        source.reg.db.execute("SELECT * FROM registry_workstation_registration_keys")
    )
    assert KEY not in stored and lost["secret"] not in stored


def test_concurrent_first_calls_with_one_key_make_one_workstation(source):
    tok = box_token(source)
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(
            pool.map(lambda _: register_box(source, tok, registration_key=KEY), range(8))
        )
    assert len({(r["workstation_id"], r["secret"]) for r in replies}) == 1
    assert sorted(r["registration"] for r in replies) == ["created"] + ["resumed"] * 7
    assert box_count(source) == 1


def test_two_machines_with_one_name_and_their_own_keys_stay_two(source):
    tok = box_token(source)
    one = register_box(source, tok, name="shared-name", registration_key=KEY)
    two = register_box(source, tok, name="shared-name", registration_key=OTHER_KEY)
    assert one["workstation_id"] != two["workstation_id"] and one["secret"] != two["secret"]
    again = register_box(source, tok, name="shared-name", registration_key=OTHER_KEY)
    assert again["workstation_id"] == two["workstation_id"]
    # The name alone finds neither.
    assert register_box(source, tok, name="shared-name")["workstation_id"] not in {
        one["workstation_id"],
        two["workstation_id"],
    }


def test_another_person_with_the_same_key_gets_a_separate_workstation(source, people):
    mine = register_box(source, box_token(source), registration_key=KEY)
    theirs = register_box(source, box_token(source, OTHER, "relay-2"), registration_key=KEY)
    assert theirs["registration"] == "created" and theirs["owner"] == OTHER
    assert theirs["workstation_id"] != mine["workstation_id"]
    assert theirs["secret"] != mine["secret"]


def test_a_replay_after_connecting_gives_no_secret_and_keeps_the_connection(source):
    tok = box_token(source)
    box = register_box(source, tok, registration_key=KEY)
    with open_box(source, tok, box) as ws:
        ready(ws)
        replay = register_box(source, tok, registration_key=KEY)
        assert replay["registration"] == "closed" and "secret" not in replay
        assert replay["workstation_id"] == box["workstation_id"]
        assert checkin(ws)["type"] == "checkin_result"
        # A connection that went stale or dropped does not reopen the key.
        source.clock.now += INACTIVE_AFTER_SECONDS + 1
        assert "secret" not in register_box(source, tok, registration_key=KEY)
    eventually(lambda: not source.net.workstations._get(box["workstation_id"])["connection_id"])
    assert "secret" not in register_box(source, tok, registration_key=KEY)
    assert box_count(source) == 1
    # The original secret still works.
    with open_box(source, tok, box) as ws:
        ready(ws)


def test_an_old_key_names_the_workstation_without_its_secret(source):
    tok = box_token(source)
    box = register_box(source, tok, registration_key=KEY)
    source.clock.now += REGISTRATION_KEY_SECONDS - 1
    assert register_box(source, tok, registration_key=KEY)["secret"] == box["secret"]
    source.clock.now += 1
    late = register_box(source, tok, registration_key=KEY)
    assert late["registration"] == "closed" and "secret" not in late
    assert late["workstation_id"] == box["workstation_id"] and box_count(source) == 1


@pytest.mark.parametrize(
    "key", ["", "k" * 42, "k" * 129, "k" * 42 + " ", KEY + "\n", "k" * 42 + "é", 7, [KEY]]
)
def test_a_malformed_registration_key_is_refused(source, key):
    error = register_err(source, box_token(source), name="devbox", registration_key=key)
    assert "registration_key" in error and box_count(source) == 0


def test_callers_without_a_key_or_with_an_id_see_no_change(source):
    tok = box_token(source)
    plain = register_box(source, tok)
    assert "registration" not in plain
    assert register_box(source, tok, registration_key=None)["secret"]
    # With an id the key is ignored, even a malformed one.
    again = register_box(
        source,
        tok,
        workstation_id=plain["workstation_id"],
        secret=plain["secret"],
        registration_key="short",
    )
    assert again["workstation_id"] == plain["workstation_id"]
    assert "secret" not in again and "registration" not in again
    # A key does not stand in for the secret.
    keyed = register_box(source, tok, registration_key=KEY)
    refused = register_err(
        source,
        tok,
        name="devbox",
        workstation_id=keyed["workstation_id"],
        registration_key=KEY,
    )
    assert "wrong secret" in refused


def test_a_retry_works_at_the_workstation_limit_and_a_new_key_does_not(source, monkeypatch):
    monkeypatch.setattr(workstations, "MAX_WORKSTATIONS_PER_OWNER", 1)
    tok = box_token(source)
    box = register_box(source, tok, registration_key=KEY)
    assert register_box(source, tok, registration_key=KEY)["secret"] == box["secret"]
    error = register_err(source, tok, name="devbox", registration_key=OTHER_KEY)
    assert "too many workstations" in error


def test_a_forged_workstation_gets_nothing(source):
    tok = box_token(source)
    box = register_box(source, tok)
    wrong = register_err(source, tok, name="x", workstation_id=box["workstation_id"], secret="nope")
    unknown = register_err(source, tok, name="x", workstation_id="w-missing", secret=box["secret"])
    assert wrong == unknown == "unknown workstation or wrong secret"
    # The right secret under another person's token is still refused.
    thief = box_token(source, OTHER, "relay-9")
    assert "another person" in register_err(
        source,
        thief,
        name="x",
        workstation_id=box["workstation_id"],
        secret=box["secret"],
    )
    # A caller-supplied owner is ignored: the owner is the token's person.
    mine = register_box(source, thief, name="x", owner=OWNER)
    assert mine["owner"] == OTHER
    # A token that names no person cannot register a workstation.
    unowned = source.token("agent", "agent-without-owner")
    assert "identifies a person" in register_err(source, unowned, name="x")

    for bad_tok, secret in ((tok, "nope"), (thief, box["secret"])):
        with open_box(source, bad_tok, box, secret=secret) as ws:
            assert ws.receive_json()["type"] == "error"
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == workstation_stream.CLOSE_FORBIDDEN


def test_receive_only_and_repository_scoped_tokens_cannot_register_or_connect(source):
    tok = box_token(source)
    box = register_box(source, tok)
    scoped = source.token("agent", "relay-1", owner=OWNER, repos=["example/service"])
    assert "repository-scoped" in register_err(source, scoped, name="x")
    receive_only = source.token("agent", "relay-1", owner=OWNER, aud=STREAM_AUDIENCE)
    refused = source.client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "register_workstation", "arguments": {"name": "x"}},
        },
        headers={"Authorization": f"Bearer {receive_only}"},
    )
    assert refused.status_code == 403
    for bad in (scoped, receive_only, "not-a-token"):
        with pytest.raises(WebSocketDisconnect), open_box(source, bad, box) as ws:
            ws.receive_json()
    # The secret is not a token: alone it opens nothing.
    assert (
        source.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {box['secret']}"},
        ).status_code
        == 401
    )


def test_another_organization_knows_neither_the_token_nor_the_workstation(tmp_path, monkeypatch):
    a = build_source(tmp_path, monkeypatch, "a", SECRET_A)
    b = build_source(tmp_path, monkeypatch, "b", SECRET_B)

    def use(src: Source):
        monkeypatch.setenv("REGISTRY_JWT_SECRET", src.secret)
        set_registry(src.reg)

    try:
        use(a)
        box = register_box(a, box_token(a))
        use(b)
        # A's token is refused at B, and A's workstation does not exist there.
        with pytest.raises(WebSocketDisconnect), open_box(b, box_token(a), box) as ws:
            ws.receive_json()
        with open_box(b, box_token(b), box) as ws:
            assert ws.receive_json()["type"] == "error"
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == workstation_stream.CLOSE_FORBIDDEN
        assert b.net.workstations.directory("admin", is_admin=True) == []
    finally:
        set_registry(None)


def test_workstation_token_cannot_displace_a_connection_for_another_box(
    source, people, workstation_token
):
    tok = box_token(source)
    first = register_box(source, tok)
    second = register_box(source, tok, name="second")
    with open_box(source, workstation_token(second), second) as current:
        connection = ready(current)["connection_id"]
        checkin(current)
        request = submit(people["owner"], second).json()
        frames_until(current, "start_request")

        with (
            pytest.raises(WebSocketDisconnect) as closed,
            open_box(source, workstation_token(first), second),
        ):
            pytest.fail("a token for a different workstation completed the handshake")
        assert closed.value.code == 1008

        for bad_token, secret in (
            (workstation_token(second), "wrong-secret"),
            (workstation_token(second, owner=OTHER), second["secret"]),
        ):
            with open_box(source, bad_token, second, secret) as refused:
                assert refused.receive_json()["type"] == "error"
                with pytest.raises(WebSocketDisconnect) as closed:
                    refused.receive_json()
                assert closed.value.code == workstation_stream.CLOSE_FORBIDDEN

        assert source.net.workstations._get(second["workstation_id"])["connection_id"] == connection
        assert start_status(people["owner"], request["id"]).json()["status"] == "pending"
        assert claim(current, request["id"])["ok"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": [WORKSTATION_STREAM_AUDIENCE]},
        {"aud": [WORKSTATION_STREAM_AUDIENCE, STREAM_AUDIENCE]},
        {"aud": ""},
        {"aud": None},
        {"workstation": None},
        {"workstation": ["w-" + "a" * 32]},
        {"owner": None},
        {"owner": " "},
        {"owner": ["owner@example.com"]},
        {"kind": "human"},
        {"model": None},
        {"model": ["example-model-1"]},
        {"repos": []},
        {"session": ""},
        {"gateway_proof": None},
        {"decision_evidence_sha256": None},
        {"exp": []},
        {"exp": 0},
    ],
)
def test_invalid_workstation_tokens_fail_the_handshake(source, workstation_token, overrides):
    box = register_box(source, box_token(source))
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        open_box(source, workstation_token(box, **overrides), box),
    ):
        pytest.fail("an invalid workstation token completed the handshake")
    assert closed.value.code == 1008


def test_workstation_token_requires_the_configured_signing_key(
    source, workstation_token, monkeypatch
):
    box = register_box(source, box_token(source))
    token = workstation_token(box)
    foreign_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = foreign_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public_key.decode())
    with pytest.raises(WebSocketDisconnect) as closed, open_box(source, token, box):
        pytest.fail("a token signed by another organization's key completed the handshake")
    assert closed.value.code == 1008


def test_workstation_stream_expires_and_reconnects_with_a_fresh_token(
    source, workstation_token, monkeypatch
):
    box = register_box(source, box_token(source))
    expires_at = int(time.time()) + 60
    token = workstation_token(box, exp=expires_at)
    with open_box(source, token, box) as ws:
        original = ready(ws)["connection_id"]
        checkin(ws)
        with monkeypatch.context() as clock:
            clock.setattr(
                workstation_stream,
                "time",
                SimpleNamespace(time=lambda: expires_at, monotonic=time.monotonic),
            )
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == workstation_stream.CLOSE_TOKEN_EXPIRED
    with open_box(source, workstation_token(box), box) as ws:
        opened = ready(ws)
        assert opened["workstation_id"] == box["workstation_id"]
        assert opened["connection_id"] != original
        checkin(ws)


def test_workstation_token_cannot_use_mcp_messaging_merge_or_browser_starts(
    source, workstation_token
):
    ordinary = box_token(source)
    box = register_box(source, ordinary)
    agent = register(source, ordinary, session_id="agent-1")
    token = workstation_token(box)
    headers = {"Authorization": f"Bearer {token}"}
    reply = source.client.post(
        "/mcp",
        headers=headers,
        json=[
            {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool}}
            for i, tool in enumerate(
                (
                    "register_workstation",
                    "register_agent_session",
                    "send_agent_message",
                    "receive_agent_messages",
                    "ack_agent_message",
                )
            )
        ],
    )
    assert reply.status_code == 401
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        source.stream(token, "agent-1", agent["lease"]),
    ):
        pytest.fail("a workstation token opened the agent stream")
    assert closed.value.code == 1008
    reply = source.client.post("/api/registry/observe-merge", headers=headers, json={"repo": REPO})
    assert reply.status_code == 401

    with open_box(source, token, box) as ws:
        ready(ws)
        checkin(ws)
        reply = source.client.post(
            f"/api/registry/workstations/{box['workstation_id']}/starts",
            headers=headers,
            json={"repository": REPO, "message": PROMPT, "request_id": "ui-1"},
        )
        assert reply.status_code == 401
    assert events(source) == []


# ── presence ────────────────────────────────────────────────────────────


def test_presence_follows_checkins_on_the_servers_clock(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    wid = box["workstation_id"]
    with open_box(source, tok, box) as ws:
        opened = ready(ws)
        assert opened["checkin_interval_seconds"] == 20
        # The client's own clock claim is ignored; the server stamps the time.
        ws.send_json({"type": "checkin", "repositories": [], "at": 12345})
        frames_until(ws, "checkin_result")
        listed = boxes(people["owner"])[wid]
        assert (listed["status"], listed["connected"]) == ("online", True)
        assert listed["last_seen_at"] == source.clock.now

        # Two missed check-ins: still online. The third: inactive, still listed.
        seen = source.clock.now
        source.clock.now += INACTIVE_AFTER_SECONDS - 1
        assert boxes(people["owner"])[wid]["status"] == "online"
        source.clock.now += 2
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(50):
                ws.receive_json()
        assert closed.value.code == workstation_stream.CLOSE_CHECKIN_TIMEOUT
    listed = boxes(people["owner"])[wid]
    assert (listed["status"], listed["connected"]) == ("inactive", False)
    assert listed["last_seen_at"] == seen and not listed["can_start"]

    # Recovery: the same workstation, once.
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        listed = boxes(people["owner"])
        assert list(listed) == [wid] and listed[wid]["status"] == "online"


def test_an_abrupt_connection_loss_keeps_the_box_listed_and_blocks_starts(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
    # The socket is gone but three check-ins have not been missed yet.
    listed = eventually(
        lambda: (w := boxes(people["owner"])[box["workstation_id"]])["connected"] is False and w
    )
    assert listed["status"] == "online" and listed["start_blocked"] == "offline"
    reply = submit(people["owner"], box)
    assert reply.status_code == 409 and reply.json()["detail"]["code"] == "workstation_offline"


def test_a_newer_connection_replaces_the_older_one(source):
    tok = box_token(source)
    box = register_box(source, tok)
    with open_box(source, tok, box) as old:
        ready(old)
        with open_box(source, tok, box) as new:
            ready(new)
            with pytest.raises(WebSocketDisconnect) as closed:
                for _ in range(50):
                    old.receive_json()
            assert closed.value.code == workstation_stream.CLOSE_REPLACED
            # The replaced connection's exit does not disconnect its replacement.
            checkin(new)
            assert source.net.workstations.directory(OWNER, is_admin=False)[0]["connected"]


def test_an_agent_exit_only_affects_that_agent(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    wid = box["workstation_id"]
    agent = source.token("agent", "agent-1", owner=OWNER)
    with open_box(source, tok, box) as ws:
        association = ready(ws)["association"]["token"]
        checkin(ws)
        one = register(
            source,
            agent,
            session_id="one",
            workstation="devbox",
            workstation_association=association,
        )
        two = register(source, agent, session_id="two", workstation_association=association)
        assert one["workstation_id"] == two["workstation_id"] == wid
        found = {s["id"]: s for s in directory(people["owner"])["items"]}
        assert found["one"]["workstation_id"] == found["two"]["workstation_id"] == wid

        source.ok(agent, "close_agent_session", session_id="one", lease=one["lease"])
        seen = directory(people["owner"])
        assert [s["id"] for s in seen["items"]] == ["two"]
        assert boxes(people["owner"])[wid]["status"] == "online"
        # Both gone: the box stays listed, with nothing under it.
        source.ok(agent, "close_agent_session", session_id="two", lease=two["lease"])
        seen = directory(people["owner"])
        assert seen["items"] == [] and seen["workstations"][0]["status"] == "online"


# ── association ─────────────────────────────────────────────────────────


def test_only_a_valid_association_groups_a_session_under_a_workstation(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    wid = box["workstation_id"]
    agent = source.token("agent", "agent-1", owner=OWNER)
    with open_box(source, tok, box) as ws:
        association = ready(ws)["association"]
        assert association["expires_at"] == int(source.clock.now + ASSOCIATION_TTL_SECONDS)
        token = association["token"]

        # An older client: same reported name, no association. It registers and
        # is listed, but it is not verified as that workstation.
        legacy = register(source, agent, session_id="legacy", workstation="devbox")
        assert legacy["workstation_id"] == ""
        forged = token[:-4] + ("0000" if not token.endswith("0000") else "1111")
        for bad in (forged, "wsa1.w-missing.9999999999.00", "garbage", 7):
            got = register(source, agent, session_id="bad", workstation_association=bad)
            assert got["workstation_id"] == ""
        # A renewal that presents the association adopts the workstation.
        renewed = source.ok(
            agent,
            "renew_agent_session",
            session_id="legacy",
            lease=legacy["lease"],
            workstation_association=token,
        )
        assert renewed["workstation_id"] == wid
        # A later renewal without the field keeps it.
        kept = source.ok(agent, "renew_agent_session", session_id="legacy", lease=legacy["lease"])
        assert kept["workstation_id"] == wid
        # Each check-in issues a fresh token; an expired one verifies nothing.
        fresh = pass_time(source, ws, ASSOCIATION_TTL_SECONDS - 30)["association"]["token"]
        source.clock.now += 31
        assert (
            register(source, agent, session_id="late", workstation_association=token)[
                "workstation_id"
            ]
            == ""
        )
        assert (
            register(source, agent, session_id="late", workstation_association=fresh)[
                "workstation_id"
            ]
            == wid
        )


# ── start requests ──────────────────────────────────────────────────────


@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "workstation-only"])
def test_an_owner_starts_a_session_and_the_prompt_is_never_logged(
    source, people, caplog, workstation_token, scoped
):
    tok = box_token(source)
    box = register_box(source, tok)
    wid = box["workstation_id"]
    agent = source.token("agent", "agent-1", owner=OWNER)
    caplog.set_level(logging.DEBUG)
    with open_box(source, workstation_token(box) if scoped else tok, box) as ws:
        association = ready(ws)["association"]["token"]
        checkin(ws, capacity={"free": 2, "total": 4})
        mine = boxes(people["owner"])[wid]
        assert mine["can_start"] and mine["repositories"][0]["key"] == REPO
        assert mine["capacity"] == {"free": 2, "total": 4}

        reply = submit(people["owner"], box)
        assert reply.status_code == 200, reply.text
        request = reply.json()
        assert request["status"] == "pending" and "message" not in request
        assert request["expires_at"] == source.clock.now + START_CLAIM_SECONDS

        offer = frames_until(ws, "start_request")["request"]
        assert offer == {
            "id": request["id"],
            "repository": REPO,
            "requested_by": OWNER,
            "expires_at": request["expires_at"],
        }
        claimed = claim(ws, offer["id"])
        assert claimed["ok"] and claimed["request"]["message"] == PROMPT
        assert claimed["request"]["repository"] == REPO
        assert start_status(people["owner"], request["id"]).json()["status"] == "claimed"

        # The launched session names its request; before the outcome arrives
        # the requester can already see which session it is.
        launched = register(
            source,
            agent,
            session_id="launched",
            workstation_association=association,
            launch_request=offer["id"],
        )
        second = register(
            source,
            agent,
            session_id="a-session",
            workstation_association=association,
            launch_request=offer["id"],
        )
        assert second["launch_request"] == ""
        ws.send_json(
            {
                "type": "outcome",
                "request_id": offer["id"],
                "outcome": "started",
                "session_id": "a-session",
            }
        )
        assert "does not match" in frames_until(ws, "error")["error"]
        assert launched["launch_request"] == offer["id"]
        assert start_status(people["owner"], request["id"]).json()["session_id"] == "launched"

        ws.send_json(
            {
                "type": "outcome",
                "request_id": offer["id"],
                "outcome": "started",
                "session_id": "launched",
            }
        )
        assert frames_until(ws, "outcome_result")["status"] == "started"
        done = start_status(people["owner"], request["id"]).json()
        assert (done["status"], done["session_id"]) == ("started", "launched")
        # The first outcome is kept.
        ws.send_json({"type": "outcome", "request_id": offer["id"], "outcome": "failed"})
        assert frames_until(ws, "outcome_result")["status"] == "started"

    audit = source.net.workstations.audit_log()
    assert events(source) == [("submitted", ""), ("claimed", ""), ("started", "")]
    final = audit[0]
    assert (final["requester"], final["owner"], final["workstation_id"]) == (OWNER, OWNER, wid)
    assert (final["repository"], final["outcome"], final["session_id"]) == (
        REPO,
        "started",
        "launched",
    )
    # The prompt is gone from the database and was never logged.
    stored = source.reg.db.execute("SELECT * FROM registry_workstation_starts")
    assert "zebra-quartz-prompt" not in str(stored) and "zebra-quartz-prompt" not in str(audit)
    assert "zebra-quartz-prompt" not in caplog.text
    assert "workstation start audit: event=started" in caplog.text


def test_a_listed_only_session_is_grouped_and_its_start_follows_it_to_a_mailbox(
    source, people, monkeypatch
):
    from mira.registry import agent_network

    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 1)
    monkeypatch.setattr(agent_network, "FREE_ADDRESS_TARGET", 0)
    tok = box_token(source)
    box = register_box(source, tok)
    wid = box["workstation_id"]
    agent = source.token("agent", "agent-1", owner=OWNER)
    old = register(source, agent)
    source.ok(agent, "close_agent_session", session_id=old["session_id"], lease=old["lease"])
    with open_box(source, tok, box) as ws:
        association = ready(ws)["association"]["token"]
        checkin(ws, capacity={"free": 2, "total": 4})
        request = submit(people["owner"], box).json()
        offer = frames_until(ws, "start_request")["request"]
        claim(ws, offer["id"])
        listed = register(
            source, agent, workstation_association=association, launch_request=offer["id"]
        )
        address = listed["session_id"]
        assert address.startswith(agent_network.LISTED_PREFIX)
        assert (listed["workstation_id"], listed["launch_request"]) == (wid, offer["id"])
        rows = {i["id"]: i for i in directory(people["owner"])["items"]}
        assert rows[address]["workstation_id"] == wid
        assert rows[address]["messaging"] == "unavailable"
        assert start_status(people["owner"], request["id"]).json()["session_id"] == address
        ws.send_json(
            {
                "type": "outcome",
                "request_id": offer["id"],
                "outcome": "started",
                "session_id": address,
            }
        )
        assert frames_until(ws, "outcome_result")["status"] == "started"

        # A slot frees up: the next registration moves the session and its start.
        monkeypatch.setattr(agent_network, "FREE_ADDRESS_TARGET", 100)
        association = checkin(ws)["association"]["token"]
        moved = register(
            source,
            agent,
            session_id=address,
            workstation_association=association,
            launch_request=offer["id"],
        )
        assert moved["session_id"] != address and moved["messaging"] == "available"
        assert (moved["workstation_id"], moved["launch_request"]) == (wid, offer["id"])
        status = start_status(people["owner"], request["id"]).json()
        assert (status["status"], status["session_id"]) == ("started", moved["session_id"])


def test_only_the_owner_and_administrators_can_start(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    wid = box["workstation_id"]
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        # Every message permission there is gives the other member no start right.
        source.net.set_org_allows_all(True, by="admin")
        source.net.set_preferences(OWNER, allow_team=True, grants=[OTHER])
        theirs = boxes(people["other"])[wid]
        assert not theirs["can_start"] and theirs["start_blocked"] == "not_owner"
        assert theirs["repositories"] == [] and theirs["capacity"] is None
        refused = submit(people["other"], box)
        assert refused.status_code == 403 and refused.json()["detail"]["code"] == "forbidden"
        # A caller-supplied owner or requester changes nothing.
        forged = people["other"].post(
            f"/api/registry/workstations/{wid}/starts",
            json={
                "repository": REPO,
                "message": PROMPT,
                "request_id": "ui-forged",
                "owner": OTHER,
                "requester": OWNER,
            },
        )
        assert forged.status_code == 403
        assert events(source) == [("refused", "forbidden"), ("refused", "forbidden")]
        assert source.net.workstations.audit_log()[0]["requester"] == OTHER

        assert boxes(people["admin"])[wid]["can_start"]
        by_admin = submit(people["admin"], box, request_id="ui-admin")
        assert by_admin.status_code == 200 and by_admin.json()["requested_by"] == "admin"
        by_owner = submit(people["owner"], box, request_id="ui-owner")
        assert by_owner.status_code == 200
        # A request is visible to its requester and to administrators only.
        owner_request = by_owner.json()["id"]
        assert start_status(people["other"], owner_request).status_code == 404
        assert start_status(people["admin"], owner_request).status_code == 200
        assert start_status(people["owner"], owner_request).status_code == 200
    # Not signed in: no directory and no start.
    assert source.client.get("/api/registry/agents").status_code == 401
    assert submit(source.client, box).status_code == 401


def test_submission_errors_explain_the_repository_capacity_and_target(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    owner = people["owner"]

    def code(reply):
        return reply.status_code, reply.json()["detail"]["code"]

    missing = owner.post(
        "/api/registry/workstations/w-missing/starts",
        json={"repository": REPO, "message": PROMPT, "request_id": "ui-0"},
    )
    assert code(missing) == (404, "workstation_not_found")
    assert code(submit(owner, box)) == (409, "workstation_offline")
    with open_box(source, tok, box) as ws:
        ready(ws)
        # Connected, but nothing advertised until the first check-in.
        assert code(submit(owner, box)) == (400, "repository_unknown")
        checkin(
            ws,
            repositories=[
                {"key": REPO},
                {"key": "example/busy", "available": False, "reason": "No free checkout"},
            ],
            capacity={"free": 0, "total": 2},
        )
        assert code(submit(owner, box, repository="example/other")) == (400, "repository_unknown")
        busy = submit(owner, box, repository="example/busy")
        assert code(busy) == (409, "repository_unavailable")
        assert busy.json()["detail"]["message"] == "No free checkout"
        assert code(submit(owner, box)) == (409, "capacity_exhausted")
        assert code(submit(owner, box, message="   ")) == (400, "invalid_request")
        # Only a repository key is accepted: no path and no command.
        for bad in ("../../etc", "example/service; rm -rf /", "$(id)", ""):
            assert code(submit(owner, box, repository=bad)) == (400, "invalid_request")
        checkin(ws, capacity={"free": 1, "total": 2})
        assert submit(owner, box).status_code == 200
        # A malformed check-in is refused and changes nothing.
        ws.send_json({"type": "checkin", "repositories": [{"key": "bad key"}]})
        assert frames_until(ws, "error")["error"].startswith("a repository key")
        assert boxes(owner)[box["workstation_id"]]["repositories"][0]["key"] == REPO


def test_a_repeated_send_reconciles_one_request_and_never_launches_twice(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        first = submit(people["owner"], box).json()
        again = submit(people["owner"], box).json()
        assert again["id"] == first["id"]
        lookup = "client:" + first["request_id"]
        assert start_status(people["owner"], lookup).json() == first
        assert start_status(people["admin"], lookup).status_code == 404
        offer = frames_until(ws, "start_request")["request"]
        # A repeated claim on this connection returns the same request.
        assert claim(ws, offer["id"])["ok"] and claim(ws, offer["id"])["ok"]
        ws.send_json(
            {"type": "outcome", "request_id": offer["id"], "outcome": "started", "session_id": "s1"}
        )
        frames_until(ws, "outcome_result")
        # After it finished, the same Send still returns the same request.
        late = submit(people["owner"], box).json()
        assert (late["id"], late["status"], late["session_id"]) == (first["id"], "started", "s1")
        # No second offer was ever made.
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        count = source.reg.db.execute("SELECT COUNT(*) FROM registry_workstation_starts")[0][0]
        assert count == 1
        # The key cannot be reused for a different request, and is each person's own.
        reused = submit(people["owner"], box, message="Something else")
        assert reused.status_code == 409
        assert reused.json()["detail"]["code"] == "request_id_reused"
        other = submit(people["admin"], box)
        assert other.status_code == 200 and other.json()["id"] != first["id"]
        assert start_status(people["admin"], lookup).json()["id"] == other.json()["id"]
        assert start_status(people["owner"], lookup).json()["session_id"] == "s1"
    assert [e for e, _ in events(source)].count("claimed") == 1


def test_rights_are_checked_again_when_the_workstation_claims(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    source.add_member("second-admin@example.com", admin=True)
    second = source.login("second-admin@example.com", "member-password-for-tests")
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        by_admin = submit(second, box, request_id="ui-a").json()
        by_owner = submit(people["owner"], box, request_id="ui-b").json()
        frames_until(ws, "start_request")
        frames_until(ws, "start_request")
        # Access is revoked after submission and before the claim.
        source.members.discard("second-admin@example.com")
        source.members.discard(OWNER)
        for request in (by_admin, by_owner):
            refused = claim(ws, request["id"])
            assert (refused["ok"], refused["code"]) == (False, "forbidden")
            assert "request" not in refused
            stored = start_status(people["admin"], request["id"]).json()
            assert (stored["status"], stored["code"]) == ("failed", "forbidden")
    assert ("claim_refused", "forbidden") in events(source)
    assert "claimed" not in [e for e, _ in events(source)]


def test_unclaimed_requests_expire_on_disconnect_and_on_their_deadline(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    owner = people["owner"]
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        dropped = submit(owner, box, request_id="ui-dropped").json()
        frames_until(ws, "start_request")
    gone = eventually(
        lambda: (s := start_status(owner, dropped["id"]).json())["status"] == "expired" and s
    )
    assert gone["code"] == "disconnected"

    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        # The expired request is not offered to the new connection, and cannot be claimed.
        refused = claim(ws, dropped["id"])
        assert (refused["ok"], refused["code"]) == (False, "expired")
        slow = submit(owner, box, request_id="ui-slow").json()
        assert frames_until(ws, "start_request")["request"]["id"] == slow["id"]
        source.clock.now += START_CLAIM_SECONDS - 25
        checkin(ws)
        source.clock.now += 26
        checkin(ws)
        late = claim(ws, slow["id"])
        assert (late["ok"], late["code"]) == (False, "expired")
        stored = start_status(owner, slow["id"]).json()
        assert (stored["status"], stored["code"]) == ("expired", "not_claimed")
        # An outcome for a request that was never claimed is refused.
        ws.send_json(
            {"type": "outcome", "request_id": slow["id"], "outcome": "started", "session_id": "x"}
        )
        assert "not claimed" in frames_until(ws, "error")["error"]
    assert events(source).count(("expired", "disconnected")) == 1
    assert events(source).count(("expired", "not_claimed")) == 1


def test_a_lost_confirmation_is_reconciled_and_never_relaunched(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    owner = people["owner"]
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        request = submit(owner, box).json()
        frames_until(ws, "start_request")
        assert claim(ws, request["id"])["ok"]
    # The connection dropped before the outcome. The claimed request survives,
    # is listed for the next connection, and is never offered again.
    with open_box(source, tok, box) as ws:
        assert ready(ws)["awaiting_outcome"] == [request["id"]]
        checkin(ws)
        assert start_status(owner, request["id"]).json()["status"] == "claimed"
        # Sending again from the page reconciles the same request.
        assert submit(owner, box).json()["id"] == request["id"]
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        # No outcome for 15 minutes: not confirmed. Source does not send it again.
        pass_time(source, ws, UNCONFIRMED_AFTER_SECONDS + 1)
        stored = start_status(owner, request["id"]).json()
        assert (stored["status"], stored["code"]) == ("unconfirmed", "not_confirmed")
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        # A late outcome is still recorded: the session exists, the message failed.
        ws.send_json(
            {
                "type": "outcome",
                "request_id": request["id"],
                "outcome": "partial",
                "session_id": "s-late",
                "reason": "The session started but the first message was not delivered",
            }
        )
        assert frames_until(ws, "outcome_result")["status"] == "partial"
        stored = start_status(owner, request["id"]).json()
        assert (stored["status"], stored["code"], stored["session_id"]) == (
            "partial",
            "message_failed",
            "s-late",
        )
    assert [e for e, _ in events(source)] == ["submitted", "claimed", "unconfirmed", "partial"]


def test_a_workstation_reports_a_failed_launch_with_a_code(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    other_box = register_box(source, box_token(source, OTHER, "relay-2"), name="elsewhere")
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        request = submit(people["owner"], box).json()
        frames_until(ws, "start_request")
        claim(ws, request["id"])
        # Another workstation cannot claim or settle this one's request.
        with open_box(source, box_token(source, OTHER, "relay-2"), other_box) as intruder:
            ready(intruder)
            assert claim(intruder, request["id"])["code"] == "unknown_request"
            intruder.send_json(
                {"type": "outcome", "request_id": request["id"], "outcome": "failed"}
            )
            assert "no such start request" in frames_until(intruder, "error")["error"]
        ws.send_json(
            {
                "type": "outcome",
                "request_id": request["id"],
                "outcome": "failed",
                "code": "capacity_exhausted",
                "reason": "All checkouts are in use",
            }
        )
        assert frames_until(ws, "outcome_result")["status"] == "failed"
    stored = start_status(people["owner"], request["id"]).json()
    assert (stored["status"], stored["code"], stored["reason"], stored["session_id"]) == (
        "failed",
        "capacity_exhausted",
        "All checkouts are in use",
        "",
    )


def test_the_tool_is_listed_and_existing_registrations_need_no_new_field(source):
    tok = source.token("agent", "agent-1", owner=OWNER)
    listed = source.tool(tok, "find_agent_sessions")
    assert not listed["isError"]
    reg = register(source, tok, session_id="plain", workstation="devbox")
    assert reg["workstation_id"] == "" and reg["launch_request"] == ""
    row = source.ok(tok, "find_agent_sessions")["items"][0]
    assert (row["workstation"], row["workstation_id"]) == ("devbox", "")
    assert "register_workstation" in workstations.TOOL_NAMES


def test_cancel_during_connect_disconnects_the_committed_connection(source, monkeypatch):
    tok = box_token(source)
    box = register_box(source, tok)
    service = source.net.workstations
    original = service.connect
    committed = threading.Event()
    release = threading.Event()

    def connect(*args):
        opened = original(*args)
        committed.set()
        assert release.wait(5)
        return opened

    monkeypatch.setattr(service, "connect", connect)
    ws = AsyncMock()
    ws.headers = {
        "authorization": f"Bearer {tok}",
        "x-kory-workstation": box["workstation_id"],
        "x-kory-workstation-secret": box["secret"],
    }

    async def cancel():
        task = asyncio.create_task(workstation_stream.workstation_stream(ws))
        try:
            assert await asyncio.to_thread(committed.wait, 5)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert not service._get(box["workstation_id"])["connection_id"]


def test_admin_lookup_failure_leaves_the_stream_and_pending_requests_intact(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    service = source.net.workstations

    def unavailable():
        raise RuntimeError("database unavailable")

    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        ids = [
            submit(people["owner"], box, request_id=key).json()["id"] for key in ("first", "second")
        ]
        service.admins = unavailable
        ws.send_json({"type": "claim", "request_id": ids[0]})
        assert "retry" in frames_until(ws, "error")["error"]
        assert all(service._get_request(i)["status"] == "pending" for i in ids)
        wire_admins(source)
        for i in ids:
            assert claim(ws, i)["ok"]


@pytest.mark.parametrize("stream", [True, False])
def test_claim_expires_without_a_browser(source, people, monkeypatch, stream):
    tok = box_token(source)
    box = register_box(source, tok)
    service = source.net.workstations
    # One poll reads the clock more than once. A jump between two reads closes the
    # silent stream before the claim is overdue, and then nothing expires it.
    between_polls = threading.Lock()
    stream_poll = service.stream_poll

    def whole_poll(*args):
        with between_polls:
            return stream_poll(*args)

    monkeypatch.setattr(service, "stream_poll", whole_poll)
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        rid = submit(people["owner"], box).json()["id"]
        assert claim(ws, rid)["ok"]
        if stream:
            with between_polls:
                source.clock.now += UNCONFIRMED_AFTER_SECONDS + 1
            eventually(lambda: service._get_request(rid)["status"] == "unconfirmed")
    if not stream:
        source.clock.now += UNCONFIRMED_AFTER_SECONDS + 1
        source.net.expire_stale()
    row = service._get_request(rid)
    assert (row["status"], row["message"]) == ("unconfirmed", "")


def test_disconnect_error_preserves_socket_close(source, monkeypatch):
    tok = box_token(source)
    box = register_box(source, tok)

    def fail(*args):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(source.net.workstations, "disconnect", fail)
    monkeypatch.setattr(workstation_stream, "_serve", AsyncMock(return_value=(4409, "replaced")))
    with open_box(source, tok, box) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4409


def test_dismiss_missing_serializes_with_late_submit(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    url = f"/api/registry/workstations/{box['workstation_id']}/starts/dismiss-missing"
    owner = people["owner"]
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        key = {"request_id": "lost"}
        assert people["other"].post(url, json=key).status_code == 403
        expired = owner.post(url, json=key).json()
        assert (expired["status"], expired["code"]) == ("expired", "dismissed")
        assert owner.post(url, json=key).json() == expired
        assert submit(owner, box, **key).json() == expired
        assert start_status(owner, "client:lost").json() == expired
        # Another requester owns a separate namespace even for the same key.
        other = submit(people["admin"], box, **key).json()
        assert other["status"] == "pending"
        assert frames_until(ws, "start_request")["request"]["id"] == other["id"]
        # If submission won instead, dismissal must return that exact start.
        accepted = submit(owner, box, request_id="accepted").json()
        assert owner.post(url, json={"request_id": "accepted"}).json() == accepted
        assert claim(ws, accepted["id"])["ok"]
        assert owner.post(url, json={"request_id": "accepted"}).json()["status"] == "claimed"


def test_short_prompt_inside_a_larger_word_does_not_block_a_failure(source, people):
    tok = box_token(source)
    box = register_box(source, tok)
    with open_box(source, tok, box) as ws:
        connection = ready(ws)
        checkin(ws)
        rid = submit(people["owner"], box, message="To").json()["id"]
        assert claim(ws, rid)["ok"]
        source.net.workstations.outcome(
            box["workstation_id"],
            connection["connection_id"],
            {"request_id": rid, "outcome": "failed", "reason": "repository unavailable"},
        )
        stored = start_status(people["owner"], rid).json()
        assert (stored["status"], stored["reason"]) == ("failed", "repository unavailable")


def test_echo_matching_requires_consecutive_whole_words():
    assert workstations._echoes_prompt("Ship it now", "Failed: SHIP_it\u200bnow!")
    assert workstations._echoes_prompt("⚡", "Error: ⚡")
    assert workstations._echoes_prompt("⚡ ⚡", "Error: ⚡\n⚡")
    assert workstations._echoes_prompt("⚡ 🔥", "failed: ⚡\t  🔥")
    assert workstations._echoes_prompt("⚡ 🔥", "failed: ⚡_🔥")
    assert workstations._echoes_prompt("⚡ 🔥", "failed: ⚡\u200b🔥")
    assert workstations._echoes_prompt("⚡_🔥", "failed: ⚡ 🔥")
    assert workstations._echoes_prompt("___", "saw ___")
    assert workstations._echoes_prompt("\u200b", "saw \u200b")
    assert not workstations._echoes_prompt("___", "failure without separators")
    assert not workstations._echoes_prompt("   ", "failed")
    assert not workstations._echoes_prompt("OK", "token expired")
    assert not workstations._echoes_prompt("Ship now", "ship it now")


@pytest.mark.parametrize(
    ("message", "reason", "outcome", "code", "session_id"),
    [
        ("⚡ 🔥", "failed: ⚡\n🔥", "failed", "launch_failed", ""),
        ("repository", "repository unavailable", "failed", "repository_unavailable", ""),
        (
            PROMPT,
            "echo: " + PROMPT.upper().replace(" ", "  \n "),
            "partial",
            "message_failed",
            "s-1",
        ),
    ],
)
def test_possible_prompt_echo_drops_only_the_reason(
    source, people, message, reason, outcome, code, session_id
):
    tok = box_token(source)
    box = register_box(source, tok)
    with open_box(source, tok, box) as ws:
        ready(ws)
        checkin(ws)
        rid = submit(people["owner"], box, message=message).json()["id"]
        frames_until(ws, "start_request")
        assert claim(ws, rid)["ok"]
        ws.send_json(
            {
                "type": "outcome",
                "request_id": rid,
                "outcome": outcome,
                "code": code,
                "session_id": session_id,
                "reason": reason,
            }
        )
        assert ws.receive_json() == {
            "type": "outcome_result",
            "request_id": rid,
            "status": outcome,
            "session_id": session_id,
        }
        stored = source.net.workstations._get_request(rid)
        assert stored["message"] == stored["reason"] == ""
        public = start_status(people["owner"], rid).json()
        assert (public["status"], public["code"], public["session_id"], public["reason"]) == (
            outcome,
            code,
            session_id,
            "",
        )
