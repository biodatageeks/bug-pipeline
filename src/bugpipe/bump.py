"""The bump: after each release of formats one PR in functions that moves the formats pins to it.

The fixes in the release were approved already, so this PR needs no approval of its own. That holds
only for exactly the commit that the pipeline made: `merge_checks.py` asks for the head recorded
here, and `pulls.py` finds again that the commit changes nothing but the pins and their lockfile.
Like a set it goes through the merge queue, and a release of functions has it. No network here.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, get_args

from bugpipe.comment import DISCLAIMER
from bugpipe.config import Config
from bugpipe.fix_answer import free_text
from bugpipe.github import PIPELINE_REPO, WorkflowRun
from bugpipe.land import PROGRESS_TIME, QUEUE_TIME, RELEASE_TRIES, last_progress, next_repo
from bugpipe.merge_checks import required_checks
from bugpipe.repin import _COMMIT, _RELEASE, newer_tag
from bugpipe.sets import FAILURES_TO_GIVE_UP, RUN_TIME, SKIP_TIME, START_TIME

if TYPE_CHECKING:
    from bugpipe.sets import CiState, FixSet

FILE = "bumps.json"
REPO, UPSTREAM = "functions", "formats"  # where the PR is, and what it pins
BRANCH = "pipeline/bump-formats"  # in functions; one PR at a time
WORKFLOW = "bump.yml"
CRATES_SHOWN = 100  # in the text of the PR
RUN_TITLE = "bump functions"  # how its runs are called, apart from a dry run

Status = Literal["making", "waiting", "queued", "merged", "released", "stopped"]
# "drop": another PR moved the pins, so this one is not needed. "resume": a maintainer let it go on.
BumpStep = Literal["wait", "start", "enqueue", "release", "finish", "drop", "stop", "resume"]


@dataclass(frozen=True)
class Bump:
    """The newest bump. A stop that has begun (`stopping`) is never taken back: `status` becomes
    "stopped" once the PR is out of the queue and has the comment and the label."""

    tag: str  # the formats release it moves to
    status: Status
    pr: int | None
    head: str | None  # the only head that counts as the pipeline's
    merged: str | None  # its commit on master
    updated: datetime  # when it got further last, or when its stop began
    reason: str  # why it stopped, or why it was not needed
    stopping: bool = False
    started: datetime | None = None  # the run of bump.yml under way
    attempts: int = 0  # runs since the last one that left a commit
    release_asked: datetime | None = None
    error: str = ""  # what GitHub refused last


@dataclass(frozen=True)
class BumpFacts:
    """What GitHub says. Of a bump that has ended, only what may start it again is read."""

    master: str | None = None  # the oldest formats tag on functions' master, None if not known
    running: bool = False  # a run of bump.yml is under way
    open: bool = False
    head: str | None = None
    merged: str | None = None
    mergeable: bool | None = None
    queued: bool = False
    removed: str | None = None  # why it left the queue, see `left_queue`
    ci_ok: "CiState" = "missing"
    busy: bool = False  # a workflow run is under way on the head
    reported: frozenset[str] = frozenset()  # green checks of the App on the head
    held: str | None = None  # a label on the PR that stops it
    let_go: bool = False  # a maintainer removed `needs-human`
    tag: str | None = None  # the release of functions that has it
    releases: tuple[WorkflowRun, ...] = ()  # runs of release.yml since `Bump.updated`
    off: bool = False  # LANDING_ENABLED is not true
    loose: bool = False  # the branch has a commit that no record has, of a lost run or of somebody else
    strange: str = ""  # why the release of formats may not be what was reviewed


def is_newer(tag: str, than: str) -> bool:
    """False also if one of them is no release, like a commit."""
    try:
        return newer_tag(than, tag) != than
    except ValueError:
        return False


def oldest(tags: Iterable[str]) -> str | None:
    """The oldest of some releases, None if there is none. Other tags do not count."""
    found = [t for t in tags if _RELEASE.fullmatch(t)]
    return next((t for t in found if not any(is_newer(t, than=x) for x in found)), None)


def may_follow(newest: str, last: Bump | None) -> bool:
    """Whether the last bump leaves room for one to `newest`: each release gets one, also if it
    stopped, and one in the merge queue goes to its end first."""
    return last is None or not (last.stopping or last.status in ("queued", "merged")) and is_newer(newest, last.tag)


def bump_due(pins: Mapping[str, str], newest: str, last: Bump | None) -> bool:
    """Whether a bump to `newest` starts. `pins`: what master of functions pins now."""
    return may_follow(newest, last) and UPSTREAM in pins and is_newer(newest, pins[UPSTREAM])


def new_bump(tag: str, last: Bump | None, now: datetime) -> Bump:
    """The bump once its first run was started. It takes over the open PR of one that it replaces."""
    keeps = last is not None and last.status in ("making", "waiting")
    return Bump(
        tag, "making", last.pr if last and keeps else None, last.head if last and keeps else None,
        None, now, "", started=now, attempts=1,
    )  # fmt: skip


def under_way(b: Bump, f: BumpFacts, now: datetime) -> bool:
    """Whether the run may still end, as for a set."""
    return b.started is not None and now - b.started < (RUN_TIME if f.running else START_TIME)


def noted(b: Bump, f: BumpFacts, now: datetime) -> Bump:
    """The bump with what GitHub says has happened to its PR."""
    if b.status not in ("making", "waiting", "queued"):
        return b
    if f.merged:
        return replace(b, merged=f.merged) if b.stopping else replace(
            b, status="merged", merged=f.merged, started=None, updated=now, error=""
        )  # fmt: skip
    if b.status == "waiting" and f.queued and not b.stopping:
        return replace(b, status="queued", updated=now, error="")
    return b


def bump_step(b: Bump, f: BumpFacts, landing: "Sequence[FixSet]", now: datetime) -> tuple[BumpStep, str]:
    """What to do now with the bump, and why. `landing`: as in `land_step`. Whether a release of
    functions is due is decided with the sets, in `releases_due`."""
    b = noted(b, f, now)
    step, why, behind = _decide(b, f, landing, now)
    ended = b.status in ("stopped", "released") or step in ("stop", "finish")
    if ended or behind or now - b.updated < PROGRESS_TIME:
        return step, why
    return "stop", f"no progress for 6 hours: {why}" + (f". This failed last: {b.error}" if b.error else "")


def _needless(b: Bump, f: BumpFacts) -> bool:
    """Whether master of functions got the pins in another way. False if its pins are not known."""
    return f.master is not None and not is_newer(b.tag, f.master)


def _decide(b: Bump, f: BumpFacts, landing: "Sequence[FixSet]", now: datetime) -> tuple[BumpStep, str, bool]:
    """The first rule that fits, and whether the bump waits for a set, so that its time does not run."""
    if b.status == "released":
        return "wait", "it is done", False
    moved = _needless(b, f)
    needless = f"master of {REPO} pins {UPSTREAM} {f.master} already"
    if b.status == "stopped":
        if f.let_go and not f.off:
            if moved:  # the next scan drops it, with the time limit of a bump under way
                return "resume", f"a maintainer let it go on, and {needless}", False
            return "resume", "a maintainer let it go on", False
        return "wait", f"it stopped: {b.reason}", False
    if b.stopping:
        return "stop", b.reason, False
    if f.off:
        return "stop", "`LANDING_ENABLED` is not true", False
    if f.held:
        return "stop", f"the PR has the label `{f.held}`", False
    if b.status == "merged":
        return _release(b, f, landing, now)
    if moved and b.pr is not None and not (f.open or f.queued or under_way(b, f, now)) and f.head != b.head:
        # A person closed the PR and has another commit on it: nothing is left for the App.
        return "finish", needless, False
    if b.status == "making" and moved and not under_way(b, f, now):
        if f.loose:  # `push` finds out whose it is
            left = "a lost run may have left a commit"
            if b.attempts < FAILURES_TO_GIVE_UP:
                return "start", left, False
            return "stop", f"{b.attempts} runs of {WORKFLOW} in a row did not work, and {left} on `{BRANCH}`", False
        return "drop", needless, False
    if b.status != "making" and moved and not f.queued and f.head == b.head:  # also if a lost drop closed it
        return "drop", needless, False
    if b.pr is not None and not f.open:
        return "stop", "the PR was closed", False
    if b.status == "making":
        if under_way(b, f, now):
            return "wait", f"a run of {WORKFLOW} is under way", False
        if b.attempts >= FAILURES_TO_GIVE_UP:
            return "stop", f"{b.attempts} runs of {WORKFLOW} in a row did not work", False
        return "start", f"the last run of {WORKFLOW} left no commit", False

    if f.head != b.head:
        return "stop", "somebody else pushed to the branch", False
    if f.removed:
        return "stop", f"the PR left the merge queue: {f.removed}", False
    if f.queued:
        if now - b.updated > QUEUE_TIME:
            return "stop", "the PR is in the merge queue for over 4 hours", False
        return "wait", "the PR is in the merge queue", False
    if f.strange:
        return "stop", f.strange, False
    if f.mergeable is None:
        return "wait", "GitHub does not know yet whether the PR conflicts with master", False
    if not f.mergeable:
        return "start", "the PR conflicts with master", False
    if f.busy:
        return "wait", "CI has not finished", False
    if f.ci_ok == "failed":
        return "stop", "CI failed", False
    if f.ci_ok != "passed":
        return "wait", "there is no green ci-ok yet", False
    if late := [c for c in required_checks(REPO) if c not in f.reported]:
        return "wait", f"{', '.join(late)} is not green yet", False
    for o in landing:
        if REPO in o.prs and REPO not in o.merged and (REPO in o.queued or _is_next(o)):
            return "wait", f"the PR of {o.issue_repo} {o.number} in {REPO} goes first", _lives(o, now)
    return "enqueue", "the PR is green", False


def not_reviewed(tag: str) -> str:
    """Why the exemption from the approval does not hold for a release."""
    return f"the release {tag} is not on master of {UPSTREAM}, so nobody may have approved what it has"


def deleted(tag: str) -> str:
    return f"the tag of the release {tag} of {UPSTREAM} was deleted"


def _is_next(o: "FixSet") -> bool:
    return o.status == "landing" and not o.stopping and next_repo(o, o.merged) == REPO


def _lives(o: "FixSet", now: datetime) -> bool:
    return now - last_progress(o) < PROGRESS_TIME


def _failed(b: Bump, f: BumpFacts) -> int:
    return sum(r.done and not r.worked and r.created >= b.updated for r in f.releases)


def _release(b: Bump, f: BumpFacts, landing: "Sequence[FixSet]", now: datetime) -> tuple[BumpStep, str, bool]:
    if f.tag:
        return "finish", f"{REPO} {f.tag} has it", False
    if (failed := _failed(b, f)) >= RELEASE_TRIES:
        return "stop", f"the release of {REPO} failed {failed} times", False
    return "wait", f"waits for the release of {REPO}", any(_is_next(o) and _lives(o, now) for o in landing)


def waits_for_release(b: Bump, f: BumpFacts) -> bool:
    """Whether a release of functions is wanted for it, as `waiting_for_release` says it for sets."""
    return b.status == "merged" and not (b.stopping or f.off or f.tag) and _failed(b, f) < RELEASE_TRIES


def bump_after(
    b: Bump, step: BumpStep, why: str, f: BumpFacts, landing: "Sequence[FixSet]", now: datetime
) -> Bump:
    """The bump once the step was taken. A "stop" only begins here, see `stopped`."""
    b = noted(b, f, now)
    match step:
        case "start":
            return replace(b, status="making", started=now, attempts=b.attempts + 1)
        case "enqueue":
            return replace(b, status="queued", updated=now, error="")
        case "release":
            return replace(b, release_asked=now, error="")
        case "finish":
            return replace(b, status="released", started=None, updated=now, reason="" if b.merged else why, error="")
        case "drop":
            return replace(b, status="released", started=None, updated=now, reason=why, error="")
        case "stop":
            return b if b.stopping else replace(b, stopping=True, reason=why, updated=now)
        case "resume" if b.merged:  # only its release is missing
            return replace(b, status="merged", updated=now, reason="", release_asked=None)
        case "resume" if _needless(b, f) and not f.loose:  # no run: the next scan sees what is left to do
            return replace(b, status="waiting", started=None, updated=now, reason="", error="")
        case "resume":
            pr, head = (b.pr, b.head) if f.open else (None, None)
            return replace(b, status="making", pr=pr, head=head, updated=now, reason="", started=now, attempts=1)
    if b.status != "stopped" and now - b.updated >= SKIP_TIME and _decide(b, f, landing, now)[2]:
        return replace(b, updated=now)  # its time stands still while it waits for a set
    return b


def stopped(b: Bump) -> Bump:
    """The bump once a person was told and its PR is out of the queue."""
    return replace(b, status="stopped", stopping=False, error="")


def bump_ended(
    b: Bump, now: datetime, made: tuple[int, str] | None, problem: str, already: bool = False
) -> Bump:
    """The bump after its run. `made`: the PR and its head. `problem`: why a person has to decide.
    `already`: master has the pins. Then the scan drops the PR, if there is one. None of them: the
    run is lost, and the scan counts it."""
    if b.stopping or b.status == "stopped":  # a commit that was pushed before the stop is still ours
        return replace(b, pr=made[0], head=made[1], started=None) if made else b
    if b.status != "making":
        return b
    if problem:
        return replace(b, started=None, stopping=True, reason=problem, updated=now)
    if not made and already:
        why = f"master of {REPO} had the pins already"
        return replace(b, status="released", started=None, updated=now, reason=why, error="")
    if not made:
        return b
    # The commit made again is no progress, or two PRs that conflict could go on for ever.
    updated = now if b.pr is None else b.updated
    return replace(b, status="waiting", pr=made[0], head=made[1], started=None, attempts=0, updated=updated)


# --- the job with the App's key ---

AppStep = Literal["enqueue", "release", "drop", "stop"]
_NEEDS = {"enqueue": ("waiting",), "release": ("merged",), "drop": ("making", "waiting", "queued")}


@dataclass(frozen=True)
class BumpAction:
    """A step for the App: the bump as the state branch has it then, and what to do."""

    bump: Bump
    step: AppStep
    why: str


def action_json(a: BumpAction) -> dict[str, Any]:
    return {"bump": to_json(a.bump), "step": a.step, "why": a.why}


def action_from_json(item: Any) -> BumpAction:
    """Raises ValueError for anything that the scan does not plan."""
    if not isinstance(item, dict) or set(item) != {"bump", "step", "why"} or not isinstance(item["why"], str):
        raise ValueError("a step of the bump has an unknown form")
    b, step = from_json(item["bump"]), item["step"]
    if step not in get_args(AppStep) or b.pr is None or b.stopping != (step == "stop"):
        raise ValueError("a step of the bump has an unknown form")
    if step != "stop" and b.status not in _NEEDS[step]:
        raise ValueError("a step does not fit the bump")
    return BumpAction(b, step, item["why"])


def action_done(a: BumpAction, done: bool, error: str, now: datetime) -> Bump:
    """The bump after the App's job."""
    if not done:
        return replace(a.bump, error=error) if error and not a.bump.stopping else a.bump
    return stopped(a.bump) if a.step == "stop" else bump_after(a.bump, a.step, a.why, BumpFacts(), (), now)


