"""Database-only transport for traced classification of admitted history imports.

The worker gets no corpus read API. Every poll and answer rechecks the live
policy and parent run. Attempts are fenced so late answers cannot win a retry.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any

from mira.registry.access import (
    SHARED_SQL,
    AccessDenied,
    current_policy,
    operator_context,
    require_import,
)
from mira.registry.busy import RegistryBusy
from mira.registry.db import is_unique_violation
from mira.registry.repository_scope import record_visible

POLL_SECONDS = 0.5
_DETAIL_CHARS = 500
# After its deadline, how long a waiter may still take to read a reply.
_OVERDUE_SECONDS = 60
# The field of a stored body that names its decisions. A worker never gets it.
_DECISIONS = "decision_ids"
# Digests of the public wording that a prompt holds, by decision. A worker never gets it.
_SHOWN = "shown"
# Runs whose seat calls the worker answers: decision extraction, and the
# owner-correction pass's contradiction judge over imported records, and the sort of
# older decisions by who they are for.
EXTRACTOR = "kory-source.decision-llm"
CORRECTION_EXTRACTOR = "kory-source.owner-corrections"
CORRECTION_SYSTEM = "owner_corrections"
SCOPE_EXTRACTOR = "kory-source.scope-backfill"
SCOPE_SYSTEM = "scope_backfill"
_EXTRACTORS = {CORRECTION_SYSTEM: CORRECTION_EXTRACTOR, SCOPE_SYSTEM: SCOPE_EXTRACTOR}
# PostgreSQL advisory lock serializing claims. No other lock may use this key.
_CLAIM_LOCK = 1282_5004


def correction_stream(corpus_id: str) -> str:
    return f"{CORRECTION_SYSTEM}:{corpus_id}"


def scope_stream(corpus_id: str) -> str:
    return f"{SCOPE_SYSTEM}:{corpus_id}"


def _without_text(body: dict) -> str:
    """Only what ``admitted`` reads of a stored body."""
    kept = ("model", "allow_model_fallback", "requested_model")
    return json.dumps({key: body[key] for key in kept if key in body})


def _worker_detail(raw: str | None) -> str:
    try:
        body = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return ""
    if not isinstance(body, dict):
        return ""
    detail = body.get("detail")
    if not isinstance(detail, str):
        return ""
    return " ".join(detail.split())[:_DETAIL_CHARS]


_COLUMNS = (
    "id",
    "run_id",
    "corpus_id",
    "policy_sha256",
    "body_json",
    "state",
    "attempt",
    "deadline_at",
    "lease_until",
    "created_at",
    "result_json",
    "error_code",
)


class ImportWorkStore:
    def __init__(self, registry: Any):
        self.registry = registry
        self.db = registry.db

    def get(self, work_id: str, *, lock: bool = False) -> dict | None:
        locking = " FOR UPDATE" if lock and self.db.server else ""
        rows = self.db.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM registry_import_work WHERE id = ?{locking}",  # noqa: S608
            (work_id,),
        )
        return dict(zip(_COLUMNS, rows[0], strict=True)) if rows else None

    def admitted(self, row: dict) -> bool:
        return self._admission_expires_at(row) is not None

    def _admission_expires_at(self, row: dict, *, lock_run: bool = False) -> float | None:
        locking = " FOR SHARE" if lock_run and self.db.server else ""
        runs = self.db.execute(
            "SELECT corpus_id, policy_version, status, stream, operator_principal, extractor, "
            "extractor_model, source_system "
            f"FROM registry_import_runs WHERE run_id = ?{locking}",  # noqa: S608
            (row["run_id"],),
        )
        now = time.time()
        policy = current_policy(now)
        if (
            not runs
            or policy is None
            or policy.corpus_id != row["corpus_id"]
            or policy.manifest_sha256 != row["policy_sha256"]
        ):
            return None
        corpus, version, status, stream, principal, extractor, model, source = runs[0]
        if source == "slack":
            channel_scope = stream.rsplit(":", 2)
            in_scope = (
                len(channel_scope) == 3
                and channel_scope[0] == corpus
                and channel_scope[2] in policy.slack_channels
            )
        elif source == CORRECTION_SYSTEM:
            in_scope = stream == correction_stream(corpus) and policy.owner_corrections != "off"
        elif source == SCOPE_SYSTEM:
            in_scope = stream == scope_stream(corpus)
        elif source == "session_history":
            in_scope = (
                stream.startswith("session:")
                and stream.removeprefix("session:") in policy.session_subjects
            )
        else:
            in_scope = stream.startswith("repository:") and policy.admits_repository(
                stream.removeprefix("repository:")
            )
        body = json.loads(row["body_json"])
        allow_model_fallback = body.get("allow_model_fallback") is True
        model_matches = body.get("model") == model or (
            allow_model_fallback
            and body.get("model") == "auto"
            and body.get("requested_model") == model
        )
        if not (
            corpus == policy.corpus_id
            and version == policy.policy_version
            and status == "running"
            and in_scope
            and extractor == _EXTRACTORS.get(source, EXTRACTOR)
            and (not allow_model_fallback or source == "session_history")
            and model_matches
        ):
            return None
        expires_at = max(
            (
                grant.expires_at or policy.expires_at
                for grant in policy.import_operators
                if grant.key == principal
            ),
            default=0.0,
        )
        return min(expires_at, policy.expires_at) if expires_at > now else None

    def _all_shared(self, decisions: Sequence[str]) -> bool:
        """Whether every one is still shared. A caller that acts on it holds their locks.

        The worker is on another person's computer, so it gets no Personal text.
        """
        if not decisions:
            return True
        marks = ", ".join("?" for _ in decisions)
        shared = self.db.execute(
            f"SELECT id FROM registry_decisions WHERE id IN ({marks}) AND {SHARED_SQL}",  # noqa: S608
            tuple(decisions),
        )
        return len(shared) == len(set(decisions))

    def _same_words(self, shown: Mapping[str, str]) -> bool:
        """Whether each may still be read, in the public wording the prompt was made from."""
        if not shown:
            return True
        from mira.registry import wording
        from mira.registry.scope_report import shown_digest

        found = self.registry._get_many(shown)
        if not all(record_visible(obj) for obj in found.values()):
            return False  # Its repository was switched off.
        copies = wording.public_records(self.db, list(found.values()))
        return {copy["id"]: shown_digest(copy) for copy in copies} == dict(shown)

    def enqueue(
        self,
        run_id: str,
        corpus_id: str,
        body: dict,
        deadline_at: float,
        decisions: Sequence[str] = (),
        shown: Mapping[str, str] | None = None,
    ) -> str:
        """Queue one prompt. ``decisions`` are the ids whose text it holds, for ``_claim``.

        With ``shown``, it is handed out only while their public wording has these digests.
        """
        context = operator_context()
        policy = require_import(context)
        owners = self.db.execute(
            "SELECT operator_principal FROM registry_import_runs WHERE run_id = ?", (run_id,)
        )
        if not owners or owners[0][0] != context.principal:
            raise AccessDenied("classification batches must belong to the enqueueing operator")
        work_id = "iw_" + uuid.uuid4().hex
        # Only completion fields produced by the classifier cross this boundary.
        envelope = {key: body[key] for key in ("prompt", "model", "timeout_seconds")}
        envelope["priority"] = "review"
        if body.get("allow_model_fallback") is True:
            envelope["allow_model_fallback"] = True
            if body.get("model") == "auto":
                envelope["requested_model"] = body.get("requested_model")
        if decisions:
            envelope[_DECISIONS] = list(decisions)
        if shown:
            envelope[_SHOWN] = dict(shown)
        row = {
            "run_id": run_id,
            "corpus_id": corpus_id,
            "policy_sha256": policy.manifest_sha256,
            "body_json": json.dumps(envelope),
        }
        if not self.admitted(row):
            raise AccessDenied("classification work requires an admitted running import")
        self.db.execute(
            "INSERT INTO registry_import_work (id, run_id, corpus_id, policy_sha256, body_json, deadline_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                work_id,
                run_id,
                corpus_id,
                policy.manifest_sha256,
                row["body_json"],
                deadline_at,
                time.time(),
            ),
        )
        return work_id

    def expire(self, row: dict, now: float) -> None:
        if row["deadline_at"] <= now:
            code = "no_worker_before_deadline" if not row["attempt"] else "import_deadline"
        elif row["state"] == "leased" and row["lease_until"] <= now:
            if row["attempt"] < 2:
                self.db.execute(
                    "UPDATE registry_import_work SET state = 'pending' WHERE id = ? AND state = 'leased' AND attempt = ?",
                    (row["id"], row["attempt"]),
                )
                return
            code = "timeout"
        else:
            return
        self.db.execute(
            "UPDATE registry_import_work SET state = 'failed', error_code = ? WHERE id = ? AND state IN ('pending', 'leased')",
            (code, row["id"]),
        )

    def claim(self) -> dict | None:
        """Lease the next item, or None: only one item is leased at a time.

        A unique index holds that. A release from before this lock had its own
        key can lease between this one's check and its update; the loser gets
        nothing now and asks again. So does one that meets a held decision: the
        same poll may have a review to hand out.
        """
        try:
            return self._claim()
        except RegistryBusy:
            return None
        except Exception as exc:
            if not is_unique_violation(exc):
                raise
            return None

    def _claim(self) -> dict | None:
        with self.db.transaction():
            # Serialize claims across service instances as well as SQLite threads.
            if self.db.server:
                self.db.execute("SELECT pg_advisory_xact_lock(?)", (_CLAIM_LOCK,))
            now = time.time()
            self.db.execute(
                "UPDATE registry_import_work SET state = 'failed', error_code = "
                "CASE WHEN attempt = 0 THEN 'no_worker_before_deadline' ELSE 'import_deadline' END "
                "WHERE state IN ('pending', 'leased') AND deadline_at <= ?",
                (now,),
            )
            self.db.execute(
                "UPDATE registry_import_work SET state = 'failed', error_code = 'timeout' "
                "WHERE state = 'leased' AND lease_until <= ? AND attempt >= 2",
                (now,),
            )
            self.db.execute(
                "UPDATE registry_import_work SET state = 'pending' "
                "WHERE state = 'leased' AND lease_until <= ? AND attempt < 2",
                (now,),
            )
            self._forget_overdue_scope_work(now)
            # One import seat globally. Review work has its own reserved capacity.
            if self.db.execute(
                "SELECT id FROM registry_import_work WHERE state = 'leased' LIMIT 1"
            ):
                return None
            policy = current_policy()
            if policy is None:
                return None
            operators = tuple(
                m.key for m in policy.import_operators if not m.expires_at or m.expires_at > now
            )
            streams = tuple("repository:" + repo for pair in policy.repositories for repo in pair)
            streams += tuple("session:" + subject for subject in policy.session_subjects)
            if policy.owner_corrections != "off":
                streams += (correction_stream(policy.corpus_id),)
            streams += (scope_stream(policy.corpus_id),)
            if not operators or not streams:
                return None

            def marks(values):
                return ", ".join("?" for _ in values)

            rows = self.db.execute(
                "SELECT "
                + ", ".join("w." + col for col in _COLUMNS)
                + ", r.source_system FROM registry_import_work w JOIN registry_import_runs r ON r.run_id = w.run_id "
                "WHERE w.state = 'pending' AND w.corpus_id = ? AND w.policy_sha256 = ? "
                "AND r.corpus_id = w.corpus_id AND r.policy_version = ? AND r.status = 'running' "
                "AND r.extractor IN (?, ?, ?) "
                f"AND r.operator_principal IN ({marks(operators)}) AND r.stream IN ({marks(streams)}) "
                "ORDER BY w.created_at, w.id LIMIT 1",
                (
                    policy.corpus_id,
                    policy.manifest_sha256,
                    policy.policy_version,
                    EXTRACTOR,
                    CORRECTION_EXTRACTOR,
                    SCOPE_EXTRACTOR,
                    *operators,
                    *streams,
                ),
            )
            if not rows:
                return None
            *stored, source = rows[0]
            row = dict(zip(_COLUMNS, stored, strict=True))
            body = json.loads(row["body_json"])
            decisions = body.pop(_DECISIONS, [])
            shown = body.pop(_SHOWN, {})
            # Only work about decisions names any. It was queued while they were shared,
            # maybe minutes ago or for an earlier lease. Nothing that holds a decision's
            # lock waits for the claim lock. All that is read before this wait can be old.
            with self.registry._object_locks(decisions):
                # An older release queued corrections without the ids: refused too.
                named = bool(decisions) or source not in _EXTRACTORS
                if not named or not self._all_shared(decisions):
                    self._erase(row, body, "became_personal" if named else "decisions_unknown")
                    return None
                if source == SCOPE_SYSTEM and (
                    set(shown) != set(decisions) or not self._same_words(shown)
                ):
                    self._erase(row, body, "wording_changed")
                    return None
                if not self.admitted(row):
                    return None
                return self._lease(row, body)

    def _erase(self, row: dict, body: dict, code: str) -> None:
        """End work that no worker may get. Only what ``admitted`` reads stays of its body.

        Its waiter may have ended it meanwhile. The text goes then too, and that reason stays.
        """
        self.db.execute(
            # MySQL sets the columns in this order, so ``state`` is last.
            "UPDATE registry_import_work SET body_json = ?, result_json = '{}', "
            "error_code = CASE WHEN state = 'pending' THEN ? ELSE error_code END, state = 'failed' "
            "WHERE id = ? AND state IN ('pending', 'failed') AND attempt = ?",
            (
                _without_text(body),
                code,
                row["id"],
                row["attempt"],
            ),
        )

    def _lease(self, row: dict, body: dict) -> dict | None:
        """Lease ``row``, unless its deadline passed or its waiter ended it meanwhile."""
        now = time.time()
        if row["deadline_at"] <= now:
            return None
        attempt = row["attempt"] + 1
        lease = min(row["deadline_at"], now + float(body["timeout_seconds"]) + 30)
        leased = self.db.execute_rowcount(
            "UPDATE registry_import_work SET state = 'leased', attempt = ?, lease_until = ? "
            "WHERE id = ? AND state = 'pending' AND attempt = ?",
            (attempt, lease, row["id"], row["attempt"]),
        )
        if not leased:
            return None
        body["timeout_seconds"] = max(1, min(float(body["timeout_seconds"]), lease - now - 30))
        return {
            "work_id": f"{row['id']}:{attempt}",
            "kind": "corpus_import",
            "run_id": row["run_id"],
            "body": body,
            "timeout_seconds": max(1, lease - now - 30),
        }

    @contextmanager
    def sending(self, wire_id: str) -> Iterator[float | None]:
        """Fence the claim and decisions through handoff. Yield its monotonic deadline."""
        work_id, _, attempt = wire_id.partition(":")
        # The row fences retries. Import pages lock decisions before updating
        # their run checkpoint, so take the parent lock after the decision locks.
        with self.db.transaction():
            row = self.get(work_id, lock=True)
            if row is None or row["state"] != "leased" or str(row["attempt"]) != attempt:
                yield None
                return
            body = json.loads(row["body_json"])
            decisions = body.get(_DECISIONS, [])
            with self.registry._object_locks(decisions):
                admission_expires = self._admission_expires_at(row, lock_run=True)
                if (
                    admission_expires is None
                    or not self._all_shared(decisions)
                    or not self._same_words(body.get(_SHOWN, {}))
                ):
                    yield None
                    return
                expires_at = min(row["lease_until"], row["deadline_at"], admission_expires)
                sampled_at = time.monotonic()
                remaining = expires_at - time.time()
                yield sampled_at + remaining if remaining > 0 else None

    def hand_back(self, wire_id: str) -> None:
        """Undo a claim that was never sent to a worker. It uses no attempt."""
        work_id, _, attempt = wire_id.partition(":")
        self.db.execute(
            "UPDATE registry_import_work SET state = 'pending', attempt = attempt - 1, "
            "lease_until = 0 WHERE id = ? AND state = 'leased' AND attempt = ?",
            (work_id, int(attempt)),
        )

    def answer(self, wire_id: str, payload: dict) -> bool:
        work_id, _, attempt = wire_id.partition(":")
        with self.db.transaction():
            row = self.get(work_id)
            if row is None or not self.admitted(row):
                return False
            self.expire(row, time.time())
            row = self.get(work_id)
            if row is None or row["state"] != "leased" or str(row["attempt"]) != attempt:
                return False
            error = payload.get("error", "")
            state = "failed" if error else "answered"
            if error == "timeout" and row["attempt"] < 2:
                state = "pending"
            params = (state, json.dumps(payload), error, work_id, row["attempt"])
            if self.db.mysql:
                return bool(
                    self.db.execute_rowcount(
                        "UPDATE registry_import_work SET state = ?, result_json = ?, error_code = ? WHERE id = ? AND state = 'leased' AND attempt = ?",
                        params,
                    )
                )
            rows = self.db.execute(
                "UPDATE registry_import_work SET state = ?, result_json = ?, error_code = ? WHERE id = ? AND state = 'leased' AND attempt = ? RETURNING id",
                params,
            )
            return bool(rows)

    def forget_scope_work(self, run_id: str) -> None:
        """End what a stopped sort of ``run_id`` left in the queue, and drop its texts."""
        for (work_id,) in self.db.execute(
            "SELECT id FROM registry_import_work WHERE run_id = ?", (run_id,)
        ):
            self._forget(work_id)

    def _forget_overdue_scope_work(self, now: float) -> None:
        """Drop the texts that a killed sort left. A live one has read its reply by then."""
        for (work_id,) in self.db.execute(
            "SELECT w.id FROM registry_import_runs r "
            "JOIN registry_import_work w ON w.run_id = r.run_id "
            "WHERE r.source_system = ? AND w.deadline_at <= ? "
            "AND (w.body_json LIKE ? OR w.result_json <> '{}')",
            (SCOPE_SYSTEM, now - _OVERDUE_SECONDS, '%"prompt"%'),
        ):
            self._forget(work_id)

    def _forget(self, work_id: str) -> None:
        """End one item, and drop the prompt and the reply that it holds."""
        row = self.get(work_id)
        if row is not None:
            self.db.execute(
                # MySQL sets the columns in this order, so ``state`` is last.
                "UPDATE registry_import_work SET body_json = ?, result_json = '{}', "
                "error_code = CASE WHEN state IN ('pending', 'leased') THEN 'waiter_ended' "
                "ELSE error_code END, "
                "state = CASE WHEN state IN ('pending', 'leased') THEN 'failed' ELSE state END "
                "WHERE id = ?",
                (_without_text(json.loads(row["body_json"])), work_id),
            )

    def transport(
        self,
        run_id: str,
        corpus_id: str,
        deadline,
        decisions: Sequence[str] = (),
        shown: Mapping[str, str] | None = None,
        fence: Callable[[], AbstractContextManager] = nullcontext,
    ):
        """Completes through an import worker, for text of ``decisions`` that are all shared.

        With ``shown`` (see ``enqueue``), the queue keeps no text once this ends. The prompt
        is queued inside ``fence``, which raises when the caller may no longer queue any.
        """

        async def complete(request: dict) -> dict:
            from mira.llm.kory import RouterTransportError

            with self.registry._object_locks(decisions), fence():
                if not self._all_shared(decisions):
                    raise AccessDenied("a decision of this work became personal")
                if not self._same_words(shown or {}):
                    raise AccessDenied("the wording of a decision of this work changed")
                # After the wait for the locks, which the deadline includes.
                remaining = (
                    deadline() - time.monotonic()
                    if deadline() is not None
                    else float(request["timeout"]) * 2 + 60
                )
                work_id = self.enqueue(
                    run_id,
                    corpus_id,
                    request["body"],
                    time.time() + max(0, remaining),
                    decisions,
                    shown,
                )
            try:
                while True:
                    row = self.get(work_id)
                    if row is None or not self.admitted(row):
                        raise RouterTransportError("import admission revoked", kind="router_failed")
                    self.expire(row, time.time())
                    row = self.get(work_id)
                    if row["state"] == "answered":
                        return json.loads(row["result_json"])
                    if row["state"] == "failed":
                        code = row["error_code"] or "router_failed"
                        kind = "router_failed"
                        if code == "workstation_outage" or (
                            request["body"].get("allow_model_fallback") is True
                            and code in {"seat_exhausted", "model_mismatch", "timeout"}
                        ):
                            kind = code
                        detail = _worker_detail(row.get("result_json"))
                        message = f"import worker: {code}"
                        if detail:
                            message = f"{message}: {detail}"
                        raise RouterTransportError(message, kind=kind)
                    await asyncio.sleep(POLL_SECONDS)
            finally:
                self.db.execute(
                    "UPDATE registry_import_work SET state = 'failed', error_code = 'waiter_ended' WHERE id = ? AND state IN ('pending', 'leased')",
                    (work_id,),
                )
                if shown:
                    self._forget(work_id)

        return complete
