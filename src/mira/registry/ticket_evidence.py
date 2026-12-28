"""Read-only Linear and GitHub evidence for ticket dispatch.

Ticket dispatch asks two outside systems what is true now, and never writes to
either:

- Linear (``LINEAR_SYNC_API_KEY``, through ``LinearClient``, which refuses any
  GraphQL mutation): whether an issue still exists under the same stable id, in
  the configured organization and team, open (not archived, trashed, completed,
  canceled or a duplicate), whether it carries the exact ``agent`` label, and
  which GitHub pull requests are attached to it.
- GitHub (the token saved in Settings, else ``KORY_SOURCE_TICKET_GITHUB_TOKEN``,
  through ``GitHubReadClient``, which sends only GET requests): whether a repository already has an open pull
  request for the issue, and the state of one pull request for merge and stall
  checks.

Every answer fails closed. When a call fails, a page is missing, or a field is
not what the API documents, ``EvidenceUnavailable`` is raised and the caller
decides nothing from it. Its message never carries remote text: no response
body, GraphQL message, title or description. Remote strings are only compared
or parsed into a fixed shape (an identifier, a pull request number); they are
never returned as text for an agent to read. Pull request titles and bodies are
searched for the issue identifier and then dropped.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from mira.registry import ticket_github_token
from mira.registry.github_history import API as GITHUB_API
from mira.registry.github_history import GitHubError, GitHubReadClient
from mira.registry.imports import ReadOnlyViolation
from mira.registry.linear import (
    DEFAULT_ENDPOINT as LINEAR_ENDPOINT,
)
from mira.registry.linear import (
    LinearClient,
    LinearError,
    LinearGraphQLError,
    _not_found,
)

logger = logging.getLogger(__name__)

LINEAR_KEY_ENV = "LINEAR_SYNC_API_KEY"
LINEAR_ENDPOINT_ENV = "LINEAR_SYNC_ENDPOINT"
# The one label that makes an issue eligible for dispatch: exact, case-sensitive.
AGENT_LABEL = "agent"
GITHUB_WEB = "https://github.com"
TIMEOUT_SECONDS = 15.0
# Dispatch runs while a person or a loop waits, so a retry's backoff (or a
# server's Retry-After) waits at most this long a try.
RETRY_WAIT_CAP_SECONDS = 5.0
LINEAR_PAGE = 50
GITHUB_PAGE = 100
# More pages than this is not a ticket: something is wrong, so the answer is "unknown".
MAX_LINEAR_PAGES = 20
MAX_GITHUB_PAGES = 50
# Linear workflow state types that mean the issue is finished.
CLOSED_STATES = frozenset({"completed", "canceled", "duplicate"})
OPEN_STATES = frozenset({"triage", "backlog", "unstarted", "started"})
MERGEABLE_STATES = frozenset(
    {"behind", "blocked", "clean", "dirty", "draft", "has_hooks", "unknown", "unstable"}
)

_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})"
_REPOSITORY = re.compile(rf"^({_NAME})/({_NAME})$")
_PR_URL = re.compile(
    rf"^https://github\.com/({_NAME})/({_NAME})/pull/([1-9][0-9]{{0,9}})(?:[/?#].*)?$",
    re.IGNORECASE,
)
_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,19}-[1-9][0-9]{0,9}$")
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

# The issue, its organization, and the first page of its labels and attachments.
ISSUE_QUERY = """
query TicketEvidenceIssue($id: String!, $first: Int!) {
  organization { id }
  issue(id: $id) {
    id identifier url archivedAt trashed completedAt canceledAt
    team { id }
    state { type }
    labels(first: $first) {
      pageInfo { hasNextPage endCursor }
      nodes { name isGroup }
    }
    attachments(first: $first) {
      pageInfo { hasNextPage endCursor }
      nodes { url createdAt }
    }
  }
}
"""

ISSUE_LABELS_QUERY = """
query TicketEvidenceLabels($id: String!, $after: String, $first: Int!) {
  issue(id: $id) {
    id
    labels(first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { name isGroup }
    }
  }
}
"""

ISSUE_ATTACHMENTS_QUERY = """
query TicketEvidenceAttachments($id: String!, $after: String, $first: Int!) {
  issue(id: $id) {
    id
    attachments(first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { url createdAt }
    }
  }
}
"""

# Every GraphQL document this module sends; tests validate each against Linear's schema.
QUERIES = (ISSUE_QUERY, ISSUE_LABELS_QUERY, ISSUE_ATTACHMENTS_QUERY)


class EvidenceUnavailable(RuntimeError):
    """The evidence could not be read completely; decide nothing from it."""


# ── pull request URLs ──────────────────────────────────────────────────


def _repository(repository: str) -> tuple[str, str]:
    match = _REPOSITORY.match(repository or "") if isinstance(repository, str) else None
    if not match or match.group(2).endswith(".git"):
        raise EvidenceUnavailable("the repository is not an owner/name pair")
    return match.group(1), match.group(2)


def _same(a: str, b: str) -> bool:
    return a.lower() == b.lower()


def _number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def pr_url(repository: str, number: int) -> str:
    """The canonical GitHub URL of pull request ``number`` in ``repository``.

    "" when there is none: ``number`` is 0 (no pull request yet) or either value
    is malformed.
    """
    try:
        owner, name = _repository(repository)
    except EvidenceUnavailable:
        return ""
    if not _number(number):
        return ""
    return f"{GITHUB_WEB}/{owner}/{name}/pull/{number}"


def _parse_pr(url: Any) -> tuple[str, str, int] | None:
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return None
    match = _PR_URL.match(url)
    if not match or match.group(2).lower().endswith(".git"):
        return None
    return match.group(1), match.group(2), int(match.group(3))


def pr_number(repository: str, url: str) -> int:
    """The pull request number ``url`` names in ``repository``; 0 for anything else."""
    try:
        owner, name = _repository(repository)
    except EvidenceUnavailable:
        return 0
    parsed = _parse_pr(url)
    if parsed is None or not (_same(parsed[0], owner) and _same(parsed[1], name)):
        return 0
    return parsed[2]


def _canonical_pr(url: Any) -> str:
    parsed = _parse_pr(url)
    if parsed is None:
        return ""
    return f"{GITHUB_WEB}/{parsed[0]}/{parsed[1]}/pull/{parsed[2]}"


def _references(identifier: str) -> re.Pattern[str]:
    """Matches ``identifier`` as a whole reference: ``ABC-12`` but not ``XABC-12`` or ``ABC-123``."""
    team, number = identifier.split("-", 1)
    return re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(team)}-{re.escape(number)}(?![0-9])", re.IGNORECASE
    )


# ── the evidence ───────────────────────────────────────────────────────


class TicketEvidence:
    """Live, read-only evidence about one Linear issue and its GitHub pull requests.

    Clients are built on first use unless given, from the environment and the
    GitHub token saved in Settings, so a deployment without a GitHub token can still read Linear. ``close`` closes the
    HTTP clients this object opened, never ones passed in.
    """

    def __init__(
        self,
        *,
        linear: LinearClient | None = None,
        github: GitHubReadClient | None = None,
        environ: dict[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._linear = linear
        self._github = github
        # Set only for a client this object opened.
        self._github_http: httpx.Client | None = None
        self._github_token = ""
        self._environ = os.environ if environ is None else environ
        self._sleep = lambda seconds: sleep(min(max(seconds, 0.0), RETRY_WAIT_CAP_SECONDS))
        self._owned: list[httpx.Client] = []
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> TicketEvidence:
        return cls()

    def close(self) -> None:
        with self._lock:
            owned, self._owned = self._owned, []
            if owned:
                self._linear = None
                self._github = None
                self._github_http = None
        for http in owned:
            http.close()

    def __enter__(self) -> TicketEvidence:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # clients

    def _linear_client(self) -> LinearClient:
        with self._lock:
            if self._linear is None:
                key = self._environ.get(LINEAR_KEY_ENV, "")
                if not key:
                    raise EvidenceUnavailable(f"{LINEAR_KEY_ENV} is not set")
                http = httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)
                self._owned.append(http)
                self._linear = LinearClient(
                    key,
                    endpoint=self._environ.get(LINEAR_ENDPOINT_ENV, "") or LINEAR_ENDPOINT,
                    http=http,
                    sleep=self._sleep,
                )
            return self._linear

    def _github_client(self) -> GitHubReadClient:
        with self._lock:
            if self._github is not None and self._github_http is None:
                return self._github  # The caller's own client.
            # Asked again for each request, so a replaced token is never sent again.
            try:
                token = ticket_github_token.resolve(self._environ)
            except ticket_github_token.TokenUnavailable as exc:
                raise EvidenceUnavailable(str(exc)) from None
            if self._github is None or token != self._github_token:
                if self._github_http is None:
                    self._github_http = httpx.Client(
                        timeout=TIMEOUT_SECONDS, follow_redirects=False
                    )
                    self._owned.append(self._github_http)
                self._github = GitHubReadClient(
                    token, base=GITHUB_API, http=self._github_http, sleep=self._sleep
                )
                self._github_token = token
            return self._github

    # Linear

    def _query(self, document: str, variables: dict) -> dict:
        try:
            data = self._linear_client().query(document, variables)
        except LinearGraphQLError:
            raise
        except (
            LinearError,
            ReadOnlyViolation,
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            logger.warning("ticket evidence: Linear read failed (%s)", type(exc).__name__)
            raise EvidenceUnavailable("Linear did not answer") from None
        if not isinstance(data, dict):
            raise EvidenceUnavailable("Linear answered without data")
        return data

    def issue(
        self, issue_id: str, organization: str, team_id: str, *, include_closed: bool = False
    ) -> dict | None:
        """The live issue, or None when it is gone, moved, or finished.

        None: Linear holds no issue ``issue_id`` under that exact id; it is in
        another team; or it is archived, trashed, completed, canceled or a
        duplicate. Otherwise ``{"id", "identifier", "url", "eligible", "pr",
        "prs"}``: ``eligible`` is True only while the issue carries the label
        named exactly ``agent``; ``prs`` lists the canonical GitHub pull request
        URLs attached to it, newest first, and ``pr`` is the first of them or "".
        Attachments are returned even when the issue is no longer eligible, so a
        dispatched ticket keeps its pull request. Pass include_closed to read
        attachments on finished issues without making them eligible.

        Raises ``EvidenceUnavailable`` when the Linear key belongs to another
        organization, or when any part of the answer is missing or malformed.
        """
        for value in (issue_id, organization, team_id):
            if not isinstance(value, str) or not value or value != value.strip():
                raise EvidenceUnavailable("issue, organization and team ids are required")
        try:
            data = self._query(ISSUE_QUERY, {"id": issue_id, "first": LINEAR_PAGE})
        except LinearGraphQLError as exc:
            if _not_found(exc):
                return None
            logger.warning("ticket evidence: Linear refused the issue query")
            raise EvidenceUnavailable("Linear refused the issue query") from None
        org = data.get("organization")
        if not isinstance(org, dict) or not isinstance(org.get("id"), str):
            raise EvidenceUnavailable("Linear did not name its organization")
        if org["id"] != organization:
            raise EvidenceUnavailable("the Linear key belongs to another organization")
        node = data.get("issue")
        if node is None:
            return None
        if not isinstance(node, dict):
            raise EvidenceUnavailable("Linear answered with a malformed issue")
        if node.get("id") != issue_id:
            # Linear also resolves identifiers like ``ABC-12``; only the stable id counts.
            return None
        team = node.get("team")
        state = node.get("state")
        if not isinstance(team, dict) or not isinstance(team.get("id"), str):
            raise EvidenceUnavailable("Linear did not name the issue's team")
        if not isinstance(state, dict) or state.get("type") not in OPEN_STATES | CLOSED_STATES:
            raise EvidenceUnavailable("Linear did not give the issue's state")
        if node.get("trashed") not in (None, True, False):
            raise EvidenceUnavailable("Linear gave a malformed trashed flag")
        if team["id"] != team_id:
            return None
        if node.get("archivedAt") or node.get("trashed"):
            return None
        closed = node.get("completedAt") or node.get("canceledAt") or state["type"] in CLOSED_STATES
        if closed and not include_closed:
            return None
        identifier = node.get("identifier")
        url = node.get("url")
        if not isinstance(identifier, str) or not _IDENTIFIER.match(identifier):
            raise EvidenceUnavailable("Linear gave a malformed identifier")
        if not isinstance(url, str) or not url.startswith("https://") or len(url) > 2048:
            raise EvidenceUnavailable("Linear gave a malformed issue URL")
        if any(c.isspace() for c in url):
            raise EvidenceUnavailable("Linear gave a malformed issue URL")
        labels = self._rest(issue_id, node, "labels", ISSUE_LABELS_QUERY)
        attachments = self._rest(issue_id, node, "attachments", ISSUE_ATTACHMENTS_QUERY)
        eligible = not closed and any(
            isinstance(label, dict)
            and label.get("name") == AGENT_LABEL
            and label.get("isGroup") is not True
            for label in labels
        )
        prs = _attached_prs(attachments)
        return {
            "id": issue_id,
            "identifier": identifier,
            "url": url,
            "eligible": eligible,
            "pr": prs[0] if prs else "",
            "prs": prs,
        }

    def _rest(self, issue_id: str, node: dict, field: str, document: str) -> list:
        """Every node of the issue's ``field`` connection, paging past the first."""
        conn = node.get(field)
        nodes: list = []
        seen: set[str] = set()
        for _ in range(MAX_LINEAR_PAGES):
            if not isinstance(conn, dict):
                raise EvidenceUnavailable(f"Linear gave malformed issue {field}")
            page = conn.get("nodes")
            info = conn.get("pageInfo")
            if not isinstance(page, list) or not isinstance(info, dict):
                raise EvidenceUnavailable(f"Linear gave malformed issue {field}")
            nodes.extend(page)
            if info.get("hasNextPage") is False:
                return nodes
            cursor = info.get("endCursor")
            if info.get("hasNextPage") is not True or not isinstance(cursor, str) or not cursor:
                raise EvidenceUnavailable(f"Linear gave malformed issue {field} paging")
            if cursor in seen:
                raise EvidenceUnavailable(f"Linear repeated an issue {field} page")
            seen.add(cursor)
            try:
                data = self._query(
                    document, {"id": issue_id, "after": cursor, "first": LINEAR_PAGE}
                )
            except LinearGraphQLError:
                raise EvidenceUnavailable(f"Linear refused the issue {field} query") from None
            again = data.get("issue")
            if not isinstance(again, dict) or again.get("id") != issue_id:
                raise EvidenceUnavailable(f"Linear lost the issue while paging {field}")
            conn = again.get(field)
        raise EvidenceUnavailable(f"the issue has more {field} than this check reads")

    # GitHub

    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        try:
            return self._github_client().request("GET", path, params)
        except (GitHubError, ReadOnlyViolation, httpx.HTTPError) as exc:
            logger.warning("ticket evidence: GitHub read failed (%s)", type(exc).__name__)
            raise EvidenceUnavailable("GitHub did not answer") from None

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            raise EvidenceUnavailable("GitHub answered with malformed JSON") from None

    def existing_pr(self, repository: str, ticket: dict) -> str:
        """The canonical URL of the pull request already doing ``ticket`` in ``repository``.

        A pull request of this repository attached to the ticket in Linear is
        taken first, newest first, without a GitHub call: ``pull`` checks it
        when it is used. Otherwise every open pull request of the repository is
        read, and one whose title, body or head branch names the ticket's
        identifier as a whole reference is the answer. "" when none does.

        Raises ``EvidenceUnavailable`` when the listing is incomplete or
        malformed, or when more than one open pull request names the ticket.
        """
        owner, name = _repository(repository)
        if not isinstance(ticket, dict):
            raise EvidenceUnavailable("the ticket is malformed")
        saved = ticket.get("prs")
        saved = list(saved) if isinstance(saved, (list, tuple)) else []
        if isinstance(ticket.get("pr"), str) and ticket["pr"]:
            saved.insert(0, ticket["pr"])
        for url in saved:
            number = pr_number(repository, url)
            if number:
                return pr_url(repository, number)
        identifier = ticket.get("identifier")
        if not isinstance(identifier, str) or not _IDENTIFIER.match(identifier):
            raise EvidenceUnavailable("the ticket has no valid identifier")
        pattern = _references(identifier)
        matches = {
            pull["number"]
            for pull in self._open_pulls(owner, name)
            if _pull_references(pull, pattern)
        }
        if len(matches) > 1:
            raise EvidenceUnavailable("more than one open pull request names the ticket")
        return pr_url(repository, matches.pop()) if matches else ""

    def _open_pulls(self, owner: str, name: str) -> list[dict]:
        """Every open pull request of ``owner/name``, read to the last page."""
        repository = f"{owner}/{name}"
        path: str = f"/repos/{owner}/{name}/pulls"
        params: dict | None = {
            "state": "open",
            "sort": "created",
            "direction": "asc",
            "per_page": GITHUB_PAGE,
        }
        pulls: dict[int, dict] = {}
        visited: set[str] = set()
        for _ in range(MAX_GITHUB_PAGES):
            resp = self._get(path, params)
            if resp.status_code != 200:
                raise EvidenceUnavailable(f"GitHub answered HTTP {resp.status_code} listing pulls")
            items = self._json(resp)
            if not isinstance(items, list):
                raise EvidenceUnavailable("GitHub answered a pull listing that is not a list")
            for item in items:
                pull = _listed_pull(item, repository)
                pulls[pull["number"]] = pull
            following = (resp.links.get("next") or {}).get("url")
            if not following:
                return list(pulls.values())
            if following in visited:
                raise EvidenceUnavailable("GitHub repeated a pull listing page")
            visited.add(following)
            path, params = following, None
        raise EvidenceUnavailable("the repository has more open pull requests than this reads")

    def pull(self, repository: str, number: int, *, ticket: str = "") -> dict:
        """Pull request ``number`` as GitHub holds it now, for merge and stall checks.

        Returns ``{"number", "url", "state", "draft", "merged", "merged_at",
        "closed_at", "updated_at", "head_sha", "merge_commit_sha", "mergeable",
        "mergeable_state", "references_ticket"}``
        and nothing from the pull request's text. Raises ``EvidenceUnavailable``
        unless GitHub answers 200 for this exact pull request with its base in
        this repository: a moved or renamed repository's redirect is not followed.
        """
        owner, name = _repository(repository)
        if not _number(number):
            raise EvidenceUnavailable("a pull request number is a positive integer")
        url = pr_url(repository, number)
        resp = self._get(f"/repos/{owner}/{name}/pulls/{number}")
        if resp.status_code != 200:
            raise EvidenceUnavailable(f"GitHub answered HTTP {resp.status_code} for the pull")
        data = self._json(resp)
        if not isinstance(data, dict) or data.get("number") != number:
            raise EvidenceUnavailable("GitHub answered for another pull request")
        if not _same(_base_repository(data), repository):
            raise EvidenceUnavailable("the pull request targets another repository")
        if not _same(_canonical_pr(data.get("html_url")), url):
            raise EvidenceUnavailable("the pull request's canonical URL is another")
        state = data.get("state")
        merged = data.get("merged")
        draft = data.get("draft", False)
        mergeable = data.get("mergeable")
        if state not in ("open", "closed") or not isinstance(merged, bool):
            raise EvidenceUnavailable("GitHub gave a malformed pull request state")
        if not isinstance(draft, bool) or mergeable not in (None, True, False):
            raise EvidenceUnavailable("GitHub gave a malformed pull request state")
        if merged and (state != "closed" or not data.get("merged_at")):
            raise EvidenceUnavailable("GitHub gave a malformed pull request state")
        head = data.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(sha, str) or not _SHA.match(sha):
            raise EvidenceUnavailable("GitHub gave a malformed head commit")
        merge_sha = data.get("merge_commit_sha")
        if merge_sha is not None and (not isinstance(merge_sha, str) or not _SHA.match(merge_sha)):
            raise EvidenceUnavailable("GitHub gave a malformed merge commit")
        if merged and merge_sha is None:
            raise EvidenceUnavailable("GitHub gave a merged pull request without its commit")
        mergeable_state = data.get("mergeable_state")
        return {
            "number": number,
            "url": url,
            "state": state,
            "draft": draft,
            "merged": merged,
            "merged_at": _timestamp(data.get("merged_at")),
            "closed_at": _timestamp(data.get("closed_at")),
            "updated_at": _timestamp(data.get("updated_at")),
            "head_sha": sha,
            # Before a merge GitHub fills this with its test merge commit; it is
            # the merged commit only while ``merged`` is True.
            "merge_commit_sha": merge_sha,
            "mergeable": mergeable,
            "mergeable_state": (
                mergeable_state if mergeable_state in MERGEABLE_STATES else "unknown"
            ),
            "references_ticket": bool(ticket and _pull_references(data, _references(ticket))),
        }


