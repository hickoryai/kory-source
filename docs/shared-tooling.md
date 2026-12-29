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

## Saved-rule check

When a turn ends, it is held once if

- this session wrote an agent memory file and no `put_decision` call recorded
  it, or
- the reply says that a rule is saved, and no `put_decision` call succeeded in
  that turn.

A memory is never blocked, changed or deleted. After the hold the agent calls
`put_decision`. If that fails, it says so in one line and the turn ends. There
is no second hold, so an outage cannot trap a session.

Only a save on a server named `kory`, `kory-source` or `kory_source` counts, also
through a wrapper tool that names the server or through `kory mcp-call`. A
`kory mcp-call` with `--url` does not count, because its server name proves nothing.

A decision that covers a memory file names it in its body, on a line
`Memory file: <file name>`.

An interrupted turn sends no turn end, so its save must not support a claim in the
next turn. The check drops such a save when a later event of the main agent has
another `prompt_id`. A client that sends no such id keeps today's gap: a false claim
in the turn after an interrupted save is not held.

| Client | What it sends | False claim after an interrupted save |
|---|---|---|
| Claude Code 2.1.358, `claude -p` | a `prompt_id` on every event. It is new for each prompt, and stays the same for a message or a finished background task in the middle of a turn | held |
| Claude Code, interactive terminal | not measured. If a message in the middle of a turn had a new id there, a true claim after it would be held once | held if it sends the same ids |
| Codex 0.180.0 | a `turn_id` with each new prompt. Its other events are not measured | not held |
| kory CLI 1.55.0 | no id of a prompt or turn | not held |
| Grok 1.0.116, Antigravity (`agy`) 1.5.28 | not measured | not held |

A save by a subagent is not tied to a prompt, because a background subagent can
finish after its turn, and a reply that reports its save is true. So a false claim
after an interrupted turn in which a subagent saved is not held either.

The check reads the reply with English patterns. It can miss an unusual wording,
and it can hold a turn that made no such claim. That costs one extra reply. It
sees memory files that an agent's tool call wrote, not notes a CLI saves by
itself in the background.

In a shell command it sees redirects, common file commands, and paths named to an
interpreter such as `python3` or `node`. A memory written inside a script file that
the command runs directly, such as `./save.sh`, is not seen.

Session state is kept in `~/.local/state/kory-source-hooks/`. It holds file
paths, hashes and times, never memory or reply text.

A save that Kory Source holds (see [decision-challenges.md](decision-challenges.md)) is not
a save yet. It counts once the comparison or the person's answer stored it. A memory file
that it names waits with it, and needs no record when the person drops the decision.

## Scope and another author's area

Agents work out who a decision is for, and only a person confirms a change to another
author's area. The hook covers both:

| Rule | What the hook does |
|---|---|
| Never ask for a scope | It refuses a question about a decision, rule or preference whose options are scopes, with Personal as one of them. |
| A missing scope means Personal | After such a save, a note says so, and says to save product behavior again as `repo` or `org`. |
| Product behavior is never Personal | After a Personal save that is tied to code, a note says the same. |
| Only the person's own answer confirms an override | It refuses `resolve_conflict` with `supersede` for a held decision until the person answered a question that names that save, or wrote a message that names it or follows a reply that does. The id of the held save, its title, or the id of a decision that it alone changes names it. |
| No answer saves nothing, and the agent says so | It holds a turn once that ends with such a question open, unless the reply says that nothing is saved or that the decision is not saved. |

Nothing here holds a push or a pull request. A check that breaks lets the agent go on.

It does not know what an answer says, or whether a message came from the person or from
another agent. Kory Source checks the person's words itself. It reads
scope names in English. On a kory CLI that sends its hooks no tool result, it only
refuses the scope question where the client's question tool is known.

State holds ids, hashes of titles and names of memory files, never their text.

## Plan and ticket check

Decision checks fail open. They warn about a problem and never slow the work. Four
actions are refused only while the Kory Source check of a text in them, in the same
session or in the registry findings read, has a finding:

| Action | Text that is checked |
|---|---|
| a structured question that offers `Create EPIC` | the plan |
| a `createEpic` request | the epic and every child |
| a request to the agent tickets route, `/api/agent/tickets` | every ticket |
| `linear issue create`, or `linear api` with `issueCreate` or `issueBatchCreate` | every ticket |

Text whose check is missing, unfinished or failed goes on. The hook then tells the agent
which text went on, and to finish the check later and correct the text if it finds
something. There is no setting that turns the check off.

