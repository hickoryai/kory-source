"""Import explicit, filtered session-history bundles."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from mira.registry import decision_llm
from mira.registry.access import (
    AccessContext,
    AccessDenied,
    require_import,
    session_subject,
)
from mira.registry.attribution import Attribution, tool_attribution
from mira.registry.busy import RegistryBusy
from mira.registry.db import WriteHeldTooLong
from mira.registry.decision_passages import Passage, nominate
from mira.registry.imports import (
    IMPORT_ACTOR_SUB,
    Candidate,
    ImportRuns,
    materialize,
    read_cursors,
    record_cursor,
)
from mira.registry.model import RegistryError
from mira.registry.provenance import (
    ProvenanceStore,
    QuoteMismatch,
    SourceRevision,
    evidence_id_for,
    sha256_text,
)
from mira.tracing import datadog

DATABASE_ERRORS: tuple[type[Exception], ...]
try:
    from psycopg import Error as PostgresError
except ImportError:  # SQLite deployments do not need the Postgres driver.
    DATABASE_ERRORS = (sqlite3.Error,)
else:
    DATABASE_ERRORS = (sqlite3.Error, PostgresError)
try:
    from pymysql.err import Error as MySQLError
except ImportError:  # Only MySQL deployments install the MySQL driver.
    pass
else:
    DATABASE_ERRORS = (*DATABASE_ERRORS, MySQLError)

IMPORTER = "session_history"
VERSION = "1"
# Attempts to store one transcript when the database ends a deadlock.
STORE_ATTEMPTS = 3
# A transcript is committed in slices of about this long, so that a long one
# stays under the registry's limit on a write transaction.
SLICE_SECONDS = 60.0
# The ``registry_sync_state`` source of a transcript that is stored in part. One
# row per evidence id: ``watermark`` counts the candidates stored and
# ``after_cursor`` is the digest of the candidate list they were counted in.
PARTIAL = "session_history_partial"
logger = logging.getLogger(__name__)
SYSTEMS = ("kory_code_session", "agent_memory", "offbox_session")
EVENT_TYPES = ("user", "text")
FILE_DIGEST = re.compile(r"[0-9a-f]{64}")
EMPTY_TEXT_SHA256 = sha256_text("")
_CREDENTIAL_NAME = (
    r"api[-_ ]?key|authorization|cookie|credential|password|passwd|secret|session[-_ ]?id|token"
)
_CREDENTIAL = re.compile(
    rf"(?i)\b(?:[\w-]+[_-])?(?:{_CREDENTIAL_NAME})\b[\"']?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_PRIVATE_DETAIL = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[\w.+/=-]+|\b\w[\w+.-]*://[^\s<>]+|"
    r"\b[\w.+-]+@[\w.-]+\b|(?<![\w:/])(?:[a-z]:[\\/]|/)[^\s<>]+|"
    r"\b(?:sk-[\w-]{12,}|gh[pousr]_[\w]{16,}|github_pat_[\w]{16,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b|"
    r"-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?-----END [^-\n]*PRIVATE KEY-----"
)


def _error_message(exc: BaseException) -> str:
    # The router's invalid JSON error can include the entire model reply.
    if getattr(exc, "code", "") == "kory_bad_response":
        return "kory_bad_response: invalid JSON response [response redacted]"
    message = str(exc)
    for name, value in os.environ.items():
        if len(value) >= 4 and re.search(_CREDENTIAL_NAME, name, re.I):
            message = message.replace(value, "[redacted]")
    message = _PRIVATE_DETAIL.sub("[redacted]", message)
    message = _CREDENTIAL.sub("[redacted]", message)
    message = "".join(char for char in message if char.isprintable() or char.isspace())
    return " ".join(message.split())[:800]


def _failure(exc: BaseException, position: tuple[int, int, str] | None) -> dict:
    failure: dict[str, Any] = {"class": type(exc).__name__, "message": _error_message(exc)}
    detail = failure
    # The classifier and the router both wrap errors before they reach the CLI.
    for _ in range(4):
        cause = exc.__cause__
        if cause is None and not exc.__suppress_context__:
            cause = exc.__context__
        if cause is None:
            break
        detail["cause"] = {"class": type(cause).__name__, "message": _error_message(cause)}
        detail = detail["cause"]
        exc = cause
    if position is not None:
        failure["transcript"], failure["transcript_total"], failure["stage"] = position
    return failure


def _failure_line(failure: dict, *, outcome: str) -> str:
    line = f"session history operation {outcome}"
    if "transcript" in failure:
        line += (
            f" at transcript {failure['transcript']} of {failure['transcript_total']}"
            f" during {failure['stage']}"
        )
    line += f" ({failure['class']}): {failure['message']}"
    cause = failure.get("cause")
    while cause:
        line += f". Caused by {cause['class']}: {cause['message']}"
        cause = cause.get("cause")
    return line


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=True) + "\n").encode()


def _object(data: bytes) -> dict:
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError("expected an object")
    return obj


REPO_NAME = re.compile(r"(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}\Z)[A-Za-z0-9_.-]+")
META_KEYS = {"session", "model", "branch", "ticket", "repo", "spawned", "spawned_by"}


def _label(value: Any) -> str:
    return value if isinstance(value, str) and value.strip() else ""


def _timestamp(value: str) -> float:
    if value:
        try:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if instant.tzinfo is not None:
                return instant.timestamp()
        except ValueError:
            pass
    return 0.0


def _answer(event: dict) -> str:
    if event.get("superseded") or event.get("action") not in ("accept", "decline"):
        return ""
    answers = event.get("answers")
    values = (
        answers.values()
        if isinstance(answers, dict)
        else answers
        if isinstance(answers, list)
        else ()
    )
    return "\n".join(value for value in values if isinstance(value, str) and value.strip())


def _allowed(schema: Any) -> list[str] | None:
    """The values a requested-schema property offers, or None when it takes free text."""
    if not isinstance(schema, dict):
        return None
    if isinstance(schema.get("items"), dict):
        return _allowed(schema["items"])
    if isinstance(schema.get("enum"), list):
        return [v for v in schema["enum"] if isinstance(v, str)]
    for key in ("oneOf", "anyOf"):
        if isinstance(schema.get(key), list):
            options = [o.get("const") for o in schema[key] if isinstance(o, dict)]
            values = [v for v in options if isinstance(v, str)]
            if values and len(values) == len(options):
                return values
    return None


def _picked_options(event: dict) -> bool:
    """Whether every answer is one of the options its question offered.

    Only an event that carries the MCP ``requestedSchema`` can show that; an
    answer without it, or any free-text answer, was typed by a person.
    """
    schema = event.get("requestedSchema")
    answers = event.get("answers")
    if not isinstance(schema, dict) or not isinstance(answers, dict):
        return False
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False
    picked = False
    for key, value in answers.items():
        values = value if isinstance(value, list) else [value]
        texts = [v for v in values if isinstance(v, str) and v.strip()]
        if not texts:
            continue
        allowed = _allowed(props.get(key))
        if allowed is None or any(text not in allowed for text in texts):
            return False
        picked = True
    return picked


def _events(data: bytes, answers: dict[str, dict] | None = None) -> tuple[list[dict], int]:
    events = []
    excluded = 0
    for line in data.splitlines():
        try:
            event = _object(line)
        except ValueError:
            excluded += 1
            continue
        kind, content = event.get("type"), event.get("content")
        request = ""
        origin = _label(event.get("origin"))
        if kind == "elicitation_answered" and answers is not None:
            request = _label(event.get("id"))
            kind, content = ("user", _answer(event)) if request else ("", None)
            origin = "human" if origin == "human" else "relay"
        if kind not in EVENT_TYPES or not isinstance(content, str) or "\x00" in content:
            excluded += 1
            continue
        try:
            content.encode()
        except UnicodeEncodeError:
            excluded += 1
            continue
        filtered = {
            "type": kind,
            "content": content,
            "ts": _label(event.get("ts")),
            "origin": origin,
        }
        if request:
            if content:
                assert answers is not None
                if _picked_options(event):
                    # Read back as the revision's ``answer`` label (``wording``).
                    filtered["choice"] = "option"
                answers[request] = filtered
            else:
                assert answers is not None
                answers.pop(request, None)
                excluded += 1
        else:
            events.append(filtered)
    return events, excluded


def _sidecar(path: Path) -> dict[str, str]:
    sidecar = path.with_suffix(".meta.json")
    if sidecar.is_symlink() or not sidecar.is_file():
        return {}
    try:
        meta = _object(sidecar.read_bytes())
    except ValueError:
        return {}
    links = meta.get("links")
    ticket = links.get("ticket") if isinstance(links, dict) else None
    repo = _label(meta.get("repo"))
    fields = {
        "session": _label(meta.get("id")) or _label(meta.get("sessionId")),
        "model": _label(meta.get("model")),
        "branch": _label(meta.get("branch")),
        "ticket": _label(ticket.get("id") if isinstance(ticket, dict) else ticket),
        # The checkout's owner/name, as the session host recorded it.
        "repo": repo if REPO_NAME.fullmatch(repo) else "",
        # A session another agent spawned opens with that agent's brief.
        "spawned": "true" if _label(meta.get("spawnedBy")) else "",
        # The parent session, so a child can be walked to the session that spawned it.
        "spawned_by": _label(meta.get("spawnedBy")),
    }
    return {key: value for key, value in fields.items() if value}


class EmptyCutover(RegistryError):
    """An empty bundle cannot seal a session subject."""


def _unavailable_revision(entry: dict, namespace: str) -> SourceRevision:
    system, name, reason = entry["system"], entry["name"], entry["reason"]
    if (
        set(entry) != {"system", "name", "reason"}
        or system not in SYSTEMS
        or not all(_label(value) for value in (name, reason))
    ):
        raise ValueError("invalid unavailable source")
    return SourceRevision(
        system,
        "unavailable_source",
        f"{namespace}/{name}",
        "",
        source_labels={"name": name, "reason": reason},
        availability="unavailable",
    )


def export_bundle(
    bundle: Path,
    *,
    user: str,
    sources: list[tuple[str, Path]],
    unavailable: list[dict[str, str]],
    only: set[Path] | None = None,
) -> dict:
    """Copy only selected file types from explicit roots; never copy native state.

    ``only`` limits the bundle to those files. Source ids still come from each
    root, so a file keeps its id across bundles cut from the same root.
    """
    user = session_subject(user)
    if not user:
        raise RegistryError("a valid session subject is required")
    for entry in unavailable:
        _unavailable_revision(entry, "")
    for system, root in sources:
        if system not in SYSTEMS or root.is_symlink() or not root.is_dir():
            raise RegistryError("each source must be a supported type and an explicit directory")
        if bundle.resolve().is_relative_to(root.resolve()):
            raise RegistryError("the bundle must be outside the source directories")
    bundle.mkdir(mode=0o700)
    try:
        return _write_bundle(bundle, user=user, sources=sources, unavailable=unavailable, only=only)
    except BaseException:
        shutil.rmtree(bundle)
        raise


def _write_bundle(
    bundle: Path,
    *,
    user: str,
    sources: list[tuple[str, Path]],
    unavailable: list[dict[str, str]],
    only: set[Path] | None = None,
) -> dict:
    files = []
    for system, root in sources:
        # Memory roots may have nested projects. Transcript roots are flat.
        root_id = f"{root.name}-{digest(str(root.resolve()).encode())[:16]}"
        paths = root.rglob("*.md") if system == "agent_memory" else root.glob("*.jsonl")
        for path in sorted(paths):
            if (
                not path.is_file()
                or path.is_symlink()
                or not path.resolve().is_relative_to(root.resolve())
                or (only is not None and path not in only)
            ):
                continue
            raw = path.read_bytes()
            source_id = f"{root_id}/{path.relative_to(root).as_posix()}"
            excluded = 0
            meta = {}
            answers: dict[str, dict] = {}
            if system == "agent_memory":
                text = raw.decode("utf-8")
                if "\x00" in text:
                    raise RegistryError("memory file contains a NUL character")
                data = raw
            else:
                events, excluded = _events(raw, answers)
                data = b"".join(_json_bytes(event) for event in events)
                text = "\n\n".join(event["content"] for event in events)
                meta = _sidecar(path)
            files.append(
                _write_file(bundle, system, source_id, data, text, meta, excluded=excluded)
            )
            if answers:
                answer_meta = {
                    key: value
                    for key, value in meta.items()
                    if key not in ("spawned", "spawned_by")
                }
                for request, answer in answers.items():
                    answer_id = f"{source_id}/answers/{digest(_json_bytes(request))}"
                    files.append(
                        _write_file(
                            bundle,
                            system,
                            answer_id,
                            _json_bytes(answer),
                            answer["content"],
                            answer_meta,
                        )
                    )
    manifest = {
        "schema": VERSION,
        "user": user,
        "files": files,
        "unavailable": unavailable,
    }
    (bundle / "manifest.json").write_bytes(_json_bytes(manifest))
    return {
        "files_read": len(files),
        "empty_files": sum(entry["text_sha256"] == EMPTY_TEXT_SHA256 for entry in files),
        "excluded_events": sum(entry["excluded"] for entry in files),
        "unavailable": manifest["unavailable"],
    }


def _write_file(
    bundle: Path,
    system: str,
    source_id: str,
    data: bytes,
    text: str,
    meta: dict,
    *,
    excluded: int = 0,
) -> dict:
    checksum = digest(data)
    (bundle / f"{checksum}.data").write_bytes(data)
    return {
        "system": system,
        "source_id": source_id,
        "sha256": checksum,
        "text_sha256": sha256_text(text) if text.strip() else EMPTY_TEXT_SHA256,
        "excluded": excluded,
        "meta": meta,
    }


def _answer_choice(entry: Any, raw: bytes) -> str:
    """``"option"`` when a structured answer's file says it was an offered option."""
    if not _is_answer(entry.source_id):
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        return ""
    return "option" if isinstance(data, dict) and data.get("choice") == "option" else ""


