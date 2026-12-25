"""The Roadmap's write actions, on every database the registry supports.
The people, dates and roadmap are made up."""

from __future__ import annotations

import asyncio
import json

import pytest

from mira.registry import Actor, roadmap_read, roadmap_tools
from mira.registry.access import DENIED
from mira.registry.model import Forbidden, NotFound, RegistryError
from tests.test_roadmap import at, count, files, load, reg, row_id  # noqa: F401

LEADER, SPONSOR, KIM = "sam@example.com", "pat@example.com", "kim@example.com"


def agent(owner: str, session: str = "sess-1") -> Actor:
    return Actor("agent", "agent-1", owner=owner, session=session)


def roadmap_files() -> list[dict]:
    """``kim`` is on the roadmap and owns nothing."""
    payloads = files()
    payloads[1]["people"].append({"id": KIM, "name": "Kim"})
    return payloads


@pytest.fixture
def road(reg):  # noqa: F811
    load(reg, roadmap_files())
    return reg


def call(road, tool: str, who: str | Actor, **args):
    actor = agent(who) if isinstance(who, str) else who
    return roadmap_tools.call_tool(road, tool, {"roadmap": "library", **args}, actor, DENIED)


def packet(road, item: str, who: str = KIM) -> dict:
    return call(road, "get_work_packet", who, item=item)


def part(road, item: str, number: int) -> dict:
    return packet(road, item)["parts"][number - 1]


def edit(road, who: str, item: str, number: int, **content):
    version = part(road, item, number)["version"]
    return call(
        road, "edit_work_packet", who, item=item, part=number, content=content, version=version
    )


def review(road, who: str, item: str, what: str, verdict: str = "approve", **more):
    number = {"requirements": 2, "brief": 3, "setup": 5}[what]
    version = part(road, item, number)["version"]
    return call(
        road,
        "review_work_brief",
        who,
        item=item,
        what=what,
        verdict=verdict,
        version=version,
        **more,
    )


def system(road, who: str, item: str, verdict: str, **more):
    version = part(road, item, 3)["version"]
    return call(road, "review_new_system", who, item=item, verdict=verdict, version=version, **more)


def events(road) -> list[tuple]:
    return road.db.execute(
        "SELECT action, person, agent, session_id, via FROM roadmap_events ORDER BY created_at, id"
    )


@pytest.mark.parametrize(
    ("actor", "message"),
    [
        (agent("stranger@example.com"), "names no person"),
        (agent(""), "names no person"),
        (agent(SPONSOR, session=""), "names no agent session"),
        (Actor("human", "pat", owner=SPONSOR, session="sess-1"), "only an agent token"),
    ],
)
def test_a_change_needs_a_person_of_the_roadmap_and_a_session(road, actor, message):
    with pytest.raises(Forbidden, match=message):
        edit_args = {"item": "cp-cards", "part": 2, "content": {"requirements": ["x"]}}
        version = part(road, "cp-cards", 2)["version"]
        call(road, "edit_work_packet", actor, version=version, **edit_args)
    assert events(road) == []
    assert count(road, "packet_parts") == 0


def test_a_name_in_an_argument_grants_nothing(road):
    version = packet(road, "cp-cards")["version"]
    with pytest.raises(Forbidden, match="leader or the sponsor"):
        call(
            road,
            "set_roadmap_owner",
            KIM,
            kind="item",
            key="cp-cards",
            owner=KIM,
            on_behalf_of=LEADER,
            version=version,
        )


def test_owners_are_set_by_the_leader_or_the_sponsor_and_survive_a_reload(road):
    def owner(who, kind, key, person):
        if kind == "item":
            version = packet(road, key)["version"]
        else:
            listed = call(road, "get_roadmap", KIM)["initiatives"]
            version = next(i["version"] for i in listed if i["key"] == key)
        return call(
            road, "set_roadmap_owner", who, kind=kind, key=key, owner=person, version=version
        )

    with pytest.raises(Forbidden, match="only the leader"):
        owner(SPONSOR, "initiative", "lending", KIM)  # a sponsor cannot replace the sponsor
    assert owner(SPONSOR, "item", "cp-cards", KIM)["changed"]
    assert owner(SPONSOR, "initiative", "shelves", KIM)["changed"]
    assert owner(LEADER, "initiative", "reach", KIM)["changed"]
    with pytest.raises(RegistryError, match="one of the roadmap's people"):
        owner(LEADER, "item", "cp-cards", "stranger@example.com")
    assert ("owner", SPONSOR, "agent-1", "sess-1", "agent") in events(road)

    load(road, roadmap_files())
    assert packet(road, "cp-cards")["item"]["owner"]["id"] == KIM
    assert count(road, "owner_history") == 3


