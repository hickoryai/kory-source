"""Default-branch reads of ``mira.registry.github_reader``."""

import httpx
import pytest

from mira.registry.github_reader import GitHubReader, GitReadError, Repository, TreeEntry

SHA = "a" * 40


def reader(monkeypatch, answer) -> GitHubReader:
    client = httpx.Client
    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=transport, **kw))
    return GitHubReader(lambda repo: "token", api="https://github.example.com")


def test_head_encodes_the_branch_name(monkeypatch):
    seen = []

    def answer(request):
        seen.append(request.url.raw_path)
        if b"/commits/" in request.url.raw_path:
            return httpx.Response(200, text=SHA)
        return httpx.Response(200, json={"default_branch": "release/1#x"})

    assert reader(monkeypatch, answer).head("acme/svc") == SHA
    assert seen[-1] == b"/repos/acme/svc/commits/release%2F1%23x"


@pytest.mark.parametrize(
    "extra, archived", [({}, False), ({"archived": False}, False), ({"archived": True}, True)]
)
def test_a_repository_says_whether_it_is_archived(monkeypatch, extra, archived):
    seen = []

    def answer(request):
        seen.append(request.url.path)
        if "/commits/" in request.url.path:
            return httpx.Response(200, text=SHA)
        return httpx.Response(200, json={"default_branch": "main", **extra})

    got = reader(monkeypatch, answer).repository("acme/svc")
    assert got == Repository(SHA, archived)
    assert len(seen) == 2  # The same two reads as for the head alone.


def test_tree_keeps_files_only(monkeypatch):
    entries = [{"path": "a", "sha": "1", "type": "blob"}, {"path": "d", "sha": "2", "type": "tree"}]
    got = reader(monkeypatch, lambda r: httpx.Response(200, json={"tree": entries}))
    assert got.tree("acme/svc", SHA) == {"a": TreeEntry("1")}


@pytest.mark.parametrize(
    "body", ["not json", "[]", '{"tree": [1]}', '{"tree": [{"type": "blob"}]}']
)
def test_malformed_answers_are_read_errors(monkeypatch, body):
    got = reader(monkeypatch, lambda r: httpx.Response(200, text=body))
    with pytest.raises(GitReadError):
        got.tree("acme/svc", SHA)
    with pytest.raises(GitReadError):
        got.head("acme/svc")


def test_a_token_error_shows_its_type_only(monkeypatch):
    def token_for(repo):
        raise RuntimeError("SUPERSECRET")

    with pytest.raises(GitReadError, match="RuntimeError") as err:
        GitHubReader(token_for).head("acme/svc")
    assert "SUPERSECRET" not in str(err.value)