# Directive headers the router puts in front of a prompt. A person's own text
# can follow one, so a header alone never makes a prompt the relay's.
_ROUTER_HEADERS = re.compile(r"\A(?:\s*\[router:[^\]\n]*\])*\s*")
# Prompts only the relay writes. The relay logged some of them ``origin: human``.
# Kory Code appends its own ``[kory-code]`` notes after a person's text, so a
# prompt that opens with the tag is the relay's: a coordinator brief, a plan
# approval or a change request. Its ``[Kory Code]`` restart message,
# which carries a person's card answers, is a different tag and stays theirs.
RELAY_DIRECTIVES = ("[planner-handoff]", "[kory-code]")
# A change request quotes the owner's own words between this opening and closing.
_OWNER_RELAY_OPEN = "[kory-code] The owner asked for changes to your plan before you build:\n\n"
_OWNER_RELAY_CLOSE = "\n\nRevise the plan, report it again with `POST /api/agent/report`"


def _directive_body(content: str) -> int:
    """The offset of the text after any leading router headers."""
    headers = _ROUTER_HEADERS.match(content)
    return headers.end() if headers else 0


def relay_directive(content: str) -> bool:
    """Whether a user event is a relay-written directive, not a person's message.

    Only a prompt that opens with a relay directive tag, after any router
    headers, counts. A tag later in the text, which a person can quote, does not.
    """
    return content.startswith(RELAY_DIRECTIVES, _directive_body(content))


