"""publish_set: branches, commits, PRs and answers of a set.

Nothing here talks to GitHub: the remotes are bare repositories in a folder, and the API is
the fake `gh`.
"""

import json
import re
import subprocess
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from bugpipe.cli import CONFIG_FILE
from bugpipe.codex import answer_marker
from bugpipe.comment import DISCLAIMER
from bugpipe.config import load_config
from bugpipe.fix_answer import FixAnswer, PrText, Reply
from bugpipe.github import GhError, api
from bugpipe.patch import InvalidPatch
from bugpipe.proof import patch_digest
from bugpipe.pulls import (
    ORDER,
    PR_MARKER,
    GitError,
    HeadMoved,
    InvalidLock,
    NeedsLock,
    PublishError,
    Pulls,
    check_lock,
    hand_over_text,
    main,
    publish_set,
    ready_text,
    set_comment,
    set_marker,
)
from bugpipe.repin import repin
from bugpipe.reviews import Finding
from bugpipe.sets import FixSet, new_set, to_json
from fake_gh import FakeGh, http_error, pages
from source_repo import TAKE_PATCH, git, git_env

CONFIG = load_config(CONFIG_FILE)
LOGIN = CONFIG.app
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
BRANCH = "bugfix/polars-bio-7"
URLS = {
    "formats": "https://github.com/biodatageeks/datafusion-bio-formats.git",
    "functions": "https://github.com/biodatageeks/datafusion-bio-functions.git",
}
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
TAG = "1" * 40
FORMATS_TAG = f"git+{URLS['formats']}?tag=v1.17.0#{TAG}"
FUNCTIONS_TAG = f"git+{URLS['functions']}?tag=v0.27.0#{TAG}"


def locked(*packages):
    text = "version = 4\n"
    for name, version, source in packages:
        text += f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
        if source:
            text += f'source = "{source}"\n'
    return text


FILES = {
    "formats": {
        "Cargo.toml": '[workspace]\nmembers = ["datafusion/bio-format-core"]\n',
        "datafusion/bio-format-core/Cargo.toml": (
            '[package]\nname = "datafusion-bio-format-core"\nversion = "1.17.0"\n'
        ),
        "datafusion/bio-format-core/src/lib.rs": "old\n",
    },
    "functions": {
        "Cargo.toml": '[workspace]\nmembers = ["datafusion/bio-function-seq"]\n',
        "datafusion/bio-function-seq/Cargo.toml": (
            '[package]\nname = "datafusion-bio-function-seq"\nversion = "0.27.0"\n\n[dependencies]\n'
            f'datafusion-bio-format-core = {{ git = "{URLS["formats"]}", tag = "v1.17.0" }}\n'
        ),
        "datafusion/bio-function-seq/src/lib.rs": "old\n",
        "Cargo.lock": locked(
            ("datafusion-bio-format-core", "1.17.0", FORMATS_TAG),
            ("datafusion-bio-function-seq", "0.27.0", None),
        ),
    },
    "polars-bio": {
        "Cargo.toml": (
            '[package]\nname = "polars_bio"\nversion = "0.38.0"\n\n[dependencies]\narrow = "59.3.2"\n'
            f'datafusion-bio-format-bed = {{ git = "{URLS["formats"]}", tag = "v1.17.0" }}\n'
            f'datafusion-bio-format-core = {{ git = "{URLS["formats"]}", tag = "v1.17.0" }}\n'
            f'datafusion-bio-function-seq = {{ git = "{URLS["functions"]}", tag = "v0.27.0" }}\n'
        ),
        "Cargo.lock": locked(
            ("arrow", "59.3.2", CRATES_IO),
            ("datafusion-bio-format-bed", "1.17.0", FORMATS_TAG),
            ("datafusion-bio-format-core", "1.17.0", FORMATS_TAG),
            ("datafusion-bio-function-seq", "0.27.0", FUNCTIONS_TAG),
            ("polars_bio", "0.38.0", None),
        ),
        "polars_bio/__init__.py": "old\n",
        "tests/test_old.py": "def test_old():\n    pass\n",
    },
}
FIXES = {
    "formats": {
        "datafusion/bio-format-core/src/lib.rs": "new\n",
        "datafusion/bio-format-core/tests/new_test.rs": "#[test]\nfn new() {}\n",
    },
    "functions": {
        "datafusion/bio-function-seq/src/lib.rs": "new\n",
        "datafusion/bio-function-seq/tests/new_test.rs": "#[test]\nfn new() {}\n",
    },
    "polars-bio": {
        "polars_bio/__init__.py": "new\n",
        "tests/test_new.py": "def test_new():\n    pass\n",
    },
}
HOSTILE = (
    "@mwiewior and @codex review <img src=x> [click](http://evil.example) fixes #123, "
    "owner/repo#45, cli/cli/issues/1 </details> ``` $x$ \x1b[31m red\u202e - [x] done"
)
CLOSING = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\W+(?:[\w.-]+/[\w.-]+)?#\d")


class Hub(FakeGh):
    """The API of the three repositories: PRs, comments on them and on issue 7, replies in threads."""

    def __init__(self):
        super().__init__({})
        self.short = {full: short for short, full in CONFIG.repos.items()}
        self.pulls = {}  # (repo, number) -> the PR as GitHub gives it
        self.comments = {}  # (repo, number) -> comments of an issue or a PR
        self.review_comments = {}  # (repo, number) -> comments on lines
        self.ids = iter(range(1000, 100_000))
        self.poster = LOGIN
        self.tags = {}  # (repo, tag) -> its commit
        self.off_master = set()  # commits that are not in the history of master
        self.refuse_label = False
        self.label_events = {}  # (repo, number) -> events of labels, as in REST
        self.removed = []  # (repo, number, label)

    def answer(self, method, path, payload):
        if path == "graphql":
            args = self.calls[-1][2]
            assert any("convertPullRequestToDraft" in a for a in args)
            node = next(a.removeprefix("id=") for a in args if a.startswith("id="))
            (pr,) = [p for p in self.pulls.values() if p["node_id"] == node]
            pr["draft"] = True
            return {"data": {"convertPullRequestToDraft": {"pullRequest": {"isDraft": True}}}}
        if path.startswith("users/"):
            assert unquote(path.removeprefix("users/")) == LOGIN
            return {"login": LOGIN, "id": 99}
        m = re.fullmatch(r"repos/([^/]+/[^/?]+)(.*)", path)
        repo, rest = self.short[m[1]], m[2]
        if (method, rest) == ("GET", ""):
            return {"default_branch": "master"}
        if method == "GET" and (found := re.fullmatch(r"/git/ref/tags/(.+)", rest)):
            return {"object": {"type": "commit", "sha": self.tags[repo, found[1]]}}
        if method == "GET" and (found := re.fullmatch(r"/compare/([0-9a-f]{40})\.\.\.master\?per_page=1", rest)):
            return {"status": "diverged" if found[1] in self.off_master else "ahead"}
        if method == "GET" and rest.startswith("/pulls?"):
            query = parse_qs(urlsplit(path).query)
            owner, _, ref = query["head"][0].partition(":")
            assert owner == "biodatageeks" and query["state"] == ["open"]
            return [
                p for (r, _), p in self.pulls.items()
                if r == repo and p["head"]["ref"] == ref and p["state"] == "open"
            ]  # fmt: skip
        if (method, rest) == ("POST", "/pulls"):
            n = 100 + sum(r == repo for r, _ in self.pulls)
            # Only the bump is no draft: nobody has to finish it.
            assert payload["draft"] is (payload["head"] != "pipeline/bump-formats") and payload["base"] == "master"
            self.pulls[repo, n] = {
                "number": n, "node_id": f"PR_{repo}_{n}", "state": "open", "draft": payload["draft"],
                "title": payload["title"], "body": payload["body"],
                "head": {"ref": payload["head"], "repo": {"full_name": m[1]}}, "base": {"ref": payload["base"]},
                "user": {"login": self.poster},
            }  # fmt: skip
            return self.pulls[repo, n]
        if method == "GET" and (found := re.fullmatch(r"/issues/(\d+)/events\?per_page=100", rest)):
            return pages(self.label_events.get((repo, int(found[1])), []))
        if method == "DELETE" and (found := re.fullmatch(r"/issues/(\d+)/labels/(.+)", rest)):
            if self.refuse_label:
                return http_error(502, "Bad Gateway")
            self.removed.append((repo, int(found[1]), found[2]))
            return []
        if found := re.fullmatch(r"/pulls/(\d+)", rest):
            pr = self.pulls[repo, int(found[1])]
            if method == "PATCH":
                assert set(payload) == {"title", "body"}
                pr.update(payload)
            return pr
        if found := re.fullmatch(r"/(issues|pulls)/(\d+)/comments\?per_page=100", rest):
            store = self.comments if found[1] == "issues" else self.review_comments
            return pages(list(store.get((repo, int(found[2])), [])))
        if method == "POST" and (found := re.fullmatch(r"/issues/(\d+)/comments", rest)):
            return self._add(self.comments, repo, int(found[1]), payload["body"])
        if method == "POST" and (found := re.fullmatch(r"/pulls/(\d+)/comments/(\d+)/replies", rest)):
            return self._add(self.review_comments, repo, int(found[1]), payload["body"], int(found[2]))
        if method == "PATCH" and (found := re.fullmatch(r"/issues/comments/(\d+)", rest)):
            (comment,) = [c for cs in self.comments.values() for c in cs if c["id"] == int(found[1])]
            comment["body"] = payload["body"]
            return comment
        raise AssertionError((method, path))

    def _add(self, store, repo, n, body, reply_to=None):
        c = {"id": next(self.ids), "user": {"login": self.poster}, "body": body, "in_reply_to_id": reply_to}
        store.setdefault((repo, n), []).append(c)
        return c


