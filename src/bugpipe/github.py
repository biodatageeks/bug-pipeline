"""Access to GitHub. The only module that runs `gh`.

Text goes to `gh` through stdin as JSON, never on the command line, and no
shell is involved.
"""

import json
import os
import random
import re
import subprocess
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import sleep
from typing import Any
from urllib.parse import quote

from bugpipe.config import Config

PIPELINE_REPO = "biodatageeks/bug-pipeline"
WORKFLOW_LOGIN = "github-actions[bot]"  # who writes with the token of a workflow

# The labels the pipeline sets and removes. `pipeline:skip` is set by people only.
TRIAGE_LABELS = frozenset(
    {
        "confirmed",
        "needs-info",
        "fixed-on-master",
        "needs-human",
        "enhancement",
        "size:S",
        "size:M",
        "size:L",
        "size:XL",
        "repo:polars-bio",
        "repo:formats",
        "repo:functions",
    }
)

# With one of these, the pipeline starts no fix. It matters who removed them.
STOP_LABELS = frozenset({"needs-human", "fixed-on-master", "pipeline:skip"})

# Seconds between the tries of a call. Each is made up to half as long again, at random, so
# that runs that failed together do not come back together. At most 35 seconds in all.
PAUSES = (2, 6, 15)

# Takes the arguments after `gh` and the text for stdin.
Runner = Callable[[list[str], str | None], subprocess.CompletedProcess[str]]

_FIX_PRS = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          number
          state
          author { __typename }
          repository { nameWithOwner }
        }
      }
    }
  }
}
"""


# What scan and admit decide with comes from GraphQL only: it tells when an issue
# was transferred, its list of issues has no pull requests, and REST has other
# names for some bots ("Copilot" is "copilot-swe-agent" here).
_ISSUE_FIELDS = """
fragment fields on Issue {
  number
  title
  createdAt
  locked
  author { __typename login }
  labels(first: 100) { nodes { name } }
  timelineItems(last: 1, itemTypes: TRANSFERRED_EVENT) {
    nodes { ... on TransferredEvent { createdAt } }
  }
  labelEvents: timelineItems(last: 100, itemTypes: [LABELED_EVENT, UNLABELED_EVENT]) {
    pageInfo { hasPreviousPage }
    nodes {
      __typename
      ... on LabeledEvent { actor { __typename login } label { name } }
      ... on UnlabeledEvent { actor { __typename login } label { name } }
    }
  }
  closedByPullRequestsReferences(first: 20) {
    nodes { number state author { __typename } repository { nameWithOwner } }
  }
}
"""

_OPEN_ISSUES = (
    """
query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $endCursor, states: OPEN) {
      pageInfo { hasNextPage endCursor }
      nodes { ...fields }
    }
  }
}
"""
    + _ISSUE_FIELDS
)

_ONE_ISSUE = (
    """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) { ...fields }
  }
}
"""
    + _ISSUE_FIELDS
)

_COMMENT_TIMES = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      comments(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { createdAt author { __typename login } }
      }
    }
  }
}
"""


_LABEL_TIMES = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      timelineItems(last: 100, itemTypes: [LABELED_EVENT, UNLABELED_EVENT]) {
        nodes {
          ... on LabeledEvent { createdAt label { name } }
          ... on UnlabeledEvent { createdAt label { name } }
        }
      }
    }
  }
}
"""


# Whoever may write to a repository can edit what a bot wrote, and only GraphQL tells who did.
_WRITTEN = """
fragment written on Comment {
  createdAt
  author { __typename login }
  body
  lastEditedAt
  editor { __typename login }
}
"""

_PR_PART = (
    """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      commits(last: 1) { nodes { commit { oid committedDate } } }
      %s(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { %s }
      }
    }
  }
}
"""
    + _WRITTEN
)
_IN_THREAD = "fullDatabaseId ...written originalCommit { oid }"
# The newest first. Too dear for the comments in threads, which are a level deeper.
_VERSIONS = "userContentEdits(first: 100) { totalCount nodes { editedAt diff editor { __typename login } } }"
_PR_NODES = {
    "comments": f"fullDatabaseId ...written {_VERSIONS}",
    "reviews": f"fullDatabaseId ...written {_VERSIONS} commit {{ oid }} comments {{ totalCount }}",
    "reviewThreads": f"""
          id isResolved resolvedBy {{ __typename login }} path line originalLine
          comments(first: 100) {{ pageInfo {{ hasNextPage }} nodes {{ {_IN_THREAD} }} }}""",
}

_THREAD = (
    """
