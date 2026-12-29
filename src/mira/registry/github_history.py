"""Read-only GitHub history import: PR descriptions, conversation, reviews, inline comments.

Each record becomes an immutable source revision with its posting
account, any self-stated agent/model/invoker markers, and (for decision-like
passages) a recorded decision citing the exact quote, labelled with who said it.

Read-only by construction: ``GitHubReadClient`` sends only GET requests, and
its GraphQL helper parses every document and refuses mutations. Nothing here
comments, reviews, labels or edits on GitHub.

Scope: only repositories the corpus policy enumerates. A referenced issue or
PR in another repository is left unresolved; its title or body is never
fetched or copied.

A PR approval review is evidence that a person approved the PR revision, not
that they stand behind any decision in it, so it never makes an agent's
record a person's. Reviews are stored with their state and commit for a human to cite.

Incremental mode (``--incremental``) reads only pull requests updated since
the last completed run for the same repository. The watermark is the start
time of the newest ``complete`` row in ``registry_import_runs`` for the
repository's stream, less ``WATERMARK_OVERLAP_SECONDS`` for clock skew. The
pulls list is read sorted by ``updated`` descending and stops at the first
pull request older than the watermark. A run that stops partway (rate limit,
error, ``--max-pulls``) finishes ``incomplete``, so the watermark does not move
and the next run resumes the same window. With no completed run the mode is
the full walk. Anything updated after a run started, including a pull request
that moved up the list while it was being read, is newer than the next
watermark and is read again.

Run: ``python -m mira.registry.github_history import --repo owner/name
[--incremental] [--apply]`` with ``GITHUB_HISTORY_TOKEN`` (read-only) and
``REGISTRY_IMPORT_OPERATOR``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

import httpx

from mira.registry import attribution as attr
from mira.registry.access import AccessContext, AccessDenied, require_import
from mira.registry.imports import (
    ImportRuns,
    ReadOnlyViolation,
    assert_read_only_graphql,
    extract_decisions,
    materialize,
)
from mira.registry.provenance import ProvenanceStore, SourceRevision
from mira.tracing import datadog

logger = logging.getLogger(__name__)

SOURCE_SYSTEM = "github"
IMPORTER = "kory-source.github-history"
IMPORTER_VERSION = "1"
API = "https://api.github.com"
PER_PAGE = 50
MAX_ATTEMPTS = 4
# Re-read this much before the last completed run started, so a clock
# difference between this host and GitHub cannot skip an update. Re-reading
# an unchanged pull request stores nothing new.
WATERMARK_OVERLAP_SECONDS = 600.0


class GitHubError(RuntimeError):
    pass


class RateLimited(GitHubError):
    """The run stops resumable and incomplete, never silently smaller."""


def to_epoch(iso: str | None) -> float:
    if not iso:
        return 0.0
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


class GitHubReadClient:
    def __init__(
        self,
        token: str | Callable[[], str],
        *,
        base: str = API,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """``token`` may be a function. It is then called for each attempt, retries
        included, and its answer is not kept."""
        if not token:
            raise GitHubError("GITHUB_HISTORY_TOKEN is not set")
        self._token = token
        self._http = http or httpx.Client(timeout=30.0)
        self._base = base.rstrip("/")
        self._headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "kory-source-history-import",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._sleep = sleep

    def request(self, method: str, path: str, params: dict | None = None) -> httpx.Response:
        if method.upper() != "GET":
            raise ReadOnlyViolation(f"the GitHub history client is read-only; {method} refused")
        url = path if path.startswith("http") else f"{self._base}{path}"
        if not url.startswith(self._base + "/"):
            raise ReadOnlyViolation("the GitHub history client only calls the configured API")
        last = ""
        for attempt in range(MAX_ATTEMPTS):
            token = self._token() if callable(self._token) else self._token
            headers = {"Authorization": f"Bearer {token}", **self._headers}
            try:
                resp = self._http.request("GET", url, headers=headers, params=params)
            except httpx.TransportError as exc:
                last = f"transport error: {exc}"
            else:
                remaining = resp.headers.get("x-ratelimit-remaining")
                if resp.status_code == 429 or (resp.status_code == 403 and remaining == "0"):
                    raise RateLimited(f"GitHub rate limit at {path}")
                if resp.status_code >= 500:
                    last = f"HTTP {resp.status_code}"
                else:
                    return resp
            if attempt < MAX_ATTEMPTS - 1:
                self._sleep(min(2.0**attempt, 30.0))
        raise GitHubError(f"GitHub request failed after {MAX_ATTEMPTS} attempts: {last}")

    def get(self, path: str, params: dict | None = None) -> Any:
        resp = self.request("GET", path, params)
        if resp.status_code != 200:
            raise GitHubError(f"HTTP {resp.status_code} at {path}")
        return resp.json()

    def pages(
        self, path: str, params: dict | None = None, start: int = 1
    ) -> Iterator[tuple[int, list]]:
        """Yield ``(page_number, items)``; resumable by page number."""
        page = start
        while True:
            items = self.get(path, {**(params or {}), "per_page": PER_PAGE, "page": page})
            if not isinstance(items, list):
                raise GitHubError(f"expected a list at {path}")
            yield page, items
            if len(items) < PER_PAGE:
                return
            page += 1

    def graphql(self, document: str, variables: dict) -> Any:  # pragma: no cover - unused
        """Parsed and refused unless every operation is a query. Not used by the import."""
        assert_read_only_graphql(document)
        raise GitHubError("GraphQL is not enabled for the history import; REST GET only")


def _updated(pr: dict) -> float | None:
    """A pull request's ``updated_at`` as an epoch; None when missing or unparseable."""
    value = pr.get("updated_at")
    if not value or not isinstance(value, str):
        return None
    try:
        return to_epoch(value)
    except ValueError:
        return None


