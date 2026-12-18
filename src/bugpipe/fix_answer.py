"""Check what Claude says about its fix, and whether that agrees with its patches.

The answer comes from an AI that read text written by a stranger. Its texts appear in
public PRs, the title also as the message of a commit, and the names of the tests
become arguments of a program.
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from bugpipe.comment import ZWSP, _units
from bugpipe.patch import LIMITS, PatchFacts, TooLarge
from bugpipe.verdict import (
    InvalidAnswer,
    _check_crate,
    _load,
    _refuse_secrets,
    without_invisible,
)

# A title becomes a commit message and the title of a PR, as it is. So it has no character
# that Markdown or HTML would read, and nothing that links an issue or names somebody.
_TITLE = re.compile(r"[A-Za-z0-9 ():,.'/_+!`=\"%;-]+")
_NOT_IN_A_TITLE = re.compile(r"\bgh-\d|://", re.I)
_ISSUE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+")
_RUST_FILE = re.compile(r"datafusion/([a-z0-9-]+)/tests/[A-Za-z0-9_][A-Za-z0-9_-]*\.rs")
_RUST_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*")
_PYTHON_FILE = re.compile(r"tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py")
_PYTHON_NAME = re.compile(r"(?:Test[A-Za-z0-9_]*::)?test[A-Za-z0-9_]*")


@dataclass(frozen=True)
class PrText:
    title: str  # one line; the rest goes through comment.py before it is shown
    problem: str
    changes: tuple[str, ...]


@dataclass(frozen=True)
class NewTest:
    """A test in a file of its own, so that it can run without the fix."""

    repo: str
    kind: Literal["rust", "python"]
    crate: str | None  # the folder in datafusion/, None for Python
    file: str
    name: str


@dataclass(frozen=True)
class Reply:
    id: str  # of a finding
    status: Literal["fixed", "disputed"]
    reason: str


@dataclass(frozen=True)
class FixAnswer:
    prs: Mapping[str, PrText]
    tests: tuple[NewTest, ...]
    siblings: tuple[str, ...]  # other places with the same defect that were not fixed
    replies: tuple[Reply, ...]
    give_up: str | None  # why no fix of this size is possible


def _strings(value: Any, field: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield field, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, field)


def _check_title(title: str) -> None:
    if not title.strip() or title != " ".join(without_invisible(title).split()):
        raise InvalidAnswer("title must be one line without invisible characters")
    if not _TITLE.fullmatch(title) or _NOT_IN_A_TITLE.search(title):
        raise InvalidAnswer("""title may only have letters, digits, spaces and ( ) : , . ' / _ + ! ` = " % ; -""")


def _new_test(test: dict[str, Any]) -> NewTest:
    new = NewTest(**test)
    if new.kind != ("python" if new.repo == "polars-bio" else "rust"):
        raise InvalidAnswer("kind does not fit the repo of the test")
    _check_crate("bug", new.crate, new.repo)
    # fullmatch: "$" in a pattern would let a trailing newline through.
    if new.kind == "rust":
        m = _RUST_FILE.fullmatch(new.file)
        if not m or m[1] != new.crate:
            raise InvalidAnswer("file must be datafusion/<crate>/tests/<name>.rs")
    elif not _PYTHON_FILE.fullmatch(new.file):
        raise InvalidAnswer("file must be tests/test_<name>.py")
    if not (_RUST_NAME if new.kind == "rust" else _PYTHON_NAME).fullmatch(new.name):
        raise InvalidAnswer("name is not the name of a test")
    return new


