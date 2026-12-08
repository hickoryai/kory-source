"""The review prompt block and the ``search_decisions`` agentic tool.

Every live record (approved, then proposed) reaches a review, with no count
limit. Each line says whether a person or an agent said it. Superseded, retired, and rejected rows stay out.

``REVIEW_ACCESS`` stays empty. An unscoped word search therefore does not
return an imported corpus row. A path, symbol, or concept can surface
an approved claim or a live claim with verified human attribution.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

logger = logging.getLogger(__name__)

BLOCK_TITLE = "Kory Source registry (decisions and rules)"
# No corpus membership, ever: see the module docstring.
REVIEW_ACCESS = None
_MAX_TOOL_HITS = 10

SEARCH_DECISIONS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_decisions",
        "description": (
            "Search the Kory Source registry for live decisions, rules, constraints, "
            "and requirements. Each result says whether a person or an agent said it. "
            "Filter by concept, file path, or symbol in this repository, or by words in "
            "the statement. If a finding rests on a result, cite it as `(registry: reg_…)`."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": ["string", "null"], "description": "Words in the statement."},
                "concept": {"type": ["string", "null"], "description": "Concept name."},
                "path": {"type": ["string", "null"], "description": "Repo-relative file path."},
                "symbol": {
                    "type": ["string", "null"],
                    "description": "Qualified symbol name, e.g. `AuthService.login`.",
                },
                "kind": {
                    "type": ["string", "null"],
                    "description": "decision, rule, constraint, or requirement.",
                },
            },
        },
    },
}


def _line(obj: dict) -> str:
    where = ", ".join(
        f"`{a['path']}`" + (f" `{a['qualified_name']}`" if a["qualified_name"] else "")
        for a in obj.get("anchors") or []
    )
    text = obj["summary"] or obj["body"]
    said = "a person" if obj.get("author_kind") == "human" else "an agent"
    head = (
        f"- (registry: {obj['id']}) [{obj['kind']}, said by {said}, "
        f"confidence {obj['confidence']:.2f}]"
    )
    out = f"{head} **{obj['title']}**"
    if text and text != obj["title"]:
        out += f" — {text.strip()[:400]}"
    if where:
        out += f" (on {where})"
    elif obj["scope"] == "org":
        out += " (org-wide)"
    return out


def render_block(objects: Iterable[dict]) -> dict[str, str] | None:
    rows = list(objects)
    live = [o for o in rows if o["status"] == "approved"]
    live += [o for o in rows if o["status"] == "proposed"]
    if not live:
        return None
    lines = [
        "Live records: approved first, then proposed, each ranked by confidence. Each says whether a person or an agent "
        "said it. Treat decision conflicts as information. A finding that cites an entry must "
        "quote its id as `(registry: reg_…)`.",
        "",
        *(_line(o) for o in live),
    ]
    return {"title": BLOCK_TITLE, "content": "\n".join(lines)}


def registry_rule(pr_info: Any, paths: Iterable[str]) -> dict[str, str] | None:
    """The ``custom_rules`` entry for one review, or None if no live record matches."""
    from mira.registry import get_registry

    registry = get_registry(create=False)
    if registry is None:
        return None
    repo = f"{pr_info.owner}/{pr_info.repo}"
    path_list = list(paths)
    title = str(getattr(pr_info, "title", "") or "")
    body = str(getattr(pr_info, "description", "") or getattr(pr_info, "body", "") or "")
    concepts = registry.concepts_touched(title=title, body=body, paths=path_list, repo=repo)
    return render_block(
        registry.context_for_paths(
            repo,
            path_list,
            concepts=concepts,
            include_proposals=True,
            access=REVIEW_ACCESS,
        )
    )


def search_approved(registry: Any, repo: str, args: dict) -> str:
    kind = args.get("kind") or None
    if kind not in (None, "decision", "rule", "constraint", "requirement"):
        return f"[error: unknown kind `{kind}`]"
    hits = registry.search(
        str(args.get("query") or ""),
        kind=kind,
        concept=args.get("concept") or None,
        repo=repo,
        path=args.get("path") or None,
        symbol=args.get("symbol") or None,
        statuses=("approved", "proposed"),
        limit=_MAX_TOOL_HITS,
        access=REVIEW_ACCESS,
    )
    hits = [h for h in hits if h["kind"] in ("decision", "rule", "constraint", "requirement")]
    if not hits:
        return "[no registry entries match]"
    for h in hits:
        h["anchors"] = registry.anchors(h["id"])
    return "\n".join(_line(h) for h in hits)


class RegistryToolExecutor:
    """Wraps an ``AgenticToolExecutor`` and answers ``search_decisions`` itself."""

    def __init__(self, inner: Any, repo: str) -> None:
        self._inner = inner
        self._repo = repo

    async def execute(self, name: str, args: dict) -> str:
        if name != SEARCH_DECISIONS_TOOL["function"]["name"]:
            return await self._inner.execute(name, args)
        self._inner.call_log.append({"tool": name, "arg": (args or {}).get("query") or ""})
        from mira.registry import get_registry

        registry = get_registry(create=False)
        if registry is None:
            return "[registry unavailable]"
        try:
            return search_approved(registry, self._repo, args or {})
        except Exception as exc:
            return f"[error executing `{name}`: {exc}]"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def with_registry_tool(executor: Any, pr_info: Any) -> Any:
    if pr_info is None:
        return executor
    return RegistryToolExecutor(executor, f"{pr_info.owner}/{pr_info.repo}")


async def apply_registry(
    engine: Any,
    pr_info: Any,
    files: list[Any],
    custom_rules: list[dict[str, str]],
    diff_text: str,
    pr_title: str,
    pr_body: str,
) -> None:
    """Engine hook: registry prompt block plus contradiction findings. No writes."""
    from mira.registry.review_gate import attach

    await attach(engine, pr_info, files, custom_rules, diff_text, pr_title, pr_body)


async def finish_registry(engine: Any, comments: list[Any]) -> list[Any]:
    """Engine hook after critique: blockers first, advisories posted. No registry writes."""
    from mira.registry.review_gate import finish

    return await finish(engine, comments)
