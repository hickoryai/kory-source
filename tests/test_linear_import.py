"""Linear import into the registry (HAI-11606): client, mapping, and resumable walks.

A stateful fake Linear GraphQL server stands in for api.linear.app. It pages,
filters on team and ``updatedAt``, and can fail requests on demand.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import threading
from datetime import UTC, datetime

import httpx
import pytest

from mira.registry import Actor, RegistryError, set_registry
from mira.registry import linear as lin
from mira.registry.db import RegistryDB
from mira.registry.linear import LinearClient, LinearError, LinearImporter
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import SERVERS, server_url

HUMAN = Actor("human", "zane")
AGENT = Actor("agent", "claude-session-1", "claude-opus-5-5")
T0 = 1_800_000_000.0
# A person's Linear account. Linear marks an integration's account with ``app: true``.
PERSON = {"id": "user-1", "displayName": "Zane", "email": "zane@example.com", "app": False}


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


class FakeLinear:
    """In-memory Linear: teams, issues, comments and documents, cursor paging, fault injection."""

    def __init__(self) -> None:
        self.teams: dict[str, dict] = {}
        self.issues: dict[str, dict] = {}
        self.comments: dict[str, dict] = {}
        self.documents: dict[str, dict] = {}
        self.requests: list[dict] = []
        self.fail_next: list[int] = []  # HTTP statuses to return before serving
        self.crash_after_pages: int | None = None
        self.pages_served = 0
        # Whether list queries leave trashed documents out (Linear does not document it).
        self.lists_hide_trashed = False

    def issue(self, key: str, *, t: float, **fields) -> dict:
        node = {
            "id": f"uuid-{key}",
            "identifier": key,
            "title": fields.pop("title", key),
            "description": fields.pop("description", ""),
            "url": f"https://linear.app/hickoryai/issue/{key}",
            "createdAt": iso(fields.pop("created", t)),
            "updatedAt": iso(t),
            "archivedAt": None,
            "trashed": False,
            "team": {"id": f"team-{key.split('-')[0]}", "key": key.split("-")[0]},
            "state": {
                "type": fields.pop("state", "unstarted"),
                "name": fields.pop("state_name", "Todo"),
            },
            "assignee": None,
            "project": None,
            "parent": None,
            "relations": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "creator": dict(PERSON),
        }
        node.update(fields)
        self.issues[node["id"]] = node
        # A comment's issue is read live, so it shows the ticket's current state.
        for comment in self.comments.values():
            if comment["issue"]["id"] == node["id"]:
                comment["issue"].update(
                    state=node["state"], trashed=node["trashed"], archivedAt=node["archivedAt"]
                )
        team = node["team"]["key"]
        self.teams.setdefault(
            team,
            {"id": f"team-{team}", "key": team, "name": team, "archivedAt": None, "updatedAt": ""},
        )
        return node

    def comment(self, cid: str, issue_key: str, body: str, *, t: float, **fields) -> dict:
        issue = self.issues[f"uuid-{issue_key}"]
        node = {
            "id": cid,
            "body": body,
            "url": f"{issue['url']}#comment-{cid}",
            "createdAt": iso(t),
            "updatedAt": iso(t),
            "archivedAt": None,
            "user": dict(PERSON),
            "issue": {
                "id": issue["id"],
                "team": issue["team"],
                "state": issue["state"],
                "trashed": issue["trashed"],
                "archivedAt": issue["archivedAt"],
            },
        }
        node.update(fields)
        self.comments[cid] = node
        return node

    def document(self, did: str, issue_key: str | None, *, t: float, **fields) -> dict:
        issue = self.issues[f"uuid-{issue_key}"] if issue_key else None
        node = {
            "id": did,
            "title": fields.pop("title", did),
            "url": f"https://linear.app/hickoryai/document/{did}",
            "createdAt": iso(fields.pop("created", t)),
            "updatedAt": iso(t),
            "archivedAt": None,
            "issue": (
                {"id": issue["id"], "identifier": issue["identifier"], "team": issue["team"]}
                if issue
                else None
            ),
            "project": None,
            "initiative": None,
            "team": None,
            "parentDocument": None,
            "trashed": False,
            "creator": dict(PERSON),
        }
        node.update(fields)
        self.documents[did] = node
        return node

    def relate(self, key: str, related: list[str], *, rel_type: str = "related") -> None:
        """Give an issue any number of relations, served 50 per page as Linear does."""
        self.issues[f"uuid-{key}"]["_relations"] = [
            {"type": rel_type, "relatedIssue": {"id": f"uuid-{r}"}} for r in related
        ]

    @staticmethod
    def _project_match(project: dict | None, cond: dict) -> bool:
        """``accessibleTeams`` with ``length.gt`` and ``every.key.in``, as the importer sends."""
        if not project:
            return False
        keys = [t["key"] for t in ((project.get("teams") or {}).get("nodes") or [])]
        teams = cond.get("accessibleTeams") or {}
        if "length" in teams and not len(keys) > teams["length"]["gt"]:
            return False
        return "every" not in teams or all(k in teams["every"]["key"]["in"] for k in keys)

    @staticmethod
    def _match(node: dict, f: dict) -> bool:
        for key, cond in f.items():
            if key == "and" and not all(FakeLinear._match(node, c) for c in cond):
                return False
            if key == "or" and not any(FakeLinear._match(node, c) for c in cond):
                return False
            if key == "team" and node["team"]["key"] != cond["key"]["eq"]:
                return False
            if key == "id" and node["id"] not in cond["in"]:
                return False
            if key == "issue" and (
                node["issue"] is None or not FakeLinear._match(node["issue"], cond)
            ):
                return False
            if key == "updatedAt" and lin.to_epoch(node["updatedAt"]) < lin.to_epoch(cond["gte"]):
                return False
            if key == "project" and not FakeLinear._project_match(node.get("project"), cond):
                return False
        return True

    @staticmethod
    def _relations(node: dict, after: str | None, first: int) -> dict | None:
        """A relations connection page over ``_relations``, cursors ``r<offset>``."""
        if "_relations" not in node:
            return None
        rels = node["_relations"]
        start = int(after[1:]) if after else 0
        more = start + first < len(rels)
        return {
            "pageInfo": {"hasNextPage": more, "endCursor": f"r{start + first}" if more else None},
            "nodes": rels[start : start + first],
        }

    def _serve(self, node: dict) -> dict:
        out = {k: v for k, v in node.items() if k != "_relations"}
        rels = self._relations(node, None, lin.RELATIONS_PAGE)
        if rels is not None:
            out["relations"] = rels
        return out

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0), headers={"retry-after": "1"})
        if self.crash_after_pages is not None and self.pages_served >= self.crash_after_pages:
            raise httpx.ConnectError("linear went away")
        q, v = body["query"], body["variables"]
        op = q.split("query ", 1)[1].split("(", 1)[0].strip()
        self.pages_served += 1
        if op == "RegistryIssueRelations":
            node = self.issues.get(v["id"])
            if node is None:
                return httpx.Response(200, json=not_found("Issue"))
            after = v.get("after")
            if after is not None and not after.startswith("r"):
                return httpx.Response(200, json={"errors": [{"message": "invalid cursor"}]})
            rels = self._relations(node, after, v["first"]) or node["relations"]
            return httpx.Response(
                200, json={"data": {"issue": {"id": node["id"], "relations": rels}}}
            )
        if op == "RegistryComment":
            if v["id"] not in self.comments:
                return httpx.Response(200, json=not_found("Comment"))
            return httpx.Response(200, json={"data": {"comment": {"id": v["id"]}}})
        if op == "RegistryDocument":
            node = self.documents.get(v["id"])
            if node is None:
                return httpx.Response(200, json=not_found("Document"))
            return httpx.Response(200, json={"data": {"document": self._serve(node)}})
        name, order = {
            "RegistryIssues": ("issues", "updatedAt"),
            "RegistryIssueLinks": ("issues", "createdAt"),
            "RegistryIssueWorkFields": ("issues", "createdAt"),
            "RegistryComments": ("comments", "updatedAt"),
            "RegistryTeams": ("teams", "updatedAt"),
            "RegistryDocuments": ("documents", "updatedAt"),
            "RegistryDocumentIds": ("documents", "createdAt"),
            "RegistryCommentIds": ("comments", "createdAt"),
        }[op]
        store = getattr(self, name)
        nodes = sorted(
            (
                n
                for n in store.values()
                if self._match(n, v["filter"])
                and not (name == "documents" and self.lists_hide_trashed and n.get("trashed"))
            ),
            key=lambda n: (n.get(order) or "", n["id"]),
        )
        after = v.get("after")
        if after is not None and not after.startswith("c"):
            return httpx.Response(200, json={"errors": [{"message": "invalid cursor"}]})
        start = int(after[1:]) if after else 0
        page = [self._serve(n) for n in nodes[start : start + v["first"]]]
        more = start + v["first"] < len(nodes)
        return httpx.Response(
            200,
            json={
                "data": {
                    name: {
                        "pageInfo": {
                            "hasNextPage": more,
                            "endCursor": f"c{start + v['first']}" if more else None,
                        },
                        "nodes": page,
                    }
                }
            },
        )


def not_found(entity: str) -> dict:
    """Linear's answer for an id it does not hold."""
    return {
        "data": None,
        "errors": [
            {
                "message": f"Entity not found: {entity}",
                "extensions": {
                    "code": "INPUT_ERROR",
                    "userPresentableMessage": f"Could not find referenced {entity}.",
                },
            }
        ],
    }


@pytest.fixture
def fake() -> FakeLinear:
    return FakeLinear()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(fake, sleeps) -> LinearClient:
    # Late-bound, so a test can wrap ``fake.handler``.
    http = httpx.Client(transport=httpx.MockTransport(lambda request: fake.handler(request)))
    return LinearClient(
        "lin_sync_test", endpoint="https://linear.test/graphql", http=http, sleep=sleeps.append
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def reg(tmp_path, clock) -> Registry:
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")), clock=clock)
    set_registry(registry)
    yield registry
    set_registry(None)


@pytest.fixture(autouse=True)
def small_pages(monkeypatch):
    monkeypatch.setattr(lin, "PAGE_SIZE", 2)
    monkeypatch.setattr(lin, "SWEEP_PAUSE_SECONDS", 0)


@pytest.fixture(autouse=True)
def corpus_policy():
    """HAI and OPS are the approved manifest teams (HAI-12825)."""
    with rp.policy():
        yield


def importer(reg, client, clock, teams=("HAI",)) -> LinearImporter:
    return LinearImporter(
        reg, client, list(teams) if teams is not None else None, access=rp.operator(), clock=clock
    )


def snapshot(reg: Registry) -> dict:
    """Everything the import owns, with generated ids replaced by source ids."""
    by_id = {o["id"]: o["source_id"] for o in reg._select_all()}
    objects = sorted(
        (
            o["source_id"],
            o["title"],
            o["ticket"],
            o["status"],
            o["delivery_state"],
            o["source_version"],
            o["sync_status"],
        )
        for o in reg._select_all()
    )
    rels = sorted(
        (by_id[r[0]], by_id[r[1]], r[2])
        for r in reg.db.execute("SELECT source_id, target_id, type FROM registry_relationships")
    )
    comments = sorted(
        reg.db.execute(
            "SELECT source_id, parent_source_id, body, source_version, archived "
            "FROM registry_comments"
        )
    )
    return {"objects": objects, "rels": rels, "comments": comments}


def seed(fake: FakeLinear) -> None:
    fake.issue("HAI-1", t=T0 - 50, title="Epic")
    fake.issue("HAI-2", t=T0 - 40, parent={"id": "uuid-HAI-1"}, state="started")
    fake.issue(
        "HAI-3",
        t=T0 - 30,
        relations={
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {"type": "blocks", "relatedIssue": {"id": "uuid-HAI-2"}},
                {"type": "similar", "relatedIssue": {"id": "uuid-HAI-1"}},
            ],
        },
    )
    fake.issue("HAI-4", t=T0 - 20, state="completed")
    fake.issue("OPS-1", t=T0 - 10)
    fake.comment("cm-1", "HAI-2", "Plan: do the thing", t=T0 - 35)
    fake.comment("cm-2", "HAI-2", "Binding terms", t=T0 - 25)
    fake.comment("cm-3", "OPS-1", "other team", t=T0 - 5)


# ── client ──────────────────────────────────────────────────────────────


def test_client_refuses_mutations(client, fake):
    with pytest.raises(LinearError, match="read-only"):
        client.query('  mutation { issueUpdate(id: "x") { success } }', {})
    assert fake.requests == []


def test_client_requires_the_sync_key():
    with pytest.raises(LinearError, match="LINEAR_SYNC_API_KEY"):
        LinearClient("")


def test_client_retries_rate_limits_and_server_errors(client, fake, sleeps):
    fake.issue("HAI-1", t=T0)
    fake.fail_next = [429, 502]
    data = client.query(lin.ISSUES_QUERY, {"filter": {}, "after": None, "first": 2})
    assert [n["identifier"] for n in data["issues"]["nodes"]] == ["HAI-1"]
    assert sleeps == [1.0, 1.0]  # Retry-After honoured both times


def test_client_gives_up_after_bounded_retries(client, fake, sleeps):
    fake.fail_next = [503] * lin.MAX_ATTEMPTS
    with pytest.raises(LinearError, match="after 5 attempts: HTTP 503"):
        client.query(lin.ISSUES_QUERY, {"filter": {}, "after": None, "first": 2})
    assert len(fake.requests) == lin.MAX_ATTEMPTS


def test_graphql_errors_are_not_retried(client, fake):
    with pytest.raises(LinearError, match="invalid cursor"):
        client.query(lin.ISSUES_QUERY, {"filter": {}, "after": "bad", "first": 2})
    assert len(fake.requests) == 1


# ── mapping ─────────────────────────────────────────────────────────────


