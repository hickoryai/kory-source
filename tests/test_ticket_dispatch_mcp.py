"""Verify the ticket dispatcher through authenticated MCP requests."""

import hashlib
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.websockets import WebSocketDisconnect

from mira.registry import set_registry, ticket_api
from mira.registry.auth import (
    AGENT_MESSAGING_AUDIENCE,
    STREAM_AUDIENCE,
    TICKET_DISPATCH_AUDIENCE,
    WORKSTATION_STREAM_AUDIENCE,
)
from mira.registry.model import Actor
from mira.registry.ticket_dispatch import STALL_SECONDS, DispatchConfig, TicketDispatch
from tests.test_agent_network import SECRET_A, Source, build_source
from tests.test_ticket_dispatch import (
    MACHINE_ACCOUNT,
    ORGANIZATION,
    OTHER,
    OWNER,
    PR,
    REPO,
    SHA,
    TEAM,
    Evidence,
    authorize,
    checkin,
    configure,
    connect,
    dispatch,
    grant_row,
    messages,
    queue,
    recover,
    start,
)

POLL = "poll_ticket_dispatch"
CLAIM = "claim_ticket_dispatch"
POLICY = "check_ticket_dispatch_policy"
RECEIPT = "report_ticket_dispatch_receipt"
PROGRESS = "report_ticket_dispatch_progress"


def call(name, args):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }


@dataclass(frozen=True)
class Worker:
    source: Source
    key: rsa.RSAPrivateKey
    box: dict
    sub: str
    owner: str
    original: dict | None = None

    def claims(self, name, args):
        # Match the gateway's v1 canonical encoding independently of the verifier.
        canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        now = int(time.time())
        claims = {
            "aud": TICKET_DISPATCH_AUDIENCE,
            "kind": "agent",
            "sub": self.sub,
            "model": "example-model-1",
            "owner": self.owner,
            "workstation": self.box["workstation_id"],
            "connection_id": self.box["connection_id"],
            "iat": now,
            "exp": now + 300,
            "gateway_proof": {
                "v": 1,
                "jti": uuid.uuid4().hex,
                "tool": name,
                "args_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            },
        }
        if self.original is not None:
            claims["original_session"] = self.original
        return claims

    def sign(self, claims):
        return jwt.encode(claims, self.key, algorithm="RS256")

    def post(self, token, body):
        return self.source.client.post(
            "/mcp", json=body, headers={"Authorization": f"Bearer {token}"}
        )

    def ok(self, name, **args):
        return self.source.ok(self.sign(self.claims(name, args)), name, **args)

    def error(self, name, **args):
        return dispatch_error(self.source, self.sign(self.claims(name, args)), name, **args)


@pytest.fixture(scope="module")
def gateway_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def dispatch_mcp(tmp_path, monkeypatch, gateway_key):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    source = build_source(tmp_path, monkeypatch, "ticket-mcp", SECRET_A)
    public_key = gateway_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    monkeypatch.setenv("REGISTRY_JWT_PUBLIC_KEY", public_key.decode())
    source.members.update((OWNER, OTHER))
    set_registry(source.reg)
    a, b = connect(source.net), connect(source.net, owner=OTHER)
    service = dispatch(source.net, Evidence(), a, b)
    authorize(service, a)
    authorize(service, b, user=OTHER)
    monkeypatch.setattr(ticket_api, "dispatcher", lambda *, evidence=None: service)

    worker_a = Worker(source, gateway_key, a, "worker-a", OWNER)
    worker_b = Worker(source, gateway_key, b, "worker-b", OTHER)
    try:
        yield source, service, a, b, worker_a, worker_b
    finally:
        set_registry(None)
        source.reg.db.close()


def dispatch_error(source, token, tool, **args):
    return json.loads(source.err(token, tool, **args))["code"]


def test_mcp_tools_require_verified_workstation_and_owner(dispatch_mcp, monkeypatch):
    source, service, a, b, worker_a, _ = dispatch_mcp
    row = queue(service)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = source.client.post(
        "/mcp",
        json=request,
        headers={"Authorization": f"Bearer {source.token('agent', 'unbound')}"},
    ).json()
    tools = {tool["name"]: tool["inputSchema"] for tool in response["result"]["tools"]}
    assert all(
        tools[name]["additionalProperties"] is False
        for name in (POLL, CLAIM, POLICY, RECEIPT, PROGRESS)
    )
    assert tools[CLAIM]["required"] == ["assignment_id"]
    assert worker_a.ok(POLL)["offers"][0]["id"] == row["id"]

    ordinary = source.token(
        "agent",
        "unbound",
        owner=OWNER,
        session="session-1",
        workstation=a["workstation_id"],
        ticket_dispatch={
            "workstation_id": a["workstation_id"],
            "connection_id": a["connection_id"],
        },
    )
    ordinary_gateway = worker_a.claims(POLL, {})
    del ordinary_gateway["aud"]
    assert dispatch_error(source, worker_a.sign(ordinary_gateway), POLL) == "forbidden"
    for tool in (POLL, CLAIM, POLICY, RECEIPT, PROGRESS):
        assert dispatch_error(source, ordinary, tool) == "forbidden"
    response = source.client.post(
        "/mcp",
        json={
            **request,
            "method": "tools/call",
            "params": {
                "name": POLL,
                "arguments": {},
                "_meta": {"workstation_id": a["workstation_id"], "owner": OWNER},
            },
        },
        headers={"Authorization": f"Bearer {ordinary}"},
    ).json()
    assert json.loads(response["result"]["content"][0]["text"])["code"] == "forbidden"
    assert worker_a.error(POLL, workstation_id=a["workstation_id"]) == "invalid_arguments"
    assert worker_a.error(CLAIM, assignment_id=True) == "invalid_arguments"

    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "review-fixture")
    for headers in (
        {
            "Authorization": "Bearer review-fixture",
            "X-Kory-Source-Workstation-Association": a["association"],
        },
        {"Authorization": f"Bearer {source.token('agent', 'expired', owner=OWNER, ttl=-10)}"},
    ):
        assert source.client.post("/mcp", json=request, headers=headers).status_code == 401

    assert replace(worker_a, box=b).error(POLL) == "forbidden"
    unknown = replace(worker_a, box={**a, "workstation_id": "w-" + "0" * 32})
    assert unknown.error(POLL) == "forbidden"
    source.clock.now += 61
    assert worker_a.error(POLL) == "forbidden"
    replacement = connect(source.net, box=a)
    assert worker_a.error(POLL) == "forbidden"
    assert replace(worker_a, box=replacement).ok(POLL)["offers"][0]["id"] == row["id"]