def owner_relayed(content: str) -> tuple[int, int] | None:
    """The span of the owner's own words a relay change request passes on, if any.

    Offsets are into ``content``. The relay writes the text around them.
    """
    start = _directive_body(content)
    if not content.startswith(_OWNER_RELAY_OPEN, start):
        return None
    start += len(_OWNER_RELAY_OPEN)
    # The owner's words end at the first closing line; anything after is the relay's.
    end = content.find(_OWNER_RELAY_CLOSE, start)
    return (start, end) if end > start else None


@dataclass(frozen=True)
class EventSpan:
    start: int
    end: int
    kind: str
    timestamp: float
    origin: str


def _text_evidence_id(namespace: str, text_sha256: str) -> str:
    return evidence_id_for(IMPORTER, "stored_text", namespace, text_sha256)


def _is_answer(source_id: str) -> bool:
    path = PurePosixPath(source_id)
    return (
        path.parent.name == "answers"
        and path.parent.parent.suffix == ".jsonl"
        and FILE_DIGEST.fullmatch(path.name) is not None
    )


class SessionRevision(SourceRevision):
    @property
    def observation_sha256(self) -> str:
        return self.content_sha256

    @property
    def evidence_id(self) -> str:
        identity = self.source_id if _is_answer(self.source_id) else self.source_id.split("/", 1)[0]
        return _text_evidence_id(identity, self.content_sha256)


@dataclass(frozen=True)
class BundleEntry:
    system: str
    source_id: str
    sha256: str
    text_sha256: str
    excluded: int
    meta: dict

    def __post_init__(self) -> None:
        name = PurePosixPath(self.source_id)
        if (
            self.system not in SYSTEMS
            or name.is_absolute()
            or ".." in name.parts
            or len(name.parts) < 2
            or not FILE_DIGEST.fullmatch(self.sha256)
            or not FILE_DIGEST.fullmatch(self.text_sha256)
            or type(self.excluded) is not int
            or self.excluded < 0
            or not isinstance(self.meta, dict)
            or set(self.meta) - META_KEYS
            or not all(_label(value) for value in self.meta.values())
            or ("repo" in self.meta and not REPO_NAME.fullmatch(self.meta["repo"]))
            or self.meta.get("spawned", "true") != "true"
            or ("spawned_by" in self.meta and "spawned" not in self.meta)
        ):
            raise ValueError("invalid file entry")

    @property
    def source_type(self) -> str:
        return "memory_file" if self.system == "agent_memory" else "transcript"

    def evidence_id(self, namespace: str) -> str:
        if _is_answer(self.source_id):
            namespace = f"{namespace}/{self.source_id}"
        return _text_evidence_id(namespace, self.text_sha256)