def _labels(user: dict | None) -> dict:
    user = user or {}
    return {k: user.get(k) for k in ("login", "id", "node_id", "type")}


class GitHubHistoryImporter:
    """One run per repository; one atomic page per pull request."""

    def __init__(
        self,
        registry: Any,
        client: GitHubReadClient,
        *,
        access: AccessContext,
        repos: list[str] | None = None,
        max_pulls: int | None = None,
        incremental: bool = False,
    ) -> None:
        self.registry = registry
        self.client = client
        self.access = access
        self.requested = repos
        self.max_pulls = max_pulls
        self.incremental = incremental
        self.store = ProvenanceStore(registry)
        self.runs = ImportRuns(registry)

    def run(self, *, apply: bool = False) -> dict:
        policy = require_import(self.access)
        names = [name for _, name in policy.repositories]
        repos = names if self.requested is None else self.requested
        if any(not policy.admits_repository(r) for r in repos):
            raise AccessDenied("a requested repository is not in the approved corpus manifest")
        out: dict[str, Any] = {"apply": apply, "corpus_id": policy.corpus_id, "repos": {}}
        for repo in repos:
            since = self.watermark(repo, policy.corpus_id) if self.incremental else None
            # One span per repository; its name is not recorded.
            stage = "pulls_full" if since is None else "pulls_incremental"
            with datadog.span("mira.import.stage", tags={"mira.stage": stage}):
                if since is None:
                    out["repos"][repo] = self._repo(repo, apply)
                else:
                    out["repos"][repo] = self._repo_since(repo, apply, since)
        return out

    def watermark(self, repo: str, corpus_id: str) -> float | None:
        """Start of the newest completed run for ``repo`` less the overlap; None if none."""
        rows = self.registry.db.execute(
            "SELECT MAX(started_at) FROM registry_import_runs WHERE source_system = ? "
            "AND stream = ? AND corpus_id = ? AND status = 'complete'",
            (SOURCE_SYSTEM, f"pulls:{repo}", corpus_id),
        )
        if not rows or rows[0][0] is None:
            return None
        return float(rows[0][0]) - WATERMARK_OVERLAP_SECONDS

    def _repo_since(self, repo: str, apply: bool, since: float) -> dict:
        """Pull requests updated at or after ``since``, newest first."""
        listing = {"state": "all", "sort": "updated", "direction": "desc"}
        path = f"/repos/{repo}/pulls"
        if not apply:
            pulls = 0
            for _, items in self.client.pages(path, listing):
                ended = False
                for pr in items:
                    updated = _updated(pr)
                    # A row without a usable time is counted, never the end.
                    if updated is not None and updated < since:
                        ended = True
                        break
                    pulls += 1
                if ended or (self.max_pulls and pulls >= self.max_pulls):
                    break
            return {"apply": False, "since": since, "pulls_discovered": pulls}
        scope = {
            "repo": repo,
            "streams": ["pulls", "comments", "reviews", "review_comments"],
            "since": since,
        }
        run = self.runs.start(
            self.access,
            source_system=SOURCE_SYSTEM,
            stream=f"pulls:{repo}",
            importer=IMPORTER,
            importer_version=IMPORTER_VERSION,
            scope=scope,
        )
        # The list shifts as pull requests are updated, so a resumed run reads
        # it again from the top and skips only versions it already stored.
        done: dict[str, str] = dict((run["checkpoint"] or {}).get("done") or {})
        seen = 0
        errors: list[str] = []
        complete = True
        try:
            for _, items in self.client.pages(path, listing):
                for pr in items:
                    updated = _updated(pr)
                    if updated is None:
                        # Only a known time older than the watermark ends the
                        # window; stop incomplete so nothing after it is skipped.
                        complete = False
                        errors.append(f"pull {pr.get('number')} has no usable updated_at")
                        break
                    if updated < since:
                        break
                    key, version = str(pr["number"]), pr.get("updated_at") or ""
                    if done.get(key) == version:
                        continue
                    done[key] = version
                    run["next_checkpoint"] = {"since": since, "done": dict(done)}
                    listings = self._listings(repo, pr["number"])
                    with self.runs.page(run, self.access) as counts:
                        self._pull(repo, pr, run, counts, listings)
                    # Counts only pull requests read in this call, so a resumed
                    # run always moves past the ones it already stored.
                    seen += 1
                    if self.max_pulls and seen >= self.max_pulls:
                        complete = False
                        errors.append(f"stopped at max_pulls={self.max_pulls}; resumable")
                        break
                else:
                    continue
                break
        except (RateLimited, GitHubError) as exc:
            complete = False
            errors.append(str(exc))
        final = self.runs.finish(
            run, complete=complete, errors=errors, unknown_totals=["edit_history"]
        )
        return {
            "run_id": final["run_id"],
            "status": final["status"],
            "since": since,
            "coverage": final["coverage"],
        }

    def _repo(self, repo: str, apply: bool) -> dict:
        scope = {"repo": repo, "streams": ["pulls", "comments", "reviews", "review_comments"]}
        if not apply:
            pulls = 0
            for _, items in self.client.pages(f"/repos/{repo}/pulls", {"state": "all"}):
                pulls += len(items)
                if self.max_pulls and pulls >= self.max_pulls:
                    break
            return {"apply": False, "pulls_discovered": pulls}
        run = self.runs.start(
            self.access,
            source_system=SOURCE_SYSTEM,
            stream=f"pulls:{repo}",
            importer=IMPORTER,
            importer_version=IMPORTER_VERSION,
            scope=scope,
        )
        checkpoint = run["checkpoint"] or {"page": 1, "done": []}
        done = set(checkpoint.get("done") or [])
        seen = 0
        errors: list[str] = []
        complete = True
        try:
            for page, items in self.client.pages(
                f"/repos/{repo}/pulls",
                {"state": "all", "sort": "created", "direction": "asc"},
                start=checkpoint["page"],
            ):
                for pr in items:
                    seen += 1
                    if pr["number"] not in done:
                        # Evidence and the advanced checkpoint commit together.
                        done.add(pr["number"])
                        run["next_checkpoint"] = {"page": page, "done": sorted(done)}
                        listings = self._listings(repo, pr["number"])
                        with self.runs.page(run, self.access) as counts:
                            self._pull(repo, pr, run, counts, listings)
                    if self.max_pulls and seen >= self.max_pulls:
                        complete = False
                        errors.append(f"stopped at max_pulls={self.max_pulls}; resumable")
                        break
                if not complete:
                    break
                if len(items) == PER_PAGE:
                    done = set()
                    run["next_checkpoint"] = {"page": page + 1, "done": []}
                    with self.runs.page(run, self.access):
                        pass
        except (RateLimited, GitHubError) as exc:
            complete = False
            errors.append(str(exc))
        final = self.runs.finish(
            run, complete=complete, errors=errors, unknown_totals=["edit_history"]
        )
        return {"run_id": final["run_id"], "status": final["status"], "coverage": final["coverage"]}

    # one pull request

    def _listings(self, repo: str, number: int) -> tuple[list, list, list]:
        """Every issue comment, review and review comment of one pull request.

        Read before the page's transaction opens: a slow GitHub answer inside it
        would leave the database session idle while it holds its locks.
        """
        paths = (
            f"/repos/{repo}/issues/{number}/comments",
            f"/repos/{repo}/pulls/{number}/reviews",
            f"/repos/{repo}/pulls/{number}/comments",
        )
        comments, reviews, inline = (
            [item for _, items in self.client.pages(path) for item in items] for path in paths
        )
        return comments, reviews, inline

    def _pull(
        self,
        repo: str,
        pr: dict,
        run: dict,
        counts: Counter[str],
        listings: tuple[list, list, list],
    ) -> None:
        comments, reviews, inline = listings
        number = pr["number"]
        base = (pr.get("base") or {}).get("sha") or ""
        head = (pr.get("head") or {}).get("sha") or ""
        url = pr.get("html_url") or ""
        # Closed without merging: what its text proposed was not adopted.
        withdrawn = pr.get("state") == "closed" and not pr.get("merged_at")
        self._record(
            run,
            counts,
            repo,
            SourceRevision(
                SOURCE_SYSTEM,
                "github_pr_description",
                f"{repo}#{number}",
                pr.get("body") or "",
                source_url=url,
                source_labels={
                    "title": pr.get("title"),
                    "number": number,
                    "state": pr.get("state"),
                    "merged_at": pr.get("merged_at"),
                    "user": _labels(pr.get("user")),
                },
                source_version=pr.get("updated_at") or "",
                source_created_at=to_epoch(pr.get("created_at")),
                source_updated_at=to_epoch(pr.get("updated_at")),
                repository=repo,
                base_sha=base,
                head_sha=head,
            ),
            pr.get("user"),
            withdrawn=withdrawn,
        )
        listed: set[str] = set()
        for c in comments:
            listed.add(f"{repo}#{number}/comment/{c['id']}")
            self._record(
                run,
                counts,
                repo,
                SourceRevision(
                    SOURCE_SYSTEM,
                    "github_issue_comment",
                    f"{repo}#{number}/comment/{c['id']}",
                    c.get("body") or "",
                    parent_source_id=f"{repo}#{number}",
                    source_url=c.get("html_url") or "",
                    source_labels={"user": _labels(c.get("user"))},
                    source_version=c.get("updated_at") or "",
                    source_created_at=to_epoch(c.get("created_at")),
                    source_updated_at=to_epoch(c.get("updated_at")),
                    repository=repo,
                ),
                c.get("user"),
                withdrawn=withdrawn,
            )
        self._retire_absent(run, counts, repo, number, "github_issue_comment", listed)
        listed = set()
        for r in reviews:
            listed.add(f"{repo}#{number}/review/{r['id']}")
            self._record(
                run,
                counts,
                repo,
                SourceRevision(
                    SOURCE_SYSTEM,
                    "github_review",
                    f"{repo}#{number}/review/{r['id']}",
                    r.get("body") or "",
                    parent_source_id=f"{repo}#{number}",
                    source_url=r.get("html_url") or "",
                    source_labels={
                        "state": r.get("state"),
                        "user": _labels(r.get("user")),
                    },
                    source_version=r.get("submitted_at") or "",
                    source_created_at=to_epoch(r.get("submitted_at")),
                    repository=repo,
                    commit_sha=r.get("commit_id") or "",
                ),
                r.get("user"),
                reviewer=True,
                withdrawn=withdrawn,
            )
        self._retire_absent(run, counts, repo, number, "github_review", listed)
        listed = set()
        for c in inline:
            listed.add(f"{repo}#{number}/review_comment/{c['id']}")
            commit = c.get("commit_id") or ""
            anchor = {
                "repository": repo,
                "observed_commit": commit,
                "path": c.get("path") or "",
                "line_start": int(c.get("line") or c.get("original_line") or 0),
                "line_end": int(c.get("line") or c.get("original_line") or 0),
                "resolution_method": "github_review_comment",
                "resolution_status": "path_only",
                "resolution_confidence": "medium",
            }
            self._record(
                run,
                counts,
                repo,
                SourceRevision(
                    SOURCE_SYSTEM,
                    "github_review_comment",
                    f"{repo}#{number}/review_comment/{c['id']}",
                    c.get("body") or "",
                    parent_source_id=f"{repo}#{number}",
                    source_url=c.get("html_url") or "",
                    source_labels={
                        "path": c.get("path"),
                        "line": c.get("line"),
                        "original_commit_id": c.get("original_commit_id"),
                        "in_reply_to_id": c.get("in_reply_to_id"),
                        "user": _labels(c.get("user")),
                    },
                    source_version=c.get("updated_at") or "",
                    source_created_at=to_epoch(c.get("created_at")),
                    source_updated_at=to_epoch(c.get("updated_at")),
                    repository=repo,
                    commit_sha=commit,
                ),
                c.get("user"),
                anchor=anchor if anchor["path"] else None,
                withdrawn=withdrawn,
            )
        self._retire_absent(run, counts, repo, number, "github_review_comment", listed)

    def _retire_absent(
        self,
        run: dict,
        counts: Counter[str],
        repo: str,
        number: int,
        source_type: str,
        listed: set[str],
    ) -> None:
        """Record the deletion of a stored comment the complete listing no longer returns.

        Called only after every page of the listing was read: a failed page
        raises before this point, so a partial listing never deletes.
        """
        corpus = (run["corpus_id"], run["policy_version"])
        stored = self.registry.db.execute(
            "SELECT source_id, MAX(CASE WHEN availability = 'deleted' THEN 1 ELSE 0 END) "
            "FROM registry_source_revisions WHERE source_system = ? AND parent_source_id = ? "
            "AND source_type = ? AND corpus_id = ? GROUP BY source_id",
            (SOURCE_SYSTEM, f"{repo}#{number}", source_type, corpus[0]),
        )
        for source_id, deleted in stored:
            if source_id in listed or deleted:
                continue
            self.store.tombstone(
                SOURCE_SYSTEM,
                source_type,
                source_id,
                corpus=corpus,
                run_id=run["run_id"],
                authoritative=True,
            )
            changed = self.registry.follow_source(SOURCE_SYSTEM, source_type, source_id)
            counts["deleted_sources"] += 1
            counts["retired_passages"] += changed["retired"]

    def _record(
        self,
        run: dict,
        counts: Counter[str],
        repo: str,
        rev: SourceRevision,
        user: dict | None,
        *,
        reviewer: bool = False,
        anchor: dict | None = None,
        withdrawn: bool = False,
    ) -> None:
        corpus = (run["corpus_id"], run["policy_version"])
        eid, created = self.store.record_revision(rev, corpus=corpus, run_id=run["run_id"])
        counts["discovered"] += 1
        counts["fetched_versions"] += 1
        counts["stored_evidence" if created else "duplicate_evidence"] += 1
        found = attr.markers(rev.original_text)
        account = attr.github_account(eid, user, occurred_at=rev.source_created_at or None)
        attrs = [account, *attr.from_markers(eid, found)]
        author = attr.author_from_account(account, found)
        if author is not None:
            attrs.append(author)
        if reviewer:
            rv = attr.Attribution("reviewer", eid, reason="GitHub review author")
            if account.values.get("original_identity"):
                rv.set(
                    "original_identity",
                    account.values["original_identity"],
                    "stated",
                    pointer="/user/login",
                )
            kind = account.values.get("actor_kind") or "unknown"
            if kind != "unknown":
                rv.set("actor_kind", kind, "stated", pointer="/user/type")
            attrs.append(rv)
        attrs.append(
            attr.tool_attribution(
                "importer",
                eid,
                identity=self.access.principal,
                version=f"{IMPORTER}/{IMPORTER_VERSION}",
            )
        )
        for a in attrs:
            for state in a.field_states().values():
                counts[
                    "unknown_fields" if state["state"] == "unknown" else "attributed_fields"
                ] += 1
        self.store.record_attributions(attrs, corpus_id=corpus[0])
        # The same text was already extracted; its records still follow the source.
        candidates = extract_decisions(rev.original_text) if created else []
        # One decision per passage per source record, across heads and edits.
        identity = f"{rev.source_type}:{rev.source_id}"
        if candidates:
            materialize(
                self.registry,
                run=run,
                ctx=self.access,
                source_system=SOURCE_SYSTEM,
                evidence_id=eid,
                source_url=rev.source_url,
                repo=repo,
                candidates=candidates,
                attributions=attrs,
                counts=counts,
                anchor=anchor,
                occurred_at=rev.source_created_at,
                identity=identity,
            )
        # A passage an edit removed is retired, and so is the text of a pull
        # request closed without merging. Reopening it restores them.
        changed = self.registry.follow_source(
            SOURCE_SYSTEM, rev.source_type, rev.source_id, withdrawn=withdrawn
        )
        counts["retired_passages"] += changed["retired"]
        counts["restored_passages"] += changed["restored"]


@datadog.command("registry.github_history")
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.github_history")
    parser.add_argument("command", choices=("import",))
    parser.add_argument("--repo", action="append", help="owner/name in the manifest (default: all)")
    parser.add_argument("--max-pulls", type=int, default=None)
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="read only pull requests updated since the last completed run (full walk if none)",
    )
    parser.add_argument("--apply", action="store_true", help="write to the registry")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    from mira.registry.access import operator_context

    access = operator_context()
    client = GitHubReadClient(os.environ.get("GITHUB_HISTORY_TOKEN", ""))
    from mira.registry import get_registry

    registry = get_registry()
    assert registry is not None
    out = GitHubHistoryImporter(
        registry,
        client,
        access=access,
        repos=args.repo,
        max_pulls=args.max_pulls,
        incremental=args.incremental,
    ).run(apply=args.apply)
    json.dump(out, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
