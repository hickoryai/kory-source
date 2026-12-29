"""The versioned guidance package, for the automatic reviewer and MCP clients.

``decision_review/<revision>/`` holds the text. ``approval.md`` says who can
approve a change; the reviewer's prompt and the MCP instructions both include
it, so the rule is written once. ``operations.json`` says when to use each MCP
tool: it opens that tool's description and fills the summary a
repository-scoped ``get_context`` answer carries.

The summary states only what this server can check for this caller. Anything
else is ``unknown``, worded the same whether the fact is missing or the caller
may not know it. It grants nothing: every operation makes its own access check.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from typing import Any

from mira import decision_checks
from mira.registry import screening
from mira.registry.access import AccessContext, CorpusPolicy, context_for_actor, current_policy
from mira.registry.agent_keys import repo_allowed
from mira.registry.model import Actor
from mira.registry.repository_scope import app_db, record_visible, repository_platforms

logger = logging.getLogger(__name__)

PACKAGE_REVISION = "v1"
UNKNOWN = "unknown"
_APPROVAL = "{{approval}}"
_SCREENING = "{{screening}}"
# What Kory Source does with an unapproved change: decision checks off, and on.
_EFFECTS = {
    "{{conflict_effect}}": (
        "Kory Source posts a Blocker only\n"
        "  when the steps say that the change breaks a protected rule or does what the\n"
        "  decision explicitly prohibits. Anything else is a note.",
        "Kory Source posts a\n  required-decision Blocker, unless the steps show that the conflict is small or about\n  something else.",
    ),
    "{{addition_effect}}": (
        "This is a note. It never blocks, and it tells the agent to go on.",
        "Kory Source posts a required-decision Blocker, unless `requested` is true.",
    ),
}
_REPO = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+")
# These answer only from the approved corpus, for a repository the policy lists.
_CORPUS_TOOLS = frozenset({"ask_source_question", "explain_pr_decisions"})


def _read(name: str) -> str:
    root = files("mira.registry").joinpath("decision_review", PACKAGE_REVISION)
    return root.joinpath(name).read_text(encoding="utf-8")


def _with_approval(name: str, indent: str = "") -> str:
    text, approval = _read(name), _read("approval.md").strip()
    if text.count(_APPROVAL) != 1 or not approval:
        raise ValueError(f"Incomplete guidance package: {name}")
    return text.replace(_APPROVAL, approval.replace("\n", "\n" + indent))


def review_instructions() -> str:
    """The automatic reviewer's prompt. The approval rule sits in a numbered list."""
    text = _with_approval("review.md", indent="   ")
    parts = {_SCREENING: screening.STEPS}
    parts |= {mark: texts[decision_checks.on()] for mark, texts in _EFFECTS.items()}
    for mark, part in parts.items():
        if text.count(mark) != 1:
            raise ValueError("Incomplete guidance package: review.md")
        text = text.replace(mark, part)
    return text


@cache
def mcp_instructions() -> str:
    """The ``instructions`` of an MCP ``initialize`` answer."""
    return _with_approval("mcp.md").strip()


@cache
def operations() -> Mapping[str, str]:
    """When to use each tool, by tool name."""
    return json.loads(_read("operations.json"))


def _scope(args: Mapping[str, Any], payload: Mapping[str, Any]) -> tuple[str, str]:
    """The repository this answer is about, and its platform when known."""
    if repo := str(args.get("repo") or "").strip():
        return repo, str(args.get("platform") or "")
    work = payload.get("work")
    if isinstance(work, Mapping):
        return str(work.get("repo") or ""), str(work.get("repo_platform") or "")
    return "", ""


def _review_coverage(policy: CorpusPolicy, repo: str, platform: str) -> str:
    """``active``, ``inactive`` or ``unknown``, from the stored GitHub App installation."""
    from mira.auto_review.config import flag_on, paused

    db = app_db()
    name = next((n for _, n in policy.repositories if n.lower() == repo.lower()), "")
    platforms = {platform} if platform else repository_platforms(name)
    if db is None or not name or platforms != {"github"}:
        return UNKNOWN
    owner, _, slug = name.partition("/")
    record = db.get_repo(owner, slug)
    if record is None or not record.installation_id:
        return UNKNOWN
    if any(iid == record.installation_id for iid, _ in db.list_pending_uninstalls()):
        return "inactive"
    return "inactive" if flag_on() and paused(db) else "active"


def _ticket_integration(reg: Any, policy: CorpusPolicy) -> str:
    """``linear`` once an import has run, ``none`` when no team is set up."""
    if not policy.linear_teams:
        return "none"
    with reg.work_reader() as reader:
        rows = reader.db.execute(
            "SELECT updated_at FROM registry_sync_state "
            "WHERE source_system = 'linear' AND stream = 'issues'"
        )
    return "linear" if rows and rows[0][0] else UNKNOWN


def _checked(what: str, read: Any, *args: Any) -> str:
    try:
        return read(*args)
    except Exception:
        logger.warning("%s could not be read for get_context guidance", what, exc_info=True)
        return UNKNOWN


def for_context(
    reg: Any,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    actor: Actor,
    claims: Mapping[str, Any] | None = None,
) -> dict | None:
    """The guidance for one ``get_context`` answer, or None without a repository in scope."""
    repo, platform = _scope(args, payload)
    if not _REPO.fullmatch(repo) or not record_visible({"repo": repo, "repo_platform": platform}):
        return None
    policy = _readable_policy(context_for_actor(actor), repo, claims)
    return {
        "package": PACKAGE_REVISION,
        "repo": repo,
        "operations": {
            name: use for name, use in operations().items() if policy or name not in _CORPUS_TOOLS
        },
        "ticket_integration": _checked("ticket integration", _ticket_integration, reg, policy)
        if policy
        else UNKNOWN,
        "review_coverage": _checked("review coverage", _review_coverage, policy, repo, platform)
        if policy
        else UNKNOWN,
    }


def _readable_policy(
    access: AccessContext, repo: str, claims: Mapping[str, Any] | None
) -> CorpusPolicy | None:
    """The live policy, when this caller may know about ``repo``'s setup under it."""
    policy = current_policy()
    if policy is None or not access.can_read(policy.corpus_id):
        return None
    if not policy.admits_repository(repo):
        return None
    if claims and "repos" in claims and not repo_allowed(claims["repos"], repo):
        return None
    return policy
