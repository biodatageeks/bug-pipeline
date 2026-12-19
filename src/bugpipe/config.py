"""Shipped pipeline settings."""

import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    approvers: tuple[str, ...]
    app: str  # the account of the pipeline's App
    app_id: int
    # The App through which CODEX_REQUEST_TOKEN acts as a maintainer. What it does counts as a stranger's.
    request_app: str
    request_user: str  # the account it acts as, whose approvals of PRs do not count; may be empty
    per_reporter_per_day: int
    total_per_day: int
    sets_fixing: int  # sets that are written or reviewed at the same time
    sets_open: int  # with those that wait for a person
    rounds: int  # per set, until a person lets it go on
    rounds_without_progress: int
    fix_rounds_per_day: int  # of all sets
    repos: dict[str, str]


def load_config(path: Path) -> Config:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return Config(
        approvers=tuple(data["approvers"]),
        app=str(data["app"]),
        app_id=int(data["app_id"]),
        request_app=str(data["request_app"]),
        request_user=str(data["request_user"]),
        per_reporter_per_day=int(data["per_reporter_per_day"]),
        total_per_day=int(data["total_per_day"]),
        sets_fixing=int(data["sets_fixing"]),
        sets_open=int(data["sets_open"]),
        rounds=int(data["rounds"]),
        rounds_without_progress=int(data["rounds_without_progress"]),
        fix_rounds_per_day=int(data["fix_rounds_per_day"]),
        repos=dict(data["repos"]),
    )
