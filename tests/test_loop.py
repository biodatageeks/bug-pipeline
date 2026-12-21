"""The loop of the sets of fixes: what scan.yml, fix.yml and review.yml decide and record.

The simulations at the end drive the same functions as the workflows, against a small
world in memory instead of GitHub.
"""

import json
import shutil
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from bugpipe import cli, loop, rounds
from bugpipe.config import load_config
from bugpipe.github import (
    CheckRun,
    Comment,
    GhError,
    GitHub,
    Issue,
    LabelEvents,
    MergeState,
    OpenIssue,
    PullState,
    QueueRemoval,
    WorkflowRun,
)
from bugpipe.github import Unreadable
from bugpipe.merge_checks import APPROVAL_CHECK, PINS_CHECK, UNREAD, OpenPull, Report
from bugpipe.reviews import Finding, Review
from bugpipe.sets import comment_key, land_ended, new_set, next_step, run_ended, to_json
from fake_gh import NO_NETWORK, FakeGh, http_error, pages

CONFIG = replace(
    load_config(Path("config/pipeline.toml")),
    approvers=("mary",),
    sets_fixing=3,
    sets_open=8,
    rounds=5,
    rounds_without_progress=2,
    fix_rounds_per_day=10,
)
APP = CONFIG.app
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
BASE = {"polars-bio": "a" * 40, "formats": "b" * 40, "functions": "c" * 40}
EVENTS = "repos/biodatageeks/datafusion-bio-functions/issues/345/events?per_page=100"


def sha(text):
    return (text * 40)[:40]


# --- the labels, from REST ---


def event(kind, label, actor, at, app=None):
    return {
        "event": kind,
        "label": {"name": label},
        "actor": {"login": actor, "type": "User"},
        "created_at": at,
        "performed_via_github_app": {"slug": app} if app else None,
    }


def label_events(*events):
    gh = FakeGh({("GET", EVENTS): pages(list(events))})
    return GitHub(CONFIG, runner=gh).label_events("functions", 345)


REQUEST_APP = "biodatageeks-codex-request"


def test_a_label_set_through_the_codex_app_is_not_the_maintainer_s():
    found = label_events(event("labeled", "size:S", "mary", "2026-12-17T10:00:00Z", REQUEST_APP))
    assert found.labelled_by["size:S"] == f"mary via {REQUEST_APP}"
    assert found.labelled_by["size:S"] not in CONFIG.approvers
    found = label_events(
        event("labeled", "needs-human", APP, "2026-12-17T09:00:00Z", "biodatageeks-bug-pipeline"),
        event("unlabeled", "needs-human", "mary", "2026-12-17T10:00:00Z", REQUEST_APP),
    )
    assert found.removed_by["needs-human"] == f"mary via {REQUEST_APP}"


def test_a_label_set_through_any_other_app_is_not_the_maintainer_s_either():
    # Any App that acts with an approver's token: only a null performed_via_github_app counts.
    found = label_events(
        event("labeled", "size:M", "mary", "2026-12-17T10:00:00Z", "some-other-app"),
        event("unlabeled", "needs-human", "mary", "2026-12-17T10:00:00Z", "some-other-app"),
        event("labeled", "confirmed", APP, "2026-12-17T09:00:00Z", "biodatageeks-bug-pipeline"),
    )
    assert found.labelled_by == {"size:M": "mary via some-other-app", "confirmed": APP}
    assert found.removed_by == {"needs-human": "mary via some-other-app"}
    assert not {*found.labelled_by.values(), *found.removed_by.values()} & set(CONFIG.approvers)


def test_the_app_removes_and_sets_again_what_the_maintainer_set():
    found = label_events(
        event("labeled", "size:S", "mary", "2026-12-17T09:00:00Z"),
        event("unlabeled", "size:S", "mary", "2026-12-17T10:00:00Z", REQUEST_APP),
        event("labeled", "size:S", "mary", "2026-12-17T11:00:00Z", REQUEST_APP),
    )
    # The last event counts, and the older one of the maintainer does not come back.
    assert found.labelled_by == {"size:S": f"mary via {REQUEST_APP}"}
    assert found.removed_by == {}
    assert found.labelled_at["size:S"] == datetime(2026, 12, 17, 11, tzinfo=UTC)


def test_the_same_events_without_an_app_count():
    found = label_events(
        event("unlabeled", "size:S", "mary", "2026-12-17T10:00:00Z"),
        event("labeled", "size:S", "mary", "2026-12-17T09:00:00Z"),  # out of order on purpose
        event("labeled", "confirmed", "mary", "2026-12-17T09:30:00Z"),
    )
    assert found.labelled_by == {"confirmed": "mary", "size:S": "mary"}
    assert found.removed_by == {"size:S": "mary"}  # removed after it was set


def test_a_new_set_needs_labels_that_rest_says_are_the_maintainer_s():
    issue = OpenIssue(
        "functions", 345, "reporter", NOW - timedelta(days=1), frozenset({"confirmed", "size:S"}),
        labelled_by={"confirmed": APP, "size:S": "mary"},
    )  # fmt: skip
    world = World()
    world.events = LabelEvents({"confirmed": APP, "size:S": f"mary via {REQUEST_APP}"}, {}, {})
    assert loop.new_candidates(world, [issue], [], CONFIG, NOW) == []
    world.events = LabelEvents({"confirmed": APP, "size:S": "mary"}, {}, {})
    assert loop.new_candidates(world, [issue], [], CONFIG, NOW) == [("functions", 345, "S", "bug")]


def test_an_approved_feature_starts_a_set_of_kind_feature():
    issue = OpenIssue(
        "polars-bio", 77, "reporter", NOW - timedelta(days=1), frozenset({"enhancement", "size:S", "approved:feature"}),
        labelled_by={"enhancement": APP, "size:S": "mary", "approved:feature": "mary"},
    )  # fmt: skip
    world = World()
    world.events = LabelEvents({"enhancement": APP, "size:S": "mary", "approved:feature": "mary"}, {}, {})
    new = loop.new_candidates(world, [issue], [], CONFIG, NOW)
    assert new == [("polars-bio", 77, "S", "feature")]
    planned = loop.plan([], {}, {}, CONFIG, NOW, new, BASE)
    assert [s.kind for s in planned.sets] == ["feature"]
    assert [x.file for x in planned.starts] == [loop.FIX]
    assert planned.lines[-1].endswith("a new set of size S (feature).")


def test_the_feature_refusal_text():
    base = {"polars-bio": "a" * 40, "formats": "b" * 40}
    own = loop.refused_text(new_set("polars-bio", 7, "S", base, NOW, kind="feature"), CONFIG)
    assert (
        "The triage could not show on master that this feature is missing, so no automatic change "
        "could be proven. A maintainer can build it by hand, or re-run the triage."
    ) in own
    assert (
        "Once a new triage shows on master that the feature is missing, remove the label needs-human "
        "and the change goes on. Removing it without a new triage gets the same answer again."
    ) in own
    assert "does not help" not in own
    rust = loop.refused_text(new_set("formats", 7, "S", base, NOW, kind="feature"), CONFIG)
    assert "does not fix feature requests in formats and functions" in rust


# --- CI ---


def check(name, status="completed", conclusion="success", started=NOW, app="github-actions", suite=0):
    return CheckRun(7, name, app, status, conclusion, started, suite)


def test_ci_takes_the_newest_run_of_each_check():
    assert loop.ci_state([]) == ("missing", ())
    assert loop.ci_state([check("a"), check("b", "in_progress", None)]) == ("running", ())
    assert loop.ci_state([check("a", conclusion="failure"), check("b", "in_progress", None)]) == (
        "failed", ("a",),
    )  # fmt: skip
    again = [check("a", conclusion="failure", started=NOW), check("a", started=NOW + MINUTE)]
    assert loop.ci_state(again) == ("passed", ())
    # Codex and other Apps review, they do not test.
    assert loop.ci_state([check("Codex", conclusion="failure", app="chatgpt-codex")]) == ("missing", ())


def cancelled_run(suite=1):
    """The jobs of polars-bio #548's run that GitHub cancelled, as a newer one replaced it."""
    return [
        check("changes", conclusion="cancelled", suite=suite),
        check("linux_tests", conclusion="cancelled", suite=suite),  # its matrix was never made
        check("ci-ok", conclusion="failure", suite=suite),  # sums up the jobs that were cancelled
    ]


def test_a_cancelled_run_does_not_count_once_a_newer_one_is_there():
    newer = [
        check("changes", started=NOW + MINUTE, suite=2),
        check("linux_tests (x86_64, 3.14)", "in_progress", None, started=NOW + MINUTE, suite=2),
    ]
    for checks in (cancelled_run() + newer, newer + cancelled_run()):
        assert loop.ci_state(checks) == ("running", ())
        assert loop.ci_state(checks, NOW) == ("running", ())
        assert loop.failed_runs(checks) == ()
    done = [
        newer[0],
        check("linux_tests (x86_64, 3.14)", started=NOW + MINUTE, suite=2),
        check("ci-ok", started=NOW + 2 * MINUTE, suite=2),
    ]
    assert loop.ci_state(cancelled_run() + done) == ("passed", ())
    done[1] = check("linux_tests (x86_64, 3.14)", conclusion="failure", started=NOW + MINUTE, suite=2)
    assert loop.ci_state(cancelled_run() + done) == ("failed", ("linux_tests (x86_64, 3.14)",))


def test_a_cancelled_run_counts_if_nothing_replaced_it():
    # A build that takes too long is cancelled as well, and then nothing else tells of it.
    red = ("changes", "ci-ok", "linux_tests")
    assert loop.ci_state(cancelled_run()) == ("failed", red)
    # An older run, or one of another workflow, which has none of its jobs, replaces nothing.
    assert loop.ci_state([*cancelled_run(2), check("changes", suite=1)])[0] == "failed"
    assert loop.ci_state([*cancelled_run(), check("Analyze", suite=2)]) == ("failed", red)


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_a_cancelled_run_still_counts_if_a_job_of_it_failed(conclusion):
    # Fail-fast cancels the other jobs of a matrix, and the newer run may be one of another workflow.
    old = [*cancelled_run(), check("lint", conclusion=conclusion, suite=1)]
    newer = [check("changes", started=NOW + MINUTE, suite=2)]
    assert loop.ci_state(old + newer) == ("failed", ("ci-ok", "lint", "linux_tests"))


def test_a_run_that_failed_by_itself_still_counts_beside_a_newer_one():
    old = [check("build", suite=1), check("lint", conclusion="failure", suite=1)]
    assert loop.ci_state([*old, check("build", suite=2)]) == ("failed", ("lint",))


def test_the_full_run_counts_only_after_the_pr_became_ready():
    checks = [check("short", started=NOW - MINUTE), check("long", started=NOW + MINUTE, conclusion="failure")]
    assert loop.ci_state(checks, NOW) == ("failed", ("long",))
    assert loop.ci_state(checks[:1], NOW) == ("missing", ())


# --- texts ---


def test_the_hand_over_names_what_is_disputed_and_the_three_ways_on():
    s = replace(
        new_set("functions", 345, "S", BASE, NOW), status="reviewing", round=3, prs={"functions": 400},
        heads={"functions": sha("1")}, open_findings=(2, 2), evidence="passed",
    )  # fmt: skip
    disputed = Finding("codex-77", "functions", "src/a.rs", 3, "blocking", "wrong @codex", disputed=True)
    f = replace(loop.neutral_facts(s), codex={"functions": Review("done", s.heads, (disputed,))})
    text = loop.hand_over_text(s, "no progress in 2 rounds", f, CONFIG)
    assert text.startswith(loop.set_marker(comment_key(s, "hand_over")) + "\n")
    assert "rounds 1 to 3" in text and "2, 2" in text
    assert "`codex-77`" in text and "biodatageeks/datafusion-bio-functions#400" in text
    assert "Remove the label needs-human" in text and loop.ACCEPT in text and "Close the PRs" in text
    assert "@codex" not in text and "Fixes #" not in text


# --- a small world for the simulations ---


@dataclass
class Pr:
    number: int
    head: str
    draft: bool = True
    open: bool = True
    merged: bool = False
    ready_at: datetime | None = None


@dataclass
class World(loop.Reader):
    """GitHub as the loop reads it. Runs end at once."""

    labels_now: set = field(default_factory=lambda: {"confirmed", "size:S"})
    events: LabelEvents = field(default_factory=lambda: LabelEvents({"confirmed": APP, "size:S": "mary"}, {}, {}))
    prs: dict = field(default_factory=dict)  # repo -> Pr
    checks_of: dict = field(default_factory=dict)  # commit -> [CheckRun]
    job_logs: dict = field(default_factory=dict)  # check run id -> text; others cannot be read
    workflow: dict = field(default_factory=lambda: {loop.FIX: [], loop.REVIEW: [], loop.LAND: []})
    stored: dict = field(default_factory=dict)  # run id -> {artifact: {file: text}}
    codex_of: dict = field(default_factory=dict)  # commit -> what Codex found in its review of it
    # Codex's threads: [repo, id, commit, resolved]. Codex never resolves them itself.
    threads: list = field(default_factory=list)
    comments: dict = field(default_factory=dict)  # (repo, number) -> [Comment]
    pr_labels: dict = field(default_factory=dict)  # (repo, number) -> labels of a PR
    drafts: list = field(default_factory=list)
    branches: dict = field(default_factory=dict)  # repo -> the commit of bugfix/functions-345
    issue_open: bool = True
    next_id: int = 1000
    config = CONFIG

    # Reader
    def issue(self, repo, n):
        labels = self.labels_now if (repo, n) == ("functions", 345) else self.pr_labels.get((repo, n), set())
        return Issue(n, "a bug", "reporter", "text", frozenset(labels), self.issue_open, False, False)

    def open_issues(self, repo):
        return []

    def labels(self, repo, n):
        return self.events

    def fix_prs(self, repo, n):
        return []

    def pull(self, repo, n):
        p = self.prs[repo]
        return PullState(p.open, p.merged, p.head, p.draft, f"node-{repo}")

    def checks(self, repo, commit):
        return self.checks_of.get(commit, [])

    def job_log(self, repo, job_id):
        if job_id not in self.job_logs:
            raise GhError(1, f"GET jobs/{job_id}/logs", 404, "gone", 1)
        return self.job_logs[job_id]

    def ready_at(self, repo, n):
        return self.prs[repo].ready_at

    def commit_time(self, repo, commit):
        return NOW

    def newest(self, repo):
        return BASE[repo]

    def codex(self, repo, n, head, now):
        if head not in self.codex_of:
            return Review("missing", {}, (), "not asked")
        # As read_codex: every thread that is open counts, also of older commits.
        found = tuple(
            Finding(f"codex-{id}", repo, "src/a.rs", 1, "blocking", "bad")
            for r, id, _, resolved in self.threads
            if r == repo and not resolved
        )
        return Review("done", {repo: head}, found)

    def resolvable(self, repo, n, head, now):
        """As codex.threads_to_resolve: only after a review of the head that found nothing."""
        if self.codex_of.get(head) != []:
            return ()
        return tuple(id for r, id, commit, resolved in self.threads if r == repo and not resolved and commit != head)

    # Its PRs are not merged by the pipeline: the facts of a landing say that nothing is known yet.
    def merge_state(self, repo, n):
        return MergeState(False, None, None, None, ())

    def own_checks(self, repo, commit):
        return {}

    def runs_under_way(self, repo, commit):
        return False

    def runs(self, file, now):
        return sorted(self.workflow[file], key=lambda r: r.created, reverse=True)

    def artifact(self, run, name, folder):
        files = self.stored.get(run, {}).get(name)
        if files is None:
            return False
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        return True

    # what the App writes
    def run(self, file, title, now, artifacts=None, done=True):
        self.next_id += 1
        self.workflow[file].append(WorkflowRun(self.next_id, title, now, done, done))
        self.stored[self.next_id] = artifacts or {}
        return self.next_id


class FakeHub:
    """The calls of loop.Writer, on the world."""

    def __init__(self, world):
        self.world = world

    def add_labels(self, repo, n, labels):
        if (repo, n) == ("functions", 345):
            self.world.labels_now |= set(labels)
        else:
            self.world.pr_labels.setdefault((repo, n), set()).update(labels)

    def remove_label(self, repo, n, label):
        if (repo, n) == ("functions", 345):
            self.world.labels_now.discard(label)
        else:
            self.world.pr_labels.setdefault((repo, n), set()).discard(label)

    def comments(self, repo, n):
        return list(self.world.comments.get((repo, n), []))

    def is_own(self, comment, marker):
        return comment.author == APP and comment.body.startswith(marker)

    def post_comment(self, repo, n, marker, body):
        assert body.startswith(marker)
        talk = self.world.comments.setdefault((repo, n), [])
        talk.append(Comment(len(talk) + 1, APP, body))

    def pull(self, repo, n):
        return self.world.pull(repo, n)

    def branch_head(self, repo, name):
        assert name == "bugfix/functions-345"
        return self.world.branches.get(repo)

    def delete_branch(self, repo, name):
        assert name == "bugfix/functions-345"
        self.world.branches.pop(repo, None)

    def set_draft(self, node_id, draft):
        repo = node_id.removeprefix("node-")
        self.world.prs[repo].draft = draft
        self.world.drafts.append((repo, draft))
        if not draft:
            self.world.prs[repo].ready_at = self.world.clock


