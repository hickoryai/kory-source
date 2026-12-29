"""The shared check that keeps Kory Code agents out of scratch copies of a repository."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / ".agents/hooks/kory-source"
CLIENTS = ("claude", "codex", "grok", "agy", "kory")


def _git(root: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True)


class Box:
    """A session checkout, another checkout beside it, and a temporary folder."""

    def __init__(self, base: Path):
        self.root, self.other, self.temp = base / "work/app", base / "work/lib", base / "temp"
        self.temp.mkdir(parents=True)
        for repo in (self.root, self.other):
            (repo / "src").mkdir(parents=True)
            (repo / "src/a.py").write_text("a = 1\n")
            (repo / "my docs").mkdir()
            (repo / "my docs/b.md").write_text("b\n")
            (repo / "README.md").write_text("text\n")
            (repo / ".gitignore").write_text("build/\n")
            (repo / "build").mkdir()
            (repo / "build/out.js").write_text("x\n")
            _git(repo, "init", "-q")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "first")
        shutil.copytree(
            HOOKS, self.root / ".agents/hooks/kory-source", ignore=lambda *_: ["__pycache__"]
        )

    def fire(self, payload: dict, **env: str) -> subprocess.CompletedProcess[str]:
        base = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.temp.parent / "home"),
            "TMPDIR": str(self.temp),
            "KORY_CODE_SESSION_ID": "s-1",
            "KORY_SOURCE_DECISION_CHECKS": "off",
        }
        done = subprocess.run(
            [sys.executable, str(self.root / ".agents/hooks/kory-source/hook.py"), "PreToolUse"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env={k: v for k, v in (base | env).items() if v},
            cwd=self.root,
            timeout=30,
        )
        assert "hook skipped" not in done.stderr, done.stderr
        return done

    def call(self, tool: str, given: dict, **env: str) -> str | None:
        done = self.fire(
            {
                "session_id": "s-1",
                "hook_event_name": "PreToolUse",
                "cwd": str(self.root),
                "tool_name": tool,
                "tool_input": given,
            },
            **env,
        )
        assert done.returncode == 0  # No call is ever stopped.
        if not done.stdout:
            return None
        return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]

    def shell(self, command: str, **env: str) -> str | None:
        command = command.replace("@LIB", str(self.other)).replace("@TEMP", str(self.temp))
        command = command.replace("@ROOT", str(self.root))
        return self.call("Bash", {"command": command}, **env)

    def edit(self, path: Path) -> str | None:
        return self.call("Write", {"file_path": str(path), "content": "x\n"})


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


REPORTED = "git -C @LIB archive origin/main .agents scripts tests | tar x -C $TMPDIR/g/port"
URL = "https://git.example.com/acme/lib.git"


@pytest.mark.parametrize(
    "command",
    [
        REPORTED,
        "mkdir -p $TMPDIR/g/port && " + REPORTED + " && ls $TMPDIR/g/port",
        "git archive HEAD | tar -x -C /tmp/copy",
        "git archive HEAD src|tar -xf - --directory=/tmp/copy",
        "git archive HEAD | gzip | (cd /tmp/copy && tar xz)",
        "(cd @LIB && git archive HEAD) | tar -xC /tmp/copy",
        'd=$(mktemp -d); git archive HEAD | tar -x -C "$d"',
        'D=$(mktemp -d "${TMPDIR:-/tmp}/fe.XXXX"); git clone -q --shared . "$D/r"',
        "git archive -o /tmp/copy.tar HEAD",
        "git archive HEAD > $TMPDIR/copy.tar",
        "tar -cf - src | tar -xf - -C /tmp/copy",
        f"git clone --depth 1 {URL} /tmp/lib",
        f"cd /tmp && git clone {URL}",
        "git clone git@git.example.com:acme/lib.git ~/lib",
        f'git clone {URL} "$SOMEWHERE"',
        f"for r in a b; do git clone {URL} /tmp/$r; done",
        "gh repo clone acme/lib /tmp/lib -- --depth 1",
        f"env -C /tmp git clone {URL}",
        f"env -S 'git clone {URL} /tmp/copy'",
        "cd /tmp; env -C @LIB git archive HEAD > copy.tar",
        "cd $TMPDIR && gh repo clone acme/lib",
        "git worktree add --detach /tmp/base HEAD",
        "git worktree add -q -b fix ../base",
        "git -C @LIB worktree add $(mktemp -d)/m",
        "git checkout-index -a --prefix=/tmp/copy/",
        "git checkout-index --prefix $TMPDIR/copy/ -a",
        "mkdir /tmp/copy; git --work-tree=/tmp/copy checkout HEAD -- .",
        "cp -r . /tmp/copy",
        "cp -a @LIB $TMPDIR/",
        "cp -R @LIB/src /tmp/copy",
        "cp -r @LIB/* /tmp/copy",
        "cp -rt /tmp/copy src",
        "cp -r -f src /tmp/copy",
        "cp -a -f @LIB /tmp/copy",
        "cp -f -r -S .bak src /tmp/copy",
        "cd /tmp && cd - && cp -r @LIB /tmp/copy",
        "pushd /tmp && popd && cp -r @LIB /tmp/copy",
        "pushd /tmp && popd && git archive HEAD | tar x -C /tmp/copy",
        "pushd src && popd && cp -r . /tmp/copy",
        "cd - && git -c core.worktree=/tmp/copy checkout HEAD -- .",
        "cd /tmp && cd - && git -c core.worktree=/tmp/copy checkout HEAD -- .",
        "rsync -a -f '- *.o' @LIB/ /tmp/copy/",
        "cp -r 'my docs' /tmp/copy",
        "rsync -a --exclude node_modules @LIB/ /tmp/copy/",
        "timeout 60 git clone -q . /tmp/copy",
        "bash -lc 'git clone . /tmp/copy'",
        "bash <<'EOF'\ngit clone . /tmp/copy\nEOF",
        'git archive HEAD | (d=$(mktemp -d /tmp/a.XXXX); tar -x -C "$d")',
        "[ -e /tmp/copy ] || { mkdir /tmp/copy && git archive HEAD 2>/dev/null | tar x -C /tmp/copy; }",
        "W=~/work; git archive HEAD | tar -x -C $W/snap",
        f"cd /tmp/x && git archive --remote={URL} HEAD src | tar x",
        "cp -a {src,build} /tmp/copy",
        f"git init -q /tmp/x && cd /tmp/x && git fetch --depth 1 {URL} main",
        f"git init -q /tmp/x && cd /tmp/x && git remote add origin {URL} && git fetch origin",
        f"git init -q /tmp/x && cd /tmp/x && git remote add -f up {URL}",
        f"git init -q /tmp/x && cd /tmp/x && git remote add up {URL} && git fetch --all",
        f"git init -q /tmp/x && cd /tmp/x && git fetch -t {URL}",
        "git init -q /tmp/x && git -C /tmp/x fetch @LIB HEAD",
        "git init -q /tmp/x && cd /tmp/x && git remote add o @LIB && git pull o main",
        "git archive HEAD |\n  tar x -C /tmp/copy",
        "{ echo; git archive HEAD; } | tar x -C /tmp/copy",
        "for r in a; do git archive HEAD; done | tar x -C /tmp/copy",
        "git archive HEAD | if true; then tar x -C /tmp/copy; fi",
        "git archive HEAD | bash -c 'tar x -C /tmp/copy'",
        "git archive HEAD | gzip > /tmp/copy.tgz",
        "tar -c -C @LIB src -C /tmp nothing | tar x -C /tmp/copy",
        "git archive HEAD | gzip > /dev/shm/copy.tgz",
        "git archive HEAD | tee /tmp/copy.tar | wc -c",
        "git archive HEAD | tee build/a.tar | tar x -C /tmp/copy",
        "git archive HEAD | cat - | tar x -C /tmp/copy",
        "git archive HEAD | xz -T 0 | tar xJ -C /tmp/copy",
        "git archive HEAD | (gzip) > /tmp/copy.tgz",
        "{ echo; git archive HEAD; } > /tmp/copy.tar",
        "for r in a; do git archive HEAD; done > /tmp/copy.tar",
        "bash -c 'git archive HEAD' > /tmp/copy.tar",
        "git archive -o/tmp/copy.tar HEAD",
        "d=$(mktemp -dp/tmp copy.XXXXXX) && git clone -q . $d/r",
        f"git init -q /tmp/x && cd /tmp/x && git remote add origin {URL}"
        " && git remote set-url --push origin /tmp/o && git fetch origin",
        f"git init -q /tmp/x && cd /tmp/x && git config remote.o.url {URL} && git fetch o",
        f"git init -q /tmp/x && git -C /tmp/x -c remote.o.url={URL} fetch o",
        f"git init -q /tmp/x && cd /tmp/x && git config set remote.o.url {URL} && git fetch o",
        "git archive HEAD | tar -xf - -C /tmp/copy 0<&0",
        "git archive HEAD | tar -xf - -C /tmp/copy 3<&0 <&3",
        "git archive HEAD | zstd | unzstd -o /tmp/copy.tar",
        "cd /tmp; (cd @LIB && git archive HEAD) > copy.tar",
        "cd /tmp; { cd @LIB; git archive HEAD; } > copy.tar",
        "git archive HEAD | cat /dev/null - | tar -xf - -C /tmp/copy",
        "git archive HEAD | cat /dev/stdin | tar -xf - -C /tmp/copy",
        "git archive HEAD | pv --rate-limit 1m | tar -x -C /tmp/copy",
        "git archive HEAD | pv -B 4096 > /tmp/copy.tar",
        "git archive HEAD | zstd -o /tmp/copy.tar.zst",
        "git archive HEAD -- -output > /tmp/copy.tar",
        "git archive -o /dev/stdout HEAD > /tmp/copy.tar",
        "git archive -o /dev/fd/1 HEAD | tar x -C /tmp/copy",
        "mkdir -p @TEMP/toy/sub; git init -q @TEMP/toy; git -C @TEMP/toy/sub fetch ../../work/lib",
        "tar -cf /tmp/source.tar src",
        "tar czf $TMPDIR/source.tgz -C @LIB src",
        "cd /tmp && tar --create --file=source.tar @ROOT/src",
        "git -C /tmp --git-dir=@ROOT/.git checkout HEAD -- .",
        "cd /tmp && git --git-dir @LIB/.git reset --hard",
        "cd /tmp && git --git-dir=$SOMEWHERE/.git checkout HEAD -- .",
        "cd /tmp && git archive --remote=@ROOT -o /tmp/copy.tar HEAD",
        "cd /tmp && git archive --remote @ROOT HEAD | tar x",
        "git archive HEAD 3>/tmp/copy.tar 1>&3",
        "git archive HEAD 3>/tmp/copy.tar >&3-",
        "git archive HEAD 2>/tmp/copy.tar >&2",
        "cd /tmp && git -C @ROOT archive HEAD >123",
        "tar -cf build/a.tar src && tar -xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; cd /tmp/copy; tar xf @ROOT/build/a.tar",
        "git archive HEAD > build/a.tar && tar x -C /tmp/copy < build/a.tar",
        "git archive HEAD > build/a.tar && (tar x -C /tmp/copy) < build/a.tar",
        "git archive HEAD | gzip > build/a.tgz; gunzip -c build/a.tgz | tar x -C /tmp/copy",
        "git -c core.worktree=/tmp/copy checkout HEAD -- .",
        "git --work-tree=/tmp/copy restore --staged --worktree src",
        "cd /tmp && git --git-dir=@ROOT/.git read-tree -mu HEAD",
        "git --work-tree=/tmp/copy restore --staged -qW src",
        "git --work-tree=/tmp/copy restore -SW src",
        "git --work-tree=/tmp/copy restore --stag --work src",
        "git --work-tree=/tmp/copy reset --har",
        "git archive HEAD > build/a.tar && tar xf - -C /tmp/copy 3<build/a.tar 0<&3",
        "git archive -o build/a.tar HEAD; gzip build/a.tar; tar xzf build/a.tar.gz -C /tmp/copy",
        "tar -czf build/a.tar.gz src; gunzip build/a.tar.gz; tar xf build/a.tar -C /tmp/copy",
        "tar -czf build/a.tgz src; gunzip build/a.tgz; tar xf build/a.tar -C /tmp/copy",
        "tar -cJf build/a.txz src; xz -d build/a.txz; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; xz -Flzma build/a.tar"
        "; tar xf build/a.tar.lzma -C /tmp/copy",
        "git archive -o build/a.tar HEAD; gzip -S .z build/a.tar; tar xf build/a.tar.z -C /tmp/copy",
        "git archive -o build/a.tar HEAD; gzip --suffix=.q.z build/a.tar; gunzip -S.q.z"
        " build/a.tar.q.z; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; false && rm build/a.tar; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; false && (cd . ; rm build/a.tar)"
        "; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; false && echo x | tee build/a.tar"
        "; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; false && bash -c 'rm build/a.tar'"
        "; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; false && echo $(rm build/a.tar)"
        "; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; if false; then rm build/a.tar; fi"
        "; tar xf build/a.tar -C /tmp/copy",
        "tar -cf build/a.tar src; false && tar -cf build/a.tar build/out.js"
        "; tar xf build/a.tar -C /tmp/copy",
        "git archive -o build/a.tar HEAD; (cd /tmp/copy && tar x) < build/a.tar",
        "git archive -o build/a.tar HEAD; bash -c 'tar x -C /tmp/copy' < build/a.tar",
    ],
)
def test_notes_each_way_to_make_a_copy(box, command):
    reason = box.shell(command)
    assert reason and "put a copy of a repository in" in reason


def test_the_note_names_the_ways_that_keep_the_work(box):
    reason = box.shell(REPORTED)
    assert "$KORY_CODE_RELAY_PORT/api/agent/repository" in reason
    assert '{"repo": "<name>"}' in reason and "X-Kory-Agent-Session" in reason
    assert "implementation_started" in reason and "POST /api/agent/sessions" in reason
    assert "POST /api/agent/report" in reason and "never" not in reason


@pytest.mark.parametrize(
    "command",
    [
        "git -C @LIB show origin/main:src/a.py > $TMPDIR/a.py",
        "git -C @LIB log -3 && git -C @LIB grep a",
        f"grep -rn 'git clone {URL} /tmp/lib' src",
        "git commit -m 'stop git worktree add /tmp/x'",
        "cat > $TMPDIR/note.md <<'EOF'\ngit clone . /tmp/copy\nEOF",
        "echo hi | tee /tmp/log.txt",
        "git diff > /tmp/change.patch",
        "python3 -m venv /tmp/venv",
        "cp -r build /tmp/build",
        "cp src/a.py /tmp/a.py",
        "cp -r -f build /tmp/build",
        "cp -f src/a.py /tmp/a.py",
        "pushd src && popd && git checkout main && git fetch origin",
        "cd src && cd - && cp -r /tmp/results /tmp/old",
        "pushd src && popd && git archive HEAD | gzip > build/app.tgz",
        "cp -r /tmp/results /tmp/old",
        "git archive HEAD | wc -c",
        "git archive HEAD 2>/tmp/err.txt | wc -c",
        "git archive HEAD | tar -t",
        "git archive HEAD | wc -c; tar -xzf /tmp/tool.tgz -C /tmp/tool",
        "git archive HEAD README.md | tar -xO",
        "curl -s https://example.com/t.tgz | tar xz -C /tmp/tool",
        "git worktree list; git worktree prune; git worktree remove --force /tmp/base",
        "rm -rf /tmp/copy",
        "git init -q /tmp/toy && cd /tmp/toy && echo a > a && git add a && git commit -qm a",
        "git init -q --bare /tmp/o.git && git clone -q /tmp/o.git /tmp/toy && cd /tmp/toy && git push",
        "git init -q /tmp/toy; git -C /tmp/toy worktree add /tmp/toy2",
        "ssh box git clone . /tmp/copy",
        "git checkout main && git fetch origin && git merge origin/main",
        "git --work-tree=. checkout HEAD -- src",
        "git archive HEAD > /dev/null; tar x -C /tmp/tool",
        "git archive HEAD >/dev/null && cat t.tar | tar x -C /tmp/tool",
        "git archive HEAD; tar x -C /tmp/tool",
        "git archive HEAD | wc -c > /tmp/size.txt",
        "git archive HEAD | gzip > build/app.tgz",
        f"git init -q /tmp/a && git -C /tmp/a remote add origin {URL}"
        " && git init -q /tmp/o && git init -q /tmp/b && git -C /tmp/b fetch /tmp/o",
        f"git init -q /tmp/a && git -C /tmp/a remote add origin {URL}"
        " && git -C /tmp/b remote add origin /tmp/o && git -C /tmp/b fetch origin",
        'd=$(mktemp -d build/x.XXX) && git clone -q . "$d/r"',
        "git archive HEAD | cat /tmp/tool.tar | tar -xf - -C /tmp/tool",
        "git archive HEAD | cat README.md > /tmp/log.txt",
        "git archive HEAD | tar -xf - -C /tmp/tool < /tmp/tool.tar",
        "git archive HEAD | (tar -xf - -C /tmp/tool) < /tmp/tool.tar",
        "git archive HEAD | bash -c 'tar x -C /tmp/tool < /tmp/tool.tar'",
        "git archive HEAD | (gzip) > /dev/null",
        "bash -c 'git archive HEAD > /dev/null' > /tmp/log.txt",
        "git archive -o build/app.tar HEAD > /tmp/log.txt",
        "git archive HEAD | tee build/app.tar | wc -c",
        "git init -q /tmp/a && cd /tmp/a && git remote add origin /tmp/o"
        " && git remote set-url origin /tmp/p && git fetch origin main:refs/heads/x && git fetch",
        f"git init -q /tmp/a && cd /tmp/a && git config --get remote.o.url {URL}; git fetch /tmp/o",
        f"git init -q /tmp/a && cd /tmp/a && git -c remote.o.url={URL} remote -v; git fetch /tmp/o",
        "git archive --add-virtual-file -o/tmp/copy:hello HEAD > /dev/null",
        "(cd /tmp && git -C @ROOT archive HEAD) > build/app.tar",
        "git archive HEAD | pv -b README.md > /tmp/log.txt",
        "git archive HEAD | tar -xf - -C /tmp/tool 3</tmp/tool.tar 0<&3",
        "tar -cf build/source.tar src",
        "tar -cf /tmp/build.tar build",
        "tar -cf build/a.tar src && tar -xf build/b.tar -C /tmp/tool",
        "tar -cf build/a.tar src && tar -tf build/a.tar && tar -xf build/a.tar -C build",
        "cd /tmp && git --git-dir=@ROOT/.git reset --soft HEAD",
        "cd /tmp && git --git-dir=@ROOT/.git restore --staged .",
        "git --work-tree=/tmp/copy restore --staged -- --worktree",
        "git --work-tree=/tmp/copy restore --staged --pathspec-from-file -qW",
        "git --work-tree=/tmp/copy restore --staged --pathspec-from -qW",
        "git --work-tree=/tmp/copy restore -Ss --worktree src",
        "git archive -o build/a.tar HEAD && gzip -9 build/a.tar > /tmp/log.txt",
        "tar -czf build/a.tgz src && gzip -t build/a.tgz > /tmp/log.txt && gzip -lv build/a.tgz",
        "git archive -o build/a.tar HEAD; true && ls; rm build/a.tar"
        "; curl -so build/a.tar https://example.com/t; tar xf build/a.tar -C /tmp/t",
        "git archive -o build/a.tar HEAD; (true && ls); (rm build/a.tar)"
        "; curl -so build/a.tar https://example.com/t; tar xf build/a.tar -C /tmp/t",
        "tar -cf build/a.tar src; tar -cf build/a.tar build/out.js; tar xf build/a.tar -C /tmp/t",
        "tar -cf build/a.tar src; curl -s https://example.com/t > build/a.tar"
        " && tar xf build/a.tar -C /tmp/t",
        "git archive -o build/a.tar HEAD; (cd build && tar x -C /tmp/tool) < a.tar",
        "git reset -q --hard && git restore src && git switch main",
        "git -C @LIB reset -q --hard && git -C @LIB/src checkout main",
        "tar -tf /tmp/source.tar src; tar -xf /tmp/tool.tar -C /tmp/tool",
        "git --git-dir=.git checkout main",
        "git -C @LIB --git-dir=.git checkout main",
        "git init -q /tmp/o && cd /tmp && git archive --remote=/tmp/o -o /tmp/o.tar HEAD",
        "git archive HEAD 3>/tmp/log.txt | wc -c",
        "git archive HEAD 3>/tmp/log.txt 1>&3 >build/app.tar",
    ],
)
def test_allows_reads_temporary_files_and_repositories_a_test_makes(box, command):
    assert box.shell(command) is None


def _clone(box: Box) -> Path:
    _git(box.root, "clone", "-q", str(box.other), str(box.temp / "copy"))
    config = box.temp / "copy/.git/config"
    config.write_text(config.read_text().replace(str(box.other), URL))
    return box.temp / "copy"


def _worktree(box: Box) -> Path:
    _git(box.root, "worktree", "add", "-q", "--detach", str(box.temp / "copy"))
    return box.temp / "copy"


def _bare(box: Box) -> Path:
    _git(box.root, "clone", "-q", "--bare", str(box.other), str(box.temp / "copy.git"))
    return box.temp / "copy.git"


def _fetched(box: Box) -> Path:
    (box.temp / "copy").mkdir()
    _git(box.temp / "copy", "init", "-q")
    _git(box.temp / "copy", "fetch", "-q", str(box.other), "HEAD")
    return box.temp / "copy"


def _unpacked(box: Box) -> Path:
    shutil.copytree(box.root, box.temp / "g/copy", ignore=lambda *_: [".git"])
    return box.temp / "g/copy"


def _packed(box: Box) -> Path:
    copy = _clone(box)
    _git(copy, "remote", "set-head", "origin", "--delete")
    _git(copy, "pack-refs", "--all")
    shutil.rmtree(copy / ".git/refs/remotes")
    return copy


def _tag(box: Box) -> Path:
    """Of one tag, so with no branch of its remote."""
    _git(box.other, "tag", "v1")
    copy = box.temp / "copy"
    _git(box.root, "clone", "-q", "--depth=1", "--branch=v1", f"file://{box.other}", str(copy))
    return copy


def _revision(box: Box) -> Path:
    """What ``git clone --revision`` leaves. Older versions of git do not have it."""
    copy = _tag(box)
    _git(copy, "config", "--unset", "remote.origin.fetch")
    _git(copy, "tag", "--delete", "v1")
    return copy


def _named(box: Box) -> Path:
    """A revision whose URL looks like the name of a remote branch."""
    copy = _revision(box)
    _git(copy, "remote", "set-url", "origin", "https://git.example.com/refs/remotes/lib.git")
    return copy


def _dotted(box: Box) -> Path:
    """Its config has the older way to write the section of a remote."""
    copy = _clone(box)
    config = copy / ".git/config"
    config.write_text(config.read_text().replace('[remote "origin"]', "[remote.origin]"))
    (copy / ".git/FETCH_HEAD").unlink(missing_ok=True)
    return copy


def _spaced(box: Box) -> Path:
    real = box.other.rename(box.root.parent / "shared lib")
    (box.temp / "copy").mkdir()
    _git(box.temp / "copy", "init", "-q")
    _git(real, "branch", "it's")
    _git(box.temp / "copy", "fetch", "-q", str(real), "it's")
    return box.temp / "copy"


def _relative(box: Box) -> Path:
    copy = _worktree(box)
    pointer = (copy / ".git").read_text().partition("gitdir:")[2].strip()
    (copy / ".git").write_text(f"gitdir: {os.path.relpath(pointer, copy)}\n")
    return copy


@pytest.mark.parametrize(
    "make",
    [
        *(_clone, _worktree, _bare, _fetched, _unpacked, _packed),
        *(_relative, _tag, _revision, _named, _spaced, _dotted),
    ],
)
def test_a_copy_that_is_already_there_can_only_be_read_or_deleted(box, make):
    copy = make(box)
    assert "scratch copy" in box.edit(copy / "src/a.py")
    assert "scratch copy" in box.edit(copy / "src/deep/new.py")
    for command in (
        f"cd {copy} && git commit -am x",
        f"git -C {copy} push",
        f"git -C {copy} rm --cached src/a.py",
        f"git -C {copy} mv src/a.py src/b.py",
        f"git --git-dir={copy}/.git --work-tree={copy} commit -m x",
        f"sed -i s/1/2/ {copy}/src/a.py",
        f"echo x >> {copy}/README.md",
        f"cp src/a.py {copy}/src/",
        f"git clone {copy} /tmp/second",
    ):
        assert box.shell(command), command
    for command in (
        f"cat {copy}/src/a.py; git -C {copy} status; git -C {copy} diff",
        f"git -C {copy} stash list; git -C {copy} stash show -p",
        f"(cd {copy} && ls); echo x > notes.md; git commit -m x",
        f"rm -rf {copy}",
    ):
        assert box.shell(command) is None, command
    assert box.edit(box.temp / "notes.md") is None


def test_a_temporary_repository_of_a_test_stays_editable(box):
    toy = box.temp / "toy"
    toy.mkdir()
    _git(toy, "init", "-q")
    shutil.copytree(HOOKS, toy / ".agents/hooks/kory-source")
    assert box.edit(toy / "a.py") is None
    # A repository that names itself is not a copy of another one.
    _git(toy, "commit", "-q", "--allow-empty", "-m", "x")
    _git(toy, "remote", "add", "origin", str(toy))
    _git(toy, "fetch", "-q", "origin")
    assert box.edit(toy / "a.py") is None
    assert box.shell(f"git -C {toy} commit -m x") is None
    # A real remote that nothing was fetched from does not make it a copy.
    _git(toy, "remote", "add", "real", URL)
    _git(toy, "remote", "add", "--mirror=fetch", "all", URL)
    _git(toy, "checkout", "-q", "--detach")
    _git(toy, "update-ref", "-d", "refs/remotes/origin/HEAD")
    for ref in (toy / ".git/refs/remotes/origin").glob("*"):
        ref.unlink()
    with (toy / ".git/config").open("a") as config:
        config.write(f'[submodule "fixture"]\n\turl = {URL}\n')
    assert box.edit(toy / "a.py") is None


def test_a_worktree_of_a_test_repository_stays_editable(box):
    toy, tree = box.temp / "toy", box.temp / "tree"
    toy.mkdir()
    _git(toy, "init", "-q")
    _git(toy, "commit", "-q", "--allow-empty", "-m", "x")
    _git(toy, "worktree", "add", "-q", str(tree))
    assert box.edit(tree / "a.py") is None
    (tree / ".git").write_text("gitdir: ../toy/.git/worktrees/tree\n")
    assert box.edit(tree / "a.py") is None


def test_a_remote_that_is_already_there_counts(box):
    toy = box.temp / "toy"
    toy.mkdir()
    _git(toy, "init", "-q")
    _git(toy, "remote", "add", "origin", str(box.temp / "none"))
    _git(toy, "remote", "add", "real", str(box.root))
    # Which remote git would read is not worked out: one real remote is enough.
    for command in ("fetch", "fetch origin", "fetch real", "fetch --all", "pull"):
        assert "put a copy" in box.shell(f"git -C {toy} {command}")
    assert "put a copy" in box.shell(f"git -C {toy} remote update")
    # A nested repository that this command makes has remotes of its own.
    _git(toy, "remote", "set-url", "origin", str(box.root))
    nested = f"git init -q {toy}/in && git -C {toy}/in remote add origin {box.temp}/none"
    assert box.shell(f"{nested} && git -C {toy}/in fetch") is None


def test_a_rewritten_url_leads_where_git_goes(box):
    toy, none = box.temp / "toy", box.temp / "none"
    toy.mkdir()
    _git(toy, "init", "-q")
    _git(toy, "remote", "add", "origin", f"{none}/lib")
    assert box.shell(f"git -C {toy} fetch") is None
    rule = f"url.{box.other.parent}/.insteadOf"
    assert "put a copy" in box.shell(f"git -C {toy} -c {rule}={none}/ fetch")
    _git(toy, "config", rule, f"{none}/")
    assert "put a copy" in box.shell(f"git -C {toy} fetch")
    # The rule of one repository is not that of the next.
    other = f"git init -q {box.temp}/b && git -C {box.temp}/b fetch {none}/lib"
    assert box.shell(f"git -C {toy} remote -v; {other}") is None
    # A rule of the user is for each repository, also a new one, and may have a space in it.
    real = box.root.parent / "my work"
    box.other.parent.joinpath("lib").rename(real)
    home = box.temp.parent / "home"
    home.mkdir(exist_ok=True)
    (home / ".gitconfig").write_text(f'[url "{real}"]\n\tinsteadOf = {none}/lib\n')
    assert "put a copy" in box.shell(other)


def test_a_configured_work_tree_is_where_the_files_go(box):
    (box.temp / "copy").mkdir()
    _git(box.root, "config", "core.worktree", str(box.temp / "copy"))
    for command in ("git --git-dir=.git checkout HEAD -- .", "git checkout HEAD -- ."):
        assert "put a copy" in box.shell(command)
    _git(box.root, "config", "core.worktree", "../../../temp/copy")
    assert "put a copy" in box.shell("git reset --hard")
    _git(box.root, "config", "core.worktree", str(box.root.parent))
    assert "put a copy" in box.shell("git reset --hard")
    # That of a submodule names the folder it is in.
    _git(box.root, "config", "core.worktree", "..")
    assert box.shell("git checkout HEAD -- . && git --git-dir=.git checkout main") is None
    _git(box.other, "config", "core.worktree", "..")
    assert box.shell("git -C @LIB/src checkout HEAD -- .") is None


def test_a_repository_that_git_cannot_answer_for_counts_as_real(box):
    """A stalled or damaged repository is refused. The hook must not crash and let it pass."""
    toy, tools = box.temp / "toy", box.temp / "tools"
    toy.mkdir()
    _git(toy, "init", "-q")
    tools.mkdir()
    (tools / "git").write_text("#!/bin/sh\nexec sleep 20\n")
    (tools / "git").chmod(0o755)
    path = f"{tools}:{os.environ['PATH']}"
    assert "put a copy" in box.shell("cp -r build /tmp/build", PATH=path)
    assert "scratch copy" in box.shell(f"echo x > {toy}/a", PATH=path)
    (box.temp / "bad").mkdir()
    (box.temp / "bad/.git").write_bytes(b"\xff\xfe")
    assert "scratch copy" in box.edit(box.temp / "bad/a.py")
    # A named pipe has no end, and a very large file takes all memory.
    assert box.edit(toy / "a.py") is None
    os.mkfifo(toy / ".git/FETCH_HEAD")
    assert "scratch copy" in box.edit(toy / "a.py")
    (toy / ".git/FETCH_HEAD").unlink()
    (toy / ".git/FETCH_HEAD").write_bytes(b"x" * (2 << 20))
    assert "scratch copy" in box.edit(toy / "a.py")


def test_checkouts_below_a_temporary_folder_are_real(box):
    """The folder of the session's checkout holds real checkouts, wherever it is."""
    env = {"TMPDIR": str(box.root.parent.parent)}
    assert "put a copy" in box.shell("cp -r @LIB/src /tmp/copy", **env)
    assert "put a copy" in box.shell("git -C @LIB archive HEAD | tar x -C /tmp/copy", **env)
    assert box.shell("git init -q $TMPDIR/toy && git clone $TMPDIR/toy $TMPDIR/b", **env) is None
    # A clone in a scratch folder next to the checkouts is still a copy.
    copy = box.root.parent / "scratch/copy"
    _git(box.root, "clone", "-q", str(box.root), str(copy))
    direct = box.root.parent / "scratch-copy"
    _git(box.root, "clone", "-q", str(box.root), str(direct))
    for each in (copy, direct):
        edit = {"file_path": str(each / "src/a.py"), "content": "x\n"}
        assert "scratch copy" in box.call("Write", edit, **env)
    beside = {"file_path": str(box.other / "src/a.py"), "content": "x\n"}
    assert box.call("Write", beside, **env) is None


