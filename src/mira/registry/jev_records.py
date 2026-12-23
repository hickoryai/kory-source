"""Records of what each Jev call did, written behind the answer.

A search, read or judge turn only queues its record. One background thread
writes it, so recording adds no database work to an answer and cannot make it
time out. When the queue is full or a write fails, the record is dropped.

Records hold ids, counts, scores and timings. They never hold decision
wording, query text or a caller's name. ``jev_report`` reads them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from mira.registry import jev
from mira.registry.model import Actor

logger = logging.getLogger(__name__)

MAX_PENDING = 256
# The largest page a search returns.
MAX_IDS = 200
_DECISION_ID = re.compile(r"(?:dec|reg)_[0-9a-f]{12}")
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jev-records")
_pending = threading.BoundedSemaphore(MAX_PENDING)


def _later(reg: Any, write: Callable[[], None]) -> None:
    """Queue ``write``. Never waits and never raises."""
    if reg.db.read_only:
        return
    if not _pending.acquire(blocking=False):
        logger.warning("Jev record dropped: the queue is full")
        return

    def run() -> None:
        try:
            write()
        except Exception as exc:
            logger.warning("Jev record not saved: %s", type(exc).__name__)
        finally:
            _pending.release()

    try:
        _writer.submit(run)
    except RuntimeError:  # The process is exiting.
        _pending.release()


def flush() -> None:
    """Wait for every record queued so far."""
    _writer.submit(lambda: None).result()


def _insert(reg: Any, table: str, row: dict[str, Any]) -> None:
    row = {"id": f"jev_{uuid.uuid4().hex}", **row}
    marks = ", ".join("?" for _ in row)
    reg.db.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})",  # noqa: S608 - fixed names
        list(row.values()),
    )


def _reader_key(actor: Actor) -> str:
    """Pairs one caller's searches and reads without storing who it is."""
    who = json.dumps([actor.kind, actor.sub, actor.session])
    return hashlib.sha256(who.encode()).hexdigest()[:16]


def _call_row(call: jev.Call, only: list[str], promoted: int) -> dict[str, Any]:
    return {
        "mode": call.mode,
        "outcome": call.outcome,
        "latency_ms": call.latency_ms,
        "pool_size": call.pool_size,
        "flagged": len(call.scores),
        "promoted": promoted,
        "jev_only_ids": json.dumps(only),
        "jev_only_scores": json.dumps([call.scores.get(oid, 0.0) for oid in only]),
        "created_at": time.time(),
    }


def search(
    reg: Any,
    actor: Actor,
    call: jev.Call,
    word_ids: list[str],
    picks: list[str],
    started: float,
    first_done: float,
) -> None:
    """One search that reached Jev.

    ``started`` and ``first_done`` are the monotonic times at which the search
    began and its first read ended.
    """
    words, now = set(word_ids), time.monotonic()
    row = {
        **_call_row(call, [oid for oid in picks if oid not in words], len(picks)),
        "search_ms": (now - started) * 1000,
        "after_first_ms": (now - first_done) * 1000,
        "word_count": len(word_ids),
        "word_ids": json.dumps(word_ids[:MAX_IDS]),
        "reader": _reader_key(actor),
    }
    _later(reg, lambda: _insert(reg, "registry_jev_calls", row))


def conflict(reg: Any, call: jev.Call, object_id: str, added: list[str]) -> None:
    """One conflict screen, and the candidates only Jev added."""
    row = {**_call_row(call, added, len(added)), "object_id": object_id}
    _later(reg, lambda: _insert(reg, "registry_jev_calls", row))


def read(reg: Any, actor: Actor, ids: Iterable[str]) -> None:
    """One read by id. Kept only while Jev is on, and only for real decision ids."""
    found = [oid for oid in dict.fromkeys(ids) if _DECISION_ID.fullmatch(oid)][:MAX_IDS]
    if not found:
        return
    row = {
        "reader": _reader_key(actor),
        "decision_ids": json.dumps(found),
        "created_at": time.time(),
    }

    def write() -> None:
        # Checked here so the read itself does not wait on the key file.
        if jev.key():
            _insert(reg, "registry_jev_reads", row)

    _later(reg, write)


def judged(reg: Any, object_id: str, candidate: dict, relation: str) -> None:
    """One conflict judge turn that gave a verdict."""
    row = {
        "object_id": object_id,
        "candidate_id": candidate["id"],
        "source": candidate.get("found_by", ""),
        "relation": relation,
        "created_at": time.time(),
    }
    _later(reg, lambda: _insert(reg, "registry_conflict_judgments", row))
