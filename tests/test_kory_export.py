"""Export kory CLI session state (sessions.db + shards) into session-history bundles."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

from mira.registry.db import RegistryDB
from mira.registry.imports import Candidate
from mira.registry.kory_export import export_kory
from mira.registry.model import RegistryError
from mira.registry.service import Registry
from mira.registry.session_history import SessionHistoryImporter, main
from tests import registry_policy as rp
from tests.server_db import fresh_database, server_url

USER = "owner@example.com"
REPO = "example-a/widget"
T0 = 1_790_000_000

SCHEMA = """
CREATE TABLE sessions (
    router_session_id TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    model TEXT NOT NULL,
    downstream_session_id TEXT NOT NULL,
    cwd TEXT NOT NULL,
    additional_directories TEXT NOT NULL DEFAULT '[]',
    title TEXT,
    parent_session_id TEXT,
    kind TEXT NOT NULL DEFAULT 'primary',
    created_at INTEGER,
    updated_at INTEGER,
    git_branch TEXT,
    git_sha TEXT
);
CREATE TABLE session_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    router_session_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    role TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT,
    model TEXT
);
CREATE TABLE planner_runs (session_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, document TEXT NOT NULL);
"""
SHARD_META = """
CREATE TABLE shard_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    tag TEXT NOT NULL, cwd TEXT NOT NULL, created_at INTEGER NOT NULL, schema_version INTEGER NOT NULL
);
"""


class Classifier:
    """Every passage that opens with "We decided" yields its first sentence."""

    corpus_id = rp.CORPUS
    model = "example/extractor"

    def __init__(self):
        self.seen: list[str] = []

    def validate_configuration(self):
        pass

    def classify(self, passages):
        found = []
        for p in passages:
            self.seen.append(p.text)
            if p.text.startswith("We decided"):
                quote = p.text[: p.text.index(".") + 1]
                found.append(
                    Candidate(
                        p.start,
                        p.start + len(quote),
                        quote,
                        p.section,
                        "source quote",
                        extractor_model=self.model,
                    )
                )
        return found


def _db(path: Path, *, shard_cwd: str = "") -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA + (SHARD_META if shard_cwd else ""))
    if shard_cwd:
        conn.execute(
            "INSERT INTO shard_meta VALUES (1, ?, ?, ?, 1)", (path.stem[9:], shard_cwd, T0)
        )
    return conn


def _session(conn, sid, cwd, *, parent=None, kind="primary", extra="[]", at=T0, branch="main"):
    conn.execute(
        "INSERT INTO sessions (router_session_id, agent, model, downstream_session_id, cwd,"
        " additional_directories, parent_session_id, kind, created_at, updated_at, git_branch)"
        " VALUES (?, 'example-agent', 'example/model', 'down', ?, ?, ?, ?, ?, ?, ?)",
        (sid, cwd, extra, parent, kind, at, at, branch),
    )


def _log(conn, sid, kind, role, summary, detail=None, ts=T0):
    conn.execute(
        "INSERT INTO session_log (router_session_id, ts, kind, role, summary, detail)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (sid, ts, kind, role, summary, None if detail is None else json.dumps(detail)),
    )
    conn.execute("UPDATE sessions SET updated_at = ? WHERE router_session_id = ?", (ts, sid))


def _prompt(conn, sid, text, ts=T0, kind="user_prompt"):
    _log(conn, sid, kind, "user", text, {"prompt": [{"type": "text", "text": text}]}, ts)


def _reply(conn, sid, text, ts=T0):
    # The router cuts the summary short and keeps the full reply in the detail.
    _log(conn, sid, "agent_response", "agent", text[:20], {"text": text}, ts)


def _noise(conn, sid, secret):
    chunk = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": secret}}
    _log(conn, sid, "session_update", "agent", "", chunk)
    _log(conn, sid, "tool_call", "tool", f"read {secret}", {"rawInput": secret})
    _log(conn, sid, "agent_progress", "agent", "...")
    _log(conn, sid, "context_injection", "router", "", {"prompt": secret})
    _log(conn, sid, "agent_response", "agent", "", {"stop_reason": "end_turn"})


def _shard(state: Path, cwd: str) -> Path:
    tag = hashlib.sha256(cwd.encode()).hexdigest()[:32]
    return state / "shards" / f"sessions-{tag}.db"


@pytest.fixture
def state(tmp_path):
    """Two organizations' folders on one workstation, a legacy db and one shard each."""
    work = tmp_path / "work"
    org_a, org_b, sibling = work / "org-a", work / "org-b", work / "org-a-other"
    for folder in (org_a / "widget", org_b / "gadget", sibling / "tool"):
        folder.mkdir(parents=True)
    # A link inside org A's folder that resolves into org B's.
    (org_a / "linked").symlink_to(org_b / "gadget")
    widget, gadget = str(org_a / "widget"), str(org_b / "gadget")
    root = tmp_path / "state"

    with closing(_db(_shard(root, widget), shard_cwd=widget)) as a:
        _session(a, "a-primary", widget)
        _prompt(a, "a-primary", "We decided to keep the widget API.")
        _noise(a, "a-primary", "ORG-A-TOOL-NOISE")
        _reply(a, "a-primary", "We decided the widget reply stays full length.")
        _session(a, "a-child", widget, parent="a-primary", kind="delegate", branch="feature")
        _prompt(a, "a-child", "We decided the brief is binding.")
        _session(a, "a-empty", widget)
        _noise(a, "a-empty", "ORG-A-TOOL-NOISE")
    with closing(_db(_shard(root, gadget), shard_cwd=gadget)) as b:
        _session(b, "b-primary", gadget)
        _prompt(b, "b-primary", "We decided ORG-B-SECRET stays private.")
        _reply(b, "b-primary", "ORG-B-SECRET reply.")
    with closing(_db(root / "sessions.db")) as legacy:
        _session(legacy, "a-legacy", widget, at=T0 - 86400)
        _prompt(legacy, "a-legacy", "We decided the legacy log counts.", ts=T0 - 86400)
        _session(legacy, "b-legacy", gadget)
        _prompt(legacy, "b-legacy", "ORG-B-SECRET legacy.")
        _session(legacy, "b-sibling", str(sibling / "tool"))
        _prompt(legacy, "b-sibling", "ORG-B-SECRET sibling prefix.")
        _session(legacy, "b-link", str(org_a / "linked"))
        _prompt(legacy, "b-link", "ORG-B-SECRET through a link.")
        _session(legacy, "b-extra", widget, extra=json.dumps([gadget]))
        _prompt(legacy, "b-extra", "ORG-B-SECRET as an extra folder.")
    return root, org_a, tmp_path


