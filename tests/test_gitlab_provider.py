"""Tests for GitLabProvider (mira.providers.gitlab)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from mira.exceptions import ProviderError
from mira.models import PRInfo, ReviewComment, ReviewResult, Severity
from mira.providers import create_provider
from mira.providers.gitlab import GitLabProvider, _build_unified_diff, parse_mr_url
from tests.review_render import rendered


class _FakeResp:
    def __init__(self, status=200, json_data=None, text="", headers=None):
        self.status_code = status
        self._json = json_data
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, method, url, **kw):
        return self._handler(method, url, **kw)

    async def get(self, url, **kw):
        return self._handler("GET", url, **kw)


def _patch(handler):
    return patch("mira.providers.gitlab.httpx.AsyncClient", lambda *a, **k: _FakeClient(handler))


_PR = PRInfo(
    title="t",
    description="d",
    base_branch="main",
    head_branch="feat",
    url="u",
    number=7,
    owner="group/sub",
    repo="proj",
    head_sha="abc",
)


class TestParseMrUrl:
    def test_full_url_nested_group(self):
        owner, repo, iid = parse_mr_url("https://gitlab.com/group/sub/proj/-/merge_requests/42")
        assert owner == "group/sub"
        assert repo == "proj"
        assert iid == 42

    def test_shorthand(self):
        assert parse_mr_url("group/proj!13") == ("group", "proj", 13)

    def test_invalid(self):
        with pytest.raises(ProviderError):
            parse_mr_url("not-a-url")


class TestBuildUnifiedDiff:
    def test_headers_prepended(self):
        changes = [{"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1 +1 @@\n-x\n+y\n"}]
        out = _build_unified_diff(changes)
        assert "--- a/a.py" in out
        assert "+++ b/a.py" in out
        assert "@@ -1 +1 @@" in out

    def test_added_file_uses_devnull(self):
        changes = [
            {
                "old_path": "n.py",
                "new_path": "n.py",
                "new_file": True,
                "diff": "@@ -0,0 +1 @@\n+x\n",
            }
        ]
        out = _build_unified_diff(changes)
        assert "--- /dev/null" in out
        assert "+++ b/n.py" in out
        assert "new file mode" in out

    def test_added_file_parses_as_single_file(self):
        # Regression: a `diff --git` header + /dev/null without a file-mode line
        # makes unidiff emit the file twice (the empty entry then clobbers the
        # real line ranges, so every finding is dropped). The mode line fixes it.
        from mira.core.diff_parser import parse_diff

        changes = [
            {
                "old_path": "n.py",
                "new_path": "n.py",
                "new_file": True,
                "diff": "@@ -0,0 +1,2 @@\n+import os\n+x = 1\n",
            }
        ]
        files = parse_diff(_build_unified_diff(changes)).files
        assert len(files) == 1
        assert files[0].path == "n.py"
        assert len(files[0].hunks) == 1


class TestActedBotReviewEvidence:
    @pytest.mark.asyncio
    async def test_human_agreement_or_resolver_marks_only_bot_root(self, monkeypatch):
        provider = GitLabProvider("tok")

        async def discussions(_pr):
            return [
                {
                    "notes": [
                        {
                            "id": 1,
                            "body": "Flag this issue",
                            "position": {"new_path": "app.py", "new_line": 4},
                            "author": {"username": "review-bot", "bot": True},
                            "resolved_by": {"username": "dev"},
                        },
                        {
                            "id": 2,
                            "body": "Good catch, thanks.",
                            "position": {"new_path": "app.py", "new_line": 4},
                            "author": {"username": "dev"},
                        },
                    ]
                },
                {
                    "notes": [
                        {
                            "id": 3,
                            "body": "Another flag",
                            "position": {"new_path": "app.py", "new_line": 8},
                            "author": {"username": "review-bot", "bot": True},
                        },
                        {
                            "id": 4,
                            "body": "I changed something elsewhere.",
                            "position": {"new_path": "app.py", "new_line": 8},
                            "author": {"username": "dev"},
                        },
                    ]
                },
            ]

        monkeypatch.setattr(provider, "_discussions", discussions)
        comments = await provider.get_review_comments(_PR, "review-bot")
        bot_comments = [comment for comment in comments if comment.author == "review-bot"]
        assert [comment.human_acted for comment in bot_comments] == [True, False]


class TestGetPrInfo:
    @pytest.mark.asyncio
    async def test_maps_iid_and_branches(self):
        def handler(method, url, **kw):
            return _FakeResp(
                json_data={
                    "title": "Add feature",
                    "description": "body",
                    "target_branch": "main",
                    "source_branch": "feat",
                    "web_url": "https://gitlab.com/g/p/-/merge_requests/7",
                    "sha": "deadbeef",
                }
            )

        with _patch(handler):
            info = await GitLabProvider("tok").get_pr_info(
                "https://gitlab.com/g/p/-/merge_requests/7"
            )
        assert info.number == 7
        assert info.base_branch == "main"
        assert info.head_branch == "feat"
        assert info.head_sha == "deadbeef"


class TestPostReview:
    @pytest.mark.asyncio
    async def test_inline_position_payload(self):
        calls = []

        def handler(method, url, **kw):
            calls.append((method, url, kw.get("data")))
            if url.endswith("/changes"):
                return _FakeResp(
                    json_data={
                        "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "h"},
                        "changes": [],
                    }
                )
            return _FakeResp(status=201, json_data={"id": 1})

        result = ReviewResult(
            comments=[
                ReviewComment(
                    path="a.py",
                    line=10,
                    end_line=None,
                    severity=Severity.WARNING,
                    category="bug",
                    title="x",
                    body="y",
                    confidence=0.9,
                )
            ],
            summary="",
            key_issues=[],
        )
        with _patch(handler):
            await GitLabProvider("tok").post_review(_PR, rendered(result))

        disc = next(c for c in calls if c[1].endswith("/discussions"))
        data = disc[2]
        assert data["position[new_line]"] == "10"
        assert data["position[base_sha]"] == "b"
        assert data["position[new_path]"] == "a.py"

    @pytest.mark.asyncio
    async def test_falls_back_to_note_on_400(self):
        calls = []

        def handler(method, url, **kw):
            calls.append((method, url, kw.get("data")))
            if url.endswith("/changes"):
                return _FakeResp(json_data={"diff_refs": {}, "changes": []})
            if url.endswith("/discussions"):
                return _FakeResp(status=400, text="line not in diff")
            return _FakeResp(status=201, json_data={"id": 1})  # /notes

        result = ReviewResult(
            comments=[
                ReviewComment(
                    path="a.py",
                    line=10,
                    end_line=None,
                    severity=Severity.WARNING,
                    category="bug",
                    title="x",
                    body="y",
                    confidence=0.9,
                )
            ],
            summary="",
            key_issues=[],
        )
        with _patch(handler):
            await GitLabProvider("tok").post_review(_PR, rendered(result))

        # The inline 400 should have produced a plain note containing the path.
        notes = [c for c in calls if c[1].endswith("/notes")]
        assert any("a.py:10" in (c[2] or {}).get("body", "") for c in notes)


class TestCompareDiff:
    @pytest.mark.asyncio
    async def test_builds_diff_from_compare(self):
        def handler(method, url, **kw):
            assert "from=base1" in url and "to=head2" in url
            return _FakeResp(
                json_data={
                    "diffs": [
                        {"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1 +1 @@\n-x\n+y\n"}
                    ]
                }
            )

        with _patch(handler):
            out = await GitLabProvider("tok").get_compare_diff(_PR, "base1", "head2")
        assert "--- a/a.py" in out and "@@ -1 +1 @@" in out

    @pytest.mark.asyncio
    async def test_identical_shas_returns_empty(self):
        out = await GitLabProvider("tok").get_compare_diff(_PR, "x", "x")
        assert out == ""


class TestResolveThreads:
    @pytest.mark.asyncio
    async def test_puts_resolved_true(self):
        calls = []

        def handler(method, url, **kw):
            calls.append((method, url, kw.get("data")))
            return _FakeResp(status=200, json_data={})

        with _patch(handler):
            n = await GitLabProvider("tok").resolve_threads(_PR, ["d1", "d2"])
        assert n == 2
        assert all(c[2] == {"resolved": "true"} for c in calls)
        assert all("/discussions/" in c[1] for c in calls)


class TestDiscussionRootBody:
    @pytest.mark.asyncio
    async def test_returns_first_note(self):
        def handler(method, url, **kw):
            assert "/discussions/abc" in url
            return _FakeResp(
                json_data={"notes": [{"body": "original suggestion"}, {"body": "reply"}]}
            )

        with _patch(handler):
            body = await GitLabProvider("tok").get_discussion_root_body(_PR, "abc")
        assert body == "original suggestion"

    @pytest.mark.asyncio
    async def test_empty_on_error(self):
        def handler(method, url, **kw):
            return _FakeResp(status=404, text="nope")

        with _patch(handler):
            assert await GitLabProvider("tok").get_discussion_root_body(_PR, "abc") == ""


class TestBotThreadIdentity:
    @pytest.mark.asyncio
    async def test_matches_token_user_not_configured_name(self):
        # The bot posts as the access-token user (project_99_bot_x), which is
        # unrelated to the configured display name "mira". Dedup/resolve must
        # still recognise its own threads.
        discussions = [
            {
                "id": "d1",
                "notes": [
                    {
                        "author": {"username": "project_99_bot_x"},
                        "position": {"new_path": "a.py", "new_line": 5},
                        "body": "bot finding",
                        "resolved": False,
                    }
                ],
            },
            {
                "id": "d2",
                "notes": [
                    {
                        "author": {"username": "alice"},
                        "position": {"new_path": "a.py", "new_line": 9},
                        "body": "human note",
                        "resolved": False,
                    }
                ],
            },
        ]

        def handler(method, url, **kw):
            if url.endswith("/user"):
                return _FakeResp(json_data={"username": "project_99_bot_x"})
            return _FakeResp(json_data=discussions)

        with _patch(handler):
            threads = await GitLabProvider("tok").get_unresolved_bot_threads(_PR, "mira")
        assert [t.thread_id for t in threads] == ["d1"]


class TestGetFileContent:
    @pytest.mark.asyncio
    async def test_returns_raw_body(self):
        def handler(method, url, **kw):
            assert "/repository/files/" in url and "/raw?ref=" in url
            return _FakeResp(text="x = 1\n")

        with _patch(handler):
            body = await GitLabProvider("tok").get_file_content(_PR, "a.py", "feat")
        assert body == "x = 1\n"

    @pytest.mark.asyncio
    async def test_missing_file_returns_empty(self):
        def handler(method, url, **kw):
            return _FakeResp(status=404, text="not found")

        with _patch(handler):
            assert await GitLabProvider("tok").get_file_content(_PR, "gone.py", "feat") == ""


class TestGetRepoTree:
    @pytest.mark.asyncio
    async def test_lists_blob_paths_only(self):
        def handler(method, url, **kw):
            assert "/repository/tree" in url
            return _FakeResp(
                json_data=[
                    {"type": "blob", "path": "a.py"},
                    {"type": "tree", "path": "pkg"},
                    {"type": "blob", "path": "pkg/b.py"},
                ]
            )

        with _patch(handler):
            paths = await GitLabProvider("tok").get_repo_tree(_PR, "main")
        assert paths == ["a.py", "pkg/b.py"]


class TestGetFileHistory:
    @pytest.mark.asyncio
    async def test_maps_commits(self):
        def handler(method, url, **kw):
            assert "/repository/commits" in url
            return _FakeResp(
                json_data=[
                    {
                        "short_id": "abc1234",
                        "message": "fix thing\n\ndetails",
                        "author_name": "Alice",
                        "authored_date": "2026-01-01",
                    }
                ]
            )

        with _patch(handler):
            hist = await GitLabProvider("tok").get_file_history(_PR, ["a.py"], max_per_file=5)
        entry = hist["a.py"][0]
        assert entry.sha == "abc1234"
        assert entry.author == "Alice"
        assert entry.message == "fix thing"

    @pytest.mark.asyncio
    async def test_empty_paths_short_circuits(self):
        with _patch(lambda *a, **k: _FakeResp(json_data=[])):
            assert await GitLabProvider("tok").get_file_history(_PR, []) == {}


class TestGetRepoPermission:
    @pytest.mark.asyncio
    async def test_looks_up_member_by_username(self):
        def handler(method, url, **kw):
            assert "/members/all" in url
            assert "query=alice" in url
            return _FakeResp(json_data=[{"username": "alice", "access_level": 30}])

        with _patch(handler):
            permission = await GitLabProvider("tok").get_repo_permission("group", "proj", "alice")
        assert permission == "write"

    @pytest.mark.asyncio
    async def test_looks_up_member_by_user_id(self):
        def handler(method, url, **kw):
            assert "/members/all/42" in url
            return _FakeResp(json_data={"username": "alice", "access_level": 20})

        with _patch(handler):
            permission = await GitLabProvider("tok").get_repo_permission(
                "group", "proj", "alice", user_id=42
            )
        assert permission == "read"

    @pytest.mark.asyncio
    async def test_missing_member_is_none(self):
        def handler(method, url, **kw):
            return _FakeResp(json_data=[])

        with _patch(handler):
            permission = await GitLabProvider("tok").get_repo_permission("group", "proj", "alice")
        assert permission == "none"

    @pytest.mark.asyncio
    async def test_missing_user_id_is_none(self):
        def handler(method, url, **kw):
            return _FakeResp(status=404, json_data={})

        with _patch(handler):
            permission = await GitLabProvider("tok").get_repo_permission(
                "group", "proj", "alice", user_id=42
            )
        assert permission == "none"


class TestRemoveLabel:
    @pytest.mark.asyncio
    async def test_missing_label_is_success(self):
        seen: dict[str, object] = {}

        def handler(method, url, **kw):
            seen["method"] = method
            seen["url"] = url
            seen["data"] = kw.get("data")
            return _FakeResp(status=200, text="")

        with _patch(handler):
            await GitLabProvider("tok").remove_label(_PR, "kory-source-paused")

        assert seen["method"] == "PUT"
        assert seen["url"].endswith("/merge_requests/7")
        assert seen["data"] == {"remove_labels": "kory-source-paused"}

    @pytest.mark.asyncio
    async def test_missing_merge_request_is_an_error(self):
        def handler(method, url, **kw):
            return _FakeResp(status=404, text="404 Not found")

        with _patch(handler), pytest.raises(ProviderError):
            await GitLabProvider("tok").remove_label(_PR, "kory-source-paused")


class TestRegistry:
    def test_create_provider_gitlab(self):
        assert isinstance(create_provider("gitlab", "tok"), GitLabProvider)


def _one_finding() -> ReviewResult:
    return ReviewResult(
        comments=[
            ReviewComment(
                path="a.py",
                line=10,
                end_line=None,
                severity=Severity.BLOCKER,
                category="bug",
                title="inline finding",
                body="y",
                confidence=0.9,
            )
        ],
        summary="",
        key_issues=[],
    )


class TestPostReviewReviewedVersion:
    """Discussions use all three SHAs of one diff version: the reviewed one."""

    @staticmethod
    def _handler(calls, versions, note_status=201):
        def handler(method, url, **kw):
            calls.append((method, url, kw.get("data")))
            if url.endswith("/changes"):
                return _FakeResp(
                    json_data={
                        "diff_refs": {"base_sha": "b2", "start_sha": "s2", "head_sha": "new"},
                        "changes": [],
                    }
                )
            if "/versions" in url:
                return _FakeResp(json_data=versions)
            if url.endswith("/notes"):
                return _FakeResp(status=note_status, json_data={"id": 1}, text="denied")
            return _FakeResp(status=201, json_data={"id": 1})

        return handler

    @pytest.mark.asyncio
    async def test_older_reviewed_head_uses_that_versions_three_shas(self):
        calls: list = []
        versions = [
            {"head_commit_sha": "new", "base_commit_sha": "b2", "start_commit_sha": "s2"},
            {"head_commit_sha": "old", "base_commit_sha": "b1", "start_commit_sha": "s1"},
        ]
        with _patch(self._handler(calls, versions)):
            await GitLabProvider("tok").post_review(_PR, rendered(_one_finding(), commit_sha="old"))

        disc = next(c for c in calls if c[1].endswith("/discussions"))[2]
        assert (
            disc["position[base_sha]"],
            disc["position[start_sha]"],
            disc["position[head_sha]"],
        ) == ("b1", "s1", "old")

    @pytest.mark.asyncio
    async def test_no_matching_version_posts_every_finding_in_one_note(self):
        calls: list = []
        versions = [{"head_commit_sha": "new", "base_commit_sha": "b2", "start_commit_sha": "s2"}]
        with _patch(self._handler(calls, versions)):
            await GitLabProvider("tok").post_review(_PR, rendered(_one_finding(), commit_sha="old"))

        assert not [c for c in calls if c[1].endswith("/discussions")]
        notes = [c for c in calls if c[1].endswith("/notes")]
        assert len(notes) == 1
        assert "inline finding" in notes[0][2]["body"]

    @pytest.mark.asyncio
    async def test_versions_list_failure_raises_and_writes_nothing(self):
        calls: list = []
        base = self._handler(calls, [])

        def handler(method, url, **kw):
            if "/versions" in url:
                calls.append((method, url, None))
                return _FakeResp(status=500)
            return base(method, url, **kw)

        with _patch(handler), pytest.raises(ProviderError, match="diff versions"):
            await GitLabProvider("tok").post_review(_PR, rendered(_one_finding(), commit_sha="old"))

        assert not [c for c in calls if c[1].endswith(("/notes", "/discussions"))]

    @pytest.mark.asyncio
    async def test_failed_summary_note_raises_before_any_discussion(self):
        calls: list = []
        result = ReviewResult(
            comments=_one_finding().comments,
            summary="Found issues",
            key_issues=[],
        )
        with _patch(self._handler(calls, [], note_status=403)), pytest.raises(ProviderError):
            await GitLabProvider("tok").post_review(_PR, rendered(result, commit_sha="new"))

        assert not [c for c in calls if c[1].endswith("/discussions")]

    @pytest.mark.asyncio
    async def test_inline_finding_that_cannot_be_posted_at_all_raises(self):
        calls: list = []
        base = self._handler(calls, [])
        notes = 0

        def handler(method, url, **kw):
            nonlocal notes
            if url.endswith("/discussions"):
                calls.append((method, url, kw.get("data")))
                return _FakeResp(status=400, text="line not in diff")
            if url.endswith("/notes"):
                notes += 1
                if notes > 1:  # the summary note lands; the finding's fallback fails
                    return _FakeResp(status=403, text="denied")
            return base(method, url, **kw)

        result = ReviewResult(comments=_one_finding().comments, summary="Found issues")
        with _patch(handler), pytest.raises(ProviderError):
            await GitLabProvider("tok").post_review(_PR, rendered(result, commit_sha="new"))

    @pytest.mark.asyncio
    async def test_failed_review_body_note_raises(self):
        """A body-only review (finding outside the diff) must not vanish silently."""
        calls: list = []
        result = _one_finding()
        with _patch(self._handler(calls, [], note_status=403)), pytest.raises(ProviderError):
            await GitLabProvider("tok").post_review(
                _PR, rendered(result, diff_text="", commit_sha="new")
            )


@pytest.mark.asyncio
async def test_retry_after_partial_failure_does_not_duplicate_what_landed():
    """First discussion lands, the second finding fails everywhere: a retry adds nothing twice."""
    posted_discussions: list[dict] = []
    writes: list[tuple[str, str]] = []

    def handler(method, url, **kw):
        data = kw.get("data") or {}
        if url.endswith("/changes"):
            return _FakeResp(
                json_data={
                    "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "new"},
                    "changes": [],
                }
            )
        if method == "GET" and url.endswith("/user"):
            return _FakeResp(json_data={"username": "review-bot"})
        if method == "GET" and "/discussions" in url:
            return _FakeResp(json_data=list(posted_discussions))
        if url.endswith("/discussions"):
            writes.append(("discussion", data["position[new_path]"]))
            if data["position[new_path]"] == "b.py":
                return _FakeResp(status=400, text="line not in diff")
            posted_discussions.append(
                {
                    "notes": [
                        {
                            "body": data["body"],
                            "author": {"username": "review-bot"},
                            "position": {
                                "new_path": data["position[new_path]"],
                                "new_line": int(data["position[new_line]"]),
                                "head_sha": data["position[head_sha]"],
                            },
                        }
                    ]
                }
            )
            return _FakeResp(status=201, json_data={"id": 1})
        if url.endswith("/notes"):
            body = data.get("body", "")
            if body.startswith("**`b.py"):
                writes.append(("fallback", "b.py"))
                return _FakeResp(status=403, text="denied")
            writes.append(("note", ""))
            posted_discussions.append(
                {"notes": [{"body": body, "author": {"username": "review-bot"}}]}
            )
            return _FakeResp(status=201, json_data={"id": 2})
        return _FakeResp(status=201, json_data={"id": 1})

    result = ReviewResult(
        comments=[
            ReviewComment(
                path=path,
                line=10,
                end_line=None,
                severity=Severity.WARNING,
                category="bug",
                title=f"finding in {path}",
                body="y",
                confidence=0.9,
            )
            for path in ("a.py", "b.py")
        ],
        summary="Found issues",
    )
    review = rendered(result, commit_sha="new")
    with _patch(handler):
        for _ in range(2):
            with pytest.raises(ProviderError):
                await GitLabProvider("tok").post_review(_PR, review)

    assert writes.count(("note", "")) == 1
    assert writes.count(("discussion", "a.py")) == 1
    assert writes.count(("fallback", "b.py")) == 2


def _seeded_handler(writes, seeded):
    """A merge request that already carries ``seeded`` discussions; every write lands."""

    def handler(method, url, **kw):
        data = kw.get("data") or {}
        if url.endswith("/changes"):
            return _FakeResp(
                json_data={
                    "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "new"},
                    "changes": [],
                }
            )
        if method == "GET" and url.endswith("/user"):
            return _FakeResp(json_data={"username": "review-bot"})
        if method == "GET" and "/discussions" in url:
            return _FakeResp(json_data=seeded)
        if url.endswith("/discussions"):
            writes.append(("discussion", data["body"]))
        elif url.endswith("/notes"):
            writes.append(("note", data.get("body", "")))
        return _FakeResp(status=201, json_data={"id": 1})

    return handler


def _diff_note(author: str, body: str) -> dict:
    return {
        "notes": [
            {
                "body": body,
                "author": {"username": author},
                "position": {"new_path": "a.py", "new_line": 10, "head_sha": "new"},
            }
        ]
    }


@pytest.mark.asyncio
async def test_other_users_notes_never_suppress_a_review_write():
    result = ReviewResult(comments=_one_finding().comments, summary="Found issues")
    review = rendered(result, commit_sha="new")
    (item,) = review.inline
    seeded = [
        _diff_note("participant", item.body),
        {"notes": [{"body": review.body, "author": {"username": "participant"}}]},
    ]
    writes: list = []
    with _patch(_seeded_handler(writes, seeded)):
        await GitLabProvider("tok").post_review(_PR, review)

    assert ("note", review.body) in writes
    assert ("discussion", item.body) in writes


@pytest.mark.asyncio
async def test_a_different_own_note_on_the_same_line_does_not_stand_in():
    result = ReviewResult(comments=_one_finding().comments, summary="")
    review = rendered(result, commit_sha="new")
    (item,) = review.inline
    writes: list = []
    seeded = [_diff_note("review-bot", "an earlier, different finding")]
    with _patch(_seeded_handler(writes, seeded)):
        await GitLabProvider("tok").post_review(_PR, review)

    assert writes.count(("discussion", item.body)) == 1


@pytest.mark.asyncio
async def test_own_identical_note_is_skipped_on_retry():
    result = ReviewResult(comments=_one_finding().comments, summary="")
    review = rendered(result, commit_sha="new")
    (item,) = review.inline
    writes: list = []
    with _patch(_seeded_handler(writes, [_diff_note("review-bot", item.body)])):
        await GitLabProvider("tok").post_review(_PR, review)

    assert ("discussion", item.body) not in writes
