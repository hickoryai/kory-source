# Check a plan, ticket or message to a worker while the decision checks are on

Read this only when the start of the session says that the Kory Source decision checks
are switched on, which is the default. Without that line nothing here applies: offer the plan
and file the ticket at once.

## Check the plan before the offer

A shared hook refuses a `Create EPIC` offer while the Kory Source check of the exact
plan text has a finding. Nothing else about the check holds the offer. Check each
ticket text the same way.

1. Write the plan to a Markdown file. Name its full path in the handoff question,
   so the hook reads the same text the check read.
2. Call `check_text_decisions` with that text, `kind: "plan"` and `ticket` set to
   the plan's ticket. Without `ticket` nothing compares the plan with what the
   owner asked for. Answer its work prompt yourself, as steps 2 to 4 of the next
   section say. The check needs no separate judge, helper or delegate.
3. The check is clean only with `status=ran`, `complete=true`, every selected
   decision compared (`checked` equals a `total` above zero), `chain_trusted=true`, a
   `scope` that ran, no finding and no further page. `not_run` is unchecked,
   never a pass.
4. On a finding, correct the text and check it again, also when it has `other_author`
   set. The last resort in the skill, a real conflict that no correction resolves, is
   the only reason to ask. That question does not offer `Create EPIC`. If
   `area.status` in the result is `not_run`, other authors' decisions were not all
   compared. Say so in one line and go on.
5. If the check is missing, cannot run or is not finished, go on. Do not wait and
   do not ask. Say in one line what was not checked, finish the check when it can
   run, and correct the plan or ticket if it finds something.
6. Immediately before the offer, also after a clean check, call
   `read_text_filing_findings` with
   `{"texts": [{"text_hash": "<sha256>", "kind": "plan", "ticket": "<ticket>"}]}`.
   The hash is of the exact text, trimmed and with LF line endings. `ticket` is an
   empty string when there is none. Add `job_id` only when a check of the text gave
   one. Make this call also when there was no check. A finding means step 4. If the
   read is unavailable, go on.

## Check your own plan

Do this when you report a plan to a coordinator or an owner instead of asking the
handoff question, such as at a plan checkpoint.

1. Write the exact plan to a Markdown file. Call `check_text_decisions` with that
   text, `kind: "plan"` and `ticket` set to its ticket.
2. Read the prompt in `pending_work`, or the private file named by the shared hook.
   If `open_work` lists more parts, read them in parallel. Make one
   `complete_text_decision_check` call per ID with `answers: [{"work_id": "<id>"}]`.
   If the reply has `open_work_after`, list the remaining IDs with
   `answers: [{"after": "<that id>"}]`, and repeat while there is one.
   Join the prompt strings in `prompt_part` order without adding characters.
   A check that reuses all its answers may return its result immediately.
3. Answer the entire prompt yourself in this session. Do not start a separate judge,
   helper or delegate for it. Compare the plan as written, not as you meant it, and
   report a real clash even when it changes your own plan. Each clash needs exact
   quotes and its `screening`, or it holds the text as one that nobody screened. The
   same answer covers scope, citations and settlements.
4. Send the JSON in one `complete_text_decision_check` call, using `answer_work_id`
   or the first `work_id` when there is one part. Finish in the same turn, because the
   private file is deleted when your turn ends. If the check ends with
   `prompt_too_large`, report the size limit without an approval card. Read any
   further result pages before reporting clean.
5. Start the report with one of these lines. Give the counts the check returned.
   - `Plan check: clean, 12 of 12 decisions compared`, only for a check that is
     clean as step 3 of the section above says.
   - `Plan check: findings, 12 of 12 decisions compared`
   - `Plan check: not checked, none compared: <reason>`. Use it when the
     check cannot run or finish. Having no separate judge is never a reason. Name
     the real reason. Give the counts instead of `none compared` when some were compared.
6. Fix a finding and check the new text. List each one that is left: the plan's
   own clause, then the decision as `[<plain_title>](<url>)` with its
   `plain_summary`, from `get_live_decisions` with its `ids`. Without a `url`, give
   the title alone. Never quote `decision_clause` or any other stored wording.
