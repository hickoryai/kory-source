# The decision checks

`KORY_SOURCE_DECISION_CHECKS` is the one switch for every check that compares work with
recorded decisions. It is **on by default**, for every person and every repository: a real, large
conflict holds the work until a person settles it. A gap never does: a check that is down or did
not finish lets the work go on, and the agent gets a note. With `off` the checks leave notes. The guard on the installed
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
| Offering `Create EPIC`, filing an epic or a ticket | no check | refused only while the check of that exact text has a finding. The agent corrects the text |
| Check that is missing, down, refused or unfinished | nothing | the text goes on with a note to the agent and one line in `notes.jsonl`, no question |
| Worker's plan report | no check | needs its true `Plan check:` line |
| Message to a worker, other than an exact ship or plan approval command | no check | refused when a check of that exact text found a conflict. With a gap it goes on, with a note to the agent and one line in `notes.jsonl` |
| `check_text_decisions` | at most the 24 closest decisions, other authors' included | every relevant decision that fits one prompt, and up to 8 of other authors. `left_out` counts the owner's others |
| Work the owner's request does not ask for | note | finding |
| Text check: a clash that the follow-up judge finds settled by the owner's newer decisions on the same ticket | listed as `settled` | the same |
| A ticket Kory Source does not know | the check is `not_run` | the same |
| Conflict of a record with a decision | note, or one question when it is large | blocks push until `keep` or `supersede`, unless screening finds it small |
| Review: a change that contradicts a decision | note, only when it is real and large | Blocker when it is real and large or nobody screened it, else a note |
| Review: a major change nobody asked for | note that tells the agent to record its assumption and go on | Blocker |
| Review: a smaller addition nobody asked for, such as a label, that goes against no decision | no finding | no finding |
| Review: a detail the requested work leaves open, where the only issue is a missing decision | note that tells the agent to record its assumption and go on | Warning that tells the agent to choose, record the choice and go on |
| Conflict from before the screening upgrade | waits for the background recheck, stops nothing | blocks push until the recheck finds it small or a person settles it |
| Review: a general review may require a person's decision with `decision_required` for a change that departs from a ruling, a risky migration or security policy | no | yes, as a Blocker |
| Review: the repository pass requires a person's decision under a valid operator rule pack on the default branch | checks listed in `human_decision_checks` block | accepted findings marked `decision_required` block |
| Scratch copy of a repository in a Kory Code session | note | note |
| A turn that ends with a saved rule but no record | note | note |

Nobody has a personal way past the checks. Only the operator turns them off.

The repository review pass loads `.github/review-rules.yml` from the default branch and accepts
findings for checks in that pack and lenses selected for the diff. With the switch on, an accepted
model finding marked `decision_required` blocks even if the operator did not list its check in
`human_decision_checks`. With the switch off, only the checks listed there require a person's
decision in that pass. The general review passes use the decision switch directly.

A conflict that was settled as a note while the checks were off stays a note. One that was
kept open blocks again when they are turned on. Turning them off releases every conflict that
only the switch held.

## One yes settles it

Before a review raises a decision finding, it reads what people already said yes to for the
pull request (`review_confirmations.py`):

- decisions of a person recorded for the pull request, its branch, or its ticket and the
  tickets above it
- decisions of a person from a session that worked on it, or from one that spawned that
  session. They include chat words and card picks from imported session history
- decisions already accepted for a finding on an earlier version

A record tied to another pull request is not listed. The reviewer still judges whether a yes
covers the change. It reads typed chat words only as their plain summary. The raw words stay
with the person who typed them, so the author's agent records a new yes with `put_decision`
before it pushes. If the list cannot be read, the check counts as not finished.

A finding keeps the text of its lines. While the diff still shows that exact text and it can be
located in the same occurrence, the finding carries. The surrounding lines can identify that
occurrence after an adjacent edit or a rebase. Repeated text requires matching context:

| Finding on the earlier version | Next version |
|---|---|
| settled by a person's decision that is still live | not raised again |
| open | stays open under the same id, also when the review leaves it out or cannot finish |

An open finding ends when its lines no longer match or when a live human decision is
verified against that finding. An incomplete review keeps open findings in place. A
repeat uses the same mapped range, exact code quote and behavior description. A conflict
also uses the same set of earlier decisions. An unrelated change on the same line has
its own finding. Carry is scoped to the provider and pull request. With the checks off,
open findings do not carry.

At the start of a session the hook tells the agent that the checks are on. The steps for the
agent are in `references/plan-check.md` of the `create-plan` skill.

`tests/test_decision_checks_on.py` and `tests/test_shared_text_checks_on.py` test the
default. The rest of the suite runs with `off`.

The rest of this page describes the hooks with the checks on.

## Plan and ticket check

Decision checks fail open. They warn about a problem and never slow the work. Five
actions are refused only while the Kory Source check of a text in them, in the same
session or in the registry findings read, has a finding:

| Action | Text that is checked |
|---|---|
| a structured question that offers `Create EPIC` | the plan |
| a `createEpic` request | the epic and every child |
| a request to the agent tickets route, `/api/agent/tickets` | every ticket |
| `file_ticket.py` of the `work-ticket` skill | the ticket, from its two files |
| `linear issue create`, or `linear api` with `issueCreate` or `issueBatchCreate` | every ticket |

