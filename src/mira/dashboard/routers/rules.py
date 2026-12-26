"""Dashboard rules routes"""

from __future__ import annotations

import os

from fastapi import HTTPException, Request

from mira.dashboard import api as _api
from mira.dashboard.api import (
    LearnedRuleActiveInput,
    LearnedRuleInput,
    LearnedRuleModel,
    OrgLearnedRuleModel,
    ReviewContextCreate,
    ReviewContextModel,
    RuleCreate,
    RuleModel,
    _require_admin,
    router,
)
from mira.dashboard.repository_scope import open_visible_store, resolve_visible_repo
from mira.db.url import is_server

RULES_IN_GIT = (
    "Repository rules come from Git. Edit AGENTS.md in the repository and merge the "
    "change; the Rules page shows the merged rules."
)


def _rules_are_in_git() -> HTTPException:
    """Dashboard rule writes ended when rules moved to Git (mira.registry.repo_rules)."""
    return HTTPException(status_code=410, detail=RULES_IN_GIT)


@router.get("/api/repos/{owner:path}/{repo}/context", response_model=list[ReviewContextModel])
def list_context(owner: str, repo: str, platform: str = "") -> list[ReviewContextModel]:
    with open_visible_store(owner, repo, platform) as store:
        entries = store.list_review_context()
        return [
            ReviewContextModel(
                id=e.id,
                title=e.title,
                content=e.content,
                created_at=e.created_at,
                updated_at=e.updated_at,
            )
            for e in entries
        ]


@router.post("/api/repos/{owner:path}/{repo}/context", response_model=ReviewContextModel)
def create_context(owner: str, repo: str, body: ReviewContextCreate) -> ReviewContextModel:
    raise _rules_are_in_git()


@router.put(
    "/api/repos/{owner:path}/{repo}/context/{context_id}", response_model=ReviewContextModel
)
def update_context(
    owner: str, repo: str, context_id: int, body: ReviewContextCreate
) -> ReviewContextModel:
    raise _rules_are_in_git()


@router.delete("/api/repos/{owner:path}/{repo}/context/{context_id}")
def delete_context(owner: str, repo: str, context_id: int) -> dict:
    raise _rules_are_in_git()


@router.get(
    "/api/repos/{owner:path}/{repo}/learned-rules",
    response_model=list[LearnedRuleModel],
)
def list_repo_learned_rules(owner: str, repo: str, platform: str = "") -> list[LearnedRuleModel]:
    """Active learned rules synthesized from feedback signals on this repo."""
    with open_visible_store(owner, repo, platform) as store:
        rules = store.list_active_learned_rules()
        return [
            LearnedRuleModel(
                id=r.id,
                rule_text=r.rule_text,
                source_signal=r.source_signal,
                category=r.category,
                path_pattern=r.path_pattern,
                sample_count=r.sample_count,
                active=r.active,
                status=r.status,
                created_by=r.created_by,
                updated_at=r.updated_at,
            )
            for r in rules
        ]


@router.get("/api/learned-rules", response_model=list[OrgLearnedRuleModel])
def list_org_learned_rules(status: str = "") -> list[OrgLearnedRuleModel]:
    """Learned rules across every repo in the org.

    `status` filters by approval state ('pending'|'approved'|'rejected');
    empty returns all so admins can manage the full set. No row limit applies,
    because the page counts the rows it gets.
    """
    db_url = os.environ.get("DATABASE_URL", "")
    status_filter = status or None
    excluded = _api._app_db.disabled_repository_keys()
    if is_server(db_url):
        from mira.index.pg_store import list_learned_rules_org_wide

        rows = list_learned_rules_org_wide(
            db_url, limit=None, status=status_filter, excluded=excluded
        )
    else:
        from mira.index.store import list_learned_rules_org_wide_sqlite

        rows = list_learned_rules_org_wide_sqlite(
            limit=None, status=status_filter, excluded=excluded
        )
    return [
        OrgLearnedRuleModel(
            platform=r.get("platform", "github"),
            id=r.get("id", 0),
            owner=r["owner"],
            repo=r["repo"],
            rule_text=r["rule_text"],
            source_signal=r["source_signal"],
            category=r["category"],
            path_pattern=r["path_pattern"],
            sample_count=r["sample_count"],
            active=r.get("active", True),
            status=r.get("status", "approved"),
            created_by=r.get("created_by", ""),
            updated_at=r["updated_at"] or 0.0,
        )
        for r in rows
    ]


