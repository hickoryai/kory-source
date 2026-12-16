"""GitLab provider using the REST v4 API.

Mirrors GitHubProvider but speaks GitLab: merge requests instead of pull
requests, discussions/notes instead of review threads, and position-anchored
inline notes. Authentication is a static group/project access token sent as
``PRIVATE-TOKEN`` (the token's user is who comments are posted as).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from mira.exceptions import ProviderError
from mira.models import (
    BotThreadRecord,
    FileHistoryEntry,
    HumanReviewComment,
    PRInfo,
    UnresolvedThread,
)
from mira.platforms import profiles
from mira.providers.base import BaseProvider

if TYPE_CHECKING:
    from mira.review_publish import RenderedReview
from mira.providers.review_classification import (
    classify_review_comment,
    is_own_review,
    normalize_login,
)

logger = logging.getLogger(__name__)

_AGREEMENT_REPLY = re.compile(
    r"^\s*(?:agreed|agree|good catch|fixed|addressed|done|makes sense)\b",
    re.IGNORECASE,
)


def _is_clear_agreement_reply(body: str) -> bool:
    return bool(_AGREEMENT_REPLY.match(body or "")) and not re.search(
        r"\b(?:not|no|disagree|but|however|wrong|incorrect)\b", body or "", re.IGNORECASE
    )


# https://gitlab.com/group/sub/project/-/merge_requests/123  or  group/project!123
_MR_URL_PATTERN = re.compile(
    r"(?:https?://[^/]+/)?(?P<owner>.+?)/(?P<repo>[^/]+?)(?:/-/merge_requests/|!)(?P<number>\d+)"
)


def parse_mr_url(mr_url: str) -> tuple[str, str, int]:
    """Parse an MR URL or shorthand into (owner, repo, iid).

    ``owner`` may contain slashes (nested groups). The project path for the API
    is ``owner/repo``.
    """
    match = _MR_URL_PATTERN.match(mr_url.strip())
    if not match:
        raise ProviderError(
            f"Cannot parse MR URL: {mr_url}. Expected "
            "https://gitlab.com/group/project/-/merge_requests/123 or group/project!123"
        )
    return match.group("owner"), match.group("repo"), int(match.group("number"))


def _build_unified_diff(changes: list[dict[str, Any]]) -> str:
    """Assemble GitLab's per-file ``diff`` fragments into one unified diff.

    GitLab returns each file's ``@@`` hunks without the ``---``/``+++`` headers
    the diff parser needs, so we prepend them (using /dev/null for added or
    deleted files).
    """
    parts: list[str] = []
    for ch in changes:
        diff = ch.get("diff") or ""
        if not diff:
            continue
        old_path = ch.get("old_path", "")
        new_path = ch.get("new_path", "")
        old = "/dev/null" if ch.get("new_file") else f"a/{old_path}"
        new = "/dev/null" if ch.get("deleted_file") else f"b/{new_path}"
        parts.append(f"diff --git a/{old_path} b/{new_path}")
        # Without the file-mode line, a `diff --git` header paired with a
        # /dev/null side makes unidiff emit the file twice (the empty second
        # entry then clobbers the real line ranges and every finding is
        # dropped as "outside the diff").
        if ch.get("new_file"):
            parts.append("new file mode 100644")
        elif ch.get("deleted_file"):
            parts.append("deleted file mode 100644")
        parts.append(f"--- {old}")
        parts.append(f"+++ {new}")
        parts.append(diff if diff.endswith("\n") else diff + "\n")
    return "".join(p if p.endswith("\n") else p + "\n" for p in parts)


class GitLabProvider(BaseProvider):
    """GitLab code hosting provider (REST v4)."""

    def __init__(self, token: str) -> None:
        if not token:
            raise ProviderError("GitLab token is required")
        self._token = token
        self._api = profiles.resolve("gitlab")["api_url"] or "https://gitlab.com/api/v4"
        self._username: str | None = None

    # ── low-level HTTP ──────────────────────────────────────────────

    def _project(self, pr_info: PRInfo) -> str:
        pid = quote(f"{pr_info.owner}/{pr_info.repo}", safe="")
        return f"{self._api}/projects/{pid}"

    def _mr(self, pr_info: PRInfo) -> str:
        return f"{self._project(pr_info)}/merge_requests/{pr_info.number}"

    async def _request(
        self, method: str, url: str, *, ok: tuple[int, ...] = (200, 201), **kw: Any
    ) -> httpx.Response:
        headers = {"PRIVATE-TOKEN": self._token, **kw.pop("headers", {})}
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.request(method, url, headers=headers, **kw)
        if resp.status_code not in ok:
            raise ProviderError(f"GitLab {method} {url} → {resp.status_code}: {resp.text[:300]}")
        return resp

    async def _paginate(self, url: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        next_url: str | None = url + ("&" if "?" in url else "?") + "per_page=100"
        async with httpx.AsyncClient(timeout=30) as client:
            while next_url:
                resp = await client.get(next_url, headers={"PRIVATE-TOKEN": self._token})
                resp.raise_for_status()
                out.extend(resp.json())
                next_url = _next_link(resp.headers.get("link", ""))
        return out

    async def _self_username(self) -> str:
        """The token user's own username — who comments are actually posted as.

        Group/project access tokens post as a bot user (``project_<id>_bot_…``)
        whose name has nothing to do with MIRA_BOT_NAME, so thread dedup and
        auto-resolution must match on this, not the configured display name.
        """
        if self._username is None:
            try:
                resp = await self._request("GET", f"{self._api}/user")
                self._username = (resp.json() or {}).get("username", "") or ""
            except Exception as exc:
                logger.warning("Failed to resolve GitLab bot identity: %s", exc)
                self._username = ""
        return self._username

    # ── PR (MR) read ────────────────────────────────────────────────

    async def get_pr_info(self, pr_url: str) -> PRInfo:
        owner, repo, iid = parse_mr_url(pr_url)
        pid = quote(f"{owner}/{repo}", safe="")
        try:
            resp = await self._request("GET", f"{self._api}/projects/{pid}/merge_requests/{iid}")
            mr = resp.json()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch MR info: {e}") from e
        return PRInfo(
            title=mr.get("title") or "",
            description=mr.get("description") or "",
            base_branch=mr.get("target_branch") or "",
            head_branch=mr.get("source_branch") or "",
            url=mr.get("web_url") or pr_url,
            number=iid,
            owner=owner,
            repo=repo,
            head_sha=mr.get("sha") or "",
            platform="gitlab",
        )

    async def get_repo_permission(
        self,
        owner: str,
        repo: str,
        username: str,
        *,
        user_id: int | None = None,
    ) -> str | None:
        """Fetch a user's project access level, normalized for authz."""
        pid = quote(f"{owner}/{repo}", safe="")
        try:
            if user_id is not None:
                resp = await self._request(
                    "GET",
                    f"{self._api}/projects/{pid}/members/all/{user_id}",
                    ok=(200, 404),
                )
                data = resp.json() if resp.status_code == 200 else None
                member = data if isinstance(data, dict) else None
            else:
                members = await self._paginate(
                    f"{self._api}/projects/{pid}/members/all?query={quote(username, safe='')}"
                )
                member = next(
                    (m for m in members if (m.get("username") or "").lower() == username.lower()),
                    None,
                )
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"Failed to fetch repo permission for {username}: {exc}") from exc

        if not member:
            return "none"
        try:
            level = int(member.get("access_level") or 0)
        except (TypeError, ValueError):
            return None
        if level >= 30:  # Developer / Maintainer / Owner
            return "write"
        if level >= 10:  # Guest / Reporter
            return "read"
        return "none"

    async def _changes(self, pr_info: PRInfo) -> dict[str, Any]:
        resp = await self._request("GET", f"{self._mr(pr_info)}/changes")
        return resp.json()

    async def get_pr_diff(self, pr_info: PRInfo) -> str:
        try:
            data = await self._changes(pr_info)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch MR diff: {e}") from e
        return _build_unified_diff(data.get("changes", []))

    async def get_compare_diff(self, pr_info: PRInfo, base_sha: str, head_sha: str) -> str:
        """Diff between two commits, for round 2+ incremental reviews."""
        if base_sha == head_sha or not base_sha or not head_sha:
            return ""
        url = f"{self._project(pr_info)}/repository/compare?from={base_sha}&to={head_sha}"
        try:
            resp = await self._request("GET", url)
            return _build_unified_diff(resp.json().get("diffs", []))
        except Exception as e:
            raise ProviderError(f"Failed to fetch compare diff: {e}") from e

    async def get_file_content(self, pr_info: PRInfo, path: str, ref: str) -> str:
        """Raw file content at a ref — used to verify a thread's fix landed."""
        url = (
            f"{self._project(pr_info)}/repository/files/"
            f"{quote(path, safe='')}/raw?ref={quote(ref, safe='')}"
        )
        try:
            resp = await self._request("GET", url, ok=(200, 404))
        except ProviderError as exc:
            logger.warning("Failed to fetch %s@%s: %s", path, ref, exc)
            return ""
        return resp.text if resp.status_code == 200 else ""

    async def get_repo_tree(self, pr_info: PRInfo, ref: str) -> list[str]:
        """Every file path in the repo at a ref, for JIT cross-file context."""
        url = (
            f"{self._project(pr_info)}/repository/tree"
            f"?recursive=true&pagination=keyset&ref={quote(ref, safe='')}"
        )
        try:
            items = await self._paginate(url)
        except Exception as exc:
            logger.debug("Failed to fetch repo tree: %s", exc)
            return []
        return [it["path"] for it in items if it.get("type") == "blob"]

    async def get_file_history(
        self, pr_info: PRInfo, paths: list[str], max_per_file: int = 5
    ) -> dict[str, list[FileHistoryEntry]]:
        """Recent commits per file (most-recent first), for "why does this exist?" context."""
        if not paths:
            return {}

        sem = asyncio.Semaphore(8)
        base = f"{self._project(pr_info)}/repository/commits"
        headers = {"PRIVATE-TOKEN": self._token}

        async def _fetch_one(
            client: httpx.AsyncClient, path: str
        ) -> tuple[str, list[FileHistoryEntry]]:
            async with sem:
                try:
                    resp = await client.get(
                        base,
                        headers=headers,
                        params={
                            "path": path,
                            "ref_name": pr_info.head_branch,
                            "per_page": max_per_file,
                        },
                    )
                    if resp.status_code != 200:
                        return path, []
                    data = resp.json()
                except Exception as exc:
                    logger.debug("File history fetch failed for %s: %s", path, exc)
                    return path, []

            entries: list[FileHistoryEntry] = []
            for item in data[:max_per_file]:
                message = (item.get("message") or item.get("title") or "").strip()
                entries.append(
                    FileHistoryEntry(
                        sha=str(item.get("short_id") or item.get("id", ""))[:8],
                        message=message.split("\n\n", 1)[0][:300],
                        author=str(item.get("author_name", "")),
                        date=str(item.get("authored_date", "")),
                    )
                )
            return path, entries

        async with httpx.AsyncClient(timeout=30) as client:
            results = await asyncio.gather(*[_fetch_one(client, p) for p in paths])
        return {path: hist for path, hist in results if hist}

    # ── posting ─────────────────────────────────────────────────────

    async def post_review(self, pr_info: PRInfo, rendered: RenderedReview) -> list[int]:
        """Post one rendered review: the body as a note, then inline discussions.

        Transport only; ``mira.review_publish`` builds every word. GitLab
        anchors a discussion through one merge request diff version: its
        base, start and head SHAs always come together, from the version whose
        head is ``rendered.commit_sha``. When that version cannot be found,
        no discussion is posted and the note carries every finding. The note
        is written before any discussion. A failed note write, or an inline
        finding whose plain-note fallback also fails, raises ``ProviderError``.
        A retry of the same review skips the note and the discussions an
        earlier attempt already left on the merge request: only this token
        user's notes, matched by exact body (and path, line and head for an
        inline note).
        """
        ids = [0] * rendered.comment_count
        if rendered.is_empty:
            return ids
        refs: dict[str, str] | None = {}
        if rendered.inline:
            refs = await self._reviewed_diff_refs(pr_info, rendered.commit_sha)
        if refs is None:
            logger.warning(
                "GitLab: no diff version for reviewed commit %s; posting every finding in the note",
                rendered.commit_sha[:12],
            )
            await self.post_comment(pr_info, rendered.body_with_all_findings)
            return ids

        # A retry after a partial failure skips what an earlier attempt
        # already wrote. The note goes first, then each discussion.
        bodies, anchors = await self._posted_marks(pr_info)
        if rendered.body.strip() and rendered.body.strip() not in bodies:
            await self.post_comment(pr_info, rendered.body)

        posted = 0
        for item in rendered.inline:
            comment, body = item.comment, item.body
            line = (
                comment.end_line
                if comment.end_line and comment.end_line > comment.line
                else comment.line
            )
            head = refs.get("head_sha", "")
            if (comment.path, line, head, body.strip()) in anchors:
                posted += 1
                continue
            position = {
                "position[position_type]": "text",
                "position[base_sha]": refs.get("base_sha", ""),
                "position[start_sha]": refs.get("start_sha", ""),
                "position[head_sha]": refs.get("head_sha", ""),
                "position[old_path]": comment.path,
                "position[new_path]": comment.path,
                "position[new_line]": str(line),
            }
            try:
                await self._request(
                    "POST",
                    f"{self._mr(pr_info)}/discussions",
                    data={"body": body, **position},
                )
                posted += 1
            except ProviderError as exc:
                # GitLab 400s when a position lands on an unchanged/context line.
                # Fall back to a plain note so the finding still surfaces.
                logger.warning(
                    "Inline note failed for %s:%s (%s); posting as a note", comment.path, line, exc
                )
                note = f"**`{comment.path}:{line}`**\n\n{body}"
                if note.strip() not in bodies:
                    # A finding that cannot be posted at all fails the review.
                    await self.post_comment(pr_info, note)
                posted += 1

        logger.info("GitLab: posted %d/%d review notes", posted, len(rendered.inline))
        return ids

    async def _posted_marks(
        self, pr_info: PRInfo
    ) -> tuple[set[str], set[tuple[str, int, str, str]]]:
        """This reviewer's own note bodies and inline notes already on the MR.

        Only notes written by the token user count, matched exactly: a note
        by anyone else, or a different note on the same line, never stands
        in for a finding. Inline notes are ``(path, new_line, head_sha,
        body)``. When the token user cannot be resolved nothing counts, so
        every write happens. A failure to list the discussions raises
        ``ProviderError`` before anything is written.
        """
        own = normalize_login(await self._self_username())
        try:
            discussions = await self._paginate(f"{self._mr(pr_info)}/discussions")
        except Exception as e:
            raise ProviderError(f"Failed to list MR discussions: {e}") from e
        bodies: set[str] = set()
        anchors: set[tuple[str, int, str, str]] = set()
        if not own:
            logger.warning("GitLab: bot identity unknown; a retry may repeat review notes")
            return bodies, anchors
        for discussion in discussions:
            if not isinstance(discussion, dict):
                continue
            for note in discussion.get("notes") or []:
                if not isinstance(note, dict):
                    continue
                author = str((note.get("author") or {}).get("username") or "")
                if normalize_login(author) != own:
                    continue
                text = str(note.get("body") or "").strip()
                bodies.add(text)
                position = note.get("position") or {}
                if position.get("new_path") and position.get("new_line"):
                    anchors.add(
                        (
                            str(position["new_path"]),
                            int(position["new_line"]),
                            str(position.get("head_sha") or ""),
                            text,
                        )
                    )
        return bodies, anchors

    async def _reviewed_diff_refs(self, pr_info: PRInfo, commit_sha: str) -> dict[str, str] | None:
        """Base, start and head SHAs of the diff version whose head is ``commit_sha``.

        The current ``diff_refs`` when ``commit_sha`` is empty or is the
        current head. Otherwise the matching entry of the merge request's
        diff versions, or None when the list has none. A failure to read the
        list raises ``ProviderError``; it is not the same as no match.
        """
        try:
            data = await self._changes(pr_info)
        except Exception as e:
            raise ProviderError(f"Failed to load MR diff_refs: {e}") from e
        current = data.get("diff_refs") or {}
        if not commit_sha or current.get("head_sha") == commit_sha:
            return {k: str(current.get(k) or "") for k in ("base_sha", "start_sha", "head_sha")}
        try:
            versions = await self._paginate(f"{self._mr(pr_info)}/versions")
        except Exception as e:
            raise ProviderError(f"Failed to list MR diff versions: {e}") from e
        for version in versions:
            if version.get("head_commit_sha") == commit_sha:
                return {
                    "base_sha": str(version.get("base_commit_sha") or ""),
                    "start_sha": str(version.get("start_commit_sha") or ""),
                    "head_sha": commit_sha,
                }
        return None

    async def post_comment(self, pr_info: PRInfo, body: str) -> None:
        await self._request("POST", f"{self._mr(pr_info)}/notes", data={"body": body})

    async def find_bot_comment(self, pr_info: PRInfo, marker: str) -> int | None:
        try:
            notes = await self._paginate(f"{self._mr(pr_info)}/notes")
        except Exception as e:
            raise ProviderError(f"Failed to list MR notes: {e}") from e
        for note in notes:
            if marker in (note.get("body") or ""):
                return int(note["id"])
        return None

    async def update_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        await self._request("PUT", f"{self._mr(pr_info)}/notes/{comment_id}", data={"body": body})

    async def get_comment_body(self, pr_info: PRInfo, comment_id: int) -> str:
        """Fetch an MR note's body by id. Best-effort."""
        try:
            resp = await self._request("GET", f"{self._mr(pr_info)}/notes/{comment_id}")
            return (resp.json().get("body") or "")[:1500]
        except Exception:
            return ""

    async def get_discussion_root_body(self, pr_info: PRInfo, discussion_id: str) -> str:
        """First note of a discussion — the bot's original comment. Best-effort.

        GitLab's note webhook carries the discussion id but not the parent note
        id, so this gives the thread-reply classifier the original suggestion as
        context (parity with GitHub's ``in_reply_to_id`` lookup).
        """
        try:
            resp = await self._request("GET", f"{self._mr(pr_info)}/discussions/{discussion_id}")
            notes = resp.json().get("notes", [])
            return (notes[0].get("body") or "")[:1500] if notes else ""
        except Exception:
            return ""

    async def reply_to_review_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        discussion_id = await self.get_thread_id_for_comment(str(comment_id), pr_info)
        if not discussion_id:
            # No discussion for this note — fall back to a plain MR note.
            await self.post_comment(pr_info, body)
            return
        await self._request(
            "POST",
            f"{self._mr(pr_info)}/discussions/{discussion_id}/notes",
            data={"body": body},
        )

    # ── discussions / threads ───────────────────────────────────────

    async def _discussions(self, pr_info: PRInfo) -> list[dict[str, Any]]:
        return await self._paginate(f"{self._mr(pr_info)}/discussions")

    @staticmethod
    def _first_inline_note(discussion: dict[str, Any]) -> dict[str, Any] | None:
        for note in discussion.get("notes", []):
            if note.get("type") == "DiffNote" or note.get("position"):
                return note
        return None

    async def get_all_bot_threads(
        self, pr_info: PRInfo, bot_login: str | None = None
    ) -> list[BotThreadRecord]:
        try:
            discussions = await self._discussions(pr_info)
        except Exception as e:
            raise ProviderError(f"Failed to fetch MR discussions: {e}") from e
        bot_identities = {n for n in (await self._self_username(), bot_login) if n}
        records: list[BotThreadRecord] = []
        for disc in discussions:
            note = self._first_inline_note(disc)
            if note is None:
                continue
            author = (note.get("author") or {}).get("username", "")
            if bot_identities and not is_own_review(author, *tuple(bot_identities)):
                continue
            pos = note.get("position") or {}
            records.append(
                BotThreadRecord(
                    thread_id=str(disc["id"]),
                    path=pos.get("new_path") or pos.get("old_path") or "",
                    line=int(pos.get("new_line") or pos.get("old_line") or 0),
                    body=note.get("body") or "",
                    is_resolved=bool(note.get("resolved")),
                )
            )
        return records

    async def get_unresolved_bot_threads(
        self, pr_info: PRInfo, bot_login: str | None = None
    ) -> list[UnresolvedThread]:
        threads = await self.get_all_bot_threads(pr_info, bot_login)
        return [
            UnresolvedThread(thread_id=t.thread_id, path=t.path, line=t.line, body=t.body)
            for t in threads
            if not t.is_resolved
        ]

    async def resolve_threads(self, pr_info: PRInfo, thread_ids: list[str]) -> int:
        resolved = 0
        for tid in thread_ids:
            try:
                await self._request(
                    "PUT", f"{self._mr(pr_info)}/discussions/{tid}", data={"resolved": "true"}
                )
                resolved += 1
            except ProviderError as exc:
                logger.warning("Failed to resolve discussion %s: %s", tid, exc)
        return resolved

    async def resolve_outdated_review_threads(self, pr_info: PRInfo) -> int:
        # GitLab's REST API doesn't flag a discussion as "outdated", and
        # resolving every unresolved bot thread would also clear still-valid
        # ones. We rely on the engine's already-posted dedup instead, so this
        # is intentionally a no-op for v1.
        return 0

    async def get_thread_id_for_comment(self, comment_node_id: str, pr_info: PRInfo) -> str | None:
        try:
            discussions = await self._discussions(pr_info)
        except Exception:
            return None
        for disc in discussions:
            for note in disc.get("notes", []):
                if str(note.get("id")) == str(comment_node_id):
                    return str(disc["id"])
        return None

    async def get_review_comments(
        self, pr_info: PRInfo, bot_login: str
    ) -> list[HumanReviewComment]:
        try:
            discussions = await self._discussions(pr_info)
        except Exception as e:
            raise ProviderError(f"Failed to fetch human review comments: {e}") from e
        own_login = await self._self_username()
        out: list[HumanReviewComment] = []
        for disc in discussions:
            notes = disc.get("notes", [])
            human_acknowledgement = any(
                not is_own_review((note.get("author") or {}).get("username", ""), own_login)
                and classify_review_comment(
                    (note.get("author") or {}).get("username", ""),
                    note.get("body") or "",
                    account_type=(
                        "Bot"
                        if (note.get("author") or {}).get("bot")
                        else (note.get("author") or {}).get("type", "")
                    ),
                    bot_login=bot_login,
                )
                == "human_review"
                and _is_clear_agreement_reply(note.get("body") or "")
                for note in notes[1:]
            )
            for index, note in enumerate(notes):
                pos = note.get("position")
                author_data = note.get("author") or {}
                author = author_data.get("username", "")
                if not pos or note.get("system"):
                    continue
                out.append(
                    HumanReviewComment(
                        path=pos.get("new_path") or pos.get("old_path") or "",
                        line=int(pos.get("new_line") or pos.get("old_line") or 0),
                        body=note.get("body") or "",
                        author=author,
                        account_type=(
                            "Bot" if author_data.get("bot") else author_data.get("type", "")
                        ),
                        own_comment=(
                            is_own_review(author, bot_login) or is_own_review(author, own_login)
                        ),
                        # Discussion ordering is the GitLab reply linkage.  A
                        # resolved_by identity is sufficient even without text.
                        human_acted=(
                            index == 0
                            and classify_review_comment(
                                author,
                                note.get("body") or "",
                                account_type=(
                                    "Bot" if author_data.get("bot") else author_data.get("type", "")
                                ),
                                bot_login=bot_login,
                            )
                            == "bot_review"
                            and (
                                human_acknowledgement
                                or bool(
                                    note.get("resolved")
                                    and (note.get("resolved_by") or {}).get("username")
                                    and not is_own_review(
                                        (note.get("resolved_by") or {}).get("username", ""),
                                        own_login,
                                    )
                                    and classify_review_comment(
                                        (note.get("resolved_by") or {}).get("username", ""),
                                        "",
                                        account_type=(
                                            "Bot"
                                            if (note.get("resolved_by") or {}).get("bot")
                                            else (note.get("resolved_by") or {}).get("type", "")
                                        ),
                                        bot_login=bot_login,
                                    )
                                    == "human_review"
                                )
                            )
                        ),
                    )
                )
        return out

    async def get_human_review_comments(
        self, pr_info: PRInfo, bot_login: str
    ) -> list[HumanReviewComment]:
        return [
            comment
            for comment in await self.get_review_comments(pr_info, bot_login)
            if not comment.own_comment
            and classify_review_comment(
                comment.author, comment.body, account_type=comment.account_type, bot_login=bot_login
            )
            == "human_review"
        ]

    # ── labels ──────────────────────────────────────────────────────

    async def get_pr_description(self, pr_info: PRInfo) -> str:
        resp = await self._request("GET", self._mr(pr_info))
        return (resp.json() or {}).get("description") or ""

    async def update_pr_description(self, pr_info: PRInfo, body: str) -> None:
        await self._request("PUT", self._mr(pr_info), data={"description": body})

    async def add_label(self, pr_info: PRInfo, label: str) -> None:
        await self._request("PUT", self._mr(pr_info), data={"add_labels": label})

    async def remove_label(self, pr_info: PRInfo, label: str) -> None:
        # GitLab returns 200 and ignores a remove_labels name that is not on
        # the MR, so resume can clear the current pause label and the older
        # one when only one is present. 404 means the MR itself is missing.
        await self._request(
            "PUT",
            self._mr(pr_info),
            data={"remove_labels": label},
        )


def _next_link(link_header: str) -> str | None:
    """Extract the rel="next" URL from a Link header."""
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' in part:
            return part.split(";")[0].strip().strip("<>")
    return None
