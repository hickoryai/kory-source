"""The Work page reads in a bounded number of queries, and a person can edit a ticket.

Speed: a ticket's page reads its links and linked records in a fixed number of
queries however many it has, and the list skips its count on the last page.

Edit: a ticket's title and description are edited as raw markdown. Work filed
here is stored here. A ticket copied from Linear is a dual write: Linear first,
checked against the text the editor loaded, stored only once Linear accepts it.
Each edit leaves a history row naming who made it.

Every person, ticket, repository and Linear id here is synthetic.
"""

from __future__ import annotations

import asyncio
import gzip
import itertools
import json
import os
from contextlib import contextmanager

import httpx
import pytest

from mira.registry import Actor, RegistryError, set_registry
from mira.registry import api as registry_api
from mira.registry import linear as lin
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.model import EditConflict, SourceWriteFailed
from mira.registry.service import Registry, work_text_field

PERSON = Actor("human", "pat@example.com")
CORPUS = "cps_test"
CTX = AccessContext(principal="pat@example.com", purpose="read", corpus_ids=frozenset({CORPUS}))


@pytest.fixture
def reg(tmp_path):
    ticks = itertools.count()
    registry = Registry(
        RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9 + next(ticks)
    )
    set_registry(registry)
    yield registry
    set_registry(None)


def local_work(reg: Registry, ticket: str, **fields) -> dict:
    fields.setdefault("title", f"Work {ticket}")
    return asyncio.run(reg.put_work({"ticket": ticket, "scope": "org", **fields}, PERSON))


def linear_work(reg: Registry, ticket: str, *, body: str = "Old **text**", links=()) -> dict:
    item = {
        "source_id": f"uuid-{ticket}",
        "source_version": 1,
        "kind": "work",
        "title": f"Linear {ticket}",
        "body": body,
        "ticket": ticket,
        "links": list(links),
    }
    [result] = reg.import_items("linear", [item], PERSON, corpus=(CORPUS, "v1"))
    return reg.get(result["object_id"])


@contextmanager
def counting(db: RegistryDB):
    seen = {"n": 0}
    original = db.execute

    def execute(sql, params=()):
        seen["n"] += 1
        return original(sql, params)

    db.execute = execute
    try:
        yield seen
    finally:
        db.execute = original


# ── speed ───────────────────────────────────────────────────────────────


def _epic_with(reg: Registry, n: int, prefix: str) -> str:
    epic = local_work(reg, f"{prefix}-1")
    for i in range(n):
        child = local_work(reg, f"{prefix}-{100 + i}")
        reg.link_work(epic["id"], child["id"], ("parent_of", "blocks", "relates")[i % 3], PERSON)
        blocker = local_work(reg, f"{prefix}-{500 + i}")
        reg.link_work(blocker["id"], epic["id"], "blocks", PERSON)
    return epic["id"]


def test_a_ticket_page_reads_in_the_same_number_of_queries_however_many_relations(reg):
    small, large = _epic_with(reg, 2, "SML"), _epic_with(reg, 30, "LRG")
    with counting(reg.db) as few:
        small_view = reg.work_view(small)
    with counting(reg.db) as many:
        large_view = reg.work_view(large)
    assert len(large_view["dependencies"]["blocked_by"]) == 30
    assert len(small_view["dependencies"]["blocked_by"]) == 2
    assert many["n"] == few["n"]
    assert many["n"] <= 20


def test_related_tickets_keep_their_order_and_carry_the_list_row_fields(reg):
    epic_id = _epic_with(reg, 6, "ORD")
    view = reg.work_view(epic_id)
    assert [c["ticket"] for c in view["children"]] == ["ORD-100", "ORD-103"]
    assert [c["ticket"] for c in view["dependencies"]["blocks"]] == ["ORD-101", "ORD-104"]
    assert [c["ticket"] for c in view["dependencies"]["blocked_by"]] == [
        f"ORD-{500 + i}" for i in range(6)
    ]
    for item in view["children"] + view["dependencies"]["blocked_by"]:
        assert item["status_group"] == "todo"
        assert item["status_label"] == "Todo"


