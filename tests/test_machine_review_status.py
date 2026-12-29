"""A recovered shared machine's own account reads review status, and nothing else."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import replace

import jwt
import pytest

from mira.auto_review import requests
from mira.registry import access
from mira.registry.decision_evidence import canonical_sha256
from mira.registry.model import Actor
from tests import test_workstation_recovery as recovery
from tests.test_agent_network import register
from tests.test_workstations import OTHER, box_token, register_box

MACHINE, OTHER_MACHINE = recovery.MACHINE, recovery.OTHER_MACHINE
ACCOUNT = recovery.MACHINE_ACCOUNT
ACCOUNT_SUB = "00000000-0000-4000-8000-000000000001"
READER_SUB = "00000000-0000-4000-8000-000000000002"
REPO = "example/project"
STATUS = {"repo": REPO, "pr_numbers": [7]}
TOOL = "get_review_status"

source = recovery.source
people = recovery.people
fast_stream = recovery.fast_stream
gateway_key = recovery.gateway_key
gateway = recovery.gateway
machine_token = recovery.machine_token


@pytest.fixture(autouse=True)
def policy(source, monkeypatch):
    """Set the deployment policy: one reader, one repository."""
    monkeypatch.setattr("mira.dashboard.api._app_db", source.db)

    def write(**changes):
        manifest = {
            "schema": access.POLICY_SCHEMA,
            "corpus_id": "example-history",
            "policy_version": "1",
            "enabled": True,
            "approval": {
                "reference": "https://example.com/approval",
                "approved_by": "example",
                "approved_at": "2026-01-01T00:00:00Z",
                "expires_at": "2999-01-01T00:00:00Z",
            },
            "repositories": [{"id": "R_1", "full_name": REPO}],
            "linear_teams": [],
            "readers": [{"namespace": "registry-jwt", "id": READER_SUB}],
            "import_operators": [],
            **changes,
        }
        monkeypatch.setenv(access.POLICY_ENV, json.dumps(manifest))

    write()
    return write


@pytest.fixture
def signed(gateway, gateway_key):
    """One call as the gateway signs it: ``sub`` and ``owner`` of one account, and a call proof."""

    def issue(name=TOOL, arguments=STATUS, *, proof=None, **overrides):
        now = int(time.time())
        claims = {
            "kind": "agent",
            "sub": ACCOUNT_SUB,
            "owner": ACCOUNT,
            "model": "unattributed:example-client",
            "client": "example-client",
            "iat": now,
            "exp": now + 300,
            "gateway_proof": {
                "v": 1,
                "jti": uuid.uuid4().hex,
                "tool": name,
                "args_sha256": canonical_sha256(arguments),
                **(proof or {}),
            },
            **overrides,
        }
        claims = {key: value for key, value in claims.items() if value is not None}
        return jwt.encode(claims, gateway_key, algorithm="RS256")

    return issue


@pytest.fixture
def recovered(source, people, gateway, machine_token):
    box = register_box(source, box_token(source, owner=ACCOUNT))
    register(source, machine_token("one", owner=ACCOUNT))
    recovery.recover(source, box, gateway, owner=ACCOUNT)
    return box


def refused(source, token, arguments=STATUS) -> bool:
    return source.err(token, TOOL, **arguments) == "not found"


def test_the_machines_own_account_reads_review_status(source, recovered, signed):
    answer = source.ok(signed(), TOOL, **STATUS)
    assert answer["repo"] == REPO
    assert [(p["pr_number"], p["state"]) for p in answer["pull_requests"]] == [(7, "none")]
    # The gateway also signs the caller's own MCP session, when it has one.
    source.ok(signed(proof={"session": "example-session"}), TOOL, **STATUS)


def test_a_repository_outside_the_policy_is_refused(source, recovered, signed):
    outside = {**STATUS, "repo": "example/private"}
    assert refused(source, signed(arguments=outside), outside)


@pytest.mark.parametrize(
    "changes",
    [
        {"owner": OTHER},
        {"owner": "another-machine"},
        {"owner": ACCOUNT.upper()},
        {"owner": None},
        {"owner": MACHINE, "sub": MACHINE},
        {"owner": None, "sub": ACCOUNT},
        {"kind": "human"},
        {"repos": [REPO]},
    ],
    ids=str,
)
def test_another_account_is_refused(source, recovered, signed, changes):
    assert refused(source, signed(**changes))


@pytest.mark.parametrize(
    "proof",
    [
        {"tool": "request_review"},
        {"args_sha256": canonical_sha256({**STATUS, "pr_numbers": [8]})},
        {"args_sha256": None},
        {"jti": "x"},
        {"v": 2},
        {"v": True},
        {"extra": "x"},
    ],
    ids=str,
)
def test_the_gateway_must_have_signed_this_exact_call(source, recovered, signed, proof):
    assert refused(source, signed(proof=proof))


@pytest.mark.parametrize("sub", [ACCOUNT_SUB, MACHINE, ACCOUNT])
def test_an_ordinary_token_with_the_machines_name_is_refused(source, recovered, signed, sub):
    assert refused(source, box_token(source, owner=ACCOUNT, sub=sub))
    assert refused(source, signed(sub=sub, gateway_proof=None))


def test_a_messaging_credential_still_reads_nothing(source, recovered, machine_token):
    reply = source.err(machine_token("one", owner=ACCOUNT), TOOL, **STATUS)
    assert reply == "this token is scoped to agent messaging"


def test_an_unrecovered_machine_is_refused(source, people, signed, machine_token):
    register_box(source, box_token(source, owner=ACCOUNT))
    register(source, machine_token("one", owner=ACCOUNT))
    assert refused(source, signed())


def test_another_unrecovered_machine_is_refused(source, recovered, signed, machine_token):
    register_box(source, box_token(source, owner="another-machine"))
    register(source, machine_token("two", owner="another-machine", sub=OTHER_MACHINE))
    assert refused(source, signed(owner="another-machine"))


def test_a_person_who_recovered_a_workstation_is_refused(source, people, signed, gateway):
    recovery.recover(source, register_box(source, box_token(source)), gateway)
    assert refused(source, signed(owner=recovery.OWNER))


def test_a_name_a_person_has_or_had_is_refused(source, people, recovered, signed):
    username = ACCOUNT.title()
    source.add_member(username)
    assert refused(source, signed())
    recovery.remove_account(source, people, username)
    assert refused(source, signed())


def test_a_removed_workstation_is_refused(source, recovered, signed):
    source.reg.db.execute(
        "DELETE FROM registry_workstations WHERE id = ?", (recovered["workstation_id"],)
    )
    assert refused(source, signed())


@pytest.mark.parametrize("sub", [ACCOUNT_SUB, READER_SUB])
def test_a_disabled_expired_or_missing_policy_refuses_everyone(
    source, recovered, signed, policy, monkeypatch, sub
):
    token = signed(sub=sub)
    source.ok(token, TOOL, **STATUS)
    policy(enabled=False)
    assert refused(source, token)
    policy(
        approval={
            "reference": "https://example.com/approval",
            "approved_by": "example",
            "approved_at": "2020-01-01T00:00:00Z",
            "expires_at": "2020-01-02T00:00:00Z",
        }
    )
    assert refused(source, token)
    monkeypatch.delenv(access.POLICY_ENV)
    assert refused(source, token)


def test_the_listed_reader_is_unchanged(source, people, signed):
    # No recovery and no call proof, from an ordinary token, as before.
    token = source.token("agent", READER_SUB)
    assert source.ok(token, TOOL, **STATUS)["repo"] == REPO
    assert refused(source, token, {**STATUS, "repo": "example/private"})


SECRET = "zephyrquartz"


@pytest.fixture
def corpus(source, recovered):
    """One imported ticket with a comment, and one imported decision."""
    tag = ("example-history", "1")
    human = Actor("human", "importer")
    [work] = source.reg.import_items(
        "linear",
        [
            {
                "source_id": "issue-1",
                "source_version": 1,
                "kind": "work",
                "title": f"Ticket {SECRET}",
                "ticket": "EX-1",
                "repo": REPO,
            }
        ],
        human,
        corpus=tag,
    )
    [decision] = source.reg.import_items(
        "github",
        [
            {
                "source_id": "pr-1:0",
                "source_version": 1,
                "kind": "decision",
                "title": f"Decision {SECRET}",
                "body": f"We decided on {SECRET}.",
                "repo": REPO,
                "scope": "repo",
            }
        ],
        human,
        corpus=tag,
    )
    return work["object_id"], decision["object_id"]


def test_the_account_gets_no_corpus_read(source, corpus, signed):
    work, decision = corpus
    reads = [
        ("search_decisions", {"query": SECRET}),
        ("get_live_decisions", {"repo": REPO}),
        ("get_live_decisions", {"ids": [decision]}),
        ("get_decision_chain", {"id": decision}),
        ("get_context", {"ticket": "EX-1"}),
        ("get_context", {"work_id": work}),
        ("get_context", {"repo": REPO, "query": SECRET}),
        ("ask_source_question", {"question": "What did we decide?", "repo": REPO}),
        ("explain_pr_decisions", {"repo": REPO, "pr_number": 7}),
    ]
    source.ok(signed(), TOOL, **STATUS)
    seen_by_reader = 0
    for name, arguments in reads:
        account = call(source, signed(name, arguments), name, arguments)
        stranger = call(
            source, signed(name, arguments, sub="stranger", owner=OTHER), name, arguments
        )
        reader = call(source, signed(name, arguments, sub=READER_SUB), name, arguments)
        assert f"Ticket {SECRET}" not in account and f"Decision {SECRET}" not in account, name
        assert account == stranger, name
        seen_by_reader += f" {SECRET}" in reader
    # The records are there to be read: only the policy kept them back.
    assert seen_by_reader >= 5


def test_the_account_cannot_request_a_review(source, recovered, signed):
    arguments = {"repo": REPO, "pr_number": 7}
    assert source.err(signed("request_review", arguments), "request_review", **arguments) == (
        "not found"
    )


def test_the_grant_is_no_read_context(source, recovered, signed, monkeypatch):
    seen = []
    real = requests.status_from_mcp

    async def spy(args, ctx, **kwargs):
        seen.append(ctx)
        return await real(args, ctx, **kwargs)

    monkeypatch.setattr(requests, "status_from_mcp", spy)
    source.ok(signed(), TOOL, **STATUS)
    # Its own name opens only its own Personal decisions, and nothing in the corpus.
    own = frozenset({ACCOUNT})
    assert seen == [replace(access.DENIED, people=own)]


def call(source, token, name, arguments) -> str:
    reply = source.client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    return json.dumps(reply.json()["result"])
