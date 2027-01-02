"""Google Identity-Aware Proxy (IAP) assertion verification for the dashboard.

IAP signs every request it forwards with an ES256 JWT in the
``x-goog-iap-jwt-assertion`` header. Kory Source verifies that assertion on each
dashboard API request against Google's rotating IAP key set and the deployment's
configured audiences. No cookie or unsigned header is ever accepted in its place.
A trusted proxy forwards the assertion it received in
``x-kory-source-iap-assertion``, because Google's front ends remove the standard
header from requests that did not pass through IAP.
An assertion for an audience other than the deployment's own is accepted only for
a person from a configured Google Workspace domain.
"""

from __future__ import annotations

import functools
import logging
import os
import re
from dataclasses import dataclass

import jwt

from mira.dashboard.google_auth import GoogleKeys, _fetch_keys

logger = logging.getLogger(__name__)

ASSERTION_HEADER = "x-goog-iap-jwt-assertion"
# The same signed assertion, forwarded by a proxy behind a listed audience.
FORWARDED_ASSERTION_HEADER = "x-kory-source-iap-assertion"
ISSUER = "https://cloud.google.com/iap"
# IAP's documented sign-out: it clears this site's IAP login cookie only, so the
# next visit returns to Google's account picker. Other sites and the Google
# account stay signed in.
LOGOUT_PATH = "/?gcp-iap-mode=CLEAR_LOGIN_COOKIE"
_KEYS_ENDPOINT = "https://www.gstatic.com/iap/verify/public_key-jwk"
# A Google account's subject is "accounts.google.com:" followed by the same
# numeric Google account ID that Google Sign-In reports as ``sub``. Other
# identity sources, such as Identity Platform, are refused.
_GOOGLE_SUBJECT = re.compile(r"accounts[.]google[.]com:([0-9]+)")
# Backend service, App Engine and Cloud Run audiences all start this way.
_AUDIENCE = re.compile(r"/projects/[0-9]+/[A-Za-z0-9._:/-]+")
_EMAIL = re.compile(r"[^@\s:]+@[^@\s]+")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?[.])+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
# Every Google service account's email address ends this way.
_SERVICE_ACCOUNT_SUFFIX = ".gserviceaccount.com"
# Google's allowance for clock differences when checking ``iat`` and ``exp``.
_CLOCK_SKEW_SECONDS = 30

_KEYS = GoogleKeys(functools.partial(_fetch_keys, _KEYS_ENDPOINT), name="iap-signing-keys")


def start_key_refresh() -> None:
    _KEYS.start()


def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


@dataclass(frozen=True)
class IapSettings:
    audience: str
    admins: frozenset[str]
    # Further audiences this deployment trusts, such as a proxy that forwards
    # the assertion its own IAP backend issued.
    extra_audiences: tuple[str, ...] = ()
    # Workspace domains whose people an extra audience admits. Empty admits nobody.
    extra_audience_domains: frozenset[str] = frozenset()

    @classmethod
    def load(cls) -> IapSettings | None:
        audience = _setting("AUTH_IAP_AUDIENCE")
        extra_audiences = tuple(
            value.strip()
            for value in _setting("AUTH_IAP_EXTRA_AUDIENCES").split(",")
            if value.strip()
        )
        admins = frozenset(
            value.strip().lower()
            for value in _setting("AUTH_ADMIN_EMAILS").split(",")
            if value.strip()
        )
        domains = frozenset(
            value.strip().lower()
            for value in _setting("AUTH_IAP_EXTRA_AUDIENCE_DOMAINS").split(",")
            if value.strip()
        )
        if _setting("AUTH_IAP_ALLOWED_DOMAINS"):
            # IAP's access policy decides who reaches the dashboard. A domain
            # list here would look like a second gate while restricting nothing,
            # so refuse to start rather than imply it.
            logger.error("AUTH_IAP_ALLOWED_DOMAINS is not supported; grant access in IAP instead")
            return None
        # One malformed entry closes sign-in rather than being skipped.
        if not (
            all(_AUDIENCE.fullmatch(a) for a in (audience, *extra_audiences))
            and all(_EMAIL.fullmatch(a) for a in admins)
            and all(_DOMAIN.fullmatch(d) for d in domains)
        ):
            return None
        return cls(audience, admins, extra_audiences, domains)

    def identity(self, assertion: str, *, forwarded: bool = False) -> tuple[str, str, bool]:
        """Verify an IAP assertion; return (Google account ID, email, admin).

        A ``forwarded`` assertion must be for an extra audience and a listed person.
        """
        if jwt.get_unverified_header(assertion).get("alg") != "ES256":
            raise ValueError("Invalid IAP signature algorithm")
        signing_key = _KEYS.signing_key(assertion)
        claims = jwt.decode(
            assertion,
            signing_key.key,
            algorithms=["ES256"],
            audience=[self.audience, *self.extra_audiences],
            issuer=ISSUER,
            options={"require": ["iss", "aud", "exp", "iat", "sub", "email"]},
            leeway=_CLOCK_SKEW_SECONDS,
        )
        subject = claims["sub"]
        match = _GOOGLE_SUBJECT.fullmatch(subject) if isinstance(subject, str) else None
        if match is None:
            raise ValueError("IAP identity is not a Google account")
        email = claims["email"]
        if not isinstance(email, str) or not _EMAIL.fullmatch(email):
            raise ValueError("Invalid IAP email")
        email = email.lower()
        audience = claims["aud"]
        # A proxy never receives the deployment's own audience, listed twice or not.
        if forwarded and self.audience in (audience if isinstance(audience, list) else [audience]):
            raise ValueError("The deployment audience cannot be forwarded")
        # Only the deployment's own audience, exactly, skips the person check.
        if audience != self.audience:
            self._require_listed_person(email, claims.get("hd"))
        return match.group(1), email, email in self.admins

    def _require_listed_person(self, email: str, hosted_domain: object) -> None:
        """Refuse all but a person whose account and address are in a listed domain."""
        if email.endswith(_SERVICE_ACCOUNT_SUFFIX):
            raise ValueError("A service account cannot use an extra IAP audience")
        if not (
            isinstance(hosted_domain, str)
            and hosted_domain.lower() in self.extra_audience_domains
            and email.rpartition("@")[2] in self.extra_audience_domains
        ):
            raise ValueError("IAP identity is not in an extra audience domain")
