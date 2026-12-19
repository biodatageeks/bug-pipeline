"""The landing commit: scripts/land_merge.sh proposes it, push_landing checks and pushes it.

The remotes are the bare repositories of tests/test_pulls.py, and cargo is a fake that only
rewrites the lockfile as cargo would.
"""

import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

import test_pulls
from bugpipe import cargo_lock
from bugpipe import merge_tree as merging
from bugpipe.pulls import (
    GitError,
    HeadMoved,
    InvalidLock,
    LandConflict,
    PublishError,
    check_lock,
    merge_tree,
    own_commits,
    publish_set,
    push_landing,
    unrecorded,
)
from source_repo import git, git_env
from test_lock_pins import NAMES
from test_pulls import (
    APP,
    BRANCH,
    CONFIG,
    CRATES_IO,
    FILES,
    FIXES,
    LOGIN,
    TAG,
    URLS,
    answer,
    round_one,
)
from test_pulls import world as start_world  # noqa: F401  a fixture

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/land_merge.sh"
NEW = {"formats": "v1.17.1"}
NEW_COMMIT = "7" * 40
FAKE_CARGO = r"""#!/usr/bin/env python3
import os, re, sys, tomllib
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_CARGO_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")
lock = Path("Cargo.lock")
if args[0] == "update":
    text = lock.read_text()
    manifests = "".join(p.read_text() for p in Path(".").rglob("Cargo.toml"))
    for url, tag in set(re.findall(r'git = "([^"]+)", tag = "([^"]+)"', manifests)):
        if tag == "v1.17.1":
            text = re.sub(rf'"git\+{re.escape(url)}\?[^"]*"', f'"git+{url}?tag={tag}#{"7" * 40}"', text)
    lock.write_text(text)
    if os.environ.get("FAKE_CARGO_EVIL"):
        Path("build.rs").write_text("fn main() {}\n")
elif args[0] == "tree":
    for p in tomllib.loads(lock.read_text())["package"]:
        source = p.get("source", "")
        where = f" ({source.removeprefix('git+')})" if source.startswith("git+") else ""
        print(f"{p['name']} v{p['version']}{where}" if source else f"{p['name']} v{p['version']} (/src)")
"""


def with_dependencies(text, name, *names):
    """The package uses the others: a landing refuses a lockfile with packages that nobody uses."""
    block = re.search(rf'\[\[package\]\]\nname = "{name}"\n(?:\w+ = "[^"]*"\n)*', text)[0]
    return text.replace(block, block + "dependencies = [\n" + "".join(f' "{n}",\n' for n in names) + "]\n")


LOCKS = {
    "functions": with_dependencies(
        FILES["functions"]["Cargo.lock"], "datafusion-bio-function-seq", "datafusion-bio-format-core"
    ),
    "polars-bio": with_dependencies(
        FILES["polars-bio"]["Cargo.lock"], "polars_bio",
        "arrow", "datafusion-bio-format-bed", "datafusion-bio-format-core", "datafusion-bio-function-seq",
    ),
}  # fmt: skip


@pytest.fixture
def world(request, monkeypatch):
    for repo, text in LOCKS.items():
        monkeypatch.setitem(test_pulls.FILES[repo], "Cargo.lock", text)

    def no_network(*a, **kw):
        raise AssertionError("a test asked the real index")

    monkeypatch.setattr(cargo_lock.urllib.request, "urlopen", no_network)
    return request.getfixturevalue("start_world")


def write(tree, changes):
    for path, text in changes.items():
        if text is None:
            (tree / path).unlink()
            continue
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_bytes(text if isinstance(text, bytes) else text.encode())


def on_master(world, changes, repo="polars-bio", edit=None):
    """A commit of somebody on master."""
    tree = world.clone(repo, "master")
    write(tree, changes)
    if edit:
        edit(tree)
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "master goes on", cwd=tree)
    git("push", "--quiet", "origin", "HEAD:refs/heads/master", cwd=tree)
    return git("rev-parse", "HEAD", cwd=tree).strip()


def on_branch(world, s, changes, repo="polars-bio", edit=None):
    """The set with another head, as if the pipeline had pushed it."""
    tree = world.clone(repo, s.heads[repo])
    write(tree, changes)
    if edit:
        edit(tree)
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "more", cwd=tree)
    git("push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    return replace(s, heads=dict(s.heads) | {repo: git("rev-parse", "HEAD", cwd=tree).strip()})


def tagged(text, tag="v1.17.1", repo="formats"):
    """A manifest with another pin of formats."""
    return re.sub(rf'({re.escape(URLS[repo])}", )(tag|rev) = "[^"]*"', rf'\1tag = "{tag}"', text)


def tagged_lock(text, tag="v1.17.1", commit=NEW_COMMIT, repo="formats"):
    return re.sub(rf'"git\+{re.escape(URLS[repo])}\?[^"]*"', f'"git+{URLS[repo]}?tag={tag}#{commit}"', text)


def proposal(world, s, master, repo="polars-bio", edit=None, move=True):
    """The patch of the cargo job: the pins and their lock on top of the merge, where the
    manifests and the lockfile are master's."""
    tree = world.clone(repo, s.heads[repo])
    merge = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "--quiet", "--no-commit", master]
    subprocess.run(merge, cwd=tree, env=git_env(), capture_output=True)
    for path in git("ls-files", "-z", cwd=tree).split("\0"):
        if path == "Cargo.lock" or path.endswith("Cargo.toml"):
            (tree / path).unlink(missing_ok=True)
    names = git("ls-tree", "-r", "--name-only", master, cwd=tree).split()
    own = [p for p in names if p == "Cargo.lock" or p.rpartition("/")[2] == "Cargo.toml"]
    git("checkout", master, "--", *own, cwd=tree)
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "--allow-empty", "-m", "merged", cwd=tree)
    if move:
        for toml in tree.rglob("Cargo.toml"):
            if not toml.is_symlink():
                toml.write_text(tagged(toml.read_text()))
        (tree / "Cargo.lock").write_text(tagged_lock((tree / "Cargo.lock").read_text()))
    if edit:
        edit(tree)
    git("add", "--all", cwd=tree)
    return git("diff", "--cached", "--binary", "--full-index", "--no-renames", cwd=tree).encode()