def test_dispatch_token_requires_gateway_key_and_exact_audience(dispatch_mcp):
    _, _, _, _, worker, _ = dispatch_mcp
    args = {}
    request = call(POLL, args)
    claims = worker.claims(POLL, args)
    shared_secret = jwt.encode(claims, SECRET_A, algorithm="HS256")
    assert worker.post(shared_secret, request).status_code == 401
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert worker.post(replace(worker, key=other_key).sign(claims), request).status_code == 401
    for overrides in (
        {"aud": [TICKET_DISPATCH_AUDIENCE]},
        {"aud": WORKSTATION_STREAM_AUDIENCE},
        {"kind": "human"},
        {"owner": ""},
        {"repos": [REPO]},
        {"workstation": ""},
        {"connection_id": None},
        {"iat": None},
        {"exp": claims["iat"] - 1},
        {"exp": claims["iat"] + 301},
        {"original_session": {"session_id": "unverified"}},
    ):
        assert worker.post(worker.sign({**claims, **overrides}), request).status_code == 401
    receive = worker.sign({**claims, "aud": STREAM_AUDIENCE})
    assert worker.post(receive, request).status_code == 403


def test_dispatch_token_cannot_open_agent_or_workstation_stream(dispatch_mcp):
    source, _, a, _, worker, _ = dispatch_mcp
    token = worker.sign(worker.claims(POLL, {}))
    session = source.ok(
        source.token("agent", worker.sub, owner=worker.owner),
        "register_agent_session",
        session_id="existing-session",
    )
    for path, headers in (
        (
            "/mcp/agent-stream",
            {"X-Kory-Agent-Session": session["session_id"], "X-Kory-Agent-Lease": session["lease"]},
        ),
        (
            "/mcp/workstation-stream",
            {"X-Kory-Workstation": a["workstation_id"], "X-Kory-Workstation-Secret": a["secret"]},
        ),
    ):
        with (
            pytest.raises(WebSocketDisconnect),
            source.client.websocket_connect(
                path, headers={**headers, "Authorization": f"Bearer {token}"}
            ),
        ):
            pytest.fail("ticket dispatch token opened a stream")


