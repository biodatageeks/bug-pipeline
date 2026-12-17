from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bugpipe.config import load_config
from bugpipe.github import Build, OpenIssue
from bugpipe.limits import Entry
from bugpipe.scan import check, check_running, check_wheels, due, dropped, stuck, undecided

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=10)
SECOND = timedelta(seconds=1)
CONFIG = replace(
    load_config(Path("config/pipeline.toml")), per_reporter_per_day=3, total_per_day=15
)


def ago(**age):
    return NOW - timedelta(**age)


def issue(number=7, author="alice", arrived=ago(days=1), labels=(), repo="formats", locked=False):
    return OpenIssue(repo, number, author, arrived, frozenset(labels), locked)


def entry(status, number=7, reporter="alice", repo="formats", **age):
    return Entry(repo, number, reporter, ago(**age), status)


def find(issues, entries=(), reply=None):
    return due(issues, list(entries), {("formats", 7): reply}, SINCE, NOW, CONFIG)


def reason(*entries, reply=None, **change):
    """Why the issue is due, or None."""
    found = find([issue(**change)], entries, reply)
    assert [(f.repo, f.number) for f in found] in ([], [("formats", 7)])
    return found[0].reason if found else None


NEW = "it is new"
WAITED = "it waited for its turn"
UNFINISHED = "the last triage did not finish"
REPLIED = "the reporter replied"
REOPENED = "its triage ended without a comment, because it was closed, locked or skipped"


def test_a_new_issue():
    assert reason() == NEW
    assert reason(arrived=SINCE + SECOND) == NEW
    assert reason(arrived=SINCE) is None


def test_an_entry_of_another_issue_does_not_count():
    assert reason(entry("done", number=8, days=1), entry("done", repo="functions", days=1)) == NEW


def test_an_issue_to_leave_alone():
    skip = {"labels": ["pipeline:skip", "needs-info"]}
    assert reason(**skip) is None
    assert reason(entry("waiting", days=1), **skip) is None
    assert reason(entry("started", days=1), **skip) is None
    assert reason(entry("done", days=1), reply=NOW, **skip) is None


def test_a_finished_issue_is_not_taken_again():
    assert reason(entry("done", days=1)) is None
    assert reason(entry("started", days=2), entry("done", days=1)) is None


def test_a_waiting_issue():
    assert reason(entry("waiting", days=1)) == WAITED
    assert reason(entry("waiting", days=40), arrived=ago(days=40)) == WAITED
    assert reason(entry("done", days=2), entry("waiting", days=1)) == WAITED


def test_a_waiting_issue_that_is_closed_or_moved_is_not_in_the_list():
    assert find([], [entry("waiting", days=1)]) == []


def test_an_issue_being_worked_on():
    assert reason(entry("started", hours=5, minutes=59)) is None
    assert reason(entry("started", hours=1), entry("waiting", minutes=30)) is None
    assert reason(entry("started", hours=1), labels=["needs-info"], reply=NOW) is None


def test_a_run_that_never_finished_is_tried_again():
    assert reason(entry("started", hours=6)) == UNFINISHED
    assert reason(entry("started", hours=6), arrived=ago(days=40)) == UNFINISHED
    assert reason(entry("started", hours=7), entry("waiting", hours=6)) == WAITED


def test_three_failures_in_a_row_are_the_end():
    failures = [entry("started", days=n) for n in (3, 1, 2)]
    assert reason(*failures[1:]) == UNFINISHED
    assert reason(*failures) is None
    # Only a person makes such an issue wait, and then it must be picked up.
    assert reason(*failures, entry("waiting", hours=7)) == WAITED
    assert reason(*failures, labels=["needs-info"], reply=NOW) is None
    # A run that worked in between starts the count again.
    assert reason(*failures, entry("done", days=2, hours=1)) == UNFINISHED


@pytest.mark.parametrize("status", ["failed", "blocked"])
def test_a_triage_that_did_not_work_is_tried_again_after_six_hours(status):
    assert reason(entry(status, hours=5, minutes=59), entry("waiting", hours=5)) is None
    assert reason(entry(status, hours=6), entry("waiting", hours=5)) == WAITED
    assert reason(entry(status, hours=6)) == UNFINISHED


def test_only_the_newest_run_makes_an_issue_pause():
    # A person started it again at once, and that worked.
    entries = [entry("failed", hours=2), entry("done", hours=1)]
    assert reason(*entries, reply=ago(minutes=5), labels=["needs-info"]) == REPLIED
    assert reason(entry("blocked", hours=2), entry("skipped", hours=1)) == REOPENED


def test_a_recorded_failure_counts_like_one_without_a_record():
    assert reason(entry("failed", days=3), entry("started", days=2)) == UNFINISHED
    assert reason(entry("failed", days=3), entry("started", days=2), entry("failed", days=1)) is None