query($id: ID!, $endCursor: String) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { %s }
      }
    }
  }
}
"""
    % _IN_THREAD
    + _WRITTEN
)


class GhError(Exception):
    """A call to `gh` failed. The message never contains the request or the answer."""

    def __init__(
        self,
        exit_code: int,
        call: str,
        status: int | None = None,
        why: str = "no HTTP status",
        attempts: int = 1,
    ) -> None:
        why = f"HTTP {status}" if status else why
        tries = f" ({attempts} attempts)" if attempts > 1 else ""
        super().__init__(f"gh api failed with exit code {exit_code} ({why}): {call}{tries}")
        self.status = status


class WrongLogin(Exception):
    """Comments are posted by another account than the caller said."""


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    author: str
    body: str
    labels: frozenset[str]
    is_open: bool
    is_pull_request: bool
    is_moved: bool  # transferred: this is the issue at its new place, with other numbers
    is_locked: bool = False


@dataclass(frozen=True)
class OpenIssue:
    """What decides whether an open issue needs a triage or gets a fix."""

    repo: str  # short name, such as "formats"
    number: int
    author: str
    arrived: datetime  # when it was created, or transferred to this repository
    labels: frozenset[str]
    is_locked: bool = False
    # Label -> who set it last, and who removed it last, for labels that are gone. From the
    # newest 100 events. If there are older ones, a label of STOP_LABELS without an event
    # counts as removed by "ghost": nobody can tell whether it was there.
    labelled_by: Mapping[str, str] = field(default_factory=dict)
    removed_by: Mapping[str, str] = field(default_factory=dict)
    fix_prs: tuple[int, ...] = ()  # open fix PRs by people
    title: str = ""  # only to show it; decides nothing


@dataclass(frozen=True)
class Build:
    """A run of wheels.yml."""

    id: int  # of the run
    title: str  # says which commits it is for
    running: bool  # or waiting
    worked: bool
    started: datetime
    ended: datetime  # means nothing while it is running


@dataclass(frozen=True)
class Comment:
    id: int
    author: str
    body: str


@dataclass(frozen=True)
class Version:
    """The text of a comment as somebody left it."""

    at: datetime
    by: str
    body: str


@dataclass(frozen=True)
class PrComment:
    """A comment on a PR or on a line of it, or the text of a review."""

    id: int
    author: str  # a bot ends with [bot]
    body: str
    created: datetime
    edited: datetime | None = None  # the last time
    edited_by: str | None = None  # who edited it last, or None if nobody did
    # If it was edited: all versions, the oldest first. Empty if they cannot all be read, or
    # if it is in a thread.
    versions: tuple[Version, ...] = ()


@dataclass(frozen=True)
class PrReview:
    text: PrComment
    commit: str | None
    comments: int  # how many it has on lines. Those that were deleted do not count.


@dataclass(frozen=True)
class PrThread:
    """Comments on a line of a PR. There is always a first one."""

    commit: str | None  # what the first comment was written for; never changes
    path: str
    line: int | None
    resolved_by: str | None  # None if it is not resolved
    comments: tuple[PrComment, ...]
    id: str = ""  # GraphQL's id, to resolve it; empty for a finding without a thread


@dataclass(frozen=True)
class PrTalk:
    """All that was written on a PR."""

    head: str  # the newest commit
    # When that commit was made, so shortly before it was pushed. None if the list of commits
    # ends with another one.
    committed: datetime | None
    comments: tuple[PrComment, ...]
    reviews: tuple[PrReview, ...]
    threads: tuple[PrThread, ...]


@dataclass(frozen=True)
class LabelEvents:
    """Who set and removed each label of an issue or PR last, from all its events.

    A label set or removed through the App of `config.request_app` has the actor
    "<login> via <app>", which is never in `approvers`: that App acts as a maintainer, but
    whoever holds its token is not one. Such an event is not skipped, or an older event of
    the maintainer would count again.
    """

    labelled_by: Mapping[str, str]
    removed_by: Mapping[str, str]  # only labels that were removed last
    labelled_at: Mapping[str, datetime]  # when each label was set last


@dataclass(frozen=True)
class PullState:
    open: bool
    merged: bool
    head: str
    draft: bool
    node_id: str


@dataclass(frozen=True)
class CheckRun:
    id: int  # of a GitHub Actions job, the id of its check run
    name: str
    app: str  # the slug of the App that made it
    status: str  # queued, in_progress, completed, ...
    conclusion: str | None
    started: datetime | None
    suite: int = 0  # its check suite: one for each run of a workflow, a newer one has a higher id


@dataclass(frozen=True)
class WorkflowRun:
    id: int
    title: str
    created: datetime
    done: bool  # completed
    worked: bool  # completed with success


def run_gh(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run `gh`, which takes its token from the environment."""
    return subprocess.run(
        ["gh", *args], input=stdin or "", capture_output=True, encoding="utf-8"
    )


