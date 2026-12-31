"""HAI-16990: a job sorts older decisions, and each owner answers their preview on the page.

Synthetic decisions, and a worker that answers from the wording alone.
"""

# ruff: noqa: F401, F811 - an imported fixture is used as an argument of the same name

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager

import pytest
from starlette.responses import JSONResponse

from mira.core.repository_control import RepositoryKey
from mira.registry import Actor, Registry, scope_report
from mira.registry import scope_backfill as sb
from mira.registry.access import AccessDenied
from mira.registry.import_work import SCOPE_SYSTEM, ImportWorkStore
from mira.registry.imports import ImportRuns
from mira.registry.model import Forbidden, RegistryError
from mira.registry.scope_approval import undo_text
from mira.registry.scope_backfill import QueuedPreview
from mira.registry.scope_review import ScopeReviews
from tests import registry_policy as rp
from tests import test_registry_personal_scope as ps
from tests.test_scope_backfill import (
    NOBODY,
    OTHER,
    OWNER,
    THEIRS,
    backfill,
    put,
    records,
    reg,
    says,
)

MODEL = "model-y"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    async def trace(call, **kwargs):
        return await call()

    monkeypatch.setattr("mira.registry.import_work.POLL_SECONDS", 0.01)
    monkeypatch.setattr("mira.llm.kory._shared_tracer", lambda: trace)
    monkeypatch.setenv("REGISTRY_EXTRACTION_MODEL", MODEL)


def label(text: str) -> dict:
    kind = "personal_preference" if "prefer" in text else "product_behavior"
    return {"label": "unclear" if "maybe" in text else kind, "confidence": 0.95}


class Worker:
    """The other side of the queue. ``prompts`` is everything it was handed."""

    def __init__(self, reg, respond=label, reply=lambda results: results):
        self.store, self.respond, self.reply = ImportWorkStore(reg), respond, reply
        self.prompts: list[str] = []
        self.items: list[dict] = []

    def answer_one(self) -> bool:
        item = self.store.claim()
        if item is None:
            return False
        with self.store.sending(item["work_id"]) as until:
            if until is None:
                return False
            self.items.append(item)
            self.prompts.append(item["body"]["prompt"])
        asked = read_prompt(item["body"]["prompt"])
        results = self.reply([{"id": q["id"], **self.respond(q["text"])} for q in asked])
        payload = {"text": json.dumps({"results": results}), "actual_model": MODEL}
        return self.store.answer(item["work_id"], payload)


def read_prompt(prompt: str) -> list[dict]:
    at = prompt.index('{"decisions"')
    return json.JSONDecoder().raw_decode(prompt[at:])[0]["decisions"]


@contextmanager
def working(worker: Worker):
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            worker.answer_one()
            time.sleep(0.01)

    thread = threading.Thread(target=loop)
    thread.start()
    try:
        yield worker
    finally:
        stop.set()
        thread.join(20)


def job(reg) -> QueuedPreview:
    return QueuedPreview(reg, access=rp.operator(), model=MODEL)


def sort(reg, worker: Worker | None = None) -> dict:
    with working(worker or Worker(reg)):
        return job(reg).run()


class Page:
    def __init__(self, reg, who: str = OWNER):
        self.client = ps.client_of(reg)
        self.headers = {"x-test-user": who}

    def read(self) -> list[dict]:
        answer = self.client.get("/api/registry/scope-review", headers=self.headers)
        assert answer.status_code == 200, answer.text
        assert "no-store" in answer.headers["cache-control"]
        return answer.json()["items"]

    def post(self, what: str, item: dict, **more):
        body = {"run": item["run"], "digest": item["digest"], **more}
        return self.client.post(
            f"/api/registry/scope-review/{what}", json=body, headers=self.headers
        )

    def approve(self, item: dict, text: str | None = None):
        return self.post("approve", item, text=text or item["approve_with"])


def stored(reg, kind: str = "") -> list[tuple]:
    rows = reg.db.execute("SELECT kind, decision_id, owner FROM registry_scope_backfill")
    return sorted(tuple(row) for row in rows if not kind or row[0] == kind)


def apply(reg, run: str, approval: str) -> dict:
    return sb.apply_approved(backfill(reg), run, approval)


