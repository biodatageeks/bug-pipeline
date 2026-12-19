"""The approval of a set, and the next step of a set that is landing. No network here.

A maintainer puts `approved:merge` on the lead PR. It counts only if the newest REST event of
that label has an approver as its actor and no App (`LabelEvents` names the App behind an
event, as "<login> via <app>"), and if it came after the newest commit of the set.

Then the PRs merge one after another: each goes through the merge queue of its repo, an upstream
repo is released, and the next PR gets a landing commit that pins the release (`land_step`).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from bugpipe.config import Config
from bugpipe.github import QueueRemoval, WorkflowRun
from bugpipe.merge_checks import required_checks
from bugpipe.repin import newer_tag

if TYPE_CHECKING:  # sets.py imports this module
    from bugpipe.bump import Bump, BumpFacts
    from bugpipe.sets import CiState, Facts, FixSet, Step

APPROVE = "approved:merge"
ORDER = ("formats", "functions", "polars-bio")  # the order in which the PRs merge
UPSTREAM = ("formats", "functions")  # the repos that the pipeline releases
QUEUE_TIME = timedelta(hours=4)
RELEASE_START = timedelta(minutes=15)  # GitHub may list a run late
RELEASE_TRIES = 2
PROGRESS_TIME = timedelta(hours=6)  # a landing without progress for so long stops, whatever its step is
RELEASING = "starting the release of "  # how a release that GitHub refused is named in `land_error`
_QUEUE_BOT = "github-merge-queue[bot]"

ApprovalState = Literal["none", "valid", "too_early", "stranger", "withdrawn", "taken"]


@dataclass(frozen=True)
class Approval:
    present: bool  # the label is on the lead PR now
    by: str | None  # as in LabelEvents: "<login> via <app>" for an App
    at: datetime | None
    removed_by: str | None


def approval_state(a: Approval, pushed: datetime | None, config: Config) -> ApprovalState:
    """What the label on the lead PR means.

    `pushed`: the newest commit time of the set's heads, or None while the set is landing: the
    pipeline's own commits are younger than the approval then. The App sets the label only while
    landing, to put back what somebody else took away, so then its label is the approver's.
    """
    if a.present:
        if pushed is None and a.by == config.app:
            return "valid"
        if a.by not in config.approvers or a.at is None:
            return "stranger"
        if pushed is not None and a.at < pushed:
            return "too_early"
        return "valid"
    if a.removed_by is None or a.removed_by == config.app:
        return "none"
    return "withdrawn" if a.removed_by in config.approvers else "taken"


# --- landing ---


@dataclass(frozen=True)
class LandFacts:
    """What GitHub says about the landing of a set. For a set that is only `ready`, nothing but
    the approval is read. What is about the head of a PR is read for the next PR only."""

    approval: Approval
    queued: frozenset[str]  # repos whose PR is in the merge queue now
    removed: Mapping[str, str]  # repo -> why its PR left the queue after `queued`, see left_queue
    merged: Mapping[str, str]  # repo -> its commit on master
    tags: Mapping[str, str]  # upstream repo -> newest tag that has the merged commit
    releases: Mapping[str, tuple[WorkflowRun, ...]]  # runs of its release.yml since the merge
    pins: Mapping[str, Mapping[str, str]]  # repo -> the pins at the head of its PR
    master_pins: Mapping[str, Mapping[str, str]]
    mergeable: Mapping[str, bool | None]
    ci_ok: "Mapping[str, CiState]" = field(default_factory=dict)  # the newest run of `ci-ok`
    busy: frozenset[str] = frozenset()  # repos with a workflow run under way on the head
    reported: Mapping[str, frozenset[str]] = field(default_factory=dict)  # green checks of the App
    at: datetime | None = None  # when all this was read
    off: bool = False  # LANDING_ENABLED is not true


def left_queue(removals: Sequence[QueueRemoval], since: datetime, config: Config) -> str | None:
    """Why the PR left the queue after `since`, or None if that is no reason to stop: it was
    merged, or the App itself took it out."""
    late = [r for r in removals if r.at >= since]
    if not late:
        return None
    last = max(late, key=lambda r: r.at)
    if last.reason == "merged":
        return None
    if last.reason != "manual":
        return f"GitHub removed it: {last.reason}"
    if last.by == config.app:
        return None
    return "the PR was closed" if last.by == _QUEUE_BOT else f"`{last.by}` took it out"


def last_progress(s: "FixSet") -> datetime:
    """When the landing got further last. Each kind of progress counts once (`FixSet.reached`), so
    a step that is only repeated is none, and `updated` does not tell."""
    return max(s.reached.values(), default=s.updated)


def next_repo(s: "FixSet", merged: Mapping[str, str]) -> str | None:
    """The repo of the next PR to merge, or None if all are merged."""
    return next((r for r in ORDER if r in s.prs and r not in merged), None)


def unreleased(s: "FixSet", f: LandFacts) -> str | None:
    """The first upstream repo whose merged PR is in no release yet, if the set needs one now."""
    merged = {**s.merged, **f.merged}
    repo = next_repo(s, merged)
    before = ORDER if repo is None else ORDER[: ORDER.index(repo)]
    return next((r for r in before if r in UPSTREAM and r in merged and r not in {**s.tags, **f.tags}), None)


def failed_releases(s: "FixSet", f: LandFacts, repo: str) -> list[WorkflowRun]:
    """The runs of release.yml that failed since the merge and since the approval."""
    return [
        r for r in f.releases.get(repo, ())
        if r.done and not r.worked and (s.approved_at is None or r.created >= s.approved_at)
    ]  # fmt: skip


def wanted_pins(s: "FixSet", f: LandFacts, repo: str) -> dict[str, str]:
    """What the PR in `repo` must pin: for each upstream repo of the set that merges before it,
    the newer of the release with the set's commit and what master pins already."""
    tags = {**s.tags, **f.tags}
    wanted = {}
    for name in ORDER[: ORDER.index(repo)]:
        if name not in s.prs or name not in tags:
            continue
        try:
            wanted[name] = newer_tag(tags[name], f.master_pins.get(repo, {}).get(name, tags[name]))
        except ValueError:  # master pins a commit
            wanted[name] = tags[name]
    return wanted


