"""Exercise the dispatcher with registered workstations and read-only evidence fixtures."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import replace
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from mira.registry import set_registry, ticket_api, workstation_recovery
from mira.registry.agent_network import AgentNetwork, session_principal
from mira.registry.db import RegistryDB
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError, TicketDispatchBinding
from mira.registry.service import Registry
from mira.registry.ticket_dispatch import (
    REPORT_FRESH_SECONDS,
    STALL_SECONDS,
    WAKE_GRACE_SECONDS,
    DispatchConfig,
    TicketDispatch,
)
from mira.registry.ticket_evidence import EvidenceUnavailable
from mira.registry.workstations import StartRefused
from tests.server_db import BACKENDS, fresh_database
from tests.test_agent_network import ADMIN_PASSWORD, SECRET_A, build_source
from tests.test_decision_registry import Clock

REPO = "example/service"
OTHER_REPO = "example/other"
OWNER = "developer"
OTHER = "other"
ORGANIZATION = "test-organization"
TEAM = "test-team"
PR = f"https://github.com/{REPO}/pull/12"
SHA = "a" * 40


class Evidence:
    eligible = True
    existing = ""
    pull_state = {"state": "open", "merged": False}
    unavailable = False
    references_ticket = True
    attachments: tuple[str, ...] = ()

    def issue(self, issue_id, organization, team_id, *, include_closed=False):
        assert (organization, team_id) == (ORGANIZATION, TEAM)
        index = UUID(issue_id).int
        return {
            "id": issue_id,
            "identifier": f"EX-{index}",
            "eligible": self.eligible,
            "url": f"https://linear.app/example/issue/EX-{index}",
            "prs": self.attachments,
        }

    def existing_pr(self, repository, ticket):
        if self.unavailable:
            raise EvidenceUnavailable("fixture evidence unavailable")
        return self.existing

    def pull(self, repository, number, *, ticket=""):
        assert repository == REPO and number == 12
        return {**self.pull_state, "references_ticket": self.references_ticket}

    def close(self):
        pass


def connect(net, *, free=2, repo=REPO, owner=OWNER, box=None):
    actor = Actor("agent", f"relay-{owner}", owner=owner)
    if box is None:
        box = net.workstations.register(actor, {"name": "same display name"})
    connection = net.workstations.connect(actor, box["workstation_id"], box["secret"])
    ready = net.workstations.checkin(
        box["workstation_id"],
        connection["connection_id"],
        {"repositories": [{"key": repo}], "capacity": {"free": free, "total": 3}},
    )
    return {
        **box,
        "connection_id": connection["connection_id"],
        "association": ready["association"]["token"],
    }


def checkin(net, box, *, free=2, repo=REPO):
    return net.workstations.checkin(
        box["workstation_id"],
        box["connection_id"],
        {"repositories": [{"key": repo}], "capacity": {"free": free, "total": 3}},
    )


def dispatch(net, evidence, *boxes):
    return TicketDispatch(
        net,
        DispatchConfig(
            True,
            ORGANIZATION,
            {REPO: TEAM, OTHER_REPO: TEAM},
            tuple(box["workstation_id"] for box in boxes),
        ),
        evidence,
    )


def configure(monkeypatch, *boxes, **settings):
    """Set complete runtime configuration, then apply or remove individual settings."""
    values = {
        "LINEAR_ORGANIZATION": ORGANIZATION,
        "REPOSITORIES": json.dumps({REPO: TEAM}),
        "WORKSTATIONS": ",".join(box["workstation_id"] for box in boxes),
        "DISABLED": None,
        "ENABLED": None,
        **settings,
    }
    for name, value in values.items():
        if value is None:
            monkeypatch.delenv(f"KORY_SOURCE_TICKET_{name}", raising=False)
        else:
            monkeypatch.setenv(f"KORY_SOURCE_TICKET_{name}", value)


def queue(service, number=1, *, legacy=False):
    return service.intake(REPO, str(UUID(int=number)), legacy_started=legacy)


def authorize(service, box, *, user=OWNER, enabled=True, admin=False, repo=REPO):
    return service.authorize(
        box["workstation_id"],
        repo,
        user,
        is_admin=admin,
        enabled=enabled,
    )


def start(service, claim, box, session_id="session-1", **kwargs):
    service.net.register(
        Actor("agent", f"runner-{session_id}", owner=OWNER),
        {
            "session_id": session_id,
            "repo": REPO,
            "ticket": claim["ticket"],
            "workstation_association": box["association"],
            **kwargs,
        },
    )
    return service.receipt(
        claim["id"],
        box["workstation_id"],
        claim["claim_id"],
        outcome="started",
        session_id=session_id,
        reason="",
    )


@pytest.fixture(params=BACKENDS)
def network(request, tmp_path):
    manager = nullcontext("") if request.param == "sqlite" else fresh_database(request.param)
    with manager as url, closing(RegistryDB(url=url, path=str(tmp_path / "registry.db"))) as db:
        Registry(db)
        net = AgentNetwork(db, clock=Clock(), members=lambda: {OWNER, OTHER, "admin"})
        yield net, url


def test_fleet_routes_by_capacity_repository_and_owner_policy(network):
    net, _ = network
    a, b = connect(net, free=1), connect(net, owner=OTHER)
    service = dispatch(net, Evidence(), a, b)
    authorize(service, a)
    with pytest.raises(Forbidden):
        authorize(service, b, user="admin", admin=True)
    row = queue(service)
    assert services_offers(service, a, b) == [[], []]
    authorize(service, b, user=OTHER)
    checkin(net, b, repo=OTHER_REPO)
    assert services_offers(service, a, b) == [[], []]
    checkin(net, b)
    assert services_offers(service, a, b) == [[], [row["id"]]]
    claim = service.claim(row["id"], b["workstation_id"])
    assert claim["workstation_id"] == b["workstation_id"]
    assert claim["authorized_owner"] == OTHER
    assert services_offers(service, a, b) == [[], []]


def services_offers(service, *boxes):
    return [
        [offer["id"] for offer in service.poll(box["workstation_id"])["offers"]] for box in boxes
    ]


def test_pilot_offline_full_and_only_the_configured_registration(network):
    net, _ = network
    pilot, outsider = connect(net, free=1), connect(net)
    fleet = dispatch(net, Evidence(), pilot, outsider)
    authorize(fleet, pilot)
    authorize(fleet, outsider)
    service = dispatch(net, fleet.evidence, pilot)
    row = queue(service)
    assert services_offers(service, pilot, outsider) == [[], []]
    checkin(net, pilot)
    net.clock.now += 61
    assert services_offers(service, pilot, outsider) == [[], []]
    checkin(net, pilot)
    assert services_offers(service, pilot, outsider) == [[row["id"]], []]
    with pytest.raises(StartRefused, match="unavailable"):
        service.claim(row["id"], outsider["workstation_id"])


@pytest.mark.parametrize("same_ticket", [False, True])
def test_concurrent_claims_across_connections(network, tmp_path, same_ticket):
    net, url = network
    box = connect(net, free=3)
    box_id = box["workstation_id"]
    barrier = Barrier(2)

    class ConcurrentEvidence(Evidence):
        armed = False

        def existing_pr(self, repository, ticket):
            if self.armed:
                barrier.wait(timeout=5)
            return ""

    evidence = ConcurrentEvidence()
    service = dispatch(net, evidence, box)
    authorize(service, box)
    first = queue(service)
    second = first if same_ticket else queue(service, 2)
    with closing(RegistryDB(url=url, path=str(tmp_path / "registry.db"))) as other:
        second_network = AgentNetwork(other, clock=net.clock, members=net.members)
        replica = dispatch(second_network, evidence, box)
        evidence.armed = True

        def claim(dispatcher, row):
            try:
                return dispatcher.claim(row["id"], box_id)
            except StartRefused:
                return {"launch_allowed": False}

        with ThreadPoolExecutor(2) as pool:
            results = [
                pool.submit(claim, service, first),
                pool.submit(claim, replica, second),
            ]
            left, right = [result.result(timeout=10) for result in results]
    assert sum([left["launch_allowed"], right["launch_allowed"]]) == 1
    if same_ticket:
        assert left["claim_id"] == right["claim_id"]
    assert len(service.poll(box_id)["unconfirmed"]) == 1


def test_intake_dedup_and_existing_work(network):
    net, _ = network
    box = connect(net)
    evidence = Evidence()
    service = dispatch(net, evidence, box)
    authorize(service, box)
    first = queue(service)
    evidence.eligible = False
    assert queue(service) == first
    with pytest.raises(Forbidden):
        queue(service, 2)
    assert service.claim(first["id"], box["workstation_id"])["status"] == "held"

    evidence.eligible = True
    assert queue(service, 2, legacy=True)["status"] == "held"
    net.register(
        Actor("agent", "external-runner", owner=OWNER),
        {
            "session_id": "already-running",
            "repo": REPO,
            "ticket": "EX-3",
        },
    )
    assert queue(service, 3)["session_id"] == "already-running"
    evidence.existing = PR
    assert queue(service, 4)["pr"] == PR
    evidence.existing = ""
    evidence.unavailable = True
    with pytest.raises(EvidenceUnavailable):
        queue(service, 5)
    evidence.unavailable = False
    assert queue(service, 5)["status"] == "queued"


@pytest.mark.parametrize(
    "identity", ["issue_id", "saved_identifier", "saved_url", "current_identifier", "current_url"]
)
def test_launch_denied_for_existing_session_after_ticket_rename(network, monkeypatch, identity):
    net, _ = network
    box = connect(net)
    evidence = Evidence()
    service = dispatch(net, evidence, box)
    authorize(service, box)
    box_id = box["workstation_id"]
    claim = service.claim(queue(service)["id"], box_id)
    assert claim["launch_allowed"]

    current = evidence.issue(claim["issue_id"], ORGANIZATION, TEAM)
    current.update(identifier="EX-99", url="https://linear.app/example/issue/EX-99")
    monkeypatch.setattr(evidence, "issue", lambda *args: current)
    args = (claim["id"], box_id, claim["claim_id"])
    assert service.launch_policy(*args, privileged=False)["allowed"]

    identities = {
        "issue_id": claim["issue_id"],
        "saved_identifier": claim["ticket"],
        "saved_url": claim["ticket_url"],
        "current_identifier": current["identifier"],
        "current_url": current["url"],
    }
    net.register(
        Actor("agent", "external-runner", owner=OWNER),
        {"session_id": "existing-session", "repo": REPO, "ticket": identities[identity]},
    )
    assert service.launch_policy(*args, privileged=False) == {"allowed": False}


def test_unknown_start_reconnect_fenced_release_and_delayed_registration(network):
    net, _ = network
    pilot, second = connect(net), connect(net)
    service = dispatch(net, Evidence(), pilot, second)
    authorize(service, pilot)
    authorize(service, second)
    original_id = pilot["workstation_id"]
    row = queue(service)
    claim = service.claim(row["id"], original_id)
    old_claim_id = claim["claim_id"]
    assert service.launch_policy(row["id"], original_id, old_claim_id, privileged=False)["allowed"]
    assert not service.claim(row["id"], original_id)["launch_allowed"]
    service.receipt(
        row["id"],
        original_id,
        old_claim_id,
        outcome="unknown",
        session_id="",
        reason="",
    )
    net.workstations.disconnect(original_id, pilot["connection_id"])
    net.clock.now += 600
    checkin(net, second)
    assert services_offers(service, second) == [[]]
    assert service.poll(original_id)["unconfirmed"][0]["claim_id"] == old_claim_id
    pilot = connect(net, free=1, box=pilot)
    assert not service.launch_policy(row["id"], original_id, old_claim_id, privileged=False)[
        "allowed"
    ]
    service.receipt(
        row["id"],
        original_id,
        old_claim_id,
        outcome="not_started",
        session_id="",
        reason="launch_failed",
    )
    recovered = service.claim(row["id"], second["workstation_id"])
    assert recovered["claim_id"] != old_claim_id
    with pytest.raises(NotFound):
        service.receipt(
            row["id"],
            original_id,
            old_claim_id,
            outcome="started",
            session_id="late",
            reason="",
        )
    with pytest.raises(StartRefused, match="registered"):
        service.receipt(
            row["id"],
            second["workstation_id"],
            recovered["claim_id"],
            outcome="started",
            session_id="session-1",
            reason="",
        )
    started = start(service, recovered, second)
    assert started["status"] == "started"
    assert (
        service.receipt(
            row["id"],
            second["workstation_id"],
            recovered["claim_id"],
            outcome="started",
            session_id="session-1",
            reason="",
        )
        == started
    )
    with pytest.raises(StartRefused, match="settled"):
        service.receipt(
            row["id"],
            second["workstation_id"],
            recovered["claim_id"],
            outcome="not_started",
            session_id="",
            reason="launch_failed",
        )


def fail_start(service, claim, box, reason="launch_failed"):
    return service.receipt(
        claim["id"],
        box["workstation_id"],
        claim["claim_id"],
        outcome="not_started",
        session_id="",
        reason=reason,
    )


def test_a_ticket_that_never_launches_does_not_hold_up_a_newer_one(network):
    net, _ = network
    box = connect(net)
    service = dispatch(net, Evidence(), box)
    authorize(service, box)
    queue(service)
    net.clock.now += 1
    newer = queue(service, 2)
    offered = []
    for _ in range(5):
        checkin(net, box)
        ((offer,),) = services_offers(service, box)
        offered.append(offer)
        if offer == newer["id"]:
            break
        fail_start(service, service.claim(offer, box["workstation_id"]), box)
        net.clock.now += 20
    assert newer["id"] in offered


def wait_after(service, row, box, reason):
    """Claim and give back the ticket. Returns the seconds until this box may have it again."""
    net, box_id = service.net, box["workstation_id"]
    checkin(net, box)
    claim = service.claim(row["id"], box_id)
    result = fail_start(service, claim, box, reason)
    assert (result["status"], result["stall_reason"]) == ("released", reason)
    # A repeated receipt is the same release, so it adds nothing.
    assert fail_start(service, claim, box, reason) == result
    released_at = net.clock.now
    ((retry_at,),) = net.db.execute(
        "SELECT retry_at FROM registry_ticket_assignments WHERE id = ?", (row["id"],)
    )
    net.clock.now = retry_at - 1
    checkin(net, box)
    assert services_offers(service, box) == [[]]
    with pytest.raises(StartRefused, match="unavailable"):
        service.claim(row["id"], box_id)
    net.clock.now = retry_at
    checkin(net, box)
    assert services_offers(service, box) == [[row["id"]]]
    return retry_at - released_at


@pytest.fixture(params=["list", "dedicated"])
def lone_box(request, network, monkeypatch):
    net, _ = network
    box = connect(net)
    if request.param == "dedicated":
        monkeypatch.setenv("KORY_SOURCE_DEDICATED_WORKSTATIONS", box["workstation_id"])
    service = dispatch(net, Evidence(), box)
    if request.param == "list":  # A dedicated box has no switch.
        authorize(service, box)
    return service, box


def test_failed_launches_in_a_row_wait_longer_up_to_a_limit(lone_box, caplog):
    service, box = lone_box
    row = queue(service)
    waits = [wait_after(service, row, box, "launch_failed") for _ in range(7)]
    assert waits == [60, 120, 240, 480, 960, 1800, 1800]
    said = [r.getMessage() for r in caplog.records if "failed to launch" in r.getMessage()]
    assert len(said) == 5
    assert "3 times" in said[0]


@pytest.mark.parametrize("reason", ["capacity_lost", "policy_denied"])
def test_lost_capacity_and_a_denied_policy_always_wait_one_minute(lone_box, caplog, reason):
    service, box = lone_box
    row = queue(service)
    assert [wait_after(service, row, box, reason) for _ in range(6)] == [60] * 6
    assert "failed to launch" not in caplog.text
    # Between two failed launches it neither adds to their count nor clears it.
    reasons = ["launch_failed", "launch_failed", reason, reason, "launch_failed"]
    waits = [wait_after(service, row, box, each) for each in reasons]
    assert waits == [60, 120, 60, 60, 240]


def test_another_workstation_may_take_a_released_ticket_at_once(network):
    net, _ = network
    first, second = connect(net), connect(net)
    service = dispatch(net, Evidence(), first, second)
    authorize(service, first)
    authorize(service, second)
    row = queue(service)
    for _ in range(3):
        fail_start(service, service.claim(row["id"], first["workstation_id"]), first)
        net.clock.now += 1800
        checkin(net, first)
        checkin(net, second)
    fail_start(service, service.claim(row["id"], first["workstation_id"]), first)
    assert services_offers(service, first, second) == [[], [row["id"]]]
    # Its claim starts a new count, for itself and for the first one.
    fail_start(service, service.claim(row["id"], second["workstation_id"]), second)
    assert release(net, row) == (second["workstation_id"], 1, net.clock.now + 60)


def release(net, row):
    ((*saved,),) = net.db.execute(
        "SELECT released_by, release_count, retry_at FROM registry_ticket_assignments WHERE id = ?",
        (row["id"],),
    )
    return tuple(saved)


def test_a_started_session_clears_the_failed_launches(network):
    net, _ = network
    box = connect(net)
    service = dispatch(net, Evidence(), box)
    authorize(service, box)
    row = queue(service)
    wait_after(service, row, box, "launch_failed")
    claim = service.claim(row["id"], box["workstation_id"])
    assert release(net, row)[:2] == (box["workstation_id"], 1)
    assert start(service, claim, box)["status"] == "started"
    assert release(net, row) == ("", 0, 0)


def report(service, claim, box, seq, state, *, progress=1, number=0, merge_sha=""):
    return service.progress(
        claim["id"],
        box["workstation_id"],
        claim["claim_id"],
        sequence=seq,
        progress=progress,
        state=state,
        number=number,
        merge_sha=merge_sha,
    )


@pytest.mark.parametrize("newer", ["absent", "live_without_pr", "closed_with_pr"])
def test_fenced_no_start_holds_existing_work_and_releases_capacity(network, newer):
    net, _ = network
    box = connect(net)
    service = dispatch(net, Evidence(), box)
    authorize(service, box)
    box_id = box["workstation_id"]
    claim = service.claim(queue(service)["id"], box_id)
    waiting = queue(service, 2)
    net.register(
        Actor("agent", "external-runner", owner=OWNER),
        {
            "session_id": "existing-session",
            "repo": REPO,
            "ticket": claim["ticket"],
            "pr": PR,
        },
    )
    expected_session, expected_pr = "existing-session", PR
    if newer != "absent":
        net.clock.now += 1
        actor = Actor("agent", "other-runner", owner=OWNER)
        newer_pr = f"https://github.com/{REPO}/pull/99" if newer == "closed_with_pr" else ""
        newer_session = net.register(
            actor,
            {
                "session_id": "newer-session",
                "repo": REPO,
                "ticket": claim["ticket"],
                "pr": newer_pr,
            },
        )
        if newer == "closed_with_pr":
            net.close(
                actor, {"session_id": newer_session["session_id"], "lease": newer_session["lease"]}
            )
        else:
            expected_session, expected_pr = "newer-session", ""
    args = (claim["id"], box_id, claim["claim_id"])
    receipt = {"outcome": "not_started", "session_id": "", "reason": "policy_denied"}
    result = service.receipt(*args, **receipt)
    assert (result["status"], result["session_id"], result["pr"]) == (
        "held",
        expected_session,
        expected_pr,
    )
    assert service.detail(expected_session)["pr"] == expected_pr
    assert service.receipt(*args, **receipt) == result
    with pytest.raises(StartRefused, match="already settled"):
        service.receipt(*args, outcome="started", session_id=expected_session, reason="")
    assert service.poll(box_id) == {
        "offers": [{"id": waiting["id"], "repository": REPO}],
        "unconfirmed": [],
    }


def test_second_assignment_cannot_reuse_a_held_session(network):
    net, _ = network
    box = connect(net)
    service = dispatch(net, Evidence(), box)
    authorize(service, box)
    box_id = box["workstation_id"]
    first = service.claim(queue(service)["id"], box_id)
    second = queue(service, 2)
    actor = Actor("agent", "runner", owner=OWNER)

    def register(ticket):
        net.register(
            actor,
            {
                "session_id": "shared-session",
                "repo": REPO,
                "ticket": ticket,
                "pr": PR,
                "workstation_association": box["association"],
            },
        )

    register(first["ticket"])
    service.receipt(
        first["id"],
        box_id,
        first["claim_id"],
        outcome="not_started",
        session_id="",
        reason="policy_denied",
    )
    second = service.claim(second["id"], box_id)
    register(second["ticket"])
    with pytest.raises(StartRefused, match="belongs to another claim"):
        service.receipt(
            second["id"],
            box_id,
            second["claim_id"],
            outcome="started",
            session_id="shared-session",
            reason="",
        )
    held = service.receipt(
        second["id"],
        box_id,
        second["claim_id"],
        outcome="not_started",
        session_id="",
        reason="policy_denied",
    )
    assert (held["status"], held["session_id"], held["pr"]) == ("held", "", "")
    assert service.poll(box_id)["unconfirmed"] == []
    assert service.detail("shared-session") == {
        "status": "held",
        "pr": PR,
        "stall_reason": "Existing ticket work",
    }


def test_ship_requires_the_pull_request_to_belong_to_the_ticket(network):
    net, _ = network
    box = connect(net)
    evidence = Evidence()
    service = dispatch(net, evidence, box)
    authorize(service, box)
    claim = service.claim(queue(service)["id"], box["workstation_id"])
    start(service, claim, box)
    evidence.pull_state = {"state": "closed", "merged": True, "merge_commit_sha": SHA}
    evidence.references_ticket = False
    with pytest.raises(StartRefused, match="verified link"):
        report(service, claim, box, 1, "shipped", number=12, merge_sha=SHA)
    assert service.detail("session-1") == {"status": "started", "pr": "", "stall_reason": ""}
    evidence.attachments = (PR,)
    report(service, claim, box, 1, "shipped", number=12, merge_sha=SHA)
    evidence.attachments = ()
    service.reconcile()
    assert service.detail("session-1")["status"] == "started"
    evidence.attachments = (PR,)
    service.reconcile()
    assert service.detail("session-1")["status"] == "shipped"


def messages(net):
    return net.db.execute(
        "SELECT body, sender_owner FROM registry_agent_messages ORDER BY created_at"
    )


def test_missing_pr_wake_requires_registered_session_and_no_existing_pr(network):
    net, _ = network
    box, second = connect(net), connect(net)
    evidence = Evidence()
    service = dispatch(net, evidence, box, second)
    authorize(service, box)
    claim = service.claim(queue(service)["id"], box["workstation_id"])
    with pytest.raises(Forbidden, match="does not match"):
        start(service, claim, box, workstation_association=second["association"])
    start(service, claim, box)
    report(service, claim, box, 1, "pr_missing")
    net.clock.now += STALL_SECONDS
    start(service, claim, box)
    checkin(net, box)
    report(service, claim, box, 2, "pr_missing")
    evidence.existing = PR
    service.reconcile()
    assert messages(net) == []
    evidence.existing = ""
    service.reconcile()
    assert messages(net) == [
        ("Ticket EX-1. Open the pull request for the completed ticket work.", OWNER)
    ]


def test_recovery_dedup_freshness_revocation_and_canonical_ship(network):
    net, _ = network
    box = connect(net)
    evidence = Evidence()
    service = dispatch(net, evidence, box)
    authorize(service, box)
    claim = service.claim(queue(service)["id"], box["workstation_id"])
    start(service, claim, box)
    assert report(service, claim, box, 1, "working", number=12)["status"] == "started"

    net.clock.now += STALL_SECONDS + REPORT_FRESH_SECONDS
    checkin(net, box)
    start(service, claim, box)
    service.reconcile()
    assert messages(net) == []
    for sequence, state in enumerate(
        ("waiting_ci", "waiting_review", "stopped", "policy_hold", "grant_revoked"),
        2,
    ):
        report(service, claim, box, sequence, state, number=12)
        service.reconcile()
        assert messages(net) == []
    report(service, claim, box, 7, "checks_failed")
    service.reconcile()
    service.reconcile()
    assert messages(net) == [("Ticket EX-1. Investigate the failing pull request checks.", OWNER)]

    net.clock.now += WAKE_GRACE_SECONDS
    checkin(net, box)
    start(service, claim, box)
    report(service, claim, box, 8, "checks_failed")
    service.reconcile()
    assert service.detail("session-1")["status"] == "stalled"
    assert len(messages(net)) == 1

    report(service, claim, box, 9, "review_feedback", progress=2)
    net.clock.now += STALL_SECONDS
    checkin(net, box)
    start(service, claim, box)
    report(service, claim, box, 10, "review_feedback", progress=2)
    service.reconcile()
    assert len(messages(net)) == 2
    assert service.detail("session-1")["status"] == "started"

    authorize(service, box, user="admin", admin=True, enabled=False)
    authorize(service, box)  # A new authorization cannot revive this claim.
    assert not service.launch_policy(
        claim["id"], box["workstation_id"], claim["claim_id"], privileged=True
    )["allowed"]
    report(service, claim, box, 11, "checks_failed", progress=3)
    net.clock.now += STALL_SECONDS
    checkin(net, box)
    report(service, claim, box, 12, "checks_failed", progress=3)
    service.reconcile()
    assert len(messages(net)) == 2

    report(service, claim, box, 13, "shipped", progress=4, number=12, merge_sha=SHA)
    evidence.pull_state = {"state": "closed", "merged": True, "merge_commit_sha": "b" * 40}
    service.reconcile()
    assert service.detail("session-1")["status"] == "started"
    evidence.pull_state["merge_commit_sha"] = SHA
    service.reconcile()
    assert service.detail("session-1") == {"status": "shipped", "pr": PR, "stall_reason": ""}


@pytest.mark.parametrize(
    ("disabled", "legacy", "runs"),
    [
        (None, None, True),
        ("0", None, True),
        (None, "1", True),
        ("0", "1", True),
        ("1", None, False),
        ("1", "1", False),
        ("1", "0", False),
        (None, "0", False),
        ("0", "0", False),
        # Unexpected values stop dispatch, whichever setting carries them.
        ("", None, False),
        ("false", None, False),
        ("true", None, False),
        (" 0", None, False),
        (None, "", False),
        (None, "true", False),
        ("0", "yes", False),
    ],
)
def test_dispatch_runs_unless_a_setting_stops_it(monkeypatch, disabled, legacy, runs):
    configure(monkeypatch, DISABLED=disabled, ENABLED=legacy)
    assert DispatchConfig.from_env().enabled is runs


@pytest.mark.parametrize("missing", ["LINEAR_ORGANIZATION", "REPOSITORIES", "WORKSTATIONS"])
def test_default_on_still_needs_complete_configuration(network, monkeypatch, missing):
    net, _ = network
    box = connect(net)
    configure(monkeypatch, box)
    assert TicketDispatch(net, DispatchConfig.from_env(), Evidence()).enabled()
    configure(monkeypatch, box, **{missing: None})
    service = TicketDispatch(net, DispatchConfig.from_env(), Evidence())
    assert not service.enabled()
    assert queue(service) == {"status": "disabled"}


def test_default_on_still_needs_owner_authorization(network, monkeypatch):
    net, _ = network
    box = connect(net)
    configure(monkeypatch, box)
    service = TicketDispatch(net, DispatchConfig.from_env(), Evidence())
    row = queue(service)
    assert services_offers(service, box) == [[]]
    with pytest.raises(StartRefused):
        service.claim(row["id"], box["workstation_id"])
    authorize(service, box)
    assert service.claim(row["id"], box["workstation_id"])["launch_allowed"]


def test_dispatch_resumes_only_after_every_stop_clears(network, monkeypatch, tmp_path):
    net, url = network
    box = connect(net)
    stops = {"DISABLED": "1", "ENABLED": "0"}
    configure(monkeypatch, box, **stops)
    assert TicketDispatch(net, DispatchConfig.from_env(), Evidence()).switch(True) == {
        "paused": True,
        "enabled": False,
    }

    # A new process on the same database keeps the pause, even with both settings clear.
    with closing(RegistryDB(url=url, path=str(tmp_path / "registry.db"))) as db:
        reopened = AgentNetwork(db, clock=net.clock, members=net.members)

        def service():
            return TicketDispatch(reopened, DispatchConfig.from_env(), Evidence())

        for legacy in (None, "1"):
            configure(monkeypatch, box, ENABLED=legacy)
            assert queue(service()) == {"status": "disabled"}
        # Clearing the pause leaves either setting able to stop dispatch.
        for name, value in stops.items():
            configure(monkeypatch, box, **{name: value})
            assert service().switch(False) == {"paused": False, "enabled": False}
            assert queue(service()) == {"status": "disabled"}
        configure(monkeypatch, box)
        assert queue(service())["status"] == "queued"


def test_http_kill_switch_stops_new_work_and_keeps_reconciliation(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    source = build_source(tmp_path, monkeypatch, "ticket-kill-switch", SECRET_A)
    set_registry(source.reg)
    try:
        source.add_member(OWNER)
        box = connect(source.net, free=3)
        evidence = Evidence()
        configure(monkeypatch, box, SEATS="2")

        def dispatcher():
            return TicketDispatch(source.net, DispatchConfig.from_env(), evidence)

        monkeypatch.setattr(ticket_api, "dispatcher", dispatcher)
        monkeypatch.setenv("KORY_SOURCE_TICKET_INTAKE_TOKEN", "intake-fixture")
        monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "review-fixture")
        authorize(dispatcher(), box)

        def intake(number):
            response = source.client.post(
                ticket_api.INTAKE_PATH,
                headers={"Authorization": "Bearer intake-fixture"},
                json={
                    "repository": REPO,
                    "issue_id": str(UUID(int=number)),
                    "legacy_started": False,
                },
            )
            assert response.status_code == 200, response.text
            return response.json()

        def work(path="", body=None):
            headers = {
                "Authorization": "Bearer review-fixture",
                "X-Kory-Source-Workstation-Association": box["association"],
            }
            if not path:
                return source.client.get(ticket_api.WORKER_PATH, headers=headers)
            return source.client.post(
                f"{ticket_api.WORKER_PATH}/{path}", headers=headers, json=body
            )

        first, second = intake(1), intake(2)
        claim = work(f"{first['id']}/claim").json()
        assert claim["launch_allowed"]
        fence = {"claim_id": claim["claim_id"]}
        policy = f"{claim['id']}/launch-policy"
        assert work(policy, fence).json() == {"allowed": True}
        assert work().json()["offers"] == [{"id": second["id"], "repository": REPO}]

        monkeypatch.setenv("KORY_SOURCE_TICKET_DISABLED", "1")
        assert intake(3) == {"status": "disabled"}
        polled = work().json()
        assert polled["offers"] == []
        assert [row["id"] for row in polled["unconfirmed"]] == [claim["id"]]
        assert work(f"{second['id']}/claim").status_code == 409
        assert work(policy, fence).json() == {"allowed": False}

        # Work that had already begun can still be reported and closed.
        assert start(dispatcher(), claim, box)["status"] == "started"
        assert work(policy, {**fence, "operation": "privileged_step"}).json() == {"allowed": False}
        report = {**fence, "sequence": 1, "progress": 1, "state": "working", "pr_number": 12}
        assert work(f"{claim['id']}/progress", report).json()["pr"] == PR
        report.update(sequence=2, progress=2, state="shipped", merge_sha=SHA)
        assert work(f"{claim['id']}/progress", report).status_code == 200
        evidence.pull_state = {"state": "closed", "merged": True, "merge_commit_sha": SHA}
        dispatcher().reconcile()
        assert dispatcher().detail("session-1")["status"] == "shipped"

        monkeypatch.delenv("KORY_SOURCE_TICKET_DISABLED")
        assert work(f"{second['id']}/claim").json()["launch_allowed"]
    finally:
        set_registry(None)


def test_http_authentication_pause_and_workstation_association(tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET_A)
    source = build_source(tmp_path, monkeypatch, "ticket-source", SECRET_A)
    set_registry(source.reg)
    try:
        owner = source.add_member(OWNER)
        box = connect(source.net)
        fixture = dispatch(source.net, Evidence(), box)
        authorize(fixture, box)
        monkeypatch.setattr(ticket_api, "dispatcher", lambda: fixture)
        monkeypatch.setenv("KORY_SOURCE_TICKET_INTAKE_TOKEN", "intake-fixture")
        monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "review-fixture")
        payload = {"repository": REPO, "issue_id": str(UUID(int=1)), "legacy_started": False}
        intake = {"Authorization": "Bearer intake-fixture"}
        review = {"Authorization": "Bearer review-fixture"}
        bare = source.client
        assert bare.post(ticket_api.INTAKE_PATH, json=payload).status_code == 401
        assert bare.post(ticket_api.INTAKE_PATH, json=payload, headers=review).status_code == 401
        assert bare.get(ticket_api.WORKER_PATH, headers=review).status_code == 403
        assert bare.get(ticket_api.WORKER_PATH, headers=intake).status_code == 401
        review["X-Kory-Source-Workstation-Association"] = box["association"]
        assert bare.get("/api/registry/agents", headers=review).status_code == 401
        assert owner.post(ticket_api.ADMIN_PATH, json={"paused": True}).status_code == 403
        admin = source.login("admin", ADMIN_PASSWORD)
        assert admin.post(ticket_api.ADMIN_PATH, json={"paused": True}).json()["paused"]
        assert bare.post(ticket_api.INTAKE_PATH, json=payload, headers=intake).json() == {
            "status": "disabled",
        }
        assert admin.post(ticket_api.ADMIN_PATH, json={"paused": False}).json()["enabled"]
        result = bare.post(ticket_api.INTAKE_PATH, json=payload, headers=intake)
        assert result.status_code == 200, result.text
        row_id = result.json()["id"]
        assert bare.get(ticket_api.WORKER_PATH, headers=review).json()["offers"] == [
            {"id": row_id, "repository": REPO},
        ]
        claim = bare.post(f"{ticket_api.WORKER_PATH}/{row_id}/claim", headers=review)
        assert claim.status_code == 200, claim.text
        assert claim.json()["launch_allowed"]
        assert bare.post(
            f"{ticket_api.WORKER_PATH}/{row_id}/launch-policy",
            headers=review,
            json={"claim_id": claim.json()["claim_id"]},
        ).json() == {"allowed": True}
        fixture.config = replace(fixture.config, enabled=False)
        assert not bare.get(ticket_api.WORKER_PATH, headers=review).json()["offers"]
    finally:
        set_registry(None)


def test_invalid_dispatch_config_preserves_agents_reads(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch, "agents-invalid-config", SECRET_A)
    set_registry(source.reg)
    try:
        owner = source.add_member(OWNER)
        connect(source.net)
        source.net.register(Actor("agent", "runner", owner=OWNER), {"session_id": "demo-session"})
        monkeypatch.setenv("KORY_SOURCE_TICKET_REPOSITORIES", "invalid JSON")
        monkeypatch.setenv("KORY_SOURCE_TICKET_INTAKE_TOKEN", "intake-fixture")
        listing = owner.get("/api/registry/agents")
        assert listing.status_code == 200
        assert "ticket_execution" not in listing.json()["workstations"][0]
        detail = owner.get("/api/registry/agents/demo-session")
        assert detail.status_code == 200
        assert detail.json()["ticket_assignment"] is None
        denied = source.client.post(
            ticket_api.INTAKE_PATH,
            headers={"Authorization": "Bearer intake-fixture"},
            json={"repository": REPO, "issue_id": str(UUID(int=1)), "legacy_started": False},
        )
        assert denied.status_code == 400
    finally:
        set_registry(None)


# ── the worker pool ─────────────────────────────────────────────────────


def reading(net, box, used, *, free=3, week=None):
    """One check-in with fresh overall numbers."""
    return net.workstations.checkin(
        box["workstation_id"],
        box["connection_id"],
        {
            "repositories": [{"key": REPO}],
            "capacity": {"free": free, "total": 3},
            "headroom": {
                "version": 1,
                "read_at": net.clock(),
                "overall": {
                    "session": {"percent": used},
                    "week": {"percent": used if week is None else week},
                },
                "accounts": [],
            },
        },
    )


@pytest.fixture
def pooled(network, monkeypatch):
    """A dedicated box and two personal ones, none of them in the ticket list."""
    net, _ = network
    dedicated, a, b = connect(net, free=3), connect(net, free=3), connect(net, owner=OTHER, free=3)
    monkeypatch.setenv("KORY_SOURCE_DEDICATED_WORKSTATIONS", dedicated["workstation_id"])
    service = dispatch(net, Evidence())
    authorize(service, a)
    authorize(service, b, user=OTHER)
    return net, service, dedicated, a, b


def test_a_ticket_goes_to_the_box_with_the_most_overall_room(pooled):
    net, service, dedicated, a, b = pooled
    row = queue(service)
    offers = lambda: services_offers(service, dedicated, a, b)  # noqa: E731
    # Nobody has reported, so it stays on the dedicated pool.
    assert offers() == [[row["id"]], [], []]
    reading(net, a, 49)
    assert offers() == [[], [row["id"]], []]
    reading(net, b, 20)
    assert offers() == [[], [], [row["id"]]]
    # The week counts as much as the session, and the line itself is no room.
    reading(net, b, 0, week=50)
    assert offers() == [[], [row["id"]], []]
    reading(net, dedicated, 99)
    assert offers() == [[row["id"]], [], []]
    reading(net, dedicated, 100)
    reading(net, a, 50)
    assert offers() == [[], [], []]


def test_a_personal_box_needs_its_owners_switch_and_takes_one_ticket(pooled):
    net, service, dedicated, a, b = pooled
    reading(net, dedicated, 100)
    reading(net, a, 0)
    reading(net, b, 0)
    authorize(service, b, user=OTHER, enabled=False)
    first = queue(service)
    net.clock.now += 1
    second = queue(service, 2)
    assert services_offers(service, a, b) == [[first["id"]], []]
    service.claim(first["id"], a["workstation_id"])
    assert services_offers(service, a, b) == [[], []]
    # Review work is still held one slot there.
    authorize(service, b, user=OTHER)
    reading(net, b, 0, free=1)
    assert services_offers(service, a, b) == [[], []]
    reading(net, b, 0, free=2)
    assert services_offers(service, a, b) == [[], [second["id"]]]


def test_the_dedicated_pool_takes_a_ticket_for_each_free_checkout(pooled):
    net, service, dedicated, a, _ = pooled
    reading(net, dedicated, 0, free=2)
    claims = []
    for number in (1, 2):
        row = queue(service, number)
        claims.append(service.claim(row["id"], dedicated["workstation_id"]))
    third = queue(service, 3)
    assert services_offers(service, dedicated) == [[]]
    # Both sessions run and one checkout is free: the check-in already counts them.
    for number, claim in enumerate(claims):
        start(service, claim, dedicated, f"session-{number}")
    assert services_offers(service, dedicated) == [[]]
    net.clock.now += 1
    reading(net, dedicated, 0, free=0)
    assert services_offers(service, dedicated) == [[]]
    reading(net, dedicated, 0, free=1)
    assert services_offers(service, dedicated) == [[third["id"]]]


def test_a_running_ticket_crosses_the_reserve_and_a_new_one_goes_elsewhere(pooled):
    net, service, dedicated, a, b = pooled
    reading(net, dedicated, 100)
    reading(net, a, 0)
    claim = service.claim(queue(service)["id"], a["workstation_id"])
    start(service, claim, a)
    reading(net, a, 90)
    allowed = service.launch_policy(
        claim["id"], a["workstation_id"], claim["claim_id"], privileged=True
    )
    assert allowed == {"allowed": True}
    row = queue(service, 2)
    assert services_offers(service, a, b) == [[], []]
    reading(net, b, 40)
    assert services_offers(service, a, b) == [[], [row["id"]]]


def test_a_started_ticket_lowers_its_boxs_room(pooled):
    net, service, dedicated, a, _ = pooled
    reading(net, dedicated, 60)
    reading(net, a, 12)
    service.claim(queue(service)["id"], dedicated["workstation_id"])
    row = queue(service, 2)
    # 40 points became 35 against 38, until the next reading.
    assert services_offers(service, dedicated, a) == [[], [row["id"]]]
    net.clock.now += 1
    reading(net, dedicated, 60)
    assert services_offers(service, dedicated, a) == [[row["id"]], []]


def test_without_a_dedicated_pool_dispatch_ignores_the_accounts(network):
    net, _ = network
    listed, other = connect(net), connect(net)
    service = dispatch(net, Evidence(), listed)
    authorize(service, listed)
    with pytest.raises(Forbidden):
        authorize(service, other)
    reading(net, listed, 100, free=2)
    row = queue(service)
    assert services_offers(service, listed, other) == [[row["id"]], []]


def test_the_ticket_switch_is_on_every_owned_box_once_a_pool_is_named(pooled):
    net, service, dedicated, a, b = pooled
    ids = {box["workstation_id"] for box in (dedicated, a, b)}
    assert service.authorization_workstations() == ids
    row = net.workstations._get(b["workstation_id"])
    assert service.authorization(row, OTHER, False)["can_enable"] is True
    assert service.authorization(row, OWNER, False) is None
    assert service.authorization(row, "admin", True)["can_enable"] is False


def test_a_dedicated_box_always_takes_tickets_without_a_switch(pooled, monkeypatch):
    net, service, dedicated, a, b = pooled
    wid = dedicated["workstation_id"]
    box = net.workstations._get(wid)
    assert service.authorization(box, OWNER, False) == {
        "always_on": True,
        "can_enable": False,
        "can_revoke": False,
        "repositories": [REPO],
        "eligible_repositories": [REPO],
    }
    for enabled in (True, False):
        with pytest.raises(RegistryError, match="no ticket execution switch"):
            authorize(service, dedicated, enabled=enabled)
    # The authorization a claim saved still matches when the session launches.
    claim = service.claim(queue(service)["id"], wid)
    ids = (claim["id"], wid, claim["claim_id"])
    assert claim["launch_allowed"] and claim["authorization_id"]
    assert service.launch_policy(*ids, privileged=False)["allowed"]
    start(service, claim, dedicated)
    # A repository that the box offers, but dispatch is not configured for.
    checkin(net, dedicated, repo="example/unconfigured")
    assert service.authorization(net.workstations._get(wid), OWNER, False)["repositories"] == []
    # The administrator's pause stops it like any other box.
    checkin(net, dedicated, free=3)
    waiting = queue(service, 2)
    assert services_offers(service, dedicated) == [[waiting["id"]]]
    service.switch(True)
    assert services_offers(service, dedicated) == [[]]
    service.switch(False)
    # Outside the pool it is a personal box again, and off.
    monkeypatch.setenv("KORY_SOURCE_DEDICATED_WORKSTATIONS", a["workstation_id"])
    assert services_offers(service, dedicated) == [[]]


def test_a_dedicated_box_shows_no_ticket_setting_without_repositories(pooled):
    net, service, dedicated, a, b = pooled
    reviews_only = TicketDispatch(net, replace(service.config, repositories={}), Evidence())
    box = net.workstations._get(dedicated["workstation_id"])
    assert reviews_only.authorization(box, OWNER, False) is None


def test_a_dedicated_box_of_a_removed_member_takes_no_tickets(pooled):
    net, service, dedicated, a, b = pooled
    queue(service)
    net.members = lambda: {"admin"}
    assert services_offers(service, dedicated) == [[]]
    shown = service.authorization(net.workstations._get(dedicated["workstation_id"]), "admin", True)
    assert not shown["always_on"] and shown["repositories"] == []


# ── a shared machine's own account ──────────────────────────────────────

MACHINE_ACCOUNT = "shared-machine"  # not a dashboard account


def recover(net, box, owner):
    """Complete recovery with a proof the gateway would sign for this owner's machine."""
    machine = Actor("agent", f"machine-{owner}", owner=owner, verified_workstation=True)
    challenge = ""
    for _ in ("challenge", "complete"):
        now = int(time.time())
        proof = workstation_recovery.RecoveryProof(
            owner=owner,
            machine_sha256=workstation_recovery._sha(machine.sub),
            machine_principal=session_principal(machine),
            principal_sha256="p",
            jti_sha256=uuid4().hex,
            issued_at=now,
            expires_at=now + 60,
        )
        done = workstation_recovery._recover(
            net.workstations, box["workstation_id"], proof, challenge
        )
        challenge = done.get("challenge", "")
    return {**box, "secret": done["secret"]}


