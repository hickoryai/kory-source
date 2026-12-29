"""Kory Source work and decision registry.

Fork-owned package (see ``FORK.md``). Upstream Mira touches it only through
``core/engine.py`` (prompt block and ``search_decisions``) and
``platforms/server.py`` (routes, PR events, and the expiry job).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from typing import Any

from mira.db import naming
from mira.registry import busy
from mira.registry.db import RegistryDB, default_location
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.realization import observe_github
from mira.registry.service import Registry
from mira.tracing import datadog

logger = logging.getLogger(__name__)

__all__ = [
    "Actor",
    "Forbidden",
    "NotFound",
    "Registry",
    "RegistryError",
    "get_registry",
    "install",
    "observe_github",
    "run_jobs",
    "set_registry",
]

_registry: Registry | None = None
_lock = threading.Lock()
# True in a server process: its callers share one connection, so none may hold
# it while it waits for a lock (``mira.registry.busy``).
_serving = False


class IndexAnchorLookup:
    """Resolve symbol anchor ids to today's path through Mira's index.

    Loads each repo's anchors once a minute instead of opening the index per anchor.
    """

    def __init__(self, ttl: float = 60.0) -> None:
        self._ttl = ttl
        self._cache: dict[tuple[str, str], tuple[float, dict[str, dict]]] = {}

    def __call__(self, repo: str, anchor_id: str) -> dict | None:
        return self.with_platform(repo, anchor_id, "")

    def with_platform(self, repo: str, anchor_id: str, platform: str) -> dict | None:
        from mira.registry.repository_scope import bind_endpoint, record_visible

        platform = bind_endpoint(repo, platform) or "github"
        if not record_visible({"repo": repo, "repo_platform": platform}):
            return None
        key = (platform, repo.lower())
        hit = self._cache.get(key)
        if hit is None or time.time() - hit[0] > self._ttl:
            hit = (time.time(), self._load(repo, platform))
            self._cache[key] = hit
        return hit[1].get(anchor_id)

    @staticmethod
    def _load(repo: str, platform: str) -> dict[str, dict]:
        from mira.index.store import IndexStore

        owner, _, name = repo.rpartition("/")
        try:
            from mira.dashboard.api import _app_db

            if _app_db is not None and not _app_db.get_repo(owner, name, platform=platform):
                return {}
        except Exception:
            pass
        store = IndexStore.open(owner, name, platform=platform)
        try:
            return {
                a.id: {
                    "path": a.path,
                    "qualified_name": a.qualified_name,
                    "symbol_kind": a.symbol_kind,
                    "resolution_status": a.resolution_status,
                }
                for a in store.list_anchors()
            }
        finally:
            store.close()


def get_registry(*, create: bool = True) -> Registry | None:
    """The process-wide registry.

    With ``create=False`` a SQLite deployment that has never written to the
    registry returns None instead of creating ``registry.db`` (review hot path).
    """
    global _registry
    if _registry is not None:
        return _registry
    with _lock:
        if _registry is not None:
            return _registry
        url, path = default_location()
        if url is None and not create and not os.path.exists(path):
            return None
        from mira.registry.conflicts import default_judge

        _registry = Registry(
            RegistryDB(url=url, path=path),
            judge=default_judge(),
            anchor_lookup=IndexAnchorLookup(),
        )
        if _serving:
            _registry.db.limit_lock_waits(busy.LOCK_WAIT_SECONDS)
        return _registry


def set_registry(registry: Registry | None) -> None:
    """Swap the process-wide registry (tests, or a custom judge)."""
    global _registry
    _registry = registry


def _recover_expired(registry: Any) -> int:
    """Recover what the former expiry rejected, logging counts by source before and after."""
    before = registry.expiry_recovery_counts()
    if not before["still_expired"]:
        return 0
    logger.info("Expiry recovery: before %s", before)
    done = registry.recover_expired()
    logger.info("Expiry recovery: recovered %s; after %s", done, registry.expiry_recovery_counts())
    return done["recorded"] + done["superseded"]


def _settle_approved_tiers(registry: Any) -> None:
    """Give explicit_human only to rows a person approved before records; log the counts."""
    if registry is None:
        return
    done = registry.settle_approved_tiers()
    if any(done.values()):
        logger.info("Approved-row tiers settled: %s", done)


def _split_catch_up(registry: Any) -> None:
    """Copy ``registry_objects`` into the per-kind tables, in short committed batches.

    Runs after startup and hourly, never under the startup lock, so instances
    start and serve while it copies. It logs what each pass moved, and, when the
    first complete pass commits, the work items left behind with no ticket.
    """
    if registry is None:
        return
    from mira.registry import split

    db = registry.db
    first = not split.split_started(db)
    started = time.monotonic()
    counts = split.run_locked(db, now=time.time())
    if counts:
        logger.info(
            "Registry split pass in %.1fs: %s", time.monotonic() - started, split.summary(counts)
        )
    if first and split.split_started(db):
        left = split.unmoved(db)
        logger.warning(
            "Registry split complete. %d work items with no ticket stay in registry_objects "
            "for a person to decide on: %s",
            len(left),
            split.summary(left),
        )


def _classify_wording(registry: Any) -> None:
    """Say whose words each unclassified decision is (``wording``), in short batches.

    Until a row is classified it reads as a person's words that nobody may read.
    """
    if registry is None or not registry.db.can_write:
        return
    from mira.registry.wording import classify_pending

    counts = classify_pending(registry.db)
    if any(counts.values()):
        logger.info("Decision wording classified: %s", counts)


SEARCH_WORDS_INTERVAL_SECONDS = 60.0


def _index_search_words(registry: Any) -> dict | None:
    """Index decisions whose word-index rows are missing or stale (``search_words``)."""
    if registry is None or not registry.db.can_write:
        return None
    from mira.registry import search_words

    started = time.monotonic()
    was_ready = search_words.ready(registry.db)
    done = search_words.catch_up(registry.db)
    if done.get("indexed") or not was_ready:
        logger.info(
            "Decision word index: %d indexed in %.1fs, %d decisions, %s",
            done.get("indexed", 0),
            time.monotonic() - started,
            done.get("total", 0),
            "more pending" if done.get("pending") else "complete",
        )
    if done.get("filled"):
        logger.info(
            "Decision index times: %d filled in %.1fs, %s",
            done["filled"],
            time.monotonic() - started,
            "more pending" if done.get("pending") else "complete",
        )
    return done


def _warm_after_fill(registry: Any) -> bool:
    """Check decisions for hidden words again once the index times are filled.

    The fill writes every decision's row, which discards the answers kept about it
    (``readable_words``). Any server may have run it. Returns whether that is done.
    """
    from mira.registry import readable_words, search_words

    if registry is None or not search_words.filled(registry.db):
        return False
    readable_words.warm_in_background(registry.db)
    return True


async def _stage(name: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run one blocking job stage in a worker thread, as one traced stage."""
    with datadog.span("mira.registry.job_stage", tags={"mira.stage": name}):
        return await asyncio.to_thread(_until_done, fn, *args, **kwargs)


