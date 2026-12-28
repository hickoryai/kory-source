"""HAI-15309: agent discovery, the addressed inbox, the receive stream and the policy.

Every identity here is synthetic. Each test builds its own Source instance
(registry database, signing secret and dashboard accounts), so two instances in
one test are isolated the way two organizations' deployments are.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

import anyio
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mira.dashboard.auth import SESSION_COOKIE, AuthMiddleware, create_auth_router
from mira.dashboard.db import AppDatabase
from mira.registry import agent_network, agent_stream, auth, mcp, set_registry
from mira.registry.agent_network import (
    SESSION_TTL_SECONDS,
    AgentNetwork,
    Notifier,
)
from mira.registry.auth import (
    AGENT_MESSAGING_AUDIENCE,
    AGENT_MESSAGING_STREAM_AUDIENCE,
    STREAM_AUDIENCE,
    AuthError,
    ReceiveOnlyToken,
    mint_token,
    verify_token,
)
from mira.registry.db import RegistryDB
from mira.registry.model import Actor, Forbidden
from mira.registry.service import Registry
from tests.server_db import SERVERS, fresh_database
from tests.test_decision_registry import Clock, ScriptedJudge

SECRET_A = "test-secret-for-instance-a-0123456789"
SECRET_B = "test-secret-for-instance-b-0123456789"
ADMIN_PASSWORD = "admin-password-for-tests"
MEMBER_PASSWORD = "member-password-for-tests"


@dataclass
class Source:
    """One organization's Kory Source: its own database, secret and accounts."""

    client: TestClient
    reg: Registry
    net: AgentNetwork
    clock: Clock
    secret: str
    db: AppDatabase
    members: set[str] = field(default_factory=set)

    def token(
        self, kind: str, sub: str, *, owner: str = "", session: str = "", ttl=600, **extra
    ) -> str:
        claims: dict = {"kind": kind, "sub": sub, "exp": int(time.time() + ttl), **extra}
        if kind == "agent":
            claims["model"] = "example-model-1"
        if owner:
            claims["owner"] = owner
        if session:
            claims["session"] = session
        return jwt.encode(claims, self.secret, algorithm="HS256")

    def tool(self, tok: str, name: str, **arguments):
        reply = self.client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert reply.status_code == 200, reply.text
        return reply.json()["result"]

    def ok(self, tok: str, name: str, **arguments) -> dict:
        result = self.tool(tok, name, **arguments)
        assert not result["isError"], result
        return result["structuredContent"]

    def err(self, tok: str, name: str, **arguments) -> str:
        result = self.tool(tok, name, **arguments)
        assert result["isError"], result
        return result["content"][0]["text"]

    def stream(self, tok: str, session_id: str, lease: str):
        return self.client.websocket_connect(
            agent_stream.STREAM_PATH,
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Kory-Agent-Session": session_id,
                "X-Kory-Agent-Lease": lease,
            },
        )

    def login(self, username: str, password: str) -> TestClient:
        browser = TestClient(self.client.app, base_url="https://testserver")
        reply = browser.post("/api/auth/login", json={"username": username, "password": password})
        assert reply.status_code == 200, reply.text
        return browser

    def login_as(self, user) -> TestClient:
        """A browser holding a dashboard session for ``user``, however it signs in."""
        browser = TestClient(self.client.app, base_url="https://testserver")
        browser.cookies.set(SESSION_COOKIE, self.db.create_session(user.id))
        return browser

    def add_member(self, username: str, *, admin: bool = False) -> TestClient:
        self.db.create_user(username, MEMBER_PASSWORD, is_admin=admin)
        self.members.add(username)
        return self.login(username, MEMBER_PASSWORD)


def build_source(tmp_path, monkeypatch, name: str, secret: str) -> Source:
    root = tmp_path / name
    root.mkdir()
    monkeypatch.setenv("MIRA_INDEX_DIR", str(root))
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("REGISTRY_JWT_PUBLIC_KEY", raising=False)
    clock = Clock()
    reg = Registry(RegistryDB(path=str(root / "registry.db")), judge=ScriptedJudge(), clock=clock)
    db = AppDatabase(url="", admin_password=ADMIN_PASSWORD)
    members = {"admin"}
    net = AgentNetwork(reg.db, clock=clock, members=lambda: set(members), notifier=Notifier())
    reg._agent_network = net  # type: ignore[attr-defined]
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(create_auth_router(db))
    from mira.registry import install

    install(app)
    return Source(
        TestClient(app, base_url="https://testserver"), reg, net, clock, secret, db, members
    )


@pytest.fixture(autouse=True)
def fast_stream(monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 0.02)


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    src = build_source(tmp_path, monkeypatch, "a", SECRET_A)
    set_registry(src.reg)
    yield src
    set_registry(None)


def register(src: Source, tok: str, **meta) -> dict:
    return src.ok(tok, "register_agent_session", **meta)


def receive_within(ws, seconds: float, *, raw: bool = False) -> dict | str:
    """The next frame, or a test failure once ``seconds`` pass without one.

    With ``raw``, the frame's text is returned unparsed.
    """

    async def receive():
        with anyio.fail_after(seconds):
            return await ws._send_rx.receive()

    try:
        message = ws.portal.call(receive)
    except TimeoutError:
        raise AssertionError(f"no frame within {seconds} s") from None
    ws._raise_on_close(message)
    return message["text"] if raw else json.loads(message["text"])


def frames_until(ws, kind: str, limit: int = 20, *, seconds: float = 10.0) -> dict:
    """The next frame of ``kind``, failing after ``limit`` frames or ``seconds``."""
    deadline = time.monotonic() + seconds
    for _ in range(limit):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        frame = receive_within(ws, remaining)
        if frame["type"] == kind:
            return frame
    raise AssertionError(f"no {kind} frame")


# ── 1. discovery, metadata, and messages both ways ──────────────────────


def test_two_workstations_discover_filter_follow_and_message_both_ways(source):
    source.members.update({"person-a@example.com", "person-b@example.com"})
    a_tok = source.token("agent", "agent-a", owner="person-a@example.com")
    b_tok = source.token("agent", "agent-b", owner="person-b@example.com")
    a = register(
        source,
        a_tok,
        session_id="session-a",
        task="Fix the importer",
        repo="example/service",
        workstation="workstation-a",
    )
    b = register(source, b_tok, session_id="session-b", task="Review", workstation="workstation-b")
    assert a["session_id"] == "session-a" and a["epoch"] == 1 and a["lease"]

    found = source.ok(a_tok, "find_agent_sessions")["items"]
    assert {s["id"] for s in found} == {"session-a", "session-b"}
    assert all("lease" not in s and "lease_sha256" not in s for s in found)
    by_box = source.ok(a_tok, "find_agent_sessions", workstation="workstation-b")["items"]
    assert [s["id"] for s in by_box] == ["session-b"]
    by_owner = source.ok(a_tok, "find_agent_sessions", owner="person-a@example.com")["items"]
    assert [s["id"] for s in by_owner] == ["session-a"]
    assert source.ok(a_tok, "find_agent_sessions", owner="nobody")["items"] == []

    # Ticket and PR start empty and follow renewals; omitted fields are kept.
    assert by_owner[0]["ticket"] == "" and by_owner[0]["pr"] == ""
    source.ok(a_tok, "renew_agent_session", session_id="session-a", lease=a["lease"], ticket="EX-1")
    source.ok(a_tok, "renew_agent_session", session_id="session-a", lease=a["lease"], pr="42")
    row = source.ok(a_tok, "find_agent_sessions", owner="person-a@example.com")["items"][0]
    assert (row["ticket"], row["pr"], row["task"]) == ("EX-1", "42", "Fix the importer")

    # Explicit grants both ways, then a message each way.
    source.net.set_preferences(
        "person-a@example.com", allow_team=False, grants=["person-b@example.com"]
    )
    source.net.set_preferences(
        "person-b@example.com", allow_team=False, grants=["person-a@example.com"]
    )
    to_b = source.ok(
        a_tok, "send_agent_message", to="session-b", body="hello b", from_session="session-a"
    )
    to_a = source.ok(b_tok, "send_agent_message", to="session-a", body="hello a", mode="interrupt")
    assert to_b["status"] == "queued" and to_b["sender"]["kind"] == "agent"
    assert to_b["sender"] == {
        "kind": "agent",
        "sub": "agent-a",
        "owner": "person-a@example.com",
        "model": "example-model-1",
        "session": "session-a",
        "client": "",
    }
    got_b = source.ok(b_tok, "receive_agent_messages", session_id="session-b", lease=b["lease"])
    assert [m["body"] for m in got_b["items"]] == ["hello b"]
    got_a = source.ok(a_tok, "receive_agent_messages", session_id="session-a", lease=a["lease"])
    assert [(m["body"], m["mode"]) for m in got_a["items"]] == [("hello a", "interrupt")]
    acked = source.ok(
        b_tok, "ack_agent_message", session_id="session-b", lease=b["lease"], message_id=to_b["id"]
    )
    assert acked["status"] == "accepted"
    status = source.ok(a_tok, "get_agent_message_status", message_ids=[to_b["id"], to_a["id"]])
    assert [m["status"] for m in status["items"]] == ["accepted"]  # only what a sent