def test_issue_mapping(fake):
    node = fake.issue(
        "HAI-7",
        t=T0,
        description="body",
        state="started",
        assignee={"displayName": "Pat", "email": "pat@example.com"},
        parent={"id": "uuid-HAI-1"},
        relations={
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {"type": "related", "relatedIssue": {"id": "uuid-HAI-2"}},
                {"type": "duplicate", "relatedIssue": {"id": "uuid-HAI-3"}},
                {"type": "similar", "relatedIssue": {"id": "uuid-HAI-4"}},
            ],
        },
    )
    item = lin.issue_item(node)
    assert item["source_id"] == "uuid-HAI-7"
    assert item["source_version"] == int(T0 * 1000)
    assert item["ticket"] == "HAI-7"
    assert item["owner"] == "pat@example.com"
    assert item["delivery_state"] == "active"
    assert item["status"] == "recorded"
    assert item["links"] == [
        {"type": "parent_of", "target_source_id": "uuid-HAI-1", "reverse": True},
        {"type": "relates", "target_source_id": "uuid-HAI-2"},
        {"type": "relates", "target_source_id": "uuid-HAI-3"},
    ]
    # Without priority, due date or a state name, the planning fields are empty.
    assert (item["priority"], item["priority_label"], item["due_date"]) == (0, "", "")
    assert item["status_name"] == "Todo"
    planned = lin.issue_item(
        {
            **node,
            "priority": 2.0,
            "priorityLabel": "High",
            "dueDate": "2026-12-15",
            "state": {"type": "started", "name": "In Review"},
        }
    )
    assert planned["priority"] == 2
    assert planned["priority_label"] == "High"
    assert planned["due_date"] == "2026-12-15"
    assert planned["status_name"] == "In Review"
    # The exact status name sits beside the coarse delivery state, which is unchanged.
    assert planned["delivery_state"] == "active"
    archived = lin.issue_item({**node, "archivedAt": iso(T0)})
    assert archived["delivery_state"] == "archived"
    trashed = lin.issue_item({**node, "trashed": True})
    assert (trashed["status"], trashed["status_reason"]) == ("retired", "source_deleted")


@pytest.mark.parametrize(
    ("state", "delivery"),
    [
        ("triage", "planned"),
        ("backlog", "planned"),
        ("unstarted", "planned"),
        ("started", "active"),
        ("completed", "shipped"),
        ("canceled", "canceled"),
        ("duplicate", "canceled"),
    ],
)
def test_every_linear_state_type_maps(fake, state, delivery):
    # The state types WorkflowState.type documents in Linear's schema.
    assert lin.issue_item(fake.issue("HAI-8", t=T0, state=state))["delivery_state"] == delivery


# ── import walks ────────────────────────────────────────────────────────


def test_import_creates_work_links_and_comments(reg, client, fake, clock):
    seed(fake)
    out = importer(reg, client, clock).run(apply=True)
    assert out["issues"]["totals"]["created"] == 4  # OPS-1 is another team
    assert out["comments"]["totals"]["created"] == 2
    assert out["sync_status"] == {"synced": 4}

    ctx = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    assert ctx["dependencies"]["parent"]["ticket"] == "HAI-1"
    assert [o["ticket"] for o in ctx["dependencies"]["blocked_by"]] == ["HAI-3"]
    assert ctx["work"]["delivery_state"] == "active"
    assert [c["body"] for c in ctx["comments"]] == ["Plan: do the thing", "Binding terms"]
    # "similar" is not a registry relationship.
    assert (
        reg.work_context(reg.work_by_ticket("HAI-3", rp.reader())["id"], rp.reader())[
            "dependencies"
        ]["relates"]
        == []
    )


def test_walks_ask_linear_only_for_the_team(reg, client, fake, clock):
    seed(fake)
    out = importer(reg, client, clock).run(apply=True)
    assert out["comments"]["totals"]["read"] == 2  # OPS-1's comment is never sent
    assert out["comments"]["totals"]["skipped_other_team_or_not_on_issue"] == 0
    filters = [r["variables"]["filter"] for r in fake.requests if "RegistryComments" in r["query"]]
    assert filters and all(f["and"][0] == {"issue": lin._team_filter(["HAI"])} for f in filters)


def test_default_scope_is_every_manifest_team(reg, client, fake, clock):
    seed(fake)
    fake.issue("HAI-6", t=T0 - 15, state="duplicate", archivedAt=iso(T0 - 15))
    out = LinearImporter(reg, client, access=rp.operator(), clock=clock).run(apply=True)
    assert out["issues"]["totals"]["created"] == 6
    assert out["comments"]["totals"]["created"] == 3
    assert reg.work_by_ticket("OPS-1", rp.reader())["delivery_state"] == "planned"
    assert reg.work_by_ticket("HAI-6", rp.reader())["delivery_state"] == "archived"
    # HAI-12825: the default is the approved manifest, never an unfiltered workspace walk.
    walks = [r for r in fake.requests if "RegistryIssues" in r["query"]]
    manifest = lin._team_filter(["HAI", "OPS"])
    assert walks and all(
        r["variables"]["filter"] == manifest or r["variables"]["filter"]["and"][0] == manifest
        for r in walks
    )
    assert all("includeArchived: true" in q for q in lin.WALK_QUERIES)


def test_cli_defaults_to_every_manifest_team(monkeypatch):
    seen: list = []
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr(lin.LinearClient, "from_env", classmethod(lambda cls: None))
    monkeypatch.setattr(lin, "inventory", lambda client, teams, access: seen.append(teams) or {})
    lin.main(["inventory"])
    lin.main(["inventory", "--team", "HAI"])
    assert seen == [None, ["HAI"]]


def test_cli_refuses_before_any_linear_call_without_an_approved_operator(monkeypatch):
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", "someone-else@test.iam")
    called: list = []
    monkeypatch.setattr(lin.LinearClient, "from_env", classmethod(lambda cls: called.append(1)))
    with pytest.raises(lin.AccessDenied):
        lin.main(["inventory"])
    assert called == []


def test_several_teams_filter_with_or(reg, client, fake, clock):
    seed(fake)
    out = LinearImporter(reg, client, ["HAI", "OPS"], access=rp.operator(), clock=clock).run(
        apply=True
    )
    assert out["issues"]["totals"]["created"] == 5
    assert out["comments"]["totals"]["created"] == 3


async def test_get_context_by_ticket_is_denied_without_corpus_membership(reg, client, fake, clock):
    from mira.registry.mcp import call_tool

    seed(fake)
    importer(reg, client, clock).run(apply=True)
    # HAI-12825: an agent token that is not an approved corpus reader sees no
    # imported ticket, with the same answer as a ticket that was never imported.
    with pytest.raises(RegistryError, match="no work for ticket HAI-2"):
        await call_tool("get_context", {"ticket": "HAI-2"}, AGENT)
    with pytest.raises(RegistryError, match="no work for ticket HAI-404"):
        await call_tool("get_context", {"ticket": "HAI-404"}, AGENT)
    ctx = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    assert len(ctx["comments"]) == 2


def test_dry_run_writes_nothing(reg, client, fake, clock):
    seed(fake)
    out = importer(reg, client, clock).run(apply=False)
    assert out["issues"]["totals"]["read"] == 4
    assert reg._select_all() == []
    assert reg.db.execute("SELECT COUNT(*) FROM registry_sync_state") == [(0,)]


