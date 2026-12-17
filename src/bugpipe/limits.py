"""How many triage runs may start in a day."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from bugpipe.config import Config


@dataclass(frozen=True)
class Entry:
    """One triage run of one issue, or an issue that waits for its turn."""

    repo: str  # short name, such as "formats"
    number: int
    reporter: str
    at: datetime
    status: Literal["started", "waiting", "done"]

    def __post_init__(self) -> None:
        _require_zone(self.at)


def _require_zone(at: datetime) -> None:
    if at.utcoffset() is None:
        raise ValueError("a time needs a time zone")


def may_start(entries: list[Entry], reporter: str, now: datetime, config: Config) -> bool:
    """Whether one more run for this reporter fits in the limits of the UTC day of `now`."""
    _require_zone(now)
    today = now.astimezone(UTC).date()
    reporters = [
        e.reporter
        for e in entries
        if e.status != "waiting" and e.at.astimezone(UTC).date() == today
    ]
    return (
        len(reporters) < config.total_per_day
        and reporters.count(reporter) < config.per_reporter_per_day
    )
