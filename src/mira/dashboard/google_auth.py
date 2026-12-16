"""Deployment-configured Google ID-token verification for the dashboard."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import jwt

logger = logging.getLogger(__name__)

_KEYS_ENDPOINT = "https://www.googleapis.com/oauth2/v3/certs"
# Used when Google's response carries no usable max-age, and after a failed fetch.
_DEFAULT_REFRESH_SECONDS = 3600
_RETRY_SECONDS = 30
_MAX_AGE = re.compile(r"(?:^|[,\s])max-age=(\d+)", re.IGNORECASE)
_CLIENT_ID = re.compile(r"[0-9]+-[a-zA-Z0-9_-]+[.]apps[.]googleusercontent[.]com")
_DOMAIN = re.compile(r"[a-z0-9-]+(?:[.][a-z0-9-]+)+")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")


def _refresh_seconds(cache_control: str | None) -> float:
    match = _MAX_AGE.search(cache_control or "")
    seconds = int(match.group(1)) if match else 0
    return seconds if seconds > 0 else _DEFAULT_REFRESH_SECONDS


def _fetch_keys(endpoint: str = _KEYS_ENDPOINT) -> tuple[dict[str, jwt.PyJWK], float]:
    with urllib.request.urlopen(endpoint, timeout=8) as response:
        data = json.load(response)
        cache_control = response.headers.get("Cache-Control")
    keys = {key.key_id: key for key in jwt.PyJWKSet.from_dict(data).keys if key.key_id}
    return keys, _refresh_seconds(cache_control)


class GoogleKeys:
    """A Google signing-key set, shared in memory and refreshed off the request path.

    A background thread fetches the key set and refetches when Google's
    Cache-Control expiry passes. Requests only read the current set, so a token
    with an unknown key id is rejected without any network call.
    """

    def __init__(
        self,
        fetch: Callable[[], tuple[dict[str, jwt.PyJWK], float]] = _fetch_keys,
        name: str = "google-signing-keys",
    ) -> None:
        self._fetch = fetch
        self._name = name
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded = threading.Event()
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()

    def stop(self) -> None:
        self._stopped.set()

    def refresh(self) -> float:
        keys, refresh_seconds = self._fetch()
        self._keys = keys
        self._loaded.set()
        return refresh_seconds

    def wait_loaded(self, timeout: float | None = None) -> bool:
        return self._loaded.wait(timeout)

    def _run(self) -> None:
        delay: float = 0
        while not self._stopped.wait(delay):
            try:
                delay = self.refresh()
            except Exception:
                logger.warning("Could not refresh %s", self._name, exc_info=True)
                delay = _RETRY_SECONDS

    def signing_key(self, credential: str) -> jwt.PyJWK:
        if not self._loaded.is_set():
            raise jwt.PyJWKClientConnectionError("Google signing keys are not loaded yet")
        kid = jwt.get_unverified_header(credential).get("kid")
        key = self._keys.get(kid) if isinstance(kid, str) else None
        if key is None:
            raise jwt.PyJWKClientError("Unknown Google signing key")
        return key


_KEYS = GoogleKeys()


def start_key_refresh() -> None:
    _KEYS.start()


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

    def identity(self, credential: str, nonce: str) -> tuple[str, str, bool]:
        """Verify a Google ID token minted for ``nonce``; return (subject, email, admin).

        The caller must still spend ``nonce`` so the token cannot be replayed.
        """
        if jwt.get_unverified_header(credential).get("alg") != "RS256":
            raise ValueError("Invalid Google signature algorithm")
        signing_key = _KEYS.signing_key(credential)
        claims = jwt.decode(
            credential,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.client_id,
            options={"require": ["iss", "exp", "iat", "sub", "nonce"]},
        )
        token_nonce = claims["nonce"]
        if not (
            isinstance(token_nonce, str)
            and nonce
            and hmac.compare_digest(token_nonce.encode(), nonce.encode())
        ):
            raise ValueError("Google credential was not issued for this sign-in")
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject:
            raise ValueError("Missing Google subject")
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
        return subject, email, email in self.admins
