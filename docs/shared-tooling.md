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
| `linear` | read and write issues |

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
service to let `ship-pr` confirm that it is down. Without it, a missing review
always holds the merge.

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

## Saved-rule check

When a turn ends, it is held once if

- this session wrote an agent memory file and no `put_decision` call recorded
  it, or
- the reply says that a rule is saved, and no `put_decision` call succeeded in
  that turn.

A memory is never blocked, changed or deleted. After the hold the agent calls
`put_decision`. If that fails, it says so in one line and the turn ends. There
is no second hold, so an outage cannot trap a session.

A decision that covers a memory file names it in its body, on a line
`Memory file: <file name>`.

The check reads the reply with English patterns. It can miss an unusual wording,
and it can hold a turn that made no such claim. That costs one extra reply. It
sees memory files that an agent's tool call wrote, not notes a CLI saves by
itself in the background.

In a shell command it sees redirects, common file commands, and paths named to an
interpreter such as `python3` or `node`. A memory written inside a script file that
the command runs directly, such as `./save.sh`, is not seen.

Session state is kept in `~/.local/state/kory-source-hooks/`. It holds file
paths, hashes and times, never memory or reply text.

## Guard

In an installed repository, an agent cannot edit or delete the installed files,
or the Kory Source part of a settings file or `AGENTS.md`. The rest of those
files stays open. In this repository every edit is allowed.

The guard reads edit tools, patches and these shell commands: output
redirection, `rm`, `rmdir`, `unlink`, `shred`, `trash`, `mv`, `cp`, `install`,
`ln`, `rsync`, `tee`, `truncate`, `dd`, `chmod`, `find` with `-delete` or an
`-exec` of a remover, in-place `sed`, `perl` and `ruby`, `git rm` and `git mv`.
It follows `cd`, simple variables, `sudo` and `env` style wrappers, and
`bash -c`. A path through a `.agents/skills/` link counts as the file it leads to.

It does not catch

- a script or program that writes files itself, such as `python3 -c`, `node`,
  `ed`, `patch` or `git apply`;
- `git checkout`, `git restore`, `git reset` and `git stash`, which move between
  committed versions;
- a folder copied over an installed one with `rsync`, or a command that hides
  the path, such as `xargs rm` with names from a pipe.

When a session starts, the hook compares the installed files with
`installed.json` and reports any that are missing or differ, including the MCP
server entry. It makes no network
call, so it cannot tell that Kory Source has a newer version.

## Trust

Some clients run a repository's hooks only after the person trusts them:

- **Codex**: trust the project, then approve its hooks.
- **Grok**: run `/hooks-trust`, or start it with `--trust`.

Until then those hooks do not run, and nothing reports it. Any error inside a
hook lets the agent go on.