def test_dispatch_token_binds_one_tool_call_and_its_arguments(dispatch_mcp):
    _, service, _, _, worker, _ = dispatch_mcp
    row = queue(service)
    args = {"assignment_id": row["id"]}
    request = call(CLAIM, args)
    claims = worker.claims(CLAIM, args)
    token = worker.sign(claims)
    for other_request in (
        [request],
        [request, call(POLL, {})],
        call(CLAIM, {"assignment_id": "0" * 32}),
        call(RECEIPT, args),
        call("register_workstation", args),
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {key: value for key, value in request.items() if key != "id"},
    ):
        assert worker.post(token, other_request).status_code == 403
    for proof in (
        None,
        {**claims["gateway_proof"], "v": True},
        {**claims["gateway_proof"], "v": 2},
        {**claims["gateway_proof"], "jti": ""},
        {**claims["gateway_proof"], "session": "other-session"},
    ):
        invalid = worker.sign({**claims, "gateway_proof": proof})
        assert worker.post(invalid, request).status_code == 403
    non_dispatch = worker.sign(worker.claims("register_workstation", args))
    assert worker.post(non_dispatch, call("register_workstation", args)).status_code == 403
    assert worker.ok(POLL)["offers"][0]["id"] == row["id"]
    with_session = worker.sign(
        {
            **claims,
            "session": "worker-session",
            "gateway_proof": {**claims["gateway_proof"], "session": "worker-session"},
        }
    )
    first = worker.post(with_session, request).json()["result"]["structuredContent"]
    retry = worker.post(token, request).json()["result"]["structuredContent"]
    assert first["launch_allowed"] and not retry["launch_allowed"]
    assert first["claim_id"] == retry["claim_id"]


def test_mcp_poll_and_claim_require_the_same_candidate_owner(dispatch_mcp, monkeypatch):
    source, service, a, _, worker_a, _ = dispatch_mcp
    row = queue(service)
    assert worker_a.ok(POLL)["offers"] == [{"id": row["id"], "repository": REPO}]
    mismatched_candidate = (a["workstation_id"], OTHER, "2" * 32)
    monkeypatch.setattr(service, "candidate", lambda row: mismatched_candidate)
    assert worker_a.ok(POLL)["offers"] == []
    assert worker_a.error(CLAIM, assignment_id=row["id"]) == "unavailable"


def test_mcp_claim_retry_fenced_release_and_paused_reconciliation(dispatch_mcp):
    source, service, a, b, worker_a, worker_b = dispatch_mcp
    service.config = replace(service.config, enabled=False)
    assert worker_a.ok(POLL) == {"offers": [], "unconfirmed": []}
    assert queue(service) == {"status": "disabled"}
    service.config = replace(service.config, enabled=True)
    row = queue(service)
    target = {"assignment_id": row["id"]}
    assert worker_b.error(CLAIM, **target) == "unavailable"
    with ThreadPoolExecutor(2) as pool:
        replies = [pool.submit(worker_a.ok, CLAIM, **target) for _ in range(2)]
        claims = [reply.result() for reply in replies]
    assert sorted(claim["launch_allowed"] for claim in claims) == [False, True]
    assert claims[0]["claim_id"] == claims[1]["claim_id"]
    fence = {**target, "claim_id": claims[0]["claim_id"]}
    assert worker_b.error(POLICY, **fence) == "not_found"
    assert worker_a.ok(POLL)["unconfirmed"][0]["claim_id"] == fence["claim_id"]
    service.switch(True)
    assert worker_a.ok(POLICY, **fence) == {"allowed": False}
    assert worker_a.ok(POLICY, operation="first_prompt", **fence) == {"allowed": False}
    assert worker_a.ok(POLL)["unconfirmed"]
    assert worker_a.error(RECEIPT, outcome="not_started", **fence) == "invalid_arguments"
    assert worker_a.ok(RECEIPT, outcome="unknown", **fence)["status"] == "claimed"
    service.switch(False)
    assert worker_a.ok(POLICY, operation="first_prompt", **fence) == {"allowed": False}
    assert (
        worker_a.ok(RECEIPT, outcome="not_started", reason="launch_failed", **fence)["status"]
        == "released"
    )
    checkin(source.net, a, free=1)
    assert worker_b.ok(POLL)["offers"] == [{"id": row["id"], "repository": REPO}]
    reclaimed = worker_b.ok(CLAIM, **target)
    assert reclaimed["claim_id"] != fence["claim_id"]
    assert worker_a.error(RECEIPT, outcome="unknown", **fence) == "not_found"
    assert reclaimed["workstation_id"] == b["workstation_id"]


