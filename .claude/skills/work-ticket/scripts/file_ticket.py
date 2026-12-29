#!/usr/bin/env python3
"""File one ticket in Linear, then store the same ticket in Kory Source.

    python3 .claude/skills/work-ticket/scripts/file_ticket.py --team <TEAM> \\
        --project "<project>" --title-file <file> --description-file <file>

Linear goes first, because it assigns the key. It gets an id made from the signed-in
user and the ticket's team, project, parent, title and text, so the same command never files a
second ticket: it finds the first. If that has another priority or due date than the command
gives, the ticket gets the new one, in Linear first too.
If only Kory Source fails, the ticket is filed and the exit code is 0.

It calls Linear through the `linear` CLI and Kory Source through `kory mcp-call`, so it holds
no key. Other users of the machine can read the arguments of every command. So the title and
the text come from files, and both CLIs read the ticket on standard input. A `kory` CLI whose
`mcp-call` cannot do that refuses the call, and the ticket waits for the sync.

Works on Python 3.9. The shared ticket check reads these options from the command: a new one
must be added to `text_checks.py` too.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import uuid

EPIC = re.compile(r"\s*(?:\[epic\]|epic)(?=\s|[:\u2013\u2014-]|$)", re.I)
# What Kory Source's own import reads of an issue, so that both store the same ticket.
ISSUE = """
      id identifier title description url createdAt updatedAt archivedAt trashed
      team { id key }
      creator { id displayName email app }
      botActor { id name type subType userDisplayName }
      priority priorityLabel dueDate
      state { name type }
      assignee { displayName email }
      project { id }
      parent { id }
      relations(first: 50) {
        pageInfo { hasNextPage endCursor }
        nodes { type relatedIssue { id } }
      }
"""
CONTEXT = """
query FilingContext($team: String!, $project: String!) {
  viewer { id }
  teams(filter: { key: { eq: $team } }, first: 1) {
    nodes { id projects(filter: { name: { eq: $project } }, first: 2) { nodes { id } } }
  }
}
"""
PARENT = "query FilingParent($id: String!) { issue(id: $id) { id } }"
# Little enough that a field Linear cannot answer never hides a ticket that is filed.
FILED = """
query FiledIssue($id: ID!) {
  issues(filter: { id: { eq: $id } }, first: 1, includeArchived: true) {
    nodes { id identifier url priority dueDate creator { id } }
  }
}
"""
WHOLE = (
    """
query WholeIssue($id: ID!) {
  issues(filter: { id: { eq: $id } }, first: 1, includeArchived: true) {
    nodes {"""
    + ISSUE
    + """    }
  }
}
"""
)
CREATE = (
    """
mutation FileIssue($input: IssueCreateInput!) {
  issueCreate(input: $input) {
    success
    issue {"""
    + ISSUE
    + """    }
  }
}
"""
)
UPDATE = (
    """
mutation UpdateIssue($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) {
    success
    issue {"""
    + ISSUE
    + """    }
  }
}
"""
)
# The options that a rerun can change: what Linear and Kory Source call them, and their names.
VALUES = (("priority", "priority", "priority"), ("dueDate", "due_date", "due date"))


class Failed(Exception):
    """One of the two trackers did not do what was asked."""


class Unavailable(Failed):
    """Kory Source could not be reached, or ran out of time. A later try can work."""


def run(command: list[str], seconds: int, given: str = "") -> dict:
    """The JSON object that ``command`` prints when it reads ``given``."""
    name = command[0]
    try:
        done = subprocess.run(
            command,
            input=given,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        failure = Unavailable if name == "kory" else Failed
        raise failure(f"`{name}` did not answer in {seconds} seconds") from None
    except OSError as exc:
        raise Failed(f"`{name}` could not run: {exc.strerror}") from None
    said = " ".join((done.stderr.strip() or done.stdout.strip()).split())[:300]
    if done.returncode:
        # What `kory mcp-call` exits with when the same call can work later.
        failure = Unavailable if name == "kory" and done.returncode == 3 else Failed
        raise failure(f"`{name}` failed: {said or done.returncode}")
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Failed(f"`{name}` gave no JSON answer: {said}")
    return answer


def linear(query: str, fields: dict | None = None, **variables: object) -> dict:
    """What Linear answers. ``fields`` is the query's ``$input``."""
    command = ["linear", "api", query, "--variables-json", json.dumps(variables)]
    given = ""
    if fields is not None:
        # On standard input it has no size limit, and no other user can read it. The CLI
        # decodes the JSON that it reads there.
        command += ["--variable", "input=@-"]
        given = json.dumps(fields)
    answer = run(command, 60, given)
    if answer.get("errors") or not isinstance(answer.get("data"), dict):
        raise Failed(f"Linear refused the request: {json.dumps(answer.get('errors'))[:300]}")
    return answer["data"]