class SimWriter(loop.Writer):
    def resolve(self, repo, n, head, threads, now):
        world = self.hub.world
        if not set(threads) <= set(world.resolvable(repo, n, head, now)):
            raise loop.Changed("the PR has changed since the scan")
        for item in world.threads:
            if item[0] == repo and item[1] in threads:
                item[3] = True
        world.resolved_by_app += list(threads)


def writer(world):
    w = SimWriter.__new__(SimWriter)
    w.config = CONFIG
    w.hub = FakeHub(world)
    return w


def stored_review(s, findings, severity="blocking"):
    """`findings`: how many new ones, or a list of the ids of those that are still open."""
    if isinstance(findings, str):  # so many notes
        findings, severity = int(findings), "note"
    ids = findings if isinstance(findings, list) else [f"claude-{s.round}{i + 1:02d}" for i in range(findings)]
    found = [
        {"id": id, "repo": "functions", "file": "src/a.rs", "line": i,
         "severity": severity, "text": "bad", "disputed": False}
        for i, id in enumerate(ids)
    ]  # fmt: skip
    data = {
        "issue_repo": s.issue_repo, "number": s.number, "round": s.round, "heads": dict(s.heads),
        "findings": found, "decisions": [], "checks": {},
    }  # fmt: skip
    return {loop.CLAUDE_ARTIFACT: {"review.json": json.dumps(data)}}


class Sim:
    """The jobs of scan.yml, fix.yml and review.yml, on a world. `review_findings` and
    `codex_findings` give what each review finds, round by round."""

    def __init__(self, world, review_findings, codex_findings=(), fail_full_ci=False):
        self.world = world
        self.sets = []
        self.clock = NOW
        world.clock = NOW
        world.resolved_by_app = []
        world.codex_requests = []
        self.review_findings = list(review_findings)
        self.codex_findings = list(codex_findings)
        self.fail_full_ci = fail_full_ci
        self.steps = []
        self.findings_given = []  # what each fix round got in case/findings.json

    def tick(self, minutes=10):
        self.clock += timedelta(minutes=minutes)
        self.world.clock = self.clock

    def scan(self, new=()):
        """The jobs sets, sets-steps and sets-record of scan.yml."""
        w = self.world
        w._runs = {}
        seen, ended = {}, {}
        for s in self.sets:
            if s.status == "closed":
                continue
            found, facts = loop.look(w, s, CONFIG, self.clock)
            if found:
                ended[s.issue_repo, s.number] = found
            seen[s.issue_repo, s.number] = (s, facts)
        new = [x if len(x) == 4 else (*x, "bug") for x in new]
        planned = loop.plan(self.sets, seen, ended, CONFIG, self.clock, new, BASE if new else None)
        self.sets = planned.sets
        said = [line.split(": ", 1)[1] for line in planned.lines]
        self.steps += [x.split(",")[0].rstrip(".") for x in said if not x.startswith("recorded")]
        for start in planned.starts:
            self.tick(1)
            if start.file == loop.FIX:
                self.fix_run()
            else:
                self.review_run(start.inputs["ask"])
        actions = loop.actions_from_json(loop.actions_json(planned.actions))
        done = loop.carry_out(writer(w), actions, self.clock)
        self.sets = loop.record_done(self.sets, actions, done, CONFIG, self.clock)
        self.tick()
        return planned

    def the_set(self):
        (s,) = self.sets
        return s

    def fix_run(self):
        """fix.yml: admit, write and prove (the findings it gets), push and finish."""
        w = self.world
        before = self.the_set()
        self.sets, admitted = rounds.admit_fix(
            self.sets, "functions", 345, manual=False, size=None, base=None, config=CONFIG, now=self.clock
        )
        s = admitted.s
        assert s is not None, admitted.reason
        import tempfile

        with tempfile.TemporaryDirectory() as temp:
            self.findings_given.append(
                [x["id"] for x in rounds.round_findings(w, before, CONFIG, self.clock, Path(temp))]
            )
        heads = {"functions": sha(f"f{s.round}"), "polars-bio": sha(f"p{s.round}")}
        for repo, head in heads.items():
            if repo in w.prs:
                w.prs[repo].head = head
            else:
                w.prs[repo] = Pr({"functions": 400, "polars-bio": 600}[repo], head)
            # The short CI of a draft passes.
            w.checks_of[head] = [check("rust_tests", started=self.clock)]
        record = ({"functions": 400, "polars-bio": 600}, heads)
        run = w.run(loop.FIX, loop.fix_title("functions", 345), self.clock)
        self.sets = rounds.finish_fix(
            self.sets, "functions", 345, started=s.started, run=run, result="fix", record=record,
            size="S", told=False, config=CONFIG, now=self.clock, **self.proven(s, *record),
        )  # fmt: skip

    def proven(self, s, prs, heads):
        """What `finish` reads from the artifacts of the run: whether the proof holds, and its base."""
        return {"holds": True}

    def review_run(self, ask):
        w = self.world
        self.sets, admitted = rounds.admit_review(
            self.sets, "functions", 345, manual=False, ask=ask, config=CONFIG, now=self.clock
        )
        s = admitted.s
        assert s is not None, admitted.reason
        artifacts = {}
        if ask in ("both", "claude"):
            artifacts = stored_review(s, self.review_findings.pop(0))
        if ask in ("both", "codex"):
            # The job `codex` asks for each head; None in `codex_findings` is no answer.
            w.codex_requests.append(s.heads["functions"])
            found = self.codex_findings.pop(0) if self.codex_findings else []
            if found is not None:
                w.codex_of[s.heads["functions"]] = found
                w.codex_of[s.heads["polars-bio"]] = []
                w.threads += [["functions", str(id), s.heads["functions"], False] for id in found]
        w.run(loop.REVIEW, loop.review_title("functions", 345), self.clock, artifacts)
        # As review.yml: only a run with Claude's review records its end.
        if ask in ("both", "claude"):
            self.sets = rounds.finish_review(self.sets, "functions", 345, started=s.started, waiting=False, now=self.clock)

    def full_ci(self):
        """The full run of polars-bio after the PR became ready."""
        p = self.world.prs["polars-bio"]
        if not p.draft and not any(c.name == "linux_tests" for c in self.world.checks_of[p.head]):
            failed = self.fail_full_ci
            self.fail_full_ci = False
            self.world.checks_of[p.head].append(
                check("linux_tests", conclusion="failure" if failed else "success", started=self.clock)
            )


def comments_on_the_issue(world):
    return [c.body.split("\n", 1)[0] for c in world.comments.get(("functions", 345), [])]


# --- the simulations of Step 4 ---


def test_a_set_from_its_start_to_ready():
    """One finding in round 1, and the full CI fails once."""
    world = World()
    sim = Sim(world, review_findings=[1, 0, 0], fail_full_ci=True)
    sim.scan(new=[("functions", 345, "S")])  # round 1 is started and pushes
    assert sim.the_set().status == "reviewing" and sim.the_set().round == 1
    for _ in range(12):
        sim.full_ci()
        sim.scan()
        if sim.the_set().status == "ready":
            break
    s = sim.the_set()
    assert s.status == "ready" and s.round == 3
    assert sim.steps == [
        "a new set of size S",
        "start_review",  # Claude and Codex
        "start_fix_round",  # the finding of Claude
        "start_review",
        "mark_ready",
        "back_to_draft",  # the full CI failed
        "start_fix_round",
        "start_review",
        "mark_ready",
        "announce_ready",
    ]
    # Round 2 had to answer Claude's finding, round 3 the failed CI.
    assert sim.findings_given == [[], ["claude-101"], ["ci-polars-bio-3"]]
    assert world.drafts == [("functions", False), ("polars-bio", False)] + [
        ("functions", True), ("polars-bio", True), ("functions", False), ("polars-bio", False),
    ]  # fmt: skip
    # Nothing more happens, and the comment is there once.
    sim.scan()
    sim.scan()
    assert sim.the_set().status == "ready"
    assert comments_on_the_issue(world) == [loop.set_marker(comment_key(s, "announce_ready"))]
    assert "needs-human" not in world.labels_now


def test_the_rounds_go_on_until_there_are_no_notes():
    world = World()
    sim = Sim(world, review_findings=["2", "1", 0])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(12):
        sim.full_ci()
        sim.scan()
        if sim.the_set().status == "ready":
            break
    assert (sim.the_set().status, sim.the_set().round) == ("ready", 3)
    assert sim.findings_given == [[], ["claude-101", "claude-102"], ["claude-201"]]


def test_a_step_that_was_carried_out_but_not_recorded_is_not_done_twice():
    world = World()
    sim = Sim(world, review_findings=[0])
    sim.scan(new=[("functions", 345, "S")])
    sim.scan()  # review
    sim.full_ci()
    sim.scan()  # mark_ready
    sim.full_ci()
    planned = sim.scan()  # announce_ready
    assert [a.step for a in planned.actions] == ["announce_ready"]
    # sets-record failed: the set did not change, and the next scan plans the same step.
    s = sim.the_set()
    sim.sets = [replace(s, status="full_ci")]
    again = sim.scan()
    assert [a.step for a in again.actions] == ["announce_ready"]
    assert len(comments_on_the_issue(world)) == 1
    assert sim.the_set().status == "ready"


STILL_OPEN = ["claude-101", "claude-102"]  # the ids that Claude's review keeps for findings that stay open


def test_a_set_without_progress_waits_for_the_maintainer():
    """The same two findings in each round: after round 3 there was no progress in 2 rounds."""
    world = World()
    sim = Sim(world, review_findings=[STILL_OPEN] * 4)
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(8):
        sim.scan()
        if sim.the_set().status == "needs_human":
            break
    s = sim.the_set()
    assert s.status == "needs_human" and s.round == 3 and s.open_findings == (2, 2)
    assert s.open_ids == (tuple(STILL_OPEN),) * 2
    assert sim.steps[-1] == "hand_over"
    assert sim.steps.count("start_fix_round") == 2
    # needs-human on the issue and on the lead PR, and one comment that says why.
    assert "needs-human" in world.labels_now
    assert world.pr_labels[("functions", 400)] == {"needs-human"}
    (text,) = [c.body for c in world.comments[("functions", 345)]]
    assert text.startswith(loop.set_marker("hand_over-1") + "\n")
    assert "rounds 1 to 3" in text and "no progress in 2 rounds" in text
    # It stays so, and nothing is said again.
    for _ in range(3):
        sim.scan()
    assert sim.the_set().status == "needs_human" and len(world.comments[("functions", 345)]) == 1
    assert sim.steps[-3:] == ["wait"] * 3


def test_new_findings_in_each_round_go_on_until_the_limit():
    """Two findings in each round, but always other ones: only the limit of 5 rounds stops the set."""
    world = World()
    sim = Sim(world, review_findings=[2] * 5)
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(20):
        sim.scan()
        if sim.the_set().status == "needs_human":
            break
    s = sim.the_set()
    assert s.status == "needs_human" and s.round == 5 and s.open_findings == (2, 2, 2, 2)
    assert sim.steps.count("start_fix_round") == 4
    (text,) = [c.body for c in world.comments[("functions", 345)]]
    assert "not green after 5 rounds" in text and "no progress" not in text


def test_a_label_that_somebody_else_removed_is_put_back():
    world = World()
    sim = Sim(world, review_findings=[STILL_OPEN] * 3)
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(8):
        sim.scan()
        if sim.the_set().status == "needs_human":
            break
    world.labels_now.discard("needs-human")
    world.events = replace(world.events, removed_by={"needs-human": f"mary via {REQUEST_APP}"})
    planned = sim.scan()
    assert [(a.step, a.add) for a in planned.actions] == [("labels", (("functions", 345, "needs-human"),))]
    assert "needs-human" in world.labels_now and sim.the_set().status == "needs_human"


def test_a_maintainer_lets_the_set_go_on_within_the_limit():
    world = World()
    sim = Sim(world, review_findings=[STILL_OPEN] * 3 + [0])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(8):
        sim.scan()
        if sim.the_set().status == "needs_human":
            break
    world.labels_now.discard("needs-human")
    world.events = replace(world.events, removed_by={"needs-human": "mary"})
    # Three other sets are in work: this one has to wait.
    others = [replace(new_set("formats", n, "S", BASE, NOW), status="reviewing") for n in (1, 2, 3)]
    s = sim.the_set()
    facts = loop.read_facts(world, s, CONFIG, sim.clock)
    # The others were not read: they stay as they are, and count.
    planned = loop.plan([*others, s], {("functions", 345): (s, facts)}, {}, CONFIG, sim.clock)
    assert planned.lines[-1].startswith("functions 345: wait, 3 sets are in work already")
    assert planned.sets[-1] == s and planned.actions == []
    # Alone, it goes on, and needs-human goes off the issue and the lead PR.
    planned = sim.scan()
    assert planned.actions[0].remove == (("functions", 345, "needs-human"), ("functions", 400, "needs-human"))
    assert sim.the_set().status in ("fixing", "reviewing")


# --- a run whose end was not recorded ---


DIGEST = "d" * 64  # the patch_digest of the pushed patches


def proof_files(s, holds=True, round=None, patch=DIGEST):
    plan, checks = [], []
    for side, script, test in (("start", "present", "failed"), ("fix", "absent", "passed")):
        for kind, name, file, status in (
            ("script", "script", "", script),
            ("rust", "finds_it", "datafusion/bio-function-x/tests/finds_it.rs", test),
        ):
            folder = f"{kind}-{side}"
            item = {
                "kind": kind, "name": name, "test_file": file, "side": side, "repo": "functions",
                "commit": s.base["functions"], "repeat": 1, "round": round or s.round, "patch": patch,
            }  # fmt: skip
            plan.append(item | {"folder": folder})
            tested = "the commit with the new tests" if side == "start" else "the commit with the patch"
            wanted = status if holds or side == "start" else "failed" if kind == "rust" else "present"
            checks.append(item | {"tested": tested, "wheel": "", "status": wanted, "reason": "", "file": ""})
    return {"plan.json": json.dumps(plan), "proof.json": json.dumps(checks)}


def test_heads_pushed_by_a_run_that_did_not_record_them_are_its_own():
    world = World()
    sim = Sim(world, review_findings=[0])
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW)
    sim.sets = [s]
    heads = {"functions": sha("f1"), "polars-bio": sha("p1")}
    world.prs = {"functions": Pr(400, heads["functions"]), "polars-bio": Pr(600, heads["polars-bio"])}
    record = {
        "issue_repo": "functions", "number": 345, "round": 1, "prs": {"functions": 400, "polars-bio": 600},
        "heads": heads, "lock": "", "pins": {}, "complete": True, "digest": DIGEST,
    }  # fmt: skip
    run = world.run(
        loop.FIX, loop.fix_title("functions", 345), NOW + MINUTE,
        {"heads-2": {"heads.json": json.dumps(record)}, loop.PROOF_ARTIFACT: proof_files(s)},
    )  # fmt: skip
    sim.clock = NOW + 30 * MINUTE
    sim.scan()
    s = sim.the_set()
    # Recorded before the decision: else the commits would look like somebody else's.
    assert (s.status, s.prs, s.heads, s.evidence, s.fix_run) == (
        "reviewing", record["prs"], heads, "passed", run,
    )  # fmt: skip
    assert sim.steps == ["start_review"]


@pytest.mark.parametrize(
    "who, step",
    [
        ((APP, f"99+{APP}@users.noreply.github.com"), "start_fix_round"),
        (("Mary", "mary@example.org"), "hand_over"),
    ],
)
def test_a_head_that_no_record_knows_stops_the_set_only_if_it_is_somebody_else_s(who, step):
    """As polars-bio#541, but in a later round: the PRs are recorded, the last push is not."""
    old, new = sha("a1"), sha("a2")

    person = {"name": who[0], "email": who[1]}
    text = "Keep the end\n\nBug-pipeline-set: functions 345\nBug-pipeline-round: 2"
    gh = FakeGh({  # the walk ends at the recorded head, so that one is not read
        ("GET", "users/biodatageeks-bug-pipeline%5Bbot%5D"): {"login": APP, "id": 99},
        ("GET", f"repos/biodatageeks/datafusion-bio-functions/commits/{new}"): {
            "commit": {"tree": {"sha": sha("e")}, "author": person, "committer": person, "message": text},
            "parents": [{"sha": old}],
        },
    })  # fmt: skip
    world = World()
    world.runner = gh
    world.prs = {"functions": Pr(400, new)}
    made = new_set("functions", 345, "S", BASE, NOW)
    s = replace(made, round=2, started=None, prs={"functions": 400}, heads={"functions": old})
    f = loop.read_facts(world, s, CONFIG, NOW).facts
    assert f.unrecorded == ({"functions"} if step == "start_fix_round" else frozenset())
    assert loop.facts_from_json(loop.facts_json(f)) == f
    assert next_step(s, f, CONFIG, NOW)[0] == step
    # And after a maintainer removed needs-human.
    stopped = replace(s, status="needs_human", stopped_in="fixing", attempts=3, hand_overs=1)
    f = replace(loop.read_facts(world, stopped, CONFIG, NOW).facts, removed_by={"needs-human": "mary"})
    assert next_step(stopped, f, CONFIG, NOW)[0] == step
    assert ("Somebody else changed" in loop.hand_over_text(s, "why", f, CONFIG)) == (step == "hand_over")
    # Outside a fix round, no run can have pushed it: it is never taken for the pipeline's.
    reviewing = replace(s, status="reviewing")
    assert not loop.read_facts(world, reviewing, CONFIG, NOW).facts.unrecorded


