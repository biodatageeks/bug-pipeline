"""The sets of fixes in the workflows.

`scan.yml` reads the facts of each open set (`read_facts`), and `plan` decides the steps:
runs of `fix.yml`, `review.yml` and `land.yml` are recorded and started at once; comments, labels,
drafts, the merge queue and releases are carried out by a job with the PR App's key (`carry_out`),
and recorded after it (`record_done`). These workflows record their start and end here too. The
same job reports the checks of merge_checks.py on all open PRs (`due_checks`, `report_checks`), and
puts the other PRs that `approved:merge` approves into the merge queue (`queue_labelled`).

Every record goes through `_update_sets` in cli.py, which may call a change again on newer
sets. So the functions that change sets decide and do nothing else.
"""

import http.client
import json
import re
import tempfile
import threading
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any, Literal

from bugpipe import bump, release, specs
from bugpipe.bump import Bump, BumpAction, BumpFacts
from bugpipe.codex import read_codex, threads_to_resolve
from bugpipe.comment import DISCLAIMER
from bugpipe.config import Config
from bugpipe.fix_answer import free_text
from bugpipe.github import (
    PIPELINE_REPO,
    CheckRun,
    GhError,
    GitHub,
    Issue,
    LabelEvents,
    MergeState,
    OpenIssue,
    PrTalk,
    PullState,
    Runner,
    Unreadable,
    WorkflowRun,
    download_artifact,
    artifact_names,
    run_gh,
    workflow_runs,
)
from bugpipe.land import (
    APPROVE,
    ORDER,
    RELEASING,
    UPSTREAM,
    Approval,
    PROGRESS_TIME,
    LandFacts,
    ApprovalState,
    approval_state,
    failed_releases,
    last_progress,
    left_queue,
    next_repo,
    releases_due,
    unreleased,
    waiting_for_release,
)
from bugpipe.evidence import landing_state, load_proof, proof_state
from bugpipe.merge_checks import (
    managed,
    APPROVAL_CHECK,
    BASE,
    PINS_CHECK,
    OpenPull,
    Report,
    due_reports,
    is_bump,
    reading_order,
    to_queue,
    wanted_reports,
)
from bugpipe.cargo_lock import NoIndex
from bugpipe.pulls import GitError, InvalidLock, Pulls, PublishError, check_bump, ready_text, set_marker, unrecorded, change_word
from bugpipe.release import FIXED, IssueState, ReleaseAction
from bugpipe.repin import set_pins
from bugpipe.reviews import Finding, Review
from bugpipe.sets import (
    _FIXING,
    _finished,
    _noted,
    CiState,
    Facts,
    FixSet,
    SetKind,
    Step,
    after,
    branch,
    comment_key,
    ends_fixed,
    from_json,
    kind_of,
    land_ended,
    new_set,
    next_step,
    rounds_left,
    run_ended,
    sets_to_start,
    size_to_fix,
    to_json,
    used_approval,
    without_label,
)
from bugpipe.state import NoRecord, Record, StateConflict, _text
from bugpipe.verdict import ISSUE_REPOS

FIX = "fix.yml"
REVIEW = "review.yml"
LAND = "land.yml"
CI_OK = "ci-ok"  # the required check that sums up CI, in all three repos
ACCEPT = "accept:review"
RUNS_SINCE = timedelta(days=2)  # runs of a set that can still matter
# The repos whose full CI is a run of its own, started when a draft becomes ready. formats and
# functions have one run only, so it is both.
FULL_CI_REPOS = frozenset({"polars-bio"})
# A run of these Apps is CI. Others, such as Codex, review and do not test.
CI_APPS = frozenset({"github-actions"})
_RED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"})
APP_STEPS = (
    "mark_ready", "back_to_draft", "announce_ready", "approve", "refuse_approval", "enqueue", "release",
    "finish_landing", "hand_over", "clean_up", "close",
)  # fmt: skip
REVIEW_TRIES = 3  # how many review runs are looked at for Claude's review
# The artifacts that fix.yml and review.yml keep, and that later runs read.
ROUND_ARTIFACT = "fix"  # fix.json, findings.json, patches/<repo>.patch
PROOF_ARTIFACT = "proof"  # plan.json, proof.json, result.json, runs/
# Of the stages of the push, the last first. In land.yml heads-1 is the push, and heads-2 the same
# with the digest of the patches that the proof tests.
HEADS_ARTIFACTS = ("heads-3", "heads-2", "heads-1")
CLAUDE_ARTIFACT = "claude-review"  # review.json, kept after the App has answered Codex
# The checks of merge_checks.py. The first scan has about 150 to write, and GitHub limits how much
# is written in a minute and in an hour: the rest is for the next scans.
REPORTS_PER_SCAN = 40
EXACT_SECONDS = 60.0  # for the check that the commit of the bump is exactly the bump
PYPI = "https://pypi.org/pypi/polars-bio/json"
PYPI_MOST = 10_000_000  # bytes of its answer, which has 160 kB for 31 versions
REPORTS_SECONDS = 180.0  # after that no more manifests are read for them in this scan


def fix_title(repo: str, number: int) -> str:
    """The `run-name` of fix.yml, without a dry run."""
    return f"fix {repo} {number}"


def review_title(repo: str, number: int) -> str:
    return f"review {repo} {number}"


def land_title(repo: str, number: int) -> str:
    return f"land {repo} {number}"


def lead(s: FixSet) -> str | None:
    """The repo of the first PR, which gets the labels of the set."""
    return next((r for r in ORDER if r in s.prs), None)


# --- what the loop reads and writes ---


class Reader:
    """What the loop reads from GitHub, with the token of a workflow. Tests replace it."""

    def __init__(self, config: Config, runner: Runner, hub: GitHub | None = None) -> None:
        self.config = config
        self.runner = runner
        self.hub = hub or GitHub(config, runner=runner)
        self._runs: dict[str, list[WorkflowRun]] = {}
        self._talks: dict[tuple[str, int], PrTalk] = {}
        self._pins: dict[tuple[str, str], dict[str, str]] = {}

    def issue(self, repo: str, n: int) -> Issue:
        return self.hub.issue(repo, n)

    def open_issues(self, repo: str) -> list[OpenIssue]:
        return self.hub.open_issues(repo)

    def labels(self, repo: str, n: int) -> LabelEvents:
        return self.hub.label_events(repo, n)

    def fix_prs(self, repo: str, n: int) -> list[int]:
        return self.hub.open_fix_prs(repo, n)

    def pull(self, repo: str, n: int) -> PullState:
        return self.hub.pull(repo, n)

    def checks(self, repo: str, commit: str) -> list[CheckRun]:
        return self.hub.check_runs(repo, commit)

    def job_log(self, repo: str, job_id: int) -> str:
        return self.hub.job_log(repo, job_id)

    def ready_at(self, repo: str, n: int) -> datetime | None:
        """When the PR was last marked as ready for review."""
        path = f"repos/{self.config.repos[repo]}/issues/{n:d}/events?per_page=100"
        from bugpipe.github import _run

        pages = _run(self.runner, path, ["api", "--method", "GET", path, "--paginate", "--slurp"])
        times = [
            datetime.fromisoformat(e["created_at"])
            for page in pages
            for e in page
            if e.get("event") == "ready_for_review"
        ]
        return max(times, default=None)

    def commit_time(self, repo: str, commit: str) -> datetime:
        return self.hub.commit_time(repo, commit)

    def unrecorded(self, s: FixSet, repo: str, head: str) -> bool:
        """Whether the pipeline itself pushed `head` on top of what the set has recorded."""
        return unrecorded(self.runner, self.config, s, repo, head)

    def newest(self, repo: str) -> str:
        return self.hub.newest_commit(repo)

    def _talk(self, repo: str, n: int) -> PrTalk:
        if (repo, n) not in self._talks:
            self._talks[repo, n] = self.hub.pr_talk(repo, n)
        return self._talks[repo, n]

    def codex(self, repo: str, n: int, head: str, now: datetime) -> Review:
        return read_codex(self._talk(repo, n), repo, head, self.config, now)

    def resolvable(self, repo: str, n: int, head: str, now: datetime) -> tuple[str, ...]:
        """Codex's threads that the App may resolve, see codex.threads_to_resolve."""
        return threads_to_resolve(self._talk(repo, n), head, self.config, now)

    def runs(self, file: str, now: datetime) -> list[WorkflowRun]:
        if file not in self._runs:
            self._runs[file] = workflow_runs(self.runner, file, now - RUNS_SINCE)
        return self._runs[file]

    def merge_state(self, repo: str, n: int) -> MergeState:
        return self.hub.merge_state(repo, n)

    def open_pulls(self, repo: str) -> list[OpenPull]:
        return self.hub.open_pulls(repo)

    def read_pins(self, p: OpenPull) -> OpenPull:
        return self.hub.read_pins(p)

    def pushed_at(self, p: OpenPull) -> datetime | None:
        return self.hub.pushed_at(p)

    def own_checks(self, repo: str, commit: str) -> dict[str, str]:
        return self.hub.own_checks(repo, commit)

    def runs_under_way(self, repo: str, commit: str) -> bool:
        return self.hub.runs_under_way(repo, commit)

    def release_runs(self, repo: str, since: datetime) -> list[WorkflowRun]:
        return self.hub.release_runs(repo, since)

    def release_with(self, repo: str, commit: str) -> str | None:
        return self.hub.release_with(repo, commit)

    def newest_tag(self, repo: str) -> str | None:
        return self.hub.newest_tag(repo)

    def newest_release(self, repo: str) -> str | None:
        return self.hub.newest_release(repo)

    def release_on_master(self, repo: str, tag: str) -> bool:
        return self.hub.release_on_master(repo, tag)

    def branch_head(self, repo: str, name: str) -> str | None:
        return self.hub.branch_head(repo, name)

    def locked_tags(self, repo: str, upstream: str) -> frozenset[str]:
        return self.hub.locked_tags(repo, upstream)

    def is_exact_bump(self, b: Bump) -> bool | None:
        """Whether the recorded head is exactly the bump. None if that cannot be found out now."""
        if b.head is None:
            return False
        with tempfile.TemporaryDirectory() as folder:
            try:
                check_bump(Pulls(self.config, self.config.app, self.runner, work=Path(folder)), b.tag, b.head)
            except (PublishError, InvalidLock) as e:
                print(f"The commit of the bump is not exactly the bump: {e}")
                return False
            except (NoIndex, GitError, GhError) as e:
                print(f"The commit of the bump could not be checked: {e}")
                return None
        return True

    def tag_commit(self, repo: str, tag: str) -> str:
        return self.hub.tag_commit(repo, tag)

    def has_commit(self, repo: str, commit: str, ref: str) -> bool:
        return self.hub.has_commit(repo, commit, ref)

    def locked_pins(self, repo: str, upstream: str, ref: str) -> frozenset[tuple[str, str]]:
        return self.hub.locked_pins(repo, upstream, ref)

    def pypi(self) -> bytes:
        """PyPI's answer about polars-bio, see `newest_version`. One try: the next scan asks again.
        Raises OSError, HTTPException or ValueError."""
        request = urllib.request.Request(PYPI, headers={"User-Agent": "release-check"})
        with urllib.request.urlopen(request, timeout=20) as found:
            data = found.read(PYPI_MOST + 1)
        if len(data) > PYPI_MOST:
            raise ValueError("a very long answer")
        return data

    def pins(self, repo: str, commit: str) -> dict[str, str]:
        """What the manifests pin at a commit. Empty if that is not one tag or commit for each repo."""
        if (repo, commit) not in self._pins:
            try:
                self._pins[repo, commit] = set_pins(self.hub.manifests(repo, commit))
            except ValueError:
                self._pins[repo, commit] = {}
        return self._pins[repo, commit]

    def artifact(self, run: int, name: str, folder: Path) -> bool:
        """Put the artifact into the folder. False if the run has no such artifact any more."""
        if name not in artifact_names(self.runner, run):
            return False
        download_artifact(self.runner, run, name, folder)
        return True


class Bumps(Record):
    """`bumps.json`: a list with the newest bump (bump.py). The file is made with the first one."""

    def __init__(self, repo: str = PIPELINE_REPO, runner: Runner = run_gh) -> None:
        super().__init__(bump.FILE, repo, runner)

    def load_bumps(self) -> list[bump.Bump]:
        try:
            return self.load(bump.parse)
        except NoRecord:
            return []

    def save_bumps(self, bumps: list[bump.Bump]) -> None:
        items = [bump.to_json(b) for b in bumps]
        if bump.parse(json.loads(json.dumps(items))) != bumps:
            raise ValueError("the bump would change when it is saved")
        if self._sha:
            return self.save(items)
        try:
            self._sha = self._put(_text(items))
        except GhError as e:
            if e.status in (409, 422):  # it is there after all
                raise StateConflict(f"{self.file} was made by another run") from e
            raise