def test_the_last_page_needs_no_count_query(reg):
    for i in range(3):
        local_work(reg, f"CNT-{i + 1}")
    with counting(reg.db) as partial:
        items, total = reg.work_page(limit=50, access=CTX)
    assert (len(items), total) == (3, 3)
    with counting(reg.db) as full:
        items, total = reg.work_page(limit=2, access=CTX)
    assert (len(items), total) == (2, 3)
    assert full["n"] == partial["n"] + 1
    assert reg.work_page(limit=2, offset=2, access=CTX)[1] == 3
    assert reg.work_page(limit=2, offset=9, access=CTX) == ([], 3)


# ── edit: work filed here ───────────────────────────────────────────────


def test_a_local_ticket_saves_here_and_history_names_the_editor(reg):
    work = local_work(reg, "LOC-1", goal="Old goal")
    assert work_text_field(work) == "goal"
    saved = reg.edit_work_text(
        work["id"],
        title="New title",
        text="# New goal\n\n- one",
        base_title=work["title"],
        base_text="Old goal",
        actor=PERSON,
        access=CTX,
    )
    assert (saved["title"], saved["goal"]) == ("New title", "# New goal\n\n- one")
    view = reg.work_view(work["id"], CTX)
    assert view["work"]["description_field"] == "goal"
    assert view["work"]["goal"] == "# New goal\n\n- one"
    [edit] = view["edits"]
    assert (edit["editor"], edit["field"], edit["written_to"]) == (
        "pat@example.com",
        "goal",
        "registry",
    )


def test_a_local_edit_over_changed_text_stores_nothing(reg):
    work = local_work(reg, "LOC-2", goal="Now")
    with pytest.raises(EditConflict) as err:
        reg.edit_work_text(
            work["id"],
            title=work["title"],
            text="Mine",
            base_title=work["title"],
            base_text="What I loaded",
            actor=PERSON,
            access=CTX,
        )
    assert err.value.current == {"title": work["title"], "text": "Now"}
    assert reg.get(work["id"])["goal"] == "Now"
    assert reg.work_edits(work["id"]) == []


def test_work_from_another_source_is_edited_at_its_source(reg):
    [res] = reg.import_items(
        "othertracker",
        [
            {
                "source_id": "x-1",
                "source_version": 1,
                "kind": "work",
                "title": "T",
                "ticket": "OTH-1",
            }
        ],
        PERSON,
        corpus=(CORPUS, "v1"),
    )
    with pytest.raises(RegistryError, match="edit it there"):
        reg.edit_work_text(
            res["object_id"],
            title="T",
            text="x",
            base_title="T",
            base_text="",
            actor=PERSON,
            access=CTX,
        )


# ── edit: a ticket copied from Linear ───────────────────────────────────


class FakeLinearEdits:
    """Linear's issue text over HTTP, with faults to inject."""

    def __init__(self, description: str, title: str) -> None:
        self.issue = {"id": "uuid-LIN-1", "title": title, "description": description}
        self.requests: list[dict] = []
        self.refuse: str = ""
        self.timeout = False
        self.normalize = lambda text: text

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if body["query"].lstrip().startswith("mutation"):
            if self.timeout:
                raise httpx.ReadTimeout("timed out", request=request)
            if self.refuse:
                return httpx.Response(200, json={"errors": [{"message": self.refuse}]})
            update = body["variables"]["input"]
            if "description" in update:
                self.issue["description"] = self.normalize(update["description"])
            if "title" in update:
                self.issue["title"] = update["title"]
            return httpx.Response(
                200, json={"data": {"issueUpdate": {"success": True, "issue": self.issue}}}
            )
        return httpx.Response(200, json={"data": {"issue": self.issue}})

    def writer(self) -> lin.LinearIssueWriter:
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        return lin.LinearIssueWriter("lin_test_key", http=http)

    @property
    def mutations(self) -> list[dict]:
        return [r for r in self.requests if r["query"].lstrip().startswith("mutation")]


