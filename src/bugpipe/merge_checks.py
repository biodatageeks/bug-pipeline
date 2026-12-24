"""The two checks that rulesets require and only the pipeline's App reports.

`bug-pipeline/approval`: a pipeline PR may merge only while its set is landing, or if it is exactly
the bump (bump.py); any other PR only with an approver's approval of its current head, and not one
by the account that CODEX_REQUEST_TOKEN acts as, or with the label `approved:merge` that an
approver added after its current head was pushed (`by_label`). Such a PR the App then puts into
the merge queue (`to_queue`), unless it changes `.github/`: the App may not merge workflows.
`bug-pipeline/pins`: functions and polars-bio must not pin formats or functions by `rev` or
`branch`. No network here.
"""

import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import unquote

from bugpipe.config import Config

if TYPE_CHECKING:  # sets.py imports github.py, which imports this module
    from bugpipe.bump import Bump
    from bugpipe.sets import FixSet

APPROVAL_CHECK, PINS_CHECK = "bug-pipeline/approval", "bug-pipeline/pins"
LABEL = "approved:merge"  # as land.APPROVE, which imports this module

# In `OpenPull.checks`, for a red pins report that says only that the manifests could not be read.
# It is no conclusion of GitHub: the manifests are read again, and what they say is reported.
UNREAD = "unread"
_CANNOT = "Cannot be read: "  # how the title of such a report starts
BASE = "master"  # only PRs to this branch are judged
# Repos whose manifests are checked for pins.
_PINNED_IN = frozenset({"functions", "polars-bio"})
_UPSTREAM = {"datafusion-bio-formats", "datafusion-bio-functions"}
_EXACT = re.compile(r"https://github\.com/biodatageeks/datafusion-bio-(?:formats|functions)(?:\.git)?/?")


@dataclass(frozen=True)
class OpenPull:
    repo: str
    number: int
    head: str
    author: str  # "<slug>[bot]" for an App
    reviews: Mapping[str, tuple[str, str]]  # login -> newest opinion, the commit it was given on
    manifests: Mapping[str, str]  # each Cargo.toml the PR changes -> its text at the head
    queue_commit: str | None  # the commit that the merge queue tests
    base: str = BASE  # the branch the PR goes into
    unreadable: str | None = None  # why the manifests could not be read; they decide nothing then
    reviews_cut: bool = False  # more reviewers than could be read
    # The pins are not judged: the manifests could not be read for a reason that is not the PR's
    # fault, there was no time for it, or the commits have the report already.
    pins_skipped: bool = False
    # Commit -> the App's finished checks on it, name -> conclusion or UNREAD: the head and the queue's commit.
    checks: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # `files` and `changedFiles` as GitHub lists them, for a PR whose manifests matter; see GitHub.read_pins.
    files: Mapping[str, Any] | None = field(default=None, repr=False, compare=False)
    branch: str | None = None  # None for a branch of a fork
    draft: bool = False
    labels: frozenset[str] = frozenset()  # on the PR now
    # When the head was pushed at the latest: the newest of its commit time, of a force push, and
    # of a run of a `pull_request` workflow on it (`GitHub.pushed_at`). None if not known.
    pushed: datetime | None = None
    # The newest `labeled` event of LABEL, as in LabelEvents: who, when. Read only for a PR that
    # has the label (loop.due_checks). `label_unread`: its events could not be read in this scan.
    labelled: tuple[str, datetime] | None = None
    label_unread: bool = False
    workflows: bool | None = False  # whether it changes a file under .github/; None if not known

    @property
    def commits(self) -> tuple[str, ...]:
        """The commits that need the checks."""
        return tuple(dict.fromkeys(c for c in (self.head, self.queue_commit) if c))


@dataclass(frozen=True)
class Report:
    repo: str
    commit: str
    name: str
    conclusion: Literal["success", "failure"]
    title: str


def conclusion(name: str, found: str, title: str | None) -> str:
    """What a check of the App says, as in `OpenPull.checks`."""
    unread = name == PINS_CHECK and found != "success" and (title or "").startswith(_CANNOT)
    return UNREAD if unread else found


def reading_order(pulls: Sequence[OpenPull], landing: Collection[tuple[str, int]]) -> list[OpenPull]:
    """The PRs whose manifests are to be read, the most urgent first: those of `landing` (repo and
    number), those without a report, and those whose report says that they could not be read. The
    files of a commit never change, so any other report stays."""

    def missing(p: OpenPull) -> set[str | None]:
        return {p.checks.get(c, {}).get(PINS_CHECK) for c in p.commits} & {None, UNREAD}

    due = [p for p in pulls if p.files is not None and p.base == BASE and missing(p)]
    return sorted(due, key=lambda p: ((p.repo, p.number) not in landing, None not in missing(p)))


