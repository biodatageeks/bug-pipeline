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

When upstream has made its release, `push_landing` merges master into the next PR and moves
its pins to the tag, without a new review. So it proves that nothing else changes.

Command line, for the job with the key:

    python -m bugpipe.pulls push --set set.json --answer fix.json --patches <dir> \\
        [--locks <dir>] [--findings findings.json] --record heads.json --login <app> --work <dir>

Writes `lock=<repo>` (the next lockfile, empty when the round is published) to the step
outputs, `moved=<repo>` before it fails on somebody else's commit, `refused=<cause>` before it
fails on one of its checks (a name in PUSH_REFUSALS), and heads.json after every push: keep it as
an artifact.

    python -m bugpipe.pulls land --set set.json --repo <repo> --master <commit> --pins <json> \\
        --lock <repo>.lock.patch --out <dir> --login <app> --work <dir> [--dry-run]

Pushes the landing commit of the PR in <repo>: that commit of master, and the tags in <json>.
Writes <dir>/heads.json after the push, or <dir>/problem.txt if a person has to
decide. With neither, a later run may work.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, get_args
from urllib.parse import quote

from bugpipe import bump, cargo_lock, specs
from bugpipe import merge_tree as merging
from bugpipe.codex import Answer, answer_marker
from bugpipe.comment import DISCLAIMER, block, clean_output, fit
from bugpipe.config import Config, load_config
from bugpipe.fix_answer import FixAnswer, free_text, parse_fix, render_pr_body
from bugpipe.github import GhError, GitHub, Runner, WrongLogin, _run, api, run_gh
from bugpipe.merge_checks import BASE
from bugpipe.merge_tree import is_manifest as _is_manifest
from bugpipe.patch import _DIFF, InvalidPatch, check_markers, check_patch
from bugpipe.cargo_graph import _CRATE_PREFIX
from bugpipe.repin import _PIN, _RELEASE, _TAG, REPOS, _dependency_lines, newer_tag, repin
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
BASE_TRAILER = "Bug-pipeline-base"  # the commit of master that a commit of a round merges
LAND_TRAILER = "Bug-pipeline-landing"  # one line for each repo that the commit pins by tag
BUMP_TRAILER = "Bug-pipeline-bump"
_COMMIT = re.compile(r"[0-9a-f]{40}")
# The most commits of the pipeline that a branch may have above the set's record. A run pushes
# one to a repo, and after FAILURES_TO_GIVE_UP runs that failed, a person decides.
_UNRECORDED = 10

# The depth that git takes for a whole history.
_ALL = 2**31 - 1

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
    """Somebody else pushed to a branch of the set or the bump, or made it. Nothing was pushed after that."""

    def __init__(self, repo: str, found: str | None, whose: str = "set") -> None:
        self.repo = repo
        self.found = found
        what = "somebody else pushed to" if found else "somebody else deleted"
        super().__init__(f"{what} the branch of the {whose} in {repo}")


class AlreadyThere(Exception):
    """Master pins the release of the bump already, or a newer one. `left`: the open PR and the
    commit of an earlier run, if there is one."""

    def __init__(self, tag: str, left: tuple[int, str] | None) -> None:
        self.left = left
        super().__init__(f"{BASE} of {bump.REPO} has the pins of {tag} already")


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
    """The set cannot be published as it is. The message is safe to print. `cause`: a name in PUSH_REFUSALS."""

    def __init__(self, text: str, cause: str = "other") -> None:
        self.cause = cause
        super().__init__(text)