@pytest.fixture
def linear_ticket(reg):
    work = linear_work(reg, "LIN-1")
    fake = FakeLinearEdits(work["body"], work["title"])
    return work, fake


def _edit(reg, work, fake, text, *, base=None, title=None):
    return reg.edit_work_text(
        work["id"],
        title=title if title is not None else work["title"],
        text=text,
        base_title=work["title"],
        base_text=work["body"] if base is None else base,
        actor=PERSON,
        access=CTX,
        linear=fake.writer() if fake else None,
    )


def test_a_linear_edit_is_written_to_linear_then_stored_once(reg, linear_ticket):
    work, fake = linear_ticket
    fake.normalize = lambda text: text.rstrip() + "\n"
    saved = _edit(reg, work, fake, "New *text*  ", title="Linear LIN-1 renamed")
    [mutation] = fake.mutations
    assert mutation["variables"] == {
        "id": "uuid-LIN-1",
        "input": {"title": "Linear LIN-1 renamed", "description": "New *text*  "},
    }
    # Stored as Linear stored it, once, with Linear's sync version untouched.
    assert saved["body"] == "New *text*\n"
    stored = reg.get(work["id"])
    assert (stored["title"], stored["body"]) == ("Linear LIN-1 renamed", "New *text*\n")
    assert stored["source_version"] == work["source_version"]
    [edit] = reg.work_edits(work["id"])
    assert (edit["editor"], edit["field"], edit["written_to"]) == (
        "pat@example.com",
        "body",
        "linear",
    )


def test_an_unchanged_title_is_not_sent(reg, linear_ticket):
    work, fake = linear_ticket
    _edit(reg, work, fake, "Only the text")
    assert fake.mutations[0]["variables"]["input"] == {"description": "Only the text"}


@pytest.mark.parametrize("fault", ["refuse", "timeout"])
def test_a_linear_failure_stores_nothing(reg, linear_ticket, fault):
    work, fake = linear_ticket
    if fault == "refuse":
        fake.refuse = "Forbidden: the key cannot update issues"
    else:
        fake.timeout = True
    with pytest.raises(SourceWriteFailed) as err:
        _edit(reg, work, fake, "Lost?")
    if fault == "refuse":
        assert "Forbidden: the key cannot update issues" in str(err.value)
    else:
        # Linear may have applied a write it did not answer.
        assert "check the ticket there" in str(err.value)
        assert "nothing was saved" not in str(err.value)
    assert len(fake.mutations) == 1  # sent once, never retried
    assert reg.get(work["id"])["body"] == work["body"]
    assert reg.work_edits(work["id"]) == []


