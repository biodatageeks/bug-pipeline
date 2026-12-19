"""Branches, commits and pull requests of a set of fixes.

This runs in the job with the PR App's key. Nothing here runs, builds or imports code of a
fix: git works on objects only, never checks out a tree, and runs without hooks, filters,
attribute drivers or settings of the machine. Manifests and lockfiles are read as text.

A round is published in stages, because a repo that pins another one needs a Cargo.lock for
the new head of that one, and cargo must not run here (scripts/lock_pins.sh does it, in a job
without secrets). Each stage calls `publish_set` with the lockfiles it has. It pushes in the
order formats, functions, polars-bio, and raises NeedsLock at the first repo whose lockfile is
missing. A repeated call finds the commits it pushed before, by their parent, their content
and their trailers, and pushes nothing twice.

A run may push and then end without its record, so the set does not know its commits. Those
commits are the App's, with the trailers of the set: the next push adopts them, and pushes on
top of them. Any other commit on the branch stops the round with HeadMoved.

Command line, for the job with the key:

    python -m bugpipe.pulls push --set set.json --answer fix.json --patches <dir> \\
        [--locks <dir>] [--findings findings.json] --record heads.json --login <app> --work <dir>

Writes `lock=<repo>` (the next lockfile, empty when the round is published) to the step
outputs, `moved=<repo>` before it fails on somebody else's commit, and heads.json after
every push: keep it as an artifact.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, get_args
from urllib.parse import quote

from bugpipe.codex import Answer, answer_marker
from bugpipe.comment import DISCLAIMER
from bugpipe.config import Config, load_config
from bugpipe.fix_answer import FixAnswer, free_text, parse_fix, render_pr_body
from bugpipe.github import GhError, GitHub, Runner, WrongLogin, _run, api, run_gh
from bugpipe.patch import InvalidPatch, check_patch
from bugpipe.cargo_graph import _CRATE_PREFIX
from bugpipe.repin import _PIN, REPOS, _dependency_lines, repin
from bugpipe.proof import patch_digest
from bugpipe.reviews import Finding
from bugpipe.sets import FixSet, branch, comment_key, from_json
from bugpipe.verdict import InvalidAnswer

ORDER = ("formats", "functions", "polars-bio")  # the order in which the PRs merge
# The repos that each one pins.
_PINS = {"formats": (), "functions": ("formats",), "polars-bio": ("formats", "functions")}
CONFIG_FILE = Path(__file__).resolve().parents[2] / "config" / "pipeline.toml"

PR_MARKER = "<!-- bug-pipeline:pr -->"
SET_TRAILER = "Bug-pipeline-set"
ROUND_TRAILER = "Bug-pipeline-round"
_COMMIT = re.compile(r"[0-9a-f]{40}")
# The most commits of the pipeline that a branch may have above the set's record. A run pushes
# one to a repo, and after FAILURES_TO_GIVE_UP runs that failed, a person decides.
_UNRECORDED = 10

# Characters of Claude's texts.
REASON_BUDGET = 3_000

# Git never runs a program that the repository or the machine names.
_GIT_OPTIONS = (
    "core.hooksPath=/dev/null", "core.fsmonitor=false", "core.attributesFile=/dev/null",
    "core.autocrlf=false", "core.quotePath=true", "gc.auto=0", "maintenance.auto=false",
    "fetch.recurseSubmodules=false", "filter.lfs.smudge=", "filter.lfs.clean=",
    "filter.lfs.process=", "filter.lfs.required=false",
)  # fmt: skip

_TO_DRAFT = """
mutation($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { isDraft } }
}
"""


class HeadMoved(Exception):
    """Somebody else pushed to a branch of the set, or made it. Nothing was pushed after that."""

    def __init__(self, repo: str, found: str | None) -> None:
        self.repo = repo
        self.found = found
        what = "somebody else pushed to" if found else "somebody else deleted"
        super().__init__(f"{what} the branch of the set in {repo}")


class NeedsLock(Exception):
    """The next repo pins the heads in `pins`, and its lockfile is missing.

    `done` is the set with what was pushed so far.
    """

    def __init__(self, repo: str, pins: Mapping[str, str], done: FixSet) -> None:
        self.repo = repo
        self.pins = dict(pins)
        self.done = done
        super().__init__(f"{repo} needs its Cargo.lock for the new pins")


class InvalidLock(InvalidPatch):
    """The patch of the job that ran cargo was refused. The message has no text of it."""


class PublishError(Exception):
    """The set cannot be published as it is. The message is safe to print."""


class GitError(Exception):
    """A call to git failed. The message holds nothing that git or a remote said."""


@dataclass(frozen=True)
class _Commit:
    tree: str
    parents: tuple[str, ...]
    message: str
    author: tuple[str, str] = ("", "")  # name and e-mail
    committer: tuple[str, str] = ("", "")


class _Git:
    """A repository of objects, in a folder of the job. Its work tree stays empty."""

    def __init__(self, folder: Path, url: str, token: str | None) -> None:
        self.folder = folder
        self.url = url
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1",
        }  # fmt: skip
        if sys.platform == "linux":  # as in take_patch.sh
            env["PATH"] = "/usr/bin:/bin"
        if token and url.startswith("https://github.com/"):
            # In the environment of git only, never on a command line or in a file.
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
            }
        self._env = env
        if not (folder / ".git").is_dir():
            folder.mkdir(parents=True, exist_ok=True)
            self._git("init", "--quiet", "--template=", str(folder))
        git_dir = folder / ".git"
        self._env = env | {"GIT_DIR": str(git_dir), "GIT_INDEX_FILE": str(git_dir / "pipeline-index")}

    def _git(
        self, *args: str, stdin: bytes = b"", env: Mapping[str, str] | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        command = ["git", *(x for o in _GIT_OPTIONS for x in ("-c", o)), *args]
        done = subprocess.run(
            command, input=stdin, capture_output=True, env=self._env | dict(env or {}), cwd=self.folder
        )
        if check and done.returncode:
            raise GitError(f"git {args[0]} failed")
        return done

    def _out(self, *args: str, **kw: Any) -> str:
        return self._git(*args, **kw).stdout.decode().strip()

    def remote_head(self, name: str) -> str | None:
        ref = f"refs/heads/{name}"
        for line in self._out("ls-remote", "--heads", self.url, ref).splitlines():
            sha, _, found = line.partition("\t")
            if found == ref and _COMMIT.fullmatch(sha):
                return sha
        return None

    def fetch(self, *commits: str | None) -> None:
        wanted = [c for c in dict.fromkeys(commits) if c and not self.has(c)]
        if wanted:
            self._git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--depth=1", self.url, *wanted)

    def has(self, commit: str) -> bool:
        return self._git("cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode == 0

    def set_start(self, commit: str) -> None:
        """HEAD is the starting point, as check_patch wants it."""
        self._git("update-ref", "HEAD", commit)

    def commit_of(self, sha: str) -> _Commit:
        raw = self._git("cat-file", "commit", sha).stdout.decode("utf-8", "replace")
        header, _, message = raw.partition("\n\n")
        fields = [line.split(" ", 1) for line in header.splitlines() if " " in line]
        tree = next(value for key, value in fields if key == "tree")
        who = {key: _person(value) for key, value in fields if key in ("author", "committer")}
        return _Commit(
            tree, tuple(value for key, value in fields if key == "parent"), message,
            who.get("author", ("", "")), who.get("committer", ("", "")),
        )  # fmt: skip

    def build(self, start: str, patches: Sequence[bytes], refused: type[InvalidPatch] = InvalidPatch) -> str:
        """The tree of `start` with the patches."""
        self._git("read-tree", start)
        for patch in patches:
            if patch and self._git("apply", "--cached", "--whitespace=nowarn", "-", stdin=patch, check=False).returncode:
                raise refused("git cannot apply a patch to the starting point")
        return self._out("write-tree")

    def read(self, tree: str, path: str) -> str | None:
        found = self._git("ls-tree", "-z", tree, "--", path).stdout.decode().rstrip("\0")
        if not found:
            return None
        _, kind, blob = found.partition("\t")[0].split()
        if kind != "blob":
            return None
        return self._git("cat-file", "blob", blob).stdout.decode("utf-8", "replace")

    def files(self, tree: str) -> list[str]:
        return [p for p in self._git("ls-tree", "-r", "-z", "--name-only", tree).stdout.decode().split("\0") if p]

    def changed(self, a: str, b: str) -> list[str]:
        out = self._git("diff-tree", "-r", "-z", "--name-only", "--no-renames", a, b).stdout.decode()
        return [p for p in out.split("\0") if p]

    def commit(self, tree: str, parent: str, message: str, name: str, email: str) -> str:
        who = {
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
        }  # fmt: skip
        return self._out("commit-tree", tree, "-p", parent, "-F", "-", stdin=message.encode(), env=who)

    def push(self, commit: str, name: str, expected: str | None) -> bool:
        """Push only if the branch is still at `expected`, or does not exist for None."""
        lease = f"--force-with-lease=refs/heads/{name}:{expected or ''}"
        args = ("push", "--quiet", "--no-verify", lease, self.url, f"{commit}:refs/heads/{name}")
        return self._git(*args, check=False).returncode == 0


def _person(value: str) -> tuple[str, str]:
    """Name and e-mail of an author or committer line: "Name <e-mail> time zone"."""
    m = re.fullmatch(r"(.*?) ?<([^<>]*)> \S+ \S+", value)
    return (m[1], m[2]) if m else ("", "")


class Pulls:
    """GitHub and git for the PRs of the sets, with the PR App's token.

    `login` is the App's account ("<slug>[bot]"). `work` is an empty folder for git, needed
    only to push. `remote` gives the URL of a repo, for tests a
    folder. `record` is the file for heads.json. `pushed` lists the repos pushed by this object.
    """

    def __init__(
        self,
        config: Config,
        login: str,
        runner: Runner = run_gh,
        *,
        work: Path | None = None,
        remote: Callable[[str], str] | None = None,
        token: str | None = None,
        record: Path | None = None,
    ) -> None:
        self.config = config
        self.login = login
        self.runner = runner
        self.hub = GitHub(config, login, runner)
        self.work = work
        self._remote = remote or (lambda repo: f"https://github.com/{config.repos[repo]}.git")
        self._token = token
        self.record = record
        self.pushed: list[str] = []
        self._repos: dict[str, _Git] = {}
        self._identity: tuple[str, str] | None = None

    def git(self, repo: str) -> _Git:
        if self.work is None:
            raise ValueError("git needs a folder: give work")
        if repo not in self._repos:
            self._repos[repo] = _Git(self.work / repo, self._remote(repo), self._token)
        return self._repos[repo]

    def _full(self, repo: str) -> str:
        return self.config.repos[repo]

    def identity(self) -> tuple[str, str]:
        """Name and e-mail of the App, as GitHub shows its commits."""
        if self._identity is None:
            user = api(self.runner, "GET", f"users/{quote(self.login, safe='')}")
            self._identity = (self.login, f"{int(user['id'])}+{self.login}@users.noreply.github.com")
        return self._identity

    def pull(self, repo: str, n: int) -> dict[str, Any]:
        return api(self.runner, "GET", f"repos/{self._full(repo)}/pulls/{n:d}")

    def open_pulls(self, repo: str, name: str) -> list[dict[str, Any]]:
        owner = self._full(repo).split("/")[0]
        head = quote(f"{owner}:{name}", safe="")
        return api(self.runner, "GET", f"repos/{self._full(repo)}/pulls?head={head}&state=open&per_page=100")

    def open_pull(self, repo: str, name: str, title: str, body: str) -> int:
        """Open a draft. Never tried again: after an error, the next try looks for it first."""
        start = api(self.runner, "GET", f"repos/{self._full(repo)}")["default_branch"]
        payload = {"title": title, "head": name, "base": start, "body": body, "draft": True}
        posted = api(self.runner, "POST", f"repos/{self._full(repo)}/pulls", payload)
        self._own(posted)
        return int(posted["number"])

    def edit_pull(self, repo: str, n: int, title: str, body: str) -> None:
        api(self.runner, "PATCH", f"repos/{self._full(repo)}/pulls/{n:d}", {"title": title, "body": body}, repeat=True)

    def to_draft(self, node_id: str) -> None:
        args = ["api", "graphql", "-f", f"query={_TO_DRAFT}", "-f", f"id={node_id}"]
        _run(self.runner, "graphql", args)

    def thread_answers(self, repo: str, n: int, comment: int) -> list[str]:
        """The first lines of the App's replies to a comment on a line, the oldest first."""
        path = f"repos/{self._full(repo)}/pulls/{n:d}/comments?per_page=100"
        found = [
            c for page in _run(self.runner, path, ["api", "--method", "GET", path, "--paginate", "--slurp"])
            for c in page
            if c.get("in_reply_to_id") == comment and (c.get("user") or {}).get("login") == self.login
        ]  # fmt: skip
        return [(c["body"] or "").partition("\n")[0] for c in sorted(found, key=lambda c: c["id"])]

    def reply(self, repo: str, n: int, comment: int, body: str) -> None:
        path = f"repos/{self._full(repo)}/pulls/{n:d}/comments/{comment:d}/replies"
        self._own(api(self.runner, "POST", path, {"body": body}))

    def _own(self, posted: dict[str, Any]) -> None:
        author = (posted.get("user") or {}).get("login")
        if author != self.login:
            raise WrongLogin(f"posted by {author}, but the login given is {self.login}")


