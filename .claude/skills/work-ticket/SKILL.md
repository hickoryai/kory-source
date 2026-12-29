---
name: work-ticket
description: Conventions for filing and managing work tickets in Linear and Kory Source. Use when creating issues, tickets or tasks.
---

# Work tickets

The repository's own instructions name the team, the project and the ticket
prefix. They also say which client to use. When they do not, use the `linear`
CLI. If a host turned Linear off for this session, do not work around it. Say so.

- **One session, one ticket.** When the session already has a ticket, a new ask
  in the session is work on that ticket. Do not file a sibling or branch for one.
  A second ticket is only for deferred work, after the human explicitly approves
  that ticket.
- File a ticket with this skill's script. Use another way that the repository's own
  instructions name only if it files in Linear first and then stores the ticket in Kory
  Source under the same key. A way that only files in Linear is not enough. Put the body
  in a file first, in a separate command. The script assigns the ticket to the signed-in
  user, files it in Linear, and stores the same ticket in Kory Source under the same key.

  ```bash
  python3 .claude/skills/work-ticket/scripts/file_ticket.py --team <TEAM> --project "<project>" --title "<title>" --description-file <file>
  ```

  It also takes `--parent <KEY>`, `--priority <0-4>` and `--due-date <YYYY-MM-DD>`.
  It refuses a title that starts with "EPIC", because it cannot file an epic's children.
  It needs the `linear` CLI, and the `kory` CLI for the second step. That step passes the
  ticket as a command argument, so other users of the same machine can read its title, text
  and people in the process list while it runs. A ticket too long for one argument waits
  for the sync.
  - When it says that the ticket is not in Kory Source yet, the ticket is filed. Do not
    file it again. The Linear sync adds it if Kory Source imports the ticket's team.
  - When it says that Kory Source already had other work under the key, the ticket is
    filed too. That work stays as it was until the Linear sync.
  - When it says `Not confirmed as filed`, run the same command again. It finds a ticket
    that it already filed and makes no second one. A changed title, body, team, project or
    parent makes another ticket, and so does another signed-in user.
  - Run it again with another `--priority` or `--due-date` to change that value of the
    ticket, in Linear first and then in Kory Source. An option left out changes nothing.
    When it says that Kory Source did not confirm the new value or still has the old one,
    the Linear sync brings it level.
- Always give a project. Ask the user when it is unclear. Projects belong to
  teams, so list only the started projects of the ticket's team. Another team's
  project makes the create fail.

  ```bash
  linear api '{ projects(filter: { state: { eq: "started" } }, first: 60) { nodes { name teams { nodes { key } } } } }'
  ```

- Check the ticket before you file it. Call the Kory Source `check_text_decisions`
  tool with `kind: "ticket"`, `ticket` set to the ticket it belongs to, and the
  title, a blank line and the body as `text`. A shared hook refuses
  the script, `linear issue create`, and a create mutation through `linear api`,
  only while that check has a finding on that exact text. Then correct the text and check it
  again. A check that is missing, unfinished or failed does not hold the ticket:
  file it, finish the check afterwards, and correct the ticket if it finds
  something. Immediately before you file, also after a clean check, call
  `read_text_filing_findings` with
  `{"texts": [{"text_hash": "<sha256>", "kind": "ticket", "ticket": "<ticket>"}]}`.
  The hash is of that text, trimmed and with LF line endings. `ticket` is an empty
  string when there is none. Add `job_id` only when a check of the text gave one.
  Make this call also when there was no check. A finding stops the filing. If the read is unavailable, go on. Put a long body in a file first and pass `--description-file` in a
  separate command.
- The CLI reads `LINEAR_API_KEY` from the environment. An agent shell is not
  interactive, so a key exported only in an interactive shell profile is missing.
- Never put a key or a customer's data in a ticket.

## A number to measure later needs its own dated ticket

When you write down a number to measure again later, such as "baseline is X,
measure again 14 days after deploy", file a ticket with a due date in the same
action. A number with no scheduled check expires silently: nothing pages, no test
fails, and no ticket comes due. A session's own scheduler ends with the session,
so it is not a substitute.

The ticket carries the number and how it was derived, the measurement window, the
exact query or method to run again, and what a failure would mean.
