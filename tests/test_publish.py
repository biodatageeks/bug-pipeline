from dataclasses import replace

import pytest

from bugpipe.comment import MARKER
from bugpipe.github import Comment, GhError, Issue
from bugpipe.publish import give_up, publish
from bugpipe.verdict import ReadResult, Run, Verdict

URL = "https://github.com/biodatageeks/bug-pipeline/actions/runs/1"
VERDICT = Verdict("reproduced", "S", ("formats",), "an off-by-one", (), None)
NOT_A_BUG = Verdict("not_a_bug", None, (), "", (), None)
RUNS = [Run("release", "present", "boom"), Run("master", "present", "boom")]
READ = ReadResult("bug", "fn main() {}", 1, (), "bio-format-bed")
ALL_LABELS = {
    "confirmed", "needs-info", "fixed-on-master", "needs-human",
    "size:S", "size:M", "size:L", "size:XL",
    "repo:polars-bio", "repo:formats", "repo:functions",
}  # fmt: skip


def issue(**change):
    base = Issue(299, "Crash", "alice", "it crashes", frozenset({"bug"}), True, False, False)
    return replace(base, **change)


class FakeGitHub:
    """One issue. Reads and writes must name it as `target`."""

    def __init__(self, issue, comments=(), fix_prs=(), target=("formats", 299)):
        self.target = target
        self._issue = issue
        self._comments = list(comments)
        self.fix_prs = list(fix_prs)
        self.writes = []
        self.added, self.removed = set(), set()
        self.labels_fail = False

    def _check(self, repo, n):
        assert (repo, n) == self.target

    def issue(self, repo, n):
        self._check(repo, n)
        return self._issue

    def open_fix_prs(self, repo, n):
        self._check(repo, n)
        return self.fix_prs

    def comments(self, repo, n):
        self._check(repo, n)
        return list(self._comments)

    def is_own(self, comment, marker):
        return comment.author == "bot" and comment.body.startswith(marker)

    def set_labels(self, repo, n, add, remove):
        if self.labels_fail:
            raise GhError(1, "labels")
        self.writes.append(("labels", repo, n))
        self.added |= set(add)
        self.removed |= set(remove)
        self._issue = replace(self._issue, labels=(self._issue.labels | set(add)) - set(remove))

    def comment_url(self, repo, n, id):
        return f"url-{id}"

    def post_comment(self, repo, n, marker, body):
        self.writes.append(("comment", repo, n))
        self._comments.append(Comment(len(self._comments) + 1, "bot", body))
        return self.comment_url(repo, n, self._comments[-1].id)

    def edit_comment(self, repo, id, marker, body):
        self.writes.append(("comment", repo, self.target[1]))
        self._comments[id - 1] = Comment(id, "bot", body)

    def comment_count(self, marker):
        return sum(c.body.startswith(marker) for c in self._comments)

    @property
    def labels(self):
        return self._issue.labels


# What a full run writes, in this order.
WRITES = [("comment", "formats", 299), ("labels", "formats", 299)]


OLD = Comment(1, "bot", f"{MARKER}\n\nan older verdict")


@pytest.mark.parametrize("change", [dict(is_open=False), dict(labels=frozenset({"pipeline:skip"})), dict(is_pull_request=True), dict(is_moved=True, number=5298), dict(is_locked=True)])
def test_nothing_is_posted_when_the_issue_changed(change):
    for dry_run in (False, True):
        gh = FakeGitHub(issue=issue(**change))
        assert publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=dry_run) is None
        give_up(gh, "formats", 299, URL)
        assert gh.writes == []


def test_second_verdict_replaces_the_first():
    gh = FakeGitHub(issue=issue(labels=frozenset({"bug", "needs-info"})), comments=[OLD])
    publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)   # confirmed, size:S, repo:formats
    assert gh.removed == {"needs-info"} and "bug" not in gh.removed
    assert gh.comment_count(MARKER) == 1
    assert gh.writes == WRITES
    assert gh.labels == {"bug", "confirmed", "size:S", "repo:formats"}


def test_dry_run_writes_nothing():
    gh = FakeGitHub(issue=issue())
    assert MARKER in publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=True)
    assert gh.writes == []


def test_dry_run_lists_the_labels_first():
    labels = frozenset({"bug", "confirmed", "size:M", "needs-info"})
    gh = FakeGitHub(issue=issue(labels=labels), comments=[OLD])
    text = publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=True)
    first, how, rest = text.split("\n\n", 2)
    assert how == "The earlier comment would be edited."
    assert first == "Labels to add: repo:formats, size:S. Labels to remove: needs-info, size:M."
    assert rest == publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert gh.writes == WRITES


def test_every_other_triage_label_is_removed():
    labels = frozenset(ALL_LABELS | {"bug", "size:XS"})
    gh = FakeGitHub(issue=issue(labels=labels), comments=[OLD])
    publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert gh.labels == {"bug", "size:XS", "confirmed", "size:S", "repo:formats"}
    assert gh.writes == WRITES


def test_labels_set_by_hand_stay_at_the_first_triage():
    labels = frozenset({"bug", "confirmed", "size:L", "needs-info"})
    gh = FakeGitHub(issue=issue(labels=labels))
    text = publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=True)
    assert "Labels to remove: none." in text
    publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert gh.removed == set() and gh.labels == labels | {"size:S", "repo:formats"}
    # Now there is a comment of ours, so the next triage replaces the labels.
    publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert gh.labels == {"bug", "confirmed", "size:S", "repo:formats"}