# --- publishing a round ---


def publish_set(
    gh: Pulls,
    s: FixSet,
    answer: FixAnswer,
    patches: Mapping[str, Path],
    locks: Mapping[str, Path] | None = None,
    findings: Sequence[Finding] = (),
) -> FixSet:
    """Push the patches of this round, open or edit the PRs, and answer Codex.

    `patches` has the checked patch of every repo of the set, against its starting point.
    `locks` has the patches of scripts/lock_pins.sh, `findings` the open findings that the
    fix answered. Returns the set with all PRs and heads; raises NeedsLock when a lockfile
    is missing, HeadMoved before anything is pushed or written if somebody else pushed.
    """
    locks = dict(locks or {})
    if answer.give_up is not None:
        raise ValueError("an answer that gives up has nothing to publish")
    repos = [r for r in ORDER if r in patches]
    if not repos or set(answer.prs) != set(patches) or not set(s.prs) <= set(patches):
        raise PublishError("the patches must be those of the answer, with one for every PR of the set")
    if missing := [r for r in repos if r not in s.base]:
        raise PublishError(f"the set has no starting point in {', '.join(missing)}")
    name = branch(s)
    data = {r: patches[r].read_bytes() for r in repos}
    digest = patch_digest(data)  # what the proof must have tested

    # Nobody else pushed: before anything is written. The commits above the record are the
    # pipeline's own, pushed by a run whose end was not recorded (or by an earlier call).
    found, unrecorded = {}, {}
    for r in repos:
        git = gh.git(r)
        found[r] = git.remote_head(name)
        git.fetch(s.base[r], s.heads.get(r), found[r])
        unrecorded[r] = _check_remote(git, s, r, found[r], gh.identity())
    # The patches, checked again as the write job did.
    trees = {}
    for r in repos:
        git = gh.git(r)
        git.set_start(s.base[r])
        facts = check_patch(r, patches[r], git.folder, s.size)
        trees[r] = git.build(s.base[r], [data[r]])
        if trees[r] != facts.tree:
            raise InvalidPatch("the patch gives another tree than when it was checked")

    # Before the push, so that a review of the new commits sees the answers.
    _answer(gh, s, answer, findings)

    answered = {x.id for x in answer.replies}
    replied = {f.repo for f in findings if f.id.startswith("codex-") and f.id in answered}
    moving: list[str] = []
    same = {r for r in repos if r in s.heads and not _changed(gh.git(r), trees[r], s.heads[r], _pinned(r, repos))}
    for r in repos:
        # Codex looks again only at a new commit, so a reply moves too. An adopted repo gets
        # another head than the record has, so those that pin it move with it.
        if r not in same or r in replied or unrecorded[r] or any(e in moving for e in _pinned(r, repos)):
            moving.append(r)
    if not moving:
        # Every round pushes, or the reviews would still be those of the last one. The last
        # repo, because no other one pins it.
        moving.append(repos[-1])

    prs, heads = dict(s.prs), dict(s.heads)
    for r in repos:
        git = gh.git(r)
        earlier = found[r] if unrecorded[r] else None  # pushed by an earlier try or run
        if r in moving:
            pins = {e: heads[e] for e in _pinned(r, repos)}
            tree = trees[r]
            if r in same and not any(e in moving for e in pins):
                tree = git.commit_of(s.heads[r]).tree  # an empty commit: the pins stay as they are
            elif pins:
                if r not in locks:
                    done = replace(s, prs=prs, heads=heads)
                    _record(gh, done, digest, lock=r, pins=pins)
                    raise NeedsLock(r, pins, done)
                tree = _with_lock(git, trees[r], s.base[r], data[r], locks[r].read_bytes(), pins)
            # On the branch as it is: the record's head, or the pipeline's commits above it.
            parent = found[r] or s.base[r]
            had = git.commit_of(earlier) if earlier else None
            if had and had.tree == tree and _of_this_round(had.message, s):
                heads[r] = earlier  # this round's content is there already
            else:
                commit = git.commit(tree, parent, _message(s, answer.prs[r].title), *gh.identity())
                if not git.push(commit, name, found[r]):
                    now = git.remote_head(name)
                    if now != found[r]:
                        raise HeadMoved(r, now)
                    raise GitError(f"git push failed in {r}")
                gh.pushed.append(r)
                heads[r] = commit
            _record(gh, replace(s, prs=prs, heads=heads), digest)  # right after the push
        prs[r] = _pull_request(gh, replace(s, prs=prs, heads=heads), r, answer)
        _record(gh, replace(s, prs=prs, heads=heads), digest)
        if s.round == 1:
            # As soon as the first PR is there: a round that stops later still told the issue.
            so_far = replace(s, prs=prs, heads=heads)
            first = {e: unrecorded[e][-1] for e in repos if unrecorded[e] and e not in s.heads}
            set_comment(gh, so_far, started_key(so_far, first), started_text(so_far, gh.config, first))

    done = replace(s, prs=prs, heads=heads)
    for r in repos:
        gh.edit_pull(r, prs[r], answer.prs[r].title, pr_text(done, r, answer, gh.config))
    _record(gh, done, digest, complete=True)
    return done