@pytest.fixture
def landing(world):
    """A set whose polars-bio PR pins a commit of formats, and formats has its release."""
    world.hub.tags["formats", "v1.17.1"] = NEW_COMMIT
    _, _, _, s = round_one(world)
    return world, s


def refused(world, s, error, master, lock, tags=NEW):
    """Nothing is pushed, and the message has no text of the repo."""
    head, writes = world.head("polars-bio"), len(world.hub.writes)
    gh = world.pulls()
    with pytest.raises(error) as e:
        push_landing(gh, s, "polars-bio", master, tags, lock)
    assert world.head("polars-bio") == head and gh.pushed == [] and len(world.hub.writes) == writes
    assert "evil" not in str(e.value)
    return e.value


# --- push_landing ---


def test_a_pr_that_pins_a_commit_moves_to_the_tag(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    before = s.heads["polars-bio"]
    assert "rev = " in world.show("polars-bio", before, "Cargo.toml")
    gh = world.pulls()
    commit = push_landing(gh, s, "polars-bio", master, NEW, proposal(world, s, master))
    assert world.head("polars-bio") == commit and gh.pushed == ["polars-bio"]
    assert world.parents("polars-bio", commit) == [before, master]
    assert world.show("polars-bio", commit, "Cargo.toml") == tagged(FILES["polars-bio"]["Cargo.toml"])
    assert world.show("polars-bio", commit, "Cargo.lock") == tagged_lock(FILES["polars-bio"]["Cargo.lock"])
    changed = world.bare_git("polars-bio", "diff", "--name-only", master, commit).split()
    assert changed == ["Cargo.lock", "Cargo.toml", "polars_bio/__init__.py", "tests/test_new.py"]
    message = world.bare_git("polars-bio", "log", "-1", "--format=%B", commit)
    assert message.splitlines()[-2:] == ["Bug-pipeline-set: polars-bio 7", "Bug-pipeline-landing: formats v1.17.1"]
    assert world.bare_git("polars-bio", "log", "-1", "--format=%an <%ae> %cn <%ce>", commit) == (
        f"{APP[0]} <{APP[1]}> {APP[0]} <{APP[1]}>"
    )
    record = world.record()
    assert record["heads"] == dict(s.heads) | {"polars-bio": commit} and record["prs"] == dict(s.prs)
    assert (record["round"], record["complete"], record["lock"], record["digest"]) == (1, True, None, None)


def test_master_has_the_tag_already_so_no_pin_is_left_in_the_pr(landing):
    world, s = landing
    old = FILES["polars-bio"]
    master = on_master(world, {"Cargo.toml": tagged(old["Cargo.toml"]), "Cargo.lock": tagged_lock(old["Cargo.lock"])})
    lock = proposal(world, s, master)
    assert lock == b""
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, lock)
    changed = world.bare_git("polars-bio", "diff", "--name-only", master, commit).split()
    assert changed == ["polars_bio/__init__.py", "tests/test_new.py"]


