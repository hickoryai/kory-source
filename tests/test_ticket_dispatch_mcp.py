"""Verify the ticket dispatcher through authenticated MCP requests."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from mira.registry import mcp, set_registry, ticket_api
from mira.registry.agent_network import session_principal
from mira.registry.model import Actor, OriginalTicketSession, TicketDispatchBinding
from mira.registry.ticket_dispatch import STALL_SECONDS
from tests.test_agent_network import SECRET_A, build_source
from tests.test_ticket_dispatch import (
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
    connect,
    dispatch,
    messages,
    queue,
    start,
)

POLL = "poll_ticket_dispatch"
CLAIM = "claim_ticket_dispatch"
POLICY = "check_ticket_dispatch_policy"
RECEIPT = "report_ticket_dispatch_receipt"
PROGRESS = "report_ticket_dispatch_progress"


@pytest.fixture
def dispatch_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    source = build_source(tmp_path, monkeypatch, "ticket-mcp", SECRET_A)
    source.members.update((OWNER, OTHER))
    set_registry(source.reg)
    a, b = connect(source.net), connect(source.net, owner=OTHER)
    service = dispatch(source.net, Evidence(), a, b)
    authorize(service, a)
    authorize(service, b, user=OTHER)
    monkeypatch.setattr(ticket_api, "dispatcher", lambda *, evidence=None: service)

    bindings = {}
    verify = mcp.verify_header

    def verified_actor(authorization):
        actor, claims = verify(authorization)
        # Stand-in for the dependent gateway adapter. Never read the binding
        # from the MCP request, arguments, metadata or ordinary JWT claims.
        return replace(actor, ticket_dispatch=bindings.get(authorization)), claims

    monkeypatch.setattr(mcp, "verify_header", verified_actor)

    def bind(token, box, original=None):
        bindings[f"Bearer {token}"] = TicketDispatchBinding(
            box["workstation_id"], box["connection_id"], original
        )

    worker_a = source.token("agent", "worker-a", owner=OWNER)
    worker_b = source.token("agent", "worker-b", owner=OTHER)
    bind(worker_a, a)
    bind(worker_b, b)
    try:
        yield source, service, a, b, worker_a, worker_b, bind
    finally:
        set_registry(None)
        source.reg.db.close()


def dispatch_error(source, token, tool, **args):
    return json.loads(source.err(token, tool, **args))["code"]


def test_mcp_tools_require_verified_workstation_and_owner(dispatch_mcp, monkeypatch):
    source, service, a, b, worker_a, _, bind = dispatch_mcp
    row = queue(service)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = source.client.post(
        "/mcp", json=request, headers={"Authorization": f"Bearer {worker_a}"}
    ).json()
    tools = {tool["name"]: tool["inputSchema"] for tool in response["result"]["tools"]}
    assert all(
        tools[name]["additionalProperties"] is False
        for name in (POLL, CLAIM, POLICY, RECEIPT, PROGRESS)
    )
    assert tools[CLAIM]["required"] == ["assignment_id"]
    assert source.ok(worker_a, POLL)["offers"][0]["id"] == row["id"]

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
    assert (
        dispatch_error(source, worker_a, POLL, workstation_id=a["workstation_id"])
        == "invalid_arguments"
    )
    assert dispatch_error(source, worker_a, CLAIM, assignment_id=True) == "invalid_arguments"

    for token in (
        source.token("agent", "wrong-owner", owner=OTHER),
        source.token("agent", "no-owner"),
        source.token("human", OWNER, owner=OWNER),
        source.token("agent", "repository-token", owner=OWNER, repos=[REPO]),
    ):
        bind(token, a)
        assert dispatch_error(source, token, POLL) == "forbidden"

    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "review-fixture")
    for headers in (
        {
            "Authorization": "Bearer review-fixture",
            "X-Kory-Source-Workstation-Association": a["association"],
        },
        {"Authorization": f"Bearer {source.token('agent', 'expired', owner=OWNER, ttl=-10)}"},
    ):
        assert source.client.post("/mcp", json=request, headers=headers).status_code == 401

    bind(worker_a, b)
    assert dispatch_error(source, worker_a, POLL) == "forbidden"
    bind(worker_a, {**a, "workstation_id": "w-" + "0" * 32})
    assert dispatch_error(source, worker_a, POLL) == "forbidden"
    bind(worker_a, a)
    source.clock.now += 61
    assert dispatch_error(source, worker_a, POLL) == "forbidden"
    replacement = connect(source.net, box=a)
    assert dispatch_error(source, worker_a, POLL) == "forbidden"
    bind(worker_a, replacement)
    assert source.ok(worker_a, POLL)["offers"][0]["id"] == row["id"]


def test_mcp_poll_and_claim_require_the_same_candidate_owner(dispatch_mcp, monkeypatch):
    source, service, a, _, worker_a, _, _ = dispatch_mcp
    row = queue(service)
    assert source.ok(worker_a, POLL)["offers"] == [{"id": row["id"], "repository": REPO}]
    mismatched_candidate = (a["workstation_id"], OTHER, "2" * 32)
    monkeypatch.setattr(service, "candidate", lambda row: mismatched_candidate)
    assert source.ok(worker_a, POLL)["offers"] == []
    assert dispatch_error(source, worker_a, CLAIM, assignment_id=row["id"]) == "unavailable"


def test_mcp_claim_retry_fenced_release_and_paused_reconciliation(dispatch_mcp):
    source, service, a, b, worker_a, worker_b, _ = dispatch_mcp
    service.config = replace(service.config, enabled=False)
    assert source.ok(worker_a, POLL) == {"offers": [], "unconfirmed": []}
    assert queue(service) == {"status": "disabled"}
    service.config = replace(service.config, enabled=True)
    row = queue(service)
    target = {"assignment_id": row["id"]}
    assert dispatch_error(source, worker_b, CLAIM, **target) == "unavailable"
    with ThreadPoolExecutor(2) as pool:
        replies = [pool.submit(source.ok, worker_a, CLAIM, **target) for _ in range(2)]
        claims = [reply.result() for reply in replies]
    assert sorted(claim["launch_allowed"] for claim in claims) == [False, True]
    assert claims[0]["claim_id"] == claims[1]["claim_id"]
    fence = {**target, "claim_id": claims[0]["claim_id"]}
    assert dispatch_error(source, worker_b, POLICY, **fence) == "not_found"
    assert source.ok(worker_a, POLL)["unconfirmed"][0]["claim_id"] == fence["claim_id"]
    service.switch(True)
    assert source.ok(worker_a, POLICY, **fence) == {"allowed": False}
    assert source.ok(worker_a, POLICY, operation="first_prompt", **fence) == {"allowed": False}
    assert source.ok(worker_a, POLL)["unconfirmed"]
    assert (
        dispatch_error(source, worker_a, RECEIPT, outcome="not_started", **fence)
        == "invalid_arguments"
    )
    assert source.ok(worker_a, RECEIPT, outcome="unknown", **fence)["status"] == "claimed"
    service.switch(False)
    assert source.ok(worker_a, POLICY, operation="first_prompt", **fence) == {"allowed": False}
    assert (
        source.ok(worker_a, RECEIPT, outcome="not_started", reason="launch_failed", **fence)[
            "status"
        ]
        == "released"
    )
    checkin(source.net, a, free=1)
    assert source.ok(worker_b, POLL)["offers"] == [{"id": row["id"], "repository": REPO}]
    reclaimed = source.ok(worker_b, CLAIM, **target)
    assert reclaimed["claim_id"] != fence["claim_id"]
    assert dispatch_error(source, worker_a, RECEIPT, outcome="unknown", **fence) == "not_found"
    assert reclaimed["workstation_id"] == b["workstation_id"]


def test_mcp_first_prompt_original_registration_and_receipt(dispatch_mcp):
    source, service, a, _, worker, _, bind = dispatch_mcp
    claim = source.ok(worker, CLAIM, assignment_id=queue(service)["id"])
    fence = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    first_prompt = {**fence, "operation": "first_prompt"}
    session = "original-session"
    runner = Actor("agent", "original-runner", owner=OWNER)
    proof = OriginalTicketSession(
        claim["id"], claim["claim_id"], session, session_principal(runner)
    )

    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": True}
    assert (
        dispatch_error(source, worker, RECEIPT, outcome="started", session_id=session, **fence)
        == "registration_pending"
    )
    source.net.register(
        runner,
        {
            "session_id": session,
            "repo": REPO,
            "ticket": claim["ticket"],
            "workstation_association": a["association"],
        },
    )
    assert source.ok(worker, POLICY, **fence) == {"allowed": False}
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": False}
    assert (
        dispatch_error(source, worker, POLICY, session_id=session, **first_prompt)
        == "invalid_arguments"
    )
    for invalid in (
        replace(proof, assignment_id="0" * 32),
        replace(proof, claim_id="0" * 32),
        replace(
            proof, registration_principal=session_principal(Actor("agent", "impostor", owner=OWNER))
        ),
    ):
        bind(worker, a, invalid)
        assert source.ok(worker, POLICY, **first_prompt) == {"allowed": False}
    bind(worker, a, proof)
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": True}
    assert source.ok(worker, POLL)["unconfirmed"][0]["session_id"] == ""
    receipt = {**fence, "outcome": "started", "session_id": session}
    assert source.ok(worker, RECEIPT, **receipt)["status"] == "started"
    assert source.ok(worker, RECEIPT, **receipt)["session_id"] == session
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": True}
    bind(worker, a, replace(proof, session_id="another-session"))
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": False}
    bind(worker, a, proof)

    service.evidence.eligible = False
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": False}
    service.evidence.eligible = True
    service.evidence.existing = PR
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": False}
    service.evidence.existing = ""
    service.evidence.unavailable = True
    assert dispatch_error(source, worker, POLICY, **first_prompt) == "evidence_unavailable"
    service.evidence.unavailable = False

    authorize(service, a, enabled=False)
    authorize(service, a)
    assert source.ok(worker, POLICY, **first_prompt) == {"allowed": False}
    assert source.ok(worker, POLICY, operation="privileged_step", **fence) == {"allowed": False}


@pytest.mark.parametrize("conflict", ["other_session", "original_pr", "renamed_pr"])
def test_mcp_first_prompt_rechecks_conflicts_after_loading_evidence(
    dispatch_mcp, monkeypatch, conflict
):
    source, service, a, _, worker, _, bind = dispatch_mcp
    claim = source.ok(worker, CLAIM, assignment_id=queue(service)["id"])
    runner = Actor("agent", "original-runner", owner=OWNER)
    original_id = "original-session"
    registration = {
        "session_id": original_id,
        "repo": REPO,
        "ticket": claim["ticket"],
        "workstation_association": a["association"],
    }
    source.net.register(runner, registration)
    bind(
        worker,
        a,
        OriginalTicketSession(
            claim["id"], claim["claim_id"], original_id, session_principal(runner)
        ),
    )
    args = {
        "assignment_id": claim["id"],
        "claim_id": claim["claim_id"],
        "operation": "first_prompt",
    }
    current = service.evidence.issue(claim["issue_id"], ORGANIZATION, TEAM)
    current.update(identifier="EX-99", url="https://linear.app/example/issue/EX-99")
    monkeypatch.setattr(service.evidence, "issue", lambda *args: current)
    assert source.ok(worker, POLICY, **args) == {"allowed": True}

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
    assert source.ok(worker, POLICY, **args) == {"allowed": False}


def test_mcp_progress_retries_wake_once_and_verify_ship(dispatch_mcp):
    source, service, a, _, worker, _, _ = dispatch_mcp
    claim = source.ok(worker, CLAIM, assignment_id=queue(service)["id"])
    fence = {"assignment_id": claim["id"], "claim_id": claim["claim_id"]}
    report = {**fence, "sequence": 1, "progress": 1, "pr_number": 12}
    assert dispatch_error(source, worker, PROGRESS, state="working", **report) == "not_started"
    start(service, claim, a)
    assert source.ok(worker, PROGRESS, state="working", **report)["pr"] == PR
    source.clock.now += STALL_SECONDS
    checkin(source.net, a)
    start(service, claim, a)
    report["sequence"] = 2
    source.ok(worker, PROGRESS, state="waiting_ci", **report)
    source.ok(worker, PROGRESS, state="checks_failed", **report)  # Same sequence is a retry.
    service.reconcile()
    assert messages(source.net) == []
    report["sequence"] = 3
    source.ok(worker, PROGRESS, state="checks_failed", **report)
    service.reconcile()
    service.reconcile()
    assert len(messages(source.net)) == 1

    report["sequence"] = 4
    assert (
        source.ok(worker, PROGRESS, state="shipped", merge_sha=SHA, **report)["status"] == "started"
    )
    service.evidence.pull_state = {"state": "closed", "merged": True, "merge_commit_sha": "b" * 40}
    service.reconcile()
    assert service.detail("session-1")["status"] == "started"
    service.evidence.pull_state["merge_commit_sha"] = SHA
    service.reconcile()
    assert service.detail("session-1")["status"] == "shipped"
