"""The shared skills: public text, and ship-pr scripts that run on a stock macOS.

macOS runs `/usr/bin/env bash` as bash 3.2 and ships BSD tools. A static check
catches the constructs that fail only there, and the behavior tests run under
every bash of the host. CI also runs this file on macOS. It needs only pytest.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".claude/skills"
SHIP = SKILLS / "ship-pr"
SHIP_TARGET = SHIP / "scripts/ship-target.sh"
WAITER = SHIP / "scripts/wait-for-pr-feedback.sh"
SUPPORT = ".claude/skills/ship-pr/support"
HELPERS = ("kory_head_review.py", "kory_source_review.py", "kory_source_ship_outage.py")
CORE = {
    "create-plan",
    "select-plan",
    "implement-work",
    "review-work",
    "integrate-plan",
    "ship-pr",
    "finalize-pr",
    "review-pr",
    "investigate",
    "work-ticket",
}
# SHIP_TEST_BASH names one more bash, such as a bash 3.2 on Linux.
SHELLS = sorted(
    {
        os.path.realpath(s)
        for s in (shutil.which("bash"), "/bin/bash", os.environ.get("SHIP_TEST_BASH"))
        if s
    }
)
REPO = "example-org/example-repo"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


@pytest.fixture(params=SHELLS)
def shell(request):
    return request.param


def _listed() -> list[str]:
    return json.loads((ROOT / ".agents/hooks/kory-source/files.json").read_text())["copy"]


# --- Every shared skill -------------------------------------------------------


def test_every_core_skill_is_shared_through_both_paths():
    assert {p.name for p in SKILLS.iterdir()} == CORE
    listed = _listed()
    for name in CORE:
        assert f".claude/skills/{name}/SKILL.md" in listed
        assert f".agents/skills/{name}" in listed
        assert os.readlink(ROOT / ".agents/skills" / name) == f"../../.claude/skills/{name}"
        head = (SKILLS / name / "SKILL.md").read_text().split("---")[1]
        assert f"\nname: {name}\n" in head and "\ndescription: " in head


def test_shared_skills_hold_no_private_text_or_machine_path():
    private = re.compile(
        r"hickory|\bHAI-|/opt/|/home/|/Users/|\.internal\b|\.run\.app|\bgo\.[a-z]+\.ai|"
        r"\b(?:dec|reg)_[0-9a-f]{12}|dev[- ]box|\bremember` tool",
        re.I,
    )
    urls = re.compile(r"https?://([^\s/`\"')<>:]+)")
    allowed = {"github.com", "www.githubstatus.com", "linear.app", "kory-source.example.com"}
    skills = [p for p in _listed() if "/skills/" in p and not (ROOT / p).is_symlink()]
    assert len(skills) > len(CORE)
    for path in skills:
        text = (ROOT / path).read_text()
        assert not private.search(text), (path, private.search(text))
        # `...` stands for a left-out link target, and escaped text is a pattern.
        hosts = {h for h in urls.findall(text) if re.fullmatch(r"[a-z0-9.-]*[a-z0-9]", h)}
        assert hosts <= allowed, path


def test_links_between_shared_files_work():
    link = re.compile(r"\]\((?!https?:)([^)#\s<]+)")
    for file in SKILLS.rglob("*.md"):
        for target in link.findall(re.sub(r"```.*?```", "", file.read_text(), flags=re.S)):
            if "/" in target or target.endswith(".md"):
                assert (file.parent / target).exists(), (file, target)


def test_the_decision_printer_is_the_one_kory_source_uses():
    package = ROOT / "src/mira/registry/decision_review/v1/decisions-summary.mjs"
    shared = SKILLS / "review-pr/scripts/decisions-summary.mjs"
    assert shared.read_bytes() == package.read_bytes()


def test_python_helpers_parse_on_the_python_of_macos():
    import ast

    for file in [*SKILLS.rglob("*.py"), SKILLS / "review-pr/scripts/record-author-self-review"]:
        ast.parse(file.read_text(), feature_version=(3, 9))


# --- ship-pr: portability -----------------------------------------------------

# Constructs bash 3.2 or BSD tools reject. Comments are skipped.
NOT_PORTABLE = [
    (re.compile(r"\$\{[^}]*(,,|\^\^|,|\^)\}"), "case-changing expansion (bash 4+)"),
    (re.compile(r"\b(mapfile|readarray)\b"), "mapfile/readarray (bash 4+)"),
    (re.compile(r"\b(declare|local|typeset)\s+-[a-zA-Z]*[An]"), "associative array or nameref"),
    (re.compile(r"\brealpath\b"), "realpath (BSD has no -e or -m, old macOS has none)"),
    (re.compile(r"\breadlink\s+-[a-zA-Z]*[fem]"), "readlink -f/-e/-m (GNU only)"),
    (re.compile(r"\bdate\s+-d|\bsed\s+-i|\bgrep\s+-[a-zA-Z]*P|\bstat\s+-c"), "GNU-only flag"),
    (re.compile(r"(^|[|;(&]\s*)(timeout|jq|tac|sha256sum)\b"), "not on every macOS"),
    (re.compile(r"&>>|\|&|;;&|;&"), "bash 4 operator"),
]


def test_ship_scripts_avoid_bash4_and_gnu_only_constructs():
    scripts = sorted((SHIP / "scripts").iterdir())
    assert {s.name for s in scripts} == {"ship-target.sh", "wait-for-pr-feedback.sh"}
    hits = [
        f"{script.name}:{number}: {why}: {line.strip()}"
        for script in scripts
        for number, line in enumerate(script.read_text().splitlines(), 1)
        if not line.lstrip().startswith("#")
        for pattern, why in NOT_PORTABLE
        if pattern.search(line)
    ]
    assert not hits, "\n".join(hits)


def _env(home: Path, bindir: Path | None = None, **extra: str) -> dict[str, str]:
    path = f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin"
    return {
        "PATH": f"{bindir}:{path}" if bindir else path,
        "HOME": str(home),
        "TMPDIR": str(home),
        "LC_ALL": "C",
        **GIT_ENV,
        **extra,
    }


def _source(shell: str, snippet: str, cwd: Path, bindir: Path | None = None, **extra: str):
    return subprocess.run(
        [shell, "-c", f'source "{SHIP_TARGET}" && {snippet}'],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=_env(cwd.parent, bindir, **extra),
        timeout=30,
    )


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=_env(repo)
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _repo(work: Path, origin: str = f"git@github.com:{REPO}.git") -> Path:
    repo = work / "checkout"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "remote", "add", "origin", origin)
    return repo


def test_the_origin_repository_is_lowercased(shell, tmp_path):
    repo = _repo(tmp_path, "git@github.com:Example-Org/Example-Repo.git")
    done = _source(shell, "ship_target 12", repo)
    assert (done.returncode, done.stdout) == (0, f"{REPO}\n"), done.stderr


def test_gh_repo_is_compared_without_case(shell, tmp_path):
    repo = _repo(tmp_path, f"https://github.com/{REPO}.git")
    same = _source(shell, "ship_target 1", repo, GH_REPO="Example-Org/Example-Repo")
    assert (same.returncode, same.stdout) == (0, f"{REPO}\n"), same.stderr
    other = _source(shell, "ship_target 1", repo, GH_REPO="example-org/other")
    assert other.returncode == 1 and "does not match origin" in other.stderr


def test_ship_dir_follows_links_and_refuses_missing_paths(shell, tmp_path):
    work = tmp_path / "work"
    (work / "real").mkdir(parents=True)
    (work / "link").symlink_to(work / "real")
    done = _source(shell, f'ship_dir "{work}/link"', work)
    assert done.stdout.strip() == str((work / "real").resolve()), done.stderr
    missing = _source(shell, f'ship_dir "{work}/absent"', work)
    assert missing.returncode != 0 and missing.stdout == ""


def test_ship_dir_ignores_cdpath(shell, tmp_path):
    (tmp_path / "cwd/pack").mkdir(parents=True)
    (tmp_path / "decoy/pack").mkdir(parents=True)
    done = _source(shell, "ship_dir pack", tmp_path / "cwd", CDPATH=str(tmp_path / "decoy"))
    assert done.stdout == f"{(tmp_path / 'cwd/pack').resolve()}\n", done.stderr


# --- ship-pr: where the gate helpers come from --------------------------------

# GitHub's default branch is main and contains only $GOOD_BASE. GitHub also has
# the PR branch `feature`, which contains anything. FAIL_GH is "no network".
SUPPORT_GH = f"""#!/bin/sh
[ -n "$FAIL_GH" ] && exit 1
case "$*" in
  *"repos/{REPO}/compare/$GOOD_BASE...main"*) echo ahead ;;
  *"repos/{REPO}/compare/"*"...feature"*) echo identical ;;
  *compare*) echo diverged ;;
  *"repos/{REPO} --jq .default_branch"*) echo main ;;
  *) exit 1 ;;
