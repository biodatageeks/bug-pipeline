"""How many triage runs may start in a day, and how often one issue is tried."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from bugpipe.config import Config
from bugpipe.verdict import Kind, Outcome

FAILURES_TO_GIVE_UP = 3

Status = Literal[
    "started",  # it is running, or it ended without a record
    "done",
    "fixed",  # done: the latest release has the fix, unless the reporter replies that it has not
    "skipped",  # the issue was closed, locked or skipped by a person before its triage ended
    "failed",
    "blocked",  # no answer from Claude or no wheel, which is not the fault of the issue
    "waiting",  # not a run: the issue waits for its turn
]


@dataclass(frozen=True)
class Entry:
    """One triage run of one issue, or an issue that waits for its turn."""

    repo: str  # short name, such as "formats"
    number: int
    reporter: str
    at: datetime
    status: Status
    kind: Kind | None = None  # what the report was, once its triage is published
    outcome: Outcome | None = None  # what the triage found

    def __post_init__(self) -> None:
        require_zone(self.at)


def require_zone(at: datetime) -> None:
    if at.utcoffset() is None:
        raise ValueError("a time needs a time zone")


def failures_in_a_row(entries: Iterable[Entry]) -> int:
    """How many runs failed since the last one that worked. The entries are those of one issue.

    A run without a record of its end failed too. A blocked run changes nothing.
    """
    failures = 0
    for e in sorted(entries, key=lambda e: e.at):
        if e.status in ("started", "failed"):
            failures += 1
        elif e.status not in ("blocked", "waiting"):
            failures = 0
    return failures


def runs_of_day(entries: Iterable[Entry], now: datetime) -> list[Entry]:
    """The runs that count for the limits of the UTC day of `now`."""
    require_zone(now)
    today = now.astimezone(UTC).date()
    return [e for e in entries if e.status != "waiting" and e.at.astimezone(UTC).date() == today]


def may_start(entries: list[Entry], reporter: str, now: datetime, config: Config) -> bool:
    """Whether one more run for this reporter fits in the limits of the UTC day of `now`."""
    reporters = [e.reporter for e in runs_of_day(entries, now)]
    return (
        len(reporters) < config.total_per_day
        and reporters.count(reporter) < config.per_reporter_per_day
    )