def _failed_write(error: type[httpx.TransportError]) -> str:
    """The message for a ticket write that fails with ``error``."""

    def handler(request):
        raise error("synthetic failure", request=request)

    writer = lin.LinearIssueWriter(
        "lin_test_key", http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(lin.LinearError) as err:
        writer.update_issue_text("uuid-LIN-1", title="T")
    return str(err.value)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_a_write_that_never_left_says_nothing_was_saved(error):
    assert "nothing was saved" in _failed_write(error)


@pytest.mark.parametrize("error", [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError])
def test_a_connection_lost_during_a_write_says_to_check_the_ticket(error):
    message = _failed_write(error)
    assert "the edit may have been saved" in message
    assert "check the ticket there" in message
    assert "nothing was saved" not in message


def test_text_changed_in_linear_writes_nothing_and_shows_linear_text(reg, linear_ticket):
    work, fake = linear_ticket
    fake.issue["description"] = "Someone else's edit in Linear"
    with pytest.raises(EditConflict) as err:
        _edit(reg, work, fake, "Mine")
    assert err.value.current == {"title": work["title"], "text": "Someone else's edit in Linear"}
    assert fake.mutations == []
    assert reg.get(work["id"])["body"] == work["body"]
    # Retrying from Linear's text goes through.
    saved = _edit(reg, work, fake, "Mine", base="Someone else's edit in Linear")
    assert saved["body"] == "Mine"


def test_an_overlapping_save_of_the_same_text_conflicts_and_sends_no_second_write(
    reg, linear_ticket
):
    work, fake = linear_ticket
    _edit(reg, work, fake, "First save")
    # A second editor opened the same text; it is rejected, not written over the first.
    with pytest.raises(EditConflict) as err:
        _edit(reg, work, fake, "Second save")
    assert err.value.current["text"] == "First save"
    assert len(fake.mutations) == 1
    assert reg.get(work["id"])["body"] == "First save"


def test_the_ticket_lock_is_held_while_linear_is_written(reg, linear_ticket, monkeypatch):
    work, fake = linear_ticket
    held: list[str] = []
    lock = reg._object_lock

    @contextmanager
    def tracking(object_id):
        with lock(object_id):
            held.append(object_id)
            try:
                yield
            finally:
                held.remove(object_id)

    monkeypatch.setattr(reg, "_object_lock", tracking)
    writer = fake.writer()
    seen: list[list[str]] = []
    for name in ("issue_text", "update_issue_text"):
        real = getattr(writer, name)

        def spy(*a, _real=real, **k):
            seen.append(list(held))
            return _real(*a, **k)

        monkeypatch.setattr(writer, name, spy)
    reg.edit_work_text(
        work["id"],
        title=work["title"],
        text="Locked",
        base_title=work["title"],
        base_text=work["body"],
        actor=PERSON,
        access=CTX,
        linear=writer,
    )
    assert seen == [[work["id"]], [work["id"]]]


def test_linear_accepting_without_the_ticket_stores_nothing(reg, linear_ticket):
    work, fake = linear_ticket
    handler = fake.handler

    def no_issue(request):
        if json.loads(request.content)["query"].lstrip().startswith("mutation"):
            fake.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"issueUpdate": {"success": True}}})
        return handler(request)

    writer = lin.LinearIssueWriter(
        "lin_test_key", http=httpx.Client(transport=httpx.MockTransport(no_issue))
    )
    with pytest.raises(SourceWriteFailed, match="did not return the ticket"):
        reg.edit_work_text(
            work["id"],
            title="Renamed only",
            text=work["body"],
            base_title=work["title"],
            base_text=work["body"],
            actor=PERSON,
            access=CTX,
            linear=writer,
        )
    stored = reg.get(work["id"])
    assert (stored["title"], stored["body"]) == (work["title"], work["body"])
    assert reg.work_edits(work["id"]) == []


def test_the_pre_read_backs_off_on_429_within_the_cap():
    answers = iter([httpx.Response(429, headers={"retry-after": "60"}), httpx.Response(503)])
    issue = {"id": "uuid-LIN-1", "title": "T", "description": "D"}

    def handler(request):
        return next(answers, None) or httpx.Response(200, json={"data": {"issue": issue}})

    waits: list[float] = []
    writer = lin.LinearIssueWriter(
        "lin_test_key",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=waits.append,
    )
    assert writer.issue_text("uuid-LIN-1") == {"title": "T", "description": "D"}
    assert waits == [lin.EDIT_RETRY_WAIT_CAP_SECONDS, 2.0]


def test_a_writer_closes_only_the_client_it_opened():
    shared = httpx.Client()
    lin.LinearIssueWriter("lin_test_key", http=shared).close()
    assert not shared.is_closed
    own = lin.LinearIssueWriter("lin_test_key")
    own.close()
    assert own._http.is_closed
    shared.close()


def test_the_api_reuses_one_writer_per_key(monkeypatch):
    monkeypatch.setattr(registry_api, "_LINEAR_WRITERS", {})
    monkeypatch.setenv("LINEAR_SYNC_API_KEY", "lin_test_key")
    first = registry_api._linear_writer()
    assert first is registry_api._linear_writer()
    first.close()
    monkeypatch.delenv("LINEAR_SYNC_API_KEY")
    assert registry_api._linear_writer() is None