def _pinned(repo: str, repos: Sequence[str]) -> list[str]:
    """The repos of the set that this one pins."""
    return [e for e in _PINS[repo] if e in repos]


def _message(s: FixSet, title: str) -> str:
    # No number of an issue: every push would be listed on the issue.
    return f"{title}\n\n{SET_TRAILER}: {s.issue_repo} {s.number}\n{ROUND_TRAILER}: {s.round}\n"


def _of_this_round(message: str, s: FixSet) -> bool:
    lines = message.splitlines()
    return f"{SET_TRAILER}: {s.issue_repo} {s.number}" in lines and f"{ROUND_TRAILER}: {s.round}" in lines


def _of_this_set(had: _Commit, s: FixSet, app: tuple[str, str]) -> bool:
    """Whether the pipeline made the commit for this set, in this round or an earlier one: the
    App is its author and committer, and it has the set's trailers, as `_message` writes them."""
    lines = had.message.splitlines()
    rounds = [line.removeprefix(f"{ROUND_TRAILER}: ") for line in lines if line.startswith(f"{ROUND_TRAILER}: ")]
    return (
        had.author == app
        and had.committer == app
        and f"{SET_TRAILER}: {s.issue_repo} {s.number}" in lines
        and len(rounds) == 1
        and re.fullmatch(r"[0-9]{1,4}", rounds[0]) is not None
        and 1 <= int(rounds[0]) <= s.round
    )