class Writer:
    """What the job with the PR App's key does to issues and PRs. Tests replace it."""

    def __init__(self, config: Config, login: str, runner: Runner) -> None:
        self.config = config
        self.hub = GitHub(config, login, runner)

    def add_labels(self, repo: str, n: int, labels: Sequence[str]) -> None:
        self.hub.add_labels(repo, n, labels)

    def remove_label(self, repo: str, n: int, label: str) -> None:
        self.hub.remove_label(repo, n, label)

    def comment_once(self, repo: str, n: int, key: str, text: str) -> bool:
        """Post the comment unless the App posted the one with this key already."""
        marker = set_marker(key)
        if not text.startswith(marker + "\n"):
            raise ValueError("the text must start with the marker of its key")
        if any(self.hub.is_own(c, marker + "\n") for c in self.hub.comments(repo, n)):
            return False
        self.hub.post_comment(repo, n, marker, text)
        return True

    def set_draft(self, repo: str, n: int, draft: bool) -> None:
        pull = self.hub.pull(repo, n)
        if pull.open and pull.draft != draft:
            self.hub.set_draft(pull.node_id, draft)

    def delete_branch(self, repo: str, name: str, head: str) -> bool:
        """Delete the set's branch if it is still where the pipeline left it. Somebody else's
        commit stays: the hand-over of the next set says what to do with it."""
        found = self.hub.branch_head(repo, name)
        if found != head:
            return False
        self.hub.delete_branch(repo, name)
        return True

    def delete_bump_branch(self, b: Bump) -> None:
        """Delete the branch of the bump, which closes its PR. No error if it is gone already."""
        if not self.delete_branch(bump.REPO, bump.BRANCH, b.head or "") and self.hub.branch_head(bump.REPO, bump.BRANCH):
            raise Changed("another commit is on it")

    def labels(self, repo: str, n: int) -> LabelEvents:
        return self.hub.label_events(repo, n)

    def issue(self, repo: str, n: int) -> Issue:
        return self.hub.issue(repo, n)

    def enqueue(self, repo: str, n: int, head: str, s: FixSet) -> None:
        """Put the PR of the landing set into the merge queue, only with this head, and only if the
        approval, read again, still holds for it. Fine if it is there already."""
        pull = self.hub.pull(repo, n)
        if not pull.open or pull.head != head:
            raise Changed("the PR has changed since the scan")
        if head not in (s.approved.get(repo), s.landed.get(repo)):
            raise Changed("the commit is not the approved one")
        first = lead(s)
        if s.status != "landing" or not first or _read_label(self, first, s.prs[first], None, self.config)[0] != "valid":
            raise Changed("the approval is not valid any more")
        self._queue(repo, n, pull)

    def enqueue_bump(self, b: Bump) -> None:
        """Put the PR of the bump into the merge queue, only if it is still what the record says: no
        person approves it."""
        if b.pr is None or b.status != "waiting" or b.stopping:
            raise Changed("the bump does not wait for the merge queue")
        pull = self.hub.pull(bump.REPO, b.pr)
        if not pull.open or pull.head != b.head:
            raise Changed("the PR has changed since the scan")
        if (pull.author, pull.branch, pull.base) != (self.config.app, bump.BRANCH, BASE):
            raise Changed("the PR is not the one of the bump")
        self._queue(bump.REPO, b.pr, pull)

    def enqueue_labelled(self, q: "Queued") -> None:
        """Put a PR that is not the pipeline's into the merge queue, only with this head, and only
        if `approved:merge` is still the label of the approver that the scan found. Fine if it is
        there already. The App's green check on the head was reported before."""
        pull = self.hub.pull(q.repo, q.number)
        if not pull.open or pull.head != q.head or pull.draft or pull.base != BASE:
            raise Changed("the PR has changed since the scan")
        if pull.author == self.config.app:
            raise Changed("a PR of the pipeline is queued only by its own steps")
        state, a = _read_label(self, q.repo, q.number, None, self.config)
        if not a.present or a.at != q.at or a.by is None or a.by.lower() not in {x.lower() for x in self.config.approvers}:
            raise Changed("approved:merge has changed since the scan")
        if left_queue(self.hub.merge_state(q.repo, q.number).removals, q.at, self.config):
            raise Changed("the PR left the merge queue after approved:merge")
        self._queue(q.repo, q.number, pull)

    def _queue(self, repo: str, n: int, pull: PullState) -> None:
        try:
            self.hub.enqueue(pull.node_id, pull.head)
        except GhError:
            if not self.hub.merge_state(repo, n).queued:
                raise

    def dequeue(self, repo: str, n: int) -> None:
        """Take the PR out of the merge queue. Fine if it is not there."""
        try:
            self.hub.dequeue(self.hub.pull(repo, n).node_id)
        except GhError:
            if self.hub.merge_state(repo, n).queued:
                raise

    def start_release(self, repo: str) -> None:
        if repo not in UPSTREAM:
            raise ValueError("only the upstream repos are released by the pipeline")
        self.hub.start_release(repo)

    def close_issue(self, repo: str, n: int) -> None:
        if self.hub.issue(repo, n).is_open:
            self.hub.close_issue(repo, n)

    def resolve(self, repo: str, n: int, head: str, threads: Sequence[str], now: datetime) -> None:
        """Resolve Codex's threads, after this job checked again, with its own token, that it may.

        All or none: if the PR has changed since the scan, the next scan decides again.
        """
        talk = self.hub.pr_talk(repo, n)
        if not set(threads) <= set(threads_to_resolve(talk, head, self.config, now)):
            raise Changed("the PR has changed since the scan")
        for thread in threads:
            self.hub.resolve_thread(thread)


class Changed(Exception):
    """What a step was planned for is not so any more."""


# --- the facts ---


@dataclass(frozen=True)
class StoredReview:
    """Claude's review as review.yml keeps it in its artifact."""

    round: int
    heads: Mapping[str, str]
    findings: tuple[Finding, ...]  # Claude's open ones, blocking or notes
    decisions: tuple[dict[str, str], ...] = ()  # id, decision, reason


@dataclass(frozen=True)
class Seen:
    """The facts of a set, and what a later job needs to know about them."""

    facts: Facts
    claude: StoredReview | None
    red: Mapping[str, tuple[str, ...]]  # repo -> names of the failed checks that count
    red_runs: Mapping[str, tuple[CheckRun, ...]] = field(default_factory=dict)  # the same, as runs
    # repo -> Codex's threads to resolve, because its review of the head found nothing
    resolve: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def failed_runs(checks: Sequence[CheckRun]) -> tuple[CheckRun, ...]:
    """The newest run of each check of CI that failed, by name."""
    return tuple(sorted(
        (c for c in _newest(checks, None).values() if c.status == "completed" and c.conclusion in _RED),
        key=lambda c: c.name,
    ))  # fmt: skip


def ci_state(checks: Sequence[CheckRun], since: datetime | None = None) -> tuple[CiState, tuple[str, ...]]:
    """The state of CI from the check runs of a commit, and the names that failed.

    For each name only the newest run counts, as a run started again replaces it, and nothing
    of a run of CI that was cancelled for a newer one. With `since`, only runs that started
    after it.
    """
    newest = _newest(checks, since)
    if not newest:
        return "missing", ()
    red = tuple(sorted(n for n, c in newest.items() if c.status == "completed" and c.conclusion in _RED))
    if red:
        return "failed", red
    if any(c.status != "completed" for c in newest.values()):
        return "running", ()
    return "passed", ()


def ci_ok_state(checks: Sequence[CheckRun]) -> CiState:
    """The state of the check that sums up CI. Not the one of a run that a newer one replaced."""
    return ci_state([c for c in without_replaced(checks) if c.name == CI_OK])[0]


def without_replaced(checks: Sequence[CheckRun]) -> list[CheckRun]:
    """The checks without those of a run of CI that GitHub cancelled for a newer one.

    A push and an edit of the PR's text start two runs within a second. The cancelled one leaves
    checks that the newer one may never replace by name: a red `ci-ok`, until the newer run
    ends, and jobs whose matrix was never made. The newer run is one of the same workflow, so it
    has a check of the same name. Without one, the cancelled run counts: nothing else tells of it.
    It also counts if a job of it failed by itself. Fail-fast cancels the other jobs then, and the
    newer run may be one of another workflow with a job of the same name. A red `ci-ok` is no such
    job: it only sums up the cancelled ones.
    """
    names: dict[tuple[str, int], set[str]] = {}
    for c in checks:
        names.setdefault((c.app, c.suite), set()).add(c.name)
    cancelled = {(c.app, c.suite) for c in checks if c.conclusion == "cancelled"}
    cancelled -= {
        (c.app, c.suite) for c in checks if c.conclusion in ("failure", "timed_out") and c.name != CI_OK
    }
    replaced = {
        (app, suite)
        for app, suite in cancelled
        if any(a == app and s > suite and names[a, s] & names[app, suite] for a, s in names)
    }
    return [c for c in checks if (c.app, c.suite) not in replaced]


def _newest(checks: Sequence[CheckRun], since: datetime | None) -> dict[str, CheckRun]:
    newest: dict[str, CheckRun] = {}
    for c in without_replaced(checks):
        if c.app not in CI_APPS or since and (c.started is None or c.started < since):
            continue
        old = newest.get(c.name)
        if old is None or (c.started or datetime.min.replace(tzinfo=UTC)) >= (
            old.started or datetime.min.replace(tzinfo=UTC)
        ):
            newest[c.name] = c
    return newest


def _ours(runs: Sequence[WorkflowRun], title: str, since: datetime | None = None) -> list[WorkflowRun]:
    return [r for r in runs if r.title == title and (since is None or r.created >= since)]


def running(r: Reader, s: FixSet, now: datetime) -> bool:
    """Whether a run of the set is under way, also one that waits for a machine."""
    return any(not run.done and run.title == title for file, title in _titles(s) for run in r.runs(file, now))


def _titles(s: FixSet) -> list[tuple[str, str]]:
    """The workflows that work on a set, and how the runs of each for this set are called."""
    named = ((FIX, fix_title), (REVIEW, review_title), (LAND, land_title))
    return [(file, title(s.issue_repo, s.number)) for file, title in named]


def claude_review(r: Reader, s: FixSet, now: datetime) -> StoredReview | None:
    """Claude's review of the current heads, from the newest review runs."""
    if not s.heads:
        return None
    done = [x for x in _ours(r.runs(REVIEW, now), review_title(s.issue_repo, s.number)) if x.done]
    for run in done[:REVIEW_TRIES]:
        with tempfile.TemporaryDirectory() as temp:
            if not r.artifact(run.id, CLAUDE_ARTIFACT, Path(temp)):
                continue
            stored = load_review(Path(temp) / "review.json", s)
        if stored and dict(stored.heads) == dict(s.heads):
            return stored
    return None


def load_review(file: Path, s: FixSet) -> StoredReview | None:
    """The review in an artifact, or None if it does not fit the set."""
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        if (data["issue_repo"], data["number"]) != (s.issue_repo, s.number):
            return None
        findings = tuple(_finding(f) for f in data["findings"])
        decisions = tuple(
            {k: str(d[k]) for k in ("id", "decision", "reason")} for d in data["decisions"]
        )
        heads = {str(k): str(v) for k, v in data["heads"].items()}
        return StoredReview(int(data["round"]), heads, findings, decisions)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _finding(item: Any) -> Finding:
    if not isinstance(item, dict):
        raise ValueError("a finding is not a table")
    line = item.get("line")
    if line is not None and type(line) is not int:
        raise ValueError("a line is not a number")
    if item.get("severity") not in ("blocking", "note"):
        raise ValueError("unknown severity")
    return Finding(
        id=str(item["id"]),
        repo=str(item["repo"]),
        file=str(item["file"]),
        line=line,
        severity=item["severity"],
        text=str(item["text"]),
        disputed=bool(item.get("disputed", False)),
    )


