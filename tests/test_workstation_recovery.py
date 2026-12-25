"""Gateway-only recovery of a registered workstation with synthetic identities."""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from starlette.websockets import WebSocketDisconnect

from mira.registry import set_registry
from mira.registry.agent_network import AgentNetwork
from mira.registry.auth import AGENT_MESSAGING_AUDIENCE
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.workstations import ConnectionReplaced, Workstations
from tests import test_workstations
from tests.test_agent_network import register
from tests.test_workstations import (
    OTHER,
    OWNER,
    box_token,
    checkin,
    claim,
    directory,
    open_box,
    ready,
    register_box,
    register_err,
    start_status,
    submit,
)

PATH = "/mcp/workstation-recovery"
MACHINE = "gce/example-project/example-zone/12345"
OTHER_MACHINE = "gce/example-project/example-zone/12346"
AUDIENCE = "kory-source:workstation-recovery"

source = test_workstations.source
people = test_workstations.people
fast_stream = test_workstations.fast_stream
gateway_key = test_workstations.gateway_key


@pytest.fixture
def gateway(gateway_key, monkeypatch):
    monkeypatch.setenv(
        "REGISTRY_JWT_PUBLIC_KEY",
        gateway_key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode(),
    )
    monkeypatch.setenv("REGISTRY_WORKSTATION_RECOVERY_ISSUER", "https://gateway.example.com")
    monkeypatch.setenv("REGISTRY_WORKSTATION_RECOVERY_ORG", "example-org")
    monkeypatch.setenv("REGISTRY_WORKSTATION_RECOVERY_INSTANCE", "example-source")

    def issue(box, purpose, /, *, challenge="", **overrides):
        now = int(time.time())
        claims = {
            "aud": AUDIENCE,
            "iss": "https://gateway.example.com",
            "org": "example-org",
            "instance": "example-source",
            "sub": "gateway-user-1",
            "owner": OWNER,
            "workstation_id": box["workstation_id"],
            "machine": MACHINE,
            "purpose": purpose,
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + 60,
        }
        if challenge:
            claims["challenge"] = challenge
        return jwt.encode({**claims, **overrides}, gateway_key, algorithm="RS256")

    return issue


def call(src, box, purpose, bearer, **body):
    return src.client.post(
        f"{PATH}/{purpose}",
        headers={"Authorization": f"Bearer {bearer}"},
        json={"workstation_id": box["workstation_id"], **body},
    )


def challenge(src, box, gateway, **overrides):
    reply = call(src, box, "challenge", gateway(box, "challenge", **overrides))
    assert reply.status_code == 200
    assert reply.headers["Cache-Control"] == "no-store"
    assert set(reply.json()) == {"challenge", "expires_at"}
    assert type(reply.json()["expires_at"]) is int
    return reply.json()["challenge"]


def complete(src, box, gateway, nonce, **overrides):
    return call(
        src,
        box,
        "complete",
        gateway(box, "complete", challenge=nonce, **overrides),
        challenge=nonce,
    )


def links(browser, workstation_id):
    data = directory(browser)
    rows = [box for box in data["workstations"] if box["id"] == workstation_id]
    assert len(rows) == 1
    return rows[0]["owner"], sorted(
        item["id"] for item in data["items"] if item["workstation_id"] == workstation_id
    )