def _check_remote(git: _Git, s: FixSet, repo: str, found: str | None, app: tuple[str, str]) -> list[str]:
    """The pipeline's commits above the set's record, the newest first. Raises HeadMoved
    unless the branch is where the record has it, or has only such commits on top.

    A run may push and end before its end is recorded (polars-bio#541): its commits are the
    set's, and the round pushes on top of them. A commit of anybody else, below or above them,
    stops the round, as does a branch that went back or was deleted.
    """
    if found == s.heads.get(repo):
        return []

    def read(sha: str) -> _Commit:
        git.fetch(sha)
        return git.commit_of(sha)

    chain = own_commits(read, s, repo, found, app) if found else []
    if not chain:
        raise HeadMoved(repo, found)
    return chain


def own_commits(
    read: Callable[[str], _Commit], s: FixSet, repo: str, found: str, app: tuple[str, str]
) -> list[str]:
    """The commits from `found` down to the set's record, the newest first, or none of them if
    one is not the pipeline's own or if the record is not below. `app`: see Pulls.identity."""
    expected = s.heads.get(repo) or s.base[repo]
    chain: list[str] = []
    at = found
    while at != expected:
        if len(chain) == _UNRECORDED:
            return []
        had = read(at)
        if len(had.parents) != 1 or not _of_this_set(had, s, app):
            return []
        chain.append(at)
        at = had.parents[0]
    return chain