def parse_fix(raw: str, repos: frozenset[str], findings: frozenset[str]) -> FixAnswer:
    """`repos` are those that Claude could change, `findings` the ids of the open ones."""
    data = _load(raw, "fix.json")
    for field, text in _strings(data, "answer"):
        _refuse_secrets(field, text)

    give_up = data["give_up"]
    if give_up is not None and (not give_up.strip() or data["prs"] or data["tests"]):
        raise InvalidAnswer("give_up needs a reason, and no prs or tests next to it")
    if give_up is None and not (data["prs"] and data["tests"]):
        raise InvalidAnswer("a fix needs at least one PR and one test")

    prs = {
        repo: PrText(pr["title"], pr["problem"], tuple(pr["changes"]))
        for repo, pr in data["prs"].items()
    }
    tests = tuple(_new_test(t) for t in data["tests"])
    if not set(prs) <= repos:
        raise InvalidAnswer("prs names a repo that is not in this set")
    for pr in prs.values():
        _check_title(pr.title)
        if not pr.problem.strip():
            raise InvalidAnswer("problem is empty")
    if not {t.repo for t in tests} <= set(prs):
        raise InvalidAnswer("tests names a repo that has no PR")
    if len(set(tests)) != len(tests):
        raise InvalidAnswer("tests names a test twice")

    replies = tuple(Reply(**r) for r in data["replies"])
    answered = [r.id for r in replies]
    if len(set(answered)) != len(answered) or not set(answered) <= findings:
        raise InvalidAnswer("replies must name every open finding once and no other finding")
    if not all(r.reason.strip() for r in replies):
        raise InvalidAnswer("a reply needs a reason")

    if give_up is None and set(answered) != findings:
        raise InvalidAnswer("replies must name every open finding once and no other finding")
    return FixAnswer(prs, tests, tuple(data["siblings"]), replies, give_up)


def check_set(
    answer: FixAnswer,
    patches: Mapping[str, PatchFacts],
    size: str,
    used: frozenset[str],
    pins_move: bool = False,
) -> None:
    """Check the answer against all patches of the set, and the set against its size.

    `patches` has what check_patch found, for every repo with a patch. `used` are the
    crates that polars-bio uses, from cargo_graph.used_crates. `pins_move` is true if the
    pipeline itself moves a pin in this set, because the bug is fixed upstream already. Only
    then can tests alone be a fix.
    """
    if answer.give_up is not None:
        if patches:
            raise InvalidAnswer("give_up is set, but there is a patch")
        return
    if set(answer.prs) != set(patches):
        raise InvalidAnswer("prs must name exactly the repos that have a patch")
    if any(t.file not in patches[t.repo].new_files for t in answer.tests):
        raise InvalidAnswer("tests names a file that is not new in the patch")
    if not pins_move and all(p.only_tests for p in patches.values()):
        raise InvalidAnswer("the patches have only tests")
    changed = {c for repo, p in patches.items() if repo != "polars-bio" for c in p.crates}
    if changed & used and not any(t.repo == "polars-bio" for t in answer.tests):
        raise InvalidAnswer("polars-bio uses a crate that changes, so it needs a test too")

    lines = sum(p.lines for p in patches.values())
    if lines > LIMITS[size]:
        raise TooLarge(lines)
    if size == "S" and sum(p.lines > 0 for p in patches.values()) > 1:
        raise TooLarge(lines, "the code of more than one repo changes, which is more than size S")


# --- the texts in a PR ---


def free_text(text: str, budget: int) -> str:
    """Claude's text as Markdown that shows it as it is, in at most `budget` characters.

    As comment.py does it, and in code spans too: there the "@" and "#" also get a
    zero-width space, so that no bot that reads the raw text takes it for a call, and
    GitHub closes or links no issue.
    """
    out: list[str] = []
    used = 0
    for unit in _units(text):
        if len(unit) > 1 and unit.startswith("`"):
            unit = re.sub("[@#]", lambda m: m[0] + ZWSP, unit)
        if used + len(unit) > budget - 2:
            return "".join(out) + ZWSP + "\u2026"
        out.append(unit)
        used += len(unit)
    return "".join(out)


def render_pr_body(answer: FixAnswer, repo: str, issue: str) -> str:
    """What Claude wrote about the PR of `repo`, as Markdown. `issue` is like owner/repo#12.

    The first line names the issue, but in no form that would close it.
    """
    if not _ISSUE.fullmatch(issue):
        raise ValueError("issue must be like owner/repo#12")
    pr = answer.prs[repo]
    lines = [f"For {issue}", "", free_text(pr.problem, 3000), "", "Changes:"]
    lines += [f"- {free_text(change, 1500)}" for change in pr.changes]
    tests = [t for t in answer.tests if t.repo == repo]
    if tests:
        lines += ["", "New tests:"]
        lines += [f"- `{t.name}` in `{t.file}`" for t in tests]
    if answer.siblings:
        lines += ["", "The same defect may be in these places, which this PR does not change:"]
        lines += [f"- {free_text(sibling, 1500)}" for sibling in answer.siblings]
    return "\n".join(lines) + "\n"
