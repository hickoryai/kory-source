"""Git rule snapshots: sync, merge refresh, freshness, inventory and the Git-only latch."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Generator
from pathlib import Path

import pytest

from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.index.store import IndexStore
from mira.registry.repo_rules import inventory, mirror
from mira.registry.repo_rules import review as rules_review
from mira.registry.repo_rules.resolve import TreeEntry

ROOT = "# Rules\n\n- Every change needs a test.\n- Never leave print statements.\n"


class FakeReader:
    """GitHub as a dict. Counts calls so tests can prove nothing was read."""

    def __init__(self, files: dict[str, str], head: str = "1" * 40) -> None:
        self.files = dict(files)
        self.head_sha = head
        self.calls: list[str] = []
        self.fail_head = False
        self.fail_blob: set[str] = set()
        # Runs once, inside head(): something that happens while a read is running.
        self.during_read: Callable[[], None] | None = None

    def commit(self, files: dict[str, str], head: str) -> None:
        self.files = dict(files)
        self.head_sha = head

    def head(self, repo: str) -> str:
        self.calls.append(f"head {repo}")
        if self.during_read is not None:
            hook, self.during_read = self.during_read, None
            hook()
        if self.fail_head:
            raise mirror.RulesReadError("GitHub returned HTTP 502")
        return self.head_sha

    def tree(self, repo: str, commit: str) -> dict[str, TreeEntry]:
        self.calls.append(f"tree {repo}")
        return {p: TreeEntry(hashlib.sha1(t.encode()).hexdigest()) for p, t in self.files.items()}

    def blob(self, repo: str, sha: str) -> str:
        self.calls.append(f"blob {sha[:7]}")
        for path, text in self.files.items():
            if hashlib.sha1(text.encode()).hexdigest() == sha:
                if path in self.fail_blob:
                    raise mirror.RulesReadError("GitHub returned HTTP 500")
                return text
        raise mirror.RulesReadError("GitHub returned HTTP 404")


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[AppDatabase, None, None]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MIRA_GITHUB_APP_ID", raising=False)
    database = AppDatabase(url="", admin_password="pw")
    monkeypatch.setattr(api, "_app_db", database)
    database.register_repo("acme", "svc", installation_id=1)
    database.register_repo("acme", "web", installation_id=1)
    yield database
    database.close()


def repo_rule(owner: str, repo: str, title: str, content: str) -> None:
    store = IndexStore.open(owner, repo)
    try:
        store.upsert_review_context(title=title, content=content)
    finally:
        store.close()


def row(db: AppDatabase, repo: str = "svc") -> dict:
    got = db.get_rule_source("acme", repo)
    assert got is not None
    return got


def sources(db: AppDatabase, repo: str = "svc") -> list[str]:
    return [s["path"] for s in json.loads(row(db, repo)["ruleset"])["sources"]]


# ── sync and merge refresh ──────────────────────────────────────────────


def test_sync_stores_the_default_branch_rules_at_its_head(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT, "api/AGENTS.md": "- Validate input.\n"})
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    assert result.status == "synced" and result.revision == "1" * 40
    got = row(db)
    assert got["revision"] == "1" * 40 and got["synced_at"] == 1000.0
    assert sources(db) == ["AGENTS.md", "api/AGENTS.md"]
    assert json.loads(got["summary"])["rule_files"] == 2


def test_merged_adds_edits_moves_and_removals_replace_the_snapshot(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT, "api/AGENTS.md": "- Validate input.\n"})
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    reader.commit(
        {
            "AGENTS.md": ROOT + "- Added after merge.\n",  # edit
            "server/api/AGENTS.md": "- Validate input.\n",  # move
            "web/AGENTS.md": "- New folder rule.\n",  # add
        },
        "2" * 40,
    )
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader)
    assert result.status == "synced"
    assert sources(db) == ["AGENTS.md", "web/AGENTS.md", "server/api/AGENTS.md"]  # broadest first
    rules = json.loads(row(db)["ruleset"])["rules"]
    assert "Added after merge" in [r["title"] for r in rules]
    assert row(db)["revision"] == "2" * 40
    reader.commit({"AGENTS.md": ROOT}, "3" * 40)  # removals
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    assert sources(db) == ["AGENTS.md"]


def test_an_unchanged_head_reads_nothing_more_and_unchanged_blobs_are_reused(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT, "api/AGENTS.md": "- Validate input.\n"})
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    reader.calls.clear()
    assert mirror.sync_repo("acme", "svc", db=db, reader=reader).status == "unchanged"
    assert reader.calls == ["head acme/svc"]
    reader.commit({"AGENTS.md": ROOT, "api/AGENTS.md": "- Changed.\n"}, "2" * 40)
    reader.calls.clear()
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    assert [c for c in reader.calls if c.startswith("blob")] == [
        f"blob {hashlib.sha1(b'- Changed.' + bytes([10])).hexdigest()[:7]}"
    ]


def test_a_rule_file_read_failure_keeps_the_old_snapshot_and_records_the_error(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT})
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    reader.commit({"AGENTS.md": ROOT, "api/AGENTS.md": "- New.\n"}, "2" * 40)
    reader.fail_blob = {"api/AGENTS.md"}
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 2000.0)
    assert result.status == "failed"
    got = row(db)
    assert got["revision"] == "1" * 40 and sources(db) == ["AGENTS.md"]
    assert "HTTP 500" in got["error"] and got["error_since"] == 2000.0


def test_unregistered_repositories_are_refused_before_any_github_call(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT})
    assert mirror.sync_repo("other", "repo", db=db, reader=reader).status == "refused"
    assert mirror.sync_repo("acme", "svc", db=db, reader=reader, platform="gitlab").status == (
        "refused"
    )
    assert reader.calls == []
    assert db.get_rule_source("other", "repo") is None


def test_push_to_the_default_branch_marks_pending_and_syncs(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT}, head="4" * 40)
    payload = {
        "ref": "refs/heads/main",
        "after": "4" * 40,
        "repository": {"name": "svc", "owner": {"login": "acme"}, "default_branch": "main"},
    }
    mirror.on_push(payload, db=db, reader=reader)
    got = row(db)
    assert got["revision"] == "4" * 40 and got["pending_revision"] == ""
    reader.calls.clear()
    mirror.on_push({**payload, "ref": "refs/heads/feature"}, db=db, reader=reader)
    mirror.on_push(
        {**payload, "repository": {**payload["repository"], "name": "unknown"}},
        db=db,
        reader=reader,
    )
    assert reader.calls == []


def push(after: str) -> dict:
    return {
        "ref": "refs/heads/main",
        "after": after,
        "repository": {"name": "svc", "owner": {"login": "acme"}, "default_branch": "main"},
    }


B, C, D = "b" * 40, "c" * 40, "d" * 40


def test_a_delayed_older_webhook_converges_to_fresh_when_the_read_confirms_the_head(
    db: AppDatabase,
):
    reader = FakeReader({"AGENTS.md": ROOT}, head=C)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    # The webhook for B (merged before C) arrives late. The read it triggers sees C.
    mirror.on_push(push(B), db=db, reader=reader, clock=lambda: 1100.0)
    got = row(db)
    assert got["revision"] == C and got["pending_revision"] == ""
    assert mirror.freshness(got, 1100.0 + mirror.CATCH_UP_SECONDS + 1).status == "fresh"


def test_a_delayed_older_webhook_without_a_reader_clears_on_the_next_check(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT}, head=C)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    mirror.on_push(push(B), db=db, clock=lambda: 1100.0)  # no GitHub App: recorded only
    assert mirror.freshness(row(db), 1150.0).status == "catching_up"
    # The hourly check finds C unchanged; that confirms the branch, so B is cleared.
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1200.0)
    assert result.status == "unchanged"
    got = row(db)
    assert got["pending_revision"] == "" and got["checked_at"] == 1200.0
    assert mirror.freshness(got, 1200.0 + mirror.CATCH_UP_SECONDS + 1).status == "fresh"


def test_a_merge_seen_during_a_read_stays_pending_until_a_read_covers_it(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT}, head=C)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    reader.during_read = lambda: db.record_rule_source_pending("acme", "svc", D, 1100.5)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1100.0)
    got = row(db)
    assert got["revision"] == C and got["pending_revision"] == D
    assert mirror.freshness(got, 1101.0).status == "catching_up"
    reader.commit({"AGENTS.md": ROOT + "- Merged in D.\n"}, D)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1200.0)
    got = row(db)
    assert got["revision"] == D and got["pending_revision"] == ""
    assert mirror.freshness(got, 1201.0).status == "fresh"


def test_a_webhook_for_the_head_seen_during_the_read_is_cleared(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT}, head=C)
    reader.during_read = lambda: db.record_rule_source_pending("acme", "svc", C, 1000.5)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    assert row(db)["pending_revision"] == ""


# ── syncs on separate service instances ─────────────────────────────────


@pytest.fixture
def instances(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each sync gets its own lock, as on a separate process."""
    monkeypatch.setattr(mirror, "_lock_for", lambda key: threading.Lock())