@pytest.mark.parametrize("broken", ["users", "commits"])
@pytest.mark.parametrize(
    "bad", [http_error(403, "rate limit"), http_error(404, "Not Found"), NO_NETWORK, {}, [], None],
    ids=["403", "404", "network", "empty", "list", "null"],
)  # fmt: skip
def test_a_head_that_cannot_be_checked_leaves_out_its_set_only(broken, bad, monkeypatch, tmp_path, capsys):
    """Nothing is decided about that set: no round starts on an unknown commit, and nobody is
    blamed for it. The next scan tries again, and the other sets go on in this one."""
    old, new = sha("a1"), sha("a2")
    person = {"name": APP, "email": f"99+{APP}@users.noreply.github.com"}
    text = "Keep the end\n\nBug-pipeline-set: functions 345\nBug-pipeline-round: 2"
    user = {"login": APP, "id": 99}
    commit = {
        "commit": {"tree": {"sha": sha("e")}, "author": person, "committer": person, "message": text},
        "parents": [{"sha": old}],
    }  # fmt: skip
    world = World()
    world.runner = FakeGh({
        ("GET", "users/biodatageeks-bug-pipeline%5Bbot%5D"): bad if broken == "users" else user,
        ("GET", f"repos/biodatageeks/datafusion-bio-functions/commits/{new}"): bad if broken == "commits" else commit,
    })  # fmt: skip
    world.prs = {"functions": Pr(400, new), "polars-bio": Pr(600, sha("b1"))}
    lost = replace(
        new_set("functions", 345, "S", BASE, NOW),
        round=2, started=None, prs={"functions": 400}, heads={"functions": old},
    )  # fmt: skip
    other = replace(
        new_set("polars-bio", 7, "S", BASE, NOW),
        round=2, started=None, prs={"polars-bio": 600}, heads={"polars-bio": sha("b1")},
    )  # fmt: skip
    saved, started = [], []
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.delenv("FIXES_ENABLED", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(loop, "Reader", lambda *a: world)
    monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: [lost, other]))
    monkeypatch.setattr(cli, "_update_sets", lambda env, change: saved.extend(change([lost, other])))
    monkeypatch.setattr(cli, "_read_bump", lambda env: (None, False))
    monkeypatch.setattr(cli, "start_workflow", lambda runner, file, inputs: started.append((file, inputs["number"])))
    plan = tmp_path / "plan.json"
    cli._sets(SimpleNamespace(plan=plan, checks=None), SimpleNamespace(runner=world.runner, now=NOW))
    assert saved[0] == lost and saved[1].started == NOW
    assert started == [(loop.FIX, "7")] and json.loads(plan.read_text()) == []
    assert "Left out functions 345: " in capsys.readouterr().out


def test_a_run_that_ended_without_a_push_is_a_failed_round():
    world = World()
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW)
    run = world.run(loop.FIX, loop.fix_title("functions", 345), NOW + MINUTE)
    ended = loop.find_ended(world, s, NOW + 30 * MINUTE)
    assert ended == loop.Ended(NOW, run)
    assert loop.apply_ended(s, ended, NOW + 30 * MINUTE) == run_ended(s, NOW + 30 * MINUTE)
    # A run of before the start does not count.
    assert loop.find_ended(world, replace(s, started=NOW + 10 * MINUTE), NOW + 30 * MINUTE) is None


def test_a_proof_that_does_not_hold(tmp_path):
    s = new_set("functions", 345, "S", BASE, NOW)
    pushed = loop.Pushed({"functions": 400}, {"functions": sha("f1")}, DIGEST)

    def holds(**kw):
        for name, text in proof_files(s, **kw).items():
            (tmp_path / name).write_text(text)
        return loop.proof_holds(tmp_path, s, pushed)

    assert holds()
    assert not holds(holds=False)
    # A proof of another round, or of other patches than were pushed, is no proof.
    assert not holds(round=2)
    assert not holds(patch="e" * 64)
    assert not loop.proof_holds(tmp_path, s, replace(pushed, digest=None))
    assert not loop.proof_holds(tmp_path / "missing", s, pushed)


def test_heads_of_another_round_are_not_taken(tmp_path):
    s = replace(new_set("functions", 345, "S", BASE, NOW), round=2)
    record = {
        "issue_repo": "functions", "number": 345, "round": 1, "prs": {"functions": 400},
        "heads": {"functions": sha("f")}, "lock": "", "pins": {}, "complete": True,
    }  # fmt: skip
    file = tmp_path / "heads.json"
    file.write_text(json.dumps(record))
    assert loop.read_heads(file, s) is None
    file.write_text(json.dumps(record | {"round": 2}))
    assert loop.read_heads(file, s) == loop.Pushed({"functions": 400}, {"functions": sha("f")}, None)
    file.write_text(json.dumps(record | {"round": 2, "digest": DIGEST}))
    assert loop.read_heads(file, s) == loop.Pushed({"functions": 400}, {"functions": sha("f")}, DIGEST)
    # A push that stopped half way: what it pushed is the pipeline's, but nothing is complete.
    half = record | {"round": 2, "complete": False}
    file.write_text(json.dumps(half))
    assert loop.read_heads(file, s) == loop.Pushed({"functions": 400}, {"functions": sha("f")}, None, False)
    # A head whose PR is not open yet is left out; a push that changed nothing gives nothing.
    file.write_text(json.dumps(half | {"heads": {"functions": sha("f"), "polars-bio": sha("p")}}))
    assert loop.read_heads(file, s).heads == {"functions": sha("f")}
    known = replace(s, prs={"functions": 400}, heads={"functions": sha("f")})
    assert loop.read_heads(file, known) is None
    file.write_text(json.dumps(half | {"prs": {}, "heads": {"functions": sha("f")}}))
    assert loop.read_heads(file, s) is None


def test_a_run_whose_push_stopped_half_way_is_recorded_as_a_failed_round():
    world = World()
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW)
    record = {
        "issue_repo": "functions", "number": 345, "round": 1, "prs": {"functions": 400},
        "heads": {"functions": sha("f1"), "polars-bio": sha("p1")}, "lock": "polars-bio",
        "pins": {"functions": sha("f1")}, "complete": False, "digest": DIGEST,
    }  # fmt: skip
    run = world.run(
        loop.FIX, loop.fix_title("functions", 345), NOW + MINUTE,
        {"heads-1": {"heads.json": json.dumps(record)}, loop.PROOF_ARTIFACT: proof_files(s)},
    )  # fmt: skip
    ended = loop.find_ended(world, s, NOW + 30 * MINUTE)
    # The proof held, but not for a round that was pushed in full.
    assert ended == loop.Ended(NOW, run, {"functions": 400}, {"functions": sha("f1")}, "failed", complete=False)
    after_run = loop.apply_ended(s, ended, NOW + 30 * MINUTE)
    assert (after_run.status, after_run.heads, after_run.evidence) == ("reviewing", {"functions": sha("f1")}, "failed")


# --- admission ---


def test_a_person_starts_a_round_or_a_new_set():
    sets, found = rounds.admit_fix([], "functions", 345, manual=True, size="S", base=BASE, config=CONFIG, now=NOW)
    assert found.s is not None and found.s.status == "fixing" and sets == [found.s]
    # Without a size label, or with a run under way, nothing starts.
    _, found = rounds.admit_fix([], "functions", 345, manual=True, size=None, base=BASE, config=CONFIG, now=NOW)
    assert found.s is None
    _, found = rounds.admit_fix(sets, "functions", 345, manual=True, size="S", base=None, config=CONFIG, now=NOW)
    assert found.s is None and "under way" in found.reason
    # The scan's run starts only if the scan recorded it.
    _, found = rounds.admit_fix([], "functions", 345, manual=False, size=None, base=None, config=CONFIG, now=NOW)
    assert found.s is None
    stopped = replace(sets[0], status="needs_human", started=None)
    _, found = rounds.admit_fix([stopped], "functions", 345, manual=True, size="S", base=None, config=CONFIG, now=NOW)
    assert found.s is None and "needs-human" in found.reason


def test_a_person_starts_no_new_set_beyond_the_limits():
    busy = [replace(new_set("formats", n, "S", BASE, NOW), status="reviewing") for n in (1, 2, 3)]
    _, found = rounds.admit_fix(busy, "functions", 345, manual=True, size="S", base=BASE, config=CONFIG, now=NOW)
    assert found.s is None and "in work" in found.reason


def test_a_finish_of_another_run_changes_nothing():
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW + MINUTE)
    found = rounds.finish_fix(
        [s], "functions", 345, started=NOW, run=1, result="fix", record=None, holds=False, size="S",
        told=False, config=CONFIG, now=NOW,
    )  # fmt: skip
    assert found == [s]


def test_a_run_without_an_answer_of_claude_is_blocked_and_not_counted():
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW)
    (found,) = rounds.finish_fix(
        [s], "functions", 345, started=NOW, run=1, result="waiting", record=None, holds=False, size="S",
        told=False, config=CONFIG, now=NOW + MINUTE,
    )  # fmt: skip
    assert found.blocked == (NOW + MINUTE,) and found.started is None and found.fix_starts == ()


def test_a_fix_that_claude_gave_up_is_handed_over():
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW)
    (found,) = rounds.finish_fix(
        [s], "functions", 345, started=NOW, run=1, result="give_up", record=None, holds=False, size="S",
        told=True, config=CONFIG, now=NOW + MINUTE,
    )  # fmt: skip
    assert found.status == "needs_human" and found.stopped_in == "fixing"


# --- the plan of the App's steps travels between jobs ---


def test_actions_survive_their_artifact():
    s = replace(new_set("functions", 345, "S", BASE, NOW), status="full_ci", prs={"functions": 400}, heads={"functions": sha("f")})
    f = loop.neutral_facts(s)
    action = loop.Action(
        to_json(s), "announce_ready", "everything is green", loop.facts_json(f),
        comment=("functions", 345, "k", "text"), drafts=(("functions", 400, False),),
    )  # fmt: skip
    (back,) = loop.actions_from_json(loop.actions_json([action]))
    assert back == action
    assert loop.facts_from_json(back.facts) == f
    assert loop.facts_from_json(json.loads(json.dumps(loop.facts_json(f)))) == f
    with pytest.raises(ValueError):
        loop.actions_from_json(json.dumps([json.loads(loop.actions_json([action]))[0] | {"step": "merge"}]))


# --- the checks after Claude, as the job `write` runs them ---


PR_TEXT = dict(title="fix: keep the end", problem="The end is wrong.", changes=["It stays."])
PY_TEST = dict(repo="polars-bio", kind="python", crate=None, file="tests/test_issue_7.py", name="test_end")


def answer(**kw):
    base = dict(prs={"polars-bio": PR_TEXT}, tests=[PY_TEST], siblings=[], replies=[], give_up=None)
    return json.dumps(base | kw)


@pytest.fixture
def round_input(tmp_path, monkeypatch):
    """The artifact of fix-admit, a source like polars-bio, and the step outputs."""
    from source_repo import make_source

    (tmp_path / "work").mkdir()
    source = make_source((tmp_path / "work").resolve())
    s = new_set("polars-bio", 7, "S", BASE, NOW)
    given = tmp_path / "input"
    (given / "set").mkdir(parents=True)
    (given / "set/set.json").write_text(json.dumps(to_json(s)))
    (given / "case").mkdir()
    (given / "case/findings.json").write_text("[]")
    (given / "meta").mkdir()
    (given / "meta/run.json").write_text(json.dumps({"repeat": 3, "crate": None}))
    (given / "read").mkdir()
    (given / "read/script.py").write_text("raise SystemExit(42)\n")
    output = tmp_path / "output"
    output.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    return source, given, output


def fix_check(tmp_path, source, given, raw, hidden=0, dry_run=False):
    from bugpipe.cli import main

    patches = source.out
    if not (patches / "polars-bio.patch").exists():
        source.take()
    clean = tmp_path / "clean"
    if not clean.exists():
        clean.mkdir()
        source.clean.rename(clean / "polars-bio")
    (tmp_path / "fix.json").write_text(raw)
    out = tmp_path / "round"
    shutil.rmtree(out, ignore_errors=True)
    args = [
        "fix-check", "--input", given, "--answer", tmp_path / "fix.json", "--patches", patches,
        "--clean", clean, "--hidden", hidden, "--out", out, *(["--dry-run"] if dry_run else []),
    ]  # fmt: skip
    return main([str(a) for a in args], runner=None, now=NOW)


def outputs_of(file):
    return dict(line.split("=", 1) for line in file.read_text().splitlines())


def test_a_fix_is_kept_with_the_plan_of_its_proof(tmp_path, round_input):
    source, given, output = round_input
    source.replace("src/lib.rs", "// line 1\n", "// line one\n")
    source.write("tests/test_issue_7.py", "def test_end():\n    assert True\n")
    assert fix_check(tmp_path, source, given, answer(), dry_run=True) == 0
    found = outputs_of(output)
    assert (found["result"], found["size"], found["wheels"]) == ("fix", "s", "true")
    checks = json.loads(found["checks"])
    assert [(c["kind"], c["side"]) for c in checks] == [
        ("script", "start"), ("python", "start"), ("script", "fix"), ("python", "fix"),
    ]  # fmt: skip
    assert checks[0]["repeat"] == 3 and checks[1]["test_file"] == "tests/test_issue_7.py"
    kept = tmp_path / "round"
    assert sorted(p.name for p in kept.iterdir()) == [
        "findings.json", "fix.json", "patches", "plan.json", "proofset", "read", "set.json",
    ]  # fmt: skip
    proofset = kept / "proofset/polars-bio"
    assert (proofset / "commit").read_text() == BASE["polars-bio"] + "\n"
    assert b"test_issue_7.py" in (proofset / "tests.patch").read_bytes()
    assert b"src/lib.rs" in (proofset / "rest.patch").read_bytes()
    # The summary of a dry run shows the PR, through the renderer.
    assert "For biodatageeks/polars-bio#7" in (tmp_path / "summary").read_text()


def test_a_fix_above_s_becomes_m(tmp_path, round_input):
    source, given, output = round_input
    source.write("src/new.rs", "".join(f"// {i}\n" for i in range(150)))
    source.write("tests/test_issue_7.py", "def test_end():\n    assert True\n")
    assert fix_check(tmp_path, source, given, answer()) == 0
    assert outputs_of(output)["size"] == "m"
    assert json.loads((tmp_path / "round/set.json").read_text())["size"] == "M"


def test_a_fix_above_m_is_handed_over(tmp_path, round_input):
    source, given, output = round_input
    source.write("src/new.rs", "".join(f"// {i}\n" for i in range(450)))
    source.write("tests/test_issue_7.py", "def test_end():\n    assert True\n")
    assert fix_check(tmp_path, source, given, answer()) == 0
    assert outputs_of(output)["result"] == "too-large"
    assert not (tmp_path / "round/patches").exists()


def test_claude_gives_up(tmp_path, round_input):
    source, given, output = round_input
    raw = answer(prs={}, tests=[], give_up="It changes the public API.")
    assert fix_check(tmp_path, source, given, raw) == 0
    assert outputs_of(output)["result"] == "give-up" and json.loads(outputs_of(output)["checks"]) == []


@pytest.mark.parametrize("why", ["hidden", "no test file", "not json"])
def test_a_refused_answer_keeps_nothing(why, tmp_path, round_input):
    source, given, output = round_input
    source.replace("src/lib.rs", "// line 1\n", "// line one\n")
    source.write("tests/test_issue_7.py" if why != "no test file" else "tests/other.py", "def test_end(): pass\n")
    raw = "{" if why == "not json" else answer()
    assert fix_check(tmp_path, source, given, raw, hidden=int(why == "hidden")) == 1
    assert outputs_of(output)["result"] == "refused"
    assert not (tmp_path / "round").exists()


# --- Codex's threads (docs/check-results.md, section 9) ---


def test_codex_is_always_asked_and_its_repaired_threads_are_resolved():
    """Codex finds one problem in round 1. In round 2 it finds nothing, but leaves its thread open."""
    world = World()
    sim = Sim(world, review_findings=[0, 0], codex_findings=[[7], []])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(8):
        sim.full_ci()
        sim.scan()
        if sim.the_set().status == "ready":
            break
    s = sim.the_set()
    assert s.status == "ready" and s.round == 2
    assert sim.findings_given == [[], ["codex-7"]]
    assert sim.steps == [
        "a new set of size S", "start_review", "start_fix_round", "start_review", "resolve 1 threads of Codex",
        "mark_ready", "announce_ready",
    ]  # fmt: skip
    # Codex was asked with each review of new commits, and the thread was recorded.
    assert world.resolved_by_app == ["7"]
    assert s.resolved == (f"functions 7 {sha('f2')}",)