def test_a_date_moves_with_a_reason_and_keeps_the_new_mark(road):
    def move(who, kind, key, day, **more):
        if kind == "item":
            version = packet(road, key)["version"]
        else:
            version = call(road, "get_roadmap_milestone", KIM, milestone=key)["version"]
        args = {"kind": kind, "key": key, "date": day, "version": version, **more}
        return call(road, "move_roadmap_date", who, **args)

    with pytest.raises(RegistryError, match="needs a reason"):
        move(SPONSOR, "item", "cp-weekend", "2031-07-11")
    with pytest.raises(Forbidden):
        move(KIM, "item", "cp-weekend", "2031-07-11", reason="paint")
    with pytest.raises(Forbidden, match="only the leader"):
        move(SPONSOR, "milestone", "M1", "2031-05-23", reason="paint")
    move(SPONSOR, "item", "cp-weekend", "2031-07-11", reason="paint", proposed=False)
    move(LEADER, "milestone", "M1", "2031-05-23", reason="paint")

    load(road, roadmap_files())
    item = packet(road, "cp-weekend")
    assert str(item["item"]["date"]) == "2031-07-11"
    assert not item["item"]["proposed"]
    assert item["history"][0]["reason"] == "paint"
    assert str(call(road, "get_roadmap_milestone", KIM, milestone="M1")["milestone"]["date"]) == (
        "2031-05-23"
    )
    assert count(road, "date_moves") == 2
    assert road.db.execute(
        "SELECT file_proposed FROM roadmap_items WHERE item_key = 'cp-weekend'"
    ) == [(1,)]


def test_a_stale_version_and_hidden_text_are_refused(road):
    stale = part(road, "cp-cards", 2)["version"]
    edit(road, KIM, "cp-cards", 2, requirements=["One"])
    args = {"item": "cp-cards", "part": 2, "content": {"requirements": ["Two"]}}
    with pytest.raises(RegistryError, match="changed since you read it"):
        call(road, "edit_work_packet", KIM, version=stale, **args)
    with pytest.raises(RegistryError, match="would lose the real text"):
        edit(road, KIM, "cp-cards", 2, requirements=["See [hidden]"])
    with pytest.raises(RegistryError, match="content of part 2 takes"):
        edit(road, KIM, "cp-cards", 2, approved_at="2031-01-01")
    with pytest.raises(RegistryError, match="read only"):
        edit_args = {"item": "cp-cards", "part": 6, "content": {"x": 1}, "version": ""}
        call(road, "edit_work_packet", KIM, **edit_args)
    assert part(road, "cp-cards", 2)["content"] == {"requirements": ["One"]}


def test_an_unreadable_or_missing_decision_cannot_be_linked(road):
    version = part(road, "cp-cards", 2)["version"]
    with pytest.raises(NotFound, match="no decision"):
        call(
            road,
            "edit_work_packet",
            KIM,
            item="cp-cards",
            part=2,
            content={"requirements": ["One"]},
            version=version,
            decision_id="dec_000000000000",
        )
    assert events(road) == []


def test_approved_content_is_changed_by_the_owner_side_and_loses_its_approval(road):
    edit(road, KIM, "dl-shelf", 2, requirements=["One list"])
    with pytest.raises(Forbidden):
        review(road, KIM, "dl-shelf", "requirements")
    review(road, SPONSOR, "dl-shelf", "requirements")
    assert part(road, "dl-shelf", 2)["status"] == "ready"
    with pytest.raises(Forbidden, match="once it is approved"):
        edit(road, KIM, "dl-shelf", 2, requirements=["Two lists"])
    edit(road, SPONSOR, "dl-shelf", 2, requirements=["Two lists"])
    content = part(road, "dl-shelf", 2)["content"]
    assert content == {"requirements": ["Two lists"]}

    edit(road, KIM, "dl-shelf", 5, repository="example/widget")
    review(road, LEADER, "dl-shelf", "setup")
    assert part(road, "dl-shelf", 5)["status"] == "ready"

    edit(road, KIM, "dl-shelf", 3, result="One shelf list")
    with pytest.raises(Forbidden):
        review(road, KIM, "dl-shelf", "brief")
    review(road, SPONSOR, "dl-shelf", "brief")
    assert packet(road, "dl-shelf")["item"]["brief"] == "approved"
    with pytest.raises(Forbidden):
        edit(road, KIM, "dl-shelf", 4, lives_at="A new tab")
    edit(road, SPONSOR, "dl-shelf", 4, lives_at="A new tab")
    assert packet(road, "dl-shelf")["item"]["brief"] == "waiting"


