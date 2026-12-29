"""Default-branch reads of ``mira.registry.github_reader``."""

import httpx
import pytest

from mira.registry.github_reader import GitHubReader, GitReadError, TreeEntry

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


def repository(monkeypatch, **fields):
    """A reader of one repository, and the paths it reads."""
    seen = []

    def answer(request):
        seen.append(request.url.path)
        if "/commits/" in request.url.path:
            return httpx.Response(200, text=SHA)
        return httpx.Response(200, json={"default_branch": "main", **fields})

    return reader(monkeypatch, answer), seen


@pytest.mark.parametrize("archived, head, reads", [(False, SHA, 2), (True, None, 1)])
def test_an_archived_repository_has_no_open_head(monkeypatch, archived, head, reads):
    got, seen = repository(monkeypatch, archived=archived)
    assert got.open_head("acme/svc") == head
    assert len(seen) == reads  # Nothing is read after the archive flag.
    assert got.head("acme/svc") == SHA


@pytest.mark.parametrize("fields", [{}, {"archived": None}, {"archived": "false"}])
def test_an_unclear_archive_flag_is_a_read_error(monkeypatch, fields):
    got, seen = repository(monkeypatch, **fields)
    with pytest.raises(GitReadError, match="archived"):
        got.open_head("acme/svc")
    assert len(seen) == 1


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
