"""GitHub discovery and durable file-count work, independent of dashboard visits."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from mira.config import load_config
from mira.core.file_types import (
    _FILENAME_PREFIX_LANGUAGES,
    EXTENSION_LANGUAGES,
    FILENAME_LANGUAGES,
    INDEXABLE_LANGUAGES,
)
from mira.index.indexer import _SKIP_PATTERNS
from mira.platforms.index_handlers import _get_app_db

logger = logging.getLogger(__name__)
_inventory = ThreadPoolExecutor(1, thread_name_prefix="github-inventory")
_counts = ThreadPoolExecutor(1, thread_name_prefix="github-count")
index_worker = ThreadPoolExecutor(1, thread_name_prefix="repository-index")
_LEASE = "github_inventory_lease"
_GENERATION = "github_inventory_generation"


async def run_worker(fn, *args, pool=_inventory):
    """Construct the coroutine and its clients on the worker's own loop."""

    def run():
        return asyncio.run(fn(*args))

    return await asyncio.get_running_loop().run_in_executor(pool, copy_context().run, run)


async def sync_installations(auth, backfill):
    """Run recovery even when no dashboard session exists."""
    startup = True
    while True:
        try:
            if startup:
                await backfill(auth)
                startup = False
            else:
                await backfill(auth, startup=False)
        except Exception:
            logger.exception("GitHub installation recovery failed")
        await asyncio.sleep(interval())


def interval() -> int:
    try:
        return max(60, int(os.getenv("MIRA_GITHUB_SYNC_SECONDS", "900")))
    except ValueError:
        logger.warning("Invalid MIRA_GITHUB_SYNC_SECONDS, using 900")
        return 900


def _read(execute, key):
    row = execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else "0"


