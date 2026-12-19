"""Sets of fix PRs: their record `sets.json`, and the decision about the next step.

`next_step` decides and changes nothing. `after` gives the set as it is once the
step was taken, also for `wait`. `save_sets` writes only what has changed. The order matters:

- Before a run is started, save. A run that did not start then counts as failed.
- After a comment, a label or a change of a draft, save. If the save fails, the next
  scan takes the same step again, and `comment_key` tells which comment is there already.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

from bugpipe.config import Config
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

Size = Literal["S", "M"]
SetStatus = Literal[
    "fixing",  # a fix round is under way, or must be started
    "reviewing",  # the PRs are drafts: short CI and the two reviews
    "full_ci",  # the PRs are no drafts any more
    "ready",  # a person was asked to merge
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
    "mark_ready",
    "back_to_draft",
    "announce_ready",
    "hand_over",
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
    base: Mapping[str, str]  # repo -> commit of master when the set was made; never changes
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

    def __post_init__(self) -> None:
        started = (self.started,) if self.started else ()
        for at in (self.updated, *started, *self.fix_starts, *self.blocked, *self.codex_asked):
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
    # Repos where the pipeline itself pushed the commits above the set's record, in a run whose
    # end was not recorded. Only read for a set that is fixing, or stopped while it was.
    unrecorded: frozenset[str] = frozenset()


def branch(s: FixSet) -> str:
    """The branch of the set, with the same name in every repository."""
    return f"bugfix/{s.issue_repo}-{s.number}"


def comment_key(s: FixSet, step: Step) -> str:
    """Names the comment of this step. `s` is the set before the step."""
    if step == "hand_over":
        return f"{step}-{s.hand_overs + 1}"
    if step == "announce_ready":
        return f"{step}-{s.round}"
    if step == "close":
        return step
    raise ValueError(f"no comment for the step {step!r}")


# --- changes of a set ---


def new_set(
    repo: IssueRepo, number: int, size: Size, base: Mapping[str, str], now: datetime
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
    )


def run_ended(
    s: FixSet,
    now: datetime,
    prs: Mapping[str, int] | None = None,
    heads: Mapping[str, str] | None = None,
    blocked: bool = False,
) -> FixSet:
    """The set after a run.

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
    s = replace(s, prs=prs, heads=heads, attempts=0, codex_asked=())
    if s.moved and all(heads.get(repo) == commit for repo, commit in s.moved.items()):
        return replace(s, status="reviewing", stopped_in=None, moved={})
    # A person may have closed the issue or stopped the set during the run.
    if s.status == "fixing":
        return replace(s, status="reviewing")
    if s.stopped_in == "fixing":
        return replace(s, stopped_in="reviewing")
    return s


def after(s: FixSet, step: Step, f: Facts, config: Config, now: datetime) -> FixSet:
    """The set once the step was taken. `f` are the facts that led to it."""
    if s.status == "needs_human" and (step != "wait" or _let_go(f, config)):
        s = _resumed(s, now)
    if step == "wait":
        # While a set is skipped, its clocks stand still.
        if s.status in _FIXING and _skipped(f, config):
            if s.blocked or now - s.updated >= SKIP_TIME:
                return replace(s, updated=now, codex_asked=(), blocked=())
        return s
    s = replace(s, updated=now)
    if step in ("start_fix_round", "back_to_draft") and s.status != "fixing":
        count = _open_findings(s, f)
        found = (*s.open_findings, count) if count else s.open_findings
        if count == 0:  # nothing is less, so the next count is the first to compare with
            found = ()
        s = replace(s, status="fixing", round=s.round + 1, attempts=0, open_findings=found)
    if step in ("start_fix_round", "start_review"):
        s = replace(s, started=now, attempts=s.attempts + 1)
    match step:
        case "start_fix_round":
            return replace(s, fix_starts=(*s.fix_starts, now))
        case "request_codex":
            return replace(s, codex_asked=(*s.codex_asked, now))
        case "mark_ready":
            return replace(s, status="full_ci")
        case "announce_ready":
            return replace(s, status="ready")
        case "hand_over":
            return replace(
                s,
                status="needs_human",
                stopped_in=s.status,
                hand_overs=s.hand_overs + 1,
                moved=_unknown_heads(s, f, config),
            )
        case "close":
            return replace(s, status="closed", stopped_in=None, moved={})
    return s


