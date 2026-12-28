# The decision checks

`KORY_SOURCE_DECISION_CHECKS` is the one switch for every check that compares work with
recorded decisions. It is **on by default**, for every person and every repository: a real, large
conflict holds the work until a person settles it. A gap never does: a check that is down or did
not finish lets the work go on, and the log says so. With `off` the checks leave notes. The guard on the installed
files is not one of them. It refuses in both positions and has no switch: see
[shared-tooling.md](shared-tooling.md#guard). Three more things stop work in
both positions: a rule on production data approval, access control or secrets, an explicit
prohibition of the exact action, and a check the operator listed in `human_decision_checks`.

`off` (upper or lower case) turns the checks off. Any other value, or none, leaves them on.
Three programs read it, each from its own environment:

| Where | Set it in | What it turns off |
|---|---|---|
| Kory Source server | the environment of the container. Restart it | review Blockers, push blocks, the full text check, the reviewer's instructions |
| Shared hooks | the environment that starts the agent CLI | refusals before a plan or ticket is filed or a worker gets a message, and of a plan report without its true check result |
| `decisions-summary.mjs` of the `review-pr` skill | the shell that runs it | which rows it prints as Blockers |

Set all three to the same value. A check that a server made with its checks off covers just the
closest decisions, so the hooks count it as not finished.

## What changes

| Part | Off | On (default) |
|---|---|---|
| Offering `Create EPIC`, filing an epic or a ticket | no check | refused when a check of that exact text found a conflict. For a text with no check, refused once with the steps to check it |
| Check that is missing, down, refused or unfinished | nothing | the text goes on, one line in `notes.jsonl`, no question |
| Worker's plan report | no check | needs its true `Plan check:` line |
| Message to a worker, other than an exact ship or plan approval command | no check | refused when a check of that exact text found a conflict. For a gap, refused at most once with the steps, then sent with one line in `notes.jsonl` |
| `check_text_decisions` | the 24 closest decisions | every decision of the owner |
| Work the owner's request does not ask for | note | finding |
| Text check: a clash that the follow-up judge finds settled by the owner's newer decisions on the same ticket | listed as `settled` | the same |
| A ticket Kory Source does not know | the check is `not_run` | the same |
| Conflict of a record with a decision | note, or one question when it is large | blocks push until `keep` or `supersede`, unless screening finds it small |
| Review: a change that contradicts a decision | note, only when it is real and large | Blocker when it is real and large or nobody screened it, else a note |
| Review: behavior nobody asked for, a detail no decision covers | note that tells the agent to record its assumption and go on | Blocker |
| Conflict from before the screening upgrade | waits for the background recheck, stops nothing | blocks push until the recheck finds it small or a person settles it |
| Review: the model may ask for a person's decision with `decision_required` | no | yes, as a Blocker |
| Scratch copy of a repository in a Kory Code session | note | note |
| A turn that ends with a saved rule but no record | note | note |

Nobody has a personal way past the checks. Only the operator turns them off.

A conflict that was settled as a note while the checks were off stays a note. One that was
kept open blocks again when they are turned on. Turning them off releases every conflict that
only the switch held.

At the start of a session the hook tells the agent that the checks are on. The steps for the
agent are in `references/plan-check.md` of the `create-plan` skill.

`tests/test_decision_checks_on.py` and `tests/test_shared_text_checks_on.py` test the
default. The rest of the suite runs with `off`.

The rest of this page describes the hooks with the checks on.

## Plan and ticket check

Four actions are refused when a Kory Source check of a text in them found a conflict in the same
session. For a text with no such check, the hook refuses once and names the steps. The same action
then goes on, also when the check could not run:

| Action | Text that is checked |
|---|---|
| a structured question that offers `Create EPIC` | the plan |
| a `createEpic` request | the epic and every child |
| a request to the agent tickets route, `/api/agent/tickets` | every ticket |
| `linear issue create`, or `linear api` with `issueCreate` or `issueBatchCreate` | every ticket |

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

A check call that fails cancels no earlier check of that exact text, clean, running or with
a finding. With no earlier check, it is a gap (see the table).

| Verdict | When | Then |
|---|---|---|
| Clean | `status=ran`, `complete=true`, more than zero decisions compared, all of them, the scope comparison ran, and no finding | the action goes on |
| Failed | any contradiction, any work the owner's request does not ask for, or any agent record cited as a requirement | the agent fixes the text and checks it again, or asks the owner with both sides named |
| Gap | anything else: a refusal, a timeout, an error, a check that still runs, lost a judge or did not compare the scope | the action goes on, and `notes.jsonl` gets one line that it was not checked, with the counts when every decision was compared |
| No check | none was started for this text, for example because the tool is missing | refused once with the steps. After that it is a gap |

Nobody is asked whether to file a text without a clean check. A question with a `Not checked`
ticket whose check is over is refused, and the refusal tells the agent to file it.

**Owner's pick.** No text needs one, and the hook tells no agent to ask. It still allows a
structured question about a text in which no check found a conflict. Such a question
must show every text in full in the question itself, each under its own line `### Not checked: plan` or `### Not checked ticket: <title>`. Text in an option's
`preview` does not count as shown. The title in that line is the
ticket's title, and all the text below it is the body. `### Not checked: <title>` also shows a
ticket, but the hook refuses a card with that line when the text below starts with the title,
because that line could be the title again or a part of the body. A ticket titled `Plan` needs the
line with `ticket`. A pick for a plan files no ticket, and a pick for a ticket offers no plan. The text may be anywhere in the question. If
anything else follows it, end it with the line `### End of text`. Only notes on recorded
decisions, `Owner said: "[<title>](<link>)" -> <reason>`, need no end line: when they are
the last lines under a text, the pick counts for the text with them and without them.
Inside a code block, none of these lines has a meaning. The hook refuses a question in
which a code block that is never closed hides one of them. The owner's pick of
`Create EPIC` or `File as shown` lets the agent file those exact texts. That
option must be neither first nor recommended, because some clients answer for an
absent owner with the first or the recommended option.

**Where the plan is read.** In the question under a `Plan to approve` heading and in
every Markdown file the question names, or else in this turn's reply. Each question
that offers `Create EPIC` needs its own plan.
Claude Code writes its reply to the transcript only after the hook ran, so there
the plan must be in the question or in a file. A plan that is only in the reply
counts for one offer, not for two in the same call. A `?preview=` link needs
`KORY_CODE_ROOT`. The table above holds for every one of these texts.

**Requests the hook cannot read are refused.** Write the request to a file, then
send it in a separate command with `curl -d @<file>` or `--description-file`. A
retry on the tickets route passes only when it carries no title and no body. After a
`cd` that may not run, such as one after `||`, name the file's full path.

A `curl` whose URL only the shell knows, such as `"$URL"`, is read by its body. A
body that looks like a ticket is checked the same way. A body that cannot be read is
refused, so write the URL out. Any other body goes on.

A `curl` config file (`-K`) may hold only options known to be harmless, such as
headers, sign-in, certificates and time limits. One with any other option is refused,
and so is one the hook cannot read.
Write that file in an earlier command and name it by its path.

**Errors.** If this hook breaks or takes too long, the offer or filing goes on, and the hook
says so on stderr and in `notes.jsonl`.

| Client | Reads the check | Reads the owner's pick |
|---|---|---|
| Claude Code 2.1.354 | yes, also a result it saved to a file because of its size | yes |
| Codex 0.179.0 | yes | read from its documented answer format |
| Grok 1.0.116, Antigravity (`agy`) 1.5.28 | tested with fixtures only | tested with fixtures only |
| kory CLI 1.55.0 | only from build `7b3c716` on; older builds send their hooks no tool result | no |

On an older build of the kory CLI the hook sees no finding, so it asks once for a check and then
lets the text go on.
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
not a signature. The hook makes no network call. Its state holds hashes, kinds, ticket and
job ids, verdicts and decision ids, never plan or ticket text. The only text it keeps is a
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
newer owner decision has not settled still blocks the offer and the filing. Kory
Source cannot prove how carefully a prompt was answered.

**Prompt files.** The agent must read each prompt word for word. So the hook saves the prompt
that a check hands out, which holds decision wording, and names the file to the agent.

- The file is in `kory-source-hooks/judge-prompts/` under `$XDG_STATE_HOME`, or under
  `~/.local/state` when that is not set. The folder has mode 0700 and the file is created with
  mode 0600.
- Nothing is saved if that folder is open to others, is a link, or is inside a git
  checkout or `KORY_CODE_ROOT`. The hook cannot tell whether a folder is synced, so do
  not sync the state folder. The agent then reads the prompt in the
  tool's reply.
- The file is deleted when the check hands out its next prompt, ends or fails, when a
  new check of the text starts, and when the turn ends. Any later hook event of any
  session deletes one that is two hours old. If no session runs, it stays until one does.
- Claude Code may not tell this hook about a failed tool call. The file then goes
  when the turn ends.
- A prompt that Kory Source sends in fragments, for a very long text, gets no file.

Kory Source hands out one prompt at a time.

| Client | Prompt file and comparison | The note reaches the agent |
|---|---|---|
| Claude Code 2.1.357 | file seen live, comparison tested with fixtures | seen live |
| Codex | tested with fixtures in the captured format | not proved |
| Grok, Antigravity (`agy`) | tested with fixtures only | not proved |
| kory CLI 1.55.0 | no, it sends its hooks no tool result | not proved |

## Message to a worker

A coordinator can send a worker words that contradict a decision while the worker's ticket and
plan stay the same. So the hook also reads each `curl` to
`/api/agent/sessions/<id>/message`. The relay uses that one route for a message it delivers now
and for one it queues. The hook reads `message`, or `prompt` when there is no `message`.

| Evidence for that exact text | Off | On (default) |
|---|---|---|
| A clean check for the worker's ticket | goes on | goes on |
| A contradiction, or work the owner's request does not ask for, also from a check that did not finish | goes on | refused until the text is corrected, or a new check is clean because an owner ruling settled it |
| A check that failed, is down, did not finish, compared nothing or only a part, or is not trusted | goes on | goes on, one log line, no prompt |
| No check, a check for another ticket or already used, a ticket the hook has not seen, a text the hook cannot read | goes on | refused once with the steps, then goes on with one log line |
| A whole message that is `/ship-pr <GitHub PR URL>`, or `/approve-plan` with only `Investigated:` lines | goes on | goes on |

A gap is never written down as clean. Its log line names the worker and the kind of gap, never the
message or a hash of it. The prompt comes once for each text, or once for each used check. It
needs no answer from anyone: the same command goes out the second time.

Off changes what the hook does, not what a decision means. The coordinator still sends no
message that it knows contradicts a decision, and a missing check gives it no right to change
the design.

- The check has the kind `plan` and the worker's ticket. A finding for the same text under another
  ticket counts too, until a check for the worker's own ticket is clean.
- **One check counts for one send.** A decision can be recorded with no sign of it in this
  session, so the same text needs a new check the next time. The check is used when the hook lets
  the send go on. A command that then never ran has used it too. A `--retry`, a loop or
  another block can send twice, so it is a gap.
- A clean check counts only for the same text to the last character. A finding also counts for
  the text with other blank space around it or other line ends.
- **The worker's ticket** comes from the relay's own answer to a request that starts a worker or
  lists them: a plain `curl` to `/api/agent/sessions` on this machine, at the port in
  `KORY_CODE_RELAY_PORT`, alone or piped straight to
  `jq '.sessions'` or `jq '[.sessions[] | {id, ticket}]'`. The prompt gives the command. Write the
  worker's id out, because a variable hides it.
- **Send the message inside the command**: `curl --data-binary @-` with a heredoc whose mark has
  quotes, `<<'EOF'`. The command is the one thing the hook and the shell both get, so the text
  that was checked is the text that is sent. A request file (`-d @<file>`) still works, with the
  limit below.
- A message that cannot be read, such as one the shell builds or one whose heredoc another
  redirect replaces, is a gap like any other. A finding about another text says nothing about it. A
  text that the hook can read is still compared, also when another part of the same command
  cannot be read.
- The owner's pick on a `Not checked` question is not a clean check.
- The state holds worker and ticket ids and hashes, never the message.

**After the message is queued** the hook has no part in it. A later decision or a new
instruction from the owner does not stop it. The coordinator then

1. reads `pendingCorrection` of the worker on `GET /api/agent/sessions`;
2. checks the original text again;
3. if it now conflicts, sends a checked replacement, or stops the worker's turn with
   `/cancel` when it may do that. That clears the queue, and it stops all of the worker's turn;
4. reads `pendingCorrection` again. If the old text is still there, it stops the worker when it
   may, or else tells the owner at once that the conflict is still queued and asks whether to
   stop the worker. If the worker got the old text, it tells the owner at once.

This can be too late. A worker can come to rest and take the message during the new check. A
replacement can reach a running worker while the older message still waits. A decision that is
only recorded starts no turn of the coordinator, so nobody may look. The relay compares the
worker's pull request when it delivers the message, not the decisions.

It does not catch a script file that sends the message, a message sent through another tool,
an agent that makes up the relay's answer, or a request file that another program changes
between the hook's reading and curl's. The heredoc has no such gap. The hook cannot close it for
a file: it reads the file, answers, and ends before `curl` opens the file again. It would have to
rewrite the command to send a copy of its own. `agy` has no such answer, and Codex takes one only
together with an approval of the command, which would skip the person's own approval. The kory CLI needs a build that sends its hooks each tool result. On an older one
no check can be seen, so each message is asked about once, and a finding is not caught.

| Client | Message, check and worker list |
|---|---|
| Claude Code, Codex, Grok, Antigravity (`agy`), kory CLI | tested with fixtures only |
