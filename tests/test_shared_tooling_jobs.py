"""Update jobs for the shared hooks, skills and rules, from the push event to the closed seat."""

import asyncio
import gzip
import json
import os
import subprocess
import sys
import tomllib
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from mira.registry import linear as lin
from mira.registry import set_registry, ticket_api
from mira.registry import shared_tooling_jobs as stj
from mira.registry.github_reader import GitHubReader, GitReadError, TreeEntry
from mira.registry.realization import observe_github
from mira.registry.service import Registry
from mira.registry.ticket_dispatch import NOTHING_CHANGED, TicketDispatch
from mira.registry.ticket_evidence import EvidenceUnavailable
from mira.registry.workstations import StartRefused
from tests.test_shared_tooling import ROOT
from tests.test_ticket_dispatch import (
    ORGANIZATION,
    OTHER_REPO,
    PR,
    REPO,
    TEAM,
    Evidence,
    authorize,
    checkin,
    connect,
    dispatch,
    network,  # noqa: F401 - a fixture
    queue,
    start,
)

SOURCE = "example/Shared-Source"
LOCK = ".agents/hooks/kory-source/installed.json"
SCRIPT = "scripts/install_shared_tooling.py"


class Link(str):
    """The target of a shared path that is a link."""


def read_original(path):
    return Link(os.readlink(path)) if path.is_symlink() else path.read_bytes().decode()


class Reader:
    """GitHub as ``{repository: {path: text}}``."""

    def __init__(self):
        self.repos: dict[str, dict[str, str]] = {}
        self.broken: set[str] = set()
        self.archived: set[str] = set()
        self.reads: list[str] = []

    def head(self, repo):
        self.reads.append(repo)
        if repo in self.broken:
            raise GitReadError("GitHub returned HTTP 502")
        return "1" * 40

    def open_head(self, repo):
        return None if repo in self.archived else self.head(repo)

    def tree(self, repo, commit):
        return {
            path: TreeEntry(path, "120000" if isinstance(text, Link) else "100644")
            for path, text in self.repos[repo].items()
        }

    def blob(self, repo, sha):
        return self.repos[repo][sha]


class Linear:
    """The creator's contract: one ticket per id, whatever is retried."""

    def __init__(self):
        self.tickets: dict[str, dict] = {}
        self.finished: list[tuple[str, bool]] = []
        self.broken = False

    def create(self, issue_id, **fields):
        if self.broken:
            raise lin.LinearError("no answer")
        self.tickets[issue_id] = fields
        number = 500 + len(self.tickets)
        return {
            "id": issue_id,
            "identifier": f"EX-{number}",
            "url": f"https://linear.app/example/issue/EX-{number}",
        }

    def finish(self, issue_id, *, organization, completed):
        if self.broken:
            raise lin.LinearError("no answer")
        self.finished.append((issue_id, completed))


class JobEvidence(Evidence):
    """No ticket carries the ``agent`` label. A closed ticket answers None."""

    eligible = False
    closed = False

    def __init__(self, linear):
        self.linear = linear

    def issue(self, issue_id, organization, team_id, *, include_closed=False):
        if self.closed:
            return None
        found = super().issue(issue_id, organization, team_id)
        for index, known in enumerate(self.linear.tickets, 501):
            if known == issue_id:
                found["identifier"] = f"EX-{index}"
                found["url"] = f"https://linear.app/example/issue/EX-{index}"
        return found


def originals():
    listed = json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())
    paths = [SCRIPT, *listed["copy"], *listed["merge"]]
    return {path: read_original(ROOT / path) for path in paths}


class World:
    def __init__(self, net):
        self.net = net
        self.reader = Reader()
        self.reader.repos = {
            SOURCE: originals(),
            REPO: {LOCK: "old"},
            OTHER_REPO: {"README.md": "never installed"},
        }
        self.linear = Linear()
        self.evidence = JobEvidence(self.linear)
        self.box = connect(net)
        base = dispatch(net, self.evidence, self.box)
        self.service = self.build(base.config)
        authorize(self.service, self.box)

    def build(self, config):
        jobs = stj.SharedToolingJobs(
            self.net.db, self.net.clock, reader=self.reader, linear=self.linear
        )
        return TicketDispatch(self.net, config, self.evidence, jobs)

    def change(self, text):
        """A new version at the source."""
        path = ".agents/hooks/kory-source/guard.py"
        self.reader.repos[SOURCE][path] = text
        return stj.source_version(self.reader, SOURCE)

    def push(self):
        self.net.clock.now += 1
        self.service.request_shared_updates(SOURCE)
        return self.jobs()

    def jobs(self):
        return self.service.jobs._rows("1 = 1 ORDER BY created_at, id")

    def install(self, repo=REPO):
        """Record the source as it is now in ``repo``."""
        self.reader.repos[repo][LOCK] = json.dumps(
            {"source": stj.source_version(self.reader, SOURCE)}
        )

    def offers(self):
        checkin(self.net, self.box)
        return [o["id"] for o in self.service.poll(self.box["workstation_id"])["offers"]]

    def claim(self, job):
        checkin(self.net, self.box)
        return self.service.claim(job["assignment_id"], self.box["workstation_id"])

    def begin(self, job, session="session-1"):
        claim = self.claim(job)
        assert claim["launch_allowed"]
        start(self.service, claim, self.box, session)
        return claim

    def report(self, claim, state, sequence=1, **fields):
        return self.service.progress(
            claim["id"],
            self.box["workstation_id"],
            claim["claim_id"],
            sequence=sequence,
            progress=0,
            state=state,
            number=fields.get("number", 0),
            merge_sha="",
        )

    def assignment(self, job):
        return self.service._get(job["assignment_id"])


