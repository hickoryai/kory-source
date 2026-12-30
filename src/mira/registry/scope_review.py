"""The stored preview of a scope backfill, which each owner answers on the Decisions page.

A run of ``scope_backfill queue-preview`` publishes it. A row holds ids, digests and an
outcome, and no wording: the page reads the words of the decisions that are still shared.
The owner comes from the sign-in alone, so nobody reads another person's rows, admins
included. Approving moves an owner's candidates to rows that wait for ``scope_backfill
apply``. Nothing here changes a decision.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any
from uuid import uuid4

from mira.registry import access as _access
from mira.registry.access import AccessContext
from mira.registry.busy import retried
from mira.registry.import_work import SCOPE_SYSTEM, ImportWorkStore
from mira.registry.imports import ImportRuns
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.scope_approval import apply_text, digest, sha
from mira.registry.scope_report import CANDIDATE, ROW, build, reading, still_shared
from mira.registry.service import ConfirmedSave

ANSWER, PREVIEW, PENDING = "answer", "preview", "pending"
WAITING, APPROVED, DECLINED = "waiting", "approved", "declined"
_COLUMNS = ("run_id", "kind", *ROW, "state", "approval", "created_at")
# Publishing and answering take this one lock, so that an answer is never to a preview that
# is being replaced, and two last answers do not both leave the rows to the other.
_LOCK = "scope_backfill"


class OutOfDate(RegistryError):
    def __init__(self) -> None:
        super().__init__("This preview is out of date. Reload the page.")


class ScopeReviews:
    def __init__(self, registry: Any):
        self.registry = registry
        self.db = registry.db

    def _rows(self, where: str, params: Iterable[Any]) -> list[dict]:
        rows = self.db.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM registry_scope_backfill "  # noqa: S608
            f"WHERE {where} ORDER BY run_id, decision_id",
            tuple(params),
        )
        return [dict(zip(_COLUMNS, row, strict=True)) for row in rows]

    def _insert(self, run_id: str, kind: str, row: dict, state: str = "", approval: str = ""):
        values = {
            **{key: row[key] for key in ROW},
            "run_id": run_id,
            "kind": kind,
            "state": state,
            "approval": approval,
            "created_at": self.registry.clock(),
        }
        self.db.execute(
            f"INSERT INTO registry_scope_backfill ({', '.join(_COLUMNS)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
            tuple(values[column] for column in _COLUMNS),
        )

    # ── the job ───────────────────────────────────────────────────────

    def answers(self, run_id: str) -> dict[tuple[str, str], dict]:
        """What the worker said so far, by decision and the digest of the wording it read."""
        return {
            (row["decision_id"], row["shown"]): {
                "label": row["reason"],
                "confidence": row["confidence"],
            }
            for row in self._rows("run_id = ? AND kind = ?", (run_id, ANSWER))
        }

    @retried()
    def take(self, run: dict) -> None:
        """Let only the job that holds this ``run`` write from now on, and clear its queue.

        One sort runs at a time, but a job can lose the lock that says so with its
        connection, and must not write after the next one started. That one may be on
        another run, so the mark goes on every run of a sort, and any other that still
        counts as running ends: the queue hands out no prompt of it. It can go on later.
        """
        runs, work = ImportRuns(self.registry), ImportWorkStore(self.registry)
        run["checkpoint"] = uuid4().hex
        with self.registry._object_lock(_LOCK):
            self.db.execute(
                "UPDATE registry_import_runs SET checkpoint = ? WHERE source_system = ?",
                (json.dumps(run["checkpoint"]), SCOPE_SYSTEM),
            )
            work.forget_scope_work(run["run_id"])
            for (other,) in self.db.execute(
                "SELECT run_id FROM registry_import_runs "
                "WHERE source_system = ? AND status = 'running' AND run_id <> ?",
                (SCOPE_SYSTEM, run["run_id"]),
            ):
                runs.finish(runs.get(other), complete=False, errors=["another job started"])
                work.forget_scope_work(other)

    def _holds(self, run: dict) -> bool:
        now = ImportRuns(self.registry).get(run["run_id"])
        return now["status"] == "running" and now["checkpoint"] == run["checkpoint"]

    def require(self, run: dict) -> None:
        """Refuse a job that another one displaced."""
        if not self._holds(run):
            raise RegistryError("this run has ended, or another job goes on with it")

    @contextmanager
    def holding(self, run: dict) -> Iterator[None]:
        """No other job can take the run over in here. Refuses one that was displaced."""
        with self.registry._object_lock(_LOCK):
            self.require(run)
            yield

    @retried()
    def stop(self, run: dict, error: str) -> None:
        """End an unfinished run, which can go on later. Not one that another job holds."""
        with self.registry._object_lock(_LOCK):
            if self._holds(run):
                ImportRuns(self.registry).finish(run, complete=False, errors=[error])

    @retried()
    def keep_answers(self, run: dict, answers: dict[tuple[str, str], dict]) -> None:
        run_id = run["run_id"]
        with self.holding(run):
            for (decision_id, shown), answer in answers.items():
                self.db.execute(
                    "DELETE FROM registry_scope_backfill "
                    "WHERE run_id = ? AND kind = ? AND decision_id = ?",
                    (run_id, ANSWER, decision_id),
                )
                blank = {key: kind() for key, kind in ROW.items()}  # type: ignore[call-arg]
                row = {
                    **blank,
                    "decision_id": decision_id,
                    "shown": shown,
                    "reason": answer["label"],
                    "confidence": answer["confidence"],
                }
                self._insert(run_id, ANSWER, row)

    @retried()
    def publish(self, run: dict, rows: list[dict]) -> dict:
        """Show each owner their rows, in place of any earlier preview, and end the run.

        A decision whose owner already approved its change waits for that, and is left out.
        """
        with self.holding(run):
            approved = {
                row[0]
                for row in self.db.execute(
                    "SELECT decision_id FROM registry_scope_backfill WHERE kind = ?", (PENDING,)
                )
            }
            left = [row for row in rows if row["owner"] and row["decision_id"] not in approved]
            candidates = [row for row in left if row["outcome"] == CANDIDATE]
            self.db.execute(
                "DELETE FROM registry_scope_backfill WHERE kind = ? OR (kind = ? AND run_id = ?)",
                (PREVIEW, ANSWER, run["run_id"]),
            )
            for row in left if candidates else ():
                self._insert(run["run_id"], PREVIEW, row, WAITING)
            ImportRuns(self.registry).finish(run, complete=True)
        return {
            "outcomes": dict(Counter(row["outcome"] for row in rows)),
            "candidates": len(candidates),
            "owners_to_ask": len({row["owner"] for row in candidates}),
        }

    def approved(self, run_id: str, approval: str) -> list[dict]:
        """The candidates that wait to be applied because of this approval."""
        rows = self._rows(
            "run_id = ? AND kind = ? AND approval = ?", (run_id, PENDING, str(approval))
        )
        return [{key: row[key] for key in ROW} for row in rows]

    def approved_digest(self, run_id: str, approval: str) -> str:
        """The digest that ``approval`` approved on the page in this run, or nothing.

        Also after its rows are gone: the save of an approval keeps its key.
        """
        try:
            obj = self.registry.get(approval)
        except NotFound:
            return ""
        bound = obj["title"].rstrip(". ").rpartition(" ")[2].lower()
        saved = self.db.execute(
            "SELECT object_id FROM registry_write_keys WHERE key_sha256 = ?",
            (_save_key(run_id, obj["typed_by"], bound),),
        )
        return bound if saved and saved[0][0] == obj["id"] else ""

    def applied(self, run_id: str, approval: str) -> None:
        self.db.execute(
            "DELETE FROM registry_scope_backfill WHERE run_id = ? AND kind = ? AND approval = ?",
            (run_id, PENDING, approval),
        )

    # ── the page ──────────────────────────────────────────────────────

    def _own(self, people: Iterable[str], where: str = "1 = 1", params: tuple = ()) -> list[dict]:
        """The rows of these people, in one read: an approval moves rows between kinds."""
        names = sorted(people)
        if not names:
            return []
        marks = ", ".join("?" for _ in names)
        return self._rows(f"owner IN ({marks}) AND {where}", (*names, *params))

    @staticmethod
    def _previews(own: list[dict]) -> dict[tuple[str, str], list[dict]]:
        """The rows that wait for an answer, by run and owner."""
        groups: dict[tuple[str, str], list[dict]] = {}
        for row in own:
            if row["kind"] == PREVIEW and row["state"] == WAITING:
                groups.setdefault((row["run_id"], row["owner"]), []).append(row)
        return groups

    @retried()
    def for_page(
        self,
        people: Iterable[str],
        access: AccessContext,
        render: Callable[[list[dict]], Any] = list,
    ) -> Any:
        """What waits for this reader's answer, and what they approved that is not applied yet.

        ``render`` makes the answer of it while the decisions that it names are locked.
        """
        own = self._own(people)
        waiting, groups = self._waiting(own), self._previews(own)

        def make() -> list[dict]:
            return [
                self._report(run_id, owner, rows, access)
                for (run_id, owner), rows in groups.items()
            ]

        rows = [row for group in groups.values() for row in group]
        with reading(self.registry, rows, make, partial(_access.visible, ctx=access)) as reports:
            return render([*reports, *waiting])

    def _waiting(self, own: list[dict]) -> list[dict]:
        """What each approval still waits for: an apply can have stopped halfway."""
        groups: dict[tuple[str, str], list[dict]] = {}
        for row in own:
            if row["kind"] == PENDING:
                groups.setdefault((row["run_id"], row["approval"]), []).append(row)
        out = []
        for (run_id, approval), rows in groups.items():
            done = {e["object_id"] for e in self.registry.scope_backfill_events(digest(rows))}
            left = sum(row["decision_id"] not in done for row in rows)
            if left:
                out.append({"run": run_id, "approval": approval, "state": APPROVED, "count": left})
        return out

    def _report(self, run_id: str, owner: str, rows: list[dict], access: AccessContext) -> dict:
        report = build(
            self.registry,
            rows,
            owner,
            every=True,
            readable=partial(_access.visible, ctx=access),
        )
        bound = _candidates(rows)
        state = "nothing" if not bound else WAITING if report["approve_with"] else "out_of_date"
        return {"run": run_id, "digest": _answer_id(owner, rows), "state": state, **report}

    def _answerable(self, people: Iterable[str], run_id: str, wanted: str) -> tuple[str, list]:
        """``(owner, rows)`` of the reader's own preview that the page showed."""
        own = self._own(people, "run_id = ? AND kind = ? AND state = ?", (run_id, PREVIEW, WAITING))
        for (_, owner), rows in self._previews(own).items():
            if _answer_id(owner, rows) == wanted:
                return owner, rows
        raise OutOfDate()

    @retried()
    def decline(self, people: Iterable[str], run_id: str, wanted: str) -> None:
        """The owner keeps everything as it is."""
        with self.registry._object_lock(_LOCK):
            owner, _ = self._answerable(people, run_id, wanted)
            self._answer(run_id, owner, DECLINED)

    @retried()
    def _to_approve(
        self, people: Iterable[str], run_id: str, wanted: str, typed: str, access: AccessContext
    ) -> tuple[str, str, str]:
        """The owner, the digest of the changes, and a repository of them.

        A saved decision has to name one.
        """
        owner, rows = self._answerable(people, run_id, wanted)
        text = self._report(run_id, owner, rows, access)["approve_with"]
        if not text:
            raise OutOfDate()
        if " ".join(typed.split()).rstrip(".").casefold() != text.casefold():
            raise RegistryError(f"To approve, type exactly: {text}")
        changed = self.registry._get_many(row["decision_id"] for row in _candidates(rows))
        repo = next((obj["repo"] for _, obj in sorted(changed.items()) if obj["repo"]), "")
        if not repo:
            raise RegistryError("none of these decisions names a repository, so ask an admin")
        return owner, digest(_candidates(rows)), repo

    def _unchanged(self, rows: list[dict], access: AccessContext) -> bool:
        """Whether each may still change as its owner saw it. The caller holds their locks."""
        found = still_shared(self.registry, rows, partial(_access.visible, ctx=access))
        return len([1 for _, text in found if text]) == len(rows)

    async def approve(
        self,
        username: str,
        people: Iterable[str],
        run_id: str,
        wanted: str,
        typed: str,
        access: AccessContext,
    ) -> str:
        """Record the approval that the owner typed, with the changes it lets a job make.

        Both are saved together or neither is. Returns the id of the approval.
        """
        people = frozenset(people)
        owner, bound, repo = await asyncio.to_thread(
            self._to_approve, people, run_id, wanted, typed, access
        )

        def finish(new: dict) -> dict:
            changes = _candidates(self._answerable(people, run_id, wanted)[1])
            # Theirs first, like everybody who changes a decision.
            with (
                self.registry._object_locks(row["decision_id"] for row in changes),
                self.registry._object_lock(_LOCK),
            ):
                self._answerable(people, run_id, wanted)  # Still not answered or replaced.
                if not self._unchanged(changes, access):
                    raise OutOfDate()
                if not self.registry.approves(new["id"], apply_text(bound), owner):
                    raise Forbidden("this account cannot approve these changes")
                for row in changes:
                    self._insert(run_id, PENDING, row, APPROVED, new["id"])
                self._answer(run_id, owner, APPROVED)
            return self.registry.get(new["id"])

        saved = await self.registry.put_object(
            {
                "kind": "decision",
                "title": typed.strip(),
                "scope": _access.PERSONAL,
                "repo": repo,
                "session": "decisions-page",
                # No branch of the repository: a save has to name one.
                "branch": "decisions-page/scope-backfill",
            },
            Actor("human", username, owner=owner),
            access=access,
            confirmed=ConfirmedSave(_save_key(run_id, owner, bound), finish),
        )
        if saved.get("existing"):
            raise OutOfDate()
        return saved["object"]["id"]

    def _answer(self, run_id: str, owner: str, state: str) -> None:
        """Note one owner's answer. The last owner with candidates ends the whole preview."""
        self.db.execute(
            "UPDATE registry_scope_backfill SET state = ? "
            "WHERE run_id = ? AND kind = ? AND owner = ?",
            (state, run_id, PREVIEW, owner),
        )
        if not self.db.execute(
            "SELECT 1 FROM registry_scope_backfill "
            "WHERE run_id = ? AND kind = ? AND outcome = ? AND state = ? LIMIT 1",
            (run_id, PREVIEW, CANDIDATE, WAITING),
        ):
            self.db.execute(
                "DELETE FROM registry_scope_backfill WHERE run_id = ? AND kind = ?",
                (run_id, PREVIEW),
            )


def _save_key(run_id: str, owner: str, bound: str) -> str:
    """Names the one approval that ``owner`` can give in a run."""
    return sha(["scope_review", run_id, owner, bound])


def _answer_id(owner: str, rows: list[dict]) -> str:
    """Names one owner's part of a preview, also when nothing in it would change."""
    return sha([owner, digest(_candidates(rows))])


def _candidates(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["outcome"] == CANDIDATE]