# ── Learnings approval queue + CRUD (admin only) ───────────────────────────
# Auto-synthesized learnings land 'pending' and must be approved by an admin
# before they influence reviews. Admins can also author/edit/delete rules.


@router.get(
    "/api/learned-rules/{owner:path}/{repo}/{rule_id}",
    response_model=OrgLearnedRuleModel,
)
def get_learned_rule_detail(
    owner: str, repo: str, rule_id: int, request: Request, platform: str = ""
) -> OrgLearnedRuleModel:
    """Single learned rule — backs the edit page. Readable by any authenticated
    user (so a creator can load their own pending rule to edit)."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    is_admin = bool(getattr(user, "is_admin", False))
    username = getattr(user, "username", "") if user else ""
    record = resolve_visible_repo(owner, repo, platform)
    with open_visible_store(record.owner, record.repo, record.platform) as store:
        r = store.get_learned_rule(rule_id)
    if not r:
        raise HTTPException(status_code=404, detail="Learning not found")
    if r.status != "approved" and not is_admin and r.created_by != username:
        raise HTTPException(status_code=403, detail="Not allowed to view this learning")
    return OrgLearnedRuleModel(
        id=r.id,
        platform=record.platform,
        owner=owner,
        repo=repo,
        rule_text=r.rule_text,
        source_signal=r.source_signal,
        category=r.category,
        path_pattern=r.path_pattern,
        sample_count=r.sample_count,
        active=r.active,
        status=r.status,
        created_by=r.created_by,
        updated_at=r.updated_at,
    )


@router.post("/api/learned-rules/{owner:path}/{repo}/{rule_id}/approve")
def approve_learned_rule(
    owner: str, repo: str, rule_id: int, request: Request, platform: str = ""
) -> dict:
    _require_admin(request)
    with open_visible_store(owner, repo, platform) as store:
        store.set_learned_rule_status(rule_id, "approved")
    return {"ok": True}


@router.post("/api/learned-rules/{owner:path}/{repo}/{rule_id}/reject")
def reject_learned_rule(
    owner: str, repo: str, rule_id: int, request: Request, platform: str = ""
) -> dict:
    _require_admin(request)
    with open_visible_store(owner, repo, platform) as store:
        store.set_learned_rule_status(rule_id, "rejected")
    return {"ok": True}


@router.patch("/api/learned-rules/{owner:path}/{repo}/{rule_id}/active")
def set_learned_rule_active(
    owner: str,
    repo: str,
    rule_id: int,
    body: LearnedRuleActiveInput,
    request: Request,
    platform: str = "",
) -> dict:
    _require_admin(request)
    with open_visible_store(owner, repo, platform) as store:
        store.set_learned_rule_active(rule_id, body.active)
    return {"ok": True}


@router.post("/api/learned-rules/{owner:path}/{repo}", response_model=LearnedRuleModel)
def create_learned_rule(
    owner: str, repo: str, body: LearnedRuleInput, request: Request, platform: str = ""
) -> LearnedRuleModel:
    # Anyone authenticated may author a learning; admins' land approved, while
    # everyone else's go to the pending queue for an admin to approve.
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    is_admin = bool(getattr(user, "is_admin", False))
    with open_visible_store(owner, repo, platform) as store:
        r = store.create_learned_rule(
            rule_text=body.rule_text,
            category=body.category,
            path_pattern=body.path_pattern,
            status="approved" if is_admin else "pending",
            created_by=getattr(user, "username", "") if user else "",
        )
    return LearnedRuleModel(
        id=r.id,
        rule_text=r.rule_text,
        source_signal=r.source_signal,
        category=r.category,
        path_pattern=r.path_pattern,
        sample_count=r.sample_count,
        active=r.active,
        status=r.status,
        created_by=r.created_by,
        updated_at=r.updated_at,
    )


@router.put("/api/learned-rules/{owner:path}/{repo}/{rule_id}")
def update_learned_rule(
    owner: str,
    repo: str,
    rule_id: int,
    body: LearnedRuleInput,
    request: Request,
    platform: str = "",
) -> dict:
    # Admins may edit any rule; a non-admin may edit only their own rule while
    # it's still pending approval.
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    is_admin = bool(getattr(user, "is_admin", False))
    username = getattr(user, "username", "") if user else ""
    with open_visible_store(owner, repo, platform) as store:
        existing = store.get_learned_rule(rule_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Learning not found")
        if not (is_admin or (existing.created_by == username and existing.status == "pending")):
            raise HTTPException(status_code=403, detail="Not allowed to edit this learning")
        store.update_learned_rule(rule_id, body.rule_text, body.category, body.path_pattern)
    return {"ok": True}


@router.delete("/api/learned-rules/{owner:path}/{repo}/{rule_id}")
def delete_learned_rule(
    owner: str, repo: str, rule_id: int, request: Request, platform: str = ""
) -> dict:
    _require_admin(request)
    with open_visible_store(owner, repo, platform) as store:
        store.delete_learned_rule(rule_id)
    return {"ok": True}


@router.get("/api/repos/{owner:path}/{repo}/rules", response_model=list[RuleModel])
def list_repo_rules(owner: str, repo: str, platform: str = "") -> list[RuleModel]:
    with open_visible_store(owner, repo, platform) as store:
        entries = store.list_review_context()
        return [
            RuleModel(
                id=e.id,
                title=e.title,
                content=e.content,
                enabled=True,
                created_at=e.created_at,
                updated_at=e.updated_at,
            )
            for e in entries
        ]


@router.post("/api/repos/{owner:path}/{repo}/rules", response_model=RuleModel)
def create_repo_rule(owner: str, repo: str, body: RuleCreate) -> RuleModel:
    raise _rules_are_in_git()


@router.put("/api/repos/{owner:path}/{repo}/rules/{rule_id}", response_model=RuleModel)
def update_repo_rule(owner: str, repo: str, rule_id: int, body: RuleCreate) -> RuleModel:
    raise _rules_are_in_git()


@router.delete("/api/repos/{owner:path}/{repo}/rules/{rule_id}")
def delete_repo_rule(owner: str, repo: str, rule_id: int) -> dict:
    raise _rules_are_in_git()


@router.get("/api/rules/global", response_model=list[RuleModel])
def list_global_rules() -> list[RuleModel]:
    rules = _api._app_db.list_global_rules()
    return [
        RuleModel(
            id=r.id,
            title=r.title,
            content=r.content,
            enabled=r.enabled,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rules
    ]


@router.post("/api/rules/global", response_model=RuleModel)
def create_global_rule(body: RuleCreate) -> RuleModel:
    raise _rules_are_in_git()


@router.put("/api/rules/global/{rule_id}", response_model=RuleModel)
def update_global_rule(rule_id: int, body: RuleCreate) -> RuleModel:
    raise _rules_are_in_git()


@router.delete("/api/rules/global/{rule_id}")
def delete_global_rule(rule_id: int) -> dict:
    raise _rules_are_in_git()


@router.patch("/api/rules/global/{rule_id}/toggle", response_model=RuleModel)
def toggle_global_rule(rule_id: int) -> RuleModel:
    raise _rules_are_in_git()


# ── Git rules browser (read-only) ──────────────────────────────────────────
# Rules come from each repository's default branch (mira.registry.repo_rules). These routes
# read the stored snapshots only: no GitHub call, no write. A repository not
# registered on the dashboard is a 404.


def _web_base() -> str:
    explicit = os.environ.get("MIRA_GITHUB_WEB_URL", "").rstrip("/")
    if explicit:
        return explicit
    api = (os.environ.get("MIRA_GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    if api == "https://api.github.com":
        return "https://github.com"
    return api.removesuffix("/api/v3")


def _blob_url(owner: str, repo: str, revision: str, path: str, line: int = 0) -> str:
    if not revision or not path:
        return ""
    anchor = f"#L{line}" if line else ""
    return f"{_web_base()}/{owner}/{repo}/blob/{revision}/{path}{anchor}"


def _state(row: dict | None) -> str:
    return "git_only" if row and row.get("cutover_revision") else "preparing"


def _loads(text: str | None) -> dict:
    import json

    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _repo_summary(record: object, row: dict | None) -> dict:
    from mira.registry.repo_rules.mirror import freshness

    platform = getattr(record, "platform", "github")
    inventory = _loads((row or {}).get("inventory"))
    fresh = freshness(row).to_json()
    if platform != "github":
        fresh = {"status": "unavailable", "reason": "Rules are read from Git on GitHub only"}
    return {
        "platform": platform,
        "owner": getattr(record, "owner", ""),
        "repo": getattr(record, "repo", ""),
        "revision": (row or {}).get("revision", ""),
        "synced_at": float((row or {}).get("synced_at") or 0),
        "checked_at": float((row or {}).get("checked_at") or 0),
        "error": (row or {}).get("error", ""),
        "freshness": fresh,
        "state": _state(row),
        "cutover_revision": (row or {}).get("cutover_revision", ""),
        "cutover_at": float((row or {}).get("cutover_at") or 0),
        "summary": _loads((row or {}).get("summary")),
        "unmatched": int(inventory.get("unmatched") or 0),
        "inventory_error": inventory.get("error", ""),
    }


@router.get("/api/rules/repositories")
def list_rule_repositories() -> list[dict]:
    """Every registered repository with its Git rule snapshot status."""
    db = _api._app_db
    rows = {(r["platform"], r["owner"], r["repo"]): r for r in db.list_rule_sources()}
    return [
        _repo_summary(rec, rows.get((rec.platform, rec.owner, rec.repo)))
        for rec in db.list_visible_repos()
    ]


@router.get("/api/rules/repositories/{owner:path}/{repo}")
def get_rule_repository(owner: str, repo: str, platform: str = "github") -> dict:
    """One repository's merged Git rules, grouped by scope, with gaps and inventory."""
    from mira.registry.repo_rules import inventory as inv
    from mira.registry.repo_rules.resolve import RuleSet, parse_rules, scope_label

    db = _api._app_db
    record = resolve_visible_repo(owner, repo, platform)
    owner, repo = record.owner, record.repo
    row = db.get_rule_source(owner, repo, platform)
    out = _repo_summary(record, row)
    revision = out["revision"]

    def url(path: str, line: int = 0) -> str:
        return _blob_url(owner, repo, revision, path, line)

    ruleset = RuleSet.from_json(_loads((row or {}).get("ruleset")))
    scopes: dict[str, list[dict]] = {}
    for source in ruleset.sources:
        rules = [
            {
                "id": r.id,
                "title": r.title,
                "section": r.section,
                "line": r.line,
                "text": r.text,
                "url": url(r.path, r.line),
            }
            for r in parse_rules(source)
        ]
        entry = {
            "path": source.path,
            "kind": source.kind,
            "section": source.section,
            "line": source.line,
            "via": list(source.via),
            "url": url(source.path, source.line if source.section else 0),
            "rules": rules,
        }
        for scope in source.scopes:
            scopes.setdefault(scope, []).append(entry)
    out["scopes"] = [
        {"scope": scope, "label": scope_label(scope).replace("`", ""), "sources": scopes[scope]}
        for scope in sorted(scopes, key=lambda s: (s.count("/") + bool(s), s))
    ]
    out["links"] = [
        {
            "path": link.path,
            "line": link.line,
            "target": link.target,
            "kind": link.kind,
            "resolved": link.resolved,
            "section": link.section,
            "url": url(link.path, link.line),
        }
        for link in ruleset.links
        if link.kind in ("illustrative", "external", "scope")
    ]
    out["gaps"] = [
        {
            "path": gap.path,
            "line": gap.line,
            "target": gap.target,
            "reason": gap.reason,
            "detail": gap.detail,
            "description": gap.describe(),
            "scopes": list(gap.scopes),
            "url": url(gap.path, gap.line),
        }
        for gap in ruleset.gaps
    ]
    report = inv.from_json(_loads((row or {}).get("inventory")))
    out["inventory"] = {
        "parity": bool(report and report.parity),
        "error": report.error if report else "",
        "revision": report.revision if report else "",
        "matches": [
            {
                "kind": m.kind,
                "id": m.id,
                "title": m.title,
                "content": m.content,
                "status": m.status,
                "missing": m.missing,
                "locations": [
                    {
                        "path": loc.path,
                        "line": loc.line,
                        "section": loc.section,
                        "scopes": list(loc.scopes),
                        "url": url(loc.path, loc.line),
                    }
                    for loc in m.locations
                ],
            }
            for m in (report.matches if report else [])
        ],
    }
    return out