@pytest.mark.usefixtures("instances")
def test_an_older_read_never_replaces_a_newer_snapshot_from_another_instance(db: AppDatabase):
    old = FakeReader({"AGENTS.md": ROOT}, head=B)
    new = FakeReader({"AGENTS.md": ROOT, "web/AGENTS.md": "- Only in C.\n"}, head=C)
    later = {}

    def other_instance() -> None:
        later["result"] = mirror.sync_repo("acme", "svc", db=db, reader=new, clock=lambda: 1001.0)

    old.during_read = other_instance
    result = mirror.sync_repo("acme", "svc", db=db, reader=old, clock=lambda: 1000.0)
    assert later["result"].status == "synced"
    got = row(db)
    assert got["revision"] == C and got["checked_at"] == 1001.0
    assert sources(db) == ["AGENTS.md", "web/AGENTS.md"]
    # The slower, older read serves the newer stored snapshot instead of its own.
    assert result.status == "superseded" and result.revision == C
    assert result.ruleset is not None and result.ruleset.revision == C
    review = rules_review.load_sync("acme", "svc", db=db, reader=FakeReader({}, head=C))
    assert review.status == rules_review.CURRENT and review.revision == C


@pytest.mark.usefixtures("instances")
def test_an_older_unchanged_check_does_not_roll_back_a_newer_revision(db: AppDatabase):
    old = FakeReader({"AGENTS.md": ROOT}, head=B)
    mirror.sync_repo("acme", "svc", db=db, reader=old, clock=lambda: 900.0)
    new = FakeReader({"AGENTS.md": ROOT + "- Added in C.\n"}, head=C)
    old.during_read = lambda: mirror.sync_repo(
        "acme", "svc", db=db, reader=new, clock=lambda: 1001.0
    )
    result = mirror.sync_repo("acme", "svc", db=db, reader=old, clock=lambda: 1000.0)
    assert result.status == "superseded"
    got = row(db)
    assert got["revision"] == C and got["checked_at"] == 1001.0
    assert "Added in C" in got["ruleset"]


