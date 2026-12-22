"""`approved:merge` on a PR that is not the pipeline's: the check and the merge queue."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from bugpipe import loop
from bugpipe.config import load_config
from bugpipe.github import GhError, GitHub, LabelEvents, MergeState, PullState, QueueRemoval
from bugpipe.merge_checks import APPROVAL_CHECK, OpenPull, Report, wanted_reports
from bugpipe.sets import FixSet
from fake_gh import FakeGh, pages

CONFIG = load_config(Path("config/pipeline.toml"))
APP = CONFIG.app
LABEL = "approved:merge"
HEAD = "d" * 40
PUSHED = datetime(2026, 12, 21, 20, 16, tzinfo=UTC)
LATER = datetime(2026, 12, 22, 6, 55, tzinfo=UTC)
EARLIER = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def pr(author="stranger", by="mwiewior", at=LATER, **more):
    """polars-bio #554: a PR of a fork with the label, by `by` at `at`."""
    fields = {"labels": frozenset({LABEL}), "pushed": PUSHED, "labelled": (by, at) if by else None, **more}
    return OpenPull("polars-bio", 554, HEAD, author, {}, {}, None, checks={}, **fields)


def approval(p, sets=()):
    found = [r for r in wanted_reports([p], list(sets), CONFIG) if r.name == APPROVAL_CHECK]
    return (found[0].conclusion, found[0].title) if found else None


class World(loop.Reader):
    """The open PRs and what `due_checks` reads about the label."""

    def __init__(self, *pulls, events=None, pushed=None, removals=()):
        self.pulls = list(pulls)
        self.events = events
        self.pushed = pushed
        self.removals = removals

    def open_pulls(self, repo):
        return [p for p in self.pulls if p.repo == repo]

    def read_pins(self, p):
        return replace(p, pins_skipped=False)

    def labels(self, repo, n):
        if isinstance(self.events, Exception):
            raise self.events
        return self.events

    def pushed_at(self, p):
        return self.pushed or p.pushed

    def merge_state(self, repo, n):
        return MergeState(False, True, None, None, tuple(self.removals))


def labelled(by="mwiewior", at=LATER):
    return LabelEvents({LABEL: by}, {}, {LABEL: at})


def scan(world):
    queue = []
    reports, lines = loop.due_checks(world, [], CONFIG, None, queue)
    return [(r.conclusion, r.title) for r in reports if r.name == APPROVAL_CHECK], queue, lines


# --- the rule ---


def test_an_approver_s_label_after_the_head_passes_and_queues():
    assert approval(pr()) == ("success", f"mwiewior added {LABEL} after this commit")
    world = World(replace(pr(), labelled=None), events=labelled())
    reports, queue, _ = scan(world)
    assert reports == [("success", f"mwiewior added {LABEL} after this commit")]
    assert queue == [loop.Queued("polars-bio", 554, HEAD, LATER)]


def test_also_the_approver_s_own_pr():
    assert approval(pr(author="mwiewior"))[0] == "success"
    assert approval(pr(author="mwiewior", labels=frozenset()))[0] == "failure"


def test_a_label_of_somebody_else_or_of_an_app_fails():
    for by in ("stranger", APP, "mwiewior via biodatageeks-codex-request", None):
        assert approval(pr(by=by)) == (
            "failure", "Needs an approval of this commit by biodatageek, or a merge by an admin. One by mwiewior does not count"
        ), by
        world = World(replace(pr(), labelled=None), events=labelled(by=by or "x"))
        assert scan(world)[1] == []


def test_a_label_removed_after_it_was_added_fails():
    events = LabelEvents({LABEL: "mwiewior"}, {LABEL: "mwiewior"}, {LABEL: LATER})
    reports, queue, _ = scan(World(replace(pr(), labelled=None), events=events))
    assert reports[0][0] == "failure" and queue == []


def test_a_label_before_the_head_fails():
    conclusion, title = approval(pr(at=EARLIER))
    assert conclusion == "failure" and "add the label again" in title
    assert approval(pr(at=PUSHED))[0] == "failure"  # the same second is not after