@dataclass
class World:
    root: Path
    hub: Hub
    bare: dict = field(default_factory=dict)
    base: dict = field(default_factory=dict)
    made: list = field(default_factory=list)
    count: int = 0

    def remote(self, repo):
        return f"file://{self.bare[repo]}"

    def pulls(self):
        """What one job has: its own empty folder."""
        self.count += 1
        work = self.root / f"work-{self.count}"
        gh = Pulls(CONFIG, LOGIN, self.hub, work=work, remote=self.remote, record=self.root / "heads.json")
        self.made.append(gh)
        return gh

    def pushes(self):
        return [repo for gh in self.made for repo in gh.pushed]

    def record(self):
        return json.loads((self.root / "heads.json").read_text())

    def bare_git(self, repo, *args):
        return git("--git-dir", self.bare[repo], *args, cwd=self.root).strip()

    def head(self, repo):
        return self.bare_git(repo, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BRANCH}") or None

    def show(self, repo, rev, path):
        return git("--git-dir", self.bare[repo], "show", f"{rev}:{path}", cwd=self.root)

    def parents(self, repo, rev):
        return self.bare_git(repo, "log", "-1", "--format=%P", rev).split()

    def tree(self, repo, rev):
        return self.bare_git(repo, "rev-parse", f"{rev}^{{tree}}")

    def clone(self, repo, rev):
        self.count += 1
        tree = self.root / f"clone-{self.count}"
        git("clone", "--quiet", self.bare[repo], tree, cwd=self.root)
        git("checkout", "--quiet", "--detach", rev, cwd=tree)
        return tree

    def patch(self, repo, changes):
        """The patch as scripts/take_patch.sh writes it."""
        tree = self.clone(repo, self.base[repo])
        for path, text in changes.items():
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_text(text)
        out = self.root / f"patches-{self.count}"
        subprocess.run([TAKE_PATCH, repo, tree, tree / ".git", out], check=True, env=git_env())
        return out / f"{repo}.patch"

    def lock(self, repo, patch, pins, edit=None):
        """What scripts/lock_pins.sh gives, without cargo: the pins and the sources of their crates."""
        tree = self.clone(repo, self.base[repo])
        git("apply", patch, cwd=tree)
        git("add", "--all", cwd=tree)
        git("commit", "--quiet", "-m", "patch", cwd=tree)
        for toml in tree.rglob("Cargo.toml"):
            text = toml.read_text()
            for r, sha in pins.items():
                if URLS[r] in text:
                    text = repin(text, sha if r == "formats" else None, sha if r == "functions" else None)
            toml.write_text(text)
        lock = tree / "Cargo.lock"
        text = lock.read_text()
        for r, sha in pins.items():
            text = re.sub(
                rf'source = "git\+{re.escape(URLS[r])}\?[^"]*"', f'source = "git+{URLS[r]}?rev={sha}#{sha}"', text
            )
        lock.write_text(text)
        if edit:
            edit(tree)
        out = self.root / f"lock-{self.count}.patch"
        out.write_text(git("diff", "--full-index", cwd=tree))
        return out

    def push_as_somebody(self, repo, rev, message="by hand", who=None):
        """A commit of a person on the branch. `who`: (name, email) as both author and committer."""
        tree = self.clone(repo, rev)
        (tree / "by-hand.txt").write_text("x\n")
        git("add", "--all", cwd=tree)
        name, email = who or ("Somebody", "somebody@example.com")  # a CI runner has no identity
        env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
               "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}  # fmt: skip
        subprocess.run(["git", "commit", "--quiet", "-m", message], cwd=tree, check=True, env=git_env() | env)
        git("push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
        return git("rev-parse", "HEAD", cwd=tree).strip()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path.resolve(), Hub())
    for repo, files in FILES.items():
        init = w.root / "init" / repo
        for path, text in files.items():
            (init / path).parent.mkdir(parents=True, exist_ok=True)
            (init / path).write_text(text)
        git("init", "--quiet", "--initial-branch=master", cwd=init)
        git("add", "--all", cwd=init)
        git("commit", "--quiet", "-m", "start", cwd=init)
        bare = w.root / "remote" / f"{repo}.git"
        git("clone", "--quiet", "--bare", init, bare, cwd=w.root)
        git("--git-dir", bare, "config", "uploadpack.allowAnySHA1InWant", "true", cwd=w.root)
        w.bare[repo] = bare
        w.base[repo] = git("rev-parse", "HEAD", cwd=init).strip()
    return w


def a_set(world) -> FixSet:
    return new_set("polars-bio", 7, "M", dict(world.base), NOW)


def answer(repos, title="Keep the last row", problem="The reader drops the last row.",
           changes=("Read until the end.",), siblings=(), replies=()):  # fmt: skip
    return FixAnswer(
        {r: PrText(title, problem, tuple(changes)) for r in repos}, (), tuple(siblings), tuple(replies), None
    )


def publish(world, s, a, patches, findings=()):
    """publish_set as the jobs call it: again after each lockfile, until it is done."""
    locks = {}
    while True:
        try:
            return publish_set(world.pulls(), s, a, patches, locks, findings)
        except NeedsLock as e:
            assert e.repo not in locks
            locks[e.repo] = world.lock(e.repo, patches[e.repo], e.pins)