def test_recovery_preserves_identity_and_fences_the_old_stream(source, people, gateway, caplog):
    token = box_token(source)
    box = register_box(source, token)
    twin = register_box(source, token)
    wid = box["workstation_id"]
    browser = people["owner"]
    with open_box(source, token, box) as old:
        connection = ready(old)
        association = checkin(old, capacity={"free": 2, "total": 2})["association"]["token"]
        agent = register(
            source, token, session_id="example-session", workstation_association=association
        )
        assert agent["workstation_id"] == wid
        before = links(browser, wid)
        assert before == (OWNER, [agent["session_id"]])
        claimed = submit(browser, box, request_id="claimed").json()["id"]
        assert claim(old, claimed)["ok"]
        pending = submit(browser, box, request_id="pending").json()["id"]

        nonce = challenge(source, box, gateway)
        response = complete(source, box, gateway, nonce)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        recovered = response.json()
        assert {**recovered, "secret": box["secret"]} == box
        assert recovered["secret"] != box["secret"]
        with pytest.raises(ConnectionReplaced):
            source.net.workstations.outcome(
                wid, connection["connection_id"], {"request_id": claimed, "outcome": "failed"}
            )
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                old.receive_json()
        assert closed.value.code == 4409

    after = {entry["id"]: entry for entry in directory(browser)["workstations"]}
    assert set(after) == {wid, twin["workstation_id"]}
    assert not after[wid]["connected"] and not after[wid]["repositories"]
    assert after[wid]["capacity"] is None
    assert start_status(browser, pending).json()["status"] == "expired"
    assert start_status(browser, claimed).json()["status"] == "claimed"
    assert source.net.workstations.verified_workstation(association) == ""
    renewed = source.ok(
        token,
        "renew_agent_session",
        session_id=agent["session_id"],
        lease=agent["lease"],
        workstation_association=association,
    )
    assert renewed["workstation_id"] == wid
    assert not register(
        source, token, session_id="unlinked-session", workstation_association=association
    )["workstation_id"]
    assert (
        register_err(source, token, name=box["name"], workstation_id=wid, secret=box["secret"])
        == "unknown workstation or wrong secret"
    )
    with open_box(source, token, box) as old_secret:
        assert old_secret.receive_json()["type"] == "error"
        with pytest.raises(WebSocketDisconnect) as closed:
            old_secret.receive_json()
        assert closed.value.code == 4403
    with open_box(source, token, recovered) as reconnected:
        assert ready(reconnected)["awaiting_outcome"] == [claimed]
        checkin(reconnected)
        assert links(browser, wid) == before
        reconnected.send_json({"type": "outcome", "request_id": claimed, "outcome": "failed"})
        assert reconnected.receive_json()["status"] == "failed"
    assert register_box(source, token, workstation_id=wid, secret=recovered["secret"]) == {
        key: value for key, value in recovered.items() if key != "secret"
    }
    assert all(
        value not in caplog.text for value in (nonce, box["secret"], recovered["secret"], MACHINE)
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "kory-source:workstation-stream"},
        {"aud": [AUDIENCE]},
        {"iss": "https://other.example.com"},
        {"org": "other-org"},
        {"instance": "other-source"},
        {"purpose": "complete"},
        {"workstation_id": "w-" + "0" * 32},
        {"machine": "devbox"},
        {"jti": 123},
        {"iat": 0},
        {"exp": 0},
        {"member": True},
    ],
)
def test_recovery_rejects_wrong_claims(source, gateway, overrides):
    box = register_box(source, box_token(source))
    bearer = gateway(box, "challenge", **overrides)
    reply = call(source, box, "challenge", bearer)
    assert reply.status_code == 401
    assert reply.json() == {"error": "invalid recovery assertion"}
    assert bearer not in reply.text


def test_recovery_rejects_other_grants_and_is_opt_in(source, people, gateway, monkeypatch):
    box = register_box(source, box_token(source))
    claims = jwt.decode(gateway(box, "challenge"), options={"verify_signature": False})
    for bearer in (
        box_token(source),
        source.token("human", "admin"),
        source.token("agent", "ci", owner=OWNER, repos=["example/service"]),
        jwt.encode(claims, source.secret, algorithm="HS256"),
    ):
        assert call(source, box, "challenge", bearer).status_code == 401
    assert (
        people["admin"]
        .post(f"{PATH}/challenge", json={"workstation_id": box["workstation_id"]})
        .status_code
        == 401
    )
    bad = call(source, box, "complete", gateway(box, "challenge"), challenge="redact-this")
    assert bad.status_code == 400
    assert "redact-this" not in bad.text
    recovery = gateway(box, "challenge")
    with pytest.raises(WebSocketDisconnect), open_box(source, recovery, box):
        pass
    assert (
        source.client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {recovery}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        ).status_code
        == 401
    )
    monkeypatch.delenv("REGISTRY_WORKSTATION_RECOVERY_INSTANCE")
    assert call(source, box, "challenge", recovery).status_code == 401


