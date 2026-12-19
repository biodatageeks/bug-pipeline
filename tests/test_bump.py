"""The bump: functions follows each release of formats.

Its PR is the only one that merges without the approval of a person, so most of this file is about
what is not exactly the bump.
"""
# ruff: noqa: F811  fixtures

import base64
import gzip
import json
import shutil
import subprocess
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from bugpipe import bump, cargo_lock, cli, loop, pulls
from bugpipe.bump import BRANCH, Bump, BumpAction, BumpFacts, bump_after, bump_due, bump_ended, bump_step, new_bump
from bugpipe.cargo_lock import NoIndex
from bugpipe.github import Comment, GhError, GitHub, PullState, WorkflowRun
from bugpipe.land import releases_due
from bugpipe.merge_checks import APPROVAL_CHECK, PINS_CHECK, OpenPull
from bugpipe.pulls import GitError, HeadMoved, InvalidLock, PublishError, check_bump, push_bump
from bugpipe.sets import land_ended, new_set
from fake_gh import NO_CONTENT, FakeGh, http_error, pages
from source_repo import git, git_env
from test_land_merge import NEW_COMMIT, on_master, tagged, tagged_lock, world  # noqa: F401  fixtures
from test_land_merge import start_world  # noqa: F401  a fixture
from test_loop import APP, CONFIG, MINUTE, NOW, LandHub, LandPr, LandWorld, sha
from test_pulls import APP as APP_IDENTITY
from test_pulls import FILES, LOGIN

HOUR = timedelta(hours=1)
TAG = "v1.17.1"
OLD = {"formats": "v1.17.0"}
BOTH = frozenset({APPROVAL_CHECK, PINS_CHECK})
MANIFEST = "datafusion/bio-function-seq/Cargo.toml"
MAKING = new_bump(TAG, None, NOW)
WAITING = replace(MAKING, status="waiting", pr=354, head=sha("354"), started=None, attempts=0)
QUEUED = replace(WAITING, status="queued")
MERGED = replace(WAITING, status="merged", merged=sha("aaa"))
STOPPED = replace(WAITING, status="stopped", reason="CI failed")
GREEN = BumpFacts(
    master="v1.17.0", open=True, head=sha("354"), mergeable=True, ci_ok="passed", reported=BOTH
)


def a_set(number=7, status="landing", prs=None, **more):
    s = new_set("functions", number, "S", {}, NOW)
    prs = prs or {"functions": 400, "polars-bio": 600}
    return replace(s, status=status, started=None, prs=prs, heads={r: sha(f"{n}") for r, n in prs.items()}, **more)


# --- when a bump starts ---


@pytest.mark.parametrize("pins, newest, last, due", [
    (OLD, TAG, None, True),
    (OLD, "v1.18.0", replace(WAITING, tag="v1.17.0", status="released"), True),
    (OLD, "v1.17.10", replace(WAITING, tag="v1.17.9"), True),  # it replaces one that is not queued
    (OLD, "v1.18.0", MAKING, True),
    (OLD, "v1.18.0", STOPPED, True),
    ({"formats": TAG}, TAG, None, False),
    ({"formats": "v1.18.0"}, TAG, None, False),  # an older release line got a fix
    ({"formats": "a" * 40}, TAG, None, False),  # a commit has no order
    ({}, TAG, None, False),
    (OLD, TAG, STOPPED, False),  # only a person or a newer release goes on
    (OLD, TAG, WAITING, False),
    (OLD, TAG, MAKING, False),
    (OLD, "v1.18.0", QUEUED, False),
    (OLD, "v1.18.0", MERGED, False),
    (OLD, "v1.18.0", replace(WAITING, stopping=True, reason="x"), False),  # its stop ends first
])  # fmt: skip
def test_when_a_bump_is_due(pins, newest, last, due):
    assert bump_due(pins, newest, last) is due


def test_a_newer_release_takes_over_the_open_pr_only():
    assert (new_bump("v1.18.0", WAITING, NOW).pr, new_bump("v1.18.0", WAITING, NOW).head) == (354, sha("354"))
    assert new_bump("v1.18.0", replace(MERGED, status="released"), NOW).pr is None
    assert new_bump("v1.18.0", STOPPED, NOW).pr is None


# --- what to do with it ---

FAILED = WorkflowRun(1, "bug-pipeline-release", NOW + MINUTE, True, False)
NEXT = a_set()
IN_QUEUE = a_set(queued={"functions": NOW})
LATER = NOW + 7 * HOUR
STEPS = {
    "green": (WAITING, GREEN, [], NOW, "enqueue", "green"),
    "its run goes on": (MAKING, BumpFacts(running=True), [], NOW + HOUR, "wait", "under way"),
    "its run is not listed yet": (MAKING, BumpFacts(), [], NOW + 10 * MINUTE, "wait", "under way"),
    "its run is lost": (MAKING, BumpFacts(), [], NOW + 16 * MINUTE, "start", "left no commit"),
    "three runs are lost": (replace(MAKING, attempts=3), BumpFacts(), [], NOW + 16 * MINUTE, "stop", "3 runs"),
    "ci runs": (WAITING, replace(GREEN, busy=True), [], NOW, "wait", "CI"),
    "ci failed": (WAITING, replace(GREEN, ci_ok="failed"), [], NOW, "stop", "CI failed"),
    "no ci-ok": (WAITING, replace(GREEN, ci_ok="missing"), [], NOW, "wait", "ci-ok"),
    "no approval check": (WAITING, replace(GREEN, reported={PINS_CHECK}), [], NOW, "wait", APPROVAL_CHECK),
    "no pins check": (WAITING, replace(GREEN, reported={APPROVAL_CHECK}), [], NOW, "wait", PINS_CHECK),
    "a set's pr is next": (WAITING, GREEN, [NEXT], NOW, "wait", "goes first"),
    "a set's pr is in the queue": (WAITING, GREEN, [IN_QUEUE], NOW, "wait", "goes first"),
    "a set waits for formats": (WAITING, GREEN, [a_set(prs={"formats": 1, "functions": 2})], NOW, "enqueue", "green"),
    "a set's pr is merged": (WAITING, GREEN, [a_set(merged={"functions": sha("1")})], NOW, "enqueue", "green"),
    "a set without functions": (WAITING, GREEN, [a_set(prs={"formats": 1, "polars-bio": 2})], NOW, "enqueue", "green"),
    "a conflict": (WAITING, replace(GREEN, mergeable=False), [], NOW, "start", "conflicts"),
    "github thinks": (WAITING, replace(GREEN, mergeable=None), [], NOW, "wait", "does not know"),
    "master has it": (WAITING, replace(GREEN, master=TAG), [], NOW, "drop", "already"),
    "master has it, and the pr is closed": (WAITING, replace(GREEN, open=False, master=TAG), [], NOW, "drop", "already"),
    "master has it, so the queue gave it back": (
        QUEUED, replace(GREEN, removed="a conflict", mergeable=False, master=TAG), [], NOW, "drop", "already",
    ),
    "master has it after a lost run": (MAKING, BumpFacts(master=TAG), [], NOW + 16 * MINUTE, "drop", "already"),
    "master has it after three": (
        replace(MAKING, attempts=3), BumpFacts(master=TAG), [], NOW + 16 * MINUTE, "drop", "already",
    ),
    "master has it, but three lost runs left something": (
        replace(MAKING, attempts=3), BumpFacts(master=TAG, loose=True), [], NOW + 16 * MINUTE, "stop", "may have left a commit",
    ),
    "a lost run may have left a pr": (MAKING, BumpFacts(master=TAG, loose=True), [], NOW + 16 * MINUTE, "start", "left"),
    "master has it, but a run goes on": (MAKING, BumpFacts(running=True, master=TAG), [], NOW + HOUR, "wait", "under way"),
    "master has it when a person lets it go on": (STOPPED, BumpFacts(let_go=True, master=TAG), [], LATER, "resume", "already"),
    "master has it, but somebody pushed": (WAITING, replace(GREEN, head=sha("9"), master=TAG), [], NOW, "stop", "pushed"),
    "master has it, and a person closed the pr with another commit": (
        WAITING, replace(GREEN, open=False, head=sha("9"), master=TAG), [], NOW, "finish", "already",
    ),
    "the same after its run was lost": (
        replace(WAITING, status="making", started=NOW), replace(GREEN, open=False, head=sha("9"), master=TAG), [],
        NOW + 16 * MINUTE, "finish", "already",
    ),
    "another commit on a closed pr, and master has nothing": (
        WAITING, replace(GREEN, open=False, head=sha("9")), [], NOW, "stop", "closed",
    ),
    "master has it, but skip": (WAITING, replace(GREEN, held="pipeline:skip", master=TAG), [], NOW, "stop", "skip"),
    "a release of a branch": (WAITING, replace(GREEN, strange="its tag is gone"), [], NOW, "stop", "its tag is gone"),
    "somebody pushed": (WAITING, replace(GREEN, head=sha("9")), [], NOW, "stop", "somebody else pushed"),
    "somebody pushed to the queue": (QUEUED, replace(GREEN, queued=True, head=sha("9")), [], NOW, "stop", "pushed"),
    "closed": (WAITING, replace(GREEN, open=False), [], NOW, "stop", "closed"),
    "closed while it is made again": (replace(MAKING, pr=354, head=sha("354")), replace(GREEN, open=False), [], NOW, "stop", "closed"),
    "skip": (WAITING, replace(GREEN, held="pipeline:skip"), [], NOW, "stop", "pipeline:skip"),
    "switched off": (WAITING, replace(GREEN, off=True), [], NOW, "stop", "LANDING_ENABLED"),
    "switched off in the queue": (QUEUED, replace(GREEN, off=True, queued=True), [], NOW, "stop", "LANDING_ENABLED"),
    "in the queue": (QUEUED, replace(GREEN, queued=True), [], NOW + HOUR, "wait", "in the merge queue"),
    "too long in the queue": (QUEUED, replace(GREEN, queued=True), [], NOW + 5 * HOUR, "stop", "4 hours"),
    "out of the queue": (QUEUED, replace(GREEN, removed="GitHub removed it: failed_checks"), [], NOW, "stop", "failed_checks"),
    "merged": (QUEUED, replace(GREEN, open=False, merged=sha("a")), [], NOW, "wait", "release of functions"),
    "released": (MERGED, BumpFacts(merged=sha("a"), tag="v0.29.0"), [], NOW, "finish", "v0.29.0"),
    "one release failed": (MERGED, BumpFacts(releases=(FAILED,)), [], NOW, "wait", "release"),
    "two releases failed": (MERGED, BumpFacts(releases=(FAILED, FAILED)), [], NOW, "stop", "failed 2 times"),
    "no progress": (WAITING, replace(GREEN, busy=True), [], LATER, "stop", "no progress for 6 hours"),
    "no release": (MERGED, BumpFacts(), [], LATER, "stop", "no progress"),
    "no progress, but behind a set": (WAITING, GREEN, [a_set(reached={"merged formats": LATER})], LATER, "wait", "goes first"),
    "behind a set that does not move": (WAITING, GREEN, [NEXT], LATER, "stop", "no progress"),
    "a stop goes on": (replace(WAITING, stopping=True, reason="why"), GREEN, [], LATER, "stop", "why"),
    "stopped": (STOPPED, BumpFacts(), [], LATER, "wait", "it stopped"),
    "a person lets it go on": (STOPPED, BumpFacts(let_go=True), [], LATER, "resume", "maintainer"),
    "not while landing is off": (STOPPED, BumpFacts(let_go=True, off=True), [], LATER, "wait", "it stopped"),
    "done": (replace(MERGED, status="released"), BumpFacts(off=True), [], LATER, "wait", "done"),
}  # fmt: skip