def test_codex_is_asked_alone_when_it_did_not_answer():
    """Codex is silent after the first request of each round. The scan then asks it alone, also
    after the push of round 2: in round 1 it finds a problem, in round 2 nothing."""
    world = World()
    sim = Sim(world, review_findings=[0, 0], codex_findings=[None, [7], None, []])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(40):
        sim.full_ci()
        sim.scan()
        if sim.the_set().status in ("ready", "needs_human"):
            break
    s = sim.the_set()
    assert s.status == "ready" and s.round == 2
    assert [x for x in sim.steps if x != "wait"] == [
        "a new set of size S", "start_review", "request_codex", "start_fix_round", "start_review",
        "request_codex", "resolve 1 threads of Codex", "mark_ready", "announce_ready",
    ]  # fmt: skip
    # Each request was sent: two for the commit of round 1, two for that of round 2.
    assert world.codex_requests == [sha("f1"), sha("f1"), sha("f2"), sha("f2")]
    assert sim.findings_given == [[], ["codex-7"]]


def test_codex_is_asked_in_full_ci_after_accept_review_was_withdrawn():
    """O2: accept:review is set before Codex answered, the PRs become ready, and the label is
    withdrawn. Codex never reviews by itself, so the scan asks it, alone, and the set ends ready
    without a hand-over."""
    world = World()
    sim = Sim(world, review_findings=[0], codex_findings=[None, []])
    sim.scan(new=[("functions", 345, "S")])
    sim.scan()  # Claude and Codex are asked; Codex does not answer
    world.labels_now.add("accept:review")
    world.events = LabelEvents(world.events.labelled_by | {"accept:review": "mary"}, {}, {"accept:review": sim.clock})
    sim.scan()
    assert sim.the_set().status == "full_ci"
    world.labels_now.discard("accept:review")
    world.events = LabelEvents(
        {k: v for k, v in world.events.labelled_by.items() if k != "accept:review"}, {"accept:review": "mary"}, {}
    )
    for _ in range(40):
        sim.full_ci()
        sim.scan()
        if sim.the_set().status in ("ready", "needs_human"):
            break
    assert sim.the_set().status == "ready"
    assert [x for x in sim.steps if x != "wait"] == [
        "a new set of size S", "start_review", "mark_ready", "request_codex", "announce_ready",
    ]  # fmt: skip
    assert world.codex_requests == [sha("f1"), sha("f1")]  # at most twice for the same commit


def test_a_codex_review_that_the_scan_did_not_ask_for_is_not_admitted():
    s = replace(new_set("functions", 345, "S", BASE, NOW), status="reviewing", prs={"functions": 400},
                heads={"functions": sha("f")}, started=None)  # fmt: skip
    _, found = rounds.admit_review([s], "functions", 345, manual=False, ask="codex", config=CONFIG, now=NOW)
    assert found.s is None
    asked = replace(s, codex_asked=(NOW,))
    _, found = rounds.admit_review([asked], "functions", 345, manual=False, ask="codex", config=CONFIG, now=NOW + MINUTE)
    assert found.s == asked
    # Long after the request: that start was lost, and the scan decides again.
    _, found = rounds.admit_review([asked], "functions", 345, manual=False, ask="codex", config=CONFIG,
                                   now=NOW + 2 * 60 * MINUTE)  # fmt: skip
    assert found.s is None


def test_no_thread_is_resolved_while_codex_still_finds_something():
    world = World()
    sim = Sim(world, review_findings=[0, 0, 0], codex_findings=[[7], [8]])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(4):
        sim.scan()
    assert world.resolved_by_app == [] and sim.the_set().resolved == ()
    assert not any(step.startswith("resolve") for step in sim.steps)


class TalkHub:
    def __init__(self):
        self.resolved = []

    def pr_talk(self, repo, n):
        return "talk"

    def resolve_thread(self, thread):
        self.resolved.append(thread)


@pytest.mark.parametrize("now_allowed, done", [(("T1", "T2"), True), (("T1",), False), ((), False)])
def test_the_app_checks_again_before_it_resolves(now_allowed, done, monkeypatch):
    seen = []

    def allowed(talk, head, config, now):
        seen.append((talk, head))
        return now_allowed

    monkeypatch.setattr(loop, "threads_to_resolve", allowed)
    w = loop.Writer.__new__(loop.Writer)
    w.config, w.hub = CONFIG, TalkHub()
    s = replace(new_set("functions", 345, "S", BASE, NOW), status="reviewing", prs={"functions": 400},
                heads={"functions": sha("f")})  # fmt: skip
    action = loop.Action(
        to_json(s), "resolve", "why", loop.facts_json(loop.neutral_facts(s)),
        threads=(("functions", 400, sha("f"), "T1"), ("functions", 400, sha("f"), "T2")),
    )  # fmt: skip
    (back,) = loop.actions_from_json(loop.actions_json([action]))
    assert loop.carry_out(w, [back], NOW) == ([0] if done else [])
    assert seen == [("talk", sha("f"))]
    # All or none.
    assert w.hub.resolved == (["T1", "T2"] if done else [])
    recorded = loop.record_done([s], [back], [0] if done else [], CONFIG, NOW)
    assert recorded[0].resolved == ((f"functions T1 {sha('f')}", f"functions T2 {sha('f')}") if done else ())


# --- the end of a set ---


def ended_world(merged=True, still_open=()):
    world = World()
    heads = {"functions": sha("f1"), "polars-bio": sha("p1")}
    world.prs = {
        repo: Pr(n, heads[repo], draft=False, open=repo in still_open, merged=merged and repo not in still_open)
        for repo, n in (("functions", 400), ("polars-bio", 600))
    }  # fmt: skip
    world.branches = dict(heads)
    sim = Sim(world, review_findings=[])
    sim.sets = [
        replace(new_set("functions", 345, "S", BASE, NOW), status="ready", prs={"functions": 400, "polars-bio": 600},
                heads=heads, evidence="passed")
    ]  # fmt: skip
    return world, sim


def test_the_branches_of_a_set_that_ended_are_deleted():
    world, sim = ended_world()
    world.branches["polars-bio"] = sha("9")  # pushed by somebody else after the pipeline
    sim.scan()
    assert sim.the_set().status == "closed"
    # The next set for the issue starts on a free branch. A commit of somebody else stays.
    assert world.branches == {"polars-bio": sha("9")}
    assert comments_on_the_issue(world) == [loop.set_marker("close")]


def test_the_branch_of_a_pr_that_is_still_open_stays():
    world, sim = ended_world(merged=False, still_open=("polars-bio",))
    world.issue_open = False  # the set ends with the issue
    sim.scan()
    assert sim.the_set().status == "closed"
    assert world.branches == {"polars-bio": sha("p1")}


def test_only_a_set_that_ends_deletes_and_only_its_own_branch():
    s = replace(new_set("functions", 345, "S", BASE, NOW), prs={"functions": 400}, heads={"functions": sha("f")})
    f = loop.neutral_facts(s)
    good = loop.Action(to_json(s), "close", "the PRs were closed", loop.facts_json(f),
                       branches=(("functions", "bugfix/functions-345", sha("f")),))  # fmt: skip
    assert loop.actions_from_json(loop.actions_json([good])) == [good]
    for bad in (replace(good, step="hand_over"), replace(good, branches=(("functions", "master", sha("f")),))):
        with pytest.raises(ValueError):
            loop.actions_from_json(loop.actions_json([bad]))


# --- the evidence after a review ---


def test_the_evidence_after_a_review_shows_its_gates(tmp_path):
    heads = {"functions": sha("f1")}
    s = replace(new_set("functions", 345, "S", BASE, NOW), status="reviewing", prs={"functions": 400}, heads=heads)
    world = World()
    world.prs = {"functions": Pr(400, heads["functions"])}
    world.checks_of[heads["functions"]] = [check("rust_tests")]
    (tmp_path / "review.json").write_text(stored_review(s, 0)[loop.CLAUDE_ARTIFACT]["review.json"])
    stored = loop.load_review(tmp_path / "review.json", s)
    # Claude's review is not kept yet, so it is given; Codex was asked and is at it.
    seen = loop.read_facts(world, s, CONFIG, NOW, claude=stored)
    assert seen.facts.claude.status == "done" and seen.facts.ci == {"functions": "passed"}
    gates = tmp_path / "gates"
    (gates / "proof").mkdir(parents=True)
    for name, text in proof_files(s).items():
        (gates / "proof" / name).write_text(text)
    record = {"issue_repo": "functions", "number": 345, "round": 1, "prs": {"functions": 400}, "heads": heads,
              "lock": None, "pins": {}, "complete": True, "digest": DIGEST}  # fmt: skip
    (gates / "heads.json").write_text(json.dumps(record))
    (gates / "facts.json").write_text(json.dumps(loop.facts_json(seen.facts)))
    text = rounds.review_evidence(s, gates, "https://example.invalid/runs/7")
    assert "**The proof holds**" in text
    assert "| Claude's review | no open findings |" in text and "| CI in functions | passed |" in text
    # A proof of other patches than were pushed is no proof.
    (gates / "heads.json").write_text(json.dumps(record | {"digest": "e" * 64}))
    assert "There is no proof for these commits" in rounds.review_evidence(s, gates, "u")
    # A record of other commits than were reviewed changes nothing.
    (gates / "heads.json").write_text(json.dumps(record | {"heads": {"functions": sha("f2")}}))
    assert rounds.review_evidence(s, gates, "u") is None


# --- the log of a failed check in the finding ---

SAMPLE_LOG = "\n".join([
    "2026-12-18T18:39:40.0000000Z ##[group]Run cargo clippy",
    "2026-12-18T18:39:41.0000000Z    Compiling a v0.1.0",
    "2026-12-18T18:39:41.6316907Z \x1b[1m\x1b[91merror\x1b[0m\x1b[1m: equal expressions as operands to `/`\x1b[0m",
    "2026-12-18T18:39:41.6358652Z ##[error]  \x1b[1m\x1b[94m--> \x1b[0mdatafusion/bio-function-pileup/tests/one_based_last_base_test.rs:60:17",
    "2026-12-18T18:39:41.6360000Z    \x1b[1m\x1b[94m|\x1b[0m",
    "2026-12-18T18:39:41.6361000Z \x1b[1m\x1b[94m60\x1b[0m \x1b[1m\x1b[94m|\x1b[0m         return (((1 << 3) - 1) / 7 + (beg >> 26)) as u16;",
    "2026-12-18T18:40:04.9812029Z ##[error]Process completed with exit code 101.",
])  # fmt: skip


def red_world(logs):
    w = World()
    w.prs["functions"] = Pr(400, sha("f"), draft=False)
    w.checks_of[sha("f")] = [CheckRun(55, "build-test", "github-actions", "completed", "failure", NOW)]
    w.job_logs = logs
    return w


def ci_text(w):
    s = new_set("functions", 345, "S", {"functions": sha("f")}, NOW)
    s = replace(s, prs={"functions": 400}, heads={"functions": sha("f")}, status="reviewing")
    (item,) = [x for x in rounds.round_findings(w, s, CONFIG, NOW, Path("/nonexistent")) if x["id"].startswith("ci-")]
    return item["text"]


def test_ci_finding_has_the_log(tmp_path):
    text = ci_text(red_world({55: SAMPLE_LOG}))
    assert text[:2] == ["CI failed on the last commit of the PR in these checks:", "build-test"]
    assert text[2] == "Log of build-test:"
    shown = "\n".join(text[3:])
    assert "error: equal expressions as operands to `/`" in shown
    assert "--> datafusion/bio-function-pileup/tests/one_based_last_base_test.rs:60:17" in shown
    assert "return (((1 << 3) - 1) / 7" in shown
    assert "\x1b" not in shown and "2026-12-18T" not in shown and "##[group]" not in shown


def test_ci_finding_without_a_readable_log(capsys):
    assert ci_text(red_world({})) == ["CI failed on the last commit of the PR in these checks:", "build-test"]
    assert "Could not read the log of build-test in functions:" in capsys.readouterr().out


def test_log_lines_caps_keep_the_end():
    many = "\n".join(f"error: {i}" for i in range(200))
    out = rounds.log_lines(many)
    assert len(out) == 81 and out[0] == "… (cut)" and out[-1] == "error: 199" and out[1] == "error: 120"
    wide = "\n".join(f"error: {i} " + "x" * 500 for i in range(30))
    out = rounds.log_lines(wide)
    assert out[0] == "… (cut)" and out[-1].startswith("error: 29 ") and sum(len(x) + 1 for x in out[1:]) <= 6000
    plain = "\n".join(f"line {i}" for i in range(100))
    assert rounds.log_lines(plain) == [f"line {i}" for i in range(60, 100)]


def test_the_failing_step_survives_earlier_warnings():
    log = "\n".join([f"warning: unused {i}" for i in range(100)] + ["error: the real one", "  --> a.rs:1:1"])
    out = rounds.log_lines(log)
    assert out[0] == "… (cut)" and out[-2:] == ["error: the real one", "  --> a.rs:1:1"]


def test_only_error_matches_in_any_case():
    assert rounds.log_lines("DeprecationWarning: old\nthe test failed\n" + "x\n" * 60) == ["x"] * 40
    assert rounds.log_lines("x\n" * 50 + "Error: boom")[0] == "Error: boom"
    assert rounds.log_lines("x\n" * 50 + "FAILED tests/a.py::t")[0] == "FAILED tests/a.py::t"


def test_bom_and_runner_markers_are_dropped():
    log = "\ufeff2026-12-18T18:39:40.0Z first\n##[start-action display=x]\nerror: e\n##[end-action id=1;outcome=success]"
    assert rounds.log_lines(log) == ["error: e"]
    assert rounds.log_lines("\ufeff2026-12-18T18:39:40.0Z first") == ["first"]


def test_ci_finding_survives_an_undecodable_log(capsys):
    class Bad(World):
        def job_log(self, repo, job_id):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

    w = Bad()
    w.prs["functions"] = Pr(400, sha("f"), draft=False)
    w.checks_of[sha("f")] = [CheckRun(55, "build-test", "github-actions", "completed", "failure", NOW)]
    assert ci_text(w) == ["CI failed on the last commit of the PR in these checks:", "build-test"]


def test_fix_finish_finds_the_heads_of_one_artifact_or_several(tmp_path):
    # With one heads-* artifact, download-artifact puts heads.json in the folder itself
    # (polars-bio 535, 18 Dec); with several, each in a folder of its name.
    from bugpipe.cli import pushed_heads

    s = new_set("polars-bio", 535, "S", BASE, NOW)
    record = {
        "issue_repo": "polars-bio", "number": 535, "round": 1, "prs": {"polars-bio": 541},
        "heads": {"polars-bio": sha("p")}, "lock": "", "pins": {}, "complete": True,
    }  # fmt: skip
    assert pushed_heads(tmp_path, s) is None
    (tmp_path / "heads.json").write_text(json.dumps(record))
    assert pushed_heads(tmp_path, s) == loop.Pushed({"polars-bio": 541}, {"polars-bio": sha("p")}, None)
    many = tmp_path / "many"
    both = {"prs": {"polars-bio": 541, "functions": 400}, "heads": {"polars-bio": sha("p"), "functions": sha("f")}}
    for n, stage in ((1, {}), (2, both)):
        (many / f"heads-{n}").mkdir(parents=True)
        (many / f"heads-{n}" / "heads.json").write_text(json.dumps(record | stage))
    assert pushed_heads(many, s).prs == {"polars-bio": 541, "functions": 400}  # the last stage


# --- the approval of the merge ---

LABEL_TIME = (NOW + timedelta(hours=1)).isoformat()


def ready_world():
    """A world whose set is ready. The first PR, the one that gets the label, is in functions."""
    world = World()
    sim = Sim(world, review_findings=[0])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(6):
        sim.full_ci()
        sim.scan()
        if sim.the_set().status == "ready":
            break
    assert sim.the_set().status == "ready" and loop.lead(sim.the_set()) == "functions"
    return world, sim


def approval(world, by, hours=1):
    at = NOW + timedelta(hours=hours)
    world.pr_labels[("functions", 400)] = {loop.APPROVE}
    world.events = LabelEvents({"confirmed": APP, "size:S": "mary", loop.APPROVE: by}, {}, {loop.APPROVE: at})


def plan_for(sim, landing=True):
    """The scan of a ready set with the label read, as scan.yml does it."""
    w, s = sim.world, sim.the_set()
    w._runs = {}
    facts = loop.read_facts(w, s, CONFIG, sim.clock, landing=landing)
    return loop.plan([s], {("functions", 345): (s, facts)}, {}, CONFIG, sim.clock, landing=landing), facts


