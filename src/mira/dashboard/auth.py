"""Authentication routes and middleware for the dashboard API."""

from __future__ import annotations

import logging
import os
import re

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from mira.dashboard.db import SESSION_DURATION, AppDatabase
from mira.dashboard.google_auth import GoogleFlow, GoogleSettings

logger = logging.getLogger(__name__)


def _provider() -> str:
    return os.environ.get("AUTH_PROVIDER", "password").strip().lower()


SESSION_COOKIE = "mira_session"

# Routes that don't require auth
_PUBLIC_PATHS = {
    "/api/auth/config",
    "/api/auth/login",
    "/api/auth/google/start",
    "/api/auth/google/callback",
    "/docs",
    "/openapi.json",
    "/redoc",
}
# The badge SVG must be public so GitHub can embed it as an image
_PUBLIC_SVG = re.compile(r"/api/repos/[^/]+/[^/]+/blast-radius\.svg")
_REVIEW_API = re.compile(r"/api/reviews(?:/[^/]+(?:/report|/work/[^/]+)?)?")
# Seat-worker bearer. It does not authenticate any other dashboard route.
_AUTO_REVIEW_WORK = re.compile(r"/api/auto-review/work(?:/[^/]+)?")


class LoginRequest(BaseModel):
    username: str
    password: str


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

    def require_password() -> None:
        if provider == "google":
            raise HTTPException(404)
        if provider != "password":
            raise HTTPException(503, "Sign-in is unavailable")

    def google_origin(request: Request) -> tuple[GoogleSettings, str]:
        if provider == "password":
            raise HTTPException(404)
        if google is None:
            raise HTTPException(503, "Sign-in is unavailable")
        return google, google.origin(request)

    def issue_session(response: Response, user_id: int, *, secure: bool) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            db.create_session(user_id, google=provider == "google"),
            httponly=True,
            samesite="lax",
            secure=secure,
            max_age=SESSION_DURATION,
        )

    @router.get("/config")
    def config(request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        configured = provider == "password"
        if google:
            try:
                google.origin(request)
                google.client_secret()
                configured = True
            except HTTPException:
                pass
        return {
            "provider": provider if provider in {"password", "google", "iap"} else "unavailable",
            "configured": configured,
        }

    @router.get("/google/start")
    def google_start(request: Request) -> Response:
        settings, origin = google_origin(request)
        settings.client_secret()
        secure = origin.startswith("https://")
        flow = GoogleFlow.new()
        response = RedirectResponse(
            settings.authorization_url(origin, flow),
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
        response.set_cookie(
            flow.cookie_name(secure),
            flow.cookie_value(),
            httponly=True,
            samesite="lax",
            secure=secure,
            max_age=600,
        )
        return response

    @router.get("/google/callback")
    def google_callback(request: Request, code: str = "", state: str = "") -> Response:
        settings, origin = google_origin(request)
        secure = origin.startswith("https://")
        cookie_name = GoogleFlow.cookie_name(secure)
        flow = GoogleFlow.read(request.cookies.get(cookie_name, ""), state)
        response = RedirectResponse(
            "/login?google=failed",
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )
        response.delete_cookie(cookie_name, secure=secure, httponly=True, samesite="lax")
        if not flow or not code:
            return response
        client_secret = settings.client_secret()
        try:
            subject, email, is_admin = settings.identity(origin, code, flow, client_secret)
        except (httpx.HTTPError, jwt.PyJWTError, ValueError, KeyError, TypeError):
            return response

        user = db.google_user(subject, email, is_admin)
        if user is not None:
            issue_session(response, user.id, secure=secure)
            response.headers["Location"] = "/"
        return response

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
        response.delete_cookie(SESSION_COOKIE)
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


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, db: AppDatabase) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self.db = db
        self.provider = _provider()

    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        # Skip auth for public paths and OPTIONS (CORS preflight)
        if request.method == "OPTIONS":
            return await call_next(request)
        if request.url.path in _PUBLIC_PATHS:
            return await call_next(request)
        # Allow the badge SVG for GitHub image embedding
        if _PUBLIC_SVG.fullmatch(request.url.path):
            return await call_next(request)
        # Non-API paths (frontend assets) don't need auth
        if not request.url.path.startswith("/api/"):
            return await call_next(request)

        # Review-API bearer tokens reach /api/reviews only. The seat worker
        # bearer reaches /api/auto-review/work only. Neither opens the dashboard.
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
                return await call_next(request)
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
            return await call_next(request)

        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return JSONResponse(status_code=401, content={"error": "Not authenticated"})

        # Password sessions cannot carry access into a Google deployment.
        session_provider = "google" if token.startswith("google.") else "password"
        if self.provider != session_provider:
            return JSONResponse(status_code=401, content={"error": "Sign in again"})

        user = self.db.validate_session(token)
        if not user:
            return JSONResponse(status_code=401, content={"error": "Session expired"})

        request.state.user = user
        return await call_next(request)
