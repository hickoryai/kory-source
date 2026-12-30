"""The filing script of the work-ticket skill, against stand-ins for both CLIs.

It needs only pytest and runs on the oldest supported macOS Python too.
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".claude/skills/work-ticket/scripts/file_ticket.py"

LINEAR = r"""
import json, os, sys
from pathlib import Path
state = Path(os.environ["STATE"])
saved = json.loads(state.read_text())
query, variables = sys.argv[2], json.loads(sys.argv[4])
saved["argv"].append(sys.argv[1:])
if sys.argv[5:]:
    # As linear CLI 4.3.1 does with JSON on standard input.
    assert sys.argv[5:] == ["--variable", "input=@-"]
    variables["input"] = json.loads(sys.stdin.read())
saved["linear"].append([query, variables])
given = variables["input"] if "issueCreate" in query else variables
mode = os.environ.get("LINEAR_MODE", "")
data, code = {}, 0
if "FilingContext" in query:
    projects = [{"id": p} for p in ("Reports", "Two") if p == given["project"]]
    teams = [{"id": "t1", "projects": {"nodes": projects}}] if given["team"] == "ENG" else []
    data = {"viewer": {"id": os.environ.get("VIEWER", "u1")}, "teams": {"nodes": teams}}
elif "FilingParent" in query:
    data = {"issue": {"id": "uuid-" + given["id"]}}
elif "FiledIssue" in query or "WholeIssue" in query:
    found = saved["issues"].get(given["id"])
    if found and "FiledIssue" in query:
        found = {name: found.get(name) for name in ("id", "identifier", "url", "priority", "dueDate", "creator")}
    if mode == "race" and not any("issueCreate" in asked[0] for asked in saved["linear"][saved["mark"]:]):
        found = None
    data = {"issues": {"nodes": [found] if found else []}}
elif "issueCreate" in query:
    fields = dict({"description": ""}, **given)
    if mode == "race":
        state.write_text(json.dumps(saved))
        sys.exit("the id is taken")
    if mode not in ("refuse", "unsuccessful"):
        assert fields["id"] not in saved["issues"]
        key = "ENG-%d" % (len(saved["issues"]) + 1)
        saved["issues"][fields["id"]] = {
            "id": fields["id"], "identifier": key, "title": fields["title"], "team": {"key": "ENG"},
            "description": fields["description"], "url": "https://linear.app/x/issue/" + key,
            "priority": fields.get("priority", 0), "dueDate": fields.get("dueDate"),
            "creator": (
                {"id": os.environ.get("CREATOR", os.environ.get("VIEWER", "u1"))}
                if os.environ.get("CREATOR") != "" else None
            ),
        }
    data = {"issueCreate": {"success": True, "issue": saved["issues"].get(fields["id"])}}
    if mode == "unsuccessful":
        issue = dict(fields, identifier="ENG-1", url="https://linear.app/x", team={"key": "ENG"})
        data = {"issueCreate": {"success": False, "issue": issue}}
    if mode in ("refuse", "lost"):
        print("no answer", file=sys.stderr)
        code = 1
elif "issueUpdate" in query:
    if mode != "refuse":
        saved["issues"][given["id"]].update(given["input"])
    data = {"issueUpdate": {"success": True, "issue": saved["issues"][given["id"]]}}
    if mode in ("refuse", "lost"):
        print("no answer", file=sys.stderr)
        code = 1
state.write_text(json.dumps(saved))
errors = {}
if mode == "partial" and "botActor {" in query:
    errors = {"errors": [{"message": "botActor cannot be read"}]}
if not code:
    print(json.dumps(dict({"data": data}, **errors)))
sys.exit(code)
"""
KORY = r"""
import json, os, sys
from pathlib import Path
state = Path(os.environ["STATE"])
saved = json.loads(state.read_text())
saved["argv"].append(sys.argv[1:])
assert sys.argv[1:] == ["mcp-call", "kory", "put_work", "--args", "-"]
if os.environ.get("KORY_MODE") == "old":
    # A CLI from before `--args -`. It does not read its input.
    sys.exit("Error: --args must be one JSON object")
