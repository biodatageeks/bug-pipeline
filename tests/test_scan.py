from datetime import UTC, datetime, timedelta

import pytest

from bugpipe.config import Config
from bugpipe.github import OpenIssue
from bugpipe.limits import Entry
from bugpipe.scan import check, due, undecided

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=10)
SECOND = timedelta(seconds=1)
CONFIG = Config(approvers=(), per_reporter_per_day=3, total_per_day=15, repos={})


def ago(**age):
    return NOW - timedelta(**age)


def issue(number=7, author="alice", arrived=ago(days=1), labels=(), repo="formats"):
    return OpenIssue(repo, number, author, arrived, frozenset(labels))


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
    assert reason(*failures, entry("waiting", hours=7)) is None
    assert reason(*failures, labels=["needs-info"], reply=NOW) is None
    # A run that worked in between starts the count again.
    assert reason(*failures, entry("done", days=2, hours=1)) == UNFINISHED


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