def test_a_sent_back_brief_reads_as_no_brief_with_its_note(road):
    edit(road, KIM, "dl-shelf", 3, result="One shelf list")
    with pytest.raises(RegistryError, match="note is required"):
        review(road, SPONSOR, "dl-shelf", "brief", "send_back")
    review(road, SPONSOR, "dl-shelf", "brief", "send_back", note="Name the branches")
    found = packet(road, "dl-shelf")
    assert found["item"]["brief"] == "none"
    assert found["parts"][2]["content"]["note"] == "Name the branches"
    with pytest.raises(RegistryError, match="edited first"):
        review(road, SPONSOR, "dl-shelf", "brief")
    edit(road, KIM, "dl-shelf", 3, journey="A reader asks at the desk")
    found = packet(road, "dl-shelf")
    assert (found["item"]["brief"], found["parts"][2]["content"]["note"]) == ("waiting", "")


def test_only_the_leader_settles_a_proposed_new_system(road):
    edit(road, KIM, "dl-shelf", 4, proposes="a second catalogue")
    assert packet(road, "dl-shelf")["item"]["brief"] == "new_system"
    with pytest.raises(RegistryError, match="leader must first approve"):
        review(road, SPONSOR, "dl-shelf", "brief")
    with pytest.raises(Forbidden, match="only the leader"):
        system(road, SPONSOR, "dl-shelf", "approve")
    # Nobody else can drop it, even after the brief was sent back.
    review(road, SPONSOR, "dl-shelf", "brief", "send_back", note="Why a second one?")
    with pytest.raises(Forbidden, match="only the leader may drop"):
        edit(road, SPONSOR, "dl-shelf", 4, proposes="")
    edit(road, KIM, "dl-shelf", 4, builds_on="The catalogue")
    system(road, LEADER, "dl-shelf", "approve")
    content = part(road, "dl-shelf", 4)["content"]
    assert content["system_approved_by"]["id"] == LEADER
    assert packet(road, "dl-shelf")["item"]["brief"] == "waiting"
    review(road, SPONSOR, "dl-shelf", "brief")
    # Other edits keep the leader's approval; a different proposal does not.
    edit(road, SPONSOR, "dl-shelf", 3, result="One list")
    assert packet(road, "dl-shelf")["item"]["brief"] == "waiting"
    edit(road, SPONSOR, "dl-shelf", 4, proposes="a third catalogue")
    system(road, LEADER, "dl-shelf", "use_existing", note="Use the catalogue")
    found = packet(road, "dl-shelf")
    assert found["item"]["brief"] == "none"
    assert found["parts"][3]["content"]["proposes"] == ""


def test_a_user_test_is_recorded_by_the_named_tester_or_the_owner_side(road):
    def test(who, result="pass"):
        return call(road, "record_user_test", who, item="dl-shelf", result=result)

    with pytest.raises(Forbidden):
        edit(road, KIM, "dl-shelf", 7, tester=KIM)
    with pytest.raises(RegistryError, match="shipped item"):
        test(SPONSOR)
    road.db.execute(
        "UPDATE roadmap_items SET shipped_at = ? WHERE id = ?",
        [at("2031-04-01"), row_id(road, "dl-shelf")],
    )
    with pytest.raises(Forbidden, match="tester named in part 7"):
        test(KIM)
    edit(road, SPONSOR, "dl-shelf", 7, tester=KIM, where="Main branch", script=["Find a book"])
    test(KIM)
    found = packet(road, "dl-shelf")
    assert found["parts"][6]["status"] == "ready"
    assert found["parts"][6]["content"]["tests"][0]["tester"] == KIM
    assert found["parts"][6]["content"]["script"] == ["Find a book"]