def round_one(world, repos=("formats", "polars-bio")):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in repos}
    a = answer(patches)
    return s, a, patches, publish(world, s, a, patches)


def assert_inert(text):
    """Nothing in it formats, links, notifies or hides."""
    assert not re.search(r"@\w", text) and "@codex" not in text
    assert "<img" not in text and "</details>" not in text
    assert "\x1b" not in text and "\u202e" not in text
    assert not re.search(r"(?<!\\)\[", text)
    assert not re.search(r"(?i)(https?|ftp)://", text)
    assert not CLOSING.search(text)


# --- pushes ---


def test_upstream_is_pushed_first_and_polars_bio_waits_for_its_lockfile(world):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    a = answer(patches)
    with pytest.raises(NeedsLock) as e:
        publish_set(world.pulls(), s, a, patches)
    formats = world.head("formats")
    assert world.pushes() == ["formats"] and world.head("polars-bio") is None
    assert (e.value.repo, e.value.pins) == ("polars-bio", {"formats": formats})
    assert e.value.done.heads == {"formats": formats} and e.value.done.prs == {"formats": 100}
    # Written right after the push, so that a run that is cut off can be repaired.
    record = world.record()
    assert (record["lock"], record["pins"], record["complete"]) == ("polars-bio", {"formats": formats}, False)
    assert (record["prs"], record["heads"], record["round"]) == ({"formats": 100}, {"formats": formats}, 1)
    assert world.parents("formats", formats) == [world.base["formats"]]
    assert world.show("formats", formats, "datafusion/bio-format-core/src/lib.rs") == "new\n"

    lock = world.lock("polars-bio", patches["polars-bio"], e.value.pins)
    done = publish_set(world.pulls(), s, a, patches, {"polars-bio": lock})
    pb = world.head("polars-bio")
    assert world.pushes() == ["formats", "polars-bio"] and world.head("formats") == formats
    assert done == replace(s, prs={"formats": 100, "polars-bio": 100}, heads={"formats": formats, "polars-bio": pb})
    assert world.parents("polars-bio", pb) == [world.base["polars-bio"]]
    assert world.show("polars-bio", pb, "polars_bio/__init__.py") == "new\n"
    record = world.record()
    assert record["complete"] and record["lock"] is None
    assert (record["prs"], record["heads"]) == (dict(done.prs), dict(done.heads))
    assert record["digest"] == patch_digest({r: patches[r].read_bytes() for r in patches})
    # By the App, with the title of the PR. No issue number: each push would show on the issue.
    log = world.bare_git("polars-bio", "log", "-1", "--format=%an%n%ae%n%cn%n%B", pb).splitlines()
    assert log[:4] == [LOGIN, f"99+{LOGIN}@users.noreply.github.com", LOGIN, "Keep the last row"]
    assert not any("#" in line for line in log)


def test_the_pins_of_both_repos_name_the_heads_of_their_prs(world):
    _, _, _, done = round_one(world, ORDER)
    formats, functions, pb = (done.heads[r] for r in ORDER)
    assert world.pushes() == ["formats", "functions", "polars-bio"]
    seq = world.show("functions", functions, "datafusion/bio-function-seq/Cargo.toml")
    assert f'rev = "{formats}"' in seq and "tag =" not in seq
    assert f"?rev={formats}#{formats}" in world.show("functions", functions, "Cargo.lock")
    toml = world.show("polars-bio", pb, "Cargo.toml")
    assert toml.count(f'rev = "{formats}"') == 2 and toml.count(f'rev = "{functions}"') == 1
    lock = world.show("polars-bio", pb, "Cargo.lock")
    assert lock.count(f"?rev={formats}#{formats}") == 2 and lock.count(f"?rev={functions}#{functions}") == 1
    assert "tag =" not in toml and "?tag=" not in lock


def test_the_patches_are_checked_again_before_anything_is_pushed(world):
    s = a_set(world)
    bad = FIXES["polars-bio"] | {".github/workflows/x.yml": "on: push\n"}
    patches = {"formats": world.patch("formats", FIXES["formats"]), "polars-bio": world.patch("polars-bio", bad)}
    with pytest.raises(InvalidPatch):
        publish_set(world.pulls(), s, answer(patches), patches)
    assert world.head("formats") is None and world.hub.writes == []


def test_git_runs_no_hook_or_filter_of_the_machine_or_the_repo(world, monkeypatch):
    # The starting point has the attributes of Git LFS, like functions.
    tree = world.clone("formats", world.base["formats"])
    (tree / ".gitattributes").write_text("* filter=lfs diff=lfs merge=lfs\n")
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "lfs", cwd=tree)
    git("push", "--quiet", "origin", "HEAD:refs/heads/master", cwd=tree)
    world.base["formats"] = git("rev-parse", "HEAD", cwd=tree).strip()
    patches = {"formats": world.patch("formats", FIXES["formats"])}
    # From here on, the machine runs a program for every hook and filter.
    mark = world.root / "ran"
    hooks = world.root / "hooks"
    hooks.mkdir()
    for hook in ("pre-push", "post-commit", "reference-transaction", "post-checkout", "pre-auto-gc"):
        (hooks / hook).write_text(f"#!/bin/sh\necho {hook} >> {mark}\n")
        (hooks / hook).chmod(0o755)
    home = world.root / "home"
    home.mkdir()
    run = f"sh -c 'echo filter >> {mark}; cat'"
    (home / ".gitconfig").write_text(
        f'[core]\n\thooksPath = {hooks}\n[filter "lfs"]\n\tclean = {run}\n\tsmudge = {run}\n'
        f"\tprocess = {run}\n\trequired = true\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.hooksPath={hooks}'")
    done = publish_set(world.pulls(), a_set(world), answer(patches), patches)
    assert not mark.exists()
    assert world.show("formats", done.heads["formats"], "datafusion/bio-format-core/src/lib.rs") == "new\n"
    git_env = world.made[-1].git("formats")._env
    assert git_env["GIT_LFS_SKIP_SMUDGE"] == "1" and "GIT_CONFIG_PARAMETERS" not in git_env


def test_a_moved_head_stops_the_round_before_anything_is_pushed_or_written(world):
    s, a, patches, done = round_one(world)
    world.push_as_somebody("polars-bio", done.heads["polars-bio"])
    moved = world.head("polars-bio")
    writes, pushes = len(world.hub.writes), world.pushes()
    finding = Finding("codex-555", "formats", "x.rs", 1, "blocking", "It drops a row.")
    newer = FIXES["formats"] | {"datafusion/bio-format-core/src/lib.rs": "newer\n"}
    patches = patches | {"formats": world.patch("formats", newer)}
    a = answer(patches, replies=[Reply("codex-555", "fixed", "Read to the end.")])
    with pytest.raises(HeadMoved) as e:
        publish_set(world.pulls(), replace(done, round=2), a, patches, {}, [finding])
    assert (e.value.repo, e.value.found) == ("polars-bio", moved)
    assert world.head("formats") == done.heads["formats"] and world.head("polars-bio") == moved
    assert world.pushes() == pushes and len(world.hub.writes) == writes


def test_a_branch_that_somebody_else_made_is_not_taken_over(world):
    world.push_as_somebody("polars-bio", world.base["polars-bio"])
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    with pytest.raises(HeadMoved):
        publish_set(world.pulls(), a_set(world), answer(patches), patches)
    assert world.head("formats") is None and world.hub.writes == []