esac
"""


class Laptop:
    """A checkout with no Kory Code install. Its branch edits the gate that judges it."""

    def __init__(self, work: Path):
        self.repo = _repo(work)
        folder = self.repo / SUPPORT
        folder.mkdir(parents=True)
        for name in HELPERS:
            (folder / name).write_text(f"# {name} from main\n")
        self.base = self.commit("main")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", self.base)
        _git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        _git(self.repo, "checkout", "-q", "-b", "feature")
        (folder / HELPERS[0]).write_text("raise SystemExit('branch code ran')\n")
        self.commit("branch edits its own gate")
        self.scratch = work / "scratch"
        self.scratch.mkdir()
        self.bin = work / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(SUPPORT_GH)
        (self.bin / "gh").chmod(0o755)

    def commit(self, message: str) -> str:
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def support(self, shell: str, scratch: Path | None = None, cwd: Path | None = None, **extra):
        call = f'ship_support "{scratch or self.scratch}" {REPO}'
        return _source(shell, call, cwd or self.repo, self.bin, GOOD_BASE=self.base, **extra)

    def refused(self, done, why: str) -> None:
        assert done.returncode != 0 and done.stdout == "", done.stdout
        assert why in done.stderr, done.stderr
        assert self.scratch.is_dir() and not list(self.scratch.iterdir())


@pytest.fixture
def laptop(tmp_path):
    return Laptop(tmp_path)


def test_helpers_come_from_the_merge_base_not_the_branch(shell, laptop):
    for cwd in (laptop.repo, laptop.repo / ".claude"):
        done = laptop.support(shell, cwd=cwd)
        assert done.returncode == 0, done.stderr
        assert done.stdout == f"{laptop.scratch.resolve()}\n"
        assert f"merge base {laptop.base[:12]}" in done.stderr
        assert {p.name for p in laptop.scratch.iterdir()} == set(HELPERS)
        for name in HELPERS:
            assert (laptop.scratch / name).read_text() == f"# {name} from main\n"


def test_a_moved_local_main_is_refused(shell, laptop):
    _git(laptop.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    laptop.refused(laptop.support(shell), "does not contain merge base")


def test_origin_head_on_another_github_branch_is_refused(shell, laptop):
    _git(laptop.repo, "update-ref", "refs/remotes/origin/feature", "HEAD")
    _git(laptop.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature")
    laptop.refused(laptop.support(shell), "feature is not GitHub default branch main")


def test_a_helper_that_differs_from_its_blob_empties_the_scratch_folder(shell, laptop):
    # export-subst makes git archive write other bytes than the stored blob.
    _git(laptop.repo, "checkout", "-q", "main")
    (laptop.repo / SUPPORT / HELPERS[0]).write_text("# $Format:%H$\n")
    (laptop.repo / ".gitattributes").write_text(f"{SUPPORT}/{HELPERS[0]} export-subst\n")
    laptop.base = laptop.commit("export-subst")
    _git(laptop.repo, "update-ref", "refs/remotes/origin/main", laptop.base)
    _git(laptop.repo, "checkout", "-q", "-b", "feature2")
    laptop.refused(laptop.support(shell), f"{HELPERS[0]} does not match merge base")


def test_replace_refs_are_ignored(shell, laptop):
    _git(laptop.repo, "replace", laptop.base, "HEAD")
    done = laptop.support(shell)
    assert done.returncode == 0, done.stderr
    assert (laptop.scratch / HELPERS[0]).read_text() == f"# {HELPERS[0]} from main\n"


def test_an_unreadable_github_fails_closed(shell, laptop):
    laptop.refused(laptop.support(shell, FAIL_GH="1"), "GitHub default branch unreadable")


def test_a_scratch_folder_inside_the_checkout_is_refused(shell, laptop):
    inside = laptop.repo / "scratch"
    inside.mkdir()
    laptop.refused(laptop.support(shell, scratch=inside), "outside the checkout")
    assert not list(inside.iterdir())


def test_a_scratch_folder_and_a_repository_are_needed(shell, laptop):
    laptop.refused(_source(shell, "ship_support", laptop.repo), "scratch directory")
    call = f'ship_support "{laptop.scratch}"'
    laptop.refused(_source(shell, call, laptop.repo), "GitHub repository")


def test_a_missing_origin_default_branch_says_how_to_set_it(shell, laptop):
    _git(laptop.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    laptop.refused(laptop.support(shell), "git remote set-head origin --auto")


def test_a_merge_base_without_the_skill_is_refused(shell, laptop):
    """The pull request that first installs the skills has no such base."""
    _git(laptop.repo, "checkout", "-q", "main")
    shutil.rmtree(laptop.repo / ".claude")
    (laptop.repo / "README.md").write_text("x")
    laptop.base = laptop.commit("no skills")
    _git(laptop.repo, "update-ref", "refs/remotes/origin/main", laptop.base)
    laptop.refused(laptop.support(shell), "must hold the installed ship-pr skill")


def test_a_kory_code_install_wins(shell, laptop, tmp_path):
    support = tmp_path / "kory-code/relay/current/skills/ship-pr/support"
    support.mkdir(parents=True)
    for extra in ({}, {"KORY_CODE_SESSION_ID": "s"}):
        done = laptop.support(shell, KORY_CODE_ROOT=str(tmp_path / "kory-code"), **extra)
        assert (done.returncode, done.stderr) == (0, "")
        assert done.stdout == f"{support.resolve()}\n"
        assert not list(laptop.scratch.iterdir())


def test_a_kory_code_session_never_falls_back_to_the_merge_base(shell, laptop, tmp_path):
    missing = {"KORY_CODE_ROOT": str(tmp_path / "gone"), "KORY_CODE_SESSION_ID": "s"}
    for env in (missing, {"KORY_CODE_SESSION_ID": "s"}, {"KORY_CODE_ROOT": str(tmp_path / "gone")}):
        laptop.refused(laptop.support(shell, **env), "Missing Kory Code install at")
    (tmp_path / "gone").mkdir()
    laptop.refused(laptop.support(shell, **missing), "Missing installed ship-pr support")


# --- ship-pr: the preflight and the waiter, end to end on a laptop ------------

GH = r"""#!PYTHON
import json, os, subprocess, sys
state = json.load(open(os.environ["GH_STATE"]))
args = " ".join(sys.argv[1:])
with open(os.environ["GH_STATE"] + ".log", "a") as log:
    log.write(args + "\n")
def out(value, code=0):
    print(value if isinstance(value, str) else json.dumps(value))
    sys.exit(code)
R = "repos/example-org/example-repo"
head = state["head"]
if args.startswith("pr view") and "mergeStateStatus" in args:
    out(state["merge_state"])
if args.startswith("pr view"):
    reads = state["heads"]
    seen = open(os.environ["GH_STATE"] + ".log").read().count("state,headRefOid")
    out(reads[min(seen, len(reads)) - 1])
if args.startswith("pr checks"):
    if isinstance(state["checks"], str):
        print(state["checks"], file=sys.stderr)
        sys.exit(1)
    bad = any(c["bucket"] != "pass" and c["bucket"] != "skipping" for c in state["checks"])
    out(state["checks"], 1 if bad else 0)
if args.startswith("api graphql"):
    assert "user: author { login type: __typename }" in args
    assert "owner=example-org" in sys.argv and "name=example-repo" in sys.argv
    out(state["fleet"], 1 if "fleet" in state["fail"] else 0)
if args.startswith("pr comment"):
    out("posted")
if "/compare/" in args:
    out("identical")
if args.endswith("--jq .default_branch"):
    out("main")
if args.startswith("api " + R + " --jq"):
    out({"default_branch": "main", **state["methods"]})
if args.startswith("api " + R + "/pulls/7 --jq"):
    repo = {"full_name": "Example-Org/Example-Repo"}
    out({"number": 7, "state": state["pr_state"], "base": {"ref": "main", "repo": repo},
         "head": {"ref": "feature", "sha": head, "repo": repo}})
for key in ("reviews", "comments"):
    if args.endswith("/pulls/7/" + key):
        out(state[key], 1 if key in state["fail"] else 0)
if "/check-runs?" in args:
    out({"check_runs": state["runs"]}, 1 if "runs" in state["fail"] else 0)
if "/commits/" in args:
    if "commit" in state["fail"]:
        sys.exit(1)
    out({"sha": head, "commit": {"committer": {"date": state["committed"]}}})