def _export(root, org_a, out, **kwargs):
    return export_kory(
        state_dir=root,
        cwd_prefixes=[str(org_a)],
        user=USER,
        out=out,
        repo=REPO,
        **kwargs,
    )


def _all_bytes(folder: Path) -> bytes:
    return b"".join(path.read_bytes() for path in folder.rglob("*") if path.is_file())


def _transcript(out: Path, sid: str) -> list[dict]:
    lines = (out / "sessions" / f"{sid}.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_cwd_prefix_isolates_one_organization(state):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    report = _export(root, org_a, out)
    assert report["databases_read"] == 3
    assert report["sessions_matched"] == 4  # a-primary, a-child, a-empty, a-legacy
    assert report["sessions_outside_prefix"] == 5
    assert report["sessions_exported"] == 3
    assert report["sessions_empty"] == 1
    names = sorted(path.name for path in (out / "sessions").iterdir())
    assert names == [
        f"{sid}{suffix}"
        for sid in ("a-child", "a-legacy", "a-primary")
        for suffix in (".jsonl", ".meta.json")
    ]
    everything = _all_bytes(out)
    assert b"ORG-B-SECRET" not in everything
    assert b"org-b" not in everything
    assert b"ORG-A-TOOL-NOISE" not in everything


def test_transcripts_keep_prompts_and_full_replies_and_the_sidecar(state):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    _export(root, org_a, out)
    stamp = "2026-09-21T14:13:20Z"
    assert _transcript(out, "a-primary") == [
        {"type": "user", "content": "We decided to keep the widget API.", "ts": stamp},
        {"type": "text", "content": "We decided the widget reply stays full length.", "ts": stamp},
    ]
    # A spawned session's brief is the spawning agent's, never a person's.
    assert _transcript(out, "a-child") == [
        {
            "type": "user",
            "content": "We decided the brief is binding.",
            "origin": "relay",
            "ts": stamp,
        }
    ]
    meta = json.loads((out / "sessions" / "a-child.meta.json").read_text())
    assert meta == {
        "id": "a-child",
        "model": "example/model",
        "branch": "feature",
        "repo": REPO,
        "cwd": str(org_a / "widget"),
        "started_at": stamp,
        "spawnedBy": "a-primary",
    }


def test_bundle_is_a_valid_session_history_bundle(state):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    report = _export(root, org_a, out)
    bundle = Path(report["bundle"])
    assert bundle == out / "bundles" / "0001"
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["user"] == USER
    assert {entry["source_id"].split("/")[1] for entry in manifest["files"]} == {
        "a-child.jsonl",
        "a-legacy.jsonl",
        "a-primary.jsonl",
    }
    assert {entry["meta"]["repo"] for entry in manifest["files"]} == {REPO}
    assert {entry["system"] for entry in manifest["files"]} == {"kory_code_session"}


def test_dry_run_writes_nothing(state):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    report = _export(root, org_a, out, dry_run=True)
    assert not out.exists()
    assert report["bundle"] is None
    assert sorted(item["id"] for item in report["sessions"]) == ["a-child", "a-legacy", "a-primary"]


def test_since_skips_older_sessions(state):
    root, org_a, tmp_path = state
    report = _export(root, org_a, tmp_path / "export", since="2026-09-21T00:00:00Z")
    assert report["sessions_before_since"] == 1
    assert report["sessions_exported"] == 2
    with pytest.raises(RegistryError, match="time zone"):
        _export(root, org_a, tmp_path / "other", since="2026-09-21T00:00:00")


def test_incremental_export_skips_unchanged_sessions(state):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    _export(root, org_a, out)
    again = _export(root, org_a, out)
    assert again["sessions_exported"] == 0
    assert again["sessions_unchanged"] == 3
    assert again["bundle"] is None
    with closing(sqlite3.connect(_shard(root, str(org_a / "widget")))) as conn:
        _prompt(conn, "a-primary", "We decided to add a second endpoint.", ts=T0 + 60)
        _noise(conn, "a-child", "ORG-A-TOOL-NOISE")  # New rows, no new text.
        conn.commit()
    grown = _export(root, org_a, out)
    assert grown["sessions_exported"] == 1
    assert grown["sessions_unchanged"] == 2
    manifest = json.loads((Path(grown["bundle"]) / "manifest.json").read_text())
    assert [entry["source_id"].split("/")[1] for entry in manifest["files"]] == ["a-primary.jsonl"]
    assert Path(grown["bundle"]).name == "0002"
    cursor = json.loads((out / "cursor.json").read_text())
    assert cursor["cwd_prefixes"] == [str(org_a.resolve())]
    assert cursor["watermark"] == "2026-09-21T14:14:20Z"


def test_reusing_an_export_folder_with_other_filters_is_refused(state):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    _export(root, org_a, out)
    with pytest.raises(RegistryError, match="use a new --out"):
        export_kory(
            state_dir=root, cwd_prefixes=[str(tmp_path / "work")], user=USER, out=out, repo=REPO
        )


@pytest.mark.parametrize("prefix", ["/", ""])
def test_prefix_must_name_a_folder(state, prefix):
    root, _, tmp_path = state
    with pytest.raises(RegistryError, match="cwd-prefix"):
        export_kory(
            state_dir=root, cwd_prefixes=[prefix] if prefix else [], user=USER, out=tmp_path / "o"
        )


def test_reads_while_a_writer_holds_the_database(state):
    root, org_a, tmp_path = state
    shard = _shard(root, str(org_a / "widget"))
    before = shard.read_bytes()
    with closing(sqlite3.connect(shard, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        _prompt(writer, "a-primary", "We decided UNCOMMITTED text.")
        wal = shard.with_name(shard.name + "-wal")
        wal_before = wal.read_bytes() if wal.exists() else b""
        report = _export(root, org_a, tmp_path / "export")
        # The export wrote neither the database nor its write-ahead log.
        assert shard.read_bytes() == before
        assert wal.read_bytes() == wal_before
        # The writer was never blocked.
        writer.execute("COMMIT")
    assert report["sessions_exported"] == 3
    assert b"UNCOMMITTED" not in _all_bytes(tmp_path / "export")


def test_cli_exports_and_requires_a_prefix(state, capsys):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    args = ["export-kory", "--state-dir", str(root), "--user", USER, "--out", str(out)]
    with pytest.raises(SystemExit):
        main(args)
    capsys.readouterr()
    assert main([*args, "--cwd-prefix", str(org_a), "--repo", REPO]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["sessions_exported"] == 3
    assert report["bundle"] == str(out / "bundles" / "0001")


def _decisions(registry):
    return {row["body"]: row for row in registry._select("source_system = 'kory_code_session'")}


@pytest.mark.parametrize(
    "backend",
    [
        "sqlite",
        pytest.param(
            "mysql",
            marks=pytest.mark.skipif(
                not server_url("mysql"), reason="REGISTRY_TEST_MYSQL_URL not set"
            ),
        ),
    ],
)
def test_export_round_trips_through_import_apply(state, backend):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    first = _export(root, org_a, out)
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "registry.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        registry = Registry(stack.enter_context(closing(RegistryDB(**connection))))
        stack.enter_context(rp.policy(rp.manifest(session_subjects=[USER])))
        classifier = Classifier()

        def run(bundle, *, apply):
            return SessionHistoryImporter(
                registry,
                access=rp.operator(),
                user=USER,
                bundle=bundle,
                classifier=classifier,
            ).run(apply=apply)

        dry = run(first["bundle"], apply=False)
        assert dry["new_revisions"] == 3
        assert registry.db.execute("SELECT COUNT(*) FROM registry_source_revisions") == [(0,)]

        applied = run(first["bundle"], apply=True)
        assert applied["counts"]["stored_evidence"] == 3
        rows = _decisions(registry)
        assert set(rows) == {
            "We decided to keep the widget API.",
            "We decided the widget reply stays full length.",
            "We decided the brief is binding.",
            "We decided the legacy log counts.",
        }
        assert {row["repo"] for row in rows.values()} == {REPO}
        assert not any("ORG-B" in body for body in rows)
        # No prompt is a person's approval: nothing in the log says a person typed it.
        assert {row["status"] for row in rows.values()} == {"recorded"}
        brief = rows["We decided the brief is binding."]
        assert (brief["author_kind"], brief["authority_tier"]) == ("agent", "agent_authored")

        # A replay of the same bundle adds nothing.
        assert run(first["bundle"], apply=True)["counts"]["stored_evidence"] == 0

        # A grown session classifies only its new text.
        with closing(sqlite3.connect(_shard(root, str(org_a / "widget")))) as conn:
            _prompt(conn, "a-primary", "We decided to add a second endpoint.", ts=T0 + 60)
            conn.commit()
        second = _export(root, org_a, out)
        classifier.seen.clear()
        report = run(second["bundle"], apply=True)
        assert report["counts"]["stored_evidence"] == 1
        assert classifier.seen == ["We decided to add a second endpoint."]
        assert "We decided to add a second endpoint." in _decisions(registry)


def test_export_creates_missing_parent_folders(state):
    root, org_a, tmp_path = state
    out = tmp_path / "missing" / "export"
    report = _export(root, org_a, out)
    assert report["bundle"] == str(out / "bundles" / "0001")
    assert (out / "cursor.json").is_file()


def test_deprecated_export_router_acp_subcommand_still_works(state, capsys, caplog):
    root, org_a, tmp_path = state
    out = tmp_path / "export"
    args = ["--state-dir", str(root), "--user", USER, "--out", str(out), "--cwd-prefix", str(org_a)]
    with caplog.at_level("WARNING", logger="mira.deprecation"):
        assert main(["export-router-acp", *args, "--repo", REPO]) == 0
    assert json.loads(capsys.readouterr().out)["sessions_exported"] == 3
    assert "export-router-acp is deprecated; use export-kory" in caplog.text


def test_default_state_dir_mirrors_the_kory_cli(tmp_path):
    from mira.registry.kory_export import default_state_dir

    state = tmp_path / ".local" / "state"
    # A fresh machine uses the kory folder.
    assert default_state_dir(tmp_path) == state / "kory"
    # Sessions are never migrated: an existing legacy folder stays the store,
    # even once the kory folder exists for other files.
    (state / "kory").mkdir(parents=True)
    assert default_state_dir(tmp_path) == state / "kory"
    (state / "router-acp").mkdir()
    assert default_state_dir(tmp_path) == state / "router-acp"


def test_cli_state_dir_defaults_to_the_kory_cli_folder(state, monkeypatch, capsys):
    root, org_a, tmp_path = state
    from mira.registry import kory_export

    monkeypatch.setattr(kory_export, "default_state_dir", lambda: root)
    out = tmp_path / "export"
    args = ["export-kory", "--user", USER, "--out", str(out), "--cwd-prefix", str(org_a)]
    assert main([*args, "--repo", REPO]) == 0
    assert json.loads(capsys.readouterr().out)["sessions_exported"] == 3
