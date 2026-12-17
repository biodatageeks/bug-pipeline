from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pytest

from bugpipe.config import load_config
from bugpipe.limits import Entry, Status, failures_in_a_row, may_start

# Not the limits of config/pipeline.toml, which a maintainer may change at any time.
CONFIG = replace(
    load_config(Path("config/pipeline.toml")), per_reporter_per_day=3, total_per_day=15
)
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def entry(reporter="alice", hour=1, status="started", at=None, number=1):
    at = at or NOW.replace(hour=hour)
    return Entry("polars-bio", number, reporter, at, status)


def test_fourth_report_of_the_day_waits():
    day = [entry("alice", hour=h) for h in (1, 2, 3)]
    assert not may_start(day, "alice", NOW, CONFIG)
    assert may_start(day, "bob", NOW, CONFIG)


def test_third_report_of_the_day_starts():
    assert may_start([entry(hour=h) for h in (1, 2)], "alice", NOW, CONFIG)


def test_sixteenth_run_of_the_day_waits():
    assert not may_start([entry(f"u{i}") for i in range(15)], "new", NOW, CONFIG)


def test_fifteenth_run_of_the_day_starts():
    assert may_start([entry(f"u{i}") for i in range(14)], "new", NOW, CONFIG)


def test_done_counts():
    day = [entry(status="done") for _ in range(3)]
    assert not may_start(day, "alice", NOW, CONFIG)


def test_waiting_does_not_count():
    day = [entry(status="waiting") for _ in range(20)]
    assert may_start(day, "alice", NOW, CONFIG)


def test_repeated_runs_of_one_issue_all_count():
    day = [entry(number=7, hour=h, status="done") for h in (1, 2, 3)]
    assert not may_start(day, "alice", NOW, CONFIG)


def test_yesterday_does_not_count():
    midnight = NOW.replace(hour=0)
    late = [entry(at=midnight - timedelta(microseconds=1)) for _ in range(20)]
    assert may_start(late, "alice", NOW, CONFIG)
    assert not may_start([entry(at=midnight)] * 3, "alice", NOW, CONFIG)


def test_the_day_is_the_utc_day():
    # 00:30 on the 18th in Warsaw is still the 17th in UTC.
    warsaw = datetime(2026, 12, 18, 0, 30, tzinfo=timezone(timedelta(hours=1)))
    day = [entry(hour=h) for h in (1, 2, 3)]
    assert not may_start(day, "alice", warsaw, CONFIG)


def test_approvers_are_not_exempt():
    assert not may_start([entry("mwiewior")] * 3, "mwiewior", NOW, CONFIG)


def test_times_without_a_zone_are_refused():
    naive = datetime(2026, 12, 17, 12, 0)
    with pytest.raises(ValueError, match="time zone"):
        entry(at=naive)
    with pytest.raises(ValueError, match="time zone"):
        may_start([], "alice", naive, CONFIG)


def test_failures_in_a_row():
    def count(*statuses):
        day = [entry(status=status, hour=hour) for hour, status in enumerate(statuses)]
        return failures_in_a_row(reversed(day))

    assert count() == 0
    assert count("started", "started") == 2
    assert count("started", "done", "started", "waiting") == 1
    assert count("started", "done") == 0


def test_how_each_status_changes_the_count():
    def count(status):
        day = [entry(status="failed", hour=1), entry(status="started", hour=2)]
        return failures_in_a_row([*day, entry(status=status, hour=3)])

    assert {s: count(s) for s in get_args(Status)} == {
        "started": 3,
        "failed": 3,
        "blocked": 2,
        "waiting": 2,
        "done": 0,
        "fixed": 0,
        "skipped": 0,
    }


@pytest.mark.parametrize("status", ["blocked", "failed", "skipped", "fixed"])
def test_every_run_counts_for_the_limits_of_the_day(status):
    assert not may_start([entry(status=status)] * 3, "alice", NOW, CONFIG)