def test_owner_machine_target_and_membership_are_rechecked(source, people, gateway):
    token = box_token(source)
    box = register_box(source, token)
    twin = register_box(source, token)
    assert call(source, box, "challenge", gateway(box, "challenge", owner=OTHER)).status_code == 403
    nonce = challenge(source, box, gateway)
    assert complete(source, twin, gateway, nonce).status_code == 403
    assert complete(source, box, gateway, nonce, sub="different-user").status_code == 403
    assert complete(source, box, gateway, nonce, machine=OTHER_MACHINE).status_code == 403
    source.members.remove(OWNER)
    assert complete(source, box, gateway, nonce).status_code == 403
    source.members.add(OWNER)
    assert complete(source, box, gateway, nonce).status_code == 200
    assert call(source, twin, "challenge", gateway(twin, "challenge")).status_code == 403
    assert (
        call(source, box, "challenge", gateway(box, "challenge", machine=OTHER_MACHINE)).status_code
        == 403
    )
    assert complete(source, box, gateway, challenge(source, box, gateway)).status_code == 200


def test_challenge_and_replay_state_survive_restart(source, people, gateway, tmp_path):
    box = register_box(source, box_token(source))
    assertion = gateway(box, "challenge")
    reply = call(source, box, "challenge", assertion)
    assert reply.status_code == 200
    nonce = reply.json()["challenge"]
    # build_source populated this file before the challenge was issued.
    registry_path = tmp_path / "a" / "registry.db"
    assert registry_path.is_file()
    restarted_db = RegistryDB(path=str(registry_path))
    original = source.reg._agent_network
    try:
        source.reg._agent_network = AgentNetwork(restarted_db, members=source.net.members)
        set_registry(source.reg)
        assert call(source, box, "challenge", assertion).status_code == 403
        completion = gateway(box, "complete", challenge=nonce)
        assert call(source, box, "complete", completion, challenge=nonce).status_code == 200
        assert call(source, box, "complete", completion, challenge=nonce).status_code == 403
        assert complete(source, box, gateway, nonce).status_code == 403
    finally:
        source.reg._agent_network = original
        restarted_db.close()


def test_concurrent_completions_only_rotate_once(source, people, gateway):
    box = register_box(source, box_token(source))
    nonces = [challenge(source, box, gateway) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda nonce: complete(source, box, gateway, nonce), nonces))
    assert sorted(reply.status_code for reply in responses) == [200, 403]


def test_recovery_closes_the_registration_key(source, people, gateway):
    token = box_token(source)
    key = "k" * 43
    box = register_box(source, token, registration_key=key)
    recovered = complete(source, box, gateway, challenge(source, box, gateway)).json()
    replay = register_box(source, token, registration_key=key)
    assert replay["workstation_id"] == box["workstation_id"]
    assert replay["registration"] == "closed" and "secret" not in replay
    # The replay left the recovered credentials alone.
    with open_box(source, token, recovered) as ws:
        ready(ws)


def test_expired_challenge_cannot_rotate_credentials(source, people, gateway):
    box = register_box(source, box_token(source))
    nonce = challenge(source, box, gateway)
    source.net.db.execute("UPDATE registry_workstation_recovery_challenges SET expires_at = 0")
    assert complete(source, box, gateway, nonce).status_code == 403
    assert complete(source, box, gateway, challenge(source, box, gateway)).status_code == 200


def test_failed_rotation_rolls_back_every_change(source, people, gateway, monkeypatch):
    token = box_token(source)
    box = register_box(source, token)
    nonce = challenge(source, box, gateway)
    assertion = gateway(box, "complete", challenge=nonce)
    rotate = Workstations.rotate_credentials

    def fail(service, row):
        rotate(service, row)
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as patch:
        patch.setattr(Workstations, "rotate_credentials", fail)
        with pytest.raises(RuntimeError, match="synthetic failure"):
            call(source, box, "complete", assertion, challenge=nonce)
        actor = Actor(kind="human", sub=OWNER)
        connection = source.net.workstations.connect(actor, box["workstation_id"], box["secret"])
        assert connection["workstation_id"] == box["workstation_id"]
    assert call(source, box, "complete", assertion, challenge=nonce).status_code == 200


