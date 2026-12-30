"""Review metrics aggregate through the dashboard route with an isolated event store."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest


@pytest.fixture
def timeseries_events(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", ":memory:")
    monkeypatch.setenv("ADMIN_PASSWORD", "offline-test-only")
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    from mira.dashboard.routers import core

    monkeypatch.setattr(core, "_review_repos", lambda: {("github", "example", "app")})

    monkeypatch.setattr(core, "_review_repos", lambda: {("github", "example", "app")})

    def load(dates):
        store = core.IndexStore.open("example", "app")
        for dt in dates:
            event = store.record_review(
                1,
                "Review",
                "",
                1,
                0,
                1,
                lines_changed=10,
                tokens_used=100,
                created_at=dt.timestamp(),
            )
            store.add_review_comments(event.id, 1, "", [{"category": "correctness"}])
        store.close()
        return core.get_timeseries

    return load


@pytest.mark.parametrize(
    "dates, expected",
    [
        ([(2024, 12, 30), (2025, 1, 1)], "2025-W01"),
        ([(2020, 12, 31), (2021, 1, 1)], "2020-W53"),
        ([(2018, 12, 31), (2019, 1, 1)], "2019-W01"),
    ],
)
def test_iso_week_spans_calendar_year(timeseries_events, dates, expected):
    get_timeseries = timeseries_events([datetime(*date, tzinfo=UTC) for date in dates])

    points = get_timeseries("week")

    assert len(points) == 1
    assert points[0].model_dump() == {
        "date": expected,
        "avg_review_ms": 0,
        "avg_wait_ms": None,
        "p95_review_ms": None,
        "p95_wait_ms": None,
        "reviews": 2,
        "comments": 2,
        "blockers": 0,
        "warnings": 2,
        "suggestions": 0,
        "lines_changed": 20,
        "tokens_used": 200,
        "categories": {"correctness": 2},
    }


def test_distinct_iso_weeks_remain_separate(timeseries_events):
    get_timeseries = timeseries_events(
        [datetime(2025, 1, 8, tzinfo=UTC), datetime(2025, 1, 2, tzinfo=UTC)]
    )

    points = get_timeseries("week")

    assert [(p.date, p.reviews) for p in points] == [("2025-W01", 1), ("2025-W02", 1)]


@pytest.mark.parametrize(
    "period, expected",
    [
        ("day", ["2024-12-30", "2025-01-01"]),
        ("month", ["2024-12", "2025-01"]),
    ],
)
def test_day_and_month_keys_are_unchanged(timeseries_events, period, expected):
    get_timeseries = timeseries_events(
        [datetime(2024, 12, 30, tzinfo=UTC), datetime(2025, 1, 1, tzinfo=UTC)]
    )

    points = get_timeseries(period)

    assert [p.date for p in points] == expected
    assert [p.reviews for p in points] == [1, 1]


def test_empty_event_store(timeseries_events):
    get_timeseries = timeseries_events([])

    assert get_timeseries("week") == []


@pytest.mark.parametrize(
    ("zone", "first", "next_day", "hours"),
    [
        ("America/Denver", (2025, 3, 9), (2025, 3, 10), 23),
        ("America/Denver", (2025, 11, 2), (2025, 11, 3), 25),
        ("Asia/Kolkata", (2025, 2, 2), (2025, 2, 3), 24),
    ],
)
def test_local_day(timeseries_events, zone, first, next_day, hours):
    tz = ZoneInfo(zone)
    start = datetime(*first, tzinfo=tz).timestamp()
    end = datetime(*next_day, tzinfo=tz).timestamp()
    assert end - start == hours * 3600
    series = timeseries_events(
        [datetime.fromtimestamp(t, UTC) for t in [start - 1, start, end - 1, end]]
    )
    points = series("day", start, end, zone)
    assert [(p.date, p.reviews) for p in points] == [(datetime(*first).date().isoformat(), 2)]


@pytest.mark.parametrize(
    ("start", "end", "zone"),
    [(0, 0, "UTC"), (2, 1, "UTC"), (0, 1, "bad/zone"), (None, 1, "UTC"), (0, float("inf"), "UTC")],
)
def test_invalid_window(timeseries_events, start, end, zone):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        timeseries_events([])("day", start, end, zone)
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    ("period", "labels"),
    [("week", ["2025-W22", "2025-W23"]), ("month", ["2025-05", "2025-06"])],
)
def test_local_calendar_boundaries_and_empty_buckets(timeseries_events, period, labels):
    zone = ZoneInfo("America/Denver")
    # Saturday evening is already Sunday (and June) in UTC.
    series = timeseries_events([datetime(2025, 6, 1, 2, tzinfo=UTC)])
    points = series(
        period,
        datetime(2025, 5, 31, tzinfo=zone).timestamp(),
        datetime(2025, 6, 3, tzinfo=zone).timestamp(),
        zone.key,
    )
    assert [(point.date, point.reviews) for point in points] == [(labels[0], 1), (labels[1], 0)]


def test_empty_buckets_stop_at_local_today(timeseries_events, monkeypatch):
    from mira.dashboard.routers import core

    series = timeseries_events([])
    monkeypatch.setattr(core.time, "time", lambda: datetime(2026, 1, 2, 2, tzinfo=UTC).timestamp())
    points = series("day", 0, 253402214399, "America/Denver")
    assert points[-1].date == "2026-01-01"
    assert len(points) == (datetime(2026, 1, 1) - datetime(1969, 12, 31)).days + 1


def test_time_zone_directory_is_invalid(timeseries_events):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        timeseries_events([])("day", 1, 500, "America")
    assert error.value.status_code == 422


def test_empty_days_extend_to_last_recorded_sample(timeseries_events, monkeypatch):
    from mira.dashboard.routers import core

    start = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    series = timeseries_events([datetime(2026, 1, 4, tzinfo=UTC)])
    monkeypatch.setattr(core.time, "time", lambda: start)
    assert [p.reviews for p in series("day", start, start + 7 * 86400, "UTC")] == [0, 0, 0, 1]


def test_unreadable_timezone_is_a_server_error(monkeypatch):
    from mira.dashboard import review_dates

    def unreadable(key):
        raise PermissionError(key)

    monkeypatch.setattr(review_dates, "ZoneInfo", unreadable)
    with pytest.raises(PermissionError):
        review_dates.dates(1, 500, "America/Denver")