def unrecorded(runner: Runner, config: Config, s: FixSet, repo: str, found: str) -> bool:
    """Whether the pipeline pushed `found` on top of the set's record. For the scan, which has
    no key and no git: the push checks it again before it pushes. Raises GhError if GitHub
    does not answer, or not as expected: then the scan leaves out this set, and only this one."""

    def read(sha: str) -> _Commit:
        data = api(runner, "GET", f"repos/{config.repos[repo]}/commits/{sha}")
        c = data["commit"]
        author, committer = ((str(c[k]["name"]), str(c[k]["email"])) for k in ("author", "committer"))
        return _Commit(c["tree"]["sha"], tuple(p["sha"] for p in data["parents"]), c["message"], author, committer)

    try:
        return bool(own_commits(read, s, repo, found, Pulls(config, config.app, runner).identity()))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise GhError(0, f"GET the commits above the record in {repo}", why="the answer has an unknown form") from None


def _unpinned(text: str, repos: Sequence[str]) -> str:
    lines = text.splitlines(keepends=True)
    for repo in repos:
        for i in _dependency_lines(text, REPOS[repo]):
            lines[i] = _PIN.sub("pin", lines[i])
    return "".join(lines)


def _is_manifest(path: str) -> bool:
    return path == "Cargo.toml" or path.endswith("/Cargo.toml")


def _changed(git: _Git, tree: str, head: str, pinned: Sequence[str]) -> bool:
    """Whether the patch differs from what the head has, apart from the pins and their lock."""
    old = git.commit_of(head).tree
    for path in git.changed(old, tree) if old != tree else []:
        if pinned and path == "Cargo.lock":
            continue
        if pinned and _is_manifest(path):
            before, after = git.read(old, path), git.read(tree, path)
            if before is not None and after is not None and _unpinned(before, pinned) == _unpinned(after, pinned):
                continue
        return True
    return False


def _repinned(text: str, pins: Mapping[str, str]) -> str:
    for repo, sha in pins.items():
        if _dependency_lines(text, REPOS[repo]):
            text = repin(text, sha if repo == "formats" else None, sha if repo == "functions" else None)
    return text


def _with_lock(git: _Git, before: str, start: str, patch: bytes, lock: bytes, pins: Mapping[str, str]) -> str:
    """The tree with the patch of lock_pins.sh, which may only move the pins and lock them."""
    after = git.build(start, [patch, lock], InvalidLock)
    manifests = [p for p in git.files(before) if _is_manifest(p)]
    if not set(git.changed(before, after)) <= {*manifests, "Cargo.lock"}:
        raise InvalidLock("the lockfile patch changes other files than the manifests and Cargo.lock")
    for path in manifests:
        if git.read(after, path) != _repinned(git.read(before, path) or "", pins):
            raise InvalidLock("a manifest does not pin exactly the heads of the set, or changes more")
    old = git.read(before, "Cargo.lock")
    new = git.read(after, "Cargo.lock")
    if old is None:
        if new is not None:
            raise InvalidLock("the lockfile patch adds a Cargo.lock")
        return after
    check_lock(old, new or "", pins)
    return after


CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
_DEPENDENCY = re.compile(r"(?P<name>\S+)(?: (?P<version>\S+))?(?: \((?P<source>.+)\))?")


