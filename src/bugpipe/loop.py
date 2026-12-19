"""The sets of fixes in the workflows.

`scan.yml` reads the facts of each open set (`read_facts`), and `plan` decides the steps:
runs of `fix.yml` and `review.yml` are recorded and started at once; comments, labels and
drafts are carried out by a job with the PR App's key (`carry_out`), and recorded after it
(`record_done`). `fix.yml` and `review.yml` record their start and end here too.

Every record goes through `_update_sets` in cli.py, which may call a change again on newer
sets. So the functions that change sets decide and do nothing else.
"""

import json
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bugpipe.codex import read_codex, threads_to_resolve
from bugpipe.comment import DISCLAIMER
from bugpipe.config import Config
from bugpipe.fix_answer import free_text
from bugpipe.github import (
    CheckRun,
    GhError,
    GitHub,
    Issue,
    LabelEvents,
    OpenIssue,
    PrTalk,
    PullState,
    Runner,
    WorkflowRun,
    download_artifact,
    artifact_names,
    workflow_runs,
)
from bugpipe.evidence import load_proof, proof_state
from bugpipe.pulls import ready_text, set_marker, unrecorded
from bugpipe.reviews import Finding, Review
from bugpipe.sets import (
    _FIXING,
    CiState,
    Facts,
    FixSet,
    Step,
    after,
    branch,
    comment_key,
    from_json,
    new_set,
    next_step,
    rounds_left,
    run_ended,
    sets_to_start,
    size_to_fix,
    to_json,
)
from bugpipe.verdict import ISSUE_REPOS

FIX = "fix.yml"
REVIEW = "review.yml"
ORDER = ("formats", "functions", "polars-bio")  # the order in which the PRs merge
ACCEPT = "accept:review"
RUNS_SINCE = timedelta(days=2)  # runs of a set that can still matter
# The repos whose full CI is a run of its own, started when a draft becomes ready. formats and
# functions have one run only, so it is both.
FULL_CI_REPOS = frozenset({"polars-bio"})
# A run of these Apps is CI. Others, such as Codex, review and do not test.
CI_APPS = frozenset({"github-actions"})
CI_OK = "ci-ok"  # the required check that sums up CI, in all three repos
_RED = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"})
APP_STEPS = ("mark_ready", "back_to_draft", "announce_ready", "hand_over", "close")
REVIEW_TRIES = 3  # how many review runs are looked at for Claude's review
# The artifacts that fix.yml and review.yml keep, and that later runs read.
ROUND_ARTIFACT = "fix"  # fix.json, findings.json, patches/<repo>.patch
PROOF_ARTIFACT = "proof"  # plan.json, proof.json, result.json, runs/
HEADS_ARTIFACTS = ("heads-3", "heads-2", "heads-1")  # of the stages of the push, the last first
CLAUDE_ARTIFACT = "claude-review"  # review.json, kept after the App has answered Codex


def fix_title(repo: str, number: int) -> str:
    """The `run-name` of fix.yml, without a dry run."""
    return f"fix {repo} {number}"


def review_title(repo: str, number: int) -> str:
    return f"review {repo} {number}"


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

    def artifact(self, run: int, name: str, folder: Path) -> bool:
        """Put the artifact into the folder. False if the run has no such artifact any more."""
        if name not in artifact_names(self.runner, run):
            return False
        download_artifact(self.runner, run, name, folder)
        return True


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
    """Whether a fix or review run of the set is under way, also one that waits for a machine."""
    titles = {fix_title(s.issue_repo, s.number), review_title(s.issue_repo, s.number)}
    return any(not run.done and run.title in titles for f in (FIX, REVIEW) for run in r.runs(f, now))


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