def run_gh_as(token: str) -> Runner:
    """A runner of `gh` that uses this token instead of the one of the environment.

    For the logs of jobs, which may have a byte that is no UTF-8: it is replaced, it must not fail a round.
    """

    def run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["gh", *args], input=stdin or "", capture_output=True, encoding="utf-8", errors="replace",
            env={**os.environ, "GH_TOKEN": token},
        )  # fmt: skip

    return run


def _call(
    runner: Runner, path: str, args: list[str], stdin: str | None = None, repeat: bool = False
) -> str:
    """Run `gh`, and again after a failure that can pass by itself.

    The first try may have worked although its answer is an error. So a POST, which would
    then be done twice, is tried once, unless `repeat` says that twice is the same as once.
    After a PUT with a SHA the second try gives 409, see `_update` in cli.py.
    """
    method = _method(args)
    pauses = PAUSES if repeat or method != "POST" else ()
    for attempt in range(1, len(pauses) + 2):
        result = runner(args, stdin)
        if result.returncode == 0:
            return result.stdout
        status = _status(result.stderr)
        # `gh api` writes "gh: " before an error that GitHub answered, which may have no status.
        # Without both, no answer arrived, or only a part of it. The exit code 4 is a missing token.
        answered = status or re.search(r"^gh: ", result.stderr, re.MULTILINE)
        offline = result.returncode == 1 and not answered
        # A rate limit (403, 429) lasts longer than the pauses.
        if not (offline or status and status >= 500) or attempt > len(pauses):
            break
        sleep(pauses[attempt - 1] * random.uniform(1, 1.5))
    why = "no HTTP status" + (", probably a network error" if offline else "")
    raise GhError(result.returncode, f"{method} {path}".strip(), status, why, attempt)


def _method(args: list[str]) -> str:
    """The HTTP method, or empty for a GraphQL query and a download, which only read.

    Whatever else does not name its method first counts as a POST, which is not repeated.
    """
    if args[1] == "--method":
        return args[2].upper()
    if args[:2] == ["run", "download"]:
        return ""
    if args[:2] == ["api", "graphql"]:
        text = "".join(a.removeprefix("query=") for a in args if a.startswith("query=")).lstrip()
        if text.startswith("query") and not re.search(r"\bmutation\b", text):
            return ""
    return "POST"


def _status(stderr: str) -> int | None:
    """The HTTP status in an error of `gh`.

    `gh api` ends with "<message> (HTTP 502)", or is only "gh: HTTP 502" when the answer is
    not JSON, as from a gateway. `gh run download` says "HTTP 502: <message>".
    """
    found = re.findall(r"\bHTTP ([0-9]{3})\b", stderr)
    return int(found[-1]) if found else None


def _run(
    runner: Runner, path: str, args: list[str], stdin: str | None = None, repeat: bool = False
) -> Any:
    answer = _call(runner, path, args, stdin, repeat)
    try:
        return json.loads(answer)
    except ValueError:
        call = f"{_method(args)} {path}".strip()
        raise GhError(0, call, why="the answer is not JSON") from None


def api(runner: Runner, method: str, path: str, payload: Any = None, repeat: bool = False) -> Any:
    """Call the REST API and return the decoded answer. For `repeat` see `_call`."""
    args = ["api", "--method", method, path]
    if payload is None:
        return _run(runner, path, args, repeat=repeat)
    return _run(runner, path, [*args, "--input", "-"], json.dumps(payload), repeat)


def start_triage(runner: Runner, repo: str, number: int) -> None:
    """Start the triage workflow for one issue. `repo` is a short name."""
    # The inputs of a workflow are strings.
    _start(runner, "triage.yml", {"repo": repo, "number": str(number), "dry_run": "false"})


def start_wheels(runner: Runner, commits: str) -> None:
    """Start a build of the wheels. The commits become a part of its title."""
    _start(runner, "wheels.yml", {"commits": commits})