def is_bump(p: OpenPull, bump: "Bump | None", config: Config) -> bool:
    """Whether this is the PR of the recorded bump, at the head that the pipeline recorded. Whether
    that commit is exactly the bump is another question, see `check_bump` in pulls.py."""
    from bugpipe.bump import BRANCH, REPO  # it imports this module

    return (
        bump is not None
        and bump.status in ("waiting", "queued")
        and not bump.stopping
        and (p.repo, p.author, p.branch, p.base) == (REPO, config.app, BRANCH, BASE)
        and (p.number, p.head) == (bump.pr, bump.head)
    )


def managed(p: OpenPull, config: Config) -> bool:
    # Maintainers can seed a proposal. Reserve the same-repo branch for the whole
    # life of that PR, including the time before an implementation set exists.
    return p.author == config.app or (
        p.repo == "polars-bio" and re.fullmatch(r"spec/polars-bio-[1-9][0-9]{0,9}", p.branch or "") is not None
    )


def _approval(
    p: OpenPull, sets: "Sequence[FixSet]", config: Config, bump: "Bump | None", exact: bool | None
) -> tuple[bool | None, str]:
    if managed(p, config):
        if is_bump(p, bump, config):
            if exact is None:
                return None, "The commit could not be checked in this scan"
            return exact, "Only the formats pins move to the release" if exact else "The commit is not exactly the bump"
        for s in sets:
            if s.status == "landing" and not s.stopping and s.prs.get(p.repo) == p.number and s.heads.get(p.repo) == p.head:
                return True, "The set is approved for landing"
        return False, "The set of this PR is not approved for landing"
    approvers = {a.lower() for a in config.approvers}
    own = p.author.lower() in approvers
    opinions = {login.lower(): v for login, v in p.reviews.items()}
    # A counting approval or a change request of an approver decides first; the label comes after.
    if not own:
        if p.reviews_cut:
            return False, "The reviews cannot be read completely"
        if any(opinions.get(a, ("", ""))[0] == "CHANGES_REQUESTED" for a in approvers):
            return False, "An approver asks for changes"
    # An approval with CODEX_REQUEST_TOKEN looks like one of this account, so none of its own counts.
    counting = [a for a in config.approvers if a.lower() != config.request_user.lower()]
    if not own and any(opinions.get(a.lower()) == ("APPROVED", p.head) for a in counting):
        return True, "An approver approved this commit"
    labelled = by_label(p, config)
    if labelled is not None:
        return labelled
    if own:
        return False, f"An approver's own PR is merged by an admin, by hand, or with the label {LABEL}"
    return False, _missing_approval(counting, config)


def by_label(p: OpenPull, config: Config) -> tuple[bool | None, str] | None:
    """What LABEL says on a PR that is not the pipeline's, None if it says nothing: the PR is a
    draft, has no such label, or the label was not added by an approver in person. It counts like
    an approval of the head if it was added after the head was pushed. Its newest `labeled` event
    decides, so somebody else adding it again takes it away.
    """
    if p.draft or LABEL not in p.labels or managed(p, config):
        return None
    if p.label_unread:
        return None, f"The events of {LABEL} could not be read in this scan"
    if p.labelled is None or p.labelled[0].lower() not in {a.lower() for a in config.approvers}:
        return None  # also an App, whose actor is "<login> via <app>" or "<slug>[bot]"
    if p.workflows is not False:
        why = "changes files under .github/" if p.workflows else "changes files that cannot all be listed"
        return False, f"The PR {why}, which the App may not merge: needs a merge by an admin"
    if p.pushed is None:
        return None, "When the newest commit was pushed could not be read in this scan"
    if p.labelled[1] <= p.pushed:
        return False, f"New commits came after {LABEL}: an approver must add the label again for this commit"
    return True, f"{p.labelled[0]} added {LABEL} after this commit"


def to_queue(p: OpenPull, config: Config) -> bool:
    """Whether the App puts this PR into the merge queue: it is not the pipeline's, it is green by
    LABEL, and it is not in the queue yet. A set's PRs and the bump have their own steps."""
    if managed(p, config) or p.base != BASE or p.queue_commit or p.draft:
        return False
    return _approval(p, (), config, None, False)[0] is True and (by_label(p, config) or (False,))[0] is True


def _missing_approval(counting: Sequence[str], config: Config) -> str:
    """What to do. The same with and without an approval that does not count, as a red report is not
    written again."""
    if len(counting) == len(config.approvers):
        return f"Needs an approval of this commit by {' or '.join(counting)}, or a merge by an admin"
    if not counting:
        return f"Needs a merge by an admin. An approval by {config.request_user} does not count"
    return (
        f"Needs an approval of this commit by {' or '.join(counting)}, or a merge by an admin. "
        f"One by {config.request_user} does not count"
    )


def _mentions(text: str) -> bool:
    return any(name in unquote(text).lower() for name in _UPSTREAM)


