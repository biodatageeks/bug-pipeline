"""Which issues need a triage now, and whether the wheels must be built."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from bugpipe.config import Config
from bugpipe.github import Build, OpenIssue
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, failures_in_a_row, may_start

# A run that started longer ago than this will not finish any more.
RUN_TIME = timedelta(hours=6)
# An issue that waits longer than this for Claude or a wheel needs a person.
STUCK_TIME = timedelta(hours=24)
# Wheels are built again at this age. GitHub keeps them for 7 days.
WHEELS_AGE = timedelta(days=5)
# After a build that did not work, the same commits are left alone for this time.
WHEELS_PAUSE = timedelta(hours=6)

REPLIED = "the reporter replied"
# With one of these labels, the last triage may have asked the reporter for a reply.
ASKING_LABELS = frozenset({"needs-info", "needs-human"})


class Answer(NamedTuple):
    due: bool
    reason: str


class Found(NamedTuple):
    repo: str
    number: int
    reason: str


class Stuck(NamedTuple):
    repo: str
    number: int
    since: datetime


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


def stuck(issues: list[OpenIssue], entries: list[Entry], now: datetime) -> list[Stuck]:
    """The open issues whose runs have all been blocked for too long."""
    found = []
    for issue in issues:
        own = entries_of(entries, issue.repo, issue.number)
        # A run that is going on may be the first one that works again.
        if _left_alone(issue) or not check_running(own, now).due:
            continue
        since = None
        for e in sorted(own, key=lambda e: e.at, reverse=True):
            if e.status == "blocked":
                since = e.at
            elif e.status not in ("started", "waiting"):  # these two say nothing about Claude
                break
        if since and now - since > STUCK_TIME:
            found.append(Stuck(issue.repo, issue.number, since))
    return found


def dropped(issues: list[OpenIssue], entries: list[Entry], now: datetime) -> list[Stuck]:
    """The open issues that were given up, but have no label that says so.

    `give-up` sets the label a few minutes after the last run, or not at all if it failed.
    """
    found = []
    for issue in issues:
        own = entries_of(entries, issue.repo, issue.number)
        if _left_alone(issue) or "needs-human" in issue.labels:
            continue
        if failures_in_a_row(own) < FAILURES_TO_GIVE_UP or any(e.status == "waiting" for e in own):
            continue
        last = max(e.at for e in own)
        if now - last >= RUN_TIME:
            found.append(Stuck(issue.repo, issue.number, last))
    return found


def _left_alone(issue: OpenIssue) -> str | None:
    if "pipeline:skip" in issue.labels:
        return "the issue has the label pipeline:skip"
    if issue.is_locked:
        return "the issue is locked"
    return None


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
    if reason := _left_alone(issue):
        return Answer(False, reason)
    running = check_running(entries, now)
    if not running.due:
        return running
    runs = [e for e in entries if e.status != "waiting"]
    last = max(runs, key=lambda e: e.at, default=None)
    if last and last.status in ("failed", "blocked") and now - last.at < RUN_TIME:
        return Answer(False, "the last triage did not work and started less than 6 hours ago")
    # Before the failures: an issue that was given up waits only if a person wants it.
    if len(runs) < len(entries):
        return Answer(True, "it waited for its turn")
    if failures_in_a_row(runs) >= FAILURES_TO_GIVE_UP:
        return Answer(False, f"the last {FAILURES_TO_GIVE_UP} triages failed")
    if not last:
        if issue.arrived > since:
            return Answer(True, "it is new")
        return Answer(False, "the issue is older than TRIAGE_SINCE")
    if last.status in ("started", "failed", "blocked"):
        return Answer(True, "the last triage did not finish")
    if last.status == "skipped":
        return Answer(
            True, "its triage ended without a comment, because it was closed, locked or skipped"
        )
    asked = "needs-info" in issue.labels or (
        last.status == "fixed" and "needs-human" in issue.labels
    )
    if asked and reply and reply > last.at:
        return Answer(True, REPLIED)
    return Answer(False, "the issue was triaged already")


def newest_wheels(builds: list[Build]) -> Build | None:
    """The build whose wheels a triage takes. `builds` has the newest first."""
    return next((b for b in builds if b.worked), None)


def check_wheels(title: str, builds: list[Build], upstream: bool, now: datetime) -> Answer:
    """Whether to build the wheels, and why or why not.

    `title` is that of a build for the newest commits. `builds` are those of the last
    WHEELS_AGE, the newest first. `upstream`: the newest one that worked has a wheel for
    upstream. A build works also without it, and then bugs that are fixed there look open.
    """
    if any(b.running for b in builds):
        return Answer(False, "a build is waiting or running")
    last = newest_wheels(builds)
    current = last if last and last.title == title and now - last.started < WHEELS_AGE else None
    if current and upstream:
        return Answer(False, "the newest wheels are of the newest commits")
    # Also one that was cancelled: GitHub does that to a build that takes too long.
    failed = [b for b in builds if b.title == title and not b.worked]
    if any(now - b.ended < WHEELS_PAUSE for b in failed):
        return Answer(False, "a build of the newest commits did not work less than 6 hours ago")
    if current and now - current.ended < WHEELS_PAUSE:
        return Answer(False, "less than 6 hours ago there was a build without a wheel for upstream")
    if current:
        return Answer(True, "there is no wheel for upstream")
    return Answer(True, "there are none, or the newest are old or of other commits")
