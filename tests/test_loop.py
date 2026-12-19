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
from bugpipe.github import CheckRun, Comment, GhError, GitHub, Issue, LabelEvents, OpenIssue, PullState, WorkflowRun
from bugpipe.reviews import Finding, Review
from bugpipe.sets import comment_key, new_set, next_step, run_ended, to_json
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
    assert loop.new_candidates(world, [issue], [], CONFIG, NOW) == [("functions", 345, "S")]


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
        heads={"functions": sha("1")}, open_findings=(2, 2),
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
    workflow: dict = field(default_factory=lambda: {loop.FIX: [], loop.REVIEW: []})
    stored: dict = field(default_factory=dict)  # run id -> {artifact: {file: text}}
    codex_of: dict = field(default_factory=dict)  # commit -> what Codex found in its review of it
    # Codex's threads: [repo, id, commit, resolved]. Codex never resolves them itself.
    threads: list = field(default_factory=list)
    comments: dict = field(default_factory=dict)  # (repo, number) -> [Comment]
    drafts: list = field(default_factory=list)
    branches: dict = field(default_factory=dict)  # repo -> the commit of bugfix/functions-345
    issue_open: bool = True
    next_id: int = 1000
    config = CONFIG

    # Reader
    def issue(self, repo, n):
        return Issue(n, "a bug", "reporter", "text", frozenset(self.labels_now), self.issue_open, False, False)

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


def stored_review(s, findings):
    found = [
        {"id": f"claude-{s.round}{i + 1:02d}", "repo": "functions", "file": "src/a.rs", "line": i,
         "severity": "blocking", "text": "bad", "disputed": False}
        for i in range(findings)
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
        world.pr_labels = {}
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
            holds=True, size="S", told=False, config=CONFIG, now=self.clock,
        )  # fmt: skip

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


def test_a_set_without_progress_waits_for_the_maintainer():
    """Two findings in each round: after round 3 there was no progress in 2 rounds."""
    world = World()
    sim = Sim(world, review_findings=[2, 2, 2, 2])
    sim.scan(new=[("functions", 345, "S")])
    for _ in range(8):
        sim.scan()
        if sim.the_set().status == "needs_human":
            break
    s = sim.the_set()
    assert s.status == "needs_human" and s.round == 3 and s.open_findings == (2, 2)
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


def test_a_label_that_somebody_else_removed_is_put_back():
    world = World()
    sim = Sim(world, review_findings=[2, 2, 2])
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
    sim = Sim(world, review_findings=[2, 2, 2, 0])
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
                "commit": BASE["functions"], "repeat": 1, "round": round or s.round, "patch": patch,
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
    monkeypatch.setattr(cli, "start_workflow", lambda runner, file, inputs: started.append((file, inputs["number"])))
    plan = tmp_path / "plan.json"
    cli._sets(SimpleNamespace(plan=plan), SimpleNamespace(runner=world.runner, now=NOW))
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
    assert ended == loop.Ended(NOW, run, {"functions": 400}, {"functions": sha("f1")}, "failed")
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