class LandConflict(PublishError):
    """Master and the PR changed the same place in `paths`: a person has to decide. The message
    has no path, because a name in the repo is text of others."""

    def __init__(self, repo: str, paths: Sequence[str]) -> None:
        self.repo = repo
        self.paths = list(paths)
        super().__init__(f"the PR in {repo} conflicts with master, files: {len(self.paths)}")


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

    def history(self, *commits: str) -> None:
        """Fetch the commits with all that is below them, also where `fetch` got only the top."""
        args = ("--quiet", "--no-tags", "--no-write-fetch-head", f"--depth={_ALL}")
        self._git("fetch", *args, self.url, *dict.fromkeys(commits))

    def diff(self, start: str, end: str, *paths: str) -> bytes:
        """From commit to commit, as take_patch.sh writes a patch."""
        return self._git("diff", *_DIFF, start, end, "--", *paths).stdout

    def is_below(self, commit: str, top: str) -> bool:
        return self._git("merge-base", "--is-ancestor", commit, top, check=False).returncode == 0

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

    def blob(self, sha: str) -> bytes:
        return self._git("cat-file", "blob", sha).stdout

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

    def commit(
        self, tree: str, parent: str, message: str, name: str, email: str, merged: str | None = None
    ) -> str:
        who = {
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
        }  # fmt: skip
        parents = ("-p", parent, "-p", merged) if merged else ("-p", parent)
        return self._out("commit-tree", tree, *parents, "-F", "-", stdin=message.encode(), env=who)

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
        self.on_master: set[tuple[str, str]] = set()  # repo, commit: GitHub has said so, see _check_base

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

    def open_pull(self, repo: str, name: str, title: str, body: str, draft: bool = True) -> int:
        """Open a PR to the default branch. Never tried again: after an error, the next try looks for it first."""
        start = api(self.runner, "GET", f"repos/{self._full(repo)}")["default_branch"]
        payload = {"title": title, "head": name, "base": start, "body": body, "draft": draft}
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
    *,
    index: cargo_lock.Index = cargo_lock.crates_index,
) -> FixSet:
    """Push the patches of this round, open or edit the PRs, and answer Codex.

    A branch that does not have the set's starting point yet gets it as the second parent of the
    commit: so the PR is up to date with that commit of master. Its content is the starting point
    with the patch, as always. If the set is updating, no AI has seen the result, so each tree must
    also be the merge of the branch with the starting point, as git makes it here.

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
    if s.proposal:
        if repos != [specs.REPO]:
            raise InvalidPatch("an approved proposal requires exactly one polars-bio patch")
        _check_proposal_pr(gh, s)
    data = {r: patches[r].read_bytes() for r in repos}
    digest = patch_digest(data)  # what the proof must have tested

    # Also the repos without a patch: heads.json records every base, and the next round checks them
    # all out in the job that has Claude's login.
    for r, base in s.base.items():
        _check_base(gh, r, base)
    # Nobody else pushed: before anything is written. The commits above the record are the
    # pipeline's own, pushed by a run whose end was not recorded (or by an earlier call).
    found, unrecorded = {}, {}
    for r in repos:
        git = gh.git(r)
        found[r] = git.remote_head(name)
        git.fetch(s.base[r], s.heads.get(r), found[r])
        unrecorded[r] = _check_remote(git, s, r, found[r], gh.identity())
        # A round is the starting point with its patch. On top of a landing commit, that tree
        # would take back what master got since.
        if any(_pins_tags(git.commit_of(c)) for c in (*unrecorded[r], s.heads.get(r)) if c):
            raise PublishError(f"the PR in {r} was brought up to date with master, so no fix round can go on from it", cause="landing")
    merged = {r: _to_merge(gh.git(r), s, r, found[r], unrecorded[r]) for r in repos}
    # The patches, checked again as the write job did.
    trees = {}
    for r in repos:
        git = gh.git(r)
        git.set_start(s.base[r])
        facts = check_patch(r, patches[r], git.folder, s.size)
        trees[r] = git.build(s.base[r], [data[r]])
        if trees[r] != facts.tree:
            raise InvalidPatch("the patch gives another tree than when it was checked")
        if s.proposal:
            trees[r] = _keep_proposal(git, s, trees[r])
        check_markers(r, data[r], s.conflicts)
        if s.updating:
            _check_update(git, r, found[r], s.base[r], trees[r])

    # Before the push, so that a review of the new commits sees the answers.
    _answer(gh, s, answer, findings)

    answered = {x.id for x in answer.replies}
    replied = {f.repo for f in findings if f.id.startswith("codex-") and f.id in answered}
    moving: list[str] = []
    same = {r for r in repos if r in s.heads and not _changed(gh.git(r), trees[r], s.heads[r], _pinned(r, repos))}
    for r in repos:
        # Codex looks again only at a new commit, so a reply moves too. An adopted repo gets
        # another head than the record has, so those that pin it move with it.
        if r not in same or merged[r] or r in replied or unrecorded[r] or any(e in moving for e in _pinned(r, repos)):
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
            if r in same and not merged[r] and not any(e in moving for e in pins):
                tree = git.commit_of(s.heads[r]).tree  # an empty commit: the pins stay as they are
            elif pins:
                if r not in locks:
                    done = replace(s, prs=prs, heads=heads)
                    _record(gh, done, digest, lock=r, pins=pins)
                    raise NeedsLock(r, pins, done)
                tree = _with_lock(git, trees[r], s.base[r], data[r], locks[r].read_bytes(), pins)
                if merged[r]:
                    _check_merged_lock(git, trees[r], tree, index)
            # On the branch as it is: the record's head, or the pipeline's commits above it.
            parent = found[r] or s.base[r]
            had = git.commit_of(earlier) if earlier else None
            if had and not merged[r] and had.tree == tree and _of_this_round(had.message, s):
                heads[r] = earlier  # this round's content is there already
            else:
                message = _message(s, answer.prs[r].title, merged[r])
                commit = git.commit(tree, parent, message, *gh.identity(), merged=merged[r])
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


def _check_proposal_pr(gh: Pulls, s: FixSet) -> None:
    repo = s.issue_repo
    n = s.prs[repo]
    pr = gh.pull(repo, n)
    if (pr["state"] != "open" or pr["head"]["ref"] != branch(s) or pr["base"]["ref"] != BASE
            or pr["head"]["repo"]["full_name"] != gh.config.repos[repo]
            or pr["user"]["login"] not in {*gh.config.approvers, gh.login}):
        raise PublishError("the proposal PR changed", cause="pull")
    if s.heads[repo] == s.proposal_head:
        events = gh.hub.label_events(repo, n)
        if (events.labelled_by.get(specs.BUILD) not in gh.config.approvers
                or specs.BUILD in events.removed_by
                or not any(label["name"] == specs.BUILD for label in pr["labels"])):
            raise PublishError("implementation approval was withdrawn", cause="pull")


def _keep_proposal(git: _Git, s: FixSet, tree: str) -> str:
    """Implementation patches are relative to master. Restore only the approved Markdown subtree."""
    git.fetch(s.proposal_head)
    prefix = f"openspec/changes/{s.proposal}"
    approved = f"{s.proposal_head}:{prefix}"
    entries = merging.entries(git._git, approved)
    if (not specs.allowed(s.proposal, set(entries)) or any(mode != "100644" for mode, _ in entries.values())
            or git._out("ls-tree", tree, "--", prefix)):
        raise InvalidPatch("the approved proposal must be a new directory of ordinary Markdown files")
    git._git("read-tree", tree)
    git._git("read-tree", f"--prefix={prefix}/", approved)
    return git._out("write-tree")


def _pinned(repo: str, repos: Sequence[str]) -> list[str]:
    """The repos of the set that this one pins."""
    return [e for e in _PINS[repo] if e in repos]


def _message(s: FixSet, title: str, merged: str | None = None) -> str:
    # No number of an issue: every push would be listed on the issue.
    base = f"{BASE_TRAILER}: {merged}\n" if merged else ""
    return f"{title}\n\n{SET_TRAILER}: {s.issue_repo} {s.number}\n{ROUND_TRAILER}: {s.round}\n{base}"


def _merges(had: _Commit) -> str | None:
    """The commit of master that a commit of a round merged, as `_message` names it."""
    start = f"{BASE_TRAILER}: "
    named = [x.removeprefix(start) for x in had.message.splitlines() if x.startswith(start)]
    return named[0] if len(had.parents) == 2 and named == [had.parents[1]] else None


def _check_base(gh: Pulls, repo: str, base: str) -> None:
    """That the starting point is on master. It comes from an artifact and is merged into the branch,
    and Claude's review shows only what differs from it. Without an answer of GitHub this raises
    GhError, which is no refusal: the next run asks again. 1 call for each repo and commit."""
    if (repo, base) in gh.on_master:
        return
    path = f"repos/{gh.config.repos[repo]}/compare/{base}...master?per_page=1"
    if api(gh.runner, "GET", path)["status"] not in ("ahead", "identical"):
        raise PublishError(f"the starting point in {repo} is not on its master", cause="base")
    gh.on_master.add((repo, base))


def _to_merge(git: _Git, s: FixSet, repo: str, found: str | None, unrecorded: Sequence[str]) -> str | None:
    """The set's starting point if the branch does not have it yet.

    The other way round, what the branch has of master must be below the starting point: else the
    tree of the round would take back what master got since. That happens if an update was pushed
    and its record was lost.
    """
    if found is None:
        return None
    base = s.base[repo]
    had = [m for c in dict.fromkeys((*unrecorded, s.heads.get(repo))) if c and (m := _merges(git.commit_of(c)))]
    git.history(found, base, *had)
    if not all(git.is_below(m, base) for m in had):
        raise PublishError(f"the PR in {repo} has a newer master than this round starts from", cause="newer")
    return None if git.is_below(base, found) else base


def _check_update(git: _Git, repo: str, head: str | None, base: str, tree: str) -> None:
    """That the tree is the merge of the branch with the starting point. Manifests and the lockfile
    may differ, as the branch has the pins of the set: `check_patch` and the lock checks see to them."""
    if head is None:
        raise PublishError(f"there is no branch to update in {repo}", cause="update")
    made, paths = merge_tree(git, head, base)
    if any(not merging.is_masters(p) for p in paths):
        raise PublishError(f"the update in {repo} is no clean merge with master", cause="update")
    ours, theirs = merging.entries(git._git, made), merging.entries(git._git, tree)
    if any(ours.get(p) != theirs.get(p) and not merging.is_masters(p) for p in ours.keys() | theirs.keys()):
        raise PublishError(f"the update in {repo} is not the merge with master", cause="update")


def _check_merged_lock(git: _Git, before: str, after: str, index: cargo_lock.Index) -> None:
    """What a landing asks of a lockfile beside `check_lock`. `before` has that of master."""
    old, new = git.read(before, "Cargo.lock"), git.read(after, "Cargo.lock")
    if old is None or new is None:
        return
    try:
        cargo_lock.check_form(old, new)
        for wait in (15, 30, None):
            try:
                cargo_lock.check_crates(old, new, index)
                break
            except cargo_lock.NoIndex:  # it says nothing about the lockfile
                if wait is None:
                    raise
                time.sleep(wait)
    except cargo_lock.BadLock as e:
        raise InvalidLock(str(e)) from None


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


def _landing_message(s: FixSet, tags: Mapping[str, str]) -> str:
    pinned = [f"{r} {tags[r]}" for r in ORDER if r in tags]
    trailers = [f"{SET_TRAILER}: {s.issue_repo} {s.number}", *(f"{LAND_TRAILER}: {x}" for x in pinned)]
    return "\n".join([f"Merge master and pin {' and '.join(pinned)}", "", *trailers]) + "\n"


def _landed_tags(had: _Commit) -> dict[str, str]:
    """The tags in the trailers of a landing commit, or none if one has another form."""
    start = f"{LAND_TRAILER}: "
    pinned = [x.removeprefix(start).split(" ") for x in had.message.splitlines() if x.startswith(start)]
    well_formed = all(len(x) == 2 and x[0] in REPOS and _TAG.fullmatch(x[1]) for x in pinned)
    return {repo: tag for repo, tag in pinned} if well_formed else {}


def _pins_tags(had: _Commit) -> bool:
    """Whether it is a landing commit as `_landing_message` writes it: a merge, with the tags."""
    return len(had.parents) == 2 and bool(_landed_tags(had))


def _landed(had: _Commit, s: FixSet, app: tuple[str, str]) -> bool:
    """Whether the pipeline made the commit to land this set."""
    of_set = f"{SET_TRAILER}: {s.issue_repo} {s.number}" in had.message.splitlines()
    return had.author == app and had.committer == app and of_set and _pins_tags(had)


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
        # The first parent of a merge is the PR's head before it, the second is master's.
        of_round = (len(had.parents) == 1 or _merges(had)) and _of_this_set(had, s, app)
        if not of_round and not _landed(had, s, app):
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


def check_lock(
    old: str, new: str, pins: Mapping[str, str], tags: Mapping[str, str] | None = None
) -> None:
    """Cargo.lock may only change as `cargo update -p` of the crates of the pinned repos does.
    `pins` has the commit of each repo, and `tags` the tag of those that are pinned by one.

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
    tags = tags or {}
    if not all(repo in pins and _TAG.fullmatch(tag) for repo, tag in tags.items()):
        raise ValueError("tags must name a pinned repo and a tag")
    try:
        before, after = tomllib.loads(old), tomllib.loads(new)
    except ValueError:
        raise InvalidLock("Cargo.lock is not valid TOML") from None
    if {k: v for k, v in before.items() if k != "package"} != {k: v for k, v in after.items() if k != "package"}:
        raise InvalidLock("Cargo.lock changes more than its packages")
    urls = {repo: f"git+https://github.com/biodatageeks/{REPOS[repo]}.git" for repo in pins}
    ref = {repo: f"tag={tags[repo]}" if repo in tags else f"rev={sha}" for repo, sha in pins.items()}
    wanted = {repo: f"{urls[repo]}?{ref[repo]}#{sha}" for repo, sha in pins.items()}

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
            raise PublishError(f"somebody else opened a PR for the branch of the set in {repo}", cause="pull")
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
        or (pr.get("user") or {}).get("login") not in ({gh.login, *gh.config.approvers} if s.proposal else {gh.login})
    ):
        raise PublishError(f"the PR in {repo} is not the open PR of the pipeline for this set", cause="pull")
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
    gh: Pulls, s: FixSet, digest: str | None, lock: str | None = None, pins: Mapping[str, str] | None = None, complete: bool = False
) -> None:
    """heads.json: what is pushed and opened so far, for the job that records the set."""
    if gh.record is None:
        return
    data = {
        "issue_repo": s.issue_repo, "number": s.number, "round": s.round,
        "prs": dict(s.prs), "heads": dict(s.heads), "lock": lock, "pins": dict(pins or {}),
        "complete": complete, "digest": digest, "base": dict(s.base),
    }  # fmt: skip
    gh.record.parent.mkdir(parents=True, exist_ok=True)
    temporary = gh.record.with_name(gh.record.name + ".new")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(gh.record)


