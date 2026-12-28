# Check a plan, ticket or message to a worker while the decision checks are on

Read this only when the start of the session says that the Kory Source decision checks
are switched on, which is the default. Without that line nothing here applies: offer the plan
and file the ticket at once.

## Check the plan before the offer

A shared hook refuses a `Create EPIC` offer when a Kory Source check of the exact
plan text found a conflict. For a text with no check it refuses once, so that you start one. Check each ticket text the same way before you file it.

1. Write the plan to a Markdown file. Name its full path in the handoff question,
   so the hook reads the same text the check read.
2. Call `check_text_decisions` with that text, `kind: "plan"` and `ticket` set to
   the plan's ticket. Without `ticket` the check cannot finish. Answer its work
   items yourself, then finish with `complete_text_decision_check`. The check
   needs no separate judge, helper or delegate.
3. The check is clean only with `status=ran`, `complete=true`, every decision
   compared (`checked` equals a `total` above zero), `chain_trusted=true`, a
   `scope` that ran, no finding and no further page. `not_run` is unchecked,
   never a pass.
4. On a finding, fix the text and check it again, or ask the person a question
   that names both sides. That question does not offer `Create EPIC`.
5. A gap never holds the work. If the tool is missing, or the check fails, is refused or
   does not finish, go on: offer the plan and file the tickets. Say in your reply that
   the text was not checked and why. Never ask the person whether to file without a clean
   check. The hook logs it. Only a conflict that a check found stops the text.

## Check your own plan

Do this when you report a plan to a coordinator or an owner instead of asking the
handoff question, such as at a plan checkpoint.

1. Write the exact plan to a Markdown file. Call `check_text_decisions` with that
   text, `kind: "plan"` and `ticket` set to its ticket.
2. Answer each `pending_work` prompt yourself, in this session. Do not start a
   separate judge, helper or delegate for it. The shared hook names a private file
   that holds the prompt: read that whole file and do only what it says. With no
   file named, read the prompt in the reply.
3. Compare the plan as written, not as you meant it. Report a real clash even
   when it stops your own plan.
4. Send the JSON with `complete_text_decision_check` and go on with the next
   prompt. On a `fault`, correct the answer and send it again. Finish in the same
   turn, because the file is deleted when your turn ends.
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
`not checked` line. Whoever approves the plan settles the findings.

## Check a ticket before you file it

Call `check_text_decisions` with `kind: "ticket"`, `ticket` set to the ticket it belongs
to, and the title, a blank line and the body as `text`. The hook refuses
`linear issue create`, and a create mutation through `linear api`, when a check of that
exact text found a conflict, and once when no check was started. A gap holds nothing, as step 5
of the first section says. Put a long body in a file first and pass `--description-file` in a
separate command.

## Check a message before you send it to a worker

Do this for every message to a worker except an exact `/ship-pr <PR URL>` or `/approve-plan`.
A conflict that a check found stops the message. A gap never does: with no check the hook refuses
once, so that you start one, and the same message then goes out.

1. List your workers with `curl` on `/api/agent/sessions`, so that the hook can read their
   tickets. Pipe it to nothing but `jq -c '[.sessions[] | {id, ticket}]'`.
2. Call `check_text_decisions` with the exact message, `kind: "plan"` and `ticket` set to the
   worker's ticket. Finish it as above. If the tool is missing, or the check fails, compares
   nothing or does not finish, send the message and ask nobody. The hook logs the gap. Never
   call such a check clean.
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