@pytest.mark.parametrize("name", STEPS)
def test_the_next_step_of_the_bump(name):
    b, f, landing, now, step, why = STEPS[name]
    found, reason = bump_step(b, f, landing, now)
    assert (found, why in reason) == (step, True), reason


def test_the_time_stands_still_behind_a_set():
    s = a_set(reached={"merged formats": NOW + 4 * HOUR})
    assert bump_after(WAITING, "wait", "", GREEN, [s], NOW + 4 * HOUR).updated == NOW + 4 * HOUR
    assert bump_after(WAITING, "wait", "", GREEN, [s], NOW + HOUR) == WAITING  # each save is a commit
    assert bump_after(WAITING, "wait", "", replace(GREEN, busy=True), [s], NOW + 4 * HOUR) == WAITING


def test_a_commit_that_is_made_again_is_no_progress():
    again = bump_after(WAITING, "start", "", GREEN, [], NOW + HOUR)
    assert (again.status, again.pr, again.started) == ("making", 354, NOW + HOUR)
    done = bump_ended(again, NOW + 2 * HOUR, (354, sha("5")), "")
    assert (done.status, done.head, done.updated, done.attempts) == ("waiting", sha("5"), NOW, 0)
    assert bump_ended(MAKING, NOW + HOUR, (354, sha("5")), "").updated == NOW + HOUR


def test_the_end_of_a_run():
    refused = bump_ended(MAKING, NOW, None, "the git dependency noodles-cram moves")
    assert refused.stopping and refused.started is None and "noodles" in refused.reason
    assert bump_ended(MAKING, NOW, None, "") == MAKING  # lost: the scan counts it
    # A commit that was pushed before the stop is recorded, and the stop stays.
    for b in (replace(MAKING, stopping=True, reason="why"), replace(MAKING, status="stopped", reason="why")):
        late = bump_ended(b, NOW + HOUR, (354, sha("5")), "")
        assert (late.pr, late.head, late.stopping, late.status, late.updated) == (354, sha("5"), b.stopping, b.status, NOW)


def test_a_bump_that_goes_on():
    on = bump_after(STOPPED, "resume", "", BumpFacts(let_go=True, open=True), [], LATER)
    assert (on.status, on.pr, on.started, on.attempts, on.reason) == ("making", 354, LATER, 1, "")
    closed = bump_after(STOPPED, "resume", "", BumpFacts(let_go=True), [], LATER)
    assert (closed.status, closed.pr, closed.head) == ("making", None, None)  # it gets another PR
    merged = bump_after(replace(STOPPED, merged=sha("a")), "resume", "", BumpFacts(let_go=True), [], LATER)
    assert (merged.status, merged.started, merged.updated) == ("merged", None, LATER)


def test_the_record_survives_its_file():
    for b in (MAKING, WAITING, QUEUED, MERGED, STOPPED, replace(WAITING, stopping=True, release_asked=NOW, error="x")):
        assert bump.parse(json.loads(json.dumps([bump.to_json(b)]))) == [b]
    assert bump.parse([]) == []


@pytest.mark.parametrize("change", [
    {"tag": "main"}, {"tag": "v1.2.3-rc1"}, {"status": "new"}, {"pr": "1"}, {"pr": None}, {"head": "abc"}, {"head": None},
    {"updated": "2026-12-19T00:00:00"}, {"updated": None}, {"stopping": 1}, {"attempts": -1}, {"more": 1}, {"reason": None},
])  # fmt: skip
def test_a_damaged_record_is_refused(change):
    with pytest.raises(ValueError):
        bump.parse([bump.to_json(WAITING) | change])


# --- the commit: what `push` pushes, and what the scan finds again ---


@pytest.fixture
def functions(world):
    """functions pins formats v1.17.0, and formats has released v1.17.1."""
    world.hub.tags["formats", TAG] = NEW_COMMIT
    world.hub.tags["formats", "v1.17.2"] = "8" * 40
    world.master = world.bare_git("functions", "rev-parse", "master")
    return world


def no_index(name):
    raise AssertionError("these lockfiles have no new crate")


def proposed(world, edit=None, tag=TAG, commit=NEW_COMMIT, move=True, master="master"):
    """The patch of the job `merge`, with what `edit` does to the tree on top."""
    tree = world.clone("functions", master)
    if move:
        (tree / MANIFEST).write_text(tagged((tree / MANIFEST).read_text(), tag))
        (tree / "Cargo.lock").write_text(tagged_lock((tree / "Cargo.lock").read_text(), tag, commit))
    if edit:
        edit(tree)
    git("add", "--all", cwd=tree)
    return git("diff", "--cached", "--binary", "--full-index", "--no-renames", cwd=tree).encode()


def push(world, head=None, tag=TAG, lock=None, master=None, **more):
    lock = proposed(world) if lock is None else lock
    return push_bump(world.pulls(), tag, master or world.master, head, lock, index=no_index, **more)


def branch_of(world):
    return world.bare_git("functions", "for-each-ref", "--format=%(objectname)", f"refs/heads/{BRANCH}") or None