def check_lock(old: str, new: str, pins: Mapping[str, str]) -> None:
    """Cargo.lock may only change as `cargo update -p` of the crates of the pinned repos does.

    Upstream master can be ahead of the old pin, so the crates of a pinned repo may get new
    versions and new dependencies. What can be checked without cargo is checked here:
    - every crate of a pinned repo comes from its new head, in one copy;
    - only packages that those crates use, before or after, change, appear or go;
    - a package that changes or appears comes from crates.io or from a pinned head.
    That this is the smallest update, and that the versions and checksums are right, is left to
    the cargo of scripts/lock_pins.sh (and to cargo in every later build). Raises InvalidLock.
    """
    if not all(repo in REPOS and _COMMIT.fullmatch(sha) for repo, sha in pins.items()):
        raise ValueError("pins must name formats or functions and a commit")
    try:
        before, after = tomllib.loads(old), tomllib.loads(new)
    except ValueError:
        raise InvalidLock("Cargo.lock is not valid TOML") from None
    if {k: v for k, v in before.items() if k != "package"} != {k: v for k, v in after.items() if k != "package"}:
        raise InvalidLock("Cargo.lock changes more than its packages")
    urls = {repo: f"git+https://github.com/biodatageeks/{REPOS[repo]}.git" for repo in pins}
    wanted = {repo: f"{urls[repo]}?rev={sha}#{sha}" for repo, sha in pins.items()}

    def owner(package: dict[str, Any]) -> str | None:
        # By its source or by its name, as cargo_graph counts them: a copy from crates.io
        # or a fork is a second copy, not some other crate.
        source, name = package.get("source"), package.get("name")
        for r, url in urls.items():
            if isinstance(source, str) and source.startswith(url + "?"):
                return r
            if isinstance(name, str) and name.startswith(_CRATE_PREFIX[r]):
                return r
        return None

    olds, news = _packages(before), _packages(after)
    for repo in pins:
        crates = [p for p in news if owner(p) == repo]
        names = [p.get("name") for p in crates]
        if any(owner(p) == repo for p in olds) and not crates:
            raise InvalidLock(f"Cargo.lock lost the crates of {repo}")
        if len(set(names)) != len(names) or any(p.get("source") != wanted[repo] for p in crates):
            raise InvalidLock(f"a crate of {repo} is not locked to the head of its PR, or is there twice")

    used = _used(olds, owner) | _used(news, owner)
    rest = [sorted(_canonical(p) for p in ps if _key(p) not in used) for ps in (olds, news)]
    if rest[0] != rest[1]:
        raise InvalidLock("Cargo.lock changes a package that the pinned crates do not use")
    kept = {json.dumps(p, sort_keys=True) for p in olds}
    for p in news:
        if json.dumps(p, sort_keys=True) not in kept and p.get("source") not in (CRATES_IO, *wanted.values()):
            raise InvalidLock("a new or changed package comes from elsewhere than crates.io or a pinned head")


def _key(package: dict[str, Any]) -> tuple[Any, Any, Any]:
    return package.get("name"), package.get("version"), package.get("source")


def _canonical(package: dict[str, Any]) -> str:
    """A package that must stay as it was. Its dependencies are compared by name, because
    cargo writes a version into them when there are two versions of a crate."""
    deps = package.get("dependencies", [])
    if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
        raise InvalidLock("Cargo.lock has dependencies of an unknown form")
    names = sorted(d.split(" ", 1)[0] for d in deps)
    return json.dumps(package | {"dependencies": names}, sort_keys=True)


def _used(packages: list[dict[str, Any]], owner: Callable[[dict[str, Any]], str | None]) -> set[tuple]:
    """The packages that the crates of the pinned repos use, with those crates."""
    by_name: dict[Any, list[dict[str, Any]]] = {}
    for p in packages:
        by_name.setdefault(p.get("name"), []).append(p)
    found: set[tuple] = set()
    todo = [p for p in packages if owner(p)]
    while todo:
        p = todo.pop()
        if _key(p) in found:
            continue
        found.add(_key(p))
        deps = p.get("dependencies", [])
        if not isinstance(deps, list):
            raise InvalidLock("Cargo.lock has dependencies of an unknown form")
        for d in deps:
            m = _DEPENDENCY.fullmatch(d) if isinstance(d, str) else None
            if not m:
                raise InvalidLock("Cargo.lock has dependencies of an unknown form")
            todo += [
                q for q in by_name.get(m["name"], [])
                if m["version"] in (None, q.get("version")) and m["source"] in (None, q.get("source"))
            ]  # fmt: skip
    return found


def _packages(lock: dict[str, Any]) -> list[Any]:
    packages = lock.get("package", [])
    if not isinstance(packages, list) or not all(isinstance(p, dict) for p in packages):
        raise InvalidLock("Cargo.lock has packages of an unknown form")
    return packages


def _pull_request(gh: Pulls, s: FixSet, repo: str, answer: FixAnswer) -> int:
    """The number of the set's PR in this repo, opened as a draft if there is none."""
    name = branch(s)
    n = s.prs.get(repo)
    if n is None:
        found = gh.open_pulls(repo, name)
        if any((p.get("user") or {}).get("login") != gh.login for p in found):
            raise PublishError(f"somebody else opened a PR for the branch of the set in {repo}")
        if not found:
            return gh.open_pull(repo, name, answer.prs[repo].title, pr_text(s, repo, answer, gh.config))
        pr = found[0]
    else:
        pr = gh.pull(repo, n)
    head = pr.get("head") or {}
    if (
        pr.get("state") != "open"
        or head.get("ref") != name
        or str((head.get("repo") or {}).get("full_name", "")).lower() != gh.config.repos[repo].lower()
        or (pr.get("user") or {}).get("login") != gh.login
    ):
        raise PublishError(f"the PR in {repo} is not the open PR of the pipeline for this set")
    if not pr.get("draft"):
        gh.to_draft(pr["node_id"])
    return int(pr["number"])