given = json.loads(sys.stdin.read())
saved["kory"].append(given)
state.write_text(json.dumps(saved))
mode = os.environ.get("KORY_MODE", "")
if mode == "bytes":
    sys.stdout.buffer.write(b"\xff\xfe")
    sys.exit(0)
if mode == "late":
    print("kory mcp-call: --args -: timed out after 20000 ms before the call", file=sys.stderr)
    sys.exit(3)
if mode == "down":
    sys.exit("connection refused")
issue = given["linear_issue"]
work = {"id": issue["identifier"].lower(), "title": "T", "source_system": "linear", "source_id": issue["id"]}
work.update(priority=issue["priority"], due_date=issue["dueDate"] or "")
if mode == "behind":
    work.update(priority=4, due_date="2026-01-01")
if mode == "by hand":
    work.update(source_system="", source_id="", existing=True)
if mode == "no source":
    work = {"id": work["id"]}
value = {"error": "kory_source_unavailable", "message": "no answer"} if mode == "error" else work
# A gateway wraps the answer as text.
text = json.dumps({"result": json.dumps(value)})
print(json.dumps({"content": [{"type": "text", "text": text}], "isError": mode == "flag"}))
"""


class Box:
    def __init__(self, tmp: Path) -> None:
        self.bin, self.state, self.body = tmp / "bin", tmp / "state.json", tmp / "body.md"
        self.title = tmp / "title.txt"
        self.bin.mkdir()
        empty = {"issues": {}, "linear": [], "kory": [], "argv": [], "mark": 0}
        self.state.write_text(json.dumps(empty))
        self.body.write_text("Send it.\n\n`$HOME` stays.\n")
        for name, code in (("linear", LINEAR), ("kory", KORY)):
            (self.bin / name).write_text(f"#!{sys.executable}\n{code}")
            (self.bin / name).chmod(0o755)

    def file(self, *more: str, title: str = "Add the report", **env: str):
        self.title.write_text(title, encoding="utf-8")
        words = ["--team", "ENG", "--project", "Reports", "--title-file", str(self.title)]
        words += ["--description-file", str(self.body), *more]
        return subprocess.run(
            [sys.executable, str(SCRIPT), *words],
            env={"PATH": str(self.bin), "STATE": str(self.state), **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def mark(self) -> None:
        """The next run starts here in the list of requests."""
        self.state.write_text(json.dumps(self.saved | {"mark": len(self.saved["linear"])}))

    @property
    def saved(self) -> dict:
        return json.loads(self.state.read_text())


@pytest.fixture
def box(tmp_path) -> Box:
    return Box(tmp_path)


def test_it_files_in_linear_and_then_stores_the_same_ticket(box):
    done = box.file("--parent", "ENG-9", "--priority", "2", "--due-date", "2027-01-15")
    assert done.returncode == 0, done.stderr
    assert "Filed ENG-1 https://linear.app/x/issue/ENG-1" in done.stdout
    assert "ENG-1 is in Kory Source too." in done.stdout
    [issue] = box.saved["issues"].values()
    assert issue["description"] == box.body.read_text()
    assert box.saved["kory"] == [{"linear_issue": issue, "linear_values": ["priority", "dueDate"]}]
    fields = box.saved["linear"][-1][1]["input"]
    assert (fields["parentId"], fields["assigneeId"], fields["projectId"]) == (
        "uuid-ENG-9",
        "u1",
        "Reports",
    )
    assert (fields["priority"], fields["dueDate"]) == (2, "2027-01-15")


@pytest.mark.parametrize("mode", ["down", "error", "flag", "bytes", "no source", "old"])
def test_a_failed_second_write_names_the_ticket_and_a_rerun_files_no_other(box, mode):
    done = box.file(KORY_MODE=mode)
    assert done.returncode == 0, done.stderr
    assert "Filed ENG-1 " in done.stdout and "not in Kory Source yet" in done.stdout
    assert "Do not file it again. The Linear sync adds ENG-1 if" in done.stdout
    again = box.file()
    assert again.returncode == 0 and "Already filed ENG-1 " in again.stdout
    assert "ENG-1 is in Kory Source too." in again.stdout
    assert len(box.saved["issues"]) == 1


def test_it_says_when_kory_source_kept_other_work(box):
    done = box.file(KORY_MODE="by hand")
    assert done.returncode == 0 and "Filed ENG-1 " in done.stdout, done.stderr
    assert "already had other work under ENG-1 and kept it" in done.stdout
    assert "Do not file it again" in done.stdout and "in Kory Source too" not in done.stdout


def test_each_user_files_their_own_ticket(box):
    for viewer, key in (("u1", "ENG-1"), ("u2", "ENG-2")):
        assert f"Filed {key} " in box.file(VIEWER=viewer).stdout
        assert box.saved["linear"][-1][1]["input"]["assigneeId"] == viewer
    for viewer, key in (("u1", "ENG-1"), ("u2", "ENG-2")):
        assert f"Already filed {key} " in box.file(VIEWER=viewer).stdout
    assert len(box.saved["issues"]) == 2


def test_no_process_argument_holds_the_ticket(box):
    """Other users of the machine can read the arguments of every process."""
    box.file("--priority", "2", title="Add the report\n")
    again = box.file("--priority", "1")
    assert "ENG-1 has the new priority" in again.stdout, again.stderr
    [issue] = box.saved["issues"].values()
    assert issue["title"] == "Add the report" and len(box.saved["kory"]) == 2
    given = json.dumps(box.saved["argv"])
    assert "issueCreate" in given and "issueUpdate" in given and "put_work" in given
    for private in ("Add the report", "Send it.", '\\"priority\\":'):
        assert private not in given


def test_a_temporary_failure_says_that_the_same_command_can_try_again(box):
    done = box.file(KORY_MODE="late")
    assert done.returncode == 0 and "Filed ENG-1 " in done.stdout, done.stderr
    assert "not in Kory Source yet" in done.stdout and "timed out after 20000 ms" in done.stdout
    assert "The same command tries again and files no second ticket." in done.stdout
    assert "Do not file it again" not in done.stdout
    changed = box.file("--priority", "1", KORY_MODE="late")
    assert changed.returncode == 0 and "did not confirm the new priority" in changed.stdout
    assert "The same command tries again" in changed.stdout
    assert "ENG-1 is in Kory Source too." in box.file("--priority", "1").stdout
    assert len(box.saved["issues"]) == 1


def test_a_kory_cli_that_never_answers_is_a_temporary_failure(monkeypatch):
    script = module(SCRIPT)

    def never(command, **more):
        raise subprocess.TimeoutExpired(command, more["timeout"])

    monkeypatch.setattr(script.subprocess, "run", never)
    with pytest.raises(script.Unavailable, match="did not answer in 60 seconds"):
        script.store_in_kory_source({"id": "x", "identifier": "ENG-1"}, [])
    with pytest.raises(script.Failed) as failed:
        script.linear(script.PARENT, id="ENG-1")
    assert not isinstance(failed.value, script.Unavailable)


@pytest.mark.parametrize("mode", ["", "race"])
@pytest.mark.parametrize(
    "creator, error", [("u9", "another user filed"), ("", "cannot confirm who filed")]
)
def test_a_ticket_without_a_matching_creator_is_left_alone(box, mode, creator, error):
    """Found at once, or only after the create is refused."""
    box.file("--priority", "2", CREATOR=creator)
    box.mark()
    before = box.saved
    done = box.file("--priority", "1", LINEAR_MODE=mode)
    assert done.returncode == 1 and f"{error} ENG-1" in done.stderr
    assert "iled ENG-1 https" not in done.stdout and updates(box) == []
    assert (box.saved["issues"], box.saved["kory"]) == (before["issues"], before["kory"])


def test_a_title_that_is_not_one_line_files_nothing(box):
    for title, why in (("", "is empty"), (" \n", "is empty"), ("One\nTwo", "one line")):
        done = box.file(title=title)
        assert done.returncode == 2 and why in done.stderr
    box.title.unlink()
    words = ["--team", "ENG", "--project", "Reports", "--title-file", str(box.title)]
    words += ["--description-file", str(box.body)]
    done = subprocess.run([sys.executable, str(SCRIPT), *words], capture_output=True, text=True)
    assert done.returncode == 2 and "the title file cannot be read" in done.stderr
    assert box.saved["linear"] == []


def test_a_ticket_too_long_for_an_argument_is_stored_whole_in_both(box):
    box.body.write_text("Send it. " * 40_000 + "é", encoding="utf-8")
    done = box.file()
    assert done.returncode == 0 and "Filed ENG-1 " in done.stdout, done.stderr
    [issue] = box.saved["issues"].values()
    assert issue["description"] == box.body.read_text(encoding="utf-8")
    assert "ENG-1 is in Kory Source too." in done.stdout
    assert box.saved["kory"] == [{"linear_issue": issue, "linear_values": []}]


@pytest.mark.parametrize(
    "body",
    [
        '"Fix the report"',
        "null",
        "123",
        "true",
        '["a"]',
        '{"a": 1}',
        "",
        "  Indented.\n\n",
        "é \\n",
    ],
)
def test_the_text_is_filed_exactly_as_written(box, body):
    """Also when all of it is valid JSON. A rerun finds the ticket by the same text."""
    box.body.write_text(body, encoding="utf-8")
    done = box.file()
    assert done.returncode == 0 and "ENG-1 is in Kory Source too." in done.stdout, done.stderr
    [issue] = box.saved["issues"].values()
    assert issue["description"] == body
    assert box.saved["kory"][0]["linear_issue"]["description"] == body
    assert "Already filed ENG-1 " in box.file().stdout and len(box.saved["issues"]) == 1


def test_a_missing_kory_cli_is_a_failed_second_write(box):
    (box.bin / "kory").unlink()
    done = box.file()
    assert done.returncode == 0 and "Do not file it again" in done.stdout


def test_an_answer_lost_after_the_create_is_found_again(box):
    done = box.file(LINEAR_MODE="lost")
    assert done.returncode == 0 and "Already filed ENG-1 " in done.stdout
    assert len(box.saved["issues"]) == 1


def test_a_field_that_linear_cannot_answer_does_not_hide_the_ticket(box):
    for _ in range(2):
        done = box.file(LINEAR_MODE="partial")
        assert done.returncode == 0 and "Already filed ENG-1 " in done.stdout, done.stderr
        assert "botActor cannot be read" in done.stdout and "Do not file it again" in done.stdout
    assert len(box.saved["issues"]) == 1 and box.saved["kory"] == []
    assert "ENG-1 is in Kory Source too." in box.file().stdout
    [issue] = box.saved["issues"].values()
    assert box.saved["kory"] == [{"linear_issue": issue, "linear_values": []}]


def test_the_line_endings_are_filed_as_they_are(box):
    box.body.write_bytes(b"One\r\nTwo\rThree\n")
    assert box.file().returncode == 0
    [issue] = box.saved["issues"].values()
    assert issue["description"] == "One\r\nTwo\rThree\n"


def test_a_refused_create_is_not_reported_as_filed(box):
    done = box.file(LINEAR_MODE="refuse")
    assert (
        done.returncode == 1 and "Not confirmed as filed: `linear` failed: no answer" in done.stderr
    )
    assert "Filed" not in done.stdout and box.saved["kory"] == []


def updates(box) -> list:
    return [given["input"] for query, given in box.saved["linear"] if "issueUpdate" in query]


@pytest.mark.parametrize(
    ("words", "new", "name"),
    [
        (["--priority", "1"], {"priority": 1}, "priority"),
        (["--priority", "0"], {"priority": 0}, "priority"),
        (["--due-date", "2027-02-01"], {"dueDate": "2027-02-01"}, "due date"),
        (
            ["--priority", "1", "--due-date", "2027-02-01"],
            {"priority": 1, "dueDate": "2027-02-01"},
            "priority and due date",
        ),
        # Only the value that differs is sent.
        (["--priority", "2", "--due-date", "2027-02-01"], {"dueDate": "2027-02-01"}, "due date"),
    ],
)
def test_a_rerun_applies_a_new_priority_or_due_date_to_both(box, words, new, name):
    box.file("--priority", "2", "--due-date", "2027-01-15")
    again = box.file(*words)
    assert again.returncode == 0 and "Already filed ENG-1 " in again.stdout, again.stderr
    assert f"ENG-1 has the new {name} in Linear." in again.stdout
    assert "ENG-1 is in Kory Source too." in again.stdout
    assert updates(box) == [new]
    [issue] = box.saved["issues"].values()
    values = {"priority": 2, "dueDate": "2027-01-15"} | new
    assert {k: issue[k] for k in values} == values
    # Kory Source takes the values given, and no other that Linear holds.
    fields = {"--priority": "priority", "--due-date": "dueDate"}
    given = [field for option, field in fields.items() if option in words]
    assert box.saved["kory"][-1] == {"linear_issue": issue, "linear_values": given}


def test_a_rerun_with_the_same_or_no_values_updates_nothing(box):
    box.file("--priority", "2", "--due-date", "2027-01-15")
    for words in (["--priority", "2", "--due-date", "2027-01-15"], ["--priority", "2"], []):
        again = box.file(*words)
        assert again.returncode == 0 and "has the new" not in again.stdout
    assert updates(box) == []
    [issue] = box.saved["issues"].values()
    assert (issue["priority"], issue["dueDate"]) == (2, "2027-01-15")


def test_a_failed_update_says_the_ticket_keeps_its_old_value(box):
    box.file("--priority", "2")
    stored = len(box.saved["kory"])
    again = box.file("--priority", "1", LINEAR_MODE="refuse")
    assert again.returncode == 1 and "ENG-1 keeps its old priority: " in again.stderr
    assert "no answer" in again.stderr and "has the new" not in again.stdout
    assert len(box.saved["kory"]) == stored and len(box.saved["issues"]) == 1


def test_an_update_whose_answer_is_lost_is_found_again(box):
    box.file("--priority", "2")
    again = box.file("--priority", "1", LINEAR_MODE="lost")
    assert again.returncode == 0 and "ENG-1 has the new priority in Linear." in again.stdout
    assert box.saved["kory"][-1]["linear_issue"]["priority"] == 1


def test_a_ticket_that_another_run_files_first_gets_the_values_too(box):
    """Both runs look before either files. The second create is refused as a duplicate."""
    box.file("--priority", "2")
    box.mark()
    done = box.file("--priority", "1", "--due-date", "2027-02-01", LINEAR_MODE="race")
    assert done.returncode == 0 and "ENG-1 has the new priority and due date" in done.stdout
    assert updates(box) == [{"priority": 1, "dueDate": "2027-02-01"}]
    assert len(box.saved["issues"]) == 1
    copied = box.saved["kory"][-1]["linear_issue"]
    assert (copied["priority"], copied["dueDate"]) == (1, "2027-02-01")


def test_a_create_that_linear_does_not_confirm_is_not_stored(box):
    done = box.file(LINEAR_MODE="unsuccessful")
    assert done.returncode == 1 and "Not confirmed as filed" in done.stderr
    assert box.saved["kory"] == [] and box.saved["issues"] == {}


def test_a_rerun_says_when_kory_source_is_behind(box):
    box.file("--priority", "2")
    down = box.file("--priority", "1", KORY_MODE="down")
    assert down.returncode == 0 and "did not confirm the new priority" in down.stdout
    assert "The Linear sync brings ENG-1 level" in down.stdout
    # It answered, but did not take the values.
    behind = box.file("--priority", "3", "--due-date", "2027-02-01", KORY_MODE="behind")
    assert behind.returncode == 0
    assert "Kory Source still has the old priority and due date of ENG-1." in behind.stdout


def test_another_text_or_parent_is_another_ticket(box):
    box.file()
    box.file(title="Add another report")
    box.file("--parent", "ENG-1")
    box.file("--project", "Two")
    assert len(box.saved["issues"]) == 4


def test_the_same_words_as_code_are_another_ticket(box):
    for body in ("Run it.", "    Run it.", "Run it.\n"):
        box.body.write_text(body)
        assert "Filed ENG-" in box.file().stdout and "Already filed" in box.file().stdout
    assert len(box.saved["issues"]) == 3


def test_an_epic_is_refused_because_it_would_have_no_children(box):
    for title in ("EPIC", "Epic: Reports", " [epic] Reports", "EPIC \u2014 Reports"):
        done = box.file(title=title)
        assert done.returncode == 2 and "child tickets" in done.stderr, title
    assert box.saved["linear"] == []
    assert box.file(title="Epicenter map").returncode == 0


def test_an_unknown_project_or_option_files_nothing(box):
    assert "no project named Other" in box.file("--project", "Other").stderr
    parents = (["--parent", "a1b2-uuid"], ["--parent", ""])
    for words in (["--title", "x"], ["--label", "x"], ["extra"], *parents):
        assert box.file(*words).returncode == 2
    assert box.saved["issues"] == {}


def module(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def test_the_shared_check_knows_every_option():
    text = (ROOT / ".agents/hooks/kory-source/text_checks.py").read_text()
    known = set(re.findall(r'"(--[\w-]+)"', text.split("_FILER_OPTIONS = ")[1].split("}")[0]))
    actions = [a for a in module(SCRIPT).options()._actions if a.dest != "help"]
    assert known == {name for action in actions for name in action.option_strings}
    assert all(action.nargs is None for action in actions)


def test_it_asks_linear_for_what_the_import_reads():
    linear = pytest.importorskip("mira.registry.linear")
    asked = " ".join(module(SCRIPT).ISSUE.split())
    assert asked in " ".join(linear.ISSUES_QUERY.split())


def test_its_requests_are_valid_for_linear():
    graphql = pytest.importorskip("graphql")
    with gzip.open(ROOT / "tests/fixtures/linear_schema.graphql.gz", "rt", encoding="utf-8") as fh:
        schema = graphql.build_schema(fh.read())
    script = module(SCRIPT)
    for query in (
        script.CONTEXT,
        script.PARENT,
        script.FILED,
        script.WHOLE,
        script.CREATE,
        script.UPDATE,
    ):
        assert graphql.validate(schema, graphql.parse(query)) == []


def test_its_create_input_is_valid_for_linear(box):
    pytest.importorskip("graphql")
    from graphql import build_schema, parse
    from graphql.execution.values import get_variable_values

    box.file("--parent", "ENG-9", "--priority", "2", "--due-date", "2027-01-15")
    box.file("--parent", "ENG-9", "--priority", "1", "--due-date", "2027-02-01")
    assert len(updates(box)) == 1
    with gzip.open(ROOT / "tests/fixtures/linear_schema.graphql.gz", "rt", encoding="utf-8") as fh:
        schema = build_schema(fh.read())
    for query, given in box.saved["linear"]:
        definitions = parse(query).definitions[0].variable_definitions
        assert not isinstance(get_variable_values(schema, definitions, given), list)


def test_it_can_be_run_by_its_path():
    assert os.access(SCRIPT, os.X_OK)