def consistent(db: AppDatabase) -> dict:
    """The advertised revision, the snapshot and its file list all agree."""
    got = row(db)
    assert json.loads(got["ruleset"])["revision"] == got["revision"]
    assert sorted(json.loads(got["files"])) == sources_sorted(db)
    return got


def sources_sorted(db: AppDatabase) -> list[str]:
    return sorted(sources(db))


@pytest.mark.usefixtures("instances")
def test_a_later_unchanged_check_does_not_relabel_a_snapshot_saved_during_it(db: AppDatabase):
    """Seed B. Instance A starts, then B starts and finds B unchanged; before B
    writes, A reads C after a merge and saves it. B must not stamp revision B onto
    C's snapshot."""
    at_b = FakeReader({"AGENTS.md": ROOT}, head=B)
    mirror.sync_repo("acme", "svc", db=db, reader=at_b, clock=lambda: 900.0)
    at_c = FakeReader({"AGENTS.md": ROOT, "web/AGENTS.md": "- Only in C.\n"}, head=C)
    at_b.during_read = lambda: mirror.sync_repo(
        "acme", "svc", db=db, reader=at_c, clock=lambda: 1000.0
    )  # instance A: began first, saves while B is reading
    result = mirror.sync_repo("acme", "svc", db=db, reader=at_b, clock=lambda: 1001.0)
    assert result.status == "superseded" and result.revision == C
    assert result.ruleset is not None and result.ruleset.revision == C
    got = consistent(db)
    assert got["revision"] == C and got["checked_at"] == 1000.0
    assert sources(db) == ["AGENTS.md", "web/AGENTS.md"]
    # A later check of C reuses a snapshot that really is C.
    again = mirror.sync_repo("acme", "svc", db=db, reader=at_c, clock=lambda: 1100.0)
    assert again.status == "unchanged" and again.ruleset.revision == C
    assert consistent(db)["revision"] == C