def test_the_label_of_an_approver_after_the_push_approves_the_set():
    world, sim = ready_world()
    approval(world, "mary")
    planned, seen = plan_for(sim)
    assert (seen.facts.approval, seen.facts.approval_by) == ("valid", "mary")
    (action,) = planned.actions
    assert action.step == "approve" and action.add == () and action.remove == ()
    repo, n, key, text = action.comment
    assert (repo, n, key) == ("functions", 345, f"approve-{int((NOW + timedelta(hours=1)).timestamp())}")
    assert "`mary`" in text and "biodatageeks/datafusion-bio-functions#400" in text
    s = sim.the_set()
    assert all(f"`{head}`" in text for head in s.heads.values())
    # The comment is carried out, and the set is recorded as landing with a copy of the heads.
    actions = loop.actions_from_json(loop.actions_json(planned.actions))
    done = loop.carry_out(writer(world), actions, sim.clock)
    (landing,) = loop.record_done([s], actions, done, CONFIG, sim.clock)
    assert (landing.status, landing.approved, landing.approved_by) == ("landing", s.heads, "mary")
    assert len(comments_on_the_issue(world)) == 2  # the announcement, and this one


def test_without_the_switch_no_approval_is_read_or_planned():
    world, sim = ready_world()
    approval(world, "mary")
    planned, seen = plan_for(sim, landing=False)
    assert seen.facts.approval == "none" and planned.actions == []
    # Even facts that carry an approval do nothing.
    s = sim.the_set()
    facts = replace(loop.read_facts(world, s, CONFIG, sim.clock, landing=True).facts)
    assert facts.approval == "valid"
    assert loop.plan([s], {("functions", 345): (s, loop.Seen(facts, None, {}))}, {}, CONFIG, sim.clock).actions == []


@pytest.mark.parametrize(
    "by, hours, why",
    [("mary via biodatageeks-codex-request", 1, "`mary via"), ("stranger", 1, "`stranger`"), ("mary", -1, "before")],
)
def test_a_label_that_does_not_count_is_removed_and_explained_once(by, hours, why):
    world, sim = ready_world()
    approval(world, by, hours)
    world.pr_labels[("functions", 400)] = {loop.APPROVE}
    planned, _ = plan_for(sim)
    (action,) = planned.actions
    assert action.step == "refuse_approval"
    assert action.remove == (("functions", 400, loop.APPROVE),)
    repo, n, key, text = action.comment
    assert (repo, n, key) == ("functions", 400, f"refuse_approval-{int((NOW + timedelta(hours=hours)).timestamp())}")
    assert why in text and "Only `mary` can approve" in text  # the names that count
    actions = loop.actions_from_json(loop.actions_json(planned.actions))
    done = loop.carry_out(writer(world), actions, sim.clock)
    assert done == [0] and world.pr_labels[("functions", 400)] == set()
    # The record is lost: the same key is planned again and posts nothing new.
    again = loop.carry_out(writer(world), actions, sim.clock)
    assert again == [0] and len(world.comments[("functions", 400)]) == 1
    (still,) = loop.record_done([sim.the_set()], actions, done, CONFIG, sim.clock)
    assert still.status == "ready" and still.approvals == 1
    assert still.approvals == 1


def test_the_label_before_the_set_is_ready_is_neither_used_nor_removed():
    world = World()
    sim = Sim(world, review_findings=[0])
    sim.scan(new=[("functions", 345, "S")])
    approval(world, "stranger")
    for _ in range(4):
        s = sim.the_set()
        if s.status == "ready":
            break
        world._runs = {}
        facts = loop.read_facts(world, s, CONFIG, sim.clock, landing=True).facts
        assert facts.approval == "none"
        sim.full_ci()
        planned = sim.scan()
        assert all(a.step not in ("approve", "refuse_approval") and a.remove == () for a in planned.actions)
    # Set before the last push, it counts as soon as the set is ready.
    approval(world, "mary")
    planned, _ = plan_for(sim)
    assert [a.step for a in planned.actions] == ["approve"]


def test_a_label_that_somebody_took_away_while_landing_is_put_back():
    world, sim = ready_world()
    s = replace(sim.the_set(), status="landing", approved=dict(sim.the_set().heads), approvals=1)
    sim.sets = [s]
    world.events = LabelEvents({loop.APPROVE: "mary"}, {loop.APPROVE: "a-collaborator"}, {loop.APPROVE: NOW})
    planned, seen = plan_for(sim)
    assert seen.facts.approval == "taken"
    (action,) = planned.actions
    assert (action.step, action.add) == ("labels", (("functions", 400, loop.APPROVE),))
    # If an approver withdraws it, or the App itself took it away, it is not put back: the set stops.
    for who, state in (("mary", "withdrawn"), (APP, "none")):
        world.events = LabelEvents({loop.APPROVE: "mary"}, {loop.APPROVE: who}, {loop.APPROVE: NOW})
        planned, seen = plan_for(sim)
        assert (seen.facts.approval, [a.step for a in planned.actions]) == (state, ["hand_over", "clean_up"])
    # While landing the pipeline's own commits are younger than the label: it stays valid.
    approval(world, "mary", hours=-5)
    assert plan_for(sim)[1].facts.approval == "valid"
    assert [x.step for x in plan_for(sim)[0].actions] == []


def test_the_facts_of_an_approval_survive_their_artifact():
    world, sim = ready_world()
    approval(world, "mary")
    facts = plan_for(sim)[1].facts
    again = loop.facts_from_json(json.loads(json.dumps(loop.facts_json(facts))))
    assert again == facts and again.approval_at == NOW + timedelta(hours=1)


def test_a_label_that_the_events_show_but_the_pr_does_not_have_is_not_there():
    world, sim = ready_world()
    approval(world, "stranger")
    world.pr_labels[("functions", 400)] = set()  # deleted from the repository, say
    planned, seen = plan_for(sim)
    assert seen.facts.approval == "none" and planned.actions == []


def test_a_refusal_and_an_approval_are_posted_once_for_each_label_event():
    world, sim = ready_world()
    approval(world, "stranger", hours=1)
    planned, _ = plan_for(sim)
    actions = loop.actions_from_json(loop.actions_json(planned.actions))
    loop.carry_out(writer(world), actions, sim.clock)  # the record is lost
    world.pr_labels[("functions", 400)] = {loop.APPROVE}  # and the label was set again, by the same one
    planned, _ = plan_for(sim)
    loop.carry_out(writer(world), loop.actions_from_json(loop.actions_json(planned.actions)), sim.clock)
    assert len(world.comments[("functions", 400)]) == 1  # the same event
    approval(world, "stranger", hours=2)
    planned, _ = plan_for(sim)
    loop.carry_out(writer(world), loop.actions_from_json(loop.actions_json(planned.actions)), sim.clock)
    assert len(world.comments[("functions", 400)]) == 2  # another event


def test_the_announcement_offers_the_label_only_with_landing_on():
    world, sim = ready_world()
    s = replace(sim.the_set(), status="full_ci")
    sim.sets = [s]
    for landing, offered in ((False, False), (True, True)):
        facts = loop.read_facts(world, s, CONFIG, sim.clock, landing=landing).facts
        planned = loop.plan([s], {("functions", 345): (s, loop.Seen(facts, None, {}))}, {}, CONFIG, sim.clock, landing=landing)
        (action,) = [a for a in planned.actions if a.step == "announce_ready"]
        assert ("approved:merge" in action.comment[3]) is offered


# --- landing: three sets of formats that are approved together ---

PAIRS = {299: (306, 542), 301: (307, 545), 302: (308, 544)}  # issue -> its PRs in formats and polars-bio
QUEUE_BOT = "github-merge-queue[bot]"
BOTH_CHECKS = {"bug-pipeline/approval": "success", "bug-pipeline/pins": "success"}


@dataclass
class LandPr:
    issue: int
    head: str
    pins: dict = field(default_factory=dict)
    merged: str | None = None
    merged_at: datetime | None = None
    open: bool = True
    mergeable: bool | None = True
    removals: tuple = ()


class LandWorld(loop.Reader):
    """GitHub for sets that are landing: merge queues, releases and tags."""

    def __init__(self):
        self.config = CONFIG
        self.clock = NOW
        self.prs = {}
        self.queue = {"formats": [], "polars-bio": []}
        self.labels_on = {}  # (repo, number) -> labels
        self.events = {}  # (repo, number) -> {label: (who, when, set)}
        self.talk = {}
        self.closed = []
        self.deleted = []
        self.tags = []  # (tag, commits of formats in it)
        self.release_log = []  # WorkflowRun
        self.asked = 0
        self.lists_releases = True  # GitHub may list a run late
        self.releases_work = True
        self.master_pin = "v1.17.1"
        for n, numbers in PAIRS.items():
            for repo, pr in zip(("formats", "polars-bio"), numbers, strict=True):
                self.prs[repo, pr] = LandPr(n, sha(f"{pr}"), {"formats": "a" * 40} if repo == "polars-bio" else {})

    def label(self, repo, n, name, who, present=True):
        self.events.setdefault((repo, n), {})[name] = (who, self.clock, present)
        here = self.labels_on.setdefault((repo, n), set())
        (here.add if present else here.discard)(name)

    # Reader
    def issue(self, repo, n):
        labels = frozenset(self.labels_on.get((repo, n), ()))
        return Issue(n, "a bug", "reporter", "text", labels, (repo, n) not in self.closed, False, False)

    def labels(self, repo, n):
        events = self.events.get((repo, n), {})
        return LabelEvents(
            {k: who for k, (who, _, on) in events.items() if on},
            {k: who for k, (who, _, on) in events.items() if not on},
            {k: at for k, (_, at, on) in events.items() if on},
        )

    def fix_prs(self, repo, n):
        return []

    def pull(self, repo, n):
        p = self.prs[repo, n]
        return PullState(p.open, p.merged is not None, p.head, False, f"{repo} {n}")

    def checks(self, repo, commit):
        return [check("ci-ok")]

    def ready_at(self, repo, n):
        return NOW - MINUTE

    def commit_time(self, repo, commit):
        return NOW - timedelta(days=1)

    def unrecorded(self, s, repo, head):
        return False

    def resolvable(self, repo, n, head, now):
        return ()

    def runs(self, file, now):
        return []

    def merge_state(self, repo, n):
        p = self.prs[repo, n]
        return MergeState((repo, n) in self.queue[repo], p.mergeable, p.merged, p.merged_at, p.removals)

    def own_checks(self, repo, commit):
        return BOTH_CHECKS

    def runs_under_way(self, repo, commit):
        return False

    def release_runs(self, repo, since):
        assert repo == "formats"
        return [r for r in self.release_log if not r.done or r.created >= since] if self.lists_releases else []

    def release_with(self, repo, commit):
        return next((tag for tag, commits in reversed(self.tags) if commit in commits), None)

    def pins(self, repo, commit):
        assert repo == "polars-bio"
        return {"formats": self.master_pin} if commit == "master" else self.pr_of(commit).pins

    def newest(self, repo):
        return "master"

    def pr_of(self, head):
        return next(p for p in self.prs.values() if p.head == head)

    # what GitHub does between two scans
    def go_on(self):
        for repo, waiting in self.queue.items():
            assert len(waiting) <= 1  # the pipeline queues one PR after another
            for key in list(waiting):
                waiting.remove(key)
                p = self.prs[key]
                if p.mergeable is False:
                    p.removals += (QueueRemoval(self.clock, "merge_conflict", QUEUE_BOT),)
                    continue
                p.merged, p.merged_at, p.open = f"merge-{key[1]}", self.clock, False
                if repo == "polars-bio":
                    self.master_pin = p.pins["formats"]
        for i, r in enumerate(self.release_log):
            if not r.done and self.lists_releases:
                self.release_log[i] = replace(r, done=True, worked=self.releases_work)
                if self.releases_work:
                    merged = {p.merged for (repo, _), p in self.prs.items() if repo == "formats" and p.merged}
                    self.tags.append((f"v1.17.{len(self.tags) + 2}", merged))


class LandHub:
    """The calls of loop.Writer, on a LandWorld."""

    def __init__(self, world):
        self.world = world

    def add_labels(self, repo, n, labels):
        for name in labels:
            self.world.label(repo, n, name, APP)

    def label_events(self, repo, n):
        return self.world.labels(repo, n)

    def remove_label(self, repo, n, label):
        if label in self.world.labels_on.get((repo, n), ()):
            self.world.label(repo, n, label, APP, present=False)

    def comments(self, repo, n):
        return list(self.world.talk.get((repo, n), []))

    def is_own(self, comment, marker):
        return comment.author == APP and comment.body.startswith(marker)

    def post_comment(self, repo, n, marker, body):
        self.world.talk.setdefault((repo, n), []).append(Comment(1, APP, body))

    def issue(self, repo, n):
        return self.world.issue(repo, n)

    def pull(self, repo, n):
        return self.world.pull(repo, n)

    def merge_state(self, repo, n):
        return self.world.merge_state(repo, n)

    def branch_head(self, repo, name):
        return next(p.head for (r, _), p in self.world.prs.items() if r == repo and name == f"bugfix/formats-{p.issue}")

    def delete_branch(self, repo, name):
        self.world.deleted.append((repo, name))

    def enqueue(self, node_id, head):
        repo, n = node_id.split()
        if (repo, int(n)) in self.world.queue[repo]:
            raise GhError(1, "POST graphql")
        self.world.queue[repo].append((repo, int(n)))

    def dequeue(self, node_id):
        repo, n = node_id.split()
        if (repo, int(n)) not in self.world.queue[repo]:
            raise GhError(1, "POST graphql")
        self.world.queue[repo].remove((repo, int(n)))

    def start_release(self, repo):
        assert repo == "formats"
        self.world.asked += 1
        self.world.release_log.append(
            WorkflowRun(9000 + self.world.asked, "bug-pipeline-release", self.world.clock, False, False)
        )

    def close_issue(self, repo, n):
        self.world.closed.append((repo, n))


class LandSim:
    """scan.yml and land.yml, until all sets are closed or nothing is to be done."""

    def __init__(self, approved=tuple(PAIRS)):
        w = self.world = LandWorld()
        self.writer = loop.Writer.__new__(loop.Writer)
        self.writer.config, self.writer.hub = CONFIG, LandHub(w)
        self.log = []  # (issue, step)
        self.landings = []  # (issue, tag) of each run of land.yml
        self.switch = True  # LANDING_ENABLED
        self.all_work = True  # each step of the App has to work
        self.cured = True  # a landing commit solves the conflict with master
        self.proofs = []  # how the proofs of the next landing runs end; after them all hold
        self.pushed = []  # the landing commits
        self.sets = [
            replace(
                new_set("formats", n, "S", {}, NOW), status="ready", started=None, evidence="passed",
                prs={"formats": a, "polars-bio": b}, heads={"formats": sha(f"{a}"), "polars-bio": sha(f"{b}")},
            )
            for n, (a, b) in PAIRS.items()
        ]  # fmt: skip
        for n in approved:
            self.approve(n)

    def approve(self, n):
        self.world.label("formats", PAIRS[n][0], loop.APPROVE, "mary")

    def set_of(self, n):
        return next(s for s in self.sets if s.number == n)

    def status(self):
        return {s.number: s.status for s in self.sets}

    def steps(self, step):
        return [n for n, x in self.log if x == step]

    def said(self, n):
        return [c.body for c in self.world.talk.get(("formats", n), [])]

    def scan(self, go_on=True):
        w = self.world
        seen = {
            ("formats", s.number): (s, loop.read_facts(w, s, CONFIG, w.clock, landing=self.switch))
            for s in self.sets if s.status != "closed"
        }  # fmt: skip
        planned = loop.plan(self.sets, seen, {}, CONFIG, w.clock, landing=self.switch)
        # The job with the App's key leaves out nothing that was just planned.
        assert loop.recorded(planned.actions, planned.sets) == set(range(len(planned.actions)))
        assert [s.number for s in planned.sets] == list(PAIRS)  # the order of the record stays
        self.sets = planned.sets
        for start in planned.starts:
            assert start.file == loop.LAND and start.inputs["dry_run"] == "false"
            self.land_run(int(start.inputs["number"]))
        actions = loop.actions_from_json(loop.actions_json(planned.actions))
        errors = {}
        done = loop.carry_out(self.writer, actions, w.clock, errors)
        assert len(done) == len(actions) or not self.all_work
        done, errors = loop.done_from_json(loop.done_json(done, errors), len(actions))
        self.log += [(actions[i].set["number"], actions[i].step) for i in done]
        self.sets = loop.record_done(self.sets, actions, done, CONFIG, w.clock + MINUTE, errors)
        w.clock += 5 * MINUTE
        if go_on:
            w.go_on()
        w.clock += 5 * MINUTE
        return planned

    def land_run(self, n):
        """land.yml: the landing commit and the proof of it, as its last job records them."""
        s = self.set_of(n)
        assert s.status == "landing" and s.started
        p = self.world.prs["polars-bio", PAIRS[n][1]]
        tag = max([s.tags["formats"], self.world.master_pin], key=lambda t: int(t.split(".")[2]))
        self.landings.append((n, tag))
        if p.head not in self.pushed or p.pins != {"formats": tag} or not p.mergeable:  # else only the proof is made
            p.head, p.pins = sha(f"{len(self.landings)}d{n}"), {"formats": tag}
            self.pushed.append(p.head)
        p.mergeable = self.cured
        new = land_ended(s, self.world.clock, ("polars-bio", p.head), self.proofs.pop(0) if self.proofs else "passed", "")
        self.sets = [new if x is s else x for x in self.sets]

    def run(self, scans=40):
        for _ in range(scans):
            self.scan()