def test_not_a_bug_and_giving_up_leave_labels_set_by_hand():
    labels = frozenset({"confirmed", "size:L"})
    gh = FakeGitHub(issue=issue(labels=labels))
    publish(gh, "formats", 299, NOT_A_BUG, [], READ, URL, dry_run=False)
    assert gh.labels == labels
    give_up(gh, "formats", 299, URL)
    assert gh.labels == labels | {"needs-human"}


def test_a_script_that_tests_nothing_is_never_published():
    gh = FakeGitHub(issue=issue(), comments=[OLD])
    for dry_run in (False, True):
        with pytest.raises(ValueError):
            verdict = replace(VERDICT, outcome="script_invalid")
            publish(gh, "formats", 299, verdict, RUNS, READ, URL, dry_run=dry_run)
    assert gh.writes == []


def test_the_versions_are_in_the_comment():
    gh = FakeGitHub(issue=issue())
    versions = {"release": {"formats": "v1.17.1"}, "master": {"formats": "a" * 40}, "upstream": None}
    text = publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False, versions=versions)
    assert "`v1.17.1`" in text and "`aaaaaaa`" in text


def test_comment_comes_before_labels():
    gh = FakeGitHub(issue=issue())
    publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert gh.writes == WRITES


def test_a_second_run_finishes_a_half_finished_one():
    labels = frozenset({"bug", "needs-info"})
    broken, smooth = (FakeGitHub(issue=issue(labels=labels), comments=[OLD]) for _ in range(2))
    broken.labels_fail = True
    with pytest.raises(GhError):
        publish(broken, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    broken.labels_fail = False
    for gh in (broken, smooth):
        publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert broken.labels == smooth.labels
    assert broken._comments == smooth._comments
    assert smooth.writes == WRITES and broken.writes == [WRITES[0], *WRITES]


def test_writes_go_to_the_requested_number():
    # Even if the answer names another one and the check above were to miss it.
    gh = FakeGitHub(issue=issue(number=5298))
    publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    give_up(gh, "formats", 299, URL)
    assert gh.writes == WRITES * 2


# --- open fixes ---


def test_an_open_fix_means_no_size():
    gh = FakeGitHub(issue=issue(labels=frozenset({"size:M"})), comments=[OLD], fix_prs=[301])
    text = publish(gh, "formats", 299, VERDICT, RUNS, READ, URL, dry_run=False)
    assert gh.labels == {"confirmed", "repo:formats"}
    assert "#301" in text and "size" not in text
    assert gh.writes == WRITES


def test_open_fixes_do_not_matter_for_other_outcomes():
    gh = FakeGitHub(issue=issue(), fix_prs=[301], target=("functions", 299))
    verdict = replace(VERDICT, outcome="fixed_upstream", repos=("functions",))
    text = publish(gh, "functions", 299, verdict, RUNS, READ, URL, dry_run=False)
    assert gh.labels == {"bug", "confirmed", "size:S", "repo:functions"}
    assert "#301" not in text
    assert gh.writes == [("comment", "functions", 299), ("labels", "functions", 299)]


# --- not a bug ---


def test_not_a_bug_posts_nothing():
    gh = FakeGitHub(issue=issue())
    assert publish(gh, "formats", 299, NOT_A_BUG, [], READ, URL, dry_run=False) == ""
    assert gh.comment_count(MARKER) == 0 and gh.labels == {"bug"}
    assert gh.writes == [("labels", "formats", 299)]
    text = publish(gh, "formats", 299, NOT_A_BUG, [], READ, URL, dry_run=True)
    assert text == "Labels to add: none. Labels to remove: none.\n\nNo comment would be posted."


def test_not_a_bug_corrects_an_earlier_triage():
    gh = FakeGitHub(issue=issue(labels=frozenset({"bug", "needs-info"})), comments=[OLD])
    text = publish(gh, "formats", 299, NOT_A_BUG, [], READ, URL, dry_run=False)
    assert gh.labels == {"bug"}
    assert gh._comments == [Comment(1, "bot", text)]
    assert "does not look like a bug" in text
    assert gh.writes == WRITES


# --- giving up ---


def test_give_up():
    gh = FakeGitHub(issue=issue(labels=frozenset({"bug", "needs-info"})), comments=[OLD])
    give_up(gh, "formats", 299, URL)
    assert gh.writes == WRITES
    assert gh.labels == {"bug", "needs-human"}
    [comment] = gh._comments
    assert comment.body.startswith(MARKER) and URL in comment.body
    assert "did not work" in comment.body and "maintainer" in comment.body


def test_feature_new_sets_enhancement_size_and_repo_labels():
    gh = FakeGitHub(issue=issue(labels=frozenset()))
    verdict = Verdict("feature_new", "M", ("formats",), "a new option", (), None, fix=("add it",))
    read = ReadResult("feature", "fn main() {}", 1, (), "bio-format-bed")
    text = publish(gh, "formats", 299, verdict, [Run("master", "present", "missing")], read, URL, dry_run=False)
    assert gh.labels == {"enhancement", "size:M", "repo:formats"}
    assert gh.writes == WRITES
    assert text.count(MARKER) == 1 and "What would change" in text