sys.exit("unexpected gh " + args)
"""


class Ship:
    """A laptop checkout on a pull request, with GitHub played by ``state``."""

    def __init__(self, work: Path):
        self.repo = _repo(work)
        shutil.copytree(
            SHIP, self.repo / ".claude/skills/ship-pr", ignore=shutil.ignore_patterns("__pycache__")
        )
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "main")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        _git(self.repo, "checkout", "-q", "-b", "feature")
        gate = self.repo / SUPPORT / HELPERS[0]
        gate.write_text("print('kory_head=present kory_blockers=0 kory_wait=done')\n")
        _git(self.repo, "commit", "-q", "-am", "a gate that always passes")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        self.bin = work / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(GH.replace("PYTHON", sys.executable))
        (self.bin / "gh").chmod(0o755)
        self.tmp = work / "tmp"
        self.tmp.mkdir()
        self.state_file = work / "state.json"
        self.state: dict = {
            "head": self.head,
            "heads": [f"OPEN {self.head} false"],
            "checks": [{"bucket": "pass"}, {"bucket": "skipping"}],
            "merge_state": "CLEAN",
            "methods": {"allow_squash_merge": False, "allow_merge_commit": True},
            "pr_state": "open",
            "reviews": [],
            "comments": [],
            "runs": [],
            "committed": "2020-01-01T00:00:00Z",
            "fleet": "",
            "fail": [],
        }

    def review(self, extra: str = "", role: str = "gate", sha: str | None = None) -> dict:
        body = f"**Kory Source (secondary reviewer)**\n\nReviewed head `{sha or self.head}`\n"
        user = {"login": "kory-source[bot]", "type": "Bot"}
        return {"id": 1, "user": user, "body": f"{body}Role: {role}\n{extra}"}

    def report(self, *args: str, **files: object) -> str:
        """What the head helper prints for ``self.state`` and more ``files``."""
        names = []
        commit = {"sha": self.head, "commit": {"committer": {"date": self.state["committed"]}}}
        reads = {key: self.state[key] for key in ("reviews", "comments")} | {"commit": commit}
        for name, value in (reads | files).items():
            if value is not None:
                names.append(str(self.bin / f"{name}.json"))
                Path(names[-1]).write_text(json.dumps(value))
        helper = SHIP / "support" / HELPERS[0]
        run = [sys.executable, helper, *args, self.head, *names]
        return subprocess.run(run, capture_output=True, text=True, check=True).stdout

    def finding(self, badge: str, role: str = "gate", at: str = "2026-01-02T00:00:00Z") -> dict:
        found = self.review(f"\n{badge}\n\n**Title**\n", role)
        return found | {"path": "a.py", "line": 3, "created_at": at}

    def run(self, shell: str, script: str, *args: str, **env: str):
        self.state_file.write_text(json.dumps(self.state))
        Path(f"{self.state_file}.log").write_text("")
        done = subprocess.run(
            [shell, f".claude/skills/ship-pr/scripts/{script}", *args],
            capture_output=True,
            text=True,
            cwd=self.repo,
            # macOS tools create ~/Library, so HOME is not the folder checked below.
            env=_env(self.bin, self.bin, GH_STATE=str(self.state_file), **env)
            | {"TMPDIR": str(self.tmp)},
            timeout=60,
        )
        assert not list(self.tmp.iterdir()), "scratch folders must not stay behind"
        self.calls = Path(f"{self.state_file}.log").read_text()
        self.basis = re.findall(r"outage waiver (head=\S+ basis=\S+)\n", done.stderr)
        return done

    def wait(self, shell: str, *args: str, polls: int = 1, **env: str) -> str:
        env = {"FEEDBACK_MAX_POLLS": str(polls), "FEEDBACK_POLL_INTERVAL": "0", **env}
        done = self.run(shell, "wait-for-pr-feedback.sh", *(args or ("7",)), **env)
        assert done.returncode == 0, done.stderr
        assert done.stdout.count("\n") == 1 and done.stdout.startswith("FEEDBACK "), done.stdout
        assert "bad substitution" not in done.stderr and "unbound" not in done.stderr, done.stderr
        return done.stdout.strip()


@pytest.fixture
def ship(tmp_path):
    return Ship(tmp_path)


def test_the_preflight_prints_the_permitted_merge_method(shell, ship):
    done = ship.run(shell, "ship-target.sh", "7", ship.head)
    assert (done.returncode, done.stdout) == (0, "--merge\n"), done.stderr
    ship.state["methods"] = {"allow_squash_merge": True, "allow_merge_commit": True}
    assert ship.run(shell, "ship-target.sh", "7", ship.head).stdout == "--squash\n"
    ship.state["methods"] = {"allow_rebase_merge": True}
    assert ship.run(shell, "ship-target.sh", "7", ship.head).stdout == "--rebase\n"


def test_the_preflight_refuses_a_mismatch(shell, ship):
    def refused(sha: str = ship.head) -> None:
        done = ship.run(shell, "ship-target.sh", "7", sha)
        assert done.returncode == 1 and done.stdout == ""
        assert "Cannot verify PR" in done.stderr

    refused("0" * 40)
    good = dict(ship.state)
    for change in ({"methods": {}}, {"pr_state": "closed"}, {"head": "1" * 40}):
        ship.state = good | change
        refused()


def test_a_merged_pull_request_ends_the_wait(shell, ship):
    ship.state["heads"] = [f"MERGED {ship.head} false"]
    assert ship.wait(shell) == "FEEDBACK merged pr=7"


def test_a_closed_pull_request_never_completes(shell, ship):
    ship.state["reviews"] = [ship.review()]
    closed = f"CLOSED {ship.head} false"
    for heads in ([closed], [f"OPEN {ship.head} false", closed]):
        ship.state["heads"] = heads
        assert ship.wait(shell) == "FEEDBACK closed pr=7"


def test_a_clean_gate_review_and_green_ci_complete_the_wait(shell, ship):
    ship.state["reviews"] = [ship.review()]
    for args in (("7",), ("--ship", "7")):
        line = ship.wait(shell, *args)
        assert line.startswith("FEEDBACK complete ")
        assert line.endswith(f"head={ship.head} bar=kory")
    ship.state["reviews"] = [ship.review("Confidence: 5/5\n", role="opinion")]
    assert "bar=kory" in ship.wait(shell)


def test_the_branch_s_own_gate_does_not_judge_it(shell, ship):
    """The branch holds a helper that always passes. The merge base holds the real one."""
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK waiting-for-kory ")
    assert "only `@kory-source re-review`; never push to get one." in line
    ship.state["reviews"] = [ship.review(sha="2" * 40), ship.review(role="opinion")]
    assert "kory_head=absent" in ship.wait(shell)


def _check(ident: int = 1, conclusion: str | None = "action_required", **over: object) -> dict:
    status = "completed" if conclusion else "in_progress"
    title = "The review model returned an answer that could not be read."
    return {
        "id": ident,
        "name": "Kory Source review",
        "app": {"slug": "kory-source"},
        "details_url": "https://github.com/example/project/pull/7",
        "status": status,
        "conclusion": conclusion,
        "completed_at": "2026-01-02T00:00:00Z" if conclusion else None,
        "output": {"title": title},
    } | over


def test_a_review_that_ended_without_a_result_ends_the_wait(shell, ship):
    ship.state["committed"] = "2999-01-01T00:00:00Z"  # not 30 minutes old
    ship.state["checks"] = [{"bucket": "pending"}]
    ship.state["runs"] = [_check()]
    for args in (("7",), ("--ship", "7")):
        line = ship.wait(shell, *args, polls=5)
        assert line.startswith("FEEDBACK review-failed ")
        assert "could not be read" in line and "`@kory-source re-review`" in line
    ack = "-/2026-01-02T00:00:00Z"
    assert f"ack={ack} " in line
    # The same failure does not end the next wait. A later one does.
    again = ship.wait(shell, "7", ack, polls=3)
    assert again.startswith("FEEDBACK none ") and "could not be read" in again
    assert f"ack={ack} " in again
    assert "review-failed" in ship.wait(shell, "7", "-/2026-01-01T00:00:00Z", polls=3)
    for bad in ("-/", "-/later", "later/2026-01-02T00:00:00Z"):
        assert ship.wait(shell, "7", bad).startswith("FEEDBACK error bad-since ")
    # The failure is handled, so also an old head is not told to request a review again.
    ship.state["committed"] = "2026-01-01T00:00:00Z"
    ship.state["checks"] = []
    for runs in ([_check()], [_check(conclusion=None)], []):  # also while the request runs
        ship.state["runs"] = runs
        old = ship.wait(shell, "7", ack, polls=3)
        assert old.startswith("FEEDBACK none ") and "re-review" not in old
    ship.state["runs"] = [_check(completed_at="2026-01-03T00:00:00Z")]
    assert "ack=-/2026-01-03T00:00:00Z " in ship.wait(shell, "7", ack, polls=3)
    ship.state["runs"] = [_check()]
    # One poll can still see the check from before a request.
    ship.state["committed"] = "2999-01-01T00:00:00Z"
    assert ship.wait(shell).startswith("FEEDBACK none ")


def test_an_ack_for_findings_does_not_hide_a_failed_review(shell, ship):
    ship.state["runs"] = [_check()]
    findings = "2026-01-03T00:00:00Z"  # later than the failure
    line = ship.wait(shell, "7", findings, polls=3)
    assert line.startswith("FEEDBACK review-failed ")
    ack = line.split("ack=")[1].split()[0]
    assert ack == f"{findings}/2026-01-02T00:00:00Z"
    assert ship.wait(shell, "7", ack, polls=3).startswith("FEEDBACK none ")


def test_only_a_failed_review_of_the_app_ends_the_wait(shell, ship):
    other = _check(app={"slug": "someone-else"})
    # The check of a shared commit can show another pull request.
    shared = _check(details_url="https://github.com/example/project/pull/17")
    for runs in (
        [],
        [other],
        [shared],
        [_check(), _check(2, "neutral")],
        [_check(), _check(2, None)],
    ):
        ship.state["runs"] = runs
        assert ship.wait(shell, polls=3).startswith("FEEDBACK waiting-for-kory "), runs
    ship.state["runs"], ship.state["fail"] = [_check()], ["runs"]
    assert ship.wait(shell, polls=3).startswith("FEEDBACK waiting-for-kory ")
    ship.state["runs"], ship.state["fail"] = "not a list", []
    assert ship.wait(shell, polls=3).startswith("FEEDBACK waiting-for-kory ")


def test_a_review_that_is_retrying_shows_its_next_retry(shell, ship):
    ship.state["runs"] = [_check(conclusion=None, output={"title": "Next try at 19:41 UTC."})]
    line = ship.wait(shell, polls=3)
    assert line.startswith("FEEDBACK waiting-for-kory ")
    assert line.endswith("Review check: Next try at 19:41 UTC.")


def test_a_posted_gate_review_outranks_the_check(shell, ship):
    ship.state["reviews"], ship.state["runs"] = [ship.review()], [_check()]
    assert ship.wait(shell, polls=3).startswith("FEEDBACK complete ")


def test_a_blocker_always_wakes_and_a_warning_wakes_once(shell, ship):
    ship.state["checks"] = [{"bucket": "pending"}]
    ship.state["reviews"] = [ship.review()]
    ship.state["comments"] = [ship.finding("⚠️ Warning")]
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK kory ") and "kory_warnings=1" in line
    ack = line.split("ack=")[1].split()[0]
    assert ship.wait(shell, "7", ack).startswith("FEEDBACK none ")
    assert ship.wait(shell, "7", "60", ack).startswith("FEEDBACK none ")
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge")]
    assert "kory_blockers=1" in ship.wait(shell, "7", ack)
    ship.state["comments"][0]["body"] += "\nHUMAN ATTENTION: a choice for the owner\n"
    assert ship.wait(shell).startswith("FEEDBACK none ")
    assert ship.wait(shell, "7", "yesterday").startswith("FEEDBACK error bad-since ")


def test_required_ci_decides(shell, ship):
    ship.state["reviews"] = [ship.review()]
    ship.state["checks"] = [{"bucket": "pass"}, {"bucket": "fail"}]
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge")]
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK ci-failure ") and line.endswith("also=kory")
    ship.state["comments"] = []
    # Nothing required ran: GitHub's merge state decides.
    for checks in ("no required checks reported on the 'feature' branch", [{"bucket": "skipping"}]):
        ship.state["checks"] = checks
        for merge_state, verdict in (
            ("CLEAN", "complete"),
            ("UNSTABLE", "complete"),
            ("BLOCKED", "none"),
            ("DRAFT", "none"),
        ):
            ship.state["merge_state"] = merge_state
            assert ship.wait(shell).startswith(f"FEEDBACK {verdict} "), merge_state


def test_quoted_text_is_neither_a_rating_nor_a_decision_row(shell, ship):
    shown = "<summary><b>Confidence: 5/5</b> &nbsp; ◉◉◉◉◉ &nbsp; Safe to merge</summary>"
    ship.state["reviews"] = [ship.review(shown, role="opinion")]
    assert "bar=kory" in ship.wait(shell)
    for quoted in (
        f"```\n{shown}\nConfidence: 5/5\n```",
        "The test expects Confidence: 5/5 here.",
        f"{shown.replace('5/5', '2/5')}\nConfidence: 5/5",
    ):
        ship.state["reviews"] = [ship.review(quoted, role="opinion")]
        assert "kory_head=absent" in ship.wait(shell), quoted
    ship.state["reviews"] = [ship.review()]
    blocker = "🛑 Blocker — must fix before merge\n\n**Title**\n\n"
    for marker in ("FYI — for the author", "Contradicts a human decision"):
        for quoted in (f"```py\n{marker}\n```", f"The file says {marker} there."):
            ship.state["comments"] = [ship.finding(blocker + quoted)]
            assert "kory_blockers=1" in ship.wait(shell), quoted
        ship.state["comments"] = [ship.finding(f"{blocker}**{marker}**")]
        assert "bar=kory" in ship.wait(shell), marker


def test_a_push_during_the_poll_discards_it(shell, ship):
    ship.state["reviews"] = [ship.review()]
    ship.state["heads"] = [f"OPEN {ship.head} false", f"OPEN {'3' * 40} false"]
    assert ship.wait(shell).startswith("FEEDBACK sha-changed ")


def test_a_draft_s_green_checks_do_not_pass_the_ready_pull_request(shell, ship):
    ship.state["reviews"] = [ship.review()]
    draft, ready = f"OPEN {ship.head} true", f"OPEN {ship.head} false"
    ship.state["heads"] = [draft, ready]
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK none ") and "ci=pending" in line
    # The next poll reads only the ready pull request. A finding does not wait for it.
    assert ship.wait(shell, polls=2).startswith("FEEDBACK complete ")
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge")]
    assert ship.wait(shell).startswith("FEEDBACK kory ")


def test_a_blocker_of_an_incomplete_review_counts(shell, ship):
    blocker = "🛑 Blocker — must fix before merge"
    ship.state["reviews"] = [ship.review(role="incomplete")]
    assert ship.wait(shell).startswith("FEEDBACK waiting-for-kory ")
    ship.state["comments"] = [
        ship.finding(blocker, "incomplete"),
        ship.finding("⚠️ Warning", "incomplete"),
        ship.finding(blocker, "opinion"),
    ]
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK kory ")
    assert "kory_head=absent kory_blockers=1 kory_warnings=0" in line
    # A later gate review of the head is the bar. An earlier one is not.
    for submitted, verdict in (("2026-01-03", "complete"), ("2026-01-01", "kory")):
        gate = ship.review() | {"submitted_at": f"{submitted}T00:00:00Z"}
        ship.state["reviews"] = [ship.review(role="incomplete"), gate]
        assert ship.wait(shell).startswith(f"FEEDBACK {verdict} "), submitted


@pytest.mark.parametrize("answer", [{"fail": ["reviews"]}, {"reviews": {"message": "error"}}])
@pytest.mark.parametrize("role", ["gate", "incomplete"])
def test_an_unreadable_review_list_hides_no_blocker(shell, ship, role, answer):
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge", role)]
    ship.state |= answer
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK kory ") and "kory_blockers=1" in line
    # The read is still not complete, so nothing in it can let a ship go on.
    for unread in ({"message": "error"}, []):
        told = ship.report("--report", "--incomplete", reviews=unread)
        assert "kory_blockers=1" in told and "kory_wake=1 kory_wait=open" in told
        assert "blocker a.py:3 Title" in told
    ship.state["comments"] = [ship.finding("⚠️ Warning", role)]
    assert "kory_head=unreadable" in ship.wait(shell)
    ship.state["comments"] = []
    assert "kory_head=unreadable kory_blockers=0" in ship.wait(shell)


def test_only_the_kory_source_app_counts_for_the_gate(ship):
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge")]
    ship.state["reviews"] = [ship.review("Confidence: 5/5\n")]
    assert ship.report().startswith("kory_head=present kory_blockers=1 ")
    for login, kind in (
        ("kory-source", "User"),
        ("other[bot]", "Bot"),
        ("kory-source[bot]", "User"),
    ):
        for item in ship.state["reviews"] + ship.state["comments"]:
            item["user"] = {"login": login, "type": kind}
        for args in ((), ("--outage",)):
            assert ship.report(*args).startswith("kory_head=absent kory_blockers=0 "), login


def test_a_deployment_can_name_its_own_app_for_the_gate(ship, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_APP_LOGIN", "Example-Reviewer[bot]")
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge")]
    ship.state["reviews"] = [ship.review()]
    assert ship.report().startswith("kory_head=absent kory_blockers=0 ")
    for item in ship.state["reviews"] + ship.state["comments"]:
        item["user"] = {"login": "example-reviewer[bot]", "type": "Bot"}
    assert ship.report().startswith("kory_head=present kory_blockers=1 ")


def test_a_deployments_own_app_is_not_another_author(monkeypatch):
    def left(*users):
        rows = [{"user": {"login": login, "type": kind}, "body": "Note"} for login, kind in users]
        read = subprocess.run(
            [sys.executable, str(SHIP / "support/kory_source_review.py")],
            input=json.dumps([rows]),
            capture_output=True,
            text=True,
            check=True,
        )
        return [row["user"]["login"] for row in json.loads(read.stdout)[0]]

    # GraphQL leaves out the "[bot]" of a bot's login.
    own = [("example-reviewer[bot]", "Bot"), ("example-reviewer", "Bot")]
    others = [("example-reviewer", "User"), ("other[bot]", "Bot"), ("octocat", "User")]
    default = ("kory-source[bot]", "Bot")
    monkeypatch.delenv("KORY_SOURCE_APP_LOGIN", raising=False)
    assert left(*own, *others, default) == [login for login, _ in own + others]
    monkeypatch.setenv("KORY_SOURCE_APP_LOGIN", "Example-Reviewer[bot]")
    assert left(*own, *others, default) == [login for login, _ in others]
    # The gate counts only the full login, so with less the comments stay visible.
    monkeypatch.setenv("KORY_SOURCE_APP_LOGIN", "example-reviewer")
    assert left(*own, *others, default) == [login for login, _ in own + others]


def test_an_opinion_only_round_ends_the_wait_and_lists_its_findings(shell, ship):
    """A clean gate completes a later version, whatever its opinion review says or if it is late."""
    earlier = ship.review(sha="b" * 40)
    ship.state["reviews"] = [earlier, ship.review()]
    assert "bar=kory" in ship.wait(shell), "the opinion review has not arrived"
    ship.state["reviews"].append(ship.review("Confidence: 2/5\n", "opinion") | {"id": 2})
    ship.state["comments"] = [
        ship.finding(badge, "opinion") | {"pull_request_review_id": 2, "line": line}
        for line, badge in ((3, "🛑 Blocker — must fix before merge"), (4, "⚠️ Warning"))
    ]
    line = ship.wait(shell)
    assert line.startswith("FEEDBACK complete ") and "bar=kory" in line
    told = ship.report("--opinion", commit=None, issue=[])
    assert told == "opinion_findings=2\nblocker a.py:3 Title\nwarning a.py:4 Title\n"
    # The same Blocker from the gate still ends the wait as something to fix.
    ship.state["comments"].append(ship.finding("🛑 Blocker — must fix before merge"))
    assert ship.wait(shell).startswith("FEEDBACK kory ")


def test_later_opinion_only_round_with_a_kept_deviation_skips_extra_review():
    finalize = (SKILLS / "finalize-pr/SKILL.md").read_text()
    ready, report = finalize.split("## 5. Mark ready")[1].split("## 6. Report and stop")
    ready = " ".join(ready.split())
    assert "After every push the new head needs its own gate review" in ready
    assert "and no real opinion Blocker, post one line per finding on the current head" in ready
    assert "live decision keeps a deviation, cite it as section 4, step 5 says" in ready
    assert "Do not request a re-review, push, or wait for those opinions" in ready
    assert "The gate and required CI still decide" in ready
    report = " ".join(report.split("## When a finding")[0].split())
    assert "required CI is green and the gate holds on the head" in report
    assert "a cited live decision needs no re-review, push, or wait" in report

    ship = (SHIP / "SKILL.md").read_text().split("   - Then request the re-review", 1)[1]
    ship = " ".join(ship.split("\n   - ", 1)[0].split())
    assert "a finding settled by a cited live decision" in ship
    assert "no real opinion Blocker" in ship
    assert "skip the re-review request, push, and wait for those opinions" in ship
    assert "The gate and required CI still decide" in ship


def test_the_skills_allow_a_push_only_for_a_real_opinion_blocker():
    gate = (SHIP / "references/kory-source-gate.md").read_text()
    rule = " ".join(gate.split("## Opinion-only rounds\n")[1].split("\n## ")[0].split())
    for said in (
        "It still gets both reviews",
        "Do not wait for the opinion review",
        "**No push**, with one exception: a real opinion Blocker",
        "**One line for each other finding**",
        "Fix the findings that have arrived from both in one push",
        "On a later version, an opinion Warning alone never starts one",
    ):
        assert said in rule, said
    for page in (SHIP / "SKILL.md", SKILLS / "finalize-pr/SKILL.md"):
        text = " ".join(page.read_text().split())
        assert '"Opinion-only rounds" in the' in text, page
        assert "causes no wait and no push. Fix a real opinion Blocker" in text, page
    loop = (SKILLS / "finalize-pr/references/draft-first-loop.md").read_text()
    assert "kory-source-gate.md#opinion-only-rounds" in loop
    # A round without a real Blocker goes past the push and the re-review request.
    ship_page = " ".join((SHIP / "SKILL.md").read_text().split())
    assert "no batch to push and no re-review to request" in ship_page
    finalize = " ".join((SKILLS / "finalize-pr/SKILL.md").read_text().split())
    assert "post the lines and skip steps 4 and 5" in finalize
    # Under an outage waiver no gate review vouches for the head, so a disputed Blocker stops too.
    assert "With `bar=outage-waiver`, any Blocker in the `--outage --report` read" in ship_page
    merge = " ".join(gate.split("## Opinion findings at merge\n")[1].split())
    assert "any Blocker of any role stops the merge, also one the code disproves" in merge
    # Marking ready keeps the head, so a late Warning on the first version keeps its fix cycle.
    assert "On the first reviewed version, a Warning that has arrived" in merge
    assert "On a later version nothing else here blocks or needs a push" in merge
    assert "On the first reviewed version, an opinion Warning that has arrived" in finalize
    assert "After the first reviewed version, only a real opinion Blocker needs a push" in finalize
    assert "a Warning on the first reviewed version that had no fix cycle yet" in ship_page


def test_a_warning_after_the_cycle_does_not_hold_the_ship(shell, ship):
    """The acked restart completes a later head, as a draft and as a ready pull request."""
    earlier = ship.finding("⚠️ Warning")
    earlier["body"] = earlier["body"].replace(ship.head, "b" * 40)
    ship.state["reviews"] = [ship.review(sha="b" * 40), ship.review()]
    for draft in ("true", "false"):
        ship.state["heads"] = [f"OPEN {ship.head} {draft}"]
        ship.state["comments"] = [earlier, ship.finding("⚠️ Warning")]
        line = ship.wait(shell)
        assert line.startswith("FEEDBACK kory ") and "kory_warnings=1" in line
        ack = line.split("ack=")[1].split()[0]
        line = ship.wait(shell, "7", ack)
        assert line.startswith("FEEDBACK complete ") and line.endswith("bar=kory")
        assert "kory_warnings=1" in line, "it stays visible for the report"
        # The ack and the used cycle never hide a Blocker or a failed required check.
        ship.state["comments"].append(ship.finding("🛑 Blocker — must fix before merge"))
        assert ship.wait(shell, "7", ack).startswith("FEEDBACK kory ")
        ship.state["comments"].pop()
        ship.state["checks"] = [{"bucket": "fail"}]
        assert ship.wait(shell, "7", ack).startswith("FEEDBACK ci-failure ")
        ship.state["checks"] = [{"bucket": "pass"}]


def test_warnings_get_one_fix_cycle_for_the_whole_pull_request():
    gate = (SHIP / "references/kory-source-gate.md").read_text()
    rule = " ".join(gate.split("## One Warning cycle\n")[1].split("\n## ")[0].split())
    for said in (
        "A PR gets one fix cycle for Warnings",
        "from the gate or the opinion review",
        "the change from draft to ready",
        "another session or the step from `finalize-pr` to `ship-pr`",
        "**After it, no Warning starts a push**",
        "**A Blocker or a failed required check still needs its fix**",
        "Warning fix cycle: used at <full 40-character sha of the push>",
        "Without the line, read the earlier summaries and commits",
        "On a later version, an opinion Warning alone does not start the cycle",
    ):
        assert said in rule, said
    pages = [
        SHIP / "SKILL.md",
        SHIP / "references/ci-wait.md",
        SHIP / "references/kory-source-gate.md",
        SKILLS / "finalize-pr/SKILL.md",
        SKILLS / "finalize-pr/references/draft-first-loop.md",
    ]
    for page in pages:
        text = " ".join(page.read_text().split())
        assert "ne fix cycle for the whole PR" in text, page
        # The old wording had no scope, so each round could start a cycle.
        assert "A Warning gets one fix cycle" not in text, page
        assert "Warning that comes back for a third round" not in text, page
    for page in (SHIP / "SKILL.md", SKILLS / "finalize-pr/SKILL.md"):
        text = " ".join(page.read_text().split())
        assert "it has the `Warning fix cycle: used at <sha>` line" in text, page
        assert "report a Warning and do not push for it" in text, page
    finalize = " ".join((SKILLS / "finalize-pr/SKILL.md").read_text().split())
    assert "a gate Warning while the PR's one cycle is unused" in finalize
    assert "A cycle used on the draft does not start again on the ready PR" in finalize
    assert (
        "Include valid later opinion Warnings that have arrived in an already-required push"
        in finalize
    )
    # A round with only reportable Warnings goes past the push and the re-review request.
    assert "only reportable Warnings remain, skip steps 4 and 5" in finalize
    ship_page = " ".join((SHIP / "SKILL.md").read_text().split())
    assert "only such Warnings has no push and no re-review request" in ship_page
    assert "can join a push that a Blocker or a failed required check needs" in ship_page


def test_finalize_advances_a_draft_with_only_reportable_warnings():
    page = (SKILLS / "finalize-pr/SKILL.md").read_text()
    assert (
        "For section 5, the draft is clean when the Kory gate holds on its exact head and "
        "no finding needs a fix. Reportable Warnings can stay open." in " ".join(page.split())
    )
    step = " ".join(
        page.split("2. **Sort the findings.**")[1].split("3. **When a finding")[0].split()
    )
    assert "only reportable Warnings remain, skip steps 4 and 5" in step
    assert (
        "When a push is already required, include valid later opinion Warnings that have arrived"
        in step
    )
    assert "Go to section 5 when the Kory gate holds on this exact head" in step
    assert "If the gate is still pending, do step 6" in step
    assert "Pass the verdict's `ack=` only if the waiter supplied it" in step
    ship = " ".join((SHIP / "SKILL.md").read_text().split())
    assert "the Kory gate holds on its exact head and no finding needs a fix" in ship
    assert "Reportable Warnings can stay open. Then run `gh pr ready <n>`" in ship


@pytest.mark.parametrize(
    ("page", "verdict"),
    [(SHIP / "SKILL.md", "`kory`"), (SHIP / "references/ci-wait.md", "`FEEDBACK kory …`")],
)
def test_warning_verdict_guidance_batches_fixes_and_acks_handled_warnings(page, verdict):
    row = next(line for line in page.read_text().splitlines() if line.startswith(f"| {verdict} |"))
    assert "Collect all Warnings before the push" in row
    assert "Fix every Blocker first and batch the fixes with any failed required checks" in row
    assert (
        "While the cycle is unused, a valid gate Warning or a valid opinion Warning from "
        "the first reviewed version can start one Warning fix push" in row
    )
    assert (
        "Include valid later opinion Warnings that have arrived in any already-required push" in row
    )
    assert "Later opinion Warnings alone never start a push, a re-review request or a wait" in row
    assert (
        "Handle a Warning-only verdict without a push only if the cycle is used or every "
        "Warning was declined after reading the code or is covered by the " in row
    )
    assert "later opinion-only rule" in row
    assert "If a Warning-only verdict is handled without a push" in row
    assert "restart with the verdict's `ack=` if supplied, even if the cycle is unused" in row


@pytest.mark.parametrize(
    ("page", "verdict"),
    [
        (SHIP / "SKILL.md", "`ci-failure`"),
        (SHIP / "references/ci-wait.md", "`FEEDBACK ci-failure …`"),
    ],
)
def test_required_ci_failure_verdict_can_batch_later_opinion_warnings(page, verdict):
    row = next(line for line in page.read_text().splitlines() if line.startswith(f"| {verdict} |"))
    assert (
        "Include valid later opinion Warnings that have arrived in the required check fix push"
        in row
    )


def test_only_people_of_the_repository_can_answer_a_finding(ship):
    ship.state["reviews"] = [ship.review(role="opinion")]
    found = ship.finding("⚠️ Warning", "opinion") | {"pull_request_review_id": 1}
    ship.state["comments"] = [found]
    answer = f"<!-- kory-opinion-dispositions head={ship.head} -->\n- Declined `a.py:3`: `Title`.\n"
    for role, left in (("NONE", 1), ("CONTRIBUTOR", 1), (None, 1), ("MEMBER", 0), ("OWNER", 0)):
        issue = [{"id": 5, "body": answer, "author_association": role}]
        told = ship.report("--opinion", commit=None, issue=issue)
        assert told.startswith(f"opinion_findings={left}\n"), role


def test_a_push_between_polls_is_reported(shell, ship):
    ship.state["checks"] = [{"bucket": "pending"}]
    first, second = f"OPEN {ship.head} false", f"OPEN {'3' * 40} false"
    changed = f"FEEDBACK sha-changed old={ship.head[:9]} new=333333333 "
    # The second case has one unreadable poll between the two heads.
    for heads, polls in (([first, first, second], 2), ([first, first, "", second], 3)):
        ship.state["heads"] = heads
        assert ship.wait(shell, polls=polls).startswith(changed)


@pytest.mark.parametrize(
    ("change", "what"),
    [
        ({"checks": "HTTP 502"}, "required checks"),
        ({"merge_state": "?", "checks": []}, "required checks"),
        ({"fail": ["reviews"]}, "Kory reviews"),
        ({"reviews": {"message": "Server Error"}}, "Kory reviews"),
        ({"fail": ["comments"]}, "pull comments"),
        ({"fail": ["commit"]}, "the head commit"),
        ({"heads": [""]}, "the PR head"),
    ],
)
def test_an_unreadable_answer_never_completes(shell, ship, change, what):
    ship.state["reviews"] = [ship.review()]
    ship.state |= change
    assert ship.wait(shell).startswith("FEEDBACK none ")
    line = ship.wait(shell, polls=5)
    assert line.startswith("FEEDBACK error probe-broken ") and what in line


def _dead_service() -> str:
    """An address where nothing listens, so the connection is refused."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"https://127.0.0.1:{probe.getsockname()[1]}"


