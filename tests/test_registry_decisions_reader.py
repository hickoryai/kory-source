"""The dashboard Decisions page reads without the registry writer connection.

The list, counts, map jobs, detail, chain and anchors routes, and the wording
presentation of their responses, all answer while another thread holds the
writer lock. Access, wording, ordering and the (absent) search deadline are the
same as a writer read.

Every person, session, repository and phrase here is synthetic.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from mira.registry import Actor, set_registry
from mira.registry.access import DENIED, context_for_dashboard_user
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.wording import HAND_TYPED, viewer_for_user
from tests import registry_policy as rp

REPO = "example/widget"
TYPIST = "pat@example.com"
OTHER = "sam@example.com"
AGENT = Actor("agent", "agent-session-1", "model-x")
PRIVATE = "Keep the teal compass wording for every nightly build."
HIDDEN_TITLE = "Imported history choice"


class Clock:
    now = 1_800_000_000.0

    def __call__(self) -> float:
        self.now += 1
        return self.now


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=Clock())
    set_registry(registry)
    yield registry
    set_registry(None)


def _user(username: str):
    return type("U", (), {"username": username, "is_admin": True})()


def _client(username: str = OTHER):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = _user(username)
        return await call_next(request)

    install(app)
    return TestClient(app)


def put(reg: Registry, title: str, *, actor: Actor = AGENT, body: str = "") -> dict:
    fields = {
        "kind": "decision",
        "title": title,
        "body": body or f"{title}.",
        "repo": REPO,
        "session": "sess-1",
        "branch": "feat/nightly",
        "anchors": [{"path": "src/build.py", "qualified_name": "nightly"}],
    }
    return asyncio.run(reg.put_object(fields, actor))["object"]


@pytest.fixture
def world(reg):
    old = put(reg, "Run the nightly build at two")
    new = put(reg, "Run the nightly build at three")
    reg._add_rel(new["id"], old["id"], "supersedes", AGENT)
    typist = Actor("human", TYPIST)
    typed = put(reg, "Nightly build wording", actor=typist, body=PRIVATE)
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = ?, typed_by = ? WHERE id = ?",
        (HAND_TYPED, TYPIST, typed["id"]),
    )
    # Imported history: only accounts the corpus policy lists may see it.
    reg.import_items(
        "linear",
        [
            {
                "kind": "decision",
                "source_id": "hidden-1",
                "source_version": 1,
                "title": HIDDEN_TITLE,
                "body": "An imported decision.",
                "repo": REPO,
            }
        ],
        Actor("human", rp.OPERATOR),
        corpus=rp.CORPUS_TAG,
    )
    hidden = reg.db.execute("SELECT id FROM registry_decisions WHERE title = ?", (HIDDEN_TITLE,))[
        0
    ][0]
    return {"old": old["id"], "new": new["id"], "typed": typed["id"], "hidden": hidden}


def _get_all_while_locked(reg: Registry, client, paths: list[str]) -> dict:
    with ThreadPoolExecutor() as executor, reg.db._locked():
        futures = {path: executor.submit(client.get, path) for path in paths}
        return {path: future.result(timeout=5) for path, future in futures.items()}


def test_decisions_routes_answer_while_the_writer_lock_is_held(reg, world):
    base = "/api/registry"
    paths = [
        f"{base}/objects?kind=decision&limit=50",
        f"{base}/decision-counts",
        f"{base}/decision-jobs?ids={world['new']},{world['typed']}",
        f"{base}/objects/{world['new']}",
        f"{base}/objects/{world['new']}/chain",
        f"{base}/anchors",
    ]
    got = _get_all_while_locked(reg, _client(), paths)
    assert {p: r.status_code for p, r in got.items()} == dict.fromkeys(paths, 200)

    page = got[paths[0]]
    listed = [o["id"] for o in page.json()]
    assert set(listed) == {world["old"], world["new"], world["typed"]}
    assert page.headers["X-Total-Count"] == "3"
    assert all("agent_attribution" in o and "concepts" in o for o in page.json())

    counts = got[paths[1]].json()
    assert counts == reg.decision_counts(context_for_dashboard_user(_user(OTHER)))

    assert got[paths[3]].json()["id"] == world["new"]
    assert [o["id"] for o in got[paths[4]].json()] == [world["old"], world["new"]]
    anchored = {o["id"] for group in got[paths[5]].json() for o in group["objects"]}
    assert anchored == {world["old"], world["new"], world["typed"]}


def test_list_order_and_counts_match_a_writer_read(reg, world):
    ctx = context_for_dashboard_user(_user(OTHER))
    viewer = viewer_for_user(_user(OTHER))
    expected, _ = reg.search_page("", kinds=["decision"], access=ctx, viewer=viewer, limit=2)
    expected_next, _ = reg.search_page(
        "", kinds=["decision"], access=ctx, viewer=viewer, limit=2, offset=2
    )
    base = "/api/registry/objects?kind=decision&limit=2"
    got = _get_all_while_locked(reg, _client(), [base, f"{base}&offset=2"])
    assert [o["id"] for o in got[base].json()] == [o["id"] for o in expected]
    assert [o["id"] for o in got[f"{base}&offset=2"].json()] == [o["id"] for o in expected_next]
    assert got[base].headers["X-Total-Count"] == "3"


def test_hidden_records_stay_hidden_from_reader_routes(reg, world):
    hidden = world["hidden"]
    base = "/api/registry"
    paths = [
        f"{base}/objects?kind=decision",
        f"{base}/objects/{hidden}",
        f"{base}/objects/{hidden}/chain",
        f"{base}/objects/no-such-id",
        f"{base}/anchors",
        f"{base}/decision-counts",
    ]
    got = _get_all_while_locked(reg, _client(), paths)
    assert hidden not in {o["id"] for o in got[paths[0]].json()}
    # A protected record answers exactly as a missing one does.
    assert got[paths[1]].status_code == got[paths[2]].status_code == 404
    assert got[paths[1]].json() == {"detail": f"no registry object {hidden}"}
    assert got[paths[3]].json() == {"detail": "no registry object no-such-id"}
    assert HIDDEN_TITLE not in got[paths[4]].text
    counts = got[paths[5]].json()
    # The three visible records are counted; the imported record is not.
    assert counts["recorded"] == sum(counts["by_status"].values()) == 3
    assert counts == reg.decision_counts(context_for_dashboard_user(_user(OTHER)))
    # The deny-all context gets the same answer from a reader as from the writer.
    writer_count = reg.search_count("", kinds=["decision"], access=DENIED)
    with reg.work_reader() as reader:
        assert reader.search_count("", kinds=["decision"], access=DENIED) == writer_count


def test_hand_typed_wording_reaches_only_its_typist_through_the_reader(reg, world):
    typed = world["typed"]
    base = "/api/registry"
    paths = [f"{base}/objects/{typed}", f"{base}/objects?kind=decision"]
    others = _get_all_while_locked(reg, _client(OTHER), paths)
    mine = _get_all_while_locked(reg, _client(TYPIST), paths)
    for response in others.values():
        assert response.status_code == 200
        assert PRIVATE not in response.text
    assert mine[paths[0]].json()["body"] == PRIVATE
    assert PRIVATE in mine[paths[1]].text


def test_reader_routes_use_unlimited_readers_and_leave_the_writer_alone(reg, world):
    _get_all_while_locked(
        reg,
        _client(),
        [
            "/api/registry/objects?kind=decision",
            f"/api/registry/objects/{world['new']}",
            "/api/registry/anchors",
        ],
    )
    # Dashboard reads keep no search deadline, and pooled readers are read-only.
    assert reg.db.search_deadline is None
    assert reg.db._readers
    assert all(r.read_only and not r._search_limited for r, _ in reg.db._readers)
    assert all(r.search_deadline is None for r, _ in reg.db._readers)


def _records(groups):
    """Every record of an anchor list with its anchor, in list order."""
    return [
        (g["repo_platform"], g["repo"], g["path"], g["qualified_name"], tuple(o.items()))
        for g in groups
        for o in g["objects"]
    ]


@pytest.fixture
def anchored(reg):
    """Anchors of uneven size: one file holds more records than a page."""
    for n in range(23):
        paths = ["src/busy.py", f"src/{n % 5}.py"] + (["src/Busy.py"] if n % 4 == 0 else [])
        asyncio.run(
            reg.put_object(
                {
                    "kind": "decision",
                    "title": f"Choice {n}",
                    "plain_title": f"Choice {n}",
                    "plain_summary": f"Summary {n}",
                    "repo": REPO,
                    "branch": "main",
                    "session": f"session-{n}",
                    "anchors": [
                        {"path": p, "qualified_name": "run" if n % 2 else ""} for p in paths
                    ],
                },
                AGENT,
            )
        )
    return reg


@pytest.mark.parametrize("size", [1, 7, 200])
def test_anchor_pages_hold_the_whole_list_once_and_in_order(anchored, size):
    listed = _records(_client().get("/api/registry/anchors").json())
    assert 50 < len(listed) <= 200
    # The database orders the pages, so its letter order can differ from the list's.
    whole = _records(_client().get("/api/registry/anchors?limit=200").json())
    assert sorted(whole, key=repr) == sorted(listed, key=repr)
    # Every database puts these names in this order, whatever it does with "Busy" and "busy".
    paths = list(dict.fromkeys(path for _, _, path, *_ in whole if path[4].isdigit()))
    assert paths == [f"src/{n}.py" for n in range(5)]
    pages = []
    for offset in range(0, len(whole) + size, size):
        response = _client().get(f"/api/registry/anchors?limit={size}&offset={offset}")
        assert response.headers["X-Total-Count"] == str(len(whole))
        page = _records(response.json())
        assert len(page) <= size
        pages += page
    assert pages == whole


@pytest.mark.parametrize("offset", [10_000, 2**63])
def test_an_anchor_page_past_the_end_is_empty(anchored, offset):
    total = len(_records(anchored.anchor_index()))
    response = _client().get(f"/api/registry/anchors?limit=5&offset={offset}")
    assert (response.status_code, response.json()) == (200, [])
    assert response.headers["X-Total-Count"] == str(total)


def test_anchor_pages_keep_their_order_when_two_paths_became_one(reg):
    for path in ("src/a.py", "src/m.py", "src/z.py"):
        fields = {
            "kind": "decision",
            "title": f"Choice for {path}",
            "plain_title": f"Choice for {path}",
            "plain_summary": "A summary",
            "repo": REPO,
            "branch": "main",
            "session": f"session-{path}",
            "anchors": [{"path": path, "qualified_name": "run", "anchor_id": f"id-{path}"}],
        }
        asyncio.run(reg.put_object(fields, AGENT))
    moved = {"path": "src/new.py", "qualified_name": "run", "resolution_status": "renamed"}
    reg.anchor_lookup = lambda repo, anchor_id: None if "m.py" in anchor_id else moved

    def read(size):
        url = f"/api/registry/anchors?limit={size}&offset="
        return [g for n in range(0, 3, size) for g in _client().get(f"{url}{n}").json()]

    assert [g["path"] for g in read(200)] == ["src/new.py", "src/m.py", "src/new.py"]
    assert _records(read(1)) == _records(read(200))


@pytest.mark.parametrize("change", ["added", "removed"])
def test_a_read_that_overlaps_by_one_record_finds_the_page_edge_again(anchored, change):
    """The dashboard relies on this: a change moves records, and never reorders the rest."""

    def read(limit, offset):
        url = f"/api/registry/anchors?limit={limit}&offset={offset}"
        return _records(_client().get(url).json())

    before = read(200, 0)
    first = read(10, 0)
    if change == "added":
        fields = {
            "kind": "decision",
            "title": "An early choice",
            "plain_title": "An early choice",
            "plain_summary": "A summary",
            "repo": REPO,
            "branch": "main",
            "session": "session-early",
            "anchors": [{"path": "a/first.py"}],
        }
        asyncio.run(anchored.put_object(fields, AGENT))
        edge = 10
    else:
        repo, path, name, record = *first[0][1:4], dict(first[0][4])["id"]
        anchored.db.execute(
            "DELETE FROM registry_anchors "
            "WHERE repo = ? AND path = ? AND qualified_name = ? AND object_id = ?",
            (repo, path, name, record),
        )
        edge = 8
    # By position alone the second page repeats or skips a record.
    assert read(10, 10) != before[10:20]
    assert read(11, edge) == before[9:20]


def test_an_anchor_page_reads_only_the_records_it_shows(anchored, monkeypatch):
    """The whole list once held the server for 43 s. A page's work must not grow with it."""
    from mira.registry import wording

    read = set()
    infos = wording.Store.infos

    def noted(self, ids):
        ids = list(ids)
        read.update(ids)
        return infos(self, ids)

    monkeypatch.setattr(wording.Store, "infos", noted)
    page = _client().get("/api/registry/anchors?limit=3&offset=4").json()
    assert len(_records(page)) == 3
    assert read == {o["id"] for g in page for o in g["objects"]}


