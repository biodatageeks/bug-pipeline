"""Only an approved proposal may become a feature set on its original PR."""

import base64
import re
from dataclasses import dataclass, replace
from datetime import datetime

from bugpipe.codex import read_codex
from bugpipe.config import Config
from bugpipe.github import GitHub, LabelEvents, OpenIssue, Runner, api
from bugpipe.sets import may_start

REPO = "polars-bio"
SPEC = "approved:spec"
BUILD = "approved:implementation"
CHANGE = re.compile(r"(?:add|update|remove|refactor)-[a-z0-9]+(?:-[a-z0-9]+)*")
DELTA = re.compile(r"specs/[a-z][a-z0-9]*(?:-[a-z0-9]+)*/spec\.md")


def branch(number: int) -> str:
    return f"spec/{REPO}-{number:d}"


def approved(issue: OpenIssue, events: LabelEvents, config: Config) -> datetime | None:
    """The form can set enhancement as the reporter. Only a trusted size and personal approval count."""
    checked = replace(issue, labelled_by=events.labelled_by, removed_by=events.removed_by)
    sizes = {x for x in issue.labels if x.startswith("size:")}
    if (issue.repo != REPO or sizes not in ({"size:L"}, {"size:XL"}) or "confirmed" in issue.labels
            or not may_start(checked, config)):
        return None
    size = next(iter(sizes))
    if events.labelled_by.get(size) not in {*config.approvers, config.app}:
        return None
    for label in {SPEC, "enhancement", size}:
        if label not in issue.labels or label in events.removed_by:
            return None
    if events.labelled_by.get(SPEC) not in config.approvers:
        return None
    return events.labelled_at.get(SPEC)


def allowed(change: str, paths: set[str]) -> bool:
    return (
        len(change) <= 80 and CHANGE.fullmatch(change) is not None
        and {"proposal.md", "tasks.md"} <= paths and len(paths) <= 12
        and any(DELTA.fullmatch(p) for p in paths)
        and all(len(p) <= 120 and (p in {"proposal.md", "tasks.md", "design.md"} or DELTA.fullmatch(p))
                for p in paths)
    )


@dataclass(frozen=True)
class Proposal:
    number: int
    head: str
    change: str
    files: dict[str, str]  # added paths relative to the change, and their blob ids
    commits: int


class Proposals:
    def __init__(self, config: Config, runner: Runner):
        self.config = config
        self.runner = runner
        self.hub = GitHub(config, config.app, runner=runner)
        self.repo = config.repos[REPO]

    def call(self, method, path, data=None):
        return api(self.runner, method, f"repos/{self.repo}/{path}", data)

    def files_at(self, commit: str, change: str) -> dict[str, str]:
        tree = self.call("GET", f"git/trees/{commit}?recursive=1")
        if tree["truncated"]:
            raise ValueError("incomplete tree")
        prefix = f"openspec/changes/{change}/"
        files = {}
        for entry in tree["tree"]:
            path = entry["path"]
            if entry["type"] == "tree":
                continue
            if prefix.startswith(path + "/"):
                raise ValueError("not a directory")
            if path.startswith(prefix):
                if entry["mode"] != "100644" or entry["size"] > 64000:
                    raise ValueError("not an ordinary proposal file")
                files[path.removeprefix(prefix)] = entry["sha"]
        return files

    def find(self, number: int) -> Proposal | None:
        """One same-repository PR ever, including closed ones. Allow maintainer-written initial drafts."""
        name = branch(number)
        owner = self.repo.split("/")[0]
        rows = self.call("GET", f"pulls?state=all&head={owner}:{name}&per_page=2")
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("ambiguous proposal")
        n = rows[0]["number"]
        pr = self.call("GET", f"pulls/{n:d}")
        if (pr["base"]["ref"] != "master" or pr["head"]["ref"] != name or pr["draft"]
                or pr["head"]["repo"]["full_name"] != self.repo
                or pr["user"]["login"] not in {*self.config.approvers, self.config.app}
                or pr["state"] != "open"
                or pr["changed_files"] > 12):
            raise ValueError("untrusted, draft or closed proposal")
        head = pr["head"]["sha"]
        files = self.call("GET", f"pulls/{n:d}/files")
        if not files or len(files) != pr["changed_files"] or any(f["status"] != "added" for f in files):
            raise ValueError("expected only added files")
        match = re.match(r"openspec/changes/([^/]+)/", files[0]["filename"])
        if not match:
            raise ValueError("outside openspec/changes")
        prefix, change = match[0], match[1]
        blobs = {f["filename"].removeprefix(prefix): f["sha"] for f in files}
        if (not all(f["filename"].startswith(prefix) for f in files)
                or not allowed(change, set(blobs)) or self.files_at(head, change) != blobs):
            raise ValueError("expected one new OpenSpec change")
        return Proposal(n, head, change, blobs, pr["commits"])

    def clean(self, pr: Proposal, now: datetime) -> bool:
        review = read_codex(self.hub.pr_talk(REPO, pr.number), REPO, pr.head, self.config, now)
        return review.status == "done" and not review.findings

    def implementation(self, issue: OpenIssue, now: datetime) -> Proposal | None:
        """Only a personal approval on the same open PR after its last push can start a set."""
        spec_at = approved(issue, self.hub.label_events(REPO, issue.number), self.config)
        if not spec_at:
            return None
        name = branch(issue.number)
        pulls = [p for p in self.hub.open_pulls(REPO) if p.branch == name]
        if len(pulls) != 1 or BUILD not in pulls[0].labels:
            return None
        pull = pulls[0]
        events = self.hub.label_events(REPO, pull.number)
        when = events.labelled_at.get(BUILD)
        if (events.labelled_by.get(BUILD) not in self.config.approvers or BUILD in events.removed_by
                or not when or when <= spec_at or pull.queue_commit or "approved:merge" in pull.labels):
            return None
        pushed = self.hub.pushed_at(pull)
        if not pushed or when <= pushed:
            return None
        pr = self.find(issue.number)
        if not pr or (pr.number, pr.head) != (pull.number, pull.head) or not self.clean(pr, now):
            return None
        return pr

    def contract(self, head: str, change: str) -> dict[str, list[str]]:
        files = self.files_at(head, change)
        if not allowed(change, set(files)):
            raise ValueError("invalid proposal")
        result = {}
        for path, sha in files.items():
            blob = self.call("GET", f"git/blobs/{sha}")
            result[path] = base64.b64decode(blob["content"]).decode().splitlines()
        return result