@dataclass(frozen=True)
class BundleFile:
    revision: SourceRevision
    meta: dict
    spans: list[EventSpan]
    excluded: int

    @classmethod
    def load(cls, bundle: Path, entry: BundleEntry, *, namespace: str) -> BundleFile:
        meta = entry.meta
        excluded = entry.excluded
        path = bundle / f"{entry.sha256}.data"
        if path.is_symlink():
            raise ValueError("bundle files must be regular files")
        raw = path.read_bytes()
        if digest(raw) != entry.sha256:
            raise ValueError("file digest mismatch")
        spans = []
        if entry.system == "agent_memory":
            text = raw.decode()
            if "\x00" in text:
                raise ValueError("invalid memory text")
        else:
            events, excluded_in_bundle = _events(raw)
            excluded += excluded_in_bundle
            pieces = []
            offset = 0
            for event in events:
                content, kind = event["content"], event["type"]
                timestamp = _timestamp(event["ts"])
                spans.append(
                    EventSpan(offset, offset + len(content), kind, timestamp, event["origin"])
                )
                pieces.append(content)
                offset += len(content) + 2
            text = "\n\n".join(pieces)
        if sha256_text(text) != entry.text_sha256:
            raise ValueError("stored text digest mismatch")
        # The first observation of this text supplies its source provenance.
        revision = SessionRevision(
            entry.system,
            entry.source_type,
            f"{namespace}/{entry.source_id}",
            text,
            source_version=entry.text_sha256,
            source_labels={
                "branch": meta.get("branch"),
                "branch_state": "stated" if meta.get("branch") else "unknown",
                **({"spawned_by": meta["spawned_by"]} if meta.get("spawned_by") else {}),
                **({"answer": "option"} if _answer_choice(entry, raw) == "option" else {}),
            },
            source_created_at=next((span.timestamp for span in spans if span.timestamp), 0.0),
        )
        if _is_answer(entry.source_id) and (
            len(spans) != 1 or spans[0].kind != "user" or meta.get("spawned")
        ):
            raise ValueError("invalid structured answer")
        return cls(revision, meta, spans, excluded)

    def passages(self, offset: int) -> list[Passage]:
        text = self.revision.original_text
        if self.revision.source_type == "memory_file":
            return nominate(text, markdown=True)
        passages = []
        for span in self.spans:
            if span.end > offset:
                start = max(span.start, offset)
                if start > span.start and not text.startswith("\n\n", start):
                    # A decision cue can appear before an append within the same paragraph.
                    previous_break = text.rfind("\n\n", span.start, start)
                    start = span.start if previous_break < 0 else previous_break + 2
                passages.extend(nominate(text[start : span.end], section=span.kind, offset=start))
        return passages

    def answer_candidate(self) -> Candidate:
        text = self.revision.original_text
        return Candidate(
            0, len(text), text, "user", "recorded structured answer", extractor_name=IMPORTER
        )

    def author(
        self, span: EventSpan | None, start: int | None = None, end: int | None = None
    ) -> Attribution:
        """The author of a quote at ``start:end`` inside ``span``.

        Without the quote's offsets, the author of the whole event.
        """
        author = Attribution("decision_author", self.revision.evidence_id)
        if span:
            content = self.revision.original_text[span.start : span.end]
            if span.kind == "text":
                author.set("actor_kind", "bot", "stated", pointer="event.type")
            elif span.kind == "user" and self._owner_relayed(span, content, start, end):
                # The owner's own words, passed on inside a relay change request,
                # even when that request is a spawned session's first prompt.
                author.set("actor_kind", "human", "stated", pointer="event.owner_relayed")
            elif self.meta.get("spawned") and span is self._first_user_span():
                # The spawning agent wrote this brief, whatever its origin tag says.
                author.set("actor_kind", "automation", "stated", pointer="meta.spawned")
            elif span.kind == "user" and relay_directive(content):
                # The relay wrote this prompt, whatever its origin tag says.
                author.set("actor_kind", "automation", "stated", pointer="event.relay_directive")
            elif span.origin in ("human", "relay"):
                kind = "human" if span.origin == "human" else "automation"
                author.set("actor_kind", kind, "stated", pointer="event.origin")
            if span.timestamp:
                author.set("occurred_at", span.timestamp, "stated", pointer="event.ts")
        self._session_fields(author, include_model=bool(span and span.kind == "text"))
        return author

    @staticmethod
    def _owner_relayed(span: EventSpan, content: str, start: int | None, end: int | None) -> bool:
        """Whether the quote lies wholly inside owner words a change request passes on."""
        words = owner_relayed(content)
        if words is None or start is None or end is None:
            return False
        return span.start + words[0] <= start < end <= span.start + words[1]

    def _first_user_span(self) -> EventSpan | None:
        return next((span for span in self.spans if span.kind == "user"), None)

    def _session_fields(self, row: Attribution, *, include_model: bool) -> None:
        if self.meta.get("session"):
            row.set("source_session_id", self.meta["session"], "stated", pointer="meta.id")
        if include_model and self.meta.get("model"):
            row.set("original_model", self.meta["model"], "stated", pointer="meta.model")