def test_an_anchor_page_and_its_count_come_from_one_view(anchored, monkeypatch):
    """A removal between the two reads once left a last page with a count and no rows."""
    total = len(_records(anchored.anchor_index()))
    execute = RegistryDB.execute
    removed = []

    def remove_after_count(self, sql, params=()):
        rows = execute(self, sql, params)
        if not removed and sql.startswith("SELECT COUNT(*) FROM (SELECT a.repo"):
            assert self is not anchored.db
            removed.append(True)
            execute(anchored.db, "DELETE FROM registry_anchors WHERE path = ?", ("src/0.py",))
        return rows

    monkeypatch.setattr(RegistryDB, "execute", remove_after_count)
    url = f"/api/registry/anchors?limit=5&offset={total - 1}"
    response = _client().get(url)
    assert removed
    assert response.headers["X-Total-Count"] == str(total)
    assert len(_records(response.json())) == 1
    # The next request sees the removal.
    after = _client().get(url)
    assert (after.json(), int(after.headers["X-Total-Count"]) < total) == ([], True)


def test_an_anchor_page_counts_and_shows_only_what_the_reader_may_see(anchored, monkeypatch):
    from mira.core.repository_control import RepositoryKey
    from mira.registry import repository_scope

    assert anchored.anchor_page(5, 0, DENIED)[1] == len(_records(anchored.anchor_index(DENIED)))
    off = frozenset({RepositoryKey("github", *REPO.split("/"))})
    monkeypatch.setattr(repository_scope, "disabled_repositories", lambda: off)
    assert anchored.anchor_index(DENIED) == []
    assert anchored.anchor_page(5, 0, DENIED) == ([], 0)


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "limit=5&offset=-1"])
def test_an_anchor_page_refuses_a_bad_range(reg, query):
    assert _client().get(f"/api/registry/anchors?{query}").status_code == 422