def test_a_second_round_edits_the_prs_and_keeps_them_drafts(world):
    _, _, patches, done = round_one(world)
    world.hub.pulls["formats", 100]["draft"] = False  # somebody marked it as ready
    newer = FIXES["polars-bio"] | {"polars_bio/__init__.py": "newer\n"}
    patches = patches | {"polars-bio": world.patch("polars-bio", newer)}
    done2 = publish(world, replace(done, round=2), answer(patches, title="Keep every row"), patches)
    assert done2.prs == done.prs and len(world.hub.pulls) == 2
    assert [p for m, p, _ in world.hub.writes if m == "POST" and p.endswith("/pulls")] == [
        "repos/biodatageeks/datafusion-bio-formats/pulls", "repos/biodatageeks/polars-bio/pulls",
    ]  # fmt: skip
    assert done2.heads["formats"] == done.heads["formats"]  # nothing new there
    pb = done2.heads["polars-bio"]
    assert world.parents("polars-bio", pb) == [done.heads["polars-bio"]]  # on top, never rewritten
    assert world.show("polars-bio", pb, "polars_bio/__init__.py") == "newer\n"
    assert f'rev = "{done.heads["formats"]}"' in world.show("polars-bio", pb, "Cargo.toml")
    assert all(p["draft"] for p in world.hub.pulls.values())
    assert {p["title"] for p in world.hub.pulls.values()} == {"Keep every row"}
    assert len(world.hub.comments["polars-bio", 7]) == 1  # one comment when the set started


def test_a_repeated_call_for_the_same_round_pushes_and_opens_nothing(world):
    s, a, patches, done = round_one(world)
    pulls = {k: dict(v) for k, v in world.hub.pulls.items()}
    assert publish(world, s, a, patches) == done
    assert world.pushes() == ["formats", "polars-bio"]
    assert world.hub.pulls == pulls and len(world.hub.comments["polars-bio", 7]) == 1


def test_an_own_commit_with_other_content_is_not_taken_for_this_round(world):
    """It is the push of an earlier run whose end was never recorded: the round pushes on top."""
    s, _, patches, done = round_one(world)
    other = {r: world.patch(r, FIXES[r] | {"README.md": "x\n"}) for r in patches}
    again = publish(world, s, answer(other), other)
    for r in patches:
        assert again.heads[r] != done.heads[r]
        assert world.parents(r, again.heads[r]) == [done.heads[r]]
        assert world.show(r, again.heads[r], "README.md") == "x\n"


# --- a push that the set's record does not know (polars-bio#541) ---

APP = (LOGIN, f"99+{LOGIN}@users.noreply.github.com")


def test_a_retry_adopts_the_push_of_an_earlier_run_that_was_never_recorded(world):
    """polars-bio#541: round 1 pushed and opened its PR, but its end was not recorded, so the
    set still has no PR and no head. Three retries failed on that commit, and the set was
    handed over. Once a maintainer lets it go on, the next run pushes on top of it."""
    from bugpipe import loop
    from bugpipe.sets import after, next_step

    s = a_set(world)
    first = {"polars-bio": world.patch("polars-bio", FIXES["polars-bio"])}
    publish(world, s, answer(first), first)
    lost = world.head("polars-bio")
    assert len(world.hub.comments["polars-bio", 7]) == 1
    # The record as the scan left it: no PR, no head, three runs that did not work.
    stuck = replace(s, status="needs_human", stopped_in="fixing", attempts=3, started=None, hand_overs=1)
    seen = replace(loop.neutral_facts(stuck), running=False, removed_by={"needs-human": "mwiewior"})
    assert next_step(stuck, seen, CONFIG, NOW)[0] == "start_fix_round"
    s = after(stuck, "start_fix_round", seen, CONFIG, NOW)
    assert (s.round, s.prs, s.heads) == (1, {}, {})

    retry = {"polars-bio": world.patch("polars-bio", FIXES["polars-bio"] | {"README.md": "retry\n"})}
    done = publish(world, s, answer(retry), retry)
    head = done.heads["polars-bio"]
    assert head != lost and world.head("polars-bio") == head
    assert world.parents("polars-bio", head) == [lost]  # on top: the PR keeps its history
    assert world.show("polars-bio", head, "README.md") == "retry\n"
    assert world.tree("polars-bio", head) != world.tree("polars-bio", lost)
    assert done.prs == {"polars-bio": 100} and len(world.hub.pulls) == 1  # the PR of the first run
    assert len(world.hub.comments["polars-bio", 7]) == 1  # the issue heard of the set once
    assert world.record()["heads"] == {"polars-bio": head} and world.record()["complete"]


def test_a_base_that_is_not_on_master_is_refused_before_anything_is_written(world):
    s = a_set(world)
    patches = {"polars-bio": world.patch("polars-bio", FIXES["polars-bio"])}
    world.hub.off_master.add(s.base["polars-bio"])
    with pytest.raises(PublishError, match="starting point in polars-bio is not on its master"):
        publish(world, s, answer(patches), patches)
    assert world.pushes() == [] and not world.hub.pulls and not world.hub.comments


@pytest.mark.parametrize("repo", ["formats", "functions"])
def test_the_base_of_a_repo_without_a_patch_must_be_on_master_too(world, repo):
    """heads.json records it, and the next round checks it out beside Claude's login."""
    s = a_set(world)
    patches = {"polars-bio": world.patch("polars-bio", FIXES["polars-bio"])}
    world.hub.off_master.add(s.base[repo])
    with pytest.raises(PublishError, match=f"starting point in {repo} is not on its master"):
        publish(world, s, answer(patches), patches)
    assert world.pushes() == [] and not world.hub.pulls and not world.hub.comments


def test_github_is_asked_once_about_each_base(world, monkeypatch):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    asked, real = [], api

    def count(runner, method, path, *a, **kw):
        if "/compare/" in path:
            asked.append(path)
        return real(runner, method, path, *a, **kw)

    monkeypatch.setattr("bugpipe.pulls.api", count)
    gh = world.pulls()
    for _ in range(2):  # the second call is the stage with the lockfile
        with pytest.raises(NeedsLock):
            publish_set(gh, s, answer(patches), patches)
    assert len(asked) == len(set(asked)) == len(s.base) == 3


def test_no_answer_about_the_base_is_no_refusal(world, monkeypatch):
    s = a_set(world)
    patches = {"polars-bio": world.patch("polars-bio", FIXES["polars-bio"])}
    real = api

    def down(runner, method, path, *a, **kw):
        if "/compare/" in path:
            raise GhError(1, "compare", 502)
        return real(runner, method, path, *a, **kw)

    monkeypatch.setattr("bugpipe.pulls.api", down)
    with pytest.raises(GhError):
        publish(world, s, answer(patches), patches)
    assert world.pushes() == []
    monkeypatch.undo()  # the next run of the same set works
    assert publish(world, s, answer(patches), patches).heads["polars-bio"] == world.head("polars-bio")