def test_a_push_after_the_label_fails_and_asks_for_the_label_again():
    # A commit time can be old; the run of `pull_request` that the push started is not.
    world = World(replace(pr(), labelled=None), events=labelled(), pushed=datetime(2026, 12, 22, 8, 0, tzinfo=UTC))
    reports, queue, _ = scan(world)
    assert reports == [("failure", f"New commits came after {LABEL}: an approver must add the label again for this commit")]
    assert queue == []
    # The commit that the queue tests gets the same, so the queue cannot merge it.
    queued = replace(pr(pushed=datetime(2026, 12, 22, 8, 0, tzinfo=UTC)), queue_commit="e" * 40)
    assert {r.commit: r.conclusion for r in wanted_reports([queued], [], CONFIG) if r.name == APPROVAL_CHECK} == {HEAD: "failure", "e" * 40: "failure"}


def test_a_queued_pr_keeps_a_green_queue_commit_and_is_not_queued_again():
    queued = replace(pr(), queue_commit="e" * 40)
    assert {r.commit: r.conclusion for r in wanted_reports([queued], [], CONFIG) if r.name == APPROVAL_CHECK} == {HEAD: "success", "e" * 40: "success"}
    assert scan(World(replace(queued, labelled=None), events=labelled()))[1] == []


def test_a_change_of_github_files_needs_an_admin():
    for workflows in (True, None):
        conclusion, title = approval(pr(workflows=workflows))
        assert conclusion == "failure" and "needs a merge by an admin" in title
    reports, queue, _ = scan(World(replace(pr(workflows=True), labelled=None), events=labelled()))
    assert "under .github/" in reports[0][1] and queue == []


def test_a_draft_is_ignored():
    world = World(replace(pr(draft=True), labelled=None), events=GhError(1, "must not be read"))
    reports, queue, _ = scan(world)
    assert reports[0][0] == "failure" and queue == []
    assert approval(pr(draft=True))[0] == "failure"


def test_events_that_cannot_be_read_report_nothing_new():
    reports, queue, _ = scan(World(replace(pr(), labelled=None), events=GhError(1, "GET events")))
    assert reports == [] and queue == []


def test_a_pr_that_left_the_queue_after_the_label_is_not_queued_again():
    left = QueueRemoval(datetime(2026, 12, 22, 7, 30, tzinfo=UTC), "manual", "github-merge-queue[bot]")
    reports, queue, lines = scan(World(replace(pr(), labelled=None), events=labelled(), removals=[left]))
    assert reports[0][0] == "success" and queue == [] and any("needs the label again" in x for x in lines)
    before = replace(left, at=EARLIER)
    assert scan(World(replace(pr(), labelled=None), events=labelled(), removals=[before]))[1] != []


def test_pipeline_prs_are_unchanged():
    s = FixSet(
        issue_repo="polars-bio", number=1, size="S", status="ready", round=1, base={}, prs={"polars-bio": 554},
        heads={"polars-bio": HEAD}, open_findings=(), updated=EARLIER,
    )  # fmt: skip
    ours = pr(author=APP)
    assert approval(ours, [s]) == ("failure", "The set of this PR is not approved for landing")
    assert approval(ours, [replace(s, status="landing")]) == ("success", "The set is approved for landing")
    reports, queue, _ = scan(World(ours, events=GhError(1, "must not be read")))
    assert queue == [] and reports == [("failure", "The set of this PR is not approved for landing")]


def test_a_review_still_counts_only_from_biodatageek():
    plain = pr(labels=frozenset(), by=None)
    assert approval(replace(plain, reviews={"biodatageek": ("APPROVED", HEAD)})) == ("success", "An approver approved this commit")
    assert approval(replace(plain, reviews={"mwiewior": ("APPROVED", HEAD)}))[0] == "failure"
    # With a stale label, the review still counts; and a request for changes wins over the label.
    assert approval(replace(pr(at=EARLIER), reviews={"biodatageek": ("APPROVED", HEAD)}))[0] == "success"
    assert approval(replace(pr(), reviews={"biodatageek": ("CHANGES_REQUESTED", HEAD)}))[0] == "failure"
    assert scan(World(replace(plain, reviews={"biodatageek": ("APPROVED", HEAD)})))[1] == []  # no label, no queue