# ── one listing per machine ─────────────────────────────────────────────


@pytest.fixture
def machine_token(gateway, gateway_key):
    """A messaging credential the gateway signs for one session on a verified machine."""

    def issue(session, **overrides):
        now = int(time.time())
        claims = {
            "aud": AGENT_MESSAGING_AUDIENCE,
            "kind": "agent",
            "model": "example-model",
            "sub": MACHINE,
            "owner": OWNER,
            "session": session,
            "verified_workstation": True,
            "iat": now,
            "exp": now + 300,
        }
        return jwt.encode({**claims, **overrides}, gateway_key, algorithm="RS256")

    return issue


def recover(src, box, gateway, **overrides):
    nonce = challenge(src, box, gateway, **overrides)
    assert complete(src, box, gateway, nonce, **overrides).status_code == 200


def listed_ids(src, browser, bearer):
    """Each live session's workstation id, as the page, one session and the tool all show it."""
    page = {item["id"]: item["workstation_id"] for item in directory(browser)["items"]}
    found = src.ok(bearer, "find_agent_sessions")["items"]
    assert {item["id"]: item["workstation_id"] for item in found} == page
    viewer = Actor(kind="human", sub=OWNER)
    assert {key: src.net.session(viewer, key)["workstation_id"] for key in page} == page
    return page


def test_a_recovered_machine_and_its_sessions_are_one_listing(
    source, people, gateway, machine_token
):
    box = register_box(source, box_token(source))
    tokens = [machine_token("one"), machine_token("two")]
    agents = [register(source, token, workstation="devbox")["session_id"] for token in tokens]
    browser = people["owner"]
    # Before recovery nothing verified links the machine to its workstation.
    assert listed_ids(source, browser, tokens[0]) == dict.fromkeys(agents, "")

    recover(source, box, gateway)

    # The sessions that were already live join, with no new registration.
    wid = box["workstation_id"]
    assert listed_ids(source, browser, tokens[0]) == dict.fromkeys(agents, wid)
    assert [w["id"] for w in directory(browser)["workstations"]] == [wid]
    # Registering again, as after an update or a restart, adds no listing.
    assert register(source, tokens[0], workstation="renamed")["session_id"] == agents[0]
    assert listed_ids(source, browser, tokens[0]) == dict.fromkeys(agents, wid)
    # The stored session has no link, so dispatch and start matching do not change.
    assert {source.net._get_session(agent)["workstation_id"] for agent in agents} == {""}


def test_only_the_bound_machine_of_the_same_owner_joins(source, people, gateway, machine_token):
    box = register_box(source, box_token(source))
    recover(source, box, gateway)
    reader = machine_token("reader", sub=OTHER_MACHINE)
    outside = [
        register(source, token, workstation="devbox", **extra)["session_id"]
        for token, extra in (
            (reader, {}),
            (machine_token("other-owner", owner=OTHER), {}),
            (box_token(source), {"session_id": "ordinary"}),
            # An ordinary token may carry any subject; only the gateway's kind counts.
            (box_token(source, sub=MACHINE), {"session_id": "same-subject"}),
        )
    ]
    assert listed_ids(source, people["owner"], reader) == dict.fromkeys(outside, "")


def test_the_owner_is_compared_as_recovery_compares_it(source, people, gateway, machine_token):
    box = register_box(source, box_token(source, owner=OWNER.upper()))
    recover(source, box, gateway)
    token = machine_token("one", owner=OWNER.title())
    agent = register(source, token)["session_id"]
    assert listed_ids(source, people["owner"], token) == {agent: box["workstation_id"]}


def test_a_machine_whose_workstation_is_gone_is_listed_by_name(
    source, people, gateway, machine_token
):
    box = register_box(source, box_token(source))
    recover(source, box, gateway)
    token = machine_token("one")
    agent = register(source, token)["session_id"]
    source.reg.db.execute(
        "DELETE FROM registry_workstations WHERE id = ?", (box["workstation_id"],)
    )
    assert listed_ids(source, people["owner"], token) == {agent: ""}