class SessionHistoryImporter:
    def __init__(
        self,
        registry: Any,
        *,
        access: AccessContext,
        user: str,
        bundle: str | Path,
        mark_cutover: bool = False,
        classifier: Any = None,
    ):
        self.registry = registry
        self.access = access
        self.user = session_subject(user)
        self.bundle = Path(bundle)
        self.mark_cutover = mark_cutover
        self.classifier = classifier
        self.runs = ImportRuns(registry)
        self.store = ProvenanceStore(registry)
        # (transcript index, pending total, stage) for the failure message.
        self.failure_position: tuple[int, int, str] | None = None
        self.failure_source = ""
        self.report: dict | None = None

    def _policy(self):
        policy = require_import(self.access)
        if self.user not in policy.session_subjects:
            raise AccessDenied("the session subject is not admitted by the corpus policy")
        return policy

    @contextmanager
    def _lock(self, namespace: str) -> Iterator[None]:
        db = self.registry.db
        with db.transaction():
            if db.server:
                key = int(digest(f"{IMPORTER}:{namespace}".encode())[:15], 16)
                db.execute("SELECT pg_advisory_xact_lock(?)", (key,))
            self._policy()
            yield

    def _cutover(self, namespace: str) -> bool:
        return bool(
            self.registry.db.execute(
                "SELECT 1 FROM registry_sync_state WHERE source_system = ? AND stream = ?",
                (IMPORTER, namespace),
            )
        )

    def _existing_evidence(self, ids: list[str]) -> set[str]:
        existing = set()
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            marks = ", ".join("?" for _ in batch)
            existing.update(
                row[0]
                for row in self.registry.db.execute(
                    f"SELECT evidence_id FROM registry_source_revisions WHERE evidence_id IN ({marks})",
                    batch,
                )
            )
        return existing

    def _partial(self) -> dict[str, tuple[int, str]]:
        """``{evidence_id: (candidates stored, their list's digest)}`` of unfinished transcripts."""
        return {
            stream: (int(row["watermark"]), row["cursor"])
            for stream, row in read_cursors(self.registry, PARTIAL).items()
        }

    def _new_files(self, files: list[BundleEntry], namespace: str) -> list[BundleEntry]:
        ids = [file.evidence_id(namespace) for file in files]
        existing = self._existing_evidence(ids) - self._partial().keys()
        pending = [
            file
            for file, evidence_id in zip(files, ids, strict=True)
            if evidence_id not in existing
        ]
        if pending and self._cutover(namespace):
            raise RegistryError("session cutover is complete; the bundle contains a new revision")
        return pending

    def _previous_transcripts(
        self, entries: list[BundleEntry], namespace: str
    ) -> dict[str, tuple[str, int]]:
        previous = {}
        # A transcript stored in part is not yet read: its resume classifies
        # the same text as the run that began it.
        partial = tuple(self._partial())
        skip = f" AND evidence_id NOT IN ({', '.join('?' for _ in partial)})" if partial else ""
        for system in SYSTEMS:
            ids = [
                f"{namespace}/{entry.source_id}"
                for entry in entries
                if entry.system == system
                and entry.source_type == "transcript"
                and not _is_answer(entry.source_id)
            ]
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                marks = ", ".join("?" for _ in batch)
                rows = self.registry.db.execute(
                    "WITH ranked AS ("
                    " SELECT evidence_id, ROW_NUMBER() OVER (PARTITION BY source_id"
                    " ORDER BY observed_at DESC, evidence_id DESC) AS position"
                    " FROM registry_source_revisions WHERE source_system = ?"
                    f" AND source_type = 'transcript' AND source_id IN ({marks}){skip}"
                    ") SELECT rev.source_id, rev.content_sha256, LENGTH(rev.original_text)"
                    " FROM ranked JOIN registry_source_revisions rev USING (evidence_id)"
                    " WHERE ranked.position = 1",
                    (system, *batch, *partial),
                )
                previous.update((source_id, (checksum, size)) for source_id, checksum, size in rows)
        return previous

    @staticmethod
    def _suffix_start(rev: SourceRevision, previous: dict[str, tuple[str, int]]) -> int:
        if rev.source_id in previous:
            checksum, size = previous[rev.source_id]
            if size <= len(rev.original_text) and sha256_text(rev.original_text[:size]) == checksum:
                return size
        return 0

    def _new_unavailable(
        self, exceptions: list[SourceRevision], namespace: str
    ) -> dict[str, SourceRevision]:
        existing = self._existing_evidence([revision.evidence_id for revision in exceptions])
        missing = {rev.evidence_id: rev for rev in exceptions if rev.evidence_id not in existing}
        if missing and self._cutover(namespace):
            raise RegistryError("session cutover is complete; the bundle contains a new revision")
        return missing

    def _load(
        self, namespace: str
    ) -> tuple[list[BundleEntry], list[dict], list[SourceRevision], str]:
        try:
            path = self.bundle / "manifest.json"
            if path.is_symlink():
                raise ValueError("manifest must be a regular file")
            raw = path.read_bytes()
            manifest = _object(raw)
            if manifest["schema"] != VERSION or manifest["user"] != self.user:
                raise ValueError("manifest does not match this import")
            unavailable = manifest["unavailable"]
            if not isinstance(unavailable, list):
                raise ValueError("invalid unavailable sources")
            exceptions = [_unavailable_revision(entry, namespace) for entry in unavailable]
            if not isinstance(manifest["files"], list):
                raise ValueError("invalid file list")
            files = [BundleEntry(**entry) for entry in manifest["files"]]
            if len({(file.system, file.source_id) for file in files}) != len(files):
                raise ValueError("duplicate source file")
        except (OSError, ValueError, KeyError, TypeError):
            raise RegistryError("invalid session-history bundle") from None
        return files, unavailable, exceptions, digest(raw)

    def run(self, *, apply: bool = False) -> dict:
        self.failure_position = None
        self.failure_source = ""
        self.report = None
        policy = self._policy()
        if self.mark_cutover and not apply:
            raise RegistryError("marking cutover requires apply")
        namespace = digest(_json_bytes([policy.corpus_id, self.user]))
        files, unavailable, exceptions, checksum = self._load(namespace)
        empty = [file for file in files if file.text_sha256 == EMPTY_TEXT_SHA256]
        importable = [file for file in files if file.text_sha256 != EMPTY_TEXT_SHA256]
        if self.mark_cutover:
            if not files:
                raise EmptyCutover("marking cutover requires at least one file")
            if not importable:
                raise EmptyCutover(
                    "marking cutover requires at least one file with importable text"
                )
        counts: Counter[str] = Counter(
            files_in_bundle=len(files),
            files_read=0,
            empty_files=len(empty),
            excluded_events=sum(file.excluded for file in empty),
            stored_evidence=0,
            unavailable_stored=0,
            by_agent=0,
            passages_unresolved=0,
            transcripts_deferred=0,
        )
        out = {"apply": apply, "unavailable": unavailable, "counts": counts}
        self.report = out
        if not apply:
            pending = self._new_files(importable, namespace)
            self._new_unavailable(exceptions, namespace)
            previous = self._previous_transcripts(pending, namespace)
            candidate_passages = 0
            seen = set()
            for entry in pending:
                file = BundleFile.load(self.bundle, entry, namespace=namespace)
                counts["files_read"] += 1
                counts["excluded_events"] += file.excluded
                evidence_id = file.revision.evidence_id
                if evidence_id in seen:
                    continue
                seen.add(evidence_id)
                candidate_passages += (
                    1
                    if _is_answer(entry.source_id)
                    else len(file.passages(self._suffix_start(file.revision, previous)))
                )
            return {**out, "new_revisions": len(seen), "candidate_passages": candidate_passages}

        run = None
        try:
            with self._lock(namespace):
                pending = self._new_files(importable, namespace)
                missing = self._new_unavailable(exceptions, namespace)
                if not pending and not missing:
                    if self.mark_cutover and not self._cutover(namespace):
                        record_cursor(
                            self.registry,
                            IMPORTER,
                            namespace,
                            watermark=self.registry.clock(),
                            cursor=checksum,
                        )
                    return {**out, "cutover": self._cutover(namespace)}
                previous = self._previous_transcripts(pending, namespace)
                classifier = None
                if any(not _is_answer(entry.source_id) for entry in pending):
                    classifier = self.classifier or decision_llm.default_classifier(
                        self.registry, corpus_id=policy.corpus_id, allow_model_fallback=True
                    )
                    if classifier.corpus_id != policy.corpus_id:
                        raise AccessDenied("classifier cache belongs to another corpus")
                    classifier.validate_configuration()
                model = classifier.model if classifier else ""
                run = self.runs.start(
                    self.access,
                    source_system=IMPORTER,
                    stream=f"session:{self.user}",
                    importer=IMPORTER,
                    importer_version=VERSION,
                    scope={
                        "bundle_sha256": checksum,
                        "unavailable": unavailable,
                        "model": model,
                        "policy_sha256": policy.manifest_sha256,
                        "operator": self.access.principal,
                    },
                    extractor=decision_llm.EXTRACTOR if classifier else "",
                    extractor_version=decision_llm.EXTRACTOR_VERSION if classifier else "",
                    extractor_model=model,
                )
            if classifier is not None:
                classifier.import_run_id = run["run_id"]
            for index, entry in enumerate(pending, 1):
                self.failure_position = (index, len(pending), "load")
                self.failure_source = entry.source_id
                with self._lock(namespace):
                    if not self._new_files([entry], namespace):
                        continue
                file = BundleFile.load(self.bundle, entry, namespace=namespace)
                self.failure_position = (index, len(pending), "classify")
                classify_position = self.failure_position
                unresolved_count = 0
                if _is_answer(entry.source_id):
                    candidates = [file.answer_candidate()]
                else:
                    assert classifier is not None
                    passages = file.passages(self._suffix_start(file.revision, previous))
                    candidates = classifier.classify(passages)
                    if getattr(classifier, "skipped", None):
                        raise RegistryError("classification incomplete for a session-history file")
                    unresolved = getattr(classifier, "unresolved", {})
                    unresolved_count = sum(
                        decision_llm.passage_hash(passage.text) in unresolved
                        for passage in passages
                    )
                self.failure_position = (index, len(pending), "record")
                stored = self._store_file(
                    namespace, run["run_id"], entry, file, candidates, unresolved_count
                )
                if stored is None:
                    continue
                run, page_counts = stored
                counts.update(page_counts)
                if unresolved_count and "failure" not in out:
                    out["failure"] = _failure(next(iter(unresolved.values())), classify_position)
            self.failure_position = None
            self.failure_source = ""
            with self._lock(namespace):
                run = self.runs.get(run["run_id"])
                for revision in self._new_unavailable(exceptions, namespace).values():
                    with self.runs.page(run, self.access) as page_counts:
                        _, created = self.store.record_revision(
                            revision,
                            corpus=(run["corpus_id"], run["policy_version"]),
                            run_id=run["run_id"],
                        )
                        if created:
                            page_counts["unavailable_stored"] += 1
                            run["next_checkpoint"] = {"evidence_id": revision.evidence_id}
                    counts.update(page_counts)
                complete = not counts["transcripts_deferred"]
                self.runs.finish(run, complete=complete)
                if complete and self.mark_cutover and not self._cutover(namespace):
                    record_cursor(
                        self.registry,
                        IMPORTER,
                        namespace,
                        watermark=self.registry.clock(),
                        cursor=checksum,
                    )
            return {**out, "cutover": self._cutover(namespace)}
        except Exception as exc:
            if run is not None:
                with self.registry.db.transaction():
                    current = self.runs.get(run["run_id"])
                    if current["status"] == "running":
                        self.runs.finish(
                            current,
                            complete=False,
                            errors=[self._interrupted(exc)],
                        )
            raise

    def _store_file(
        self,
        namespace: str,
        run_id: str,
        entry: BundleEntry,
        file: BundleFile,
        candidates: list,
        unresolved: int,
    ) -> tuple[dict, Counter[str]] | None:
        """Store one transcript, a slice at a time. None when it is already stored.

        Each slice commits with its count of candidates done, so a run that is
        cut goes on from the last slice. Until the last one, the transcript's
        decisions are only partly there.
        """
        counts: Counter[str] = Counter()
        run = None
        done = False
        while not done:
            step = self._store_slice(namespace, run_id, entry, file, candidates, unresolved)
            if step is None:
                # Another importer finished it between two of these slices.
                break
            run, page_counts, done = step
            counts.update(page_counts)
        return None if run is None else (run, counts)

    def _store_slice(
        self,
        namespace: str,
        run_id: str,
        entry: BundleEntry,
        file: BundleFile,
        candidates: list,
        unresolved: int,
    ) -> tuple[dict, Counter[str], bool] | None:
        """One transaction of a transcript: all of it or nothing. True when it was the last.

        The database can end this transaction to break a deadlock with another
        importer. Nothing of the slice is stored then, so it starts again.
        """
        for attempt in range(1, STORE_ATTEMPTS + 1):
            # The first candidate of this slice and the one being stored.
            position = [0, 0]
            try:
                with self._lock(namespace):
                    if not self._new_files([entry], namespace):
                        return None
                    run = self.runs.get(run_id)
                    done = True
                    with self.runs.page(run, self.access) as page_counts:
                        if unresolved:
                            page_counts["passages_unresolved"] += unresolved
                            page_counts["transcripts_deferred"] += 1
                        else:
                            done = self._record(run, file, candidates, page_counts, position)
                            if done:
                                run["next_checkpoint"] = {"evidence_id": file.revision.evidence_id}
                        if done:
                            page_counts["files_read"] += 1
                            page_counts["excluded_events"] += file.excluded
                return run, page_counts, done
            except WriteHeldTooLong:
                logger.error(
                    "Transcript %s: the write limit ended the slice that began at candidate %d, "
                    "while on candidate %d of %d",
                    entry.source_id,
                    position[0] + 1,
                    position[1] + 1,
                    len(candidates),
                )
                raise
            except RegistryBusy:
                if attempt == STORE_ATTEMPTS:
                    raise
                logger.warning(
                    "A transcript met a deadlock and starts its slice again (%d)", attempt
                )
        return None

    def _interrupted(self, exc: BaseException) -> str:
        """The run's error: the redacted exception chain and the transcript it stopped on."""
        line = _failure_line(_failure(exc, self.failure_position), outcome="interrupted")
        if self.failure_source:
            line += f" (source {self.failure_source})"
        return line

    def _record(
        self,
        run: dict,
        file: BundleFile,
        candidates: list,
        counts: Counter[str],
        position: list[int],
    ) -> bool:
        """Store the next slice of a transcript's candidates. True when all are stored."""
        started = time.monotonic()
        corpus = (run["corpus_id"], run["policy_version"])
        rev = file.revision
        listed = digest(_json_bytes([[c.start, c.end, c.quote] for c in candidates]))
        eid, created = self.store.record_revision(rev, corpus=corpus, run_id=run["run_id"])
        first = 0
        if created:
            counts["stored_evidence"] += 1
            attribution = Attribution("source_account", eid)
            file._session_fields(attribution, include_model=True)
            self.store.record_attributions(
                [
                    attribution,
                    tool_attribution("importer", eid, identity=IMPORT_ACTOR_SUB, version=VERSION),
                ],
                corpus_id=corpus[0],
            )
        else:
            stored = self._partial().get(eid)
            if stored is None:
                return True
            # A count only means something in the list it was taken from. Another
            # list starts over; a quote already stored is not stored twice.
            first = stored[0] if stored[1] == listed else 0
            # A revision never changes: check quotes against this text instead
            # of reading a long transcript back for each one.
            self.store._written = {eid: rev.original_text}
        position[:] = [first, first]
        for index in range(first, len(candidates)):
            position[1] = index
            self._record_candidate(run, file, eid, candidates[index], counts)
            if index + 1 < len(candidates) and time.monotonic() - started >= SLICE_SECONDS:
                record_cursor(self.registry, PARTIAL, eid, watermark=index + 1, cursor=listed)
                return False
        for finished in [eid, *self._covered(rev, eid)]:
            self.registry.db.execute(
                "DELETE FROM registry_sync_state WHERE source_system = ? AND stream = ?",
                (PARTIAL, finished),
            )
        return True

    def _covered(self, rev: SourceRevision, eid: str) -> list[str]:
        """Unfinished older revisions of this source whose whole text ``rev`` holds.

        Only those: a longer revision, imported in part before an older bundle
        is replayed, still has candidates to store.
        """
        others = tuple(stream for stream in self._partial() if stream != eid)
        if not others:
            return []
        marks = ", ".join("?" for _ in others)
        rows = self.registry.db.execute(
            "SELECT evidence_id, original_text FROM registry_source_revisions "  # noqa: S608
            f"WHERE source_system = ? AND source_id = ? AND evidence_id IN ({marks})",
            (rev.source_system, rev.source_id, *others),
        )
        return [older for older, text in rows if rev.original_text.startswith(text)]

    def _record_candidate(
        self, run: dict, file: BundleFile, eid: str, candidate: Any, counts: Counter[str]
    ) -> None:
        corpus = (run["corpus_id"], run["policy_version"])
        rev = file.revision
        self.store.validate_quote(eid, candidate.quote, candidate.start, candidate.end)
        span = next(
            (
                span
                for span in file.spans
                if span.start <= candidate.start < candidate.end <= span.end
            ),
            None,
        )
        if file.spans and span is None:
            raise QuoteMismatch("quote must lie within one transcript event")
        author = file.author(span, candidate.start, candidate.end)
        if author.values.get("actor_kind") == "human" and self.user:
            # A person's words in a session are its owner's: the admitted subject.
            author.set("original_identity", self.user, "stated", pointer="manifest.user")
        touch = rev.original_text[span.start : span.end] if span is not None else ""
        ids = materialize(
            self.registry,
            run=run,
            ctx=self.access,
            source_system=rev.source_system,
            evidence_id=eid,
            source_url="",
            repo=file.meta.get("repo", ""),
            candidates=[candidate],
            attributions=[author],
            counts=counts,
            identity=rev.source_id,
            occurred_at=span.timestamp if span else 0,
            ticket=file.meta.get("ticket", ""),
            session_history=True,
            touch_text=touch,
            store=self.store,
        )
        if not ids:
            raise RegistryError("could not materialize a session decision")
        author.object_id = ids[0]
        author.decision_revision = 1
        self.store.record_attributions([author], corpus_id=corpus[0])