def read_facts(
    r: Reader, s: FixSet, config: Config, now: datetime, claude: StoredReview | None = None, landing: bool = False
) -> Seen:
    """What GitHub says about the set now. Raises GhError if something cannot be read.

    `claude`: Claude's review of the heads, if the caller has it before it is kept. `landing`: the
    approval of the merge counts, so the label on the lead PR is read for a ready or landing set.
    """
    issue = r.issue(s.issue_repo, s.number)
    is_open = issue.is_open and not issue.is_moved
    events = r.labels(s.issue_repo, s.number)
    fix_prs = tuple(r.fix_prs(s.issue_repo, s.number)) if is_open else ()
    pulls = {repo: r.pull(repo, n) for repo, n in s.prs.items()}
    heads = {repo: p.head for repo, p in pulls.items()}
    ci: dict[str, CiState] = {}
    full: dict[str, CiState] = {}
    ci_ok: dict[str, CiState] = {}
    red: dict[str, tuple[str, ...]] = {}
    red_runs: dict[str, tuple[CheckRun, ...]] = {}
    for repo, p in pulls.items():
        if not p.open:
            continue
        checks = r.checks(repo, p.head)
        ci[repo], red[repo] = ci_state(checks)
        ci_ok[repo] = ci_ok_state(checks)
        red_runs[repo] = failed_runs(checks)
        # The newest run of each check, also of the full CI: what the next round must fix.
        if repo in FULL_CI_REPOS:
            ready = None if p.draft else r.ready_at(repo, s.prs[repo])
            full[repo] = "missing" if ready is None else ci_state(checks, ready)[0]
        else:
            full[repo] = ci[repo]
    # GitHub starts no CI for a PR with a conflict. Only then is it asked, one call for each such PR.
    waits = full if s.status == "full_ci" else ci if s.status == "reviewing" else {}
    conflicting = frozenset(
        repo for repo, state in waits.items()
        if is_open and state == "missing" and pulls[repo].head == s.heads.get(repo)
        and r.merge_state(repo, s.prs[repo]).mergeable is False
    )  # fmt: skip
    claude = claude if claude is not None and dict(claude.heads) == dict(s.heads) else claude_review(r, s, now)
    review = Review("done", dict(claude.heads), claude.findings) if claude else Review("missing", {}, ())
    codex: dict[str, Review] = {}
    if claude and s.status in ("reviewing", "full_ci", "needs_human"):
        codex = {
            repo: r.codex(repo, n, s.heads[repo], now)
            for repo, n in s.prs.items()
            if pulls[repo].open and repo in s.heads
        }
    resolve: dict[str, tuple[str, ...]] = {}
    if s.status in ("reviewing", "full_ci", "needs_human"):
        for repo, n in s.prs.items():
            if pulls[repo].open and repo in s.heads and (found := r.resolvable(repo, n, s.heads[repo], now)):
                resolve[repo] = found
    accepted = False
    if ACCEPT in issue.labels and events.labelled_by.get(ACCEPT) in config.approvers and s.heads:
        pushed = max(r.commit_time(repo, head) for repo, head in s.heads.items())
        accepted = events.labelled_at[ACCEPT] > pushed
    approval: dict[str, Any] = {}
    first = lead(s)
    # A landing set also while landing is off: what has merged by now must be recorded.
    if first and s.heads and (s.status == "landing" or landing and s.status == "ready"):
        approval, label = _read_approval(r, s, first, config)
        approval["land"] = _read_land(r, s, label, pulls, ci_ok, config, now)
    elif s.status == "needs_human" and s.stopped_in == "landing":
        if first and s.stopping:
            approval, _ = _read_approval(r, s, first, config)  # for `clean_up`: which event set the label
        approval["land"] = _read_late(r, s, pulls)
    own = frozenset(
        repo for repo, p in pulls.items()
        if ("fixing" in (s.status, s.stopped_in) or s.status == "landing" or s.updating) and p.open and p.head != s.heads.get(repo)
        and r.unrecorded(s, repo, p.head)
    )  # fmt: skip
    facts = Facts(
        issue_open=is_open,
        issue_labels=frozenset(issue.labels),
        heads=heads,
        prs_open={repo: p.open for repo, p in pulls.items()},
        other_fix_prs=tuple(n for n in fix_prs if not s.proposal or n != s.prs.get(s.issue_repo)),
        ci=ci,
        evidence=s.evidence,
        claude=review,
        codex=codex,
        running=running(r, s, now),
        full_ci=full,
        removed_by={k: v for k, v in events.removed_by.items() if k not in issue.labels},
        prs_merged=frozenset(repo for repo, p in pulls.items() if p.merged),
        review_accepted=accepted,
        **approval,
        unrecorded=own,
        conflicting=conflicting,
    )
    return Seen(facts, claude, red, red_runs, resolve)


def _read_approval(r: Reader, s: FixSet, first: str, config: Config) -> tuple[dict[str, Any], Approval]:
    """The facts about `approved:merge` on the lead PR. Raises GhError if its events cannot be read.

    While the set is landing, its commits are younger than the approval: nothing is too early.
    """
    pushed = max(r.commit_time(repo, head) for repo, head in s.heads.items()) if s.status == "ready" else None
    state, a = _read_label(r, first, s.prs[first], pushed, config)
    return {
        "approval": state,
        "approval_by": (a.by if a.present else None) or "",
        "approval_at": a.at if a.present else None,
    }, a


def _read_label(
    r: "Reader | Writer", repo: str, n: int, pushed: datetime | None, config: Config
) -> tuple[ApprovalState, Approval]:
    """What `approved:merge` on the PR means now. `pushed` as in `approval_state`."""
    events = r.labels(repo, n)
    # Both must say so: the events tell who set it, the PR's labels tell that it is there.
    on_pr = APPROVE in r.issue(repo, n).labels
    a = Approval(
        present=on_pr and APPROVE in events.labelled_by and APPROVE not in events.removed_by,
        by=events.labelled_by.get(APPROVE),
        at=events.labelled_at.get(APPROVE),
        removed_by=events.removed_by.get(APPROVE),
    )
    return approval_state(a, pushed, config), a


def _read_late(r: Reader, s: FixSet, pulls: Mapping[str, PullState]) -> LandFacts:
    """For a set that stopped while landing: PRs that the queue merged before they were taken out,
    and those that are still in it.

    `updated` is when the stop was recorded. What merges later is a person's work, unless the PR
    could not be taken out.
    """
    merged = {}
    queued = set()
    for repo in s.prs:
        if pulls[repo].merged and repo not in s.merged:
            state = r.merge_state(repo, s.prs[repo])
            if state.merged and state.merged_at and (state.merged_at <= s.updated or repo in s.queued):
                merged[repo] = state.merged
        elif repo in s.queued and r.merge_state(repo, s.prs[repo]).queued:
            queued.add(repo)
    return LandFacts(Approval(False, None, None, None), frozenset(queued), {}, merged, {}, {}, {}, {}, {})


def _read_land(
    r: Reader, s: FixSet, label: Approval, pulls: Mapping[str, PullState], ci_ok: Mapping[str, CiState],
    config: Config, now: datetime,
) -> LandFacts:  # fmt: skip
    """The facts of a landing. A set that is only `ready` needs none but the approval.

    What is known is not read again: a merged PR, and the first release that has it. Else the
    tag of each new release would be wanted, and the PR would get one landing commit after another.
    """
    merged, tags = dict(s.merged), dict(s.tags)
    queued: set[str] = set()
    removed: dict[str, str] = {}
    mergeable: dict[str, bool | None] = {}
    releases: dict[str, tuple[WorkflowRun, ...]] = {}
    head: dict[str, Any] = {}
    if s.status == "landing":
        for repo in (x for x in ORDER if x in s.prs):
            if repo in merged and (repo in tags or repo not in UPSTREAM):
                continue
            state = r.merge_state(repo, s.prs[repo])
            if state.merged and state.merged_at:
                merged[repo] = state.merged
                if repo in UPSTREAM:
                    # The runs first: the tag of a run that has ended is there.
                    releases[repo] = tuple(r.release_runs(repo, state.merged_at))
                    if tag := r.release_with(repo, state.merged):
                        tags[repo] = tag
                continue
            mergeable[repo] = state.mergeable
            if state.queued:
                queued.add(repo)
            elif repo in s.queued and (why := left_queue(state.removals, s.queued[repo], config)):
                removed[repo] = why
        repo = next_repo(s, merged)
        if repo and repo not in queued and pulls[repo].open:
            head = _read_head(r, s, repo, pulls[repo].head, tags)
    return LandFacts(
        approval=label, queued=frozenset(queued), removed=removed, merged=merged, tags=tags, releases=releases,
        pins=head.get("pins", {}), master_pins=head.get("master_pins", {}), mergeable=mergeable, ci_ok=ci_ok,
        busy=head.get("busy", frozenset()), reported=head.get("reported", {}), at=now,
    )  # fmt: skip


def _read_head(r: Reader, s: FixSet, repo: str, head: str, tags: Mapping[str, str]) -> dict[str, Any]:
    """The facts of the next PR's head that decide whether it may be queued."""
    found: dict[str, Any] = {
        "busy": frozenset({repo} if r.runs_under_way(repo, head) else ()),
        "reported": {repo: frozenset(k for k, v in r.own_checks(repo, head).items() if v == "success")},
    }
    if any(x in s.prs and x in tags for x in ORDER[: ORDER.index(repo)]):
        found["pins"] = {repo: r.pins(repo, head)}
        found["master_pins"] = {repo: r.pins(repo, r.newest(repo))}
    return found


def facts_json(f: Facts) -> dict[str, Any]:
    data = asdict(replace(f, land=None))
    data["land"] = _land_json(f.land) if f.land else None
    data["issue_labels"] = sorted(f.issue_labels)
    data["prs_merged"] = sorted(f.prs_merged)
    data["approval_at"] = f.approval_at.isoformat() if f.approval_at else None
    data["unrecorded"] = sorted(f.unrecorded)
    data["conflicting"] = sorted(f.conflicting)
    return json.loads(json.dumps(data))  # as it comes back from the artifact


def _land_json(f: LandFacts) -> dict[str, Any]:
    def plain(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (set, frozenset)):
            return sorted(value)
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()}
        return [plain(v) for v in value] if isinstance(value, (list, tuple)) else value

    return plain(asdict(f))


def _land_from_json(data: dict[str, Any]) -> LandFacts:
    def time(value: Any) -> datetime | None:
        return None if value is None else datetime.fromisoformat(value)

    return LandFacts(**data | {
        "approval": Approval(**data["approval"] | {"at": time(data["approval"]["at"])}),
        "queued": frozenset(data["queued"]),
        "releases": {
            repo: tuple(WorkflowRun(**x | {"created": time(x["created"])}) for x in runs)
            for repo, runs in data["releases"].items()
        },
        "busy": frozenset(data["busy"]),
        "reported": {repo: frozenset(names) for repo, names in data["reported"].items()},
        "at": time(data["at"]),
    })  # fmt: skip


def facts_from_json(data: dict[str, Any]) -> Facts:
    def review(item: dict[str, Any]) -> Review:
        return Review(
            item["status"], dict(item["commits"]), tuple(_finding(x) for x in item["findings"]),
            item.get("why", ""),
        )  # fmt: skip

    return Facts(
        issue_open=bool(data["issue_open"]),
        issue_labels=frozenset(data["issue_labels"]),
        heads=dict(data["heads"]),
        prs_open=dict(data["prs_open"]),
        other_fix_prs=tuple(data["other_fix_prs"]),
        ci=dict(data["ci"]),
        evidence=data["evidence"],
        claude=review(data["claude"]),
        codex={repo: review(x) for repo, x in data["codex"].items()},
        running=bool(data["running"]),
        full_ci=dict(data["full_ci"]),
        removed_by=dict(data["removed_by"]),
        prs_merged=frozenset(data["prs_merged"]),
        review_accepted=bool(data["review_accepted"]),
        approval=data.get("approval", "none"),
        approval_by=str(data.get("approval_by", "")),
        approval_at=datetime.fromisoformat(data["approval_at"]) if data.get("approval_at") else None,
        unrecorded=frozenset(data.get("unrecorded", ())),
        conflicting=frozenset(data.get("conflicting", ())),
        land=_land_from_json(data["land"]) if data.get("land") else None,
    )


def neutral_facts(s: FixSet) -> Facts:
    """Facts that change nothing in `after`, for a step that a run records itself."""
    return Facts(
        issue_open=True,
        issue_labels=frozenset(),
        heads=dict(s.heads),
        prs_open=dict.fromkeys(s.prs, True),
        other_fix_prs=(),
        ci={},
        evidence=s.evidence,
        claude=Review("missing", {}, ()),
        codex={},
        running=True,
        removed_by={},
    )


# --- a run that ended without its record ---


@dataclass(frozen=True)
class Ended:
    """What a run left behind, for a set whose run has ended without a record."""

    started: datetime  # FixSet.started when it was found, so that it is used once
    run: int
    prs: Mapping[str, int] | None = None
    heads: Mapping[str, str] | None = None
    evidence: str = "missing"
    base: Mapping[str, str] | None = None  # see Pushed
    landing: bool = False  # a run of land.yml
    landed: tuple[str, str] | None = None  # what it pushed: repo, commit
    complete: bool = True  # see Pushed


def find_ended(r: Reader, s: FixSet, now: datetime) -> Ended | None:
    """The run of the set that was started and has ended, if nobody recorded its end.

    Normally the job `finish` records it. If that failed after a push, its heads are read
    from the artifact of the push, before anything is decided. Otherwise the pipeline's own
    commit would look like somebody else's.
    """
    if s.started is None:
        return None
    since = s.started - timedelta(minutes=2)  # the clocks of GitHub and of the scan
    found = [
        (run, file)
        for file, title in _titles(s)
        for run in _ours(r.runs(file, now), title, since)
    ]
    if not found:
        return None
    run, file = max(found, key=lambda x: x[0].created)
    if not run.done:
        return None
    if file == REVIEW:
        return Ended(s.started, run.id)
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        for name in HEADS_ARTIFACTS:
            if r.artifact(run.id, name, folder / name):
                pushed = read_heads(folder / name / "heads.json", s)
                if pushed is None:
                    break
                proven = pushed.complete and r.artifact(run.id, PROOF_ARTIFACT, folder / "proof")
                if file == LAND:
                    head = landed_head(s, pushed)
                    evidence = landing_evidence(folder / "proof", s, pushed) if head and proven else "missing"
                    return Ended(s.started, run.id, evidence=evidence, landing=True, landed=head)
                holds = proven and proof_holds(folder / "proof", s, pushed)
                state = "passed" if holds else "failed"
                return Ended(s.started, run.id, pushed.prs, pushed.heads, state, pushed.base, complete=pushed.complete)
    return Ended(s.started, run.id, landing=file == LAND)


