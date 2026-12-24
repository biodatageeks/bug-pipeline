"""Sets of fix PRs: their record `sets.json`, and the decision about the next step.

`next_step` decides and changes nothing. `after` gives the set as it is once the
step was taken, also for `wait`. `save_sets` writes only what has changed. The order matters:

- Before a run is started, save. A run that did not start then counts as failed.
- After a comment, a label or a change of a draft, save. If the save fails, the next
  scan takes the same step again, and `comment_key` tells which comment is there already.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

from bugpipe.config import Config
from bugpipe.land import (
    PROGRESS_TIME,
    RELEASE_START,
    RELEASING,
    ApprovalState,
    LandFacts,
    behind,
    land_step,
    last_progress,
    next_repo,
    unreleased,
)
from bugpipe.github import PIPELINE_REPO, STOP_LABELS, OpenIssue, Runner, run_gh
from bugpipe.limits import FAILURES_TO_GIVE_UP, require_zone
from bugpipe.reviews import Finding, Review
from bugpipe.scan import RUN_TIME, STUCK_TIME, Found, Stuck
from bugpipe.state import Record
from bugpipe.verdict import ISSUE_REPOS, IssueRepo

FILE = "sets.json"
# GitHub may list a run only some time after it was started.
START_TIME = timedelta(minutes=15)
CODEX_ASK_AGAIN = timedelta(minutes=60)
CODEX_TIME = timedelta(hours=3)
# So often is the time saved while a set is skipped. Each save is a commit.
SKIP_TIME = timedelta(hours=3)
# A set that waits longer than this for something other than a person needs one.
WAIT_TIME = timedelta(hours=6)
RELEASE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}")  # a final version of polars-bio, and its tag

# Why a push job may refuse a push: what it writes as its output, and the text for the hand-over. Only
# these texts reach a comment, none of an artifact or a log.
PUSH_REFUSALS = {
    "base": "a starting point of the patches is not on `master`",
    "newer": "a PR has a newer `master` than the one that the run started from",
    "landing": "a PR was brought up to date with `master` for the merge, so no fix round can go on from it",
    "update": "the update is not the merge of the PRs with `master`",
    "pull": "a PR is not the open PR of the pipeline for this set",
    "lock": "the checks refuse the new Cargo.lock",
    "patch": "the checks refuse a patch",
    "other": "the files of the run do not fit the set",
}

Size = Literal["S", "M"]
SetKind = Literal["bug", "feature"]
APPROVE_FEATURE = "approved:feature"  # a maintainer lets the pipeline build a feature request
SetStatus = Literal[
    "fixing",  # a fix round is under way, or must be started
    "reviewing",  # the PRs are drafts: short CI and the two reviews
    "full_ci",  # the PRs are no drafts any more
    "ready",  # a person was asked to merge, or to approve the merge by the pipeline
    "landing",  # an approver approved: the pipeline merges the PRs and waits for the release
    "needs_human",  # a person was asked to decide
    "closed",
]
_FIXING = ("fixing", "reviewing", "full_ci")  # what counts for `sets_fixing`

CiState = Literal["missing", "running", "passed", "failed"]
Step = Literal[
    "wait",
    "start_review",
    "request_codex",
    "start_fix_round",
    "start_update",  # start fix.yml without Claude: the PRs get the newest master
    "mark_ready",
    "back_to_draft",
    "announce_ready",
    "approve",
    "refuse_approval",
    "enqueue",  # put the next PR into the merge queue
    "start_land",  # start land.yml, which moves the next PR to the release
    "release",  # ask an upstream repo for a release
    "finish_landing",
    "hand_over",
    "clean_up",  # after a landing stopped: the approval label off, and the PRs out of the merge queue
    "close",
]


@dataclass(frozen=True)
class FixSet:
    """The PRs that fix one issue. An issue has one set at most, also after it was closed."""

    issue_repo: IssueRepo
    number: int
    size: Size
    status: SetStatus
    round: int  # 1 for the first patch
    base: Mapping[str, str]  # repo -> commit of master that the patches start from; moves with a push only
    prs: Mapping[str, int]  # repo -> number of its PR
    heads: Mapping[str, str]  # repo -> the commit the pipeline pushed last
    # How many findings were open when a round ended and another one was needed. Only
    # rounds with both reviews, since a person let the set go on or a round had none.
    open_findings: tuple[int, ...]
    updated: datetime  # when anything here changed
    started: datetime | None = None  # when the fix or review run under way was started
    attempts: int = 0  # runs since the last push or round, with the one under way
    # Every start of a fix run, for the limit of the day. Without blocked ones.
    fix_starts: tuple[datetime, ...] = ()
    # If Claude's usage limit stopped the last runs: when the first and the last of them ended.
    blocked: tuple[datetime, ...] = ()
    codex_asked: tuple[datetime, ...] = ()  # when Codex was asked to review `heads`
    resumed_round: int = 0  # rounds up to this one do not count for the limit
    stopped_in: SetStatus | None = None  # for `needs_human`: the status to go on with
    hand_overs: int = 0  # how often a person was asked to decide
    # For `needs_human`: the unknown commits that were the reason. They may turn out to be
    # the pipeline's own, if a run pushed them and ended before it could say so.
    moved: Mapping[str, str] = field(default_factory=dict)
    # The proof of the round that pushed `heads`, and the run of fix.yml that did it. Its
    # artifacts hold the patches, the answer and the proof for the next round and the review.
    evidence: Literal["missing", "passed", "failed"] = "missing"
    fix_run: int = 0
    # Threads of Codex that the App resolved, as "<repo> <thread id> <head>": Codex's review of
    # that head found nothing, but it leaves its threads open (codex.threads_to_resolve).
    resolved: tuple[str, ...] = ()
    # The approval of the merge, see land.py: the heads that were approved, by whom and when.
    # `approvals` counts the approvals and refusals, for the key of their comments.
    approved: Mapping[str, str] = field(default_factory=dict)  # repo -> head that was approved
    approved_by: str = ""
    approved_at: datetime | None = None
    approvals: int = 0
    # What landing has done so far. These three stay when a set goes on after a stop.
    merged: Mapping[str, str] = field(default_factory=dict)  # repo -> its commit on master
    tags: Mapping[str, str] = field(default_factory=dict)  # formats|functions -> release with it
    release_asked: Mapping[str, datetime] = field(default_factory=dict)  # holds up other sets too
    # And these belong to one approval.
    queued: Mapping[str, datetime] = field(default_factory=dict)  # when the PR was put into the queue
    landed: Mapping[str, str] = field(default_factory=dict)  # repo -> the landing commit that was pushed
    land_problem: str = ""  # why the last run of land.yml gave nothing to merge
    reached: Mapping[str, datetime] = field(default_factory=dict)  # progress -> when, see last_progress
    land_error: str = ""  # which call GitHub refused in the last scan, and why
    # Why the landing stops. Recorded before the first call of the hand-over, so that no scan takes
    # it back, whichever call fails. It stays until `clean_up` is done too.
    stopping: str = ""
    # While a run of fix.yml brings the set up to date with master, without a round of Claude. The
    # status stays. A run that is lost leaves it, so that the next one is such a run again.
    updating: bool = False
    # "<repo> <file>": where the last patch conflicts with master, until a push has solved it.
    conflicts: tuple[str, ...] = ()
    push_refused: str = ""  # why the last run could not push, a name in PUSH_REFUSALS
    # Of a closed set: its issue stays open until a release of polars-bio has the fix, see release.py.
    release_seen: str = ""  # the newest version on PyPI, or tag of the own repo, that was looked at; it lacks the fix
    release_done: bool = False  # the issue was closed for a release, or the pipeline leaves it alone
    release_refused: datetime | None = None  # when GitHub refused first to close it; why: `land_error`
    proposal_head: str = ""  # the approved commit, kept across implementation rounds
    proposal: str = ""  # validated change id for a spec-backed implementation
    kind: SetKind = "bug"  # direct feature approval or a PR with an approved proposal
    # The ids of the findings that `open_findings` counts, round by round. Codex's keep theirs while
    # the thread is open, and Claude's review keeps the id of one of its own that is still open. A
    # record from before the ids were kept has fewer: the rounds without them count as progress.
    open_ids: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self) -> None:
        started = (self.started,) if self.started else ()
        approved = (self.approved_at,) if self.approved_at else ()
        refused = (self.release_refused,) if self.release_refused else ()
        for at in (
            self.updated, *started, *approved, *refused, *self.fix_starts, *self.blocked, *self.codex_asked,
            *self.queued.values(), *self.release_asked.values(), *self.reached.values(),
        ):  # fmt: skip
            require_zone(at)


@dataclass(frozen=True)
class Facts:
    """What the scan reads from GitHub for one set.

    If something cannot be read, there are no facts: "missing" means that it is not there.
    """

    issue_open: bool
    issue_labels: frozenset[str]
    heads: Mapping[str, str]  # the commit each PR has now
    prs_open: Mapping[str, bool]
    other_fix_prs: tuple[int, ...]  # open fix PRs by people
    ci: Mapping[str, CiState]  # of the drafts: the short run, for the commits in `heads`
    evidence: Literal["missing", "passed", "failed"]  # for the commits in `heads`
    claude: Review  # one for the whole set
    codex: Mapping[str, Review]  # one for each PR
    running: bool  # a fix or review run of this set is under way
    # The full run for these commits, which counts once the PRs are no drafts any more.
    # formats and functions have one run only, so it is both.
    full_ci: Mapping[str, CiState] = field(default_factory=dict)
    # Label -> who removed it last, as in OpenIssue. Without a name, it was not a maintainer.
    removed_by: Mapping[str, str] = field(default_factory=dict)
    prs_merged: frozenset[str] = frozenset()  # repos whose PR was merged
    # A name in `approvers` set `accept:review` after the commits in `heads` were pushed.
    review_accepted: bool = False
    # What the label `approved:merge` on the lead PR means, read only while landing is on.
    approval: ApprovalState = "none"
    approval_by: str = ""  # who set it
    approval_at: datetime | None = None  # when
    # Repos where the pipeline itself pushed the commits above the set's record, in a run whose
    # end was not recorded. Only read for a set that is fixing, or stopped while it was, or landing.
    unrecorded: frozenset[str] = frozenset()
    # Repos whose CI never started for the commit in `heads`, as GitHub cannot merge the PR.
    conflicting: frozenset[str] = frozenset()
    # For a ready set only while landing is on. For one that stopped while landing: what merged.
    land: LandFacts | None = None


def branch(s: FixSet) -> str:
    """The branch of the set, with the same name in every repository."""
    prefix = "spec" if s.proposal else "bugfix"
    return f"{prefix}/{s.issue_repo}-{s.number}"


def comment_key(s: FixSet, step: Step, at: datetime | None = None) -> str:
    """Names the comment of this step. `s` is the set before the step.

    `at`: for the approval and its refusal, the time of the label event they answer. A label that
    is set again is another event, so it gets its comment; the same event never gets two.
    """
    if step == "hand_over":
        return f"{step}-{s.hand_overs + 1}"
    if step == "announce_ready":
        return f"{step}-{s.round}"
    if step in ("approve", "refuse_approval"):
        if at is None:
            raise ValueError(f"the comment of {step!r} needs the time of the label event")
        return f"{step}-{int(at.timestamp())}"  # the digits of a key of a comment
    if step in ("close", "finish_landing"):
        return step
    raise ValueError(f"no comment for the step {step!r}")


# --- changes of a set ---


def new_set(
    repo: IssueRepo,
    number: int,
    size: Size,
    base: Mapping[str, str],
    now: datetime,
    kind: SetKind = "bug",
) -> FixSet:
    """A set whose first fix run is started now."""
    return FixSet(
        issue_repo=repo,
        number=number,
        size=size,
        status="fixing",
        round=1,
        base=base,
        prs={},
        heads={},
        open_findings=(),
        updated=now,
        started=now,
        attempts=1,
        fix_starts=(now,),
        kind=kind,
    )


def run_ended(
    s: FixSet,
    now: datetime,
    prs: Mapping[str, int] | None = None,
    heads: Mapping[str, str] | None = None,
    blocked: bool = False,
    base: Mapping[str, str] | None = None,
    complete: bool = True,
) -> FixSet:
    """The set after a run. `base`: what the pushed patches start from, if the run says so.
    Not `complete`: the push stopped half way. Then an update is still to be done.

    Only a fix run that pushed has PRs and heads: those of the whole set, also where it
    pushed nothing. They may come late, when the run counts as lost already. Whether a
    review run worked shows in the facts, when Claude's review is there. `blocked`: Claude's
    usage limit stopped the run, so it does not count and is started again later.
    """
    pushed = prs is not None or heads is not None
    if blocked and pushed:
        raise ValueError("a blocked run pushed nothing")
    if blocked:
        counted = s.started is not None
        return replace(
            s,
            started=None,
            updated=now,
            blocked=(*s.blocked[:1], now),
            attempts=max(0, s.attempts - counted),
            fix_starts=tuple(at for at in s.fix_starts if at != s.started),
        )
    s = replace(s, started=None, updated=now, blocked=())
    if not pushed:
        return s
    prs, heads = prs or {}, heads or {}
    if not prs or prs.keys() != heads.keys() or not prs.keys() >= s.prs.keys():
        raise ValueError("a fix run must name all PRs of the set and their heads")
    if s.updating and not complete:
        return replace(s, prs=prs, heads=heads, base=base or s.base)
    # The push put the PRs back to draft, and a draft has no full CI. Only `mark_ready` takes them out
    # of draft, and that comes from `reviewing`.
    drafted = ("fixing", "full_ci") if s.updating else ("fixing",)
    s = replace(
        s, prs=prs, heads=heads, attempts=0, codex_asked=(), updating=False, conflicts=(), base=base or s.base
    )
    if s.moved and all(heads.get(repo) == commit for repo, commit in s.moved.items()):
        return replace(s, status="reviewing", stopped_in=None, moved={})
    # A person may have closed the issue or stopped the set during the run.
    if s.status in drafted:
        return replace(s, status="reviewing")
    if s.stopped_in in drafted:
        return replace(s, stopped_in="reviewing")
    return s


def land_ended(
    s: FixSet, now: datetime, head: tuple[str, str] | None, evidence: str, problem: str
) -> FixSet:
    """The set after a run of land.yml that has ended.

    `head`: the repo and the landing commit that the run pushed, and `evidence` the proof of it.
    They count also if the set was handed over during the run, as in `run_ended`. `problem`: why
    there is nothing to merge, which stops the landing. Without both, the run counts as lost, and
    also one whose proof is "missing": the next one makes it, and `attempts` ends that.
    """
    landing = s.status == "landing"
    # Of a set that stopped, `updated` stays the time of the stop: which merges were the queue's
    # is decided by it.
    s = replace(s, started=None, updated=now if landing else s.updated)
    if head:
        repo, commit = head
        if repo not in s.prs:
            raise ValueError(f"the set has no PR in {repo}")
        return replace(
            s, heads={**s.heads, repo: commit}, landed={**s.landed, repo: commit},
            evidence=evidence, attempts=s.attempts if evidence == "missing" else 0, land_problem="",
        )  # type: ignore[arg-type]  # fmt: skip
    return replace(s, land_problem=problem) if landing and problem else s


def after(
    s: FixSet, step: Step, f: Facts, config: Config, now: datetime, landing: Sequence[FixSet] = ()
) -> FixSet:
    """The set once the step was taken. `f` are the facts that led to it, and `landing` the sets
    that are landing, as for `next_step`."""
    s = _merged_late(s, f)
    if step == "clean_up":
        if s.status == "needs_human":
            return replace(s, stopping="", queued={}, updated=now)
        return replace(_noted(s, f.land, now), queued={}, updated=now)  # the comment is still to come
    if s.status == "needs_human" and (step != "wait" or _let_go(f, config)):
        s = _resumed(s, now)
    if step == "wait":
        # While a set is skipped, its clocks stand still.
        if s.status in _FIXING and _skipped(f, config):
            if s.blocked or now - s.updated >= SKIP_TIME:
                return replace(s, updated=now, codex_asked=(), blocked=())
        if s.status == "landing" and f.land:
            noted = _noted(s, f.land, now)
            if now - last_progress(noted) >= SKIP_TIME and behind(s, f, landing, now):
                noted = replace(noted, reached={**noted.reached, "behind": now})
            noted = replace(noted, land_error=_refused(noted, step, f.land))
            return s if noted == s else replace(noted, updated=now)
        return s
    if s.status == "landing":
        s = replace(_noted(s, f.land, now), land_error="")
    s = replace(s, updated=now)
    if step in ("start_fix_round", "back_to_draft"):
        s = replace(s, updating=False)  # the round starts from the newest master too, if that is needed
    if step == "back_to_draft" and s.status == "ready":
        s = replace(s, resumed_round=s.round, open_findings=(), open_ids=())  # it was green: all rounds again
    if step in ("start_fix_round", "back_to_draft") and s.status != "fixing":
        found = _findings(s, f)
        if found:
            ids = tuple(x.id for x in found)
            s = replace(s, open_findings=(*s.open_findings, len(ids)), open_ids=(*s.open_ids, ids))
        elif found is not None:  # none is open, so no finding can stay open from before
            s = replace(s, open_findings=(), open_ids=())
        s = replace(s, status="fixing", round=s.round + 1, attempts=0)
    if step in ("start_fix_round", "start_update", "start_review", "start_land"):
        s = replace(s, started=now, attempts=s.attempts + 1, push_refused="")
    match step:
        case "start_fix_round":
            return replace(s, fix_starts=(*s.fix_starts, now))
        case "start_update":
            return replace(s, updating=True)
        case "request_codex":
            return replace(s, codex_asked=(*s.codex_asked, now))
        case "mark_ready":
            return replace(s, status="full_ci")
        case "announce_ready":
            return replace(s, status="ready")
        case "approve":
            return replace(
                s,
                status="landing",
                approved=dict(s.heads),
                approved_by=f.approval_by,
                approved_at=f.approval_at,
                approvals=s.approvals + 1,
                attempts=0,  # those of the reviews do not count for land.yml
                started=None,
                landed={},
                land_error="",
                reached={"approved": now},
                # An older request holds nothing up any more.
                release_asked={repo: at for repo, at in s.release_asked.items() if now - at <= RELEASE_START},
            )
        case "refuse_approval":
            return replace(s, approvals=s.approvals + 1)
        case "enqueue":
            repo = next_repo(s, s.merged)
            if repo is None or f.land is None:
                raise ValueError("the set has no PR to queue")
            # The time of the facts: the PR may leave the queue before this is recorded.
            return _counted(replace(s, queued={**s.queued, repo: f.land.at or now}), now)
        case "start_land":
            return replace(s, reached={"landing run": now, **s.reached})
        case "release":
            repo = unreleased(s, f.land) if f.land else None
            if repo is None:
                raise ValueError("the set waits for no release")
            return replace(
                s, release_asked={**s.release_asked, repo: now}, reached={f"asked {repo}": now, **s.reached}
            )
        case "finish_landing":
            return replace(s, status="closed", release_done=not ends_fixed(s, f))
        case "hand_over":
            if s.status == "landing":  # the next approval starts with nothing but what was merged
                # A label that was set before the stop is none, see `used_approval`. `queued` is for clean_up.
                s = replace(s, approved={}, approved_at=now, land_problem="")
            return replace(
                s,
                status="needs_human",
                stopped_in=s.status,
                hand_overs=s.hand_overs + 1,
                moved=_unknown_heads(s, f, config),
            )
        case "close":
            return replace(s, status="closed", stopped_in=None, moved={}, release_done=not ends_fixed(s, f))
    return s


def _noted(s: FixSet, land: LandFacts | None, now: datetime) -> FixSet:
    """The set with what GitHub says about its landing. A PR that only GitHub knows to be in the
    queue was put there in a scan whose record was lost."""
    if land is None:
        return s
    queued = {repo: at for repo, at in s.queued.items() if repo in land.queued or repo in land.removed}
    for repo in land.queued - queued.keys():
        queued[repo] = land.at or now
    s = replace(s, merged={**s.merged, **land.merged}, tags={**s.tags, **land.tags}, queued=queued)
    return _counted(s, now)


def _counted(s: FixSet, now: datetime) -> FixSet:
    """The set with the progress that it made since the last time."""
    parts = {"merged": s.merged, "released": s.tags, "landed": s.landed, "queued": s.queued}
    new = {f"{what} {repo}": now for what, repos in parts.items() for repo in repos}
    return replace(s, reached={**new, **s.reached})


def _refused(s: FixSet, step: Step, land: LandFacts) -> str:
    """What GitHub refused in the last scan, if that is still what holds the set up."""
    if s.land_error.startswith(RELEASING):
        repo = unreleased(s, land)
        going = repo and any(not r.done for r in land.releases.get(repo, ()))
        return s.land_error if repo and not going else ""
    return s.land_error if step in ("enqueue", "finish_landing") else ""


def ends_fixed(s: FixSet, f: Facts) -> bool:
    """Whether a set that ends now has all its PRs merged and an open issue, which then waits for a release."""
    merged = {*s.merged, *f.prs_merged, *(f.land.merged if f.land else ())}
    return f.issue_open and bool(s.prs) and s.prs.keys() <= merged


def _finished(s: FixSet, land: LandFacts | None, now: datetime) -> bool:
    """Whether everything of the landing set is merged and released."""
    if land is None:
        return False
    s = _noted(s, land, now)
    return next_repo(s, s.merged) is None and unreleased(s, land) is None


def _merged_late(s: FixSet, f: Facts) -> FixSet:
    """A set that stopped while landing, with a PR that the queue merged before it was taken out."""
    if s.status != "needs_human" or s.stopped_in != "landing" or f.land is None:
        return s
    return replace(s, merged={**s.merged, **f.land.merged})


def _resumed(s: FixSet, now: datetime) -> FixSet:
    """The set after a person let it go on: all limits start again."""
    status = (s.stopped_in or "reviewing") if s.prs else "fixing"
    # It needs a new approval, and goes on with what was merged and released already.
    landed = status == "landing"
    if landed:
        status = "ready"
    return replace(
        s,
        status=status,
        approved={} if landed else s.approved,
        queued={},
        stopped_in=None,
        # A round that is still to be done is the first of the new ones.
        resumed_round=s.round - 1 if status == "fixing" else s.round,
        open_findings=(),
        open_ids=(),
        started=None,
        attempts=0,
        blocked=(),
        codex_asked=(),
        moved={},
        updated=now,
    )


def _unknown_heads(s: FixSet, f: Facts, config: Config) -> dict[str, str]:
    """The moved heads, if they are why the set stops and a fix run may have pushed them."""
    if not _pushes(s) or _stopped(f, config) or f.other_fix_prs or _gone(s, f):
        return {}
    return {repo: f.heads[repo] for repo in _moved(s, f) if repo in f.heads}


def without_label(s: FixSet, f: Facts, config: Config, accept: bool = False) -> tuple[Step, str]:
    """What the set would do next if it were handed over now and a maintainer then removed
    `needs-human`, while all else stays as it is. `accept`: with `accept:review` too. For a landing
    set with a new approval, as it needs one."""
    now = s.updated
    if s.status == "landing" and (f.land is None or f.land.off):
        return "hand_over", "landing is switched off"
    stopped = replace(after(s, "hand_over", f, config, now), stopping="", queued={})
    f = replace(
        f, issue_labels=f.issue_labels - {"needs-human"}, running=False, review_accepted=accept or f.review_accepted,
        removed_by={**f.removed_by, "needs-human": config.approvers[0]},
    )  # fmt: skip
    if s.status != "landing" or f.land is None:
        return next_step(stopped, f, config, now)
    if s.land_problem:  # the next run of land.yml finds it again
        return "hand_over", s.land_problem
    f = replace(
        f, approval="valid", approval_by=config.approvers[0], approval_at=now + timedelta(seconds=1),
        land=replace(f.land, queued=frozenset(), removed={}),
    )  # fmt: skip
    step, reason = next_step(stopped, f, config, now)
    if step != "approve":
        return step, reason
    return land_step(after(stopped, step, f, config, now), f, (), now)


# --- the decision ---


def _let_go(f: Facts, config: Config) -> bool:
    """Whether a maintainer removed `needs-human`. Triage removes it too, as the App."""
    return (
        "needs-human" not in f.issue_labels
        and f.removed_by.get("needs-human") in config.approvers
    )


def _stopped(f: Facts, config: Config) -> bool:
    """Whether `needs-human` stops a set that goes on. The App may have removed it then."""
    return _in_force("needs-human", f, {config.app, *config.approvers})


def _skipped(f: Facts, config: Config) -> bool:
    return _in_force("pipeline:skip", f, set(config.approvers))


def _in_force(label: str, seen: Facts | OpenIssue, trusted: set[str]) -> bool:
    """Whether the label is there, or was removed by somebody who may not do that."""
    labels = seen.issue_labels if isinstance(seen, Facts) else seen.labels
    return label in labels or seen.removed_by.get(label) not in {None, *trusted}


def next_step(
    s: FixSet, f: Facts, config: Config, now: datetime, landing: Sequence[FixSet] = ()
) -> tuple[Step, str]:
    """What to do now with the set, and why. `landing`: all sets that are landing, see land_step."""
    if s.status == "closed":
        return "wait", "the set is closed"
    s = _merged_late(s, f)
    lands = s.status == "landing" and f.land is not None
    if not f.issue_open:
        if s.stopping and lands and _finished(s, f.land, now):
            return "hand_over", s.stopping  # it says what is left, and `close` does not
        if not s.stopping and lands and (done := land_step(s, f, landing, now))[0] == "finish_landing":
            return _in_time(s, f, *done, landing, now)  # its last comment says more
        return "close", "the issue is closed"
    if s.prs and not any(f.prs_open.get(repo) for repo in s.prs):
        if not all(repo in f.prs_merged for repo in s.prs):
            return "close", "the PRs were closed"
        # If the pipeline merged them, the release and the last comment are still to come.
        if not (lands or s.prs.keys() <= s.merged.keys()):
            return "close", "all PRs are merged"
    if s.stopping:
        if s.status == "landing":
            return "hand_over", s.stopping
        return "clean_up", "the landing stopped, and its label or its PR in the merge queue is still there"
    if s.status == "landing" and (f.land is None or f.land.off):
        return "hand_over", "landing is switched off"
    if _skipped(f, config):
        # Its PR may be in the merge queue, and would merge.
        step = "hand_over" if s.status == "landing" else "wait"
        return step, "the issue has the label pipeline:skip"
    if s.status == "needs_human":
        if _let_go(f, config) and _finished(s, f.land, now):
            return "close", "all PRs are merged"
        step, reason = _decide(_resumed(s, now), f, config, now, landing)
        # An accepted review helps only a set that is green with it. Anything else would
        # be started again and again, as the label `accept:review` stays.
        accepted = f.review_accepted and step in ("mark_ready", "announce_ready")
        if not _let_go(f, config) and not accepted:
            return "wait", "a person has to decide"
        return step, reason
    # needs-human always stops a landing set: nothing may be merged against it.
    if _stopped(f, config) and s.status != "ready" and (s.status == "landing" or not f.review_accepted):
        return "hand_over", "the issue has the label needs-human"
    step, reason = _decide(s, f, config, now, landing)
    if step in ("start_fix_round", "start_review", "start_update") and s.blocked:
        # However long this lasts, no person can decide anything here. See `stuck_sets`.
        if now - s.blocked[-1] < RUN_TIME:
            return "wait", "Claude's usage limit stopped the last run less than 6 hours ago"
    if s.status == "landing":
        return _in_time(s, f, step, reason, landing, now)
    if step == "wait" and s.status != "ready" and now - s.updated >= WAIT_TIME:
        return "hand_over", f"nothing has changed for 6 hours: {reason}"
    return step, reason


def _in_time(
    s: FixSet, f: Facts, step: Step, reason: str, landing: Sequence[FixSet], now: datetime
) -> tuple[Step, str]:
    """The step of a landing set, or `hand_over` if it made no progress for 6 hours."""
    if f.land is None:
        raise ValueError("the facts of the landing are missing")
    # With what this scan found: a set whose PR has just merged goes on.
    if step == "hand_over" or now - last_progress(_noted(s, f.land, now)) < PROGRESS_TIME:
        return step, reason
    if behind(s, f, landing, now):
        return step, reason
    refused = _refused(s, step, f.land)
    if step == "finish_landing":
        left = refused or "the last label and comment, and deleting the branches"
        return "hand_over", f"everything is merged and released, and only this failed for 6 hours: {left}"
    return "hand_over", f"no progress for 6 hours: {reason}" + (f". This failed last: {refused}" if refused else "")


def _decide(
    s: FixSet, f: Facts, config: Config, now: datetime, landing: Sequence[FixSet] = ()
) -> tuple[Step, str]:
    """The next step of a set that is open and not stopped. The first rule that fits."""
    if s.status == "landing":
        return land_step(s, f, landing, now)
    # PRs that the pipeline merged while landing are no hand-over: the set goes on without them.
    gone = [repo for repo in _gone(s, f) if repo not in s.merged]
    if s.status == "ready" and gone and f.prs_merged.issuperset(gone):
        # The other PRs are moved to the new release by hand, so their heads may change.
        return "wait", "a person is merging the PRs"
    if f.other_fix_prs:
        prs = ", ".join(f"#{n}" for n in f.other_fix_prs)
        return "hand_over", f"a person opened a fix PR: {prs}"
    if gone:
        return "hand_over", f"the PR in {', '.join(gone)} was closed or merged"
    under_way = _under_way(s, f, now)
    # The next fix run pushes on top of the pipeline's own commits (pulls.own_commits).
    moved = [
        repo
        for repo in _moved(s, f)
        if repo not in s.merged and not (_pushes(s) and repo in f.unrecorded)
    ]
    # A fix run pushes some time before it records the new heads. It never overwrites
    # a commit of a person, and the next scan after its end sees that commit.
    if moved and not (under_way and _pushes(s)):
        return "hand_over", f"somebody else pushed to the branch in {', '.join(moved)}"
    if under_way:
        return "wait", "a run is under way"
    if s.status == "ready":
        if _stopped(f, config):
            return "wait", "the issue has the label needs-human"
        if not f.review_accepted and _reviewed(f.claude, s.heads) and (count := len(f.claude.findings)):
            # It became ready when notes did not count yet. Also if somebody has approved it since.
            return "back_to_draft", f"{count} open finding{'s' if count > 1 else ''}"
        if f.approval in ("valid", "stranger", "too_early") and used_approval(s, f):
            return "refuse_approval", "approved:merge is from an approval that was used already"
        if f.approval == "valid":
            return "approve", f"{f.approval_by} approved the merge"
        if f.approval in ("stranger", "too_early"):
            return "refuse_approval", _refusal(f)
        return "wait", "a person has to merge the PRs"
    if s.status == "fixing":
        if s.round - s.resumed_round > config.rounds:
            ends = f": the PRs{_where(s)}" if s.conflicts else ""
            return "hand_over", f"not green after {config.rounds} rounds{ends}"
        if s.attempts:
            return _try(s, "start_fix_round", "the last fix run did not finish")
        return "start_fix_round", f"round {s.round} is to be done"
    if not s.prs:
        return "hand_over", "the set has no PR"
    if s.conflicts:
        return _fix(s, config, "the PRs")
    if s.updating:
        return _try(s, "start_update", "the last update with master did not finish")

    if f.evidence == "failed":
        return _fix(s, config, "the evidence failed")
    ci = f.full_ci if s.status == "full_ci" else f.ci
    if red := [repo for repo in s.prs if ci.get(repo) == "failed"]:
        return _fix(s, config, f"CI failed in {', '.join(red)}")
    if f.conflicting:
        # Before the reviews, which would be of commits that cannot stay.
        return _try(s, "start_update", f"GitHub cannot merge the PR in {', '.join(sorted(f.conflicting))}")
    if not f.review_accepted:
        if not _reviewed(f.claude, s.heads):
            # Also in full_ci, where it is missing if `accept:review` was withdrawn: else the
            # set would only wait, and be handed over every 6 hours.
            return _try(s, "start_review", "Claude's review of these commits is missing")
        if late := [repo for repo in s.prs if not _codex_reviewed(s, f, repo)]:
            return _codex(s, f, late, now)
        if _only_disputed(s, f):
            return "hand_over", "the fix disputes all open findings, and only a person can decide"
        if found := _findings(s, f):
            count = len(found)
            return _fix(s, config, f"{count} open finding{'s' if count > 1 else ''}", [x.id for x in found])
    if waiting := [repo for repo in s.prs if ci.get(repo) != "passed"]:
        return "wait", f"CI has not finished in {', '.join(waiting)}"
    if f.evidence != "passed":
        return "wait", "the evidence is missing"
    return "announce_ready" if s.status == "full_ci" else "mark_ready", "everything is green"


def used_approval(s: FixSet, f: Facts) -> bool:
    """Whether the label is from an event that is not newer than the last approval: that one was
    answered already, whatever happened since (a stop, a new start)."""
    return f.approval_at is not None and s.approved_at is not None and f.approval_at <= s.approved_at


def _refusal(f: Facts) -> str:
    if f.approval == "too_early":
        return f"{f.approval_by} set approved:merge before the newest commit was pushed"
    return f"{f.approval_by} may not approve a merge"


def _gone(s: FixSet, f: Facts) -> list[str]:
    return [repo for repo in s.prs if not f.prs_open.get(repo)]


def _moved(s: FixSet, f: Facts) -> list[str]:
    return [repo for repo in s.prs if f.heads.get(repo) != s.heads.get(repo)]


def _under_way(s: FixSet, f: Facts, now: datetime) -> bool:
    """Whether a run may still end. After 6 hours it counts as failed.

    Also after 15 minutes, if GitHub lists no run. So `Facts.running` must count runs that
    still wait for a machine.
    """
    if s.started is None:  # started by hand and not recorded yet, or at its very end
        return f.running and now - s.updated < RUN_TIME
    return now - s.started < (RUN_TIME if f.running else START_TIME)


def _pushes(s: FixSet) -> bool:
    """Whether a run of this set pushes to its branches."""
    return s.status == "fixing" or s.updating


def _where(s: FixSet) -> str:
    """The files that conflict with master, for a reason. `_conflict` has checked their names."""
    names = [f"`{x}`" for x in s.conflicts[:20]]
    more = f" and {len(s.conflicts) - 20} more" if len(s.conflicts) > 20 else ""
    return f" conflict with master in {', '.join(names)}{more}" if names else ""


def _try(s: FixSet, step: Step, reason: str) -> tuple[Step, str]:
    """Start a run of which there may have been some that failed."""
    if s.conflicts:
        reason += f": the PRs{_where(s)}"
    if s.attempts >= FAILURES_TO_GIVE_UP:
        why = f". The last push was refused: {PUSH_REFUSALS[s.push_refused]}" if s.push_refused else ""
        return "hand_over", f"{s.attempts} runs in a row did not work: {reason}{why}"
    return step, reason


def _fix(
    s: FixSet, config: Config, reason: str, found: Sequence[str] = ()
) -> tuple[Step, str]:
    """Another round, if there may be one. `found`: the ids of the findings, if they are the reason.

    No progress is a finding that is still open after the last `rounds_without_progress` rounds.
    """
    reason += _where(s)
    if s.status == "full_ci":
        return "back_to_draft", reason  # the limits are checked before the round starts
    if s.round - s.resumed_round >= config.rounds:
        return "hand_over", f"not green after {config.rounds} rounds: {reason}"
    tries = config.rounds_without_progress
    if found and len(s.open_ids) >= tries and set(found).intersection(*s.open_ids[-tries:]):
        return "hand_over", f"no progress in {tries} rounds: {reason}"
    return "start_fix_round", reason


def _codex(s: FixSet, f: Facts, late: list[str], now: datetime) -> tuple[Step, str]:
    """`late` are the repos without a review by Codex for the current commit."""
    where = ", ".join(late)
    silent = [r for r in late if r not in f.codex or not _is_for(f.codex[r], {r: s.heads[r]})]
    # Codex never reviews by itself, also not when a draft is marked as ready: so in full_ci
    # too it is asked, at most twice for the same commits. That is the case when accept:review
    # was set before Codex answered and was then withdrawn.
    if not silent and not s.codex_asked:
        return "wait", f"Codex has not finished in {where}"
    if not s.codex_asked:
        return "request_codex", f"Codex's review is missing in {where}"
    first, last = s.codex_asked[0], s.codex_asked[-1]
    if silent and now - first >= CODEX_ASK_AGAIN and len(s.codex_asked) == 1:
        return "request_codex", f"no answer from Codex in {where}, so it is asked once more"
    # The second request may be late too, if there was no scan for some time.
    if now - first >= CODEX_TIME and now - last >= CODEX_ASK_AGAIN:
        whys = dict.fromkeys(f.codex[r].why for r in late if r in f.codex and f.codex[r].why)
        return "hand_over", "; ".join([f"no answer from Codex for 3 hours in {where}", *whys])
    return "wait", f"Codex has not finished in {where}"


def _is_for(review: Review, heads: Mapping[str, str]) -> bool:
    """Whether the review is there, done or not, and is about exactly these commits."""
    return review.status != "missing" and all(
        review.commits.get(repo) == commit for repo, commit in heads.items()
    )


def _reviewed(review: Review, heads: Mapping[str, str]) -> bool:
    return review.status == "done" and _is_for(review, heads)


def _codex_reviewed(s: FixSet, f: Facts, repo: str) -> bool:
    return repo in f.codex and _reviewed(f.codex[repo], {repo: s.heads[repo]})


def _findings(s: FixSet, f: Facts) -> list[Finding] | None:
    """What must be fixed, notes too, or None if a review of the current commits is missing."""
    if not _reviewed(f.claude, s.heads) or not all(_codex_reviewed(s, f, r) for r in s.prs):
        return None
    reviews = [f.claude, *(f.codex[repo] for repo in s.prs)]
    return [finding for r in reviews for finding in r.findings]


def _only_disputed(s: FixSet, f: Facts) -> bool:
    """Whether another round can only repeat a dispute.

    Not in the round after which a person let the set go on: then the findings are to be fixed.
    """
    found = _findings(s, f)
    return bool(found) and all(x.disputed for x in found) and s.round > s.resumed_round


def stuck_sets(sets: list[FixSet], now: datetime) -> list[Stuck]:
    """The sets whose runs have all been blocked for too long, like `stuck` in scan.py."""
    return [
        Stuck(s.issue_repo, s.number, s.blocked[0])
        for s in sets
        # A run that is going on may be the first one that works again.
        if s.status in _FIXING and not s.started and s.blocked
        if now - s.blocked[0] > STUCK_TIME
    ]


# --- new sets ---


def rounds_left(sets: list[FixSet], config: Config, now: datetime) -> int:
    """How many fix runs may still start on the UTC day of `now`, for new and for old sets."""
    require_zone(now)
    today = now.astimezone(UTC).date()
    used = sum(at.astimezone(UTC).date() == today for s in sets for at in s.fix_starts)
    return max(0, config.fix_rounds_per_day - used)


def sets_to_start(
    issues: list[OpenIssue], sets: list[FixSet], config: Config, now: datetime
) -> list[Found]:
    """The issues that get a set now, the oldest first, within the limits."""
    slots = min(
        config.sets_fixing - sum(s.status in _FIXING for s in sets),
        config.sets_open - sum(s.status != "closed" for s in sets),
        rounds_left(sets, config, now),
    )
    had_one = {(s.issue_repo, s.number) for s in sets}
    found = [
        Found(i.repo, i.number, _why(kind_of(i), size))
        for i in sorted(issues, key=lambda i: i.arrived)
        if (i.repo, i.number) not in had_one and (size := size_to_fix(i, config))
    ]
    return found[: max(0, slots)]


def kind_of(issue: OpenIssue) -> SetKind:
    """A confirmed issue is a bug, whatever else it has. Only without that, the label of a feature counts."""
    return "feature" if "confirmed" not in issue.labels and APPROVE_FEATURE in issue.labels else "bug"


def _why(kind: SetKind, size: Size) -> str:
    what = "an approved feature request" if kind == "feature" else "confirmed"
    return f"it is {what} and has the size {size}"


def may_start(issue: OpenIssue, config: Config) -> bool:
    if issue.is_locked or issue.fix_prs:
        return False
    # Other people can set and remove labels in these repositories too.
    trusted = {config.app, *config.approvers}
    for label in STOP_LABELS:
        # A triage removes all labels of triage. That counts only for the App's own ones.
        own = issue.labelled_by.get(label) == config.app
        if _in_force(label, issue, trusted if own else set(config.approvers)):
            return False
    return True


def size_to_fix(issue: OpenIssue, config: Config) -> Size | None:
    """The size of an issue that the pipeline may fix or build by itself, or None."""
    if not may_start(issue, config) or "approved:spec" in issue.labels:
        return None
    sizes = [label for label in issue.labels if label.startswith("size:")]
    if sizes not in (["size:S"], ["size:M"]):
        return None
    if kind_of(issue) == "feature":
        # Like `confirmed`, `enhancement` and the size come from the App or a maintainer. The approval
        # comes from a maintainer only: the App's own label never counts.
        if "enhancement" not in issue.labels:
            return None
        if issue.labelled_by.get(APPROVE_FEATURE) not in config.approvers:
            return None
        needed = ("enhancement", *sizes)
    elif "confirmed" in issue.labels:
        needed = ("confirmed", *sizes)
    else:
        return None
    trusted = {config.app, *config.approvers}
    if not all(issue.labelled_by.get(label) in trusted for label in needed):
        return None
    return "S" if sizes == ["size:S"] else "M"


# --- the record ---


class Sets(Record):
    """`sets.json`. Closed sets stay in it: their issues must not get another set."""

    def __init__(self, repo: str = PIPELINE_REPO, runner: Runner = run_gh) -> None:
        super().__init__(FILE, repo, runner)
        self._saved: list[FixSet] | None = None

    def load_sets(self) -> list[FixSet]:
        self._saved = None
        self._saved = self.load(_parse)
        return list(self._saved)

    def save_sets(self, sets: list[FixSet]) -> None:
        """Replace the version that was loaded, if something has changed.

        Raises StateConflict like `State`; `_update_sets` in cli.py deals with it and with a
        save whose answer is lost. Raises ValueError for sets that could not be
        loaded again, which would stop all of them.
        """
        if sets == self._saved:
            return
        items = [to_json(s) for s in sets]
        if _parse(json.loads(json.dumps(items))) != sets:
            raise ValueError("the sets would change when they are saved")
        self.save(items)
        self._saved = list(sets)


def to_json(s: FixSet) -> dict[str, Any]:
    """One set as it is in sets.json, for example to pass it from one job to another."""
    # Fields that came with landing or later, `kind` and `open_ids`, are left out while they hold their default.
    # That is no way back by itself: the first scan may note `release_seen` already, which stays for good. Code from
    # d5f8b38 on drops such fields when it reads them, and loses them when it saves. Code before that
    # refuses the file. For both see "Going back to an older version" in docs/setup.md.
    return {
        f.name: _plain(getattr(s, f.name))
        for f in fields(s)
        if f.name not in _OMITTED_AT_DEFAULT or getattr(s, f.name) != _default_of(f)
    }


def from_json(item: Any) -> FixSet:
    """A set from `to_json`, checked as when sets.json is loaded. Raises ValueError."""
    return _fix_set(item)


_LANDING_FIELDS = frozenset({
    "approved", "approved_by", "approved_at", "approvals", "merged", "tags", "queued",
    "release_asked", "landed", "land_problem",
    "reached", "land_error", "stopping", "updating", "conflicts", "push_refused",
    "release_seen", "release_done", "release_refused",
})  # fmt: skip


# A bug's JSON stays as it was before kinds, and one without findings as before their ids.
_OMITTED_AT_DEFAULT = _LANDING_FIELDS | {"kind", "open_ids", "proposal", "proposal_head"}


def _default_of(f: Any) -> Any:
    return f.default if f.default is not MISSING else f.default_factory()


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return {k: _plain(v) for k, v in value.items()} if isinstance(value, Mapping) else value


def _parse(items: list[Any]) -> list[FixSet]:
    sets = [_fix_set(item) for item in items]
    if len({(s.issue_repo, s.number) for s in sets}) < len(sets):
        raise ValueError("an issue has more than one set")  # they would share a branch
    return sets


def _defaults() -> dict[str, Any]:
    """What a record may lack that was written before these fields were added."""
    found = {}
    for f in fields(FixSet):
        if f.default is not MISSING:
            found[f.name] = _plain(f.default)
        elif f.default_factory is not MISSING:
            found[f.name] = f.default_factory()
    return found


_RESOLVED = re.compile(r"(polars-bio|formats|functions) [A-Za-z0-9_=-]{1,100} [0-9a-f]{40}")
_CONFLICT = re.compile(r"(?:polars-bio|formats|functions) [A-Za-z0-9._+/?-]{1,200}")


def _conflict(item: Any) -> str:
    if not isinstance(item, str) or not _CONFLICT.fullmatch(item):
        raise ValueError("a file with a conflict has an unknown form")
    return item


def _resolved(item: Any) -> str:
    if not isinstance(item, str) or not _RESOLVED.fullmatch(item):
        raise ValueError("a resolved thread has an unknown form")
    return item


def _fix_set(item: Any) -> FixSet:
    if not isinstance(item, dict):
        raise ValueError("a set is not a table")
    # A newer version may have written the file, and this code may run after a revert. A field that
    # it does not know is dropped, so one new field does not stop all sets. The next save writes all
    # sets without such fields: what the newer version noted in them is lost for good.
    names = [f.name for f in fields(FixSet)]
    item = {name: value for name, value in (_defaults() | item).items() if name in names}
    if missing := [name for name in names if name not in item]:
        raise ValueError(f"a set lacks {', '.join(missing)}")
    # A status that it does not know stops all sets, on purpose. Left out, the issue would get a second
    # set with the same branches. Read as another status, nobody would be told that a PR of it may be
    # in a merge queue, which this code does not watch. So a person has to look first.
    for status in (item["status"], item["stopped_in"]):
        if isinstance(status, str) and status not in get_args(SetStatus):
            where = f"{item['issue_repo']} #{item['number']}"
            raise ValueError(f"{where}: this version does not know the status {status!r}")
    s = FixSet(
        issue_repo=_one_of(ISSUE_REPOS, item["issue_repo"]),
        number=_int(item["number"], 1),
        size=_one_of(get_args(Size), item["size"]),
        status=_one_of(get_args(SetStatus), item["status"]),
        round=_int(item["round"], 1),
        base=_by_repo(item["base"], _text),
        prs=_by_repo(item["prs"], lambda n: _int(n, 1)),
        heads=_by_repo(item["heads"], _text),
        open_findings=tuple(_int(n, 0) for n in _list(item["open_findings"])),
        updated=_time(item["updated"]),
        started=None if item["started"] is None else _time(item["started"]),
        attempts=_int(item["attempts"], 0),
        fix_starts=tuple(_time(at) for at in _list(item["fix_starts"])),
        blocked=tuple(_time(at) for at in _list(item["blocked"])),
        codex_asked=tuple(_time(at) for at in _list(item["codex_asked"])),
        resumed_round=_int(item["resumed_round"], 0),
        stopped_in=(
            None
            if item["stopped_in"] is None
            else _one_of((*_FIXING, "ready", "landing"), item["stopped_in"])
        ),
        hand_overs=_int(item["hand_overs"], 0),
        moved=_by_repo(item["moved"], _text),
        evidence=_one_of(("missing", "passed", "failed"), item["evidence"]),
        fix_run=_int(item["fix_run"], 0),
        resolved=tuple(_resolved(x) for x in _list(item["resolved"])),
        approved=_by_repo(item["approved"], _text),
        approved_by=_string(item["approved_by"]),
        approved_at=None if item["approved_at"] is None else _time(item["approved_at"]),
        approvals=_int(item["approvals"], 0),
        merged=_by_repo(item["merged"], _text),
        tags=_by_repo(item["tags"], _text),
        queued=_by_repo(item["queued"], _time),
        release_asked=_by_repo(item["release_asked"], _time),
        landed=_by_repo(item["landed"], _text),
        land_problem=_string(item["land_problem"]),
        reached=_times(item["reached"]),
        land_error=_string(item["land_error"]),
        stopping=_string(item["stopping"]),
        updating=_bool(item["updating"]),
        conflicts=tuple(_conflict(x) for x in _list(item["conflicts"])),
        # A cause that only a newer version knows is left out: it is a text for a comment, and stops no set.
        push_refused=item["push_refused"] if item["push_refused"] in [*PUSH_REFUSALS] else "",
        release_seen=_string(item["release_seen"]),
        release_done=_bool(item["release_done"]),
        release_refused=None if item["release_refused"] is None else _time(item["release_refused"]),
        proposal=_string(item["proposal"]),
        proposal_head=_string(item["proposal_head"]),
        kind=_one_of(get_args(SetKind), item["kind"]),
        open_ids=tuple(tuple(_text(id) for id in _list(found)) for found in _list(item["open_ids"])),
    )
    if s.proposal or s.proposal_head:
        if (s.kind != "feature" or s.issue_repo != "polars-bio" or set(s.prs) != {"polars-bio"}
                or not re.fullmatch(r"[a-z][a-z0-9-]{1,79}", s.proposal)
                or not re.fullmatch(r"[0-9a-f]{40}", s.proposal_head)):
            raise ValueError("invalid proposal")
    # The tag of a release, such as v1.17.3, only for a set that waits for its own repo (release.own_repo).
    own = s.issue_repo in ("formats", "functions") and s.issue_repo in s.prs
    seen = s.release_seen.removeprefix("v") if own else s.release_seen
    if s.release_seen and not RELEASE.fullmatch(seen):
        raise ValueError("a version has an unknown form")
    if not s.tags.keys() <= {"formats", "functions"}:
        raise ValueError("a tag is of a repository without releases")
    if s.prs.keys() != s.heads.keys():
        raise ValueError("prs and heads are of different repositories")
    return s


def _one_of(values: tuple[str, ...], value: Any) -> Any:
    if value not in values:
        raise ValueError("unknown value")
    return value


def _bool(value: Any) -> bool:
    if type(value) is not bool:
        raise ValueError("not true or false")
    return value


def _int(value: Any, least: int) -> int:
    if type(value) is not int or value < least:
        raise ValueError(f"not a number from {least}")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("not a text")
    return value


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("not a text")
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("not a list")
    return value


def _by_repo(value: Any, check: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("not a table")
    return {_one_of(ISSUE_REPOS, repo): check(v) for repo, v in value.items()}


def _times(value: Any) -> dict[str, datetime]:
    if not isinstance(value, dict):
        raise ValueError("not a table")
    return {_text(name): _time(at) for name, at in value.items()}


def _time(value: Any) -> datetime:
    at = datetime.fromisoformat(_text(value))
    if at.utcoffset() is None:
        raise ValueError("a time needs a time zone")
    return at