def test_idle_recipient_gets_pushed_messages_and_again_after_reconnecting(source):
    source.members.add("person-a@example.com")
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    sender = source.token("human", "person-a@example.com")
    reg = register(source, tok, session_id="idle-1")
    with source.stream(tok, "idle-1", reg["lease"]) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["session_id"] == "idle-1"
        first = source.ok(sender, "send_agent_message", to="idle-1", body="while idle")
        pushed = frames_until(ws, "message")["message"]
        assert pushed["id"] == first["id"] and pushed["sender"]["kind"] == "human"
        ws.send_json({"type": "ack", "message_id": first["id"], "outcome": "accepted"})
        assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"
    # The network dropped; the router reconnects with the same lease.
    with source.stream(tok, "idle-1", reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        second = source.ok(sender, "send_agent_message", to="idle-1", body="after reconnect")
        pushed = frames_until(ws, "message")["message"]
        assert pushed["id"] == second["id"]  # the accepted one is not sent again
        ws.send_json({"type": "ack", "message_id": second["id"]})
        assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"


def _legacy_address_limit(monkeypatch, limit):
    """Reproduce a pool filled before early cleanup, with only age-based pruning."""
    monkeypatch.setattr(agent_network, "FREE_ADDRESS_TARGET", 0)
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", limit)


def test_registration_and_reconnect_at_issued_address_cap(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 2)
    source.members.add("person-a@example.com")
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    sender = source.token("human", "person-a@example.com")
    issued = register(source, tok)
    address = issued["session_id"]
    other = register(source, tok)
    source.ok(tok, "close_agent_session", session_id=address, lease=issued["lease"])
    source.ok(tok, "close_agent_session", session_id=other["session_id"], lease=other["lease"])

    source.clock.now += 90 * 24 * 3600
    # At the limit a new session is still listed, without a mailbox.
    listed = register(source, tok)
    assert listed["session_id"].startswith(agent_network.LISTED_PREFIX)
    assert listed["messaging"] == "unavailable"
    source.ok(tok, "close_agent_session", session_id=listed["session_id"], lease=listed["lease"])
    # A caller-chosen address is still refused at the limit.
    assert "too many session addresses" in source.err(
        tok, "register_agent_session", session_id="chosen"
    )
    assert source.net._get_session(other["session_id"]) is not None
    resumed = register(source, tok, session_id=address)
    assert resumed["session_id"] == address
    assert resumed["epoch"] == issued["epoch"] + 1
    with source.stream(tok, address, resumed["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        sent = source.ok(sender, "send_agent_message", to=address, body="after reconnect")
        assert frames_until(ws, "message")["message"]["id"] == sent["id"]

    source.clock.now += agent_network.PRUNE_INTERVAL_SECONDS + 1
    fresh = register(source, tok)
    assert fresh["session_id"] not in {address, other["session_id"]}
    assert source.net._get_session(other["session_id"]) is None
    assert source.net._get_session(address) is not None


@pytest.mark.parametrize("pressure", [False, True])
def test_send_rechecks_explicit_sender_address_after_prune(source, monkeypatch, pressure):
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    sender = register(source, tok)
    address = sender["session_id"]
    source.ok(tok, "close_agent_session", session_id=address, lease=sender["lease"])
    source.clock.now += agent_network.ADDRESS_RESERVATION_SECONDS
    register(source, tok, session_id="recipient")
    monkeypatch.setattr(agent_network, "PRUNE_INTERVAL_SECONDS", 0)
    queue = source.net._queue

    def prune_before_queue(*args):
        # Model another request pruning just before this send acquires the lock.
        if pressure:
            monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 101)
        else:
            source.clock.now += 1
        source.net.expire_stale()
        return queue(*args)

    monkeypatch.setattr(source.net, "_queue", prune_before_queue)
    assert "from_session must be a session this caller registered" in source.err(
        tok, "send_agent_message", from_session=address, to="recipient", body="hello"
    )
    assert source.net._get_session(address) is None


def test_human_composer_send_and_an_interrupt_during_a_turn(source):
    member = source.add_member("person-h@example.com")
    owner_tok = source.token("agent", "agent-o", owner="admin")
    reg = register(source, owner_tok, session_id="busy-1", task="Active turn")
    source.net.set_preferences("admin", allow_team=False, grants=[])
    admin = source.login("admin", ADMIN_PASSWORD)

    listing = admin.get("/api/registry/agents").json()
    assert listing["me"] == "admin"
    assert [(s["id"], s["can_message"]) for s in listing["items"]] == [("busy-1", True)]
    assert member.get("/api/registry/agents").json()["items"][0]["can_message"] is False

    sent = admin.post(
        "/api/registry/agents/busy-1/messages",
        json={"body": "stop and rebase", "mode": "interrupt"},
    )
    assert sent.status_code == 200, sent.text
    message = sent.json()
    assert message["sender"]["kind"] == "human" and message["sender"]["sub"] == "admin"
    with source.stream(owner_tok, "busy-1", reg["lease"]) as ws:
        ws.receive_json()
        pushed = frames_until(ws, "message")["message"]
        assert (pushed["mode"], pushed["body"]) == ("interrupt", "stop and rebase")
        detail = admin.get("/api/registry/agents/busy-1").json()
        assert [m["status"] for m in detail["messages"]] == ["queued"]  # until acknowledged
        ws.send_json({"type": "ack", "message_id": pushed["id"]})
        frames_until(ws, "ack_result")
    detail = admin.get("/api/registry/agents/busy-1").json()
    assert [m["status"] for m in detail["messages"]] == ["accepted"]
    denied = member.post("/api/registry/agents/busy-1/messages", json={"body": "hi"})
    assert denied.status_code == 403
    bad_mode = admin.post(
        "/api/registry/agents/busy-1/messages", json={"body": "x", "mode": "loud"}
    )
    assert bad_mode.status_code == 400


# ── 2. the recipient policy ─────────────────────────────────────────────


@pytest.mark.parametrize("sender_kind", ["human", "agent"])
@pytest.mark.parametrize("mode", ["queue", "interrupt"])
def test_grants_team_access_and_the_organization_override(source, sender_kind, mode):
    owner, friend, stranger = "owner@example.com", "friend@example.com", "stranger@example.com"
    outsider = "outsider@example.com"  # holds a token, but no dashboard account
    source.members.update({owner, friend, stranger})
    recipient_tok = source.token("agent", "agent-r", owner=owner)
    register(source, recipient_tok, session_id="target")

    def sender(person: str) -> str:
        if sender_kind == "human":
            return source.token("human", person)
        return source.token("agent", f"agent-of-{person}", owner=person)

    def attempt(person: str) -> bool:
        result = source.tool(sender(person), "send_agent_message", to="target", body="x", mode=mode)
        if result["isError"]:
            assert "not granted" in result["content"][0]["text"]
        return not result["isError"]

    assert attempt(owner)  # an owner always reaches their own agents
    # No saved preferences: team access is on, for this organization's members only.
    assert source.net.preferences(owner)["allow_team"] is True
    assert attempt(friend) and attempt(stranger) and not attempt(outsider)

    # An explicit off persists and closes team access.
    source.net.set_preferences(owner, allow_team=False, grants=[])
    assert source.net.preferences(owner) == {"person": owner, "allow_team": False, "grants": []}
    assert not attempt(friend) and not attempt(stranger) and not attempt(outsider)

    source.net.set_preferences(owner, allow_team=False, grants=[friend])
    assert attempt(friend) and not attempt(stranger)

    source.net.set_preferences(owner, allow_team=True, grants=[friend])
    assert attempt(stranger)  # a team member
    assert not attempt(outsider)  # not a member of this organization's dashboard

    source.net.set_preferences(owner, allow_team=False, grants=[])
    source.net.set_org_allows_all(True, by="admin")
    assert attempt(stranger) and attempt(outsider)
    assert source.net.preferences(owner) == {"person": owner, "allow_team": False, "grants": []}

    source.net.set_org_allows_all(False, by="admin")
    assert not attempt(stranger)  # the saved preferences apply again


def test_an_agent_without_an_owner_is_reachable_only_by_itself_or_the_override(source):
    source.members.add("person@example.com")
    lone = source.token("agent", "lone-agent")
    register(source, lone, session_id="lone")
    listed = source.ok(lone, "find_agent_sessions")["items"][0]
    assert listed["owner"] == "" and listed["owner_known"] is False and listed["can_message"]
    person = source.token("human", "person@example.com")
    assert "not granted" in source.err(person, "send_agent_message", to="lone", body="x")
    # Another agent without an owner is not the same principal.
    other = source.token("agent", "other-agent")
    assert "not granted" in source.err(other, "send_agent_message", to="lone", body="x")
    source.ok(lone, "send_agent_message", to="lone", body="note to self")
    source.net.set_org_allows_all(True, by="admin")
    source.ok(person, "send_agent_message", to="lone", body="x")


def test_members_edit_their_own_settings_and_only_admins_edit_the_override(source):
    member = source.add_member("member@example.com")
    source.add_member("teammate@example.com")
    admin = source.login("admin", ADMIN_PASSWORD)

    settings = member.get("/api/registry/agent-settings").json()
    assert settings["personal"] == {  # no saved row: team access starts on
        "person": "member@example.com",
        "allow_team": True,
        "grants": [],
    }
    assert settings["members"] == ["admin", "teammate@example.com"]
    assert settings["organization"] == {"allow_all": False, "can_edit": False}

    saved = member.put(
        "/api/registry/agent-settings/personal",
        json={"allow_team": False, "grants": ["teammate@example.com", "member@example.com"]},
    )
    assert saved.status_code == 200
    assert saved.json()["grants"] == ["teammate@example.com"]  # no self-grant
    # The explicit off persists across reads.
    assert member.get("/api/registry/agent-settings").json()["personal"]["allow_team"] is False
    assert (
        member.put(
            "/api/registry/agent-settings/organization", json={"allow_all": True}
        ).status_code
        == 403
    )
    assert not source.net.org_allows_all()

    assert admin.get("/api/registry/agent-settings").json()["organization"]["can_edit"] is True
    turned_on = admin.put("/api/registry/agent-settings/organization", json={"allow_all": True})
    assert turned_on.status_code == 200 and source.net.org_allows_all()
    # The member's own row is untouched by the override and by the admin's edits.
    assert member.get("/api/registry/agent-settings").json()["personal"]["allow_team"] is False
    assert source.net.preferences("admin")["allow_team"] is True  # still the default

    anonymous = TestClient(source.client.app, base_url="https://testserver")
    assert anonymous.get("/api/registry/agents").status_code == 401
    assert (
        anonymous.put(
            "/api/registry/agent-settings/personal", json={"allow_team": True}
        ).status_code
        == 401
    )


# ── 3. acknowledgement, retries, rejection and expiry ───────────────────


def test_an_interrupt_redelivered_after_a_lost_ack_is_one_interrupt(source):
    tok = source.token("agent", "agent-r", owner="owner@example.com")
    sender = source.token("human", "owner@example.com")
    reg = register(source, tok, session_id="target")
    sent = source.ok(sender, "send_agent_message", to="target", body="halt", mode="interrupt")
    # The router accepts the interrupt, then the connection drops before the ack.
    with source.stream(tok, "target", reg["lease"]) as ws:
        ws.receive_json()
        first = frames_until(ws, "message")["message"]
    assert source.reg.db.execute(
        "SELECT status FROM registry_agent_messages WHERE id = ?", (sent["id"],)
    ) == [("queued",)]
    # Reconnect: the same message id arrives again, so the router can deduplicate.
    with source.stream(tok, "target", reg["lease"]) as ws:
        ws.receive_json()
        again = frames_until(ws, "message")["message"]
        assert again["id"] == first["id"] and again["attempts"] == 2
        ws.send_json({"type": "ack", "message_id": again["id"], "outcome": "accepted"})
        assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"
        # A duplicate ack, and a late contrary one, keep the first outcome.
        ws.send_json({"type": "ack", "message_id": again["id"], "outcome": "rejected"})
        assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"
    # The sender's retry with the same message id does not queue a second interrupt.
    retry_a = source.ok(
        sender, "send_agent_message", to="target", body="again", mode="interrupt", message_id="k-1"
    )
    retry_b = source.ok(
        sender, "send_agent_message", to="target", body="again", mode="interrupt", message_id="k-1"
    )
    assert retry_a["id"] == retry_b["id"]
    assert "already used" in source.err(
        sender, "send_agent_message", to="target", body="different", message_id="k-1"
    )
    rows = source.reg.db.execute(
        "SELECT COUNT(*) FROM registry_agent_messages WHERE mode = 'interrupt'"
    )
    assert rows == [(2,)]


def test_rejection_and_expiration_are_surfaced(source, monkeypatch):
    monkeypatch.setattr(agent_network, "MESSAGE_TTL_SECONDS", 120.0)
    tok = source.token("agent", "agent-r", owner="owner@example.com")
    sender = source.token("human", "owner@example.com")
    reg = register(source, tok, session_id="target")
    refused = source.ok(sender, "send_agent_message", to="target", body="a", mode="interrupt")
    late = source.ok(sender, "send_agent_message", to="target", body="b")
    source.ok(
        tok,
        "ack_agent_message",
        session_id="target",
        lease=reg["lease"],
        message_id=refused["id"],
        outcome="rejected",
        reason="no active turn",
    )
    # Keep the session alive past the message lifetime; the message expires.
    for _ in range(3):
        source.clock.now += 60
        source.ok(tok, "renew_agent_session", session_id="target", lease=reg["lease"])
    status = {
        m["id"]: m
        for m in source.ok(
            sender, "get_agent_message_status", message_ids=[refused["id"], late["id"]]
        )["items"]
    }
    assert (status[refused["id"]]["status"], status[refused["id"]]["status_reason"]) == (
        "rejected",
        "no active turn",
    )
    assert status[late["id"]]["status"] == "expired"
    # Acknowledging an expired message does not revive it.
    acked = source.ok(
        tok, "ack_agent_message", session_id="target", lease=reg["lease"], message_id=late["id"]
    )
    assert acked["status"] == "expired"


# ── 4. offline start, reconnect, restart, clean exit ────────────────────


def test_restart_reappears_once_fences_the_old_connection_and_expiry_leaves_the_list(source):
    tok = source.token("agent", "agent-r", owner="owner@example.com")
    sender = source.token("human", "owner@example.com")
    old = register(source, tok, session_id="stable", task="before restart")
    with source.stream(tok, "stable", old["lease"]) as old_ws:
        assert old_ws.receive_json()["type"] == "ready"
        # The router restarts and registers the same address again.
        new = register(source, tok, session_id="stable", task="after restart")
        assert new["epoch"] == 2 and new["lease"] != old["lease"]
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(20):
                assert old_ws.receive_json()["type"] != "message"
        assert closed.value.code == agent_stream.CLOSE_REPLACED
    listed = source.ok(sender, "find_agent_sessions")["items"]
    assert [(s["id"], s["task"], s["epoch"]) for s in listed] == [("stable", "after restart", 2)]

    # The obsolete lease can neither stream, poll, nor acknowledge.
    with source.stream(tok, "stable", old["lease"]) as ws:
        assert ws.receive_json()["code"] == "replaced"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == agent_stream.CLOSE_REPLACED
    assert "replaced" in source.err(
        tok, "receive_agent_messages", session_id="stable", lease=old["lease"]
    )

    # Missed renewals: the session leaves the live list and its queue expires.
    queued = source.ok(sender, "send_agent_message", to="stable", body="x")
    source.clock.now += SESSION_TTL_SECONDS + 1
    assert source.ok(sender, "find_agent_sessions")["items"] == []
    status = source.ok(sender, "get_agent_message_status", message_ids=[queued["id"]])["items"][0]
    assert (status["status"], status["status_reason"]) == ("expired", "the recipient session ended")
    assert "no live agent session" in source.err(
        sender, "send_agent_message", to="stable", body="x"
    )
    assert "ended" in source.err(
        tok, "renew_agent_session", session_id="stable", lease=new["lease"]
    )

    # Back online: the same address registers again, still one row.
    back = register(source, tok, session_id="stable")
    assert back["epoch"] == 3
    assert [s["id"] for s in source.ok(sender, "find_agent_sessions")["items"]] == ["stable"]
    assert source.reg.db.execute("SELECT COUNT(*) FROM registry_agent_sessions") == [(1,)]

    # Clean exit.
    pending = source.ok(sender, "send_agent_message", to="stable", body="y")
    assert source.ok(tok, "close_agent_session", session_id="stable", lease=back["lease"]) == {
        "session_id": "stable",
        "status": "closed",
    }
    assert source.ok(sender, "find_agent_sessions")["items"] == []
    status = source.ok(sender, "get_agent_message_status", message_ids=[pending["id"]])["items"][0]
    assert status["status"] == "expired"


def test_an_open_stream_keeps_the_session_live(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 0.0)
    tok = source.token("agent", "agent-r", owner="owner@example.com")
    reg = register(source, tok, session_id="streaming")
    with source.stream(tok, "streaming", reg["lease"]) as ws:
        ws.receive_json()
        source.clock.now += SESSION_TTL_SECONDS - 1
        expected = source.clock.now + SESSION_TTL_SECONDS
        # A heartbeat sent before the clock moved may still be in flight; the next
        # ones renew from the new time. One deadline bounds the whole wait.
        deadline = time.monotonic() + 10.0
        beats: list[float] = []
        while not beats or beats[-1] != expected:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"no heartbeat expiring at {expected}; got {beats}"
            frame = receive_within(ws, remaining)
            if frame["type"] == "heartbeat":
                beats.append(frame["expires_at"])
    source.clock.now += SESSION_TTL_SECONDS - 1
    assert [s["id"] for s in source.net.live_sessions()] == ["streaming"]


def test_the_stream_refuses_bad_tokens_and_closes_when_the_token_expires(source, monkeypatch):
    tok = source.token("agent", "agent-r", owner="owner@example.com")
    reg = register(source, tok, session_id="target")
    with (
        pytest.raises(WebSocketDisconnect),
        source.stream("not-a-token", "target", reg["lease"]) as ws,
    ):
        ws.receive_json()
    stranger = source.token("agent", "agent-x", owner="owner@example.com")
    with source.stream(stranger, "target", reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "error"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == agent_stream.CLOSE_FORBIDDEN
    # Only the open stream reads this clock, so a slow handshake cannot outlive the token.
    ahead = [0.0]
    clock = SimpleNamespace(time=lambda: time.time() + ahead[0], monotonic=time.monotonic)
    monkeypatch.setattr(agent_stream, "time", clock)
    # Not the default lifetime, so a fixed one in the stream would not pass.
    short = source.token("agent", "agent-r", owner="owner@example.com", ttl=60)
    with source.stream(short, "target", reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        ahead[0] = 61.0
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(200):
                ws.receive_json()
        assert closed.value.code == agent_stream.CLOSE_TOKEN_EXPIRED


def test_a_token_session_claim_pins_the_address(source):
    tok = source.token("agent", "agent-r", owner="owner@example.com", session="claimed-1")
    assert register(source, tok)["session_id"] == "claimed-1"
    assert "own session" in source.err(tok, "register_agent_session", session_id="other")
    # Another principal cannot take over an address someone else holds.
    thief = source.token("agent", "agent-x", owner="thief@example.com")
    assert "another caller" in source.err(thief, "register_agent_session", session_id="claimed-1")
    same_sub_other_owner = source.token("agent", "agent-r", owner="thief@example.com")
    assert "another caller" in source.err(
        same_sub_other_owner, "register_agent_session", session_id="claimed-1"
    )
    assert "from_session" in source.err(
        thief, "send_agent_message", to="claimed-1", body="x", from_session="claimed-1"
    )


def test_child_sessions_record_their_parent_and_input_is_validated(source):
    tok = source.token("agent", "agent-r", owner="owner@example.com")
    register(source, tok, session_id="parent")
    register(source, tok, session_id="child", parent_session="parent")
    rows = {s["id"]: s for s in source.ok(tok, "find_agent_sessions")["items"]}
    assert rows["child"]["parent_session"] == "parent"
    assert "session_id" in source.err(tok, "register_agent_session", session_id="has space")
    assert "body" in source.err(tok, "send_agent_message", to="parent", body="  ")
    assert "longer" in source.err(tok, "send_agent_message", to="parent", body="x" * 20_001)
    assert "lease" in source.err(tok, "receive_agent_messages", session_id="parent", lease="")


# ── 5. two organizations ────────────────────────────────────────────────


def test_two_instances_cannot_discover_or_message_each_other(tmp_path, monkeypatch):
    a = build_source(tmp_path, monkeypatch, "a", SECRET_A)
    b = build_source(tmp_path, monkeypatch, "b", SECRET_B)
    a_tok = a.token("agent", "agent-a", owner="person@example-a.test")
    b_tok = b.token("agent", "agent-b", owner="person@example-b.test")

    def use(src: Source):
        monkeypatch.setenv("REGISTRY_JWT_SECRET", src.secret)
        set_registry(src.reg)

    try:
        use(a)
        reg_a = register(a, a_tok, session_id="shared-name", repo="example-a/service")
        a.net.set_org_allows_all(True, by="admin")
        use(b)
        reg_b = register(b, b_tok, session_id="shared-name", repo="example-b/service")
        b.net.set_org_allows_all(True, by="admin")

        # Instance B rejects instance A's token on MCP and on the stream.
        rejected = b.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {a_tok}"},
        )
        assert rejected.status_code == 401
        with (
            pytest.raises(WebSocketDisconnect),
            b.stream(a_tok, "shared-name", reg_a["lease"]) as ws,
        ):
            ws.receive_json()
        # B's directory holds only B's session; a message there stays in B.
        listed = b.ok(b_tok, "find_agent_sessions")["items"]
        assert [(s["id"], s["repo"]) for s in listed] == [("shared-name", "example-b/service")]
        b.ok(b_tok, "send_agent_message", to="shared-name", body="inside b")
        assert "replaced" in b.err(
            b_tok, "receive_agent_messages", session_id="shared-name", lease=reg_a["lease"]
        )

        use(a)
        listed = a.ok(a_tok, "find_agent_sessions")["items"]
        assert [(s["id"], s["repo"]) for s in listed] == [("shared-name", "example-a/service")]
        assert (
            a.ok(a_tok, "receive_agent_messages", session_id="shared-name", lease=reg_a["lease"])[
                "items"
            ]
            == []
        )
        # A's dashboard session is not valid at B either.
        browser = a.login("admin", ADMIN_PASSWORD)
        assert browser.get("/api/registry/agents").status_code == 200
        foreign = TestClient(b.client.app, base_url="https://testserver")
        foreign.cookies.update(browser.cookies)
        assert foreign.get("/api/registry/agents").status_code == 401
        assert reg_b["lease"] != reg_a["lease"]
    finally:
        set_registry(None)


def test_tools_are_listed_with_schemas(source):
    tok = source.token("agent", "agent-a")
    listed = source.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {tok}"},
    ).json()["result"]["tools"]
    names = {t["name"] for t in listed}
    assert {
        "register_agent_session",
        "renew_agent_session",
        "close_agent_session",
        "find_agent_sessions",
        "send_agent_message",
        "receive_agent_messages",
        "ack_agent_message",
        "get_agent_message_status",
    } <= names


def test_dashboard_detail_for_a_missing_session_is_404(source):
    admin = source.login("admin", ADMIN_PASSWORD)
    assert admin.get("/api/registry/agents/missing").status_code == 404
    assert (
        admin.post("/api/registry/agents/missing/messages", json={"body": "x"}).status_code == 404
    )


def test_actor_person_rules():
    from mira.registry.agent_network import person_of

    accounts = {"p@example.com", "Jordan"}
    assert person_of(Actor("human", "p@example.com"), accounts) == "p@example.com"
    assert person_of(Actor("agent", "a", "m", owner="p@example.com")) == "p@example.com"
    assert person_of(Actor("agent", "a", "m"), accounts) == ""
    # An issuer that signs its own user id as sub names the person in owner,
    # in whatever case; it resolves to the one matching account.
    assert (
        person_of(Actor("human", "user-id-1", owner="P@Example.com"), accounts) == "p@example.com"
    )
    assert (
        person_of(Actor("agent", "user-id-1", "m", owner=" P@Example.COM "), accounts)
        == "p@example.com"
    )
    assert person_of(Actor("human", "jordan"), accounts) == "Jordan"
    # No account: kept as given, never rewritten.
    assert person_of(Actor("agent", "a", "m", owner="Q@Example.com"), accounts) == "Q@Example.com"


def test_case_distinct_accounts_stay_separate(source):
    """Two dashboard accounts that differ only by case are two people."""
    upper, lower = "Twin@example.com", "twin@example.com"
    source.members.update({upper, lower})
    tok = source.token("agent", "agent-l", owner=lower)
    register(source, tok, session_id="twin-l")
    source.net.set_preferences(lower, allow_team=False, grants=[])
    source.net.set_preferences(upper, allow_team=True, grants=[])
    assert source.net.preferences(lower)["allow_team"] is False  # not overwritten
    other = source.token("human", upper)
    assert "not granted" in source.err(other, "send_agent_message", to="twin-l", body="x")
    # A claim in a third spelling matches neither account.
    third = source.token("agent", "agent-t", owner="TWIN@example.com")
    assert "not granted" in source.err(third, "send_agent_message", to="twin-l", body="x")
    source.ok(source.token("human", lower), "send_agent_message", to="twin-l", body="mine")


def test_team_access_by_default_needs_an_owner_with_a_dashboard_account(source):
    source.members.update({"teammate@example.com", "member@example.com"})
    teammate = source.token("human", "teammate@example.com")
    standalone = source.token("agent", "agent-s", owner="no-account@example.com")
    register(source, standalone, session_id="standalone")
    member = source.token("agent", "agent-m", owner="member@example.com")
    register(source, member, session_id="member-owned")
    # The owner without an account could never turn the default off, so it does not apply.
    assert "not granted" in source.err(teammate, "send_agent_message", to="standalone", body="x")
    source.ok(teammate, "send_agent_message", to="member-owned", body="x")
    # An explicit choice still counts for an owner without an account.
    source.net.set_preferences("no-account@example.com", allow_team=True, grants=[])
    source.ok(teammate, "send_agent_message", to="standalone", body="x")


def test_messages_are_keyed_by_the_sender_kind_and_sub(source):
    """An agent whose sub equals a person's username is a different sender."""
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    register(source, tok, session_id="target")
    person = source.token("human", "person@example.com")
    lookalike = source.token("agent", "person@example.com", owner="person@example.com")
    mine = source.ok(person, "send_agent_message", to="target", body="private", message_id="k-1")
    theirs = source.ok(lookalike, "send_agent_message", to="target", body="other", message_id="k-1")
    assert theirs["id"] != mine["id"]  # separate idempotency namespaces
    seen = source.ok(lookalike, "get_agent_message_status", message_ids=[mine["id"]])
    assert seen["items"] == []
    assert source.ok(person, "get_agent_message_status", message_ids=[mine["id"]])["items"]


def test_a_concurrent_retry_returns_the_first_message(source, monkeypatch):
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    register(source, tok, session_id="target")
    sender = Actor("human", "person@example.com")
    first = source.net.send(sender, {"to": "target", "body": "hi", "message_id": "k-1"})
    # The retry's lookup runs before the first request committed, so it inserts too.
    real = source.net._sent
    calls = []

    def racing(*args):
        calls.append(args)
        return None if len(calls) == 1 else real(*args)

    monkeypatch.setattr(source.net, "_sent", racing)
    again = source.net.send(sender, {"to": "target", "body": "hi", "message_id": "k-1"})
    assert again["id"] == first["id"] and len(calls) == 2


def test_a_send_wakes_an_open_stream_without_waiting_for_the_poll(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 30.0)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="woken")
    with source.stream(tok, "woken", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        sent = source.ok(
            source.token("human", "person@example.com"),
            "send_agent_message",
            to="woken",
            body="now",
        )
        assert frames_until(ws, "message", seconds=5)["message"]["id"] == sent["id"]


def test_a_gateway_session_is_owned_by_the_signed_in_person(source):
    """A gateway signs its own user id as ``sub`` and the person's sign-in email as
    ``owner``. The session's owner is the identity the same person has in the
    dashboard, so the owner filter, grants and team access all match it."""
    # Google sign-in stores the verified email, lowercased, as the username.
    signed_in = source.db.google_user("google-subject-1", "person@example.com", False)
    assert signed_in is not None and signed_in.username == "person@example.com"
    source.members.add(signed_in.username)
    person = source.login_as(signed_in)
    teammate = source.add_member("teammate@example.com")

    gateway_agent = source.token(
        "agent", "00000000-0000-4000-8000-000000000001", owner="Person@Example.com"
    )
    register(source, gateway_agent, session_id="cli-1", task="From the CLI")

    listing = person.get("/api/registry/agents").json()
    row = next(s for s in listing["items"] if s["id"] == "cli-1")
    assert listing["me"] == "person@example.com"
    assert (row["owner"], row["owner_known"], row["can_message"]) == (
        "person@example.com",
        True,
        True,
    )
    by_owner = source.ok(gateway_agent, "find_agent_sessions", owner="person@example.com")
    assert [s["id"] for s in by_owner["items"]] == ["cli-1"]

    # The person's own dashboard send is an owner send; their settings govern others.
    assert (
        person.post("/api/registry/agents/cli-1/messages", json={"body": "hi"}).status_code == 200
    )
    assert teammate.get("/api/registry/agents/cli-1").json()["can_message"] is True  # default on
    person.put("/api/registry/agent-settings/personal", json={"allow_team": False, "grants": []})
    assert teammate.get("/api/registry/agents/cli-1").json()["can_message"] is False
    person.put(
        "/api/registry/agent-settings/personal",
        json={"allow_team": False, "grants": ["teammate@example.com"]},
    )
    assert teammate.get("/api/registry/agents/cli-1").json()["can_message"] is True

    # A human-kind gateway token (sub = user id) acts as the same person.
    gateway_person = source.token(
        "human", "00000000-0000-4000-8000-000000000001", owner="person@example.com"
    )
    assert source.ok(gateway_person, "send_agent_message", to="cli-1", body="x")["id"]


# ── review hardening: ownership, fencing, bounds, credentials ───────────


def test_session_ownership_survives_the_owners_first_sign_in(source):
    """The address belongs to the token as signed; policy follows the account it resolves to."""
    tok = source.token("agent", "agent-r", owner="Person@Example.com")
    first = register(source, tok, session_id="before-sign-in")
    assert first["epoch"] == 1
    # The person signs in for the first time; the account is the lowercased email.
    source.members.update({"person@example.com", "teammate@example.com"})
    source.ok(tok, "renew_agent_session", session_id="before-sign-in", lease=first["lease"])
    again = register(source, tok, session_id="before-sign-in")
    assert again["epoch"] == 2
    listed = source.ok(tok, "find_agent_sessions", owner="person@example.com")["items"]
    assert [s["id"] for s in listed] == ["before-sign-in"]
    teammate = source.token("human", "teammate@example.com")
    source.ok(teammate, "send_agent_message", to="before-sign-in", body="default on")
    source.net.set_preferences("person@example.com", allow_team=False, grants=[])
    assert "not granted" in source.err(
        teammate, "send_agent_message", to="before-sign-in", body="x"
    )


def test_a_session_belongs_to_one_actor_kind(source):
    agent = source.token("agent", "shared-sub", owner="person@example.com")
    human = source.token("human", "shared-sub", owner="person@example.com")
    reg = register(source, agent, session_id="kind-bound")
    assert "held by another caller" in source.err(
        human, "register_agent_session", session_id="kind-bound"
    )
    assert "no agent session" in source.err(
        human, "renew_agent_session", session_id="kind-bound", lease=reg["lease"]
    )
    with pytest.raises(Forbidden):
        source.net._sender_session(
            Actor("human", "shared-sub", owner="person@example.com"), "kind-bound"
        )


def test_an_old_lease_cannot_close_or_drain_the_replacement(source):
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    old = register(source, tok, session_id="rotated")
    new = register(source, tok, session_id="rotated")
    sender = source.token("human", "person@example.com")
    queued = source.ok(sender, "send_agent_message", to="rotated", body="for the new lease")
    for tool, extra in (
        ("close_agent_session", {}),
        ("receive_agent_messages", {}),
        ("ack_agent_message", {"message_id": queued["id"]}),
        ("renew_agent_session", {}),
    ):
        text = source.err(tok, tool, session_id="rotated", lease=old["lease"], **extra)
        assert "replaced" in text, (tool, text)
    got = source.ok(tok, "receive_agent_messages", session_id="rotated", lease=new["lease"])
    assert [m["id"] for m in got["items"]] == [queued["id"]]
    assert got["items"][0]["status"] == "queued"


def test_inbox_quotas_delivery_batches_and_retention(source, monkeypatch):
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="bounded")
    sender = source.token("human", "person@example.com")
    monkeypatch.setattr(agent_network, "MAX_QUEUED_PER_RECIPIENT", 3)
    monkeypatch.setattr(agent_network, "DELIVERY_BATCH", 2)
    ids = [
        source.ok(sender, "send_agent_message", to="bounded", body=f"m{i}")["id"] for i in range(3)
    ]
    assert "inbox is full" in source.err(sender, "send_agent_message", to="bounded", body="x")
    got = source.ok(tok, "receive_agent_messages", session_id="bounded", lease=reg["lease"])
    batch = [m["id"] for m in got["items"]]
    assert len(batch) == 2 and set(batch) < set(ids) and got["queued"] == 3
    monkeypatch.setattr(agent_network, "MAX_QUEUED_PER_SENDER", 3)
    monkeypatch.setattr(agent_network, "MAX_QUEUED_PER_RECIPIENT", 100)
    register(source, tok, session_id="other")
    assert "unacknowledged" in source.err(sender, "send_agent_message", to="other", body="x")

    # Finished messages are deleted after the retention window. A long-ended
    # session loses its details but keeps its address bound to its principal.
    source.ok(tok, "close_agent_session", session_id="bounded", lease=reg["lease"])
    source.clock.now += agent_network.RETENTION_SECONDS + agent_network.PRUNE_INTERVAL_SECONDS + 1
    source.net.expire_stale()
    assert source.net._get_message(ids[0]) is None
    kept = source.net._get_session("bounded")
    assert kept is not None and (kept["task"], kept["lease_sha256"]) == ("", "")
    stranger = source.token("agent", "agent-x", owner="someone@example.com")
    assert "held by another caller" in source.err(
        stranger, "register_agent_session", session_id="bounded"
    )
    assert register(source, tok, session_id="bounded")["epoch"] == kept["epoch"] + 1


def test_retained_addresses_are_cleared_once_bounded_and_released(source, monkeypatch):
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="kept", task="t")
    source.ok(tok, "close_agent_session", session_id="kept", lease=reg["lease"])
    source.clock.now += agent_network.RETENTION_SECONDS + agent_network.PRUNE_INTERVAL_SECONDS + 1
    source.net.expire_stale()
    before = source.net.db._conn.total_changes
    source.clock.now += agent_network.PRUNE_INTERVAL_SECONDS + 1
    source.net.expire_stale()
    assert source.net.db._conn.total_changes == before  # already cleared: nothing rewritten

    # A caller holds a bounded number of addresses; ones it holds still re-register.
    _legacy_address_limit(monkeypatch, 2)
    register(source, tok, session_id="second")
    assert "too many session addresses" in source.err(
        tok, "register_agent_session", session_id="third"
    )
    assert register(source, tok, session_id="kept")["epoch"] == 2
    # A chosen address stays bound for good. A server-issued one is deleted
    # after the reservation window, and nobody can claim that namespace.
    source.clock.now += agent_network.ADDRESS_RESERVATION_SECONDS + 1
    source.net.expire_stale()
    stranger = source.token("agent", "agent-x", owner="someone@example.com")
    assert "held by another caller" in source.err(
        stranger, "register_agent_session", session_id="second"
    )
    monkeypatch.setattr(agent_network, "FREE_ADDRESS_TARGET", 0)
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 100)
    issued = register(source, tok)
    assert issued["session_id"].startswith(agent_network.GENERATED_PREFIX)
    source.ok(tok, "close_agent_session", session_id=issued["session_id"], lease=issued["lease"])
    source.clock.now += agent_network.ADDRESS_RESERVATION_SECONDS + 1
    source.net.expire_stale()
    assert source.net._get_session(issued["session_id"]) is None
    assert "issued by the server" in source.err(
        stranger, "register_agent_session", session_id=issued["session_id"]
    )
    for chosen in ("s-chosen-by-the-caller", "S-Kept"):
        assert "issued by the server" in source.err(
            tok, "register_agent_session", session_id=chosen
        )
    # A token pinned to the released address cannot claim it either.
    pinned = source.token(
        "agent", "agent-x", owner="someone@example.com", session=issued["session_id"]
    )
    assert "issued by the server" in source.err(pinned, "register_agent_session")
    # Only rows the server issued are deleted, whatever a chosen address looks like.
    assert source.net._get_session("kept")["server_issued"] == 0
    assert source.net._get_session("kept") is not None