def test_mcp_kill_switch_stops_new_work_and_keeps_reconciliation(dispatch_mcp, monkeypatch):
    source, fixture, a, _, worker, _ = dispatch_mcp
    configure(monkeypatch, a, SEATS="2")
    checkin(source.net, a, free=3)

    def service():
        return TicketDispatch(source.net, DispatchConfig.from_env(), fixture.evidence)

    monkeypatch.setattr(ticket_api, "dispatcher", lambda *, evidence=None: service())
    claim = worker.ok(CLAIM, assignment_id=queue(service())["id"])
    fence = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    waiting = queue(service(), 2)
    assert worker.ok(POLICY, **fence) == {"allowed": True}
    assert worker.ok(POLL)["offers"] == [{"id": waiting["id"], "repository": REPO}]

    monkeypatch.setenv("KORY_SOURCE_TICKET_DISABLED", "1")
    polled = worker.ok(POLL)
    assert polled["offers"] == []
    assert [row["id"] for row in polled["unconfirmed"]] == [claim["id"]]
    assert worker.error(CLAIM, assignment_id=waiting["id"]) == "unavailable"
    for operation in ("launch", "first_prompt", "privileged_step"):
        assert worker.ok(POLICY, operation=operation, **fence) == {"allowed": False}
    assert worker.ok(RECEIPT, outcome="unknown", **fence)["status"] == "claimed"
    assert start(service(), claim, a)["status"] == "started"
    assert worker.ok(POLICY, operation="privileged_step", **fence) == {"allowed": False}

    # The same stalled report wakes the session only once the stop clears.
    report = {**fence, "progress": 1, "pr_number": 12, "state": "checks_failed"}
    worker.ok(PROGRESS, sequence=1, **report)
    source.clock.now += STALL_SECONDS
    checkin(source.net, a, free=3)
    start(service(), claim, a)
    worker.ok(PROGRESS, sequence=2, **report)
    service().reconcile()
    assert messages(source.net) == []
    monkeypatch.setenv("KORY_SOURCE_TICKET_DISABLED", "0")
    service().reconcile()
    assert len(messages(source.net)) == 1

    monkeypatch.setenv("KORY_SOURCE_TICKET_DISABLED", "1")
    report.update(state="shipped", merge_sha=SHA)
    worker.ok(PROGRESS, sequence=3, **report)
    fixture.evidence.pull_state = {"state": "closed", "merged": True, "merge_commit_sha": SHA}
    service().reconcile()
    assert service().detail("session-1")["status"] == "shipped"


def original_session(claim, session, runner):
    return {
        "assignment_id": claim["id"],
        "claim_id": claim["claim_id"],
        "session_id": session,
        "registration_sub": runner.sub,
        "registration_owner": runner.owner,
    }