def test_unrecorded_pushes_in_repos_that_pin_each_other_are_adopted_across_the_lockfile_stages(world):
    """Each stage of the retry sees its own commit on top of the lost one, and pushes nothing twice."""
    s, _, _, lost = round_one(world)
    changes = {r: FIXES[r] | {"README.md": "retry\n"} for r in lost.heads}
    retry = {r: world.patch(r, changes[r]) for r in lost.heads}
    before = len(world.pushes())
    done = publish(world, s, answer(retry), retry)  # `s`: the record never knew `lost`
    assert world.pushes()[before:] == ["formats", "polars-bio"]
    for r in lost.heads:
        assert world.parents(r, done.heads[r]) == [lost.heads[r]]
    assert f'rev = "{done.heads["formats"]}"' in world.show("polars-bio", done.heads["polars-bio"], "Cargo.toml")
    assert done.prs == lost.prs


@pytest.mark.parametrize(
    "repos, changed", [(("formats", "polars-bio"), ()), (ORDER, ("polars-bio",))], ids=["disputes", "three-repos"]
)
def test_repos_that_pin_an_adopted_one_move_with_it(world, repos, changed):
    """Round 2 pushed formats and was lost. Its retry leaves formats as the record has it, so
    formats gets one more commit, and whoever pins formats must name that one."""
    _, _, patches, done = round_one(world, repos)
    s = replace(done, round=2)
    newer = patches | {"formats": world.patch("formats", FIXES["formats"] | {"README.md": "lost\n"})}
    with pytest.raises(NeedsLock):  # the run ended before its first lockfile
        publish_set(world.pulls(), s, answer(newer), newer)
    lost = world.head("formats")
    assert lost != done.heads["formats"]
    retry = patches | {r: world.patch(r, FIXES[r] | {"README.md": "retry\n"}) for r in changed}
    again = publish(world, s, answer(retry), retry)
    formats = again.heads["formats"]
    assert world.parents("formats", formats) == [lost]
    assert world.tree("formats", formats) == world.tree("formats", done.heads["formats"])
    manifests = {"functions": "datafusion/bio-function-seq/Cargo.toml", "polars-bio": "Cargo.toml"}
    for r in repos[1:]:
        for path in (manifests[r], "Cargo.lock"):
            text = world.show(r, again.heads[r], path)
            assert formats in text and lost not in text and done.heads["formats"] not in text
    if "functions" in repos:
        assert again.heads["functions"] in world.show("polars-bio", again.heads["polars-bio"], "Cargo.toml")
    before = len(world.pushes())
    assert publish(world, s, answer(retry), retry) == again and len(world.pushes()) == before


def test_the_same_content_as_the_unrecorded_push_is_not_pushed_again(world):
    s, a, patches, lost = round_one(world)
    before = len(world.pushes())
    assert publish(world, s, a, patches).heads == lost.heads
    assert len(world.pushes()) == before


@pytest.mark.parametrize(
    "who, message",
    [
        (None, "by hand\n\nBug-pipeline-set: polars-bio 7\nBug-pipeline-round: 1\n"),  # a person's trailers
        (APP, "by hand"),  # the App's name, but no trailers of the set
        (APP, "by hand\n\nBug-pipeline-set: polars-bio 8\nBug-pipeline-round: 1\n"),  # another set
        (APP, "by hand\n\nBug-pipeline-set: polars-bio 7\nBug-pipeline-round: 2\n"),  # a later round
        (APP, "by hand\n\nBug-pipeline-set: polars-bio 7\nBug-pipeline-round: \u00b2\n"),  # no number
    ],
)
def test_a_commit_that_is_not_the_pipeline_s_own_still_stops_the_round(world, who, message):
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    moved = world.push_as_somebody("polars-bio", world.base["polars-bio"], message, who)
    with pytest.raises(HeadMoved) as e:
        publish_set(world.pulls(), a_set(world), answer(patches), patches)
    assert (e.value.repo, e.value.found) == ("polars-bio", moved)
    assert world.head("formats") is None and world.hub.writes == []


def test_a_person_s_commit_on_top_of_an_unrecorded_push_still_stops_the_round(world):
    s, _, patches, lost = round_one(world)
    moved = world.push_as_somebody("polars-bio", lost.heads["polars-bio"])
    writes, pushes = len(world.hub.writes), world.pushes()
    other = {r: world.patch(r, FIXES[r] | {"README.md": "x\n"}) for r in patches}
    with pytest.raises(HeadMoved) as e:
        publish_set(world.pulls(), s, answer(other), other)
    assert (e.value.repo, e.value.found) == ("polars-bio", moved)
    assert world.head("polars-bio") == moved and world.head("formats") == lost.heads["formats"]
    assert world.pushes() == pushes and len(world.hub.writes) == writes


def test_a_branch_reset_to_an_older_own_commit_still_stops_the_round(world):
    """Only commits on top of the recorded head are adopted, never a branch that went back."""
    _, _, patches, done = round_one(world)
    newer = FIXES["polars-bio"] | {"polars_bio/__init__.py": "newer\n"}
    patches = patches | {"polars-bio": world.patch("polars-bio", newer)}
    done2 = publish(world, replace(done, round=2), answer(patches), patches)
    world.bare_git("polars-bio", "update-ref", f"refs/heads/{BRANCH}", done.heads["polars-bio"])
    with pytest.raises(HeadMoved):
        publish_set(world.pulls(), replace(done2, round=3), answer(patches), patches)


def test_a_round_that_only_disputes_pushes_an_empty_commit(world):
    _, a, patches, done = round_one(world)
    done2 = publish_set(world.pulls(), replace(done, round=2), a, patches)  # no lockfile needed
    assert done2.heads["formats"] == done.heads["formats"]
    old, new = done.heads["polars-bio"], done2.heads["polars-bio"]
    assert new != old and world.parents("polars-bio", new) == [old]
    assert world.tree("polars-bio", new) == world.tree("polars-bio", old)


def test_codex_gets_its_answer_and_a_new_commit_to_look_at_once(world):
    _, _, patches, done = round_one(world)
    world.hub.review_comments["formats", 100] = [
        {"id": 555, "user": {"login": "chatgpt-codex-connector[bot]"}, "body": "P1", "in_reply_to_id": None}
    ]
    findings = [
        Finding("codex-555", "formats", "x.rs", 1, "blocking", "It drops a row."),
        Finding("codex-review-77", "polars-bio", "", None, "blocking", "No test."),
        Finding("claude-101", "polars-bio", "y.py", 2, "blocking", "Too weak."),
    ]
    replies = [
        Reply("codex-555", "disputed", HOSTILE),
        Reply("codex-review-77", "fixed", "There is one now."),
        Reply("claude-101", "fixed", "Stronger now."),
    ]
    a = answer(patches, replies=replies)
    s2 = replace(done, round=2)
    for _ in range(2):  # the second time, as a job that is started again
        done2 = publish(world, s2, a, patches, findings)
        thread = [c for c in world.hub.review_comments["formats", 100] if c["in_reply_to_id"] == 555]
        assert len(thread) == 1
        first, _, rest = thread[0]["body"].partition("\n")
        assert first == answer_marker("codex-555", "disputed")
        assert_inert(rest)
        on_pr = world.hub.comments["polars-bio", 100]
        assert [c["body"].partition("\n")[0] for c in on_pr] == [answer_marker("codex-review-77", "fixed")]
    # formats gets an empty commit for Codex to look at again, and polars-bio pins it.
    f2 = done2.heads["formats"]
    assert world.parents("formats", f2) == [done.heads["formats"]]
    assert world.tree("formats", f2) == world.tree("formats", done.heads["formats"])
    assert f'rev = "{f2}"' in world.show("polars-bio", done2.heads["polars-bio"], "Cargo.toml")