def test_a_blocked_triage_is_no_failure():
    blocked = [entry("blocked", hours=6 * n) for n in range(1, 9)]
    assert reason(*blocked) == UNFINISHED
    # It does not start the count again either.
    failures = [entry("failed", days=n) for n in (3, 4, 5)]
    assert reason(*blocked[:1], *failures[1:]) == UNFINISHED
    assert reason(*blocked[:1], *failures) is None


def test_an_issue_that_was_closed_during_its_triage():
    # It is in the list of open issues again.
    assert reason(entry("skipped", hours=1)) == REOPENED
    assert reason(entry("skipped", hours=1), labels=["pipeline:skip"]) is None
    assert reason(entry("failed", days=3), entry("failed", days=2), entry("skipped", hours=1)) == REOPENED
    assert reason(entry("skipped", days=2), entry("done", days=1)) is None


def test_a_locked_issue_is_left_alone():
    for entries in ([], [entry("waiting", days=1)], [entry("started", days=1)]):
        assert reason(*entries, locked=True) is None
    assert "locked" in check(issue(locked=True), [], None, SINCE, NOW).reason


def test_only_a_run_that_may_still_go_on_is_running():
    assert not check_running([entry("started", hours=5)], NOW).due
    for status in ("done", "fixed", "skipped", "failed", "blocked", "waiting"):
        assert check_running([entry(status, minutes=1)], NOW).due


def test_a_reply_that_says_the_latest_release_has_the_bug_too():
    fixed = entry("fixed", days=1)
    human = {"labels": ["needs-human"]}
    assert reason(fixed, reply=ago(hours=1), **human) == REPLIED
    assert reason(fixed, reply=ago(days=2), **human) is None
    assert reason(fixed, **human) is None
    # A maintainer took the label away, or the label is there for another reason.
    assert reason(fixed, reply=ago(hours=1)) is None
    assert reason(entry("done", days=1), reply=ago(hours=1), **human) is None


# --- stuck work ---


def found_stuck(*entries, **change):
    return [(s.repo, s.number, s.since) for s in stuck([issue(**change)], list(entries), NOW)]


def test_an_issue_that_waits_for_claude_for_more_than_a_day_is_stuck():
    row = [entry("blocked", hours=h) for h in (25, 19, 7)]
    assert found_stuck(*row, entry("waiting", hours=6)) == [("formats", 7, ago(hours=25))]
    assert found_stuck(*row[1:], entry("waiting", hours=6)) == []
    assert found_stuck(entry("blocked", hours=24)) == []


def test_only_the_last_row_of_blocked_runs_counts():
    old = entry("blocked", days=9)
    for status in ("done", "fixed", "skipped", "failed"):
        assert found_stuck(old, entry(status, days=8), entry("blocked", hours=7)) == []
        assert found_stuck(old, entry(status, days=8)) == []
    # A run that ended without a record says nothing about Claude.
    assert found_stuck(old, entry("started", days=8)) == [("formats", 7, ago(days=9))]


def test_not_stuck_while_a_triage_is_running():
    assert found_stuck(entry("blocked", hours=30), entry("started", hours=1)) == []


def test_an_issue_that_is_left_alone_is_not_stuck():
    row = [entry("blocked", hours=30)]
    assert found_stuck(*row, labels=["pipeline:skip"]) == []
    assert found_stuck(*row, locked=True) == []
    assert stuck([], row, NOW) == []  # closed


def found_dropped(*entries, **change):
    return [(s.repo, s.number, s.since) for s in dropped([issue(**change)], list(entries), NOW)]


def test_an_issue_that_was_given_up_without_a_word():
    failures = [entry("failed", days=n) for n in (2, 3)]
    for last in ("failed", "started"):
        assert found_dropped(*failures, entry(last, hours=6)) == [("formats", 7, ago(hours=6))]
        # `give-up` may still be on its way.
        assert found_dropped(*failures, entry(last, hours=5)) == []
    assert found_dropped(*failures) == []


def test_an_issue_that_somebody_takes_care_of_is_not_dropped():
    failures = [entry("failed", days=n) for n in (2, 3, 4)]
    assert found_dropped(*failures) != []
    for label in ("needs-human", "pipeline:skip"):
        assert found_dropped(*failures, labels=[label]) == []
    assert found_dropped(*failures, locked=True) == []
    assert found_dropped(*failures, entry("waiting", hours=1)) == []
    assert found_dropped(*failures, entry("done", days=1)) == []


def test_waiting_for_the_limit_of_the_day_is_not_stuck():
    assert found_stuck(entry("waiting", days=3)) == []