def grant_row(net, box, owner):
    """The stored authorization. Only a signed-in owner can create one through the API."""
    net.db.execute(
        "INSERT INTO registry_ticket_authorizations (workstation_id, repository, owner, id) "
        "VALUES (?, ?, ?, ?)",
        (box["workstation_id"], REPO, owner, f"grant-{owner}"),
    )


def worker(box, owner):
    binding = TicketDispatchBinding(box["workstation_id"], box["connection_id"])
    return Actor("agent", f"worker-{owner}", owner=owner, ticket_dispatch=binding)


@pytest.mark.parametrize("dedicated", [False, True])
def test_only_a_recovered_machine_account_takes_tickets_without_a_dashboard_account(
    network, monkeypatch, dedicated
):
    net, _ = network
    machine, person = connect(net, owner=MACHINE_ACCOUNT), connect(net, owner="no-account")
    if dedicated:
        monkeypatch.setenv(
            "KORY_SOURCE_DEDICATED_WORKSTATIONS",
            f"{machine['workstation_id']},{person['workstation_id']}",
        )
    service = dispatch(net, Evidence(), person, machine)
    if not dedicated:
        grant_row(net, machine, MACHINE_ACCOUNT)
        grant_row(net, person, "no-account")
    row = queue(service)
    # Before recovery neither owner is accepted.
    assert services_offers(service, person, machine) == [[], []]
    for box, owner in ((machine, MACHINE_ACCOUNT), (person, "no-account")):
        with pytest.raises(Forbidden):
            service.poll(box["workstation_id"], identity=worker(box, owner))
        with pytest.raises(Forbidden):
            recover(net, box, owner)

    net.register(
        Actor(
            "agent",
            f"machine-{MACHINE_ACCOUNT}",
            owner=MACHINE_ACCOUNT,
            session="s-workstation-example",
            verified_workstation=True,
        ),
        {},
    )
    machine = connect(net, owner=MACHINE_ACCOUNT, box=recover(net, machine, MACHINE_ACCOUNT))
    identity = worker(machine, MACHINE_ACCOUNT)
    polled = service.poll(machine["workstation_id"], identity=identity)
    assert [offer["id"] for offer in polled["offers"]] == [row["id"]]
    assert services_offers(service, person, machine) == [[], [row["id"]]]
    with pytest.raises(Forbidden):
        service.poll(person["workstation_id"], identity=worker(person, "no-account"))
    # The machine's account is accepted on its own workstation only.
    with pytest.raises(Forbidden):
        service.poll(person["workstation_id"], identity=worker(person, MACHINE_ACCOUNT))
    claim = service.claim(row["id"], machine["workstation_id"], identity=identity)
    assert claim["launch_allowed"] and claim["authorized_owner"] == MACHINE_ACCOUNT


