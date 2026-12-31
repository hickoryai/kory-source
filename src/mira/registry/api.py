"""Dashboard API under ``/api/registry``.

Mira's ``AuthMiddleware`` already requires a dashboard session on ``/api/*``.
Every caller here is a person; status changes and imports need an admin, except
that a person may retire their own decision (``Registry.may_retire``).

Every route derives an access context from the session's immutable account id.
Admin rights grant no corpus access: imported history is visible
only to accounts the deployment's corpus policy lists. Everyone else gets the
same 404 for a protected object as for a missing one.

Every JSON response passes through ``wording.present`` for the signed-in
account (``PresentedRoute``), so a decision's hand-typed wording reaches only
the person who typed it, whichever route returns it.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager, nullcontext
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from mira.registry import challenges, decision_notices, process_map_decisions
from mira.registry.access import (
    DENIED,
    AccessContext,
    AccessDenied,
    context_for_dashboard_user,
)
from mira.registry.model import (
    Actor,
    EditConflict,
    Forbidden,
    NotFound,
    RegistryError,
    SourceWriteFailed,
)
from mira.registry.repository_scope import app_db
from mira.registry.scope_review import ScopeReviews
from mira.registry.wording import viewer_for_user


def present_response(request: Request, response: Response, *, work_read: bool = False) -> Response:
    """``response`` as the signed-in account may read it (``wording``)."""
    from mira.registry import get_registry
    from mira.registry.wording import NOBODY, present, viewer_for_user

    body = getattr(response, "body", None)
    if (
        response.status_code >= 400
        or not isinstance(body, bytes | bytearray | memoryview)
        or "application/json" not in (response.headers.get("content-type") or "")
    ):
        return response
    reg = get_registry()
    if reg is None:
        return response
    user = getattr(request.state, "user", None)
    viewer = viewer_for_user(user) if user is not None else NOBODY
    with reg.work_reader() if work_read else nullcontext(reg) as reader:
        payload = present(reader.db, json.loads(bytes(body)), viewer)
    headers = {
        k: v
        for k, v in response.headers.items()
        if k.lower() not in ("content-length", "content-type")
    }
    return JSONResponse(
        payload, status_code=response.status_code, headers=headers, background=response.background
    )


class PresentedRoute(APIRoute):
    """A route whose JSON response is presented to its reader by ``wording``."""

    work_read = False

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            response = await handler(request)
            return await run_in_threadpool(
                present_response, request, response, work_read=self.work_read
            )

        return route


router = APIRouter(prefix="/api/registry", tags=["registry"], route_class=PresentedRoute)


class WorkPresentedRoute(PresentedRoute):
    work_read = True


class DecisionsPresentedRoute(WorkPresentedRoute):
    """A Decisions page read, presented through a read-only connection like Work."""


def _decisions_get(path: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a Decisions page read where it stands, so route order is unchanged.

    The full ``/api/registry`` template stays on the route for timing middleware.
    """

    def register(endpoint: Callable[..., Any]) -> Callable[..., Any]:
        router.add_api_route(
            path, endpoint, methods=["GET"], route_class_override=DecisionsPresentedRoute
        )
        return endpoint

    return register


class RetireBody(BaseModel):
    reason: str = ""


class BatchDecisionBody(BaseModel):
    ids: list[str]
    action: str
    reason: str = ""


class ScopeBody(BaseModel):
    scope: str


class ScopeAnswerBody(BaseModel):
    # The question that the page showed, so that no other one is answered.
    id: str
    choice: str


class ResolveBody(BaseModel):
    choice: str


class WorkBody(BaseModel):
    title: str = ""
    summary: str = ""
    goal: str = ""
    work_scope: str = ""
    plan: str = ""
    owner: str = ""
    delivery_state: str | None = None
    scope: str = "org"
    repo: str = ""
    ticket: str = ""


class WorkTextBody(BaseModel):
    """A person's edit of a ticket's title and description (raw markdown).

    ``base_title`` and ``base_text`` are what the editor loaded; ``None`` leaves
    a field as it is.
    """

    title: str | None = None
    text: str | None = None
    base_title: str
    base_text: str