Text whose check is missing, unfinished or failed goes on. The hook then tells the agent
which text went on, and to finish the check later and correct the text if it finds
something, and writes one line in `notes.jsonl`. `KORY_SOURCE_DECISION_CHECKS=off` turns the
check off.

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
| Failed | any contradiction except one with `action` `ask`, which only a server with its checks off gives, any work the owner's request does not ask for, or any agent record cited as a requirement | the action is refused. The agent corrects the text and checks it again. It asks the owner only when no correction resolves the conflict |
| Not checked | everything else, such as a check that a server made with its checks off, `not_run`, a timeout, an error or a missing tool | the action goes on, with a note to the agent |

**Another author's decision.** Kory Source also compares the text with up to 8 shared
decisions of other authors, in areas that this person did not build. A finding on one
refuses the action like any other, and the agent corrects its text. The refusal adds that
the person can confirm the change when no correction keeps what they asked for. Once they
did, through `put_decision` and its question, a new check of the text no longer finds it.
`area` in the result says how many were compared, and whether the search finished. A search
that did not finish does not make a check "not checked".

**Owner's pick.** No text needs the owner's pick. An agent that shows the owner text that
is not checked can put it in the question itself, each text under its own line
`### Not checked: plan` or `### Not checked ticket: <title>`. Text in an option's
`preview` does not count as shown. The title in that line is the
ticket's title, and all the text below it is the body. `### Not checked: <title>` also shows a
ticket. A pick for a plan is none for a ticket with the same text, or the other way round. The
text may be anywhere in the question. If
anything else follows it, end it with the line `### End of text`, also when only notes on recorded
decisions follow, `Owner said: "[<title>](<link>)" -> <reason>`. Under `### Not checked ticket: <title>`
every line up to there is the body. Under the two other lines notes need no end line: when they are
the last lines under a text, the pick counts for the text with them and without them.
Inside a code block, none of these lines has a meaning. After the owner's pick of
`Create EPIC` that exact plan goes on with no note, and after `File as shown` those exact
tickets do. The pick counts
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

The hook sends two questions back to the agent, before the owner sees them, without a finding:

- One with the line `### Not checked: <title>` whose text starts with that title. The line could
  be the title again or a part of the body. The agent uses the line with `ticket`.
- One about filing tickets whose checks are all over with no finding. The agent files them.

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

- a script file that files a ticket by itself, such as `python3 file.py`. It knows only
  `file_ticket.py` of the `work-ticket` skill, in its `scripts` folder;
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
newer owner decision has not settled still blocks the offer and the filing. Kory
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

## Message to a worker

A coordinator can send a worker words that contradict a decision while the worker's ticket and
plan stay the same. So the hook also reads each `curl` to
`/api/agent/sessions/<id>/message`. The relay uses that one route for a message it delivers now
and for one it queues. The hook reads `message`, or `prompt` when there is no `message`.

| Evidence for that exact text | Off | On (default) |
|---|---|---|
| A clean check for the worker's ticket | goes on | goes on |
| A contradiction, or work the owner's request does not ask for, also from a check that did not finish | goes on | refused until the text is corrected, or a new check is clean because an owner ruling settled it |
| A check that failed, is down, did not finish, compared nothing or only a part, or is not trusted | goes on | goes on, with a note after the command and one log line |
| No check, a check for another ticket or already used, a ticket the hook has not seen, a text the hook cannot read | goes on | the same |
| A whole message that is `/ship-pr <GitHub PR URL>`, or `/approve-plan` with only `Investigated:` lines | goes on | goes on |

A gap is never written down as clean. Its log line names the worker and the kind of gap, never the
message or a hash of it. The note says what was missing and how to check the text now, so that
the coordinator can still correct it. As for a plan or ticket, nothing is asked first: a missing
check never delays work.

Off changes what the hook does, not what a decision means. The coordinator still sends no
message that it knows contradicts a decision, and a missing check gives it no right to change
the design.

- The check has the kind `plan` and the worker's ticket. A finding for the same text under another
  ticket counts too, until a check for the worker's own ticket is clean.
- A finding of another session that `read_text_filing_findings` returned for the text holds it
  too. As for a plan, a clean recheck clears an older finding only when its reply names the
  decisions' owner and no finding.
- **One check counts for one send.** A decision can be recorded with no sign of it in this
  session, so the same text needs a new check the next time. The check is used when the hook lets
  the send go on. A command that then never ran has used it too, but not one that another
  check of these hooks refused, such as the one for `gh` body files. A `--retry`, a loop or
  another block can send twice, so it is a gap.
- A clean check counts only for the same text to the last character. A finding also counts for
  the text with other blank space around it or other line ends, and only a clean check of the
  exact text outweighs one for another ticket.
- **The worker's ticket** comes from the relay's own answer to a request that starts a worker or
  lists them: a plain `curl` to `/api/agent/sessions` on this machine, at the port in
  `KORY_CODE_RELAY_PORT`, alone or piped straight to
  `jq '.sessions'` or `jq '[.sessions[] | {id, ticket}]'`. An option or variable that can change
  whom `curl` asks or what it prints makes the answer not count. The note gives the command. Write the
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
no check can be seen, so each message gets the note, and a finding is not caught.

| Client | Message, check and worker list |
|---|---|
| Claude Code, Codex, Grok, Antigravity (`agy`), kory CLI | tested with fixtures only |