def test_a_run_ends_in_an_approved_change_that_undo_takes_back(reg):
    mine = [put(reg, f"I prefer {drink}") for drink in ("tea", "coffee")]
    theirs = put(reg, "I prefer cocoa", THEIRS)
    unclear, product = put(reg, "Later maybe"), put(reg, "The product sends a receipt")
    done = sort(reg)
    assert done["status"] == "complete" and done["candidates"] == 3 and done["owners_to_ask"] == 2
    assert not {*mine, theirs, OWNER, OTHER} & set(json.dumps(done).split('"'))

    page, other = Page(reg), Page(reg, OTHER)
    (item,) = page.read()
    assert (item["run"], item["state"]) == (done["run"], "waiting")
    assert item["outcomes"] == {"candidate": 2, "unclear": 1, "product": 1}
    assert {c["decision_id"] for c in item["candidates"]} == set(mine)
    assert [u["decision_id"] for u in item["unclear"]] == [unclear]
    assert {c["decision_id"] for c in other.read()[0]["candidates"]} == {theirs}
    assert {reg.get(oid)["scope"] for oid in (*mine, theirs)} == {"repo"}

    answer = page.approve(item)
    assert answer.status_code == 200, answer.text
    approval = answer.json()["approval"]
    assert page.read() == [
        {"run": done["run"], "approval": approval, "state": "approved", "count": 2}
    ]
    # Nobody changed anything yet, and the other owner is still asked.
    assert {reg.get(oid)["scope"] for oid in mine} == {"repo"}
    (left,) = other.read()
    assert other.post("decline", left).status_code == 200
    # The last answer deletes the preview, and only what was approved is left.
    assert stored(reg) == sorted(("pending", oid, OWNER) for oid in mine)

    applied = apply(reg, done["run"], approval)
    assert applied["counts"] == {"applied": 2}
    assert [reg.get(oid)["scope"] for oid in (*mine, theirs, unclear, product)] == [
        "personal",
        "personal",
        "repo",
        "repo",
        "repo",
    ]
    assert stored(reg) == [] and page.read() == []
    assert apply(reg, done["run"], approval) == {**applied, "counts": {"already_done": 2}}

    undone = backfill(reg).undo(applied["run"], says(reg, undo_text(applied["run"])))
    assert undone["counts"] == {"undone": 2}
    assert {reg.get(oid)["scope"] for oid in mine} == {"repo"}


def test_the_table_and_the_queue_keep_no_wording(reg):
    put(reg, "I prefer the teal compass")
    worker = Worker(reg)
    sort(reg, worker)
    assert "teal compass" in worker.prompts[0]
    for table in ("registry_scope_backfill", "registry_import_work", "registry_import_runs"):
        assert "teal compass" not in repr(reg.db.execute(f"SELECT * FROM {table}"))


def test_the_worker_reads_public_wording_and_nothing_that_names_the_owner(reg):
    asked = put(reg, "I prefer the teal compass")
    name = OWNER.partition("@")[0]
    named = [put(reg, f"I prefer what {name} does"), put(reg, "I prefer mail to a@example.com")]
    put(reg, "I prefer unsigned notes", NOBODY)
    put(reg, "I prefer the ivory anchor", scope="personal")
    typed = put(reg, "I prefer the coral lantern", ps.PERSON)
    worker = Worker(reg)
    sort(reg, worker)
    sent = json.dumps(worker.items)
    assert len(worker.prompts) == 1 and len(read_prompt(worker.prompts[0])) == 1
    for hidden in (asked, OWNER, "ivory", "coral", "unsigned", "a@example.com", "shown"):
        assert hidden not in sent
    reasons = {u["decision_id"]: u["reason"] for u in Page(reg).read()[0]["unclear"]}
    assert reasons == {**dict.fromkeys(named, "names_a_person"), typed: "no_public_wording"}


@pytest.mark.parametrize("change", ["personal", "wording"])
@pytest.mark.parametrize("when", ["queued", "claimed"])
def test_a_decision_that_changed_is_not_handed_out(reg, change, when):
    oid = put(reg, "I prefer tea")
    store = ImportWorkStore(reg)
    backfiller = job(reg)
    run = backfiller._start(None)
    (question,) = _questions(backfiller)
    store.enqueue(
        run["run_id"],
        rp.CORPUS,
        {"prompt": question["text"], "model": MODEL, "timeout_seconds": 10},
        time.time() + 100,
        (oid,),
        {oid: question["shown"]},
    )

    def alter():
        if change == "personal":
            reg.set_scope(oid, "personal", ps.PERSON, ps.context_for_dashboard_user(ps.user(OWNER)))
        else:
            sql = "UPDATE registry_decisions SET title = 'The product sells tea' WHERE id = ?"
            reg.db.execute(sql, (oid,))

    if when == "queued":
        alter()
        assert store.claim() is None
        assert "I prefer tea" not in repr(reg.db.execute("SELECT * FROM registry_import_work"))
    else:
        item = store.claim()
        assert "I prefer tea" in item["body"]["prompt"]
        alter()
        with store.sending(item["work_id"]) as until:
            assert until is None