def test_edit_history_names_what_changed(reg):
    work = local_work(reg, "HIST-1")
    common = {"actor": PERSON, "access": CTX}
    reg.edit_work_text(
        work["id"], title="New name", text="", base_title=work["title"], base_text="", **common
    )
    reg.edit_work_text(
        work["id"], title="New name", text="Body", base_title="New name", base_text="", **common
    )
    assert [e["changed"] for e in reg.work_edits(work["id"])] == [["title"], ["body"]]


def test_without_a_linear_key_a_linear_ticket_is_not_saved(reg, linear_ticket):
    work, _ = linear_ticket
    with pytest.raises(SourceWriteFailed, match="not configured"):
        _edit(reg, work, None, "x")
    assert reg.get(work["id"])["body"] == work["body"]


def test_the_next_sync_of_the_same_text_keeps_it(reg, linear_ticket):
    work, fake = linear_ticket
    _edit(reg, work, fake, "Edited")
    item = {
        "source_id": "uuid-LIN-1",
        "source_version": 2,
        "kind": "work",
        "title": work["title"],
        "body": fake.issue["description"],
        "ticket": "LIN-1",
    }
    reg.import_items("linear", [item], PERSON, corpus=(CORPUS, "v1"))
    assert reg.get(work["id"])["body"] == "Edited"


def test_the_import_client_still_refuses_mutations():
    client = lin.LinearClient(
        "lin_test_key",
        http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
    )
    with pytest.raises(lin.LinearError, match="read-only"):
        client.query(lin.ISSUE_TEXT_UPDATE, {})


def test_edit_documents_validate_against_linear_schema():
    from graphql import build_schema, parse, validate

    path = os.path.join(os.path.dirname(__file__), "fixtures", "linear_schema.graphql.gz")
    with gzip.open(path, "rt") as f:
        schema = build_schema(f.read())
    for document in (lin.ISSUE_TEXT_QUERY, lin.ISSUE_TEXT_UPDATE):
        assert [e.message for e in validate(schema, parse(document))] == []


# ── edit: the API ───────────────────────────────────────────────────────


def _client(monkeypatch, writer=None):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    monkeypatch.setattr(registry_api, "_access", lambda request: CTX)
    monkeypatch.setattr(registry_api, "_linear_writer", lambda: writer)
    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": "pat@example.com", "is_admin": False})()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_api_saves_a_local_edit(reg, monkeypatch):
    work = local_work(reg, "API-1")
    resp = _client(monkeypatch).put(
        "/api/registry/work/api-1/text",
        json={"title": "Renamed", "text": "**bold**", "base_title": work["title"], "base_text": ""},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["work"]["body"] == "**bold**"
    assert reg.get(work["id"])["title"] == "Renamed"


def test_api_answers_409_with_the_current_text_and_502_on_a_linear_failure(reg, monkeypatch):
    work = linear_work(reg, "LIN-2")
    fake = FakeLinearEdits("Changed in Linear", work["title"])
    client = _client(monkeypatch, fake.writer())
    body = {"text": "Mine", "base_title": work["title"], "base_text": work["body"]}
    resp = client.put("/api/registry/work/lin-2/text", json=body)
    assert resp.status_code == 409
    assert resp.json()["current"]["text"] == "Changed in Linear"
    fake.issue["description"] = work["body"]
    fake.refuse = "Rate limited"
    resp = client.put("/api/registry/work/lin-2/text", json=body)
    assert resp.status_code == 502
    assert "Rate limited" in resp.json()["detail"]
    assert reg.get(work["id"])["body"] == work["body"]


def test_api_hides_a_ticket_the_caller_may_not_read(reg, monkeypatch):
    from mira.registry.access import AccessDenied

    local_work(reg, "API-9")
    client = _client(monkeypatch)

    def denied(*a, **k):
        raise AccessDenied("corpus access is not granted")

    monkeypatch.setattr(reg, "edit_work_text", denied)
    resp = client.put(
        "/api/registry/work/api-9/text",
        json={"title": "x", "text": "y", "base_title": "", "base_text": ""},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "not found"
