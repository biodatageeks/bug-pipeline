"""Write the result of a triage to the issue: one comment and the triage labels.

The comment is written before the labels, so a label never appears without its
explanation. Every run computes the full result, so running again after a
failure in between ends in the same state.
"""

from collections.abc import Set

from bugpipe.comment import DISCLAIMER, MARKER, render
from bugpipe.github import TRIAGE_LABELS, GitHub, Issue
from bugpipe.verdict import IssueRepo, ReadResult, Run, Verdict, labels_for
from bugpipe.versions import Versions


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
) -> str | None:
    """Write the verdict to the issue and return the comment text.

    The text is empty when the verdict needs no comment, and None when the issue must
    be left alone. A dry run writes nothing and puts a line with the label changes
    before the text.
    """
    # The issue may have changed since the triage started.
    issue = gh.issue(repo, n)
    if skip_reason(issue):
        return None
    labels = labels_for(verdict)
    fix_prs = gh.open_fix_prs(repo, n) if verdict.outcome == "reproduced" else []
    if fix_prs:
        labels = frozenset(label for label in labels if not label.startswith("size:"))
    text = render(verdict, runs, read, run_url, repo, fix_prs, versions)
    repeated = gh.own_comment(repo, n, MARKER) is not None
    add, remove = _label_changes(issue, labels, repeated)
    if verdict.outcome == "not_a_bug" and not repeated:
        text = ""  # only an earlier comment that is now wrong needs a correction
    if dry_run:
        return (
            f"Labels to add: {_words(add)}. Labels to remove: {_words(remove)}.\n\n"
            f"{text or 'No comment would be posted.'}"
        )
    _write(gh, repo, n, text, add, remove)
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
    repeated = gh.own_comment(repo, n, MARKER) is not None
    _write(gh, repo, n, text + "\n", *_label_changes(issue, {"needs-human"}, repeated))
    return True


def _label_changes(
    issue: Issue, labels: Set[str], repeated: bool
) -> tuple[Set[str], Set[str]]:
    """The labels to add and to remove.

    Only a repeated triage, which finds an earlier comment of ours, replaces triage
    labels. At the first one, a maintainer has set them by hand.
    """
    old = issue.labels & TRIAGE_LABELS if repeated else frozenset()
    return labels - issue.labels, old - labels


def _write(gh: GitHub, repo: str, n: int, text: str, add: Set[str], remove: Set[str]) -> None:
    if text:
        gh.upsert_comment(repo, n, MARKER, text)
    gh.set_labels(repo, n, add, remove)


def _words(labels: Set[str]) -> str:
    return ", ".join(sorted(labels)) or "none"