def _reattribute(access: AccessContext, user: str, bundle: Path, *, apply: bool) -> dict:
    from mira.registry.session_reattribution import SessionReattribution

    if apply:
        from mira.registry import get_registry

        registry = get_registry()
        if registry is None:
            raise RegistryError("session history registry is unavailable")
        return SessionReattribution(registry, access=access, user=user, bundle=bundle).run(
            apply=True
        )
    from mira.registry.db import RegistryDB, default_location
    from mira.registry.service import Registry

    url, path = default_location()
    with closing(RegistryDB(url=url, path=path, read_only=True)) as db:
        return SessionReattribution(Registry(db), access=access, user=user, bundle=bundle).run()


def _author_names(*, apply: bool) -> dict:
    from mira.registry.author_names import AuthorNames

    if apply:
        from mira.registry import get_registry

        registry = get_registry()
        if registry is None:
            raise RegistryError("session history registry is unavailable")
        return AuthorNames(registry).run(apply=True)
    from mira.registry.db import RegistryDB, default_location
    from mira.registry.service import Registry

    url, path = default_location()
    with closing(RegistryDB(url=url, path=path, read_only=True)) as db:
        return AuthorNames(Registry(db)).run()


@datadog.command("registry.session_history")
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.session_history")
    commands = parser.add_subparsers(dest="command", required=True)
    exporter = commands.add_parser("export")
    importer = commands.add_parser("import")
    reattribute = commands.add_parser(
        "reattribute",
        help="relabel stored records whose quotes the current author rule gives to an agent",
    )
    for command in (exporter, importer, reattribute):
        command.add_argument("--user", required=True)
        command.add_argument("--bundle", required=True, type=Path)
    exporter.add_argument("--source", action="append", required=True, metavar="TYPE=DIR")
    exporter.add_argument("--unavailable", action="append", default=[], metavar="TYPE:NAME=REASON")
    importer.add_argument("--apply", action="store_true")
    importer.add_argument("--mark-cutover", action="store_true")
    reattribute.add_argument("--apply", action="store_true")
    author_names = commands.add_parser(
        "author-names",
        help="replace session ids stored as decision authors with the owner's name, or nothing "
        "(run after reattribute)",
    )
    author_names.add_argument("--apply", action="store_true")
    router = commands.add_parser(
        "export-kory",
        aliases=["export-router-acp"],
        help="export kory CLI sessions under the given working folders",
    )
    router.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="the kory CLI's state folder (default: the folder the kory CLI uses)",
    )
    router.add_argument("--cwd-prefix", action="append", required=True, metavar="DIR")
    router.add_argument("--repo", default="", metavar="OWNER/NAME")
    router.add_argument("--user", required=True)
    router.add_argument("--since", default="", metavar="ISO-8601")
    router.add_argument("--out", required=True, type=Path)
    router.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    importer = None
    try:
        if args.command in {"export-kory", "export-router-acp"}:
            from mira.legacy_names import warn_deprecated
            from mira.registry.kory_export import default_state_dir, export_kory

            if args.command == "export-router-acp":
                warn_deprecated("session_history export-router-acp", "export-kory")
            out = export_kory(
                state_dir=args.state_dir or default_state_dir(),
                cwd_prefixes=args.cwd_prefix,
                user=args.user,
                out=args.out,
                repo=args.repo,
                since=args.since,
                dry_run=args.dry_run,
            )
        elif args.command == "author-names":
            out = _author_names(apply=args.apply)
        elif args.command == "export":
            sources = []
            for value in args.source:
                kind, separator, path = value.partition("=")
                if not separator or not path:
                    parser.error("--source requires TYPE=DIR")
                sources.append((kind, Path(path)))
            unavailable = []
            for value in args.unavailable:
                source, equals, reason = value.partition("=")
                system, colon, name = source.partition(":")
                if not equals or not colon:
                    parser.error("--unavailable requires TYPE:NAME=REASON")
                unavailable.append({"system": system, "name": name, "reason": reason})
            out = export_bundle(
                args.bundle,
                user=args.user,
                sources=sources,
                unavailable=unavailable,
            )
        else:
            from mira.registry import get_registry
            from mira.registry.access import operator_context

            access = operator_context()
            if session_subject(args.user) not in require_import(access).session_subjects:
                raise AccessDenied("the session subject is not admitted by the corpus policy")
            if args.command == "reattribute":
                out = _reattribute(access, args.user, args.bundle, apply=args.apply)
                json.dump(out, sys.stdout, indent=2)
                sys.stdout.write("\n")
                return 0
            settings = {
                "access": access,
                "user": args.user,
                "bundle": args.bundle,
                "mark_cutover": args.mark_cutover,
            }
            if args.apply:
                registry = get_registry()
                if registry is None:
                    raise RegistryError("session history registry is unavailable")
                importer = SessionHistoryImporter(registry, **settings)
                out = importer.run(apply=True)
            else:
                from mira.registry.db import RegistryDB, default_location
                from mira.registry.service import Registry

                url, path = default_location()
                with closing(RegistryDB(url=url, path=path, read_only=True)) as db:
                    out = SessionHistoryImporter(Registry(db), **settings).run()
    except EmptyCutover as exc:
        parser.exit(1, f"{exc}\n")
    except AccessDenied:
        parser.exit(1, "session history import denied by corpus policy\n")
    except DATABASE_ERRORS:
        parser.exit(1, "session history database operation failed\n")
    except Exception as exc:
        failure = _failure(exc, getattr(importer, "failure_position", None))
        report = getattr(importer, "report", None)
        if report is not None:
            sys.stdout.write(json.dumps({**report, "failure": failure}) + "\n")
            sys.stdout.flush()
        parser.exit(1, _failure_line(failure, outcome="failed") + "\n")
    if "failure" in out:
        sys.stderr.write(_failure_line(out["failure"], outcome="deferred") + "\n")
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
