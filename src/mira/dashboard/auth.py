"""Authentication routes and middleware for the dashboard API."""

from __future__ import annotations

import asyncio
import logging
import os
import re

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from mira.base_path import base_path_from_env
from mira.dashboard import iap_auth
from mira.dashboard.db import SESSION_DURATION, AppDatabase
from mira.dashboard.google_auth import GoogleSettings, start_key_refresh
from mira.dashboard.iap_auth import IapSettings

logger = logging.getLogger(__name__)


def _provider() -> str:
    return os.environ.get("AUTH_PROVIDER", "password").strip().lower()


SESSION_COOKIE = "mira_session"
# Carries the short-lived token a workstation gets at each check-in.
ASSOCIATION_HEADER = "X-Kory-Source-Workstation-Association"
# How long a Google sign-in nonce stays redeemable. It covers the round trip
# through Google's sign-in, including the shared login page.
GOOGLE_NONCE_SECONDS = 600

# Routes that don't require auth
_PUBLIC_PATHS = {
    "/api/auth/config",
    "/api/auth/login",
    "/api/auth/google",
    "/api/auth/google/nonce",
    "/docs",
    "/openapi.json",
    "/redoc",
}
# The badge SVG must be public so GitHub can embed it as an image
_PUBLIC_SVG = re.compile(r"/api/repos/[^/]+/[^/]+/blast-radius\.svg")
_REVIEW_API = re.compile(r"/api/reviews(?:/[^/]+(?:/report|/work/[^/]+)?)?")
# Seat-worker bearer. It does not authenticate any other dashboard route.
_AUTO_REVIEW_WORK = re.compile(
    r"/api/auto-review/(?:work(?:/[^/]+(?:/hand-back)?)?|tickets(?:/[^/]+/(?:claim|launch-policy|receipt|progress))?)"
)
# The part of it a workstation reaches with its own association token instead.
_BOX_REVIEW_WORK = re.compile(r"/api/auto-review/work(?:/[^/]+(?:/hand-back)?)?")
# Agent API key exchange. The route authenticates the key itself and never
# accepts a session; no other route accepts an agent API key.
_REGISTRY_TOKEN = "/api/registry/token"
# CI merge reports. The route verifies its repo-scoped registry JWT itself.
_REGISTRY_OBSERVE_MERGE = "/api/registry/observe-merge"
# Release reports, verified the same way as merge reports.
_REGISTRY_OBSERVE_DEPLOY = "/api/registry/observe-deploy"
_TICKET_INTAKE = "/api/registry/ticket-dispatch/intake"
# Each verifies its own registry token, as observe-merge does.
_ROADMAP_FEED = ("/api/registry/roadmap-proof", "/api/registry/roadmap-values")


class LoginRequest(BaseModel):
    username: str
    password: str


class GoogleLoginRequest(BaseModel):
    credential: str = Field(min_length=1, max_length=8192)
    nonce: str = Field(default="", max_length=128)


class UserResponse(BaseModel):
    id: int
    username: str
    is_admin: bool
    theme: str = "dark"
    last_login_at: float = 0


class SetThemeRequest(BaseModel):
    theme: str