def test_a_row_whose_snapshot_disagrees_with_its_revision_is_read_again(db: AppDatabase):
    at_b = FakeReader({"AGENTS.md": ROOT}, head=B)
    mirror.sync_repo("acme", "svc", db=db, reader=at_b, clock=lambda: 900.0)
    db.update_rule_source("acme", "svc", {"revision": C})  # a row written before the guard
    at_c = FakeReader({"AGENTS.md": ROOT, "web/AGENTS.md": "- Only in C.\n"}, head=C)
    result = mirror.sync_repo("acme", "svc", db=db, reader=at_c, clock=lambda: 1000.0)
    assert result.status == "synced"
    assert consistent(db)["revision"] == C and sources(db) == ["AGENTS.md", "web/AGENTS.md"]


@pytest.mark.usefixtures("instances")
def test_the_latch_needs_the_row_that_proved_parity(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
):
    """A read at C proves parity, but before it latches another instance replaces
    the row with D, which drops the rule. The latch must not land on D."""
    db.upsert_global_rule("Docs", "Document every public function.")
    at_c = FakeReader({"AGENTS.md": ROOT + "- Document every public function.\n"}, head=C)
    at_d = FakeReader({"AGENTS.md": ROOT}, head=D)
    clear = db.clear_rule_source_pending
    hooks = [lambda: mirror.sync_repo("acme", "svc", db=db, reader=at_d, clock=lambda: 1001.0)]

    def clear_then_replace(*args, **kwargs) -> None:
        clear(*args, **kwargs)
        if hooks:  # after C's write, before C's latch
            hooks.pop()()

    monkeypatch.setattr(db, "clear_rule_source_pending", clear_then_replace)
    result = mirror.sync_repo("acme", "svc", db=db, reader=at_c, clock=lambda: 1000.0)
    assert not hooks and result.status == "superseded" and result.revision == D
    got = consistent(db)
    assert got["revision"] == D and got["cutover_revision"] == ""
    report = inventory.from_json(json.loads(got["inventory"]))
    assert report is not None and not report.parity
    review = rules_review.load_sync("acme", "svc", db=db, reader=at_d)
    assert not review.git_only


@pytest.mark.usefixtures("instances")
def test_a_newer_failed_read_before_the_latch_keeps_dashboard_rules(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
):
    """Read A saves B with parity; before A latches, a later read fails. The latest
    read says Git rules may be stale, so A must not switch the repository over."""
    at_b = FakeReader({"AGENTS.md": ROOT}, head=B)
    failing = FakeReader({"AGENTS.md": ROOT}, head=C)
    failing.fail_head = True
    clear = db.clear_rule_source_pending
    hooks = [lambda: mirror.sync_repo("acme", "svc", db=db, reader=failing, clock=lambda: 1001.0)]

    def clear_then_fail(*args, **kwargs) -> None:
        clear(*args, **kwargs)
        if hooks:  # after A's write, just before A's latch
            hooks.pop()()

    monkeypatch.setattr(db, "clear_rule_source_pending", clear_then_fail)
    result = mirror.sync_repo("acme", "svc", db=db, reader=at_b, clock=lambda: 1000.0)
    assert not hooks
    got = row(db)
    assert got["cutover_revision"] == "" and got["checked_at"] == 1001.0
    assert "HTTP 502" in got["error"] and got["revision"] == B
    assert json.loads(got["inventory"])["parity"] is True  # parity was proved, not latched
    assert result.status == "superseded"
    loaded = rules_review.load_sync("acme", "svc", db=db, reader=failing)
    assert loaded.status == rules_review.STALE and not loaded.git_only
    # The next successful read with parity switches the repository over (the hook
    # has run, so the wrapper only passes through now). load_sync read on the real
    # clock, so this read starts after that.
    mirror.sync_repo("acme", "svc", db=db, reader=at_b, clock=lambda: 1e10)
    got = row(db)
    assert got["cutover_revision"] == B and got["error"] == ""