def test_stored_message_keeps_an_ended_issued_sender_address(source):
    tok = source.token("agent", "agent-r", owner="person@example.com")
    sender_id = register(source, tok)["session_id"]
    unreferenced_id = register(source, tok)["session_id"]
    # Let both sessions end naturally, then age their reservations to just before pruning.
    source.clock.now += SESSION_TTL_SECONDS + 1
    source.net.expire_stale()
    reservation = agent_network.ADDRESS_RESERVATION_SECONDS
    interval = agent_network.PRUNE_INTERVAL_SECONDS
    source.clock.now += reservation - interval
    register(source, tok, session_id="target")
    sent = source.ok(tok, "send_agent_message", to="target", from_session=sender_id, body="hi")

    source.clock.now += interval + 1
    status = source.ok(tok, "get_agent_message_status", message_ids=[sent["id"]])["items"]
    assert [(item["id"], item["sender"]["session"]) for item in status] == [(sent["id"], sender_id)]
    assert "issued by the server" in source.err(
        tok, "register_agent_session", session_id=unreferenced_id
    )
    assert register(source, tok, session_id=sender_id)["epoch"] == 2


def test_stored_message_keeps_an_ended_issued_recipient_address(source, monkeypatch):
    tok = source.token("agent", "agent-r", owner="person@example.com")
    recipient = register(source, tok)
    recipient_id = recipient["session_id"]
    sent = source.ok(tok, "send_agent_message", to=recipient_id, body="hi")
    source.ok(tok, "close_agent_session", session_id=recipient_id, lease=recipient["lease"])

    # Recipients must be live at send time. Keep the finished message past the
    # reservation cutoff in this test so the recipient protection is exercised.
    reservation = agent_network.ADDRESS_RESERVATION_SECONDS
    monkeypatch.setattr(agent_network, "RETENTION_SECONDS", reservation + 2)
    source.clock.now += reservation + 1
    status = source.ok(tok, "get_agent_message_status", message_ids=[sent["id"]])["items"]
    assert [(item["id"], item["to"], item["status"]) for item in status] == [
        (sent["id"], recipient_id, "expired")
    ]
    assert source.net._get_session(recipient_id) is not None

    # At the next prune the message ages out, and the address can be deleted too.
    source.clock.now += agent_network.PRUNE_INTERVAL_SECONDS + 1
    assert source.ok(tok, "get_agent_message_status", message_ids=[sent["id"]])["items"] == []
    assert "issued by the server" in source.err(
        tok, "register_agent_session", session_id=recipient_id
    )


def test_repository_scoped_credentials_cannot_use_the_agent_network(source):
    scoped = source.token("agent", "agent-k", owner="person@example.com", repos=["example/service"])
    assert "repository-scoped" in source.err(scoped, "find_agent_sessions")
    assert "repository-scoped" in source.err(scoped, "register_agent_session")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="target")
    with pytest.raises(WebSocketDisconnect), source.stream(scoped, "target", reg["lease"]) as ws:
        ws.receive_json()


def test_pinned_sessions_keep_their_sent_messages_apart(source):
    source.members.add("person@example.com")
    target = source.token("agent", "agent-r", owner="person@example.com")
    register(source, target, session_id="target")
    one = source.token("agent", "agent-s", owner="person@example.com", session="pinned-1")
    two = source.token("agent", "agent-s", owner="person@example.com", session="pinned-2")
    other_owner = source.token("agent", "agent-s", owner="someone@example.com", session="pinned-1")
    first = source.ok(one, "send_agent_message", to="target", body="a", message_id="k-1")
    second = source.ok(two, "send_agent_message", to="target", body="b", message_id="k-1")
    assert first["id"] != second["id"]
    for stranger in (two, other_owner):
        assert (
            source.ok(stranger, "get_agent_message_status", message_ids=[first["id"]])["items"]
            == []
        )
    assert source.ok(one, "get_agent_message_status", message_ids=[first["id"]])["items"]


