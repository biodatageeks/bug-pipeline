"""After a set has ended: its issue stays open until the fix is in a release of polars-bio on PyPI.

Every closed set may have an issue that waits. `FixSet.release_done` says that nothing is left to do,
and `release_seen` up to which version PyPI was looked at, so that a version is looked at once. What
must be known for that is read in `look_for_release` of loop.py. No network here.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from bugpipe.comment import DISCLAIMER
from bugpipe.fix_answer import free_text
from bugpipe.github import PIPELINE_REPO
from bugpipe.sets import RELEASE, FixSet, SetKind, from_json, to_json

FIXED = "fixed-on-master"
PROJECT = "https://pypi.org/project/polars-bio"
REFUSED_TIME = timedelta(hours=6)  # after that a person has to close the issue

WAITING_TEXT = (
    f"The issue has the label `{FIXED}` now: it is fixed, and waits for the next release. It stays open until a "
    "release of polars-bio with the fix is on PyPI, and then the pipeline closes it. If somebody takes the label "
    "off, the pipeline leaves the issue alone."
)


def waiting_text(kind: SetKind = "bug") -> str:
    """What the issue is told about the label: the same words for a feature, but for what is fixed."""
    if kind == "feature":
        return WAITING_TEXT.replace("it is fixed,", "it is done,").replace("with the fix", "with the change")
    return WAITING_TEXT


Step = Literal["close", "stop"]  # "stop": GitHub refuses to close the issue, so a person has to


@dataclass(frozen=True)
class IssueState:
    """What GitHub says about the issue of a set that has ended."""

    open: bool
    labelled: bool  # fixed-on-master is on it
    taken_off: bool  # it was there and is gone
    closed_by_app: bool  # the pipeline closed it once, also if somebody reopened it


@dataclass(frozen=True)
class ReleaseAction:
    """A step for the App: the set as the state branch has it then, and the version with the fix."""

    set: FixSet
    step: Step
    version: str


# --- the decision ---


def newest_version(answer: bytes) -> str:
    """The newest version in PyPI's answer about polars-bio that is final and not yanked. Raises
    ValueError if the answer has another form."""
    try:
        releases = json.loads(answer)["releases"]
        final = [v for v, files in releases.items() if _installable(files) and RELEASE.fullmatch(v)]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError("an answer of an unknown form") from None
    if not final:
        raise ValueError("no version that counts")
    return max(final, key=_numbers)


def _installable(files: Any) -> bool:
    """False if the version was yanked, or if its files were deleted: then it is still listed."""
    if type(files) is not list or not all(type(x["yanked"]) is bool for x in files):
        raise ValueError("files of an unknown form")
    return bool(files) and not any(x["yanked"] for x in files)


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in version.split(".")) if version else ()


def waits(s: FixSet) -> bool:
    """Whether the issue of the set may wait for a release."""
    return s.status == "closed" and not s.release_done


def to_look_at(sets: Iterable[FixSet], newest: str) -> list[FixSet]:
    """The sets for which this version is a new one."""
    return [s for s in sets if waits(s) and _numbers(newest) > _numbers(s.release_seen)]


def left_alone(i: IssueState) -> str:
    """Why the pipeline does nothing more about the issue, or empty."""
    if i.open and i.closed_by_app:
        return "it was reopened after the pipeline closed it"
    if i.open:
        return f"somebody took {FIXED} off" if i.taken_off else ""
    # If the pipeline closed it, and then GitHub refused to take the label off, only that is left.
    return "" if i.closed_by_app and i.labelled else "it is closed"


def next_step(s: FixSet, now: datetime) -> Step:
    """What to do for a set whose fix is released."""
    return "stop" if s.release_refused and now - s.release_refused >= REFUSED_TIME else "close"


# --- the record ---


def noted(sets: Sequence[FixSet], notes: Sequence[tuple[FixSet, FixSet]]) -> list[FixSet]:
    """The sets with what the scan found out. One that has changed since is left for the next scan."""
    return [next((new for old, new in notes if old == s), s) for s in sets]


def recorded(
    sets: Sequence[FixSet], actions: Sequence[ReleaseAction], results: Sequence[tuple[bool, str]], now: datetime
) -> list[FixSet]:
    """The sets after the App's job. A call that GitHub did not answer changes nothing."""
    notes = []
    for a, (done, refused) in zip(actions, results, strict=True):
        if done:
            notes.append((a.set, replace(a.set, release_done=True, release_refused=None, land_error="", updated=now)))
        elif refused:
            since = a.set.release_refused or now
            notes.append((a.set, replace(a.set, release_refused=since, land_error=refused, updated=now)))
    return noted(sets, notes)


# --- texts ---


def comment(a: ReleaseAction) -> tuple[str, str]:
    """The key of the comment and its text, without the marker."""
    feature = a.set.kind == "feature"
    done = "The change" if feature else "The fix"
    there = f"polars-bio {a.version}, which is on PyPI: {PROJECT}/{a.version}/"
    if a.step == "close":
        parts = [
            f"{done} is in {there}",
            "So the pipeline closes this issue. If "
            + ("the feature still does not work" if feature else "the bug is still there")
            + " in that version, reopen the issue: the pipeline does not close it again.",
        ]
    else:
        parts = [
            f"{done} is in {there}",
            "But the pipeline could not close this issue for 6 hours, so a maintainer has to do it.",
            f"**Why:** this failed last: {free_text(a.set.land_error, 1_000)}. "
            f"The runs are in https://github.com/{PIPELINE_REPO}/actions/workflows/scan.yml",
            f"Close the issue, and take the labels `{FIXED}` and `needs-human` off. The pipeline does nothing more here.",
        ]
    return "released" if a.step == "close" else "release_stopped", "\n\n".join([*parts, DISCLAIMER]) + "\n"


# --- from one job to another ---


def actions_json(actions: Sequence[ReleaseAction]) -> str:
    return json.dumps([{"set": to_json(a.set), "step": a.step, "version": a.version} for a in actions], indent=1)


def actions_from_json(text: str) -> list[ReleaseAction]:
    """Raises ValueError for anything that the scan does not plan."""
    found = []
    for x in _items(text):
        if x.keys() != {"set", "step", "version"} or x["step"] not in get_args(Step):
            raise ValueError("a step has an unknown form")
        if not isinstance(x["version"], str) or not RELEASE.fullmatch(x["version"]):
            raise ValueError("a version has an unknown form")
        s = from_json(x["set"])
        if not waits(s):
            raise ValueError("the set waits for no release")
        found.append(ReleaseAction(s, x["step"], x["version"]))
    return found


def results_json(results: Sequence[tuple[bool, str]]) -> str:
    return json.dumps([{"done": done, "refused": refused} for done, refused in results])


def results_from_json(text: str, count: int) -> list[tuple[bool, str]]:
    """What became of `count` steps: whether all of it was done, and which call GitHub refused."""
    items = _items(text)
    if len(items) != count:
        raise ValueError("the list of steps that were done is damaged")
    for x in items:
        if x.keys() != {"done", "refused"} or type(x["done"]) is not bool or not isinstance(x["refused"], str):
            raise ValueError("the list of steps that were done is damaged")
    return [(x["done"], x["refused"]) for x in items]


def _items(text: str) -> list[dict[str, Any]]:
    items = json.loads(text)
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("not a list of tables")
    return items