def _answers(finding: str) -> set[str]:
    return {answer_marker(finding, a) for a in get_args(Answer)}


def _answer(gh: Pulls, s: FixSet, answer: FixAnswer, findings: Sequence[Finding]) -> None:
    """Answer each finding of Codex where Codex wrote it, unless the App's last answer says the same.

    The first line is the marker that codex.py reads; the reason is Claude's text, made plain.
    Claude's own findings go to the next review through its files, not through the PR.
    """
    where = {f.id: f.repo for f in findings}
    for reply in answer.replies:
        if not reply.id.startswith("codex-"):
            continue
        repo = where.get(reply.id)
        if repo not in s.prs:
            raise PublishError("an answered finding of Codex is not on a PR of the set")
        n = s.prs[repo]
        marker = answer_marker(reply.id, reply.status)
        body = f"{marker}\n{_claude(reply.reason, REASON_BUDGET)}\n"
        if reply.id.startswith(("codex-review-", "codex-comment-")):
            own = sorted((c for c in gh.hub.comments(repo, n) if c.author == gh.login), key=lambda c: c.id)
            given = [line for c in own if (line := c.body.partition("\n")[0]) in _answers(reply.id)]
            if not given or given[-1] != marker:
                gh.hub.post_comment(repo, n, marker, body)
            continue
        number = reply.id.removeprefix("codex-")
        if not number.isdigit():
            raise PublishError("the id of a finding of Codex is not a number")
        given = [line for line in gh.thread_answers(repo, n, int(number)) if line in _answers(reply.id)]
        if not given or given[-1] != marker:
            gh.reply(repo, n, int(number), body)


def _record(
    gh: Pulls, s: FixSet, digest: str, lock: str | None = None, pins: Mapping[str, str] | None = None, complete: bool = False
) -> None:
    """heads.json: what is pushed and opened so far, for the job that records the set."""
    if gh.record is None:
        return
    data = {
        "issue_repo": s.issue_repo, "number": s.number, "round": s.round,
        "prs": dict(s.prs), "heads": dict(s.heads), "lock": lock, "pins": dict(pins or {}),
        "complete": complete, "digest": digest,
    }  # fmt: skip
    gh.record.parent.mkdir(parents=True, exist_ok=True)
    temporary = gh.record.with_name(gh.record.name + ".new")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(gh.record)


# --- texts ---


def _claude(text: str, budget: int) -> str:
    """A text of Claude, as Markdown that cannot format, link or notify."""
    return free_text(text, budget)


def _pr_list(s: FixSet, config: Config, this: str | None = None) -> list[str]:
    listed = [r for r in ORDER if r in s.prs]
    return [
        f"{i}. {config.repos[r]}#{s.prs[r]:d}" + (" (this PR)" if r == this else "")
        for i, r in enumerate(listed, 1)
    ]


def pr_text(s: FixSet, repo: str, answer: FixAnswer, config: Config) -> str:
    """The description of the set's PR in this repo: Claude's text as fix_answer.py renders it,
    the other PRs of the set, and what happens next."""
    parts = [PR_MARKER, render_pr_body(answer, repo, f"{config.repos[s.issue_repo]}#{s.number:d}").rstrip("\n")]
    if listed := _pr_list(s, config, repo):
        parts.append("\n".join(["The PRs of this set, in the order in which they merge:", *listed]))
    parts.append(
        f"Round {s.round:d}. This PR stays a draft until CI, the proof and both reviews are green "
        "on its newest commit. The evidence is in a comment below."
    )
    parts.append(DISCLAIMER)
    return "\n\n".join(parts) + "\n"


def set_marker(key: str) -> str:
    """The first line of a comment of the set on its issue. `key`: "started" or a `comment_key`."""
    if not re.fullmatch(r"[a-z_]+(?:-[0-9a-f]+)?", key):
        raise ValueError("not the key of a comment")
    return f"<!-- bug-pipeline:set {key} -->"


def set_comment(gh: Pulls, s: FixSet, key: str, text: str) -> bool:
    """Post the comment on the issue, unless the App has posted the one with this key."""
    marker = set_marker(key)
    if not text.startswith(marker + "\n"):
        raise ValueError("the text must start with the marker of its key")
    if any(gh.hub.is_own(c, marker + "\n") for c in gh.hub.comments(s.issue_repo, s.number)):
        return False
    gh.hub.post_comment(s.issue_repo, s.number, marker, text)
    return True


def started_key(s: FixSet, first: Mapping[str, str] | None = None) -> str:
    """The key of the comment that a set started: its first commit in its lead repo, which is
    new for every set, so that a later set for the same issue gets its own comment. `first`:
    repo -> the oldest commit of an earlier run of round 1 that was never recorded."""
    lead = next(r for r in ORDER if r in s.heads)
    return f"started-{(first or {}).get(lead, s.heads[lead])}"