def test_three_sets_land_with_one_release():
    sim = LandSim()
    sim.run()
    assert sim.status() == dict.fromkeys(PAIRS, "closed")
    # go_on checks that each queue has one PR at a time.
    assert sim.steps("enqueue") == [299, 301, 302] * 2
    assert sim.world.asked == 1
    assert sim.landings == [(n, "v1.17.2") for n in PAIRS]
    assert sim.world.closed == []  # that waits for the release of polars-bio, see test_release.py
    assert len(sim.world.deleted) == 6
    for n, (a, b) in PAIRS.items():
        approved, finished = sim.said(n)
        assert "approved the merge" in approved and finished.startswith(loop.set_marker("finish_landing"))
        assert f"biodatageeks/datafusion-bio-formats#{a}" in finished and f"biodatageeks/polars-bio#{b}" in finished
        assert "v1.17.2" in finished and "stays open" in finished and "`fixed-on-master`" in finished
        assert "fixed-on-master" in sim.world.labels_on["formats", n]


def stopped(sim, scans=12):
    """The last comment on the issue of 299, once its set has stopped."""
    for _ in range(scans):
        sim.scan()
    assert sim.status()[299] == "needs_human"
    return sim.said(299)[-1]


def approve_again(sim):
    """A person does what the comment says."""
    sim.world.label("formats", 299, "needs-human", "mary", present=False)
    sim.scan()
    assert sim.status()[299] == "ready"
    sim.world.clock += MINUTE
    sim.approve(299)


def test_a_proof_that_was_not_made_is_made_again_for_the_same_commit():
    sim = LandSim(approved=(299,))
    sim.proofs = ["missing", "missing"]
    sim.run()
    assert sim.status()[299] == "closed"
    assert len(sim.landings) == 3 and len(sim.pushed) == 1
    assert sim.steps("hand_over") == [] and sim.steps("enqueue") == [299, 299]


def test_the_third_proof_that_was_not_made_hands_the_set_over_and_a_new_approval_starts_again():
    sim = LandSim(approved=(299,))
    sim.proofs = ["missing"] * 3
    text = stopped(sim)
    assert len(sim.landings) == 3 and "3 runs in a row" in text and "proof" in text
    assert "then add `approved:merge`" in text
    approve_again(sim)
    sim.run()
    assert sim.status()[299] == "closed"
    assert len(sim.landings) == 4 and len(sim.pushed) == 1


def test_lost_proofs_count_again_only_after_one_that_was_made():
    s = LandSim(approved=(299,)).set_of(299)
    s = replace(s, status="landing", attempts=2, started=NOW)
    assert land_ended(s, NOW, ("polars-bio", sha("cd")), "missing", "").attempts == 2
    for made in ("passed", "failed"):
        assert land_ended(s, NOW, ("polars-bio", sha("cd")), made, "").attempts == 0


def test_after_a_proof_that_does_not_hold_the_comment_offers_no_approval():
    sim = LandSim(approved=(299,))
    sim.proofs = ["failed"]
    text = stopped(sim)
    assert len(sim.landings) == 1 and "the evidence failed" in text
    assert "a new approval does not help" in text and "then add `approved:merge`" not in text
    assert "Push a commit" in text and "by hand" in text and "Close this issue" in text
    # `pulls push` refuses a round on top of a landing commit, so none is offered.
    assert "round" not in text.split("**Ways on:**")[1]
    # As it says: the same commit is not tried again.
    approve_again(sim)
    assert "a new approval does not help" in stopped(sim) and len(sim.landings) == 1


def test_a_person_fixes_the_pr_after_a_proof_that_does_not_hold_and_merges_it_by_hand():
    sim = LandSim(approved=(299,))
    sim.proofs = ["failed"]
    stopped(sim)
    p = sim.world.prs["polars-bio", 542]
    p.head = sha("fee")
    sim.run(2)
    assert sim.status()[299] == "needs_human"
    p.merged, p.merged_at, p.open = "by-hand", sim.world.clock, False
    sim.run(2)
    assert sim.status()[299] == "closed"


def test_ci_that_failed_is_no_reason_to_make_the_proof_again():
    sim = LandSim(approved=(299,))
    sim.proofs = ["missing"]
    while not sim.pushed:
        sim.scan()
    sim.world.checks = lambda repo, commit: [
        check("ci-ok", conclusion="failure" if commit in sim.pushed else "success")
    ]
    assert "CI failed" in stopped(sim) and len(sim.landings) == 1


def test_a_conflict_in_the_queue_stops_only_its_set():
    sim = LandSim()
    sim.world.prs["formats", 307].mergeable = None  # GitHub finds the conflict in the queue only
    sim.scan()
    sim.scan()  # 299 is queued and merged
    sim.world.prs["formats", 307].mergeable = True
    sim.scan(go_on=False)
    assert sim.world.queue["formats"] == [("formats", 307)]
    sim.world.prs["formats", 307].mergeable = False
    sim.world.go_on()
    sim.run()
    assert sim.status() == {299: "closed", 301: "needs_human", 302: "closed"}
    assert "merge_conflict" in sim.said(301)[-1].replace("\\", "")
    assert sim.world.asked == 1 and sim.landings == [(299, "v1.17.2"), (302, "v1.17.2")]


def test_a_person_takes_a_pr_out_of_the_queue():
    sim = LandSim()
    for _ in range(30):
        sim.scan(go_on=False)
        if sim.world.queue["polars-bio"] == [("polars-bio", 545)]:
            break
        sim.world.go_on()
    sim.world.queue["polars-bio"].clear()
    sim.world.prs["polars-bio", 545].removals = (QueueRemoval(sim.world.clock, "manual", "eve"),)
    sim.run()
    assert sim.status() == {299: "closed", 301: "needs_human", 302: "closed"}
    assert "eve" in sim.said(301)[-1]
    # The label is gone, so that the set is not approved again at once.
    assert loop.APPROVE not in sim.world.labels_on["formats", 307]


def test_a_release_that_fails_twice_stops_all_its_sets_and_they_go_on_after_a_new_approval():
    sim = LandSim()
    sim.world.releases_work = False
    sim.run()
    assert sim.status() == dict.fromkeys(PAIRS, "needs_human") and sim.world.asked == 2
    link = "https://github.com/biodatageeks/datafusion-bio-formats/actions/runs/9002"
    assert all(link in sim.said(n)[-1] for n in PAIRS)
    # Repaired: each set goes on where it stopped.
    sim.world.releases_work = True
    for n in PAIRS:
        sim.world.label("formats", n, "needs-human", "mary", present=False)
        sim.approve(n)
    sim.run()
    assert sim.status() == dict.fromkeys(PAIRS, "closed") and sim.world.asked == 3
    assert sim.steps("enqueue") == [299, 301, 302] * 2


def test_the_approver_withdraws_after_the_upstream_merge():
    sim = LandSim(approved=(299,))
    while sim.set_of(299).tags == {}:
        sim.scan()
    sim.world.label("formats", 306, loop.APPROVE, "mary", present=False)
    sim.run(3)
    assert sim.status()[299] == "needs_human" and "`mary`" in sim.said(299)[-1]
    merged = sim.set_of(299).merged
    assert merged == {"formats": "merge-306"}
    sim.world.label("formats", 299, "needs-human", "mary", present=False)
    sim.run(3)
    assert sim.status()[299] == "ready"  # only a new approval goes on
    sim.approve(299)
    sim.scan()
    again = sim.said(299)[-1]
    assert "polars-bio#542" in again and "datafusion-bio-formats#306" not in again  # only what is still to be merged
    sim.run()
    assert sim.status()[299] == "closed" and sim.world.asked == 1
    assert sim.steps("enqueue") == [299, 299]


def test_a_closed_issue_takes_the_pr_out_of_the_queue():
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.scan(go_on=False)
    assert sim.world.queue["formats"] == [("formats", 306)]
    sim.world.closed.append(("formats", 299))
    sim.scan(go_on=False)
    assert sim.status()[299] == "closed" and sim.world.queue["formats"] == []


def test_a_pr_that_github_never_queues_stops_its_set_and_the_others_land(monkeypatch):
    sim = LandSim()
    sim.all_work = False
    real = LandHub.enqueue

    def enqueue(self, node_id, head):
        if node_id == "formats 306":
            raise GhError(1, "POST graphql", said="A conversation must be resolved")
        real(self, node_id, head)

    monkeypatch.setattr(LandHub, "enqueue", enqueue)
    sim.run(90)
    assert sim.status() == {299: "needs_human", 301: "closed", 302: "closed"}
    why = sim.said(299)[-1]
    assert "6 hours" in why and "A conversation must be resolved" in why


def test_a_landing_commit_that_does_not_solve_the_conflict_is_not_repeated_for_ever():
    sim = LandSim(approved=(299,))
    sim.cured = False
    sim.run(100)
    assert sim.status()[299] == "needs_human" and "6 hours" in sim.said(299)[-1]
    assert len(sim.landings) < 40


@pytest.mark.parametrize("how", ["skip", "switch"])
def test_skip_and_the_switch_take_the_pr_out_of_the_queue(how):
    sim = LandSim()
    sim.scan()
    sim.scan(go_on=False)
    assert sim.world.queue["formats"] == [("formats", 306)]
    if how == "skip":
        sim.world.label("formats", 299, "pipeline:skip", "mary")
    else:
        sim.switch = False
    sim.scan(go_on=False)
    assert sim.world.queue["formats"] == []
    assert ("pipeline:skip" if how == "skip" else "switched off") in sim.said(299)[-1].replace("\\", "")
    assert loop.APPROVE not in sim.world.labels_on["formats", 306]
    sim.run()
    others = "closed" if how == "skip" else "needs_human"
    assert sim.status() == {299: "needs_human", 301: others, 302: others}


def test_a_pr_that_merges_while_its_set_is_stopped_is_recorded(monkeypatch):
    """It merges after the facts of the scan were read. A person's merge later is no merge of the pipeline."""
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.scan(go_on=False)
    sim.world.label("formats", 299, "pipeline:skip", "mary")
    real = LandHub.dequeue

    def dequeue(self, node_id):
        self.world.go_on()
        real(self, node_id)

    monkeypatch.setattr(LandHub, "dequeue", dequeue)
    sim.scan()
    assert sim.set_of(299).status == "needs_human" and sim.set_of(299).merged == {}
    sim.scan()
    assert sim.set_of(299).merged == {"formats": "merge-306"}
    p = sim.world.prs["polars-bio", 542]
    p.merged, p.merged_at, p.open = "by-hand", sim.world.clock, False
    sim.scan()
    assert sim.status()[299] == "closed"


def test_a_merge_is_recorded_by_the_scan_that_finds_the_switch_off():
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.scan(go_on=False)
    sim.world.go_on()
    sim.switch = False
    sim.scan(go_on=False)
    s = sim.set_of(299)
    assert (s.status, s.merged) == ("needs_human", {"formats": "merge-306"})


def test_the_set_that_was_approved_first_lands_first():
    sim = LandSim(approved=())
    for n in (302, 299, 301):
        sim.approve(n)
        sim.world.clock += MINUTE
    sim.run()
    assert sim.steps("enqueue") == [302, 299, 301] * 2


def test_a_release_is_not_asked_again_when_the_set_that_asked_stops():
    sim = LandSim(approved=(299, 301))
    sim.world.lists_releases = False
    while sim.world.asked == 0:
        sim.scan()
    (asked,) = sim.steps("release")
    sim.world.label("formats", PAIRS[asked][0], loop.APPROVE, "mary", present=False)
    sim.scan()
    assert sim.status()[asked] == "needs_human" and sim.world.asked == 1
    sim.world.lists_releases = True
    sim.run()
    assert sim.world.asked == 1 and sorted(sim.status().values()) == ["closed", "needs_human", "ready"]


