"""Which issues need a triage now."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from bugpipe.config import Config
from bugpipe.github import OpenIssue
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, failures_in_a_row, may_start

# A run that started longer ago than this will not finish any more.
RUN_TIME = timedelta(hours=6)


REPLIED = "the reporter replied"


class Answer(NamedTuple):
    due: bool
    reason: str


class Found(NamedTuple):
    repo: str
    number: int
    reason: str


def due(
    issues: list[OpenIssue],
    entries: list[Entry],
    replies: Mapping[tuple[str, int], datetime | None],
    since: datetime,
    now: datetime,
    config: Config,
) -> list[Found]:
    """The open issues to triage now, the oldest first, within the limits of the day.

    `replies` has the time of the reporter's newest comment, for the `undecided` issues.
    """
    counted = list(entries)
    found = []
    for issue in sorted(issues, key=lambda i: i.arrived):
        key = (issue.repo, issue.number)
        answer = check(issue, entries_of(entries, *key), replies.get(key), since, now)
        if answer.due and may_start(counted, issue.author, now, config):
            counted.append(Entry(*key, issue.author, now, "started"))
            found.append(Found(*key, answer.reason))
    return found


def undecided(
    issues: list[OpenIssue], entries: list[Entry], now: datetime, config: Config
) -> list[OpenIssue]:
    """The issues that are due only if the reporter replied after the last triage."""
    return [
        i
        for i in issues
        # With a reply at this moment, is the reply the reason?
        if check(i, entries_of(entries, i.repo, i.number), now, now, now).reason == REPLIED
        and may_start(entries, i.author, now, config)
    ]


def entries_of(entries: list[Entry], repo: str, number: int) -> list[Entry]:
    return [e for e in entries if (e.repo, e.number) == (repo, number)]


def check_running(entries: list[Entry], now: datetime) -> Answer:
    """Whether no triage of the issue may still be running. `entries` are those of the issue."""
    if any(e.status == "started" and now - e.at < RUN_TIME for e in entries):
        return Answer(False, "a triage started less than 6 hours ago and is not done")
    return Answer(True, "nothing is running")


def check(
    issue: OpenIssue, entries: list[Entry], reply: datetime | None, since: datetime, now: datetime
) -> Answer:
    """Whether the issue needs a triage, and why or why not, apart from the limits of the day.

    `entries` are those of the issue, and `reply` is the time of the reporter's newest
    comment. An issue that arrived up to `since` is not new.
    """
    if "pipeline:skip" in issue.labels:
        return Answer(False, "the issue has the label pipeline:skip")
    running = check_running(entries, now)
    if not running.due:
        return running
    runs = [e for e in entries if e.status != "waiting"]
    if failures_in_a_row(runs) >= FAILURES_TO_GIVE_UP:
        return Answer(False, f"the last {FAILURES_TO_GIVE_UP} triages failed")
    if len(runs) < len(entries):
        return Answer(True, "it waited for its turn")
    if not runs:
        if issue.arrived > since:
            return Answer(True, "it is new")
        return Answer(False, "the issue is older than TRIAGE_SINCE")
    last = max(runs, key=lambda e: e.at)
    if last.status == "started":
        return Answer(True, "the last triage did not finish")
    if "needs-info" in issue.labels and reply and reply > last.at:
        return Answer(True, REPLIED)
    return Answer(False, "the issue was triaged already")
