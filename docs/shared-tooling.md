# Shared agent hooks, skills and rules

Kory Source keeps the hooks, skills and rules that agent CLIs need to use it well, and
installs them in the repositories that use it. An engineer gets them with
`git pull`. Nothing is installed on a machine.

## Install or update

From an up-to-date Kory Source checkout, with Python 3.9 or later:

```bash
python3 scripts/install_shared_tooling.py --target /path/to/repository
```

Commit the result. The script

- copies the files that `.agents/hooks/kory-source/files.json` lists, and no
  other file;
- in settings files and `AGENTS.md`, changes only the Kory Source entries and
  the one marked section;
- leaves a repository's own Kory Source server entry as it is;
- changes nothing on a second run;
- writes nothing at all if a settings file is not valid JSON, a path is ignored
  by git, a folder link leads out of the repository, or the repository has its
  own skill with the name of a shared one.

This repository holds the originals, at the paths they are installed to. There
is no second copy, so the script changes nothing here. CI checks that.

After the first install, a Kory Source deployment can keep a repository current
with one ticket and one pull request per change. See "Shared files update jobs"
in [ticket-dispatch.md](ticket-dispatch.md).

To share another file, add its path to `copy` in `files.json`. A path may be a
relative link to a listed file or its folder. Every file of a shared skill must
be listed, and it must hold nothing about one organization.

## What is installed

| Path | Read by |
|---|---|
| `.agents/hooks/kory-source/` | every client, through its settings file |
| `.claude/settings.json` | Claude Code, and Grok through its Claude Code support |
| `.codex/hooks.json` | Codex |
| `.agents/hooks.json` | Antigravity (`agy`) |
| `.agents/plugins/kory-source/` | the kory CLI |
| `.mcp.json`, the `kory` server | Claude Code, Grok and the kory CLI |
| `.codex/config.toml`, one marked block | Codex |
| `.agents/plugins/kory-source/mcp_config.json` | Antigravity (`agy`) |
| `AGENTS.md`, one marked section | every client |
| `.claude/skills/<name>/` | Claude Code, and Grok through its Claude Code support |
| `.agents/skills/<name>`, a link to the folder above | Codex, Antigravity and the kory CLI |

`.agents/hooks/kory-source/installed.json` exists only in a repository the
script installed into. It holds the hash of everything installed.

## Skills

| Skill | Use |
|---|---|
| `create-plan`, `select-plan`, `integrate-plan` | write, choose and combine plans |
| `implement-work`, `review-work` | build a plan, and check the result |
| `ship-pr`, `finalize-pr`, `review-pr` | open, review and merge a pull request |
| `investigate` | answer a question from recorded decisions and the code |
| `work-ticket` | file tickets in Linear and Kory Source, and manage them |

They run on a stock macOS: bash 3.2, BSD tools and Python 3.9. `ship-pr` needs
`git` and a signed-in `gh`. `review-pr` also needs `node`.

**Same name.** The script never replaces a skill the repository wrote itself. It
lists the paths and writes nothing. Rename or remove them, then run it again.

**The merge gate on a laptop.** A pull request must not be judged by gate code it
changed itself. So `ship-pr` takes its gate helpers from the merge base with the
default branch, and checks that branch against GitHub. The pull request that first
installs the skills, and a branch cut before it, has no helpers there. Wait for
their checks and review by hand, or update the branch. In a Kory Code session the helpers come from
the Kory Code install, and there is no fallback.

**Review outage.** Set `KORY_SOURCE_URL` to the address of your Kory Source
service to let `ship-pr` confirm that it is down. A service that answers but
finishes no reviews also counts as an outage. `ship-pr` reads that from the
repository's pull requests on GitHub, so it needs no setting: no gate or 5/5
review on any of them for 60 minutes, while at least 3 open heads from the last
12 hours have waited 30 minutes or more. Otherwise a missing review holds the
merge.

## MCP server entry

Each client gets a server named `kory`, so an agent can reach `put_decision` and
the other tools. The entries hold the server's address and no token or header:
each person signs in once per client. The originals are `.mcp.json`,
`.codex/config.toml` and `.agents/plugins/kory-source/mcp_config.json` here. An
organization that runs its own Kory Source changes the address in those three
files. A test allows that one address there and no other organization text.