# ── shapes ─────────────────────────────────────────────────────────────


def _pull_references(pull: dict, pattern: re.Pattern[str]) -> bool:
    texts = (pull.get("title"), pull.get("body"), (pull.get("head") or {}).get("ref"))
    return any(isinstance(text, str) and pattern.search(text) for text in texts)


def _attached_prs(attachments: list) -> list[str]:
    """Canonical pull request URLs among the attachments, newest first, without repeats."""
    dated: list[tuple[str, int, str]] = []
    for position, attachment in enumerate(attachments):
        if not isinstance(attachment, dict):
            raise EvidenceUnavailable("Linear gave a malformed attachment")
        url = _canonical_pr(attachment.get("url"))
        if url:
            created = attachment.get("createdAt")
            dated.append((created if isinstance(created, str) else "", position, url))
    dated.sort(key=lambda row: (row[0], row[1]), reverse=True)
    out: list[str] = []
    seen: set[str] = set()
    for _, _, url in dated:
        if url.lower() not in seen:
            seen.add(url.lower())
            out.append(url)
    return out


def _base_repository(pull: dict) -> str:
    base = pull.get("base")
    repo = base.get("repo") if isinstance(base, dict) else None
    full_name = repo.get("full_name") if isinstance(repo, dict) else None
    return full_name if isinstance(full_name, str) else ""


def _listed_pull(item: Any, repository: str) -> dict:
    """A pull listing row, checked to be an open pull request into ``repository``."""
    if not isinstance(item, dict):
        raise EvidenceUnavailable("GitHub gave a malformed pull listing row")
    number = item.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise EvidenceUnavailable("GitHub gave a malformed pull listing row")
    if item.get("state") != "open" or not _same(_base_repository(item), repository):
        raise EvidenceUnavailable("GitHub listed a pull request outside the request")
    if pr_number(repository, str(item.get("html_url") or "")) != number:
        raise EvidenceUnavailable("GitHub listed a pull request outside the request")
    head = item.get("head")
    if not isinstance(head, dict) or not isinstance(head.get("ref"), str):
        raise EvidenceUnavailable("GitHub gave a malformed pull listing row")
    if not isinstance(item.get("title"), str) or not isinstance(
        item.get("body"), (str, type(None))
    ):
        raise EvidenceUnavailable("GitHub gave a malformed pull listing row")
    return item


_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


def _timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _ISO.match(value):
        raise EvidenceUnavailable("GitHub gave a malformed time")
    return value
