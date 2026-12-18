"""Check Claude's review of a set of fix PRs.

The review comes from an AI that read text written by strangers, which may have told it to
find nothing. This cannot be noticed here, but an answer that contradicts itself is refused,
and so is one that leaves out a check or a decision, or that could not find something out.
A refused review is no review.
"""

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from bugpipe.reviews import Finding
from bugpipe.verdict import (
    ISSUE_REPOS,
    InvalidAnswer,
    _load,
    _refuse_secrets,
    _require_int,
    without_invisible,
)

# What prompts/review.md asks for.
CHECKS = ("test", "cause", "siblings", "behaviour", "format", "api")


@dataclass(frozen=True)
class Check:
    result: Literal["ok", "problem", "unknown", "not_applicable"]
    why: str


@dataclass(frozen=True)
class Decision:
    """About an earlier finding. Also those that close one are kept, for the maintainer to see."""

    id: str
    decision: Literal["fixed", "withdrawn", "open"]
    reason: str


@dataclass(frozen=True)
class ClaudeReview:
    findings: tuple[Finding, ...]  # Claude's own that are open: the earlier ones, then the new ones
    decisions: tuple[Decision, ...]  # about its own findings, and those of Codex that are said to be fixed
    checks: Mapping[str, Check]


def parse_review(
    raw: str,
    repos: frozenset[str],
    earlier: Sequence[Finding] = (),
    said_fixed: Collection[str] = (),
    round: int = 1,
) -> ClaudeReview:
    """Claude's review, or InvalidAnswer.

    `repos` are those of the set. `earlier` are the findings that were open after the last
    review, of both reviewers, and `said_fixed` the ids of those that the fixer says are fixed.
    Claude must decide about each blocking finding of its own, and about each one of Codex that
    is said to be fixed. `round` is the round of the set and becomes a part of the new ids.
    """
    known = {f.id: f for f in earlier}
    if not repos or not repos <= set(ISSUE_REPOS) or round < 1:
        raise ValueError("a review needs the repositories and the round of a set")
    if len(known) < len(earlier) or not set(said_fixed) <= known.keys():
        raise ValueError("the earlier findings do not fit together")
    _refuse_duplicates(raw)
    data = _load(raw, "review.json")

    for name in CHECKS:
        _require_text(name, data["checks"][name]["why"])
    own = [f for f in earlier if f.id.startswith("claude-") and f.severity == "blocking"]
    codex = [f for f in earlier if f.id.startswith("codex-") and f.id in said_fixed]
    decisions = _decisions(data["decisions"], [f.id for f in own], [f.id for f in codex])
    still_open = [
        replace(f, text=f"{f.text}\n\nStill open: {decisions[f.id].reason}")
        for f in own
        if decisions[f.id].decision == "open"
    ]
    numbers = [int(m[1]) for f in earlier if (m := re.fullmatch(r"claude-([0-9]{1,9})", f.id))]
    new = [
        Finding(id=f"claude-{number}", **_checked(item, repos))
        for number, item in enumerate(data["findings"], max(round * 100, *numbers, 0) + 1)
    ]

    checks = {name: Check(**data["checks"][name]) for name in CHECKS}
    own_blocking = any(f.severity == "blocking" for f in (*still_open, *new))
    codex_open = any(d.decision == "open" for d in decisions.values())
    for name, check in checks.items():
        if check.result == "problem" and not own_blocking and not codex_open:
            raise InvalidAnswer(f"{name} is a problem, but there is no blocking finding")
        # A finding of Codex is not enough: if a maintainer resolves it, this review would be green.
        if check.result == "unknown" and not own_blocking:
            raise InvalidAnswer(f"{name} is unknown, so this review cannot be green")
    return ClaudeReview((*still_open, *new), tuple(decisions.values()), checks)


def require_diffs(folder: Path, repos: frozenset[str]) -> None:
    """Raise ValueError unless there is a diff for each repo of the set, and no other.

    To be called before Claude starts: a review of nothing finds nothing. The files are
    `<repo>.patch`, as `git diff` writes them.
    """
    found = {p.name for p in folder.iterdir()} if folder.is_dir() else set()
    if not repos or found != {f"{repo}.patch" for repo in repos}:
        raise ValueError("there must be one diff for each repo of the set")
    for repo in sorted(repos):
        path = folder / f"{repo}.patch"
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"the diff of {repo} is not a file")
        if not re.search(rb"^diff --git .+\n(?:.*\n)*?@@ ", path.read_bytes(), re.M):
            raise ValueError(f"the diff of {repo} is empty")


def _decisions(
    items: list[dict[str, str]], own: list[str], codex: list[str]
) -> dict[str, Decision]:
    made: dict[str, Decision] = {}
    for item in items:
        d = Decision(**item)
        if d.id not in (*own, *codex):
            raise InvalidAnswer("a decision is about a finding that Claude may not decide")
        if d.id in made:
            raise InvalidAnswer(f"more than one decision about {d.id}")
        if d.id in codex and d.decision == "withdrawn":
            raise InvalidAnswer(f"only Codex or a maintainer can withdraw {d.id}")
        _require_text("reason", d.reason)
        made[d.id] = d
    if missing := [id for id in (*own, *codex) if id not in made]:
        raise InvalidAnswer(f"no decision about {', '.join(missing)}")
    return made


def _checked(item: dict[str, Any], repos: frozenset[str]) -> dict[str, Any]:
    """A new finding as it is, or InvalidAnswer."""
    if item["repo"] not in repos:
        raise InvalidAnswer("repo is not in this set")
    _require_path(item["file"])
    _require_int("line", item["line"])
    _require_text("text", item["text"])
    return item


def _refuse_duplicates(raw: str) -> None:
    """Python takes the last of two values with the same name, so an empty list could hide one."""

    def names(pairs: list[tuple[str, Any]]) -> None:
        if len({name for name, _ in pairs}) < len(pairs):
            raise InvalidAnswer("the answer has two values with the same name")

    try:
        json.loads(raw, object_pairs_hook=names)
    except InvalidAnswer:
        raise
    except (ValueError, RecursionError):
        return  # _load refuses it


def _require_text(field: str, text: str) -> None:
    _refuse_secrets(field, text)
    if not without_invisible(text).strip():
        raise InvalidAnswer(f"{field} is empty")


def _require_path(path: str) -> None:
    """A path inside a repository, which can also be shown in a comment."""
    _require_text("file", path)
    plain = path == without_invisible(path).strip() and path.isprintable()
    if not plain or set(path) & set("\\`<>") or {"", ".", ".."} & set(path.split("/")):
        raise InvalidAnswer("file is not a path in the repository")