def read_facts(r: Reader, s: FixSet, config: Config, now: datetime, claude: StoredReview | None = None) -> Seen:
    """What GitHub says about the set now. Raises GhError if something cannot be read.

    `claude`: Claude's review of the heads, if the caller has it before it is kept.
    """
    issue = r.issue(s.issue_repo, s.number)
    is_open = issue.is_open and not issue.is_moved
    events = r.labels(s.issue_repo, s.number)
    fix_prs = tuple(r.fix_prs(s.issue_repo, s.number)) if is_open else ()
    pulls = {repo: r.pull(repo, n) for repo, n in s.prs.items()}
    heads = {repo: p.head for repo, p in pulls.items()}
    ci: dict[str, CiState] = {}
    full: dict[str, CiState] = {}
    red: dict[str, tuple[str, ...]] = {}
    red_runs: dict[str, tuple[CheckRun, ...]] = {}
    for repo, p in pulls.items():
        if not p.open:
            continue
        checks = r.checks(repo, p.head)
        ci[repo], red[repo] = ci_state(checks)
        red_runs[repo] = failed_runs(checks)
        # The newest run of each check, also of the full CI: what the next round must fix.
        if repo in FULL_CI_REPOS:
            ready = None if p.draft else r.ready_at(repo, s.prs[repo])
            full[repo] = "missing" if ready is None else ci_state(checks, ready)[0]
        else:
            full[repo] = ci[repo]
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
    own = frozenset(
        repo for repo, p in pulls.items()
        if "fixing" in (s.status, s.stopped_in) and p.open and p.head != s.heads.get(repo)
        and r.unrecorded(s, repo, p.head)
    )  # fmt: skip
    facts = Facts(
        issue_open=is_open,
        issue_labels=frozenset(issue.labels),
        heads=heads,
        prs_open={repo: p.open for repo, p in pulls.items()},
        other_fix_prs=fix_prs,
        ci=ci,
        evidence=s.evidence,
        claude=review,
        codex=codex,
        running=running(r, s, now),
        full_ci=full,
        removed_by={k: v for k, v in events.removed_by.items() if k not in issue.labels},
        prs_merged=frozenset(repo for repo, p in pulls.items() if p.merged),
        review_accepted=accepted,
        unrecorded=own,
    )
    return Seen(facts, claude, red, red_runs, resolve)


def facts_json(f: Facts) -> dict[str, Any]:
    data = asdict(f)
    data["issue_labels"] = sorted(f.issue_labels)
    data["prs_merged"] = sorted(f.prs_merged)
    data["unrecorded"] = sorted(f.unrecorded)
    return json.loads(json.dumps(data))  # as it comes back from the artifact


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
        unrecorded=frozenset(data.get("unrecorded", ())),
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
        for file, title in ((FIX, fix_title(s.issue_repo, s.number)), (REVIEW, review_title(s.issue_repo, s.number)))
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
                holds = (
                    pushed.complete
                    and r.artifact(run.id, PROOF_ARTIFACT, folder / "proof")
                    and proof_holds(folder / "proof", s, pushed)
                )
                return Ended(s.started, run.id, pushed.prs, pushed.heads, "passed" if holds else "failed")
    return Ended(s.started, run.id)


@dataclass(frozen=True)
class Pushed:
    """heads.json of a push. `digest`: the patch_digest of what was pushed. `complete`: false
    if the push stopped half way; its commits are still the pipeline's own, and the next
    round pushes on top of them."""

    prs: dict[str, int]
    heads: dict[str, str]
    digest: str | None
    complete: bool = True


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
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if type(complete) is not bool or not set(prs) <= set(ISSUE_REPOS):
        return None
    if complete and prs.keys() != heads.keys():
        return None
    heads = {repo: heads[repo] for repo in prs if repo in heads}
    prs = {repo: prs[repo] for repo in heads}
    if not prs or not prs.keys() >= s.prs.keys() or (not complete and (prs, heads) == (dict(s.prs), dict(s.heads))):
        return None
    return Pushed(prs, heads, digest if isinstance(digest, str) else None, complete)


def proof_holds(folder: Path, s: FixSet, pushed: Pushed) -> bool:
    """Whether the proof in the folder of the artifact `proof` holds for what was pushed: as
    the evidence comment says, only a proof of this round and of these patches counts."""
    proof = load_proof(folder / "plan.json", folder / "proof.json", folder / "runs")
    return proof_state(replace(s, prs=pushed.prs, heads=pushed.heads), proof, pushed.digest)[0] == "passed"