A ticket's text is its title, a blank line, then its body. The hook reads the
agent's own `check_text_decisions` and `complete_text_decision_check` calls. Any
change to a text, apart from blank space around it, needs a new check. Only the
check tools of the server named `kory`, `kory-source` or `kory_source` count.

A check counts for the text, the `kind` and the `ticket` it was given:

- A plan needs a check with `kind` `plan`, which is also what a check with no kind is. A
  ticket needs one with `kind` `ticket`.
- A request that names its parent ticket by its key, in `parentId` or `--parent`, needs a
  check for that ticket. In any other request the hook cannot see the ticket. Then a clean
  check for any ticket counts, unless a check for some ticket has a finding.
- Only the newest check of a text for a kind and ticket speaks for it, also while that check
  is not finished.

The first response carries the first part of the text-check prompt. If it lists other
parts, read them in parallel through MCP. The hook can save each part to its own
private file. Read the parts in order and submit one answer for the whole check.

A check call that fails or returns no job says nothing about the text. An earlier clean
check of that exact text still counts, so a short outage cannot cancel it.

| Verdict | When | Then |
|---|---|---|
| Clean | `status=ran`, `complete=true`, `total` is above zero, `checked` equals `total`, the scope comparison ran, and no finding | the action goes on |
| Failed | any contradiction, any work the owner's request does not ask for, or any agent record cited as a requirement | the action is refused. The agent corrects the text and checks it again. It asks the owner only when no correction resolves the conflict |
| Not checked | everything else, such as `not_run`, a timeout, an error or a missing tool | the action goes on, with a note to the agent |

**Another author's decision.** Kory Source also compares the text with up to 8 shared
decisions of other authors, in areas that this person did not build. A finding on one
refuses the action like any other. The refusal adds that the person can confirm the
change. Once they did, through `put_decision` and its question, a new check of the text no
longer finds it. `area` in the result says how many were compared, and whether the search
finished. A search that did not finish does not make a check "not checked".

**Owner's pick.** No text needs the owner's pick. An agent that shows the owner text that
is not checked can put it in the question itself, each text under its own line
`### Not checked: plan` or `### Not checked: <ticket title>`. Text in an option's
`preview` does not count as shown. The title in that line is the
ticket's title. The text below may repeat it as its first line. The text may be anywhere in the question. If
anything else follows it, end it with the line `### End of text`. Only notes on recorded
decisions, `Owner said: "[<title>](<link>)" -> <reason>`, need no end line: when they are
the last lines under a text, the pick counts for the text with them and without them.
Inside a code block, none of these lines has a meaning. After the owner's pick of
`Create EPIC` or `File as shown`, those exact texts go on with no note. The pick counts
only when that option is neither first nor recommended, because some clients answer for
an absent owner with the first or the recommended option. A pick never clears a finding.
The clean line reports the decisions selected for the prompt. The result separately
reports the corpus size and any omitted priority decisions. The scope result says
whether the ticket request was available in full.

An unchecked result does not clear an earlier finding. A newer check can clear a
finding for the same owner, kind, ticket and text. When a small reply leaves out `basis`, or
the newer check had no owner's request to compare with, that read for the newer check
is what clears the finding. The MCP reply includes whether it
could address the legacy scope. A fresh check connects legacy findings and approval
records with the current hash-based scope without extending their original expiry.

**The last read before filing.** Call `read_text_filing_findings` immediately before every
`Create EPIC` offer and every filing, also after a clean check. Another credential of the
same owner can have found something since. Send one entry per text in `texts`:

- `text_hash`: the SHA-256 of the exact text, trimmed and with LF line endings
- `kind` and `ticket`: as in the check, with an empty `ticket` when there is none
- `job_id`: the newest check of that text. Leave it out when there is none

`answered` in the reply says whether the answer of that check was applied. Without it, the
reply clears nothing that the same check saw before its answer.

A finding in the reply stops the action. If the read is unavailable, go on.

A finding for one ticket does not hold the same text under another ticket's key. When a
request names its parent by another ID, the hook cannot match it, so a finding for any
ticket counts. Name the parent by its ticket key to be matched exactly.

**Filing cutoff.** When a decision check or findings read detects a finding, the
filing stops so the agent can correct the text. Linear writes separately after the
hook returns. A finding recorded between the last read and that write can be missed
by that filing attempt. An unavailable read does not stop filing.