# --- landing: the pins move to a release tag ---

_REGULAR = ("100644", "100755")  # the modes of a file that is no link
_PATHS_SHOWN, _PATH_SHOWN = 20, 200  # of a conflict: files, and characters of each
DIFF_SHOWN = 50_000  # characters of the diff of a dry run


def merge_tree(git: _Git, head: str, master: str) -> tuple[str, list[str]]:
    """The tree of the merge, and the paths with a conflict. Needs the history of both."""
    try:
        return merging.merge(git._git, head, master)
    except merging.MergeError as e:
        raise GitError(str(e)) from None


def push_landing(
    gh: Pulls, s: FixSet, repo: str, master: str, tags: Mapping[str, str], lock: bytes,
    *, index: cargo_lock.Index = cargo_lock.crates_index, dry_run: bool = False,
) -> str:  # fmt: skip
    """Push the landing commit of the PR in `repo` and return it: `master` merged into the
    set's head, with the pins of the repos in `tags` moved to these tags.

    `lock` is the patch of scripts/land_merge.sh, from a job that ran cargo, so nothing of it is
    trusted. Nobody reviews the commit, so the merge is computed again, and it is required that
    - a conflict is in manifests and Cargo.lock only, which are master's (else LandConflict);
    - the approved head had changed only pins in the manifests;
    - `lock` moves exactly the pins, none of them back, and locks them as `check_lock` and
      cargo_lock.py say; `index` asks crates.io.
    Raises HeadMoved if the branch is not at the set's head. NoIndex, GitError and GhError say
    nothing about the PR: a later call may work.

    If the branch has a landing commit on top of the head, an earlier call pushed it and its
    answer was lost. It passes the same checks, with its own tags and commit of master, and is
    returned: nothing is pushed, also if master or the tag has moved on since. The same goes for a
    head that is such a commit itself, with these tags and without a conflict with `master`: only
    its proof is still to be made.

    A dry run checks the same, and neither pushes nor writes heads.json.
    """
    if not tags or not all(r in _PINS[repo] and _TAG.fullmatch(tag) for r, tag in tags.items()):
        raise PublishError(f"there is no release tag to pin in {repo}, or one of a repo that it does not pin")
    git, name, head = gh.git(repo), branch(s), s.heads.get(repo)
    if head is None or not _COMMIT.fullmatch(master):
        raise PublishError(f"the set has no head in {repo}, or master is not a commit")
    found = git.remote_head(name)
    if found is None:
        raise HeadMoved(repo, found)
    earlier = None
    if found != head:  # only the commit of an earlier call may be there
        git.fetch(found)
        earlier = git.commit_of(found)
        if not _landed(earlier, s, gh.identity()) or earlier.parents[0] != head:
            raise HeadMoved(repo, found)
        master, tags = earlier.parents[1], _landed_tags(earlier)
        if earlier.message != _landing_message(s, tags) or not set(tags) <= set(_PINS[repo]):
            raise HeadMoved(repo, found)

    newest = git.remote_head(api(gh.runner, "GET", f"repos/{gh.config.repos[repo]}")["default_branch"])
    if newest is None:
        raise GitError(f"the default branch of {repo} is missing")
    git.history(head, newest)
    if not git.is_below(master, newest):
        if earlier:
            raise HeadMoved(repo, found)
        raise PublishError(f"the commit to merge is not on the default branch of {repo}")
    recorded = False
    if not earlier:
        had = git.commit_of(head)
        recorded = _landed(had, s, gh.identity()) and had.message == _landing_message(s, tags)
        if recorded and not merge_tree(git, head, master)[1]:
            earlier, (head, master) = had, had.parents
    commits = {r: gh.hub.tag_commit(r, tag) for r, tag in tags.items()}

    if earlier:
        try:
            before = _landing_base(git, repo, head, master, tags)
            _check_landing(git, repo, before, earlier.tree, tags, commits, index)
        except (InvalidLock, PublishError):
            if recorded:
                raise
            raise HeadMoved(repo, found) from None  # it only looks like one
    else:
        before = _landing_base(git, repo, head, master, tags)
        tree = git.build(before, [lock], InvalidLock)
        _check_landing(git, repo, before, tree, tags, commits, index)
        commit = git.commit(tree, head, _landing_message(s, tags), *gh.identity(), merged=master)
        if dry_run:
            return commit
        if not git.push(commit, name, head):
            now = git.remote_head(name)
            if now == head:
                raise GitError(f"git push failed in {repo}")
            if now != commit:  # else it arrived, and only the answer got lost
                raise HeadMoved(repo, now)
        gh.pushed.append(repo)
        found = commit
    if dry_run:
        return found
    # No digest: the proof of this head is made later, and no earlier one may count for it.
    _record(gh, replace(s, heads=dict(s.heads) | {repo: found}), None, complete=True)
    return found