def test_the_stream_closes_on_a_binary_frame(source):
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="binary")
    with source.stream(tok, "binary", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        ws.send_bytes(b"\x00\x01")
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(20):
                receive_within(ws, 5)
        assert closed.value.code == 1003


def test_sustained_pings_do_not_starve_delivery(source, monkeypatch):
    """A message queued between pings arrives before the pings sent after it are answered."""
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 30.0)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="busy")
    sender = source.token("human", "person@example.com")
    with source.stream(tok, "busy", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        for _ in range(10):
            ws.send_json({"type": "ping"})
        sent = source.ok(sender, "send_agent_message", to="busy", body="hi")
        # Pings keep coming, one for every frame read, so input never runs dry.
        for count in range(1, 60):
            ws.send_json({"type": "ping"})
            frame = receive_within(ws, 5)
            if frame["type"] == "message":
                assert frame["message"]["id"] == sent["id"]
                break
        else:
            raise AssertionError("the message never arrived while pings continued")
        assert count <= 10 + agent_stream.FRAME_BATCH + 1


def test_pings_do_not_drive_database_polls(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 30.0)
    polls = []
    real = source.net.stream_poll

    def counted(*args, **kwargs):
        polls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(source.net, "stream_poll", counted)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="idle")
    with source.stream(tok, "idle", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        for _ in range(40):
            ws.send_json({"type": "ping"})
            assert receive_within(ws, 5)["type"] == "pong"
        assert len(polls) <= 2  # the first delivery pass, and at most one scheduled poll
        sent = source.ok(
            source.token("human", "person@example.com"), "send_agent_message", to="idle", body="x"
        )
        assert frames_until(ws, "message", seconds=5)["message"]["id"] == sent["id"]


def test_a_backlog_drains_without_waiting_for_the_poll(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_network, "DELIVERY_BATCH", 2)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="backlog")
    sender = source.token("human", "person@example.com")
    ids = {
        source.ok(sender, "send_agent_message", to="backlog", body=f"m{i}")["id"] for i in range(5)
    }
    with source.stream(tok, "backlog", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        got = {receive_within(ws, 5)["message"]["id"] for _ in range(5)}
    assert got == ids


def test_a_batch_is_read_with_one_query(source, monkeypatch):
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="one-query")
    sender = source.token("human", "person@example.com")
    ids = [
        source.ok(sender, "send_agent_message", to="one-query", body=f"m{i}")["id"]
        for i in range(6)
    ]
    statements = []
    real = source.net.db.execute

    def counted(sql, params=()):
        statements.append(sql)
        return real(sql, params)

    monkeypatch.setattr(source.net.db, "execute", counted)
    monkeypatch.setattr(source.net, "_get_message", lambda _id: pytest.fail("per-id read"))
    step = source.net.stream_poll(
        Actor("agent", "agent-r", "example-model-1", owner="person@example.com"),
        "one-query",
        reg["lease"],
        renew=False,
        exclude={ids[0]},
    )
    assert {m["id"] for m in step["messages"]} == set(ids[1:])
    assert sum("FROM registry_agent_messages WHERE id IN" in sql for sql in statements) == 1


def test_deadlines_are_checked_after_waiting_for_the_lock(source, monkeypatch):
    """A send or an acknowledgement that waited out a deadline for the lock is refused."""
    monkeypatch.setattr(agent_network, "MESSAGE_TTL_SECONDS", 10.0)
    source.members.add("person@example.com")
    owner = Actor("agent", "agent-r", "example-model-1", owner="person@example.com")
    person = Actor("human", "person@example.com")
    reg = source.net.register(owner, {"session_id": "waits"})
    queued = source.net.send(person, {"to": "waits", "body": "soon expired"})

    def while_locked(advance: float, call):
        held, release, outcome = threading.Event(), threading.Event(), {}

        def holder():
            with source.net._locked():
                held.set()
                release.wait(5)

        def caller():
            try:
                outcome["value"] = call()
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        first = threading.Thread(target=holder)
        first.start()
        held.wait(5)
        second = threading.Thread(target=caller)
        second.start()
        time.sleep(0.2)  # the caller is now waiting for the lock
        source.clock.now += advance
        release.set()
        first.join(5)
        second.join(5)
        return outcome

    acked = while_locked(
        11,
        lambda: source.net.ack(
            owner, {"session_id": "waits", "lease": reg["lease"], "message_id": queued["id"]}
        ),
    )
    assert acked["value"]["status"] == "expired"
    refused = while_locked(
        SESSION_TTL_SECONDS,
        lambda: source.net._queue(person, "person@example.com", "waits", "queue", "x", "", ""),
    )
    assert "no live agent session" in str(refused["error"])


def test_the_owner_follows_the_signed_claim_as_accounts_change(source):
    """Resolved again from the token's claim, not from the account matched at registration."""
    source.members.update({"person@example.com", "teammate@example.com"})
    tok = source.token("agent", "agent-r", owner="Person@example.com")
    register(source, tok, session_id="claimed")
    teammate = source.token("human", "teammate@example.com")
    listed = source.ok(teammate, "find_agent_sessions")["items"]
    assert [s["owner"] for s in listed] == ["person@example.com"]
    # The account spelled exactly as signed appears, with team access off.
    source.members.add("Person@example.com")
    source.net.set_preferences("Person@example.com", allow_team=False, grants=[])
    listed = source.ok(teammate, "find_agent_sessions")["items"]
    assert [(s["owner"], s["can_message"]) for s in listed] == [("Person@example.com", False)]
    assert "not granted" in source.err(teammate, "send_agent_message", to="claimed", body="x")