def test_a_reply_after_the_last_triage():
    entries = [entry("done", days=1), entry("done", days=3)]
    asked = {"labels": ["needs-info"]}
    assert reason(*entries, reply=ago(hours=1), **asked) == REPLIED
    assert reason(*entries, reply=ago(days=2), **asked) is None
    assert reason(*entries, reply=None, **asked) is None
    assert reason(*entries, reply=ago(hours=1)) is None


def test_needs_info_without_a_triage_is_not_about_our_question():
    assert reason(reply=NOW, labels=["needs-info"], arrived=ago(days=90)) is None


def test_the_reporter_is_over_the_limit():
    today = [entry("done", number=n, hours=n) for n in (1, 2, 3)]
    assert reason(*today[1:]) == NEW
    assert reason(*today) is None
    assert reason(*today, entry("waiting", days=1)) is None
    assert reason(*today, entry("waiting", days=1), author="bob") == WAITED


def test_the_total_is_over_the_limit():
    today = [entry("done", number=n, reporter=f"r{n}", hours=1) for n in range(100, 115)]
    assert reason(*today[1:]) == NEW
    assert reason(*today) is None


def test_the_found_issues_count_for_the_limit():
    many = [issue(number=n, arrived=ago(hours=20 - n)) for n in range(1, 6)]
    other = issue(number=9, author="bob", arrived=ago(hours=1))
    found = [f.number for f in find([other, *reversed(many)])]
    assert found == [1, 2, 3, 9]  # the oldest first


@pytest.mark.parametrize("count, left", [(0, 15), (13, 2)])
def test_the_found_issues_count_for_the_total(count, left):
    today = [entry("done", number=n, reporter=f"r{n}", hours=1) for n in range(100, 100 + count)]
    assert len(find([issue(number=n, author=f"u{n}") for n in range(20)], today)) == left


@pytest.mark.parametrize(
    "entries, change, why",
    [
        ([], {"labels": ["pipeline:skip"]}, "pipeline:skip"),
        ([], {"arrived": SINCE}, "TRIAGE_SINCE"),
        ([entry("started", hours=1)], {}, "6 hours"),
        ([entry("started", days=n) for n in (1, 2, 3)], {}, "3 triages"),
        ([entry("done", days=1)], {}, "triaged already"),
    ],
)
def test_the_reason_why_not(entries, change, why):
    answer = check(issue(**change), entries, None, SINCE, NOW)
    assert not answer.due and why in answer.reason


def test_replies_are_needed_only_when_they_decide():
    asked = issue(labels=["needs-info"])
    skipped = issue(labels=["needs-info", "pipeline:skip"])
    done = entry("done", days=1)

    def needed(one, *entries):
        return undecided([one], list(entries), NOW, CONFIG) == [one]

    assert needed(asked, done)
    assert not needed(asked)
    assert not needed(issue(), done)
    assert not needed(skipped, done)
    assert not needed(asked, done, entry("waiting", hours=1))
    assert not needed(asked, done, entry("started", hours=1))
    assert not needed(asked, *[entry("started", days=n) for n in (1, 2, 3)])
    assert not needed(asked, done, *[entry("done", number=n, hours=1) for n in (1, 2, 3)])


# --- the wheels ---


def build(title="wheels x", running=False, worked=True, started=ago(hours=8), ended=ago(hours=7)):
    return Build(1, title, running, worked, started, ended)


@pytest.mark.parametrize(
    "builds, needed",
    [
        ([], True),
        ([build()], False),
        ([build("wheels y")], True),
        ([build("wheels")], True),
        ([build("wheels y", running=True, worked=False)], False),
        ([build(started=ago(days=5) + SECOND)], False),
        ([build(started=ago(days=5))], True),
        ([build(worked=False, ended=ago(hours=6) + SECOND)], False),
        ([build(worked=False, ended=ago(hours=6))], True),
        ([build("wheels y", worked=False)], True),
        # The newest come first. One that worked counts also after one that failed.
        ([build(worked=False), build()], False),
        ([build(worked=False, ended=ago(hours=1)), build(started=ago(days=6))], False),
        # Triage takes the newest one that worked.
        ([build("wheels y"), build()], True),
        ([build("wheels y", worked=False), build()], False),
        ([build(), build("wheels y")], False),
    ],
)
def test_check_wheels(builds, needed):
    assert check_wheels("wheels x", builds, True, NOW).due == needed


@pytest.mark.parametrize(
    "builds, needed",
    [
        ([build()], True),
        ([build(ended=ago(hours=6))], True),
        ([build(ended=ago(hours=6) + SECOND)], False),
        ([build(worked=False, ended=ago(hours=1)), build()], False),
        ([build("wheels y", running=True), build()], False),
    ],
)
def test_check_wheels_without_the_one_for_upstream(builds, needed):
    assert check_wheels("wheels x", builds, False, NOW).due == needed