def landing_problem(e: Exception) -> str:
    """Why a person has to decide about a landing, for a comment. The names of files are text of
    the repo: what is not in a usual name becomes a `?`."""
    if not isinstance(e, LandConflict):
        return str(e)
    names = [f"`{re.sub(r'[^A-Za-z0-9._+/-]', '?', p)[:_PATH_SHOWN]}`" for p in e.paths[:_PATHS_SHOWN]]
    more = len(e.paths) - len(names)
    return f"the PR in {e.repo} conflicts with master in {', '.join(names)}" + (f" and {more} more" if more else "")


def _landing_base(git: _Git, repo: str, head: str, master: str, tags: Mapping[str, str]) -> str:
    """The tree of the merge, with the manifests and Cargo.lock of master."""
    merged, paths = merge_tree(git, head, master)
    if others := [p for p in paths if not merging.is_masters(p)]:
        raise LandConflict(repo, others)
    _check_head(git, repo, head, master, list(tags))
    return merging.with_masters(git._git, merged, master)


def _check_landing(
    git: _Git, repo: str, before: str, after: str, tags: Mapping[str, str], commits: Mapping[str, str],
    index: cargo_lock.Index,
) -> None:  # fmt: skip
    """That the tree `after` moves only the pins of `before`, as `push_landing` says."""
    olds, news = merging.entries(git._git, before), merging.entries(git._git, after)
    for path in olds.keys() | news.keys():
        if olds.get(path) == news.get(path):
            continue
        if not merging.is_masters(path) or path not in olds or path not in news:
            raise InvalidLock("the lockfile patch changes other files than the manifests and Cargo.lock")
        if olds[path][0] != news[path][0] or olds[path][0] not in _REGULAR:
            raise InvalidLock("the lockfile patch changes a mode or a link")
    if olds.get("Cargo.lock", ("", ""))[0] not in _REGULAR:
        raise InvalidLock("master has no Cargo.lock")
    used: set[str] = set()
    for path, (mode, sha) in olds.items():
        if not _is_manifest(path) or mode not in _REGULAR:
            continue
        old = git.blob(sha)
        text = _text(old)
        used |= {r for r in tags if text is not None and _dependency_lines(text, REPOS[r])}
        if text is not None and any(_is_older(tag, text, r) for r, tag in tags.items()):
            raise PublishError(f"a release tag to pin in {repo} is older than the one that master pins")
        try:
            wanted = old if text is None else _repinned(text, tags).encode()
        except ValueError:
            raise InvalidLock("a manifest of master has a dependency without a pin") from None
        if git.blob(news[path][1]) != wanted:
            raise InvalidLock("a manifest does not pin exactly the release tags, or changes more")
    if used != set(tags):
        raise PublishError(f"no manifest of {repo} uses a repo that is to be pinned")
    old_lock, new_lock = (_text(git.blob(x["Cargo.lock"][1])) for x in (olds, news))
    if old_lock is None or new_lock is None:
        raise InvalidLock("Cargo.lock is not text")
    try:
        # check_lock leaves the rest to cargo, because in a fix round the reviews see the result.
        cargo_lock.check_form(old_lock, new_lock)
        check_lock(old_lock, new_lock, commits, tags)
        cargo_lock.check_crates(old_lock, new_lock, index)
    except cargo_lock.BadLock as e:
        raise InvalidLock(str(e)) from None