def test_replay_is_a_no_op(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    before = snapshot(reg)
    # Force a full re-read: the same versions must change nothing.
    reg.db.execute("DELETE FROM registry_sync_state")
    out = importer(reg, client, clock).run(apply=True)
    assert set(out["issues"]["totals"]) == {"read", "unchanged"}
    assert set(out["comments"]["totals"]) == {
        "read",
        "unchanged",
        "skipped_other_team_or_not_on_issue",
    }
    assert snapshot(reg) == before


def test_incremental_walk_reads_from_the_watermark(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    assert importer(reg, client, clock).state("issues")["watermark"] == T0
    clock.now = T0 + 3600
    fake.issue("HAI-4", t=T0 + 1800, title="Renamed", state="completed")
    fake.requests.clear()
    out = importer(reg, client, clock).run(apply=True, incremental_only=True)
    # Issues inside the overlap are read again and are no-ops.
    assert out["issues"]["totals"] == {"read": 4, "updated": 1, "unchanged": 3}
    issues_filter = fake.requests[0]["variables"]["filter"]["and"][1]
    assert lin.to_epoch(issues_filter["updatedAt"]["gte"]) == T0 - lin.WATERMARK_OVERLAP
    assert reg.work_by_ticket("HAI-4", rp.reader())["title"] == "Renamed"
    assert out["issues"]["status"] == "complete"
    assert out["issues"]["watermark_before"] == lin.to_iso(T0)
    assert out["issues"]["watermark_after"] == lin.to_iso(clock.now)
    assert out["issues"]["lag_seconds"] == 0


@pytest.mark.parametrize("apply", [False, True])
def test_incremental_waits_without_touching_backfill_cursor(reg, client, fake, clock, apply):
    imp = importer(reg, client, clock)
    backfill = imp.state("issues") | {"after_cursor": "c2", "walk_started_at": T0}
    imp._save("issues", backfill)
    before = snapshot(reg)

    out = imp.run(apply=apply, incremental_only=True)

    assert all(out[stream]["status"] == "waiting_for_backfill" for stream in lin.STREAMS)
    assert all(out[stream]["lag_seconds"] is None for stream in lin.STREAMS)
    assert not fake.requests
    assert imp.state("issues") == backfill
    assert snapshot(reg) == before
    assert not reg.db.execute("SELECT run_id FROM registry_import_runs")
    assert not reg.db.execute(
        "SELECT stream FROM registry_sync_state WHERE stream = 'incremental_lease'"
    )


def test_incremental_only_walks_ready_streams(reg, client, fake, clock):
    imp = importer(reg, client, clock)
    imp._save("issues", imp.state("issues") | {"watermark": T0})
    fake.issue("HAI-1", t=T0)
    fake.relate("HAI-1", [])
    fake.issues["uuid-HAI-1"]["_relations"] = [
        {"type": "related", "relatedIssue": {"id": f"uuid-HAI-{i}"}} for i in range(2, 60)
    ]

    out = imp.run(apply=True, incremental_only=True)

    assert out["issues"]["relations_paged"] == ["HAI-1"]
    assert out["comments"]["status"] == out["documents"]["status"] == "waiting_for_backfill"
    assert out["document_reconcile"] == {"status": "waiting_for_backfill"}
    assert [r["query"].split("(")[0].split()[-1] for r in fake.requests] == [
        "RegistryIssues",
        "RegistryIssueRelations",
    ]


def test_incremental_item_error_replays_the_window(reg, client, fake, clock, monkeypatch):
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    clock.now += 3600
    for i in range(5):
        fake.issue(f"HAI-{i}", t=clock.now)
    original_import = reg.import_items
    on_page = 0

    def fail_on_second_page(*args, **kwargs):
        nonlocal on_page
        on_page += 1
        if on_page == 2:
            return [{"outcome": "error"}]
        return original_import(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(reg, "import_items", fail_on_second_page)
        out = imp.run(apply=True, incremental_only=True)

    assert out["issues"]["status"] == "incomplete"
    assert out["issues"]["lag_seconds"] == 3600
    assert imp.state("issues")["watermark"] == T0
    assert not imp.state("issues")["after_cursor"]
    fake.requests.clear()
    out = imp.run(apply=True, incremental_only=True)
    assert out["issues"]["status"] == "complete"
    assert fake.requests[0]["variables"]["after"] is None
    assert fake.requests[0]["variables"]["filter"]["and"][1]["updatedAt"]["gte"] == lin.to_iso(
        T0 - lin.WATERMARK_OVERLAP
    )
    assert reg.work_by_ticket("HAI-2", rp.reader())


def test_incremental_transport_failure_keeps_cursor(reg, client, fake, clock):
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    clock.now += 3600
    for i in range(5):
        fake.issue(f"HAI-{i}", t=clock.now)
    fake.crash_after_pages = fake.pages_served + 1

    out = imp.run(apply=True, incremental_only=True)

    assert out["issues"]["status"] == "incomplete"
    assert imp.state("issues")["watermark"] == T0
    assert imp.state("issues")["after_cursor"] == "c2"
    fake.crash_after_pages = None
    fake.requests.clear()
    out = imp.run(apply=True, incremental_only=True)
    assert out["issues"]["status"] == "complete"
    assert fake.requests[0]["variables"]["after"] == "c2"


def test_incremental_skips_a_live_lease_and_reclaims_it_after_expiry(reg, client, fake, clock):
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    fake.requests.clear()
    assert imp._claim_incremental_lease()

    out = imp.run(apply=True, incremental_only=True)
    assert all(out[stream]["status"] == "already_running" for stream in lin.STREAMS)
    with pytest.raises(LinearError, match="already running"):
        imp.run(apply=True)
    assert not fake.requests

    clock.now += lin.INCREMENTAL_LEASE_SECONDS
    out = imp.run(apply=True, incremental_only=True)
    assert out["issues"]["status"] == "complete"
    assert fake.requests
    assert not reg.db.execute(
        "SELECT stream FROM registry_sync_state WHERE stream = 'incremental_lease'"
    )


def test_apply_renews_lease_between_pages(reg, client, fake, clock, monkeypatch):
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    fake.requests.clear()
    for i in range(5):
        fake.issue(f"HAI-{i}", t=T0)
    original_pages = client.pages

    def slow_pages(*args, **kwargs):
        for page in original_pages(*args, **kwargs):
            clock.now += 600
            assert not importer(reg, client, clock)._claim_incremental_lease()
            yield page

    monkeypatch.setattr(client, "pages", slow_pages)
    out = imp.run(apply=True, incremental_only=True)
    assert out["issues"]["status"] == "complete"
    assert clock.now > T0 + lin.INCREMENTAL_LEASE_SECONDS
    assert [r["variables"]["after"] for r in fake.requests if "RegistryIssues" in r["query"]] == [
        None,
        "c2",
        "c4",
    ]


def test_expired_lease_stops_a_run_before_it_writes_the_page(reg, client, fake, clock, monkeypatch):
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    fake.issue("HAI-1", t=T0)
    original_pages = client.pages
    replacement = None

    def claim_during_fetch(*args, **kwargs):
        nonlocal replacement
        for page in original_pages(*args, **kwargs):
            clock.now += lin.INCREMENTAL_LEASE_SECONDS
            replacement = importer(reg, client, clock)._claim_incremental_lease()
            assert replacement
            yield page

    monkeypatch.setattr(client, "pages", claim_during_fetch)
    with pytest.raises(RuntimeError, match="another run acquired it"):
        imp.run(apply=True, incremental_only=True)

    assert imp.state(lin.INCREMENTAL_LEASE_STREAM)["after_cursor"] == replacement
    assert imp.state("issues")["watermark"] == T0
    assert reg.by_source("linear", "uuid-HAI-1") is None


def test_restart_after_a_crash_resumes_and_matches_a_clean_run(tmp_path, client, fake, clock):
    seed(fake)
    for i in range(5, 12):
        fake.issue(f"HAI-{i}", t=T0 - 15 + i, parent={"id": "uuid-HAI-1"})

    clean = Registry(RegistryDB(path=str(tmp_path / "clean.db")), clock=clock)
    importer(clean, client, clock).run(apply=True)

    crashy = Registry(RegistryDB(path=str(tmp_path / "crashy.db")), clock=clock)
    fake.crash_after_pages = fake.pages_served + 2
    with pytest.raises(LinearError):
        importer(crashy, client, clock).run(apply=True)
    st = importer(crashy, client, clock).state("issues")
    assert st["after_cursor"] == "c4"  # two pages imported and checkpointed
    assert st["watermark"] == 0.0  # the walk did not complete

    fake.crash_after_pages = None
    fake.requests.clear()
    importer(crashy, client, clock).run(apply=True)
    assert fake.requests[0]["variables"]["after"] == "c4"
    assert snapshot(crashy) == snapshot(clean)


def test_rejected_cursor_restarts_the_walk(reg, client, fake, clock):
    seed(fake)
    imp = importer(reg, client, clock)
    imp._save(
        "issues",
        {"watermark": 0.0, "walk_since": 0.0, "walk_started_at": T0, "after_cursor": "expired"},
    )
    out = imp.run(apply=True)
    assert out["issues"]["totals"]["walk_restarted"] == 1
    assert len(reg.works(rp.reader())) == 4


def test_retries_running_out_on_a_resumed_walk_keep_the_cursor(reg, client, fake, clock):
    seed(fake)
    imp = importer(reg, client, clock)
    imp._save(
        "issues",
        {"watermark": 0.0, "walk_since": 0.0, "walk_started_at": T0, "after_cursor": "c2"},
    )
    fake.fail_next = [503] * lin.MAX_ATTEMPTS
    fake.requests.clear()
    with pytest.raises(LinearError, match="after 5 attempts"):
        imp.run(apply=True)
    # Not a rejection, so no restart from the top: every attempt resumed at c2.
    assert {r["variables"]["after"] for r in fake.requests} == {"c2"}
    assert imp.state("issues")["after_cursor"] == "c2"
    assert reg.works(rp.reader()) == []


def test_crash_between_object_and_links_is_retried(reg, client, fake, clock, monkeypatch):
    seed(fake)
    real = Registry._import_links

    def boom(self, *a, **k):
        raise RuntimeError("process killed")

    monkeypatch.setattr(Registry, "_import_links", boom)
    with pytest.raises(RuntimeError):
        importer(reg, client, clock).run(apply=True)
    child = reg.work_by_ticket("HAI-2", rp.reader())
    # Written without its links, so it is not marked synced.
    assert child["sync_status"] == "pending_links"

    monkeypatch.setattr(Registry, "_import_links", real)
    importer(reg, client, clock).run(apply=True)
    ctx = reg.work_context(child["id"], rp.reader())
    assert ctx["dependencies"]["parent"]["ticket"] == "HAI-1"
    assert reg.sync_status("linear", rp.reader()) == {"synced": 4}
    assert reg.sync_status("linear") == {}


def test_child_read_before_its_parent_gets_its_parent_link(reg, client, fake, clock):
    # The epic was edited after its child, so the child is on an earlier page.
    fake.issue("HAI-2", t=T0 - 5000, parent={"id": "uuid-HAI-1"})
    fake.issue("HAI-9", t=T0 - 4500)
    fake.issue("HAI-1", t=T0 - 4000, title="Epic")
    out = importer(reg, client, clock).run(apply=True)
    child = reg.work_by_ticket("HAI-2", rp.reader())
    assert child["sync_status"] == "synced"
    assert reg.work_context(child["id"], rp.reader())["dependencies"]["parent"]["ticket"] == "HAI-1"
    assert out["issues"]["retried"] == {"read": 1, "resolved": 1}


def test_concurrent_insert_of_the_same_ticket_keeps_one_row(reg, monkeypatch):
    item = {
        "source_id": "uuid-HAI-1",
        "source_version": 5,
        "kind": "work",
        "ticket": "HAI-1",
        "title": "A",
    }
    reg.import_items("linear", [item], HUMAN, corpus=rp.CORPUS_TAG)
    real = Registry.by_source
    calls = {"n": 0}

    def racing(self, system, source_id, kind=None):
        # The first lookup misses, as if another importer inserted just after it.
        calls["n"] += 1
        return None if calls["n"] == 1 else real(self, system, source_id, kind)

    monkeypatch.setattr(Registry, "by_source", racing)
    [res] = reg.import_items("linear", [item], HUMAN, corpus=rp.CORPUS_TAG)
    assert res["outcome"] == "unchanged"
    assert len(reg.works(rp.reader())) == 1


def test_comment_insert_lost_to_a_concurrent_importer_reports_the_winner(reg, monkeypatch):
    comment = {
        "source_id": "cm-1",
        "parent_source_id": "uuid-HAI-1",
        "source_version": 5,
        "body": "A",
    }
    reg.import_comments("linear", [comment], corpus_id=rp.CORPUS)
    real = reg.db.execute
    calls = {"n": 0}

    def racing(sql, params=()):
        # The first lookup misses, as if another importer inserted just after it.
        if sql.startswith("SELECT source_version FROM registry_comments"):
            calls["n"] += 1
            if calls["n"] == 1:
                return []
        return real(sql, params)

    monkeypatch.setattr(reg.db, "execute", racing)
    [res] = reg.import_comments("linear", [comment], corpus_id=rp.CORPUS)
    assert res["outcome"] == "unchanged"
    assert reg.db.execute("SELECT COUNT(*) FROM registry_comments") == [(1,)]


def test_duplicate_deliveries_of_an_issue_in_one_batch(reg):
    item = {
        "source_id": "uuid-HAI-1",
        "source_version": 5,
        "kind": "work",
        "ticket": "HAI-1",
        "title": "A",
    }
    out = reg.import_items(
        "linear", [item, dict(item), {**item, "source_version": 4}], HUMAN, corpus=rp.CORPUS_TAG
    )
    assert [r["outcome"] for r in out] == ["created", "unchanged", "stale"]
    assert len(reg.works(rp.reader())) == 1


def test_archive_and_trash_round_trip(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    imp = importer(reg, client, clock)

    clock.now = T0 + 100
    fake.issue("HAI-4", t=T0 + 90, state="completed", archivedAt=iso(T0 + 90))
    imp.run(apply=True, incremental_only=True)
    assert reg.work_by_ticket("HAI-4", rp.reader())["delivery_state"] == "archived"

    clock.now = T0 + 200
    fake.issue("HAI-4", t=T0 + 190, state="completed")
    imp.run(apply=True, incremental_only=True)
    assert reg.work_by_ticket("HAI-4", rp.reader())["delivery_state"] == "shipped"

    clock.now = T0 + 300
    fake.issue("HAI-4", t=T0 + 290, state="completed", trashed=True)
    imp.run(apply=True)
    work = reg.work_by_ticket("HAI-4", rp.reader())
    assert (work["status"], work["status_reason"]) == ("retired", "source_deleted")

    clock.now = T0 + 400
    fake.issue("HAI-4", t=T0 + 390, state="completed")
    imp.run(apply=True)
    work = reg.work_by_ticket("HAI-4", rp.reader())
    assert (work["status"], work["status_reason"]) == ("recorded", "")


def test_a_person_retiring_work_is_not_undone_by_import(reg):
    item = {
        "source_id": "uuid-HAI-1",
        "source_version": 1,
        "kind": "work",
        "ticket": "HAI-1",
        "title": "A",
    }
    [res] = reg.import_items("linear", [item], HUMAN, corpus=rp.CORPUS_TAG)
    reg.retire(res["object_id"], HUMAN, rp.page_admin(rp.reader()))
    reg.import_items(
        "linear", [{**item, "source_version": 2, "status": "recorded"}], HUMAN, corpus=rp.CORPUS_TAG
    )
    assert reg.get(res["object_id"])["status"] == "retired"


def test_reparenting_moves_the_parent_link(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-2", t=T0 + 90, parent={"id": "uuid-HAI-4"}, state="started")
    importer(reg, client, clock).run(apply=True)
    ctx = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    assert ctx["dependencies"]["parent"]["ticket"] == "HAI-4"
    assert (
        reg.work_context(reg.work_by_ticket("HAI-1", rp.reader())["id"], rp.reader())["children"]
        == []
    )


def test_comment_versions_and_archive(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 100
    fake.comment("cm-1", "HAI-2", "Plan v2", t=T0 - 35, updatedAt=iso(T0 + 50))
    fake.comment(
        "cm-2", "HAI-2", "Binding terms", t=T0 - 25, updatedAt=iso(T0 + 60), archivedAt=iso(T0 + 60)
    )
    importer(reg, client, clock).run(apply=True)
    ctx = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    assert [c["body"] for c in ctx["comments"]] == ["Plan v2"]
    stale = reg.import_comments(
        "linear",
        [
            {
                "source_id": "cm-1",
                "parent_source_id": "uuid-HAI-2",
                "source_version": 1,
                "body": "old",
            }
        ],
        corpus_id=rp.CORPUS,
    )
    assert stale[0]["outcome"] == "stale"


def test_a_comment_before_its_issue_attaches_later(reg):
    reg.import_comments(
        "linear",
        [
            {
                "source_id": "cm-9",
                "parent_source_id": "uuid-HAI-9",
                "source_version": 1,
                "body": "early",
            }
        ],
        corpus_id=rp.CORPUS,
    )
    reg.import_items(
        "linear",
        [
            {
                "source_id": "uuid-HAI-9",
                "source_version": 1,
                "kind": "work",
                "title": "Late",
                "ticket": "HAI-9",
            }
        ],
        HUMAN,
        corpus=rp.CORPUS_TAG,
    )
    ctx = reg.work_context(reg.work_by_ticket("HAI-9", rp.reader())["id"], rp.reader())
    assert [c["body"] for c in ctx["comments"]] == ["early"]


# ── Linear stays authoritative ──────────────────────────────────────────


async def test_registry_edits_of_linear_fields_are_refused(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    work = reg.work_by_ticket("HAI-2", rp.reader())
    with pytest.raises(RegistryError, match="Linear is authoritative for title"):
        reg.update_work(work["id"], {"title": "Agent rename"}, AGENT, rp.reader())
    with pytest.raises(RegistryError, match="delivery_state"):
        reg.update_work(work["id"], {"delivery_state": "shipped"}, HUMAN, rp.reader())
    # Registry-only fields, and an unchanged mirrored value, are allowed.
    updated = reg.update_work(
        work["id"], {"plan": "1. import", "title": work["title"]}, AGENT, rp.reader()
    )
    assert updated["plan"] == "1. import"
    # ...and survive the next import of a newer Linear version.
    clock.now = T0 + 100
    fake.issue("HAI-2", t=T0 + 90, parent={"id": "uuid-HAI-1"}, state="started", title="New")
    importer(reg, client, clock).run(apply=True)
    assert reg.get(work["id"])["plan"] == "1. import"
    assert reg.get(work["id"])["title"] == "New"


async def test_links_between_linear_tickets_are_refused(reg, client, fake, clock):
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    a, b = reg.work_by_ticket("HAI-4", rp.reader()), reg.work_by_ticket("HAI-1", rp.reader())
    with pytest.raises(RegistryError, match="link them in Linear"):
        reg.link_work(a["id"], b["id"], "blocks", AGENT, rp.reader())
    out = await reg.put_object(
        {
            "kind": "decision",
            "title": "Use the registry",
            "body": "Agents read it.",
            "repo": "hickoryai/hickory-ai",
            "session": "s",
            "branch": "b",
        },
        AGENT,
    )
    # A registry decision recorded against a Linear ticket has no Linear twin.
    reg.link_work(a["id"], out["object"]["id"], "records", AGENT, rp.reader())
    assert [d["id"] for d in reg.work_context(a["id"], rp.reader())["decisions"]] == [
        out["object"]["id"]
    ]


# ── inventory ───────────────────────────────────────────────────────────


def seed_inventory(fake: FakeLinear) -> None:
    seed(fake)
    fake.issue("HAI-5", t=T0, project={"id": "proj-1"}, archivedAt=iso(T0), trashed=True)
    fake.comments["cm-doc"] = {**fake.comments["cm-1"], "id": "cm-doc", "issue": None}
    fake.document("doc-1", "HAI-2", t=T0 - 30, title="HAI-2 design")
    fake.document("doc-2", "OPS-1", t=T0 - 20, archivedAt=iso(T0 - 20))
    fake.document("doc-3", None, t=T0 - 10, project=project("proj-1", "HAI"))
    # Workspace document approval includes mixed-team projects.
    fake.document("doc-4", None, t=T0 - 5, project=project("proj-2", "HAI", "SECRET"))


def project(pid: str, *teams: str) -> dict:
    return {
        "id": pid,
        "name": pid,
        "teams": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"id": f"team-{t}", "key": t} for t in teams],
        },
    }


def test_inventory_counts_every_manifest_team(client, fake):
    seed_inventory(fake)
    out = lin.inventory(client, access=rp.operator())
    assert [t["key"] for t in out["teams"]] == ["HAI", "OPS"]
    assert out["unapproved_teams"] == []
    assert out["issues"]["total"] == 6
    assert (out["issues"]["team:HAI"], out["issues"]["team:OPS"]) == (5, 1)
    assert (out["issues"]["archived"], out["issues"]["trashed"]) == (1, 1)
    # Comments are read only on manifest-team issues, so none off an issue is seen.
    assert out["comments"] == {"on_issues": 3, "archived": 0}
    # Documents are workspace-wide, including mixed-team projects.
    assert out["documents"] == {
        "total": 4,
        "archived": 1,
        "trashed": 0,
        "on_issue": 2,
        "on_project": 2,
        "on_initiative": 0,
        "on_team": 0,
        "on_parent_document": 0,
    }
    assert (out["relations_total"], out["relations_imported"]) == (2, 1)
    assert out["issues_over_first_relation_page"] == 0
    assert out["documents_linked_to_issues"] == ["HAI-2: HAI-2 design", "OPS-1: doc-2"]
    assert out["projects_referenced"] == 1
    joined = "\n".join(out["exceptions"])
    assert "projects: 1 referenced" in joined
    assert "of type 'similar'" in joined
    assert "counted here, not imported" not in joined
    assert "not attached to an issue of a manifest team" in joined


def test_inventory_narrowed_to_a_team(client, fake):
    seed_inventory(fake)
    out = lin.inventory(client, ["HAI"], access=rp.operator())
    assert [t["key"] for t in out["teams"]] == ["HAI"]
    assert out["issues"]["total"] == 5
    assert out["comments"] == {"on_issues": 2, "archived": 0}
    assert out["documents"]["total"] == 4  # documents remain workspace-wide
    assert out["documents_linked_to_issues"] == ["HAI-2: HAI-2 design", "OPS-1: doc-2"]
    assert "not attached to an issue of a manifest team" in "\n".join(out["exceptions"])


# ── schema ──────────────────────────────────────────────────────────────
# tests/fixtures/linear_schema.graphql.gz is Linear's published SDL
# (github.com/linear/linear packages/sdk/src/schema.graphql at 3ce13b6, fetched
# 2026-11-02). It checks query shape and filter inputs offline; it is not a live run.


@pytest.fixture(scope="module")
def linear_schema():
    graphql = pytest.importorskip("graphql")
    path = os.path.join(os.path.dirname(__file__), "fixtures", "linear_schema.graphql.gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return graphql.build_schema(fh.read())


def check_variables(schema, document: str, variables: dict) -> list[str]:
    from graphql import parse
    from graphql.execution.values import get_variable_values

    op = parse(document).definitions[0]
    coerced = get_variable_values(schema, op.variable_definitions, variables)
    return [e.message for e in coerced] if isinstance(coerced, list) else []


@pytest.mark.parametrize("document", lin.QUERIES)
def test_queries_validate_against_linear_schema(linear_schema, document):
    from graphql import parse, validate

    assert [e.message for e in validate(linear_schema, parse(document))] == []


def test_sent_filters_are_valid_linear_inputs(linear_schema, reg, client, fake, clock):
    seed_inventory(fake)
    reg.import_items(
        "linear",
        [
            {
                "source_id": "uuid-HAI-9",
                "source_version": 1,
                "kind": "work",
                "title": "blocked by a ticket that never arrives",
                "links": [{"type": "blocks", "target_source_id": "uuid-NOPE-1"}],
            }
        ],
        HUMAN,
    )
    fake.relate("HAI-4", ["HAI-1"] * 60)  # past the first relations page
    lin.inventory(client, access=rp.operator())
    lin.inventory(client, ["HAI", "OPS"], access=rp.operator())
    LinearImporter(reg, client, access=rp.operator(), clock=clock).run(apply=True)
    LinearImporter(reg, client, ["HAI"], access=rp.operator(), clock=clock).run(apply=True)
    clock.now += 3600
    LinearImporter(reg, client, ["HAI"], access=rp.operator(), clock=clock).run(apply=True)
    del fake.documents["doc-2"]  # confirmed by document(id) before it is retired
    clock.now += lin.SWEEP_INTERVAL_SECONDS
    LinearImporter(reg, client, access=rp.operator(), clock=clock).run(apply=True)
    LinearImporter(reg, client, access=rp.operator(), clock=clock).fill_work_fields(apply=True)
    sent = {json.dumps(r, sort_keys=True): r for r in fake.requests}.values()
    assert {operation(r) for r in sent} == {
        "RegistryIssues",
        "RegistryComments",
        "RegistryTeams",
        "RegistryDocuments",
        "RegistryIssueLinks",
        "RegistryDocumentIds",
        "RegistryCommentIds",
        "RegistryIssueRelations",
        "RegistryDocument",
        "RegistryIssueWorkFields",
    }
    assert any('"in"' in json.dumps(r["variables"]) for r in sent)  # the pending re-read
    for r in sent:
        assert check_variables(linear_schema, r["query"], r["variables"]) == [], r["variables"]


def operation(request: dict) -> str:
    return request["query"].split("query ", 1)[1].split("(", 1)[0].strip()


def test_schema_check_catches_a_bad_filter(linear_schema):
    bad = {"filter": {"issue": {"team": {"key": "HAI"}}}, "after": None, "first": 2}
    assert check_variables(linear_schema, lin.COMMENTS_QUERY, bad)
    with pytest.raises(AssertionError):
        test_queries_validate_against_linear_schema(
            linear_schema, lin.COMMENTS_QUERY.replace("archivedAt", "archivedOn")
        )


# ── transactions ────────────────────────────────────────────────────────


def test_transaction_rolls_back_on_error(reg):
    with pytest.raises(RuntimeError), reg.db.transaction():
        reg.import_items(
            "linear", [{"source_id": "uuid-HAI-1", "source_version": 1, "kind": "work"}], HUMAN
        )
        raise RuntimeError("abort")
    assert reg.works(rp.reader()) == []


# ── Postgres and MySQL (opt-in) ─────────────────────────────────────────
# Set REGISTRY_TEST_POSTGRES_URL or REGISTRY_TEST_MYSQL_URL to a throwaway
# database to run these. They create the registry tables there and drop them
# afterwards.


@pytest.fixture(params=SERVERS)
def pg_regs(clock, request):
    regs = [Registry(RegistryDB(url=server_url(request.param)), clock=clock) for _ in range(2)]
    yield regs
    rp.drop_registry_tables(regs[0].db)
    for r in regs:
        r.db.close()


def test_server_concurrent_importers_keep_one_row(pg_regs):
    item = {
        "source_id": "uuid-HAI-1",
        "source_version": 5,
        "kind": "work",
        "ticket": "HAI-1",
        "title": "A",
    }
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def run(reg: Registry) -> None:
        barrier.wait()
        outcomes.extend(
            r["outcome"] for r in reg.import_items("linear", [item], HUMAN, corpus=rp.CORPUS_TAG)
        )

    threads = [threading.Thread(target=run, args=(r,)) for r in pg_regs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["created", "unchanged"]
    assert len(pg_regs[0].works(rp.reader())) == 1


def test_server_transaction_rolls_back(pg_regs):
    reg = pg_regs[0]
    with pytest.raises(RuntimeError), reg.db.transaction():
        reg.import_items(
            "linear",
            [{"source_id": "uuid-HAI-2", "source_version": 1, "kind": "work", "title": "B"}],
            HUMAN,
        )
        raise RuntimeError("abort")
    assert reg.by_source("linear", "uuid-HAI-2") is None


# ── provenance (HAI-12825) ──────────────────────────────────────────────


def _revisions(reg, source_type: str) -> list[tuple]:
    return reg.db.execute(
        "SELECT source_id, original_text, corpus_id FROM registry_source_revisions "
        "WHERE source_type = ? ORDER BY source_updated_at",
        (source_type,),
    )


def test_descriptions_and_comments_keep_immutable_revisions(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="We decided v1.")
    fake.comment(
        "cm-bot",
        "HAI-1",
        "Decision: merges are realization only.",
        t=T0 - 40,
        user=None,
        botActor={
            "id": "b1",
            "name": "Kory",
            "type": "ai",
            "subType": "agent",
            "userDisplayName": "Zane Claes",
        },
    )
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description="We decided v2.")
    importer(reg, client, clock).run(apply=True)
    texts = [r[1] for r in _revisions(reg, "linear_issue_description")]
    assert texts == ["We decided v1.", "We decided v2."]  # the edit did not erase v1
    assert {r[2] for r in _revisions(reg, "linear_issue_description")} == {rp.CORPUS}
    roles = dict(
        reg.db.execute(
            "SELECT role, original_identity FROM registry_attributions a JOIN "
            "registry_source_revisions r ON r.evidence_id = a.evidence_id "
            "WHERE r.source_type = 'linear_comment' AND a.role IN ('invoking_actor', 'importer')"
        )
    )
    assert roles["invoking_actor"] == "Zane Claes"
    assert roles["importer"] == f"operator:{rp.OPERATOR}"
    bot = reg.db.execute(
        "SELECT actor_kind, original_bot, model_family FROM registry_attributions a JOIN "
        "registry_source_revisions r ON r.evidence_id = a.evidence_id "
        "WHERE r.source_type = 'linear_comment' AND a.role = 'source_account'"
    )
    assert bot == [("bot", "Kory", None)]
    runs = reg.db.execute("SELECT stream, status FROM registry_import_runs ORDER BY started_at")
    assert ("issues", "complete") in runs and ("comments", "complete") in runs


def test_a_team_outside_the_manifest_is_never_fetched_or_stored(reg, client, fake, clock):
    seed(fake)
    secret = fake.issue("SECRET-1", t=T0 - 5, description="We decided something private.")
    fake.comment("cm-s", "SECRET-1", "private comment", t=T0 - 4)
    assert secret["team"]["id"] == "team-SECRET"
    out = LinearImporter(reg, client, access=rp.operator(), clock=clock).run(apply=True)
    assert out["issues"]["totals"]["created"] == 5
    sent = json.dumps([r["variables"] for r in fake.requests])
    assert "SECRET" not in sent  # the walk filter names manifest teams only
    stored = json.dumps(reg.db.execute("SELECT original_text FROM registry_source_revisions"))
    assert "private" not in stored
    assert reg.by_source("linear", "uuid-SECRET-1") is None
    with pytest.raises(lin.AccessDenied):
        LinearImporter(reg, client, ["SECRET"], access=rp.operator(), clock=clock).run(apply=True)
    inv = lin.inventory(client, access=rp.operator())
    assert inv["unapproved_teams"] == [{"id": "team-SECRET", "key": "SECRET"}]


def test_a_node_whose_team_id_mismatches_its_key_is_dropped(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 5, team={"id": "team-IMPOSTER", "key": "HAI"})
    out = importer(reg, client, clock).run(apply=True)
    assert out["issues"]["totals"]["excluded_outside_manifest"] == 1
    assert reg.by_source("linear", "uuid-HAI-1") is None


# ── documents and decision extraction (HAI-13964) ───────────────────────


def _decisions(reg) -> list[tuple]:
    return sorted((o["body"], o["status"]) for o in reg._select_all() if o["kind"] == "decision")


def test_documents_import_as_revisions_and_propose_cited_decisions(reg, client, fake, clock):
    seed_inventory(fake)
    fake.documents["doc-1"]["content"] = "## Decisions\n- Keep Linear authoritative.\n"
    fake.documents["doc-3"]["content"] = "Plan notes. We decided to backfill first.\n"
    fake.documents["doc-4"]["content"] = "We decided something private."
    out = importer(reg, client, clock, teams=("HAI", "OPS")).run(apply=True)
    assert out["documents"]["run_status"] == "complete"
    stored = {r[0] for r in _revisions(reg, "linear_document")}
    assert stored == {"doc-1", "doc-2", "doc-3", "doc-4"}
    texts = json.dumps(reg.db.execute("SELECT original_text FROM registry_source_revisions"))
    assert "private" in texts
    decisions = _decisions(reg)
    assert ("Keep Linear authoritative.", "recorded") in decisions
    assert all(status == "recorded" for _, status in decisions)
    quotes = [
        q
        for (q,) in reg.db.execute(
            "SELECT quote FROM registry_decision_evidence WHERE evidence_role = 'statement'"
        )
    ]
    assert "Keep Linear authoritative." in quotes
    # A replay adds no rows: same revisions, same decisions.
    before = (_revisions(reg, "linear_document"), _decisions(reg))
    reg.db.execute("DELETE FROM registry_sync_state")
    importer(reg, client, clock, teams=("HAI", "OPS")).run(apply=True)
    assert (_revisions(reg, "linear_document"), _decisions(reg)) == before


def test_issue_and_comment_decisions_are_proposed_not_approved(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="Decision: imports never approve.")
    fake.comment("cm-1", "HAI-1", "We decided to keep revisions immutable.", t=T0 - 40)
    importer(reg, client, clock).run(apply=True)
    decisions = _decisions(reg)
    assert len(decisions) == 2
    assert {status for _, status in decisions} == {"recorded"}


def test_every_stream_records_its_cursor_and_the_next_run_reads_only_changes(
    reg, client, fake, clock
):
    seed_inventory(fake)
    importer(reg, client, clock).run(apply=True)
    for stream in lin.STREAMS:
        assert importer(reg, client, clock).state(stream)["watermark"] == T0
    clock.now = T0 + 3600
    fake.requests.clear()
    importer(reg, client, clock).run(apply=True)
    docs = [r for r in fake.requests if "RegistryDocuments" in r["query"]]
    since = docs[0]["variables"]["filter"]["updatedAt"]["gte"]
    assert lin.to_epoch(since) == T0 - lin.WATERMARK_OVERLAP


def test_workspace_documents_include_all_parents_and_ignore_team_narrowing(
    reg, client, fake, clock
):
    fake.issue("HAI-1", t=T0 - 10)
    fake.issue("OPS-1", t=T0 - 10)
    fake.issue("SECRET-1", t=T0 - 10)
    for did, fields in {
        "initiative": {"initiative": {"id": "initiative-1"}},
        "cycle": {"cycle": {"id": "cycle-1"}},
        "release": {"release": {"id": "release-1"}},
        "unattached": {},
        "shared-project": {"project": project("p", "HAI", "SECRET")},
    }.items():
        fake.document(did, None, t=T0 - 5, content="Decision: retain history.", **fields)
    fake.document("other-team-issue", "SECRET-1", t=T0 - 5, content="Decision: retain source text.")
    importer(reg, client, clock, teams=("HAI",)).run(apply=True)
    assert {r[0] for r in _revisions(reg, "linear_document")} == set(fake.documents)
    assert {r[0] for r in _revisions(reg, "linear_issue_description")} == {"uuid-HAI-1"}
    doc_requests = [r for r in fake.requests if "RegistryDocuments" in r["query"]]
    assert all(set(r["variables"]["filter"]) == {"updatedAt"} for r in doc_requests)


def test_upgrade_revisits_old_unchanged_evidence_to_extract_decisions(
    reg, client, fake, clock, monkeypatch
):
    fake.issue("HAI-1", t=T0 - 3600, description="Decision: retain history.")
    with monkeypatch.context() as old:
        old.setattr(lin, "IMPORTER_VERSION", "2")
        old.setattr(lin, "extract_decisions", lambda text: [])
        importer(reg, client, clock).run(apply=True)
    assert _decisions(reg) == []
    clock.now += 7200
    importer(reg, client, clock).run(apply=True)
    assert _decisions(reg) == [("Decision: retain history.", "recorded")]


@pytest.mark.parametrize("apply", [False, True])
def test_incremental_never_resets_an_old_importer_watermark(
    reg, client, fake, clock, monkeypatch, apply
):
    fake.issue("HAI-1", t=T0 - 3600)
    imp = importer(reg, client, clock)
    with monkeypatch.context() as old:
        old.setattr(lin, "IMPORTER_VERSION", "2")
        imp.run(apply=True)
    clock.now += 7200
    fake.requests.clear()

    out = imp.run(apply=apply, incremental_only=True)

    assert out["issues"]["totals"].get("read", 0) == 0
    assert out["issues"]["watermark_after"] == lin.to_iso(clock.now if apply else T0)
    assert fake.requests[0]["variables"]["filter"]["and"][1]["updatedAt"]["gte"] == lin.to_iso(
        T0 - lin.WATERMARK_OVERLAP
    )


def test_upgraded_backfill_resumes_its_saved_page_cursor(reg, client, fake, clock, monkeypatch):
    for i in range(5):
        fake.issue(f"HAI-{i}", t=T0 - 3600 + i, description="Decision: preserve source text.")
    with monkeypatch.context() as old:
        old.setattr(lin, "IMPORTER_VERSION", "2")
        old.setattr(lin, "extract_decisions", lambda text: [])
        importer(reg, client, clock).run(apply=True)
    clock.now += 7200
    fake.crash_after_pages = fake.pages_served + 1
    with pytest.raises(LinearError):
        importer(reg, client, clock).run(apply=True)
    assert importer(reg, client, clock).state("issues")["after_cursor"] == "c2"
    fake.crash_after_pages = None
    fake.requests.clear()
    importer(reg, client, clock).run(apply=True)
    assert fake.requests[0]["variables"]["after"] == "c2"
    assert len(_decisions(reg)) == 5


# ── documents as records, every relation, reconciliation sweeps (HAI-14727) ──


def doc(reg, did: str) -> dict:
    obj = reg.by_source("linear", did)
    assert obj is not None and obj["kind"] == "document"
    return obj


def ticket_docs(reg, key: str) -> list[str]:
    ctx = reg.work_context(reg.work_by_ticket(key, rp.reader())["id"], rp.reader())
    return [d["source_id"] for d in ctx["documents"]]


def tombstones(reg) -> list[str]:
    return [
        r[0]
        for r in reg.db.execute(
            "SELECT source_id FROM registry_source_revisions "
            "WHERE source_type = 'linear_document' AND availability = 'deleted'"
        )
    ]


def wrote(result: dict) -> int:
    totals = result.get("totals") or {}
    return sum(totals.get(k, 0) for k in ("created", "updated", "relinked", "retired"))


def fail_requests(fake: FakeLinear, monkeypatch, when) -> None:
    """Fail every request ``when(op, variables)`` matches, as a dropped connection."""
    original = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if when(operation(body), body["variables"]):
            fake.requests.append(body)
            raise httpx.ConnectError("linear went away")
        return original(request)

    monkeypatch.setattr(fake, "handler", handler)


def due(clock: Clock) -> None:
    clock.now += lin.SWEEP_INTERVAL_SECONDS + 1


def test_an_issue_with_120_relations_imports_every_one(reg, client, fake, clock, monkeypatch):
    monkeypatch.setattr(lin, "PAGE_SIZE", 50)
    fake.issue("HAI-0", t=T0 - 100)
    for i in range(1, 121):
        fake.issue(f"HAI-{i}", t=T0 - 200)
    fake.relate("HAI-0", [f"HAI-{i}" for i in range(1, 121)])

    out = importer(reg, client, clock).run(apply=True)

    assert out["issues"]["totals"]["relations_paged"] == 1
    ctx = reg.work_context(reg.work_by_ticket("HAI-0", rp.reader())["id"], rp.reader())
    assert len(ctx["dependencies"]["relates"]) == 120
    pages = [
        r["variables"]["after"] for r in fake.requests if operation(r) == "RegistryIssueRelations"
    ]
    assert pages == ["r50", "r100"]


def test_a_failed_relation_page_writes_no_truncated_set(reg, client, fake, clock, monkeypatch):
    for i in range(61):
        fake.issue(f"HAI-{i}", t=T0 - 200)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-0", t=T0 + 50, title="Now related to sixty")
    fake.relate("HAI-0", [f"HAI-{i}" for i in range(1, 61)])
    fail_requests(
        fake, monkeypatch, lambda op, v: op == "RegistryIssueRelations" and v["after"] == "r50"
    )

    out = imp.run(apply=True, incremental_only=True)

    assert out["issues"]["status"] == "incomplete"
    assert imp.state("issues")["watermark"] == T0
    work = reg.work_by_ticket("HAI-0", rp.reader())
    assert work["title"] == "HAI-0"  # the page holding HAI-0 was not written
    assert reg.relationships(work["id"]) == []
    assert out["document_reconcile"] == {"status": "skipped_after_stream_failure"}


def test_relation_sweep_mirrors_changes_linear_did_not_bump(reg, client, fake, clock):
    seed(fake)
    imp = importer(reg, client, clock, teams=None)
    assert imp.run(apply=True)["relation_reconcile"]["status"] == "complete"
    # HAI-3 now blocks HAI-4, not HAI-2, and HAI-2 moved under HAI-4; updatedAt unchanged.
    fake.issues["uuid-HAI-3"]["relations"] = {
        "pageInfo": {"hasNextPage": False},
        "nodes": [{"type": "blocks", "relatedIssue": {"id": "uuid-HAI-4"}}],
    }
    fake.issues["uuid-HAI-2"]["parent"] = {"id": "uuid-HAI-4"}

    clock.now = T0 + 600
    out = imp.run(apply=True, incremental_only=True)
    assert out["relation_reconcile"]["status"] == "not_due"
    hai2 = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    assert [o["ticket"] for o in hai2["dependencies"]["blocked_by"]] == ["HAI-3"]

    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["relation_reconcile"]["status"] == "complete"
    assert out["relation_reconcile"]["totals"]["relinked"] == 2
    hai2 = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    hai4 = reg.work_context(reg.work_by_ticket("HAI-4", rp.reader())["id"], rp.reader())
    assert hai2["dependencies"]["blocked_by"] == []
    assert hai2["dependencies"]["parent"]["ticket"] == "HAI-4"
    assert [o["ticket"] for o in hai4["dependencies"]["blocked_by"]] == ["HAI-3"]


def test_relation_changes_with_an_updated_issue_land_on_the_next_tick(reg, client, fake, clock):
    seed(fake)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-3", t=T0 + 90)  # relations removed, updatedAt bumped
    fake.relate("HAI-4", ["HAI-1"], rel_type="blocks")
    fake.issue(
        "HAI-4", t=T0 + 91, state="completed", _relations=fake.issues["uuid-HAI-4"]["_relations"]
    )

    imp.run(apply=True, incremental_only=True)

    hai1 = reg.work_context(reg.work_by_ticket("HAI-1", rp.reader())["id"], rp.reader())
    hai2 = reg.work_context(reg.work_by_ticket("HAI-2", rp.reader())["id"], rp.reader())
    assert hai2["dependencies"]["blocked_by"] == []
    assert [o["ticket"] for o in hai1["dependencies"]["blocked_by"]] == ["HAI-4"]


def test_relation_sweep_reads_only_manifest_teams(reg, client, fake, clock):
    seed(fake)
    fake.issue("SECRET-1", t=T0 - 5)
    importer(reg, client, clock, teams=None).run(apply=True)
    filters = [
        r["variables"]["filter"] for r in fake.requests if operation(r) == "RegistryIssueLinks"
    ]
    assert {json.dumps(f, sort_keys=True) for f in filters} == {
        json.dumps(lin._team_filter([t]), sort_keys=True) for t in ("HAI", "OPS")
    }
    assert reg.by_source("linear", "uuid-SECRET-1") is None


def test_a_narrowed_run_does_not_count_as_a_relation_pass(reg, client, fake, clock):
    seed(fake)
    out = importer(reg, client, clock, teams=("HAI",)).run(apply=True)
    assert out["relation_reconcile"] == {"status": "skipped_team_narrowed"}
    assert not [r for r in fake.requests if operation(r) == "RegistryIssueLinks"]


def test_a_document_is_a_linked_record_through_its_lifecycle(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50)
    fake.issue("HAI-2", t=T0 - 50)
    fake.document(
        "doc-1",
        "HAI-1",
        t=T0 - 10,
        title="Spec",
        content="Spec v1",
        team={"id": "team-HAI", "key": "HAI"},
        initiative={"id": "init-1"},
        parentDocument={"id": "doc-0"},
    )
    imp = importer(reg, client, clock)
    out = imp.run(apply=True)
    assert out["documents"]["totals"]["created"] == 1
    rec = doc(reg, "doc-1")
    assert (rec["title"], rec["body"], rec["status"], rec["sync_status"]) == (
        "Spec",
        "Spec v1",
        "recorded",
        "synced",
    )
    assert rec["source_refs"] == {
        "issue": "HAI-1",
        "issue_id": "uuid-HAI-1",
        "initiative_id": "init-1",
        "parent_document_id": "doc-0",
        "team_id": "team-HAI",
        "team_key": "HAI",
    }
    assert rec["source_created_at"] == T0 - 10
    assert ticket_docs(reg, "HAI-1") == ["doc-1"]

    def edit(t: float, **fields) -> dict:
        clock.now = t + 10
        base = {k: v for k, v in fake.documents["doc-1"].items() if k not in ("updatedAt",)}
        base.pop("id")
        base.pop("issue")
        issue = fields.pop("issue_key", "HAI-1")
        fake.document("doc-1", issue, t=t, **(base | fields))
        imp.run(apply=True, incremental_only=True)
        return doc(reg, "doc-1")

    assert edit(T0 + 100, content="Spec v2")["body"] == "Spec v2"
    edit(T0 + 200, issue_key="HAI-2")
    assert (ticket_docs(reg, "HAI-1"), ticket_docs(reg, "HAI-2")) == ([], ["doc-1"])
    rec = edit(T0 + 300, issue_key=None, project=project("proj-1", "HAI"))
    assert ticket_docs(reg, "HAI-2") == []
    assert (rec["source_refs"]["project_id"], rec["source_refs"]["project_name"]) == (
        "proj-1",
        "proj-1",
    )
    assert "issue_id" not in rec["source_refs"]
    rec = edit(T0 + 400, archivedAt=iso(T0 + 400))
    assert (rec["status"], rec["source_archived_at"]) == ("recorded", T0 + 400)
    rec = edit(T0 + 500, archivedAt=None)
    assert (rec["status"], rec["source_archived_at"]) == ("recorded", 0.0)
    rec = edit(T0 + 600, trashed=True)
    assert (rec["status"], rec["status_reason"]) == ("retired", "source_deleted")
    rec = edit(T0 + 700, trashed=False)
    assert (rec["status"], rec["status_reason"]) == ("recorded", "")
    assert tombstones(reg) == []


def test_a_hard_deleted_document_is_retired_with_a_tombstone(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50)
    fake.document("doc-1", "HAI-1", t=T0 - 10)
    fake.document("doc-2", None, t=T0 - 10)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    del fake.documents["doc-2"]

    clock.now = T0 + 600
    out = imp.run(apply=True, incremental_only=True)
    assert out["document_reconcile"]["status"] == "not_due"
    assert doc(reg, "doc-2")["status"] == "recorded"

    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["status"] == "complete"
    assert out["document_reconcile"]["totals"]["retired"] == 1
    assert (doc(reg, "doc-2")["status"], doc(reg, "doc-2")["status_reason"]) == (
        "retired",
        "source_deleted",
    )
    assert doc(reg, "doc-1")["status"] == "recorded"
    assert tombstones(reg) == ["doc-2"]


def test_a_document_absent_from_the_list_but_readable_by_id_is_not_deleted(
    reg, client, fake, clock
):
    fake.lists_hide_trashed = True
    fake.document("doc-1", None, t=T0 - 10)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    fake.document("doc-1", None, t=T0 + 50, trashed=True)  # gone from every list query
    clock.now = T0 + 100
    imp.run(apply=True, incremental_only=True)
    assert doc(reg, "doc-1")["status"] == "recorded"

    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["totals"]["updated"] == 1
    rec = doc(reg, "doc-1")
    assert (rec["status"], rec["status_reason"]) == ("retired", "source_deleted")
    assert tombstones(reg) == []


def test_an_unconfirmed_absence_retires_nothing(reg, client, fake, clock, monkeypatch):
    fake.document("doc-1", None, t=T0 - 10)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    del fake.documents["doc-1"]
    original = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if operation(json.loads(request.content)) == "RegistryDocument":
            return httpx.Response(200, json={"errors": [{"message": "Forbidden"}]})
        return original(request)

    monkeypatch.setattr(fake, "handler", handler)
    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["totals"]["absence_unconfirmed"] == 1
    assert doc(reg, "doc-1")["status"] == "recorded"
    assert tombstones(reg) == []


def test_a_mass_absence_retires_nothing_and_errors(reg, client, fake, clock, monkeypatch):
    monkeypatch.setattr(lin, "MASS_ABSENCE_FLOOR", 1)
    for i in range(3):
        fake.document(f"doc-{i}", None, t=T0 - 10)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    del fake.documents["doc-0"], fake.documents["doc-1"]

    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    sweep = out["document_reconcile"]
    assert sweep["status"] == "complete_with_errors"
    assert "none retired" in sweep["errors"][0]
    assert {doc(reg, f"doc-{i}")["status"] for i in range(3)} == {"recorded"}
    assert tombstones(reg) == []


def test_replaying_a_whole_sweep_writes_nothing(reg, client, fake, clock):
    seed_inventory(fake)
    fake.relate("HAI-4", ["HAI-1", "HAI-2"] + [f"OPS-{i}" for i in range(1, 60)])
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    before = snapshot(reg)
    revisions = reg.db.execute("SELECT COUNT(*) FROM registry_source_revisions")

    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["status"] == out["relation_reconcile"]["status"] == "complete"
    assert wrote(out["document_reconcile"]) == wrote(out["relation_reconcile"]) == 0
    assert out["relation_reconcile"]["totals"]["relations_paged"] == 1
    assert snapshot(reg) == before
    assert reg.db.execute("SELECT COUNT(*) FROM registry_source_revisions") == revisions


def test_a_sweep_interrupted_mid_pass_resumes_from_its_page(reg, client, fake, clock, monkeypatch):
    for i in range(5):
        fake.document(f"doc-{i}", None, t=T0 - 10, created=T0 - 100 + i)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    due(clock)
    with monkeypatch.context() as patch:
        fail_requests(fake, patch, lambda op, v: op == "RegistryDocumentIds" and v["after"] == "c2")
        out = imp.run(apply=True, incremental_only=True)
    assert out["document_reconcile"]["status"] == "incomplete"
    assert json.loads(imp.state("document_reconcile")["after_cursor"])["after"] == "c2"
    assert doc(reg, "doc-0")["status"] == "recorded"
    del fake.documents["doc-0"]  # after this pass already saw it on its first page

    fake.requests.clear()
    clock.now += 60
    out = imp.run(apply=True, incremental_only=True)

    sweeps = [
        r["variables"]["after"] for r in fake.requests if operation(r) == "RegistryDocumentIds"
    ]
    assert sweeps[0] == "c2"
    assert out["document_reconcile"]["status"] == "complete"
    # doc-0 was seen on the first page before it was deleted: this pass cannot prove it gone.
    assert doc(reg, "doc-0")["status"] == "recorded"
    due(clock)
    imp.run(apply=True, incremental_only=True)
    assert doc(reg, "doc-0")["status"] == "retired"


def test_a_rejected_sweep_cursor_restarts_without_retiring(reg, client, fake, clock):
    for i in range(3):
        fake.document(f"doc-{i}", None, t=T0 - 10)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    del fake.documents["doc-2"]
    st = imp.state("document_reconcile")
    imp._save(
        "document_reconcile",
        st | {"after_cursor": json.dumps({"phase": "enumerate", "after": "bad"})},
    )

    out = imp.run(apply=True, incremental_only=True)

    totals = out["document_reconcile"]["totals"]
    assert totals["walk_restarted"] == 1
    assert totals["retirement_skipped_restarted"] == 1
    assert doc(reg, "doc-2")["status"] == "recorded"
    due(clock)
    imp.run(apply=True, incremental_only=True)
    assert doc(reg, "doc-2")["status"] == "retired"


def test_sweep_writes_stay_inside_the_per_run_budget(reg, client, fake, clock, monkeypatch):
    for i in range(5):
        fake.document(f"doc-{i}", None, t=T0 - 1000, created=T0 - 2000 + i)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    forget_document_records(reg)
    monkeypatch.setattr(lin, "SWEEP_WRITE_BUDGET", 2)
    due(clock)

    statuses = []
    for _ in range(3):
        out = imp.run(apply=True, incremental_only=True)["document_reconcile"]
        assert wrote(out) <= 2
        statuses.append(out["status"])
        clock.now += 900

    assert statuses == ["in_progress", "in_progress", "complete"]
    assert {doc(reg, f"doc-{i}")["status"] for i in range(5)} == {"recorded"}


def forget_document_records(reg) -> None:
    """The state an importer before version 5 left: document evidence, no records."""
    reg.db.execute("DELETE FROM registry_relationships WHERE origin LIKE 'import:linear#doc-%'")
    reg.db.execute("DELETE FROM registry_documents")
    marks = ", ".join("?" for _ in lin.SWEEPS)
    reg.db.execute(f"DELETE FROM registry_sync_state WHERE stream IN ({marks})", lin.SWEEPS)


def test_upgrade_backfills_document_records_without_rewalking(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50)
    fake.document("doc-1", "HAI-1", t=T0 - 1000)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    forget_document_records(reg)
    reg.db.execute("UPDATE registry_import_runs SET importer_version = '4'")
    clock.now = T0 + 3600
    fake.requests.clear()

    out = imp.run(apply=True)

    walk = next(r for r in fake.requests if operation(r) == "RegistryIssues")
    assert lin.to_epoch(walk["variables"]["filter"]["and"][1]["updatedAt"]["gte"]) == (
        T0 - lin.WATERMARK_OVERLAP
    )
    assert out["document_reconcile"]["totals"]["created"] == 1
    assert ticket_docs(reg, "HAI-1") == ["doc-1"]


def test_a_document_on_an_issue_imported_later_links_on_the_sweep(reg, client, fake, clock):
    fake.document("doc-1", None, t=T0 - 1000)  # outside the walk's watermark overlap
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    # The document moves to an issue without its updatedAt changing.
    fake.issue("HAI-1", t=T0 + 50)
    fake.issue("HAI-2", t=T0 + 50)
    move_document(fake, "doc-1", "HAI-1")
    clock.now = T0 + 100
    imp.run(apply=True, incremental_only=True)
    assert ticket_docs(reg, "HAI-1") == []

    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["totals"]["updated"] == 1
    assert ticket_docs(reg, "HAI-1") == ["doc-1"]
    refs = doc(reg, "doc-1")["source_refs"]
    assert (refs["issue_id"], refs["issue"]) == ("uuid-HAI-1", "HAI-1")

    # Moved again, still without an updatedAt bump: refs and link follow together.
    move_document(fake, "doc-1", "HAI-2")
    due(clock)
    imp.run(apply=True, incremental_only=True)

    refs = doc(reg, "doc-1")["source_refs"]
    assert (refs["issue_id"], refs["issue"]) == ("uuid-HAI-2", "HAI-2")
    assert ticket_docs(reg, "HAI-1") == []
    assert ticket_docs(reg, "HAI-2") == ["doc-1"]
    assert doc(reg, "doc-1")["source_version"] == lin.version(iso(T0 - 1000))


def move_document(fake: FakeLinear, did: str, key: str) -> None:
    issue = fake.issues[f"uuid-{key}"]
    fake.documents[did]["issue"] = {
        "id": issue["id"],
        "identifier": key,
        "team": issue["team"],
    }


def test_an_empty_document_answer_does_not_confirm_a_deletion(
    reg, client, fake, clock, monkeypatch
):
    fake.document("doc-1", None, t=T0 - 10)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    del fake.documents["doc-1"]
    original = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if operation(json.loads(request.content)) == "RegistryDocument":
            return httpx.Response(200, json={"data": {"document": None}})
        return original(request)

    monkeypatch.setattr(fake, "handler", handler)
    due(clock)
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["status"] == "complete"
    assert out["document_reconcile"]["totals"]["absence_unconfirmed"] == 1
    assert doc(reg, "doc-1")["status"] == "recorded"
    assert tombstones(reg) == []


def test_confirming_absences_stops_at_the_time_budget_and_resumes(
    reg, client, fake, clock, monkeypatch
):
    for i in range(3):
        fake.document(f"doc-{i}", None, t=T0 - 1000)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    for i in range(3):
        del fake.documents[f"doc-{i}"]
    original = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if operation(json.loads(request.content)) == "RegistryDocument":
            clock.now += lin.SWEEP_TIME_BUDGET_SECONDS + 1  # this read spends the budget
        return original(request)

    monkeypatch.setattr(fake, "handler", handler)
    due(clock)
    fake.requests.clear()
    out = imp.run(apply=True, incremental_only=True)

    assert out["document_reconcile"]["status"] == "in_progress"
    asked = [r["variables"]["id"] for r in fake.requests if operation(r) == "RegistryDocument"]
    assert asked == ["doc-0"]
    assert {doc(reg, f"doc-{i}")["status"] for i in range(3)} == {"recorded"}

    statuses = []
    for _ in range(4):
        statuses.append(imp.run(apply=True, incremental_only=True)["document_reconcile"])
        if statuses[-1]["status"] == "complete":
            break
    asked = [r["variables"]["id"] for r in fake.requests if operation(r) == "RegistryDocument"]
    assert asked == ["doc-0", "doc-1", "doc-2"]  # no id asked twice
    assert statuses[-1]["status"] == "complete"
    assert {doc(reg, f"doc-{i}")["status"] for i in range(3)} == {"retired"}
    assert sorted(tombstones(reg)) == ["doc-0", "doc-1", "doc-2"]


def test_confirming_absences_stays_inside_the_write_budget(reg, client, fake, clock, monkeypatch):
    fake.lists_hide_trashed = True
    for i in range(5):
        fake.document(f"doc-{i}", None, t=T0 - 1000)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    for i in range(5):  # trashed: gone from every list, still readable by id
        fake.document(f"doc-{i}", None, t=T0 - 500, trashed=True)
    monkeypatch.setattr(lin, "SWEEP_WRITE_BUDGET", 2)
    due(clock)
    fake.requests.clear()

    statuses = []
    for _ in range(4):
        out = imp.run(apply=True, incremental_only=True)["document_reconcile"]
        assert wrote(out) <= 2
        statuses.append(out["status"])
        clock.now += 900

    assert statuses[:3] == ["in_progress", "in_progress", "complete"]
    assert {doc(reg, f"doc-{i}")["status_reason"] for i in range(5)} == {"source_deleted"}
    asked = [r["variables"]["id"] for r in fake.requests if operation(r) == "RegistryDocument"]
    assert sorted(asked) == [f"doc-{i}" for i in range(5)]
    assert tombstones(reg) == []


def test_a_mass_absence_stops_reading_by_id(reg, client, fake, clock, monkeypatch):
    monkeypatch.setattr(lin, "MASS_ABSENCE_FLOOR", 2)
    for i in range(10):
        fake.document(f"doc-{i}", None, t=T0 - 1000)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    fake.documents.clear()
    due(clock)
    fake.requests.clear()

    out = imp.run(apply=True, incremental_only=True)["document_reconcile"]

    assert out["status"] == "complete_with_errors"
    assert "none retired" in out["errors"][0]
    assert sum(operation(r) == "RegistryDocument" for r in fake.requests) == 3
    assert tombstones(reg) == []


def test_a_relation_page_without_a_cursor_writes_no_truncated_set(
    reg, client, fake, clock, monkeypatch
):
    for i in range(121):
        fake.issue(f"HAI-{i}", t=T0 - 200)
    imp = importer(reg, client, clock)
    imp.run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-0", t=T0 + 50, title="Now related to many")
    fake.relate("HAI-0", [f"HAI-{i}" for i in range(1, 121)])
    original = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if operation(json.loads(request.content)) == "RegistryIssueRelations":
            body = response.json()
            body["data"]["issue"]["relations"]["pageInfo"]["endCursor"] = None
            return httpx.Response(200, json=body)
        return response

    monkeypatch.setattr(fake, "handler", handler)
    out = imp.run(apply=True, incremental_only=True)

    assert out["issues"]["status"] == "incomplete"
    assert imp.state("issues")["watermark"] == T0
    work = reg.work_by_ticket("HAI-0", rp.reader())
    assert work["title"] == "HAI-0"
    assert reg.relationships(work["id"]) == []


def test_an_issue_with_a_refused_link_still_gains_new_links(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 1000)  # outside the walk's watermark overlap
    fake.issue("HAI-3", t=T0 - 1000)
    fake.relate("HAI-3", ["HAI-3"])  # a self-link the registry refuses
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    hai3 = reg.by_source("linear", "uuid-HAI-3")
    assert hai3["sync_status"] == "error"
    # Linear adds HAI-3 relates HAI-1 without bumping HAI-3.
    fake.relate("HAI-3", ["HAI-3", "HAI-1"])

    due(clock)
    out = imp.run(apply=True, incremental_only=True)["relation_reconcile"]

    assert out["totals"]["relinked"] == 1
    ctx = reg.work_context(hai3["id"], rp.reader())
    assert "HAI-1" in [o["ticket"] for o in ctx["dependencies"]["relates"]]
    # Re-refusing the same link is a check, not a write.
    due(clock)
    again = imp.run(apply=True, incremental_only=True)["relation_reconcile"]
    assert wrote(again) == 0
    assert again["totals"]["unchanged"] >= 1


def test_dry_run_reports_due_sweeps_and_writes_nothing(reg, client, fake, clock):
    seed_inventory(fake)
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    before = snapshot(reg)
    due(clock)
    out = imp.run(apply=False)
    assert out["document_reconcile"] == {"status": "due", "in_progress": False}
    assert snapshot(reg) == before


async def test_documents_are_import_only(reg):
    with pytest.raises(RegistryError, match="kind must be one of"):
        await reg.put_object({"kind": "document", "title": "Spec", "scope": "org"}, HUMAN)


def test_every_query_is_read_only():
    from mira.registry.imports import assert_read_only_graphql

    for document in lin.QUERIES:
        assert_read_only_graphql(document)
        assert "mutation" not in document.lower()


def test_a_status_only_repair_counts_as_a_relink(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 1000)  # outside the walk's watermark overlap
    fake.issue("HAI-3", t=T0 - 1000)
    fake.relate("HAI-3", ["HAI-1"])
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    hai3 = reg.by_source("linear", "uuid-HAI-3")
    # Links already right, status stale (as a refused target later removed leaves it).
    reg.db.execute("UPDATE registry_work SET sync_status = 'error' WHERE id = ?", (hai3["id"],))

    due(clock)
    out = imp.run(apply=True, incremental_only=True)["relation_reconcile"]

    assert out["totals"]["relinked"] == 1
    assert wrote(out) == 1
    assert reg.get(hai3["id"])["sync_status"] == "synced"


# ── priority, due date and status name (HAI-14791) ──────────────────────


def plan_fields(reg: Registry, ticket: str) -> tuple:
    work = reg.work_by_ticket(ticket, rp.reader())
    return (work["priority"], work["priority_label"], work["due_date"], work["status_name"])


def seed_planned(fake: FakeLinear) -> None:
    seed(fake)
    fake.issues["uuid-HAI-2"].update(
        priority=1,
        priorityLabel="Urgent",
        dueDate="2026-12-01",
        state={"type": "started", "name": "In Review"},
    )
    fake.issues["uuid-HAI-4"].update(
        priority=4, priorityLabel="Low", state={"type": "completed", "name": "Done"}
    )


async def test_import_keeps_priority_due_date_and_status_name(reg, client, fake, clock):
    from mira.registry.mcp import call_tool

    seed_planned(fake)
    importer(reg, client, clock).run(apply=True)
    assert plan_fields(reg, "HAI-2") == (1, "Urgent", "2026-12-01", "In Review")
    assert plan_fields(reg, "HAI-4") == (4, "Low", "", "Done")
    assert plan_fields(reg, "HAI-1") == (0, "", "", "Todo")
    assert reg.work_by_ticket("HAI-2", rp.reader())["delivery_state"] == "active"
    # get_context by ticket returns them on its work.
    reader = Actor("agent", rp.READER_SUB)
    ctx = await call_tool("get_context", {"ticket": "HAI-2"}, reader)
    work = ctx["work"]
    assert (work["priority"], work["priority_label"]) == (1, "Urgent")
    assert (work["due_date"], work["status_name"]) == ("2026-12-01", "In Review")

    # A newer Linear version carries a changed status, priority and due date.
    clock.now = T0 + 100
    fake.issues["uuid-HAI-2"].update(
        updatedAt=iso(T0 + 90),
        priority=3,
        priorityLabel="Medium",
        dueDate=None,
        state={"type": "started", "name": "In Progress"},
    )
    importer(reg, client, clock).run(apply=True)
    assert plan_fields(reg, "HAI-2") == (3, "Medium", "", "In Progress")


async def test_registry_edits_of_linear_planning_fields_are_refused(reg, client, fake, clock):
    seed_planned(fake)
    importer(reg, client, clock).run(apply=True)
    work = reg.work_by_ticket("HAI-2", rp.reader())
    for field, value in (
        ("priority", 4),
        ("priority_label", "Low"),
        ("due_date", "2027-01-01"),
        ("status_name", "Done"),
    ):
        with pytest.raises(RegistryError, match=f"Linear is authoritative for {field}"):
            reg.update_work(work["id"], {field: value}, HUMAN, rp.reader())
    assert plan_fields(reg, "HAI-2") == (1, "Urgent", "2026-12-01", "In Review")


async def test_planning_fields_are_not_caller_fields(reg):
    work = await reg.put_work(
        {
            "title": "Local",
            "scope": "org",
            "priority": 1,
            "status_name": "In Review",
            "ticket": "LOC-1",
        },
        HUMAN,
    )
    assert (work["priority"], work["status_name"]) == (0, "")
    updated = reg.update_work(work["id"], {"priority": 2, "due_date": "2027-01-01"}, HUMAN)
    assert (updated["priority"], updated["due_date"]) == (0, "")


def blank_plan_fields(reg: Registry) -> None:
    """Rows as importer 5 left them: imported before migration 008 existed."""
    reg.db.execute(
        "UPDATE registry_work SET priority = 0, priority_label = '', due_date = '', "
        "status_name = ''"
    )


def test_fill_waits_for_the_first_issue_walk(reg, client, fake, clock):
    seed_planned(fake)
    out = importer(reg, client, clock, teams=None).fill_work_fields(apply=True)
    assert out["status"] == "waiting_for_backfill"
    assert not fake.requests


def test_fill_needs_every_manifest_team(reg, client, fake, clock):
    with pytest.raises(LinearError, match="omit --team"):
        importer(reg, client, clock).fill_work_fields(apply=True)
    assert not fake.requests


def test_fill_writes_only_the_planning_fields_once(reg, client, fake, clock, monkeypatch):
    seed_planned(fake)
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    blank_plan_fields(reg)
    before = {o["id"]: o for o in reg._select_all()}
    decisions = _decisions(reg)
    fake.requests.clear()

    # A dry run only reports; it reads nothing from Linear.
    assert imp.fill_work_fields()["status"] == "not_started"
    assert not fake.requests

    # The fill makes no AI calls: it never extracts or materializes decisions.
    def no_extraction(*args, **kwargs):
        raise AssertionError("the work-field fill must not extract decisions")

    monkeypatch.setattr(lin, "extract_decisions", no_extraction)
    monkeypatch.setattr(lin, "materialize", no_extraction)
    clock.now = T0 + 500
    out = imp.fill_work_fields(apply=True)
    assert out["status"] == "complete"
    assert out["totals"]["read"] == 5
    assert out["totals"]["updated"] == 5
    assert {operation(r) for r in fake.requests} == {"RegistryIssueWorkFields"}
    assert plan_fields(reg, "HAI-2") == (1, "Urgent", "2026-12-01", "In Review")
    assert plan_fields(reg, "OPS-1") == (0, "", "", "Todo")
    assert _decisions(reg) == decisions
    plan = ("priority", "priority_label", "due_date", "status_name")
    for obj in reg._select_all():
        old = before[obj["id"]]
        assert {k: v for k, v in obj.items() if k not in plan} == {
            k: v for k, v in old.items() if k not in plan
        }
    assert not reg.db.execute(
        "SELECT stream FROM registry_sync_state WHERE stream = 'incremental_lease'"
    )

    # A completed pass is never repeated.
    fake.requests.clear()
    again = imp.fill_work_fields(apply=True)
    assert again == {
        "apply": True,
        "corpus_id": again["corpus_id"],
        "status": "complete",
        "completed_pass_started_at": out["completed_pass_started_at"],
    }
    assert not fake.requests


def test_fill_leaves_a_newer_ticket_to_the_walk(reg, client, fake, clock):
    seed_planned(fake)
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    blank_plan_fields(reg)
    # Linear moved on after the walk: the fill does not write a half-new record.
    fake.issues["uuid-HAI-2"].update(updatedAt=iso(T0 + 50), title="Renamed")
    out = imp.fill_work_fields(apply=True)
    assert out["totals"]["newer_in_source"] == 1
    assert plan_fields(reg, "HAI-2") == (0, "", "", "")
    assert reg.work_by_ticket("HAI-2", rp.reader())["title"] != "Renamed"
    clock.now = T0 + 100
    imp.run(apply=True)
    assert plan_fields(reg, "HAI-2") == (1, "Urgent", "2026-12-01", "In Review")


def test_fill_resumes_after_a_crash(reg, client, fake, clock):
    seed_planned(fake)
    for i in range(5, 10):
        fake.issue(f"HAI-{i}", t=T0 - 15 + i, priority=2, priorityLabel="High")
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    blank_plan_fields(reg)

    fake.crash_after_pages = fake.pages_served + 2
    with pytest.raises(LinearError):
        imp.fill_work_fields(apply=True)
    assert imp.fill_work_fields()["status"] == "in_progress"
    progress = json.loads(imp.state(lin.WORK_FIELDS_FILL)["after_cursor"])
    assert (progress["team_index"], progress["after"]) == (0, "c4")
    assert not reg.db.execute(
        "SELECT stream FROM registry_sync_state WHERE stream = 'incremental_lease'"
    )

    fake.crash_after_pages = None
    fake.requests.clear()
    out = imp.fill_work_fields(apply=True)
    assert out["status"] == "complete"
    assert fake.requests[0]["variables"]["after"] == "c4"
    assert all(plan_fields(reg, f"HAI-{i}")[:2] == (2, "High") for i in range(5, 10))
    assert plan_fields(reg, "HAI-2") == (1, "Urgent", "2026-12-01", "In Review")


def test_fill_waits_for_a_running_import(reg, client, fake, clock):
    seed_planned(fake)
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    fake.requests.clear()
    assert imp._claim_incremental_lease()
    with pytest.raises(LinearError, match="already running"):
        imp.fill_work_fields(apply=True)
    assert not fake.requests


def test_fill_runs_only_on_the_operator_flag(reg, client, fake, clock, monkeypatch):
    seed_planned(fake)
    imp = importer(reg, client, clock, teams=None)
    imp.run(apply=True)
    blank_plan_fields(reg)
    clock.now += lin.SWEEP_INTERVAL_SECONDS
    out = imp.run(apply=True)
    imp.run(apply=True, incremental_only=True)
    assert lin.WORK_FIELDS_FILL not in out
    assert plan_fields(reg, "HAI-4") == (0, "", "", "")

    seen: list = []
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setattr(lin.LinearClient, "from_env", classmethod(lambda cls: client))
    monkeypatch.setattr(
        lin.LinearImporter, "fill_work_fields", lambda self, apply: seen.append(apply) or {}
    )
    lin.main(["import", "--fill-work-fields"])
    lin.main(["import", "--fill-work-fields", "--apply"])
    assert seen == [False, True]
    with pytest.raises(SystemExit):
        lin.main(["import", "--fill-work-fields", "--incremental-only"])
    with pytest.raises(SystemExit):
        lin.main(["inventory", "--fill-work-fields"])


# ── authorship follows the record's own text and account ────────────────

AGENT_STAMP = "Kory Code provenance: agent-authored, not human-approved. Authority: the plan."
BOT_NOTE = (
    "\U0001f916 Bot note: reopened by the coordinator. We decided the import blocks the proof."
)


def _work(reg, key: str) -> dict:
    return reg.work_by_ticket(key, rp.reader())


def _author(work: dict) -> tuple:
    return (work["status"], work["status_reason"], work["author_kind"], work["authority_tier"])


def test_an_agent_stamped_ticket_is_an_agent_proposal_and_a_person_s_ticket_is_theirs(
    reg, client, fake, clock
):
    fake.issue("HAI-1", t=T0 - 50, description=AGENT_STAMP + "\n\nReplay every case.")
    fake.issue("HAI-2", t=T0 - 40, description="Fix the scorecard header.")
    fake.issue("HAI-3", t=T0 - 30, description="Synced from an integration.", creator=None)
    importer(reg, client, clock).run(apply=True)
    assert _author(_work(reg, "HAI-1")) == ("recorded", "", "agent", "agent_authored")
    assert _work(reg, "HAI-1")["author"] == ""
    assert _work(reg, "HAI-1")["decided_by"] == lin.IMPORT_ACTOR.sub
    assert _author(_work(reg, "HAI-2")) == ("recorded", "", "human", "explicit_human")
    assert _work(reg, "HAI-2")["author"] == "zane@example.com"
    # No person's account behind it: never a human record.
    assert _author(_work(reg, "HAI-3")) == ("recorded", "", "agent", "agent_authored")
    assert _work(reg, "HAI-3")["author"] == ""


def test_a_proposed_agent_ticket_is_still_readable_with_its_comments_and_links(
    reg, client, fake, clock
):
    fake.issue("HAI-1", t=T0 - 60, description="Parent.")
    fake.issue(
        "HAI-2",
        t=T0 - 50,
        description=AGENT_STAMP + "\n\nChild work.",
        parent={"id": "uuid-HAI-1"},
    )
    fake.comment("cm-1", "HAI-2", "Looks right.", t=T0 - 40)
    importer(reg, client, clock).run(apply=True)
    work = _work(reg, "HAI-2")
    assert (work["status"], work["author_kind"]) == ("recorded", "agent")
    ctx = reg.work_context(work["id"], rp.reader())
    assert ctx["work"]["body"].startswith(AGENT_STAMP)
    assert ctx["dependencies"]["parent"]["ticket"] == "HAI-1"
    assert [c["body"] for c in reg.comments_for(work)] == ["Looks right."]


def test_the_label_follows_the_ticket_when_the_stamp_is_added_or_removed(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="Fix the scorecard header.")
    importer(reg, client, clock).run(apply=True)
    assert _author(_work(reg, "HAI-1"))[:3] == ("recorded", "", "human")

    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description=AGENT_STAMP + "\n\nRewritten by an agent.")
    importer(reg, client, clock).run(apply=True)
    assert _author(_work(reg, "HAI-1"))[:3] == ("recorded", "", "agent")

    clock.now = T0 + 200
    fake.issue("HAI-1", t=T0 + 190, description="The owner rewrote it by hand.")
    importer(reg, client, clock).run(apply=True)
    assert _author(_work(reg, "HAI-1"))[:3] == ("recorded", "", "human")


def test_a_trashed_agent_ticket_retires_and_comes_back_as_a_proposal(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description=AGENT_STAMP)
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description=AGENT_STAMP, trashed=True)
    importer(reg, client, clock).run(apply=True)
    assert _author(_work(reg, "HAI-1"))[:2] == ("retired", "source_deleted")
    clock.now = T0 + 200
    fake.issue("HAI-1", t=T0 + 190, description=AGENT_STAMP)
    importer(reg, client, clock).run(apply=True)
    assert _author(_work(reg, "HAI-1"))[:3] == ("recorded", "", "agent")


def test_a_status_a_person_set_on_an_agent_ticket_is_not_undone_by_import(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description=AGENT_STAMP)
    importer(reg, client, clock).run(apply=True)
    work = _work(reg, "HAI-1")
    reg.confirm(work["id"], HUMAN, rp.reader())
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description=AGENT_STAMP + "\n\nEdited.")
    importer(reg, client, clock).run(apply=True)
    work = _work(reg, "HAI-1")
    # A person made it theirs; a later agent edit does not take it back.
    assert (work["status"], work["author_kind"]) == ("recorded", "human")


def test_a_bot_note_comment_is_served_as_agent_and_its_decision_is_a_agent_authored(
    reg, client, fake, clock
):
    fake.issue("HAI-1", t=T0 - 50, description="Ticket.")
    fake.comment("cm-bot", "HAI-1", BOT_NOTE, t=T0 - 40)
    fake.comment("cm-own", "HAI-1", "We decided the refresher works from demand rows.", t=T0 - 30)
    importer(reg, client, clock).run(apply=True)
    authors = {
        c["source_id"]: (c["author_kind"], c["author"])
        for c in reg.comments_for(_work(reg, "HAI-1"))
    }
    assert authors == {"cm-bot": ("agent", ""), "cm-own": ("human", "zane@example.com")}
    decisions = {
        d["body"]: (d["status"], d["author_kind"], d["authority_tier"])
        for d in reg._select("source_system = 'linear'", kind="decision")
    }
    assert decisions["We decided the import blocks the proof."] == (
        "recorded",
        "agent",
        "agent_authored",
    )
    assert decisions["We decided the refresher works from demand rows."] == (
        "recorded",
        "human",
        "explicit_human",
    )


def test_an_agent_ticket_from_a_person_s_account_names_whose_agent_it_was(reg, client, fake, clock):
    """HAI-15301: the person whose account posted agent text is that agent's owner."""
    from mira.registry.provenance import ProvenanceStore

    fake.issue("HAI-1", t=T0 - 50, description=AGENT_STAMP + "\n\nReplay every case.")
    fake.issue("HAI-2", t=T0 - 45, description="Fix the scorecard header.")
    # An integration's own account: no person stands behind it.
    fake.issue("HAI-3", t=T0 - 40, description=AGENT_STAMP, creator=None)
    # The text names its invoker, so the account does not.
    fake.issue(
        "HAI-4",
        t=T0 - 35,
        description=AGENT_STAMP + "\n\nInvoked-by: Sam Rivera",
    )
    fake.comment("cm-bot", "HAI-1", BOT_NOTE, t=T0 - 30)
    fake.comment("cm-own", "HAI-1", "Looks right to me.", t=T0 - 20)
    importer(reg, client, clock).run(apply=True)
    store = ProvenanceStore(reg)
    works = [_work(reg, key) for key in ("HAI-1", "HAI-2", "HAI-3", "HAI-4")]
    owners = {
        w["ticket"]: summary["owner"]
        for w in works
        for summary in [store.agent_summaries([w], rp.reader())[w["id"]]]
    }
    assert owners == {
        "HAI-1": "zane@example.com",
        "HAI-2": None,
        "HAI-3": None,
        "HAI-4": "Sam Rivera",
    }
    comments = store.source_summaries([("linear", "cm-bot"), ("linear", "cm-own")], rp.reader())
    assert comments[("linear", "cm-bot")]["owner"] == "zane@example.com"
    assert comments[("linear", "cm-own")]["owner"] is None
    # A reader outside the corpus learns nothing.
    assert store.source_summaries([("linear", "cm-bot")], None)[("linear", "cm-bot")] == {
        "owner": None,
        "agent": None,
        "where": None,
    }


def test_an_agent_authored_document_is_a_proposal(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="Ticket.")
    fake.document("doc-agent", "HAI-1", t=T0 - 40, content=AGENT_STAMP + "\n\nSpec.")
    fake.document("doc-own", "HAI-1", t=T0 - 30, content="Spec written by a person.")
    importer(reg, client, clock).run(apply=True)
    docs = {
        d["source_id"]: (d["status"], d["author_kind"])
        for d in reg._select("source_system = 'linear'", kind="document")
    }
    assert docs == {"doc-agent": ("recorded", "agent"), "doc-own": ("recorded", "human")}


# ── extracted records follow the latest text ────────────────────────────


def _decision_states(reg) -> dict[str, tuple[str, str]]:
    return {
        o["body"]: (o["status"], o["status_reason"])
        for o in reg._select_all()
        if o["kind"] == "decision"
    }


def test_a_passage_edited_out_is_retired_and_a_kept_passage_is_not(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="We decided v1.\n\nWe decided to keep the cap.")
    fake.comment("cm-1", "HAI-1", "We decided the refresher reads demand rows.", t=T0 - 40)
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description="We decided v2.\n\nWe decided to keep the cap.")
    fake.comment("cm-1", "HAI-1", "Withdrawn.", t=T0 + 95)
    importer(reg, client, clock).run(apply=True)
    assert _decision_states(reg) == {
        "We decided v1.": ("retired", "source_retired"),
        "We decided v2.": ("recorded", ""),
        "We decided to keep the cap.": ("recorded", ""),
        "We decided the refresher reads demand rows.": ("retired", "source_retired"),
    }
    # The retired text is not served as a live decision.
    page = reg.live_set("decided", access=rp.reader())
    live = {g["representative"]["title"] for g in page["groups"]}
    assert "We decided v2." in live and "We decided v1." not in live
    assert "We decided v1." in {h["title"] for h in page["history"]}


def test_a_passage_that_returns_gets_back_the_status_it_held(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="We decided v1.\n\nWe decided to keep the cap.")
    importer(reg, client, clock).run(apply=True)
    ids = {o["body"]: o["id"] for o in reg._select_all() if o["kind"] == "decision"}
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description="Rewritten.")
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("retired", "source_retired")}
    clock.now = T0 + 200
    fake.issue("HAI-1", t=T0 + 190, description="We decided v1.\n\nWe decided to keep the cap.")
    importer(reg, client, clock).run(apply=True)
    assert _decision_states(reg) == {
        "We decided v1.": ("recorded", ""),
        "We decided to keep the cap.": ("recorded", ""),
    }