def _start(runner: Runner, file: str, inputs: dict[str, str]) -> None:
    path = f"repos/{PIPELINE_REPO}/actions/workflows/{file}/dispatches"
    payload = json.dumps({"ref": "main", "inputs": inputs})
    # GitHub may answer with an empty text, which is not JSON.
    _call(runner, path, ["api", "--method", "POST", path, "--input", "-"], payload)


def enable_workflow(runner: Runner, file: str) -> None:
    """Enable a workflow of this repository, also when it is enabled already."""
    path = f"repos/{PIPELINE_REPO}/actions/workflows/{file}/enable"
    _call(runner, path, ["api", "--method", "PUT", path])


def finished_triages(runner: Runner, title: str, since: datetime) -> list[int]:
    """The ids of the finished runs of triage.yml with this title, the newest first."""
    runs = _runs(runner, "triage.yml", "status=completed", since)
    return [r["id"] for r in runs if r["display_title"] == title]


def wheel_builds(runner: Runner, since: datetime) -> list[Build]:
    """The runs of wheels.yml on main since that day, the newest first.

    Triage takes no wheels of other branches.
    """
    return [
        Build(
            id=r["id"],
            title=r["display_title"],
            running=r["status"] != "completed",
            worked=r["conclusion"] == "success",
            started=datetime.fromisoformat(r["run_started_at"]),
            ended=datetime.fromisoformat(r["updated_at"]),
        )
        for r in _runs(runner, "wheels.yml", "branch=main", since)
    ]


def _runs(runner: Runner, file: str, only: str, since: datetime) -> list[dict[str, Any]]:
    """The runs of a workflow since that day, the newest first.

    Only those that somebody with write access started: a pull request can bring its own
    copy of the workflow, and so a run with any title and any artifacts.
    """
    path = (
        f"repos/{PIPELINE_REPO}/actions/workflows/{file}/runs"
        f"?event=workflow_dispatch&{only}&created=%3E%3D{since:%Y-%m-%d}&per_page=100"
    )
    pages = _run(runner, path, ["api", "--method", "GET", path, "--paginate", "--slurp"])
    return [r for page in pages for r in page["workflow_runs"]]


def workflow_runs(runner: Runner, file: str, since: datetime) -> list[WorkflowRun]:
    """The runs of a workflow of this repository since that day, the newest first."""
    return [
        WorkflowRun(
            id=r["id"],
            title=r["display_title"],
            created=datetime.fromisoformat(r["created_at"]),
            done=r["status"] == "completed",
            worked=r["status"] == "completed" and r["conclusion"] == "success",
        )
        for r in _runs(runner, file, "exclude_pull_requests=true", since)
    ]


def start_workflow(runner: Runner, file: str, inputs: dict[str, str]) -> None:
    """Start a workflow of this repository on main."""
    _start(runner, file, inputs)


def artifact_names(runner: Runner, run: int) -> set[str]:
    """The artifacts of a run that can still be downloaded."""
    path = f"repos/{PIPELINE_REPO}/actions/runs/{run:d}/artifacts?per_page=100"
    return {a["name"] for a in api(runner, "GET", path)["artifacts"] if not a["expired"]}


def download_artifact(runner: Runner, run: int, name: str, folder: Path) -> None:
    """Put the files of an artifact into the folder. Links are removed: nobody may follow them."""
    args = ["--repo", PIPELINE_REPO, "--name", name, "--dir", str(folder)]
    _call(runner, f"artifact {name}", ["run", "download", f"{run:d}", *args])
    for file in list(folder.rglob("*")):
        if file.is_symlink():
            file.unlink()


def find_alert(runner: Runner, marker: str) -> int | None:
    """The number of the open issue in this repository with the marker.

    Only one that a workflow of this repository opened counts: anybody can write the marker.
    """
    listed = f"repos/{PIPELINE_REPO}/issues?state=open&per_page=100"
    for page in _run(runner, listed, ["api", "--method", "GET", listed, "--paginate", "--slurp"]):
        for i in page:
            if _login(i["user"]) == WORKFLOW_LOGIN and (i["body"] or "").startswith(marker):
                return i["number"]
    return None


def open_alert(runner: Runner, marker: str, title: str, body: str) -> bool:
    """Open an issue in this repository, unless the last one with the marker is still open."""
    if find_alert(runner, marker) is not None:
        return False
    api(runner, "POST", f"repos/{PIPELINE_REPO}/issues", {"title": title, "body": body})
    return True