def as_app(world, parent, edit, message=None, who=APP_IDENTITY):
    """A commit on the branch of the bump that looks like the pipeline's."""
    tree = world.clone("functions", parent)
    edit(tree)
    git("add", "--all", cwd=tree)
    env = {f"GIT_{x}_{k}": v for x in ("AUTHOR", "COMMITTER") for k, v in zip(("NAME", "EMAIL"), who, strict=True)}
    message = message or pulls._bump_message(TAG)
    subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", message], cwd=tree, check=True, env=git_env() | env)
    git("push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    return git("rev-parse", "HEAD", cwd=tree).strip()


def moved(tree, tag=TAG, commit=NEW_COMMIT):
    (tree / MANIFEST).write_text(tagged((tree / MANIFEST).read_text(), tag))
    (tree / "Cargo.lock").write_text(tagged_lock((tree / "Cargo.lock").read_text(), tag, commit))


def edit_file(path, change):
    def edit(tree):
        (tree / path).write_text(change((tree / path).read_text()))

    return edit


NOT_THE_BUMP = {
    "one more line in a manifest": edit_file(MANIFEST, lambda t: t + 'serde = "1"\n'),
    "a comment in a manifest": edit_file(MANIFEST, lambda t: "# v1.17.1\n" + t),
    "another file": lambda tree: (tree / "datafusion/bio-function-seq/src/lib.rs").write_text("evil\n"),
    "a new file": lambda tree: (tree / "build.rs").write_text("fn main() {}\n"),
    "another entry in the lockfile": edit_file("Cargo.lock", lambda t: t.replace('version = "0.27.0"', 'version = "0.27.1"')),
    "a crate from elsewhere": edit_file("Cargo.lock", lambda t: t.replace("biodatageeks", "evil")),
    "another commit behind the tag": edit_file("Cargo.lock", lambda t: t.replace(NEW_COMMIT, "6" * 40)),
    "a pin left behind": edit_file(MANIFEST, lambda t: tagged(t, "v1.17.0")),
    "a pin of another repo": edit_file(
        MANIFEST, lambda t: t + 'noodles = { git = "https://github.com/biodatageeks/noodles.git", rev = "' + "a" * 40 + '" }\n'
    ),
    "a manifest that is a program": lambda tree: (tree / MANIFEST).chmod(0o755),
    "only the lockfile": edit_file(MANIFEST, lambda t: tagged(t, "v1.17.0")),
}  # fmt: skip


def test_the_bump_is_one_commit_on_master_and_its_pr_is_no_draft(functions):
    n, commit = push(functions)
    assert branch_of(functions) == commit and functions.parents("functions", commit) == [functions.master]
    assert functions.show("functions", commit, MANIFEST) == tagged(FILES["functions"][MANIFEST])
    changed = functions.bare_git("functions", "diff", "--name-only", functions.master, commit).split()
    assert changed == ["Cargo.lock", MANIFEST]
    pr = functions.hub.pulls["functions", n]
    assert (pr["title"], pr["draft"], pr["base"]["ref"]) == ("chore: bump formats to v1.17.1", False, "master")
    assert "approved already" in pr["body"] and "@" not in pr["body"]
    check_bump(functions.pulls(), TAG, commit, index=no_index)


@pytest.mark.parametrize("what", NOT_THE_BUMP)
def test_push_refuses_a_proposal_that_is_more_than_the_pins(functions, what):
    with pytest.raises((InvalidLock, PublishError)):
        push(functions, lock=proposed(functions, NOT_THE_BUMP[what]))
    assert branch_of(functions) is None and not functions.hub.pulls


@pytest.mark.parametrize("what", NOT_THE_BUMP)
def test_the_scan_finds_that_a_commit_is_more_than_the_pins(functions, what):
    """Also if the App made it: whoever holds its key could push anything."""

    def edit(tree):
        moved(tree)
        NOT_THE_BUMP[what](tree)

    head = as_app(functions, "master", edit)
    with pytest.raises((InvalidLock, PublishError)):
        check_bump(functions.pulls(), TAG, head, index=no_index)


@pytest.mark.parametrize("how", ["a person", "another message", "another release", "two commits", "a commit beside master"])
def test_the_scan_takes_only_the_commit_that_the_pipeline_makes(functions, how):
    good = {"who": APP_IDENTITY}
    check_bump(functions.pulls(), TAG, as_app(functions, "master", moved, **good), index=no_index)
    if how == "a person":
        good = {"who": ("Somebody", "somebody@example.com")}
    elif how == "another message":
        good = {"message": "chore: bump formats to v1.17.1"}
    parent = "master"
    if how == "two commits":
        parent = as_app(functions, "master", lambda t: (t / "evil.rs").write_text("x\n"))
    elif how == "a commit beside master":
        parent = functions.push_as_somebody("functions", "master")
    head = as_app(functions, parent, moved, **good)
    with pytest.raises(PublishError):
        check_bump(functions.pulls(), "v1.17.2" if how == "another release" else TAG, head, index=no_index)


def test_an_older_release_than_master_pins_is_refused(functions):
    on_master(functions, {}, "functions", lambda t: moved(t, "v1.17.2", "8" * 40))
    head = as_app(functions, "master", moved)
    with pytest.raises(PublishError, match="older"):
        check_bump(functions.pulls(), TAG, head, index=no_index)


def test_a_commit_that_changes_nothing_is_no_bump(functions):
    on_master(functions, {}, "functions", moved)
    head = as_app(functions, "master", lambda tree: None)
    with pytest.raises(PublishError, match="already"):
        check_bump(functions.pulls(), TAG, head, index=no_index)


@pytest.mark.parametrize("pinned", [TAG, "v1.17.2"])
@pytest.mark.parametrize("earlier", [False, True])
def test_push_says_that_master_moved_the_pins_meanwhile(functions, tmp_path, monkeypatch, pinned, earlier):
    """That is no problem for a person. The scan closes the PR that an earlier run left."""
    made = push(functions) if earlier else None
    functions.hub.tags["formats", pinned] = NEW_COMMIT
    texts = {p: functions.show("functions", "master", p) for p in (MANIFEST, "Cargo.lock")}
    new = {MANIFEST: tagged(texts[MANIFEST], pinned), "Cargo.lock": tagged_lock(texts["Cargo.lock"], pinned, NEW_COMMIT)}
    master = on_master(functions, new, "functions")
    (tmp_path / "lock.patch").write_bytes(b"")
    monkeypatch.setattr(pulls, "load_config", lambda file: CONFIG)
    argv = ["bump", "--tag", TAG, "--master", master, "--lock", tmp_path / "lock.patch", "--out", tmp_path / "out",
            "--login", LOGIN, "--work", tmp_path / "work"]  # fmt: skip
    before = branch_of(functions)
    assert pulls.main([str(a) for a in argv], functions.hub, functions.remote) == 0
    assert loop.read_bump_run(tmp_path / "out") == (made, "", True) and branch_of(functions) == before


def test_a_run_that_was_not_needed():
    assert bump_ended(MAKING, NOW, None, "", True).status == "released"
    left = bump_ended(MAKING, NOW, (354, sha("5")), "", True)
    assert (left.status, left.pr, left.head) == ("waiting", 354, sha("5"))  # the scan drops it
    closed = bump_ended(replace(MAKING, pr=354, head=sha("354")), NOW, None, "", True)
    assert closed.status == "released"
    assert bump_ended(replace(MAKING, stopping=True), NOW, None, "", True).stopping


def test_a_release_made_from_a_branch_is_refused_by_push_and_by_the_scan(functions):
    _, head = push(functions)
    functions.hub.off_master.add(NEW_COMMIT)
    with pytest.raises(PublishError, match="not on master of formats"):
        check_bump(functions.pulls(), TAG, head, index=no_index)
    git("push", "--quiet", "origin", f":refs/heads/{BRANCH}", cwd=functions.clone("functions", "master"))
    with pytest.raises(PublishError, match="not on master of formats"):
        push(functions)
    assert branch_of(functions) is None


NEW_CRATE = """
[[package]]
name = "{}"
version = "{}"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{}"
"""


def test_the_pr_names_the_crates_of_crates_io_that_the_lockfile_moves():
    old = "version = 4\n" + NEW_CRATE.format("serde", "1.0.1", "a" * 64) + NEW_CRATE.format("same", "1.0.0", "a" * 64)
    new = old.replace("1.0.1", "1.0.2") + NEW_CRATE.format("extra", "0.3.0", "b" * 64)
    crates = cargo_lock.moved_crates(old, new)
    assert crates == [("extra", [], ["0.3.0"]), ("serde", ["1.0.1"], ["1.0.2"])]
    text = bump.pr_text(TAG, CONFIG, crates)
    assert "- `extra` 0.3.0 (new)" in text and "- `serde` 1.0.1 -> 1.0.2" in text and "`same`" not in text
    both = cargo_lock.moved_crates(old, old + NEW_CRATE.format("serde", "2.0.0", "b" * 64))
    assert both == [("serde", ["1.0.1"], ["2.0.0"])]
    assert "crates.io" not in bump.pr_text(TAG, CONFIG, [])


def test_the_pr_text_follows_the_lockfile_of_a_new_commit(functions, monkeypatch):
    n, first = push(functions)
    monkeypatch.setattr(cargo_lock, "moved_crates", lambda old, new: [("serde", ["1.0.1"], ["1.0.2"])])
    push(functions, first)
    assert "`serde` 1.0.1 -> 1.0.2" in functions.hub.pulls["functions", n]["body"]


def test_the_label_of_the_old_stop_is_removed_also_after_a_failure(functions):
    n, _ = push(functions)
    event = {"event": "labeled", "label": {"name": "needs-human"}, "actor": {"login": LOGIN}, "created_at": "2026-12-19T00:00:00Z"}
    functions.hub.label_events["functions", n] = [event]
    newer = proposed(functions, tag="v1.17.2", commit="8" * 40)
    functions.hub.refuse_label = True
    with pytest.raises(GhError):
        push(functions, None, "v1.17.2", newer)
    functions.hub.refuse_label = False
    push(functions, None, "v1.17.2", newer)
    assert functions.hub.removed == [("functions", n, "needs-human")]


def test_a_push_that_was_not_recorded_is_found_again(functions):
    n, commit = push(functions)
    assert push(functions) == (n, commit) and functions.pushes() == ["functions"]
    # Also if the PR was not opened any more.
    functions.hub.pulls.clear()
    assert push(functions)[1] == commit and len(functions.hub.pulls) == 1


def test_a_newer_release_or_a_newer_master_replaces_the_commit_in_the_same_pr(functions):
    n, first = push(functions)
    newer = proposed(functions, tag="v1.17.2", commit="8" * 40)
    again, second = push(functions, first, "v1.17.2", newer)
    assert again == n and branch_of(functions) == second != first
    assert functions.hub.pulls["functions", n]["title"] == "chore: bump formats to v1.17.2"
    assert functions.parents("functions", second) == [functions.master]
    master = on_master(functions, {"docs.md": "new\n"}, "functions")
    third = push(functions, second, "v1.17.2", newer, master)[1]
    assert functions.parents("functions", third) == [master] and len(functions.hub.pulls) == 1


@pytest.mark.parametrize("who, removed", [(LOGIN, True), ("mary", False)])
def test_a_newer_release_takes_back_only_the_pipeline_s_own_stop(functions, who, removed):
    n, first = push(functions)
    event = {"event": "labeled", "label": {"name": "needs-human"}, "actor": {"login": who}, "created_at": "2026-12-19T00:00:00Z"}
    functions.hub.label_events["functions", n] = [event]
    push(functions, first)  # the same release: the stop stays
    assert functions.hub.removed == []
    push(functions, None, "v1.17.2", proposed(functions, tag="v1.17.2", commit="8" * 40))
    assert functions.hub.removed == ([("functions", n, "needs-human")] if removed else [])


def test_a_push_of_somebody_else_stops_the_bump_and_stays(functions):
    _, first = push(functions)
    tree = functions.clone("functions", first)
    (tree / "by-hand.txt").write_text("x\n")
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "by hand", cwd=tree)
    git("push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    theirs = branch_of(functions)
    for head in (first, None):
        with pytest.raises(HeadMoved, match="the branch of the bump in functions"):
            push(functions, head)
    assert branch_of(functions) == theirs
    functions.bare_git("functions", "update-ref", "-d", f"refs/heads/{BRANCH}")
    with pytest.raises(HeadMoved, match="deleted"):
        push(functions, first)


def test_a_pr_of_somebody_else_for_the_branch_stops_the_bump(functions):
    n, _ = push(functions)
    functions.hub.pulls["functions", n]["user"] = {"login": "somebody"}
    with pytest.raises(PublishError, match="did not open"):
        push(functions)


def test_a_dry_run_pushes_nothing(functions, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    (tmp_path / "lock.patch").write_bytes(proposed(functions))

    def run(*flags):
        argv = ["bump", "--tag", TAG, "--master", functions.master, "--head", "", "--lock", tmp_path / "lock.patch",
                "--out", tmp_path / "out", "--login", LOGIN, "--work", tmp_path / f"work{len(flags)}", *flags]  # fmt: skip
        return pulls.main([str(a) for a in argv], functions.hub, functions.remote)

    assert run("--dry-run") == 0
    assert branch_of(functions) is None and not functions.hub.pulls and not list((tmp_path / "out").iterdir())
    text = (tmp_path / "summary").read_text()
    assert 'tag = "v1.17.1"' in text and "```diff" in text
    assert run() == 0
    assert loop.read_bump_run(tmp_path / "out") == ((100, branch_of(functions)), "", False)
    (tmp_path / "lock.patch").write_bytes(proposed(functions, NOT_THE_BUMP["another file"]))
    assert run("--dry-run") == 1
    assert "changes other files" in loop.read_bump_run(tmp_path / "out")[1]


def real(name):
    data = (Path(__file__).parent / "fixtures/bump_354" / name).read_bytes()
    return (gzip.decompress(data) if name.endswith(".gz") else data).decode()


def test_the_first_bump_by_hand(functions):
    """functions#354: its parent and the release give the pins and the lockfile that were merged."""
    commit = "23714b464c8e9512126ca4f77c4fec59f08a00f3"
    functions.hub.tags["formats", "v1.17.2"] = commit
    crates = {f"datafusion/bio-function-{x}/Cargo.toml": x for x in ("pileup", "vep")}
    old = {path: real(f"{x}.toml") for path, x in crates.items()} | {"Cargo.lock": real("Cargo.lock.gz")}
    master = on_master(functions, old | {MANIFEST: None}, "functions")

    def lock_only(tree):
        (tree / "lock.patch").write_text(real("Cargo.lock.patch"))
        git("apply", "lock.patch", cwd=tree)
        (tree / "lock.patch").unlink()

    def pins(tree):
        lock_only(tree)
        for path in crates:
            (tree / path).write_text(tagged((tree / path).read_text(), "v1.17.2"))

    def merged(tree):
        lock_only(tree)
        for path, x in crates.items():
            (tree / path).write_text(real(f"{x}.merged.toml"))

    _, head = push(functions, tag="v1.17.2", lock=proposed(functions, pins, move=False), master=master)

    def code(text):
        return [line for line in text.splitlines() if not line.startswith("#")]

    found = {path: functions.show("functions", head, path) for path in crates}
    assert {p: code(t) for p, t in found.items()} == {p: code(real(f"{x}.merged.toml")) for p, x in crates.items()}
    assert sum(t.count('tag = "v1.17.2"') for t in found.values()) == 7
    check_bump(functions.pulls(), "v1.17.2", head, index=no_index)
    # By hand the comment above the pins changed too. The pipeline moves pins only.
    with pytest.raises(InvalidLock, match="changes more"):
        push(functions, head, "v1.17.2", proposed(functions, merged, move=False), master)


# --- the calls ---


class OnePr(LandHub):
    """The PR of the bump, for the last look before it is queued."""

    def __init__(self, found):
        self.found, self.queued = found, []

    def pull(self, repo, n):
        assert (repo, n) == ("functions", 354)
        return self.found

    def enqueue(self, node_id, head):
        self.queued.append((node_id, head))


WRITER = loop.Writer  # some tests replace it


def writer(hub):
    w = WRITER.__new__(WRITER)
    w.config, w.hub = CONFIG, hub
    return w


PULL = PullState(True, False, sha("354"), False, "PR_354", APP, BRANCH, "master")


@pytest.mark.parametrize("found, b", [
    (replace(PULL, head=sha("9")), WAITING),
    (replace(PULL, open=False), WAITING),
    (replace(PULL, author="mary"), WAITING),
    (replace(PULL, branch="pipeline/other"), WAITING),
    (replace(PULL, branch=None), WAITING),
    (replace(PULL, base="release"), WAITING),
    (PULL, STOPPED),
    (PULL, MERGED),
    (PULL, replace(WAITING, stopping=True)),
])  # fmt: skip
def test_the_bump_is_looked_at_again_before_it_is_queued(found, b):
    good, bad = OnePr(PULL), OnePr(found)
    writer(good).enqueue_bump(WAITING)
    assert good.queued == [("PR_354", sha("354"))]
    with pytest.raises(loop.Changed):
        writer(bad).enqueue_bump(b)
    assert bad.queued == []


def test_a_step_is_done_only_for_the_recorded_bump():
    action = BumpAction(WAITING, "enqueue", "green")
    for recorded in ([], [QUEUED], [replace(WAITING, head=sha("9"))], [replace(WAITING, stopping=True)]):
        hub = OnePr(PULL)
        assert loop.carry_out_bump(writer(hub), action, recorded) == (False, "") and hub.queued == []
    hub = OnePr(PULL)
    assert loop.carry_out_bump(writer(hub), action, [WAITING]) == (True, "") and len(hub.queued) == 1


@pytest.mark.parametrize("change", [
    {"step": "resume"}, {"step": "release"}, {"step": "stop"}, {"why": 1}, {"more": 1},
    {"bump": bump.to_json(MAKING)}, {"bump": bump.to_json(MERGED)}, {"bump": {}},
])  # fmt: skip
def test_a_step_that_the_scan_does_not_plan_is_refused(change):
    good = bump.action_json(BumpAction(WAITING, "enqueue", "green"))
    assert bump.action_from_json(json.loads(json.dumps(good))) == BumpAction(WAITING, "enqueue", "green")
    with pytest.raises(ValueError):
        bump.action_from_json(good | change)


# --- scans, without network ---


class BumpWorld(LandWorld):
    """GitHub with all three repos. A formats release is there from the start or comes from the sets."""

    def __init__(self):
        super().__init__()
        self.prs = {}
        self.queue = {"formats": [], "functions": [], "polars-bio": []}
        self.logs = {"formats": [], "functions": []}  # runs of release.yml
        self.has = {"formats": [("v1.17.1", set())], "functions": [("v0.28.0", set())]}  # tag, its commits
        self.master = {"functions": {"formats": "v1.17.1"}, "polars-bio": {"formats": "v1.17.1", "functions": "v0.28.0"}}
        self.green_at = {}  # commit -> when its CI is green
        self.exact = True
        self.strange = False  # whether the release of formats was made from a branch
        self.no_answer = None  # the status with which GitHub refuses to say that, 0 for none
        self.calls = []
        self.run_log = []
        self.refuse = set()  # calls that GitHub refuses

    def newest_release(self, repo):
        self.calls.append("newest_release")
        return self.has[repo][-1][0]

    def locked_tags(self, repo, upstream):
        self.calls.append("locked_tags")
        return frozenset({self.master[repo][upstream]})

    def branch_head(self, repo, name):
        return next((p.head for (r, _), p in self.prs.items() if r == repo and p.branch == name and p.open), None)

    def release_on_master(self, repo, tag):
        if self.no_answer is not None:
            raise GhError(1, "GET the tag", self.no_answer or None)
        return not self.strange

    def is_exact_bump(self, b):
        self.calls.append("is_exact_bump")
        return self.exact

    def open_pulls(self, repo):
        return [
            OpenPull(
                r, n, p.head, p.author, {}, {}, None, pins_skipped=r != "formats", branch=p.branch,
                checks={p.head: dict.fromkeys(p.green, "success")},
            )
            for (r, n), p in self.prs.items() if r == repo and p.open
        ]  # fmt: skip

    def pull(self, repo, n):
        p = self.prs[repo, n]
        return PullState(p.open, p.merged is not None, p.head, False, f"{repo} {n}", p.author, p.branch, "master")

    def checks(self, repo, commit):
        late = self.clock < self.green_at.get(commit, NOW)
        return [loop.CheckRun(1, "ci-ok", "github-actions", "in_progress" if late else "completed", None if late else "success", NOW)]

    def own_checks(self, repo, commit):
        return dict.fromkeys(self.pr_of(commit).green, "success")

    def runs(self, file, now):
        return self.run_log if file == "bump.yml" else []

    def release_runs(self, repo, since):
        return [r for r in self.logs[repo] if not r.done or r.created >= since]

    def release_with(self, repo, commit):
        tag, commits = self.has[repo][-1]
        return tag if commit in commits else None

    def pins(self, repo, commit):
        return self.master[repo] if commit == "master" else self.pr_of(commit).pins

    def go_on(self):
        for repo, waiting in self.queue.items():
            assert len(waiting) <= 1
            for _, n in waiting:
                p = self.prs[repo, n]
                p.merged, p.merged_at, p.open = sha(f"abc{n}"), self.clock, False
                if repo != "formats":
                    self.master[repo] = self.master[repo] | p.pins
            waiting.clear()
        for repo, runs in self.logs.items():
            for i, r in enumerate(runs):
                if not r.done:
                    runs[i] = replace(r, done=True, worked=True)
                    merged = {p.merged for (x, _), p in self.prs.items() if x == repo and p.merged}
                    major, minor, patch = self.has[repo][-1][0].split(".")
                    self.has[repo].append((f"{major}.{minor}.{int(patch) + 1}", merged))


class BumpHub(LandHub):
    def _try(self, call):
        if call in self.world.refuse:
            raise GhError(403, f"POST {call}", said="Resource not accessible by integration")

    def enqueue(self, node_id, head):
        self._try("enqueue")
        super().enqueue(node_id, head)

    def dequeue(self, node_id):
        self._try("dequeue")
        super().dequeue(node_id)

    def merge_state(self, repo, n):
        return self.world.merge_state(repo, n)

    def post_comment(self, repo, n, marker, body):
        self._try("comment")
        assert body.startswith(marker)
        self.world.talk.setdefault((repo, n), []).append(Comment(1, APP, body))

    def start_release(self, repo):
        self._try("release")
        self.world.logs[repo].append(WorkflowRun(1, "bug-pipeline-release", self.world.clock, False, False))

    def branch_head(self, repo, name):
        there = [p for (r, _), p in self.world.prs.items() if r == repo and name == p.branch and not hasattr(p, "gone")]
        return next((p.head for p in there), None)

    def delete_branch(self, repo, name):
        self._try("delete")
        super().delete_branch(repo, name)
        for (r, _), p in self.world.prs.items():
            if (r, name) == (repo, p.branch):
                p.open, p.gone = False, True


class BumpSim:
    """scan.yml with land.yml and bump.yml, for sets of any repos."""

    def __init__(self, *sets):
        w = self.world = BumpWorld()
        self.writer = writer(BumpHub(w))
        self.sets, self.bump, self.log, self.switch = [], None, [], True
        self.opened, self.alerts, self.bump_runs = 0, [], 0
        for n, repos in sets:
            prs = {r: n * 10 + i for i, r in enumerate(repos)}
            self.sets.append(
                replace(
                    new_set("formats", n, "S", {}, NOW), status="ready", started=None, evidence="passed",
                    prs=prs, heads={r: sha(f"{x}") for r, x in prs.items()},
                )
            )  # fmt: skip
            for r, x in prs.items():
                self.add(r, x, sha(f"{x}"), f"bugfix/formats-{n}")

    def add(self, repo, n, head, branch, pins=None):
        p = LandPr(n, head, pins or {})
        p.author, p.branch, p.green = APP, branch, set(BOTH)
        self.world.prs[repo, n] = p
        return p

    def approve(self, n):
        s = next(s for s in self.sets if s.number == n)
        lead = next(r for r in ("formats", "functions", "polars-bio") if r in s.prs)
        self.world.label(lead, s.prs[lead], loop.APPROVE, "mary")

    def released(self, tag="v1.17.2"):
        self.world.has["formats"].append((tag, set()))

    def scan(self):
        w = self.world
        seen = {
            ("formats", s.number): (s, loop.read_facts(w, s, CONFIG, w.clock, landing=self.switch))
            for s in self.sets if s.status != "closed"
        }  # fmt: skip
        bump_seen = loop.look_for_bump(w, self.bump, CONFIG, w.clock, self.switch)
        out = loop.plan(self.sets, seen, {}, CONFIG, w.clock, landing=self.switch, with_bump=bump_seen)
        self.sets, self.bump = out.sets, out.bump
        for start in out.starts:
            self.land_run(int(start.inputs["number"]))
        if out.bump_start:
            self.bump_run()
        if self.bump and self.bump.stopping and self.bump.pr is None:
            self.alerts.append(bump.alert_text(self.bump, CONFIG))
            self.bump = bump.stopped(self.bump)
        # The checks, as the next job of the scan reports them.
        for r in loop.due_checks(w, self.sets, CONFIG, self.bump)[0]:
            if r.name == APPROVAL_CHECK:
                p = w.pr_of(r.commit)
                p.green = p.green | {r.name} if r.conclusion == "success" else p.green - {r.name}
        actions = loop.actions_from_json(loop.actions_json(out.actions))
        done = loop.carry_out(self.writer, actions, w.clock)
        self.log += [(actions[i].set["number"], actions[i].step, actions[i].release or (actions[i].queue or [None])[0]) for i in done]
        self.sets = loop.record_done(self.sets, actions, done, CONFIG, w.clock + MINUTE)
        if out.bump_step:
            a = bump.action_from_json(json.loads(json.dumps(bump.action_json(out.bump_step))))
            worked, refused = loop.carry_out_bump(self.writer, a, [self.bump])
            if worked:
                self.log.append(("bump", a.step, None))
            self.bump = bump.action_done(a, worked, refused, w.clock + MINUTE)
        w.clock += 5 * MINUTE
        w.go_on()
        w.clock += 5 * MINUTE
        return out

    def land_run(self, n):
        s = next(s for s in self.sets if s.number == n)
        repo = loop.next_repo(s, s.merged)
        p = self.world.prs[repo, s.prs[repo]]
        p.pins = {r: s.tags[r] for r in s.prs if r in s.tags and r != repo}
        p.head, p.mergeable = sha(f"{len(self.log)}d{n}"), True
        new = land_ended(s, self.world.clock, (repo, p.head), "passed", "")
        self.sets = [new if x is s else x for x in self.sets]

    def bump_run(self):
        """bump.yml, with CI of half an hour on its commit."""
        self.bump_runs += 1
        w, b = self.world, self.bump
        n = b.pr or 354 + self.opened
        if b.pr is None:
            self.opened += 1
            self.add("functions", n, "", BRANCH)
        p = w.prs["functions", n]
        p.head, p.pins, p.green, p.mergeable = sha(f"b{self.bump_runs}"), {"formats": b.tag}, {PINS_CHECK}, True
        w.green_at[p.head] = w.clock + 30 * MINUTE
        self.bump = bump_ended(b, w.clock, (n, p.head), "")

    def run(self, scans=30):
        for _ in range(scans):
            self.scan()

    def steps(self, who):
        return [(step, what) for x, step, what in self.log if x == who and step in ("enqueue", "release", "drop", "stop")]

    def said(self, n=354):
        return [c.body for c in self.world.talk.get(("functions", n), [])]


def test_a_release_alone_is_followed():
    sim = BumpSim()
    sim.run(3)
    assert sim.bump is None and sim.world.calls == ["newest_release", "locked_tags"] * 3
    sim.released()
    sim.run()
    assert (sim.bump.status, sim.bump.tag, sim.opened, sim.bump_runs) == ("released", "v1.17.2", 1, 1)
    assert sim.steps("bump") == [("enqueue", None), ("release", None)]
    assert len(sim.world.logs["functions"]) == 1 and sim.world.master["functions"] == {"formats": "v1.17.2"}
    assert sim.said() == []  # nobody has to do anything
    # The report was made once, and a scan with nothing to do asks GitHub once.
    assert sim.world.calls.count("is_exact_bump") == 1
    sim.world.calls.clear()
    sim.scan()
    assert sim.world.calls == ["newest_release"]


def test_one_release_of_functions_has_the_bump_and_the_fix_of_a_set():
    """Two sets land with one release of formats, and a third one has a functions PR then."""
    sim = BumpSim((1, ("formats", "polars-bio")), (2, ("formats", "polars-bio")), (3, ("functions", "polars-bio")))
    sim.approve(1), sim.approve(2)
    while sim.bump is None:
        sim.scan()
    sim.approve(3)
    sim.run()
    assert [s.status for s in sim.sets] == ["closed"] * 3 and sim.bump.status == "released"
    assert sim.opened == 1 and len(sim.world.logs["functions"]) == 1 and len(sim.world.logs["formats"]) == 1
    # The set's PR went first, and the release waited for the bump in the queue.
    order = [x for x in sim.log if x[1] in ("enqueue", "release")]
    of_functions = [order.index(x) for x in ((3, "enqueue", "functions"), ("bump", "enqueue", None), (3, "release", "functions"))]
    assert of_functions == sorted(of_functions)
    assert sim.bump.release_asked is None  # the set asked for both
    tag, commits = sim.world.has["functions"][-1]
    assert {sim.world.prs["functions", 30].merged, sim.bump.merged} <= commits
    # polars-bio moved to the new formats without waiting for the bump.
    assert order.index((1, "enqueue", "polars-bio")) < order.index(("bump", "enqueue", None))
    assert sim.world.prs["polars-bio", 31].pins == {"functions": tag}


def test_a_set_that_moves_the_pins_itself_makes_the_bump_needless():
    """Two sets wait for a release of formats, and one of them has a functions PR too: its landing
    commit moves the same pins."""
    sim = BumpSim((1, ("formats", "polars-bio")), (2, ("formats", "functions", "polars-bio")))
    sim.approve(1), sim.approve(2)
    sim.run()
    assert [s.status for s in sim.sets] == ["closed", "closed"]
    assert sim.opened == 1 and len(sim.world.logs["functions"]) == 1
    assert sim.steps("bump") == [("drop", None)] and sim.bump.status == "released" and sim.bump.merged is None
    (said,) = sim.said()
    assert "pins formats v1.17.2 already" in said and "@" not in said
    assert not sim.world.prs["functions", 354].open and "needs-human" not in sim.world.labels_on.get(("functions", 354), ())
    assert sim.world.master["functions"] == {"formats": "v1.17.2"}


def test_a_newer_release_replaces_a_bump_that_is_not_queued():
    sim = BumpSim()
    sim.released()
    sim.run(2)
    assert sim.bump.status == "waiting"
    sim.released("v1.17.3")
    sim.run()
    assert (sim.bump.status, sim.bump.tag, sim.opened, sim.bump_runs) == ("released", "v1.17.3", 1, 2)
    assert sim.world.master["functions"] == {"formats": "v1.17.3"}


@pytest.mark.parametrize("merged", [False, True])
def test_a_newer_release_does_not_replace_a_bump_that_was_queued_without_a_record(merged):
    """The answer of the enqueue was lost, or a person queued it."""
    sim = waiting()
    sim.world.queue["functions"].append(("functions", 354))
    if merged:
        sim.world.go_on()
    sim.released("v1.17.3")
    sim.scan()
    assert (sim.bump.status, sim.bump.tag, sim.bump_runs) == ("merged" if merged else "queued", "v1.17.2", 1)
    sim.run()
    assert (sim.bump.status, sim.bump.tag, sim.opened, sim.bump_runs) == ("released", "v1.17.3", 2, 2)


def waiting(scans=2):
    sim = BumpSim()
    sim.released()
    sim.run(scans)
    assert sim.bump.status == "waiting"
    return sim


def test_the_approval_is_taken_back_if_the_commit_is_not_the_bump():
    sim = waiting()
    sim.world.exact = False
    sim.world.prs["functions", 354].green = {PINS_CHECK}
    sim.run(6)
    assert sim.bump.status == "waiting" and sim.steps("bump") == []
    sim.world.exact = None  # crates.io does not answer
    sim.run(2)
    assert sim.steps("bump") == []


def test_a_stop_has_one_comment_and_the_label_also_if_github_refuses_calls():
    sim = waiting()
    p = sim.world.prs["functions", 354]
    p.open = False
    sim.world.refuse = {"comment"}
    sim.run(3)
    assert sim.bump.stopping and sim.bump.status == "waiting" and sim.said() == []
    assert "needs-human" in sim.world.labels_on["functions", 354]  # each call is tried
    sim.world.refuse = set()
    p.open = True  # it is never taken back
    sim.run(3)
    assert sim.bump.status == "stopped" and not sim.bump.stopping
    (said,) = sim.said()
    assert "the PR was closed" in said and "releases/tag/v1.17.2" in said and "@" not in said
    sim.run(5)
    assert len(sim.said()) == 1 and sim.bump_runs == 1


def test_only_a_maintainer_or_a_newer_release_starts_it_again():
    sim = waiting()
    sim.world.label("functions", 354, "pipeline:skip", "mary")
    sim.run(2)
    assert sim.bump.status == "stopped" and "pipeline:skip" in sim.bump.reason
    sim.world.label("functions", 354, "pipeline:skip", "mary", present=False)
    sim.world.label("functions", 354, "needs-human", "a-stranger", present=False)
    sim.run(2)
    assert sim.bump.status == "stopped"
    sim.world.label("functions", 354, "needs-human", "mary", present=False)
    sim.run()
    assert sim.bump.status == "released" and sim.opened == 1
    sim = waiting()
    sim.world.prs["functions", 354].open = False
    sim.run(2)
    assert sim.bump.status == "stopped"
    sim.released("v1.17.3")
    sim.run()
    assert (sim.bump.status, sim.bump.tag, sim.opened) == ("released", "v1.17.3", 2)


def test_switched_off_takes_the_bump_out_of_the_queue_and_none_starts():
    sim = waiting()
    sim.world.go_on = lambda: None  # the queue is slow
    sim.run(3)
    assert sim.bump.status == "queued" and sim.world.queue["functions"] == [("functions", 354)]
    sim.switch = False
    sim.world.calls.clear()
    sim.world.refuse = {"dequeue"}
    sim.run(1)
    assert sim.bump.stopping and "needs-human" in sim.world.labels_on["functions", 354] and len(sim.said()) == 1
    sim.world.refuse = set()
    sim.run(2)
    assert sim.world.queue["functions"] == [] and sim.bump.status == "stopped"
    assert "LANDING_ENABLED" in sim.said()[0] and len(sim.said()) == 1
    assert "newest_release" not in sim.world.calls
    off = BumpSim()
    off.released()
    off.switch = False
    off.run(2)
    assert off.bump is None and off.world.calls == []


def test_a_release_that_github_refuses_is_named_when_the_bump_stops():
    sim = BumpSim()
    sim.released()
    sim.world.refuse = {"release"}
    sim.run(60)
    assert sim.bump.status == "stopped" and sim.bump.merged
    (said,) = sim.said()
    assert "no progress for 6 hours" in said and "starting the release of functions" in said and "is merged, but" in said


def test_three_lost_runs_stop_a_bump_without_a_pr_and_open_an_issue():
    sim = BumpSim()
    sim.released()
    sim.bump_run = lambda: None
    sim.run(12)
    assert sim.bump.status == "stopped" and sim.bump.pr is None and sim.bump.attempts == 3
    (text,) = sim.alerts
    assert "3 runs of bump.yml in a row" in text and "before it had a PR" in text and "@" not in text


def moved_by_a_person(sim):
    sim.world.master["functions"] = {"formats": "v1.17.2"}


def test_pins_that_move_after_a_lost_run_make_the_bump_needless():
    sim = BumpSim()
    sim.released()
    sim.bump_run = lambda: None
    sim.run(1)
    moved_by_a_person(sim)
    sim.run(4)
    assert (sim.bump.status, sim.bump.stopping, sim.alerts, sim.opened) == ("released", False, [], 0)


def test_pins_that_a_person_moves_after_a_stop_make_the_bump_needless():
    sim = waiting()
    sim.world.label("functions", 354, "pipeline:skip", "mary")
    sim.run(2)
    sim.world.label("functions", 354, "pipeline:skip", "mary", present=False)
    moved_by_a_person(sim)
    sim.run(1)
    assert sim.bump.status == "stopped"
    sim.world.label("functions", 354, "needs-human", "mary", present=False)
    sim.run(3)
    assert sim.bump.status == "released" and sim.steps("bump")[-1][0] == "drop" and not sim.world.prs["functions", 354].open
    assert len(sim.said()) == 2 and "needs-human" not in sim.world.labels_on["functions", 354] and sim.bump_runs == 1


@pytest.mark.parametrize("branch", ["stays", "deleted"])
def test_a_stopped_bump_whose_pr_a_person_closed_for_other_pins_just_ends(branch):
    """Somebody else pushed to it, so the App has nothing to close, and must not delete that commit."""
    sim = waiting()
    p = sim.world.prs["functions", 354]
    p.head = sha("999")
    sim.run(2)
    assert sim.bump.status == "stopped" and "somebody else pushed" in sim.said()[0]
    moved_by_a_person(sim)
    p.open = False
    if branch == "deleted":
        p.gone = True
    sim.world.label("functions", 354, "needs-human", "mary", present=False)
    log = list(sim.log)
    sim.run(5)
    assert sim.bump.status == "released" and "already" in sim.bump.reason and not sim.bump.stopping
    assert sim.log == log and len(sim.said()) == 1 and sim.world.deleted == []
    assert "needs-human" not in sim.world.labels_on["functions", 354]
    sim.released("v1.17.3")  # and the next release gets its bump
    sim.bump_run = lambda: None
    sim.run(1)
    assert (sim.bump.tag, sim.bump.pr) == ("v1.17.3", None)


def test_a_drop_whose_record_was_lost_ends_as_a_drop():
    sim = waiting()
    moved_by_a_person(sim)
    before = sim.bump
    sim.run(1)
    assert sim.bump.status == "released" and not sim.world.prs["functions", 354].open
    sim.bump = before
    sim.run(2)
    assert sim.bump.status == "released" and len(sim.said()) == 1
    assert "needs-human" not in sim.world.labels_on.get(("functions", 354), ())


def test_a_bump_to_a_release_of_a_branch_stops():
    sim = waiting()
    sim.world.strange, sim.world.exact = True, False
    sim.run(2)
    assert sim.bump.status == "stopped" and "not on master of formats" in sim.said()[0]


def test_a_release_whose_tag_was_deleted_stops_the_bump():
    sim = waiting()
    sim.world.has["formats"].pop()
    sim.world.no_answer = 404
    sim.run(4)
    assert sim.bump.status == "stopped" and "needs-human" in sim.world.labels_on["functions", 354]
    (said,) = sim.said()
    assert "the tag of the release v1.17.2 of formats was deleted" in said


def test_a_newer_release_replaces_a_bump_whose_tag_was_deleted():
    sim = waiting()
    sim.world.has["formats"].pop()
    sim.world.no_answer = 404
    sim.released("v1.17.3")
    sim.run(1)
    assert (sim.bump.tag, sim.bump.pr, sim.bump_runs) == ("v1.17.3", 354, 2)
    sim.world.no_answer = None
    sim.run()
    assert sim.bump.status == "released" and sim.said() == []


@pytest.mark.parametrize("status", [0, 403, 502])
@pytest.mark.parametrize("rule", ["6 hours", "pipeline:skip", "LANDING_ENABLED", "newer"])
def test_the_other_rules_work_while_github_does_not_say_where_a_release_is(rule, status):
    sim = waiting()
    sim.world.no_answer = status
    sim.world.green_at = dict.fromkeys(sim.world.green_at, NOW + 99 * HOUR)  # CI hangs
    sim.run(2)
    assert sim.bump.status == "waiting" and not sim.bump.stopping  # that alone is no reason to stop
    if rule == "newer":
        sim.released("v1.17.3")
        sim.run(1)
        assert (sim.bump.tag, sim.bump_runs) == ("v1.17.3", 2)
        return
    if rule == "pipeline:skip":
        sim.world.label("functions", 354, rule, "mary")
    sim.switch = rule != "LANDING_ENABLED"
    sim.run(40 if rule == "6 hours" else 2)
    (said,) = sim.said()
    assert sim.bump.status == "stopped" and rule in said


@pytest.mark.parametrize("pr", [354, None])
def test_a_commit_that_three_lost_runs_left_is_for_a_person(pr):
    """The drop would leave a PR open that nobody looks after."""
    sim = BumpSim()
    sim.released()
    sim.add("functions", 354, sha("999"), BRANCH)  # pushed, but not recorded
    sim.bump = Bump("v1.17.2", "making", pr, sha("354") if pr else None, None, NOW, "", started=NOW, attempts=3)
    sim.world.clock = NOW + 20 * MINUTE
    moved_by_a_person(sim)
    sim.run(40)
    assert sim.bump.status == "stopped" and sim.world.prs["functions", 354].open and sim.steps("bump") == ([("stop", None)] if pr else [])
    told = sim.said() if pr else sim.alerts
    assert len(told) == 1 and "may have left a commit" in told[0] and "This PR is closed" not in told[0]


def test_a_drop_that_leaves_the_branch_has_not_worked(capsys):
    world = BumpWorld()
    w = writer(BumpHub(world))
    p = world.prs["functions", 354] = LandPr(0, sha("999"))
    p.author, p.branch = APP, BRANCH
    worked, refused = loop.carry_out_bump(w, BumpAction(WAITING, "drop", "why"), [WAITING])
    assert not worked and "deleting the branch" in refused and "another commit" in refused
    assert p.open and ("functions", 354) not in world.talk  # it does not say that the PR is closed
    p.head = WAITING.head
    assert loop.carry_out_bump(w, BumpAction(WAITING, "drop", "why"), [WAITING]) == (True, "")
    assert not p.open and len(world.talk["functions", 354]) == 1
    # Its record was lost: the branch is gone, and that is fine.
    assert loop.carry_out_bump(w, BumpAction(WAITING, "drop", "why"), [WAITING]) == (True, "")
    assert len(world.talk["functions", 354]) == 1


def let_go_after_a_stop():
    sim = waiting()
    sim.world.label("functions", 354, "pipeline:skip", "mary")
    sim.run(2)
    sim.world.label("functions", 354, "pipeline:skip", "mary", present=False)
    sim.world.clock += 99 * HOUR  # the stop is old when a person comes back to it
    sim.world.label("functions", 354, "needs-human", "mary", present=False)
    return sim


@pytest.mark.parametrize("why", ["refused", "another commit"])
def test_a_drop_that_cannot_be_finished_ends_in_one_stop(why):
    sim = let_go_after_a_stop()
    moved_by_a_person(sim)
    if why == "refused":
        sim.world.refuse = {"delete"}
    else:
        sim.writer.hub.branch_head = lambda repo, name: sha("999")  # pushed right after the scan
    sim.run(20)
    assert sim.bump.status == "waiting" and len(sim.said()) == 1  # it has 6 hours from then
    sim.run(40)
    assert sim.bump.status == "stopped" and "needs-human" in sim.world.labels_on["functions", 354]
    assert len(sim.said()) == 2 and "deleting the branch" in sim.said()[1] and "no progress for 6 hours" in sim.said()[1]
    stopped, log = sim.bump, list(sim.log)
    sim.run(60)
    assert (sim.bump, sim.log, len(sim.said())) == (stopped, log, 2)


def test_a_stopped_bump_that_a_person_merged_gets_its_release():
    sim = let_go_after_a_stop()
    moved_by_a_person(sim)
    p = sim.world.prs["functions", 354]
    p.merged, p.merged_at, p.open = sha("abc"), sim.world.clock, False
    sim.run(5)
    assert sim.bump.status == "released" and sim.steps("bump")[-1][0] == "release" and len(sim.said()) == 1


@pytest.mark.parametrize("fault", ["hang", "error"])
def test_a_check_of_the_bump_that_hangs_or_breaks_costs_only_its_own_report(fault, monkeypatch, capsys):
    sim = BumpSim()
    sim.bump = WAITING
    sim.add("functions", 354, sha("354"), BRANCH).green = set()
    sim.add("functions", 9, sha("9"), "feature").green = set()
    release = threading.Event()

    def check(b):
        if fault == "error":
            raise RuntimeError("what")
        release.wait(30)

    sim.world.is_exact_bump = check
    monkeypatch.setattr(loop, "EXACT_SECONDS", 0.2)
    due, _ = loop.due_checks(sim.world, [], CONFIG, sim.bump)
    release.set()
    assert {(r.commit, r.name) for r in due} >= {(sha("9"), APPROVAL_CHECK)}
    assert (sha("354"), APPROVAL_CHECK) not in {(r.commit, r.name) for r in due}
    assert "could not be checked" in capsys.readouterr().out


def test_a_set_waits_while_the_bump_is_in_the_merge_queue():
    sim = BumpSim((3, ("functions", "polars-bio")))
    sim.bump = replace(QUEUED, tag="v1.17.2", updated=NOW)
    p = sim.add("functions", 354, sha("354"), BRANCH, {"formats": "v1.17.2"})
    sim.world.queue["functions"].append(("functions", 354))
    sim.approve(3)
    sim.world.go_on = lambda: None
    sim.run(4)
    assert sim.sets[0].status == "landing" and sim.steps(3) == []
    del sim.world.go_on
    sim.run()
    assert p.merged and sim.sets[0].status == "closed" and len(sim.world.logs["functions"]) == 1


def test_releases_count_the_bump_like_a_set():
    facts = BumpFacts(merged=sha("a"))
    assert releases_due([], {}, NOW, (MERGED, facts)) == ["functions"]
    for b, f in (
        (MERGED, replace(facts, off=True)), (MERGED, replace(facts, tag="v1.0.0")), (QUEUED, GREEN), (WAITING, GREEN),
        (replace(MERGED, stopping=True), facts), (replace(MERGED, release_asked=NOW), facts),
        (MERGED, replace(facts, releases=(replace(FAILED, done=False),))), (MERGED, replace(facts, releases=(FAILED, FAILED))),
    ):  # fmt: skip
        assert releases_due([], {}, NOW, (b, f)) == []
    assert releases_due([NEXT], {}, NOW, (MERGED, facts)) == []  # its PR comes next


# --- the commands ---


class StateServer(FakeGh):
    """bumps.json on the branch `state`, and what the scan writes in this repository."""

    def __init__(self, text=None):
        super().__init__({})
        self.text, self.version, self.started, self.alerts = text, 1, [], []
        self.no_alert = False

    @property
    def bump(self):
        found = bump.parse(json.loads(self.text)) if self.text else []
        return found[0] if found else None

    @bump.setter
    def bump(self, b):
        self.text, self.version = json.dumps([bump.to_json(b)]), self.version + 1

    def answer(self, method, path, payload):
        if "/contents/bumps.json" in path and method == "GET":
            if self.text is None:
                return http_error(404, "Not Found")
            return {"encoding": "base64", "content": base64.b64encode(self.text.encode()).decode(), "sha": f"v{self.version}"}
        if "/contents/bumps.json" in path:
            if payload.get("sha") != (f"v{self.version}" if self.text is not None else None):
                return http_error(409, "does not match")
            self.text = base64.b64decode(payload["content"]).decode()
            self.version += 1
            return {"content": {"sha": f"v{self.version}"}}
        if path.endswith("/dispatches"):
            self.started.append((path.split("/")[-2], payload["inputs"]))
            return NO_CONTENT
        assert "/bug-pipeline/issues" in path, path
        if method == "GET":
            return pages([])
        if self.no_alert:
            return http_error(500, "no")
        self.alerts.append(payload)
        return {"number": 1}


class Commands:
    """The commands of scan.yml and bump.yml on one server and one world, without a set."""

    def __init__(self, tmp_path, monkeypatch, outputs):
        self.dir, self.outputs, self.server, self.world = tmp_path, outputs, StateServer(), BumpWorld()
        self.hub = BumpHub(self.world)
        for name in ("PIPELINE_ENABLED", "LANDING_ENABLED"):
            monkeypatch.setenv(name, "true")
        self.sets = []
        monkeypatch.setattr(loop, "Reader", lambda *a: self.world)
        monkeypatch.setattr(loop, "Writer", lambda *a: writer(self.hub))
        monkeypatch.setattr(cli, "load_config", lambda file: CONFIG)
        monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: list(self.sets)))
        monkeypatch.setattr(cli, "_update_sets", lambda env, change: setattr(self, "sets", change(list(self.sets))))

    def run(self, *argv):
        args = cli._parser().parse_args([str(a) for a in argv])
        args.command(args, cli.Env(self.server, self.world.clock, lambda s: None))
        return self.outputs()

    def scan(self):
        """The jobs `sets`, `sets-steps` and `sets-record`."""
        shutil.rmtree(self.dir / "steps", ignore_errors=True)
        shutil.rmtree(self.dir / "done", ignore_errors=True)
        steps, plan, done = self.run("sets", "--plan", self.dir / "steps/plan.json"), self.dir / "steps/plan.json", self.dir / "done/done.json"
        if steps["steps"] == "true":
            try:
                self.run("sets-steps", "--plan", plan, "--done", done, "--login", APP)
            except cli.CommandError:
                pass  # the next job runs all the same
            self.run("sets-record", "--plan", plan, "--done", done)
        self.world.clock += 10 * MINUTE
        return steps