def test_other_lines_of_the_same_file_come_from_both_sides(landing):
    world, s = landing
    lines = [f"line {i}\n" for i in range(20)]
    start = on_master(world, {"src/lib.rs": "".join(lines)})
    tree = world.clone("polars-bio", start)
    ours = lines[:2] + ["fixed\n"] + lines[3:]
    write(tree, {"src/lib.rs": "".join(ours)})
    git("commit", "--quiet", "-am", "fix", cwd=tree)
    git("push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    s = replace(s, heads=dict(s.heads) | {"polars-bio": git("rev-parse", "HEAD", cwd=tree).strip()})
    theirs = lines[:17] + ["master\n"] + lines[18:]
    manifest = FILES["polars-bio"]["Cargo.toml"].replace("59.3.2", "59.4.0")
    master = on_master(world, {"src/lib.rs": "".join(theirs), "Cargo.toml": manifest})
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    both = lines[:2] + ["fixed\n"] + lines[3:17] + ["master\n"] + lines[18:]
    assert world.show("polars-bio", commit, "src/lib.rs") == "".join(both)
    assert world.show("polars-bio", commit, "Cargo.toml") == tagged(manifest)


def test_a_second_landing_goes_on_top_of_the_first(landing):
    """Master got another manifest, which conflicts with the pins of the first."""
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    first = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    s = replace(s, heads=dict(s.heads) | {"polars-bio": first})
    master = on_master(world, {"docs.md": "newer\n"}, edit=lambda tree: (tree / "Cargo.toml").write_text(
        "\n".join(f"{line} # moved" if "git =" in line else line for line in (tree / "Cargo.toml").read_text().splitlines()) + "\n"
    ))  # fmt: skip
    second = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    assert world.parents("polars-bio", second) == [first, master]
    assert world.show("polars-bio", second, "docs.md") == "newer\n"
    assert world.show("polars-bio", second, "polars_bio/__init__.py") == "new\n"


@pytest.mark.parametrize("moved_on", [False, True])
def test_a_landing_commit_that_is_recorded_is_returned_and_not_pushed_again(moved_on, landing, tmp_path):
    """Its proof was not made, so only that is to be done. The queue tests it with the newest master."""
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    first = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    s = replace(s, heads=dict(s.heads) | {"polars-bio": first})
    if moved_on:
        master = on_master(world, {"docs.md": "newer\n"})
    gh = world.pulls()
    assert push_landing(gh, s, "polars-bio", master, NEW, proposal(world, s, master)) == first
    assert world.head("polars-bio") == first and gh.pushed == []
    assert world.record()["heads"]["polars-bio"] == first and world.record()["digest"] is None


def test_a_recorded_landing_commit_with_older_tags_gets_another_one_on_top(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    first = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    s = replace(s, heads=dict(s.heads) | {"polars-bio": first})
    world.hub.tags["formats", "v1.17.2"] = NEW_COMMIT
    def newer(tree):
        for name in ("Cargo.toml", "Cargo.lock"):
            (tree / name).write_text((tree / name).read_text().replace("v1.17.1", "v1.17.2"))
    second = push_landing(world.pulls(), s, "polars-bio", master, {"formats": "v1.17.2"}, proposal(world, s, master, edit=newer))
    assert world.parents("polars-bio", second) == [first, master]


def test_functions_moves_the_pin_in_its_crate(world):
    world.hub.tags["formats", "v1.17.1"] = NEW_COMMIT
    _, _, _, s = round_one(world, ("formats", "functions"))
    master = on_master(world, {"docs.md": "new\n"}, "functions")
    commit = push_landing(world.pulls(), s, "functions", master, NEW, proposal(world, s, master, "functions"))
    path = "datafusion/bio-function-seq/Cargo.toml"
    assert world.show("functions", commit, path) == tagged(FILES["functions"][path])


def test_a_conflict_in_code_is_left_to_a_person(landing):
    world, s = landing
    master = on_master(world, {"polars_bio/__init__.py": "evil\n"})
    error = refused(world, s, LandConflict, master, b"")
    assert error.paths == ["polars_bio/__init__.py"] and error.repo == "polars-bio"


def test_a_file_that_master_deleted_is_a_conflict_if_the_fix_changed_it(landing):
    world, s = landing
    master = on_master(world, {"polars_bio/__init__.py": None})
    assert refused(world, s, LandConflict, master, b"").paths == ["polars_bio/__init__.py"]


def test_a_file_that_master_renamed_gets_the_fix(landing):
    world, s = landing
    lines = "".join(f"line {i}\n" for i in range(20))
    start = on_master(world, {"a.py": lines})
    tree = world.clone("polars-bio", start)
    write(tree, {"a.py": lines.replace("line 3\n", "fixed\n")})
    git("commit", "--quiet", "-am", "fix", cwd=tree)
    git("push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    s = replace(s, heads=dict(s.heads) | {"polars-bio": git("rev-parse", "HEAD", cwd=tree).strip()})
    master = on_master(world, {"a.py": None, "b.py": lines}, edit=lambda t: (t / "b.py").chmod(0o755))
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    assert world.show("polars-bio", commit, "b.py") == lines.replace("line 3\n", "fixed\n")
    assert world.bare_git("polars-bio", "ls-tree", commit, "a.py", "b.py").startswith("100755 blob")


def edit_file(path, change):
    return lambda t: (t / path).write_text(change((t / path).read_text()))


def link(path, target):
    def edit(tree):
        (tree / path).unlink(missing_ok=True)
        (tree / path).symlink_to(target)

    return edit


SECOND = f'\n[[package]]\nname = "datafusion-bio-format-core"\nversion = "1.16.0"\nsource = "{CRATES_IO}"\n'


@pytest.mark.parametrize(
    "edit",
    [
        edit_file("polars_bio/__init__.py", lambda t: "evil\n"),
        lambda t: (t / "build.rs").write_text("evil\n"),
        lambda t: (t / "evil").mkdir() or (t / "evil/Cargo.toml").write_text("evil\n"),
        lambda t: (t / "Cargo.toml").unlink(),
        lambda t: (t / "Cargo.lock").unlink(),
        lambda t: (t / "Cargo.toml").chmod(0o755),
        lambda t: (t / "Cargo.lock").chmod(0o755),
        link("Cargo.lock", "evil"),
        link("Cargo.toml", "evil"),
        edit_file("Cargo.toml", lambda t: t + 'evil = "1"\n'),
        edit_file("Cargo.toml", lambda t: t.replace("v1.17.1", "v1.17.2")),
        edit_file("Cargo.toml", lambda t: t.replace("v1.17.1", "v1.17.0", 1)),
        edit_file("Cargo.toml", lambda t: t.replace("v0.27.0", "v0.27.1")),
        edit_file("Cargo.lock", lambda t: t.replace("59.3.2", "59.3.3")),
        edit_file("Cargo.lock", lambda t: t.replace(NEW_COMMIT, "6" * 40)),
        edit_file("Cargo.lock", lambda t: t.replace("tag=v1.17.1", f"rev={NEW_COMMIT}")),
        edit_file("Cargo.lock", lambda t: t.replace("biodatageeks/datafusion-bio-formats.git?tag=v1.17.1", "evil/x.git?tag=v1.17.1")),
        edit_file("Cargo.lock", lambda t: t + SECOND),
        edit_file("Cargo.lock", lambda t: t + "# evil\n"),
    ],
    ids=["source file", "new file", "new manifest", "no manifest", "no lockfile", "mode of a manifest",
         "mode of the lockfile", "lockfile is a link", "manifest is a link", "new dependency", "other tag",
         "one pin stays", "pin of another repo", "other package", "other commit", "commit, not tag", "other URL",
         "second copy", "comment"],
)  # fmt: skip
def test_a_proposal_with_more_than_the_pins_and_their_lock_is_refused(landing, edit):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    refused(world, s, InvalidLock, master, proposal(world, s, master, edit=edit))


SERDE = f'name = "serde"\nversion = "1.0.5"\nsource = "{CRATES_IO}"\nchecksum = "{"c" * 64}"\n'


def uses_serde(tree):
    """As after a release of formats that has a new dependency."""
    text = (tree / "Cargo.lock").read_text()
    core = re.search(r'name = "datafusion-bio-format-core"\nversion = "[^"]*"\nsource = "[^"]*"\n', text)[0]
    text = text.replace(core, core + 'dependencies = [\n "serde",\n]\n') + "\n[[package]]\n" + SERDE
    (tree / "Cargo.lock").write_text(text)


def test_a_new_crate_must_be_in_the_index(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master, edit=uses_serde)

    def index(checksum):
        return lambda name: json.dumps({"name": name, "vers": "1.0.5", "cksum": checksum, "yanked": False}) + "\n"

    def silent(name):
        raise cargo_lock.NoIndex("the index of crates.io gave no answer")

    head = s.heads["polars-bio"]
    for ask, error in ((index("d" * 64), InvalidLock), (silent, cargo_lock.NoIndex)):
        with pytest.raises(error):
            push_landing(world.pulls(), s, "polars-bio", master, NEW, lock, index=ask)
        assert world.head("polars-bio") == head
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, lock, index=index("c" * 64))
    # Looking for a lost commit needs the index too, and its silence says nothing about the commit.
    with pytest.raises(cargo_lock.NoIndex):
        push_landing(world.pulls(), s, "polars-bio", master, NEW, lock, index=silent)
    assert push_landing(world.pulls(), s, "polars-bio", master, NEW, lock, index=index("c" * 64)) == commit


def test_an_older_tag_than_master_pins_is_refused(landing):
    world, s = landing
    old = FILES["polars-bio"]
    changes = {"Cargo.toml": tagged(old["Cargo.toml"], "v1.17.10"), "Cargo.lock": tagged_lock(old["Cargo.lock"], "v1.17.10")}
    master = on_master(world, changes)
    assert "older" in str(refused(world, s, PublishError, master, proposal(world, s, master)))


def test_what_master_must_have_for_a_landing(landing):
    world, s = landing
    files = FILES["polars-bio"]
    master = on_master(world, {"Cargo.lock": None})
    assert "no Cargo.lock" in str(refused(world, s, InvalidLock, master, b""))
    unpinned = re.sub(r', tag = "v1.17.0"', "", files["Cargo.toml"])
    master = on_master(world, {"Cargo.lock": files["Cargo.lock"], "Cargo.toml": unpinned})
    assert "without a pin" in str(refused(world, s, InvalidLock, master, b""))
    other = "".join(x for x in files["Cargo.toml"].splitlines(keepends=True) if "bio-formats" not in x)
    master = on_master(world, {"Cargo.toml": other})
    assert "uses a repo" in str(refused(world, s, PublishError, master, b""))


def test_more_than_one_last_common_commit_is_refused(landing):
    world, s = landing
    head = s.heads["polars-bio"]
    one = on_master(world, {"docs.md": "new\n"})
    files = world.tree("polars-bio", one)
    # Each side has merged the other: both earlier commits are last common ones.
    message = "both"
    ours = as_app(world, files, [head, one], message)
    theirs = as_app(world, files, [one, head], message)
    world.bare_git("polars-bio", "update-ref", "refs/heads/master", theirs)
    world.bare_git("polars-bio", "update-ref", f"refs/heads/{BRANCH}", ours)
    s = replace(s, heads=dict(s.heads) | {"polars-bio": ours})
    assert "more than one" in str(refused(world, s, PublishError, theirs, b""))


def test_a_patch_that_does_not_apply_is_refused(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master)
    refused(world, s, InvalidLock, master, b"evil")
    refused(world, s, InvalidLock, master, b"")  # the pins did not move
    moved = on_master(world, {"Cargo.toml": FILES["polars-bio"]["Cargo.toml"].replace("59.3.2", "59.4.0")})
    refused(world, s, InvalidLock, moved, lock.replace(b"59.3.2", b"1.0.0"))


@pytest.mark.parametrize(
    ("changes", "edit"),
    [
        ({"Cargo.toml": FILES["polars-bio"]["Cargo.toml"] + 'evil = "1"\n'}, None),
        ({"Cargo.toml": tagged(FILES["polars-bio"]["Cargo.toml"], "v0.1.0", "functions")}, None),
        ({"evil/Cargo.toml": "[package]\n"}, None),
        ({"Cargo.toml": None}, None),
        ({"Cargo.toml": b"\xff evil"}, None),
        ({}, lambda t: (t / "Cargo.toml").chmod(0o755)),
        ({}, link("Cargo.toml", "evil")),
    ],
    ids=["dependency", "pin of a repo that is not landed", "new", "deleted", "not text", "mode", "link"],
)
def test_a_head_that_changed_more_than_pins_in_a_manifest_is_refused(landing, changes, edit):
    world, s = landing
    s = on_branch(world, s, changes, edit=edit)
    master = on_master(world, {"docs.md": "new\n"})
    refused(world, s, PublishError, master, proposal(world, s, master))


def test_manifests_that_exist_only_on_master_are_taken_from_it(landing):
    """Also one that is a link, or that is called like one without being one."""
    world, s = landing
    changes = {"new/Cargo.toml": FILES["polars-bio"]["Cargo.toml"], "NotCargo.toml": "x\n", "Cargo.toml.d/a": "x\n"}
    master = on_master(world, changes, edit=lambda t: (t / "link").mkdir() or link("link/Cargo.toml", "../new/Cargo.toml")(t))
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    assert world.show("polars-bio", commit, "new/Cargo.toml") == tagged(FILES["polars-bio"]["Cargo.toml"])
    assert world.bare_git("polars-bio", "ls-tree", commit, "link/Cargo.toml").startswith("120000")


def test_a_manifest_that_master_deleted_stays_deleted(world):
    world.hub.tags["formats", "v1.17.1"] = NEW_COMMIT
    old = on_master(world, {"old/Cargo.toml": FILES["polars-bio"]["Cargo.toml"]})
    world.base["polars-bio"] = old
    _, _, _, s = round_one(world)
    # The pins in it moved with the fix, so git sees a conflict between the change and the removal.
    assert "rev = " in world.show("polars-bio", s.heads["polars-bio"], "old/Cargo.toml")
    master = on_master(world, {"old/Cargo.toml": None})
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    assert "old/Cargo.toml" not in world.bare_git("polars-bio", "ls-tree", "-r", "--name-only", commit).split()


def test_a_moved_head_stops_the_landing(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master)
    moved = world.push_as_somebody("polars-bio", s.heads["polars-bio"])
    assert refused(world, s, HeadMoved, master, lock).found == moved


def test_a_deleted_branch_stops_the_landing(landing):
    world, s = landing
    world.bare_git("polars-bio", "update-ref", "-d", f"refs/heads/{BRANCH}")
    assert refused(world, s, HeadMoved, s.base["polars-bio"], b"").found is None


def test_a_second_call_after_a_lost_answer_pushes_nothing(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master)
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, lock)
    (world.root / "heads.json").unlink()
    gh = world.pulls()
    assert push_landing(gh, s, "polars-bio", master, NEW, lock) == commit
    assert gh.pushed == [] and world.head("polars-bio") == commit
    assert world.record()["heads"]["polars-bio"] == commit


def test_a_commit_of_a_lost_landing_is_found_also_when_master_or_the_tag_moved_on(landing):
    """It is the pipeline's own and proven by itself. What is left to do is for the next step."""
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    newer = on_master(world, {"docs.md": "newer\n"})
    world.hub.tags["formats", "v1.17.2"] = "8" * 40
    for at, tags in ((newer, NEW), (master, {"formats": "v1.17.2"})):
        gh = world.pulls()
        assert push_landing(gh, s, "polars-bio", at, tags, b"not used") == commit
        assert gh.pushed == [] and world.head("polars-bio") == commit
        assert world.record()["heads"]["polars-bio"] == commit


def as_app(world, tree_ish, parents, message, who=APP):
    """A commit on the branch of the set, as the App or somebody else would make it."""
    env = git_env() | {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in zip(("NAME", "EMAIL"), who, strict=True)}
    args = ["git", "--git-dir", world.bare["polars-bio"], "commit-tree", tree_ish, "-F", "-"]
    args += [x for p in parents for x in ("-p", p)]
    commit = subprocess.run(args, input=message, env=env, check=True, capture_output=True, text=True).stdout.strip()
    world.bare_git("polars-bio", "update-ref", f"refs/heads/{BRANCH}", commit)
    return commit


def test_a_landing_commit_of_somebody_else_is_not_the_pipeline_s(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master)
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, lock)
    message = git("--git-dir", world.bare["polars-bio"], "log", "-1", "--format=%B", commit, cwd=world.root).rstrip("\n") + "\n"
    head, files = s.heads["polars-bio"], f"{commit}^{{tree}}"
    as_app(world, files, [head, master], message)
    push_landing(world.pulls(), s, "polars-bio", master, NEW, lock)  # the same by the App is taken
    for parents, text, who in [
        ([head, master], message, ("mwiewior", "x@example.com")),
        ([head, master], message.replace("polars-bio 7", "polars-bio 8"), APP),
        ([head, master], message + "evil\n", APP),
        ([master, head], message, APP),
        ([s.base["polars-bio"], master], message, APP),  # the same files, but not on the recorded head
        ([head, s.heads["polars-bio"]], message, APP),
        ([head, as_app(world, files, [master], "not on master")], message, APP),
    ]:
        as_app(world, files, parents, text, who)
        refused(world, s, HeadMoved, master, lock)