@pytest.mark.parametrize("field", ["workstation_association", "launch_request"])
def test_a_recovered_machine_still_cannot_send_a_link(
    source, people, gateway, machine_token, field
):
    recover(source, register_box(source, box_token(source)), gateway)
    reply = source.err(machine_token("one"), "register_agent_session", **{field: "anything"})
    assert "cannot link workstations or launches" in reply


# ── a shared machine's own account ──────────────────────────────────────

MACHINE_ACCOUNT = "shared-machine"  # never added to the dashboard accounts


def bindings(src):
    return src.reg.db.execute(
        "SELECT workstation_id, credential_version, machine_owner "
        "FROM registry_workstation_recovery_bindings ORDER BY workstation_id"
    )


def refused(src, box, gateway, **overrides):
    reply = call(src, box, "challenge", gateway(box, "challenge", **overrides))
    return reply.status_code == 403 and reply.json() == {"error": "workstation recovery refused"}


@pytest.mark.parametrize("ended", [False, True])
def test_a_machines_own_account_recovers_its_workstation(
    source, people, gateway, machine_token, ended
):
    box = register_box(source, box_token(source, owner=MACHINE_ACCOUNT))
    wid = box["workstation_id"]
    # Nothing verified names the machine until one of its sessions registers.
    assert refused(source, box, gateway, owner=MACHINE_ACCOUNT)
    token = machine_token("one", owner=MACHINE_ACCOUNT)
    agent = register(source, token)
    if ended:
        source.ok(
            token, "close_agent_session", session_id=agent["session_id"], lease=agent["lease"]
        )
    recover(source, box, gateway, owner=MACHINE_ACCOUNT)
    assert bindings(source) == [(wid, 1, 1)]
    # Later recoveries of the same pair need no session record.
    source.reg.db.execute("DELETE FROM registry_agent_sessions")
    recover(source, box, gateway, owner=MACHINE_ACCOUNT)
    assert bindings(source) == [(wid, 2, 1)]
    assert refused(source, box, gateway, owner=MACHINE_ACCOUNT, machine=OTHER_MACHINE)

    register(source, token)
    assert listed_ids(source, people["owner"], token) == {agent["session_id"]: wid}
    assert [w["id"] for w in directory(people["owner"])["workstations"]] == [wid]


def test_a_machines_account_is_held_to_its_own_machine_and_workstation(
    source, people, gateway, machine_token
):
    own = register_box(source, box_token(source, owner=MACHINE_ACCOUNT))
    members = register_box(source, box_token(source))
    register(source, machine_token("one", owner=MACHINE_ACCOUNT))
    assert refused(source, members, gateway, owner=MACHINE_ACCOUNT)
    assert refused(source, own, gateway, owner=MACHINE_ACCOUNT, machine=OTHER_MACHINE)
    # The owner is compared as signed: there is no account to resolve it against.
    assert refused(source, own, gateway, owner=MACHINE_ACCOUNT.upper())
    # The fact is checked again when the recovery completes.
    nonce = challenge(source, own, gateway, owner=MACHINE_ACCOUNT)
    source.reg.db.execute("DELETE FROM registry_agent_sessions")
    assert complete(source, own, gateway, nonce, owner=MACHINE_ACCOUNT).status_code == 403
    assert bindings(source) == []


def test_an_ordinary_session_does_not_make_a_machine_account(
    source, people, gateway, machine_token
):
    box = register_box(source, box_token(source, owner=MACHINE_ACCOUNT))
    register(
        source, box_token(source, owner=MACHINE_ACCOUNT, sub=MACHINE), session_id="same-claims"
    )
    # A verified session of the same machine, but for another owner.
    register(source, machine_token("member"))
    assert refused(source, box, gateway, owner=MACHINE_ACCOUNT)


