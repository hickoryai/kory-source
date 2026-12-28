# The decision checks

`KORY_SOURCE_DECISION_CHECKS` is the one switch for every check that compares work with
recorded decisions. It is **on by default**, for every person and every repository: a conflict
holds the work until a person settles it. With `off` the checks leave notes. The guard on the installed
files is not one of them. It refuses in both positions and has no switch: see
[shared-tooling.md](shared-tooling.md#guard). Three more things stop work in
both positions: a rule on production data approval, access control or secrets, an explicit
prohibition of the exact action, and a check the operator listed in `human_decision_checks`.

`off` (upper or lower case) turns the checks off. Any other value, or none, leaves them on.
Three programs read it, each from its own environment:

| Where | Set it in | What it turns off |
|---|---|---|
| Kory Source server | the environment of the container. Restart it | review Blockers, push blocks, the full text check, the reviewer's instructions |
| Shared hooks | the environment that starts the agent CLI | refusals before a plan or ticket is filed or a worker gets a message, and of a scratch copy, the hold for a saved rule |
| `decisions-summary.mjs` of the `review-pr` skill | the shell that runs it | which rows it prints as Blockers |

Set all three to the same value: the hooks refuse a check that a server made with its checks
off, because it covers just the closest decisions and lists smaller conflicts as notes.

## What changes

| Part | Off | On (default) |
|---|---|---|
| Offering `Create EPIC`, filing an epic or a ticket | no check | refused until a check of that exact text is over with no finding |
| Check that is over with no finding but could not mark the text checked | nothing | the text goes on, one line in `notes.jsonl`, no question |
| Worker's plan report | no check | needs its true `Plan check:` line |
| Message to a worker, other than an exact ship or plan approval command | no check | refused until a check of that exact text is clean, for each send |
| `check_text_decisions` | the 24 closest decisions | every decision of the owner |
| Work the owner's request does not ask for | note | finding |
| Text check: a clash that the follow-up judge finds settled by the owner's newer decisions on the same ticket | listed as `settled`. Never a rule on production data approval, access control or secrets, or a prohibition of the exact action | the same |
| A ticket Kory Source does not know | note in `scope` | the check is not complete |
| Conflict of a record with a decision | note, or one question when it is large | blocks push until `keep` or `supersede` |
| Review: a change that contradicts a decision | note, only when it is real and large | Blocker |
| Review: behavior nobody asked for, a detail no decision covers | note that tells the agent to record its assumption and go on | Blocker |
| Conflict from before the screening upgrade | waits for the background recheck, stops nothing | the same |
| Review: the model may ask for a person's decision with `decision_required` | no | yes, as a Blocker |
| Scratch copy of a repository in a Kory Code session | note | refused |
| A turn that ends with a saved rule but no record | note | held once |

The owner's [own switch](registry-conflict-gate.md#the-owners-switch) still works on the
server with the checks on: it lets that person's work pass the conflicts with recorded
decisions and the findings on behavior nobody asked for. It does not cover production data
approval, access control, secrets, a check listed in `human_decision_checks`, a decision that
the reviewer itself asks for, or a conflict whose screening gave no answer. The hooks make no
network call, so they do not know about it. Set the variable to `off` to pass them.

A conflict that was settled as a note while the checks were off stays a note. One that was
kept open blocks again when they are turned on. Turning them off releases every conflict that
only the switch held.

At the start of a session the hook tells the agent that the checks are on. The steps for the
agent are in `references/plan-check.md` of the `create-plan` skill.

`tests/test_decision_checks_on.py` and `tests/test_shared_text_checks_on.py` test the
default. The rest of the suite runs with `off`.

The rest of this page describes the hooks with the checks on.

## Plan and ticket check

Four actions are refused until a Kory Source check of every text in them is over with no
finding, in the same session. For a text with no such check, the owner's pick described below
also lets those exact words through:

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
a finding. With no earlier check, the text has no answer (see the table).

| Verdict | When | Then |
|---|---|---|
| Clean | `status=ran`, `complete=true`, more than zero decisions compared, all of them, the scope comparison ran, and no finding | the action goes on |
| Failed | any contradiction, any work the owner's request does not ask for, or any agent record cited as a requirement | the agent fixes the text and checks it again, or asks the owner with both sides named |
| Over, not clean | every decision was compared with no finding, but the check is not clean, for example because the scope comparison did not run | the action goes on, and `notes.jsonl` gets one line that it was not checked |
| No answer | anything else: no check, a missing tool, a refusal, a timeout, an error, or a check that still runs or lost a judge | refused; the agent runs the check again. A check with the reason `no_owner_decisions` is not repeated: the agent tells the person |

Nobody is asked whether to file a text without a clean check. A question with a `Not checked`
ticket whose check is over is refused, and the refusal tells the agent to file it.

**Owner's pick.** For text whose check gave no answer, the hook allows one structured
question, and tells no agent to ask it. It shows every text in full in the question itself,
each under its own line `### Not checked: plan` or `### Not checked: <ticket title>`. Text in an option's
`preview` does not count as shown. The text may be anywhere in the question. If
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
`KORY_CODE_ROOT`. Every one of these texts must have a check that is over
with no finding, or the owner's pick.

**Requests the hook cannot read are refused.** Write the request to a file, then
send it in a separate command with `curl -d @<file>` or `--description-file`. A
retry on the tickets route passes only when it carries no title and no body. After a
`cd` that may not run, such as one after `||`, name the file's full path.

A `curl` whose URL only the shell knows, such as `"$URL"`, is read by its body. A
body that looks like a ticket needs such a check. A body that cannot be read is
refused, so write the URL out. Any other body goes on.

A `curl` config file (`-K`) may hold only options known to be harmless, such as
headers, sign-in, certificates and time limits. One with any other option is refused,
and so is one the hook cannot read.
Write that file in an earlier command and name it by its path.

**Errors.** If this hook breaks or takes too long, it refuses the offer or filing it
was looking at and names the error. Every other shared hook lets the agent go on.
If only the Kory Source check fails, the text has no answer, and the owner's pick above
still counts.

| Client | Reads the check | Reads the owner's pick |
|---|---|---|
| Claude Code 2.1.354 | yes, also a result it saved to a file because of its size | yes |
| Codex 0.179.0 | yes | read from its documented answer format |
| Grok 1.0.116, Antigravity (`agy`) 1.5.28 | tested with fixtures only | tested with fixtures only |
| kory CLI 1.55.0 | only from build `7b3c716` on; older builds send their hooks no tool result | no |

On an older build, the kory CLI's own agent cannot file a plan or ticket. On a newer
one it can file text whose check is over, but not text that needs the owner's pick.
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
judge's prompt, for a short time. See "Worker plan check".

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

**Prompt files.** A judge must be a separate agent and must read each prompt word for
word. So the hook saves the prompt that a check hands out, which holds decision
wording, and names the file to the agent.

- The file is in `kory-source-hooks/judge-prompts/` under `$XDG_STATE_HOME`, or under
  `~/.local/state` when that is not set. The folder has mode 0700 and the file is created with
  mode 0600.
- Nothing is saved if that folder is open to others, is a link, or is inside a git
  checkout or `KORY_CODE_ROOT`. The hook cannot tell whether a folder is synced, so do
  not sync the state folder. The agent then passes the prompt itself.
- The file is deleted when the check hands out its next prompt, ends or fails, when a
  new check of the text starts, and when the turn ends. Any later hook event of any
  session deletes one that is two hours old. If no session runs, it stays until one does.
- Claude Code may not tell this hook about a failed tool call. The file then goes
  when the turn ends.
- A prompt that Kory Source sends in fragments, for a very long text, gets no file.

Kory Source hands out one prompt at a time.

| Client | Prompt file and comparison | The note reaches the agent | A separate judge |
|---|---|---|---|
| Claude Code 2.1.357 | file seen live, comparison tested with fixtures | seen live | not proved |
| Codex | tested with fixtures in the captured format | not proved | not proved |
| Grok, Antigravity (`agy`) | tested with fixtures only | not proved | not proved |
| kory CLI 1.55.0 | no, it sends its hooks no tool result | not proved | not proved |

**Which kory router sessions get a judge.** `delegate_task` lends only a model that the
router ranks cheaper than the session's own, from the planning and implementation pools of
its planner. A model hint does not change that. The reply `started` means queued: a refusal
comes with the result, so start one judge and wait for its answer before you start more.

| Session model | A separate judge |
|---|---|
| Claude Opus 5.6 | no. Refused each time: no cheaper model in the pools |
| Any model ranked no dearer than Opus 5.6 | no, by the same rule. Not tried |
| GPT-6.2 Sol, ranked above Opus | the rule allows an Opus judge. Not tried, the account was at its limit |
| Claude Fable 5.2, ranked above Opus | yes, an Opus 5.6 judge. Proved with six judges |

A worker that builds cannot be moved to Fable to get a judge: Kory Code refuses Fable for
such a worker. A model whose account is at its limit falls back to another model, and that
model's row then applies. With no judge, the report says `not checked`.

The result line is the agent's own statement, and Kory Source cannot prove who judged a
prompt.

**Results with a real judge.** A Fable 5.2 session gave six prompts to six separate Opus 5.6
judges. Each prompt held one plan and the same 59 decisions.

| Plan | Runs | Result |
|---|---|---|
| Does in another step what one ruling rules out | 3 | that ruling found 3 of 3 times, confidence 0.85 to 0.88 |
| The same plan, a second ruling | 3 | found 3 of 3 times, confidence 0.60 to 0.62. Not expected |
| Meant to have no conflict | 3 | no conflict with any decision, 3 of 3 times |

The second finding is fair but weak, not a false alarm. That ruling is about a related case,
and the plan leaves open what happens in it. A person has to decide.

Every clause was an exact quote. One of the six answers was in a Markdown code fence. A
check refuses that and hands the prompt back with the fault, so it costs one more answer.

These runs are a small sample: two plans that the authors of this check wrote, three runs
each, one batch of decisions and one judge model. The prompts were built from this judge
text outside a live check. They do not give a rate of missed conflicts or false alarms.

## Message to a worker

A coordinator can send a worker words that contradict a decision while the worker's ticket and
plan stay the same. So the hook also reads each `curl` to
`/api/agent/sessions/<id>/message`. The relay uses that one route for a message it delivers now
and for one it queues. The hook reads `message`, or `prompt` when there is no `message`.

| Evidence for that exact text | Off | On (default) |
|---|---|---|
| A clean check for the worker's ticket | goes on | goes on, with no question |
| A contradiction, or work the owner's request does not ask for | goes on | refused until the text is corrected, or an owner ruling settles it, and it is checked again |
| No check, or one that is unfinished, partial, untrusted, over zero decisions, for another ticket or already used | goes on | refused until a check is clean |
| Every decision compared, but not the owner's request | goes on | refused. A filing goes on here. A message does not, because what the worker was asked to do is the point |
| A whole message that is `/ship-pr <GitHub PR URL>`, or `/approve-plan` with only `Investigated:` lines | goes on | goes on |

Off changes what the hook does, not what a decision means. The coordinator still sends no
message that it knows contradicts a decision, and a missing check gives it no right to change
the design.

- The check has the kind `plan` and the worker's ticket.
- **One check counts for one send.** A decision can be recorded with no sign of it in this
  session, so the same text needs a new check the next time. The check is used when the command
  ran, also if the relay then refused the message.
- **The worker's ticket** comes from the relay's own answer to a request that starts a worker or
  lists them: a plain `curl` to `/api/agent/sessions` on this machine, alone or piped to
  `jq '.sessions'` or `jq '[.sessions[] | {id, ticket}]'`. Without it the message is refused, and the refusal gives
  the command. Write the worker's id out, because a variable hides it.
- The owner's pick on a `Not checked` question does not count here.
- The state holds worker and ticket ids and hashes, never the message.

**After the message is queued** the hook has no part in it. A later decision or a new
instruction from the owner does not stop it. The coordinator then

1. reads `pendingCorrection` of the worker on `GET /api/agent/sessions`;
2. checks the original text again;
3. if it now conflicts, sends a checked replacement, or stops the worker's turn with
   `/cancel` when it may do that. That clears the queue, and it stops all of the worker's turn;
4. reads `pendingCorrection` again, and tells the owner at once if the worker got the old text.

This can be too late. A worker can come to rest and take the message during the new check. A
replacement can reach a running worker while the older message still waits. A decision that is
only recorded starts no turn of the coordinator, so nobody may look. The relay compares the
worker's pull request when it delivers the message, not the decisions.

It does not catch a script file that sends the message, a message sent through another tool,
an agent that makes up the relay's answer, or a second send that starts before the first one
has returned. The kory CLI needs a build that sends its hooks each tool result. On an older one
every message except the exact commands is refused.

| Client | Message, check and worker list |
|---|---|
| Claude Code, Codex, Grok, Antigravity (`agy`), kory CLI | tested with fixtures only |