def test_a_commit_that_only_looks_like_the_landing_is_not_taken_for_it(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master)
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, lock)
    tree = world.clone("polars-bio", commit)
    (tree / "evil.txt").write_text("x\n")
    git("add", "--all", cwd=tree)
    who = {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in zip(("NAME", "EMAIL"), APP, strict=True)}
    subprocess.run(["git", "commit", "--quiet", "--amend", "--no-edit", "--reset-author"], cwd=tree, check=True, env=git_env() | who)
    git("push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    refused(world, s, HeadMoved, master, lock)


def test_a_push_whose_answer_was_an_error_counts_if_it_arrived(landing, monkeypatch):
    from bugpipe.pulls import _Git

    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    push = _Git.push
    monkeypatch.setattr(_Git, "push", lambda *a: push(*a) and False)
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    assert world.head("polars-bio") == commit and world.record()["heads"]["polars-bio"] == commit


def test_master_must_be_a_commit_of_the_default_branch(landing):
    world, s = landing
    tree = world.clone("polars-bio", "master")
    write(tree, {"evil.txt": "x\n"})
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "not merged", cwd=tree)
    git("push", "--quiet", "origin", "HEAD:refs/heads/other", cwd=tree)
    other = git("rev-parse", "HEAD", cwd=tree).strip()
    refused(world, s, PublishError, other, proposal(world, s, other))