# --- the bump: the same for the release of formats alone, in a PR of its own ---


def _bump_message(tag: str) -> str:
    return f"{bump.title(tag)}\n\n{BUMP_TRAILER}: {bump.UPSTREAM} {tag}\n"


def _bump_tag(had: _Commit, app: tuple[str, str]) -> str | None:
    """The release to which this commit of the pipeline moves functions, None if it is no such commit."""
    start = f"{BUMP_TRAILER}: {bump.UPSTREAM} "
    tags = [x.removeprefix(start) for x in had.message.splitlines() if x.startswith(start)]
    ours = had.author == app and had.committer == app and len(had.parents) == 1 and len(tags) == 1
    return tags[0] if ours and had.message == _bump_message(tags[0]) else None


def _check_bump(gh: Pulls, git: _Git, tag: str, master: str, tree: str, newest: str, index: cargo_lock.Index) -> None:
    """That `tree` is `master` with the formats pins moved to `tag` and locked, and nothing else."""
    if not git.is_below(master, newest):
        raise PublishError(f"the commit under the bump is not on {BASE} of {bump.REPO}")
    if not gh.hub.release_on_master(bump.UPSTREAM, tag):
        raise PublishError(bump.not_reviewed(tag))
    before = git.commit_of(master).tree
    if tree == before:
        raise PublishError(f"{BASE} of {bump.REPO} has the pins of {tag} already")
    commits = {bump.UPSTREAM: gh.hub.tag_commit(bump.UPSTREAM, tag)}
    _check_landing(git, bump.REPO, before, tree, {bump.UPSTREAM: tag}, commits, index)