@pytest.mark.usefixtures("instances")
def test_an_older_failed_read_does_not_mark_a_newer_snapshot_as_failing(db: AppDatabase):
    old = FakeReader({"AGENTS.md": ROOT}, head=B)
    old.fail_head = True
    new = FakeReader({"AGENTS.md": ROOT}, head=C)
    old.during_read = lambda: mirror.sync_repo(
        "acme", "svc", db=db, reader=new, clock=lambda: 1001.0
    )
    result = mirror.sync_repo("acme", "svc", db=db, reader=old, clock=lambda: 1000.0)
    # It lost to a newer successful read, so it serves that snapshot.
    assert result.status == "superseded" and result.revision == C
    assert result.ruleset is not None and result.ruleset.revision == C
    got = row(db)
    assert got["revision"] == C and got["error"] == "" and got["error_since"] == 0
    assert mirror.freshness(got, 1002.0).status == "fresh"
    review = rules_review.load_sync("acme", "svc", db=db, reader=FakeReader({}, head=C))
    assert review.status == rules_review.CURRENT and review.revision == C


@pytest.mark.usefixtures("instances")
def test_an_older_read_cannot_clear_a_newer_failure(db: AppDatabase):
    """The older read resolves B; a newer read fails after that; then the older one
    finishes. The failure stands: the branch was last seen failing, not at B."""
    seed = FakeReader({"AGENTS.md": ROOT}, head=B)
    mirror.sync_repo("acme", "svc", db=db, reader=seed, clock=lambda: 900.0)
    old = FakeReader({"AGENTS.md": ROOT + "- Older read.\n"}, head=D)
    failing = FakeReader({"AGENTS.md": ROOT}, head=C)
    failing.fail_head = True
    later = {}

    def newer_fails() -> None:
        later["r"] = mirror.sync_repo("acme", "svc", db=db, reader=failing, clock=lambda: 1001.0)

    # The older read's head() returns D after the newer read has failed.
    old.during_read = newer_fails
    result = mirror.sync_repo("acme", "svc", db=db, reader=old, clock=lambda: 1000.0)
    assert later["r"].status == "failed"
    got = row(db)
    assert "HTTP 502" in got["error"] and got["checked_at"] == 1001.0
    assert got["revision"] == B  # the older read's D was not stored
    assert mirror.freshness(got, 1002.0).status == "catching_up"
    assert result.status == "superseded"
    # Reviews say the rules may be stale, with the stored error.
    loaded = rules_review.load_sync("acme", "svc", db=db, reader=failing)
    assert loaded.status == rules_review.STALE and "HTTP 502" in loaded.reason


def test_a_snapshot_that_is_not_an_object_is_rebuilt(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT}, head=C)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    db.update_rule_source("acme", "svc", {"ruleset": "[]"})
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1100.0)
    assert result.status == "synced"
    assert json.loads(row(db)["ruleset"])["revision"] == C


@pytest.mark.usefixtures("instances")
def test_a_newer_read_replaces_an_older_snapshot_saved_after_it_started(db: AppDatabase):
    """The reverse order: the later-started read lands last and wins as usual."""
    first = FakeReader({"AGENTS.md": ROOT}, head=B)
    second = FakeReader({"AGENTS.md": ROOT + "- Added in C.\n"}, head=C)
    second.during_read = lambda: mirror.sync_repo(
        "acme", "svc", db=db, reader=first, clock=lambda: 1000.0
    )
    result = mirror.sync_repo("acme", "svc", db=db, reader=second, clock=lambda: 1001.0)
    assert result.status == "synced"
    assert row(db)["revision"] == C and row(db)["checked_at"] == 1001.0


def test_a_linked_document_that_failed_to_read_is_retried_at_the_same_head(db: AppDatabase):
    files = {"AGENTS.md": "Read [the guide](docs/guide.md).\n", "docs/guide.md": "- Guide rule.\n"}
    reader = FakeReader(files, head=C)
    reader.fail_blob = {"docs/guide.md"}
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    gaps = json.loads(row(db)["ruleset"])["gaps"]
    assert [g["reason"] for g in gaps if g["target"] == "docs/guide.md"] == ["unreadable"]
    reader.fail_blob = set()
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1100.0)
    assert result.status == "synced"
    stored = json.loads(row(db)["ruleset"])
    assert "docs/guide.md" in [s["path"] for s in stored["sources"]]
    assert not [g for g in stored["gaps"] if g["reason"] == "unreadable"]
    # Complete now, so the next check at the same head reuses it.
    assert mirror.sync_repo("acme", "svc", db=db, reader=reader).status == "unchanged"