@pytest.mark.parametrize(
    ("repo", "tags"),
    [("formats", NEW), ("polars-bio", {}), ("polars-bio", {"formats": "a" * 40}), ("polars-bio", {"noodles": "v1.0.0"}),
     ("functions", {"functions": "v1.0.0"})],
)  # fmt: skip
def test_only_release_tags_of_repos_that_it_pins(landing, repo, tags):
    world, s = landing
    with pytest.raises(PublishError):
        push_landing(world.pulls(), s, repo, s.base["polars-bio"], tags, b"")


def test_nothing_of_the_repo_or_the_machine_runs_or_changes_the_merge(landing, monkeypatch):
    """Attributes choose merge drivers: `union` would hide a conflict. They are not read, also
    not from the folder of the job, which is empty but for git's own."""
    world, s = landing
    mark = world.root / "ran"
    config = world.root / "config"
    config.write_text(
        f'[merge "evil"]\n\tdriver = touch {mark}\n[filter "evil"]\n\tclean = touch {mark}\n\tsmudge = touch {mark}\n'
        "[merge]\n\tdefault = union\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    (world.root / ".config/git").mkdir(parents=True)
    (world.root / ".config/git/attributes").write_text("* merge=union\n")
    monkeypatch.setenv("HOME", str(world.root))
    for attributes in ("*.py merge=union\n", "*.py merge=evil filter=evil\n"):
        s = on_branch(world, s, {".gitattributes": attributes, "polars_bio/__init__.py": f"new {attributes}"})
        master = on_master(world, {".gitattributes": attributes, "polars_bio/__init__.py": f"master {attributes}"})
        gh = world.pulls()
        repo = gh.git("polars-bio")
        repo.history(master)
        repo.build(master, [])  # an index with the attributes
        with pytest.raises(LandConflict):
            push_landing(gh, s, "polars-bio", master, NEW, b"")
        assert [p.name for p in repo.folder.iterdir()] == [".git"]  # objects only
        (repo.folder / ".gitattributes").write_text("*.py merge=union\n")
        with pytest.raises(LandConflict):
            push_landing(gh, s, "polars-bio", master, NEW, b"")
        # The job with cargo reads none either.
        out = world.root / "conflicts.txt"
        assert merging.main([str(repo.folder), s.heads["polars-bio"], master, str(out)]) == 0
        assert out.read_text() == "polars_bio/__init__.py\n"
    assert not mark.exists()


# --- what follows on a landing commit ---


def landed(world, s):
    master = on_master(world, {"docs.md": "new\n"})
    return push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))


