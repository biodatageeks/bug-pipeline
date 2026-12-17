"""What a review of a set of fix PRs says. Claude's and Codex's have the same form."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Finding:
    id: str  # "claude-1", "codex-<comment id>"
    repo: str
    file: str
    line: int | None
    severity: Literal["blocking", "note"]  # a note is shown, but keeps nothing from going on
    text: str


@dataclass(frozen=True)
class Review:
    """A review that is done and has no blocking finding is green.

    So one that says it has findings, but whose findings cannot be read, is not "done".
    """

    status: Literal["missing", "running", "done"]
    commits: Mapping[str, str]  # repo -> the commit that was reviewed
    findings: tuple[Finding, ...]  # those that are still open