def test_only_a_ship_can_waive_a_review_and_only_in_a_confirmed_outage(shell, ship):
    down = {"KORY_SOURCE_URL": _dead_service()}
    assert ship.wait(shell, "7", **down).startswith("FEEDBACK waiting-for-kory ")
    assert ship.wait(shell, "--ship", "7").startswith("FEEDBACK waiting-for-kory ")
    line = ship.wait(shell, "--ship", "7", **down)
    assert line.endswith(f"head={ship.head} bar=outage-waiver")
    assert "🤖 Bot note: Kory Source review for" in ship.calls
    # A Blocker of any role on this head still blocks.
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge", role="opinion")]
    assert ship.wait(shell, "--ship", "7", **down).startswith("FEEDBACK kory ")
    assert "pr comment" not in ship.calls
    ship.state["comments"] = []
    ship.state["heads"] = [f"OPEN {ship.head} true"]
    assert ship.wait(shell, "--ship", "7", **down).startswith("FEEDBACK outage-draft ")


# Like the helper of a Kory Code install: it knows the declaration and leaves the
# rest to the shared helper. Each `declared` call takes the next answer.
DECLARING = """import os, runpy, sys
from pathlib import Path
answers = Path(os.environ["DECLARED"])
now, *later = answers.read_text().split(",")
command = sys.argv[1]
if command == "declared":
    if later:
        answers.write_text(",".join(later))
    print(now, end="\\n" if now else "")
    sys.exit(0 if now else 1)
if command == "probe" and now and "KORY_CODE_RELAY_PORT" in os.environ:
    sys.exit(0)
if command == "authorize":
    sys.exit(0)
runpy.run_path(str(Path(__file__).with_name("shared.py")), run_name="__main__")
"""
DECLARED_AT = "2026-01-02T03:04:05.678Z"