def test_a_milestone_decision_records_the_question_it_answers(road):
    def decide(who, result):
        version = call(road, "get_roadmap_milestone", KIM, milestone="M1")["version"]
        args = {"milestone": "M1", "result": result, "version": version}
        return call(road, "record_milestone_decision", who, **args)

    def shown():
        page = call(road, "get_roadmap_milestone", KIM, milestone="M1")
        return page["milestone"]["decision"]["result"]

    with pytest.raises(Forbidden):
        decide(KIM, "Keep them")
    decide(SPONSOR, "Keep them")  # the decision's owner
    assert shown() == "Keep them"
    assert road.db.execute(
        "SELECT decided_question FROM roadmap_milestones WHERE milestone_key = 'M1'"
    ) == [("Keep the paper slips?",)]

    changed = roadmap_files()
    changed[1]["milestones"][0]["decision"]["question"] = "Drop the stamps?"
    load(road, changed)
    assert shown() is None
    # The same answer again, now to the new question: it counts.
    decide(LEADER, "Keep them")
    assert shown() == "Keep them"
    assert road.db.execute(
        "SELECT decided_question, decided_result FROM roadmap_milestones WHERE milestone_key = 'M1'"
    ) == [("Drop the stamps?", "")]
    with pytest.raises(RegistryError, match="no decision"):
        version = call(road, "get_roadmap_milestone", KIM, milestone="M2")["version"]
        args = {"milestone": "M2", "result": "Go", "version": version}
        call(road, "record_milestone_decision", LEADER, **args)


def test_a_measure_set_in_place_stays_until_the_file_changes_it(road):
    def listed():
        rows = call(road, "get_roadmap", KIM)["initiatives"]
        return next(i for i in rows if i["key"] == "desk")

    def measure(who, **more):
        args = {"name": "Waits", "start": 30, "target": 5, "version": listed()["version"]}
        return call(road, "set_roadmap_measure", who, initiative="desk", **args, **more)

    with pytest.raises(Forbidden):
        measure(KIM)
    assert measure(SPONSOR, unit="min")["changed"]
    load(road, roadmap_files())
    assert listed()["measure"]["name"] == "Waits"

    changed = roadmap_files()
    changed[1]["initiatives"][0]["initiatives"][0]["measure"]["target"] = 90
    load(road, changed)
    assert listed()["measure"] == {
        "name": "Visits without a queue",
        "unit": "%",
        "start": 0.0,
        "target": 90.0,
        "source": "Door tally",
    }


def test_a_row_changed_in_place_is_kept_when_the_file_drops_it(road):
    edit(road, KIM, "cp-weekend", 2, requirements=["Two staff"])
    changed = roadmap_files()
    desk = changed[1]["initiatives"][0]["initiatives"][0]
    desk["items"] = [i for i in desk["items"] if i["key"] != "cp-weekend"]
    assert load(road, changed)[1]["kept_items"] == ["cp-weekend"]
    with pytest.raises(NotFound):
        packet(road, "cp-weekend")
    assert (
        roadmap_read.View(road.db, "library", at("2031-04-20")).rm.items.get("cp-weekend") is None
    )


def test_the_tools_are_served_over_mcp(road):
    from mira.registry.mcp import TOOLS, call_tool

    assert {t["name"] for t in TOOLS} >= roadmap_tools.TOOL_NAMES
    found = asyncio.run(call_tool("get_roadmap", {}, agent(KIM)))
    assert [r["key"] for r in found["roadmaps"]] == ["library", "shared"]
    page = asyncio.run(
        call_tool("get_work_packet", {"roadmap": "library", "item": "cp-cards"}, agent(KIM))
    )
    assert page["item"]["key"] == "cp-cards"


def test_a_measure_on_a_row_without_a_file_baseline_survives_a_reload(road):
    road.db.execute("UPDATE roadmap_initiatives SET file_measure_json = ''")
    version = _desk(road)["version"]
    args = {"name": "Waits", "start": 30, "target": 5, "version": version}
    call(road, "set_roadmap_measure", SPONSOR, initiative="desk", **args)
    load(road, roadmap_files())
    assert _desk(road)["measure"]["name"] == "Waits"


