"""Load review prompt context off the request loop."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from typing import TYPE_CHECKING

from mira.index.context import ProviderSourceFetcher, load_code_context, render_code_context
from mira.index.store import IndexStore
from mira.tracing.datadog import span

if TYPE_CHECKING:
    from mira.core.engine import ReviewEngine
    from mira.index.context import CodeContextInputs
    from mira.models import FileDiff, PRInfo

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="review-context")


async def build_review_context(
    engine: ReviewEngine, files: list[FileDiff]
) -> tuple[str, list[str], list[dict[str, str]]]:
    pr_info = getattr(engine, "_pr_info", None)
    if pr_info is None:
        return "", [], []

    config = engine.config.review
    token_budget = config.context_token_budget
    changed_paths = [file.path for file in files]

    def load_inputs() -> tuple[
        CodeContextInputs | None, str, str, bool, list[str], list[dict[str, str]]
    ]:
        inputs = None
        doc_context = cross_context = ""
        index_was_empty = False
        learned_rules: list[str] = []
        custom_rules: list[dict[str, str]] = []

        def open_store() -> IndexStore:
            return IndexStore.open(pr_info.owner, pr_info.repo, platform=pr_info.platform)

        with span("mira.review.context", resource="index"):
            if config.code_context:
                try:
                    with closing(open_store()) as store:
                        loaded = load_code_context(changed_paths, store)
                        doc_context = store.get_all_review_context_text()
                        index_was_empty = not bool(store.all_paths())
                    inputs = loaded
                    cross_context = _cross_repo_context(pr_info)
                except Exception as exc:
                    logger.warning(
                        "Code context lookup failed, continuing without: %s", type(exc).__name__
                    )

            try:
                with closing(open_store()) as store:
                    learned_rules = store.get_learned_rules_text()
                    for entry in store.list_review_context():
                        custom_rules.append({"title": entry.title, "content": entry.content})
            except Exception as exc:
                logger.warning(
                    "Repository rules lookup failed, continuing without: %s", type(exc).__name__
                )

            # Global rules live in the dashboard database, not the repository index.
            try:
                from mira.dashboard.api import _app_db

                if _app_db is not None:
                    for rule_text in _app_db.get_global_rules_text():
                        title, sep, content = rule_text.partition(": ")
                        custom_rules.insert(
                            0,
                            {
                                "title": title if sep else "Global Rule",
                                "content": content if sep else title,
                            },
                        )
            except Exception as exc:
                logger.warning(
                    "Global rules lookup failed, continuing without: %s", type(exc).__name__
                )
        return inputs, doc_context, cross_context, index_was_empty, learned_rules, custom_rules

    loop = asyncio.get_running_loop()
    inputs, docs, cross_repo, index_was_empty, learned, custom = await loop.run_in_executor(
        _executor, copy_context().run, load_inputs
    )
    if inputs is None:
        return "", learned, custom

    provider = engine.provider
    source_fetcher = (
        ProviderSourceFetcher(provider, pr_info, pr_info.head_branch) if provider else None
    )
    try:
        with span("mira.review.context", resource="source"):
            ctx = await render_code_context(inputs, token_budget, source_fetcher)
    except Exception as exc:
        logger.warning("Code context lookup failed, continuing without: %s", type(exc).__name__)
        return "", learned, custom
    if docs:
        ctx += "\n\n" + docs

    # These are distinct signals. See the field comments in __init__.
    index_has_data_for_changed = bool(inputs.summaries)
    engine._jit_needed = not index_has_data_for_changed
    engine._index_was_empty = index_was_empty

    # The reviewer tools need the source fetcher and tree even on indexed repos.
    tree_paths: set[str] | None = None
    if source_fetcher is not None and (config.agentic_tools or not index_has_data_for_changed):
        engine._agentic_source_fetcher = source_fetcher
        if provider is not None and hasattr(provider, "get_repo_tree"):
            try:
                tree_paths = set(await provider.get_repo_tree(pr_info, pr_info.head_branch))
            except Exception as exc:
                logger.debug("Repo tree fetch failed: %s", exc)
        engine._agentic_repo_tree = sorted(tree_paths) if tree_paths else []

    if not index_has_data_for_changed and source_fetcher is not None:
        try:
            from mira.index.jit_context import (
                build_jit_cross_file_context,
            )

            jit = await build_jit_cross_file_context(
                changed_files=files,
                source_fetcher=source_fetcher,
                repo_tree=tree_paths,
                char_budget=token_budget * 4,
                enable_java_go=config.jit_java_go,
            )
            if jit:
                ctx = ctx + "\n\n" + jit
        except Exception as exc:
            logger.debug("JIT context build failed: %s", exc)

    return ctx + cross_repo, learned, custom


def _cross_repo_context(info: PRInfo) -> str:
    try:
        from mira.dashboard.api import _app_db
        from mira.index.relationships import RelationshipStore

        with closing(RelationshipStore(app_db=_app_db)) as store:
            target = store.repo_label(info.owner, info.repo, info.platform)
            edges = store.resolve_edges(target_repo=target)
        parts = []
        for edge in edges:
            if edge.refs:
                samples = ", ".join(f"`{ref.file_path}` ({ref.kind})" for ref in edge.refs[:5])
                parts.append(f"- **{edge.source_repo}** — {len(edge.refs)} reference(s): {samples}")
        if parts:
            return (
                "\n\n### Cross-Repo Impact\n"
                "Other repositories depend on code in this repo. "
                "Breaking changes here may affect:\n" + "\n".join(parts) + "\n"
            )
    except Exception as exc:
        logger.debug("Cross-repo context lookup failed: %s", exc)
    return ""