def test_a_still_present_passage_survives_without_new_extraction(
    reg, client, fake, clock, monkeypatch
):
    fake.issue("HAI-1", t=T0 - 50, description="We decided to keep the cap.")
    importer(reg, client, clock).run(apply=True)
    monkeypatch.setattr(lin, "extract_decisions", lambda text: [])
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description="Updated header.\n\nWe decided to keep the cap.")
    importer(reg, client, clock).run(apply=True)
    assert _decision_states(reg) == {"We decided to keep the cap.": ("recorded", "")}


def test_a_record_a_person_rejected_keeps_its_state_through_edits(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="We decided v1.")
    importer(reg, client, clock).run(apply=True)
    [decision] = [o for o in reg._select_all() if o["kind"] == "decision"]
    reg.retire(decision["id"], HUMAN, rp.page_admin(rp.reader()), reason="wrong")
    clock.now = T0 + 100
    fake.issue("HAI-1", t=T0 + 90, description="Rewritten.")
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 200
    fake.issue("HAI-1", t=T0 + 190, description="We decided v1.")
    importer(reg, client, clock).run(apply=True)
    assert _decision_states(reg) == {"We decided v1.": ("retired", "wrong")}


def test_a_canceled_ticket_withdraws_its_text_and_reopening_restores_it(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="We decided to build the importer.")
    fake.comment("cm-1", "HAI-1", "We decided to page by cursor.", t=T0 - 40)
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("recorded", "")}
    # Only the ticket changes: Linear does not touch its comments.
    clock.now = T0 + 100
    fake.issue(
        "HAI-1", t=T0 + 90, description="We decided to build the importer.", state="canceled"
    )
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("retired", "source_retired")}
    # A comment written on the canceled ticket is not a live decision either.
    clock.now = T0 + 200
    fake.comment("cm-2", "HAI-1", "We decided to drop the importer.", t=T0 + 190)
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("retired", "source_retired")}
    clock.now = T0 + 300
    fake.issue(
        "HAI-1", t=T0 + 290, description="We decided to build the importer.", state="started"
    )
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("recorded", "")}