def test_a_checkout_that_is_itself_in_a_temporary_folder_is_usable(tmp_path):
    box = Box(tmp_path / "temp-root")
    env = {"TMPDIR": str(tmp_path)}
    call = {"file_path": str(box.root / "src/a.py"), "content": "x\n"}
    assert box.call("Write", call, **env) is None
    assert box.shell("git add -A && git commit -m x && echo x > src/b.py", **env) is None
    assert box.shell("git clone . ../copy", **env)


def test_applies_only_in_a_kory_code_session(box):
    assert box.shell(REPORTED, KORY_CODE_SESSION_ID="") is None
    copy = _clone(box)
    assert box.shell(f"git -C {copy} commit -m x", KORY_CODE_SESSION_ID="") is None


@pytest.mark.parametrize("client", CLIENTS)
def test_every_client_gets_the_note_and_goes_on(box, client):
    command = REPORTED.replace("@LIB", str(box.other))
    copy = _clone(box)
    patch = f"*** Begin Patch\n*** Add File: {copy}/n.py\n+x\n*** End Patch"
    names = {
        "claude": ("Bash", {"command": command}, "Write", {"file_path": "@", "content": "x"}),
        "codex": ("Bash", {"command": command}, "apply_patch", {"command": patch}),
        "grok": (
            "run_terminal_command",
            {"command": command},
            "write_file",
            {"path": "@", "contents": "x"},
        ),
        "agy": (
            "run_command",
            {"CommandLine": command},
            "write_file",
            {"Path": "@", "Content": "x"},
        ),
        "kory": ("developer__shell", {"command": command}, "write", {"path": "@", "content": "x"}),
    }[client]
    for name, given in (names[:2], names[2:]):
        given = {k: f"{copy}/n.py" if v == "@" else v for k, v in given.items()}
        payload: dict = {"cwd": str(box.root), "tool_name": name, "tool_input": given}
        if client == "grok":
            payload = {"cwd": str(box.root), "toolName": name, "toolInput": given}
            payload |= {"sessionId": "s", "hookEventName": "PreToolUse"}
        elif client == "agy":
            payload = {"conversationId": "s", "hookEventName": "PreToolUse"}
            payload |= {
                "workspacePaths": [str(box.root)],
                "toolCall": {"name": name, "args": given},
            }
        elif client == "kory":
            payload = {"session_id": "s", "event": "PreToolUse", "working_dir": str(box.root)}
            payload |= {"tool_name": name, "tool_input": given}
        else:
            payload |= {"session_id": "s", "hook_event_name": "PreToolUse"}
        done = box.fire(payload)
        assert done.returncode == 0 and "decision" not in done.stdout
        assert "scratch copy" in done.stdout + done.stderr


def test_with_the_checks_on_a_scratch_copy_leaves_a_note_too(box):
    call = {
        "session_id": "s-1",
        "hook_event_name": "PreToolUse",
        "cwd": str(box.root),
        "tool_name": "Bash",
        "tool_input": {"command": f"cp -r {box.other}/src /tmp/copy"},
    }
    done = box.fire(call, KORY_SOURCE_DECISION_CHECKS="")
    assert done.returncode == 0 and "decision" not in json.loads(done.stdout)
    assert "scratch copy" in done.stdout