def _resumed(s: FixSet, now: datetime) -> FixSet:
    """The set after a person let it go on: all limits start again."""
    status = (s.stopped_in or "reviewing") if s.prs else "fixing"
    return replace(
        s,
        status=status,
        stopped_in=None,
        # A round that is still to be done is the first of the new ones.
        resumed_round=s.round - 1 if status == "fixing" else s.round,
        open_findings=(),
        started=None,
        attempts=0,
        blocked=(),
        codex_asked=(),
        moved={},
        updated=now,
    )


def _unknown_heads(s: FixSet, f: Facts, config: Config) -> dict[str, str]:
    """The moved heads, if they are why the set stops and a fix run may have pushed them."""
    if s.status != "fixing" or _stopped(f, config) or f.other_fix_prs or _gone(s, f):
        return {}
    return {repo: f.heads[repo] for repo in _moved(s, f) if repo in f.heads}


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


def next_step(s: FixSet, f: Facts, config: Config, now: datetime) -> tuple[Step, str]:
    """What to do now with the set, and why."""
    if s.status == "closed":
        return "wait", "the set is closed"
    if not f.issue_open:
        return "close", "the issue is closed"
    if s.prs and not any(f.prs_open.get(repo) for repo in s.prs):
        if all(repo in f.prs_merged for repo in s.prs):
            return "close", "all PRs are merged"
        return "close", "the PRs were closed"
    if _skipped(f, config):
        return "wait", "the issue has the label pipeline:skip"
    if s.status == "needs_human":
        step, reason = _decide(_resumed(s, now), f, config, now)
        # An accepted review helps only a set that is green with it. Anything else would
        # be started again and again, as the label `accept:review` stays.
        accepted = f.review_accepted and step in ("mark_ready", "announce_ready")
        if not _let_go(f, config) and not accepted:
            return "wait", "a person has to decide"
        return step, reason
    if _stopped(f, config) and s.status != "ready" and not f.review_accepted:
        return "hand_over", "the issue has the label needs-human"
    step, reason = _decide(s, f, config, now)
    if step in ("start_fix_round", "start_review") and s.blocked:
        # However long this lasts, no person can decide anything here. See `stuck_sets`.
        if now - s.blocked[-1] < RUN_TIME:
            return "wait", "Claude's usage limit stopped the last run less than 6 hours ago"
    if step == "wait" and s.status != "ready" and now - s.updated >= WAIT_TIME:
        return "hand_over", f"nothing has changed for 6 hours: {reason}"
    return step, reason


def _decide(s: FixSet, f: Facts, config: Config, now: datetime) -> tuple[Step, str]:
    """The next step of a set that is open and not stopped. The first rule that fits."""
    gone = _gone(s, f)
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
    moved = [r for r in _moved(s, f) if not (s.status == "fixing" and r in f.unrecorded)]
    # A fix run pushes some time before it records the new heads. It never overwrites
    # a commit of a person, and the next scan after its end sees that commit.
    if moved and not (under_way and s.status == "fixing"):
        return "hand_over", f"somebody else pushed to the branch in {', '.join(moved)}"
    if under_way:
        return "wait", "a run is under way"
    if s.status == "ready":
        return "wait", "a person has to merge the PRs"
    if s.status == "fixing":
        if s.round - s.resumed_round > config.rounds:
            return "hand_over", f"not green after {config.rounds} rounds"
        if s.attempts:
            return _try(s, "start_fix_round", "the last fix run did not finish")
        return "start_fix_round", f"round {s.round} is to be done"
    if not s.prs:
        return "hand_over", "the set has no PR"

    if f.evidence == "failed":
        return _fix(s, config, "the evidence failed")
    ci = f.full_ci if s.status == "full_ci" else f.ci
    if red := [repo for repo in s.prs if ci.get(repo) == "failed"]:
        return _fix(s, config, f"CI failed in {', '.join(red)}")
    if not f.review_accepted:
        if not _reviewed(f.claude, s.heads):
            # Also in full_ci, where it is missing if `accept:review` was withdrawn: else the
            # set would only wait, and be handed over every 6 hours.
            return _try(s, "start_review", "Claude's review of these commits is missing")
        if late := [repo for repo in s.prs if not _codex_reviewed(s, f, repo)]:
            return _codex(s, f, late, now)
        if _only_disputed(s, f):
            return "hand_over", "the fix disputes all open findings, and only a person can decide"
        if count := _open_findings(s, f):
            return _fix(s, config, f"{count} open finding{'s' if count > 1 else ''}", count)
    if waiting := [repo for repo in s.prs if ci.get(repo) != "passed"]:
        return "wait", f"CI has not finished in {', '.join(waiting)}"
    if f.evidence != "passed":
        return "wait", "the evidence is missing"
    return "announce_ready" if s.status == "full_ci" else "mark_ready", "everything is green"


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