def _write(execute, key, value):
    execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def _rules():
    raw = json.dumps(
        [
            _SKIP_PATTERNS,
            load_config().filter.exclude_patterns,
            sorted(INDEXABLE_LANGUAGES),
            EXTENSION_LANGUAGES,
            FILENAME_LANGUAGES,
            _FILENAME_PREFIX_LANGUAGES,
        ],
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _register(execute, db, batches, rules):
    """Commit metadata and pending work together. Zero is a valid completed count."""
    existing = {
        (r[0], r[1]): r[2:]
        for r in execute(
            "SELECT owner, repo, installation_id, private FROM repos WHERE platform='github'"
        ).fetchall()
    }
    requests = {
        (r[0], r[1]): r[2]
        for r in execute("SELECT owner, repo, wanted FROM github_file_counts").fetchall()
    }
    actual = set()
    now = time.time()
    for inst, repos in batches.items():
        for info in repos:
            owner, repo = info["full_name"].split("/")
            key = (owner, repo)
            if not owner or not repo or key in actual:
                raise ValueError("Invalid or duplicate GitHub repository")
            actual.add(key)
            private = info.get("private") is not False
            if existing.get(key) != (inst, private):
                stamp = "?, ?" if db._backend == "sqlite" else "NOW(), NOW()"
                times = (now, now) if db._backend == "sqlite" else ()
                execute(
                    "INSERT INTO repos (platform, owner, repo, installation_id, private, "
                    f"created_at, updated_at) VALUES ('github', ?, ?, ?, ?, {stamp}) "
                    "ON CONFLICT(platform, owner, repo) DO UPDATE SET "
                    "installation_id=excluded.installation_id, private=excluded.private, "
                    "updated_at=excluded.updated_at",
                    (*key, inst, private, *times),
                )
            branch = info.get("default_branch") or ""
            wanted = hashlib.sha256(
                json.dumps([inst, branch, info.get("pushed_at"), rules]).encode()
            ).hexdigest()
            if requests.get(key) != wanted:
                execute(
                    "INSERT INTO github_file_counts (owner, repo, wanted, branch) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(owner, repo) DO UPDATE SET wanted=excluded.wanted, branch=excluded.branch",
                    (*key, wanted, branch),
                )
    return actual, existing


async def register_event(inst, repos):
    db = _get_app_db()
    rules = _rules()
    with db.repository_transaction() as execute:
        _write(execute, _GENERATION, int(_read(execute, _GENERATION)) + 1)
        actual, _ = _register(execute, db, {inst: repos}, rules)
        known = set(json.loads(_read(execute, "github_known_installations")) or [])
        _write(execute, "github_known_installations", json.dumps(sorted(known | {inst})))
    return {("github", *key) for key in actual}


async def discover(auth, scheduled):
    """Fence stale inventories. Never hold a transaction across GitHub I/O."""
    db = _get_app_db()
    now = time.time()
    with db.repository_transaction() as execute:
        if scheduled and float(_read(execute, _LEASE)) > now:
            return None
        lease = now + interval()
        _write(execute, _LEASE, lease)
        generation = _read(execute, _GENERATION)
    batches = {}
    for installation in await auth.list_installations():
        inst = int(installation["id"])
        if inst <= 0 or inst in batches:
            raise ValueError("Invalid GitHub installation inventory")
        batches[inst] = await auth.list_installation_repos(inst)
    rules = _rules()
    removed = 0
    with db.repository_transaction() as execute:
        if _read(execute, _LEASE) != str(lease) or _read(execute, _GENERATION) != generation:
            raise RuntimeError("Installation changed during discovery, retry sync")
        actual, existing = _register(execute, db, batches, rules)
        pending = {
            row[0] for row in execute("SELECT installation_id FROM pending_uninstalls").fetchall()
        }
        previous = set(json.loads(_read(execute, "github_known_installations")) or [])
        for inst in previous - batches.keys():
            account = next((key[0] for key, values in existing.items() if values[0] == inst), None)
            if account:
                _pending_uninstall(db, execute, inst, account)
        _write(execute, "github_known_installations", json.dumps(sorted(batches)))
        for owner, repo in existing.keys() - actual:
            inst = existing[owner, repo][0]
            # An absent installation may be awaiting a user's keep/delete decision.
            # A verified empty page is positive confirmation for this installation.
            if inst in batches and inst not in pending:
                removed += db._remove_repos(
                    execute, "platform='github' AND owner=? AND repo=?", (owner, repo)
                )
            elif inst:
                execute("DELETE FROM github_file_counts WHERE owner=? AND repo=?", (owner, repo))
                execute(
                    "UPDATE repos SET private=? WHERE platform='github' AND owner=? AND repo=?",
                    (True, owner, repo),
                )
    return {"synced": len(actual), "removed": removed, "installations_reachable": True}


async def explicit_sync(app_id, private_key):
    from mira.platforms.github.auth import GitHubAppAuth

    auth = GitHubAppAuth(app_id=app_id, private_key=private_key)
    return auth, await discover(auth, False)


async def drain(auth):
    from mira.platforms.github.webhook import _count_files_for_repos

    db = _get_app_db()
    while True:
        now = time.time()
        with db.repository_transaction() as execute:
            row = execute(
                "SELECT q.owner, q.repo, q.wanted, q.branch, r.installation_id "
                "FROM github_file_counts q JOIN repos r ON r.platform='github' "
                "AND r.owner=q.owner AND r.repo=q.repo "
                "LEFT JOIN repository_controls c ON c.platform=r.platform AND c.owner=r.owner AND c.repo=r.repo "
                "WHERE q.wanted<>q.completed AND q.lease_until<=? AND COALESCE(c.enabled,1)=1 "
                "ORDER BY q.lease_until, q.owner, q.repo LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return
            owner, repo, wanted, branch, inst = row
            lease = now + 300
            execute(
                "UPDATE github_file_counts SET lease_until=? WHERE owner=? AND repo=?",
                (lease, owner, repo),
            )
        await _count_files_for_repos(
            auth,
            inst,
            [{"full_name": f"{owner}/{repo}", "default_branch": branch, "_claim": (wanted, lease)}],
        )


def finish_count(db, owner, repo, count, claim):
    wanted, lease = claim
    with db.repository_transaction() as execute:
        row = execute(
            "SELECT wanted, lease_until FROM github_file_counts WHERE owner=? AND repo=?",
            (owner, repo),
        ).fetchone()
        if not row or row[1] != lease:
            return
        execute(
            "UPDATE github_file_counts SET lease_until=0 WHERE owner=? AND repo=?", (owner, repo)
        )
        if row[0] == wanted:
            execute(
                "UPDATE repos SET file_count_estimate=? WHERE platform='github' AND owner=? AND repo=?",
                (count, owner, repo),
            )
            execute(
                "UPDATE github_file_counts SET completed=? WHERE owner=? AND repo=?",
                (wanted, owner, repo),
            )


_tasks: set[asyncio.Task] = set()


def wake_counts(auth):
    # A wake arriving during a drain must get another pass after the last SELECT.
    if len(_tasks) >= 2:
        return

    async def run():
        try:
            await run_worker(drain, auth, pool=_counts)
        except Exception:
            logger.exception("File count worker stopped. Pending work will retry on discovery.")

    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def remove_event(inst, account, repos):
    db = _get_app_db()
    with db.repository_transaction() as execute:
        _write(execute, _GENERATION, int(_read(execute, _GENERATION)) + 1)
        if account is not None:
            _pending_uninstall(db, execute, inst, account)
            execute(
                "DELETE FROM github_file_counts WHERE (owner,repo) IN "
                "(SELECT owner,repo FROM repos WHERE platform='github' AND installation_id=?)",
                (inst,),
            )
            known = set(json.loads(_read(execute, "github_known_installations")) or [])
            _write(execute, "github_known_installations", json.dumps(sorted(known - {inst})))
            execute(
                "UPDATE repos SET private=? WHERE platform='github' AND installation_id=?",
                (True, inst),
            )
        else:
            for info in repos:
                owner, repo = info["full_name"].split("/")
                db._remove_repos(
                    execute,
                    "platform='github' AND owner=? AND repo=? AND installation_id=?",
                    (owner, repo, inst),
                )


def _pending_uninstall(db, execute, inst, account):
    timestamp = "?" if db._backend == "sqlite" else "NOW()"
    params = (inst, account, time.time()) if db._backend == "sqlite" else (inst, account)
    execute(
        "INSERT INTO pending_uninstalls (installation_id, owner, created_at) "
        f"VALUES (?, ?, {timestamp}) ON CONFLICT(installation_id) DO NOTHING",
        params,
    )
