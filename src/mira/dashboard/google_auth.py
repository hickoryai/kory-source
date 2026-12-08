"""Deployment-configured Google OpenID Connect for the dashboard."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import HTTPException, Request

_CALLBACK = "/api/auth/google/callback"
_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_KEYS_ENDPOINT = "https://www.googleapis.com/oauth2/v3/certs"
_METADATA = "http://metadata.google.internal/computeMetadata/v1"
_CLIENT_ID = re.compile(r"[0-9]+-[a-zA-Z0-9_-]+[.]apps[.]googleusercontent[.]com")
_DOMAIN = re.compile(r"[a-z0-9-]+(?:[.][a-z0-9-]+)+")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_FLOW_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")


def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def _values(name: str) -> frozenset[str]:
    return frozenset(value.strip().lower() for value in _setting(name).split(",") if value.strip())


def _origins() -> dict[str, str]:
    origins: dict[str, str] = {}
    for value in _setting("AUTH_PUBLIC_BASE_URLS").split(","):
        value = value.strip().rstrip("/")
        if not value:
            continue
        origin = urlsplit(value)
        port = origin.port  # Raises for an invalid port.
        if (
            not origin.hostname
            or origin.username is not None
            or origin.path
            or origin.query
            or origin.fragment
            or not re.fullmatch(r"[a-zA-Z0-9.\-:\[\]]+", origin.netloc)
            or port == 0
            or origin.scheme != "https"
            and not (
                origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            raise ValueError("Invalid public base URL")
        host = origin.netloc.lower()
        base = f"{origin.scheme}://{host}"
        if host in origins and origins[host] != base:
            raise ValueError("Conflicting public base URLs")
        origins[host] = base
    return origins


def _secret_manager_value(secret_id: str) -> str:
    # The runtime identity fetches the current version. Configuration contains
    # only a secret ID (or a full resource name for cross-project deployments).
    metadata_headers = {"Metadata-Flavor": "Google"}
    with httpx.Client(timeout=3, trust_env=False) as client:
        if re.fullmatch(r"[a-zA-Z0-9_-]+", secret_id):
            project = _setting("GOOGLE_CLOUD_PROJECT")
            if not project:
                response = client.get(f"{_METADATA}/project/project-id", headers=metadata_headers)
                response.raise_for_status()
                project = response.text.strip()
            secret_id = f"projects/{project}/secrets/{secret_id}"
        if not re.fullmatch(r"projects/[a-zA-Z0-9_-]+/secrets/[a-zA-Z0-9_-]+", secret_id):
            raise ValueError("Invalid Secret Manager resource")
        response = client.get(
            f"{_METADATA}/instance/service-accounts/default/token", headers=metadata_headers
        )
        response.raise_for_status()
        token = response.json()["access_token"]
        response = client.get(
            f"https://secretmanager.googleapis.com/v1/{secret_id}/versions/latest:access",
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return base64.b64decode(response.json()["payload"]["data"], validate=True).decode().strip()


@dataclass(frozen=True)
class GoogleSettings:
    client_id: str
    domains: frozenset[str]
    emails: frozenset[str]
    admins: frozenset[str]
    origins: dict[str, str]
    secret_id: str

    @classmethod
    def load(cls) -> GoogleSettings | None:
        try:
            origins = _origins()
        except ValueError:
            return None
        client_id = _setting("AUTH_GOOGLE_CLIENT_ID")
        secret_id = _setting("AUTH_GOOGLE_CLIENT_SECRET_SECRET_ID")
        domains = _values("AUTH_GOOGLE_ALLOWED_DOMAINS")
        emails = _values("AUTH_GOOGLE_ALLOWED_EMAILS")
        admins = _values("AUTH_ADMIN_EMAILS")
        if not (
            _CLIENT_ID.fullmatch(client_id)
            and origins
            and (domains or emails)
            and all(_DOMAIN.fullmatch(domain) for domain in domains)
            and all(_EMAIL.fullmatch(email) for email in emails | admins)
            and (_setting("AUTH_GOOGLE_CLIENT_SECRET") or secret_id)
        ):
            return None
        return cls(client_id, domains, emails, admins, origins, secret_id)

    def client_secret(self) -> str:
        try:
            value = _setting("AUTH_GOOGLE_CLIENT_SECRET") or _secret_manager_value(self.secret_id)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            value = ""
        if not value:
            raise HTTPException(503, "Sign-in is unavailable")
        return value

    def origin(self, request: Request) -> str:
        origin = self.origins.get(request.headers.get("host", "").lower())
        if not origin:
            raise HTTPException(400, "Sign-in is unavailable on this host")
        return origin

    def authorization_url(self, origin: str, flow: GoogleFlow) -> str:
        challenge = hashlib.sha256(flow.verifier.encode()).digest()
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": origin + _CALLBACK,
                "response_type": "code",
                "scope": "openid email",
                "state": flow.state,
                "nonce": flow.nonce,
                "code_challenge": base64.urlsafe_b64encode(challenge).decode().rstrip("="),
                "code_challenge_method": "S256",
            }
        )

    def identity(
        self, origin: str, code: str, flow: GoogleFlow, client_secret: str
    ) -> tuple[str, str, bool]:
        with httpx.Client(timeout=8) as client:
            response = client.post(
                _TOKEN_ENDPOINT,
                data={
                    "code": code,
                    "client_id": self.client_id,
                    "client_secret": client_secret,
                    "redirect_uri": origin + _CALLBACK,
                    "grant_type": "authorization_code",
                    "code_verifier": flow.verifier,
                },
            )
            response.raise_for_status()
            token = response.json()["id_token"]
            response = client.get(_KEYS_ENDPOINT)
            response.raise_for_status()
        kid = jwt.get_unverified_header(token).get("kid")
        keys = jwt.PyJWKSet.from_dict(response.json()).keys
        signing_key = next((key for key in keys if kid and key.key_id == kid), None)
        if signing_key is None:
            raise ValueError("Unknown Google signing key")
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.client_id,
            options={"require": ["iss", "sub", "exp", "iat", "nonce"]},
        )
        if claims["iss"] not in {"https://accounts.google.com", "accounts.google.com"}:
            raise ValueError("Invalid Google issuer")
        if claims["nonce"] != flow.nonce or claims.get("azp", self.client_id) != self.client_id:
            raise ValueError("Invalid Google token binding")
        email = claims.get("email")
        domain = claims.get("hd")
        subject = claims["sub"]
        if (
            claims.get("email_verified") is not True
            or not isinstance(email, str)
            or not email
            or not isinstance(subject, str)
            or not subject
            or len(subject) > 255
        ):
            raise ValueError("Missing verified Google identity")
        email = email.lower()
        if email not in self.emails and (
            not isinstance(domain, str) or domain.lower() not in self.domains
        ):
            raise ValueError("Google identity is outside the deployment allowlist")
        return subject, email, email in self.admins


@dataclass(frozen=True)
class GoogleFlow:
    state: str
    nonce: str
    verifier: str

    @classmethod
    def new(cls) -> GoogleFlow:
        return cls(secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(32))

    @classmethod
    def read(cls, cookie: str, request_state: str) -> GoogleFlow | None:
        values = cookie.split(".")
        if len(values) != 3 or not all(_FLOW_VALUE.fullmatch(value) for value in values):
            return None
        if not _FLOW_VALUE.fullmatch(request_state) or not secrets.compare_digest(
            values[0], request_state
        ):
            return None
        return cls(*values)

    def cookie_value(self) -> str:
        return f"{self.state}.{self.nonce}.{self.verifier}"

    @staticmethod
    def cookie_name(secure: bool) -> str:
        return "__Host-mira_google_flow" if secure else "mira_google_flow"