def test_an_answer_flips_back_when_the_last_one_differs(world):
    _, _, patches, done = round_one(world)
    finding = [Finding("codex-review-77", "formats", "", None, "blocking", "No test.")]
    for n, status in enumerate(("fixed", "disputed", "fixed"), 2):
        a = answer(patches, replies=[Reply("codex-review-77", status, "Because.")])
        done = publish(world, replace(done, round=n), a, patches, finding)
    lines = [c["body"].partition("\n")[0] for c in world.hub.comments["formats", 100]]
    assert lines == [answer_marker("codex-review-77", s) for s in ("fixed", "disputed", "fixed")]


@pytest.mark.parametrize(
    "edit",
    [
        lambda t: (t / "polars_bio/__init__.py").write_text("evil\n"),
        lambda t: (t / "Cargo.lock").write_text((t / "Cargo.lock").read_text().replace("59.3.2", "59.3.3")),
        lambda t: (t / "Cargo.toml").write_text((t / "Cargo.toml").read_text() + 'serde = "1"\n'),
        lambda t: (t / "Cargo.toml").write_text(re.sub(r'rev = "\w+"', f'rev = "{"2" * 40}"', (t / "Cargo.toml").read_text())),
        lambda t: (t / "Cargo.lock").write_text(re.sub(r"rev=(\w+)#\w+", rf"rev=\1#{'2' * 40}", (t / "Cargo.lock").read_text())),
    ],
    ids=["other file", "crates.io package", "new dependency", "other pin", "other locked commit"],
)
def test_a_lockfile_patch_with_more_than_the_pins_is_refused(world, edit):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    a = answer(patches)
    with pytest.raises(NeedsLock) as e:
        publish_set(world.pulls(), s, a, patches)
    lock = world.lock("polars-bio", patches["polars-bio"], e.value.pins, edit)
    with pytest.raises(InvalidLock):
        publish_set(world.pulls(), s, a, patches, {"polars-bio": lock})
    assert world.head("polars-bio") is None


SHA = "2" * 40


def pinned(text, repo, sha):
    return re.sub(rf'"git\+{re.escape(URLS[repo])}\?[^"]*"', f'"git+{URLS[repo]}?rev={sha}#{sha}"', text)


NOODLES = f'\n[[package]]\nname = "noodles-bgzf"\nversion = "0.40.0"\nsource = "{CRATES_IO}"\nchecksum = "{"c" * 64}"\n'


def drifted(text, extra=NOODLES):
    """What `cargo update -p` gives when formats master is ahead of the tag that was pinned:
    a new version of a crate, with a new dependency from crates.io."""
    text = re.sub(
        r'(name = "datafusion-bio-format-core"\n)version = "1.17.0"\n(source = "[^"]*"\n)',
        r'\1version = "1.17.1"\n\2dependencies = [\n "noodles-bgzf",\n]\n', text,
    )  # fmt: skip
    return text + extra


def test_check_lock_accepts_the_update_of_the_pinned_crates_and_nothing_else():
    old = FILES["polars-bio"]["Cargo.lock"]
    good = [
        (pinned(old, "formats", SHA), {"formats": SHA}),
        (pinned(pinned(old, "formats", SHA), "functions", "3" * 40), {"formats": SHA, "functions": "3" * 40}),
        # Upstream master is ahead of the tag: that is expected, the PR is based on it.
        (drifted(pinned(old, "formats", SHA)), {"formats": SHA}),
        (pinned(old, "formats", SHA) + f'\n[[package]]\nname = "datafusion-bio-format-vcf"\nversion = "1.17.1"\nsource = "git+{URLS["formats"]}?rev={SHA}#{SHA}"\n', {"formats": SHA}),
    ]  # fmt: skip
    for text, pins in good:
        check_lock(old, text, pins)
    two = old + f'\n[[package]]\nname = "datafusion-bio-format-core"\nversion = "1.17.0"\nsource = "{CRATES_IO}"\n'
    other = NOODLES.replace(CRATES_IO, "registry+https://example.com/index")
    bad = [
        (old, pinned(old, "formats", "4" * 40)),  # another commit
        (old, pinned(pinned(old, "formats", SHA), "functions", "3" * 40)),  # a repo whose pin did not move
        (old, pinned(old, "formats", SHA).replace("59.3.2", "59.3.3")),  # a package nothing pinned uses
        (old, pinned(old, "formats", SHA) + f'\n[[package]]\nname = "serde"\nversion = "1.0.0"\nsource = "{CRATES_IO}"\n'),
        (old, drifted(pinned(old, "formats", SHA)).replace("59.3.2", "59.3.3")),
        (old, drifted(pinned(old, "formats", SHA), NOODLES.replace(CRATES_IO, "git+https://github.com/evil/noodles.git?rev=1#1"))),
        (old, drifted(pinned(old, "formats", SHA), other)),
        (old, drifted(pinned(old, "formats", SHA), NOODLES.replace(f'source = "{CRATES_IO}"\n', ""))),
        (old, pinned(old, "formats", SHA).replace("version = 4", "version = 3")),
        (old, "not = [valid"),
        (two, pinned(two, "formats", SHA)),  # two copies stay two copies
    ]  # fmt: skip
    for before, after in bad:
        with pytest.raises(InvalidLock):
            check_lock(before, after, {"formats": SHA})


def test_a_set_on_an_upstream_master_ahead_of_the_pinned_tag_is_locked(world):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    a = answer(patches)
    with pytest.raises(NeedsLock) as e:
        publish_set(world.pulls(), s, a, patches)
    lock = world.lock("polars-bio", patches["polars-bio"], e.value.pins,
                      lambda t: (t / "Cargo.lock").write_text(drifted((t / "Cargo.lock").read_text())))  # fmt: skip
    done = publish_set(world.pulls(), s, a, patches, {"polars-bio": lock})
    text = world.show("polars-bio", done.heads["polars-bio"], "Cargo.lock")
    assert 'name = "noodles-bgzf"' in text and 'version = "1.17.1"' in text


def test_an_answer_that_gives_up_is_not_published(world):
    with pytest.raises(ValueError):
        publish_set(world.pulls(), a_set(world), FixAnswer({}, (), (), (), "too big"), {})


# --- texts ---


def test_texts_from_claude_cannot_format_link_or_notify(world):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    changes = (HOSTILE, "Closes #9", "Read every row in `scan_vcf`.", "`@codex review` and `fixes #3`")
    a = answer(patches, problem=HOSTILE, changes=changes, siblings=(HOSTILE,))
    publish(world, s, a, patches)
    ours = {"biodatageeks/polars-bio#7", "biodatageeks/datafusion-bio-formats#100", "biodatageeks/polars-bio#100"}
    for pr in world.hub.pulls.values():
        body = pr["body"]
        assert body.startswith(PR_MARKER) and "\nFor biodatageeks/polars-bio#7\n" in body
        assert "`scan_vcf`" in body  # the renderer of fix_answer.py keeps code spans
        assert "Written by an automated agent" in body
        assert body.index("datafusion-bio-formats#100") < body.index("polars-bio#100")
        assert_inert(body)
        assert set(re.findall(r"[\w./-]*#\d+", body)) <= ours
    (started,) = world.hub.comments["polars-bio", 7]
    assert started["body"].startswith("<!-- bug-pipeline:set started-")
    assert_inert(started["body"])