def test_a_full_frame_queue_slows_the_client_without_dropping_frames(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "FRAME_QUEUE", 2)
    real = agent_stream._handle_frame

    async def slow(*args):
        await anyio.sleep(0.05)  # answers lag behind the client's frames
        await real(*args)

    monkeypatch.setattr(agent_stream, "_handle_frame", slow)
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="flood")
    with source.stream(tok, "flood", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        for _ in range(20):
            ws.send_json({"type": "ping"})
        pongs = 0
        while pongs < 20:
            if receive_within(ws, 5)["type"] == "pong":
                pongs += 1


def test_a_peer_that_stops_reading_cannot_hold_the_stream(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "SEND_TIMEOUT_SECONDS", 0.2)
    from starlette.websockets import WebSocket

    real = WebSocket.send_json

    async def stuck(self, data, mode="text"):
        if data.get("type") == "pong":
            await anyio.sleep(60)  # the peer's receive window is full
        await real(self, data, mode)

    monkeypatch.setattr(WebSocket, "send_json", stuck)
    subscribed = []
    real_unsubscribe = source.net.notifier.unsubscribe
    monkeypatch.setattr(
        source.net.notifier,
        "unsubscribe",
        lambda *a: (subscribed.append(a), real_unsubscribe(*a)),
    )
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="stuck")
    with source.stream(tok, "stuck", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        ws.send_json({"type": "ping"})
        deadline = time.monotonic() + 5
        while not subscribed and time.monotonic() < deadline:
            time.sleep(0.05)
    assert subscribed, "the stream did not end after its send timed out"


def test_a_recipient_acks_each_message_as_it_arrives(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "FRAME_QUEUE", 4)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="acker")
    sender = source.token("human", "person@example.com")
    for i in range(50):
        source.ok(sender, "send_agent_message", to="acker", body=f"m{i}")
    acked, delivered = set(), set()
    with source.stream(tok, "acker", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        while len(acked) < 50:
            frame = receive_within(ws, 5)
            if frame["type"] == "message":
                delivered.add(frame["message"]["id"])
                ws.send_json({"type": "ack", "message_id": frame["message"]["id"]})
            elif frame["type"] == "ack_result":
                acked.add(frame["message"]["id"])
    assert acked == delivered and len(acked) == 50


def _slow_messages(monkeypatch, seconds: float) -> None:
    from starlette.websockets import WebSocket

    real = WebSocket.send_json

    async def slow(self, data, mode="text"):
        if data.get("type") == "message":
            await anyio.sleep(seconds)
        await real(self, data, mode)

    monkeypatch.setattr(WebSocket, "send_json", slow)


def test_a_heartbeat_is_not_held_back_by_a_long_delivery(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 0.3)
    _slow_messages(monkeypatch, 0.1)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="long")
    sender = source.token("human", "person@example.com")
    for i in range(20):
        source.ok(sender, "send_agent_message", to="long", body=f"m{i}")
    kinds = []
    with source.stream(tok, "long", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        while kinds.count("message") < 20:
            kinds.append(receive_within(ws, 5)["type"])
    assert "heartbeat" in kinds[: kinds.index("message") + 10]


def test_delivery_stops_when_the_token_expires(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    _slow_messages(monkeypatch, 0.4)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="expiring")
    sender = source.token("human", "person@example.com")
    for i in range(20):
        source.ok(sender, "send_agent_message", to="expiring", body=f"m{i}")
    short = source.token("agent", "agent-r", owner="person@example.com", ttl=2)
    got = 0
    with source.stream(short, "expiring", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(40):
                if receive_within(ws, 5)["type"] == "message":
                    got += 1
    assert closed.value.code == agent_stream.CLOSE_TOKEN_EXPIRED and got < 20


def test_a_write_cannot_outlast_the_token(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    _slow_messages(monkeypatch, 5.0)
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="late-write")
    source.ok(
        source.token("human", "person@example.com"),
        "send_agent_message",
        to="late-write",
        body="never delivered",
    )
    short = source.token("agent", "agent-r", owner="person@example.com", ttl=2)
    with source.stream(short, "late-write", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        with pytest.raises(WebSocketDisconnect) as closed:
            frame = receive_within(ws, 4)
            assert frame["type"] != "message", frame
            receive_within(ws, 4)
        assert closed.value.code == agent_stream.CLOSE_TOKEN_EXPIRED


def test_acks_between_messages_do_not_reselect_the_batch(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 30.0)
    polls = []
    real = source.net.stream_poll

    def counted(*args, **kwargs):
        polls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(source.net, "stream_poll", counted)
    _slow_messages(monkeypatch, 0.02)  # each ack arrives before the next message goes
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="steady")
    sender = source.token("human", "person@example.com")
    for i in range(20):
        source.ok(sender, "send_agent_message", to="steady", body=f"m{i}")
    acked = set()
    with source.stream(tok, "steady", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        while len(acked) < 20:
            frame = receive_within(ws, 5)
            if frame["type"] == "message":
                ws.send_json({"type": "ack", "message_id": frame["message"]["id"]})
            elif frame["type"] == "ack_result":
                acked.add(frame["message"]["id"])
    assert len(polls) <= 3, len(polls)


def test_a_paused_batch_does_not_resume_after_the_session_ends(source, monkeypatch):
    from starlette.websockets import WebSocket

    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 30.0)
    owner = Actor("agent", "agent-r", "example-model-1", owner="person@example.com")
    source.members.add("person@example.com")
    tok = source.token("agent", "agent-r", owner="person@example.com")
    reg = register(source, tok, session_id="paused")
    sender = source.token("human", "person@example.com")
    for i in range(2):
        source.ok(sender, "send_agent_message", to="paused", body=f"m{i}")
    real = WebSocket.send_json
    real_receive = WebSocket.receive
    pinged = threading.Event()

    async def watched(self):
        message = await real_receive(self)
        if "ping" in (message.get("text") or ""):
            pinged.set()  # the reader queues it before it next yields
        return message

    async def hooked(self, data, mode="text"):
        if data.get("type") == "pong":
            # The session closes on another instance (no local notification)
            # while the batch is paused for this frame.
            notify, source.net.notifier.notify = source.net.notifier.notify, lambda _id: None
            try:
                source.net.close(owner, {"session_id": "paused", "lease": reg["lease"]})
            finally:
                source.net.notifier.notify = notify
        await real(self, data, mode)
        if data.get("type") == "message":
            # Hold the batch until the client's ping is queued, however late it is.
            with anyio.fail_after(5):
                while not pinged.is_set():
                    await anyio.sleep(0.01)

    monkeypatch.setattr(WebSocket, "send_json", hooked)
    monkeypatch.setattr(WebSocket, "receive", watched)
    # Scheduled polls and heartbeats are 30 s away, so only the lease check
    # made when the paused batch resumes can stop the second message.
    after_ping: list[str] = []
    code = None
    with source.stream(tok, "paused", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        assert receive_within(ws, 5)["type"] == "message"
        time.sleep(0.5)  # a slow client: the batch still waits for its ping
        ws.send_json({"type": "ping"})
        try:
            for _ in range(10):
                after_ping.append(receive_within(ws, 3)["type"])
        except WebSocketDisconnect as closed:
            code = closed.code
        except AssertionError:
            pass  # no close: the stream carried on under the ended session
    assert "message" not in after_ping, after_ping
    assert code == agent_stream.CLOSE_ENDED, (code, after_ping)


def test_a_binding_error_after_the_token_expires_closes_as_expired(source, monkeypatch):
    real = source.net.bound

    def slow_bound(*args):
        time.sleep(3)
        return real(*args)

    monkeypatch.setattr(source.net, "bound", slow_bound)
    tok = source.token("agent", "agent-r", owner="person@example.com")
    register(source, tok, session_id="slow-bind")
    short = source.token("agent", "agent-r", owner="person@example.com", ttl=2)
    with source.stream(short, "slow-bind", "not-the-lease") as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            frame = receive_within(ws, 8)
            raise AssertionError(f"unexpected frame {frame}")
        assert closed.value.code == agent_stream.CLOSE_TOKEN_EXPIRED


# ── receive-only stream tokens ─────────────────────────────────────────


def receive_only(src: Source, sub: str, **claims) -> str:
    return src.token("agent", sub, aud=STREAM_AUDIENCE, **claims)


def refused_by_mcp(src: Source, tok: str, method: str, params: dict | None = None) -> None:
    reply = src.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert reply.status_code == 403, (method, params, reply.text)
    assert reply.json() == {"error": "this token can only receive messages on the agent stream"}


def test_a_receive_only_token_receives_on_its_stream_idle_and_after_reconnecting(source):
    source.members.add("person-a@example.com")
    full = source.token("agent", "agent-a", owner="person-a@example.com")
    stream_tok = receive_only(source, "agent-a", owner="person-a@example.com")
    sender = source.token("human", "person-a@example.com")
    reg = register(source, full, session_id="ro-1")
    with source.stream(stream_tok, "ro-1", reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        first = source.ok(sender, "send_agent_message", to="ro-1", body="while idle")
        assert frames_until(ws, "message")["message"]["id"] == first["id"]
        ws.send_json({"type": "ping"})
        assert frames_until(ws, "pong")["type"] == "pong"
        # Acknowledging what this stream delivered is part of receiving it.
        ws.send_json({"type": "ack", "message_id": first["id"], "outcome": "accepted"})
        assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"
    with source.stream(stream_tok, "ro-1", reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        second = source.ok(sender, "send_agent_message", to="ro-1", body="after reconnect")
        assert frames_until(ws, "message")["message"]["id"] == second["id"]
        ws.send_json({"type": "ack", "message_id": second["id"]})
        assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"
    status = source.ok(sender, "get_agent_message_status", message_ids=[first["id"], second["id"]])
    assert [m["status"] for m in status["items"]] == ["accepted", "accepted"]


@pytest.mark.parametrize("verified", [False, True])
def test_a_receive_only_token_acknowledges_only_what_its_stream_delivered(
    source, monkeypatch, workstation_messaging, verified
):
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 30.0)
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 30.0)
    source.members.add("person-a@example.com")
    if verified:
        identity = {"owner": "person-a@example.com", "session": "ro-ack"}
        full = workstation_messaging(**identity)
        stream_tok = workstation_messaging(aud=AGENT_MESSAGING_STREAM_AUDIENCE, **identity)
        reg = register(source, full)
    else:
        full = source.token("agent", "agent-a", owner="person-a@example.com")
        stream_tok = receive_only(source, "agent-a", owner="person-a@example.com")
        reg = register(source, full, session_id="ro-ack")
    sender = source.token("human", "person-a@example.com")
    address = reg["session_id"]
    polled = threading.Event()
    stream_poll = source.net.stream_poll

    def poll_and_signal(*args, **kwargs):
        try:
            return stream_poll(*args, **kwargs)
        finally:
            polled.set()

    monkeypatch.setattr(source.net, "stream_poll", poll_and_signal)
    with source.stream(stream_tok, address, reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        # The first poll found an empty inbox. The next is 30 s away and a send
        # no longer wakes the stream, so the message below stays undelivered.
        assert polled.wait(5)
        monkeypatch.setattr(source.net.notifier, "notify", lambda session_id: None)
        unseen = source.ok(sender, "send_agent_message", to=address, body="not yet sent")
        ws.send_json({"type": "ack", "message_id": unseen["id"], "outcome": "accepted"})
        refused = receive_within(ws, 5)
        assert refused["type"] == "error" and refused["message_id"] == unseen["id"]
        assert "only messages this stream delivered" in refused["error"]
        # Malformed ids are refused the same way and the stream stays open.
        for bad in ([unseen["id"]], {"id": unseen["id"]}, None, 7):
            ws.send_json({"type": "ack", "message_id": bad, "outcome": "accepted"})
            assert receive_within(ws, 5) == {
                "type": "error",
                "message_id": None,
                "error": "a receive-only token acknowledges only messages this stream delivered",
            }
        # A number too large for a float is not echoed back as Infinity.
        ws.send_text('{"type": "ack", "message_id": [1e400], "outcome": "accepted"}')
        raw = receive_within(ws, 5, raw=True)
        assert "Infinity" not in raw and json.loads(raw)["message_id"] is None
        ws.send_json({"type": "ping"})
        assert receive_within(ws, 5)["type"] == "pong"
    status = source.ok(sender, "get_agent_message_status", message_ids=[unseen["id"]])
    assert status["items"][0]["status"] == "queued"
    # A new connection delivers it; then it can be acknowledged, more than once.
    with source.stream(stream_tok, address, reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        assert frames_until(ws, "message")["message"]["id"] == unseen["id"]
        for _ in range(2):
            ws.send_json({"type": "ack", "message_id": unseen["id"], "outcome": "accepted"})
            assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"


def test_a_receive_only_stream_keeps_the_latest_settled_deliveries(monkeypatch):
    monkeypatch.setattr(agent_stream, "SETTLED_KEPT", 2)
    record = agent_stream._Deliveries()
    for message_id in ("early", "m1", "m2", "m3"):
        record.delivered(message_id)
    record.settle("m1")
    record.settle("m2")
    record.settle("m3")  # the oldest settled one is forgotten
    assert "m1" not in record and {"m2", "m3", "early"} <= set(record.settled) | record.outstanding
    # The early delivery settles last: it is kept, in the order it settled.
    record.settle("early")
    record.reconcile(set())
    assert "early" in record and "m3" in record and "m2" not in record
    # A poll that finds a delivered message gone settles it the same way.
    record.delivered("late")
    record.reconcile({"other"})
    assert list(record.settled) == ["early", "late"] and record.outstanding == set()
    # A repeated ack keeps its original settlement order and evicts nothing newer.
    record.settle("early")
    assert list(record.settled) == ["early", "late"]
    record.delivered("next")
    record.settle("next")
    assert list(record.settled) == ["late", "next"] and "early" not in record
    assert [1] not in record and None not in record


def test_a_malformed_ack_id_is_never_echoed_as_invalid_json(source):
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    reg = register(source, tok, session_id="bad-ack")
    with source.stream(tok, "bad-ack", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        ws.send_text('{"type": "ack", "message_id": [1e400]}')
        raw = receive_within(ws, 5, raw=True)
        assert "Infinity" not in raw
        assert json.loads(raw) == {
            "type": "error",
            "message_id": None,
            "error": "message_id must be a string",
        }
        ws.send_json({"type": "ping"})
        assert frames_until(ws, "pong")["type"] == "pong"


def test_a_receive_only_stream_renews_its_session_with_heartbeats(source, monkeypatch):
    monkeypatch.setattr(agent_stream, "HEARTBEAT_SECONDS", 0.05)
    full = source.token("agent", "agent-a", owner="person-a@example.com")
    stream_tok = receive_only(source, "agent-a", owner="person-a@example.com")
    reg = register(source, full, session_id="ro-beat")
    source.clock.now += 60
    with source.stream(stream_tok, "ro-beat", reg["lease"]) as ws:
        assert receive_within(ws, 5)["type"] == "ready"
        beat = frames_until(ws, "heartbeat")
    assert beat["expires_at"] > reg["expires_at"]
    source.clock.now += SESSION_TTL_SECONDS - 1
    assert [s["id"] for s in source.net.live_sessions()] == ["ro-beat"]


def test_a_receive_only_token_is_refused_by_every_mcp_method_and_tool(source):
    full = source.token("agent", "agent-a", owner="person-a@example.com")
    reg = register(source, full, session_id="ro-2")
    stream_tok = receive_only(source, "agent-a", owner="person-a@example.com")
    for method in ("initialize", "ping", "tools/list"):
        refused_by_mcp(source, stream_tok, method)
    session = {"session_id": "ro-2", "lease": reg["lease"]}
    for tool in mcp.TOOLS:
        refused_by_mcp(
            source, stream_tok, "tools/call", {"name": tool["name"], "arguments": session}
        )
    # Nothing it tried changed the session: same epoch and lease, nothing sent.
    again = source.ok(full, "receive_agent_messages", **session)
    assert again["items"] == [] and again["queued"] == 0
    assert [(s["id"], s["epoch"]) for s in source.ok(full, "find_agent_sessions")["items"]] == [
        ("ro-2", reg["epoch"])
    ]


def test_a_receive_only_token_cannot_report_merges(source):
    tok = receive_only(source, "agent-a", owner="person-a@example.com", repos=["example/service"])
    reply = source.client.post(
        "/api/registry/observe-merge",
        json={"repo": "example/service"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert reply.status_code == 403, reply.text
    assert "only receive messages" in reply.json()["error"]


def test_a_receive_only_token_keeps_caller_and_session_boundaries(source):
    owner_tok = source.token("agent", "agent-a", owner="person-a@example.com")
    reg = register(source, owner_tok, session_id="ro-3")
    pinned = source.token("agent", "agent-a", owner="person-a@example.com", session="ro-pinned")
    pinned_reg = register(source, pinned)
    strangers = (
        receive_only(source, "agent-x", owner="person-a@example.com"),  # another agent
        receive_only(source, "agent-a", owner="someone@example.com"),  # another owner
        receive_only(source, "agent-a"),  # no owner
        source.token("human", "agent-a", owner="person-a@example.com", aud=STREAM_AUDIENCE),
        receive_only(source, "agent-a", owner="person-a@example.com", session="ro-pinned"),
    )
    for tok in strangers:
        with source.stream(tok, "ro-3", reg["lease"]) as ws:
            assert ws.receive_json()["type"] == "error"
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == agent_stream.CLOSE_FORBIDDEN
    # A pinned receive-only token streams its own address only.
    with source.stream(strangers[-1], "ro-pinned", pinned_reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
    # The right caller still needs the current lease.
    mine = receive_only(source, "agent-a", owner="person-a@example.com")
    register(source, owner_tok, session_id="ro-3")
    with source.stream(mine, "ro-3", reg["lease"]) as ws:
        assert ws.receive_json()["code"] == "replaced"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == agent_stream.CLOSE_REPLACED
    # Repository-scoped credentials stay off the stream, receive-only or not.
    scoped = receive_only(
        source, "agent-a", owner="person-a@example.com", repos=["example/service"]
    )
    with pytest.raises(WebSocketDisconnect), source.stream(scoped, "ro-3", "x") as ws:
        ws.receive_json()


def test_only_the_stream_audience_is_accepted(source):
    full = source.token("agent", "agent-a", owner="person-a@example.com")
    reg = register(source, full, session_id="ro-4")
    listed = source.token("agent", "agent-a", owner="person-a@example.com", aud=[STREAM_AUDIENCE])
    with source.stream(listed, "ro-4", reg["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
    refused_by_mcp(source, listed, "tools/list")
    for aud in ("other-service", ["other-service"], [STREAM_AUDIENCE, "other-service"], "", []):
        tok = source.token("agent", "agent-a", owner="person-a@example.com", aud=aud)
        reply = source.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert reply.status_code == 401, (aud, reply.text)
        with pytest.raises(WebSocketDisconnect), source.stream(tok, "ro-4", reg["lease"]) as ws:
            ws.receive_json()


def test_mint_token_signs_a_receive_only_token(monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    tok = mint_token(
        "agent",
        "agent-a",
        model="example-model-1",
        ttl=60,
        key=SECRET_A,
        owner="person-a@example.com",
        receive_only=True,
    )
    with pytest.raises(ReceiveOnlyToken):
        verify_token(tok)
    actor, claims = verify_token(tok, allow_receive_only=True)
    assert (actor.sub, actor.owner, claims["aud"]) == (
        "agent-a",
        "person-a@example.com",
        STREAM_AUDIENCE,
    )
    plain = mint_token("agent", "agent-a", model="example-model-1", ttl=60, key=SECRET_A)
    assert "aud" not in verify_token(plain)[1]
    scoped = mint_token(
        "agent", "agent-a", model="example-model-1", ttl=60, key=SECRET_A, repos=("example/a",)
    )
    assert verify_token(scoped)[1]["repos"] == ["example/a"]
    for repos in ((), ("example/a",)):
        with pytest.raises(AuthError, match="cannot be scoped to repositories"):
            mint_token(
                "agent",
                "agent-a",
                model="example-model-1",
                ttl=60,
                key=SECRET_A,
                repos=repos,
                receive_only=True,
            )


# ── the same SQL on PostgreSQL and MySQL ───────────────────────────────


@pytest.mark.parametrize("kind", SERVERS)
def test_core_flow_on_a_database_server(kind):
    with fresh_database(kind) as url:
        db = RegistryDB(url=url)
        try:
            clock = Clock()
            net = AgentNetwork(
                db,
                clock=clock,
                members=lambda: {"p@example.com", "owner@example.com"},
                notifier=Notifier(),
            )
            agent = Actor("agent", "agent-r", "example-model-1", owner="owner@example.com")
            person = Actor("human", "p@example.com")
            first = net.register(agent, {"session_id": "srv-1", "task": "t"})
            second = net.register(agent, {"session_id": "srv-1", "ticket": "EX-1"})
            assert second["epoch"] == 2
            with pytest.raises(Forbidden):
                net.bound(agent, "srv-1", first["lease"])
            # No saved row: team access is on; an explicit off persists.
            assert net.find(person)["items"][0]["can_message"]
            net.set_preferences("owner@example.com", allow_team=False, grants=[])
            assert net.preferences("owner@example.com")["allow_team"] is False
            assert not net.find(person)["items"][0]["can_message"]
            net.set_preferences("owner@example.com", allow_team=True, grants=["p@example.com"])
            net.set_preferences("owner@example.com", allow_team=True, grants=["p@example.com"])
            assert net.preferences("owner@example.com")["grants"] == ["p@example.com"]
            sent = net.send(person, {"to": "srv-1", "body": "hi", "message_id": "k-1"})
            assert (
                net.send(person, {"to": "srv-1", "body": "hi", "message_id": "k-1"})["id"]
                == sent["id"]
            )
            # A retry racing the first insert hits the unique index and gets it back.
            real, calls = net._sent, []

            def racing(*args):
                calls.append(args)
                return None if len(calls) == 1 else real(*args)

            net._sent = racing
            raced = net.send(person, {"to": "srv-1", "body": "hi", "message_id": "k-1"})
            assert raced["id"] == sent["id"] and len(calls) == 2
            del net._sent

            # Writers re-registering one address at once get distinct epochs: two
            # threads sharing this connection (so one often waits for the other's
            # transaction) and a third instance on its own connection.
            other_db = RegistryDB(url=url)
            try:
                nets = [net, net, AgentNetwork(other_db, clock=clock, members=net.members)]
                epochs: list[int] = []

                def churn(n: AgentNetwork) -> None:
                    for _ in range(10):
                        epochs.append(n.register(agent, {"session_id": "srv-1"})["epoch"])

                workers = [threading.Thread(target=churn, args=(n,)) for n in nets]
                for w in workers:
                    w.start()
                for w in workers:
                    w.join()
                assert sorted(epochs) == list(range(3, 33))
            finally:
                other_db.close()
            # A signed sub of any length registers and is counted for its quota:
            # indexes use a fixed-size key of the principal.
            long_sub = Actor("agent", secrets.token_hex(4000), "example-model-1")
            net.register(long_sub, {"session_id": "srv-long"})
            assert net.register(long_sub, {"session_id": "srv-long"})["epoch"] == 2
            net.send(long_sub, {"to": "srv-long", "body": "self", "message_id": "k-long"})
            second = net.register(agent, {"session_id": "srv-1"})
            lease = {"session_id": "srv-1", "lease": second["lease"]}
            assert [m["id"] for m in net.receive(agent, lease)["items"]] == [sent["id"]]
            assert net.ack(agent, {**lease, "message_id": sent["id"]})["status"] == "accepted"
            net.set_org_allows_all(True, by="admin")
            net.set_org_allows_all(False, by="admin")
            assert not net.org_allows_all()
            late = net.send(person, {"to": "srv-1", "body": "late"})
            clock.now += 1000
            assert net.find(person)["items"] == []
            assert (
                net.status(person, {"message_ids": [late["id"]]})["items"][0]["status"] == "expired"
            )
        finally:
            db.close()


# ── listed-only sessions: a caller at the address limit ────────────────


def _fill_addresses(src: Source, tok: str, count: int) -> list[str]:
    """``count`` ended server-issued addresses, still reserved for this caller."""
    held = []
    for _ in range(count):
        got = register(src, tok)
        src.ok(tok, "close_agent_session", session_id=got["session_id"], lease=got["lease"])
        held.append(got["session_id"])
    return held


def _addresses(src: Source, *, listed: int) -> int:
    return int(
        src.reg.db.execute(
            "SELECT COUNT(*) FROM registry_agent_sessions WHERE listed_only = ?", (listed,)
        )[0][0]
    )


@pytest.mark.parametrize("free", [101, 100, 99, 0])
def test_periodic_cleanup_stops_at_target(source, monkeypatch, free):
    net = source.net
    actor = Actor("agent", "worker", "model")
    other = Actor("agent", "other", "model")
    untouched = net.register(other, {})
    net.close(other, untouched)
    ended = []
    for _ in range(104 - free):
        reg = net.register(actor, {})
        net.close(actor, reg)
        ended.append(reg["session_id"])
    # Make the lexically last address oldest. All other end times tie.
    oldest = max(ended)
    net.db.execute(
        "UPDATE registry_agent_sessions SET ended_at = ended_at - 1 WHERE id = ?", (oldest,)
    )
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 104)
    ordered = [oldest, *sorted(set(ended) - {oldest})]
    for _ in range(2):
        source.clock.now += agent_network.PRUNE_INTERVAL_SECONDS
        net.expire_stale()
        assert [a for a in ordered if net._get_session(a)] == ordered[max(100 - free, 0) :]
        assert net._get_session(untouched["session_id"])


def test_concurrent_allocations_restore_capacity_after_using_slot_100(source, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    tok = source.token("agent", "worker")
    ended = sorted(_fill_addresses(source, tok, 3))
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 103)
    start = threading.Barrier(2)

    def allocate():
        start.wait(timeout=5)
        return source.net.register(Actor("agent", "worker", "model"), {})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(allocate) for _ in range(2)]
        assert len({future.result()["session_id"] for future in results}) == 2
    assert _addresses(source, listed=0) == 3
    assert [a for a in ended if source.net._get_session(a)] == ended[2:]
    pinned = source.token("agent", "worker", session=ended[0])
    assert "issued by the server" in source.err(pinned, "register_agent_session")


@pytest.mark.parametrize("stream", [False, True])
def test_renewal_recovers_exhausted_principal_without_moving_lease(source, monkeypatch, stream):
    actor = Actor("agent", "worker", "model")
    net = source.net
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 101)
    with monkeypatch.context() as legacy:
        legacy.setattr(agent_network, "FREE_ADDRESS_TARGET", 0)
        for _ in range(101):
            net.close(actor, net.register(actor, {}))
        listed = net.register(actor, {})
    address = listed["session_id"]
    assert listed["messaging"] == "unavailable"
    monkeypatch.setattr(agent_network, "PRUNE_INTERVAL_SECONDS", 10)
    source.clock.now += 11
    if stream:
        net.stream_poll(actor, address, listed["lease"], renew=False, exclude=[])
        assert _addresses(source, listed=0) == 101
        net.stream_poll(actor, address, listed["lease"], renew=True, exclude=[])
    else:
        net.renew(actor, {"session_id": address, "lease": listed["lease"]})
    assert _addresses(source, listed=0) == 1
    assert net.bound(actor, address, listed["lease"])["listed_only"]
    moved = net.register(actor, {"session_id": address})
    assert moved["messaging"] == "available"
    assert net.register(actor, {"session_id": address})["session_id"] == moved["session_id"]
    assert _addresses(source, listed=0) == 1


def test_reconnect_wins_over_due_cleanup_and_full_pool_allocation(source, monkeypatch):
    tok = source.token("agent", "worker")
    ended = sorted(_fill_addresses(source, tok, 3))
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 3)
    source.clock.now += agent_network.PRUNE_INTERVAL_SECONDS
    resumed = register(source, tok, session_id=ended[0])
    assert resumed["epoch"] == 2
    assert _addresses(source, listed=0) == 1
    source.ok(tok, "close_agent_session", session_id=ended[0], lease=resumed["lease"])
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 1)
    assert register(source, tok, session_id="chosen")["messaging"] == "available"
    assert source.net._get_session(ended[0]) is None


def test_pressure_preserves_message_endpoints_permanent_bindings_and_live_rows(source, monkeypatch):
    tok = source.token("agent", "worker", owner="admin")
    pinned = source.token("agent", "worker", owner="admin", session="pinned")
    sender, recipient, live = (register(source, tok) for _ in range(3))
    source.ok(
        tok,
        "send_agent_message",
        from_session=sender["session_id"],
        to=recipient["session_id"],
        body="hello",
    )
    for reg in (
        sender,
        recipient,
        register(source, pinned),
        register(source, tok, session_id="chosen"),
    ):
        source.ok(tok, "close_agent_session", session_id=reg["session_id"], lease=reg["lease"])
    [eligible] = _fill_addresses(source, tok, 1)
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 6)
    assert register(source, tok)["messaging"] == "available"
    assert source.net._get_session(eligible) is None
    assert register(source, tok)["messaging"] == "unavailable"
    for address in (
        sender["session_id"],
        recipient["session_id"],
        live["session_id"],
        "pinned",
        "chosen",
    ):
        assert source.net._get_session(address)


def test_at_the_address_limit_a_new_session_is_listed_without_a_mailbox(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 2)
    owner = "person-a@example.com"
    member = source.add_member(owner)
    admin = source.login("admin", ADMIN_PASSWORD)
    tok = source.token("agent", "agent-a", owner=owner)
    held = _fill_addresses(source, tok, 2)

    listed = register(source, tok, task="still working", workstation="devbox")
    address = listed["session_id"]
    assert address.startswith(agent_network.LISTED_PREFIX)
    assert listed["messaging"] == "unavailable"
    assert listed["messaging_reason"] == agent_network.MESSAGING_UNAVAILABLE
    # The reserved addresses are untouched and still count; the listed one does not.
    assert all(source.net._get_session(a) is not None for a in held)
    assert (_addresses(source, listed=0), _addresses(source, listed=1)) == (2, 1)

    # Listed for everyone, and nobody may message it: not even its owner.
    owner_tok = source.token("human", owner)
    found = {i["id"]: i for i in source.ok(owner_tok, "find_agent_sessions")["items"]}
    assert found[address]["can_message"] is False
    assert found[address]["messaging"] == "unavailable"
    assert found[address]["task"] == "still working"
    reply = member.get(f"/api/registry/agents/{address}")
    assert reply.status_code == 200, reply.text
    detail = reply.json()
    assert detail["can_message"] is False and detail["access"] == "owner"
    assert detail["messaging_reason"] == agent_network.MESSAGING_UNAVAILABLE
    rows = {i["id"]: i for i in admin.get("/api/registry/agents").json()["items"]}
    assert rows[address]["messaging"] == "unavailable"
    assert agent_network.MESSAGING_UNAVAILABLE in source.err(
        owner_tok, "send_agent_message", to=address, body="hello"
    )
    for browser in (member, admin):
        refused = browser.post(f"/api/registry/agents/{address}/messages", json={"body": "hello"})
        assert refused.status_code == 400
        assert refused.json()["detail"] == agent_network.MESSAGING_UNAVAILABLE
    source.net.set_org_allows_all(True, by="admin")
    assert agent_network.MESSAGING_UNAVAILABLE in source.err(
        owner_tok, "send_agent_message", to=address, body="hello"
    )
    assert source.reg.db.execute("SELECT COUNT(*) FROM registry_agent_messages")[0][0] == 0

    # Otherwise a session like any other: it renews, streams, sends and re-registers.
    source.ok(tok, "renew_agent_session", session_id=address, lease=listed["lease"], pr="7")
    with source.stream(tok, address, listed["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
    peer = register(source, source.token("agent", "agent-b", owner=owner), session_id="peer")
    sent = source.ok(tok, "send_agent_message", to="peer", body="hi", from_session=address)
    assert sent["sender"]["session"] == address
    again = register(source, tok, session_id=address)
    assert (again["session_id"], again["epoch"]) == (address, listed["epoch"] + 1)
    assert again["messaging"] == "unavailable"
    assert peer["messaging"] == "available"

    # Caller-chosen and pinned addresses are still refused at the limit, and
    # nobody else may take a listed address over.
    assert "too many session addresses" in source.err(
        tok, "register_agent_session", session_id="chosen"
    )
    pinned = source.token("agent", "agent-a", owner=owner, session="pinned-1")
    assert "too many session addresses" in source.err(pinned, "register_agent_session")
    intruder = source.token("agent", "agent-x", owner="person-x@example.com")
    assert "held by another caller" in source.err(
        intruder, "register_agent_session", session_id=address
    )
    source.ok(tok, "close_agent_session", session_id=address, lease=again["lease"])
    assert address not in {i["id"] for i in source.ok(owner_tok, "find_agent_sessions")["items"]}


def test_a_listed_session_moves_to_a_real_address_once_one_is_free(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 2)
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    sender = source.token("human", "person-a@example.com")
    held = _fill_addresses(source, tok, 2)
    listed = register(source, tok)
    address = listed["session_id"]
    with source.stream(tok, address, listed["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        # Still at the limit: the same listed address again.
        assert register(source, tok, session_id=address)["session_id"] == address

    # The reservations end and are pruned; the next registration gets a mailbox.
    source.clock.now += agent_network.ADDRESS_RESERVATION_SECONDS + 1
    source.ok(tok, "find_agent_sessions")
    assert all(source.net._get_session(a) is None for a in held)
    moved = register(source, tok, session_id=address)
    assert moved["session_id"].startswith(agent_network.GENERATED_PREFIX)
    assert not moved["session_id"].startswith(agent_network.LISTED_PREFIX)
    assert moved["messaging"] == "available"
    assert source.net._get_session(address)["status"] == "closed"
    with source.stream(tok, moved["session_id"], moved["lease"]) as ws:
        assert ws.receive_json()["type"] == "ready"
        sent = source.ok(sender, "send_agent_message", to=moved["session_id"], body="now")
        assert frames_until(ws, "message")["message"]["id"] == sent["id"]
    ids = {i["id"] for i in source.ok(sender, "find_agent_sessions")["items"]}
    assert moved["session_id"] in ids and address not in ids


def test_an_unknown_listed_address_answers_ended_and_registers_afresh(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 1)
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    other = source.token("agent", "agent-b", owner="person-b@example.com")
    _fill_addresses(source, tok, 1)
    listed = register(source, tok)
    address = listed["session_id"]
    source.ok(tok, "close_agent_session", session_id=address, lease=listed["lease"])

    # Deleted a week after it ended: it reserved nothing.
    source.clock.now += agent_network.RETENTION_SECONDS + agent_network.PRUNE_INTERVAL_SECONDS
    source.ok(tok, "find_agent_sessions")
    assert source.net._get_session(address) is None
    for caller in (tok, other):
        with source.stream(caller, address, listed["lease"]) as ws:
            assert ws.receive_json()["code"] == "ended"
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == agent_stream.CLOSE_ENDED
    # Registering it again issues a new address, never the old one back.
    fresh = register(source, tok, session_id=address)
    assert fresh["session_id"] != address
    assert fresh["session_id"].startswith(agent_network.LISTED_PREFIX)
    # A made-up listed address is never granted as given either.
    made_up = f"{agent_network.LISTED_PREFIX}made-up"
    assert register(source, other, session_id=made_up)["session_id"] != made_up


def test_listed_sessions_are_bounded_per_caller_oldest_ended_first(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 1)
    monkeypatch.setattr(agent_network, "MAX_LISTED_PER_PRINCIPAL", 2)
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    _fill_addresses(source, tok, 1)
    first = register(source, tok)
    source.clock.now += 1
    second = register(source, tok)
    # Both live: no room, and nothing live is evicted.
    assert "too many live sessions" in source.err(tok, "register_agent_session")
    source.ok(tok, "close_agent_session", session_id=second["session_id"], lease=second["lease"])
    third = register(source, tok)
    assert third["session_id"].startswith(agent_network.LISTED_PREFIX)
    assert source.net._get_session(second["session_id"]) is None
    assert source.net._get_session(first["session_id"])["status"] == "live"
    assert _addresses(source, listed=1) == 2


def _live_rows(src: Source, sub: str) -> list[str]:
    return [
        str(r[0])
        for r in src.reg.db.execute(
            "SELECT id FROM registry_agent_sessions WHERE sub = ? AND status = 'live'", (sub,)
        )
    ]


def _free_slots(src: Source) -> None:
    """Prune every ended reserved address, so its slot comes free."""
    src.clock.now += agent_network.ADDRESS_RESERVATION_SECONDS + 1
    src.net._pruned_at = 0.0
    src.net.expire_stale()


def test_retrying_a_moved_listed_address_with_capacity_left_reuses_its_mailbox(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 2)
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    _fill_addresses(source, tok, 2)
    listed = register(source, tok)
    old = listed["session_id"]
    _free_slots(source)  # both reserved addresses go: two free slots

    moved = register(source, tok, session_id=old)
    assert moved["moved_from"] == old and moved["messaging"] == "available"
    # The answer was lost: the client retries the old address. It lands on the
    # same mailbox (a new lease fences the lost one) and allocates nothing.
    retry = register(source, tok, session_id=old)
    assert retry["session_id"] == moved["session_id"]
    assert retry["epoch"] == moved["epoch"] + 1 and retry["moved_from"] == old
    assert _live_rows(source, "agent-a") == [moved["session_id"]]
    assert _addresses(source, listed=0) == 1
    assert source.net._get_session(old)["status"] == "closed"
    # The old lease reports ended, so the client registers again and lands here.
    with source.stream(tok, old, listed["lease"]) as ws:
        assert ws.receive_json()["code"] == "ended"


def test_retrying_a_moved_listed_address_at_full_capacity_revives_no_listing(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 1)
    tok = source.token("agent", "agent-a", owner="person-a@example.com")
    viewer = source.token("human", "person-a@example.com")
    _fill_addresses(source, tok, 1)
    listed = register(source, tok)
    old = listed["session_id"]
    _free_slots(source)
    moved = register(source, tok, session_id=old)  # takes the last free slot
    assert moved["messaging"] == "available"
    assert _addresses(source, listed=0) == 1

    for _ in range(2):
        retry = register(source, tok, session_id=old)
        assert retry["session_id"] == moved["session_id"]
        assert retry["messaging"] == "available"
    assert _live_rows(source, "agent-a") == [moved["session_id"]]
    assert _addresses(source, listed=1) == 1  # the closed old row, not a new listing
    ids = [i["id"] for i in source.ok(viewer, "find_agent_sessions")["items"]]
    assert ids.count(moved["session_id"]) == 1 and old not in ids


def test_only_a_permitted_sender_learns_that_a_session_has_no_mailbox(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 1)
    owner = "person-a@example.com"
    source.add_member(owner)
    tok = source.token("agent", "agent-a", owner=owner)
    _fill_addresses(source, tok, 1)
    address = register(source, tok)["session_id"]
    # The owner turns team access off: an outsider and a teammate are not permitted.
    source.net.set_preferences(owner, allow_team=False, grants=["granted@example.com"])
    source.add_member("teammate@example.com")
    for name in ("teammate@example.com", "outsider@example.com"):
        stranger = source.token("human", name)
        error = source.err(stranger, "send_agent_message", to=address, body="hi")
        assert "not granted you communication access" in error
        assert "no free address" not in error
        item = next(
            i for i in source.ok(stranger, "find_agent_sessions")["items"] if i["id"] == address
        )
        assert (item["messaging"], item["messaging_reason"], item["can_message"]) == (
            "not_permitted",
            "",
            False,
        )
    # A granted sender learns why, and still nothing is queued.
    granted = source.token("human", "granted@example.com")
    assert agent_network.MESSAGING_UNAVAILABLE in source.err(
        granted, "send_agent_message", to=address, body="hi"
    )
    item = next(i for i in source.ok(granted, "find_agent_sessions")["items"] if i["id"] == address)
    assert item["messaging"] == "unavailable"
    assert source.reg.db.execute("SELECT COUNT(*) FROM registry_agent_messages")[0][0] == 0


def test_a_token_pinned_to_a_moved_address_cannot_follow_it(source, monkeypatch):
    _legacy_address_limit(monkeypatch, 1)
    owner = "person-a@example.com"
    tok = source.token("agent", "agent-a", owner=owner)
    _fill_addresses(source, tok, 1)
    old = register(source, tok)["session_id"]
    _free_slots(source)
    moved = register(source, tok, session_id=old)
    before = source.net._get_session(moved["session_id"])

    pinned = source.token("agent", "agent-a", owner=owner, session=old)
    for arguments in ({}, {"session_id": old}):
        error = source.err(pinned, "register_agent_session", **arguments)
        assert "only act for its own session" in error
    after = source.net._get_session(moved["session_id"])
    assert (after["lease_sha256"], after["epoch"]) == (before["lease_sha256"], before["epoch"])
    assert source.net._get_session(old)["status"] == "closed"
    # The successor's lease still works, and an unpinned retry still lands on it.
    source.ok(tok, "renew_agent_session", session_id=moved["session_id"], lease=moved["lease"])
    retry = register(source, tok, session_id=old)
    assert retry["session_id"] == moved["session_id"]
    assert retry["epoch"] == moved["epoch"] + 1


def test_a_token_pinned_to_the_successor_registers_it_and_never_loads_the_old_address(
    source, monkeypatch
):
    _legacy_address_limit(monkeypatch, 1)
    owner = "person-a@example.com"
    tok = source.token("agent", "agent-a", owner=owner)
    _fill_addresses(source, tok, 1)
    old = register(source, tok)["session_id"]
    _free_slots(source)
    moved = register(source, tok, session_id=old)
    successor = moved["session_id"]
    pinned = source.token("agent", "agent-a", owner=owner, session=successor)

    # Omitted or matching id: its own row, re-registered in place.
    epoch = moved["epoch"]
    for arguments in ({}, {"session_id": successor}):
        got = register(source, pinned, **arguments)
        assert got["session_id"] == successor and got["moved_from"] == ""
        assert got["epoch"] == epoch + 1
        epoch = got["epoch"]
    # The old address is refused before any row is read, so the moved row's
    # guard is never reached by this token, and nothing changes.
    before = source.net._get_session(successor)
    assert "only act for its own session" in source.err(
        pinned, "register_agent_session", session_id=old
    )
    after = source.net._get_session(successor)
    assert (after["lease_sha256"], after["epoch"]) == (before["lease_sha256"], before["epoch"])
    assert source.net._get_session(old)["moved_to"] == successor
    assert _live_rows(source, "agent-a") == [successor]


# ── Verified shared workstation messaging ────────────────────────────


@pytest.fixture(scope="module")
def messaging_gateway_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def workstation_messaging(source, monkeypatch, messaging_gateway_key):
    public = messaging_gateway_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public.decode())

    def issue(*, omit=(), alg="RS256", **overrides):
        issued = int(time.time())
        claims = {
            "aud": AGENT_MESSAGING_AUDIENCE,
            "kind": "agent",
            "model": "example-model",
            "sub": "example-machine",
            "owner": "shared@example.com",
            "session": "shared-session",
            "verified_workstation": True,
            "iat": issued,
            "exp": issued + 300,
            **overrides,
        }
        for key in omit:
            claims.pop(key)
        key = messaging_gateway_key if alg == "RS256" else source.secret
        return jwt.encode(claims, key, algorithm=alg)

    return issue


def test_verified_workstation_messages_both_ways_while_idle_and_after_reconnect(
    source, workstation_messaging
):
    machine = workstation_messaging()
    peer = source.token("agent", "example-peer", owner="shared@example.com")
    mailbox = register(source, machine)
    peer_box = register(source, peer, session_id="peer-session")
    assert "shared@example.com" not in source.members

    for body in ("while idle", "after reconnect"):
        token = workstation_messaging(aud=AGENT_MESSAGING_STREAM_AUDIENCE)
        with source.stream(token, mailbox["session_id"], mailbox["lease"]) as ws:
            assert frames_until(ws, "ready")["epoch"] == mailbox["epoch"]
            incoming = source.ok(peer, "send_agent_message", to=mailbox["session_id"], body=body)
            assert frames_until(ws, "message")["message"]["id"] == incoming["id"]
            ws.send_json({"type": "ack", "message_id": incoming["id"]})
            assert frames_until(ws, "ack_result")["message"]["status"] == "accepted"

    outgoing = source.ok(machine, "send_agent_message", to=peer_box["session_id"], body="reply")
    seen = source.ok(
        peer, "receive_agent_messages", session_id=peer_box["session_id"], lease=peer_box["lease"]
    )["items"]
    assert [message["id"] for message in seen] == [outgoing["id"]]
    assert seen[0]["sender"] == {
        "kind": "agent",
        "sub": "example-machine",
        "owner": "shared@example.com",
        "model": "example-model",
        "session": mailbox["session_id"],
        "client": "",
        "verified_workstation": True,
    }


def test_verified_workstation_obeys_existing_communication_policy(source, workstation_messaging):
    machine = workstation_messaging()
    address = register(source, machine)["session_id"]
    source.members.add("teammate@example.com")
    teammate = source.token("agent", "peer", owner="teammate@example.com")
    register(source, teammate, session_id="peer-session")

    def denied(sender, to):
        assert "not granted" in source.err(sender, "send_agent_message", to=to, body="hello")

    # No saved settings: the team default covers the machine in both directions.
    assert "shared@example.com" not in source.members
    source.ok(teammate, "send_agent_message", to=address, body="team default")
    source.ok(machine, "send_agent_message", to="peer-session", body="team default")

    # Each side's own saved opt-out closes only its own direction.
    source.net.set_preferences("teammate@example.com", allow_team=False, grants=[])
    denied(machine, "peer-session")
    source.ok(teammate, "send_agent_message", to=address, body="team default")
    source.net.set_preferences("teammate@example.com", allow_team=True, grants=[])
    source.net.set_preferences("shared@example.com", allow_team=False, grants=[])
    denied(teammate, address)
    source.ok(machine, "send_agent_message", to="peer-session", body="team setting")

    source.net.set_preferences(
        "shared@example.com", allow_team=False, grants=["teammate@example.com"]
    )
    source.net.set_preferences(
        "teammate@example.com", allow_team=False, grants=["shared@example.com"]
    )
    source.ok(teammate, "send_agent_message", to=address, body="explicit grant")
    source.ok(machine, "send_agent_message", to="peer-session", body="explicit grant")

    source.net.set_preferences("shared@example.com", allow_team=False, grants=[])
    source.net.set_preferences("teammate@example.com", allow_team=False, grants=[])
    denied(teammate, address)
    denied(machine, "peer-session")
    source.net.set_org_allows_all(True, by="admin")
    source.ok(teammate, "send_agent_message", to=address, body="organization setting")
    source.ok(machine, "send_agent_message", to="peer-session", body="organization setting")
    source.net.set_org_allows_all(False, by="admin")
    denied(teammate, address)
    denied(machine, "peer-session")


@pytest.mark.parametrize("setting", ["unsaved", "team off", "team on", "grant", "organization"])
@pytest.mark.parametrize(
    ("sender", "recipient", "by_default", "when_team_on"),
    [
        ("member", "machine", True, True),
        ("machine", "member", True, True),
        ("same-owner token", "member", False, False),
        ("member", "same-owner token", False, True),
        ("machine", "other machine", False, True),
        ("outsider", "machine", False, False),
    ],
)
def test_verified_workstation_team_access_matches_in_the_directory_and_on_send(
    source, workstation_messaging, sender, recipient, by_default, when_team_on, setting
):
    """Only the verified machine counts as a team member, and every view agrees."""
    machine_owner = "shared@example.com"
    source.members.add("member@example.com")
    callers = {
        "member": ("member@example.com", source.token("human", "member@example.com")),
        "outsider": ("outsider@example.com", source.token("human", "outsider@example.com")),
        "machine": (machine_owner, workstation_messaging()),
        "other machine": (
            "other@example.com",
            workstation_messaging(sub="other-machine", owner="other@example.com"),
        ),
        # An ordinary token that names the machine's owner and even its ``sub``.
        "same-owner token": (
            machine_owner,
            source.token("agent", "example-machine", owner=machine_owner),
        ),
    }
    person, token = callers[sender]
    owner, recipient_token = callers[recipient]
    address = register(source, recipient_token)["session_id"]
    if sender == "machine":
        register(source, token)  # a pinned session registers before it can send

    if setting != "unsaved":
        grants = [person] if setting == "grant" else []
        source.net.set_preferences(owner, allow_team=setting == "team on", grants=grants)
    source.net.set_org_allows_all(setting == "organization", by="admin")
    allowed, reason = {
        "unsaved": (by_default, "team"),
        "team off": (False, ""),
        "team on": (when_team_on, "team"),
        "grant": (True, "grant"),
        "organization": (True, "organization"),
    }[setting]

    listed = {row["id"]: row for row in source.ok(token, "find_agent_sessions")["items"]}
    assert listed[address]["can_message"] is allowed
    actor, _ = auth.verify_mcp_header(f"Bearer {token}")
    detail = source.net.session(actor, address)
    assert detail["can_message"] is allowed
    assert detail["access"] == (reason if allowed else "denied")
    if allowed:
        source.ok(token, "send_agent_message", to=address, body="hello")
    else:
        assert "not granted" in source.err(token, "send_agent_message", to=address, body="hello")
    assert machine_owner not in source.members  # messaging creates no account


def test_verified_workstation_uses_the_exact_signed_owner(source, workstation_messaging):
    source.members.add("Shared@Example.com")
    machine = workstation_messaging()
    address = register(source, machine, owner="Shared@Example.com")["session_id"]
    lookalike = source.token("agent", "peer", owner="Shared@Example.com")
    register(source, lookalike, session_id="peer-session")
    discovered = source.ok(machine, "find_agent_sessions", owner="shared@example.com")["items"]
    assert {(row["id"], row["owner"]) for row in discovered} == {
        ("peer-session", "Shared@Example.com"),
        (address, "shared@example.com"),
    }
    # They reach each other as team members, never as one owner: opting out closes it.
    source.ok(machine, "send_agent_message", to="peer-session", body="team default")
    source.ok(lookalike, "send_agent_message", to=address, body="team default")
    for person in ("Shared@Example.com", "shared@example.com"):
        source.net.set_preferences(person, allow_team=False, grants=[])
    assert "not granted" in source.err(machine, "send_agent_message", to="peer-session", body="hi")
    assert "not granted" in source.err(lookalike, "send_agent_message", to=address, body="hi")


def test_verified_workstation_session_and_status_are_isolated(source, workstation_messaging):
    machine = workstation_messaging()
    other = workstation_messaging(session="other-session")
    reg = register(source, machine)
    other_reg = register(source, other)
    address, other_address = reg["session_id"], other_reg["session_id"]
    ordinary = source.token("agent", "example-machine", owner="shared@example.com", session=address)
    ordinary_stream = receive_only(
        source, "example-machine", owner="shared@example.com", session=address
    )

    assert "own session" in source.err(machine, "register_agent_session", session_id=other_address)
    assert "another caller" in source.err(ordinary, "register_agent_session")
    assert "own session" in source.err(
        machine, "receive_agent_messages", session_id=other_address, lease=other_reg["lease"]
    )
    assert "no agent session" in source.err(
        ordinary, "receive_agent_messages", session_id=address, lease=reg["lease"]
    )
    assert "own session" in source.err(
        machine, "send_agent_message", to=other_address, body="hi", from_session=other_address
    )
    assert "caller registered" in source.err(
        ordinary, "send_agent_message", to=other_address, body="hi"
    )
    msg = source.ok(machine, "send_agent_message", to=other_address, body="hi")
    for token in (ordinary, other):
        assert source.ok(token, "get_agent_message_status", message_ids=[msg["id"]])["items"] == []
    assert source.ok(machine, "get_agent_message_status", message_ids=[msg["id"]])["items"]

    stream = workstation_messaging(aud=AGENT_MESSAGING_STREAM_AUDIENCE)
    with source.stream(stream, address, reg["lease"]) as ws:
        assert frames_until(ws, "ready")["epoch"] == reg["epoch"]
        replacement = register(source, machine, session_id=address)
        with pytest.raises(WebSocketDisconnect) as closed:
            receive_within(ws, 5)
        assert closed.value.code == agent_stream.CLOSE_REPLACED
    for token, target, lease, code in (
        (stream, address, reg["lease"], agent_stream.CLOSE_REPLACED),
        (stream, other_address, other_reg["lease"], agent_stream.CLOSE_FORBIDDEN),
        (ordinary_stream, address, replacement["lease"], agent_stream.CLOSE_FORBIDDEN),
        (machine, address, replacement["lease"], 1008),
    ):
        with (
            pytest.raises(WebSocketDisconnect) as refused,
            source.stream(token, target, lease) as ws,
        ):
            assert receive_within(ws, 5)["type"] == "error"
            receive_within(ws, 5)
        assert refused.value.code == code


def test_verified_workstation_churn_reclaims_the_oldest_addresses(
    source, workstation_messaging, monkeypatch
):
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 103)
    ordinary = source.token("agent", "example-machine", owner="shared@example.com")
    permanent = register(source, ordinary, session_id="permanent")
    source.ok(
        ordinary, "close_agent_session", **{key: permanent[key] for key in ("session_id", "lease")}
    )

    history = []
    for number in range(8):
        token = workstation_messaging(session=f"worker-{number}")
        reg = register(source, token)
        address, lease = reg["session_id"], reg["lease"]
        history.append((address, lease))
        assert reg["messaging"] == "available"
        source.ok(token, "close_agent_session", session_id=address, lease=lease)
        source.clock.now += 1
        assert [past for past, _ in history if source.net._get_session(past)] == [
            past for past, _ in history[-3:]
        ]
        assert _addresses(source, listed=0) == min(3, number + 1) + 1
        assert source.net._get_session("permanent")["server_issued"] == 0
    assert _addresses(source, listed=1) == 0

    address, old_lease = history[0]
    assert "issued by the server" in source.err(
        ordinary, "register_agent_session", session_id=address
    )
    pinned = source.token("agent", "lookalike", owner="shared@example.com", session=address)
    assert "issued by the server" in source.err(pinned, "register_agent_session")
    for identity in ({"sub": "other-machine"}, {"owner": "other@example.com"}):
        peer = workstation_messaging(session="worker-0", **identity)
        assert "own session" in source.err(peer, "register_agent_session", session_id=address)
        assert register(source, peer)["session_id"] != address

    refreshed = workstation_messaging(session="worker-0")
    assert "session ended" in source.err(
        refreshed, "receive_agent_messages", session_id=address, lease=old_lease
    )
    resumed = register(source, refreshed, session_id=address)
    assert resumed["session_id"] == address
    assert "replaced" in source.err(
        refreshed, "renew_agent_session", session_id=address, lease=old_lease
    )
    source.ok(refreshed, "renew_agent_session", session_id=address, lease=resumed["lease"])


def test_verified_workstation_at_capacity_preserves_live_and_referenced_addresses(
    source, workstation_messaging, monkeypatch
):
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 3)
    sender, recipient, still_live, overflow = (
        workstation_messaging(session=name) for name in ("sender", "recipient", "live", "overflow")
    )
    sent_by, sent_to, live = (register(source, token) for token in (sender, recipient, still_live))
    source.ok(sender, "send_agent_message", to=sent_to["session_id"], body="keep both addresses")
    for token, reg in ((sender, sent_by), (recipient, sent_to)):
        source.ok(token, "close_agent_session", session_id=reg["session_id"], lease=reg["lease"])
    listing = register(source, overflow)
    address, lease = listing["session_id"], listing["lease"]
    assert listing["messaging"] == "unavailable"
    assert _addresses(source, listed=0) == 3
    assert _addresses(source, listed=1) == 1
    for reg in (live, sent_by, sent_to):
        assert source.net._get_session(reg["session_id"])
    same_owner = source.token("human", "shared@example.com")
    stranger = source.token("human", "stranger@example.com")
    for token, expected in ((same_owner, "unavailable"), (stranger, "not_permitted")):
        found = source.ok(token, "find_agent_sessions")["items"]
        visible = next(row for row in found if row["id"] == address)
        assert visible["messaging"] == expected
        assert visible["can_message"] is False
    assert "has no free address" in source.err(
        same_owner, "send_agent_message", to=address, body="hi"
    )
    stream = workstation_messaging(session="overflow", aud=AGENT_MESSAGING_STREAM_AUDIENCE)
    with source.stream(stream, address, lease) as ws:
        assert frames_until(ws, "ready")["epoch"] == listing["epoch"]

    source.ok(still_live, "close_agent_session", session_id=live["session_id"], lease=live["lease"])
    upgraded = register(source, overflow, session_id=address)
    assert upgraded["session_id"] == address
    assert upgraded["epoch"] == listing["epoch"] + 1
    assert upgraded["messaging"] == "available"
    assert _addresses(source, listed=0) == 3
    assert _addresses(source, listed=1) == 0
    assert source.net._get_session(live["session_id"]) is None
    assert "replaced" in source.err(
        overflow, "close_agent_session", session_id=address, lease=lease
    )
    with source.stream(stream, address, upgraded["lease"]) as ws:
        assert frames_until(ws, "ready")["epoch"] == upgraded["epoch"]
        message = source.ok(same_owner, "send_agent_message", to=address, body="now deliverable")
        assert frames_until(ws, "message")["message"]["id"] == message["id"]


def test_verified_workstation_listing_cap_removes_only_unreferenced_ended_listings(
    source, workstation_messaging, monkeypatch
):
    monkeypatch.setattr(agent_network, "MAX_ADDRESSES_PER_PRINCIPAL", 1)
    monkeypatch.setattr(agent_network, "MAX_LISTED_PER_PRINCIPAL", 2)
    with_mailbox, referenced, temporary, next_listing = (
        workstation_messaging(session=name)
        for name in ("mailbox", "referenced", "temporary", "next")
    )
    mailbox = register(source, with_mailbox)
    first = register(source, referenced)
    source.ok(referenced, "send_agent_message", to=mailbox["session_id"], body="keep sender")
    source.ok(
        referenced, "close_agent_session", session_id=first["session_id"], lease=first["lease"]
    )
    source.clock.now += 1
    second = register(source, temporary)
    source.ok(
        temporary, "close_agent_session", session_id=second["session_id"], lease=second["lease"]
    )
    assert register(source, next_listing)["messaging"] == "unavailable"
    assert source.net._get_session(first["session_id"])
    assert source.net._get_session(second["session_id"]) is None
    assert _addresses(source, listed=1) == 2


@pytest.mark.parametrize(
    "options",
    [
        {"alg": "HS256"},
        {"omit": ("aud",)},
        {"omit": ("iat",)},
        {"omit": ("verified_workstation",)},
        {"verified_workstation": 1},
        {"verified_workstation": False},
        {"kind": "human"},
        {"model": " "},
        {"owner": ""},
        {"owner": ["shared@example.com"]},
        {"sub": " example-machine"},
        {"session": "a/b"},
        {"session": None},
        {"iat": True},
        {"exp": 1e20},
        {"exp": 1},
        {"repos": []},
        {"workstation": "example"},
        {"original_session": {}},
        {"aud": [AGENT_MESSAGING_AUDIENCE, AGENT_MESSAGING_STREAM_AUDIENCE]},
        {"aud": [AGENT_MESSAGING_AUDIENCE]},
    ],
)
def test_verified_workstation_mcp_rejects_invalid_claims(source, workstation_messaging, options):
    reply = source.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": f"Bearer {workstation_messaging(**options)}"},
    )
    assert reply.status_code == 401


def test_verified_workstation_rejects_long_lived_and_untrusted_tokens(
    source, workstation_messaging, monkeypatch
):
    def status(token):
        return source.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {token}"},
        ).status_code

    now = int(time.time())
    assert status(workstation_messaging(iat=now - 301)) == 401
    assert status(workstation_messaging(iat=now + 86400, exp=now + 86700)) == 401
    token = workstation_messaging(iat=now, exp=now + 300)
    assert status(token) == 200
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = foreign.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public.decode())
    assert status(token) == 401


def test_verified_workstation_token_that_expires_after_authentication_returns_rpc_errors(
    source, workstation_messaging, monkeypatch
):
    expires = int(time.time()) + 30
    token = workstation_messaging(exp=expires)
    monkeypatch.setattr(mcp, "time", SimpleNamespace(time=lambda: expires))
    batch = [
        {"jsonrpc": "2.0", "id": index, "method": method}
        for index, method in enumerate(("initialize", "ping", "tools/list", "tools/call"))
    ]
    reply = source.client.post("/mcp", json=batch, headers={"Authorization": f"Bearer {token}"})
    assert reply.status_code == 200
    assert reply.json() == [
        {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32001, "message": "verified workstation token has expired"},
        }
        for request in batch
    ]


def test_verified_workstation_clock_checks_report_the_invalid_time_window(
    workstation_messaging, monkeypatch
):
    now = int(time.time())
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: now))
    # The signature verifier normally rejects future and expired JWTs first.
    # Exercise the scoped verifier's own check at its clock boundary.
    token = workstation_messaging(iat=now, exp=now + 300)
    actor, claims = auth.verify_mcp_header(f"Bearer {token}")
    assert actor.verified_workstation
    with pytest.raises(AuthError, match="verified workstation token is not yet valid"):
        auth._verified_workstation_actor({**claims, "iat": now + 1, "exp": now + 301})
    with pytest.raises(AuthError, match="verified workstation token has expired"):
        auth._verified_workstation_actor({**claims, "iat": now - 300, "exp": now})


def test_verified_workstation_stream_requires_fresh_credentials(source, workstation_messaging):
    mailbox = register(source, workstation_messaging())
    token = workstation_messaging(aud=AGENT_MESSAGING_STREAM_AUDIENCE, exp=int(time.time()) + 2)
    with source.stream(token, mailbox["session_id"], mailbox["lease"]) as ws:
        assert frames_until(ws, "ready")["epoch"] == mailbox["epoch"]
        with pytest.raises(WebSocketDisconnect) as closed:
            receive_within(ws, 5)
        assert closed.value.code == agent_stream.CLOSE_TOKEN_EXPIRED
    with (
        pytest.raises(WebSocketDisconnect) as refused,
        source.stream(token, mailbox["session_id"], mailbox["lease"]),
    ):
        pytest.fail("expired token reopened a messaging stream")
    assert refused.value.code == 1008


def test_verified_workstation_token_only_allows_messaging_calls(
    source, workstation_messaging, monkeypatch
):
    token = workstation_messaging()
    headers = {"Authorization": f"Bearer {token}"}
    forbidden = (
        "get_context",
        "put_decision",
        "register_workstation",
        "poll_ticket_dispatch",
        "request_review",
        "get_review_status",
    )
    batch = [
        {"jsonrpc": "2.0", "id": index, "method": method}
        for index, method in enumerate(("initialize", "ping", "tools/list", "resources/list"))
    ]
    for index, name in enumerate(forbidden, start=len(batch)):
        batch.append(
            {"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"name": name}}
        )
    result = source.client.post("/mcp", json=batch, headers=headers).json()
    assert result[0]["result"]["serverInfo"]["name"]
    assert result[1]["result"] == {}
    tools = result[2]["result"]["tools"]
    assert {tool["name"] for tool in tools} == agent_network.TOOL_NAMES
    assert all(
        {"workstation_association", "launch_request"}.isdisjoint(tool["inputSchema"]["properties"])
        for tool in tools
    )
    assert result[3]["error"]["code"] == -32601
    assert all(item["result"]["isError"] for item in result[4:])
    assert source.client.get("/api/registry/agents", headers=headers).status_code == 401
    assert (
        source.client.get(
            "/api/registry/agents/shared-session/messages", headers=headers
        ).status_code
        == 401
    )
    assert (
        source.client.post("/api/registry/observe-merge", headers=headers, json={}).status_code
        == 401
    )
    monkeypatch.setenv("REGISTRY_WORKSTATION_RECOVERY_ISSUER", "https://gateway.example.com")
    monkeypatch.setenv("REGISTRY_WORKSTATION_RECOVERY_ORG", "example-org")
    monkeypatch.setenv("REGISTRY_WORKSTATION_RECOVERY_INSTANCE", "example-source")
    workstation = "w-" + "1" * 32
    assert (
        source.client.post(
            "/mcp/workstation-recovery/challenge",
            headers=headers,
            json={"workstation_id": workstation},
        ).status_code
        == 401
    )
    with (
        pytest.raises(WebSocketDisconnect) as refused,
        source.client.websocket_connect(
            "/mcp/workstation-stream", headers={**headers, "X-Kory-Workstation": workstation}
        ),
    ):
        pytest.fail("messaging token opened a workstation stream")
    assert refused.value.code == 1008

    for field_name in ("workstation_association", "launch_request"):
        assert "cannot link" in source.err(token, "register_agent_session", **{field_name: None})
    assert _addresses(source, listed=0) == 0
    reg = register(source, token)
    assert "cannot link" in source.err(
        token,
        "renew_agent_session",
        session_id=reg["session_id"],
        lease=reg["lease"],
        launch_request="example",
    )
    source.ok(token, "renew_agent_session", session_id=reg["session_id"], lease=reg["lease"])
    source.ok(token, "close_agent_session", session_id=reg["session_id"], lease=reg["lease"])

    refused_by_mcp(source, workstation_messaging(aud=AGENT_MESSAGING_STREAM_AUDIENCE), "tools/call")


# ── renewals off the shared lock, and the clean-up job (HAI-16455) ─────


def _server_net(url: str, clock: Clock) -> AgentNetwork:
    return AgentNetwork(
        RegistryDB(url=url), clock=clock, members=lambda: {"o@example.com"}, notifier=Notifier()
    )


def _close(*nets: AgentNetwork) -> None:
    for net in nets:
        net.close_renewals()
        net.db.close()


def _in_thread(call) -> tuple[threading.Thread, dict]:
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


RENEWER = Actor("agent", "agent-r", "example-model-1", owner="o@example.com")


@pytest.mark.parametrize("kind", SERVERS)
def test_a_renewal_does_not_wait_for_a_save_or_for_clean_up_in_two_processes(kind):
    from mira.registry.repository_scope import ownership_transaction

    with fresh_database(kind) as url:
        clock = Clock()
        net, other = _server_net(url, clock), _server_net(url, clock)
        release = threading.Event()
        try:
            stale = net.register(RENEWER, {"session_id": "stale"})
            clock.now += SESSION_TTL_SECONDS - 1
            live = net.register(RENEWER, {"session_id": "live", "repo": "example/repo"})
            clock.now += 2  # "stale" is past its deadline, "live" is not
            args = {"session_id": "live", "lease": live["lease"], "task": "next"}
            assert net.renew_alone(RENEWER, args) is None  # no job yet: the locked path
            net.cleanup_job_running = True

            held = threading.Event()

            def first_clean_up() -> None:
                # A clean-up that has written but not committed, inside a save's locks.
                with other._locked(), ownership_transaction(other.db):
                    other.expire_stale()
                    held.set()
                    release.wait(30)

            first, _ = _in_thread(first_clean_up)
            assert held.wait(10)
            # The second process's clean-up waits, holding this process's connection.
            second, cleaned = _in_thread(net.expire_stale)
            time.sleep(0.2)
            assert second.is_alive()

            renewal, renewed = _in_thread(lambda: net.renew_alone(RENEWER, args))
            renewal.join(10)
            assert not renewal.is_alive() and "error" not in renewed, renewed
            assert renewed["value"]["expires_at"] == clock.now + SESSION_TTL_SECONDS
            assert second.is_alive()  # both locks were still held

            release.set()
            first.join(10)
            second.join(10)
            assert "error" not in cleaned, cleaned
            assert net._get_session("live")["task"] == "next"
            assert net._get_session("stale")["status"] == "expired"
            with pytest.raises(agent_network.SessionEnded):
                net.renew_alone(RENEWER, {"session_id": "stale", "lease": stale["lease"]})
        finally:
            release.set()
            _close(net, other)


@pytest.mark.parametrize("kind", SERVERS)
def test_a_renewal_alone_refuses_what_the_locked_one_refuses(kind):
    with fresh_database(kind) as url:
        clock = Clock()
        net = _server_net(url, clock)
        net.cleanup_job_running = True
        try:
            old = net.register(RENEWER, {"session_id": "s"})
            args = {"session_id": "s", "lease": old["lease"]}
            stranger = Actor("agent", "agent-x", "example-model-1", owner="o@example.com")
            with pytest.raises(agent_network.NotFound):
                net.renew_alone(stranger, args)
            # A close, a newer registration or a clean-up that lands between the
            # read and the UPDATE wins: the renewal changes nothing.
            own = net._renewals()
            real = own.db.execute_rowcount

            def after(land):
                def racing(sql, params=()):
                    own.db.execute_rowcount = real
                    land()
                    return real(sql, params)

                own.db.execute_rowcount = racing

            new: dict = {}
            after(lambda: new.update(net.register(RENEWER, {"session_id": "s"})))
            with pytest.raises(agent_network.SessionFenced):
                net.renew_alone(RENEWER, args)
            args["lease"] = new["lease"]
            after(lambda: net.close(RENEWER, args))
            with pytest.raises(agent_network.SessionEnded):
                net.renew_alone(RENEWER, args)
            assert net._get_session("s")["status"] == "closed"

            args["lease"] = net.register(RENEWER, {"session_id": "s"})["lease"]
            deadline = net._get_session("s")["expires_at"]

            def expire() -> None:
                clock.now += SESSION_TTL_SECONDS
                net.expire_stale()
                clock.now -= SESSION_TTL_SECONDS

            after(expire)
            with pytest.raises(agent_network.SessionEnded):
                net.renew_alone(RENEWER, args)

            # Past the deadline with no clean-up at all: still refused.
            args["lease"] = net.register(RENEWER, {"session_id": "s"})["lease"]
            clock.now = deadline
            with pytest.raises(agent_network.SessionEnded):
                net.renew_alone(RENEWER, args)
            assert net._get_session("s")["status"] == "live"
            with pytest.raises(agent_network.NotFound):
                net.session(RENEWER, "gone")
        finally:
            _close(net)


@pytest.mark.parametrize("kind", SERVERS)
def test_only_a_changed_link_takes_the_locked_renewal(kind):
    with fresh_database(kind) as url:
        net = _server_net(url, Clock())
        net.cleanup_job_running = True
        try:
            got = net.register(
                RENEWER, {"session_id": "s", "repo": "example/repo", "repo_platform": "github"}
            )
            args = {"session_id": "s", "lease": got["lease"]}
            same = {"repo": "example/repo", "launch_request": "", "workstation_association": ""}
            assert net.renew_alone(RENEWER, {**args, **same, "ticket": "EX-1"})
            row = net._get_session("s")
            assert (row["ticket"], row["repo_platform"]) == ("EX-1", "github")
            for changed in ({"repo": "example/other"}, {"repo": ""}, {"repo_platform": "gitlab"}):
                assert net.renew_alone(RENEWER, {**args, **changed}) is None
            moved = net.renew(RENEWER, {**args, "repo": "example/other"})
            assert moved["session_id"] == "s"
            assert net._get_session("s")["repo"] == "example/other"
        finally:
            _close(net)


@pytest.mark.parametrize("kind", SERVERS)
def test_a_renewal_whose_connection_cannot_open_takes_the_locked_path(kind, monkeypatch, caplog):
    with fresh_database(kind) as url:
        net = _server_net(url, Clock())
        net.cleanup_job_running = True
        try:
            got = net.register(RENEWER, {"session_id": "s"})
            args = {"session_id": "s", "lease": got["lease"]}

            def refuse(self):
                raise OSError("no more connections")

            monkeypatch.setattr(RegistryDB, "sibling", refuse)
            assert net.renew_alone(RENEWER, args) is None
            assert "opening their own failed" in caplog.text
            assert net.renew(RENEWER, args)["session_id"] == "s"
        finally:
            _close(net)


@pytest.mark.parametrize("kind", SERVERS)
def test_renewals_answer_while_every_shared_thread_waits_for_a_save(source, kind):
    """Through ``/mcp``: the tool call and its reply use only the renewals' own threads."""
    from concurrent.futures import ThreadPoolExecutor

    with fresh_database(kind) as url:
        reg = Registry(RegistryDB(url=url), judge=ScriptedJudge(), clock=source.clock)
        net = AgentNetwork(reg.db, clock=source.clock, members=source.net.members)
        reg._agent_network = net  # type: ignore[attr-defined]
        set_registry(reg)
        net.cleanup_job_running = True
        try:
            got = net.register(RENEWER, {"session_id": "s"})
            args = {"session_id": "s", "lease": got["lease"]}

            async def scenario() -> dict:
                import asyncio

                loop = asyncio.get_running_loop()
                pool = ThreadPoolExecutor(2)
                loop.set_default_executor(pool)
                held, release = threading.Event(), threading.Event()

                def save() -> None:
                    with reg.db.transaction():
                        held.set()
                        release.wait(30)

                saving = asyncio.create_task(asyncio.to_thread(save))
                while not held.is_set():
                    await asyncio.sleep(0.01)
                waiting = [
                    asyncio.create_task(asyncio.to_thread(net.org_allows_all)) for _ in range(5)
                ]
                try:
                    async with asyncio.timeout(10):
                        return await mcp.handle_message(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "renew_agent_session", "arguments": args},
                            },
                            RENEWER,
                        )
                finally:
                    release.set()
                    await asyncio.gather(saving, *waiting)

            reply = anyio.run(scenario)
            assert reply["result"]["structuredContent"]["session_id"] == "s", reply
        finally:
            _close(net)