@pytest.fixture
def commands(tmp_path, monkeypatch):
    file = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(file))

    def outputs():
        lines = file.read_text().splitlines() if file.exists() else []
        file.unlink(missing_ok=True)
        return dict(line.split("=", 1) for line in lines)

    return Commands(tmp_path, monkeypatch, outputs)


def test_from_a_release_to_its_bump_with_the_commands(commands):
    c, w = commands, commands.world
    assert c.scan() == {"steps": "false"} and c.server.text is None  # nothing is due, so there is no file yet
    w.has["formats"].append(("v1.17.2", set()))
    assert c.scan() == {"steps": "false"}
    assert c.server.started == [("bump.yml", {"dry_run": "false"})] and c.server.bump.status == "making"
    found = c.run("bump-admit")
    assert (found["start"], found["tag"], found["head"], found["master"]) == ("true", "v1.17.2", "", "master")
    made = c.dir / "made"
    made.mkdir()
    (made / "bump.json").write_text(json.dumps({"tag": "v1.17.2", "pr": 354, "head": sha("354")}))
    c.run("bump-finish", "--started", "1", "--made", made)
    assert c.server.bump.status == "making"  # of another run
    c.run("bump-finish", "--started", found["started"], "--made", made)
    assert (c.server.bump.status, c.server.bump.pr, c.server.bump.head) == ("waiting", 354, sha("354"))
    p = LandPr(0, sha("354"), {"formats": "v1.17.2"})
    p.author, p.branch, p.green = APP, BRANCH, set(BOTH)
    w.prs["functions", 354] = p
    assert c.scan() == {"steps": "true"}
    assert w.queue["functions"] == [("functions", 354)] and c.server.bump.status == "queued"
    w.go_on()
    c.scan()
    assert c.server.bump.status == "merged" and c.server.bump.release_asked and len(w.logs["functions"]) == 1
    w.go_on()
    c.scan()
    assert c.server.bump.status == "released"