def test_a_removed_member_does_not_become_a_machine_account(source, people, gateway, machine_token):
    box = register_box(source, box_token(source))
    register(source, machine_token("one"))
    recover(source, box, gateway)
    assert bindings(source) == [(box["workstation_id"], 1, 0)]
    source.members.remove(OWNER)
    assert refused(source, box, gateway)
    source.members.add(OWNER)
    recover(source, box, gateway)
    assert bindings(source) == [(box["workstation_id"], 2, 0)]


def remove_account(src, people, username):
    user_id = next(u.id for u in src.db.list_users() if u.username == username)
    assert people["admin"].delete(f"/api/auth/users/{user_id}").status_code == 200
    src.members.remove(username)


def test_a_removed_member_who_never_recovered_is_refused(source, people, gateway, machine_token):
    box = register_box(source, box_token(source))
    register(source, machine_token("one"))
    remove_account(source, people, OWNER)
    # A session signed after the removal changes nothing.
    register(source, machine_token("two"))
    assert refused(source, box, gateway)
    assert bindings(source) == []
    # Given an account again, the member recovers as before.
    source.add_member(OWNER)
    recover(source, box, gateway)
    assert bindings(source) == [(box["workstation_id"], 1, 0)]


def test_removing_the_dashboard_account_a_machine_gained_closes_its_workstation(
    source, people, gateway, machine_token
):
    second = "second-machine"
    boxes = {}
    for owner, machine in ((MACHINE_ACCOUNT, MACHINE), (second, OTHER_MACHINE)):
        boxes[owner] = register_box(source, box_token(source, owner=owner))
        register(source, machine_token("one", owner=owner, sub=machine))
        recover(source, boxes[owner], gateway, owner=owner, machine=machine)
    # Sign-in stored the name in another case than the gateway signs.
    username = MACHINE_ACCOUNT.title()
    source.add_member(username)
    remove_account(source, people, username)

    wid = boxes[MACHINE_ACCOUNT]["workstation_id"]
    assert refused(source, boxes[MACHINE_ACCOUNT], gateway, owner=MACHINE_ACCOUNT)
    workstations = source.net.workstations
    assert not workstations.accepts_owner(wid, MACHINE_ACCOUNT, source.members)
    # Another machine's account is untouched.
    other = boxes[second]["workstation_id"]
    assert workstations.accepts_owner(other, second, source.members)
    recover(source, boxes[second], gateway, owner=second, machine=OTHER_MACHINE)


def test_a_name_two_accounts_share_by_case_is_not_a_machine_account(
    source, people, gateway, machine_token
):
    box = register_box(source, box_token(source, owner=MACHINE_ACCOUNT))
    wid = box["workstation_id"]
    register(source, machine_token("one", owner=MACHINE_ACCOUNT))
    spellings = {MACHINE_ACCOUNT.title(), MACHINE_ACCOUNT.upper()}
    # Two accounts match the owner, so it resolves to neither.
    source.members.update(spellings)
    assert refused(source, box, gateway, owner=MACHINE_ACCOUNT)
    assert bindings(source) == []
    # The same holds for a binding saved before those accounts existed.
    source.members.difference_update(spellings)
    recover(source, box, gateway, owner=MACHINE_ACCOUNT)
    accepts = source.net.workstations.accepts_owner
    assert accepts(wid, MACHINE_ACCOUNT, source.members)
    source.members.update(spellings)
    assert refused(source, box, gateway, owner=MACHINE_ACCOUNT)
    assert not accepts(wid, MACHINE_ACCOUNT, source.members)
    assert bindings(source) == [(wid, 1, 1)]


def test_an_account_whose_removal_cannot_be_recorded_stays(source, people, monkeypatch):
    def fail(service, username):
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as patch:
        patch.setattr(Workstations, "record_removed_account", fail)
        user_id = next(u.id for u in source.db.list_users() if u.username == OWNER)
        reply = people["admin"].delete(f"/api/auth/users/{user_id}")
        assert reply.status_code == 503
        assert reply.json() == {"error": "The account was not removed. Try again shortly."}
    assert OWNER in [u.username for u in source.db.list_users()]
    remove_account(source, people, OWNER)
    assert source.net.workstations.was_removed(OWNER)