def look(r: Reader, s: FixSet, config: Config, now: datetime) -> tuple[Ended | None, Seen]:
    """A run of the set that ended without its record, and the facts of the set after it.

    The facts are those of the set with the run recorded: its PRs are known only then.
    """
    ended = find_ended(r, s, now)
    return ended, read_facts(r, apply_ended(s, ended, now) if ended else s, config, now)


def apply_ended(s: FixSet, e: Ended, now: datetime) -> FixSet:
    """The set after a run that ended without its record."""
    if s.started != e.started:
        return s  # recorded meanwhile
    if e.heads is None:
        return run_ended(s, now)
    return replace(run_ended(s, now, e.prs, e.heads), evidence=e.evidence, fix_run=e.run)


# --- texts ---


def _pr_list(s: FixSet, config: Config) -> str:
    return "\n".join(f"{i}. {config.repos[r]}#{s.prs[r]:d}" for i, r in enumerate((r for r in ORDER if r in s.prs), 1))


def hand_over_text(s: FixSet, reason: str, f: Facts, config: Config) -> str:
    """The comment of `hand_over`: what is disputed, in which rounds, and the three ways on."""
    parts = [
        set_marker(comment_key(s, "hand_over")),
        "The automatic fix stopped, and a maintainer has to decide how it goes on.",
        f"**Why:** {free_text(reason, 1_500)}",
    ]
    first = s.resumed_round + 1
    rounds = f"round {s.round}" if first >= s.round else f"rounds {first} to {s.round}"
    counts = ", ".join(str(n) for n in s.open_findings)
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
    parts.append(
        "\n".join([
            "**Ways on:**",
            f"- Remove the label needs-human: the set goes on, for up to {config.rounds} more rounds.",
            f"- Add the label {ACCEPT} to overrule the reviews of the current commits.",
            "- Close the PRs, which ends the set.",
        ])
    )  # fmt: skip
    parts.append(DISCLAIMER)
    return "\n\n".join(parts) + "\n"