class CreateUserRequest(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ResetPasswordRequest(BaseModel):
    new_password: str


def create_auth_router(db: AppDatabase) -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["auth"])

    provider = _provider()
    google = GoogleSettings.load() if provider == "google" else None
    if google is not None:
        start_key_refresh()
    iap = IapSettings.load() if provider == "iap" else None

    def require_password() -> None:
        if provider in {"google", "iap"}:
            raise HTTPException(404)
        if provider != "password":
            raise HTTPException(503, "Sign-in is unavailable")

    def require_google() -> None:
        if provider in {"password", "iap"}:
            raise HTTPException(404)
        if google is None:
            raise HTTPException(503, "Sign-in is unavailable")

    def issue_session(response: Response, user_id: int, *, secure: bool) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            db.create_session(user_id, google=provider == "google"),
            httponly=True,
            samesite="lax",
            secure=secure,
            max_age=SESSION_DURATION,
            path=base_path_from_env() or "/",
        )

    @router.get("/config")
    def config(response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        result = {
            "provider": provider if provider in {"password", "google", "iap"} else "unavailable",
            "configured": provider == "password" or google is not None or iap is not None,
        }
        if google:
            result.update(google_client_id=google.client_id, google_login_url=google.login_url)
        return result

    @router.post("/google/nonce", dependencies=[Depends(require_google)])
    def google_nonce(response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return {"nonce": db.issue_google_nonce(GOOGLE_NONCE_SECONDS)}

    @router.post("/google", dependencies=[Depends(require_google)])
    def google_login(body: GoogleLoginRequest, request: Request, response: Response) -> dict:
        assert google is not None
        response.headers["Cache-Control"] = "no-store"
        token = request.cookies.get(SESSION_COOKIE, "")
        if token.startswith("google.") and db.validate_session(token):
            raise HTTPException(409, "Sign out before starting another session")
        try:
            subject, email, is_admin = google.identity(body.credential, body.nonce)
        except jwt.PyJWKClientConnectionError:
            raise HTTPException(503, "Google sign-in is unavailable") from None
        except (jwt.PyJWTError, ValueError, KeyError, TypeError):
            raise HTTPException(401, "Invalid Google credential") from None
        # Spend the nonce only after the token verifies; each nonce signs in once.
        if not db.consume_google_nonce(body.nonce):
            raise HTTPException(401, "Invalid Google credential")
        user = db.google_user(subject, email, is_admin)
        if user is None:
            raise HTTPException(403, "This email belongs to a different Google account")
        # Require a secure session on public deployments even behind TLS termination.
        issue_session(
            response,
            user.id,
            secure=request.url.scheme == "https"
            or request.url.hostname not in {"localhost", "127.0.0.1", "::1"},
        )
        return {
            "ok": True,
            "user": {
                "id": user.id,
                "username": user.username,
                "is_admin": user.is_admin,
                "theme": user.theme,
            },
        }

    @router.post("/login", dependencies=[Depends(require_password)])
    def login(body: LoginRequest, request: Request, response: Response) -> dict:
        user = db.authenticate(body.username, body.password)
        if not user:
            return JSONResponse(status_code=401, content={"error": "Invalid credentials"})
        db.record_login(user.id)
        # Behind TLS termination uvicorn must trust the proxy's forwarded scheme.
        issue_session(response, user.id, secure=request.url.scheme == "https")
        return {
            "ok": True,
            "user": {
                "id": user.id,
                "username": user.username,
                "is_admin": user.is_admin,
                "theme": user.theme,
            },
        }

    @router.post("/logout")
    def logout(request: Request, response: Response) -> dict:
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            db.delete_session(token)
        base_path = base_path_from_env()
        response.delete_cookie(SESSION_COOKIE, path=base_path or "/")
        if provider == "iap":
            # Only IAP can end an IAP session; the browser follows this URL.
            return {"ok": True, "redirect": base_path + iap_auth.LOGOUT_PATH}
        return {"ok": True}

    @router.get("/me", response_model=UserResponse)
    def me(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user:
            return JSONResponse(status_code=401, content={"error": "Not authenticated"})
        return {
            "id": user.id,
            "username": user.username,
            "is_admin": user.is_admin,
            "theme": user.theme,
        }

    @router.put("/theme")
    def set_theme(body: SetThemeRequest, request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user:
            return JSONResponse(status_code=401, content={"error": "Not authenticated"})
        if body.theme not in ("dark", "light"):
            return JSONResponse(
                status_code=400, content={"error": "Theme must be 'dark' or 'light'"}
            )
        db.set_user_theme(user.id, body.theme)
        return {"ok": True, "theme": body.theme}

    @router.post("/change-password")
    def change_password(body: ChangePasswordRequest, request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user:
            return JSONResponse(status_code=401, content={"error": "Not authenticated"})
        if not body.new_password:
            return JSONResponse(status_code=400, content={"error": "New password cannot be empty"})
        # Re-verify the current password before allowing a change.
        if db.authenticate(user.username, body.current_password) is None:
            return JSONResponse(status_code=400, content={"error": "Current password is incorrect"})
        db.update_password(user.id, body.new_password)
        return {"ok": True}

    # ── User management (admin only) ──

    @router.get("/users", response_model=list[UserResponse])
    def list_users(request: Request) -> list[dict]:
        user = getattr(request.state, "user", None)
        if not user or not user.is_admin:
            return JSONResponse(status_code=403, content={"error": "Admin access required"})
        return [
            {
                "id": u.id,
                "username": u.username,
                "is_admin": u.is_admin,
                "last_login_at": u.last_login_at,
            }
            for u in db.list_users()
        ]

    @router.post("/users", response_model=UserResponse)
    def create_user(body: CreateUserRequest, request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user or not user.is_admin:
            return JSONResponse(status_code=403, content={"error": "Admin access required"})
        try:
            new_user = db.create_user(body.username, body.password, is_admin=body.is_admin)
            return {"id": new_user.id, "username": new_user.username, "is_admin": new_user.is_admin}
        except Exception as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})

    @router.delete("/users/{user_id}")
    def delete_user(user_id: int, request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user or not user.is_admin:
            return JSONResponse(status_code=403, content={"error": "Admin access required"})
        if user_id == user.id:
            return JSONResponse(status_code=400, content={"error": "Cannot delete yourself"})
        removed = next((u.username for u in db.list_users() if u.id == user_id), "")
        if removed:
            # Before the removal: if this fails, the account stays and can be removed again.
            try:
                _record_removed_account(removed)
            except Exception:
                logger.exception("Could not record a removed account")
                return JSONResponse(
                    status_code=503,
                    content={"error": "The account was not removed. Try again shortly."},
                )
        db.delete_user(user_id)
        return {"ok": True}

    @router.post("/users/{user_id}/password")
    def reset_user_password(user_id: int, body: ResetPasswordRequest, request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user or not user.is_admin:
            return JSONResponse(status_code=403, content={"error": "Admin access required"})
        if not body.new_password:
            return JSONResponse(status_code=400, content={"error": "New password cannot be empty"})
        db.update_password(user_id, body.new_password)
        return {"ok": True}

    return router


def _record_removed_account(username: str) -> None:
    """A removed account may not own a workstation as a shared machine's own account."""
    from mira.registry.agent_network import get_network

    get_network().workstations.record_removed_account(username)


def _verified_workstation(token: str) -> str:
    """The workstation an association token was issued for, or ""."""
    from mira.registry import get_registry
    from mira.registry.agent_network import get_network

    if len(token) >= 256 or get_registry() is None:
        return ""
    return get_network().workstations.verified_workstation(token)


class AuthMiddleware:
    def __init__(self, app: ASGIApp, db: AppDatabase) -> None:
        self.app = app
        self.db = db
        self.provider = _provider()
        self.iap = IapSettings.load() if self.provider == "iap" else None
        if self.iap is not None:
            iap_auth.start_key_refresh()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Pass the downstream send through unchanged so protected responses can
        # hold their authorization locks until the server accepts the body.
        if scope["type"] == "http":
            denied = await self._authorize(Request(scope, receive=receive))
            if denied is not None:
                await denied(scope, receive, send)
                return
        await self.app(scope, receive, send)

    async def _authorize(self, request: Request) -> Response | None:
        # Skip auth for public paths and OPTIONS (CORS preflight)
        if request.method == "OPTIONS":
            return None
        if request.url.path in _PUBLIC_PATHS:
            return None
        # Allow the badge SVG for GitHub image embedding
        if _PUBLIC_SVG.fullmatch(request.url.path):
            return None
        # Non-API paths (frontend assets) don't need auth
        if not request.url.path.startswith("/api/"):
            return None
        if (
            request.url.path
            in (
                _REGISTRY_TOKEN,
                _REGISTRY_OBSERVE_MERGE,
                _REGISTRY_OBSERVE_DEPLOY,
                _TICKET_INTAKE,
                *_ROADMAP_FEED,
            )
            and request.method == "POST"
        ):
            return None

        # Review-API bearer tokens reach /api/reviews. Seat-worker bearers
        # reach review work and ticket handoff. Neither opens the dashboard.
        authorization = request.headers.get("authorization", "")
        if authorization[:7].lower() == "bearer ":
            bearer = authorization[7:].strip()
            if _AUTO_REVIEW_WORK.fullmatch(request.url.path):
                from mira.auto_review.routes import worker_authorized

                if not worker_authorized(bearer):
                    return JSONResponse(
                        status_code=401,
                        content={"error": "Invalid auto-review worker token"},
                    )
                request.state.auto_review_worker = True
                return None
            from mira.review_api.tokens import authenticate, transport_allowed

            if not _REVIEW_API.fullmatch(request.url.path):
                return JSONResponse(
                    status_code=401, content={"error": "Bearer tokens are for /api/reviews only"}
                )
            if not transport_allowed(request):
                return JSONResponse(
                    status_code=403, content={"error": "Review API tokens require HTTPS"}
                )
            principal = authenticate(bearer)
            if principal is None:
                return JSONResponse(status_code=401, content={"error": "Invalid review token"})
            request.state.review_principal = principal
            return None

        association = request.headers.get(ASSOCIATION_HEADER, "")
        if association and not authorization and _BOX_REVIEW_WORK.fullmatch(request.url.path):
            from mira.review_api.tokens import transport_allowed

            if not transport_allowed(request):
                return JSONResponse(
                    status_code=403, content={"error": "Workstation tokens require HTTPS"}
                )
            workstation = await asyncio.to_thread(_verified_workstation, association)
            if not workstation:
                return JSONResponse(
                    status_code=401, content={"error": "A live workstation association is required"}
                )
            request.state.review_workstation = workstation
            return None

        if self.provider == "iap":
            return await self._authorize_iap(request)

        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return JSONResponse(status_code=401, content={"error": "Not authenticated"})

        # Password sessions cannot carry access into a Google deployment.
        session_provider = "google" if token.startswith("google.") else "password"
        if self.provider != session_provider:
            return JSONResponse(status_code=401, content={"error": "Sign in again"})

        user = await asyncio.to_thread(self.db.validate_session, token)
        if not user:
            return JSONResponse(status_code=401, content={"error": "Session expired"})

        request.state.user = user
        return None

    async def _authorize_iap(self, request: Request) -> Response | None:
        """Authenticate a dashboard request by its IAP assertion alone.

        Session cookies and IAP's unsigned identity headers are ignored, so a
        request that bypasses IAP, or one from a password or Google session,
        is refused.
        """
        if self.iap is None:
            return JSONResponse(status_code=503, content={"error": "Sign-in is unavailable"})
        # IAP's own header decides alone when any copy has a value, even an invalid one.
        assertion = next(filter(None, request.headers.getlist(iap_auth.ASSERTION_HEADER)), "")
        forwarded = not assertion
        if forwarded:
            assertion = request.headers.get(iap_auth.FORWARDED_ASSERTION_HEADER, "")
        if not assertion:
            return JSONResponse(status_code=401, content={"error": "Not authenticated"})
        try:
            # Reads only the signing keys in memory; a background thread fetches them.
            subject, email, is_admin = self.iap.identity(assertion, forwarded=forwarded)
        except jwt.PyJWKClientConnectionError:
            return JSONResponse(status_code=503, content={"error": "Sign-in is unavailable"})
        except (jwt.PyJWTError, ValueError, KeyError, TypeError):
            return JSONResponse(status_code=401, content={"error": "Invalid IAP assertion"})
        # IAP signs any request that carries its cookie, including one another
        # site started. Another site cannot send this header without a CORS
        # preflight, and the dashboard sends it on every request.
        if (
            request.method not in ("GET", "HEAD")
            and request.headers.get("x-requested-with") != "XMLHttpRequest"
        ):
            return JSONResponse(status_code=403, content={"error": "Cross-site request refused"})
        user = await asyncio.to_thread(self.db.iap_user, subject, email, is_admin)
        if user is None:
            return JSONResponse(
                status_code=403,
                content={"error": "This email belongs to a different Google account"},
            )
        request.state.user = user
        return None