def _has_pins(git: _Git, tree: str, tag: str) -> bool:
    """Whether all formats pins of the tree are this release or newer ones."""
    found = []
    for path, (mode, sha) in merging.entries(git._git, tree).items():
        if _is_manifest(path) and mode in _REGULAR and (text := _text(git.blob(sha))) is not None:
            lines = text.splitlines()
            found += [_PIN.search(lines[i]) for i in _dependency_lines(text, REPOS[bump.UPSTREAM])]
    tags = [m[4] if m and m[1] == "tag" and _RELEASE.fullmatch(m[4]) else None for m in found]
    return bool(tags) and all(t is not None and not bump.is_newer(tag, t) for t in tags)


def _bump_crates(git: _Git, old: str, new: str) -> list[tuple[str, list[str], list[str]]]:
    """The crates from crates.io that differ between the lockfiles of two trees."""
    texts = [git.blob(merging.entries(git._git, tree)["Cargo.lock"][1]).decode() for tree in (old, new)]
    return cargo_lock.moved_crates(*texts)


def _with_newest(git: _Git, commit: str | None) -> str:
    """The newest commit of master, fetched with the history of both."""
    newest = git.remote_head(BASE)
    if newest is None:
        raise GitError(f"the branch {BASE} of {bump.REPO} is missing")
    git.history(*(c for c in (newest, commit) if c))
    return newest


def check_bump(gh: Pulls, tag: str, head: str, *, index: cargo_lock.Index = cargo_lock.crates_index) -> None:
    """Find again that `head` is exactly the bump to `tag`, as `push_bump` pushes it: this PR
    merges without an approval. Raises PublishError or InvalidLock if not. NoIndex, GitError and
    GhError say nothing about the commit."""
    git = gh.git(bump.REPO)
    newest = _with_newest(git, head)
    had = git.commit_of(head)
    if _bump_tag(had, gh.identity()) != tag:
        raise PublishError("the commit is not one that the pipeline made for this release")
    _check_bump(gh, git, tag, had.parents[0], had.tree, newest, index)


def push_bump(
    gh: Pulls, tag: str, master: str, head: str | None, lock: bytes,
    *, index: cargo_lock.Index = cargo_lock.crates_index, dry_run: bool = False,
) -> tuple[int | None, str]:  # fmt: skip
    """Push the bump as one commit on top of `master`, open its PR or bring it up to date, and
    return the PR and the commit. `lock` is from a job that ran cargo, as in `push_landing`, and
    passes the same checks.

    `head`: the recorded head of the open PR. The branch must be there, or at another bump that the
    pipeline made (a run whose end was not recorded, an earlier PR). Else it raises HeadMoved. The
    commit replaces what is there, unless it is the same. A dry run pushes and opens nothing.
    Raises AlreadyThere if master got the pins in another way since the scan.
    """
    if not _RELEASE.fullmatch(tag) or not _COMMIT.fullmatch(master):
        raise PublishError("there is no release to pin, or master is not a commit")
    git, app = gh.git(bump.REPO), gh.identity()
    found = git.remote_head(bump.BRANCH)
    if found is None and head:
        raise HeadMoved(bump.REPO, None, "bump")
    newest = _with_newest(git, found)
    had = git.commit_of(found) if found else None
    if had and found != head and not _bump_tag(had, app):
        raise HeadMoved(bump.REPO, found, "bump")
    before = git.commit_of(master).tree
    if _has_pins(git, before, tag):
        there = gh.open_pulls(bump.REPO, bump.BRANCH) if found else []
        raise AlreadyThere(tag, (int(there[0]["number"]), found) if found and there else None)
    tree = git.build(before, [lock], InvalidLock)
    _check_bump(gh, git, tag, master, tree, newest, index)
    if found and had and (had.tree, had.parents, _bump_tag(had, app)) == (tree, (master,), tag):
        commit = found  # an earlier call pushed it
    else:
        commit = git.commit(tree, master, _bump_message(tag), *app)
    if dry_run:
        return None, commit
    if commit != found:
        if not git.push(commit, bump.BRANCH, found):
            now = git.remote_head(bump.BRANCH)
            if now == found:
                raise GitError(f"git push failed in {bump.REPO}")
            if now != commit:  # else it arrived, and only the answer got lost
                raise HeadMoved(bump.REPO, now, "bump")
        gh.pushed.append(bump.REPO)
    return _bump_pull(gh, tag, _bump_crates(git, before, tree)), commit