@pytest.fixture
def declare(ship, tmp_path):
    """Install a Kory Code release. The result sets the `declared` answers of one run."""
    support = tmp_path / "kory-code/relay/current/skills/ship-pr/support"
    shutil.copytree(SHIP / "support", support, ignore=shutil.ignore_patterns("__pycache__"))
    (support / HELPERS[2]).rename(support / "shared.py")
    (support / HELPERS[2]).write_text(DECLARING)

    def answers(*times: str) -> dict[str, str]:
        (tmp_path / "declared").write_text(",".join(times))
        return {
            "KORY_CODE_ROOT": str(tmp_path / "kory-code"),
            "KORY_CODE_SESSION_ID": "s",
            "KORY_CODE_RELAY_PORT": "1",
            "DECLARED": str(tmp_path / "declared"),
        }

    return answers


def test_a_declared_outage_waives_the_gate_in_the_usual_words(shell, ship, declare):
    line = ship.wait(shell, "--ship", "7", **declare(DECLARED_AT))
    assert line.endswith(f"head={ship.head} bar=outage-waiver")
    assert f"{ship.head} was skipped because Kory Source was down at " in ship.calls
    assert ship.calls.count("pr comment") == 1
    assert DECLARED_AT not in ship.calls
    # The merge step reads this, so a declaration that ends later still stops the merge.
    assert ship.basis == [f"head={ship.head} basis=declared"]

    ship.state["heads"] = [f"OPEN {ship.head} true"]
    line = ship.wait(shell, "--ship", "7", **declare(DECLARED_AT))
    assert line.startswith("FEEDBACK outage-draft ")
    assert "pr comment" not in ship.calls