def filed(issue_id: str, query: str = FILED) -> dict | None:
    nodes = linear(query, id=issue_id)["issues"]["nodes"]
    return nodes[0] if nodes else None


def own(issue: dict, viewer: str) -> dict:
    """Require the signed-in user to be the issue's creator before reusing its id."""
    creator = (issue.get("creator") or {}).get("id")
    if not creator:
        raise Failed(f"cannot confirm who filed {issue['identifier']} under this ticket's id")
    if creator != viewer:
        raise Failed(f"another user filed {issue['identifier']} under this ticket's id")
    return issue


def whole(issue: dict) -> dict:
    """All that Kory Source stores of ``issue``."""
    if "team" in issue:
        return issue  # The create returned it.
    try:
        found = filed(issue["id"], WHOLE)
    except (AttributeError, KeyError, TypeError):
        found = None
    if not found:
        raise Failed("Linear did not return the whole ticket")
    return found


def file_in_linear(args: argparse.Namespace, title: str, body: str) -> tuple[dict, bool]:
    """The issue, with at least its key, and whether an earlier run had filed it."""
    context = linear(CONTEXT, team=args.team, project=args.project)
    teams = context["teams"]["nodes"]
    if not teams:
        raise Failed(f"Linear has no team {args.team}")
    projects = teams[0]["projects"]["nodes"]
    if len(projects) != 1:
        found = "more than one project" if projects else "no project"
        raise Failed(f"team {args.team} has {found} named {args.project}")
    parent = None
    if args.parent:
        parent = (linear(PARENT, id=args.parent).get("issue") or {}).get("id")
        if not parent:
            raise Failed(f"Linear has no ticket {args.parent}")
    viewer = context["viewer"]["id"]
    ticket = json.dumps([viewer, teams[0]["id"], projects[0]["id"], parent, title, body])
    issue_id = str(uuid.UUID(bytes=hashlib.sha256(ticket.encode()).digest()[:16], version=4))
    issue = filed(issue_id)
    if issue:
        return own(issue, viewer), True
    fields = {
        "id": issue_id,
        "teamId": teams[0]["id"],
        "projectId": projects[0]["id"],
        "assigneeId": viewer,
        "title": title,
        "description": body,
    }
    if parent:
        fields["parentId"] = parent
    if args.priority is not None:
        fields["priority"] = args.priority
    if args.due_date:
        fields["dueDate"] = args.due_date
    try:
        answer = linear(CREATE, fields).get("issueCreate") or {}
        issue = answer.get("issue") if answer.get("success") else None
        if issue:
            return issue, False
        why = "Linear did not return the ticket"
    except Failed as exc:
        why = str(exc)
    # The answer can be lost after Linear stored the ticket, or another run filed it first.
    try:
        issue = filed(issue_id)
    except Failed:
        issue = None
    if not issue:
        raise Failed(why)
    return own(issue, viewer), False


def named(fields: object) -> str:
    return " and ".join(name for field, _, name in VALUES if field in fields)


def apply_values(issue: dict, args: argparse.Namespace) -> tuple[dict, str]:
    """Give a ticket that was already filed the values asked for, and name what changed."""
    asked = {"priority": args.priority, "dueDate": args.due_date or None}
    new = {k: v for k, v in asked.items() if v is not None and v != issue.get(k)}
    if not new:
        return issue, ""
    key, changed = issue["identifier"], None
    try:
        answer = linear(UPDATE, new, id=issue["id"]).get("issueUpdate") or {}
        changed = answer.get("issue") if answer.get("success") else None
        why = "Linear did not confirm the change"
    except Failed as exc:
        why = str(exc)
    if not changed:
        # The answer can be lost after Linear stored the change.
        try:
            changed = filed(issue["id"])
        except Failed:
            changed = None
        if not changed:
            raise Failed(f"The new {named(new)} of {key} is not confirmed: {why}")
        old = [k for k in new if changed.get(k) != new[k]]
        if old:
            raise Failed(f"{key} keeps its old {named(old)}: {why}")
    return changed, named(new)


def stored(answer: object, key: str) -> dict | None:
    """The work of ticket ``key`` in a tool result, which can hold JSON as text."""
    if isinstance(answer, str):
        try:
            return stored(json.loads(answer), key) if answer.lstrip()[:1] in ("{", "[") else None
        except ValueError:
            return None
    if isinstance(answer, dict):
        if answer.get("isError"):
            return None
        if str(answer.get("id", "")).lower() == key.lower():
            return answer
        answer = [answer.get(name) for name in ("structuredContent", "content", "text", "result")]
    if isinstance(answer, list):
        return next((work for item in answer if (work := stored(item, key))), None)
    return None


