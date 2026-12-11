import subprocess

import pytest
from scripts.next_release_tag import (
    Decision,
    decide,
    decide_for_commit,
    latest_release_tag,
    main,
    newest_green_commit,
    next_patch_tag,
)


def never(_tag: str) -> bool:
    return False


def test_latest_tag_compares_numerically_and_ignores_prereleases():
    tags = ["v0.12.9", "v0.12.47", "v0.4.1-beta3", "0.0.17", "v0.12.10", "v1.0.0-rc1", "vfoo"]
    assert latest_release_tag(tags) == "v0.12.47"


def test_next_patch_raises_only_the_patch_number():
    assert next_patch_tag(["v0.12.47", "v0.12.46"]) == "v0.12.48"
    assert next_patch_tag(["v0.9.99", "v0.10.0"]) == "v0.10.1"


def test_next_patch_without_any_release_tag_fails():
    with pytest.raises(ValueError):
        next_patch_tag(["v0.4.1-beta1", "0.0.17"])


def test_untagged_new_commit_is_released_as_next_patch():
    assert decide(["v0.12.47"], [], never) == Decision("release", tag="v0.12.48")


def test_commit_with_a_v_tag_is_skipped():
    decision = decide(["v0.12.47", "v0.12.48"], ["v0.12.48"], never)
    assert decision.action == "skip"
    assert "v0.12.48" in decision.reason


def test_commit_with_a_beta_tag_is_skipped():
    assert decide(["v0.12.47"], ["v0.12.48-beta1"], never).action == "skip"


def test_commit_already_in_the_newest_release_is_skipped():
    decision = decide(["v0.12.47"], [], lambda tag: tag == "v0.12.47")
    assert decision == Decision("skip", reason="commit is already in v0.12.47")


def test_output_lines_for_github_output():
    assert Decision("release", tag="v1.2.4").output_lines() == ["action=release", "tag=v1.2.4"]
    assert Decision("skip", reason="x").output_lines() == ["action=skip", "reason=x"]


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "ci@example.com")
    _git(tmp_path, "config", "user.name", "CI")
    _git(tmp_path, "config", "tag.gpgSign", "false")
    _git(tmp_path, "config", "commit.gpgSign", "false")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _commit(repo, message):
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_against_a_real_repository(repo, capsys):
    first = _commit(repo, "first")
    _git(repo, "tag", "v0.1.9")
    second = _commit(repo, "second")
    third = _commit(repo, "third")

    assert decide_for_commit(second) == Decision("release", tag="v0.1.10")
    assert decide_for_commit(first).action == "skip"

    # A later merge released first: the earlier commit is now inside it.
    _git(repo, "tag", "v0.1.10", third)
    assert decide_for_commit(second) == Decision("skip", reason="commit is already in v0.1.10")
    assert decide_for_commit(third).action == "skip"

    fourth = _commit(repo, "fourth")
    assert main(["--commit", fourth]) == 0
    assert capsys.readouterr().out.splitlines() == ["action=release", "tag=v0.1.11"]

    assert main(["--commit", fourth, "--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == f"would tag {fourth} as v0.1.11 and start the release"
    # The dry run changed nothing.
    assert _git(repo, "tag", "--points-at", fourth) == ""


def test_annotated_tags_count(repo):
    _commit(repo, "first")
    _git(repo, "tag", "-a", "v2.0.0", "-m", "release")
    second = _commit(repo, "second")
    assert decide_for_commit(second) == Decision("release", tag="v2.0.1")


def test_unknown_commit_fails(repo, capsys):
    _commit(repo, "first")
    assert main(["--commit", "0" * 40]) == 1
    assert "error:" in capsys.readouterr().err


def test_newest_green_commit_picks_the_first_green_on_main():
    assert newest_green_commit(["c3", "c2", "c1"], ["c1", "c2"]) == "c2"
    assert newest_green_commit(["c3", "c2"], ["zz"]) is None


def test_a_late_run_for_an_older_merge_releases_the_newest_green_merge(repo, tmp_path, capsys):
    _commit(repo, "first")
    _git(repo, "tag", "v0.3.0")
    older = _commit(repo, "older merge")
    newer = _commit(repo, "newer merge")
    red = _commit(repo, "merge whose CI is still running")
    green = tmp_path / "green-shas"
    green.write_text(f"{older}\n{newer}\n")

    assert main(["--newest-green-on", "HEAD", "--green-shas", str(green)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"commit={newer}",
        "action=release",
        "tag=v0.3.1",
    ]
    assert red != newer

    _git(repo, "tag", "v0.3.1", newer)
    assert main(["--newest-green-on", "HEAD", "--green-shas", str(green)]) == 0
    assert capsys.readouterr().out.splitlines()[:2] == [f"commit={newer}", "action=skip"]


def test_no_green_commit_on_main_is_a_skip(repo, tmp_path, capsys):
    _commit(repo, "first")
    _git(repo, "tag", "v0.3.0")
    green = tmp_path / "green-shas"
    green.write_text("0" * 40 + "\n")
    assert main(["--newest-green-on", "HEAD", "--green-shas", str(green)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "action=skip",
        "reason=no commit on HEAD passed CI",
    ]