def test_a_refused_lockfile_opens_one_issue_because_there_is_no_pr(commands):
    c = commands
    c.server.bump = MAKING
    (c.dir / "problem.txt").write_text("the git dependency noodles-cram moves from a to b: a person has to update Cargo.lock\n")
    c.run("bump-finish", "--started", cli._microseconds(NOW), "--made", c.dir)
    assert c.server.bump.stopping
    c.server.no_alert = True
    c.scan()
    assert c.server.bump.stopping  # repeated until it works
    c.server.no_alert = False
    c.scan()
    c.scan()
    assert c.server.bump.status == "stopped" and len(c.server.alerts) == 1
    assert "noodles-cram" in c.server.alerts[0]["body"] and "bump.yml" in c.server.alerts[0]["body"]
    # A person tries it again by hand.
    c.world.has["formats"] = [(TAG, set())]
    c.world.master["functions"] = {"formats": "v1.17.0"}
    assert c.run("bump-admit")["start"] == "false"
    assert c.run("bump-admit", "--manual")["start"] == "true" and c.server.bump.status == "making"
    assert c.run("bump-admit", "--manual")["start"] == "false"


@pytest.mark.parametrize("b", [WAITING, STOPPED, replace(MAKING, stopping=True), None])
def test_who_may_not_start_the_bump(commands, b, monkeypatch):
    if b:
        commands.server.bump = b
    assert commands.run("bump-admit")["start"] == "false"
    if b:
        assert commands.run("bump-admit", "--manual")["start"] == "false"
    commands.server.bump = MAKING
    assert commands.run("bump-admit")["start"] == "true"
    for name in ("PIPELINE_ENABLED", "LANDING_ENABLED"):
        monkeypatch.setenv(name, "false")
        assert commands.run("bump-admit")["start"] == "false"
        monkeypatch.setenv(name, "true")