def store_in_kory_source(issue: dict, values: list[str]) -> tuple[bool, str]:
    """Whether Kory Source holds the Linear ticket, and not other work under its key.

    With the values of its copy that are not the ticket's. A ticket that Kory Source held
    before takes only ``values``.
    """
    given = json.dumps({"linear_issue": issue, "linear_values": values})
    # `kory` is also the server's name in the shared `.mcp.json`.
    answer = run(["kory", "mcp-call", "kory", "put_work", "--args", "-"], 60, given)
    work = stored(answer, issue["identifier"])
    if not work:
        raise Failed(f"it answered {json.dumps(answer)[:300]}")
    if "source_id" not in work:
        raise Failed("it did not say which Linear ticket it holds")
    behind = [
        field
        for field, name, _ in VALUES
        if name in work and (work[name] or None) != (issue.get(field) or None)
    ]
    return work["source_id"] == issue["id"], named(behind)


def options() -> argparse.ArgumentParser:
    # No short or shortened options, so that the shared ticket check reads what this reads.
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0], allow_abbrev=False
    )
    parser.add_argument("--team", required=True, help="the team's key")
    parser.add_argument("--project", required=True, help="the project's exact name")
    parser.add_argument("--title-file", required=True, help="a file with only the title")
    parser.add_argument("--description-file", required=True, help="a Markdown file")
    parser.add_argument("--parent", help="the key of the ticket above it")
    parser.add_argument("--priority", type=int, choices=range(5), help="1 is urgent, 4 is low")
    parser.add_argument("--due-date", help="YYYY-MM-DD")
    return parser


def main() -> int:
    parser = options()
    args = parser.parse_args()
    texts = []
    for name, path in (("title", args.title_file), ("description", args.description_file)):
        try:
            # Without ``newline`` Python would change the line endings.
            with open(path, encoding="utf-8", newline="") as file:
                texts.append(file.read())
        except (OSError, ValueError) as exc:
            parser.error(f"the {name} file cannot be read: {exc}")
    title, body = texts[0].strip(), texts[1]
    if not title:
        parser.error("the title is empty")
    if len(title.splitlines()) > 1:
        parser.error("the title file must hold one line")
    if EPIC.match(title):
        parser.error("an epic needs child tickets, and this files only one ticket")
    if args.parent is not None and not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*-[0-9]+", args.parent):
        parser.error("--parent must be a ticket key such as ENG-123")
    try:
        issue, before = file_in_linear(args, title, body)
        key, url = issue["identifier"], issue["url"]
    except (Failed, AttributeError, KeyError, TypeError) as exc:
        print(f"Not confirmed as filed: {exc}", file=sys.stderr)
        print(
            "Correct a value that Linear does not know, or run the same command again. The same "
            "command cannot file the ticket twice.",
            file=sys.stderr,
        )
        return 1
    print(f"{'Already filed' if before else 'Filed'} {key} {url}")
    changed = ""
    if "team" not in issue:  # Found, and not just created with the values asked for.
        try:
            issue, changed = apply_values(issue, args)
        except (Failed, AttributeError, KeyError, TypeError) as exc:
            print(exc, file=sys.stderr)
            print("Run the same command again to change it.", file=sys.stderr)
            return 1
    if changed:
        print(f"{key} has the new {changed} in Linear.")
    try:
        asked = {"priority": args.priority is not None, "dueDate": bool(args.due_date)}
        same, behind = store_in_kory_source(whole(issue), [k for k, v in asked.items() if v])
    except Failed as exc:
        again = "Do not file it again."
        if isinstance(exc, Unavailable):
            again = "This can pass. The same command tries again and files no second ticket."
        if changed:
            print(f"Kory Source did not confirm the new {changed}: {exc}")
            if isinstance(exc, Unavailable):
                print(again)
            print(f"The Linear sync brings {key} level if Kory Source imports its team.")
            return 0
        print(f"{key} is in Linear but not in Kory Source yet: {exc}")
        print(f"{again} The Linear sync adds {key} if Kory Source imports its team.")
        return 0
    if same and behind:
        print(f"Kory Source still has the old {behind} of {key}. The Linear sync brings it level.")
    elif same:
        print(f"{key} is in Kory Source too.")
    else:
        print(f"Kory Source already had other work under {key} and kept it as it was.")
        print(f"Do not file it again. The Linear sync puts this ticket's text on {key}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