def test_a_reload_drops_a_measure_the_initiative_can_no_longer_hold(road):
    bare = roadmap_files()
    del bare[1]["initiatives"][0]["initiatives"][0]["measure"]
    load(road, bare)
    version = _desk(road)["version"]
    args = {"name": "Waits", "start": 30, "target": 5, "version": version}
    call(road, "set_roadmap_measure", SPONSOR, initiative="desk", **args)
    load(road, bare)
    assert _desk(road)["measure"]["name"] == "Waits"
    del bare[1]["initiatives"][0]["initiatives"][0]["ends_on"]
    load(road, bare)
    assert _desk(road)["measure"] is None


def _desk(road) -> dict:
    rows = call(road, "get_roadmap", KIM)["initiatives"]
    return next(i for i in rows if i["key"] == "desk")


def test_text_that_cannot_be_stored_is_refused(road):
    with pytest.raises(RegistryError, match="cannot be stored"):
        edit(road, SPONSOR, "dl-shelf", 3, result="a\x00b")
    assert events(road) == []


def test_an_emptied_brief_cannot_be_approved(road):
    edit(road, SPONSOR, "dl-shelf", 3, result="One list")
    edit(road, SPONSOR, "dl-shelf", 3, result="")
    with pytest.raises(RegistryError, match="no brief to approve"):
        review(road, SPONSOR, "dl-shelf", "brief")


def test_part_1_is_the_owner_sides_once_the_brief_is_approved(road):
    talk = {"role": "Desk lead", "topic": "Which shelves"}
    edit(road, KIM, "dl-shelf", 3, result="One list")
    edit(road, KIM, "dl-shelf", 1, conversations=[talk])
    review(road, SPONSOR, "dl-shelf", "brief")
    with pytest.raises(Forbidden, match="once it is approved"):
        edit(road, KIM, "dl-shelf", 1, conversations=[{**talk, "answer": "Rewritten"}])
    assert edit(road, SPONSOR, "dl-shelf", 1, conversations=[{**talk, "answer": "All"}])["changed"]


@pytest.mark.parametrize("held_on", ["", "2031-12-01"])
def test_writing_back_what_was_read_keeps_a_stored_answer(road, held_on):
    talk = {"role": "Desk lead", "topic": "Which shelves", "answer": "All", "held_on": held_on}
    edit(road, SPONSOR, "dl-shelf", 1, conversations=[talk])
    read = part(road, "dl-shelf", 1)["content"]["conversations"]
    back = json.loads(json.dumps(read, default=str))
    back[0]["held_on"] = "2031-04-01"
    edit(road, SPONSOR, "dl-shelf", 1, conversations=back)
    assert part(road, "dl-shelf", 1)["content"]["conversations"][0]["answer"] == "All"


@pytest.mark.parametrize("who", ["owner", "sponsor", "leader"])
def test_the_owner_side_records_a_result_and_the_named_tester_stays(road, who):
    road.db.execute(
        "UPDATE roadmap_items SET shipped_at = ?, owner = ? WHERE id = ?",
        [at("2031-04-01"), KIM, row_id(road, "dl-shelf")],
    )
    edit(road, SPONSOR, "dl-shelf", 7, tester="lee@example.com", where="Main branch")
    actor = {"owner": KIM, "sponsor": SPONSOR, "leader": LEADER}[who]
    call(road, "record_user_test", actor, item="dl-shelf", result="pass")
    recorded = part(road, "dl-shelf", 7)["content"]["tests"][0]
    assert (recorded["tester"], recorded["recorded_by"]) == ("lee@example.com", actor)


def test_the_item_owner_acts_as_the_owner_side(road):
    road.db.execute(
        "UPDATE roadmap_items SET owner = ? WHERE id = ?", [KIM, row_id(road, "dl-shelf")]
    )
    args = {"kind": "item", "key": "dl-shelf", "date": "2031-06-20", "reason": "scanners"}
    version = packet(road, "dl-shelf")["version"]
    assert call(road, "move_roadmap_date", KIM, version=version, **args)["changed"]


@pytest.mark.parametrize("who", ["owner", "leader"])
def test_the_initiative_owner_and_the_leader_set_its_measure(road, who):
    road.db.execute("UPDATE roadmap_initiatives SET owner = ? WHERE initiative_key = 'desk'", [KIM])
    args = {"name": "Waits", "start": 30, "target": 5, "version": _desk(road)["version"]}
    actor = {"owner": KIM, "leader": LEADER}[who]
    assert call(road, "set_roadmap_measure", actor, initiative="desk", **args)["changed"]