def test_an_archived_ticket_withdraws_its_text_until_unarchived(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="We decided to build the importer.")
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 100
    fake.issue(
        "HAI-1",
        t=T0 + 90,
        description="We decided to build the importer.",
        state="completed",
        archivedAt=iso(T0 + 90),
    )
    importer(reg, client, clock).run(apply=True)
    clock.now = T0 + 200
    fake.comment("cm-1", "HAI-1", "We decided to page by cursor.", t=T0 + 190)
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("retired", "source_retired")}
    clock.now = T0 + 300
    fake.issue(
        "HAI-1", t=T0 + 290, description="We decided to build the importer.", state="completed"
    )
    importer(reg, client, clock).run(apply=True)
    assert set(_decision_states(reg).values()) == {("recorded", "")}


def test_a_deleted_comment_gets_a_deletion_record_and_its_decision_is_retired(
    reg, client, fake, clock
):
    fake.issue("HAI-1", t=T0 - 50, description="Build the importer.")
    fake.comment("cm-1", "HAI-1", "We decided to page by cursor.", t=T0 - 40)
    fake.comment("cm-2", "HAI-1", "We decided to keep revisions.", t=T0 - 30)

    def sync() -> dict:
        return LinearImporter(reg, client, access=rp.operator(), clock=clock).run(apply=True)

    sync()
    work = _work(reg, "HAI-1")
    assert len(reg.comments_for(work)) == 2
    del fake.comments["cm-1"]  # deleted in Linear: no walk returns it again
    clock.now += lin.SWEEP_INTERVAL_SECONDS
    out = sync()
    assert out["comment_reconcile"]["status"] == "complete"
    assert out["comment_reconcile"]["totals"]["retired"] == 1
    assert _decision_states(reg) == {
        "We decided to page by cursor.": ("retired", "source_retired"),
        "We decided to keep revisions.": ("recorded", ""),
    }
    assert [c["source_id"] for c in reg.comments_for(work)] == ["cm-2"]
    assert reg.db.execute(
        "SELECT availability FROM registry_source_revisions WHERE source_id = 'cm-1' "
        "ORDER BY observed_at DESC LIMIT 1"
    ) == [("deleted",)]
    # The next pass finds nothing more to do.
    clock.now += lin.SWEEP_INTERVAL_SECONDS
    assert "retired" not in sync()["comment_reconcile"]["totals"]