def _until_done(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a stage again while a lock it needs is held. Each resumes where it was."""
    if _registry is None:
        return fn(*args, **kwargs)
    return busy.call(_registry.db, fn, *args, **kwargs)


def _job(name: str) -> Any:
    """One pass of a background registry job, as its own trace."""
    return datadog.span("mira.registry.jobs", resource=name, detached=True)


@naming.as_job("search-words")
async def _search_words_loop(
    interval: float = SEARCH_WORDS_INTERVAL_SECONDS, *, warm_again: bool = False
) -> None:
    """Keep the word index complete: rows copied or written by an older release.

    ``warm_again``: this server's first check for hidden words began before the
    index times were filled (``_warm_after_fill``).
    """
    while True:
        try:
            registry = get_registry(create=False)
            with _job("search_words"):
                done = await asyncio.to_thread(_index_search_words, registry)
            if warm_again:
                warm_again = not await asyncio.to_thread(_warm_after_fill, registry)
            # A long backfill continues at once; a complete index waits.
            if done and done.get("pending") and not done.get("locked"):
                await asyncio.sleep(1.0)
                continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Decision word index pass failed: %s", exc)
        await asyncio.sleep(interval)


def _clean_up_agents() -> Any:
    """End expired sessions and messages; returns the network cleaned, if there is one."""
    from mira.registry.agent_network import RENEWALS_IDLE_SECONDS, get_network

    registry = get_registry(create=False)
    if registry is None or not registry.db.can_write:
        return None
    net = get_network()
    net.close_renewals(idle_for=RENEWALS_IDLE_SECONDS)
    net.expire_stale()
    return net


def _delete_expired_challenges() -> None:
    """Delete the text of saves that nobody confirmed in time (``challenges``)."""
    registry = get_registry(create=False)
    if registry is not None and registry.db.can_write:
        from mira.registry import challenges

        challenges.delete_expired(registry)


@naming.as_job("agent-cleanup")
async def _agent_cleanup_loop(interval: float | None = None) -> None:
    """Clean up the agent network, and saves nobody confirmed, even when nobody calls.

    Renewals stop cleaning up themselves once a pass has succeeded, and start
    again when this loop ends. A failed pass is logged and the next one runs.
    """
    from mira.registry.agent_network import CLEANUP_INTERVAL_SECONDS

    net = None
    try:
        while True:
            try:
                with _job("agent_cleanup"):
                    cleaned = await asyncio.to_thread(_clean_up_agents)
                if cleaned is not None:
                    net = cleaned
                    net.cleanup_job_running = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Agent session clean-up failed: %s", exc)
            try:
                await asyncio.to_thread(_delete_expired_challenges)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The type only: a database error can quote the held text.
                logger.warning("Expired challenge clean-up failed: %s", type(exc).__name__)
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS if interval is None else interval)
    finally:
        if net is not None:
            net.cleanup_job_running = False


@naming.as_job("registry-split")
async def _split_after_startup(registry: Any) -> None:
    """The split's first pass, then the startup jobs again over the rows it copied."""
    if registry is None:
        return
    with _job("startup_split"):
        await _stage("split_catch_up", _split_catch_up, registry)
        await _stage("settle_approved_tiers", _settle_approved_tiers, registry)
        await _stage("classify_wording", _classify_wording, registry)
        fixed = await _stage("refresh_confidence", registry.refresh_confidence)
    if fixed:
        logger.info("Registry confidence refreshed on %d copied rows", fixed)


RECHECK_INTERVAL_SECONDS = 300.0


async def _recheck_conflicts_once() -> dict | None:
    """One background pass over unfinished conflict checks, when judging is on."""
    from mira.registry.conflicts import background_judging_enabled

    registry = get_registry(create=False)
    if registry is None or not registry.db.can_write:
        return None
    if not background_judging_enabled(registry.judge):
        return None
    return await registry.recheck_conflicts()


# A pass that yielded to a write or search tries again this soon.
RECHECK_YIELD_RETRY_SECONDS = 5.0
# One that stopped because the seat did not answer goes on, with other records,
# after this.
RECHECK_UNANSWERED_RETRY_SECONDS = 60.0
# The running loop's wake-up, set by a decision write that queued its check.
_recheck_wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def wake_recheck() -> None:
    """Run the conflict recheck now. Safe from any thread; a no-op without a loop."""
    state = _recheck_wake
    if state is None:
        return
    loop, event = state
    with contextlib.suppress(RuntimeError):  # the loop already closed
        loop.call_soon_threadsafe(event.set)


@naming.as_job("conflict-recheck")
async def _recheck_conflicts_loop(interval: float = RECHECK_INTERVAL_SECONDS) -> None:
    """Re-judge queued, skipped or cut-short decision conflict checks.

    A pass runs every ``interval``, as soon as a write queues its check, and
    again shortly after a pass that yielded or got no answers.
    """
    global _recheck_wake
    event = asyncio.Event()
    _recheck_wake = (asyncio.get_running_loop(), event)
    try:
        while True:
            event.clear()
            wait = interval
            try:
                with _job("conflict_recheck"):
                    counts = await _recheck_conflicts_once()
                stopped = counts["stopped"] if counts else ""
                if stopped == "foreground":
                    wait = min(interval, RECHECK_YIELD_RETRY_SECONDS)
                elif stopped.startswith("repeated_"):
                    wait = min(interval, RECHECK_UNANSWERED_RETRY_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Registry conflict recheck failed: %s", exc)
            try:
                async with asyncio.timeout(wait):
                    await event.wait()
            except TimeoutError:
                pass
    finally:
        if _recheck_wake is not None and _recheck_wake[1] is event:
            _recheck_wake = None


@naming.as_job("registry-jobs")
async def run_jobs(interval: float = 3600.0, initial_delay: float = 60.0) -> None:
    """Create the registry at startup; then hourly: recover records the former
    expiry rejected, mirror learned rules and AGENTS.md rules.

    The event-loop stall probe (``mira.loop_lag``) runs for as long as the jobs do.
    """
    from mira import loop_lag
    from mira.registry.ticket_api import run_ticket_reconciliation

    lag_task = asyncio.create_task(loop_lag.watch())
    ticket_task = asyncio.create_task(run_ticket_reconciliation())
    try:
        await _run_jobs(interval, initial_delay)
    finally:
        lag_task.cancel()
        ticket_task.cancel()
        await asyncio.gather(lag_task, ticket_task, return_exceptions=True)


async def _run_jobs(interval: float, initial_delay: float) -> None:
    global _serving
    _serving = True
    try:
        await _run_server_jobs(interval, initial_delay)
    finally:
        _serving = False


async def _run_server_jobs(interval: float, initial_delay: float) -> None:
    # Nobody repeats a background job's write, so it waits for its turn.
    busy.wait_forever()
    if _registry is not None:
        await asyncio.to_thread(_registry.db.limit_lock_waits, busy.LOCK_WAIT_SECONDS)
    # Create the registry schema at startup, not on first use, so a deploy's
    # post-service read-only probe finds real registry tables.
    registry = None
    try:
        registry = await asyncio.to_thread(get_registry)
    except Exception as exc:
        logger.warning("Registry schema creation at startup failed: %s", exc)
    # Before the first hourly delay: renewals clean up themselves until it has run.
    cleanup_task = asyncio.create_task(_agent_cleanup_loop())
    cleanup_task.add_done_callback(
        lambda t: (
            logger.error("Agent session clean-up stopped: %s", t.exception())
            if not t.cancelled() and t.exception()
            else None
        )
    )
    # Wide decision searches match words in this server's memory once a copy is built.
    from mira.registry import search_postings

    stop_copy = search_postings.start(registry.db) if registry is not None else None
    try:
        await _run_registry_jobs(registry, interval, initial_delay)
    finally:
        if stop_copy is not None:
            await asyncio.to_thread(stop_copy)
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)


async def _run_registry_jobs(registry: Any, interval: float, initial_delay: float) -> None:
    from mira.registry.agent_rules import sync_configured
    from mira.registry.learned import import_learned_rules

    # The table split copies in the background; nothing here waits on it.
    split_task = asyncio.create_task(_split_after_startup(registry))
    split_task.add_done_callback(
        lambda t: (
            logger.warning("Registry split at startup failed: %s", t.exception())
            if not t.cancelled() and t.exception()
            else None
        )
    )
    warm_again = False
    if registry is not None:
        # Only PostgreSQL keeps answers by row version, which the fill changes.
        from mira.registry.search_words import filled

        warm_again = registry.db.postgres and not await asyncio.to_thread(filled, registry.db)
        # The wording index every decision read scrubs against; built once now
        # so the first person to open a decision does not wait for it.
        # Then which decisions hide nothing, on a thread of its own.
        from mira.registry.live_indexes import build_in_background
        from mira.registry.readable_words import warm_in_background
        from mira.registry.wording import warm_index

        build_in_background(registry.db)

        def warm() -> None:
            warm_index(registry.db)
            warm_in_background(registry.db)

        warm_task = asyncio.create_task(asyncio.to_thread(warm))
        warm_task.add_done_callback(
            lambda t: (
                logger.warning("Building the wording index at startup failed: %s", t.exception())
                if not t.cancelled() and t.exception()
                else None
            )
        )
    try:
        # Right after migration 015, before its marks are read anywhere.
        await asyncio.to_thread(_settle_approved_tiers, registry)
    except Exception as exc:
        logger.warning("Settling approved tiers at startup failed: %s", exc)
    try:
        # Rows written under an earlier confidence formula; writes keep it current after.
        if registry is not None:
            fixed = await asyncio.to_thread(registry.refresh_confidence)
            if fixed:
                logger.info("Registry confidence refreshed on %d rows", fixed)
    except Exception as exc:
        logger.warning("Refreshing registry confidence at startup failed: %s", exc)
    await asyncio.sleep(initial_delay)
    search_words_task = asyncio.create_task(_search_words_loop(warm_again=warm_again))
    search_words_task.add_done_callback(
        lambda t: (
            logger.warning("Decision word index stopped: %s", t.exception())
            if not t.cancelled() and t.exception()
            else None
        )
    )
    recheck_task = asyncio.create_task(_recheck_conflicts_loop())
    recheck_task.add_done_callback(
        lambda t: (
            logger.warning("Registry conflict recheck stopped: %s", t.exception())
            if not t.cancelled() and t.exception()
            else None
        )
    )
    try:
        while True:
            try:
                registry = get_registry()
                assert registry is not None
                with _job("hourly"):
                    await _stage("split_catch_up", _split_catch_up, registry)
                    await _stage("settle_approved_tiers", _settle_approved_tiers, registry)
                    await _stage("classify_wording", _classify_wording, registry)
                    revived = await _stage("recover_expired", _recover_expired, registry)
                    await _stage("settle_waiting_links", registry.settle_waiting_links)
                    repos = await _stage("known_repos", _known_repos)
                    totals = await _stage(
                        "import_learned_rules", import_learned_rules, registry, repos
                    )
                    if revived or totals.get("created") or totals.get("retired"):
                        logger.info("Registry jobs: revived %d, learned rules %s", revived, totals)
                    agent_rules = await _stage(
                        "sync_agent_rules", sync_configured, registry, trigger="hourly"
                    )
                    # Last, so that it can never stop another job.
                    await _stage("roadmap_snapshots", _roadmap_snapshots, registry)
                for run in agent_rules:
                    if run.get("status") not in ("unchanged", None):
                        logger.info("AGENTS.md rule sync: %s", run)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Registry jobs failed: %s", exc)
            await asyncio.sleep(interval)
    finally:
        recheck_task.cancel()
        search_words_task.cancel()


def _roadmap_snapshots(registry: Any) -> int:
    """Today's and this week's roadmap state, for "what changed since"."""
    from mira.registry.roadmap_read import write_snapshots
    from mira.registry.roadmap_signals import settle

    try:
        settle(registry.db, registry.clock())
    except Exception as exc:
        logger.warning("Roadmap shipped facts failed: %s", type(exc).__name__)
    try:
        return write_snapshots(registry.db, registry.clock())
    except Exception as exc:
        logger.warning("Roadmap snapshots failed: %s", type(exc).__name__)
        return 0


def _known_repos() -> list[tuple[str, str, str]]:
    from mira.dashboard.api import _app_db

    if _app_db is None:
        return []
    return [(r.platform, r.owner, r.repo) for r in _app_db.list_visible_repos()]


def install(app: Any) -> None:
    """Mount ``/api/registry`` (dashboard session), ``/mcp`` (registry JWT),
    ``POST /api/registry/token`` (agent API key, when a keys file is configured),
    ``POST /api/registry/observe-merge`` (repo-scoped registry JWT), and the
    agent receive stream at ``/mcp/agent-stream`` (registry JWT and lease), and the
    workstation stream at ``/mcp/workstation-stream`` (registry JWT and secret).
    Also makes browsers revalidate the dashboard's page shell (``shell_cache``)
    and answers 503 for a request that gave up on a held lock (``busy``)."""
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse

    from mira.registry import jev_settings
    from mira.registry.agent_stream import router as agent_stream_router
    from mira.registry.agents_api import router as agents_router
    from mira.registry.api import router
    from mira.registry.mcp import router as mcp_router
    from mira.registry.merge_api import router as merge_router
    from mira.registry.plan_api import router as plan_router
    from mira.registry.process_map_api import router as process_map_router
    from mira.registry.process_map_api import work_router as process_map_work_router
    from mira.registry.roadmap_api import router as roadmap_router
    from mira.registry.roadmap_feed import router as roadmap_feed_router
    from mira.registry.shell_cache import ShellRevalidationMiddleware
    from mira.registry.slack_events import router as slack_events_router
    from mira.registry.ticket_api import router as ticket_router
    from mira.registry.token_api import router as token_router
    from mira.registry.workstation_recovery import router as workstation_recovery_router
    from mira.registry.workstation_stream import router as workstation_stream_router

    @app.exception_handler(busy.RegistryBusy)
    async def answer_busy(request: Any, exc: busy.RegistryBusy) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "5"})

    app.include_router(APIRouter(lifespan=jev_settings.lifespan))
    app.include_router(token_router)
    app.include_router(merge_router)
    app.include_router(roadmap_feed_router)
    app.include_router(agents_router)
    app.include_router(ticket_router)
    app.include_router(router)
    app.include_router(process_map_router)
    app.include_router(process_map_work_router)
    app.include_router(roadmap_router)
    app.include_router(plan_router)
    app.include_router(mcp_router)
    app.include_router(agent_stream_router)
    app.include_router(workstation_stream_router)
    app.include_router(workstation_recovery_router)
    app.include_router(slack_events_router)
    app.add_middleware(ShellRevalidationMiddleware)