# --- texts ---


def _links(b: Bump, config: Config) -> str:
    return "\n".join([
        f"- The release: https://github.com/{config.repos[UPSTREAM]}/releases/tag/{b.tag}",
        f"- The runs that make this PR: https://github.com/{PIPELINE_REPO}/actions/workflows/{WORKFLOW}",
    ])  # fmt: skip


def title(tag: str) -> str:
    return f"chore: bump {UPSTREAM} to {tag}"


def _crate(name: str, old: Sequence[str], new: Sequence[str]) -> str:
    return f"- `{name}` " + (f"{', '.join(old)} -> {', '.join(new)}" if old else f"{', '.join(new)} (new)")


def pr_text(tag: str, config: Config, crates: Sequence[tuple[str, Sequence[str], Sequence[str]]] = ()) -> str:
    """`crates`: see `moved_crates` in cargo_lock.py."""
    listed = [_crate(*x) for x in crates[:CRATES_SHOWN]]
    if more := len(crates) - len(listed):
        listed.append(f"- and {more} more")
    return "\n\n".join([
        f"This moves the pins of {config.repos[UPSTREAM]} to the release "
        f"[{tag}](https://github.com/{config.repos[UPSTREAM]}/releases/tag/{tag}), with the lockfile that "
        "cargo writes for it. Nothing else changes.",
        *(["With it the lockfile has other versions of these crates from crates.io:\n\n" + "\n".join(listed)] if listed else []),
        "The fixes in that release were approved already. So the pipeline merges this PR through the merge "
        "queue when CI is green, and then asks for a release. It does so only for its own commit: a push of "
        "anybody else stops it. The label `pipeline:skip` or `needs-human` stops it too.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def stop_key(b: Bump) -> str:
    """The key of the comment of this stop, which stays the same until all its calls worked."""
    return f"bump_stopped-{int(b.updated.timestamp())}"


def _done_so_far(b: Bump) -> str:
    if b.merged:
        return f"The PR is merged, but the pipeline does not release {REPO} for it."
    return f"{REPO} keeps its {UPSTREAM} pins until a person or a later release moves them."


def stop_text(b: Bump, config: Config) -> str:
    """The comment on the PR of a bump that stops."""
    return "\n\n".join([
        f"The automatic bump of {UPSTREAM} to {b.tag} stopped, and a maintainer has to decide how it goes on.",
        f"**Why:** {free_text(b.reason, 1_500)}",
        _done_so_far(b),
        _links(b, config),
        "Remove the label `needs-human` to let it go on. The next release of "
        f"{UPSTREAM} starts a new bump by itself.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def alert_marker(b: Bump) -> str:
    return f"<!-- bug-pipeline:bump {b.tag} -->"


def alert_text(b: Bump, config: Config) -> str:
    """The issue in this repository for a bump that stops before it has a PR."""
    return "\n\n".join([
        alert_marker(b),
        f"The automatic bump of {UPSTREAM} to {b.tag} in {REPO} stopped before it had a PR.",
        f"**Why:** {free_text(b.reason, 1_500)}",
        _done_so_far(b),
        _links(b, config),
        f"To try it again, start `{WORKFLOW}` by hand, without the dry run. The next release of "
        f"{UPSTREAM} starts a new bump by itself. Close this issue when that is done.",
    ]) + "\n"  # fmt: skip


def drop_text(b: Bump, why: str) -> str:
    """The comment on a PR that is not needed any more. Its branch is deleted, which closes it."""
    return "\n\n".join([f"This PR is closed, because {why}.", DISCLAIMER]) + "\n"


# --- bumps.json ---


def to_json(b: Bump) -> dict[str, Any]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in asdict(b).items()}


def from_json(item: Any) -> Bump:
    """Raises ValueError for anything that `to_json` does not write."""
    if not isinstance(item, dict) or set(item) != {f.name for f in fields(Bump)}:
        raise ValueError("a bump has an unknown form")
    times = {k: _time(item[k]) for k in ("updated", "started", "release_asked")}
    b = Bump(**(item | times))
    good = (
        isinstance(b.tag, str) and _RELEASE.fullmatch(b.tag)
        and b.status in get_args(Status)
        and (b.pr is None or type(b.pr) is int and b.pr > 0)
        and all(x is None or isinstance(x, str) and _COMMIT.fullmatch(x) for x in (b.head, b.merged))
        and (b.pr is None) == (b.head is None)
        and (b.pr is not None or b.status not in ("waiting", "queued", "merged"))
        and b.updated is not None
        and isinstance(b.reason, str) and isinstance(b.error, str)
        and type(b.stopping) is bool and type(b.attempts) is int and b.attempts >= 0
    )  # fmt: skip
    if not good:
        raise ValueError("a bump has an unknown form")
    return b


def parse(items: list[Any]) -> list[Bump]:
    """The bump of bumps.json, if there was one yet."""
    if len(items) > 1:
        raise ValueError("there is more than one bump")
    return [from_json(x) for x in items]


def _time(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or (at := datetime.fromisoformat(value)).tzinfo is None:
        raise ValueError("a bump has a time of an unknown form")
    return at