**Where the plan is read.** In the question under a `Plan to approve` heading and in
every Markdown file the question names, or else in this turn's reply. Each question
that offers `Create EPIC` needs its own plan.
Claude Code writes its reply to the transcript only after the hook ran, so there
the plan must be in the question or in a file. A plan that is only in the reply
counts for one offer, not for two in the same call. A `?preview=` link needs
`KORY_CODE_ROOT`. A finding in any one of these texts refuses the offer.

**Requests the hook cannot read go on with a note.** Write the request to a file, then
send it in a separate command with `curl -d @<file>` or `--description-file`, so that the
hook can read it. A retry on the tickets route with no title and no body gets no note. After a
`cd` that may not run, such as one after `||`, name the file's full path.

A `curl` whose URL only the shell knows, such as `"$URL"`, is read by its body. A
body that looks like a ticket counts as one. When the body cannot be read, the agent gets
the note, so write the URL out.

A `curl` config file (`-K`) may hold only options known to be harmless, such as
headers, sign-in, certificates and time limits. A request with any other option, or with a
file the hook cannot read, counts as one that cannot be read.
Write that file in an earlier command and name it by its path.

**Errors.** If this hook breaks or takes too long, the agent goes on, as with every other
shared hook. The hook writes the error to its error output.

| Client | Reads the check | Reads the owner's pick |
|---|---|---|
| Claude Code 2.1.354 | yes, also a result it saved to a file because of its size | yes |
| Codex 0.179.0 | yes | read from its documented answer format |
| Grok 1.0.116, Antigravity (`agy`) 1.5.28 | tested with fixtures only | tested with fixtures only |
| kory CLI 1.55.0 | only from build `7b3c716` on; older builds send their hooks no tool result | no |

On an older build of the kory CLI the hook sees no finding, so it refuses nothing there.
An agent CLI that it runs has its own hooks and is not affected.

It does not catch

- a script file that files a ticket by itself, such as `python3 file.py`;
- an inline script that hides the route or the call, such as one that builds the
  route from parts. Only common ways to send a request are recognised;
- a shell variable that is set in a part of the command that does not run;
- a file that another process changes between the hook's read and the command's
  read. The hook checks the content the file has when the hook runs;
- a direct request to Linear's own API, or a Linear MCP tool;
- a check made through the command line, such as `kory mcp-call`. That text
  counts as not checked.

A clean verdict shows that the client reported a clean check of that text. It is
not a signature. The hook observes the client's MCP replies. Its state holds hashes, kinds,
ticket and job IDs, verdicts and decision IDs, never plan or ticket text. The only text it keeps is a
check's prompt, for a short time. See "Worker plan check".

## Worker plan check

A worker that reports its plan, instead of offering `Create EPIC`, checks the plan
first. The `create-plan` skill has the steps. The report starts with a
`Plan check:` line that says `clean`, `findings` or `not checked`, with how many
decisions were compared out of the total.

A report to `/api/agent/report` is a plan when it has a `Plan to approve` heading or a
`Plan check:` line. The hook refuses to let a plan report go out when

- the line is missing above the plan, or says `not checked` with no reason;
- the line, or its counts, are not what the last check of that exact text said, or it says
  `clean` or `findings` with no `Plan to approve` heading to compare;
- the report cannot be read, for example because the same command writes its file. Write
  the file first, then send it with `curl -d @<file>` in a command of its own.

**A true `findings` or `not checked: <reason>` line is sent**, so that the plan can reach
the owner. Any other report, such as "blocked" or "PR ready", is sent too. When the hook
cannot tell whether a report is a plan, it adds a note after the send that starts with
"If". A plan with neither mark is therefore sent, and its reader must treat it as not
checked. If the hook itself breaks, the report is sent. An older kory CLI gives the hook no
check results, so there it sends only `not checked` with a reason, and refuses `clean` and
`findings`.

**Who answers.** The coding agent that wrote the plan or ticket compares it with the saved
decisions itself, in its own session. The check needs no separate judge, helper or delegate,
whatever the model. The tool calls still need verified session evidence: without it the check
returns `not_run`. Having no helper is never a reason to report `not checked`. A clash that a
newer owner decision has not settled still refuses the offer and the filing. Kory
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

| Client | Prompt file and comparison | The note reaches the agent |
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

Inside a Kory Code session, which sets `KORY_CODE_SESSION_ID`, the hooks also stop
an agent from working in a scratch copy of a repository. A laptop session has no
checkout switch, so nothing here applies to it.

Refused:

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

The refusal names the approved way: move the session with
`POST /api/agent/repository`, or start a session in the other repository when work
has begun. There is no bypass.

Still allowed: notes, logs, patches, caches and untracked build output in a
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