def landed_head(s: FixSet, pushed: "Pushed") -> tuple[str, str] | None:
    """The repo and the landing commit of a run of land.yml: it moves one head only. It moves none
    if the set had the commit already and only its proof was made again, see `push_landing`."""
    if not pushed.complete or pushed.prs != dict(s.prs):
        return None
    moved = [(repo, head) for repo, head in pushed.heads.items() if head != s.heads.get(repo)]
    if not moved and (repo := next_repo(s, s.merged)):
        return repo, pushed.heads[repo]
    return moved[0] if len(moved) == 1 else None


@dataclass(frozen=True)
class Pushed:
    """heads.json of a push. `digest`: the patch_digest of what was pushed. `complete`: false
    if the push stopped half way; its commits are still the pipeline's own, and the next
    round pushes on top of them."""

    prs: dict[str, int]
    heads: dict[str, str]
    digest: str | None
    complete: bool = True
    base: dict[str, str] | None = None  # what the patches start from; a run of older code does not say it


def read_heads(file: Path, s: FixSet) -> Pushed | None:
    """PRs and heads that a push of this round recorded, from heads.json of pulls.py, or None.

    pulls.py writes the file after each push, with the PRs and heads of the whole set so far.
    A head without its PR yet is left out: the set knows a head only with its PR. None if the
    push changed nothing that the set knows.
    """
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        if (data["issue_repo"], data["number"], data["round"]) != (s.issue_repo, s.number, s.round):
            return None
        complete = data["complete"]
        prs = {str(k): int(v) for k, v in data["prs"].items()}
        heads = {str(k): str(v) for k, v in data["heads"].items()}
        digest = data.get("digest")
        base = {str(k): str(v) for k, v in data["base"].items()} if "base" in data else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if type(complete) is not bool or not set(prs) <= set(ISSUE_REPOS):
        return None
    if base is not None and (set(base) != set(s.base) or not all(re.fullmatch(r"[0-9a-f]{40}", c) for c in base.values())):
        return None
    if complete and prs.keys() != heads.keys():
        return None
    heads = {repo: heads[repo] for repo in prs if repo in heads}
    prs = {repo: prs[repo] for repo in heads}
    if not prs or not prs.keys() >= s.prs.keys() or (not complete and (prs, heads) == (dict(s.prs), dict(s.heads))):
        return None
    return Pushed(prs, heads, digest if isinstance(digest, str) else None, complete, base)


def proof_holds(folder: Path, s: FixSet, pushed: Pushed) -> bool:
    """Whether the proof in the folder of the artifact `proof` holds for what was pushed: as
    the evidence comment says, only a proof of this round and of these patches counts. It was made
    on what the patches start from, and `s` is the record, which may still have an older base."""
    proof = load_proof(folder / "plan.json", folder / "proof.json", folder / "runs")
    as_pushed = replace(s, prs=pushed.prs, heads=pushed.heads, base=pushed.base or s.base)
    return proof_state(as_pushed, proof, pushed.digest)[0] == "passed"


def landing_evidence(folder: Path, s: FixSet, pushed: Pushed) -> Literal["missing", "passed", "failed"]:
    """What the proof in this folder says about a landing commit, see `landing_state`."""
    proof = load_proof(folder / "plan.json", folder / "proof.json", folder / "runs")
    return landing_state(replace(s, prs=pushed.prs, heads=pushed.heads), proof, pushed.digest)[0]  # type: ignore[return-value]


def look(
    r: Reader, s: FixSet, config: Config, now: datetime, landing: bool = False
) -> tuple[Ended | None, Seen]:
    """A run of the set that ended without its record, and the facts of the set after it.

    The facts are those of the set with the run recorded: its PRs are known only then.
    """
    ended = find_ended(r, s, now)
    return ended, read_facts(r, apply_ended(s, ended, now) if ended else s, config, now, landing=landing)


def apply_ended(s: FixSet, e: Ended, now: datetime) -> FixSet:
    """The set after a run that ended without its record."""
    if s.started != e.started:
        return s  # recorded meanwhile
    if e.landing:
        return land_ended(s, now, e.landed, e.evidence, "")
    if e.heads is None:
        return run_ended(s, now)
    done = run_ended(s, now, e.prs, e.heads, base=e.base, complete=e.complete)
    return replace(done, evidence=e.evidence, fix_run=e.run)


# --- texts ---


def _pr_list(s: FixSet, config: Config, commits: Mapping[str, str] | None = None) -> str:
    """The PRs in the order in which they merge. With `commits`, only those that it has, with them."""
    repos = [r for r in ORDER if r in s.prs and (commits is None or r in commits)]
    return "\n".join(
        f"{i}. {config.repos[r]}#{s.prs[r]:d}" + (f" at `{commits[r]}`" if commits else "")
        for i, r in enumerate(repos, 1)
    )


def _ways_on(s: FixSet, reason: str, f: Facts, config: Config, result: str) -> list[str]:
    """What a maintainer can do after this hand-over: only what helps as things are, or with what
    must change first. `next_step` tells what removing the label leads to; `result` as in `hand_over_text`."""
    landing = s.status == "landing"
    end = "- Close the PRs, which ends the set." if s.prs else "- Close this issue, which ends the set."
    if result in ("update", "conflict"):
        return [
            "- Remove the label needs-human only after `master` has changed so that the last patches fit it. "
            "Until then the pipeline tries the same again, and stops here again.",
            "- Bring the PRs up to date with `master` yourself, and merge them by hand, in this order. The "
            "pipeline does not go on from a commit of somebody else.",
            end,
        ]
    if result in ("give-up", "too-large"):
        return [
            "- Say in a comment on this issue what Claude should do in another way, as the next round reads it. "
            "Then remove the label needs-human: the set goes on, for up to "
            f"{config.rounds} more rounds. Without new facts it may well stop here again.",
            end,
        ]
    ours = {*s.merged, *(f.land.merged if f.land else ())}
    if not landing and any(x in f.prs_merged and x not in ours and not f.prs_open.get(x) for x in s.prs):
        return [
            "- Merge the PRs that are left by hand, in this order, which ends the set.",
            "- Close the PRs that are left, which ends the set.",
        ]
    step, why = without_label(s, f, config)
    # It stops at once, or waits for the same as before.
    first = ""
    if step == "hand_over" or step == "wait" and why in reason:
        first = f"- First this has to change, or the set stops here again: {free_text(why, 500)}. Then remove the label needs-human"
    if landing:
        again = f"`{APPROVE}` to the first PR again: the pipeline goes on with what is not merged and released yet."
        return [
            f"{first}, and add {again}" if first else f"- Remove the label needs-human, then add {again}",
            "- Merge the other PRs by hand, in this order.",
            "- Close this issue, which ends the set.",
        ]
    ways = [f"{first}." if first else f"- Remove the label needs-human: the set goes on, for up to {config.rounds} more rounds."]
    # It overrules reviews and nothing else: CI and the proof must be green.
    accepted = without_label(s, f, config, accept=True)
    if f.evidence == "passed" and accepted != (step, why) and accepted[0] in ("mark_ready", "announce_ready", "wait"):
        ways.append(f"- Add the label {ACCEPT} to overrule the reviews of the current commits. It counts once CI is green.")
    return [*ways, end]


def hand_over_text(s: FixSet, reason: str, f: Facts, config: Config, result: str = "") -> str:
    """The comment of `hand_over`: what is disputed, in which rounds, and the ways on that help.
    `result`: that of the run of fix.yml that hands the set over, see `fix-tell`."""
    parts = [
        set_marker(comment_key(s, "hand_over")),
        f"The automatic {change_word(s)} stopped, and a maintainer has to decide how it goes on.",
        f"**Why:** {free_text(reason, 1_500)}",
    ]
    landing = s.status == "landing"
    if landing and f.land and (repo := unreleased(s, f.land)):
        runs = [f"- https://github.com/{config.repos[repo]}/actions/runs/{x.id:d}" for x in failed_releases(s, f.land, repo)]
        if runs:
            parts.append("\n".join(["**Failed releases:**", *runs]))
    first = s.resumed_round + 1
    rounds = f"round {s.round}" if first >= s.round else f"rounds {first} to {s.round}"
    counts = ", ".join(str(n) for n in s.open_findings)
    if not landing:
        parts.append(f"This happened in {rounds}." + (f" Open findings after each round: {counts}." if counts else ""))
    disputed = [x for x in _open(s, f) if x.disputed]
    if disputed:
        lines = [f"- `{x.id}` in {config.repos.get(x.repo, x.repo)}, `{x.file}`" for x in disputed[:20]]
        parts.append("\n".join(["**Disputed:** the fix says these findings are wrong:", *lines]))
    moved = [
        repo for repo in s.prs
        if f.heads.get(repo) not in (None, s.heads.get(repo)) and repo not in f.unrecorded
    ]  # fmt: skip
    for repo in moved:
        parts.append(
            f"Somebody else changed the branch `{branch(s)}` in {config.repos[repo]}: the pipeline "
            f"pushed `{s.heads[repo][:12]}` last, and the branch has `{f.heads[repo][:12]}` now. For the "
            "pipeline to go on, put the branch back to its commit, or close the PRs."
        )
    if s.prs:
        parts.append(_pr_list(s, config))
    ways = _ways_on(s, reason, f, config, result)
    if landing:
        if f.evidence == "failed":
            parts.append(
                "The proof of the newest commit was made and does not hold; the evidence comment on the PRs says "
                "why. So a new approval does not help: the pipeline would stop here again."
            )
            ways = [
                "- Push a commit with a fix to the PR yourself, and merge the PRs that are left by hand, in this "
                "order. The pipeline does not go on from a commit of somebody else.",
                "- Close this issue, which ends the set.",
            ]
        if _finished(s, f.land, s.updated):
            ways = [
                "- Everything is merged and released. Do by hand what is left, then remove the label needs-human, "
                "which ends the set. The issue stays open until a release of "
                + (config.repos[own] if (own := release.own_repo(s)) != "polars-bio" else "polars-bio")
                + " has the fix."
            ]
    parts.append("\n".join(["**Ways on:**", *ways]))
    parts.append(DISCLAIMER)
    return "\n\n".join(parts) + "\n"


def approve_text(s: FixSet, f: Facts, config: Config) -> str:
    """The comment on the issue when the merge was approved: who, and what exactly."""
    todo = {repo: head for repo, head in s.heads.items() if repo not in s.merged}
    what = (
        "The pipeline merges these pull requests, in this order, once nothing about them has changed:"
        if todo
        else "All pull requests are merged already, and the pipeline goes on with the release."
    )
    return "\n\n".join(p for p in [
        set_marker(comment_key(s, "approve", f.approval_at)),
        f"`{f.approval_by}` approved the merge. {what}",
        _pr_list(s, config, todo) if todo else "",
        DISCLAIMER,
    ] if p) + "\n"  # fmt: skip


def finish_text(s: FixSet, f: Facts, config: Config) -> str:
    """The last comment on the issue: what was merged, and which releases have it."""
    land = f.land
    merged, tags = {**s.merged, **(land.merged if land else {})}, {**s.tags, **(land.tags if land else {})}
    releases = [f"- {config.repos[r]} {tags[r]}" for r in UPSTREAM if r in s.prs and r in tags]
    return "\n\n".join(p for p in [
        set_marker(comment_key(s, "finish_landing")),
        f"The {change_word(s)} is merged:",
        _pr_list(s, config, merged),
        "\n".join(["These releases have it:", *releases]) if releases else "",
        release.waiting_text(s.kind, release.own_repo(s)) if f.issue_open else "",
        DISCLAIMER,
    ] if p) + "\n"  # fmt: skip


def refusal_text(s: FixSet, f: Facts, config: Config) -> str:
    """The comment on the lead PR when the label does not count: why, and who counts."""
    if used_approval(s, f):
        why = "It is from an approval that was already used, before the set stopped."
        again = "Put the label on again to let the pipeline go on with the merge."
    elif f.approval == "too_early":
        why = f"`{f.approval_by}` set it before the newest commit of the set was pushed, so it cannot be about these commits."
        again = "Put the label on again after reading the newest commits."
    else:
        why = f"`{f.approval_by}` set it, and that is not a person who may approve."
        again = ""
    names = ", ".join(f"`{n}`" for n in config.approvers)
    return "\n\n".join(p for p in [
        set_marker(comment_key(s, "refuse_approval", f.approval_at)),
        f"The label `{APPROVE}` does not count, and the pipeline removed it. {why}",
        f"Only {names} can approve a merge by the pipeline. {again}".strip(),
        DISCLAIMER,
    ] if p) + "\n"  # fmt: skip