def _bump_pull(gh: Pulls, tag: str, crates: list[tuple[str, list[str], list[str]]]) -> int:
    title, body = bump.title(tag), bump.pr_text(tag, gh.config, crates)
    there = gh.open_pulls(bump.REPO, bump.BRANCH)
    if any((p.get("user") or {}).get("login") != gh.login or (p.get("base") or {}).get("ref") != BASE for p in there):
        raise PublishError("the branch of the bump has a PR that the pipeline did not open like this")
    if not there:
        return gh.open_pull(bump.REPO, bump.BRANCH, title, body, draft=False)
    n = int(there[0]["number"])
    if there[0].get("title") != title:
        # The earlier bump stopped, and a newer release goes on. What a person set stays and stops this one too.
        # Before the title changes, so that the next run tries it again if it fails.
        events = gh.hub.label_events(bump.REPO, n)
        if events.labelled_by.get("needs-human") == gh.login and "needs-human" not in events.removed_by:
            gh.hub.remove_label(bump.REPO, n, "needs-human")
    if (there[0].get("title"), (there[0].get("body") or "").replace("\r\n", "\n").strip()) != (title, body.strip()):
        gh.edit_pull(bump.REPO, n, title, body)
    return n


def _is_older(tag: str, manifest: str, repo: str) -> bool:
    """Whether the manifest pins a newer release of the repo. A commit has no order."""
    lines = manifest.splitlines()
    pinned = [m[4] for i in _dependency_lines(manifest, REPOS[repo]) if (m := _PIN.search(lines[i])) and m[1] == "tag"]
    if not _RELEASE.fullmatch(tag):
        return False
    return any(_RELEASE.fullmatch(p) and newer_tag(tag, p) != tag for p in pinned)


def _check_head(git: _Git, repo: str, head: str, master: str, pinned: Sequence[str]) -> None:
    """The manifests become master's. So the approved head may not have changed more than the
    pins in them: that would be lost, and nobody would see it."""
    bases = git._out("merge-base", "--all", head, master).split()
    if len(bases) != 1:
        raise PublishError(f"the PR in {repo} and master have more than one last common commit")
    olds, news = merging.entries(git._git, bases[0]), merging.entries(git._git, head)
    for path in olds.keys() | news.keys():
        old, new = olds.get(path), news.get(path)
        if not _is_manifest(path) or old == new:
            continue
        if old and new and old[0] == new[0] and old[0] in _REGULAR:
            before, after = _text(git.blob(old[1])), _text(git.blob(new[1]))
            if before is not None and after is not None and _unpinned(before, pinned) == _unpinned(after, pinned):
                continue
        raise PublishError(f"the PR in {repo} changed more than the pins in a manifest")


def _text(data: bytes) -> str | None:
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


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
    if s.proposal:
        parts.append(f"Approved [OpenSpec proposal](https://github.com/{config.repos[repo]}/blob/"
                     f"{s.proposal_head}/openspec/changes/{s.proposal}/proposal.md) "
                     f"at `{s.proposal_head[:12]}`. The implementation continues on this PR.")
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


def change_word(s: FixSet) -> str:
    """What the pipeline makes for the set, as the comments call it."""
    return "change" if s.kind == "feature" else "fix"