def refused_text(s: FixSet, config: Config) -> str:
    """The comment for a feature request of formats or functions: no round was run."""
    return "\n\n".join([
        set_marker(comment_key(s, "hand_over")),
        "The pipeline does not fix feature requests in formats and functions by itself yet, so it "
        "starts no fix round for this issue. A maintainer can implement it by hand, or close the issue.",
        "Removing the label needs-human does not help: the pipeline would refuse the issue again.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def _open(s: FixSet, f: Facts) -> list[Finding]:
    reviews = [f.claude, *(f.codex.get(repo) for repo in s.prs)]
    return [x for r in reviews if r for x in r.findings if x.severity != "note"]


def close_text(s: FixSet, reason: str) -> str:
    return "\n\n".join([
        set_marker(comment_key(s, "close")),
        f"The automatic fix for this issue has ended: {free_text(reason, 500)}.",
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


@dataclass(frozen=True)
class Start:
    """A run to start after the record is saved."""

    file: str
    inputs: Mapping[str, str]


@dataclass
class Plan:
    sets: list[FixSet]
    actions: list[Action] = field(default_factory=list)
    starts: list[Start] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)  # what the scan prints


def _key(s: FixSet) -> tuple[str, int]:
    return s.issue_repo, s.number


def _labels_back(s: FixSet, f: Facts, config: Config) -> tuple[Label, ...]:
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
    return tuple(found)


def _without_stop(s: FixSet) -> tuple[Label, ...]:
    """needs-human off the issue and the lead PR, when the set goes on."""
    remove = [(s.issue_repo, s.number, "needs-human")]
    if first := lead(s):
        remove.append((first, s.prs[first], "needs-human"))
    return tuple(remove)


def _step_action(s: FixSet, step: Step, reason: str, f: Facts, config: Config, resumes: bool) -> Action:
    first = lead(s)
    # A person let the set go on, or accepted the review.
    remove = _without_stop(s) if resumes else ()
    common = {"set": to_json(s), "step": step, "reason": reason, "facts": facts_json(f), "remove": remove}
    open_prs = [r for r in ORDER if r in s.prs and f.prs_open.get(r)]
    match step:
        case "hand_over":
            add = [(s.issue_repo, s.number, "needs-human")]
            if first and f.prs_open.get(first):
                add.append((first, s.prs[first], "needs-human"))
            text = hand_over_text(s, reason, f, config)
            key = comment_key(s, "hand_over")
            return Action(**common | {"remove": ()}, add=tuple(add), comment=(s.issue_repo, s.number, key, text))
        case "close":
            text = close_text(s, reason)
            # Else the next set for the issue finds the branch and stops. Not under an open
            # PR: deleting its branch would close it.
            ended = tuple((r, branch(s), s.heads[r]) for r in ORDER if r in s.heads and not f.prs_open.get(r))
            return Action(**common, comment=(s.issue_repo, s.number, comment_key(s, "close"), text), branches=ended)
        case "announce_ready":
            key = comment_key(s, "announce_ready")
            return Action(**common, comment=(s.issue_repo, s.number, key, ready_text(s, config)))
        case "mark_ready":
            return Action(**common, drafts=tuple((r, s.prs[r], False) for r in open_prs))
        case "back_to_draft":
            return Action(**common, drafts=tuple((r, s.prs[r], True) for r in open_prs))
    raise ValueError(f"{step} is not done by the App")


def plan(
    sets: list[FixSet],
    seen: Mapping[tuple[str, int], tuple[FixSet, Seen]],
    ended: Mapping[tuple[str, int], Ended],
    config: Config,
    now: datetime,
    new: Sequence[tuple[str, int, str]] = (),
    base: Mapping[str, str] | None = None,
) -> Plan:
    """Decide the next step of every open set, and which new sets start.

    `seen` has the facts that were read, with the version of the set they were read for. A
    set that has changed since is left for the next scan. `ended` has the runs that ended
    without a record. `new` are issues that may get a set (repo, number, size), the oldest
    first, with `base`, the newest commits. Pure: it changes nothing outside.
    """
    out = Plan([])
    active = sum(s.status in _FIXING for s in sets)
    for s in sets:
        key = _key(s)
        if s.status == "closed" or key not in seen or seen[key][0] != s:
            if key in ended:
                s = apply_ended(s, ended[key], now)
            out.sets.append(s)
            continue
        f = seen[key][1].facts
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
        if resolve := seen[key][1].resolve:
            # Codex found nothing on these commits, but left its threads open. The next scan reads it anew.
            threads = tuple((repo, s.prs[repo], s.heads[repo], t) for repo, ids in resolve.items() for t in ids)
            why = "Codex found nothing on the newest commits"
            out.actions.append(Action(to_json(s), "resolve", why, facts_json(f), threads=threads))
            out.lines.append(f"{s.issue_repo} {s.number}: resolve {len(threads)} threads of Codex, {why}.")
            out.sets.append(s)
            continue
        if back := _labels_back(s, f, config):
            out.actions.append(Action(to_json(s), "labels", "a label was removed by somebody else", facts_json(f), add=back))
            out.sets.append(s)
            continue
        step, reason = next_step(s, f, config, now)
        changed = after(s, step, f, config, now)
        resumes = s.status == "needs_human" and changed.status != "needs_human"
        if resumes and step not in ("hand_over", "close") and active >= config.sets_fixing:
            step, reason, changed = "wait", f"{config.sets_fixing} sets are in work already", s
            resumes = False
        if step == "start_fix_round" and rounds_left([*out.sets, *sets[len(out.sets) :]], config, now) <= 0:
            step, reason, changed = "wait", "the fix rounds of the day are used up", s
        out.lines.append(f"{s.issue_repo} {s.number}: {step}, {reason}.")
        if step in APP_STEPS:
            out.actions.append(_step_action(s, step, reason, f, config, resumes))
            out.sets.append(s)
            continue
        if resumes:
            active += 1
            why = "a person let the set go on"
            out.actions.append(Action(to_json(changed), "labels", why, facts_json(f), remove=_without_stop(s)))
        out.sets.append(changed)
        if step == "start_fix_round":
            out.starts.append(Start(FIX, {"repo": s.issue_repo, "number": str(s.number), "dry_run": "false"}))
        elif step in ("start_review", "request_codex"):
            ask = "codex" if step == "request_codex" else "claude"
            # Codex is asked together with the first review of the commits, if it was not yet.
            if step == "start_review" and changed.status in ("reviewing", "full_ci") and not changed.codex_asked:
                ask = "both"
                out.sets[-1] = after(changed, "request_codex", f, config, now)
            out.starts.append(Start(REVIEW, {"repo": s.issue_repo, "number": str(s.number), "ask": ask}))
    for repo, number, size in new:
        if base is None:
            break
        made = new_set(repo, number, size, base, now)
        if not _may_start(out.sets, config, now):
            break
        out.sets.append(made)
        out.starts.append(Start(FIX, {"repo": repo, "number": str(number), "dry_run": "false"}))
        out.lines.append(f"{repo} {number}: a new set of size {size}.")
    return out


def _may_start(sets: list[FixSet], config: Config, now: datetime) -> bool:
    return (
        sum(s.status in _FIXING for s in sets) < config.sets_fixing
        and sum(s.status != "closed" for s in sets) < config.sets_open
        and rounds_left(sets, config, now) > 0
    )


def new_candidates(
    r: Reader, issues: list[OpenIssue], sets: list[FixSet], config: Config, now: datetime
) -> list[tuple[str, int, str]]:
    """The issues that may get a set now, after their labels were read with REST.

    GraphQL does not tell a label of the Codex request App from one of the maintainer. An
    issue whose events cannot be read gets no set.
    """
    found = []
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
        found.append((issue.repo, issue.number, size))
    return found


# --- the job with the App's key, and the record after it ---


def carry_out(w: Writer, actions: Sequence[Action], now: datetime) -> list[int]:
    """Do what the plan says. Returns the indices of the actions that were done in full."""
    done = []
    for i, a in enumerate(actions):
        try:
            for repo, n, head in dict.fromkeys((repo, n, head) for repo, n, head, _ in a.threads):
                w.resolve(repo, n, head, [t for r, _, h, t in a.threads if (r, h) == (repo, head)], now)
            for repo, n, label in a.add:
                w.add_labels(repo, n, [label])
            for repo, n, label in a.remove:
                w.remove_label(repo, n, label)
            for repo, n, draft in a.drafts:
                w.set_draft(repo, n, draft)
            if a.comment:
                repo, n, key, text = a.comment
                w.comment_once(repo, n, key, text)
            for repo, name, head in a.branches:
                if not w.delete_branch(repo, name, head):
                    print(f"{a.set['issue_repo']} {a.set['number']}: the branch in {repo} has another commit; it stays.")
        except (GhError, Changed) as e:
            print(f"{a.set['issue_repo']} {a.set['number']}: {a.step} failed: {e}")
            continue
        done.append(i)
    return done


def record_done(
    sets: list[FixSet], actions: Sequence[Action], done: Sequence[int], config: Config, now: datetime
) -> list[FixSet]:
    """The sets after the steps that the App has carried out.

    A set that changed since it was planned is left alone: its next scan decides again,
    and the key of each comment keeps it from being posted twice.
    """
    by_key = {}
    for i in done:
        a = actions[i]
        if a.step in (*APP_STEPS, "resolve"):
            planned = from_json(a.set)
            by_key[_key(planned)] = (planned, a)
    out = []
    for s in sets:
        found = by_key.get(_key(s))
        if found and found[0] == s:
            a = found[1]
            if a.step == "resolve":
                # Which threads, and why: Codex's review of that head found nothing.
                s = replace(s, resolved=(*s.resolved, *(f"{r} {t} {h}" for r, _, h, t in a.threads)))
            else:
                s = after(s, a.step, facts_from_json(a.facts), config, now)  # type: ignore[arg-type]
        out.append(s)
    return out


def actions_json(actions: Sequence[Action]) -> str:
    return json.dumps([asdict(a) for a in actions], indent=1)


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
            )
        )  # fmt: skip
    for a in found:
        if a.step not in (*APP_STEPS, "labels", "resolve"):
            raise ValueError("an action has an unknown step")
        planned = from_json(a.set)
        # Only the set's own branch, and only when it ends.
        if a.branches and (a.step != "close" or any(b != branch(planned) for _, b, _ in a.branches)):
            raise ValueError("an action deletes a branch that is not the set's")
    return found
