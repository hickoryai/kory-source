# ruff: noqa: F811
"""The Work list by map job: the job, placed and group filters, and the job on each ticket.
The company, roles and tickets are made up."""

from __future__ import annotations

import pytest

from mira.registry import Actor, NotFound, RegistryError
from mira.registry import process_map_place as pp
from tests.test_process_map import load, reg, ticket  # noqa: F401

PERSON = Actor("human", "pat@example.com")


def place(reg, work, job, state="placed", **kw):
    return pp.place_work(
        reg.db, reg, work, map_key="acme", job_id=job, state=state,
        reason=kw.pop("reason", ""), actor=kw.pop("actor", PERSON), access=None,
    )  # fmt: skip


def keys(items):
    return [w["ticket"] for w in items]


@pytest.fixture
def mapped(reg):
    for k in ("ACM-1", "ACM-2", "ACM-3", "ACM-4", "ACM-5"):
        ticket(reg, k)
    load(reg)
    return reg


def page(reg, **kw):
    return reg.work_page(limit=50, **kw)[0]


def test_default_page_has_no_job_field_and_status_order_is_unchanged(mapped):
    place(mapped, "ACM-1", "j2")
    before = page(mapped)
    assert all("job" not in w for w in before)
    assert page(mapped, group="status") == before


def test_group_by_job_orders_by_process_then_job_and_puts_unplaced_last(mapped):
    place(mapped, "ACM-1", "j3")  # Support
    place(mapped, "ACM-2", "j2")  # Sales, second job
    place(mapped, "ACM-3", "j1")  # Sales, first job
    items = page(mapped, group="job")
    assert keys(items)[:3] == ["ACM-3", "ACM-2", "ACM-1"]
    assert {w["ticket"] for w in items[3:]} == {"ACM-4", "ACM-5"}
    first = items[0]["job"]
    assert (first["job"], first["process"], first["activity"]) == ("j1", "Sales", "Quote")
    assert items[-1]["job"]["state"] == "unplaced"


def test_job_filter_and_placed_filters(mapped):
    place(mapped, "ACM-1", "j2")
    place(mapped, "ACM-2", "j2", "none")
    place(mapped, "ACM-3", "j2", "suggested", actor=Actor("agent", "bot"), reason="Same step")
    assert keys(page(mapped, job="j2")) == ["ACM-1"]
    assert keys(page(mapped, placed="yes")) == ["ACM-1"]
    assert keys(page(mapped, placed="none")) == ["ACM-2"]
    # A suggestion is still to place; "serves no job" leaves the list.
    assert sorted(keys(page(mapped, placed="no"))) == ["ACM-3", "ACM-4", "ACM-5"]
    suggested = next(w for w in page(mapped, placed="no", group="job") if w["ticket"] == "ACM-3")
    assert suggested["job"]["state"] == "suggested" and suggested["job"]["job"] == "j2"
    assert suggested["job"]["reason"] == "Same step"


def test_to_place_leaves_done_work_out_and_confirm_moves_a_ticket_off_it(mapped):
    place(mapped, "ACM-1", "j2", "suggested", actor=Actor("agent", "bot"), reason="r")
    assert mapped.work_counts(placed="no")["to_place"] == 5
    place(mapped, "ACM-1", "j2")
    assert "ACM-1" not in keys(page(mapped, placed="no"))
    assert mapped.work_counts(placed="no")["to_place"] == 4
    assert mapped.work_counts()["to_place"] == 4


def test_bad_values_are_refused(mapped):
    with pytest.raises(RegistryError):
        page(mapped, placed="maybe")
    with pytest.raises(RegistryError):
        page(mapped, group="size")
    with pytest.raises(NotFound):
        page(mapped, job="nope")
    with pytest.raises(NotFound):
        page(mapped, map_key="other")


def test_without_a_map_the_job_filters_fail_and_counts_stay_zero(reg):
    ticket(reg, "ACM-1")
    assert reg.work_counts()["to_place"] == 0
    assert keys(page(reg, group="job")) == ["ACM-1"]
    with pytest.raises(NotFound):
        page(reg, placed="no")


def test_a_ticket_view_lists_where_it_sits_in_each_map(mapped):
    place(mapped, "ACM-1", "j2")
    work = mapped.work_view("acm-1")["work"]
    assert work["placements"][0]["job"] == "j2"
    other = mapped.work_view("acm-2")["work"]
    assert other["placements"] == [{"map": "acme", "state": "unplaced"}]


def test_a_reader_without_access_sees_no_ticket_in_the_list_or_the_count(mapped):
    from mira.registry.access import DENIED

    mapped.db.execute("UPDATE registry_work SET corpus_id = 'private-corpus'")
    assert page(mapped, placed="no", access=DENIED) == []
    assert mapped.work_counts(placed="no", access=DENIED)["to_place"] == 0


def test_the_to_place_list_carries_each_ticket_s_suggestion_without_group(mapped):
    place(mapped, "ACM-1", "j2", "suggested", actor=Actor("agent", "bot"), reason="Same step")
    rows = page(mapped, placed="no")
    row = next(w for w in rows if w["ticket"] == "ACM-1")
    assert row["job"]["state"] == "suggested" and row["job"]["job"] == "j2"


def test_the_to_place_badge_ignores_the_view_the_list_ignores(mapped):
    assert mapped.work_counts(view="mine", user="nobody")["to_place"] == 5


def test_the_to_place_badge_follows_the_status_filter_but_by_status_does_not(mapped):
    # Every made-up ticket is open and in one status group; asking for another leaves none.
    every = mapped.work_counts(placed="no")
    group = next(g for g, n in every["by_status"].items() if n)
    other = next(g for g in every["by_status"] if g != group)
    assert mapped.work_counts(status=group)["to_place"] == every["to_place"] == 5
    narrowed = mapped.work_counts(status=other)
    assert narrowed["to_place"] == 0
    assert narrowed["by_status"] == every["by_status"]


def test_no_job_work_is_one_run_between_placed_and_not_placed(mapped):
    place(mapped, "ACM-1", "j1")
    place(mapped, "ACM-2", "j1", "none")
    place(mapped, "ACM-3", "j1", "none")
    place(mapped, "ACM-4", "j2", "suggested", actor=Actor("agent", "bot"), reason="r")
    items = page(mapped, group="job")
    states = [w["job"]["state"] for w in items]
    assert states == ["placed", "none", "none", *sorted(states[3:])]
    assert set(states[3:]) == {"suggested", "unplaced"}
    assert items[0]["job"]["process_id"]


def test_jobs_with_equal_sort_order_stay_in_separate_runs(mapped):
    mapped.db.execute("UPDATE map_nodes SET sort_order = 0 WHERE node_kind = 'job'")
    place(mapped, "ACM-1", "j1")
    place(mapped, "ACM-2", "j2")
    place(mapped, "ACM-3", "j1")
    place(mapped, "ACM-4", "j2")
    jobs = [w["job"]["job"] for w in page(mapped, group="job")[:4]]
    assert jobs in (["j1", "j1", "j2", "j2"], ["j2", "j2", "j1", "j1"])