def started_text(s: FixSet, config: Config, first: Mapping[str, str] | None = None) -> str:
    return "\n\n".join([
        set_marker(started_key(s, first)),
        ("An automatic change for this feature request has started." if s.kind == "feature"
         else "An automatic fix for this issue has started.")
        + " Its pull requests stay drafts while CI, "
        "the proof and two reviews run on them. Opened so far:",
        "\n".join(_pr_list(s, config)),
        "This issue gets one more comment when they are ready for a maintainer, or when a person "
        "has to decide something.",
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def ready_text(s: FixSet, config: Config, landing: bool = False) -> str:
    """For the step `announce_ready`. Only with `landing` it offers the label `approved:merge`:
    without, the label does nothing."""
    ending = (
        "A maintainer reviews them and adds the label `approved:merge` to the first one, or merges "
        "them by hand, in this order."
        if landing
        else "A maintainer reviews them and merges them by hand, in this order."
    )
    return "\n\n".join([
        set_marker(comment_key(s, "announce_ready")),
        f"The automatic {change_word(s)} is ready for a maintainer. CI, the proof and both reviews are green "
        "on the newest commits of these pull requests:",
        "\n".join(_pr_list(s, config)),
        ending,
        DISCLAIMER,
    ]) + "\n"  # fmt: skip


def hand_over_text(
    s: FixSet, reason: str, config: Config, moved: Mapping[str, str | None] | None = None
) -> str:
    """For the step `hand_over`. `moved`: repo -> the commit that somebody else pushed."""
    parts = [
        set_marker(comment_key(s, "hand_over")),
        f"The automatic {change_word(s)} stopped, and a maintainer has to decide how it goes on.",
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
    except (PublishError, InvalidAnswer) as e:
        _output(refused=e.cause if isinstance(e, PublishError) else "lock" if isinstance(e, InvalidLock) else "patch")
        raise
    _output(lock="")
    print(f"Pushed {', '.join(gh.pushed) or 'nothing'}; the PRs {sorted(done.prs.values())} are up to date.")
    return 0


def _land(args: argparse.Namespace, runner: Runner, remote: Callable[[str], str] | None) -> int:
    args.out.mkdir(parents=True, exist_ok=True)  # before anything that may be a problem
    s = from_json(json.loads(args.set.read_text(encoding="utf-8")))
    pins = json.loads(args.pins)
    if not isinstance(pins, dict) or not all(isinstance(tag, str) for tag in pins.values()):
        raise PublishError("the pins have an unknown form")
    # Missing if the job with cargo found a conflict. That is not believed: this one merges too.
    lock = args.lock.read_bytes() if args.lock.is_file() else b""
    gh = Pulls(
        load_config(CONFIG_FILE), args.login, runner, work=args.work, remote=remote,
        token=os.environ.get("GH_TOKEN"), record=args.out / "heads.json",
    )  # fmt: skip
    repo = args.repo
    if s.heads.get(repo) != args.head:  # the file comes from an artifact, the head from `admit`
        raise ValueError(f"set.json has another head of the PR in {repo} than the first job found")
    try:
        commit = push_landing(gh, s, repo, args.master, pins, lock, dry_run=args.dry_run)
    except InvalidLock:
        if not lock:
            print("The job with cargo found a conflict, and this one finds none.", file=sys.stderr)
            return 1
        raise
    if args.dry_run:
        tags = " and ".join(f"{name} {tag}" for name, tag in pins.items())
        _show(
            f"The landing commit in {repo} merges `{args.master}` of master into `{s.heads[repo]}` and moves "
            f"the pins to {tags}. On top of the merge it changes", lock,
        )  # fmt: skip
    did = "Would push" if args.dry_run else "Pushed" if gh.pushed else "Found the earlier commit"
    print(f"{did} {commit} in {repo}.")
    return 0


def _bump(args: argparse.Namespace, runner: Runner, remote: Callable[[str], str] | None) -> int:
    args.out.mkdir(parents=True, exist_ok=True)
    gh = Pulls(
        load_config(CONFIG_FILE), args.login, runner, work=args.work, remote=remote, token=os.environ.get("GH_TOKEN")
    )
    lock = args.lock.read_bytes()
    try:
        number, commit = push_bump(gh, args.tag, args.master, args.head or None, lock, dry_run=args.dry_run)
    except AlreadyThere as e:
        print(f"Nothing to push: {e}.")
        if not args.dry_run:
            pr, head = e.left or (None, None)
            record = {"tag": args.tag, "pr": pr, "head": head, "already": True}
            (args.out / "bump.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
        return 0
    if args.dry_run:
        what = f"The bump is one commit on `{args.master}` of {BASE} and moves the {bump.UPSTREAM} pins to {args.tag}."
        _show(f"{what} It changes", lock)
        print(f"Would push {commit}.")
        return 0
    record = {"tag": args.tag, "pr": number, "head": commit}
    (args.out / "bump.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
    print(f"{'Pushed' if gh.pushed else 'Found the earlier commit'} {commit}, in the PR {number} of {bump.REPO}.")
    return 0


def _show(what: str, patch: bytes) -> None:
    """The commit of a dry run, in the summary of the run."""
    from bugpipe.cli import _append

    text = clean_output(patch.decode("utf-8", "replace")).strip("\n")
    text, cut = fit(text, DIFF_SHOWN, DIFF_SHOWN + 100, keep_end=False)
    _append("GITHUB_STEP_SUMMARY", f"{what}{' (cut)' if cut else ''}:\n\n{block(text, 'diff')}\n")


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
    p.set_defaults(call=_push)
    p = commands.add_parser("land", help="push the landing commit of a PR")
    p.add_argument("--set", type=Path, required=True, help="the set as sets.to_json writes it")
    p.add_argument("--repo", choices=[r for r in ORDER if r in _PINS], required=True, help="whose PR gets the commit")
    p.add_argument("--head", required=True, help="the head of the PR, as the first job found it")
    p.add_argument("--master", required=True, help="the commit of master to merge")
    p.add_argument("--pins", required=True, help='the tags to pin, as {"<repo>": "<tag>"}')
    p.add_argument("--lock", type=Path, required=True, help="the patch of land_merge.sh; it may be missing")
    p.add_argument("--out", type=Path, required=True, help="for heads.json or problem.txt")
    p.add_argument("--login", required=True)
    p.add_argument("--work", type=Path, required=True, help="an empty folder")
    p.add_argument("--dry-run", action="store_true", help="check and show the commit, and push nothing")
    p.set_defaults(call=_land)
    p = commands.add_parser("bump", help="push the bump of the formats pins in functions and open its PR")
    p.add_argument("--tag", required=True, help="the release to pin")
    p.add_argument("--master", required=True, help="the commit of master to start from")
    p.add_argument("--head", default="", help="the recorded head of the open PR, empty if there is none")
    p.add_argument("--lock", type=Path, required=True, help="the patch of land_merge.sh")
    p.add_argument("--out", type=Path, required=True, help="for bump.json or problem.txt")
    p.add_argument("--login", required=True)
    p.add_argument("--work", type=Path, required=True, help="an empty folder")
    p.add_argument("--dry-run", action="store_true", help="check and show the commit, and push nothing")
    p.set_defaults(call=_bump)
    args = parser.parse_args(argv)
    try:
        return args.call(args, runner, remote)
    except (HeadMoved, PublishError, InvalidAnswer, GhError, GitError, WrongLogin, ValueError, OSError) as e:
        # InvalidPatch and InvalidLock are InvalidAnswer. No message holds text of others.
        print(e, file=sys.stderr)
        if args.command in ("land", "bump") and isinstance(e, (HeadMoved, PublishError, InvalidLock)):
            # The others, like NoIndex and GitError, say nothing about the PR.
            (args.out / "problem.txt").write_text(landing_problem(e) + "\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())