def started_text(s: FixSet, config: Config, first: Mapping[str, str] | None = None) -> str:
    return "\n\n".join([
        set_marker(started_key(s, first)),
        "An automatic fix for this issue has started. Its pull requests stay drafts while CI, "
        "the proof and two reviews run on them. Opened so far:",
        "\n".join(_pr_list(s, config)),
        "This issue gets one more comment when they are ready for a maintainer, or when a person "
        "has to decide something.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def ready_text(s: FixSet, config: Config) -> str:
    """For the step `announce_ready`."""
    return "\n\n".join([
        set_marker(comment_key(s, "announce_ready")),
        "The automatic fix is ready for a maintainer. CI, the proof and both reviews are green "
        "on the newest commits of these pull requests:",
        "\n".join(_pr_list(s, config)),
        "A maintainer reviews them and merges them by hand, in this order.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def hand_over_text(
    s: FixSet, reason: str, config: Config, moved: Mapping[str, str | None] | None = None
) -> str:
    """For the step `hand_over`. `moved`: repo -> the commit that somebody else pushed."""
    parts = [
        set_marker(comment_key(s, "hand_over")),
        "The automatic fix stopped, and a maintainer has to decide how it goes on.",
        f"**Why:** {_claude(reason, 1_500)}",
    ]
    if listed := _pr_list(s, config):
        parts.append("\n".join(listed))
    for repo, found in (moved or {}).items():
        now = f"`{found[:12]}`" if found else "nothing"
        last = f"`{s.heads[repo][:12]}`" if repo in s.heads else "nothing"
        parts.append(
            f"Somebody else changed the branch `{branch(s)}` in {config.repos[repo]}: the pipeline "
            f"pushed {last} last, and the branch has {now} now. For the pipeline to go on, put the "
            "branch back to its commit, or close the PRs."
        )
    parts.append(
        "\n".join([
            "**Ways on:**",
            f"- Remove the label needs-human: the set goes on, for up to {config.rounds} more rounds.",
            "- Add the label accept:review to overrule the reviews for the current commits.",
            "- Or close the PRs, which ends the set.",
        ])
    )  # fmt: skip
    parts.append(DISCLAIMER)
    return "\n\n".join(parts) + "\n"


# --- command line ---


def _findings(path: Path | None) -> tuple[Finding, ...]:
    """case/findings.json, as the review job wrote it: only the ids and repos are used here."""
    if path is None:
        return ()
    entries = json.loads(path.read_text(encoding="utf-8"))
    found = []
    for e in entries:
        if not isinstance(e, dict) or not isinstance(e.get("id"), str) or e.get("repo") not in ORDER:
            raise PublishError("findings.json has an entry of an unknown form")
        found.append(Finding(e["id"], e["repo"], "", None, "blocking", ""))
    return tuple(found)


def _push(args: argparse.Namespace, runner: Runner, remote: Callable[[str], str] | None) -> int:
    from bugpipe.cli import _output

    s = from_json(json.loads(args.set.read_text(encoding="utf-8")))
    findings = _findings(args.findings)
    raw = args.answer.read_bytes().decode()
    answer = parse_fix(raw, frozenset(ORDER), frozenset(f.id for f in findings))
    patches = {r: p for r in ORDER if (p := args.patches / f"{r}.patch").is_file()}
    locks = {r: p for r in ORDER if args.locks and (p := args.locks / f"{r}.lock.patch").is_file()}
    gh = Pulls(
        load_config(CONFIG_FILE), args.login, runner, work=args.work, remote=remote,
        token=os.environ.get("GH_TOKEN"), record=args.record,
    )  # fmt: skip
    try:
        done = publish_set(gh, s, answer, patches, locks, findings)
    except NeedsLock as e:
        _output(lock=e.repo)
        print(f"Pushed {', '.join(gh.pushed) or 'nothing'}; {e.repo} needs its Cargo.lock next.")
        return 0
    except HeadMoved as e:
        _output(moved=e.repo)
        raise
    _output(lock="")
    print(f"Pushed {', '.join(gh.pushed) or 'nothing'}; the PRs {sorted(done.prs.values())} are up to date.")
    return 0


def main(
    argv: list[str] | None = None, runner: Runner = run_gh, remote: Callable[[str], str] | None = None
) -> int:
    parser = argparse.ArgumentParser(prog="python -m bugpipe.pulls", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("push", help="push a round of a set and open or edit its PRs")
    p.add_argument("--set", type=Path, required=True, help="the set as sets.to_json writes it")
    p.add_argument("--answer", type=Path, required=True, help="fix.json")
    p.add_argument("--patches", type=Path, required=True, help="the folder with <repo>.patch")
    p.add_argument("--locks", type=Path, help="the folder with <repo>.lock.patch")
    p.add_argument("--findings", type=Path, help="case/findings.json of the round")
    p.add_argument("--record", type=Path, required=True, help="heads.json, to keep as an artifact")
    p.add_argument("--login", required=True)
    p.add_argument("--work", type=Path, required=True, help="an empty folder")
    args = parser.parse_args(argv)
    try:
        return _push(args, runner, remote)
    except (HeadMoved, PublishError, InvalidAnswer, GhError, GitError, WrongLogin, ValueError, OSError) as e:
        # InvalidPatch and InvalidLock are InvalidAnswer. No message holds text of others.
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