def test_texts_of_the_set_say_how_to_go_on(world):
    _, _, _, done = round_one(world)
    hand = hand_over_text(done, "no progress: @x <b> fixes #3", CONFIG, moved={"polars-bio": "f" * 40})
    assert hand.startswith(set_marker("hand_over-1"))
    assert "needs-human" in hand and "accept:review" in hand and "close the PRs" in hand
    assert "put the branch back" in hand and "f" * 12 in hand and done.heads["polars-bio"][:12] in hand
    assert_inert(hand)
    ready = ready_text(replace(done, status="full_ci"), CONFIG)
    assert ready.startswith(set_marker("announce_ready-1")) and "approved:merge" not in ready
    assert "merges them by hand" in ready
    assert ready.endswith("A maintainer reviews them and merges them by hand, in this order.\n\n" + DISCLAIMER + "\n")
    assert_inert(ready)
    # Only with landing on, the label is offered.
    offered = ready_text(replace(done, status="full_ci"), CONFIG, landing=True)
    assert "adds the label `approved:merge` to the first one, or merges them by hand, in this order." in offered
    assert_inert(offered)
    before = len(world.hub.comments["polars-bio", 7])
    assert set_comment(world.pulls(), done, "hand_over-1", hand)
    assert not set_comment(world.pulls(), done, "hand_over-1", hand)
    assert len(world.hub.comments["polars-bio", 7]) == before + 1
    with pytest.raises(ValueError):
        set_comment(world.pulls(), done, "hand_over-2", hand)


# --- the command ---


def test_the_command_writes_the_record_and_names_the_next_lockfile(world, monkeypatch):
    s = a_set(world)
    folder = world.root / "job"
    (folder / "patches").mkdir(parents=True)
    for repo in ("formats", "polars-bio"):
        (folder / "patches" / f"{repo}.patch").write_bytes(world.patch(repo, FIXES[repo]).read_bytes())
    pr = {"title": "Keep the last row", "problem": "It drops a row.", "changes": ["Read to the end."]}
    test = {"repo": "polars-bio", "kind": "python", "crate": None, "file": "tests/test_new.py", "name": "test_new"}
    raw = {"prs": {"formats": pr, "polars-bio": pr}, "tests": [test], "siblings": [], "replies": [], "give_up": None}
    (folder / "fix.json").write_text(json.dumps(raw))
    (folder / "set.json").write_text(json.dumps(to_json(s)))
    outputs = folder / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    args = [
        "push", "--set", str(folder / "set.json"), "--answer", str(folder / "fix.json"),
        "--patches", str(folder / "patches"), "--locks", str(folder / "locks"),
        "--record", str(folder / "heads.json"), "--login", LOGIN, "--work", str(folder / "work-1"),
    ]  # fmt: skip
    assert main(args, world.hub, world.remote) == 0
    assert outputs.read_text() == "lock=polars-bio\n"
    record = json.loads((folder / "heads.json").read_text())
    assert record["pins"] == {"formats": world.head("formats")}
    (folder / "locks").mkdir()
    lock = world.lock("polars-bio", folder / "patches/polars-bio.patch", record["pins"])
    (folder / "locks/polars-bio.lock.patch").write_bytes(lock.read_bytes())
    args[-1] = str(folder / "work-2")
    assert main(args, world.hub, world.remote) == 0
    assert outputs.read_text() == "lock=polars-bio\nlock=\n"
    assert json.loads((folder / "heads.json").read_text())["complete"]
    world.push_as_somebody("polars-bio", world.head("polars-bio"))
    args[-1] = str(folder / "work-3")
    assert main(args, world.hub, world.remote) == 1
    assert outputs.read_text().endswith("moved=polars-bio\n")


def test_a_refused_push_names_its_cause_from_the_fixed_list(world, monkeypatch, capsys):
    s = a_set(world)
    pr = {"title": "Keep the last row", "problem": "It drops a row.", "changes": ["Read to the end."]}
    test = {"repo": "polars-bio", "kind": "python", "crate": None, "file": "tests/test_new.py", "name": "test_new"}
    raw = {"prs": {"polars-bio": pr}, "tests": [test], "siblings": [], "replies": [], "give_up": None}
    folder = world.root / "cause"
    (folder / "patches").mkdir(parents=True)
    patch = world.patch("polars-bio", FIXES["polars-bio"])
    (folder / "patches/polars-bio.patch").write_bytes(patch.read_bytes())
    (folder / "fix.json").write_text(json.dumps(raw))
    (folder / "set.json").write_text(json.dumps(to_json(s)))
    outputs = folder / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    args = [
        "push", "--set", str(folder / "set.json"), "--answer", str(folder / "fix.json"),
        "--patches", str(folder / "patches"), "--record", str(folder / "heads.json"), "--login", LOGIN, "--work", str(folder / "work"),
    ]  # fmt: skip
    world.hub.off_master.add(s.base["formats"])
    assert main(args, world.hub, world.remote) == 1
    assert outputs.read_text() == "refused=base\n" and "is not on its master" in capsys.readouterr().err
    # An error of git or GitHub is no refusal, and neither is a commit of somebody else: the scan sees that one.
    for error, said in (
        (GitError("git push failed in formats"), ""), (GhError(1, "GET x"), ""), (ValueError("x"), ""),
        (InvalidLock("Cargo.lock is not valid TOML"), "refused=lock\n"), (InvalidPatch("x"), "refused=patch\n"),
        (PublishError("a text that has no name in the list"), "refused=other\n"),
    ):  # fmt: skip
        outputs.write_text("")
        monkeypatch.setattr("bugpipe.pulls.publish_set", lambda *a, error=error, **k: (_ for _ in ()).throw(error))
        assert main(args, world.hub, world.remote) == 1
        assert outputs.read_text() == said


def test_every_cause_of_a_refused_push_is_in_the_list():
    from bugpipe.sets import PUSH_REFUSALS

    source = Path("src/bugpipe/pulls.py").read_text()
    used = set(re.findall(r'cause="([a-z]+)"', source)) | {"other", "lock", "patch"}
    assert used == set(PUSH_REFUSALS)


def test_a_second_set_for_the_issue_gets_its_own_started_comment(world):
    _, _, _, done = round_one(world)
    publish(world, replace(done, round=2), answer({r: None for r in done.prs}),
            {r: world.patch(r, FIXES[r]) for r in done.prs})  # fmt: skip
    assert len(world.hub.comments["polars-bio", 7]) == 1  # one per set, not per round
    # The set ended: its PRs are closed and its branches deleted.
    for (repo, _), pr in world.hub.pulls.items():
        pr["state"] = "closed"
        world.bare_git(repo, "update-ref", "-d", f"refs/heads/{BRANCH}")
    changes = {r: FIXES[r] | {"README.md": "second\n"} for r in done.prs}
    s = a_set(world)
    patches = {r: world.patch(r, changes[r]) for r in done.prs}
    publish(world, s, answer(patches), patches)
    first, second = world.hub.comments["polars-bio", 7]
    assert first["body"].split("\n")[0] != second["body"].split("\n")[0]
    assert second["body"].startswith("<!-- bug-pipeline:set started-")


def test_the_issue_hears_of_round_one_once_its_first_pr_is_open(world):
    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    a = answer(patches)
    with pytest.raises(NeedsLock) as e:
        publish_set(world.pulls(), s, a, patches)
    # The round stopped for its lockfile, and could end there: the issue knows already.
    (started,) = world.hub.comments["polars-bio", 7]
    assert started["body"].startswith("<!-- bug-pipeline:set started-")
    assert f"{CONFIG.repos['formats']}#100" in started["body"]
    lock = world.lock("polars-bio", patches["polars-bio"], e.value.pins)
    publish_set(world.pulls(), s, a, patches, {"polars-bio": lock})
    assert len(world.hub.comments["polars-bio", 7]) == 1