def test_a_dry_run_is_admitted_without_a_switch_and_records_nothing(commands, monkeypatch, capsys):
    monkeypatch.setenv("LANDING_ENABLED", "false")
    assert commands.run("bump-admit", "--dry-run")["start"] == "false"
    assert "functions pins v1.17.1, and the newest release is v1.17.1" in capsys.readouterr().out
    commands.world.has["formats"].append(("v1.17.2", set()))
    assert commands.run("bump-admit", "--dry-run", "--manual")["tag"] == "v1.17.2"
    assert commands.server.text is None and not commands.server.calls


@pytest.mark.parametrize("text", ["[1]", "{}", "no json", '[{"tag": "v1.2.3"}]'])
def test_a_damaged_record_stops_only_the_bump_with_one_line(commands, text, capsys):
    c = commands
    c.server.text = text
    c.world.has["formats"].append(("v1.17.2", set()))
    c.sets = [a_set(status="ready", evidence="passed")]
    for r, n in c.sets[0].prs.items():
        p = c.world.prs[r, n] = LandPr(n, sha(f"{n}"))
        p.author, p.branch, p.green = APP, "bugfix/functions-7", set(BOTH)
    assert c.run("sets", "--plan", c.dir / "steps/plan.json") == {"steps": "false"}
    out = capsys.readouterr().out
    assert out.count("Nothing is done for the bump") == 1 and "functions 7:" in out
    assert c.server.text == text and c.server.started == []
    assert c.run("sets-checks", "--out", c.dir / "steps/checks.json") == {"due": "true"}


