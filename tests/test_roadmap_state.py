"""The Roadmap's state function and verdicts: every rule and edge, on made-up data."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from mira.registry import roadmap_state as rs

TODAY = date(2030, 6, 10)
TALK = rs.Conversation(role="lead", planned_on=date(2030, 1, 2), held_on=date(2030, 1, 2))
READY_PLAN = {
    "conversations": [TALK],
    "requirements": {"requirements": ["it works"], "approved_at": "2030-01-03"},
    "setup": {"ready_at": "2030-01-04"},
}
APPROVED = rs.Brief(status="approved", drafted_on=date(2030, 1, 3), approved_on=date(2030, 1, 5))


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def item(key="a", due=date(2030, 12, 1), **kw) -> rs.Item:
    kw.setdefault("initiative", "i")
    return rs.Item(key=key, title=key.upper(), plan_on=due, due_on=due, **kw)


def used(shipped=40, seen=1, met=True, passed=True, **kw) -> rs.Item:
    return item(
        shipped_on=ago(shipped),
        proofs=[rs.Proof(ago(seen), met)],
        tests=[rs.UserTest(ago(shipped), passed)],
        **kw,
    )


def measure(value: float | None, start=0.0, target=100.0) -> rs.Measure:
    values = () if value is None else ((ago(5), value),)
    return rs.Measure(name="m", start=start, target=target, unit="%", values=values)


def initiative(key="i", **kw) -> rs.Initiative:
    kw.setdefault("owner", "pat")
    kw.setdefault("starts_on", date(2030, 1, 1))
    kw.setdefault("ends_on", date(2030, 12, 31))
    return rs.Initiative(key=key, name=key.title(), **kw)


def roadmap(*items, initiatives=None, today=TODAY, **kw) -> rs.Roadmap:
    return rs.Roadmap(today=today, items=items, initiatives=initiatives or [initiative()], **kw)


@pytest.mark.parametrize(
    ("made", "state"),
    [
        (item(), "to_come"),
        (item(in_flight=True), "to_come"),  # no approved brief, no Building
        (item(brief=APPROVED), "briefed"),
        (item(brief=APPROVED, in_flight=True), "briefed"),  # parts 1 to 5 not Ready
        (item(brief=APPROVED, **READY_PLAN), "briefed"),  # no work in flight
        (item(brief=APPROVED, in_flight=True, **READY_PLAN), "building"),
        (item(shipped_on=ago(3)), "shipped"),
        (item(shipped_on=TODAY + timedelta(days=1)), "to_come"),  # a future fact
        (used(), "in_use"),
        (used(passed=False), "shipped"),  # part 7 must pass before In use
        (used(met=False), "shipped"),  # usage below the level
        (used(seen=30), "in_use"),
        (used(seen=31), "shipped"),
    ],
)
def test_state_rules(made, state):
    assert roadmap(made).state("a").state == state


@pytest.mark.parametrize("missing", ["conversations", "requirements", "setup"])
def test_building_needs_each_planning_part(missing):
    plan = {k: v for k, v in READY_PLAN.items() if k != missing}
    made = item(brief=APPROVED, in_flight=True, **plan)
    assert roadmap(made).state("a").state == "briefed"


def test_stale_proof_falls_back_and_says_how_old():
    z = roadmap(used(seen=45)).state("a")
    assert (z.state, z.stale, z.unused_days, z.last_seen) == ("shipped", True, 45, ago(45))


@pytest.mark.parametrize(("value", "state"), [(100, "met"), (99, "in_use"), (None, "in_use")])
def test_met_is_in_use_with_the_measure_at_target(value, state):
    made = roadmap(used(), initiatives=[initiative(measure=measure(value))])
    assert made.state("a").state == state


@pytest.mark.parametrize(
    ("made", "late"),
    [
        (item(due=TODAY), 0),
        (item(due=ago(1)), 1),
        (item(due=ago(9), brief=APPROVED), 9),
        (item(due=ago(9), shipped_on=ago(1)), 0),
    ],
)
def test_late_is_past_the_date_and_not_shipped(made, late):
    assert roadmap(made).state("a").late_days == late


@pytest.mark.parametrize(
    ("made", "linked", "idle"),
    [
        (item(linked=True), True, True),
        (item(linked=True, brief=APPROVED, **READY_PLAN), True, True),  # briefed
        (item(), False, False),  # not linked yet
        (item(due=ago(9)), False, False),
        (item(linked=True, ticket_open=True), True, False),
        (item(linked=True, in_flight=True), True, False),  # under way, brief or not
        (item(linked=True, in_flight=True, brief=APPROVED, **READY_PLAN), True, False),
        (item(linked=True, shipped_on=ago(3)), True, False),
        (used(linked=True), True, False),
        (used(linked=True, seen=45), True, False),  # stale proof is still shipped
        (item(linked=True, due=ago(9)), True, True),  # late and idle
    ],
)
def test_idle_is_linked_work_with_none_open_and_nothing_shipped(made, linked, idle):
    z = roadmap(made).state("a")
    assert (z.linked, z.idle) == (linked, idle)


def test_late_and_its_word_stay_on_an_idle_item():
    z = roadmap(item(linked=True, due=ago(9))).state("a")
    assert (z.state, z.late_days, z.word, z.idle) == ("to_come", 9, "Late", True)


@pytest.mark.parametrize(
    ("items", "word", "fact"),
    [
        ([item(due=ago(15))], "Off track", "1 late, 15 days"),
        ([item(due=ago(14))], "Behind", "1 late, 14 days"),
        ([item(due=ago(3)), item("b", due=ago(1))], "Behind", "2 late, up to 3 days"),
        ([item(due=ago(30), shipped_on=ago(15))], "Behind", "1 unused, 15 days"),
        ([item(due=ago(30), shipped_on=ago(14))], "On track", "all 1 shipped"),
        ([item(due=date(2030, 8, 1))], "Not started", "first due Aug 1"),
        ([item(due=date(2031, 8, 1), proposed=True)], "Not started", "first due Aug 1, 2031?"),
        ([item(shipped_on=ago(1))], "On track", "first due Dec 1"),
        (
            [item(due=ago(30), shipped_on=ago(2)), item("b")],
            "On track",
            "1 of 1 due shipped",
        ),
        ([], "Not started", "no dated steps"),
    ],
)
def test_track_verdict(items, word, fact):
    assert roadmap(*items).track("i").as_dict() == {"word": word, "fact": fact}


def test_a_forecast_past_the_next_milestone_is_off_track():
    ms = rs.Milestone(key="M1", name="One", due_on=date(2030, 6, 20))
    late = item("d", due=ago(2), kind=rs.DELIVERABLE, milestone="M1")
    made = roadmap(late, item("c", due=ago(1)), milestones=[ms])
    assert made.forecast("d") == TODAY + timedelta(days=14)
    assert made.track("i").as_dict() == {"word": "Off track", "fact": "moves M1 to Jun 24"}


def test_every_milestone_on_the_next_date_can_put_track_off():
    day = date(2030, 6, 20)
    milestones = [
        rs.Milestone(key="M1", name="One", due_on=day, order=0),
        rs.Milestone(key="M2", name="Two", due_on=day, order=1),
    ]
    late = item("d", due=ago(2), kind=rs.DELIVERABLE, milestone="M2")
    made = roadmap(late, item("c", due=ago(1)), milestones=milestones)
    assert made.track("i").as_dict() == {"word": "Off track", "fact": "moves M2 to Jun 24"}


def test_forecast_follows_a_slipped_need_by_a_week():
    first = item("a", due=ago(2))
    after = item("b", due=date(2030, 6, 12))
    on_time = item("c", due=date(2030, 7, 1))
    then = item("e", due=date(2030, 7, 2))
    made = roadmap(first, after, on_time, then, needs=[rs.Need("a", "b"), rs.Need("c", "e")])
    assert made.forecast("b") == TODAY + timedelta(days=14 + 7)
    assert made.forecast("e") == date(2030, 7, 2)


@pytest.mark.parametrize(
    ("m", "today", "word", "fact"),
    [
        (None, TODAY, "No measure", "nothing proves the goal"),
        (measure(None), TODAY, "No measure", "no value recorded"),
        (measure(50), date(2029, 12, 31), "Not started", "measured from Jan 1, 2030"),
        (measure(100), TODAY, "Target met", "100% now, target 100%"),
        # 160 of 364 days: 44% expected; 90% of that is 39.6.
        (measure(40), TODAY, "On target", "40% now, 44% expected"),
        (measure(39), TODAY, "Below target", "39% now, 44% expected"),
        # A falling measure uses the same share of the way.
        (measure(6, start=10, target=2), TODAY, "On target", "6% now, 6% expected"),
        (measure(8, start=10, target=2), TODAY, "Below target", "8% now, 6% expected"),
    ],
)
def test_target_verdict(m, today, word, fact):
    made = roadmap(item(), initiatives=[initiative(measure=m)], today=today)
    assert made.target("i").as_dict() == {"word": word, "fact": fact}


def tree() -> list[rs.Initiative]:
    return [
        initiative("top", owner="pat", order=0),
        initiative("mid", parent="top", order=1),
        initiative("one", parent="mid", order=2),
        initiative("two", parent="mid", order=3, measure=measure(1)),
        initiative("three", parent="top", order=4, measure=measure(100)),
    ]


def test_a_parent_shows_its_worst_child_through_every_level():
    made = roadmap(
        item("a", initiative="one", due=ago(20)),
        item("b", initiative="two", due=ago(2)),
        item("c", initiative="three"),
        initiatives=tree(),
    )
    assert made.track("top").as_dict() == {"word": "Off track", "fact": "One, 1 late"}
    assert made.target("top").as_dict() == {"word": "Below target", "fact": "Two"}


def test_several_children_with_the_worst_word_are_counted():
    made = roadmap(
        item("a", initiative="one", due=ago(20)),
        item("b", initiative="two", due=ago(30)),
        item("c", initiative="three"),
        initiatives=tree(),
    )
    assert made.track("top").fact == "Two +1"


def test_a_milestone_counts_use_and_forecasts_from_its_open_deliverables():
    ms = rs.Milestone(key="M1", name="One", due_on=date(2030, 6, 12))
    done = used(key="x", kind=rs.DELIVERABLE, milestone="M1")
    open_ = item("y", due=ago(1), kind=rs.DELIVERABLE, milestone="M1")
    found = roadmap(done, open_, milestones=[ms]).milestone("M1")
    assert (found["in_use"], found["late"]) == (1, 1)
    assert found["forecast"] == TODAY + timedelta(days=14)
    assert found["track"].as_dict() == {
        "word": "Off track",
        "fact": "forecast 12 days past Jun 12",
    }
    assert roadmap(done, milestones=[ms]).milestone("M1")["forecast"] == done.shipped_on
    assert roadmap(milestones=[ms]).milestone("M1")["forecast"] is None


def test_the_chain_is_the_unshipped_path_to_the_latest_deliverable():
    ms = rs.Milestone(key="M1", name="One", due_on=date(2030, 9, 1))
    items = [
        item("a", due=date(2030, 7, 1), kind=rs.DELIVERABLE),
        item("b", due=date(2030, 8, 1), kind=rs.DELIVERABLE, milestone="M1"),
        item("c", due=date(2030, 8, 2), kind=rs.DELIVERABLE, shipped_on=ago(1)),
    ]
    made = roadmap(*items, milestones=[ms], needs=[rs.Need("a", "b"), rs.Need("c", "b")])
    assert made.chain("M1") == ["a", "b"]


def test_date_conflicts_go_once_either_side_ships():
    first, after = item("a", due=date(2030, 9, 1)), item("b", due=date(2030, 8, 1))
    need = [rs.Need("a", "b")]
    assert roadmap(first, after, needs=need).conflicts() == [
        {"item": "b", "text": "due Aug 1, before A"}
    ]
    first.shipped_on = ago(1)
    assert roadmap(first, after, needs=need).conflicts() == []


def test_a_written_conflict_lasts_until_its_day():
    note = [rs.ConflictNote("a", "the scanners arrive later", TODAY)]
    assert roadmap(item(), conflict_notes=note).conflicts()
    later = TODAY + timedelta(days=1)
    assert not roadmap(item(), conflict_notes=note, today=later).conflicts()


def test_the_eight_parts():
    assert roadmap(item()).parts("a") == ["missing"] * 8
    building = item(brief=APPROVED, in_flight=True, **READY_PLAN)
    assert roadmap(building).parts("a") == ["ready"] * 5 + ["waiting", "missing", "missing"]
    assert roadmap(used(brief=APPROVED, **READY_PLAN)).parts("a") == ["ready"] * 8
    drafting = item(
        brief=rs.Brief(status="waiting", builds_on="the list"),
        conversations=[rs.Conversation(role="lead", planned_on=TODAY + timedelta(days=7))],
        requirements={"requirements": ["x"]},
        setup={"repository": "r"},
    )
    assert roadmap(drafting).parts("a")[:5] == ["waiting"] * 5
    shipped = roadmap(item(shipped_on=ago(2))).parts("a")
    assert shipped[5:] == ["ready", "waiting", "waiting"]


def test_needs_you_has_every_row_type_once_in_urgency_order():
    talk = rs.Conversation(role="lead", planned_on=ago(3))
    items = [
        item("late", due=ago(2)),
        item("new", brief=rs.Brief(status="new_system", drafted_on=ago(4), proposes="a page")),
        item("wait", brief=rs.Brief(status="waiting", drafted_on=ago(4))),
        item("first", due=date(2030, 9, 1)),
        item("second", due=date(2030, 8, 1)),
        item("talk", conversations=[talk]),
        item("unused", shipped_on=ago(20)),
        used(key="stale", seen=40),
        item("fresh", shipped_on=ago(2)),
    ]
    made = roadmap(
        *items,
        initiatives=[initiative(owner="")],
        needs=[rs.Need("first", "second")],
        milestones=[
            rs.Milestone(key="M1", name="One", due_on=ago(1), decision_question="Keep it?")
        ],
    )
    rows = made.needs_you()
    assert [r["type"] for r in rows] == [
        "Late",
        "Decision due",
        "Brief to approve",
        "User test to run",
        "Conversation to hold",
        "New system proposed",
        "Conflict",
        "No proof",
        "Stale proof",
        "No owner",
        "No measure",
    ]
    assert rows[1]["age_days"] == 1  # overdue decisions stay


def test_a_decision_shows_from_three_weeks_out_until_recorded():
    def rows(days, result=""):
        ms = rs.Milestone(
            key="M1",
            name="One",
            due_on=TODAY + timedelta(days=days),
            decision_question="Keep it?",
            decision_result=result,
        )
        return [r for r in roadmap(milestones=[ms]).needs_you() if r["type"] == "Decision due"]

    assert rows(21) and not rows(22) and not rows(-1, "yes")


def test_person_filter_and_the_list_before_the_first_day():
    made = roadmap(item("a", due=ago(1)), item("b", due=ago(1), owner="sam"))
    assert [r["item"] for r in made.needs_you("SAM") if r["type"] == "Late"] == ["b"]
    early = roadmap(
        item("d", kind=rs.DELIVERABLE, proposed=True, due=date(2030, 2, 1)),
        initiatives=[initiative(owner="")],
        today=date(2029, 12, 24),
        starts_on=date(2030, 1, 1),
    )
    assert [r["type"] for r in early.needs_you()] == [
        "Owners",
        "Measures",
        "Briefs",
        "Proof",
        "Dates",
        "First due",
    ]


@pytest.mark.parametrize(
    ("made", "text"),
    [
        (item(owner=""), "Assign an owner"),
        (used(owner="pat"), "Nothing: it is in daily use"),
        (used(owner="pat", seen=40), "Find out why staff stopped using it"),
        (used(owner="pat", passed=False), "Send it back to Building. The user test failed."),
        (item(owner="pat", shipped_on=ago(1)), "Run the user test"),
        (item(owner="pat", brief=rs.Brief(status="waiting")), "Approve the brief"),
        (item(owner="pat"), "Nothing: agents are drafting the brief"),
        (item(owner="pat", due=ago(1)), "Finish the brief"),
        (item(owner="pat", brief=APPROVED, due=ago(1)), "Start the build or move the date"),
    ],
)
def test_next_action(made, text):
    bare = initiative(owner="")
    assert roadmap(made, initiatives=[bare]).next_action("a")["text"] == text


# ── rules that need their own edge ────────────────────────────────


@pytest.mark.parametrize(
    ("items", "word", "fact"),
    [
        ([item(due=TODAY)], "On track", "0 of 1 due shipped, 1 due today"),
        (
            [item(due=ago(3), shipped_on=ago(3)), item("b", due=TODAY)],
            "On track",
            "1 of 2 due shipped, 1 due today",
        ),
    ],
)
def test_track_never_counts_an_unshipped_item_as_shipped(items, word, fact):
    assert roadmap(*items).track("i").as_dict() == {"word": word, "fact": fact}


def test_an_initiative_and_its_milestone_forecast_from_the_same_items():
    ms = rs.Milestone(key="M1", name="One", due_on=date(2030, 6, 20))
    step = item("c", due=ago(2), milestone="M1")  # a late checkpoint, forecast Jun 24
    on_time = item("d", due=date(2030, 6, 18), kind=rs.DELIVERABLE, milestone="M1")
    made = roadmap(step, on_time, milestones=[ms])
    assert made.milestone("M1")["forecast"] == date(2030, 6, 18)
    assert made.track("i").word == "Behind"


@pytest.mark.parametrize(
    ("value", "unit", "text"),
    [
        (2_500_000, "", "2500000"),
        (12_000_000.25, "$k", "$12000000.2k"),
        (7.0, "", "7"),
        (-0.04, "", "0"),
    ],
)
def test_amounts_are_fixed_point(value, unit, text):
    assert rs.amount(value, unit) == text


@pytest.mark.parametrize(
    ("proofs", "tests", "detail"),
    [
        ([rs.Proof(ago(2), True)], [], "seen in use Jun 8, user test not run"),
        ([], [rs.UserTest(ago(18), True)], "no use recorded yet"),
        ([], [], "no use recorded and user test not run"),
    ],
)
def test_no_proof_says_what_is_missing(proofs, tests, detail):
    made = roadmap(item(shipped_on=ago(20), proofs=proofs, tests=tests))
    [row] = [r for r in made.needs_you() if r["type"] == "No proof"]
    assert row["detail"] == f"shipped May 21, {detail}"


def test_a_waiting_brief_and_a_failed_test_need_someone_at_once():
    undated = item(
        brief=rs.Brief(status="waiting", drafted_on=ago(1)),
        conversations=[rs.Conversation(role="lead")],
    )
    failed = item("b", shipped_on=ago(1), tests=[rs.UserTest(ago(1), False)])
    rows = {(r["type"], r.get("item")) for r in roadmap(undated, failed).needs_you()}
    assert ("Conversation to hold", "a") in rows
    assert ("No proof", "b") in rows


def test_a_new_system_goes_to_the_leader():
    made = roadmap(
        item(owner="pat", brief=rs.Brief(status="new_system", proposes="a page")), leader="lee"
    )
    [row] = [r for r in made.needs_you() if r["type"] == "New system proposed"]
    assert row["owner"] == "lee"
    assert made.next_action("a")["by"] == "lee"


def test_the_next_checkpoint_is_unshipped_and_may_be_due_today():
    made = roadmap(
        item("a", due=date(2030, 6, 20), shipped_on=ago(1)),
        item("b", due=TODAY),
        item("c", due=date(2030, 7, 1)),
    )
    assert made.next_checkpoint(["a", "b", "c"]) == "b"
    assert made.next_checkpoint(["a"]) is None


def test_the_next_seven_days_and_the_last_seven():
    made = roadmap(
        item("today", due=TODAY),
        item("seventh", due=TODAY + timedelta(days=7)),
        item("eighth", due=TODAY + timedelta(days=8)),
        item("new", due=ago(30), shipped_on=ago(6)),
        item("old", due=ago(30), shipped_on=ago(7)),
    )
    assert made.coming() == ["today", "seventh"]
    assert made.shipped_this_week(["new", "old"]) == ["new"]


def test_unowned_ready_waits_for_nothing():
    made = roadmap(
        item("a"),
        item("b"),
        item("c", shipped_on=ago(1)),
        initiatives=[initiative(owner="")],
        needs=[rs.Need("a", "b")],
    )
    assert made.unowned_ready() == ["a"]


def test_a_middle_initiative_with_no_owner_gets_a_row():
    initiatives = [
        initiative("top", order=0),
        initiative("mid", parent="top", owner="", order=1),
        initiative("leaf", parent="mid", order=2),
    ]
    rows = roadmap(initiatives=initiatives).needs_you()
    assert [(r["initiative"], r["detail"]) for r in rows if r["type"] == "No owner"] == [
        ("mid", "nobody is accountable")
    ]


def test_a_parents_own_late_items_are_not_hidden():
    initiatives = [initiative("top"), initiative("leaf", parent="top", order=1)]
    made = roadmap(
        item("own", initiative="top", due=ago(20)),
        item("fine", initiative="leaf"),
        initiatives=initiatives,
    )
    assert made.track("top").as_dict() == {"word": "Off track", "fact": "Top, 1 late"}
    assert made.counted("top") == ["own", "fine"]


def test_a_parent_says_how_many_initiatives_share_its_word():
    made = roadmap(
        item("a", initiative="one", due=ago(1), shipped_on=ago(1)),
        item("b", initiative="two"),
        initiatives=[
            initiative("top", order=0),
            initiative("one", parent="top", order=1),
            initiative("two", parent="top", order=2),
        ],
    )
    assert made.track("top").as_dict() == {"word": "On track", "fact": "1 of 2 sub initiatives"}


def test_facts_dated_after_today_are_ignored():
    later = TODAY + timedelta(days=1)
    for part, value in (
        ("requirements", {"requirements": ["x"], "approved_at": later.isoformat()}),
        ("setup", {"ready_at": later.isoformat()}),
    ):
        plan = READY_PLAN | {part: value}
        made = roadmap(item(brief=APPROVED, in_flight=True, **plan))
        assert made.state("a").state == "briefed", part
    unapproved = rs.Brief(status="waiting", approved_on=later)
    assert roadmap(item(brief=unapproved)).state("a").state == "to_come"
    proof = item(
        shipped_on=ago(3), proofs=[rs.Proof(later, True)], tests=[rs.UserTest(ago(1), True)]
    )
    assert roadmap(proof).state("a").state == "shipped"
    ahead = rs.Measure(name="m", start=0, target=100, values=((later, 100.0),))
    made = roadmap(item(), initiatives=[initiative(measure=ahead)])
    assert made.target("i").fact == "no value recorded"


def test_the_latest_user_test_counts():
    tests = [rs.UserTest(ago(1), False), rs.UserTest(ago(9), True)]
    made = roadmap(item(shipped_on=ago(10), proofs=[rs.Proof(ago(1), True)], tests=tests))
    assert made.state("a").test == "fail"


@pytest.mark.parametrize(
    ("tests", "verdict"),
    [
        (
            [rs.UserTest(ago(1), False, tested_at=1.0), rs.UserTest(ago(1), True, tested_at=2.0)],
            "pass",
        ),
        (
            [rs.UserTest(ago(1), True, tested_at=1.0), rs.UserTest(ago(1), False, tested_at=2.0)],
            "fail",
        ),
        ([rs.UserTest(ago(1), False), rs.UserTest(ago(1), True)], "fail"),
    ],
)
def test_same_day_user_tests_have_one_order(tests, verdict):
    for listed in (tests, tests[::-1]):
        assert roadmap(item(shipped_on=ago(10), tests=listed)).state("a").test == verdict


def test_an_equal_date_is_not_past():
    day = date(2030, 8, 1)
    pair = (item("a", due=day), item("b", due=day))
    made = roadmap(*pair, needs=[rs.Need("a", "b")])
    assert made.conflicts() == []
    assert made.forecast("b") == day  # the need has not slipped: no extra week
    ms = rs.Milestone(key="M1", name="One", due_on=day)
    made = roadmap(item("d", due=day, kind=rs.DELIVERABLE, milestone="M1"), milestones=[ms])
    assert made.track("i").word == "Not started"
    assert made.milestone("M1")["track"].word == "Not started"


@pytest.mark.parametrize(("days", "behind"), [(6, False), (14, False), (15, True)])
def test_unused_starts_after_fourteen_days(days, behind):
    made = roadmap(item(due=ago(30), shipped_on=ago(days)))
    assert (made.track("i").word == "Behind") is behind
    assert any(r["type"] == "No proof" for r in made.needs_you()) is behind


def test_the_chain_stays_fast_when_needs_fan_in():
    ms = rs.Milestone(key="M1", name="One", due_on=date(2030, 9, 1))
    items, needs = [], []
    for n in range(40):
        for side in "ab":
            items.append(item(f"{side}{n}", kind=rs.DELIVERABLE, milestone="M1"))
            if n:
                needs += [rs.Need(f"{below}{n - 1}", f"{side}{n}") for below in "ab"]
    assert len(roadmap(*items, milestones=[ms], needs=needs).chain("M1")) == 40


@pytest.mark.parametrize("status", ["waiting", "new_system", ""])
def test_a_shipped_item_gets_no_planning_row(status):
    made = item(
        shipped_on=ago(1),
        brief=rs.Brief(status=status, drafted_on=ago(4)),
        conversations=[rs.Conversation(role="lead", planned_on=ago(3))],
    )
    kinds = [r["type"] for r in roadmap(made).needs_you() if r.get("item")]
    assert kinds == ["User test to run"]


def test_a_shipped_item_gets_no_planning_row_before_the_start():
    shipped = item(kind=rs.DELIVERABLE, shipped_on=ago(1), proposed=True)
    made = roadmap(shipped, starts_on=date(2031, 1, 1), initiatives=[initiative()])
    kinds = {r["type"] for r in made.needs_you()}
    assert not kinds & {"Briefs", "Proof", "Dates", "First due"}


@pytest.mark.parametrize("today", [date(2030, 6, 10), date(2030, 6, 11), date(2030, 6, 30)])
def test_track_does_not_improve_once_a_missed_milestone_passes(today):
    stones = [
        rs.Milestone(key="M1", name="One", due_on=date(2030, 6, 10)),
        rs.Milestone(key="M2", name="Two", due_on=date(2030, 9, 1)),
    ]
    missed = item("d", due=date(2030, 6, 5), kind=rs.DELIVERABLE, milestone="M1")
    made = roadmap(missed, today=today, milestones=stones)
    assert made.track("i").word == "Off track"
    assert made.track("i").fact.startswith(("moves M1", "1 late"))


@pytest.mark.parametrize(
    ("initiatives", "titles"),
    [
        ([initiative("solo", owner="")], ["Name a sponsor for 1 initiative"]),
        (
            [initiative("top"), initiative("low", parent="top", owner="")],
            ["Assign an owner to 1 sub initiative"],
        ),
    ],
)
def test_an_unowned_entry_is_counted_at_its_own_level(initiatives, titles):
    rows = roadmap(initiatives=initiatives, starts_on=date(2030, 7, 1)).needs_you()
    assert [r["title"] for r in rows if r["type"] == "Owners"] == titles