def test_a_comment_linear_still_returns_by_id_is_never_deleted(reg, client, fake, clock):
    fake.issue("HAI-1", t=T0 - 50, description="Build the importer.")
    fake.comment("cm-1", "HAI-1", "We decided to page by cursor.", t=T0 - 40)

    def sync() -> dict:
        return LinearImporter(reg, client, access=rp.operator(), clock=clock).run(apply=True)

    sync()
    # The list leaves it out, but Linear still returns it by id.
    hidden = fake.comments.pop("cm-1")
    real = fake.handler

    def handler(request):
        by_id = b"RegistryComment(" in request.content
        if by_id:
            fake.comments["cm-1"] = hidden
        try:
            return real(request)
        finally:
            fake.comments.pop("cm-1", None)

    fake.handler = handler
    clock.now += lin.SWEEP_INTERVAL_SECONDS
    out = sync()
    assert out["comment_reconcile"]["totals"]["absence_unconfirmed"] == 1
    assert _decision_states(reg) == {"We decided to page by cursor.": ("recorded", "")}


# ── the Work page (HAI-15353) ───────────────────────────────────────────


def _dashboard(account_id: int):
    """The registry API as the Work page calls it, signed in as dashboard ``account_id``."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type(
            "U", (), {"id": account_id, "username": f"user-{account_id}", "is_admin": True}
        )()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_synced_issues_appear_on_the_work_page_for_a_policy_reader(reg, client, fake, clock):
    """A synced Linear issue is listed by the Work page's API for a dashboard
    account the corpus policy names as a reader. Imported work carries the
    corpus id, so an account the policy does not list sees none of it, even
    as an admin: the Work page is empty until the deployment's policy names
    the account under ``readers`` with namespace ``dashboard-account``.
    """
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    # A later incremental run brings in a newly created ticket.
    clock.now += 120
    fake.issue("HAI-5", t=clock.now - 10, title="Synced later", state="started")
    importer(reg, client, clock).run(apply=True)
    synced = {"HAI-1", "HAI-2", "HAI-3", "HAI-4", "HAI-5"}

    listed = _dashboard(7)  # the fixture policy's dashboard-account reader
    page = listed.get("/api/registry/work", params={"limit": 50})
    assert page.status_code == 200
    assert {w["ticket"] for w in page.json()} == synced
    assert page.headers["X-Total-Count"] == "5"
    counts = listed.get("/api/registry/work-counts").json()
    assert counts["total"] == 5
    assert counts["teams"] == ["HAI"]
    found = listed.get("/api/registry/work", params={"q": "Synced later"}).json()
    assert [w["ticket"] for w in found] == ["HAI-5"]

    unlisted = _dashboard(8)
    assert unlisted.get("/api/registry/work").json() == []
    assert unlisted.get("/api/registry/work-counts").json()["total"] == 0


def test_every_signed_in_account_sees_synced_work_when_the_policy_says_so(reg, client, fake, clock):
    """``readers_all_dashboard_accounts`` admits any signed-in dashboard account."""
    seed(fake)
    importer(reg, client, clock).run(apply=True)
    clock.now += 120
    fake.issue("HAI-5", t=clock.now - 10, title="Synced later", state="started")
    importer(reg, client, clock).run(apply=True)
    synced = {"HAI-1", "HAI-2", "HAI-3", "HAI-4", "HAI-5"}

    with rp.policy(rp.manifest(readers_all_dashboard_accounts=True)):
        unlisted = _dashboard(8)
        page = unlisted.get("/api/registry/work", params={"limit": 50})
        assert {w["ticket"] for w in page.json()} == synced
        assert page.headers["X-Total-Count"] == "5"
        assert unlisted.get("/api/registry/work-counts").json()["total"] == 5
        # The listed reader keeps its access.
        assert len(_dashboard(7).get("/api/registry/work").json()) == 5

    with rp.policy(rp.manifest(readers_all_dashboard_accounts=False)):
        assert _dashboard(8).get("/api/registry/work").json() == []
        assert _dashboard(8).get("/api/registry/work-counts").json()["total"] == 0


def test_the_work_page_opens_a_synced_issue_by_its_ticket_key(reg, client, fake, clock):
    """HAI-15374: ``/work/hai-1`` opens the synced issue, even when an agent filed
    work naming the same ticket first."""
    agent_copy = asyncio.run(
        reg.put_work(
            {"title": "Agent copy", "scope": "org", "ticket": "HAI-1"},
            Actor("agent", "example-agent"),
        )
    )
    assert agent_copy["id"] == "hai-1"
    seed(fake)
    importer(reg, client, clock).run(apply=True)

    listed = _dashboard(7)
    view = listed.get("/api/registry/work/hai-1")
    assert view.status_code == 200
    assert view.json()["work"]["ticket"] == "HAI-1"
    assert view.json()["work"]["source_system"] == "linear"
    # An account the corpus policy does not list cannot reach it by ticket either.
    assert _dashboard(8).get("/api/registry/work/hai-2").status_code == 404