class LinkBody(BaseModel):
    target_id: str
    type: str


class EvidenceBody(BaseModel):
    # ``requirement_ids`` is the name from before requirements were decisions.
    decision_ids: list[str] = []
    requirement_ids: list[str] = []
    tested_revision: str
    method: str
    result: str
    artifact_url: str = ""
    summary: str = ""
    repo: str = ""


class QuestionBody(BaseModel):
    question: str
    repo: str | None = None
    pr_number: int | None = None
    paths: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    as_of_commit: str | None = None


class NoticeBody(BaseModel):
    new_id: str
    old_id: str


class ScopeReviewBody(BaseModel):
    # The run, and the id that the page got for the reader's own part of its preview.
    run: str
    digest: str


class ScopeApprovalBody(ScopeReviewBody):
    text: str


class ImportBody(BaseModel):
    source_system: str
    items: list[dict[str, Any]] = Field(default_factory=list)


def _actor(request: Request, *, admin: bool = False) -> Actor:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if admin and not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return Actor(kind="human", sub=user.username)


def _json_only(request: Request) -> None:
    """Refuse what a page of another origin can send with the session cookie.

    A browser sends JSON to another origin only after a preflight, which the
    dashboard's CORS rules refuse. A form or a request without a body needs none.
    """
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != "application/json":
        raise HTTPException(status_code=415, detail="send this request as application/json")


def _access(request: Request) -> AccessContext:
    """The caller's corpus context, from the session only. Never from the request body.

    ``AuthMiddleware`` already requires a session on ``/api/*``; with no user
    attached the context is the deny-all one, never an error that differs by object.
    """
    user = getattr(request.state, "user", None)
    if user is None:
        return DENIED
    return context_for_dashboard_user(user)


def _own_names(request: Request) -> frozenset[str]:
    """Who the signed-in account is, as a decision's owner is written."""
    _actor(request)
    return viewer_for_user(request.state.user).identities


def _reg() -> Any:
    from mira.registry import get_registry

    return get_registry()


def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    with _refusals():
        return fn(*args, **kwargs)


async def _acall(work: Awaitable[Any]) -> Any:
    with _refusals():
        return await work


@contextmanager
def _refusals() -> Iterator[None]:
    """A refusal of the registry as its HTTP error."""
    try:
        yield
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except AccessDenied:
        raise HTTPException(status_code=404, detail="not found") from None
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _with_agents(reg: Any, items: list[dict], ctx: AccessContext) -> list[dict]:
    """Add ``agent_attribution`` (owner, agent, where; ``None`` when unrecorded)."""
    from mira.registry.provenance import ProvenanceStore

    summaries = ProvenanceStore(reg).agent_summaries(items, ctx)
    for obj in items:
        obj["agent_attribution"] = summaries.get(obj["id"])
    return items


@router.get("/queue")
def queue(request: Request) -> list[dict]:
    reg, ctx = _reg(), _access(request)
    return _with_agents(reg, reg.queue(ctx), ctx)