def test_an_error_in_the_bump_never_costs_the_steps_of_the_sets(commands, monkeypatch, capsys):
    c = commands
    c.world.has["formats"].append(("v1.17.2", set()))
    monkeypatch.setattr(cli, "_go_on_with_bump", lambda *a: {}["x"])
    planned = loop.plan
    step = SimpleNamespace(step="ready")
    monkeypatch.setattr(loop, "plan", lambda *a, **kw: replace(planned(*a, **kw), actions=[step]))
    monkeypatch.setattr(loop, "actions_json", lambda actions: "[]")
    assert c.run("sets", "--plan", c.dir / "steps/plan.json") == {"steps": "true"}
    assert "Left out the bump: KeyError" in capsys.readouterr().out


def test_a_step_that_is_left_out_because_the_record_changed_is_no_failure(commands, capsys):
    c = commands
    plan, done = c.dir / "steps/plan.json", c.dir / "done/done.json"
    plan.parent.mkdir()
    plan.write_text("[]")
    plan.with_name("bump.json").write_text(json.dumps(bump.action_json(BumpAction(WAITING, "enqueue", "x"))))
    c.server.bump = newer = replace(WAITING, updated=NOW + HOUR)
    c.run("sets-steps", "--plan", plan, "--done", done, "--login", APP)
    c.run("sets-record", "--plan", plan, "--done", done)
    assert "the bump has changed" in capsys.readouterr().out
    assert c.server.bump == newer and c.world.queue["functions"] == []