def test_a_branch_delete_webhook_records_nothing_pending(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT}, head=C)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    mirror.on_push(push("0" * 40), db=db, clock=lambda: 1100.0)  # no reader: record only
    got = row(db)
    assert got["pending_revision"] == "" and mirror.freshness(got, 1101.0).status == "fresh"


def test_token_errors_keep_their_text_out_of_the_stored_error(db: AppDatabase):
    def token_for(repo: str) -> str:
        raise RuntimeError("SUPERSECRET key at /private/path")

    reader = mirror.GitHubRulesReader(token_for, api="https://github.example.com/api/v3")
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    assert result.status == "failed" and "RuntimeError" in result.error
    got = row(db)
    assert "SUPERSECRET" not in got["error"]
    assert "SUPERSECRET" not in mirror.freshness(got, 1001.0).reason
    loaded = rules_review.load_sync("acme", "svc", db=db, reader=reader)
    assert "SUPERSECRET" not in loaded.section([], [])


def test_a_repository_list_error_fails_the_sync_without_raising(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "get_repo", broken)
    reader = FakeReader({"AGENTS.md": ROOT})
    result = mirror.sync_repo("acme", "svc", db=db, reader=reader)
    assert result.status == "failed" and "RuntimeError" in result.error
    assert reader.calls == []
    mirror.on_push(push(C), db=db, reader=reader)  # never raises


# ── freshness ───────────────────────────────────────────────────────────


def test_freshness_states():
    assert mirror.freshness(None, 0).status == "never"
    base = {"revision": "a" * 40, "checked_at": 1000.0}
    assert mirror.freshness(base, 1000.0 + 60).status == "fresh"
    assert mirror.freshness(base, 1000.0 + mirror.CHECK_SECONDS + 1).status == "stale"
    failing = {**base, "error": "GitHub returned HTTP 502", "error_since": 1000.0}
    assert mirror.freshness(failing, 1000.0 + 60).status == "catching_up"
    stale = mirror.freshness(failing, 1000.0 + mirror.CATCH_UP_SECONDS + 1)
    assert stale.status == "stale" and "HTTP 502" in stale.reason
    pending = {**base, "pending_revision": "b" * 40, "pending_since": 1000.0}
    assert mirror.freshness(pending, 1000.0 + 60).status == "catching_up"
    assert mirror.freshness(pending, 1000.0 + mirror.CATCH_UP_SECONDS + 1).status == "stale"
    assert mirror.freshness({**pending, "pending_revision": "a" * 40}, 1060.0).status == "fresh"


# ── inventory and the Git-only latch ────────────────────────────────────


def test_no_dashboard_rules_means_parity_and_git_only_at_once(db: AppDatabase):
    mirror.sync_repo("acme", "svc", db=db, reader=FakeReader({"AGENTS.md": ROOT}))
    got = row(db)
    assert got["cutover_revision"] == "1" * 40
    assert json.loads(got["inventory"])["parity"] is True


def test_unmatched_dashboard_rules_keep_the_repository_in_preparation(db: AppDatabase):
    db.upsert_global_rule("No prints", "Never leave print statements.")
    repo_rule("acme", "svc", "Tests", "Every change needs a test.")
    repo_rule("acme", "svc", "Docs", "Document every public function.")
    reader = FakeReader({"AGENTS.md": ROOT})
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 1000.0)
    got = row(db)
    assert got["cutover_revision"] == ""
    report = inventory.from_json(json.loads(got["inventory"]))
    assert report is not None and not report.parity
    assert [(m.kind, m.title, m.status) for m in report.matches] == [
        ("global", "No prints", inventory.VERIFIED),
        ("repo", "Tests", inventory.VERIFIED),
        ("repo", "Docs", inventory.MISSING),
    ]
    assert report.matches[0].locations[0].path == "AGENTS.md"
    assert report.matches[0].locations[0].line == 4

    # A merged Git rule covering the last one switches the repository over.
    reader.commit({"AGENTS.md": ROOT + "- Document every public function.\n"}, "2" * 40)
    mirror.sync_repo("acme", "svc", db=db, reader=reader, clock=lambda: 5000.0)
    got = row(db)
    assert got["cutover_revision"] == "2" * 40 and got["cutover_at"] == 5000.0