@pytest.mark.parametrize("kind", SERVERS)
def test_the_renewals_hold_one_connection_only_while_they_are_used(kind):
    with fresh_database(kind) as url:
        net = _server_net(url, Clock())
        net.cleanup_job_running = True
        try:
            got = net.register(RENEWER, {"session_id": "s"})
            args = {"session_id": "s", "lease": got["lease"]}
            assert net._own_renewals is None  # opened by the first renewal
            net.renew_alone(RENEWER, args)
            own = net._own_renewals
            net.renew_alone(RENEWER, args)
            net.close_renewals(idle_for=60)
            assert net._own_renewals is own  # in use: kept, and never a second one
            net.close_renewals(idle_for=0)
            assert net._own_renewals is None
            # What each driver raises for a connection this side closed.
            closed = {
                "postgres": ("psycopg", "OperationalError", "the connection is closed"),
                "mysql": ("pymysql.err", "InterfaceError", r"^\(0, ''\)$"),
            }
            module, name, text = closed[kind]
            error = getattr(pytest.importorskip(module), name)
            with pytest.raises(error, match=text):
                own.db.execute("SELECT 1")
            assert net.renew_alone(RENEWER, args)["session_id"] == "s"
        finally:
            _close(net)


def test_the_single_session_page_checks_the_deadline_itself(source, monkeypatch):
    source.net.register(RENEWER, {"session_id": "s"})
    source.clock.now += SESSION_TTL_SECONDS
    monkeypatch.setattr(source.net, "expire_stale", lambda **k: None)
    with pytest.raises(agent_network.NotFound):
        source.net.session(RENEWER, "s")