def test_a_removed_member_takes_no_tickets_after_recovery(network):
    net, _ = network
    members = {OWNER}
    net.members = lambda: set(members)
    box = connect(net, box=recover(net, connect(net), OWNER))
    service = dispatch(net, Evidence(), box)
    authorize(service, box)
    row = queue(service)
    assert services_offers(service, box) == [[row["id"]]]
    members.clear()
    assert services_offers(service, box) == [[]]
    with pytest.raises(Forbidden):
        service.poll(box["workstation_id"], identity=worker(box, OWNER))


def test_a_machine_account_that_gained_and_lost_an_account_takes_no_tickets(network):
    net, _ = network
    members = {OWNER}
    net.members = lambda: set(members)
    box = connect(net, owner=MACHINE_ACCOUNT)
    signed = Actor(
        "agent",
        f"machine-{MACHINE_ACCOUNT}",
        owner=MACHINE_ACCOUNT,
        session="s-workstation-example",
        verified_workstation=True,
    )
    net.register(signed, {})
    box = connect(net, owner=MACHINE_ACCOUNT, box=recover(net, box, MACHINE_ACCOUNT))
    service = dispatch(net, Evidence(), box)
    members.add(MACHINE_ACCOUNT)
    authorize(service, box, user=MACHINE_ACCOUNT)
    row = queue(service)
    assert services_offers(service, box) == [[row["id"]]]
    net.workstations.record_removed_account(MACHINE_ACCOUNT)
    members.remove(MACHINE_ACCOUNT)
    assert services_offers(service, box) == [[]]
    with pytest.raises(Forbidden):
        service.poll(box["workstation_id"], identity=worker(box, MACHINE_ACCOUNT))
    with pytest.raises(Forbidden):
        recover(net, box, MACHINE_ACCOUNT)
    # Given an account again, it is an ordinary member.
    members.add(MACHINE_ACCOUNT)
    assert services_offers(service, box) == [[row["id"]]]