An existing server stays exactly as it is. If `.mcp.json` or
`.codex/config.toml` already has a server named `kory`, or any server at the
same address, the script adds nothing to that file, and the guard does not
protect the entry. The session-start report tells a client when its file has no
entry.

In `.codex/config.toml`, a key below the end marker still belongs to the marked
table, because the markers are only comments. The guard refuses an edit that
changes the server from outside the block. If the file already has one, the
installer writes nothing and the session-start report says what to delete.

**The address must be exactly the gateway address that the kory router
trusts**, which is `gateway_url` under `agent_networks` in its configuration.
The router joins its agent network from a checkout that has no `.mcp.json`. Once
that file exists, it joins only if the file has a server with the network's name
(here `kory`) at that exact address. Measured with kory 1.55.0:

| `.mcp.json` in the checkout | Joins the agent network |
|---|---|
| no file | yes |
| `kory` at the gateway address | yes |
| `kory` at another address | no |
| `kory` with a variable that is not set and has no default | no |
| only a server with another name | no |

| Client | Asks before it uses the entry |
|---|---|
| Claude Code 2.1.354 | yes, the person approves the server |
| Grok 1.0.116 | yes, the person trusts the folder |
| Codex 0.179.0 | yes, the person trusts the project |
| kory CLI 1.55.0 | no |
| Antigravity (`agy`) 1.5.28 | not known |

For `agy`, its plugin validator accepts the entry, but nobody has confirmed that
a live session loads it.

## What the hooks stop