def refused_text(s: FixSet, config: Config) -> str:
    """The comment for a feature request that no round can prove: no round was run."""
    if s.kind == "feature" and s.issue_repo == "polars-bio":
        return "\n\n".join([
            set_marker(comment_key(s, "hand_over")),
            "The triage could not show on master that this feature is missing, so no automatic change "
            "could be proven. A maintainer can build it by hand, or re-run the triage.",
            "Once a new triage shows on master that the feature is missing, remove the label needs-human "
            "and the change goes on. Removing it without a new triage gets the same answer again.",
            DISCLAIMER,
        ]) + "\n"  # fmt: skip
    return "\n\n".join([
        set_marker(comment_key(s, "hand_over")),
        "The pipeline does not fix feature requests in formats and functions by itself yet, so it "
        "starts no fix round for this issue. A maintainer can implement it by hand, or close the issue.",
        "Removing the label needs-human does not help: the pipeline would refuse the issue again.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def _open(s: FixSet, f: Facts) -> list[Finding]:
    reviews = [f.claude, *(f.codex.get(repo) for repo in s.prs)]
    return [x for r in reviews if r for x in r.findings]


def close_text(s: FixSet, reason: str, fixed: bool = False) -> str:
    """`fixed`: the issue waits for a release now."""
    return "\n\n".join([
        set_marker(comment_key(s, "close")),
        f"The automatic {change_word(s)} for this issue has ended: {free_text(reason, 500)}.",
        *([release.waiting_text(s.kind, release.own_repo(s))] if fixed else []),
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


# --- the plan of a scan ---

Label = tuple[str, int, str]  # repo, number of the issue or PR, label


@dataclass(frozen=True)
class Action:
    """What the job with the App's key does for one set. The set is recorded only after it."""

    set: dict[str, Any]  # the set as it was planned, see to_json
    step: str  # a step of APP_STEPS, or "labels" for labels only
    reason: str
    facts: dict[str, Any]
    add: tuple[Label, ...] = ()
    remove: tuple[Label, ...] = ()
    comment: tuple[str, int, str, str] | None = None  # repo, number, key, text
    drafts: tuple[tuple[str, int, bool], ...] = ()  # repo, number, draft
    threads: tuple[tuple[str, int, str, str], ...] = ()  # repo, number, head, thread to resolve
    branches: tuple[tuple[str, str, str], ...] = ()  # repo, branch, head: to delete when the set ends
    queue: tuple[str, int, str] | None = None  # repo, number, head of the PR to put into the merge queue
    dequeue: tuple[tuple[str, int], ...] = ()  # repo, number of the PRs to take out of it
    release: str | None = None  # the upstream repo to release


@dataclass(frozen=True)
class Start:
    """A run to start after the record is saved."""

    file: str
    inputs: Mapping[str, str]


@dataclass(frozen=True)
class BumpSeen:
    """What the scan read about the bump. `last`: the recorded one for which it was read. `due`: the
    release to which a new one starts."""

    last: Bump | None
    facts: BumpFacts
    due: str | None


@dataclass
class Plan:
    sets: list[FixSet]
    actions: list[Action] = field(default_factory=list)
    starts: list[Start] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)  # what the scan prints
    bump: Bump | None = None  # the bump after this scan, None if there is none
    bump_step: BumpAction | None = None
    bump_start: Start | None = None


def _key(s: FixSet) -> tuple[str, int]:
    return s.issue_repo, s.number


def _labels_back(s: FixSet, f: Facts, config: Config, now: datetime) -> tuple[Label, ...]:
    """Labels that somebody who may not do so removed: the App puts them back.

    Otherwise the set waits, and nothing shows why.
    """
    found = []
    by = f.removed_by.get("pipeline:skip")
    if "pipeline:skip" not in f.issue_labels and by is not None and by not in config.approvers:
        found.append((s.issue_repo, s.number, "pipeline:skip"))
    by = f.removed_by.get("needs-human")
    if s.status == "needs_human" and "needs-human" not in f.issue_labels and by not in config.approvers:
        found.append((s.issue_repo, s.number, "needs-human"))
    lead_repo = lead(s)
    # The merge goes on, as an approver said.
    if s.status == "landing" and f.approval == "taken" and lead_repo and not _ends(s, f, now):
        found.append((lead_repo, s.prs[lead_repo], APPROVE))
    return tuple(found)


def _ends(s: FixSet, f: Facts, now: datetime) -> bool:
    """Whether the landing stops, or should: then no other work on the set holds that up."""
    late = s.status == "landing" and now - last_progress(_noted(s, f.land, now)) >= PROGRESS_TIME
    return bool(s.stopping) or late


def _without_stop(s: FixSet) -> tuple[Label, ...]:
    """needs-human off the issue and the lead PR, when the set goes on."""
    remove = [(s.issue_repo, s.number, "needs-human")]
    if first := lead(s):
        remove.append((first, s.prs[first], "needs-human"))
    return tuple(remove)


def _step_action(
    s: FixSet, step: Step, reason: str, f: Facts, config: Config, resumes: bool, landing: bool = False
) -> Action:
    first = lead(s)
    # A person let the set go on, or accepted the review.
    remove = _without_stop(s) if resumes else ()
    common = {"set": to_json(s), "step": step, "reason": reason, "facts": facts_json(f), "remove": remove}
    open_prs = [r for r in ORDER if r in s.prs and f.prs_open.get(r)]
    # Whether one is in the queue may have changed since the scan, so all of them.
    dequeue = tuple((r, s.prs[r]) for r in open_prs) if s.status == "landing" or s.stopping else ()
    # The next set for the issue would find a branch that stays, and stop. Not under an open PR:
    # deleting its branch would close it.
    ended = tuple((r, branch(s), s.heads[r]) for r in ORDER if r in s.heads and not f.prs_open.get(r))
    fixed = ((s.issue_repo, s.number, FIXED),) if ends_fixed(s, f) else ()
    match step:
        case "hand_over":
            add = [(s.issue_repo, s.number, "needs-human")]
            if first and f.prs_open.get(first):
                add.append((first, s.prs[first], "needs-human"))
            text = hand_over_text(s, reason, f, config)
            key = comment_key(s, "hand_over")
            return Action(**common | {"remove": ()}, add=tuple(add), comment=(s.issue_repo, s.number, key, text))
        case "clean_up":
            # Else the label would be there when the set goes on. A newer one is a new approval.
            new = s.status == "needs_human" and not used_approval(s, f)
            off = ((first, s.prs[first], APPROVE),) if first and not new else ()
            return Action(**common | {"remove": off}, dequeue=dequeue)
        case "close":
            text = close_text(s, reason, bool(fixed))
            comment = (s.issue_repo, s.number, comment_key(s, "close"), text)
            # After a finished landing the hand-over named the branches that GitHub does not delete.
            # One that stopped before its release has named none.
            known = s.stopped_in == "landing" and _finished(s, f.land, s.updated)
            return Action(**common, add=fixed, dequeue=dequeue, comment=comment, branches=() if known else ended)
        case "enqueue":
            repo = next_repo(s, {**s.merged, **(f.land.merged if f.land else {})})
            assert repo is not None
            return Action(**common, queue=(repo, s.prs[repo], s.heads[repo]))
        case "release":
            return Action(**common, release=unreleased(s, f.land) if f.land else None)
        case "finish_landing":
            comment = (s.issue_repo, s.number, comment_key(s, "finish_landing"), finish_text(s, f, config))
            return Action(**common, add=fixed, comment=comment, branches=ended)
        case "announce_ready":
            key = comment_key(s, "announce_ready")
            return Action(**common, comment=(s.issue_repo, s.number, key, ready_text(s, config, landing)))
        case "approve":
            key = comment_key(s, "approve", f.approval_at)
            return Action(**common, comment=(s.issue_repo, s.number, key, approve_text(s, f, config)))
        case "refuse_approval":
            # The label goes first: a comment that is there already does not bring it back.
            key = comment_key(s, "refuse_approval", f.approval_at)
            remove = ((first, s.prs[first], APPROVE),) if first else ()
            text = refusal_text(s, f, config)
            return Action(**common | {"remove": remove}, comment=(first or s.issue_repo, s.prs[first] if first else s.number, key, text))
        case "mark_ready":
            return Action(**common, drafts=tuple((r, s.prs[r], False) for r in open_prs))
        case "back_to_draft":
            return Action(**common, drafts=tuple((r, s.prs[r], True) for r in open_prs))
    raise ValueError(f"{step} is not done by the App")


Candidate = tuple[str, int, str, SetKind] | tuple[str, int, str, SetKind, specs.Proposal]


def plan(
    sets: list[FixSet],
    seen: Mapping[tuple[str, int], tuple[FixSet, Seen]],
    ended: Mapping[tuple[str, int], Ended],
    config: Config,
    now: datetime,
    new: Sequence[Candidate] = (),
    base: Mapping[str, str] | None = None,
    landing: bool = False,
    with_bump: BumpSeen | None = None,
) -> Plan:
    """Decide the next step of every open set, and which new sets start.

    `seen` has the facts that were read, with the version of the set they were read for. A
    set that has changed since is left for the next scan. `ended` has the runs that ended
    without a record. `new` are issues that may get a set (repo, number, size, kind), the oldest
    first, with `base`, the newest commits. Without `landing`, no approval counts. Without
    `with_bump` nothing is decided about the bump. Pure: it changes nothing outside.
    """
    out = Plan([])
    active = sum(s.status in _FIXING for s in sets)
    places = {_key(s): i for i, s in enumerate(sets)}
    # The set that was approved first is asked first, and gets the merge queue first.
    last = datetime.max.replace(tzinfo=UTC)
    sets = sorted(sets, key=lambda s: s.approved_at or last if s.status == "landing" else last)
    # The sets that are landing, as they are after what was decided so far.
    lands = {_key(s): s for s in sets if s.status == "landing"}
    for s in sets:
        if (key := _key(s)) in seen and seen[key][0] == s and (land := seen[key][1].facts.land):
            if s.status == "landing":
                lands[key] = after(s, "wait", seen[key][1].facts, config, now)
            elif s.stopping and land.queued:  # GitHub refused to take its PR out of the queue
                lands[key] = replace(s, queued={repo: at for repo, at in s.queued.items() if repo in land.queued})
    bump_queued = with_bump is not None and with_bump.facts.queued
    idle: set[tuple[str, int]] = set()  # stops or ends in this scan
    for s in sets:
        key = _key(s)
        if s.status == "closed" or key not in seen or seen[key][0] != s:
            if key in ended:
                s = apply_ended(s, ended[key], now)
            out.sets.append(s)
            continue
        f = seen[key][1].facts
        if not landing:
            f = replace(f, approval="none", land=replace(f.land, off=True) if f.land else None)
        if key in ended:
            was = s
            s = apply_ended(s, ended[key], now)
            if was.status == "needs_human" and s.status == "reviewing":
                # The heads were the pipeline's own. needs-human goes first, or it stops the set again.
                why = "the pushed commits were the pipeline's own"
                out.actions.append(Action(to_json(s), "labels", why, facts_json(f), remove=_without_stop(s)))
                out.sets.append(s)
                continue
            if s != was:
                out.lines.append(f"{s.issue_repo} {s.number}: recorded the end of run {ended[key].run}.")
                f = replace(f, evidence=s.evidence)
        if (resolve := seen[key][1].resolve) and not s.stopping:
            # Codex found nothing on these commits, but left its threads open. The next scan reads it anew.
            threads = tuple((repo, s.prs[repo], s.heads[repo], t) for repo, ids in resolve.items() for t in ids)
            why = "Codex found nothing on the newest commits"
            out.actions.append(Action(to_json(s), "resolve", why, facts_json(f), threads=threads))
            out.lines.append(f"{s.issue_repo} {s.number}: resolve {len(threads)} threads of Codex, {why}.")
            out.sets.append(s)
            continue
        if back := _labels_back(s, f, config, now):
            out.actions.append(Action(to_json(s), "labels", "a label was removed by somebody else", facts_json(f), add=back))
            if not _ends(s, f, now):
                out.sets.append(s)
                continue
        step, reason = next_step(s, f, config, now, list(lands.values()))
        changed = after(s, step, f, config, now, list(lands.values()))
        if step == "enqueue" and bump_queued and f.land and next_repo(s, {**s.merged, **f.land.merged}) == bump.REPO:
            step, reason = "wait", "the bump is in the merge queue of functions"
            changed = after(s, step, f, config, now, list(lands.values()))
        resumes = s.status == "needs_human" and changed.status != "needs_human"
        if resumes and step not in ("hand_over", "close") and active >= config.sets_fixing:
            step, reason, changed = "wait", f"{config.sets_fixing} sets are in work already", s
            resumes = False
        if step == "start_fix_round" and rounds_left([*out.sets, *sets[len(out.sets) :]], config, now) <= 0:
            step, reason, changed = "wait", "the fix rounds of the day are used up", s
        out.lines.append(f"{s.issue_repo} {s.number}: {step}, {reason}.")
        if step == "enqueue":
            lands[key] = changed
        elif step in ("hand_over", "close", "finish_landing"):
            idle.add(key)
        if step in APP_STEPS and s.status == "landing":
            # Saved before the step: else what this scan found would be new again in the next one, as
            # long as GitHub refuses the step.
            noted = _noted(s, f.land, now)
            s = s if noted == s else replace(noted, updated=now)
        if step == "hand_over" and s.status == "landing":
            if not s.stopping:
                # Also saved before the App does anything: from here on the set can only stop.
                s = lands[key] = replace(s, stopping=reason, updated=now)
            # Two actions, so that the set is stopped also while GitHub refuses the second one.
            out.actions.append(_step_action(s, "hand_over", reason, f, config, resumes=False))
            out.actions.append(_step_action(s, "clean_up", reason, f, config, resumes=False))
            out.sets.append(s)
            continue
        if step in APP_STEPS:
            out.actions.append(_step_action(s, step, reason, f, config, resumes, landing))
            out.sets.append(s)
            continue
        if resumes:
            active += 1
            why = "a person let the set go on"
            out.actions.append(Action(to_json(changed), "labels", why, facts_json(f), remove=_without_stop(s)))
        out.sets.append(changed)
        if step == "start_fix_round":
            out.starts.append(Start(FIX, {"repo": s.issue_repo, "number": str(s.number), "dry_run": "false"}))
        elif step == "start_update":
            inputs = {"repo": s.issue_repo, "number": str(s.number), "dry_run": "false", "update": "true"}
            out.starts.append(Start(FIX, inputs))
        elif step == "start_land":
            out.starts.append(Start(LAND, {"repo": s.issue_repo, "number": str(s.number), "dry_run": "false"}))
        elif step in ("start_review", "request_codex"):
            ask = "codex" if step == "request_codex" else "claude"
            # Codex is asked together with the first review of the commits, if it was not yet.
            if step == "start_review" and changed.status in ("reviewing", "full_ci") and not changed.codex_asked:
                ask = "both"
                out.sets[-1] = after(changed, "request_codex", f, config, now)
            out.starts.append(Start(REVIEW, {"repo": s.issue_repo, "number": str(s.number), "ask": ask}))
    after_bump = _plan_bump(out, with_bump, list(lands.values()), landing, now) if with_bump else None
    if landing:
        pair = (after_bump, with_bump.facts) if with_bump and after_bump else None
        _ask_for_releases(out, seen, idle, config, now, pair)
    out.sets.sort(key=lambda s: places[_key(s)])
    for repo, number, size, kind, *proposal in new:
        if (repo, number) in places:
            continue
        if base is None:
            break
        made = new_set(repo, number, size, base, now, kind)
        if proposal:
            pr = proposal[0]
            made = replace(made, proposal=pr.change, proposal_head=pr.head,
                           prs={repo: pr.number}, heads={repo: pr.head})
        if not _may_start(out.sets, config, now):
            break
        out.sets.append(made)
        out.starts.append(Start(FIX, {"repo": repo, "number": str(number), "dry_run": "false"}))
        out.lines.append(f"{repo} {number}: a new set of size {size}{' (feature)' if kind == 'feature' else ''}.")
    return out


def _plan_bump(out: Plan, seen: BumpSeen, lands: Sequence[FixSet], landing: bool, now: datetime) -> Bump | None:
    """Add the next step of the bump. Returns the bump as it is once that worked."""
    b, f = seen.last, seen.facts
    now_there = bump.noted(b, f, now) if b else None  # it may be in the queue, or merged, since the last scan
    if seen.due and landing and bump.may_follow(seen.due, now_there) and not (b and bump.under_way(b, f, now)):
        out.bump = bump.new_bump(seen.due, b, now)
        out.bump_start = Start(bump.WORKFLOW, {"dry_run": "false"})
        out.lines.append(f"The bump to {seen.due} starts.")
        return out.bump
    if b is None:
        return None
    step, why = bump.bump_step(b, f, lands, now)
    if b.status not in ("released", "stopped") or step != "wait":
        out.lines.append(f"The bump to {b.tag}: {step}, {why}.")
    after = bump.bump_after(b, step, why, f, lands, now)
    if step == "enqueue" or step == "drop" and b.pr is not None:
        out.bump = bump.noted(b, f, now)
        out.bump_step = BumpAction(out.bump, step, why)
        return after
    out.bump = after
    if step == "stop" and after.pr is not None:  # else the scan opens an issue
        out.bump_step = BumpAction(after, "stop", why)
    if step in ("start", "resume") and after.status == "making":
        out.bump_start = Start(bump.WORKFLOW, {"dry_run": "false"})
    return after


def _ask_for_releases(
    out: Plan,
    seen: Mapping[tuple[str, int], tuple[FixSet, Seen]],
    idle: set[tuple[str, int]],
    config: Config,
    now: datetime,
    with_bump: tuple[Bump, BumpFacts] | None,
) -> None:
    """Add a request for each release that is due. The oldest set that waits for it records it,
    or the bump if no set does.

    The sets in `idle` stop or end in this scan: they neither ask nor hold a release up with their
    next PR. But what any set has asked for counts.
    """
    sets = [replace(s, status="needs_human") if _key(s) in idle or s.stopping else s for s in out.sets]
    facts = {
        _key(s): land for s in sets
        if s.status == "landing" and _key(s) in seen and (land := seen[_key(s)][1].facts.land)
    }  # fmt: skip
    for repo in releases_due(sets, facts, now, with_bump):
        waiting = waiting_for_release(sets, facts, repo)
        if not waiting:
            assert with_bump is not None  # else no release is due
            why = f"{repo} has the bump, and no release has it"
            out.bump_step = BumpAction(with_bump[0], "release", why)
            out.lines.append(f"The bump to {with_bump[0].tag}: release, {why}.")
            continue
        s = waiting[0]
        f = seen[_key(s)][1].facts
        reason = f"{repo} has a merged fix that is in no release"
        out.actions.append(_step_action(s, "release", reason, f, config, resumes=False))
        out.lines.append(f"{s.issue_repo} {s.number}: release, {reason}.")


def _may_start(sets: list[FixSet], config: Config, now: datetime) -> bool:
    return (
        sum(s.status in _FIXING for s in sets) < config.sets_fixing
        and sum(s.status != "closed" for s in sets) < config.sets_open
        and rounds_left(sets, config, now) > 0
    )


def new_candidates(
    r: Reader, issues: list[OpenIssue], sets: list[FixSet], config: Config, now: datetime
) -> list[Candidate]:
    """The issues that may get a set now, after their labels were read with REST.

    GraphQL does not tell a label of the Codex request App from one of the maintainer. An
    issue whose events cannot be read gets no set.
    """
    found: list[Candidate] = []
    for candidate in sets_to_start(issues, sets, config, now):
        (issue,) = [i for i in issues if (i.repo, i.number) == (candidate.repo, candidate.number)]
        try:
            events = r.labels(issue.repo, issue.number)
        except GhError:
            print(f"Left out {issue.repo} {issue.number}: its labels could not be read.")
            continue
        checked = replace(
            issue,
            labelled_by=dict(events.labelled_by),
            removed_by={k: v for k, v in events.removed_by.items() if k not in issue.labels},
        )
        size = size_to_fix(checked, config)
        if size is None:
            print(f"Left out {issue.repo} {issue.number}: a label was set or removed by somebody else.")
            continue
        found.append((issue.repo, issue.number, size, kind_of(checked)))
    # A large design gets the same bounded implementation budget and proof as an M feature.
    seen = {_key(s) for s in sets}
    for issue in sorted(issues, key=lambda i: i.arrived):
        if (issue.repo != specs.REPO or specs.SPEC not in issue.labels
                or (issue.repo, issue.number) in seen or not _may_start(sets, config, now)):
            continue
        try:
            change = specs.Proposals(config, r.runner).implementation(issue, now)
        except (GhError, Unreadable, ValueError, KeyError, TypeError):
            print(f"Cannot verify the proposal for {issue.repo} {issue.number}.")
            continue
        if change:
            found.append((issue.repo, issue.number, "M", "feature", change))
    return found


# --- the checks that rulesets require ---


def _is_exact(r: Reader, b: Bump) -> bool | None:
    """`is_exact_bump`, at most for EXACT_SECONDS. None if it takes longer or breaks: git and
    crates.io may hang, and that must not cost the checks of the other PRs."""
    found: list[bool | None] = []

    def check() -> None:
        try:
            found.append(r.is_exact_bump(b))
        except Exception as e:
            print(f"The commit of the bump could not be checked: {type(e).__name__}")
            found.append(None)

    thread = threading.Thread(target=check, daemon=True)  # the process does not wait for it at its end
    thread.start()
    thread.join(EXACT_SECONDS)
    if not found:
        print(f"The commit of the bump could not be checked in {EXACT_SECONDS:g} s.")
    return found[0] if found else None


def due_checks(
    r: Reader, sets: Sequence[FixSet], config: Config, b: Bump | None = None, queue: "list[Queued] | None" = None
) -> tuple[list[Report], list[str]]:
    """The checks to report now on the open PRs of all repos, and what the scan prints about it.

    `sets` and the bump as they are after this scan. Their PRs come first, as they wait for it.
    `queue` gets the PRs that `approved:merge` puts into the merge queue (merge_checks.to_queue).
    """
    end = monotonic() + REPORTS_SECONDS
    listed: list[OpenPull] = []
    lines = []
    for repo in ORDER:
        try:
            listed += r.open_pulls(repo)
        except Unreadable as e:
            lines.append(f"No checks in {repo} in this scan: {e}.")
    listed = [_read_label_of(r, p, config) for p in listed]
    landing = {(repo, n) for s in sets if s.status == "landing" for repo, n in s.prs.items()}
    ours = [p for p in listed if is_bump(p, b, config)]
    landing |= {(p.repo, p.number) for p in ours}
    read = {}
    for p in reading_order(listed, landing):
        if monotonic() > end:
            break
        read[p.repo, p.number] = r.read_pins(p)
    pulls = [read.get((p.repo, p.number), p) for p in listed]
    exact: bool | None = False
    if b and ours:
        # The commit never changes, so it is checked until it has the green report.
        exact = ours[0].checks.get(ours[0].head, {}).get(APPROVAL_CHECK) == "success" or _is_exact(r, b)
    first = {(p.repo, c) for p in pulls if (p.repo, p.number) in landing for c in p.commits}
    there = {(p.repo, c, name): v for p in pulls for c, found in p.checks.items() for name, v in found.items()}
    due = sorted(
        due_reports(wanted_reports(pulls, sets, config, b, exact), there), key=lambda x: (x.repo, x.commit) not in first
    )
    if len(due) > REPORTS_PER_SCAN:
        lines.append(f"{len(due) - REPORTS_PER_SCAN} more checks are left for the next scan.")
    shown = due[:REPORTS_PER_SCAN]
    for p in pulls:
        if queue is None or not to_queue(p, config) or p.labelled is None:
            continue
        if (p.repo, p.head, APPROVAL_CHECK) in {(x.repo, x.commit, x.name) for x in due[REPORTS_PER_SCAN:]}:
            continue  # its green report waits for the next scan
        try:
            left = left_queue(r.merge_state(p.repo, p.number).removals, p.labelled[1], config)
        except GhError as e:
            lines.append(f"Whether {p.repo} {p.number} left the merge queue could not be read: {e}.")
            continue
        if left:
            lines.append(f"{p.repo} {p.number} left the merge queue after approved:merge ({left}); it needs the label again.")
            continue
        queue.append(Queued(p.repo, p.number, p.head, p.labelled[1]))
        lines.append(f"{p.repo} {p.number} goes into the merge queue: {p.labelled[0]} added approved:merge.")
    return shown, lines


def _read_label_of(r: Reader, p: OpenPull, config: Config) -> OpenPull:
    """The PR with who added `approved:merge` last and when its head was pushed, if the label is
    on a PR that is not the pipeline's. If that cannot be read, its label decides nothing new."""
    if APPROVE not in p.labels or p.draft or managed(p, config) or p.base != BASE:
        return p
    try:
        events = r.labels(p.repo, p.number)
        by, at = events.labelled_by.get(APPROVE), events.labelled_at.get(APPROVE)
        labelled = (by, at) if by and at and APPROVE not in events.removed_by else None
        return replace(p, labelled=labelled, pushed=r.pushed_at(p))
    except (GhError, KeyError, TypeError, ValueError):
        return replace(p, label_unread=True)


@dataclass(frozen=True)
class Queued:
    """A PR that is not the pipeline's, for the merge queue: its head, and when the label that
    approves it was added."""

    repo: str
    number: int
    head: str
    at: datetime


def queue_json(found: Sequence[Queued]) -> str:
    return json.dumps([{**asdict(q), "at": q.at.isoformat()} for q in found], indent=1)


def queue_from_json(text: str) -> list[Queued]:
    """What `due_checks` put into `queue`. Raises ValueError for anything that it does not write."""
    found = []
    for x in json.loads(text):
        if not isinstance(x, dict) or x.keys() != {"repo", "number", "head", "at"} or x["repo"] not in ORDER:
            raise ValueError("a PR for the merge queue has an unknown form")
        if type(x["number"]) is not int or not re.fullmatch(r"[0-9a-f]{40}", str(x["head"])):
            raise ValueError("a PR for the merge queue has an unknown form")
        found.append(Queued(x["repo"], x["number"], x["head"], datetime.fromisoformat(x["at"])))
    return found


def queue_labelled(w: "Writer", found: Sequence[Queued]) -> int:
    """Put the PRs into the merge queue. Returns how many are there now; an error costs only its PR."""
    done = 0
    for q in found:
        try:
            w.enqueue_labelled(q)
            done += 1
        except (GhError, Changed) as e:
            print(f"{q.repo} {q.number} was not put into the merge queue: {e}")
    return done


def reports_json(reports: Sequence[Report]) -> str:
    return json.dumps([asdict(x) for x in reports], indent=1)


def reports_from_json(text: str) -> list[Report]:
    """The checks that `due_checks` found. Raises ValueError for anything that it does not write."""
    found = []
    for x in json.loads(text):
        if not isinstance(x, dict) or x.keys() != {"repo", "commit", "name", "conclusion", "title"}:
            raise ValueError("a check has an unknown form")
        if not all(isinstance(v, str) for v in x.values()) or not re.fullmatch(r"[0-9a-f]{40}", x["commit"]):
            raise ValueError("a check has an unknown form")
        if x["repo"] not in ORDER or x["name"] not in (APPROVAL_CHECK, PINS_CHECK):
            raise ValueError("a check that the pipeline does not report")
        if x["conclusion"] not in ("success", "failure"):
            raise ValueError("a check has an unknown conclusion")
        found.append(Report(**x))
    return found


def report_checks(w: Writer, reports: Sequence[Report]) -> int:
    """Report the checks. Returns how many GitHub took; the next scan reports the others again.
    After a 403 or 429 there are no more in this scan: the steps need the same token."""
    done = 0
    for x in reports:
        try:
            w.hub.report_check(x)
            done += 1
        except GhError as e:
            print(f"The check {x.name} of {x.commit[:12]} in {x.repo} was not reported: {e}")
            if e.status in (403, 429):
                print("There are no more checks in this scan.")
                break
    return done


# --- the bump ---


def look_for_bump(r: Reader, last: Bump | None, config: Config, now: datetime, landing: bool) -> BumpSeen:
    """What GitHub says about the bump. Raises GhError if something cannot be read.

    Calls: none while landing is off and no bump is under way. Else 1 for the newest release, 1 more
    if that is newer than the last bump, and those of `_read_bump`.
    """
    facts = _read_bump(r, last, config, now, landing) if last else BumpFacts()
    due = None
    if landing and (newest := r.newest_release(bump.UPSTREAM)) and bump.may_follow(newest, last):
        # The lockfile has the pins of all manifests, and CI sees to it that it fits them.
        found = bump.oldest(r.locked_tags(bump.REPO, bump.UPSTREAM))
        due = newest if bump.bump_due({bump.UPSTREAM: found} if found else {}, newest, last) else None
    return BumpSeen(last, facts, due)


def _read_bump(r: Reader, b: Bump, config: Config, now: datetime, landing: bool) -> BumpFacts:
    if b.status == "released":
        return BumpFacts()
    off = not landing
    runs = r.runs(bump.WORKFLOW, now) if b.started else []
    going = any(not run.done and run.title == bump.RUN_TITLE for run in runs)

    def pins() -> str | None:
        return bump.oldest(r.locked_tags(bump.REPO, bump.UPSTREAM))

    if b.pr is None:
        facts = BumpFacts(running=going, off=off)
        if b.status != "making" or b.stopping or bump.under_way(b, facts, now):
            return facts
        return replace(facts, master=pins(), loose=r.branch_head(bump.REPO, bump.BRANCH) is not None)
    events = r.labels(bump.REPO, b.pr)

    def held(label: str) -> bool:
        """Whether it is on the PR, or was removed by somebody who may not do that."""
        if label in events.labelled_by and label not in events.removed_by:
            return True
        return events.removed_by.get(label) not in (None, config.app, *config.approvers)

    if b.status == "stopped":
        let_go = events.removed_by.get("needs-human") in config.approvers and not held("pipeline:skip")
        if not let_go:
            return BumpFacts(off=off)
        pull = r.pull(bump.REPO, b.pr)
        return BumpFacts(
            off=off, let_go=True, open=pull.open, loose=pull.open and pull.head != b.head,
            master=None if b.merged else pins(),
        )  # fmt: skip
    label = next((x for x in ("needs-human", "pipeline:skip") if held(x)), None)
    pull, state = r.pull(bump.REPO, b.pr), r.merge_state(bump.REPO, b.pr)
    facts = BumpFacts(
        running=going, open=pull.open, head=pull.head, merged=state.merged, mergeable=state.mergeable,
        queued=state.queued, removed=left_queue(state.removals, b.updated, config), held=label, off=off,
    )  # fmt: skip
    if state.merged:
        since = b.updated if b.merged else state.merged_at or b.updated
        # The runs first: the tag of a run that has ended is there.
        ended = tuple(r.release_runs(bump.REPO, since))
        return replace(facts, releases=ended, tag=r.release_with(bump.REPO, state.merged))
    if b.stopping or state.queued or b.status == "merged" or bump.under_way(b, facts, now):
        return facts
    facts = replace(facts, master=pins(), loose=pull.open and pull.head != b.head)
    if b.status != "waiting" or not pull.open or pull.head != b.head:
        return facts
    return replace(
        facts,
        strange=_strange(r, b.tag),
        ci_ok=ci_ok_state(r.checks(bump.REPO, pull.head)),
        busy=r.runs_under_way(bump.REPO, pull.head),
        reported=frozenset(k for k, v in r.own_checks(bump.REPO, pull.head).items() if v == "success"),
    )


def _strange(r: Reader, tag: str) -> str:
    """Why the release of formats may not be what was reviewed. Empty also if that cannot be found
    out now: all else about the bump goes on, and without a green approval report nothing merges."""
    try:
        return "" if r.release_on_master(bump.UPSTREAM, tag) else bump.not_reviewed(tag)
    except (GhError, KeyError, TypeError) as e:
        if isinstance(e, GhError) and e.status == 404:
            return bump.deleted(tag)
        print(f"Not known whether {tag} is on master of {bump.UPSTREAM}: {e if isinstance(e, GhError) else type(e).__name__}")
        return ""


def read_bump_run(folder: Path) -> tuple[tuple[int, str] | None, str, bool]:
    """What the job `push` of bump.yml left: the PR with its head, why a person has to decide, and
    whether master had the pins already."""
    problem = folder / "problem.txt"
    said = problem.read_text(encoding="utf-8", errors="replace") if problem.is_file() else ""
    try:
        data = json.loads((folder / "bump.json").read_text(encoding="utf-8"))
        n, head = data["pr"], data["head"]
    except (OSError, ValueError, KeyError, TypeError):
        return None, said, False
    good = type(n) is int and n > 0 and isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head)
    return ((n, head) if good else None), said, data.get("already") is True


def carry_out_bump(w: Writer, a: BumpAction, recorded: Sequence[Bump]) -> tuple[bool, str]:
    """Do this step of the bump: whether all of it worked, and what GitHub refused. `recorded` is
    bumps.json, read by the job with the App's key: no PR merges on the word of the plan alone."""
    b = a.bump
    if list(recorded) != [b] or b.pr is None:
        print(f"The bump to {b.tag}: {a.step} is left out: the bump has changed.")
        return False, ""
    n, calls = b.pr, []
    if a.step == "enqueue":
        calls = [("putting the PR into the merge queue", lambda: w.enqueue_bump(b))]
    elif a.step == "release":
        calls = [(RELEASING + bump.REPO, lambda: w.start_release(bump.REPO))]
    elif a.step == "drop":
        text = f"{set_marker('bump_dropped')}\n\n{bump.drop_text(b, a.why)}"
        # The comment says that the PR is closed, so it waits until that is true.
        calls = [
            ("deleting the branch", lambda: w.delete_bump_branch(b)),
            ("posting the comment", lambda: w.comment_once(bump.REPO, n, "bump_dropped", text)),
        ]
    else:
        key = bump.stop_key(b)
        text = f"{set_marker(key)}\n\n{bump.stop_text(b, w.config)}"
        if not b.merged:
            calls = [("taking the PR out of the merge queue", lambda: w.dequeue(bump.REPO, n))]
        calls += [
            ("setting the label needs-human", lambda: w.add_labels(bump.REPO, n, ["needs-human"])),
            ("posting the comment", lambda: w.comment_once(bump.REPO, n, key, text)),
        ]
    failed, refused = False, []
    for what, call in calls:
        try:
            call()
        except (GhError, Changed) as e:
            print(f"The bump to {b.tag}: {a.step} failed: {what}: {e}")
            failed = True
            if isinstance(e, GhError):
                refused.append(what + (f" (GitHub said: {e.said})" if e.said else ""))
            if a.step == "drop":
                if isinstance(e, Changed):
                    refused.append(f"{what} ({e})")
                break  # a stop tries every call
    return not failed, ", ".join(refused)


# --- the release of a fix ---


@dataclass
class ReleaseSeen:
    """What the scan found out about the issues that wait for a release."""

    actions: list[ReleaseAction] = field(default_factory=list)
    notes: list[tuple[FixSet, FixSet]] = field(default_factory=list)  # a set before and after
    lines: list[str] = field(default_factory=list)  # what the scan prints


def look_for_release(r: Reader, sets: Sequence[FixSet], config: Config, now: datetime) -> ReleaseSeen:
    """The issues whose fix is released: of polars-bio in the newest version on PyPI, of formats and
    functions in the newest release of their own repo (`release.own_repo`). What cannot be read changes
    nothing."""
    out = ReleaseSeen()
    _look_on_pypi(r, sets, config, now, out)
    for repo in release.UPSTREAM_REPOS:
        _look_at_own_release(r, sets, repo, config, now, out)
    return out


def _look_at_own_release(
    r: Reader, sets: Sequence[FixSet], repo: str, config: Config, now: datetime, out: ReleaseSeen
) -> None:
    """The issues of `repo` whose fix is in its newest release on GitHub.

    Calls: none if no issue of the repo waits. Else 1 for its newest release, and nothing more without a
    new one. With one, for each set 2 for the issue, 1 for each PR whose merge is not recorded, and 1 to
    compare.
    """
    if not any(release.waits(s) and release.own_repo(s) == repo for s in sets):
        return
    try:
        tag = r.newest_release(repo)
    except (GhError, KeyError, TypeError) as e:
        out.lines.append(f"No release of {repo} was looked at: {_error(e)}")
        return
    if tag is None:
        return
    for s in release.to_look_at_own(sets, repo, tag):
        about = f"{s.issue_repo} {s.number}"
        try:
            why = release.left_alone(_issue_state(r, s, config))
            commits = {} if why else _merge_commits(r, s)
            there = bool(commits) and r.has_commit(repo, commits[repo], tag)
        except (GhError, KeyError, TypeError, ValueError, AttributeError) as e:
            out.lines.append(f"{about}: not known whether {repo} {tag} has the fix: {_error(e)}")
            continue
        if not commits:
            out.notes.append((s, replace(s, release_done=True, updated=now)))
            out.lines.append(f"{about}: left alone, {why or 'its PRs were not all merged'}.")
        elif there:
            step = release.next_step(s, now)
            out.actions.append(ReleaseAction(s, step, tag))
            out.lines.append(f"{about}: {step}, {repo} {tag} has the fix.")
        else:
            out.notes.append((s, replace(s, release_seen=tag, updated=now)))
            out.lines.append(f"{about}: {repo} {tag} does not have the fix.")


def _look_on_pypi(r: Reader, sets: Sequence[FixSet], config: Config, now: datetime, out: ReleaseSeen) -> None:
    """The issues that wait for polars-bio, whose fix is in the newest version on PyPI.

    Calls: 1 to PyPI if such an issue waits, and nothing more without a new version. With one, 1 or 2 for
    its tag, and for each set 2 for the issue, 1 for each PR whose merge is not recorded, and 1 to compare.
    A set without a PR in polars-bio needs 1 for each repo in the lockfile, and 1 for each to compare.
    """
    if not any(release.waits(s) and release.own_repo(s) == "polars-bio" for s in sets):
        return
    try:
        newest = release.newest_version(r.pypi())
    except (OSError, http.client.HTTPException, ValueError) as e:
        out.lines.append(f"No release was looked at: PyPI did not answer as expected ({type(e).__name__}).")
        return
    due = release.to_look_at(sets, newest)
    if not due:
        return
    try:
        tag = r.tag_commit("polars-bio", newest)
    except (GhError, KeyError, TypeError) as e:
        out.lines.append(f"The tag of polars-bio {newest} was not found: {_error(e)}")
        return
    for s in due:
        about = f"{s.issue_repo} {s.number}"
        try:
            why = release.left_alone(_issue_state(r, s, config))
            commits = {} if why else _merge_commits(r, s)
            there = bool(commits) and _in_version(r, commits, tag)
        except (GhError, KeyError, TypeError, ValueError, AttributeError) as e:
            out.lines.append(f"{about}: not known whether polars-bio {newest} has the fix: {_error(e)}")
            continue
        if not commits:
            out.notes.append((s, replace(s, release_done=True, updated=now)))
            out.lines.append(f"{about}: left alone, {why or 'its PRs were not all merged'}.")
        elif there:
            step = release.next_step(s, now)
            out.actions.append(ReleaseAction(s, step, newest))
            out.lines.append(f"{about}: {step}, polars-bio {newest} has the fix.")
        else:
            out.notes.append((s, replace(s, release_seen=newest, updated=now)))
            out.lines.append(f"{about}: polars-bio {newest} does not have the fix.")


def _error(e: Exception) -> str:
    return str(e) if isinstance(e, GhError) else type(e).__name__


def _issue_state(r: Reader | Writer, s: FixSet, config: Config) -> IssueState:
    issue, events = r.issue(s.issue_repo, s.number), r.labels(s.issue_repo, s.number)
    there = FIXED in issue.labels
    return IssueState(
        open=issue.is_open and not issue.is_moved, labelled=there,
        taken_off=not there and FIXED in events.removed_by, closed_by_app=config.app in events.closed_by,
    )  # fmt: skip


def _merge_commits(r: Reader, s: FixSet) -> dict[str, str]:
    """The commit of each PR on master. Empty if not all were merged, as in a set that ended without."""
    found = {}
    for repo, n in s.prs.items():
        if repo not in s.merged:
            state = r.merge_state(repo, n)
            if state.merged_at is None:
                return {}
            if not state.merged:
                raise ValueError("GitHub does not name the commit of a merge")
        found[repo] = s.merged.get(repo) or state.merged
    return found


def _in_version(r: Reader, commits: Mapping[str, str], tag: str) -> bool:
    """Whether a version of polars-bio, with this commit of its tag, has the fix."""
    if "polars-bio" in commits:  # that PR pins what the others need
        return r.has_commit("polars-bio", commits["polars-bio"], tag)
    for repo, commit in commits.items():
        pins = r.locked_pins("polars-bio", repo, tag)
        if not pins or not all(r.has_commit(repo, commit, pinned) for _, pinned in pins):
            return False
    return True


def close_released(w: Writer, actions: Sequence[ReleaseAction], sets: Sequence[FixSet]) -> list[tuple[bool, str]]:
    """Close the issues, after this job looked again whether it may. For each: whether all was done,
    and which call GitHub refused. `sets`: as the state branch has them."""
    results = []
    for a in actions:
        s, refused = a.set, ""
        about, what = f"{s.issue_repo} {s.number}", "reading the issue"
        try:
            if s not in sets:
                raise Changed("the set has changed")
            if why := release.left_alone(_issue_state(w, s, w.config)):
                raise Changed(why)
            for what, call in _release_calls(w, a):
                call()
            results.append((True, ""))
            continue
        except Changed as e:
            print(f"{about}: {a.step} is left out: {e}.")
        except Exception as e:  # whatever it is: the other issues go on
            print(f"{about}: {a.step} failed: {what}: {_error(e)}")
            if isinstance(e, GhError) and _refuses(e):
                refused = what + (f" (GitHub said: {e.said})" if e.said else "")
        results.append((False, refused))
    return results


def _release_calls(w: Writer, a: ReleaseAction) -> list[tuple[str, Callable[[], Any]]]:
    """In this order: the label tells that the pipeline may still close the issue."""
    at = (a.set.issue_repo, a.set.number)
    key, text = release.comment(a)
    told = ("posting the comment", lambda: w.comment_once(*at, key, f"{set_marker(key)}\n\n{text}"))
    if a.step == "stop":
        return [("setting the label needs-human", lambda: w.add_labels(*at, ["needs-human"])), told]
    return [
        told,
        ("closing the issue", lambda: w.close_issue(*at)),
        (f"removing the label {FIXED}", lambda: w.remove_label(*at, FIXED)),
    ]


def _refuses(e: GhError) -> bool:
    """Whether GitHub answered with a no. Anything else may pass by itself."""
    return e.status is not None and 400 <= e.status < 500 and e.status != 429 and "rate limit" not in e.said.lower()


# --- the job with the App's key, and the record after it ---


def recorded(actions: Sequence[Action], sets: Sequence[FixSet]) -> set[int]:
    """The indices of the actions whose set the state branch has like this. `sets` are read there
    by the job with the App's key: the file with the actions names its own sets, and no merge may
    rest on that alone."""

    def same(a: Action) -> bool:
        s = from_json(a.set)
        now = by_key.get(_key(s))
        if now is None or (now.status, now.prs, now.heads) != (s.status, s.prs, s.heads):
            return False
        # A label that somebody took away is put back for the set as it was before it stopped.
        return a.step == "labels" or now.stopping == s.stopping

    by_key = {_key(s): s for s in sets}
    return {i for i, a in enumerate(actions) if same(a)}


def carry_out(
    w: Writer, actions: Sequence[Action], now: datetime, errors: dict[int, str] | None = None,
    only: set[int] | None = None,
) -> list[int]:  # fmt: skip
    """Do what the plan says. Returns the indices of the actions that were done in full.

    `errors` gets, for those that GitHub refused, which calls failed and its reasons. `only`: the
    indices of the actions that may be done, see `recorded`.
    """
    done = []
    for i, a in enumerate(actions):
        if only is not None and i not in only:
            print(f"{a.set['issue_repo']} {a.set['number']}: {a.step} is left out: the set has changed.")
            continue
        refused = []
        for what, call in _calls(w, a, now):
            try:
                call()
            except (GhError, Changed) as e:
                print(f"{a.set['issue_repo']} {a.set['number']}: {a.step} failed: {what}: {e}")
                said = f" (GitHub said: {e.said})" if isinstance(e, GhError) and e.said else ""
                refused.append((isinstance(e, GhError), what + said))
                # What ends a landing does not wait for a call that fails. Other sets stop there.
                if a.set["status"] != "landing" and not a.set.get("stopping"):
                    break
        if not refused:
            done.append(i)
        elif errors is not None and (texts := [text for by_github, text in refused if by_github]):
            errors[i] = ", ".join(texts)
    return done


def _calls(w: Writer, a: Action, now: datetime) -> list[tuple[str, Callable[[], Any]]]:
    """The calls of the action in their order, each with its name in a text."""
    out: list[tuple[str, Callable[[], Any]]] = []

    def add(what: str, call: Callable[..., Any], *args: Any) -> None:
        out.append((what, lambda: call(*args)))

    def delete(repo: str, name: str, head: str) -> None:
        if not w.delete_branch(repo, name, head):
            print(f"{a.set['issue_repo']} {a.set['number']}: the branch in {repo} has another commit; it stays.")

    for repo, n, head in dict.fromkeys((repo, n, head) for repo, n, head, _ in a.threads):
        threads = [t for r, _, h, t in a.threads if (r, h) == (repo, head)]
        add(f"resolving the threads in {repo}", w.resolve, repo, n, head, threads, now)
    for repo, n, label in a.add:
        add(f"setting the label {label} in {repo}", w.add_labels, repo, n, [label])
    for repo, n, label in a.remove:
        add(f"removing the label {label} in {repo}", w.remove_label, repo, n, label)
    for repo, n in a.dequeue:
        add(f"taking the PR in {repo} out of the merge queue", w.dequeue, repo, n)
    for repo, n, draft in a.drafts:
        add(f"changing the draft in {repo}", w.set_draft, repo, n, draft)
    if a.queue:
        add(f"putting the PR in {a.queue[0]} into the merge queue", w.enqueue, *a.queue, from_json(a.set))
    if a.release:
        add(RELEASING + a.release, w.start_release, a.release)
    if a.comment:
        add("posting the last comment" if a.step == "finish_landing" else "posting the comment", w.comment_once, *a.comment)
    for repo, name, head in a.branches:
        add(f"deleting the branch in {repo}", delete, repo, name, head)
    return out


def done_json(done: Sequence[int], errors: Mapping[int, str]) -> str:
    return json.dumps({"done": list(done), "errors": errors})


def done_from_json(text: str, count: int) -> tuple[list[int], dict[int, str]]:
    """What `carry_out` did and what was refused, of `count` actions. Raises ValueError."""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("done"), list) or not isinstance(data.get("errors"), dict):
        raise ValueError("the list of steps that were done is damaged")
    done, errors = data["done"], {int(i): said for i, said in data["errors"].items()}
    if not all(type(i) is int and 0 <= i < count for i in (*done, *errors)):
        raise ValueError("the list of steps that were done is damaged")
    if not all(isinstance(said, str) for said in errors.values()):
        raise ValueError("the list of steps that were done is damaged")
    return done, errors


def record_done(
    sets: list[FixSet], actions: Sequence[Action], done: Sequence[int], config: Config, now: datetime,
    errors: Mapping[int, str] | None = None,
) -> list[FixSet]:  # fmt: skip
    """The sets after the steps that the App has carried out. `errors`: why GitHub refused others.

    A set that changed since it was planned is left alone: its next scan decides again,
    and the key of each comment keeps it from being posted twice.
    """
    by_key: dict[tuple[str, int], tuple[FixSet, list[Action]]] = {}
    refused = {}
    for i, said in (errors or {}).items():
        planned = from_json(actions[i].set)
        if planned.status == "landing":
            refused[_key(planned)] = (planned, said)
    for i in done:
        a = actions[i]
        if a.step in (*APP_STEPS, "resolve"):
            planned = from_json(a.set)
            by_key.setdefault(_key(planned), (planned, []))[1].append(a)  # two if a landing stops
    out = []
    for s in sets:
        found = by_key.get(_key(s))
        if not found and refused.get(_key(s), (None,))[0] == s:
            s = replace(s, land_error=refused[_key(s)][1])  # for the hand-over, if it goes on like this
        for a in found[1] if found and found[0] == s else ():
            if a.step == "resolve":
                # Which threads, and why: Codex's review of that head found nothing.
                s = replace(s, resolved=(*s.resolved, *(f"{r} {t} {h}" for r, _, h, t in a.threads)))
            else:
                s = after(s, a.step, facts_from_json(a.facts), config, now)  # type: ignore[arg-type]
        out.append(s)
    return out


def actions_json(actions: Sequence[Action]) -> str:
    return json.dumps([asdict(a) for a in actions], indent=1)


def _check_landing(a: Action, s: FixSet) -> None:
    """Refuse what the job with the App's key would merge or release for another set."""
    only = {"enqueue": a.queue, "release": a.release}
    for step, value in only.items():
        if (value is not None) != (a.step == step):
            raise ValueError("an action does not fit its step")
    if a.step in (*only, "finish_landing") and s.status != "landing":
        raise ValueError("the set of the action is not landing")
    if a.queue:
        repo, n, head = a.queue
        if s.prs.get(repo) != n:
            raise ValueError("an action queues a PR that is not the set's")
        if s.heads.get(repo) != head:
            raise ValueError("an action queues a head that is not recorded")
    if a.dequeue and (a.step not in ("clean_up", "close") or any(s.prs.get(repo) != n for repo, n in a.dequeue)):
        raise ValueError("an action takes a PR out of the queue that is not the set's")
    if a.step == "clean_up" and not s.stopping:
        raise ValueError("the set of the action does not stop")
    if a.release and (a.release not in UPSTREAM or a.release not in s.prs):
        raise ValueError("an action releases a repo that the set does not wait for")


def actions_from_json(text: str) -> list[Action]:
    def labels(items: Any) -> tuple[Label, ...]:
        return tuple((str(r), int(n), str(x)) for r, n, x in items)

    found = []
    for a in json.loads(text):
        comment = a["comment"]
        found.append(
            Action(
                set=a["set"], step=str(a["step"]), reason=str(a["reason"]), facts=a["facts"],
                add=labels(a["add"]), remove=labels(a["remove"]),
                comment=None if comment is None else (str(comment[0]), int(comment[1]), str(comment[2]), str(comment[3])),
                drafts=tuple((str(r), int(n), bool(d)) for r, n, d in a["drafts"]),
                threads=tuple((str(r), int(n), str(h), str(x)) for r, n, h, x in a["threads"]),
                branches=tuple((str(r), str(b), str(h)) for r, b, h in a["branches"]),
                queue=None if a["queue"] is None else (str(a["queue"][0]), int(a["queue"][1]), str(a["queue"][2])),
                dequeue=tuple((str(r), int(n)) for r, n in a["dequeue"]),
                release=None if a["release"] is None else str(a["release"]),
            )
        )  # fmt: skip
    for a in found:
        if a.step not in (*APP_STEPS, "labels", "resolve"):
            raise ValueError("an action has an unknown step")
        planned = from_json(a.set)
        # Only the set's own branch, and only when it ends.
        ends = a.step in ("close", "finish_landing")
        if a.branches and (not ends or any(b != branch(planned) for _, b, _ in a.branches)):
            raise ValueError("an action deletes a branch that is not the set's")
        _check_landing(a, planned)
    return found