@pytest.fixture
def world(network):  # noqa: F811
    return World(network[0])


# ── the version ────────────────────────────────────────────────────────


class Checkouts:
    """A real source and target checkout, installed with the real script."""

    def __init__(self, world, folder):
        self.world = world
        self.source, self.target = folder / "source", folder / "target"
        for path, text in originals().items():
            (self.source / path).parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, Link):
                (self.source / path).symlink_to(text)
            else:
                (self.source / path).write_bytes(text.encode())
        self.target.mkdir()
        subprocess.run(["git", "init", "-q", str(self.target)], check=True)

    def install(self):
        """Run the script, merge the result, and return what it printed."""
        done = subprocess.run(
            [sys.executable, str(self.source / SCRIPT), "--target", str(self.target)],
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        self.merge()
        return done.stdout

    def merge(self):
        for name, root in ((SOURCE, self.source), (REPO, self.target)):
            self.world.reader.repos[name] = {
                str(path.relative_to(root)): read_original(path)
                for path in root.rglob("*")
                if (path.is_file() or path.is_symlink())
                and not {".git", "__pycache__"} & set(path.relative_to(root).parts)
            }


@pytest.fixture
def checkouts(world, tmp_path_factory):
    return Checkouts(world, tmp_path_factory.mktemp("checkouts"))


OWN_ENTRY = {"mcpServers": {"kory": {"type": "http", "url": "https://own.example.com/mcp"}}}


@pytest.mark.parametrize("own_entry", [False, True])
def test_a_repository_is_current_after_an_install_until_an_original_changes(
    world, checkouts, own_entry
):
    if own_entry:
        (checkouts.target / ".mcp.json").write_text(json.dumps(OWN_ENTRY))
    checkouts.install()
    lock = json.loads((checkouts.target / LOCK).read_text())
    assert (".mcp.json" in lock["entries"]) is not own_entry
    assert lock["source"] == stj.source_version(world.reader, SOURCE)
    assert world.push() == []

    # An original this repository leaves out changes too: its record must still move.
    entry = checkouts.source / ".mcp.json"
    entry.write_text(entry.read_text().replace("/mcp", "/mcp2"))
    checkouts.merge()
    [job] = world.push()
    assert job["state"] == "ticketed"
    assert LOCK in checkouts.install()
    if own_entry:
        assert json.loads((checkouts.target / ".mcp.json").read_text()) == OWN_ENTRY
    assert world.claim(job)["launch_allowed"] is False
    assert world.push()[0]["state"] == "current" and len(world.jobs()) == 1


def test_an_install_from_before_the_field_gets_one_job_that_adds_it(world, checkouts):
    checkouts.install()
    path = checkouts.target / LOCK
    lock = json.loads(path.read_text())
    version = lock.pop("source")
    path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
    checkouts.merge()
    [job] = world.push()
    assert world.push() == [job]
    claim = world.begin(job)
    # The session has a change to commit, so it does not end in a stall.
    assert checkouts.install().split() == ["updated", LOCK]
    assert json.loads(path.read_text())["source"] == version
    world.report(claim, "stopped")
    world.service.reconcile()
    assert world.assignment(job)["status"] == "held"
    assert [j["state"] for j in world.push()] == ["current"]


def test_incomplete_originals_have_no_version():
    reader = Reader()
    reader.repos[SOURCE] = originals()
    del reader.repos[SOURCE][".agents/hooks/kory-source/guard.py"]
    with pytest.raises(GitReadError, match="incomplete"):
        stj.source_version(reader, SOURCE)


@pytest.mark.parametrize("path", [".agents/hooks/kory-source/files.json", ".mcp.json", SCRIPT])
def test_a_link_where_a_file_is_read_is_never_followed(tmp_path, path):
    outside = tmp_path / "outside"
    outside.write_text(originals()[path])
    reader = Reader()
    reader.repos[SOURCE] = {**originals(), path: Link(str(outside))}
    with pytest.raises(GitReadError, match="not a link"):
        stj.source_version(reader, SOURCE)


def test_a_listed_path_below_a_copied_link_is_never_read(tmp_path):
    (tmp_path / "secret").write_text("outside")
    listing = ".agents/hooks/kory-source/files.json"
    listed = json.loads(originals()[listing])
    listed["copy"] += ["outside", "outside/secret"]
    reader = Reader()
    reader.repos[SOURCE] = {
        **originals(),
        listing: json.dumps(listed),
        "outside": Link(str(tmp_path)),
    }
    with pytest.raises(GitReadError, match="incomplete"):
        stj.source_version(reader, SOURCE)


# ── the trigger ────────────────────────────────────────────────────────


def push_event(repo=SOURCE, ref="refs/heads/main", **fields):
    owner, name = repo.split("/")
    return {
        "ref": ref,
        "after": "2" * 40,
        "repository": {
            "full_name": repo,
            "name": name,
            "owner": {"login": owner},
            "default_branch": "main",
        },
        **fields,
    }


@pytest.fixture
def hooked(world, monkeypatch):
    """The world behind the real webhook entry point."""
    registry = Registry(world.net.db)
    set_registry(registry)
    monkeypatch.setenv(stj.SOURCE_ENV, SOURCE.lower())
    monkeypatch.setattr(ticket_api, "dispatcher", lambda: world.service)
    yield lambda event: observe_github("push", event, registry)
    set_registry(None)


def test_a_default_branch_push_to_the_named_source_creates_one_job(world, hooked):
    hooked(push_event())
    hooked(push_event())
    [job] = world.jobs()
    assert (job["repository"], job["state"]) == (REPO, "ticketed")
    [ticket] = world.linear.tickets.values()
    assert ticket["team_id"] == TEAM and ticket["organization"] == ORGANIZATION
    assert ticket["title"] == f"Update the shared Kory Source files in {REPO}"
    assert SOURCE in ticket["description"] and "{" not in ticket["description"]


@pytest.mark.parametrize(
    "event",
    [
        push_event("example/impostor"),
        push_event(REPO),
        push_event(ref="refs/heads/feature"),
        push_event(deleted=True),
    ],
)
def test_other_pushes_create_no_job(world, hooked, event):
    # The other repositories hold the script too. Only the named source counts.
    world.reader.repos["example/impostor"] = originals()
    world.reader.repos[REPO] |= originals()
    hooked(event)
    assert world.jobs() == [] and world.reader.reads == []


@pytest.mark.parametrize("setting", ["off", "0", "False", "no"])
def test_the_setting_can_stop_the_updates(world, hooked, monkeypatch, setting):
    monkeypatch.setenv(stj.SOURCE_ENV, setting)
    hooked(push_event())
    world.service.scan_shared_updates()
    assert world.jobs() == [] and world.reader.reads == []


@pytest.mark.parametrize("setting", [None, ""])
def test_with_nothing_set_the_source_is_the_owners_kory_source(world, hooked, monkeypatch, setting):
    monkeypatch.delenv(stj.SOURCE_ENV)
    if setting is not None:
        monkeypatch.setenv(stj.SOURCE_ENV, setting)
    for name in ("example/Kory-Source", "impostor/kory-source"):
        world.reader.repos[name] = originals()
    hooked(push_event())  # Another name.
    hooked(push_event("impostor/kory-source"))  # Another owner.
    assert world.jobs() == [] and world.reader.reads == []
    hooked(push_event("example/Kory-Source"))
    [job] = world.jobs()
    assert (job["repository"], job["source_repository"]) == (REPO, "example/Kory-Source")


def test_repositories_of_two_owners_need_the_setting(monkeypatch):
    monkeypatch.delenv(stj.SOURCE_ENV, raising=False)
    assert stj.named_source(["a/one", "A/two"]) == "a/kory-source"
    assert stj.named_source(["a/one", "b/two"]) == stj.named_source([]) == ""
    monkeypatch.setenv(stj.SOURCE_ENV, "B/Shared")
    assert stj.named_source(["a/one", "b/two"]) == "b/shared"


# ── the regular check ──────────────────────────────────────────────────


def test_the_regular_check_finds_a_lost_push_once(world, monkeypatch):
    monkeypatch.setenv(stj.SOURCE_ENV, SOURCE)
    world.reader.repos[SOURCE.lower()] = world.reader.repos[SOURCE]
    world.service.scan_shared_updates()
    [job] = world.jobs()
    world.service.scan_shared_updates()
    world.begin(job)
    world.service.scan_shared_updates()
    assert [row["id"] for row in world.push()] == [job["id"]]
    assert len(world.linear.tickets) == 1


def test_a_source_that_cannot_be_read_does_not_break_the_loop(world, monkeypatch):
    monkeypatch.setenv(stj.SOURCE_ENV, SOURCE)
    world.reader.broken.add(SOURCE.lower())
    world.service.scan_shared_updates()
    assert world.jobs() == []


async def test_the_loop_checks_on_its_interval_and_at_once_after_a_stop(monkeypatch):
    ticks = iter(range(100))
    state = {"now": 0.0, "enabled": False}
    scans = []

    class Service:
        def __init__(self, *_):
            pass

        def reconcile(self):
            state["now"], state["enabled"] = STEPS[next(ticks)]

        def enabled(self):
            return state["enabled"]

        def scan_shared_updates(self):
            scans.append(state["now"])

    late = stj.SCAN_SECONDS
    STEPS = [
        (0.0, False),
        (30.0, True),
        (60.0, True),
        (90.0, False),
        (120.0, True),  # Resumed long before the interval has passed.
        (119.0 + late, True),
        (120.0 + late, True),
    ]
    config = SimpleNamespace(organization="o", repositories={"a/b": "t"})
    monkeypatch.setattr(ticket_api, "TicketDispatch", Service)
    monkeypatch.setattr(ticket_api, "TicketEvidence", nullcontext)
    monkeypatch.setattr(ticket_api, "get_network", lambda: None)
    monkeypatch.setattr(ticket_api.DispatchConfig, "from_env", lambda: config)
    monkeypatch.setattr(ticket_api, "time", SimpleNamespace(monotonic=lambda: state["now"]))
    slept = 0

    async def sleep(_):
        nonlocal slept
        slept += 1
        if slept == len(STEPS):
            raise asyncio.CancelledError

    real = asyncio.to_thread
    monkeypatch.setattr(ticket_api, "asyncio", SimpleNamespace(to_thread=real, sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await ticket_api.run_ticket_reconciliation()
    assert scans == [30.0, 120.0, 120.0 + late]


@pytest.mark.parametrize("fault", ["installed", "no_script"])
def test_the_named_source_must_hold_the_originals(world, hooked, fault):
    if fault == "installed":
        world.reader.repos[SOURCE][LOCK] = "{}"
    else:
        del world.reader.repos[SOURCE][SCRIPT]
    hooked(push_event())
    assert world.jobs() == []


# ── which repositories ─────────────────────────────────────────────────


def test_current_never_installed_and_source_repositories_get_no_job(world):
    world.install()
    world.service.config.repositories[SOURCE.lower()] = TEAM
    assert world.push() == []
    assert SOURCE.lower() not in world.reader.reads


def test_an_archived_repository_gets_no_job(world):
    world.reader.repos[OTHER_REPO] = {LOCK: "old"}
    world.reader.archived = {REPO}
    [job] = world.push()  # The open repository is still served.
    assert job["repository"] == OTHER_REPO
    assert len(world.linear.tickets) == 1


def test_a_job_that_waits_when_its_repository_is_archived_is_closed(world):
    [job] = world.push()
    world.reader.archived = {REPO}
    [closed] = world.push()
    assert (closed["id"], closed["state"]) == (job["id"], "archived")
    assert world.assignment(job)["status"] == "held" and world.offers() == []
    world.service.reconcile()
    world.service.reconcile()
    assert world.linear.finished == [(job["issue_id"], False)]  # Canceled, once.


def test_archiving_a_repository_leaves_its_normal_tickets_alone(world):
    world.evidence.eligible = True
    normal = queue(world.service, 1)
    world.push()
    world.reader.archived = {REPO}
    world.push()
    assert world.service._get(normal["id"])["status"] == "queued"


def test_a_claim_in_a_repository_archived_since_starts_no_session(world):
    [job] = world.push()
    world.reader.archived = {REPO}
    claim = world.claim(job)
    assert (claim["status"], claim["launch_allowed"]) == ("held", False)
    assert world.jobs()[0]["state"] == "archived"


def test_no_ticket_is_created_in_a_repository_archived_since(world):
    world.linear.broken = True
    world.push()
    world.linear.broken = False
    world.reader.archived = {REPO}
    world.net.clock.now += stj.RECHECK_SECONDS
    world.service.reconcile()
    assert world.linear.tickets == {}
    assert world.jobs()[0]["state"] == "archived"


def test_a_repository_that_is_no_longer_archived_gets_a_new_job(world):
    [old] = world.push()
    world.reader.archived = {REPO}
    world.push()
    world.reader.archived = set()
    ended, job = world.push()
    assert (ended["id"], ended["state"]) == (old["id"], "archived")
    assert job["state"] == "ticketed" and job["issue_id"] != old["issue_id"]
    assert world.offers() == [job["assignment_id"]]
    assert world.push() == [ended, job]


@pytest.mark.parametrize("state", ["stopped", "session_idle"])
def test_a_session_that_ends_in_an_archived_repository_ends_its_job(world, state):
    [old] = world.push()
    claim = world.begin(old)
    world.reader.archived = {REPO}
    world.report(claim, state)
    world.service.reconcile()
    assert world.jobs()[0]["state"] == "archived"
    row = world.assignment(old)
    assert (row["status"], row["stall_reason"]) == ("held", "The repository is archived")
    world.service.reconcile()
    assert world.linear.finished == [(old["issue_id"], False)]
    # Open again at the same version: the ended job does not hold up a new one.
    world.reader.archived = set()
    _, job = world.push()
    assert world.offers() == [job["assignment_id"]]
    assert world.claim(job)["launch_allowed"]


@pytest.mark.parametrize("archived_between", [False, True])
def test_a_repository_that_falls_behind_after_its_job_closed_gets_one_new_job(
    world, archived_between
):
    [old] = world.push()
    world.install()
    assert world.push()[0]["state"] == "current"
    world.reader.repos[REPO][LOCK] = "old"  # The install was rolled back.
    if archived_between:
        world.reader.archived = {REPO}
        assert [job["id"] for job in world.push()] == [old["id"]]
        world.reader.archived = set()
    ended, job = world.push()
    assert (ended["id"], ended["state"]) == (old["id"], "current")
    assert job["state"] == "ticketed" and job["issue_id"] != old["issue_id"]
    assert world.push() == [ended, job]


def test_a_waiting_job_is_closed_when_an_archived_branch_cannot_be_read(world, monkeypatch):
    [job] = world.push()

    def answer(request):
        if request.url.path == f"/repos/{REPO}":
            return httpx.Response(200, json={"default_branch": "main", "archived": True})
        return httpx.Response(502)

    client = httpx.Client
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=transport, **kw))
    github = GitHubReader(lambda repo: "token", api="https://github.example.com")
    monkeypatch.setattr(world.reader, "open_head", github.open_head)
    [closed] = world.push()
    assert (closed["id"], closed["state"]) == (job["id"], "archived")


def test_a_failed_read_creates_nothing(world):
    world.reader.repos[OTHER_REPO] = {LOCK: "old"}
    world.reader.broken = {REPO}
    [job] = world.push()  # The readable repository is still served.
    assert job["repository"] == OTHER_REPO
    world.reader.broken = {SOURCE}
    with pytest.raises(GitReadError):
        world.service.request_shared_updates(SOURCE)
    assert len(world.jobs()) == 1


@pytest.mark.parametrize("stop", ["switch", "pause"])
def test_a_stopped_dispatcher_creates_and_launches_nothing(world, stop):
    from dataclasses import replace

    [job] = world.push()
    if stop == "switch":
        world.service = world.build(replace(world.service.config, enabled=False))
    else:
        world.service.switch(True)
    assert world.offers() == []
    world.change("# next\n")
    world.reader.repos[OTHER_REPO] = {LOCK: "old"}
    assert world.push() == [job]
    world.service.reconcile()
    assert len(world.linear.tickets) == 1


# ── versions ───────────────────────────────────────────────────────────


def test_a_newer_version_moves_a_waiting_job(world):
    [first] = world.push()
    newer = world.change("# newer\n")
    [job] = world.push()
    assert (job["id"], job["issue_id"], job["version"]) == (first["id"], first["issue_id"], newer)
    assert len(world.linear.tickets) == 1


def test_a_newer_version_waits_for_the_running_job(world):
    [first] = world.push()
    claim = world.begin(first)
    world.change("# newer\n")
    running, waiting = world.push()
    assert running["version"] == first["version"]
    assert world.assignment(running)["status"] == "started"
    assert waiting["state"] == "ticketed"
    assert world.offers() == []
    # The running session installed the newer files and its job ends.
    world.install()
    world.report(claim, "stopped")
    world.service.reconcile()
    assert world.assignment(running)["status"] == "held"
    assert world.offers() == [waiting["assignment_id"]]
    closed = world.claim(waiting)
    assert (closed["status"], closed["launch_allowed"]) == ("held", False)
    assert [job["state"] for job in world.jobs()] == ["current", "current"]


def test_a_source_that_goes_back_closes_what_is_no_longer_wanted(world):
    original = world.reader.repos[SOURCE][".agents/hooks/kory-source/guard.py"]
    [first] = world.push()
    world.begin(first)
    world.change("# newer\n")
    world.push()
    world.change(original)
    dropped, running = world.push()  # The job wanted now is the newest.
    assert (running["state"], dropped["state"]) == ("ticketed", "superseded")
    assert world.assignment(dropped)["status"] == "held"
    assert world.push() == [dropped, running]


def release(world, claim):
    world.service.receipt(
        claim["id"],
        world.box["workstation_id"],
        claim["claim_id"],
        outcome="not_started",
        session_id="",
        reason="launch_failed",
    )


@pytest.mark.parametrize("target", ["back_to_first", "third"])
def test_a_released_job_beside_a_running_one_keeps_its_ticket(world, target):
    guard = ".agents/hooks/kory-source/guard.py"
    original = world.reader.repos[SOURCE][guard]
    [first] = world.push()
    claim = world.claim(first)
    world.change("# second\n")
    _, second = world.push()
    release(world, claim)
    # The released job is older, so hold it back to let the second be claimed.
    row = world.service._update(world.assignment(first), status="held")
    running = world.begin(second)
    world.service._update(row, status="released")

    version = world.change(original if target == "back_to_first" else "# third\n")
    jobs = {job["id"]: job for job in world.push()}
    assert set(jobs) == {first["id"], second["id"]}
    kept = jobs[first["id"]]
    assert (kept["version"], kept["state"]) == (version, "ticketed")
    assert kept["assignment_id"] == first["assignment_id"]
    assert world.service.jobs.owns_ticket(REPO, first["issue_id"])
    assert world.offers() == []

    # The second version lands. It is not the one wanted now.
    wanted = world.reader.repos[SOURCE][guard]
    world.change("# second\n")
    world.install()
    world.change(wanted)
    world.report(running, "stopped")
    world.service.reconcile()
    assert world.offers() == []  # Its failed launch was less than a minute ago.
    world.net.clock.now += 60
    assert world.offers() == [first["assignment_id"]]
    assert world.claim(kept)["launch_allowed"]
    assert {job["id"] for job in world.push()} == set(jobs)


def test_only_the_newest_waiting_job_is_offered_and_a_third_version_closes_the_other(world):
    [first] = world.push()
    claim = world.claim(first)
    world.change("# second\n")
    _, second = world.push()
    release(world, claim)
    assert world.assignment(first)["status"] == "released"
    assert world.offers() == [second["assignment_id"]]

    version = world.change("# third\n")
    jobs = {job["id"]: job for job in world.push()}
    assert jobs[first["id"]]["state"] == "superseded"
    assert jobs[second["id"]]["version"] == version
    assert world.assignment(first)["status"] == "held"
    assert world.offers() == [second["assignment_id"]]


def test_a_version_that_returns_after_its_job_ended_gets_a_new_job(world):
    original = world.reader.repos[SOURCE][".agents/hooks/kory-source/guard.py"]
    [first] = world.push()
    world.install()
    world.claim(first)  # Closes as current.
    world.change("# newer\n")
    world.push()
    world.reader.repos[REPO][LOCK] = "newer"
    version = world.change(original)
    ended, job = world.push()
    assert ended["id"] == first["id"] and ended["state"] == "current"
    assert job["version"] == version and job["issue_id"] != first["issue_id"]
    assert world.offers() == [job["assignment_id"]]


def test_a_repository_that_became_current_closes_its_waiting_job(world):
    world.push()
    world.install()
    [job] = world.push()
    assert job["state"] == "current" and world.offers() == []


# ── the ticket ─────────────────────────────────────────────────────────


def test_a_job_that_ends_without_a_pull_request_closes_its_ticket_once(world):
    [job] = world.push()
    claim = world.begin(job)
    world.install()
    world.report(claim, "stopped")
    world.linear.broken = True
    world.service.reconcile()
    assert world.jobs()[0]["state"] == "current" and world.linear.finished == []
    world.linear.broken = False
    world.service.reconcile()
    assert world.linear.finished == []  # It waits after a failure.
    world.net.clock.now += stj.RECHECK_SECONDS
    world.service.reconcile()
    world.service.reconcile()
    assert world.linear.finished == [(job["issue_id"], True)]


def test_a_dropped_job_cancels_its_ticket_even_when_its_version_returns(world):
    guard = ".agents/hooks/kory-source/guard.py"
    original = world.reader.repos[SOURCE][guard]
    [first] = world.push()
    world.begin(first)
    world.change("# second\n")
    second = world.push()[1]
    world.change(original)
    world.push()  # Drops the second job.
    world.change("# second\n")
    third = world.push()[-1]  # The version returns before the ticket was closed.
    assert third["version"] and third["issue_id"] != second["issue_id"]
    world.service.reconcile()
    assert world.linear.finished == [(second["issue_id"], False)]


def test_a_stopped_dispatcher_closes_no_ticket(world):
    [job] = world.push()
    world.install()
    world.push()
    world.service.switch(True)
    world.service.reconcile()
    assert world.linear.finished == []
    world.service.switch(False)
    world.service.reconcile()
    assert world.linear.finished == [(job["issue_id"], True)]


def test_no_create_key_saves_the_job_and_launches_nothing(world, monkeypatch):
    monkeypatch.delenv(stj.CREATE_KEY_ENV, raising=False)
    world.service.jobs._linear = None
    [job] = world.push()
    world.service.reconcile()
    assert job["state"] == "needs_ticket" and world.offers() == []
    world.service.jobs._linear = world.linear
    world.service.reconcile()
    [job] = world.jobs()
    assert world.offers() == [job["assignment_id"]]


def test_a_failed_creation_is_retried_later_with_the_same_id(world):
    world.linear.broken = True
    [job] = world.push()
    world.linear.broken = False
    world.service.reconcile()
    assert world.linear.tickets == {}
    world.net.clock.now += stj.RECHECK_SECONDS
    world.service.reconcile()
    assert list(world.linear.tickets) == [job["issue_id"]]
    assert world.jobs()[0]["state"] == "ticketed"


def test_a_ticket_intake_already_saved_is_reused(world):
    world.linear.broken = True
    [job] = world.push()
    world.linear.broken = False
    world.evidence.eligible = True
    saved = world.service.intake(REPO, job["issue_id"], legacy_started=False)
    world.net.clock.now += stj.RECHECK_SECONDS
    world.service.reconcile()
    assert world.jobs()[0]["assignment_id"] == saved["id"]


def test_a_repository_removed_from_the_allowlist_is_not_read(world):
    [job] = world.push()
    world.report(world.begin(job), "stopped")
    del world.service.config.repositories[REPO]
    reads = len(world.reader.reads)
    world.service.reconcile()
    assert len(world.reader.reads) == reads


def test_only_a_job_ticket_is_eligible_without_the_label(world):
    from mira.registry.model import Forbidden

    [job] = world.push()
    with pytest.raises(Forbidden):
        queue(world.service)
    claim = world.claim(job)
    assert claim["launch_allowed"]
    policy = (claim["id"], world.box["workstation_id"], claim["claim_id"])
    assert world.service.launch_policy(*policy, privileged=False)["allowed"]
    world.evidence.closed = True
    assert not world.service.launch_policy(*policy, privileged=False)["allowed"]


def test_a_closed_job_ticket_is_held(world):
    [job] = world.push()
    world.evidence.closed = True
    claim = world.claim(job)
    assert (claim["status"], claim["stall_reason"]) == ("held", "Ticket ineligible")


# ── claim and settle ───────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["current", "not_installed"])
def test_a_claim_rechecks_the_repository(world, state):
    [job] = world.push()
    if state == "current":
        world.install()
    else:
        del world.reader.repos[REPO][LOCK]
    claim = world.claim(job)
    assert (claim["status"], claim["launch_allowed"]) == ("held", False)
    assert world.jobs()[0]["state"] == state
    assert world.offers() == []


def test_a_claim_that_cannot_read_the_repository_decides_nothing(world):
    [job] = world.push()
    world.reader.broken = {REPO}
    with pytest.raises(EvidenceUnavailable):
        world.claim(job)
    assert world.assignment(job)["status"] == "queued"


def test_nothing_changed_and_current_frees_the_seat(world):
    [job] = world.push()
    claim = world.begin(job)
    world.install()
    world.report(claim, "working")
    world.service.reconcile()
    assert world.assignment(job)["status"] == "started"
    world.report(claim, "session_idle", 2)
    world.service.reconcile()
    row = world.assignment(job)
    assert (row["status"], row["stall_reason"]) == ("held", "")
    assert world.jobs()[0]["state"] == "current"
    # Late worker messages read the settled answer.
    assert world.report(claim, "stopped", 3)["status"] == "held"
    assert (
        world.service.receipt(
            claim["id"],
            world.box["workstation_id"],
            claim["claim_id"],
            outcome="started",
            session_id="session-1",
            reason="",
        )["status"]
        == "held"
    )


def test_an_ordinary_held_ticket_with_old_progress_is_not_finished(world):
    world.evidence.eligible = True
    row = queue(world.service)
    claim = world.begin({"assignment_id": row["id"]})
    world.report(claim, "working")
    saved = world.service._get(row["id"])
    world.service._update(saved, status="held", stall_reason="Existing ticket work")
    with pytest.raises(StartRefused) as progress:
        world.report(claim, "working", 2)
    assert progress.value.code == "not_started"
    with pytest.raises(StartRefused) as receipt:
        world.service.receipt(
            claim["id"],
            world.box["workstation_id"],
            claim["claim_id"],
            outcome="started",
            session_id="session-1",
            reason="",
        )
    assert receipt.value.code == "settled"


def test_nothing_changed_and_not_current_is_stalled_until_it_is(world):
    [job] = world.push()
    claim = world.begin(job)
    world.report(claim, "stopped")
    world.service.reconcile()
    row = world.assignment(job)
    assert (row["status"], row["stall_reason"]) == ("stalled", NOTHING_CHANGED)
    assert world.report(claim, "stopped", 2)["status"] == "stalled"
    reads = len(world.reader.reads)
    world.service.reconcile()
    assert len(world.reader.reads) == reads
    world.install()
    world.net.clock.now += stj.RECHECK_SECONDS
    world.service.reconcile()
    assert world.assignment(job)["status"] == "held"


def test_an_ordinary_stall_clears_when_the_same_state_is_reported_again(world):
    [job] = world.push()
    claim = world.begin(job)
    world.report(claim, "working")
    world.service._update(world.assignment(job), status="stalled", stall_reason="No progress")
    assert world.report(claim, "working", sequence=2)["status"] == "started"
    assert world.assignment(job)["stall_reason"] == ""


def test_a_settle_that_cannot_read_the_repository_backs_off(world):
    [job] = world.push()
    claim = world.begin(job)
    world.report(claim, "stopped")
    world.reader.broken.add(REPO)
    world.reader.reads.clear()
    world.service.reconcile()
    world.service.reconcile()
    assert world.reader.reads == [REPO]
    assert world.assignment(job)["status"] == "started"
    world.net.clock.now += stj.RECHECK_SECONDS
    world.service.reconcile()
    assert world.reader.reads == [REPO, REPO]


def test_an_open_pull_request_is_never_settled_as_unchanged(world):
    [job] = world.push()
    claim = world.begin(job)
    world.evidence.existing = PR
    world.report(claim, "stopped")
    world.service.reconcile()
    assert world.assignment(job)["status"] == "started"
    linked = world.report(claim, "waiting_review", 2, number=12)
    assert linked["pr"] == PR


# ── the Linear write ───────────────────────────────────────────────────

ISSUE = "00000000-0000-4000-8000-000000000001"
FIELDS = {"organization": ORGANIZATION, "team_id": TEAM, "title": "T", "description": "D"}


class LinearServer:
    def __init__(self, organization=ORGANIZATION):
        self.organization = organization
        self.issue = None
        self.state = "unstarted"
        self.lose_answer = False
        self.sent: list[dict] = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.sent.append(body)
        if body["query"] == lin.ISSUE_CREATE:
            given = body["variables"]["input"]
            self.issue = {
                "id": given["id"],
                "identifier": "EX-9",
                "url": "https://linear.app/example/issue/EX-9",
            }
            if self.lose_answer:
                raise httpx.ReadTimeout("timed out", request=request)
            data = {"issueCreate": {"success": True, "issue": self.issue}}
        elif body["query"] == lin.ISSUE_CLOSE:
            self.state = body["variables"]["input"]["stateId"]
            data = {"issueUpdate": {"success": True, "issue": {"id": body["variables"]["id"]}}}
        elif body["query"] == lin.KEY_ORGANIZATION_QUERY:
            data = {"organization": {"id": self.organization}}
        elif self.issue is None:
            error = {"message": "Entity not found: Issue"}
            return httpx.Response(200, json={"errors": [error]})
        else:
            kinds = [("backlog", 0), ("completed", 3), ("completed", 2), ("canceled", 4)]
            nodes = [{"id": f"{k}-{at}", "type": k, "position": at} for k, at in kinds]
            issue = {
                **self.issue,
                "state": {"type": self.state.split("-")[0]},
                "team": {"states": {"nodes": nodes}},
            }
            data = {"organization": {"id": self.organization}, "issue": issue}
        return httpx.Response(200, json={"data": data})

    def creator(self):
        http = httpx.Client(transport=httpx.MockTransport(self))
        return lin.LinearIssueCreator("key", http=http, sleep=lambda _: None)

    @property
    def writes(self):
        return [body for body in self.sent if body["query"] == lin.ISSUE_CREATE]


def test_a_lost_answer_never_makes_a_second_ticket():
    server = LinearServer()
    server.lose_answer = True
    with pytest.raises(httpx.TimeoutException):
        server.creator().create(ISSUE, **FIELDS)
    assert server.creator().create(ISSUE, **FIELDS)["identifier"] == "EX-9"
    assert len(server.writes) == 1


@pytest.mark.parametrize("exists", [True, False])
def test_a_key_of_another_organization_is_refused(exists):
    server = LinearServer(organization="another")
    if exists:
        server.issue = {"id": ISSUE, "identifier": "EX-9", "url": "https://linear.app/x"}
    with pytest.raises(lin.LinearError, match="another organization"):
        server.creator().create(ISSUE, **FIELDS)
    assert server.writes == []


@pytest.mark.parametrize("completed, state", [(True, "completed-2"), (False, "canceled-4")])
def test_a_ticket_is_closed_once_in_the_first_matching_state(completed, state):
    server = LinearServer()
    server.creator().finish(ISSUE, organization=ORGANIZATION, completed=completed)
    assert server.state == "unstarted"  # No such ticket: nothing to close.
    server.creator().create(ISSUE, **FIELDS)
    for _ in range(2):
        server.creator().finish(ISSUE, organization=ORGANIZATION, completed=completed)
    assert server.state == state
    assert [body["query"] for body in server.sent].count(lin.ISSUE_CLOSE) == 1


def test_a_key_of_another_organization_closes_nothing():
    server = LinearServer(organization="another")
    server.issue = {"id": ISSUE}
    with pytest.raises(lin.LinearError, match="another organization"):
        server.creator().finish(ISSUE, organization=ORGANIZATION, completed=True)
    assert server.state == "unstarted"


def test_the_documents_validate_against_linear_schema():
    graphql = pytest.importorskip("graphql")
    from graphql.execution.values import get_variable_values

    path = os.path.join(os.path.dirname(__file__), "fixtures", "linear_schema.graphql.gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        schema = graphql.build_schema(fh.read())
    server = LinearServer()
    server.creator().create(ISSUE, **FIELDS)
    server.creator().finish(ISSUE, organization=ORGANIZATION, completed=True)
    assert [body["query"] for body in server.sent] == [
        lin.CREATED_ISSUE_QUERY,
        lin.KEY_ORGANIZATION_QUERY,
        lin.ISSUE_CREATE,
        lin.ISSUE_TO_CLOSE_QUERY,
        lin.ISSUE_CLOSE,
    ]
    for body in server.sent:
        document = graphql.parse(body["query"])
        assert graphql.validate(schema, document) == []
        definitions = document.definitions[0].variable_definitions or ()
        coerced = get_variable_values(schema, definitions, body["variables"])
        assert not isinstance(coerced, list), coerced


def test_the_service_loads_the_module_from_only_the_files_the_wheel_packs(tmp_path):
    """In the image no checkout is there to supply a module that was not packed."""
    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]
    packed = build["targets"]["wheel"]["force-include"]
    for original, path in packed.items():
        assert original in (ROOT / "Dockerfile").read_text()
        assert not (ROOT / "src" / path).exists(), "the source tree holds a second copy"
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes((ROOT / original).read_bytes())
    code = (
        "import sys; from mira.registry import shared_tooling_jobs as stj\n"
        "stj.__file__ = sys.argv[1] + '/mira/registry/shared_tooling_jobs.py'\n"
        "state = stj.install_state()\n"
        "assert state.owned('mcp-toml', '') is None\n"
        "print(state.__file__, sys.modules['toml_reader'].__file__, sep='\\n')"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, cwd=ROOT
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == [str(tmp_path / path) for path in packed.values()]