@_decisions_get("/objects")
def search(
    request: Request,
    response: Response,
    q: str = "",
    kind: Annotated[list[str] | None, Query()] = None,
    status: str | None = None,
    concept: str | None = None,
    repo: str | None = None,
    path: str | None = None,
    symbol: str | None = None,
    who: str | None = None,
    job: str | None = None,
    on_job: Annotated[bool | None, Query()] = None,
    scope: str | None = None,
    limit: int = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    """One page of matching records; ``X-Total-Count`` carries the full match count.

    ``kind`` may repeat to match any of several kinds. ``who`` is ``person``,
    ``agent`` or ``unknown`` (see ``WHO_FILTERS``). ``scope`` is ``org``,
    ``repo`` or ``personal``. Each item carries the
    visible ``concepts`` it belongs to. The body stays a plain list so callers
    that read only the first page keep working.
    """
    ctx = _access(request)
    filters: dict[str, Any] = {
        "kinds": kind or None,
        "concept": concept,
        "repo": repo,
        "path": path,
        "symbol": symbol,
        "statuses": [status] if status else None,
        "who": who,
        "job": job,
        "on_job": on_job,
        "scope": scope or None,
        "access": ctx,
        "viewer": viewer_for_user(request.state.user),
    }
    with _reg().work_reader() as reader:
        items, _ = _call(reader.search_page, q, limit=limit, offset=offset, **filters)
        total = _call(reader.search_count, q, **filters)
        response.headers["X-Total-Count"] = str(total)
        titles = reader.concept_titles([o["id"] for o in items], ctx)
        for obj in items:
            obj["concepts"] = titles.get(obj["id"], [])
        return _with_agents(reader, items, ctx)


@_decisions_get("/decision-counts")
def decision_counts(request: Request) -> dict:
    """Tile counts and repository choices for the Decisions page."""
    ctx = _access(request)
    with _reg().work_reader() as reader:
        counts = reader.decision_counts(ctx)
        extra = process_map_decisions.job_counts(reader.db, ctx)
    # Only a deployment with a map gains the two keys: with none the payload is as before.
    return {**counts, **extra} if extra else counts


@_decisions_get("/decision-jobs")
def decision_jobs(request: Request, ids: str = "") -> dict:
    """The map jobs each listed decision serves, read through its ticket."""
    _actor(request)
    ctx = _access(request)
    wanted = [i.strip() for i in ids.split(",") if i.strip()]
    if len(wanted) > process_map_decisions.MAX_IDS:
        raise HTTPException(400, f"at most {process_map_decisions.MAX_IDS} ids")
    with _reg().work_reader() as reader:
        return process_map_decisions.decision_jobs(reader.db, wanted, ctx)


@_decisions_get("/objects/{object_id}")
def detail(object_id: str, request: Request) -> dict:
    ctx = _access(request)
    with _reg().work_reader() as reader:
        obj = _with_agents(reader, [_call(reader.detail, object_id, ctx)], ctx)[0]
        return {
            **obj,
            "can_retire": obj["status"] == "recorded" and reader.may_retire(obj, ctx),
            "can_set_scope": reader.may_set_scope(obj, ctx),
        }


@_decisions_get("/objects/{object_id}/chain")
def chain(object_id: str, request: Request) -> list[dict]:
    ctx = _access(request)
    with _reg().work_reader() as reader:
        return _with_agents(reader, _call(reader.chain, object_id, ctx), ctx)


@router.get("/objects/{object_id}/history")
def history(object_id: str, request: Request) -> dict:
    """Every decision relationship around an object, bounded, cycles handled."""
    from mira.registry.history_graph import walk

    ctx = _access(request)
    reg = _reg()
    object_id = _call(reg.get_visible, object_id, ctx)["id"]
    return walk(reg, [object_id], ctx)


@router.get("/objects/{object_id}/evidence")
def evidence(object_id: str, request: Request) -> dict:
    """Quotes, source revisions, every attribution role, versions and anchors."""
    from mira.registry.provenance import ProvenanceStore

    return _call(ProvenanceStore(_reg()).evidence_for, object_id, _access(request))


@router.get("/evidence/{evidence_id}")
def source_evidence(evidence_id: str, request: Request) -> dict:
    from mira.registry.provenance import ProvenanceStore

    return _call(ProvenanceStore(_reg()).source_revision, evidence_id, _access(request))


@router.get("/coverage")
def coverage(request: Request) -> list[dict]:
    """Import runs and their coverage manifests, for approved corpus readers only."""
    from mira.registry.imports import ImportRuns

    return ImportRuns(_reg()).coverage(_access(request))


@router.post("/questions")
async def ask(body: QuestionBody, request: Request) -> dict:
    """Read-only cited answer. Never imports, approves, or writes to a source."""
    from mira.registry.questions import QuestionService

    try:
        return await QuestionService(_reg()).ask(
            body.question,
            _access(request),
            repo=body.repo,
            pr_number=body.pr_number,
            paths=body.paths,
            symbols=body.symbols,
            as_of_commit=body.as_of_commit,
        )
    except (AccessDenied, NotFound):
        raise HTTPException(status_code=404, detail="not found") from None
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/prs/{owner}/{repo}/{number}/decisions")
async def pr_decisions(
    owner: str, repo: str, number: int, request: Request, expected_head_sha: str | None = None
) -> dict:
    """Does PR #number override any prior decisions? Cited, structured, read-only."""
    from mira.registry.questions import QuestionService

    try:
        return await QuestionService(_reg()).explain_pr_decisions(
            f"{owner}/{repo}", number, _access(request), expected_head_sha=expected_head_sha
        )
    except (AccessDenied, NotFound):
        raise HTTPException(status_code=404, detail="not found") from None
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/objects/{object_id}/confirm")
def confirm(object_id: str, request: Request) -> dict:
    """A person takes an agent's record as their own. Admins only."""
    return _call(_reg().confirm, object_id, _actor(request, admin=True), _access(request))


@router.post("/objects/{object_id}/approve")
def approve(object_id: str, request: Request) -> dict:
    """Deprecated; kept for one release. A record is never waiting for approval."""
    return _call(_reg().get_visible, object_id, _access(request))


@router.post("/objects/{object_id}/reject")
def reject(object_id: str, request: Request, body: RetireBody | None = None) -> dict:
    """Deprecated; kept for one release. Rejecting does not change a record."""
    return _call(_reg().get_visible, object_id, _access(request))


@router.post("/objects/batch-decision")
def batch_decision(body: BatchDecisionBody, request: Request) -> dict:
    """Confirm or retire many records in one call.

    Only an admin may confirm. Anyone may ask to retire; a record that is not
    theirs reports a failure unless they are an admin.

    Each record is decided on its own and gets its own audit entry; the
    response lists every id with its outcome.
    """
    actor = _actor(request, admin=body.action not in ("retire", "reject"))
    results = _call(
        _reg().batch_decision,
        body.ids,
        body.action,
        actor,
        body.reason,
        _access(request),
    )
    return {
        "results": results,
        "succeeded": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
    }


@router.post("/objects/{object_id}/retire", dependencies=[Depends(_json_only)])
def retire(object_id: str, request: Request, body: RetireBody | None = None) -> dict:
    """A person withdraws their own decision; an admin may withdraw any."""
    return _call(
        _reg().retire,
        object_id,
        _actor(request),
        _access(request),
        reason=body.reason if body else "",
    )


@router.post("/objects/{object_id}/scope", dependencies=[Depends(_json_only)])
async def set_scope(object_id: str, body: ScopeBody, request: Request) -> dict:
    """Correct who a decision is for. Its owner or an admin.

    ``held`` in the answer: nothing changed yet, because the owner shares it in an area
    that another person built (``challenges.screen_share``).
    """
    reg, actor = _reg(), _actor(request)
    user = request.state.user
    held = await _acall(challenges.screen_share(reg, object_id, body.scope, user, actor))
    if held is not None:
        return {"held": held}

    def apply_scope() -> dict:
        accounts = app_db()
        if accounts is None:
            raise HTTPException(status_code=403, detail="The dashboard account changed")
        with accounts.user_for_scope(user.id) as current:
            if current is None or current.username != user.username:
                raise HTTPException(status_code=403, detail="The dashboard account changed")
            return _call(
                reg.set_scope, object_id, body.scope, actor, context_for_dashboard_user(current)
            )

    return await run_in_threadpool(apply_scope)


@router.get("/objects/{object_id}/scope-question")
def scope_question(object_id: str, request: Request) -> dict:
    """The reader's own switch of this decision to shared, while it waits; else null."""
    _actor(request)
    ctx = _access(request)
    with _reg().work_reader() as reader:
        _call(reader.get_visible, object_id, ctx)
        return {"held": challenges.share_question(reader, object_id, ctx, request.state.user.id)}


@router.post("/objects/{object_id}/scope-question", dependencies=[Depends(_json_only)])
async def answer_scope_question(object_id: str, body: ScopeAnswerBody, request: Request) -> dict:
    """The owner shares the decision anyway (``supersede``) or leaves it Personal (``keep``)."""
    ctx = _access(request)
    answer = await _acall(
        challenges.answer_share(
            _reg(), object_id, body.id, body.choice, _actor(request), ctx, request.state.user.id
        )
    )
    # Not the record itself, which may hold words that this reader may not see.
    return {key: answer[key] for key in ("id", "saved", "challenge", "message") if key in answer}


@router.post("/objects/{object_id}/resolve")
def resolve(object_id: str, body: ResolveBody, request: Request) -> dict:
    return _call(
        _reg().resolve_conflict,
        object_id,
        body.choice,
        _actor(request, admin=True),
        _access(request),
    )


@router.get("/notices")
def notices(request: Request) -> dict:
    """Changes other people confirmed to the reader's own decisions, until dismissed."""
    ctx = _access(request)
    with _reg().work_reader() as reader:
        return {"items": decision_notices.for_page(reader, _own_names(request), ctx)}


@router.post("/notices/seen")
def dismiss_notice(body: NoticeBody, request: Request) -> dict:
    decision_notices.dismiss(_reg(), _own_names(request), body.new_id, body.old_id)
    return {"ok": True}


@router.get("/scope-review")
def scope_review(request: Request) -> Response:
    """The reader's own older decisions that would become Personal, until they answer.

    Whose they are comes from the sign-in alone: an admin reads nobody else's either.
    """

    def render(items: list[dict]) -> Response:
        return JSONResponse({"items": items}, headers={"Cache-Control": "private, no-store"})

    return _call(ScopeReviews(_reg()).for_page, _own_names(request), _access(request), render)


@router.post("/scope-review/approve", dependencies=[Depends(_json_only)])
async def approve_scope_review(body: ScopeApprovalBody, request: Request) -> dict:
    """The owner typed their approval. A job makes the changes later."""
    approval = await _acall(
        ScopeReviews(_reg()).approve(
            _actor(request).sub,
            _own_names(request),
            body.run,
            body.digest,
            body.text,
            _access(request),
        )
    )
    return {"approval": approval}


@router.post("/scope-review/decline", dependencies=[Depends(_json_only)])
def decline_scope_review(body: ScopeReviewBody, request: Request) -> dict:
    _call(ScopeReviews(_reg()).decline, _own_names(request), body.run, body.digest)
    return {"ok": True}


@router.get("/session-conflicts")
def session_conflicts(session: str, request: Request) -> dict:
    """Does this session still hold a conflict that blocks push?

    A configured push hook calls this, or the MCP tool of the same name,
    before ``git push`` / ``gh pr create``. Only a protected thing or an explicit
    prohibition blocks, and any answer settles it. See
    ``docs/registry-conflict-gate.md``.
    """
    return _call(_reg().session_conflicts, session, _access(request))


@router.get("/conflict-prompts")
def conflict_prompts(request: Request) -> dict:
    """Judge-prompt volume and the keep / supersede / defer split."""
    return _reg().conflict_prompt_counts(_access(request))


@router.get("/expiry-recovery")
def expiry_recovery(request: Request) -> dict:
    """Admin count: rows the former 14-day expiry still holds and rows recovered, by source."""
    _actor(request, admin=True)
    return _reg().expiry_recovery_counts()


@router.get("/concepts")
def concepts(request: Request) -> list[dict]:
    return _reg().concepts(_access(request))


@_decisions_get("/anchors")
def anchors(
    request: Request,
    response: Response,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    """Anchors with their records. ``limit`` returns a page of that many records.

    ``X-Total-Count`` then carries the full record count. Without ``limit`` the
    whole list comes back, which on a large registry holds up every other request.
    """
    with _reg().work_reader() as reader:
        if limit is None:
            return reader.anchor_index(_access(request))
        items, total = reader.anchor_page(limit, offset, _access(request))
        response.headers["X-Total-Count"] = str(total)
        return items


def _work_filters(
    request: Request,
    q: str,
    view: str,
    team: str | None,
    priority: int | None,
    owner: str | None,
    has_decisions: bool | None,
    repo: str | None,
    map_key: str | None = None,
    job: str | None = None,
    placed: str | None = None,
) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    return {
        "q": q,
        "view": view,
        "user": str(getattr(user, "username", "") or ""),
        "team": team or None,
        "priority": priority,
        "owner": owner,
        "has_decisions": has_decisions,
        "repo": repo or None,
        "map_key": map_key or None,
        "job": job or None,
        "placed": placed or None,
        "access": _access(request),
    }


def works(
    request: Request,
    response: Response,
    q: str = "",
    view: str = "all",
    team: str | None = None,
    status: str | None = None,
    priority: Annotated[int | None, Query(ge=0, le=4)] = None,
    owner: str | None = None,
    has_decisions: bool | None = None,
    repo: str | None = None,
    map: str | None = None,
    job: str | None = None,
    placed: str | None = None,
    group: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    """One page of work for the Work page; ``X-Total-Count`` carries the full count.

    ``view`` is ``all``, ``active``, ``backlog`` or ``mine`` (owned by the
    signed-in account). ``status`` is a status group (see ``WORK_STATUSES``).
    Items come grouped by status, with ``decision_counts``, ``blocked`` and
    ``agent_attribution``. The body stays a plain list.

    ``map`` names a process map (the first when empty). ``job`` keeps work placed
    on that job id. ``placed`` is ``yes``, ``none`` (marked as serving no job) or
    ``no`` (open work still to place). ``group=job`` orders by flow, process and
    job, unplaced last, and adds ``job`` to each item.
    """
    filters = _work_filters(
        request, q, view, team, priority, owner, has_decisions, repo, map, job, placed
    )
    with _reg().work_reader() as reader:
        items, total = _call(
            reader.work_page, status=status, limit=limit, offset=offset, group=group, **filters
        )
        response.headers["X-Total-Count"] = str(total)
        return _with_agents(reader, items, filters["access"])


def work_counts(
    request: Request,
    q: str = "",
    view: str = "all",
    team: str | None = None,
    priority: Annotated[int | None, Query(ge=0, le=4)] = None,
    owner: str | None = None,
    has_decisions: bool | None = None,
    repo: str | None = None,
    map: str | None = None,
    job: str | None = None,
    placed: str | None = None,
    status: str | None = None,
) -> dict:
    """Status-group counts under the Work page's filters, and its filter choices.

    ``status`` narrows only the ``to_place`` badge, so it matches the To place
    list. ``by_status`` always counts every group.
    """
    filters = _work_filters(
        request, q, view, team, priority, owner, has_decisions, repo, map, job, placed
    )
    with _reg().work_reader() as reader:
        return _call(reader.work_counts, status=status or None, **filters)


@router.post("/work")
async def create_work(body: WorkBody, request: Request) -> dict:
    fields = body.model_dump(exclude_none=True)
    try:
        return await _reg().put_work(fields, _actor(request), _access(request))
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def work_view(work_id: str, request: Request) -> dict:
    """``WorkView``. The work, its linked records and its comments say whose agent wrote them.

    ``work_id`` is the work's id or its ticket key in any case (``eng-123``), the
    address the Work page uses.
    """
    from mira.registry.provenance import ProvenanceStore

    ctx = _access(request)
    with _reg().work_reader() as reader:
        work_id = _call(reader.work_id_for, work_id, ctx)
        view = _call(reader.work_view, work_id, ctx)
        deps = view["dependencies"]
        records = [
            view["work"],
            *view["decisions"],
            *view["children"],
            *view["evidence"],
            *view["documents"],
            *deps["blocks"],
            *deps["blocked_by"],
            *deps["relates"],
            *([deps["parent"]] if deps["parent"] else []),
        ]
        _with_agents(reader, records, ctx)
        system = view["work"]["source_system"]
        keys = [(system, c["source_id"]) for c in view["comments"]]
        summaries = ProvenanceStore(reader).source_summaries(keys, ctx) if system else {}
    for comment in view["comments"]:
        comment["agent_attribution"] = summaries.get((system, comment["source_id"]))
    return view


# Keep the registry prefix on the route definitions so timing middleware can
# match the full templates even when authentication ends the request early.
router.add_api_route("/work", works, methods=["GET"], route_class_override=WorkPresentedRoute)
router.add_api_route(
    "/work-counts", work_counts, methods=["GET"], route_class_override=WorkPresentedRoute
)
router.add_api_route(
    "/work/{work_id}", work_view, methods=["GET"], route_class_override=WorkPresentedRoute
)


@router.patch("/work/{work_id}")
def update_work(work_id: str, body: WorkBody, request: Request) -> dict:
    fields = body.model_dump(exclude_unset=True)
    return _call(_reg().update_work, work_id, fields, _actor(request), _access(request))


_LINEAR_WRITERS: dict[tuple[str, str], Any] = {}


def _linear_writer() -> Any:
    """The Linear writer for edits of tickets copied from Linear; ``None`` without a key.

    One writer, and so one HTTP client, per key and endpoint for the process.
    """
    import os

    from mira.registry.linear import DEFAULT_ENDPOINT, LinearIssueWriter

    key = os.environ.get("LINEAR_SYNC_API_KEY", "")
    if not key:
        return None
    endpoint = os.environ.get("LINEAR_SYNC_ENDPOINT", DEFAULT_ENDPOINT)
    writer = _LINEAR_WRITERS.get((key, endpoint))
    if writer is None:
        writer = _LINEAR_WRITERS.setdefault(
            (key, endpoint), LinearIssueWriter(key, endpoint=endpoint)
        )
    return writer


@router.put("/work/{work_id}/text")
def edit_work_text(work_id: str, body: WorkTextBody, request: Request) -> Any:
    """Save a person's edit of a ticket's title and description.

    A ticket copied from Linear is written to Linear first and stored only once
    Linear accepts it. 409: the text changed since the editor loaded it; the
    body carries the current text. 502: Linear refused or did not answer, and
    nothing was stored.
    """
    reg, ctx, actor = _reg(), _access(request), _actor(request)
    try:
        work_id = reg.work_id_for(work_id, ctx)
        work = reg.edit_work_text(
            work_id,
            title=body.title,
            text=body.text,
            base_title=body.base_title,
            base_text=body.base_text,
            actor=actor,
            access=ctx,
            linear=_linear_writer(),
        )
    except EditConflict as exc:
        return JSONResponse(status_code=409, content={"detail": str(exc), "current": exc.current})
    except SourceWriteFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except AccessDenied:
        raise HTTPException(status_code=404, detail="not found") from None
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"work": work}


@router.post("/work/{work_id}/links")
def link_work(work_id: str, body: LinkBody, request: Request) -> dict:
    return _call(
        _reg().link_work, work_id, body.target_id, body.type, _actor(request), _access(request)
    )


@router.post("/evidence")
def put_evidence(body: EvidenceBody, request: Request) -> dict:
    return _call(_reg().put_evidence, body.model_dump(), _actor(request), _access(request))


@router.post("/import")
def import_items(body: ImportBody, request: Request) -> dict:
    """Import seam: idempotent import keyed by source system, id, and version."""
    reg = _reg()
    results = _call(reg.import_items, body.source_system, body.items, _actor(request, admin=True))
    return {
        "results": results,
        "sync_status": reg.sync_status(body.source_system, _access(request)),
    }


@router.get("/import/{source_system}")
def import_status(source_system: str, request: Request) -> dict:
    return _reg().sync_status(source_system, _access(request))


@router.post("/learned-rules/sync")
def sync_learned_rules(request: Request) -> dict:
    from mira.registry import _known_repos
    from mira.registry.learned import import_learned_rules

    _actor(request, admin=True)
    return import_learned_rules(_reg(), _known_repos())


@router.post("/agent-rules/sync")
def sync_agent_rules(request: Request) -> dict:
    """Mirror AGENTS.md rules now, as the hourly job would, in the configured mode."""
    from mira.registry.agent_rules import settings, sync_configured

    _actor(request, admin=True)
    conf = settings()
    return {
        "enabled": conf is not None,
        "mode": conf.mode if conf else "",
        "runs": sync_configured(_reg(), trigger="manual"),
    }


@router.get("/agent-rules/report")
def agent_rules_report(request: Request) -> list[dict]:
    """Newest AGENTS.md rule run per repository, for admins who read that corpus."""
    from mira.registry.agent_rules import latest_reports

    _actor(request, admin=True)
    return latest_reports(_reg(), _access(request))