def test_the_reason_of_a_hand_over_survives_a_failed_comment(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    sim.scan()
    sim.sets[0] = replace(sim.set_of(299), land_problem="a conflict in src/a.py")
    real, fails = LandHub.post_comment, [True]

    def post(self, *args):
        if fails.pop() if fails else False:
            raise GhError(1, "POST comments", 502)
        real(self, *args)

    monkeypatch.setattr(LandHub, "post_comment", post)
    sim.scan()
    sim.scan()
    assert sim.status()[299] == "needs_human" and "a conflict in" in sim.said(299)[-1]
    assert "needs-human" in sim.world.labels_on["formats", 299]


STOPPED = "The automatic fix stopped"
STOP_CALLS = {  # the calls of a hand-over -> the method of the hub, and the label if it sets one
    "comment": ("post_comment", None),
    "needs-human": ("add_labels", "needs-human"),
    "approval": ("remove_label", loop.APPROVE),
    "dequeue": ("dequeue", None),
}


class Refusing:
    """GitHub refuses one kind of call, the next `times` ones or always."""

    def __init__(self, monkeypatch, method, label=None, times=10**6, said="Resource not accessible"):
        self.left, self.tries = times, 0
        real = getattr(LandHub, method)

        def call(hub, *args):
            about = args[-1] if label else None
            if about == label or label in (about or ()):
                self.tries += 1
                if self.left > 0:
                    self.left -= 1
                    raise GhError(1, method, 403, said=said)
            return real(hub, *args)

        monkeypatch.setattr(LandHub, method, call)


def stuck_in_the_queue(approved=(299,)):
    """The next scan hands 299 over, with an approval that is still valid."""
    sim = LandSim(approved=approved)
    sim.all_work = False
    sim.scan()
    sim.scan(go_on=False)
    assert sim.world.queue["formats"] == [("formats", 306)]
    sim.world.clock += timedelta(hours=4)
    return sim


def stops(sim, n=299):
    return [text for text in sim.said(n) if STOPPED in text]


@pytest.mark.parametrize("always", [False, True], ids=["once", "always"])
@pytest.mark.parametrize("call", STOP_CALLS)
def test_a_stop_that_has_begun_is_never_taken_back(monkeypatch, call, always):
    sim = stuck_in_the_queue()
    refused = Refusing(monkeypatch, *STOP_CALLS[call], times=10**6 if always else 1)
    on_issue, on_pr = (sim.world.labels_on.setdefault(x, set()) for x in (("formats", 299), ("formats", 306)))
    for scan in range(1, 7):
        sim.scan(go_on=False)
        # One refused call holds up none of the others, already in the first scan.
        works = not always and scan > 1
        assert len(stops(sim)) == (works or call != "comment")
        assert ("needs-human" in on_issue) == ("needs-human" in on_pr) or call == "needs-human"
        assert ("needs-human" in on_issue) == (works or call != "needs-human")
        assert (loop.APPROVE not in on_pr) == (works or call != "approval")
        assert (sim.world.queue["formats"] == []) == (works or call != "dequeue")
        assert refused.tries >= scan or not always  # it is tried again in each scan
        assert sim.steps("enqueue") == [299] and sim.world.asked == 0
    refused.left = 0
    sim.scan(go_on=False)
    (text,) = stops(sim)
    assert "4 hours" in text and sim.status()[299] == "needs_human" and sim.set_of(299).stopping == ""
    assert "needs-human" in on_issue and loop.APPROVE not in on_pr and sim.world.queue["formats"] == []
    assert sim.scan().actions == []
    # Only a new approval goes on.
    sim.world.label("formats", 299, "needs-human", "mary", present=False)
    sim.run(3)
    assert sim.status()[299] == "ready" and sim.steps("enqueue") == [299]
    sim.approve(299)
    sim.run()
    assert sim.status()[299] == "closed" and len(stops(sim)) == 1


def test_a_stopped_set_s_pr_that_still_merges_is_recorded_and_nothing_follows(monkeypatch):
    sim = stuck_in_the_queue()
    Refusing(monkeypatch, "dequeue")
    sim.scan(go_on=False)
    sim.scan(go_on=False)
    sim.world.go_on()
    sim.run(5)
    s = sim.set_of(299)
    assert (s.status, s.merged, s.stopping) == ("needs_human", {"formats": "merge-306"}, "")
    assert sim.world.asked == 0 and sim.steps("enqueue") == [299] and len(stops(sim)) == 1


def test_the_merge_after_a_failed_comment_asks_for_no_release(monkeypatch):
    sim = stuck_in_the_queue()
    Refusing(monkeypatch, "post_comment")
    Refusing(monkeypatch, "dequeue")
    sim.scan()  # the PR merges
    sim.run(5)
    assert sim.set_of(299).status == "landing" and sim.world.asked == 0 and sim.steps("enqueue") == [299]


def test_the_last_pr_that_still_merges_does_not_close_the_stopped_set(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    while sim.world.queue["polars-bio"] == []:
        sim.world.go_on()
        sim.scan(go_on=False)
    sim.world.clock += timedelta(hours=4)
    Refusing(monkeypatch, "dequeue")
    sim.scan(go_on=False)
    sim.world.go_on()
    sim.scan()
    assert sim.status()[299] == "needs_human"  # not "all PRs are merged", as if a person had done it
    sim.scan()
    assert set(sim.set_of(299).merged) == {"formats", "polars-bio"} and len(stops(sim)) == 1


def test_the_approval_of_a_set_that_stops_is_not_put_back(monkeypatch):
    sim = stuck_in_the_queue()
    Refusing(monkeypatch, "post_comment")
    Refusing(monkeypatch, *STOP_CALLS["approval"])
    sim.scan(go_on=False)
    sim.world.label("formats", 306, loop.APPROVE, "eve", present=False)
    sim.scan(go_on=False)
    assert sim.set_of(299).status == "landing" and loop.APPROVE not in sim.world.labels_on["formats", 306]


def test_a_stopping_set_that_cannot_be_read_holds_up_no_release(monkeypatch):
    sim = LandSim(approved=(301,))
    sim.all_work = False
    Refusing(monkeypatch, "start_release")
    while sim.set_of(301).merged == {}:
        sim.scan()
    stopping, waits = replace(sim.set_of(299), status="landing", stopping="why"), sim.set_of(301)
    seen = {("formats", 301): (waits, loop.read_facts(sim.world, waits, CONFIG, sim.world.clock, landing=True))}
    planned = loop.plan([stopping, waits], seen, {}, CONFIG, sim.world.clock, landing=True)
    assert [a.step for a in planned.actions] == ["release"]
    planned = loop.plan([replace(stopping, stopping=""), waits], seen, {}, CONFIG, sim.world.clock, landing=True)
    assert planned.actions == []


def test_other_sets_wait_for_a_stopped_pr_in_the_queue_but_not_for_ever(monkeypatch):
    sim = stuck_in_the_queue(approved=(299, 301))
    Refusing(monkeypatch, "dequeue")
    sim.run(0)
    for _ in range(3):
        sim.scan(go_on=False)
    assert sim.status()[299] == "needs_human" and sim.steps("enqueue") == [299]
    for _ in range(12):
        sim.scan(go_on=False)
    assert sim.steps("enqueue")[:2] == [299, 301] and sim.status()[301] == "landing"


def test_a_stopped_set_holds_up_no_release_of_others(monkeypatch):
    sim = LandSim(approved=(299, 301))
    sim.all_work = False
    Refusing(monkeypatch, "enqueue", times=1)
    sim.scan()
    while sim.set_of(301).merged == {} and sim.set_of(299).merged == {}:
        sim.scan()
    waits, stuck = (301, 299) if sim.set_of(301).merged else (299, 301)
    sim.world.label("formats", stuck, "pipeline:skip", "mary")
    Refusing(monkeypatch, "add_labels", "needs-human")
    sim.run()
    assert sim.status()[stuck] == "landing" and sim.status()[waits] == "closed"


def test_a_label_removed_during_the_landing_is_no_new_approval(monkeypatch):
    sim = stuck_in_the_queue()
    sim.approve(299)  # put on again while landing: newer than the approval, older than the stop
    refused = Refusing(monkeypatch, *STOP_CALLS["approval"])
    sim.scan(go_on=False)
    sim.world.label("formats", 299, "needs-human", "mary", present=False)
    sim.run(4)
    assert sim.steps("enqueue") == [299] and refused.tries >= 5
    sim.approve(299)  # a new one: the pipeline does not take it away
    sim.run()
    assert sim.status()[299] == "closed"


def test_other_work_on_a_stopped_set_does_not_hold_its_queue_up(monkeypatch):
    sim = stuck_in_the_queue()
    refused = Refusing(monkeypatch, "dequeue")
    sim.scan(go_on=False)
    refused.tries = 0
    monkeypatch.setattr(LandWorld, "resolvable", lambda *args: ("thread",))
    sim.world.label("formats", 299, "needs-human", "eve", present=False)
    sim.scan(go_on=False)
    assert refused.tries == 2 and "needs-human" in sim.world.labels_on["formats", 299]


def test_a_label_that_cannot_be_put_back_ends_the_landing(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    sim.scan()
    sim.world.label("formats", 299, "pipeline:skip", "eve", present=False)
    Refusing(monkeypatch, "add_labels", "pipeline:skip")
    sim.run()
    assert sim.status()[299] == "needs_human" and len(stops(sim)) == 1


def test_a_last_label_that_github_refuses_is_handed_over(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    refused = Refusing(monkeypatch, "add_labels", "fixed-on-master", said="Must have admin rights")
    sim.run(60)
    (text,) = stops(sim)
    for part in ("everything is merged and released", "setting the label fixed-on-master", "Must have admin rights"):
        assert part in text
    assert "Merge the other PRs" not in text and "deleting" not in text
    assert sim.status()[299] == "needs_human" and refused.tries < 40 and len(set(sim.world.deleted)) == 2
    sim.world.closed.append(("formats", 299))
    sim.scan()
    assert sim.status()[299] == "closed"


def test_a_second_pr_that_github_never_queues_stops_its_set(monkeypatch):
    """What the scan of the refused step found is progress once, not in each scan again."""
    sim = LandSim(approved=(299,))
    sim.all_work = False
    real = LandHub.enqueue

    def enqueue(self, node_id, head):
        if node_id == "polars-bio 542":
            raise GhError(1, "POST graphql", said="A conversation must be resolved")
        real(self, node_id, head)

    monkeypatch.setattr(LandHub, "enqueue", enqueue)
    sim.run(60)
    (text,) = stops(sim)
    assert "putting the PR in polars-bio into the merge queue" in text and "A conversation must" in text
    assert sim.set_of(299).merged == {"formats": "merge-306"}


def test_a_branch_that_cannot_be_deleted_is_named_and_the_set_ends(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    refused = Refusing(monkeypatch, "delete_branch")
    sim.run(60)
    (text,) = stops(sim)
    assert "everything is merged and released" in text and "deleting the branch in formats" in text
    assert sim.status()[299] == "needs_human" and "remove the label needs-human, which ends the set" in text
    tries = refused.tries
    sim.world.label("formats", 299, "needs-human", "mary", present=False)
    sim.scan()  # the issue stays open, and the branches are left to the person
    assert sim.status()[299] == "closed" and sim.world.closed == [] and refused.tries == tries
    assert sim.scan().actions == []


def test_the_branch_of_a_set_that_stopped_before_its_release_is_deleted_at_the_end():
    """The hand-over did not name it, and the next set for the issue would find it."""
    sim = LandSim(approved=(299,))
    only = replace(sim.set_of(299), prs={"formats": 306}, heads={"formats": sha("306")})
    sim.sets = [only if s.number == 299 else s for s in sim.sets]
    sim.world.releases_work = False
    sim.run()
    assert sim.status()[299] == "needs_human" and sim.set_of(299).merged and sim.world.deleted == []
    # A person repairs the release and closes the issue.
    sim.world.closed.append(("formats", 299))
    sim.scan()
    assert sim.status()[299] == "closed" and sim.world.deleted == [("formats", "bugfix/formats-299")]


def test_a_merge_that_is_found_after_a_long_gap_goes_on():
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.scan()  # queued, and merged after the scan
    sim.world.clock += timedelta(hours=7)
    sim.run()
    assert sim.status()[299] == "closed" and stops(sim) == []


def test_a_hand_over_names_no_old_refusal(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    Refusing(monkeypatch, "enqueue", times=1)
    sim.run(2)
    assert "Resource not accessible" in sim.set_of(299).land_error
    monkeypatch.setattr(LandWorld, "runs_under_way", lambda *args: True)
    sim.run()
    (text,) = stops(sim)
    assert "CI has not finished" in text and "GitHub said" not in text


def test_a_release_that_cannot_be_started_is_named(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.all_work = False
    Refusing(monkeypatch, "start_release")
    sim.run(50)
    (text,) = stops(sim)
    assert "starting the release of formats" in text and "Resource not accessible" in text


def test_a_label_that_is_taken_away_again_and_again_does_not_hold_the_set_for_ever():
    sim = LandSim(approved=(299,))
    sim.scan()
    for _ in range(45):
        if sim.set_of(299).status != "landing":
            break
        sim.world.label("formats", 306, loop.APPROVE, "eve", present=False)
        sim.scan()
    assert sim.status()[299] == "needs_human"


def test_a_newer_tag_on_master_is_wanted():
    sim = LandSim(approved=(299,))
    sim.world.master_pin = "v1.17.10"
    sim.run()
    assert sim.landings == [(299, "v1.17.10")] and sim.status()[299] == "closed"


def test_a_release_that_github_lists_late_is_asked_for_once():
    sim = LandSim(approved=(299,))
    sim.world.lists_releases = False
    while sim.world.asked == 0:
        sim.scan()
    sim.scan()  # 10 minutes later
    assert sim.world.asked == 1
    sim.world.lists_releases = True
    sim.run()
    assert sim.world.asked == 1 and sim.status()[299] == "closed"


def test_a_set_that_waits_behind_another_one_is_not_handed_over():
    sim = LandSim(approved=(299, 301))
    sim.scan()
    sim.scan(go_on=False)
    for _ in range(35):  # the PR of 299 is queued again and again, for nearly 6 hours
        sim.world.queue["formats"].clear()
        sim.scan(go_on=False)
    assert sim.status() == {299: "landing", 301: "landing", 302: "ready"}
    assert 301 not in sim.steps("enqueue")
    for _ in range(4):
        sim.world.queue["formats"].clear()
        sim.scan(go_on=False)
    # Now it stops, and the one behind it starts with time of its own.
    assert sim.status() == {299: "needs_human", 301: "landing", 302: "ready"}
    sim.run()
    assert sim.status()[301] == "closed"


def test_a_label_that_the_app_put_back_goes_on_with_the_landing():
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.world.label("formats", 306, loop.APPROVE, "a-collaborator", present=False)
    sim.scan()
    assert sim.world.events["formats", 306][loop.APPROVE][0] == APP
    sim.run()
    assert sim.status()[299] == "closed"


def test_an_old_label_after_a_stop_is_explained_once_and_removed():
    sim = LandSim(approved=())
    s = sim.set_of(299)
    sim.world.label("formats", 306, loop.APPROVE, "mary")
    sim.sets[0] = replace(s, approved_by="mary", approved_at=sim.world.clock, approvals=1)
    sim.run(3)
    (text,) = [c.body for c in sim.world.talk["formats", 306]]
    assert "already used" in text and "again" in text
    assert loop.APPROVE not in sim.world.labels_on["formats", 306] and sim.status()[299] == "ready"


def test_the_facts_of_a_landing_survive_their_artifact():
    sim = LandSim(approved=(299,))
    sim.run(4)
    s = replace(sim.set_of(299), tags={})
    f = loop.read_facts(sim.world, s, CONFIG, NOW, landing=True).facts
    full = replace(f.land, releases={"formats": (WorkflowRun(1, "r", NOW, True, False),)}, queued=frozenset({"formats"}),
                   busy=frozenset({"formats"}), removed={"formats": "x"})  # fmt: skip
    for land in (f.land, full, None):
        there = replace(f, land=land)
        assert loop.facts_from_json(json.loads(json.dumps(loop.facts_json(there)))) == there


def landing_facts(sim):
    return loop.read_facts(sim.world, sim.set_of(299), CONFIG, sim.world.clock, landing=True).facts


def test_a_landing_commit_that_no_record_knows_is_the_pipeline_s_own(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.world.prs["polars-bio", 542].head = sha("d")
    assert landing_facts(sim).unrecorded == frozenset()
    monkeypatch.setattr(LandWorld, "unrecorded", lambda self, s, repo, head: (repo, head) == ("polars-bio", sha("d")))
    assert landing_facts(sim).unrecorded == {"polars-bio"}


def test_only_the_newest_ci_ok_decides_for_a_landing(monkeypatch):
    sim = LandSim(approved=(299,))
    sim.scan()
    for checks, state in (
        ([check("ci-ok"), check("benchmark", conclusion="failure")], "passed"),
        ([check("ci-ok"), check("ci-ok", conclusion="failure", started=NOW + MINUTE)], "failed"),
        ([check("ci-ok", conclusion="cancelled"), check("ci-ok", started=NOW + MINUTE)], "passed"),
        ([check("rust_tests")], "missing"),
    ):
        monkeypatch.setattr(LandWorld, "checks", lambda self, repo, commit, checks=checks: checks)
        assert landing_facts(sim).land.ci_ok["formats"] == state


def test_the_first_release_with_the_merge_is_kept():
    """Else every later release would be wanted, with one more landing commit for each."""
    sim = LandSim(approved=(299,))
    while sim.set_of(299).tags == {}:
        sim.scan()
    sim.world.tags.append(("v1.17.3", {"merge-306"}))
    assert landing_facts(sim).land.tags == {"formats": "v1.17.2"}


# --- landing: what the job with the App's key does, and refuses ---


def landing_action(step, **change):
    s = replace(
        new_set("formats", 299, "S", {}, NOW), status="landing", prs={"formats": 306, "polars-bio": 542},
        heads={"formats": sha("f"), "polars-bio": sha("p")},
    )  # fmt: skip
    return replace(loop.Action(to_json(s), step, "why", loop.facts_json(loop.neutral_facts(s))), **change)


GOOD_ACTIONS = {
    "enqueue": landing_action("enqueue", queue=("formats", 306, sha("f"))),
    "clean_up": landing_action("clean_up", dequeue=(("formats", 306), ("polars-bio", 542))),
    "close": landing_action("close", dequeue=(("formats", 306),)),
    "release": landing_action("release", release="formats"),
    "finish": landing_action("finish_landing", branches=(("formats", "bugfix/formats-299", sha("f")),)),
}  # fmt: skip
BAD_ACTIONS = {
    "another PR": replace(GOOD_ACTIONS["enqueue"], queue=("formats", 307, sha("f"))),
    "a head that is not recorded": replace(GOOD_ACTIONS["enqueue"], queue=("formats", 306, sha("x"))),
    "the head of another repo": replace(GOOD_ACTIONS["enqueue"], queue=("formats", 306, sha("p"))),
    "a repo without a PR": replace(GOOD_ACTIONS["enqueue"], queue=("functions", 306, sha("f"))),
    "nothing to queue": replace(GOOD_ACTIONS["enqueue"], queue=None),
    "a queue with another step": replace(GOOD_ACTIONS["enqueue"], step="announce_ready"),
    "another PR taken out": replace(GOOD_ACTIONS["clean_up"], dequeue=(("formats", 307),)),
    "taken out of a set that goes on": GOOD_ACTIONS["clean_up"],  # see `stopping` below
    "taken out in another step": replace(GOOD_ACTIONS["clean_up"], step="hand_over"),
    "a release of polars-bio": replace(GOOD_ACTIONS["release"], release="polars-bio"),
    "a release of a repo of no PR": replace(GOOD_ACTIONS["release"], release="functions"),
    "no release": replace(GOOD_ACTIONS["release"], release=None),
    "a release with another step": replace(GOOD_ACTIONS["release"], step="hand_over"),
    "another branch": replace(GOOD_ACTIONS["finish"], branches=(("formats", "master", sha("f")),)),
}
GOOD_ACTIONS["clean_up"] = replace(GOOD_ACTIONS["clean_up"], set=GOOD_ACTIONS["clean_up"].set | {"stopping": "why"})
for name in ("enqueue", "release", "finish"):
    planned = GOOD_ACTIONS[name]
    BAD_ACTIONS[f"{name} for a set that is not landing"] = replace(planned, set=planned.set | {"status": "ready"})


@pytest.mark.parametrize("action", GOOD_ACTIONS.values(), ids=GOOD_ACTIONS)
def test_the_actions_of_a_landing_survive_their_artifact(action):
    assert loop.actions_from_json(loop.actions_json([action])) == [action]


@pytest.mark.parametrize("action", BAD_ACTIONS.values(), ids=BAD_ACTIONS)
def test_an_action_that_is_not_about_its_set_is_refused(action):
    with pytest.raises(ValueError):
        loop.actions_from_json(loop.actions_json([action]))


def ready_to_queue():
    sim = LandSim(approved=(299,))
    sim.scan()
    return sim, sim.writer, sim.world.queue["formats"], sim.set_of(299)


def test_the_writer_queues_only_the_head_it_was_given():
    _, w, queue, s = ready_to_queue()
    with pytest.raises(loop.Changed):
        w.enqueue("formats", 306, sha("x"), s)
    assert queue == []
    w.enqueue("formats", 306, sha("306"), s)
    w.enqueue("formats", 306, sha("306"), s)  # GitHub refuses the second one, and the PR is there
    assert queue == [("formats", 306)]
    w.dequeue("formats", 306)
    w.dequeue("formats", 306)
    assert queue == []


def test_the_writer_reads_the_approval_again():
    for who, present in (("mary", False), ("eve", False), ("eve", True)):
        sim, w, queue, s = ready_to_queue()
        sim.world.label("formats", 306, loop.APPROVE, who, present)
        with pytest.raises(loop.Changed, match="approval"):
            w.enqueue("formats", 306, sha("306"), s)
        assert queue == []
    _, w, queue, s = ready_to_queue()
    with pytest.raises(loop.Changed, match="approved"):
        w.enqueue("formats", 306, sha("306"), replace(s, approved={"formats": sha("old")}))
    landed = replace(s, approved={"formats": sha("old")}, landed={"formats": sha("306")})
    w.enqueue("formats", 306, sha("306"), landed)
    assert queue == [("formats", 306)]


def test_the_writer_reports_a_queue_that_did_not_change(monkeypatch):
    _, w, queue, s = ready_to_queue()

    def refuse(self, *args):
        raise GhError(1, "POST graphql")

    monkeypatch.setattr(LandHub, "enqueue", refuse)
    monkeypatch.setattr(LandHub, "dequeue", refuse)
    with pytest.raises(GhError):
        w.enqueue("formats", 306, sha("306"), s)
    queue.append(("formats", 306))
    with pytest.raises(GhError):
        w.dequeue("formats", 306)


def test_the_list_of_done_steps_is_checked():
    assert loop.done_from_json(loop.done_json([0, 2], {1: "no"}), 3) == ([0, 2], {1: "no"})
    for bad in ("[0]", '{"done": [3], "errors": {}}', '{"done": [true], "errors": {}}',
                '{"done": [], "errors": {"3": "x"}}', '{"done": [], "errors": {"0": 1}}'):  # fmt: skip
        with pytest.raises(ValueError):
            loop.done_from_json(bad, 3)


def test_only_the_upstream_repos_are_released():
    sim = LandSim()
    for repo in ("polars-bio", "bug-pipeline"):
        with pytest.raises(ValueError):
            sim.writer.start_release(repo)
    sim.writer.start_release("formats")
    assert sim.world.asked == 1


def test_a_closed_issue_is_not_closed_again():
    sim = LandSim()
    sim.writer.close_issue("formats", 299)
    sim.writer.close_issue("formats", 299)
    assert sim.world.closed == [("formats", 299)]


# --- runs of land.yml that did not record their end ---

LANDED = {"functions": sha("f1"), "polars-bio": sha("p2")}


def landing_set(**change):
    s = replace(
        new_set("functions", 345, "S", BASE, NOW), status="landing", started=NOW, attempts=1, fix_run=7,
        evidence="passed", prs={"functions": 400, "polars-bio": 600},
        heads={"functions": sha("f1"), "polars-bio": sha("p1")},
    )  # fmt: skip
    return replace(s, **change)


def land_record(digest=DIGEST, heads=LANDED):
    data = {
        "issue_repo": "functions", "number": 345, "round": 1, "prs": {"functions": 400, "polars-bio": 600},
        "heads": heads, "lock": None, "pins": {}, "complete": True, "digest": digest,
    }  # fmt: skip
    return {"heads.json": json.dumps(data)}


def lost(files, *which, file=""):
    """The proof with checks that have no result, as `fix-proof` writes them."""
    checks = json.loads(files["proof.json"])
    for i in which:
        checks[i] |= {"status": "error", "reason": "" if checks[i]["kind"] == "script" else "other", "file": file}
    return files | {"proof.json": json.dumps(checks)}


def test_a_run_of_land_yml_is_under_way():
    world = World()
    s = landing_set()
    assert not loop.running(world, s, NOW)
    world.run(loop.LAND, loop.land_title("functions", 345), NOW + MINUTE, done=False)
    assert loop.running(world, s, NOW + 2 * MINUTE)
    assert loop.find_ended(world, s, NOW + 2 * MINUTE) is None
    assert not loop.running(world, replace(s, number=346), NOW)


@pytest.mark.parametrize(
    "proof, evidence",
    [
        (lambda s: proof_files(s), "passed"),
        (lambda s: proof_files(s, holds=False), "failed"),
        (lambda s: proof_files(s, patch="e" * 64), "missing"),  # the proof of the fix round
        (lambda s: None, "missing"),
        (lambda s: lost(proof_files(s), 1, 3), "missing"),
        (lambda s: lost(proof_files(s), 0, 1, 2, 3), "missing"),
        (lambda s: lost(proof_files(s, holds=False), 0), "failed"),  # another check does not hold
        (lambda s: lost(proof_files(s), 1, file="rust-start/output.txt"), "failed"),  # it ran, and did not work
    ],
)  # fmt: skip
def test_a_landing_run_that_pushed_but_has_no_finish_is_recorded_by_the_next_scan(proof, evidence):
    world, s = World(), landing_set()
    files = {"heads-1": land_record(digest=None), "heads-2": land_record()}
    if found := proof(s):
        files[loop.PROOF_ARTIFACT] = found
    run = world.run(loop.LAND, loop.land_title("functions", 345), NOW + MINUTE, files)
    later = NOW + 90 * MINUTE
    ended = loop.find_ended(world, s, later)
    assert (ended.run, ended.landed, ended.evidence) == (run, ("polars-bio", sha("p2")), evidence)
    new = loop.apply_ended(s, ended, later)
    assert new.heads == LANDED and new.landed == {"polars-bio": sha("p2")} and new.evidence == evidence
    attempts = 1 if evidence == "missing" else 0
    assert (new.status, new.started, new.attempts, new.fix_run) == ("landing", None, attempts, 7)
    assert loop.apply_ended(replace(s, started=later), ended, later).landed == {}  # recorded meanwhile
    # The scan shows its head as the recorded one, so nobody is blamed for it.
    world.prs = {"functions": Pr(400, sha("f1")), "polars-bio": Pr(600, sha("p2"))}
    assert loop.look(world, s, CONFIG, later, landing=True)[1].facts.heads == new.heads


def test_a_push_without_the_digest_of_its_proof_counts_as_pushed_and_not_as_proven():
    world, s = World(), landing_set()
    files = {"heads-1": land_record(digest=None), loop.PROOF_ARTIFACT: proof_files(s)}
    world.run(loop.LAND, loop.land_title("functions", 345), NOW + MINUTE, files)
    ended = loop.find_ended(world, s, NOW + 90 * MINUTE)
    assert (ended.landed, ended.evidence) == (("polars-bio", sha("p2")), "missing")


def test_a_run_that_only_made_the_proof_is_recorded_by_the_next_scan():
    """The landing commit is recorded already, and `pulls land` returned it again."""
    world, s = World(), landing_set(heads=LANDED, landed={"polars-bio": sha("p2")}, merged={"functions": "m"})
    s = replace(s, evidence="missing", attempts=2)
    files = {"heads-1": land_record(digest=None), "heads-2": land_record(), loop.PROOF_ARTIFACT: proof_files(s)}
    world.run(loop.LAND, loop.land_title("functions", 345), NOW + MINUTE, files)
    ended = loop.find_ended(world, s, NOW + 90 * MINUTE)
    assert (ended.landed, ended.evidence) == (("polars-bio", sha("p2")), "passed")
    new = loop.apply_ended(s, ended, NOW + 90 * MINUTE)
    assert (new.heads, new.evidence, new.attempts, new.started) == (LANDED, "passed", 0, None)


def test_a_landing_run_that_pushed_nothing_counts_as_lost():
    world, s = World(), landing_set()
    run = world.run(loop.LAND, loop.land_title("functions", 345), NOW + MINUTE)
    ended = loop.find_ended(world, s, NOW + 30 * MINUTE)
    assert (ended.run, ended.landed) == (run, None)
    new = loop.apply_ended(s, ended, NOW + 30 * MINUTE)
    assert (new.started, new.attempts, new.status, new.heads) == (None, 1, "landing", s.heads)


def test_a_record_that_moves_another_head_too_is_not_taken():
    world, s = World(), landing_set()
    files = {"heads-1": land_record(heads=LANDED | {"functions": sha("f9")})}
    world.run(loop.LAND, loop.land_title("functions", 345), NOW + MINUTE, files)
    assert loop.find_ended(world, s, NOW + 30 * MINUTE).landed is None


@pytest.mark.parametrize(
    "change",
    [
        {"status": "landing"},
        {"status": "landing", "stopping": "why"},
        {"status": "ready", "queued": {"functions": NOW}},  # a label was removed by hand
    ],
)
def test_no_fix_round_starts_for_a_set_that_is_landing_or_in_the_queue(change):
    s = landing_set(**{"started": None} | change)
    for dry_manual in (True, False):
        sets, found = rounds.admit_fix(
            [s], "functions", 345, manual=dry_manual, size="S", base=None, config=CONFIG, now=NOW
        )
        assert found.s is None and sets == [s]
    _, found = rounds.admit_fix([s], "functions", 345, manual=True, size="S", base=None, config=CONFIG, now=NOW)
    assert "landing" in found.reason or "merge queue" in found.reason
    merged = replace(s, status="ready", stopping="", queued={"functions": NOW}, merged={"functions": "m"})
    _, found = rounds.admit_fix([merged], "functions", 345, manual=True, size="S", base=None, config=CONFIG, now=NOW)
    assert found.s is not None


# --- what the job with the App's key takes from the plan ---


def test_a_step_is_done_only_for_the_set_as_the_state_branch_has_it():
    a = GOOD_ACTIONS["enqueue"]
    recorded = loop.from_json(a.set)
    assert loop.recorded([a], [recorded]) == {0}
    assert loop.recorded([a], [replace(recorded, updated=NOW + MINUTE, codex_asked=(NOW,))]) == {0}
    for other in (
        [],
        [replace(recorded, number=300)],
        [replace(recorded, status="ready")],
        [replace(recorded, stopping="why")],
        [replace(recorded, heads=dict(recorded.heads) | {"formats": sha("x")})],
        [replace(recorded, prs=dict(recorded.prs) | {"formats": 307})],
    ):
        assert loop.recorded([a, a], other) == set()
    # The scan that stops a set may put a label back first, for the set as it was before.
    stops = [replace(recorded, stopping="why")]
    assert loop.recorded([replace(a, step="labels", queue=None), a], stops) == {0}


def test_a_step_that_is_left_out_is_neither_done_nor_refused():
    calls = []

    class Writer:
        def add_labels(self, repo, n, labels):
            calls.append(n)

    actions = [
        replace(GOOD_ACTIONS["clean_up"], step="labels", dequeue=(), add=(("formats", n, "x"),)) for n in (1, 2, 3)
    ]
    errors = {}
    assert loop.carry_out(Writer(), actions, NOW, errors, only={0, 2}) == [0, 2]
    assert calls == [1, 3] and errors == {}


# --- the checks that the App reports ---


class Reports:
    """The open PRs as `GitHub.open_pulls` gives them, and the order in which their pins are read."""

    def __init__(self, **pulls):
        self.pulls = {repo.replace("_", "-"): found for repo, found in pulls.items()}
        self.asked, self.read = [], []

    def open_pulls(self, repo):
        self.asked.append(repo)
        found = self.pulls.get(repo, [])
        if isinstance(found, Exception):
            raise found
        return found

    def read_pins(self, p):
        self.read.append((p.repo, p.number))
        return replace(p, pins_skipped=False)


def open_pull(repo, n, head, author="eve", checks=None, **more):
    return OpenPull(repo, n, head, author, {}, {}, None, checks=checks or {}, **more)


def listed(repo, n, head, pins=None, **more):
    """One whose manifests were not read yet. `pins`: the report that its head has."""
    checks = {head: {PINS_CHECK: pins}} if pins else None
    return open_pull(repo, n, head, checks=checks, pins_skipped=True, files={"changedFiles": 0}, **more)


def test_the_reports_go_on_after_a_repo_that_cannot_be_read():
    r = Reports(functions=Unreadable("the open PRs of functions cannot be read: GhError"), formats=[open_pull("formats", 1, sha("1"))])
    due, lines = loop.due_checks(r, [], CONFIG)
    assert [(x.repo, x.name, x.conclusion) for x in due] == [("formats", APPROVAL_CHECK, "failure")]
    assert r.asked == ["formats", "functions", "polars-bio"]
    assert len(lines) == 1 and "functions cannot be read" in lines[0]


def test_nothing_is_reported_twice():
    red = {sha("1"): {APPROVAL_CHECK: "failure", PINS_CHECK: "success"}}
    r = Reports(polars_bio=[open_pull("polars-bio", 1, sha("1"), checks=red, pins_skipped=True)])
    assert loop.due_checks(r, [], CONFIG)[0] == []
    # The approval of a landing set turns green, and its pins stay.
    s = landing_set(heads={"polars-bio": sha("1")}, prs={"polars-bio": 1})
    r.pulls["polars-bio"][0] = replace(r.pulls["polars-bio"][0], author=APP)
    assert [(x.name, x.conclusion) for x in loop.due_checks(r, [s], CONFIG)[0]] == [(APPROVAL_CHECK, "success")]


def test_the_reports_of_a_scan_are_limited_and_landing_sets_come_first():
    s = landing_set(heads={"polars-bio": sha("ab")}, prs={"polars-bio": 600})
    many = [open_pull("formats", n, f"{n:040x}") for n in range(1, 100)]
    own = replace(open_pull("polars-bio", 600, sha("ab"), author=APP), queue_commit=sha("cd"))
    due, lines = loop.due_checks(Reports(formats=many, polars_bio=[own]), [s], CONFIG)
    assert len(due) == loop.REPORTS_PER_SCAN == 40
    assert {x.commit for x in due[:4]} == {sha("ab"), sha("cd")} and {x.repo for x in due[4:]} == {"formats"}
    assert any("63 more" in line for line in lines)


def test_the_time_to_read_manifests_is_limited(monkeypatch):
    clock = iter([0.0, 1.0, loop.REPORTS_SECONDS + 1.0])
    monkeypatch.setattr(loop, "monotonic", lambda: next(clock))
    r = Reports(functions=[listed("functions", n, sha(str(n))) for n in (1, 2, 3)])
    due, _ = loop.due_checks(r, [], CONFIG)
    assert r.read == [("functions", 1)]
    assert [x.commit for x in due if x.name == PINS_CHECK] == [sha("1")]


def test_manifests_are_read_for_landing_sets_first_and_for_reports_that_could_not_be_made_last():
    s = landing_set(heads={"polars-bio": sha("ab")}, prs={"polars-bio": 600})
    r = Reports(
        functions=[
            listed("functions", 1, sha("1"), UNREAD), listed("functions", 2, sha("2")),
            listed("functions", 3, sha("3"), "failure"), listed("functions", 4, sha("4"), "success"),
            listed("functions", 5, sha("5"), base="feature"),
        ],
        polars_bio=[listed("polars-bio", 599, sha("9")), listed("polars-bio", 600, sha("ab"), UNREAD)],
    )  # fmt: skip
    loop.due_checks(r, [s], CONFIG)
    assert r.read == [("polars-bio", 600), ("functions", 2), ("polars-bio", 599), ("functions", 1)]


def test_the_reports_survive_their_artifact_and_nothing_else_does():
    due = [Report("formats", sha("1"), APPROVAL_CHECK, "success", "fine")]
    text = loop.reports_json(due)
    assert loop.reports_from_json(text) == due
    (item,) = json.loads(text)
    for bad in (
        {"repo": "other"}, {"commit": "master"}, {"name": "ci-ok"}, {"conclusion": "neutral"}, {"title": 1}, {"x": 1},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            loop.reports_from_json(json.dumps([item | bad]))


@pytest.mark.parametrize("status, reported", [(422, 2), (502, 2), (None, 2), (403, 1), (429, 1)])
def test_a_refused_report_does_not_hold_up_the_others_but_a_rate_limit_ends_them(status, reported, capsys):
    due = [Report("formats", sha(str(n)), APPROVAL_CHECK, "failure", "no") for n in (1, 2, 3)]
    sent = []

    class Hub:
        def report_check(self, r):
            if r.commit == sha("2"):
                raise GhError(1, "POST check-runs", status, said="a stranger's title")
            sent.append(r.commit)

    assert loop.report_checks(SimpleNamespace(hub=Hub()), due) == reported
    assert sent == [sha("1"), sha("3")][:reported]
    out = capsys.readouterr().out
    assert str(status or "no HTTP status") in out and "stranger" not in out
    assert ("no more checks" in out) is (reported == 1)


def test_the_red_ci_ok_of_a_cancelled_run_is_not_the_answer_of_ci():
    # The newer run has no ci-ok before all its jobs ended, so the old one is the only one.
    newer = [check("changes", started=NOW + MINUTE, suite=2)]
    assert loop.ci_ok_state(cancelled_run() + newer) == "missing"
    assert loop.ci_ok_state([*cancelled_run(), *newer, check("ci-ok", suite=2)]) == "passed"
    assert loop.ci_ok_state(cancelled_run()) == "failed"
    assert loop.ci_ok_state([check("ci-ok"), check("benchmark", conclusion="failure")]) == "passed"


def test_the_hand_over_and_the_close_say_change_for_a_feature_set():
    s = replace(new_set("functions", 345, "S", BASE, NOW), status="reviewing", round=1)
    feat = replace(s, kind="feature")
    f = loop.neutral_facts(s)
    assert "The automatic fix stopped" in loop.hand_over_text(s, "why", f, CONFIG)
    assert "The automatic change stopped" in loop.hand_over_text(feat, "why", f, CONFIG)
    assert "The automatic fix for this issue has ended" in loop.close_text(s, "why")
    assert "The automatic change for this issue has ended" in loop.close_text(feat, "why")
    assert "The fix is merged:" in loop.finish_text(s, f, CONFIG)
    assert "The change is merged:" in loop.finish_text(feat, f, CONFIG)
