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