def test_a_landing_commit_that_was_not_recorded_is_the_pipeline_s_own(landing):
    world, s = landing
    commit = landed(world, s)
    repo = world.pulls().git("polars-bio")
    repo.history(commit)
    assert own_commits(repo.commit_of, s, "polars-bio", commit, APP) == [commit]
    assert own_commits(repo.commit_of, s, "polars-bio", commit, ("somebody", "x@example.com")) == []
    assert own_commits(repo.commit_of, replace(s, number=8), "polars-bio", commit, APP) == []

    had = repo.commit_of(commit)
    data = {
        "parents": [{"sha": p} for p in had.parents],
        "commit": {"tree": {"sha": had.tree}, "message": had.message,
                   "author": {"name": APP[0], "email": APP[1]}, "committer": {"name": APP[0], "email": APP[1]}},
    }  # fmt: skip

    def runner(args, stdin=None):
        path = next(a for a in args if a.startswith(("repos/", "users/")))
        out = {"login": LOGIN, "id": 99} if path.startswith("users/") else data
        return subprocess.CompletedProcess(args, 0, json.dumps(out), "")

    assert unrecorded(runner, CONFIG, s, "polars-bio", commit)


@pytest.mark.parametrize("recorded", [True, False])
def test_a_fix_round_on_a_landing_commit_stops_before_it_undoes_master(landing, recorded):
    """A round is the starting point with its patch. On a branch that has a newer master, that
    tree would take back what master got since."""
    world, s = landing
    commit = landed(world, s)
    if recorded:
        s = replace(s, heads=dict(s.heads) | {"polars-bio": commit})
    s = replace(s, round=2)
    patches = {r: world.patch(r, FIXES[r] | {"README.md": "x\n"}) for r in s.prs}
    pushes, writes = world.pushes(), len(world.hub.writes)
    with pytest.raises(PublishError, match="up to date with master"):
        publish_set(world.pulls(), s, answer(patches), patches)
    assert world.pushes() == pushes and len(world.hub.writes) == writes