def _questions(backfiller) -> list[dict]:
    found: list[dict] = []
    backfiller.questions(found.append)
    return found


def test_scope_work_that_names_no_wording_is_refused(reg):
    oid = put(reg, "I prefer tea")
    store, run = ImportWorkStore(reg), job(reg)._start(None)
    body = {"prompt": "I prefer tea", "model": MODEL, "timeout_seconds": 10}
    work = store.enqueue(run["run_id"], rp.CORPUS, body, time.time() + 100, (oid,))
    assert store.claim() is None
    assert store.get(work)["error_code"] == "wording_changed"


def test_an_unfinished_run_is_hidden_and_goes_on_where_it_stopped(reg, monkeypatch):
    for drink in ("tea", "coffee", "cocoa"):
        put(reg, f"I prefer {drink}")
    monkeypatch.setattr(sb, "BATCH", 1)
    monkeypatch.setattr(sb, "MAX_FAILURES", 1)
    ask, asked = QueuedPreview._ask_worker, []

    async def fails_later(self, run, texts):
        if len(asked) == 1:
            raise RuntimeError("I prefer tea")
        asked.append(texts)
        return await ask(self, run, texts)

    with monkeypatch.context() as patch:
        patch.setattr(QueuedPreview, "_ask_worker", fails_later)
        first = sort(reg)
    assert first["status"] == "incomplete" and first["unanswered"] == 2
    assert Page(reg).read() == []
    assert ImportRuns(reg).get(first["run"])["status"] == "incomplete"

    worker = Worker(reg)
    with working(worker):
        second = job(reg).run(first["run"])
    assert second["run"] == first["run"] and second["candidates"] == 3
    assert len(worker.prompts) == 2
    assert [kind for kind, *_ in stored(reg)] == ["preview"] * 3
    with pytest.raises(RegistryError, match="no unfinished"):
        job(reg).run(first["run"])


def test_what_a_killed_job_left_in_the_queue_is_dropped(reg):
    oid = put(reg, "I prefer tea")
    backfiller = job(reg)
    run = backfiller._start(None)
    (question,) = _questions(backfiller)
    store = ImportWorkStore(reg)
    body = {"prompt": "I prefer tea", "model": MODEL, "timeout_seconds": 10}
    shown = {oid: question["shown"]}
    store.enqueue(run["run_id"], rp.CORPUS, body, time.time() + 100, (oid,), shown)
    late = store.claim()
    store.forget_scope_work(run["run_id"])
    assert "I prefer tea" not in repr(reg.db.execute("SELECT * FROM registry_import_work"))
    assert not store.answer(late["work_id"], {"text": "{}", "actual_model": MODEL})


def test_a_reply_that_cannot_be_read_leaves_the_decision_shared(reg):
    oid = put(reg, "I prefer tea")
    put(reg, "I prefer coffee")
    odd = {"label": "personal_preference", "confidence": "high"}
    sort(reg, Worker(reg, lambda text: odd if "tea" in text else label(text)))
    (item,) = Page(reg).read()
    assert [(u["decision_id"], u["reason"]) for u in item["unclear"]] == [
        (oid, "unreadable_answer")
    ]


def test_a_preview_with_no_candidate_is_not_kept(reg):
    put(reg, "Later maybe")
    assert sort(reg)["candidates"] == 0
    assert stored(reg) == [] and Page(reg).read() == []


def test_only_the_owner_reads_or_answers(reg):
    put(reg, "I prefer the teal compass")
    sort(reg)
    (item,) = Page(reg).read()
    admin = Page(reg, OTHER)
    admin.headers["x-test-admin"] = "1"
    for reader in (Page(reg, OTHER), admin):
        assert reader.read() == []
        for answer in (reader.approve(item), reader.post("decline", item)):
            assert answer.status_code == 400 and "teal" not in answer.text
    assert len(stored(reg, "preview")) == 1 and stored(reg, "pending") == []


def test_an_answer_must_be_json(reg):
    page = Page(reg)
    for what in ("approve", "decline"):
        answer = page.client.post(
            f"/api/registry/scope-review/{what}", content="{}", headers=page.headers
        )
        assert answer.status_code == 415


def test_an_approval_must_be_typed_as_shown_and_counts_once(reg):
    put(reg, "I prefer tea")
    put(reg, "I prefer cocoa", THEIRS)
    sort(reg)
    page = Page(reg)
    (item,) = page.read()
    before = len(reg.db.execute("SELECT id FROM registry_decisions"))
    for text in ("yes", item["approve_with"] + " please", "Approve scope backfill " + "0" * 64):
        answer = page.approve(item, text)
        assert answer.status_code == 400 and "type exactly" in answer.json()["detail"]
    assert page.post("approve", {**item, "digest": "0" * 64}, text="x").status_code == 400
    assert page.approve(item, f" {item['approve_with'].lower()}. ").status_code == 200
    assert page.approve(item).status_code == page.post("decline", item).status_code == 400
    # One record for the one approval: a refused answer leaves none.
    assert len(reg.db.execute("SELECT id FROM registry_decisions")) == before + 1


