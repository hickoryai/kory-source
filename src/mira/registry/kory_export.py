"""Export kory CLI session history into session-history bundles.

The kory CLI keeps its sessions in its state folder (``default_state_dir``):
an older ``sessions.db`` and one shard per working folder,
``shards/sessions-<32 hex>.db``. Each holds a ``sessions`` table and a
``session_log`` table. This module reads them read-only, keeps the sessions
whose working folder lies under an explicit ``--cwd-prefix``, and writes:

- ``<out>/sessions/<session>.jsonl`` and ``.meta.json``: the canonical
  ``kory_code_session`` transcripts that ``session_history export`` reads;
- ``<out>/bundles/<n>``: a bundle of the transcripts this run added or changed,
  for ``session_history import``;
- ``<out>/cursor.json``: what each run exported, so the next run skips
  unchanged sessions.

Only prompts and replies are kept. Streaming chunks, tool calls, terminal
output and router notes are skipped.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from mira.registry.access import session_subject
from mira.registry.model import RegistryError
from mira.registry.session_history import REPO_NAME, digest, export_bundle

SYSTEM = "kory_code_session"
CURSOR_SCHEMA = "1"
SHARD_NAME = re.compile(r"sessions-[0-9a-f]{32}\.db")
SESSION_FILE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
USER_KINDS = ("user_prompt", "user_steer")
REPLY_KINDS = ("agent_response",)
SESSION_COLUMNS = (
    "router_session_id",
    "model",
    "cwd",
    "additional_directories",
    "parent_session_id",
    "kind",
    "created_at",
    "updated_at",
    "git_branch",
)


@dataclass
class Session:
    database: str
    id: str
    model: str
    cwd: str
    parent: str
    kind: str
    branch: str
    created_at: int | None
    updated_at: int | None
    last_log_id: int = 0

    @property
    def spawned(self) -> bool:
        return bool(self.parent) or self.kind == "delegate"


@dataclass
class Report:
    dry_run: bool
    databases_read: int = 0
    sessions_matched: int = 0
    sessions_outside_prefix: int = 0
    sessions_before_since: int = 0
    sessions_unchanged: int = 0
    sessions_empty: int = 0
    sessions_exported: int = 0
    events_kept: int = 0
    events_skipped: int = 0
    bundle: str | None = None
    bundle_report: dict | None = None
    sessions: list[dict] = field(default_factory=list)


def _seconds(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    # The router writes seconds; tolerate milliseconds.
    return int(value / 1000 if value > 100_000_000_000 else value)


def _iso(value: Any) -> str:
    seconds = _seconds(value)
    if seconds is None:
        return ""
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def parse_since(value: str) -> int:
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RegistryError("--since must be an ISO-8601 time") from None
    if instant.tzinfo is None:
        raise RegistryError("--since must include a time zone, for example Z")
    return int(instant.timestamp())


class Prefixes:
    """Working-folder prefixes, matched by path segment on both the written and
    the resolved path, so neither a sibling folder nor a symlink can cross."""

    def __init__(self, values: list[str]):
        if not values:
            raise RegistryError("at least one --cwd-prefix is required")
        pairs = []
        for value in values:
            pair = self._pair(os.path.abspath(os.path.expanduser(value)))
            if pair is None or any(len(path.parts) < 2 for path in pair):
                raise RegistryError("each --cwd-prefix must be a folder below the root")
            pairs.append(pair)
        self.pairs = pairs
        self.canonical = sorted({str(pair[1]) for pair in pairs})

    @staticmethod
    def _pair(path: str) -> tuple[PurePosixPath, PurePosixPath] | None:
        if not path or "\x00" in path or not os.path.isabs(path):
            return None
        return PurePosixPath(os.path.normpath(path)), PurePosixPath(os.path.realpath(path))

    def contains(self, path: Any) -> bool:
        pair = self._pair(path) if isinstance(path, str) else None
        if pair is None:
            return False
        written, resolved = pair
        return any(
            written.is_relative_to(prefix_written) and resolved.is_relative_to(prefix_resolved)
            for prefix_written, prefix_resolved in self.pairs
        )

    def contains_all(self, cwd: Any, additional: Any) -> bool:
        if not self.contains(cwd):
            return False
        try:
            extra = json.loads(additional) if additional else []
        except (TypeError, ValueError):
            return False
        return isinstance(extra, list) and all(self.contains(path) for path in extra)


def _connect(path: Path) -> sqlite3.Connection:
    # mode=ro never writes the database and never blocks the router's writers.
    conn = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30, isolation_level=None
    )
    conn.execute("PRAGMA query_only = ON")
    return conn


def _databases(state_dir: Path) -> list[tuple[str, Path]]:
    found = []
    legacy = state_dir / "sessions.db"
    if legacy.is_file() and not legacy.is_symlink():
        found.append(("sessions.db", legacy))
    shards = state_dir / "shards"
    if shards.is_dir() and not shards.is_symlink():
        for path in sorted(shards.iterdir()):
            if SHARD_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                found.append((f"shards/{path.name}", path))
    return found


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _sessions(conn: sqlite3.Connection, database: str) -> list[tuple[Session, Any]]:
    columns = _columns(conn, "sessions")
    if not {"router_session_id", "cwd"} <= columns or not _columns(conn, "session_log"):
        return []
    select = ", ".join(name if name in columns else "NULL" for name in SESSION_COLUMNS)
    rows = []
    for row in conn.execute(f"SELECT {select} FROM sessions"):  # noqa: S608
        sid, model, cwd, additional, parent, kind, created, updated, branch = row
        if not isinstance(sid, str) or not sid:
            continue
        session = Session(
            database=database,
            id=sid,
            model=model if isinstance(model, str) else "",
            cwd=cwd if isinstance(cwd, str) else "",
            parent=parent if isinstance(parent, str) else "",
            kind=kind if isinstance(kind, str) else "",
            branch=branch if isinstance(branch, str) else "",
            created_at=_seconds(created),
            updated_at=_seconds(updated),
        )
        rows.append((session, additional))
    return rows


def _text(kind: str, summary: Any, detail: Any) -> str:
    try:
        data = json.loads(detail) if isinstance(detail, str) and detail else None
    except ValueError:
        data = None
    summary = summary if isinstance(summary, str) else ""
    if kind in USER_KINDS:
        prompt = data.get("prompt") if isinstance(data, dict) else None
        if isinstance(prompt, str):
            return prompt
        if isinstance(prompt, list):
            return "\n".join(
                block["text"]
                for block in prompt
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        return summary
    # The summary is the reply, cut short when the full reply is in the detail.
    full = data.get("text") if isinstance(data, dict) else None
    return full if isinstance(full, str) and full.strip() else summary


def _events(conn: sqlite3.Connection, session: Session) -> list[dict]:
    """Prompts and replies up to the log row the session listing saw."""
    kinds = USER_KINDS + REPLY_KINDS
    marks = ", ".join("?" for _ in kinds)
    events = []
    rows = conn.execute(
        "SELECT ts, kind, summary, detail FROM session_log"
        " WHERE router_session_id = ? AND id <= ?"
        f" AND kind IN ({marks}) ORDER BY id",  # noqa: S608
        (session.id, session.last_log_id, *kinds),
    )
    for ts, kind, summary, detail in rows:
        content = _text(kind, summary, detail)
        if not content.strip():
            continue
        if kind in USER_KINDS:
            # A spawned session's prompts come from the agent that spawned it.
            # Nothing in the log says a person typed a prompt, so none claims it.
            event = {
                "type": "user",
                "content": content,
                "origin": "relay" if session.spawned else "",
            }
        else:
            event = {"type": "text", "content": content}
        event["ts"] = _iso(ts)
        events.append({key: value for key, value in event.items() if value})
    return events


def _rank(session: Session) -> tuple[int, bool]:
    return (session.updated_at or 0, session.database != "sessions.db")


def _file_name(session_id: str) -> str:
    return session_id if SESSION_FILE.fullmatch(session_id) else digest(session_id.encode())


def _render(session: Session, events: list[dict], repo: str) -> tuple[bytes, bytes]:
    lines = b"".join(
        (json.dumps(event, sort_keys=True, ensure_ascii=True) + "\n").encode() for event in events
    )
    meta = {
        "id": session.id,
        "model": session.model,
        "branch": session.branch,
        "repo": repo,
        "cwd": session.cwd,
        "started_at": _iso(session.created_at),
        "spawnedBy": session.parent,
    }
    meta = {key: value for key, value in meta.items() if value}
    return lines, (json.dumps(meta, sort_keys=True, indent=2) + "\n").encode()


def _write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def _load_cursor(path: Path, filters: dict) -> dict:
    if not path.exists():
        return {"schema": CURSOR_SCHEMA, **filters, "bundles": 0, "sessions": {}}
    try:
        cursor = json.loads(path.read_bytes())
        if not isinstance(cursor, dict) or cursor.get("schema") != CURSOR_SCHEMA:
            raise ValueError
        if not isinstance(cursor.get("sessions"), dict) or type(cursor.get("bundles")) is not int:
            raise ValueError
    except (OSError, ValueError):
        raise RegistryError("the export cursor is unreadable; use a new --out") from None
    if any(cursor.get(key) != value for key, value in filters.items()):
        raise RegistryError(
            "this --out was exported with another --user, --cwd-prefix or --repo; use a new --out"
        )
    return cursor


def default_state_dir(home: Path | None = None) -> Path:
    """The folder the kory CLI keeps ``sessions.db`` in.

    Mirrors the kory CLI's ``local_state::default_state_file``: sessions are not
    migrated, so an existing ``~/.local/state/router-acp`` stays the store even
    when ``~/.local/state/kory`` also exists. Otherwise it is
    ``~/.local/state/kory``.
    """
    base = (home if home is not None else Path.home()) / ".local" / "state"
    legacy = base / "router-acp"
    return legacy if legacy.exists() else base / "kory"


def export_kory(
    *,
    state_dir: Path,
    cwd_prefixes: list[str],
    user: str,
    out: Path,
    repo: str = "",
    since: str = "",
    dry_run: bool = False,
) -> dict:
    """Export the kory CLI sessions under ``cwd_prefixes`` into ``out``."""
    subject = session_subject(user)
    if not subject:
        raise RegistryError("a valid session subject is required")
    if repo and not REPO_NAME.fullmatch(repo):
        raise RegistryError("--repo must be owner/name")
    prefixes = Prefixes(cwd_prefixes)
    since_at = parse_since(since) if since else None
    state_dir = state_dir.expanduser()
    databases = _databases(state_dir)
    if not databases:
        raise RegistryError("no kory CLI session database was found in the state folder")
    if out.resolve().is_relative_to(state_dir.resolve()):
        raise RegistryError("--out must be outside the state folder")

    filters = {"user": subject, "cwd_prefixes": prefixes.canonical, "repo": repo}
    cursor_path = out / "cursor.json"
    cursor = _load_cursor(cursor_path, filters)
    report = Report(dry_run=dry_run)
    # Each database is read in its own short transaction, so a long export never
    # holds a snapshot that keeps the running router from resetting its log.
    chosen: dict[str, Session] = {}
    paths = dict(databases)
    for name, path in databases:
        with closing(_connect(path)) as conn:
            conn.execute("BEGIN")
            report.databases_read += 1
            for session, additional in _sessions(conn, name):
                if not prefixes.contains_all(session.cwd, additional):
                    report.sessions_outside_prefix += 1
                    continue
                activity = session.updated_at or session.created_at
                if since_at is not None and (activity is None or activity < since_at):
                    report.sessions_before_since += 1
                    continue
                (session.last_log_id,) = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM session_log WHERE router_session_id = ?",
                    (session.id,),
                ).fetchone()
                # A session copied into a shard keeps its id; read the newer copy.
                current = chosen.get(session.id)
                if current is None or _rank(session) > _rank(current):
                    chosen[session.id] = session
    report.sessions_matched = len(chosen)

    # (session, sha256, files to write; None when the text is unchanged)
    rendered: list[tuple[Session, str, tuple[bytes, bytes] | None]] = []
    recorded = cursor["sessions"]
    changed: dict[str, list[Session]] = {}
    for session in sorted(chosen.values(), key=lambda item: (item.created_at or 0, item.id)):
        previous = recorded.get(session.id) or {}
        if (
            previous.get("database") == session.database
            and previous.get("updated_at") == session.updated_at
            and previous.get("last_log_id") == session.last_log_id
        ):
            report.sessions_unchanged += 1
        else:
            changed.setdefault(session.database, []).append(session)
    for name, sessions in changed.items():
        with closing(_connect(paths[name])) as conn:
            for session in sessions:
                conn.execute("BEGIN")
                try:
                    events = _events(conn, session)
                    (rows,) = conn.execute(
                        "SELECT COUNT(*) FROM session_log WHERE router_session_id = ? AND id <= ?",
                        (session.id, session.last_log_id),
                    ).fetchone()
                finally:
                    conn.execute("COMMIT")
                report.events_skipped += rows - len(events)
                if not events:
                    report.sessions_empty += 1
                    continue
                lines, meta = _render(session, events, repo)
                checksum = digest(lines + meta)
                if recorded.get(session.id, {}).get("sha256") == checksum:
                    report.sessions_unchanged += 1
                    rendered.append((session, checksum, None))
                    continue
                report.sessions_exported += 1
                report.events_kept += len(events)
                report.sessions.append(
                    {"id": session.id, "cwd": session.cwd, "events": len(events)}
                )
                rendered.append((session, checksum, (lines, meta)))

    if dry_run:
        return _result(report)

    transcripts = out / "sessions"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    transcripts.mkdir(mode=0o700, exist_ok=True)
    written: set[Path] = set()
    for session, _, files in rendered:
        if files:
            lines, meta = files
            path = transcripts / f"{_file_name(session.id)}.jsonl"
            _write(path, lines)
            _write(path.with_suffix(".meta.json"), meta)
            written.add(path)
    if written:
        bundles = out / "bundles"
        bundles.mkdir(mode=0o700, exist_ok=True)
        bundle = bundles / f"{cursor['bundles'] + 1:04d}"
        report.bundle_report = export_bundle(
            bundle,
            user=subject,
            sources=[(SYSTEM, transcripts)],
            unavailable=[],
            only=written,
        )
        report.bundle = str(bundle)
        cursor["bundles"] += 1
    for session, checksum, _ in rendered:
        recorded[session.id] = {
            "database": session.database,
            "updated_at": session.updated_at,
            "last_log_id": session.last_log_id,
            "sha256": checksum,
        }
    exported = [entry["updated_at"] for entry in recorded.values() if entry["updated_at"]]
    cursor["watermark"] = _iso(max(exported)) if exported else ""
    _write(cursor_path, (json.dumps(cursor, sort_keys=True, indent=2) + "\n").encode())
    return _result(report)


def _result(report: Report) -> dict:
    out = dict(report.__dict__)
    if not report.dry_run:
        out.pop("sessions")
    return out


# Deprecated name of ``export_kory``.
export_router_acp = export_kory