def _login(user: dict[str, Any] | None) -> str:
    # GitHub shows content of deleted accounts as written by "ghost".
    return user["login"] if user else "ghost"


def _actor(node: dict[str, Any] | None) -> str:
    """The name of an author in GraphQL. A person may have the same login as a bot."""
    return _login(node) + ("[bot]" if node and node["__typename"] == "Bot" else "")


def _fix_prs(nodes: list[dict[str, Any] | None], repo: str) -> list[int]:
    """The open ones by people in this repository, of the PRs that would close an issue."""
    return [
        pr["number"]
        for pr in nodes
        if pr  # null when the token may not see it
        and pr["state"] == "OPEN"
        and pr["repository"]["nameWithOwner"].lower() == repo.lower()
        and pr["author"]
        and pr["author"]["__typename"] == "User"
    ]


def _label_actors(
    events: dict[str, Any], labels: frozenset[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """`labelled_by` and `removed_by` of an OpenIssue."""
    by: dict[str, dict[str, str]] = {"LabeledEvent": {}, "UnlabeledEvent": {}}
    for e in events["nodes"]:  # the oldest first, so the last one of each label stays
        by[e["__typename"]][e["label"]["name"]] = _actor(e["actor"])
    labelled, removed = by["LabeledEvent"], by["UnlabeledEvent"]
    if events["pageInfo"]["hasPreviousPage"]:
        removed = dict.fromkeys(STOP_LABELS - labelled.keys(), _login(None)) | removed
    return labelled, {name: who for name, who in removed.items() if name not in labels}


def _open_issue(repo: str, full_name: str, node: dict[str, Any]) -> OpenIssue:
    # A transferred issue keeps the time when it was created in the old repository.
    transfers = node["timelineItems"]["nodes"]
    arrived = transfers[0]["createdAt"] if transfers else node["createdAt"]
    labels = frozenset(label["name"] for label in node["labels"]["nodes"])
    labelled_by, removed_by = _label_actors(node["labelEvents"], labels)
    return OpenIssue(
        repo=repo,
        number=node["number"],
        author=_actor(node["author"]),
        arrived=datetime.fromisoformat(arrived),
        labels=labels,
        is_locked=node["locked"],
        labelled_by=labelled_by,
        removed_by=removed_by,
        fix_prs=tuple(_fix_prs(node["closedByPullRequestsReferences"]["nodes"], full_name)),
        title=node["title"],
    )


def _written(node: dict[str, Any]) -> PrComment:
    edited = node["lastEditedAt"]
    return PrComment(
        id=int(node["fullDatabaseId"]),
        author=_actor(node["author"]),
        body=node["body"] or "",
        created=datetime.fromisoformat(node["createdAt"]),
        edited=datetime.fromisoformat(edited) if edited else None,
        edited_by=_actor(node["editor"]) if edited or node["editor"] else None,
        versions=_versions(node.get("userContentEdits")),
    )


def _versions(edits: dict[str, Any] | None) -> tuple[Version, ...]:
    """Nothing if one is missing: there are more than 100, or somebody deleted it."""
    nodes = edits["nodes"] if edits else []
    if not nodes or edits["totalCount"] != len(nodes) or any(e["diff"] is None for e in nodes):
        return ()
    return tuple(
        Version(datetime.fromisoformat(e["editedAt"]), _actor(e["editor"]), e["diff"])
        for e in reversed(nodes)
    )


class GitHub:
    """Issues and pull requests of the repositories in the settings.

    `login` is the account that posts comments, for a GitHub App
    "<app-slug>[bot]". Only the methods about its own comments need it.
    """

    def __init__(
        self, config: Config, login: str | None = None, runner: Runner = run_gh, log_runner: Runner | None = None
    ) -> None:
        self._repos = config.repos
        self._login = login
        self._runner = runner
        # Job logs need the permission Actions on the repo of the job: the runner of this token.
        self._log_runner = log_runner or runner

    def _full_name(self, repo: str) -> str:
        try:
            return self._repos[repo]
        except KeyError:
            raise ValueError(f"unknown repo {repo!r}") from None

    def newest_commit(self, repo: str) -> str:
        """The commit that wheels.yml builds: master of polars-bio, else the default branch."""
        branch = "master" if repo == "polars-bio" else "HEAD"
        return api(self._runner, "GET", f"repos/{self._full_name(repo)}/commits/{branch}")["sha"]

    def issue(self, repo: str, n: int) -> Issue:
        path = f"repos/{self._full_name(repo)}"
        data = api(self._runner, "GET", f"{path}/issues/{n:d}")
        # GitHub redirects the read of a transferred issue to its new place.
        same_repo = data["repository_url"].lower().endswith(f"/{path}".lower())
        return Issue(
            number=data["number"],
            title=data["title"],
            author=_login(data["user"]),
            body=data["body"] or "",
            labels=frozenset(label["name"] for label in data["labels"]),
            is_open=data["state"] == "open",
            is_pull_request="pull_request" in data,
            is_moved=not same_repo or data["number"] != n,
            is_locked=data["locked"],
        )

    def _graphql(
        self, query: str, repo: str, n: int | None = None, paginate: bool = True
    ) -> Any:
        owner, name = self._full_name(repo).split("/")
        args = ["api", "graphql", *(["--paginate", "--slurp"] if paginate else [])]
        args += ["-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
        if n is not None:
            args += ["-F", f"number={n:d}"]
        return _run(self._runner, "graphql", args)

    def open_issues(self, repo: str) -> list[OpenIssue]:
        return [
            _open_issue(repo, self._full_name(repo), node)
            for page in self._graphql(_OPEN_ISSUES, repo)
            for node in page["data"]["repository"]["issues"]["nodes"]
        ]

    def open_issue(self, repo: str, n: int) -> OpenIssue:
        """One issue of that list. The caller knows that it is open and was not moved away."""
        answer = self._graphql(_ONE_ISSUE, repo, n, paginate=False)
        return _open_issue(repo, self._full_name(repo), answer["data"]["repository"]["issue"])

    def last_reply(self, issue: OpenIssue) -> datetime | None:
        """When the reporter wrote the newest comment on the issue."""
        times = [
            datetime.fromisoformat(c["createdAt"])
            for page in self._graphql(_COMMENT_TIMES, issue.repo, issue.number)
            for c in page["data"]["repository"]["issue"]["comments"]["nodes"]
            if _actor(c["author"]) == issue.author
        ]
        return max(times, default=None)

    def had_label(self, repo: str, n: int, label: str, since: datetime) -> bool:
        """Whether the label was added or removed after this time.

        So it was there for a while, also if it is gone now or is older than that time.
        """
        answer = self._graphql(_LABEL_TIMES, repo, n, paginate=False)
        return any(
            e["label"]["name"] == label and datetime.fromisoformat(e["createdAt"]) > since
            for e in answer["data"]["repository"]["issue"]["timelineItems"]["nodes"]
        )

    def comments(self, repo: str, n: int) -> list[Comment]:
        path = f"repos/{self._full_name(repo)}/issues/{n:d}/comments?per_page=100"
        args = ["api", "--method", "GET", path, "--paginate", "--slurp"]
        return [
            Comment(c["id"], _login(c["user"]), c["body"] or "")
            for page in _run(self._runner, path, args)
            for c in page
        ]

    def pr_talk(self, repo: str, n: int) -> PrTalk:
        """All comments, reviews and threads of a PR, with who edited and resolved them.

        The threads are read last. Codex writes its findings before it says in a comment that
        it has finished, so the findings of a finished review are always among them.
        """
        comments = self._pr_part(repo, n, "comments")[1]
        reviews = self._pr_part(repo, n, "reviews")[1]
        pr, threads = self._pr_part(repo, n, "reviewThreads")
        (last,) = (node["commit"] for node in pr["commits"]["nodes"])
        fits = last["oid"] == pr["headRefOid"]
        return PrTalk(
            head=pr["headRefOid"],
            committed=datetime.fromisoformat(last["committedDate"]) if fits else None,
            comments=tuple(_written(c) for c in comments),
            reviews=tuple(
                PrReview(_written(r), (r["commit"] or {}).get("oid"), r["comments"]["totalCount"])
                for r in reviews
            ),
            threads=tuple(self._thread(t) for t in threads if t["comments"]["nodes"]),
        )

    def _pr_part(self, repo: str, n: int, part: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The PR with its newest commit, and all comments, reviews or threads."""
        pages = self._graphql(_PR_PART % (part, _PR_NODES[part]), repo, n)
        prs = [page["data"]["repository"]["pullRequest"] for page in pages]
        return prs[-1], [node for pr in prs for node in pr[part]["nodes"]]

    def _thread(self, node: dict[str, Any]) -> PrThread:
        comments = node["comments"]["nodes"]
        if node["comments"]["pageInfo"]["hasNextPage"]:
            args = ["api", "graphql", "--paginate", "--slurp", "-f", f"query={_THREAD}"]
            pages = _run(self._runner, "graphql", [*args, "-f", f"id={node['id']}"])
            comments = [c for p in pages for c in p["data"]["node"]["comments"]["nodes"]]
        return PrThread(
            commit=(comments[0]["originalCommit"] or {}).get("oid"),
            path=node["path"],
            line=node["line"] or node["originalLine"],
            resolved_by=_actor(node["resolvedBy"]) if node["isResolved"] else None,
            comments=tuple(_written(c) for c in comments),
            id=node["id"],
        )

    def open_fix_prs(self, repo: str, n: int) -> list[int]:
        """Open pull requests by people, in the same repository, that would close the issue."""
        return [
            number
            for page in self._graphql(_FIX_PRS, repo, n)
            for number in _fix_prs(
                page["data"]["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"],
                self._full_name(repo),
            )
        ]

    def label_events(self, repo: str, n: int) -> LabelEvents:
        """All label events of an issue or PR, from REST, which names the App behind each.

        GraphQL does not: there a label set with CODEX_REQUEST_TOKEN looks like one of the
        maintainer. An event through any App counts as "<login> via <app>", so never as a
        person's decision; only an App acting as its own bot keeps its login. Raises GhError
        if they cannot be read; then no label may count.
        """
        path = f"repos/{self._full_name(repo)}/issues/{n:d}/events?per_page=100"
        pages = _run(self._runner, path, ["api", "--method", "GET", path, "--paginate", "--slurp"])
        labelled: dict[str, str] = {}
        removed: dict[str, str] = {}
        at: dict[str, datetime] = {}
        events = [e for page in pages for e in page if e.get("event") in ("labeled", "unlabeled")]
        for e in sorted(events, key=lambda e: e["created_at"]):  # the last one of each label stays
            name = e["label"]["name"]
            who = _login(e["actor"])
            via = (e.get("performed_via_github_app") or {}).get("slug")
            if via and who != f"{via}[bot]":
                who = f"{who} via {via}"
            if e["event"] == "labeled":
                labelled[name] = who
                at[name] = datetime.fromisoformat(e["created_at"])
                removed.pop(name, None)
            else:
                removed[name] = who
        return LabelEvents(labelled, removed, at)

    def pull(self, repo: str, n: int) -> PullState:
        data = api(self._runner, "GET", f"repos/{self._full_name(repo)}/pulls/{n:d}")
        return PullState(
            open=data["state"] == "open",
            merged=bool(data.get("merged")),
            head=data["head"]["sha"],
            draft=bool(data.get("draft")),
            node_id=data["node_id"],
        )

    def check_runs(self, repo: str, commit: str) -> list[CheckRun]:
        path = f"repos/{self._full_name(repo)}/commits/{commit}/check-runs?per_page=100"
        pages = _run(self._runner, path, ["api", "--method", "GET", path, "--paginate", "--slurp"])
        return [
            CheckRun(
                id=c["id"],
                name=c["name"],
                app=(c.get("app") or {}).get("slug") or "",
                status=c["status"],
                conclusion=c.get("conclusion"),
                started=datetime.fromisoformat(c["started_at"]) if c.get("started_at") else None,
                suite=(c.get("check_suite") or {}).get("id") or 0,
            )
            for page in pages
            for c in page["check_runs"]
        ]

    def job_log(self, repo: str, job_id: int) -> str:
        """The log of a job of GitHub Actions as text. Raises GhError, also when the log expired."""
        path = f"repos/{self._full_name(repo)}/actions/jobs/{job_id:d}/logs"
        # Every log has colours, and `gh` refuses to print escape sequences without the flag.
        return _call(self._log_runner, path, ["api", "--method", "GET", "--allow-escape-sequences", path])

    def commit_time(self, repo: str, commit: str) -> datetime:
        """When the commit was made, as its committer says."""
        data = api(self._runner, "GET", f"repos/{self._full_name(repo)}/commits/{commit}")
        return datetime.fromisoformat(data["commit"]["committer"]["date"])

    def add_labels(self, repo: str, n: int, labels: Collection[str]) -> None:
        """Add labels to an issue or PR. Unlike set_labels, any label."""
        path = f"repos/{self._full_name(repo)}/issues/{n:d}/labels"
        api(self._runner, "POST", path, {"labels": sorted(labels)}, repeat=True)

    def remove_label(self, repo: str, n: int, label: str) -> None:
        """Remove a label from an issue or PR. Fine if it is not there."""
        path = f"repos/{self._full_name(repo)}/issues/{n:d}/labels/{quote(label, safe='')}"
        try:
            api(self._runner, "DELETE", path)
        except GhError as e:
            if e.status != 404:
                raise

    def branch_head(self, repo: str, name: str) -> str | None:
        """The commit of a branch, or None if there is no such branch."""
        path = f"repos/{self._full_name(repo)}/git/ref/heads/{quote(name, safe='/')}"
        try:
            return str(api(self._runner, "GET", path)["object"]["sha"])
        except GhError as e:
            if e.status != 404:
                raise
            return None

    def delete_branch(self, repo: str, name: str) -> None:
        """Delete a branch. Fine if it is gone: a second try finds it so."""
        path = f"repos/{self._full_name(repo)}/git/refs/heads/{quote(name, safe='/')}"
        try:
            _call(self._runner, path, ["api", "--method", "DELETE", path])
        except GhError as e:
            if e.status not in (404, 422):
                raise

    def resolve_thread(self, node_id: str) -> None:
        """Resolve a thread of comments on the lines of a PR."""
        query = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"
        _run(self._runner, "graphql", ["api", "graphql", "-f", f"query={query}", "-f", f"id={node_id}"])

    def set_draft(self, node_id: str, draft: bool) -> None:
        """Turn a PR into a draft, or mark it as ready for review."""
        name = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
        query = f"mutation($id: ID!) {{ {name}(input: {{pullRequestId: $id}}) {{ clientMutationId }} }}"
        _run(self._runner, "graphql", ["api", "graphql", "-f", f"query={query}", "-f", f"id={node_id}"])

    def set_labels(
        self, repo: str, n: int, add: Collection[str], remove: Collection[str]
    ) -> None:
        """Add and remove triage labels. All other labels are refused."""
        add, remove = set(add), set(remove)
        refused = (add | remove) - TRIAGE_LABELS
        if refused:
            raise ValueError(f"not a triage label: {sorted(refused)}")
        if add & remove:
            raise ValueError(f"label both added and removed: {sorted(add & remove)}")
        path = f"repos/{self._full_name(repo)}/issues/{n:d}/labels"
        if add:
            api(self._runner, "POST", path, {"labels": sorted(add)}, repeat=True)
        for label in sorted(remove):
            try:
                api(self._runner, "DELETE", f"{path}/{quote(label, safe='')}")
            except GhError as e:
                # 404 can mean that the label is not set, which is fine, also after a first
                # try that worked.
                if e.status != 404 or label in self.issue(repo, n).labels:
                    raise

    def _posting_login(self) -> str:
        if not self._login:
            raise ValueError("this needs the login of the posting account")
        return self._login

    def is_own(self, comment: Comment, marker: str) -> bool:
        """Whether this account posted the comment and it starts with the marker.

        Anyone can write a comment with the marker, so the author must match too.
        """
        return comment.author == self._posting_login() and comment.body.startswith(marker)

    def comment_url(self, repo: str, n: int, id: int) -> str:
        return f"https://github.com/{self._full_name(repo)}/issues/{n:d}#issuecomment-{id:d}"

    def post_comment(self, repo: str, n: int, marker: str, body: str) -> str:
        """Post a new comment and return its address.

        Never tried again: after an error the comment may be there, and the next triage
        or a new start of the failed job finds it and edits it.
        """
        login = self._check_comment(marker, body)
        path = f"repos/{self._full_name(repo)}/issues/{n:d}/comments"
        posted = api(self._runner, "POST", path, {"body": body})
        author = _login(posted["user"])
        if author != login:
            # The comment would not be found again, and every run would add one more.
            raise WrongLogin(f"the comment was posted by {author}, but the login given is {login}")
        return self.comment_url(repo, n, posted["id"])

    def edit_comment(self, repo: str, id: int, marker: str, body: str) -> None:
        """Replace the text of a comment that this account posted."""
        self._check_comment(marker, body)
        path = f"repos/{self._full_name(repo)}/issues/comments/{id:d}"
        api(self._runner, "PATCH", path, {"body": body})

    def _check_comment(self, marker: str, body: str) -> str:
        login = self._posting_login()
        if not marker or not body.startswith(marker):
            raise ValueError("the comment must start with the marker")
        return login
