"""What a review of a set of fix PRs says. Claude's and Codex's have the same form."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Finding:
    # "claude-201" (round 2), "codex-<id of the comment in a thread>", "codex-review-<review id>" or
    # "codex-comment-<id of the comment on the PR>"
    id: str
    repo: str
    file: str
    line: int | None
    severity: Literal["blocking", "note"]  # how bad it is. A set is ready only without either.
    text: str
    disputed: bool = False  # the fixer says that it is wrong, and only a person can decide


@dataclass(frozen=True)
class Review:
    """A review that is done and has no finding, also no note, is green.

    So one that says it has findings, but whose findings cannot be read, is not "done".
    """

    status: Literal["missing", "running", "done"]
    commits: Mapping[str, str]  # repo -> the commit that was reviewed
    findings: tuple[Finding, ...]  # those that are still open
    why: str = ""  # why it is missing. Only to show.