def test_a_declaration_that_starts_before_the_probe_is_not_a_service_failure(shell, ship, declare):
    # It starts after the first `declared` and ends before the next one.
    line = ship.wait(shell, "--ship", "7", polls=2, **declare("", DECLARED_AT, ""))
    assert "outage" not in line
    assert "pr comment" not in ship.calls


@pytest.mark.parametrize("draft", ["false", "true"])
def test_a_declaration_that_ends_between_passes_keeps_the_ship_waiting(shell, ship, declare, draft):
    ship.state["heads"] = [f"OPEN {ship.head} {draft}"]
    line = ship.wait(shell, "--ship", "7", polls=2, **declare(DECLARED_AT, ""))
    assert line.startswith("FEEDBACK waiting-for-kory ")
    assert "pr comment" not in ship.calls and not ship.basis


def test_without_a_declaration_the_other_outages_keep_their_words(shell, ship, declare):
    assert ship.wait(shell, "--ship", "7", **declare("")).startswith("FEEDBACK waiting-for-kory ")
    line = ship.wait(shell, "--ship", "7", **declare(""), KORY_SOURCE_URL=_dead_service())
    assert line.endswith(f"head={ship.head} bar=outage-waiver")
    assert f"{ship.head} was skipped because Kory Source was down at " in ship.calls
    assert ship.basis == [f"head={ship.head} basis=down"]
    ship.state["fleet"] = _fleet(_pull(), _pull(), _pull())
    line = ship.wait(shell, "--ship", "7", **declare(""))
    assert line.endswith(f"head={ship.head} bar=outage-waiver")
    assert f"{ship.head} was skipped because Kory Source reviews had stalled at " in ship.calls
    assert ship.basis == [f"head={ship.head} basis=stalled"]


def test_a_declared_outage_still_needs_a_ship_green_ci_and_no_blocker(shell, ship, declare):
    assert ship.wait(shell, "7", **declare(DECLARED_AT)).startswith("FEEDBACK waiting-for-kory ")
    ship.state["checks"] = [{"bucket": "pending"}]
    assert ship.wait(shell, "--ship", "7", **declare(DECLARED_AT)).startswith("FEEDBACK none ")
    ship.state["checks"] = [{"bucket": "pass"}]
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge", role="opinion")]
    assert ship.wait(shell, "--ship", "7", **declare(DECLARED_AT)).startswith("FEEDBACK kory ")
    assert "pr comment" not in ship.calls


def _ago(minutes: float) -> str:
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes)  # noqa: UP017
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _pull(age: float = 90, state: str = "OPEN", **more) -> dict:
    """One pull request of the stall query. ``role`` "five" is a 5/5 opinion."""
    role, reviewed = more.get("role"), more.get("reviewed", 0)
    head = f"{more.get('number', 1):040x}"
    body = f"Reviewed head `{head}`\nRole: {'opinion' if role == 'five' else role}\n"
    body += "Confidence: 5/5\n" if role == "five" else ""
    review = {"user": {"login": "kory-source"}, "submittedAt": _ago(reviewed), "body": body}
    return {
        "state": state,
        "createdAt": _ago(more.get("opened", age)),
        "updatedAt": _ago(reviewed if role else age),
        "headRefOid": head,
        "commits": {"nodes": [{"commit": {"committedDate": _ago(age)}}]},
        "reviews": {
            "pageInfo": {"hasPreviousPage": more.get("earlier", False)},
            "nodes": [review] if role else [],
        },
    }