def test_mcp_first_prompt_original_registration_and_receipt(dispatch_mcp):
    source, service, a, _, worker, _ = dispatch_mcp
    claim = worker.ok(CLAIM, assignment_id=queue(service)["id"])
    fence = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    first_prompt = {**fence, "operation": "first_prompt"}
    session = "original-session"
    runner = Actor("agent", "original-runner", owner=OWNER)
    proof = original_session(claim, session, runner)

    assert worker.ok(POLICY, **first_prompt) == {"allowed": True}
    assert replace(worker, original=proof).ok(POLICY, **first_prompt) == {"allowed": False}
    assert (
        worker.error(RECEIPT, outcome="started", session_id=session, **fence)
        == "registration_pending"
    )
    source.ok(
        source.token("agent", runner.sub, owner=runner.owner),
        "register_agent_session",
        session_id=session,
        repo=REPO,
        ticket=claim["ticket"],
        workstation_association=a["association"],
    )
    assert worker.ok(POLICY, **fence) == {"allowed": False}
    assert worker.ok(POLICY, **first_prompt) == {"allowed": False}
    assert worker.error(POLICY, session_id=session, **first_prompt) == "invalid_arguments"
    for invalid in (
        {**proof, "assignment_id": "0" * 32},
        {**proof, "claim_id": "0" * 32},
        {**proof, "registration_sub": "impostor"},
        {**proof, "registration_owner": OTHER},
        {**proof, "session_id": "another-session"},
    ):
        assert replace(worker, original=invalid).ok(POLICY, **first_prompt) == {"allowed": False}
    verified = replace(worker, original=proof)
    assert (
        verified.post(verified.sign(verified.claims(POLL, {})), call(POLL, {})).status_code == 403
    )
    assert verified.ok(POLICY, **first_prompt) == {"allowed": True}
    assert worker.ok(POLL)["unconfirmed"][0]["session_id"] == ""
    receipt = {**fence, "outcome": "started", "session_id": session}
    assert worker.ok(RECEIPT, **receipt)["status"] == "started"
    assert worker.ok(RECEIPT, **receipt)["session_id"] == session
    assert verified.ok(POLICY, **first_prompt) == {"allowed": True}
    assert worker.ok(POLICY, **first_prompt) == {"allowed": False}
    wrong_session = replace(worker, original={**proof, "session_id": "another-session"})
    assert wrong_session.ok(POLICY, **first_prompt) == {"allowed": False}

    service.evidence.eligible = False
    assert verified.ok(POLICY, **first_prompt) == {"allowed": False}
    service.evidence.eligible = True
    service.evidence.existing = PR
    assert verified.ok(POLICY, **first_prompt) == {"allowed": False}
    service.evidence.existing = ""
    service.evidence.unavailable = True
    assert verified.error(POLICY, **first_prompt) == "evidence_unavailable"
    service.evidence.unavailable = False

    authorize(service, a, enabled=False)
    authorize(service, a)
    assert verified.ok(POLICY, **first_prompt) == {"allowed": False}
    assert worker.ok(POLICY, operation="privileged_step", **fence) == {"allowed": False}


@pytest.mark.parametrize("conflict", ["other_session", "original_pr", "renamed_pr"])
def test_mcp_first_prompt_rechecks_conflicts_after_loading_evidence(
    dispatch_mcp, monkeypatch, conflict
):
    source, service, a, _, worker, _ = dispatch_mcp
    claim = worker.ok(CLAIM, assignment_id=queue(service)["id"])
    runner = Actor("agent", "original-runner", owner=OWNER)
    original_id = "original-session"
    registration = {
        "session_id": original_id,
        "repo": REPO,
        "ticket": claim["ticket"],
        "workstation_association": a["association"],
    }
    source.net.register(runner, registration)
    worker = replace(worker, original=original_session(claim, original_id, runner))
    args = {
        "assignment_id": claim["id"],
        "claim_id": claim["claim_id"],
        "operation": "first_prompt",
    }
    current = service.evidence.issue(claim["issue_id"], ORGANIZATION, TEAM)
    current.update(identifier="EX-99", url="https://linear.app/example/issue/EX-99")
    monkeypatch.setattr(service.evidence, "issue", lambda *args: current)
    assert worker.ok(POLICY, **args) == {"allowed": True}

    def existing_pr(repo, issue):
        assert repo == REPO
        if conflict == "renamed_pr" and issue["identifier"] == claim["ticket"]:
            return PR
        if conflict == "other_session":
            source.net.register(
                Actor("agent", "other-runner", owner=OWNER),
                {
                    **registration,
                    "session_id": "conflicting-session",
                    "ticket": current["identifier"],
                },
            )
        if conflict == "original_pr":
            source.net.register(runner, {**registration, "pr": PR})
        return ""

    monkeypatch.setattr(service.evidence, "existing_pr", existing_pr)
    assert worker.ok(POLICY, **args) == {"allowed": False}


def test_mcp_progress_retries_wake_once_and_verify_ship(dispatch_mcp):
    source, service, a, _, worker, _ = dispatch_mcp
    claim = worker.ok(CLAIM, assignment_id=queue(service)["id"])
    fence = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    report = {**fence, "sequence": 1, "progress": 1, "pr_number": 12}
    assert worker.error(PROGRESS, state="working", **report) == "not_started"
    start(service, claim, a)
    assert worker.ok(PROGRESS, state="working", **report)["pr"] == PR
    source.clock.now += STALL_SECONDS
    checkin(source.net, a)
    start(service, claim, a)
    report["sequence"] = 2
    worker.ok(PROGRESS, state="waiting_ci", **report)
    worker.ok(PROGRESS, state="checks_failed", **report)  # Same sequence is a retry.
    service.reconcile()
    assert messages(source.net) == []
    report["sequence"] = 3
    worker.ok(PROGRESS, state="checks_failed", **report)
    service.reconcile()
    service.reconcile()
    assert len(messages(source.net)) == 1

    report["sequence"] = 4
    assert worker.ok(PROGRESS, state="shipped", merge_sha=SHA, **report)["status"] == "started"
    service.evidence.pull_state = {"state": "closed", "merged": True, "merge_commit_sha": "b" * 40}
    service.reconcile()
    assert service.detail("session-1")["status"] == "started"
    service.evidence.pull_state["merge_commit_sha"] = SHA
    service.reconcile()
    assert service.detail("session-1")["status"] == "shipped"