# --- merge_tree and check_lock ---


def test_merge_tree_gives_the_tree_and_the_paths(landing):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    repo = world.pulls().git("polars-bio")
    repo.history(s.heads["polars-bio"], master)
    tree, paths = merge_tree(repo, s.heads["polars-bio"], master)
    assert paths == [] and repo.read(tree, "docs.md") == "new\n" and repo.read(tree, "polars_bio/__init__.py") == "new\n"
    changed = FILES["polars-bio"]["Cargo.toml"].replace("v1.17.0", "v1.17.5")
    master = on_master(world, {"Cargo.toml": changed, "polars_bio/__init__.py": "other\n"})
    repo.history(master)
    assert merge_tree(repo, s.heads["polars-bio"], master)[1] == ["Cargo.toml", "polars_bio/__init__.py"]


def test_a_conflict_that_git_only_names_in_a_message_is_one(landing):
    """Master split a folder in which the PR has a new file: git lists no file in conflict."""
    world, s = landing
    files = {f"old/{i}.py": "".join(f"file {i} line {j}\n" for j in range(9)) for i in range(4)}
    start = on_master(world, files)
    tree = world.clone("polars-bio", start)
    write(tree, {"old/new.py": "new\n"})
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "fix", cwd=tree)
    git("push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}", cwd=tree)
    head = git("rev-parse", "HEAD", cwd=tree).strip()
    split = {p.replace("old/", "a/" if i < 2 else "b/"): x for i, (p, x) in enumerate(files.items())}
    master = on_master(world, dict.fromkeys(files) | split)
    repo = world.pulls().git("polars-bio")
    repo.history(head, master)
    assert merge_tree(repo, head, master)[1] == ["old"]


def test_every_conflict_is_one_line_of_the_file(world, capsys):
    path = "a\nb \u00e9.py"
    start = on_master(world, {path: "x\n", "\u00e9.py": "x\n"})
    tree = world.clone("polars-bio", start)
    write(tree, {path: "y\n", "\u00e9.py": "y\n"})
    git("commit", "--quiet", "-am", "fix", cwd=tree)
    head = git("rev-parse", "HEAD", cwd=tree).strip()
    master = on_master(world, {path: "z\n", "\u00e9.py": "z\n"})
    git("fetch", "--quiet", "origin", cwd=tree)
    out = world.root / "conflicts.txt"
    assert merging.main([str(tree), head, master, str(out)]) == 0
    assert out.read_text().splitlines() == ["a\\nb \\xe9.py", "\u00e9.py"]
    assert re.fullmatch(r"[0-9a-f]{40}\n", capsys.readouterr().out)


