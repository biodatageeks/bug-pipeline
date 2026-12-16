"""Shipped pipeline settings."""

import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    approvers: tuple[str, ...]
    per_reporter_per_day: int
    total_per_day: int
    repos: dict[str, str]


def load_config(path: Path) -> Config:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return Config(
        approvers=tuple(data["approvers"]),
        per_reporter_per_day=int(data["per_reporter_per_day"]),
        total_per_day=int(data["total_per_day"]),
        repos=dict(data["repos"]),
    )