# ── a shared machine's own sessions ─────────────────────────────────────

MACHINE = f"machine-{MACHINE_ACCOUNT}"  # the machine `recover` binds


def machine_session(worker, binding, *, sub=MACHINE, owner=MACHINE_ACCOUNT, **metadata):
    """Register one session as the gateway signs it for a verified machine."""
    now = int(time.time())
    token = worker.sign(
        {
            "aud": AGENT_MESSAGING_AUDIENCE,
            "kind": "agent",
            "model": "example-model-1",
            "sub": sub,
            "owner": owner,
            "session": binding,
            "verified_workstation": True,
            "iat": now,
            "exp": now + 300,
        }
    )
    return worker.source.ok(token, "register_agent_session", **metadata)["session_id"]


@pytest.fixture
def shared_machine(dispatch_mcp, gateway_key, monkeypatch):
    """A worker on a recovered shared machine that holds a claim."""
    source, _, a, b, _, _ = dispatch_mcp
    box = connect(source.net, owner=MACHINE_ACCOUNT)
    worker = Worker(source, gateway_key, box, "machine-account-id", MACHINE_ACCOUNT)
    machine_session(worker, "earlier")
    box = connect(source.net, owner=MACHINE_ACCOUNT, box=recover(source.net, box, MACHINE_ACCOUNT))
    service = dispatch(source.net, Evidence(), box, a, b)
    monkeypatch.setattr(ticket_api, "dispatcher", lambda *, evidence=None: service)
    grant_row(source.net, box, MACHINE_ACCOUNT)
    worker = replace(worker, box=box)
    return service, worker, worker.ok(CLAIM, assignment_id=queue(service)["id"])


def first_prompt(worker, claim, session, registrar, owner=MACHINE_ACCOUNT):
    proof = original_session(claim, session, Actor("agent", registrar, owner=owner))
    return replace(worker, original=proof).ok(
        POLICY,
        assignment_id=claim["id"],
        claim_id=claim["claim_id"],
        operation="first_prompt",
    )["allowed"]


def started(claim, session):
    return {
        "assignment_id": claim["id"],
        "claim_id": claim["claim_id"],
        "outcome": "started",
        "session_id": session,
    }


# The proof names the machine that registered the session, or the worker that
# reports it when the gateway builds the proof from the worker's sign-in.
@pytest.mark.parametrize("registrar", [MACHINE, "machine-account-id"])
def test_a_shared_machines_session_runs_its_ticket(shared_machine, registrar):
    service, worker, claim = shared_machine
    net = service.net
    session = machine_session(worker, "ticket", repo=REPO, ticket=claim["ticket"])
    assert first_prompt(worker, claim, session, registrar)
    assert worker.ok(RECEIPT, **started(claim, session))["status"] == "started"
    assert first_prompt(worker, claim, session, registrar)
    fence = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    report = {**fence, "progress": 1, "pr_number": 12}
    assert worker.ok(PROGRESS, sequence=1, state="working", **report)["pr"] == PR

    # The recovery message reaches the same session.
    net.clock.now += STALL_SECONDS
    checkin(net, worker.box)
    machine_session(worker, "ticket", repo=REPO, ticket=claim["ticket"])
    worker.ok(PROGRESS, sequence=2, state="checks_failed", **report)
    service.reconcile()
    assert service.detail(session)["stall_reason"] == ""
    assert len(messages(net)) == 1
    # Nothing is saved on the session: the link is read from the recovery binding.
    assert net._get_session(session)["workstation_id"] == ""