7. Put the plan last, under the heading `## Plan to approve`, exactly as checked.
   If the report is too long, shorten the plan and check it again. Do not drop a
   finding.
8. Write the request to a file and send it with `curl -d @<file>`, so that the
   hook can read it.

The hook refuses the report when the line is missing, gives no reason for
`not checked`, or is not what the check said, and when it cannot read a plan
report. Correct the report and send it again. It sends a true `findings` or
`not checked` line, so do not hold a report or the work for an unfinished check.
Correct the plan if the check finds something later.

## Check a ticket before you file it

Call `check_text_decisions` with `kind: "ticket"`, `ticket` set to the ticket it belongs
to, and the title, a blank line and the body as `text`. The hook refuses
the filing script of the `work-ticket` skill, `linear issue create`, and a create mutation
through `linear api`, only while that check has a finding on that exact text. Then correct
the text and check it again. When the finding has `other_author` set and no correction
keeps what the person asked for, ask them. Only their own answer confirms the change.
A missing, unfinished or failed check allows filing. Finish the check afterwards and
correct the ticket if it finds something. Write the title and body files first, in a
separate command. For direct `linear issue create` calls with a long body, pass
`--description-file`.

Immediately before you file, also after a clean check, call `read_text_filing_findings` with
`{"texts": [{"text_hash": "<sha256>", "kind": "ticket", "ticket": "<ticket>"}]}`. The hash is
of that text, trimmed and with LF line endings. `ticket` is an empty string when there is
none. Add `job_id` only when a check of the text gave one. Make this call also when there was
no check. A finding stops the filing. If the read is unavailable, go on.

## Check a message before you send it to a worker

Do this for every message to a worker except an exact `/ship-pr <PR URL>` or `/approve-plan`.
A conflict that a check found stops the message. A gap never does: the message goes out, and a
note tells you what was missing. Then check the text at once, and send a corrected message if the
check finds something.

1. List your workers with `curl` on `/api/agent/sessions`, so that the hook can read their
   tickets. Pipe it to nothing but `jq -c '[.sessions[] | {id, ticket}]'`.
2. Call `check_text_decisions` with the exact message, `kind: "plan"` and `ticket` set to the
   worker's ticket. Finish it as above. If the tool is missing, or the check fails, compares
   nothing or does not finish, the hook logs the gap. Continue to step 3 for any finding in
   the reply, even if the check did not finish. If there are no findings, go to step 4.
   Never call a check with a gap clean.
3. On a finding, also one from a check that did not finish, do not send that text. Change the
   message so that the conflict is gone, and check the new text. Ask the owner, in one question
   that names both sides, only when no change can settle it. Go on with work that does not
   depend on the answer.
4. Send the request inside the command, as JSON on one line in a heredoc whose mark has quotes.
   The hook then checks the same bytes that `curl` sends. Write the worker's id out.

   ```sh
   curl -s -X POST "<address of the worker list>/<id>/message" \
     -H "X-Kory-Agent-Session: ${KORY_CODE_SESSION_ID}" -H "Content-Type: application/json" \
     --data-binary @- <<'EOF'
   {"message": "<the exact text>"}
   EOF
   ```

   In your command, start every line at the margin, `EOF` above all. A file with
   `curl -d @<file>` still works, but another program can change it after the check. One check
   counts for one send, so check again before you send the same text again, and use no
   `--retry` and no loop.

When the owner gives a new instruction, or you learn of a new decision, while a message still
waits, read `pendingCorrection` of that worker and check the original text again. If it now
conflicts, send a checked replacement, or stop the worker if you are already allowed to. A stop
ends the worker's whole turn. Then read `pendingCorrection` again:

- It still shows the old message: the replacement can have reached the worker while the old one
  stays queued. Clear the queue with a stop if you are already allowed to. If not, tell the
  owner at once that the conflict is still queued, and ask whether to stop the worker.
- The worker got the old message first: tell the owner at once and send the worker the checked
  correction.