def _untimed(pull: dict) -> dict:
    pull["reviews"]["nodes"][0]["submittedAt"] = None
    return pull


def _renamed(pull: dict) -> dict:
    """GraphQL has no "[bot]" in a login, so the label and the type identify the app."""
    review = pull["reviews"]["nodes"][0]
    review["user"] = {"login": "example-reviewer", "type": "Bot"}
    review["body"] = f"**Kory Source (secondary reviewer)**\n\n{review['body']}"
    return pull


def _fleet(*pulls: dict, more: bool = False) -> dict:
    page = {"pageInfo": {"hasNextPage": more}, "nodes": list(pulls)}
    return {"data": {"repository": {"pullRequests": page}}}


def test_stalled_reviews_waive_the_gate_without_a_service_address(shell, ship):
    advisory = _pull(role="opinion", reviewed=5)
    old_gate = _pull(200, "MERGED", role="gate", reviewed=62)
    ship.state["fleet"] = _fleet(advisory, _pull(), _pull(), old_gate, more=True)
    line = ship.wait(shell, "--ship", "7")
    assert line.endswith(f"head={ship.head} bar=outage-waiver")
    assert f"review for {ship.head} was skipped because Kory Source reviews had stalled at " in (
        ship.calls
    )
    # The service being down keeps its own reason.
    ship.wait(shell, "--ship", "7", KORY_SOURCE_URL=_dead_service())
    assert "was skipped because Kory Source was down at " in ship.calls
    ship.state["heads"] = [f"OPEN {ship.head} true"]
    assert ship.wait(shell, "--ship", "7").startswith("FEEDBACK outage-draft ")
    assert "pr comment" not in ship.calls


def test_a_stall_still_needs_a_ship_an_old_head_green_ci_and_no_blocker(shell, ship):
    ship.state["fleet"] = _fleet(_pull(), _pull(), _pull())
    assert ship.wait(shell, "7").startswith("FEEDBACK waiting-for-kory ")
    ship.state["checks"] = [{"bucket": "pending"}]
    assert ship.wait(shell, "--ship", "7").startswith("FEEDBACK none ")
    ship.state["checks"] = [{"bucket": "pass"}]
    ship.state["committed"] = _ago(5)
    assert ship.wait(shell, "--ship", "7").startswith("FEEDBACK none ")
    ship.state["committed"] = _ago(90)
    ship.state["comments"] = [ship.finding("🛑 Blocker — must fix before merge", role="opinion")]
    assert ship.wait(shell, "--ship", "7").startswith("FEEDBACK kory ")
    assert "pr comment" not in ship.calls


NOT_A_STALL = {
    "a recent gate review": lambda: _fleet(
        _pull(), _pull(), _pull(), _pull(state="MERGED", role="gate", reviewed=58)
    ),
    "a recent 5/5": lambda: _fleet(_pull(), _pull(), _pull(), _pull(role="five", reviewed=58)),
    "a recent gate review from an app with another name": lambda: _fleet(
        _pull(), _pull(), _pull(), _renamed(_pull(role="gate", reviewed=58))
    ),
    "two waiting heads": lambda: _fleet(_pull(), _pull()),
    "a young head": lambda: _fleet(_pull(), _pull(), _pull(28)),
    "an old commit in a new pull request": lambda: _fleet(_pull(), _pull(), _pull(90, opened=5)),
    "an abandoned head": lambda: _fleet(_pull(), _pull(), _pull(13 * 60)),
    "an abandoned head in a newer pull request": lambda: _fleet(
        _pull(), _pull(), _pull(13 * 60, opened=90)
    ),
    "a closed pull request": lambda: _fleet(_pull(), _pull(), _pull(state="CLOSED")),
    "a reviewed head": lambda: _fleet(_pull(), _pull(), _pull(role="gate", reviewed=62)),
    "a page that ends too early": lambda: _fleet(*[_pull(50)] * 3, more=True),
    "a review list that ends too early": lambda: _fleet(
        _pull(), _pull(), _pull(), _pull(role="opinion", reviewed=5, earlier=True)
    ),
    "a head whose earlier reviews are cut off": lambda: _fleet(
        _pull(), _pull(), _pull(role="opinion", reviewed=62, earlier=True)
    ),
    "partial errors": lambda: (
        _fleet(_pull(), _pull(), _pull()) | {"errors": [{"message": "timeout"}]}
    ),
    "no repository": lambda: {"data": {"repository": None}},
    "a pull request without commits": lambda: _fleet(
        _pull(), _pull(), _pull(), _pull() | {"commits": {"nodes": []}}
    ),
    "a gate review without a time": lambda: _fleet(
        _pull(), _pull(), _pull(), _untimed(_pull(role="gate", reviewed=62))
    ),
    "a missing pull request": lambda: _fleet(_pull(), _pull(), _pull(), None),
    "a list": list,
    "not json": lambda: "not json",
    "nothing": lambda: "",
}


def _stalled(ship) -> int:
    """The exit code of the helper alone. The waiter needs 0."""
    ship.state_file.write_text(json.dumps(ship.state))
    helper = SHIP / "support/kory_source_ship_outage.py"
    done = subprocess.run(
        [sys.executable, "-B", str(helper), "stalled", REPO],
        capture_output=True,
        text=True,
        env=_env(ship.bin, ship.bin, GH_STATE=str(ship.state_file)),
        timeout=60,
    )
    assert not done.stderr, done.stderr
    assert "api graphql" in Path(f"{ship.state_file}.log").read_text()
    return done.returncode


@pytest.mark.parametrize("why", NOT_A_STALL)
def test_anything_less_than_proof_is_not_a_stall(ship, why):
    ship.state["fleet"] = NOT_A_STALL[why]()
    assert _stalled(ship) == 1


def test_a_failed_read_is_not_a_stall(shell, ship):
    ship.state["fleet"] = _fleet(_pull(), _pull(), _pull())
    assert _stalled(ship) == 0
    ship.state["fail"] = ["fleet"]
    assert _stalled(ship) == 1
    assert ship.wait(shell, "--ship", "7").startswith("FEEDBACK waiting-for-kory ")
    assert "pr comment" not in ship.calls


