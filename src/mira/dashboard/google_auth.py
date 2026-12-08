"""Deployment-configured Google ID-token verification for the dashboard."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import jwt

_KEYS_ENDPOINT = "https://www.googleapis.com/oauth2/v3/certs"
_CLIENT_ID = re.compile(r"[0-9]+-[a-zA-Z0-9_-]+[.]apps[.]googleusercontent[.]com")
_DOMAIN = re.compile(r"[a-z0-9-]+(?:[.][a-z0-9-]+)+")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_KEYS = jwt.PyJWKClient(_KEYS_ENDPOINT, timeout=8)


def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def _values(name: str) -> frozenset[str]:
    return frozenset(value.strip().lower() for value in _setting(name).split(",") if value.strip())


@dataclass(frozen=True)
class GoogleSettings:
    client_id: str
    login_url: str
    domains: frozenset[str]
    emails: frozenset[str]
    admins: frozenset[str]

    @classmethod
    def load(cls) -> GoogleSettings | None:
        client_id = _setting("AUTH_GOOGLE_CLIENT_ID")
        login_url = _setting("AUTH_GOOGLE_LOGIN_URL")
        if login_url:
            try:
                target = urlsplit(login_url)
                if (
                    target.scheme != "https"
                    or not target.hostname
                    or target.username is not None
                    or target.fragment
                    or target.port == 0
                    or any(character.isspace() or character == "\\" for character in login_url)
                ):
                    return None
            except ValueError:
                return None

        domains = _values("AUTH_GOOGLE_ALLOWED_DOMAINS")
        emails = _values("AUTH_GOOGLE_ALLOWED_EMAILS")
        admins = _values("AUTH_ADMIN_EMAILS")
        if not (
            _CLIENT_ID.fullmatch(client_id)
            and (domains or emails)
            and all(_DOMAIN.fullmatch(domain) for domain in domains)
            and all(_EMAIL.fullmatch(email) for email in emails | admins)
        ):
            return None
        return cls(client_id, login_url, domains, emails, admins)

    def identity(self, credential: str) -> tuple[str, bool]:
        if jwt.get_unverified_header(credential).get("alg") != "RS256":
            raise ValueError("Invalid Google signature algorithm")
        signing_key = _KEYS.get_signing_key_from_jwt(credential)
        claims = jwt.decode(
            credential,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.client_id,
            options={"require": ["iss", "exp"]},
        )
        if claims["iss"] not in ("https://accounts.google.com", "accounts.google.com"):
            raise ValueError("Invalid Google issuer")
        if claims.get("azp", self.client_id) != self.client_id:
            raise ValueError("Invalid Google authorized party")
        email = claims.get("email")
        if claims.get("email_verified") is not True or not isinstance(email, str):
            raise ValueError("Missing verified Google email")
        email = email.lower()
        if not _EMAIL.fullmatch(email):
            raise ValueError("Invalid Google email")
        domain = claims.get("hd")
        email_domain = email.rsplit("@", 1)[1]
        if email not in self.emails and (
            not isinstance(domain, str)
            or domain.lower() not in self.domains
            or email_domain not in self.domains
        ):
            raise ValueError("Google identity is outside the deployment allowlist")
        return email, email in self.admins