def test_an_answer_that_lost_the_race_leaves_no_approval(reg, monkeypatch):
    put(reg, "I prefer tea")
    sort(reg)
    page = Page(reg)
    (item,) = page.read()
    ready = ScopeReviews._to_approve

    def then_declined(self, *args):
        out = ready(self, *args)
        self.decline([OWNER], item["run"], item["digest"])
        return out

    before = len(reg.db.execute("SELECT id FROM registry_decisions"))
    monkeypatch.setattr(ScopeReviews, "_to_approve", then_declined)
    assert page.approve(item).status_code == 400
    assert len(reg.db.execute("SELECT id FROM registry_decisions")) == before
    assert stored(reg) == []


def test_two_last_answers_at_once_delete_the_preview(reg):
    put(reg, "I prefer tea")
    put(reg, "I prefer cocoa", THEIRS)
    sort(reg)
    pages = [Page(reg), Page(reg, OTHER)]
    items = [page.read()[0] for page in pages]
    codes: list[int] = []
    threads = [
        threading.Thread(target=lambda p=p, i=i: codes.append(p.approve(i).status_code))
        for p, i in zip(pages, items, strict=True)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert codes == [200, 200]
    assert stored(reg, "preview") == [] and len(stored(reg, "pending")) == 2


def test_a_candidate_that_changed_since_cannot_be_approved(reg):
    first = put(reg, "I prefer tea")
    put(reg, "I prefer coffee")
    sort(reg)
    page = Page(reg)
    (item,) = page.read()
    reg.set_scope(first, "personal", ps.PERSON, ps.context_for_dashboard_user(ps.user(OWNER)))
    (now,) = page.read()
    assert now["state"] == "out_of_date" and now["approve_with"] is None
    assert first not in json.dumps(now)
    assert page.approve(item).status_code == 400
    assert page.post("decline", now).status_code == 200 and stored(reg) == []


def test_apply_skips_what_changed_after_the_approval(reg):
    first, second = put(reg, "I prefer tea"), put(reg, "I prefer coffee")
    run = sort(reg)["run"]
    page = Page(reg)
    approval = page.approve(page.read()[0]).json()["approval"]
    reg.db.execute(
        "UPDATE registry_decisions SET decision_revision = decision_revision + 1 WHERE id = ?",
        (first,),
    )
    assert apply(reg, run, approval)["counts"] == {"skipped_changed": 1, "applied": 1}
    assert [reg.get(oid)["scope"] for oid in (first, second)] == ["repo", "personal"]


def test_an_approval_taken_back_changes_nothing(reg):
    oid = put(reg, "I prefer tea")
    run = sort(reg)["run"]
    page = Page(reg)
    approval = page.approve(page.read()[0]).json()["approval"]
    reg.retire(approval, ps.PERSON, ps.mine())
    with pytest.raises(Forbidden, match="took this approval back"):
        apply(reg, run, approval)
    assert reg.get(oid)["scope"] == "repo" and stored(reg) == []


def test_an_apply_that_stopped_goes_on(reg, monkeypatch):
    ids = [put(reg, f"I prefer {drink}") for drink in ("tea", "coffee")]
    run = sort(reg)["run"]
    page = Page(reg)
    approval = page.approve(page.read()[0]).json()["approval"]
    apply_one = sb.ScopeBackfill._apply_one

    def then_stops(self, *args):
        apply_one(self, *args)
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(sb.ScopeBackfill, "_apply_one", then_stops)
        with pytest.raises(RuntimeError):
            apply(reg, run, approval)
    assert apply(reg, run, approval)["counts"] == {"already_done": 1, "applied": 1}
    assert {reg.get(oid)["scope"] for oid in ids} == {"personal"}


def test_another_run_replaces_the_preview_and_leaves_out_what_is_approved(reg):
    put(reg, "I prefer tea")
    theirs = put(reg, "I prefer cocoa", THEIRS)
    sort(reg)
    page, other = Page(reg), Page(reg, OTHER)
    page.approve(page.read()[0])
    (old,) = other.read()
    again = sort(reg)
    assert again["candidates"] == 1
    assert [oid for _, oid, _ in stored(reg, "preview")] == [theirs]
    assert other.approve(old).status_code == 400
    assert [item["run"] for item in other.read()] == [again["run"]]
    assert [item["state"] for item in page.read()] == ["approved"]


def test_only_the_approved_operator_runs_it(reg):
    put(reg, "I prefer tea")
    with pytest.raises(AccessDenied):
        QueuedPreview(reg, access=ps.mine(), model=MODEL).run()
    assert reg.db.execute("SELECT 1 FROM registry_import_runs") == []


def test_a_revoked_operator_stops_the_run(reg, monkeypatch):
    put(reg, "I prefer tea")

    async def revoked(self, run, texts):
        rp.install(rp.manifest(import_operators=[]))
        raise RuntimeError

    monkeypatch.setattr(QueuedPreview, "_ask_worker", revoked)
    with pytest.raises(AccessDenied):
        job(reg).run()
    assert stored(reg) == []


def test_the_command_takes_the_run_and_the_approval(reg, capsys):
    oid = put(reg, "I prefer tea")
    with working(Worker(reg)):
        assert sb.main(["queue-preview"]) == 0
    printed = capsys.readouterr().out
    run = json.loads(printed)["run"]
    assert oid not in printed and OWNER not in printed and "tea" not in printed
    page = Page(reg)
    approval = page.approve(page.read()[0]).json()["approval"]
    assert sb.main(["apply", "--run", run, "--approval", approval]) == 0
    assert json.loads(capsys.readouterr().out)["counts"] == {"applied": 1}
    assert reg.get(oid)["scope"] == "personal"
    with pytest.raises(RegistryError, match="no approved change"):
        sb.main(["apply", "--run", run, "--approval", oid])


def test_the_dry_run_commands_print_what_the_real_ones_do_and_write_nothing(reg, capsys, caplog):
    ids = [put(reg, f"I prefer {drink}") for drink in ("tea", "coffee", "cocoa")]
    run = sort(reg)["run"]
    approval = approved(reg, Page(reg))
    reword(reg, ids[0], "I prefer milk")

    def command(*args: str) -> dict:
        assert sb.main(list(args)) == 0
        return json.loads(capsys.readouterr().out)

    def rehearsed(*args: str) -> dict:
        before = records(reg)
        caplog.clear()
        dry = command(*args, "--dry-run")
        assert records(reg) == before
        told = json.dumps(dry) + caplog.text
        assert not any(secret in told for secret in (*ids, OWNER, "prefer"))
        assert command(*args) == dry
        return dry

    applied = rehearsed("apply", "--run", run, "--approval", approval)
    assert set(applied) == {"run", "undo_with", "counts"}
    assert applied["counts"] == {"applied": 2, "skipped_changed": 1}
    again = rehearsed("apply", "--run", run, "--approval", approval)
    assert again["counts"] == {"already_done": 2}

    reword(reg, ids[1], "I prefer juice")
    reg._add_rel(put(reg, "Water", scope="personal"), ids[2], "supersedes", ps.PERSON)
    undo = says(reg, applied["undo_with"])
    undone = rehearsed("undo", "--run", applied["run"], "--approval", undo)
    assert undone == {"run": applied["run"], "counts": {"skipped_changed": 1, "refused": 1}}


def test_a_dry_run_keeps_the_rows_of_an_approval_that_was_taken_back(reg):
    put(reg, "I prefer tea")
    run = sort(reg)["run"]
    approval = approved(reg, Page(reg))
    reg.retire(approval, ps.PERSON, ps.mine())
    before = records(reg)
    with pytest.raises(Forbidden, match="took this approval back"):
        sb.apply_approved(backfill(reg, dry_run=True), run, approval)
    assert records(reg) == before and stored(reg, "pending")
    with pytest.raises(RegistryError, match="no import run"):
        sb.apply_approved(backfill(reg, dry_run=True), "run_" + "0" * 16, approval)


def test_an_owner_with_nothing_to_approve_can_read_and_dismiss(reg):
    unclear = put(reg, "Later maybe")
    put(reg, "I prefer cocoa", THEIRS)
    sort(reg)
    page = Page(reg)
    (item,) = page.read()
    assert (item["state"], item["approve_with"], item["candidates"]) == ("nothing", None, [])
    assert [u["decision_id"] for u in item["unclear"]] == [unclear]
    assert page.approve(item, "yes").status_code == 400
    assert page.post("decline", item).status_code == 200 and page.read() == []
    assert Page(reg, OTHER).read()[0]["state"] == "waiting"


def make_personal(reg, oid: str) -> None:
    reg.set_scope(oid, "personal", ps.PERSON, ps.context_for_dashboard_user(ps.user(OWNER)))


def reword(reg, oid: str, title: str) -> None:
    reg.db.execute("UPDATE registry_decisions SET title = ? WHERE id = ?", (title, oid))


def approved(reg, page: Page) -> str:
    answer = page.approve(page.read()[0])
    assert answer.status_code == 200, answer.text
    return answer.json()["approval"]


def test_a_second_job_leaves_the_prompt_of_the_first_alone(reg):
    put(reg, "I prefer tea")
    seen: list[str] = []

    def meanwhile(text: str) -> dict:
        second = job(reg)
        second._ask_all = lambda run: None
        try:
            second.run()
            seen.append("ran")
        except RegistryError as exc:
            seen.append(str(exc))
        return label(text)

    worker = Worker(reg, meanwhile)
    done = sort(reg, worker)
    assert len(seen) == 1 and "another sort is running" in seen[0]
    assert done["status"] == "complete" and len(worker.prompts) == 1


def test_a_job_that_lost_its_run_to_another_writes_nothing(reg):
    put(reg, "I prefer tea")
    first, second = job(reg), job(reg)
    old = first._start(None)
    now = second._start(None)
    assert old["run_id"] == now["run_id"]
    key = ("dec_1", "digest")
    for write in (
        lambda: first.reviews.keep_answers(old, {key: label("I prefer tea")}),
        lambda: first.reviews.publish(old, []),
    ):
        with pytest.raises(RegistryError, match="another job"):
            write()
    first.reviews.stop(old, "RuntimeError")
    assert ImportRuns(reg).get(now["run_id"])["status"] == "running" and stored(reg) == []
    second.reviews.keep_answers(now, {key: label("I prefer tea")})
    # A job that was killed holds nothing: the next one goes on.
    assert sort(reg)["run"] == now["run_id"]


@pytest.mark.parametrize("change", ["personal", "wording"])
def test_a_candidate_that_changes_while_its_approval_is_saved_refuses_it(reg, monkeypatch, change):
    oid = put(reg, "I prefer tea")
    put(reg, "I prefer coffee")
    sort(reg)
    page = Page(reg)
    (item,) = page.read()
    ready = ScopeReviews._to_approve

    def then_changed(self, *args):
        out = ready(self, *args)
        make_personal(reg, oid) if change == "personal" else reword(reg, oid, "We sell tea")
        return out

    before = len(reg.db.execute("SELECT id FROM registry_decisions"))
    monkeypatch.setattr(ScopeReviews, "_to_approve", then_changed)
    assert page.approve(item).status_code == 400
    assert len(reg.db.execute("SELECT id FROM registry_decisions")) == before
    assert stored(reg, "pending") == [] and len(stored(reg, "preview")) == 2


def test_a_repeated_apply_answers_only_for_its_own_run_and_approval(reg):
    put(reg, "I prefer tea")
    first = sort(reg)["run"]
    approval = approved(reg, Page(reg))
    applied = apply(reg, first, approval)
    put(reg, "I prefer cocoa", THEIRS)
    other = sort(reg)["run"]
    unrelated = says(reg, f"Remember {applied['run']}")
    for run, decision in ((other, approval), (first, unrelated)):
        with pytest.raises(RegistryError, match="no approved change"):
            apply(reg, run, decision)
    assert apply(reg, first, approval) == {**applied, "counts": {"already_done": 1}}


def test_publishing_keeps_the_answers_of_another_unfinished_run(reg):
    put(reg, "I prefer tea")
    other = QueuedPreview(reg, access=rp.operator(), model="model-z")._start(None)
    reg.db.execute(
        "INSERT INTO registry_scope_backfill (run_id, kind, decision_id) VALUES (?, ?, ?)",
        (other["run_id"], "answer", "dec_1"),
    )
    sort(reg)
    assert [oid for _, oid, _ in stored(reg, "answer")] == ["dec_1"]


def test_a_short_name_counts_as_a_name():
    names = {"li@example.com"}
    assert sb._names_person("I prefer what Li does", names)
    assert not sb._names_person("I prefer a list", names)


def test_a_missing_or_doubled_result_is_asked_again(reg):
    for drink in ("tea", "coffee", "cocoa"):
        put(reg, f"I prefer {drink}")

    def first_goes_wrong(results: list[dict]) -> list[dict]:
        if len(results) < 3:
            return results
        # The second is left out, and the third has two answers.
        return [results[0], {**results[2], "label": "unclear"}, results[2]]

    worker = Worker(reg, reply=first_goes_wrong)
    assert sort(reg, worker)["candidates"] == 3
    assert [len(read_prompt(prompt)) for prompt in worker.prompts] == [3, 2]


def test_the_page_names_what_apply_needs_and_counts_what_is_left(reg, monkeypatch):
    for drink in ("tea", "coffee"):
        put(reg, f"I prefer {drink}")
    run = sort(reg)["run"]
    page = Page(reg)
    approval = approved(reg, page)
    waiting = {"run": run, "approval": approval, "state": "approved", "count": 2}
    assert page.read() == [waiting]
    apply_one = sb.ScopeBackfill._apply_one
    for left in (1, 0):
        done = []

        def one_then_stops(self, *args, done=done):
            if done:
                raise RuntimeError("stopped")
            done.append(apply_one(self, *args))
            return done[0]

        with monkeypatch.context() as patch:
            patch.setattr(sb.ScopeBackfill, "_apply_one", one_then_stops)
            patch.setattr(ScopeReviews, "applied", lambda *args: None)
            if left:
                with pytest.raises(RuntimeError):
                    apply(reg, run, approval)
            else:
                apply(reg, run, approval)
        assert page.read() == ([{**waiting, "count": left}] if left else [])


def test_each_card_of_one_sign_in_is_dismissed_alone(reg):
    mine, theirs = put(reg, "Later maybe"), put(reg, "Perhaps maybe", THEIRS)
    # Somebody else's candidate keeps the preview.
    put(reg, "I prefer milk", Actor("agent", "agent-4", "model-x", owner="third@example.com"))
    sort(reg)
    reviews, both = ScopeReviews(reg), [OWNER, OTHER]
    access = ps.context_for_dashboard_user(ps.user(OWNER))
    items = reviews.for_page(both, access)
    (second,) = [i for i in items if i["unclear"][0]["decision_id"] == theirs]
    reviews.decline(both, second["run"], second["digest"])
    (left,) = reviews.for_page(both, access)
    assert left["unclear"][0]["decision_id"] == mine


def test_a_decision_that_becomes_personal_while_the_page_reads_is_left_out(reg, monkeypatch):
    for drink in ("tea", "coffee"):
        put(reg, f"I prefer {drink}")
    sort(reg)
    monkeypatch.setattr(scope_report, "_REPORT_CHUNK", 1)
    read, changed = scope_report.still_shared, []

    def then_changes(*args):
        for row, text in read(*args):
            yield row, text
            if not changed:
                changed.append(row["decision_id"])
                make_personal(reg, row["decision_id"])

    monkeypatch.setattr(scope_report, "still_shared", then_changes)
    (item,) = Page(reg).read()
    assert changed[0] not in json.dumps(item) and item["approve_with"] is None


def queued(reg, oid: str, seconds: float = 100, model: str = MODEL) -> tuple[ImportWorkStore, str]:
    backfiller = QueuedPreview(reg, access=rp.operator(), model=model)
    store = ImportWorkStore(reg)
    run = backfiller._start(None)
    (question,) = _questions(backfiller)
    body = {"prompt": question["text"], "model": model, "timeout_seconds": 10}
    shown = {oid: question["shown"]}
    until = time.time() + seconds
    return store, store.enqueue(run["run_id"], rp.CORPUS, body, until, (oid,), shown)


@pytest.mark.parametrize("answered", [False, True])
def test_the_queue_drops_the_texts_of_a_killed_job_after_its_deadline(reg, answered):
    store, work = queued(reg, put(reg, "I prefer tea"))
    if answered:
        reply = {"text": "I prefer tea", "actual_model": MODEL}
        assert store.answer(store.claim()["work_id"], reply)
    reg.db.execute(
        "UPDATE registry_import_work SET deadline_at = ? WHERE id = ?", (time.time() - 3600, work)
    )
    assert store.claim() is None
    assert "I prefer tea" not in repr(reg.db.execute("SELECT * FROM registry_import_work"))
    row = store.get(work)
    assert (row["state"], row["error_code"]) == (
        ("answered", "") if answered else ("failed", "no_worker_before_deadline")
    )


@pytest.mark.parametrize("when", ["queued", "claimed"])
def test_wording_of_a_switched_off_repository_is_not_handed_out(reg, monkeypatch, when):
    oid = put(reg, "I prefer tea")
    store, _ = queued(reg, oid)
    item = store.claim() if when == "claimed" else None
    off = frozenset({RepositoryKey("github", *reg.get(oid)["repo"].split("/"))})
    monkeypatch.setattr("mira.registry.repository_scope.disabled_repositories", lambda: off)
    if item is None:
        assert store.claim() is None
        return
    with store.sending(item["work_id"]) as until:
        assert until is None


def test_a_displaced_job_cannot_replace_the_preview_of_another_run(reg):
    oid = put(reg, "I prefer tea")
    first = QueuedPreview(reg, access=rp.operator(), model="model-z")
    old = first._start(None)
    now = sort(reg)["run"]
    assert now != old["run_id"]
    with pytest.raises(RegistryError, match="another job"):
        first.reviews.publish(old, [])
    assert stored(reg) == [("preview", oid, OWNER)]
    assert [item["run"] for item in Page(reg).read()] == [now]


def test_a_displaced_job_leaves_the_queue_of_its_successor_alone(reg, monkeypatch):
    oid = put(reg, "I prefer tea")
    first = job(reg)
    start, work = first._start, []

    def then_displaced(run_id):
        old = start(run_id)
        work.append(queued(reg, oid)[1])
        return old

    monkeypatch.setattr(first, "_start", then_displaced)
    monkeypatch.setattr(first, "_ask_all", lambda run: None)
    assert first.run()["status"] == "incomplete"
    row = ImportWorkStore(reg).get(work[0])
    assert row["state"] == "pending" and "I prefer tea" in row["body_json"]


def test_the_page_is_rendered_while_its_decisions_are_locked(reg, monkeypatch):
    ids = {put(reg, "I prefer tea"), put(reg, "Later maybe")}
    sort(reg)
    held: list[str] = []
    seen: list[set[str]] = []
    lock, render = Registry._object_lock, JSONResponse.render

    @contextmanager
    def locking(self, object_id):
        with lock(self, object_id):
            held.append(object_id)
            try:
                yield
            finally:
                held.remove(object_id)

    def rendering(self, content):
        if isinstance(content, dict) and "items" in content:
            seen.append(set(held))
        return render(self, content)

    monkeypatch.setattr(Registry, "_object_lock", locking)
    monkeypatch.setattr(JSONResponse, "render", rendering)
    assert len(Page(reg).read()) == 1
    # Every registry route then presents the finished body to its reader once more, which
    # can only hide wording.
    assert ids <= seen[0]


def test_a_takeover_ends_the_queued_work_of_every_other_run(reg):
    oid = put(reg, "I prefer tea")
    store, old = queued(reg, oid, model="model-z")
    displaced = store.get(old)["run_id"]
    _, new = queued(reg, oid)
    assert "I prefer tea" not in repr(store.get(old))
    assert store.claim()["work_id"] == f"{new}:1"
    assert ImportRuns(reg).get(displaced)["status"] == "incomplete"
    # It can still go on later.
    again = QueuedPreview(reg, access=rp.operator(), model="model-z")._start(displaced)
    assert again["run_id"] == displaced


def test_a_job_that_lost_its_run_asks_nothing_more(reg, monkeypatch):
    put(reg, "I prefer tea")
    first = job(reg)
    old = first._start(None)
    job(reg)._start(None)
    monkeypatch.setattr(first, "_ask_worker", lambda *args: pytest.fail("asked"))
    with pytest.raises(RegistryError, match="another job"):
        first._ask_all(old)


def test_an_approval_saved_while_the_page_reads_is_shown_once(reg, monkeypatch):
    put(reg, "I prefer tea")
    run = sort(reg)["run"]
    page = Page(reg)
    (item,) = page.read()
    rows, saved = ScopeReviews._rows, []

    def then_approved(self, *args):
        found = rows(self, *args)
        if not saved:
            saved.append(run)
            assert page.approve(item).status_code == 200
        return found

    monkeypatch.setattr(ScopeReviews, "_rows", then_approved)
    assert [shown["run"] for shown in Page(reg).read()] == [run]
    assert [shown["state"] for shown in Page(reg).read()] == ["approved"]


def test_a_job_displaced_before_it_queues_a_prompt_queues_none(reg, monkeypatch):
    put(reg, "I prefer tea")
    monkeypatch.setattr(sb, "WAIT_SECONDS", 1)
    monkeypatch.setattr(sb, "MAX_FAILURES", 1)
    first = job(reg)
    current, successor = first._current, []

    def then_displaced(batch):
        texts = current(batch)
        successor.append(job(reg)._start(None)["run_id"])
        return texts

    monkeypatch.setattr(first, "_current", then_displaced)
    assert first.run()["run"] == successor[0]
    assert reg.db.execute("SELECT id FROM registry_import_work") == []
    assert ImportRuns(reg).get(successor[0])["status"] == "running"


def test_an_answer_reads_only_the_preview_that_it_is_for(reg, monkeypatch):
    put(reg, "I prefer tea")
    sort(reg)
    page = Page(reg)
    approved(reg, page)
    second = put(reg, "I prefer coffee")
    sort(reg)
    item = next(shown for shown in page.read() if shown["state"] == "waiting")
    rows, read = ScopeReviews._rows, []

    def counting(self, *args):
        found = rows(self, *args)
        read.extend(row["decision_id"] for row in found)
        return found

    monkeypatch.setattr(ScopeReviews, "_rows", counting)
    assert page.approve(item).status_code == 200
    assert set(read) == {second}