def land_step(s: "FixSet", f: "Facts", landing: "Sequence[FixSet]", now: datetime) -> "tuple[Step, str]":
    """What to do now with a set that is landing, and why: the first rule that fits.

    `landing`: the sets that are landing, and those that stopped with a PR still in the merge queue,
    as they are after what this scan decided so far. `plan`
    asks for the set that was approved first before the others. So if that one may be queued too,
    it is in the queue here already, and this one waits.
    """
    step, why, _ = _decide(s, f, landing, now)
    return step, why


def behind(s: "FixSet", f: "Facts", landing: "Sequence[FixSet]", now: datetime) -> bool:
    """Whether the set waits for another one, so that its own time does not run."""
    return _decide(s, f, landing, now)[2]


def _decide(s: "FixSet", f: "Facts", landing: "Sequence[FixSet]", now: datetime) -> "tuple[Step, str, bool]":
    """As `land_step`, and whether the set waits for another one."""
    from bugpipe.sets import _try, _under_way  # it imports this module

    land = f.land
    if land is None:
        raise ValueError("the facts of the landing are missing")
    others = [o for o in landing if (o.issue_repo, o.number) != (s.issue_repo, s.number)]

    def lives(o: "FixSet") -> bool:
        # One that should have stopped, but cannot be read, is no reason to wait without an end.
        return now - last_progress(o) < PROGRESS_TIME

    if why := _must_stop(s, f, land):
        return "hand_over", why, False
    if _under_way(s, f, now):
        return "wait", "a landing run is under way", False

    merged = {**s.merged, **land.merged}
    repo = next_repo(s, merged)
    if repo and repo in land.removed:
        return "hand_over", f"the PR in {repo} left the merge queue: {land.removed[repo]}", False
    if repo and repo in land.queued:
        if repo in s.queued and now - s.queued[repo] > QUEUE_TIME:
            return "hand_over", f"the PR in {repo} is in the merge queue for over 4 hours", False
        return "wait", f"the PR in {repo} is in the merge queue", False

    if waits := unreleased(s, land):
        failed = failed_releases(s, land, waits)
        if len(failed) >= RELEASE_TRIES:
            return "hand_over", f"the release of {waits} failed {len(failed)} times", False
        blocked = any(o.status == "landing" and not o.stopping and next_repo(o, o.merged) == waits and lives(o) for o in others)
        return "wait", f"waits for the release of {waits}", blocked
    if repo is None:
        return "finish_landing", "all PRs are merged and released", False

    step, why = _pins_step(s, f, land, repo)
    if step == "start_land":
        step, why = _try(s, step, why)
    if step:
        return step, why, False
    step, why = _checks_step(f, land, repo)
    if step:
        return step, why, False
    for o in others:
        # One that has stopped may be there if GitHub refused to take its PR out.
        if repo in o.queued and repo not in o.merged and (o.status == "landing" or lives(o)):
            return "wait", f"the PR of {o.issue_repo} {o.number} is in the merge queue of {repo}", lives(o)
    return "enqueue", f"the PR in {repo} is green", False


def _must_stop(s: "FixSet", f: "Facts", land: LandFacts) -> str | None:
    """Why the landing may not go on: the approval is gone, or the PRs are not what was approved."""
    if f.approval == "withdrawn":
        return f"`{land.approval.removed_by}` withdrew the approval"
    if f.approval == "stranger":
        return f"`{f.approval_by}` set {APPROVE} last, and that is not a person who may approve"
    if f.approval not in ("valid", "taken"):
        return f"the label {APPROVE} is gone"
    for repo in (r for r in ORDER if r in s.prs and r not in s.merged):
        # Only a recorded landing commit may be there instead of what was approved.
        if s.heads[repo] not in (s.approved.get(repo), s.landed.get(repo)):
            return f"the commit of the PR in {repo} is not the approved one"
        if f.heads.get(repo) != s.heads[repo] and repo not in f.unrecorded:
            return f"somebody else pushed to the branch in {repo}"
        if not f.prs_open.get(repo) and repo not in f.prs_merged and repo not in land.merged:
            return f"the PR in {repo} was closed"
    return s.land_problem or None