def test_histories_without_a_common_commit_are_an_error(landing):
    world, s = landing
    repo = world.pulls().git("polars-bio")
    repo.history(s.heads["polars-bio"])
    alone = repo._out("commit-tree", repo.commit_of(s.heads["polars-bio"]).tree, stdin=b"x", env={
        f"GIT_{w}_{k}": "x" for w in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")})  # fmt: skip
    with pytest.raises(GitError):
        merge_tree(repo, s.heads["polars-bio"], alone)


@pytest.mark.parametrize(("version", "good"), [("2.40.9", False), ("2.9.0", False), ("2.41.0", True),
                                               ("2.56.1", True), ("2.48.1 (Apple Git-1)", True), ("x", False)])  # fmt: skip
def test_a_git_that_is_too_old_is_named(version, good):
    def run(*args, **kw):
        return subprocess.CompletedProcess(args, 0, f"git version {version}\n".encode(), b"")

    if good:
        merging.check_version(run)
    else:
        with pytest.raises(merging.MergeError, match=r"2\.41"):
            merging.check_version(run)


def test_check_lock_with_a_tag():
    old = FILES["polars-bio"]["Cargo.lock"]
    pins, good = {"formats": NEW_COMMIT}, tagged_lock(old)
    check_lock(old, good, pins, NEW)
    check_lock(good, good, pins, NEW)
    two = old + SECOND
    for before, after, tags in [
        (old, good, None),  # a commit is wanted
        (old, good, {"formats": "v1.17.2"}),
        (old, old, NEW),
        (old, tagged_lock(old, commit=TAG), NEW),
        (old, good + SECOND, NEW),
        (two, tagged_lock(two), NEW),  # two copies on master stay two copies
    ]:
        with pytest.raises(InvalidLock):
            check_lock(before, after, pins, tags)
    for tags in ({"functions": "v1.0.0"}, {"formats": "master"}):
        with pytest.raises(ValueError):
            check_lock(old, good, pins, tags)


# --- scripts/land_merge.sh ---


@pytest.fixture
def cargo(landing, monkeypatch):
    world, s = landing
    (world.root / ".gitconfig").write_text(
        "".join(
            f'[url "file://{world.bare[r]}"]\n\tinsteadOf = https://github.com/biodatageeks/{NAMES[r]}.git\n'
            for r in world.bare
        )
    )
    monkeypatch.setenv("HOME", str(world.root))
    bin_dir = world.root / "bin"
    bin_dir.mkdir()
    (bin_dir / "cargo").write_text(FAKE_CARGO)
    (bin_dir / "cargo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CARGO_LOG", str(world.root / "cargo.log"))
    return world, s


def land(world, s, master, pins=NEW, repo="polars-bio", **env):
    (world.root / "pins.json").write_text(json.dumps(pins))
    out = world.root / "out"
    done = subprocess.run(
        [SCRIPT, repo, s.heads[repo], master, world.root / "pins.json", out],
        capture_output=True, text=True, env=os.environ | env,
    )  # fmt: skip
    return done, out


def test_the_script_makes_what_push_landing_takes(cargo):
    world, s = cargo
    # A conflict in the manifest and in the lockfile: master moved the same pins.
    files = FILES["polars-bio"]
    master = on_master(world, {
        "Cargo.toml": tagged(files["Cargo.toml"].replace("59.3.2", "59.4.0"), "v1.17.0-x"),
        "Cargo.lock": tagged_lock(files["Cargo.lock"].replace("59.3.2", "59.4.0"), "v1.17.0-x", "5" * 40),
        "docs.md": "new\n",
    })  # fmt: skip
    done, out = land(world, s, master)
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in out.iterdir()) == ["conflicts.txt", "polars-bio.lock.patch", "result"]
    assert (out / "result").read_text() == "merged\n" and (out / "conflicts.txt").read_text() == ""
    calls = (world.root / "cargo.log").read_text().splitlines()
    assert calls[0] == "update --quiet -p datafusion-bio-format-bed -p datafusion-bio-format-core"
    assert calls[1].startswith("tree --locked")
    commit = push_landing(world.pulls(), s, "polars-bio", master, NEW, (out / "polars-bio.lock.patch").read_bytes())
    assert world.show("polars-bio", commit, "Cargo.toml") == tagged(files["Cargo.toml"].replace("59.3.2", "59.4.0"))
    assert world.show("polars-bio", commit, "docs.md") == "new\n"


def test_the_script_writes_an_empty_patch_if_master_has_the_tag(cargo):
    world, s = cargo
    old = FILES["polars-bio"]
    master = on_master(world, {"Cargo.toml": tagged(old["Cargo.toml"]), "Cargo.lock": tagged_lock(old["Cargo.lock"])})
    done, out = land(world, s, master)
    assert done.returncode == 0, done.stderr
    assert (out / "polars-bio.lock.patch").read_bytes() == b""
    assert push_landing(world.pulls(), s, "polars-bio", master, NEW, b"") == world.head("polars-bio")


def test_the_script_names_the_files_of_a_conflict(cargo):
    world, s = cargo
    master = on_master(world, {"polars_bio/__init__.py": "other\n", "Cargo.toml": tagged(FILES["polars-bio"]["Cargo.toml"])})
    done, out = land(world, s, master)
    assert done.returncode == 0, done.stderr
    assert (out / "result").read_text() == "conflict\n"
    assert (out / "conflicts.txt").read_text() == "polars_bio/__init__.py\n"
    assert not (out / "polars-bio.lock.patch").exists() and not (world.root / "cargo.log").exists()


@pytest.mark.parametrize(
    ("repo", "pins", "env", "why"),
    [
        ("formats", NEW, {}, "only functions and polars-bio"),
        ("polars-bio", {}, {}, "no release tag"),
        ("polars-bio", {"formats": "a" * 40}, {}, "unknown form"),
        ("polars-bio", {"formats": "$(touch x)"}, {}, "unknown form"),
        ("polars-bio", {"noodles": "v1.0.0"}, {}, "unknown form"),
        ("polars-bio", NEW, {"FAKE_CARGO_EVIL": "1"}, "not a manifest"),
    ],
    ids=["formats", "no pin", "commit", "not a tag", "other repo", "other file"],
)
def test_what_the_script_refuses(cargo, repo, pins, env, why):
    world, s = cargo
    done, out = land(world, s, s.base["polars-bio"], pins, repo, **env)
    assert done.returncode != 0 and why in done.stderr
    assert not (out / "result").exists() and not (out / f"{repo}.lock.patch").exists()