def test_the_latch_is_never_cleared(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT})
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    assert row(db)["cutover_revision"] == "1" * 40
    reader.commit({"AGENTS.md": "- Something else.\n"}, "2" * 40)
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    db.latch_rule_cutover("acme", "svc", "2" * 40, 1.0, read_id=row(db)["read_id"])
    assert row(db)["cutover_revision"] == "1" * 40


def test_a_global_rule_missing_from_one_repository_blocks_only_that_repository(db: AppDatabase):
    db.upsert_global_rule("No prints", "Never leave print statements.")
    mirror.sync_repo("acme", "svc", db=db, reader=FakeReader({"AGENTS.md": ROOT}))
    mirror.sync_repo("acme", "web", db=db, reader=FakeReader({"AGENTS.md": "- Other.\n"}))
    assert row(db, "svc")["cutover_revision"] == "1" * 40
    assert row(db, "web")["cutover_revision"] == ""


def test_a_nested_only_equivalent_is_a_scope_mismatch_not_parity(db: AppDatabase):
    db.upsert_global_rule("No prints", "Never leave print statements.")
    reader = FakeReader(
        {"AGENTS.md": "- Other.\n", "api/AGENTS.md": "- Never leave print statements.\n"}
    )
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    got = row(db)
    assert got["cutover_revision"] == ""
    (match,) = inventory.from_json(json.loads(got["inventory"])).matches
    assert match.status == inventory.SCOPE_MISMATCH
    assert match.locations[0].scopes == ("api",)


def test_a_disabled_global_rule_does_not_count(db: AppDatabase):
    rule = db.upsert_global_rule("Old", "Something nobody wants.")
    db.toggle_global_rule(rule.id)
    mirror.sync_repo("acme", "svc", db=db, reader=FakeReader({"AGENTS.md": ROOT}))
    assert row(db)["cutover_revision"] == "1" * 40


def test_an_unreadable_dashboard_blocks_parity(db: AppDatabase, monkeypatch: pytest.MonkeyPatch):
    def broken(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(inventory, "active_dashboard_rules", broken)
    mirror.sync_repo("acme", "svc", db=db, reader=FakeReader({"AGENTS.md": ROOT}))
    got = row(db)
    assert got["cutover_revision"] == ""
    assert "store down" in json.loads(got["inventory"])["error"]


# ── one pinned revision per review ──────────────────────────────────────


def test_review_load_is_current_after_syncing_a_head_that_moved(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT})
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    reader.commit({"AGENTS.md": ROOT, "api/AGENTS.md": "- Validate.\n"}, "2" * 40)
    rules = rules_review.load_sync("acme", "svc", db=db, reader=reader)
    assert rules.status == rules_review.CURRENT and rules.revision == "2" * 40
    assert rules.ruleset is not None and rules.ruleset.revision == "2" * 40


def test_review_load_falls_back_to_a_stale_snapshot_and_says_so(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT})
    mirror.sync_repo("acme", "svc", db=db, reader=reader)
    reader.fail_head = True
    rules = rules_review.load_sync("acme", "svc", db=db, reader=reader)
    assert rules.status == rules_review.STALE and rules.revision == "1" * 40
    section = rules.section(["x.py"], [])
    assert "may be stale" in section and "HTTP 502" in section


def test_review_load_with_no_snapshot_is_unavailable(db: AppDatabase):
    reader = FakeReader({"AGENTS.md": ROOT})
    reader.fail_head = True
    rules = rules_review.load_sync("acme", "svc", db=db, reader=reader)
    assert rules.status == rules_review.UNAVAILABLE and rules.ruleset is None
    assert "Repository rules unavailable" in rules.section(["x.py"], [])
    assert rules_review.load_sync("acme", "svc", "gitlab", db=db).status == (
        rules_review.UNAVAILABLE
    )
    unregistered = rules_review.load_sync("nobody", "repo", db=db, reader=reader)
    assert unregistered.status == rules_review.UNAVAILABLE
    assert unregistered.section(["x.py"], ["AGENTS.md"]) == ""  # never expected, so quiet


def test_without_github_credentials_a_stored_snapshot_is_used_as_stale(db: AppDatabase):
    mirror.sync_repo("acme", "svc", db=db, reader=FakeReader({"AGENTS.md": ROOT}))
    rules = rules_review.load_sync("acme", "svc", db=db)
    assert rules.status == rules_review.STALE and rules.ruleset is not None