# --- what GitHub gives ---


def node(**change):
    n = {
        "number": 554, "headRefOid": HEAD, "headRefName": "docs", "isCrossRepository": True, "baseRefName": "master",
        "changedFiles": 1, "isDraft": False, "labels": {"nodes": [{"name": LABEL}]},
        "timelineItems": {"nodes": []}, "forced": {"nodes": []}, "author": {"__typename": "User", "login": "stranger"},
        "mergeQueueEntry": None,
        "commits": {"nodes": [{"commit": {"oid": HEAD, "checkSuites": {"nodes": []}, "committedDate": "2026-12-21T20:16:00Z"}}]},
        "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": "docs/developers.md", "changeType": "MODIFIED"}]},
    }  # fmt: skip
    return {**n, **change}


def test_open_pull_reads_the_draft_labels_push_and_files():
    hub = GitHub(CONFIG, runner=FakeGh({}))
    p = hub._open_pull("polars-bio", node())
    assert (p.draft, p.labels, p.pushed, p.workflows) == (False, frozenset({LABEL}), PUSHED, False)
    forced = hub._open_pull("polars-bio", node(forced={"nodes": [{"createdAt": "2026-12-22T07:00:00Z"}]}))
    assert forced.pushed == datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
    gh = node(files={"pageInfo": {"hasNextPage": False}, "nodes": [{"path": ".github/workflows/ci.yml", "changeType": "MODIFIED"}]})
    assert hub._open_pull("polars-bio", gh).workflows is True
    assert hub._open_pull("polars-bio", node(changedFiles=2)).workflows is None  # cut off
    assert hub._open_pull("polars-bio", node(isDraft=True)).draft


def test_pushed_at_takes_the_newest_pull_request_run_of_the_head():
    path = f"repos/biodatageeks/polars-bio/actions/runs?head_sha={HEAD}&per_page=100"
    runs = {"workflow_runs": [
        {"head_sha": HEAD, "event": "pull_request", "created_at": "2026-12-22T08:00:00Z"},
        {"head_sha": HEAD, "event": "pull_request_review", "created_at": "2026-12-22T09:00:00Z"},
        {"head_sha": "f" * 40, "event": "pull_request", "created_at": "2026-12-22T10:00:00Z"},
    ]}  # fmt: skip
    hub = GitHub(CONFIG, runner=FakeGh({("GET", path): pages(runs)}))
    assert hub.pushed_at(pr()) == datetime(2026, 12, 22, 8, 0, tzinfo=UTC)


# --- the App's step ---


class Hub:
    def __init__(self, head=HEAD, at=LATER, by="mwiewior", removals=()):
        self.head, self.at, self.by, self.removals, self.queued = head, at, by, removals, []

    def pull(self, repo, n):
        return PullState(True, False, self.head, False, "node554", "stranger", None, "master")

    def label_events(self, repo, n):
        return LabelEvents({LABEL: self.by}, {}, {LABEL: self.at})

    def issue(self, repo, n):
        return type("Issue", (), {"labels": (LABEL,)})()

    def merge_state(self, repo, n):
        return MergeState(bool(self.queued), True, None, None, tuple(self.removals))

    def enqueue(self, node_id, head):
        self.queued.append((node_id, head))


def writer(hub):
    w = loop.Writer.__new__(loop.Writer)
    w.config, w.hub = CONFIG, hub
    return w


def test_the_app_queues_only_what_the_scan_found_still_true():
    q = loop.Queued("polars-bio", 554, HEAD, LATER)
    hub = Hub()
    assert loop.queue_labelled(writer(hub), [q]) == 1 and hub.queued == [("node554", HEAD)]
    for changed in (Hub(head="e" * 40), Hub(at=datetime(2026, 12, 22, 9, 0, tzinfo=UTC)), Hub(by="stranger")):
        assert loop.queue_labelled(writer(changed), [q]) == 0 and changed.queued == []
    assert loop.queue_from_json(loop.queue_json([q])) == [q]
    assert Report  # the checks go first, see cli._sets_steps