def _try(s: FixSet, step: Step, reason: str) -> tuple[Step, str]:
    """Start a run of which there may have been some that failed."""
    if s.attempts >= FAILURES_TO_GIVE_UP:
        return "hand_over", f"{s.attempts} runs in a row did not work: {reason}"
    return step, reason


def _fix(
    s: FixSet, config: Config, reason: str, count: int | None = None
) -> tuple[Step, str]:
    """Another round, if there may be one. `count`: the findings, if they are the reason."""
    if s.status == "full_ci":
        return "back_to_draft", reason  # the limits are checked before the round starts
    if s.round - s.resumed_round >= config.rounds:
        return "hand_over", f"not green after {config.rounds} rounds: {reason}"
    tries = config.rounds_without_progress
    if count is not None and len(s.open_findings) >= tries:
        before, *since = (*s.open_findings, count)[-tries - 1 :]
        if min(since) >= before:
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


def _blocking(s: FixSet, f: Facts) -> list[Finding] | None:
    """What must be fixed, or None if a review of the current commits is missing."""
    if not _reviewed(f.claude, s.heads) or not all(_codex_reviewed(s, f, r) for r in s.prs):
        return None
    reviews = [f.claude, *(f.codex[repo] for repo in s.prs)]
    return [finding for r in reviews for finding in r.findings if finding.severity != "note"]


def _open_findings(s: FixSet, f: Facts) -> int | None:
    found = _blocking(s, f)
    return None if found is None else len(found)


def _only_disputed(s: FixSet, f: Facts) -> bool:
    """Whether another round can only repeat a dispute.

    Not in the round after which a person let the set go on: then the findings are to be fixed.
    """
    found = _blocking(s, f)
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
        Found(i.repo, i.number, f"it is confirmed and has the size {size}")
        for i in sorted(issues, key=lambda i: i.arrived)
        if (i.repo, i.number) not in had_one and (size := size_to_fix(i, config))
    ]
    return found[: max(0, slots)]


def size_to_fix(issue: OpenIssue, config: Config) -> Size | None:
    """The size of an issue that the pipeline may fix by itself, or None."""
    if issue.is_locked or issue.fix_prs:
        return None
    # Other people can set and remove labels in these repositories too.
    trusted = {config.app, *config.approvers}
    for label in STOP_LABELS:
        # A triage removes all labels of triage. That counts only for the App's own ones.
        own = issue.labelled_by.get(label) == config.app
        if _in_force(label, issue, trusted if own else set(config.approvers)):
            return None
    sizes = [label for label in issue.labels if label.startswith("size:")]
    if "confirmed" not in issue.labels or sizes not in (["size:S"], ["size:M"]):
        return None
    if not all(issue.labelled_by.get(label) in trusted for label in ("confirmed", *sizes)):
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
    return {f.name: _plain(getattr(s, f.name)) for f in fields(s)}


def from_json(item: Any) -> FixSet:
    """A set from `to_json`, checked as when sets.json is loaded. Raises ValueError."""
    return _fix_set(item)


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return dict(value) if isinstance(value, Mapping) else value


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
            else _one_of((*_FIXING, "ready"), item["stopped_in"])
        ),
        hand_overs=_int(item["hand_overs"], 0),
        moved=_by_repo(item["moved"], _text),
        evidence=_one_of(("missing", "passed", "failed"), item["evidence"]),
        fix_run=_int(item["fix_run"], 0),
        resolved=tuple(_resolved(x) for x in _list(item["resolved"])),
    )
    if s.prs.keys() != s.heads.keys():
        raise ValueError("prs and heads are of different repositories")
    return s


def _one_of(values: tuple[str, ...], value: Any) -> Any:
    if value not in values:
        raise ValueError("unknown value")
    return value


def _int(value: Any, least: int) -> int:
    if type(value) is not int or value < least:
        raise ValueError(f"not a number from {least}")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value:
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


def _time(value: Any) -> datetime:
    at = datetime.fromisoformat(_text(value))
    if at.utcoffset() is None:
        raise ValueError("a time needs a time zone")
    return at