def _pins_step(s: "FixSet", f: "Facts", land: LandFacts, repo: str) -> "tuple[Step | None, str]":
    """Whether the PR needs a run of land.yml first: for a landing commit, or only for the proof of
    the one that it has. Without a release to pin there is none."""
    mergeable, wanted = land.mergeable.get(repo), wanted_pins(s, land, repo)
    if mergeable is None:
        return "wait", f"GitHub does not know yet whether the PR in {repo} conflicts with master"
    if f.heads.get(repo) != s.heads[repo]:  # the pipeline's own, or the set had stopped
        return ("start_land" if wanted else "hand_over"), f"the newest commit in {repo} is not recorded"
    pins = land.pins.get(repo, {})
    if any(pins.get(name) != tag for name, tag in wanted.items()):
        if s.landed.get(repo) == s.heads[repo] and not wanted.keys() <= pins.keys():
            return "hand_over", f"the pins of the landing commit in {repo} cannot be read"  # else for ever
        tags = ", ".join(f"{name} {tag}" for name, tag in wanted.items())
        return "start_land", f"the PR in {repo} must pin {tags}"
    if not mergeable:
        return ("start_land" if wanted else "hand_over"), f"the PR in {repo} conflicts with master"
    if wanted and f.evidence == "missing" and (repo in land.busy or land.ci_ok.get(repo) != "failed"):
        return "start_land", f"the proof of the newest commit in {repo} was not made"
    return None, ""


def _checks_step(f: "Facts", land: LandFacts, repo: str) -> "tuple[Step | None, str]":
    """Whether the head of the PR is green. While a run goes on, `ci-ok` may be an older one."""
    if f.evidence == "failed":
        return "hand_over", f"the evidence failed for the newest commit in {repo}"
    if repo in land.busy:
        return "wait", f"CI has not finished in {repo}"
    if land.ci_ok.get(repo) == "failed":
        return "hand_over", f"CI failed in {repo}"
    if land.ci_ok.get(repo) != "passed":
        return "wait", f"there is no green ci-ok yet in {repo}"
    if f.evidence != "passed":
        return "wait", "the evidence is missing"
    if late := [c for c in required_checks(repo) if c not in land.reported.get(repo, ())]:
        return "wait", f"{', '.join(late)} is not green yet in {repo}"
    return None, ""


# --- releases ---


def waiting_for_release(
    sets: "Sequence[FixSet]", facts: Mapping[tuple[str, int], LandFacts], repo: str
) -> "list[FixSet]":
    """The landing sets that wait for a release of `repo` and may ask for one, the oldest first."""
    found = [
        s for s in sets
        if s.status == "landing" and (f := facts.get((s.issue_repo, s.number))) and unreleased(s, f) == repo
        and len(failed_releases(s, f, repo)) < RELEASE_TRIES
    ]  # fmt: skip
    return sorted(found, key=lambda s: (s.approved_at or s.updated, s.number))


def releases_due(
    sets: "Sequence[FixSet]", facts: Mapping[tuple[str, int], LandFacts], now: datetime,
    bump: "tuple[Bump, BumpFacts] | None" = None,
) -> list[str]:  # fmt: skip
    """The upstream repos to release now. One release is for all sets that wait for it, so it
    waits until no other landing set has its next PR there. The bump counts like a set, but
    a release waits for it only while it is in the merge queue: it must not hold up the sets."""
    from bugpipe.bump import REPO, waits_for_release  # it imports this module

    due = []
    landing = [s for s in sets if s.status == "landing"]
    for repo in UPSTREAM:
        b, b_facts = bump if bump and repo == REPO else (None, None)
        if not waiting_for_release(landing, facts, repo) and not (b and b_facts and waits_for_release(b, b_facts)):
            continue
        coming = any(
            next_repo(s, {**s.merged, **(f.merged if (f := facts.get((s.issue_repo, s.number))) else {})}) == repo
            for s in landing
        ) or (b is not None and b.status == "queued" and not b.stopping)
        runs = [r for x in facts.values() for r in x.releases.get(repo, ())] + [*(b_facts.releases if b_facts else ())]
        going = any(not r.done for r in runs)
        times = [s.release_asked[repo] for s in sets if repo in s.release_asked]
        if b and b.release_asked:
            times.append(b.release_asked)
        asked = any(now - at <= RELEASE_START for at in times)
        if not (coming or going or asked):
            due.append(repo)
    return due