The [guard](#guard) on the installed files always refuses. No setting turns it off. By
default the others refuse and hold too: see [decision-checks-on.md](decision-checks-on.md).
With `KORY_SOURCE_DECISION_CHECKS=off` in the environment of the agent CLI, no other shared
hook refuses, holds or delays anything: it writes a note and lets the agent go on. The rest
of this page describes that position. The notes are

- one JSON line each in `~/.local/state/kory-source-hooks/notes.jsonl` (under
  `$XDG_STATE_HOME` when that is set). The file is rotated at 1 MB;
- given to the agent as context, where the client can show it.

Filing a ticket, offering `Create EPIC` and reporting a plan have no hook at all. They
need no decision check, and no question to the owner takes the place of one. For a detail
that no recorded decision covers, the installed rules tell the agent to take the safest
reading, write it as an assumption in the pull request description and go on.

What still protects production data, access and secrets is enforced where those are
used, on the server, not in these hooks. A direct prohibition by a person, and the
three rules above, also stop a merge: see
[registry-conflict-gate.md](registry-conflict-gate.md).

## Saved-rule note

When a turn ends, a note is left if

- this session wrote an agent memory file and no `put_decision` call recorded
  it, or
- the reply says that a rule is saved, and no `put_decision` call succeeded in
  that turn.

The turn ends either way. The agent reads the note once, at the start of its next turn.
A memory is never blocked, changed or deleted.

Only a save on a server named `kory`, `kory-source` or `kory_source` counts, also
through a wrapper tool that names the server or through `kory mcp-call`. A
`kory mcp-call` with `--url` does not count, because its server name proves nothing.

A decision that covers a memory file names it in its body, on a line
`Memory file: <file name>`.

An interrupted turn sends no turn end, so its save must not support a claim in the
next turn. The check drops such a save when a later event of the main agent has
another `prompt_id`. A client that sends no such id keeps today's gap: a false claim
in the turn after an interrupted save gets no note.

| Client | What it sends | False claim after an interrupted save |
|---|---|---|
| Claude Code 2.1.358, `claude -p` | a `prompt_id` on every event. It is new for each prompt, and stays the same for a message or a finished background task in the middle of a turn | noted |
| Claude Code, interactive terminal | not measured. If a message in the middle of a turn had a new id there, a true claim after it would get a note | noted if it sends the same ids |
| Codex 0.180.0 | a `turn_id` with each new prompt. Its other events are not measured | no note |
| kory CLI 1.55.0 | no id of a prompt or turn | no note |
| Grok 1.0.116, Antigravity (`agy`) 1.5.28 | not measured | no note |

A save by a subagent is not tied to a prompt, because a background subagent can
finish after its turn, and a reply that reports its save is true. So a false claim
after an interrupted turn in which a subagent saved gets no note either.

The check reads the reply with English patterns. It can miss an unusual wording,
and it can note a turn that made no such claim. It
sees memory files that an agent's tool call wrote, not notes a CLI saves by
itself in the background.

In a shell command it sees redirects, common file commands, and paths named to an
interpreter such as `python3` or `node`. A memory written inside a script file that
the command runs directly, such as `./save.sh`, is not seen.

Session state is kept in `~/.local/state/kory-source-hooks/`. It holds file
paths, hashes and times, never memory or reply text.

A save that Kory Source holds (see [decision-challenges.md](decision-challenges.md)) is not
a save yet. It counts once the comparison or the person's answer stored it.

## Scope and another author's area

Agents work out who a decision is for, and only a person confirms a change to another
author's area. The hook reminds the agent of both:

| Rule | What the hook does |
|---|---|
| Never ask for a scope | It refuses a question about a decision, rule or preference whose options are scopes, with Personal as one of them. |
| A missing scope means Personal | After such a save, a note says so, and says to save product behavior again as `repo` or `org`. |
| Product behavior is never Personal | After a Personal save that is tied to code, a note says the same. |
| Only the person's own answer confirms an override | When Kory Source names the changes, a note says so, and says to ask the person. |
| No answer saves nothing, and the agent says so | The same note says so. |

The scope question is the only thing it refuses. It compares nothing with a recorded
decision, so `KORY_SOURCE_DECISION_CHECKS` does not change it. It never refuses the answer
that an agent sends for a held decision: Kory Source checks the person's words itself. It
holds no turn, push or pull request, and a check that breaks lets the agent go on. It keeps
no state.

It reads scope names in English. On a kory CLI that sends its hooks no tool result, it only
refuses the scope question where the client's question tool is known.

## Judge prompts of a text check

`check_text_decisions` is an optional report that a person can ask for. While the
decision checks are on, a plan or ticket also needs it: see
[decision-checks-on.md](decision-checks-on.md).

**Who answers.** The coding agent that wrote the plan or ticket compares it with the saved
decisions itself, in its own session. The check needs no separate judge, helper or delegate,
whatever the model. The tool calls still need verified session evidence: without it the check
returns `not_run`. Having no helper is never a reason to report `not checked`. A clash that a
newer owner decision has not settled blocks the offer and the filing while the decision checks
are on. Kory
Source cannot prove how carefully a prompt was answered.

**Prompt files.** The agent must read each prompt word for word. So the hook saves each prompt
that a check hands out, which holds decision wording, and names the file to the agent.

- The file is in `kory-source-hooks/judge-prompts/` under `$XDG_STATE_HOME`, or under
  `~/.local/state` when that is not set. The folder has mode 0700 and the file is created with
  mode 0600.
- Nothing is saved if that folder is open to others, is a link, or is inside a git
  checkout or `KORY_CODE_ROOT`. The hook cannot tell whether a folder is synced, so do
  not sync the state folder. The agent then reads the prompt in the
  tool's reply.
- The file is deleted when its answer is sent, when the check ends, when a new check of
  the text starts, and when the turn ends. Any later hook event of any session deletes one
  that is two hours old. If no session runs, it stays until one does. A failed call
  deletes every file of its check. Read the open prompts again.
- Claude Code may not tell this hook about a failed tool call. The file then goes
  when the turn ends.
- A prompt that Kory Source sends in fragments, for a very long text, gets no file.

A new check presents one prompt for all judgments and takes one answer. The hook still
reads older replies from jobs created before this change.

| Client | Prompt file | The note reaches the agent |
|---|---|---|
| Claude Code 2.1.357 | file seen live, comparison tested with fixtures | seen live |
| Codex | tested with fixtures in the captured format | not proved |
| Grok, Antigravity (`agy`) | tested with fixtures only | not proved |
| kory CLI 1.55.0 | no, it sends its hooks no tool result | not proved |

## Guard

In an installed repository, an agent cannot edit or delete the installed files,
or the Kory Source part of a settings file or `AGENTS.md`. The rest of those
files stays open. In this repository every edit is allowed.

The guard reads edit tools, patches and these shell commands: output
redirection, `rm`, `rmdir`, `unlink`, `shred`, `trash`, `mv`, `cp`, `install`,
`ln`, `rsync`, `tee`, `truncate`, `dd`, `chmod`, `find` with `-delete` or an
`-exec` of a remover, in-place `sed`, `perl` and `ruby`, `git rm` and `git mv`.
Bytes that are not UTF-8 in a settings file or `AGENTS.md` do not switch it off. If they
are in the Kory Source part, only an edit that restores that part goes through.
It follows `cd`, simple variables, `sudo` and `env` style wrappers, the folder of
`env -C`, the command inside `env -S`, and `bash -c`. A plain `cd`, `pushd` or `popd`
also moves the shell through `builtin`. A move wrapped in `command` or `builtin --` may
leave the shell where it was, depending on the shell. The guard follows each possible
outcome and refuses the command if a target resolves to an installed file from any folder
the shell might be in. This includes mixed outcomes across moves, and changes made by
`eval` that affect later commands in the same shell. Each child shell can handle its
wrappers differently from its parent. A move behind `env`, `nice`,
`sudo`, `nohup`, `timeout`, `xargs` or `exec`, or in `command -v cd`, leaves the shell where it
is. So after `env cd DIR; rm hook.py` the guard checks `hook.py` in the folder before the `cd`,
not in `DIR`. It also follows a folder change inside `eval` when the shell runs that `eval`
itself. After a certain move, it checks later relative paths in the destination directory.
If the move may fail or may be skipped, it also checks the starting directory. This
includes conditional branches and loop bodies that may never run. The guard carries each
possible directory and directory stack into later loop iterations. It uses known
exit statuses of compound commands to follow `&&` and `||` and keeps both paths when
the status is unknown. It follows explicit
logical and physical `cd` modes and checks both destinations when a symlink and a
parent component make the mode matter and the mode is unknown. It also accounts for Bash
using a physical destination when a logical move would fail. Changes inside
a background `eval` or a non-final pipeline stage stay in that stage. The guard skips changes
that cannot affect a file operation. When directory analysis reaches its limit, the guard
refuses the command and asks for smaller shell calls. `chmod -R` is refused on a folder
that holds installed files, which includes the repository and the folders above it. A folder
that holds only a shared settings file or `AGENTS.md` stays open to it. A path through a `.agents/skills/` link counts as the file it leads to.

It does not catch

- a script or program that writes files itself, such as `python3 -c`, `node`,
  `ed`, `patch` or `git apply`;
- a file run with `source` or `.`, which the guard does not read, so it sees neither a `cd`
  nor an `rm` in it;
- `git checkout`, `git restore`, `git reset` and `git stash`, which move between
  committed versions;
- `env -S` with a text that the shell builds, such as `env -S "$COMMAND"`, or with a line
  break in the text, where versions of `env` differ;
- `chmod -R` on a folder above a repository that the agent does not work in;
- a folder copied over an installed one with `rsync`, or a command that hides
  the path, such as `xargs rm` with names from a pipe.

### Scratch copies in Kory Code

Inside a Kory Code session, which sets `KORY_CODE_SESSION_ID`, the hooks also leave a
note when an agent works in a scratch copy of a repository. A laptop session has no
checkout switch, so nothing here applies to it.

A note is left for

- `git clone`, `gh repo clone`, `git worktree add` or `move`, `git archive` that is
  unpacked or written to a file, also through a filter such as `gzip`, `git checkout-index --prefix`, and a
  `git --work-tree` checkout, when the result lands anywhere but the session's own
  checkout or in a place the check cannot work out;
- `cp -r`, `rsync` or `tar` of tracked folders into a temporary folder, also as an
  archive file;
- a fetch or pull into a temporary repository that has a real remote or is given
  one. One is enough: which remote git would read is not worked out;
- file edits, commits and other git writes in a copy that is already in a temporary
  folder. The copy can still be read and deleted.

The note names the usual way: move the session with
`POST /api/agent/repository`, or start a session in the other repository when work
has begun. The command itself runs.

No note for: notes, logs, patches, caches and untracked build output in a
temporary folder, reading another checkout with `git -C` or `git show`, and a
temporary repository that a test makes itself.

A repository counts as a test's own only when it is in a temporary folder and has
nothing fetched from a real one. A checkout beside the session's own is real,
also when both are below a temporary folder. When `git` does not answer within
three seconds, or a file in `.git` cannot be read, the check takes the repository as
real. It reads what git recorded there, so it does not notice a copy whose remotes and
fetch records were removed by hand.

It reads the command text. It does not see a copy that a script file or a program
such as `python3 -c` makes, or one made file by file. It knows an unpacked copy with
no `.git` only by its `.agents/hooks` or `.agents/skills` folder.

### Text files for GitHub

Sessions on one machine that all write `/tmp/body.md` publish each other's text. So the
hooks refuse a `gh pr` or `gh issue` command whose `--body-file` (`-F`) is a file other
sessions can write too, in every client. `gh api` with `--input <file>`
or `-F <field>=@<file>`, and a file sent with `--body-file - < <file>`, count the same.

Accepted:

- a file in a folder named `kory-session-<session id>` or `<session id>`. The skills use
  `${TMPDIR:-/tmp}/kory-session-<session id>`. The id is `KORY_CODE_SESSION_ID`, or the
  session id that the client sends to its hooks, so a plain CLI session has one too;
- a file that `mktemp` makes in the same command;
- a file in a git checkout. Two sessions in one checkout still share it.

Everything else is refused, such as `/tmp/body.md` or a file in the home folder. The refusal
prints the folder to use.

The hooks do not work out what a shell would do. They also refuse a command when they cannot be
sure which file it sends, even if that file is harmless. Write the path in one of these ways:

- written out in full. A relative path works too, if nothing in the command changes the folder;
- with `HOME`, `TMPDIR`, `KORY_CODE_SESSION_ID` or `CLAUDE_CODE_SESSION_ID`, if the command does
  not set that variable;
- with a variable that the same command sets once from a single `mktemp`, used as `"$f"`.
  A folder from `mktemp -d` does not count, because a path in it is wrong when it fails. Capture
  the full output without redirects, and keep the working directory fixed for a relative
  result. `$TMPDIR` needs to be set, or be written `${TMPDIR:-/tmp}`.

Any other variable, a wildcard, or a `gh` command with a text file inside `eval`, `env -S` or
`bash -c`, or after `sudo`, `find` or `xargs`, is refused. The hooks do not read the options of a
program that runs `gh`, so they can also refuse a command that only prints such words.

Text from a pipe, as in `cat <file> | gh pr create --body-file -`, is refused too, because the pipe
can send any file. So is text that a group of commands or another descriptor hands to `gh`. One
heredoc, here-string or `< <file>` on the `gh` command itself is accepted, with no pipe into it and no
other redirect of its input.

In a command that can publish text (`gh pr` or `gh issue` with `create`, `edit`, `comment`,
`review` or `merge`, and every `gh api`), an unknown value can also hide an option that names a
file. So write out the number, and put quotes around other variables:

- refused: `gh pr edit $N --title $T`, `gh pr edit 7 $ARGS`, `gh api "$URL"`,
  `gh api <path> -F page="$P"`;
- accepted: `gh pr edit 7 --title "$T"`, `gh api "repos/acme/app/pulls/$N"`,
  `gh api <path> -f title="$T"`.

This checks a path, nothing more. It does not see `--body "$(cat /tmp/body.md)"`, a
script that runs `gh`, a path that only the shell knows, or
another program that replaces the file in the same tool call.

### Report at session start

When a session starts, the hook compares the installed files with
`installed.json` and reports any that are missing or differ, including the MCP
server entry. It makes no network
call, so it cannot tell that Kory Source has a newer version.

## Trust

Some clients run a repository's hooks only after the person trusts them:

- **Codex**: trust the project, then approve its hooks.
- **Grok**: run `/hooks-trust`, or start it with `--trust`.

Until then those hooks do not run, and nothing reports it. An error inside a
hook lets the agent go on.