def test_a_run_that_was_not_needed_is_recorded_as_a_drop(commands):
    c = commands
    c.server.bump = MAKING
    (c.dir / "bump.json").write_text(json.dumps({"tag": TAG, "pr": None, "head": None, "already": True}))
    c.run("bump-finish", "--started", cli._microseconds(NOW), "--made", c.dir)
    assert c.server.bump.status == "released" and c.server.alerts == []


def test_whether_a_release_is_on_master():
    repo = "repos/biodatageeks/datafusion-bio-formats"
    for status, on in (("ahead", True), ("identical", True), ("diverged", False), ("behind", False)):
        hub = FakeGh({
            ("GET", f"{repo}/git/ref/tags/{TAG}"): {"object": {"type": "commit", "sha": NEW_COMMIT}},
            ("GET", f"{repo}/compare/{NEW_COMMIT}...master?per_page=1"): {"status": status},
        })  # fmt: skip
        assert GitHub(CONFIG, APP, hub).release_on_master("formats", TAG) is on


def test_an_answer_of_an_unknown_form_costs_only_the_bump(commands, capsys):
    commands.world.newest_release = lambda repo: {}["tag"]
    assert commands.scan() == {"steps": "false"}
    assert "Left out the bump: KeyError" in capsys.readouterr().out


def test_a_bump_that_another_run_changed_meanwhile_is_left_alone(commands, capsys):
    c = commands
    c.server.bump = WAITING
    c.world.prs["functions", 354] = p = LandPr(0, sha("354"))
    p.author, p.branch, p.green = APP, BRANCH, set(BOTH)
    newer = replace(WAITING, stopping=True, reason="x")
    locked = c.world.locked_tags

    def meanwhile(*a):
        c.server.bump = newer
        return locked(*a)

    c.world.locked_tags = meanwhile
    assert c.run("sets", "--plan", c.dir / "steps/plan.json") == {"steps": "false"}
    assert c.server.bump == newer and not (c.dir / "steps/bump.json").exists()
    assert "another run changed it" in capsys.readouterr().out


# --- what the scan reads ---


def test_the_newest_release_is_the_highest_one_that_is_final():
    def release(tag, **more):
        return {"tag_name": tag, "draft": False, "prerelease": False} | more

    path = "repos/biodatageeks/datafusion-bio-formats/releases?per_page=100"
    listed = [release("v1.16.9"), release("v1.17.10"), release("v1.17.9"), release("v1.19.0", draft=True),
              release("v1.18.0", prerelease=True), release("v2.0.0-rc1"), release("nightly")]  # fmt: skip
    hub = FakeGh({("GET", path): listed})
    assert GitHub(CONFIG, APP, hub).newest_release("formats") == "v1.17.10" and len(hub.calls) == 1
    assert GitHub(CONFIG, APP, FakeGh({("GET", path): []})).newest_release("formats") is None


def test_the_pins_of_master_come_from_its_lockfile():
    path = "repos/biodatageeks/datafusion-bio-functions/contents/Cargo.lock"

    def tags(text):
        hub = FakeGh({("GET", path): {"content": base64.b64encode(text.encode()).decode()}})
        return GitHub(CONFIG, APP, hub).locked_tags("functions", "formats")

    assert tags(real("Cargo.lock.gz")) == {"v1.17.1"}
    assert tags(FILES["functions"]["Cargo.lock"].replace("tag=v1.17.0", "rev=" + "a" * 40)) == frozenset()
    assert bump.oldest({"v1.17.10", "v1.17.9", "main"}) == "v1.17.9" and bump.oldest(()) is None


@pytest.mark.parametrize("ours", [True, False])
def test_a_branch_of_a_fork_has_no_name_here(ours):
    """Anybody can give a branch of their fork the name of ours."""
    repo = "biodatageeks/datafusion-bio-functions"
    data = {"state": "open", "merged": False, "draft": False, "node_id": "x", "user": {"login": APP}, "base": {"ref": "master"},
            "head": {"sha": sha("354"), "ref": BRANCH, "repo": {"full_name": repo if ours else "mary/datafusion-bio-functions"}}}  # fmt: skip
    hub = GitHub(CONFIG, APP, FakeGh({("GET", f"repos/{repo}/pulls/354"): data}))
    found = hub.pull("functions", 354)
    assert (found.author, found.branch, found.base) == (APP, BRANCH if ours else None, "master")
    data["head"]["repo"] = None  # the fork was deleted
    assert hub.pull("functions", 354).branch is None
    node = {"number": 354, "headRefOid": sha("354"), "headRefName": BRANCH, "isCrossRepository": not ours,
            "baseRefName": "master", "author": {"__typename": "Bot", "login": APP.removesuffix("[bot]")},
            "latestOpinionatedReviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "timelineItems": {"nodes": []}, "files": {"nodes": []}, "changedFiles": 3}  # fmt: skip
    assert hub._open_pull("functions", node).branch == (BRANCH if ours else None)
    assert hub._open_pull("functions", {k: v for k, v in node.items() if k != "isCrossRepository"}).branch is None


def test_the_exact_bump_is_unknown_if_the_network_fails(monkeypatch, capsys):
    r = loop.Reader.__new__(loop.Reader)
    r.config, r.runner = CONFIG, None
    for error, known in ((NoIndex("x"), None), (GitError("x"), None), (GhError(500, "x"), None),
                         (InvalidLock("x"), False), (PublishError("x"), False)):  # fmt: skip
        monkeypatch.setattr(loop, "check_bump", lambda *a, e=error: (_ for _ in ()).throw(e))
        assert r.is_exact_bump(WAITING) is known
    monkeypatch.setattr(loop, "check_bump", lambda *a: None)
    assert r.is_exact_bump(WAITING) is True