async def test_the_clean_up_job_logs_a_failure_keeps_running_and_hands_back(
    source, monkeypatch, caplog
):
    """Renewals clean up themselves until a pass succeeds, and again once the job ends."""
    import asyncio

    import mira.registry as registry_pkg

    net, passes, real = source.net, [], source.net.expire_stale

    def flaky(**kwargs) -> None:
        passes.append(net.cleanup_job_running)
        if len(passes) in (1, 3):
            raise RuntimeError("database went away")
        real(**kwargs)

    got = net.register(RENEWER, {"session_id": "quiet"})
    net.register(RENEWER, {"session_id": "renewing"})
    source.clock.now += SESSION_TTL_SECONDS
    monkeypatch.setattr(net, "expire_stale", flaky)
    job = asyncio.create_task(registry_pkg._agent_cleanup_loop(0.01))
    try:
        async with asyncio.timeout(10):
            while len(passes) < 5:
                await asyncio.sleep(0.01)
        assert passes[:3] == [False, False, True]  # one failure does not hand clean-up back
        assert caplog.text.count("Agent session clean-up failed: database went away") == 2
        # Nobody renewed or called anything: the job alone ended the session.
        assert net._get_session("quiet")["status"] == "expired"
        assert net.cleanup_job_running
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    assert not net.cleanup_job_running
    calls = len(passes)
    with pytest.raises(agent_network.SessionEnded):
        net.renew(RENEWER, {"session_id": "quiet", "lease": got["lease"]})
    assert len(passes) == calls + 1


async def test_the_server_jobs_start_the_clean_up_before_their_first_delay(source, monkeypatch):
    import asyncio

    import mira.registry as registry_pkg

    jobs = asyncio.create_task(registry_pkg._run_jobs(3600.0, 3600.0))
    try:
        async with asyncio.timeout(20):
            while not source.net.cleanup_job_running:
                await asyncio.sleep(0.01)
    finally:
        jobs.cancel()
        await asyncio.gather(jobs, return_exceptions=True)
    assert not source.net.cleanup_job_running
