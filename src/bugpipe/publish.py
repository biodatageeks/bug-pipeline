"""Write the result of a triage to the issue: a comment and the triage labels.

One comment holds the result. It is edited when the result changes. After a reply
of the reporter the result goes into a new comment, because GitHub tells nobody
about an edit, and the earlier one is shortened to a link. A reply may also come
while a triage is running, so a result says in a hidden line what its triage has read.

The comment is written before the labels, so a label never appears without its
explanation. Every run computes the full result, so running again after a
failure in between ends in the same state.
"""

from collections.abc import Set
from dataclasses import dataclass

from bugpipe.comment import DISCLAIMER, MARKER, REPLACED, last_reply_of, render, replaced
from bugpipe.github import TRIAGE_LABELS, Comment, GhError, GitHub, Issue
from bugpipe.verdict import IssueRepo, ReadResult, Run, Verdict, labels_for
from bugpipe.versions import Versions


@dataclass(frozen=True)
class Earlier:
    """What earlier triages wrote on the issue."""

    exists: bool  # any comment of ours, also a shortened one
    results: tuple[Comment, ...]  # those that are not shortened, the newest last
    replied: bool  # the reporter has written something that the newest result did not know


def _earlier(gh: GitHub, repo: str, n: int, reporter: str, last_reply: int = 0) -> Earlier:
    # Ids grow over time.
    comments = sorted(gh.comments(repo, n), key=lambda c: c.id)
    own = [c for c in comments if gh.is_own(c, MARKER)]
    results = tuple(c for c in own if not c.body.startswith(REPLACED))
    replied = False
    if results:
        newest = results[-1]
        known = last_reply_of(newest.body)
        replied = any(c.author == reporter and c.id > newest.id for c in comments) or (
            known is not None and last_reply > known
        )
    return Earlier(bool(own), results, replied)


def skip_reason(issue: Issue) -> str | None:
    """Why the pipeline must leave this issue alone, or None."""
    if issue.is_moved:
        return "the issue was transferred to another repository"
    if issue.is_pull_request:
        return "it is a pull request"
    if not issue.is_open:
        return "the issue is closed"
    if issue.is_locked:
        return "the issue is locked"
    if "pipeline:skip" in issue.labels:
        return "the issue has the label pipeline:skip"
    return None


def publish(
    gh: GitHub,
    repo: IssueRepo,
    n: int,
    verdict: Verdict,
    runs: list[Run],
    read: ReadResult,
    run_url: str,
    dry_run: bool,
    versions: Versions | None = None,
    last_reply: int = 0,
) -> str | None:
    """Write the verdict to the issue and return the comment text.

    `last_reply` is the id of the reporter's newest comment that this triage has read, or 0.
    The text is empty when the verdict needs no comment, and None when the issue must
    be left alone. A dry run writes nothing and puts before the text how the labels
    and the comments would change.
    """
    # The issue may have changed since the triage started.
    issue = gh.issue(repo, n)
    if skip_reason(issue):
        return None
    labels = labels_for(verdict)
    fix_prs = gh.open_fix_prs(repo, n) if verdict.outcome == "reproduced" else []
    if fix_prs:
        labels = frozenset(label for label in labels if not label.startswith("size:"))
    text = render(verdict, runs, read, run_url, repo, fix_prs, versions, last_reply)
    earlier = _earlier(gh, repo, n, issue.author, last_reply)
    add, remove = _label_changes(issue, labels, earlier)
    if verdict.outcome == "not_a_bug" and not earlier.results:
        text = ""  # only an earlier comment that is now wrong needs a correction
    if dry_run:
        return (
            f"Labels to add: {_words(add)}. Labels to remove: {_words(remove)}.\n\n"
            + (f"{_plan(earlier)}\n\n{text}" if text else "No comment would be posted.")
        )
    _write(gh, repo, n, text, earlier, add, remove)
    return text


def give_up(gh: GitHub, repo: IssueRepo, n: int, run_url: str) -> bool:
    """Hand the issue to a maintainer. Returns False when the issue must be left alone."""
    issue = gh.issue(repo, n)
    if skip_reason(issue):
        return False
    text = "\n\n".join(
        [
            MARKER,
            "Thanks for the report. The automatic check of this report did not work, "
            "so a maintainer will take a look.",
            f"Details: [run log]({run_url})",
            DISCLAIMER,
        ]
    )
    earlier = _earlier(gh, repo, n, issue.author)
    _write(
        gh, repo, n, text + "\n", earlier, *_label_changes(issue, {"needs-human"}, earlier)
    )
    return True


def _label_changes(
    issue: Issue, labels: Set[str], earlier: Earlier
) -> tuple[Set[str], Set[str]]:
    """The labels to add and to remove.

    Only a repeated triage, which finds an earlier comment of ours, replaces triage
    labels. At the first one, a maintainer has set them by hand.
    """
    old = issue.labels & TRIAGE_LABELS if earlier.exists else frozenset()
    return labels - issue.labels, old - labels


def _plan(earlier: Earlier) -> str:
    if earlier.replied:
        return (
            "The comment would be a new one, because the reporter has replied, "
            "and the earlier one would be shortened to a link."
        )
    if earlier.results:
        return "The earlier comment would be edited."
    return "The comment would be a new one."


def _write(
    gh: GitHub,
    repo: str,
    n: int,
    text: str,
    earlier: Earlier,
    add: Set[str],
    remove: Set[str],
) -> None:
    if text:
        _write_comment(gh, repo, n, text, earlier)
    gh.set_labels(repo, n, add, remove)


def _write_comment(gh: GitHub, repo: str, n: int, text: str, earlier: Earlier) -> None:
    old = list(earlier.results)
    if earlier.results and not earlier.replied:
        current = old.pop()
        gh.edit_comment(repo, current.id, MARKER, text)
        url = gh.comment_url(repo, n, current.id)
    else:
        url = gh.post_comment(repo, n, MARKER, text)
    # Usually one after a reply. After an edit there is one only if an earlier run
    # did not get this far.
    for c in old:
        try:
            gh.edit_comment(repo, c.id, MARKER, replaced(url))
        except GhError:
            print("An earlier comment could not be shortened.")


def _words(labels: Set[str]) -> str:
    return ", ".join(sorted(labels)) or "none"