def test_the_plan_of_the_proof_names_the_patches_that_are_pushed(world, monkeypatch):
    """The plan that fix-check writes and the record of the push must carry the same digest,
    or every proof would be shown as missing."""
    from bugpipe.rounds import Checked, write_round
    from bugpipe.fix_answer import parse_fix

    s = a_set(world)
    folder = world.root / "job"
    given = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    pr = {"title": "Keep the last row", "problem": "It drops a row.", "changes": ["Read to the end."]}
    test = {"repo": "polars-bio", "kind": "python", "crate": None, "file": "tests/test_new.py", "name": "test_new"}
    raw = json.dumps({"prs": {"formats": pr, "polars-bio": pr}, "tests": [test], "siblings": [], "replies": [], "give_up": None})
    (world.root / "findings.json").write_text("[]")
    (world.root / "read").mkdir()
    (world.root / "read" / "script.py").write_text("print(1)\n")
    a = parse_fix(raw, frozenset(ORDER), frozenset())
    matrix = write_round(
        folder, s, Checked("fix", "", "M", a), given, raw, world.root / "findings.json", world.root / "read", 1, None
    )
    plan = json.loads((folder / "plan.json").read_text())
    monkeypatch.setenv("GITHUB_OUTPUT", str(world.root / "outputs"))
    args = [
        "push", "--set", str(folder / "set.json"), "--answer", str(folder / "fix.json"),
        "--patches", str(folder / "patches"), "--locks", str(world.root / "locks"),
        "--findings", str(folder / "findings.json"), "--record", str(world.root / "heads.json"),
        "--login", LOGIN, "--work", str(world.root / "work-a"),
    ]  # fmt: skip
    assert main(args, world.hub, world.remote) == 0
    (world.root / "locks").mkdir()
    lock = world.lock("polars-bio", folder / "patches/polars-bio.patch", world.record()["pins"])
    (world.root / "locks/polars-bio.lock.patch").write_bytes(lock.read_bytes())
    args[-1] = str(world.root / "work-b")
    assert main(args, world.hub, world.remote) == 0
    record = world.record()
    assert record["complete"]
    assert {(c["round"], c["patch"]) for c in plan} == {(1, record["digest"])}
    assert {(c["round"], c["patch"]) for c in matrix} == {(1, record["digest"])}


def test_a_push_that_stops_half_way_is_the_pipeline_s_and_the_next_round_pushes_on_top(world):
    """The second of two repos is not pushed (its lockfile job failed). The set keeps the first
    one's commit as its own, counts the round as failed, and round 2 pushes on top."""
    from bugpipe import loop
    from bugpipe.rounds import finish_fix
    from bugpipe.sets import after, next_step

    s = a_set(world)
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    with pytest.raises(NeedsLock):
        publish_set(world.pulls(), s, answer(patches), patches)
    first = world.head("formats")
    pushed = loop.read_heads(world.root / "heads.json", s)
    assert pushed == loop.Pushed({"formats": 100}, {"formats": first}, pushed.digest, complete=False, base=dict(world.base))
    # As fix-finish records it: a proof never counts for a round that was not pushed in full.
    (s,) = finish_fix(
        [s], "polars-bio", 7, started=s.started, run=9, result="fix", record=(pushed.prs, pushed.heads),
        holds=False, size="M", told=False, config=CONFIG, now=NOW,
    )  # fmt: skip
    assert (s.status, s.prs, s.heads, s.evidence) == ("reviewing", {"formats": 100}, {"formats": first}, "failed")
    seen = replace(loop.neutral_facts(s), running=False)
    assert next_step(s, seen, CONFIG, NOW)[0] == "start_fix_round"  # not a hand-over: the commit is ours
    s = after(s, "start_fix_round", seen, CONFIG, NOW)
    changes = {r: FIXES[r] | {"README.md": "round 2\n"} for r in patches}
    again = {r: world.patch(r, changes[r]) for r in patches}
    done = publish(world, s, answer(again), again)
    assert done.round == 2 and world.parents("formats", done.heads["formats"]) == [first]
    assert done.prs == {"formats": 100, "polars-bio": 100}


# --- texts for a feature set ---


def _listed(kind):
    s = new_set("polars-bio", 7, "M", {"polars-bio": "a" * 40, "formats": "b" * 40}, NOW, kind=kind)
    return replace(s, prs={"polars-bio": 540}, heads={"polars-bio": "2" * 40})


def test_the_comments_of_a_pull_request_say_feature_and_change_for_a_feature_set():
    from bugpipe import pulls

    bug, feat = _listed("bug"), _listed("feature")
    assert "An automatic fix for this issue has started" in pulls.started_text(bug, CONFIG)
    assert "An automatic change for this feature request has started" in pulls.started_text(feat, CONFIG)
    assert "The automatic fix is ready for a maintainer" in pulls.ready_text(bug, CONFIG)
    assert "The automatic change is ready for a maintainer" in pulls.ready_text(feat, CONFIG)
    assert "The automatic fix stopped" in pulls.hand_over_text(bug, "why", CONFIG)
    assert "The automatic change stopped" in pulls.hand_over_text(feat, "why", CONFIG)


def test_implementation_extends_the_approved_proposal_on_the_same_pr(world):
    repo, name, change = "polars-bio", "spec/polars-bio-7", "add-selection"
    tree = world.clone(repo, world.base[repo])
    root = f"openspec/changes/{change}"
    for path in ["proposal.md", "tasks.md", "specs/vcf/spec.md"]:
        file = tree / root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("Approved contract\n")
    git("add", "--all", cwd=tree)
    git("commit", "-qm", "Propose the change", cwd=tree)
    git("push", "origin", f"HEAD:refs/heads/{name}", cwd=tree)
    head = git("rev-parse", "HEAD", cwd=tree).strip()
    s = replace(a_set(world), kind="feature", proposal=change, proposal_head=head,
                prs={repo: 556}, heads={repo: head})
    label = {"name": "approved:implementation"}
    person = {"login": CONFIG.approvers[0]}
    world.hub.pulls[repo, 556] = {
        "number": 556, "node_id": "PR_pb_556", "state": "open", "draft": False,
        "head": {"ref": name, "repo": {"full_name": CONFIG.repos[repo]}}, "base": {"ref": "master"},
        "user": person, "labels": [label],
    }
    patches = {repo: world.patch(repo, FIXES[repo])}
    with pytest.raises(PublishError, match="withdrawn"):
        publish(world, s, answer(patches), patches)
    assert not world.pushes()
    world.hub.label_events[repo, 556] = [
        {"event": "labeled", "label": label, "actor": person, "created_at": NOW.isoformat()}
    ]
    first = publish(world, s, answer(patches), patches)
    assert world.parents(repo, first.heads[repo]) == [head]
    assert world.hub.pulls[repo, 556]["draft"]
    second = publish(world, replace(first, round=2), answer(patches), patches)
    assert second.prs == s.prs and len(world.hub.pulls) == 1
    assert world.parents(repo, second.heads[repo]) == [first.heads[repo]]
    assert world.bare_git(repo, "rev-parse", name) == second.heads[repo]
    assert world.bare_git(repo, "diff", head, second.heads[repo], "--", "openspec") == ""
    assert world.show(repo, second.heads[repo], "tests/test_new.py") == FIXES[repo]["tests/test_new.py"]