@pytest.mark.parametrize(
    "case", ["machine", "owner", "ticket", "repository", "ordinary", "unrecovered", "rebound"]
)
def test_only_the_recovered_machines_own_session_runs_its_ticket(shared_machine, case):
    service, worker, claim = shared_machine
    net = service.net
    sub, owner = MACHINE, MACHINE_ACCOUNT
    metadata = {"repo": REPO, "ticket": claim["ticket"], "workstation": "same display name"}
    if case == "machine":
        sub = "machine-other"
    elif case == "owner":
        owner = OTHER
    elif case == "ticket":
        metadata["ticket"] = "EX-2"
    elif case == "repository":
        metadata["repo"] = "example/other"
    elif case == "unrecovered":
        net.db.execute("DELETE FROM registry_workstation_recovery_bindings")
        # Its owner needs an account here, or the call is refused before the session is read.
        worker.source.members.add(MACHINE_ACCOUNT)
    elif case == "rebound":
        # The machine belongs to another workstation of the same owner.
        other = connect(net, owner=MACHINE_ACCOUNT)
        net.db.execute(
            "UPDATE registry_workstation_recovery_bindings SET workstation_id = ?",
            (other["workstation_id"],),
        )
        worker.source.members.add(MACHINE_ACCOUNT)
    if case == "ordinary":
        # Any ordinary token may carry the machine's name as its subject.
        session = "ordinary-session"
        net.register(Actor("agent", sub, owner=owner), {"session_id": session, **metadata})
    else:
        session = machine_session(worker, "ticket", sub=sub, owner=owner, **metadata)
    assert worker.ok(POLL)["unconfirmed"][0]["id"] == claim["id"]
    for registrar in {sub, MACHINE, worker.sub}:
        for registration_owner in {owner, MACHINE_ACCOUNT}:
            assert not first_prompt(worker, claim, session, registrar, registration_owner)
    assert worker.error(RECEIPT, **started(claim, session)) == "forbidden"


def test_a_shared_machines_first_prompt_needs_a_matching_live_proof(shared_machine):
    service, worker, claim = shared_machine
    session = machine_session(worker, "ticket", repo=REPO, ticket=claim["ticket"])
    assert first_prompt(worker, claim, session, MACHINE)
    assert not first_prompt(worker, claim, session, "another-agent")
    assert not first_prompt(worker, claim, session, MACHINE, OTHER)
    assert not first_prompt(worker, claim, session, worker.sub, OTHER)
    second = machine_session(worker, "second", repo=REPO, ticket=claim["ticket"])
    assert not first_prompt(worker, claim, session, MACHINE)  # conflicting work
    service.net.db.execute("DELETE FROM registry_agent_sessions WHERE id = ?", (second,))
    service.net.clock.now += 91
    checkin(service.net, worker.box)
    assert not first_prompt(worker, claim, session, MACHINE)


def test_a_workers_own_name_does_not_pass_for_a_personal_session(dispatch_mcp):
    source, service, a, _, worker, _ = dispatch_mcp
    claim = worker.ok(CLAIM, assignment_id=queue(service)["id"])
    metadata = {"repo": REPO, "ticket": claim["ticket"]}
    # Its owner's personal workstation still needs the session's own registrar.
    source.net.register(
        Actor("agent", "runner", owner=OWNER),
        {"session_id": "s", "workstation_association": a["association"], **metadata},
    )
    assert not first_prompt(worker, claim, "s", worker.sub, OWNER)
    assert first_prompt(worker, claim, "s", "runner", OWNER)


def test_another_workstations_worker_cannot_use_the_shared_machines_session(
    shared_machine, dispatch_mcp
):
    _, worker, claim = shared_machine
    session = machine_session(worker, "ticket", repo=REPO, ticket=claim["ticket"])
    outsider = dispatch_mcp[4]
    args = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    assert outsider.error(RECEIPT, **started(claim, session)) == "not_found"
    assert outsider.error(POLICY, operation="first_prompt", **args) == "not_found"
    # Nor can it bring that session to a ticket of its own.
    own = outsider.ok(CLAIM, assignment_id=queue(shared_machine[0], 2)["id"])
    session = machine_session(worker, "own", repo=REPO, ticket=own["ticket"])
    for registrar in (MACHINE, outsider.sub, worker.sub):
        for owner in (OWNER, MACHINE_ACCOUNT):
            assert not first_prompt(outsider, own, session, registrar, owner)
    assert outsider.error(RECEIPT, **started(own, session)) == "forbidden"