def _tables(node: Any, keys: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """Every table anywhere in a manifest, with the keys that lead to it."""
    found = []
    if isinstance(node, dict):
        found.append((keys, node))
        for k, v in node.items():
            found += _tables(v, (*keys, k))
    elif isinstance(node, list):
        for v in node:
            found += _tables(v, keys)
    return found


def _problems(path: str, text: str) -> list[str]:
    """What is wrong with the sources of the two upstream repos in a manifest, each named once."""
    try:
        tables = _tables(tomllib.loads(text))
    except tomllib.TOMLDecodeError:
        return [f"{path} is not valid TOML"]
    out: list[str] = []
    ours: set[str] = set()  # crates that come from the two repos
    for keys, t in tables:
        git = t.get("git")
        if not isinstance(git, str):
            continue
        if not re.search(r"\w", git):
            out.append(f"{path}: a git source that is not a URL")
            continue
        if not _mentions(git):
            continue
        if keys and keys[0] not in ("patch", "replace"):
            ours.add(str(t.get("package") or keys[-1]))
        if not (_EXACT.fullmatch(git) and "tag" in t and "rev" not in t and "branch" not in t):
            out.append(f"{path}: a source that mentions {git[:60]!r} is not pinned by a tag")
    for keys, t in tables:
        if keys[:1] == ("patch",) and len(keys) == 2 and _mentions(keys[1]):
            out.append(f"{path}: a [patch] for {keys[1][:60]!r}")
        if keys[:1] == ("replace",) and len(keys) == 1:
            for spec in t:
                if _mentions(spec):
                    out.append(f"{path}: a [replace] for {spec[:60]!r}")
        entries = {k: v for k, v in t.items() if isinstance(v, dict)}
        if (keys[:1] == ("patch",) and len(keys) == 2) or keys == ("replace",):
            for name, entry in entries.items():
                crate = str(entry.get("package") or name.split("#")[-1].split(":")[0])
                if crate in ours:
                    out.append(f"{path}: a patch or replacement for {crate}")
    return list(dict.fromkeys(out))


def _pins(p: OpenPull) -> tuple[bool | None, str]:
    """Green, red, or None when the pins of this PR are not known in this scan."""
    if p.unreadable:
        return False, _CANNOT + p.unreadable
    if p.pins_skipped:
        return None, "not read in this scan"
    bad: list[str] = []
    for path, text in sorted(p.manifests.items()):
        try:  # whatever a stranger's manifest holds, it must not end the scan
            bad += _problems(path, text)
        except Exception as e:
            bad.append(f"{path} cannot be read ({type(e).__name__})")
    return (False, "; ".join(bad)[:300]) if bad else (True, "No pin by rev or branch")


def wanted_reports(
    pulls: Sequence[OpenPull], sets: "Sequence[FixSet]", config: Config, bump: "Bump | None" = None,
    exact: bool | None = False,
) -> list[Report]:  # fmt: skip
    """Both checks, once for each commit: the head of each PR to master and its queue commit.

    A check belongs to a commit. If a PR of the pipeline's App has the commit, only its rule
    decides. Otherwise the approval is green if any PR with the commit is approved, and the pins
    are green only if those of all of them are.

    `exact`: whether the head of `bump` was found to be exactly the bump, None if that is not known
    in this scan. Such a commit gets no new approval report.
    """
    by_commit: dict[tuple[str, str], list[OpenPull]] = {}
    for p in pulls:
        if p.base == BASE:
            for commit in p.commits:
                by_commit.setdefault((p.repo, commit), []).append(p)
    out: list[Report] = []
    for (repo, commit), group in by_commit.items():
        ours = [p for p in group if managed(p, config)]
        judged = [_approval(p, sets, config, bump, exact) for p in ours or group]
        ok = all(g for g, _ in judged) if ours else any(g for g, _ in judged)
        why = next((w for g, w in judged if g == ok), judged[0][1])
        if ok or any(g is False for g, _ in judged):
            out.append(Report(repo, commit, APPROVAL_CHECK, "success" if ok else "failure", why))
        if repo in _PINNED_IN:
            pins = [_pins(p) for p in group]
            bad = [w for g, w in pins if g is False]
            if bad:
                out.append(Report(repo, commit, PINS_CHECK, "failure", bad[0]))
            elif all(g for g, _ in pins):  # a commit with a PR that is not known gets nothing new
                out.append(Report(repo, commit, PINS_CHECK, "success", pins[0][1]))
    return out


def due_reports(wanted: Sequence[Report], existing: Mapping[tuple[str, str, str], str]) -> list[Report]:
    """What is not yet there with the same conclusion; `existing` is (repo, commit, name) -> conclusion,
    as in `OpenPull.checks`."""
    return [r for r in wanted if existing.get((r.repo, r.commit, r.name)) != conclusion(r.name, r.conclusion, r.title)]


def required_checks(repo: str) -> tuple[str, ...]:
    """The checks of the App that a PR of this repo needs before it can be queued."""
    return (APPROVAL_CHECK, PINS_CHECK) if repo in _PINNED_IN else (APPROVAL_CHECK,)