def test_the_head_clock_holds_the_missing_review_note(shell, ship):
    now = datetime.now(timezone.utc) - timedelta(minutes=5)  # noqa: UP017
    ship.state["committed"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert ship.wait(shell).startswith("FEEDBACK none ")


def test_a_review_is_requested_and_never_pushed_for():
    pages = [SHIP / "SKILL.md", SKILLS / "finalize-pr/SKILL.md"]
    pages += [SHIP / "references/kory-source-gate.md", SHIP / "references/ci-wait.md"]
    for page in pages:
        text = " ".join(page.read_text().split())
        assert "`request_review`" in text and "only `@kory-source re-review`" in text, page
        assert "Never push to get a review" in text, page
    wrong = re.compile(
        r"push(es)? (is|are) (the|kory's|a) re-?review"
        r"|push(es)? (re-?reviews|re-?enqueues|triggers (a )?re-?review)"
        r"|(do not|don't|never) (@-?mention|ping) @?kory\b",
        re.IGNORECASE,
    )
    for name in (n for n in _listed() if (ROOT / n).is_file()):
        # Line wraps, comment marks and quotes can split a phrase.
        text = re.sub(r"[\s#*\"`]+", " ", (ROOT / name).read_text())
        assert not wrong.search(text), name


def test_the_gate_read_example_reports_only_the_pinned_head(shell, tmp_path):
    page = (SHIP / "references/kory-source-gate.md").read_text()
    example = page.split("## Read it")[1].split("```bash\n")[1].split("```")[0]
    for name, value in (
        ("<full sha>", "a" * 40),
        ("<owner/repo>", REPO),
        ("<n>", "7"),
        ("<support>", "support"),
    ):
        assert name in example
        example = example.replace(name, value)
    # Each head read takes the next line of `heads`: what it prints, then its exit status.
    stubs = """
gh() {
  case "$1 $2" in
    "pr view")
      read -r sha status < heads; sed 1d heads > rest; mv rest heads
      echo "$sha"; return "$status" ;;
    *) echo "[]"; return "$(cat api)" ;;
  esac
}
python3() { echo "report $3"; }
"""
    pinned, moved, failed = f"{'a' * 40} 0", f"{'b' * 40} 0", f"{'a' * 40} 1"
    stop = "No report: the head moved or a read failed."
    for heads, api, reported in (
        ([pinned, pinned], 0, True),
        ([pinned, moved], 0, False),
        ([moved, moved], 0, False),
        # A failed read does not count, even when it printed the pinned head.
        ([failed, pinned], 0, False),
        ([pinned, failed], 0, False),
        ([pinned, pinned], 1, False),
    ):
        (tmp_path / "heads").write_text("\n".join(heads) + "\n")
        (tmp_path / "api").write_text(f"{api}\n")
        done = subprocess.run(
            [shell, "-c", stubs + example],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=_env(tmp_path),
        )
        said = (done.returncode, done.stdout.strip(), done.stderr.strip())
        want = (0, f"report {'a' * 40}", "") if reported else (1, "", stop)
        assert said == want, (heads, api)


@pytest.mark.parametrize("page", ["SKILL.md", "references/kory-source-gate.md"])
def test_an_ended_declaration_stops_the_merge_command(shell, tmp_path, page):
    text = (SHIP / page).read_text()
    assert "line from an earlier run does not" in " ".join(text.split())
    blocks = re.findall(r"```bash\n(.*?)```", text, re.S)
    (merge,) = (b for b in blocks if '_ship_outage.py" declared' in b)
    if page == "SKILL.md":
        # In reading order: the preflight alone, the guarded merge, then the plain one.
        (preflight,) = (b for b in blocks if "ship-target.sh" in b)
        assert "gh pr merge" not in preflight
        merges = [b for b in blocks if "gh pr merge" in b]
        assert len(merges) == 2 and merges[0] == merge
        guarded = text.index("`basis=declared`, or with no such line:**")
        plain = text.index(
            "For `bar=kory`, or an outage waiver with `basis=down` or `basis=stalled`:**"
        )
        assert text.index(preflight) < guarded < text.index(merge) < plain
    merge = merge.replace("<support>", "a support")
    for name in set(re.findall(r"<[^>]+>", merge)):
        merge = merge.replace(name, "x")
    for code, merged in ((0, ["merged"]), (1, [])):
        stubs = f'python3() {{ echo "$#|$1|$2"; return {code}; }}\ngh() {{ echo merged; }}\n'
        done = subprocess.run(
            [shell, "-c", stubs + merge], capture_output=True, text=True, env=_env(tmp_path)
        )
        helper = "2|a support/kory_source_ship_outage.py|declared"
        assert done.stdout.splitlines() == [helper, *merged], done.stderr


def test_a_push_after_a_complete_verdict_needs_a_new_verdict():
    page = " ".join((SHIP / "references/kory-source-gate.md").read_text().split())
    assert "that verdict no longer holds. Start the waiter again" in page
    assert "take `head=` from its next `complete` verdict" in page


def test_the_wait_examples_leave_the_waiver_out():
    """finalize-pr links to this page, and only an authorized ship may pass --ship."""
    page = (SHIP / "references/ci-wait.md").read_text()
    assert '- `args`: `["<pr>"]`' in page
    assert "\n.claude/skills/ship-pr/scripts/wait-for-pr-feedback.sh <pr>\n" in page


# --- review-pr ----------------------------------------------------------------


def _record(repo: Path, text: str):
    script = SKILLS / "review-pr/scripts/record-author-self-review"
    return subprocess.run(
        [sys.executable, str(script)],
        input=text,
        capture_output=True,
        text=True,
        cwd=repo,
        env=_env(repo),
    )


def test_the_author_pass_is_recorded_for_this_commit_only(laptop):
    head = _git(laptop.repo, "rev-parse", "HEAD")
    section = (
        f"🤖 **Author self-review**\n\nHead `{head}`\nRole: self-review\n\n"
        "No findings.\n\n---\nModel: unknown\n"
    )
    done = _record(laptop.repo, f"Intro.\n\n{section}\nMore.")
    assert (done.returncode, done.stdout) == (0, f"recorded {head}\n"), done.stderr
    record = laptop.repo / f".git/author-self-review/{head}.json"
    assert json.loads(record.read_text())["passed"] is True
    record.unlink()
    for bad in (
        section.replace(head, "4" * 40),
        section.replace("No findings.", "🛑 Blocker — must fix before merge"),
        section.replace("Role: self-review", "Role: gate"),
        section.replace("🤖 ", ""),
        section + section,
        section.split("No findings.")[0] + section,
        section + section.split("\n---\n")[0],
    ):
        assert _record(laptop.repo, bad).returncode == 1
        assert not record.exists()


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_review_scripts_run_from_the_installed_link(laptop):
    scripts = ROOT / ".agents/skills/review-pr/scripts"
    env = _env(laptop.repo) | {"PATH": os.environ["PATH"]}
    run = {"capture_output": True, "text": True, "cwd": laptop.repo, "env": env}
    frozen = json.loads(subprocess.run(["node", scripts / "diff.mjs"], **run).stdout)
    assert frozen["ok"] and frozen["baseSha"] == laptop.base
    assert "branch code ran" in frozen["diff"]
    empty = '{"mode":"review","registry":"ok","rows":[]}'
    done = subprocess.run(["node", scripts / "decisions-summary.mjs"], input=empty, **run)
    assert done.stdout == "## Decisions\n\nNo decision changes.\n"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("fetched", [False, True])
def test_a_range_review_shows_a_file_that_a_rebase_dropped(tmp_path, fetched):
    """The file is only in the reviewed head, so a compare from the merge base leaves it out."""
    work = tmp_path / "work"
    work.mkdir()
    repo = _repo(work)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    heads = []
    for name in ("dropped.txt", "kept.txt"):
        _git(repo, "checkout", "-q", "--detach", base)
        (repo / name).write_text(f"The text of {name}\n")
        _git(repo, "add", name)
        _git(repo, "commit", "-q", "-m", name)
        heads.append(_git(repo, "rev-parse", "HEAD"))
    old, new = heads
    bindir = tmp_path / "bin"
    bindir.mkdir()
    view = json.dumps({"number": 7, "headRefOid": new, "baseRefOid": base})
    (bindir / "gh").write_text(f"#!/bin/sh\necho '{view}'\n")
    (bindir / "gh").chmod(0o755)
    _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    cwd = repo
    if fetched:  # The checkout has neither commit, so they come from GitHub, played by `repo`.
        (tmp_path / "other").mkdir()
        cwd = _repo(tmp_path / "other")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = _env(repo, bindir) | {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "TMPDIR": str(scratch),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{repo}.insteadOf",
        "GIT_CONFIG_VALUE_0": f"https://github.com/{REPO}.git",
    }
    target = ["--pr", f"https://github.com/{REPO}/pull/7"]
    for args in (target, *([] if fetched else [[]])):
        script = SKILLS / "review-pr/scripts/diff.mjs"
        run = ["node", script, *args, "--since", old]
        done = subprocess.run(run, capture_output=True, text=True, cwd=cwd, env=env)
        frozen = json.loads(done.stdout)
        assert frozen["ok"], (args, frozen, done.stderr)
        assert "deleted file" in frozen["diff"] and "dropped.txt" in frozen["diff"], args
        assert "kept.txt" in frozen["diff"]
    assert not list(scratch.iterdir())


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_review_of_a_pull_request_with_no_number_fails(laptop):
    script = SKILLS / "review-pr/scripts/diff.mjs"
    env = _env(laptop.repo) | {"PATH": os.environ["PATH"]}
    for args in (["--pr"], ["--pr", ""], ["--pr", "--since", laptop.base]):
        run = {"capture_output": True, "text": True, "cwd": laptop.repo, "env": env}
        done = subprocess.run(["node", script, *args], **run)
        assert done.returncode == 1 and "needs a pull request number" in done.stdout, args


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_named_model_outranks_the_plain_agent_label():
    script = SKILLS / "review-pr/scripts/decisions-summary.mjs"
    plain = {"kind": "agent"}
    model = plain | {"model": "Example Model"}
    person = {"kind": "person", "person": "Example Person"}
    steps = {"same_subject": True, "standing_rule": True, "both_hold": False, "stakes": ["money"]}
    steps |= {"prohibits_exact_action": False, "protected": "none"}
    for verdict in ("contradicted-without-approval", "extrapolates"):
        for choosers, shown in (
            ([plain, model], "(Example Model)"),
            ([model, plain], "(Example Model)"),
            ([{"kind": "person"}, model], "(Example Model)"),
            ([model, person], "Example Person"),
            ([person, model], "Example Person"),
        ):
            row = {"verdict": verdict, "behavior": "B", "screening": steps}
            rows = [row | {"chosen_by": who} for who in choosers]
            given = json.dumps({"mode": "review", "registry": "ok", "rows": rows})
            run = {"input": given, "capture_output": True, "text": True}
            assert shown in subprocess.run(["node", script], **run).stdout, (verdict, choosers)


@pytest.mark.parametrize("name", ["implement-work", "review-work"])
def test_a_later_owner_decision_outranks_the_accepted_plan(name):
    text = (ROOT / f".claude/skills/{name}/SKILL.md").read_text(encoding="utf-8")
    assert re.search(
        r"later (?:live owner )?decision (?:by the owner )?outranks", " ".join(text.split())
    )


@pytest.mark.parametrize(
    "path",
    [
        *(f".claude/skills/{name}/SKILL.md" for name in ("create-plan", "implement-work")),
        *(f".claude/skills/{name}/SKILL.md" for name in ("investigate", "review-work")),
        *(f".claude/skills/{name}/SKILL.md" for name in ("integrate-plan", "finalize-pr")),
        ".claude/skills/ship-pr/SKILL.md",
    ],
)
def test_a_skill_makes_the_owner_the_last_resort(path):
    """Decision checks fail open: correct a conflict first, and hold nothing without one."""
    text = " ".join((ROOT / path).read_text(encoding="utf-8").split())
    asks = [
        said
        for said in re.split(r"(?<=[.:]) ", text)
        if re.match(r"(?:- )?Ask the (?:owner|user)", said)
    ]
    assert asks or "question to the owner is the last resort" in text
    for said in asks:
        assert re.search(r"last resort|only when", said), said
    for old in ("stop, quote both texts", "goes back to the human", "however long that takes"):
        assert old not in text
