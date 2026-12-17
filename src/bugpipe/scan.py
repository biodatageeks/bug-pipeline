"""Which issues need a triage now."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import NamedTuple

from bugpipe.config import Config
from bugpipe.github import OpenIssue
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, failures_in_a_row, may_start

# A run that started longer ago than this will not finish any more.
RUN_TIME = timedelta(hours=6)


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

    `replies` has the time of the reporter's newest comment, for issues labelled
    `needs-info`. Issues that arrived up to `since` are not new.
    """
    counted = list(entries)
    found = []
    for issue in sorted(issues, key=lambda i: i.arrived):
        key = (issue.repo, issue.number)
        own = [e for e in entries if (e.repo, e.number) == key]
        reason = _reason(issue, own, replies.get(key), since, now)
        if reason and may_start(counted, issue.author, now, config):
            counted.append(Entry(*key, issue.author, now, "started"))
            found.append(Found(*key, reason))
    return found


def _reason(
    issue: OpenIssue, entries: list[Entry], reply: datetime | None, since: datetime, now: datetime
) -> str | None:
    """Why the issue needs a triage, or None. `entries` are those of this issue."""
    if "pipeline:skip" in issue.labels:
        return None
    runs = [e for e in entries if e.status != "waiting"]
    if any(e.status == "started" and now - e.at < RUN_TIME for e in runs):
        return None
    if failures_in_a_row(runs) >= FAILURES_TO_GIVE_UP:
        return None
    if len(runs) < len(entries):
        return "it waited for its turn"
    if not runs:
        return "it is new" if issue.arrived > since else None
    last = max(runs, key=lambda e: e.at)
    if last.status == "started":
        return "the last triage did not finish"
    if "needs-info" in issue.labels and reply and reply > last.at:
        return "the reporter replied"
    return None
