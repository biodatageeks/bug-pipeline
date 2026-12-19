"""A set in work follows master: the base moves and the patch is carried over (carry, publish_set)."""

import json
import re
import subprocess
from dataclasses import replace

import pytest

from bugpipe import cargo_lock, loop, pulls, rounds
from bugpipe.patch import InvalidPatch, check_markers
from bugpipe.pulls import (
    BASE_TRAILER,
    InvalidLock,
    NeedsLock,
    PublishError,
    own_commits,
    publish_set,
)
from bugpipe.sets import FixSet, from_json, to_json
from source_repo import git
from test_land_merge import on_master, tagged, tagged_lock
from test_land_merge import world as world  # noqa: PLC0414  a fixture, with locks as cargo writes them
from test_pulls import BRANCH, FIXES, TAG, a_set, answer, publish, round_one
from test_pulls import world as start_world  # noqa: F401  the fixture below that one


def release(world, repo="polars-bio", tag="v1.17.1", changes=None):
    """Master moves its pins of formats to another release, as polars-bio #549 did."""

    def edit(tree):
        for toml in tree.rglob("Cargo.toml"):
            toml.write_text(tagged(toml.read_text(), tag))
        (tree / "Cargo.lock").write_text(tagged_lock((tree / "Cargo.lock").read_text(), tag))

    return on_master(world, changes or {"CHANGELOG.md": "a release\n"}, repo, edit)


def newest(world):
    return {r: world.bare_git(r, "rev-parse", "master") for r in ("polars-bio", "formats", "functions")}


def carried(world, s, patches, name="carried"):
    """What fix-admit does: the patches on the newest master, and the set with that base."""
    base = newest(world)
    out = world.root / name
    found = rounds.carry(world.pulls(), dict(s.base), base, patches, out)
    moved = replace(s, base=base, conflicts=found.conflicts, updating=not found.conflicts)
    world.base = base  # world.lock and world.patch start from here
    return moved, {r: out / f"{r}.patch" for r in patches}, found


def mergeable(world, repo):
    head, master = world.head(repo), world.bare_git(repo, "rev-parse", "master")
    tree = world.clone(repo, "master")
    git("fetch", "--quiet", "origin", head, cwd=tree)
    git("merge-tree", "--write-tree", head, master, cwd=tree)  # fails on a conflict
    return True


# --- the good path: pins and their lock only ---


def test_a_conflict_in_pins_ends_in_a_head_that_github_can_merge(world):
    _, a, patches, s = round_one(world)
    master = release(world)
    with pytest.raises(subprocess.CalledProcessError) as e:  # else this tests nothing
        mergeable(world, "polars-bio")
    assert "merge-tree" in e.value.cmd and e.value.returncode == 1  # git's word for a conflict
    moved, now, found = carried(world, s, patches)
    assert (found.conflicts, found.blocked) == ((), ())
    done = publish(world, moved, a, now)
    head = done.heads["polars-bio"]
    assert mergeable(world, "polars-bio")
    assert world.parents("polars-bio", head) == [s.heads["polars-bio"], master]
    assert done.heads["formats"] == s.heads["formats"]  # its master has not moved, so it needs no commit
    text = world.show("polars-bio", head, "Cargo.toml")
    # Its own pin is kept, and the rest is master's.
    assert re.findall(r'bio-formats.git", (.*?) }', text) == [f'rev = "{done.heads["formats"]}"'] * 2
    assert world.show("polars-bio", head, "CHANGELOG.md") == "a release\n"
    assert world.show("polars-bio", head, "polars_bio/__init__.py") == "new\n"
    assert world.record()["base"] == moved.base


def test_the_pins_of_a_repo_that_the_set_does_not_fix_become_master_s(world):
    _, a, patches, s = round_one(world, ("functions", "polars-bio"))
    release(world)
    moved, now, _ = carried(world, s, patches)
    done = publish(world, moved, a, now)
    text = world.show("polars-bio", done.heads["polars-bio"], "Cargo.toml")
    assert text.count('tag = "v1.17.1"') == 2 and f'rev = "{done.heads["functions"]}"' in text


def test_upstream_prs_move_too_so_that_no_pin_goes_back(world):
    """functions #351 has no conflict, but it lacked the release that polars-bio's master used."""
    _, a, patches, s = round_one(world, ("functions", "polars-bio"))
    upstream = on_master(world, {"fixed.txt": "a fix in the new release\n"}, "functions")
    release(world)
    moved, now, _ = carried(world, s, patches)
    done = publish(world, moved, a, now)
    head = done.heads["functions"]
    assert world.parents("functions", head) == [s.heads["functions"], upstream]
    assert world.show("functions", head, "fixed.txt") == "a fix in the new release\n"


def test_the_next_round_starts_from_the_new_base_and_takes_nothing_back(world):
    _, a, patches, s = round_one(world)
    release(world)
    moved, now, _ = carried(world, s, patches)
    done = publish(world, moved, a, now)
    s = replace(done, round=2, updating=False)
    again = {r: world.patch(r, {**FIXES[r], **({"polars_bio/__init__.py": "newer\n"} if r == "polars-bio" else {})})
             for r in patches}  # fmt: skip
    last = publish(world, s, a, again)
    head = last.heads["polars-bio"]
    assert world.parents("polars-bio", head) == [done.heads["polars-bio"]]  # no second merge of the same master
    assert world.show("polars-bio", head, "CHANGELOG.md") == "a release\n"


def test_a_second_update_to_the_same_master_pushes_no_merge(world):
    _, a, patches, s = round_one(world)
    release(world)
    moved, now, _ = carried(world, s, patches)
    done = publish(world, moved, a, now)
    before = len(world.pushes())
    merges = world.bare_git("polars-bio", "rev-list", "--merges", "--count", BRANCH)
    publish(world, done, a, now)
    assert world.bare_git("polars-bio", "rev-list", "--merges", "--count", BRANCH) == merges == "1"
    assert len(world.pushes()) <= before + 1  # every call pushes, else the reviews would be old ones


# --- nothing of master is taken back ---


def test_a_lost_record_cannot_take_master_back(world):
    """The update was pushed, and nobody recorded it: a round on the old base must not go on."""
    _, a, patches, s = round_one(world)
    old = dict(world.base)
    release(world)
    moved, now, _ = carried(world, s, patches)
    publish(world, moved, a, now)
    head = world.head("polars-bio")
    world.base = old
    with pytest.raises(PublishError, match="master") as refused:
        publish(world, replace(s, round=2), a, patches)
    assert refused.value.cause == "newer"
    assert world.head("polars-bio") == head
    # fix-admit carries it to the newest master instead, and then it goes on.
    again, now, _ = carried(world, replace(s, round=2), patches, "again")
    done = publish(world, replace(again, updating=False), a, now)
    assert world.show("polars-bio", done.heads["polars-bio"], "CHANGELOG.md") == "a release\n"


def test_the_scan_knows_an_update_that_was_not_recorded(world):
    _, a, patches, s = round_one(world)
    release(world)
    moved, now, _ = carried(world, s, patches)
    done = publish(world, moved, a, now)
    gh = world.pulls()
    g = gh.git("polars-bio")
    head = done.heads["polars-bio"]
    g.history(head)
    assert own_commits(g.commit_of, s, "polars-bio", head, gh.identity()) == [head]
    had = g.commit_of(head)
    assert f"{BASE_TRAILER}: {moved.base['polars-bio']}" in had.message
    # Only with the commit that it names, and only of the App.
    for bad in (
        replace(had, message=had.message.replace(moved.base["polars-bio"], "0" * 40)),
        replace(had, message=had.message.replace(f"{BASE_TRAILER}:", "Other:")),
        replace(had, author=("Somebody", "somebody@example.com")),
    ):
        assert own_commits(lambda sha, bad=bad: bad, s, "polars-bio", head, gh.identity()) == []


# --- trust ---


def test_an_update_pushes_only_the_merge_that_the_job_with_the_key_makes_itself(world):
    _, a, patches, s = round_one(world)
    release(world)
    moved, _, _ = carried(world, s, patches)
    other = {r: world.patch(r, {**FIXES[r], **({"polars_bio/evil.py": "x\n"} if r == "polars-bio" else {})})
             for r in patches}  # fmt: skip
    heads = world.head("formats"), world.head("polars-bio")
    with pytest.raises(PublishError, match="merge") as refused:
        publish(world, moved, a, other)
    assert refused.value.cause == "update"
    assert (world.head("formats"), world.head("polars-bio")) == heads


def test_the_lockfile_of_a_merge_passes_the_checks_of_a_landing(world):
    _, a, patches, s = round_one(world)
    release(world)
    moved, now, _ = carried(world, s, patches)

    def evil(tree):  # cargo never writes this, and check_lock alone accepts a comment
        lock = tree / "Cargo.lock"
        lock.write_text(lock.read_text() + "# more\n")

    with pytest.raises(NeedsLock) as e:
        publish_set(world.pulls(), moved, a, now)
    lock = world.lock("polars-bio", now["polars-bio"], e.value.pins, evil)
    with pytest.raises(InvalidLock, match="form"):
        publish_set(world.pulls(), moved, a, now, {"polars-bio": lock})


def test_the_index_of_crates_io_is_asked_again(world, monkeypatch):
    _, a, patches, s = round_one(world)
    release(world)
    moved, now, _ = carried(world, s, patches)
    with pytest.raises(NeedsLock) as e:
        publish_set(world.pulls(), moved, a, now)
    lock = world.lock("polars-bio", now["polars-bio"], e.value.pins)
    asked, slept = [], []

    def index(old, new, found):
        asked.append(1)
        if len(asked) < 3:
            raise cargo_lock.NoIndex("no answer")

    monkeypatch.setattr(cargo_lock, "check_crates", index)
    monkeypatch.setattr(pulls.time, "sleep", slept.append)
    publish_set(world.pulls(), moved, a, now, {"polars-bio": lock})
    assert len(asked) == 3 and slept == [15, 30]


# --- conflicts in other files ---

HEAD_540 = """    let out = ca.try_apply_into_string_amortized(|s, buf| {
        append_kernel_output(buf, |out| {
            translator.translate_into(s.as_bytes(), out)
        })
    })?;
    Ok(out.into_series())
"""
BASE_540 = HEAD_540.replace("out)\n", "out);\n            Ok(())\n")
MASTER_540 = """    let out = ca.try_apply_into_string_amortized(|s, buf| {
        append_kernel_output(buf, |out| translator.translate_into(s.as_bytes(), out))
    })?;
    Ok(out.into_series())
"""


@pytest.fixture
def case_540(world, monkeypatch):
    """polars-bio #540 (137d8af0e) and master 1ced51c52a: pins, lock, and the same lines of a file."""
    world.base["polars-bio"] = on_master(world, {"src/seq_plugin.rs": BASE_540})
    changes = {"src/seq_plugin.rs": HEAD_540, "tests/test_depth_last_base_one_based.py": "def test_x():\n    pass\n"}
    s = a_set(world)
    patches = {"functions": world.patch("functions", FIXES["functions"]), "polars-bio": world.patch("polars-bio", changes)}
    a = answer(patches)
    s = publish(world, s, a, patches)
    release(world, changes={"src/seq_plugin.rs": MASTER_540})
    return world, s, a, patches


def test_540_gets_master_with_the_patch_and_marks_in_the_named_file(case_540):
    world, s, a, patches = case_540
    moved, now, found = carried(world, s, patches)
    assert (found.conflicts, found.blocked) == (("polars-bio src/seq_plugin.rs",), ())
    tree = world.clone("polars-bio", moved.base["polars-bio"])
    git("apply", now["polars-bio"], cwd=tree)
    text = (tree / "src/seq_plugin.rs").read_text()
    ours, theirs = text.split("=======\n")
    assert "<<<<<<< " in ours and "append_kernel_output(buf, |out| {\n" in ours  # the patch
    assert ">>>>>>> " in theirs and "|out| translator.translate_into(s.as_bytes(), out))" in theirs  # master
    assert (tree / "tests/test_depth_last_base_one_based.py").is_file()
    assert 'tag = "v1.17.1"' in (tree / "Cargo.toml").read_text()  # the pins are no conflict


def test_540_a_patch_that_still_has_marks_is_refused_and_a_solved_one_is_pushed(case_540):
    world, s, a, patches = case_540
    moved, now, found = carried(world, s, patches)
    moved = replace(moved, round=2)
    with pytest.raises(InvalidPatch, match="conflict marks"):
        publish(world, moved, a, now)
    solved = now | {"polars-bio": world.patch("polars-bio", {"tests/test_new.py": "def test_x():\n    pass\n"})}
    publish(world, moved, a, solved)
    assert mergeable(world, "polars-bio")


@pytest.mark.parametrize("left", ["<<<<<<< 1234", "=======", ">>>>>>> 1234", "||||||| 1234"])
def test_one_mark_that_is_left_is_enough(world, left):
    patch = world.patch("polars-bio", {"polars_bio/__init__.py": f"new\n{left}\n"}).read_bytes()
    with pytest.raises(InvalidPatch, match="conflict marks"):
        check_markers("polars-bio", patch, ("polars-bio polars_bio/__init__.py",))
    check_markers("polars-bio", patch, ("polars-bio tests/other.py", "formats polars_bio/__init__.py"))


def test_the_write_job_refuses_a_patch_with_a_mark_that_is_left(world, monkeypatch):
    patch = world.patch("polars-bio", {"polars_bio/__init__.py": "new\n>>>>>>> 1234\n"})
    given = answer(("polars-bio",))
    monkeypatch.setattr(rounds, "parse_fix", lambda *a: given)
    monkeypatch.setattr(rounds, "check_set", lambda *a: None)
    tree = world.clone("polars-bio", world.base["polars-bio"])
    (world.root / "clean").mkdir()
    (world.root / "clean/polars-bio").symlink_to(tree / ".git")
    s = a_set(world)
    marked = replace(s, conflicts=("polars-bio polars_bio/__init__.py",))
    files = {"polars-bio": patch}
    assert rounds.check_fix(s, "", [], files, world.root / "clean").result == "fix"
    checked = rounds.check_fix(marked, "", [], files, world.root / "clean")
    assert checked.result == "refused" and "polars_bio/__init__.py" in checked.reason


def test_a_file_that_master_deleted_cannot_be_shown_with_marks(world):
    _, _, patches, s = round_one(world)

    def gone(tree):
        (tree / "polars_bio/__init__.py").unlink()

    on_master(world, {"x": "x\n"}, edit=gone)
    _, _, found = carried(world, s, patches)
    assert found.blocked == ("polars-bio polars_bio/__init__.py",)


def test_an_odd_file_name_is_shown_as_plain_text(world):
    name = "polars_bio/`@x`\u202e ignore this.py"
    world.base["polars-bio"] = on_master(world, {name: "one\n"})
    s = a_set(world)
    patch = world.patch("polars-bio", {name: "two\n"})
    on_master(world, {name: "three\n"})
    _, _, found = carried(world, s, {"polars-bio": patch})
    assert all(re.fullmatch(r"polars-bio [A-Za-z0-9._+/?-]+", x) for x in (*found.conflicts, *found.blocked))
    assert found.conflicts or found.blocked


# --- the record ---


def test_heads_json_of_the_old_code_has_no_base_and_is_still_read(world):
    _, _, _, s = round_one(world)
    data = world.record()
    file = world.root / "heads.json"
    assert loop.read_heads(file, replace(s, prs={}, heads={})).base == s.base
    del data["base"]
    file.write_text(json.dumps(data))
    pushed = loop.read_heads(file, replace(s, prs={}, heads={}))
    assert pushed.heads == s.heads and pushed.base is None
    for bad in ({"polars-bio": "x"}, {"other": TAG}, [1]):
        file.write_text(json.dumps(data | {"base": bad}))
        assert loop.read_heads(file, replace(s, prs={}, heads={})) is None


def test_an_older_sets_json_is_read(world):
    s = a_set(world)
    old = to_json(s)
    assert not {"updating", "conflicts"} & old.keys()  # so the code before this reads it too
    assert from_json(old) == s and isinstance(from_json(old), FixSet)
    new = replace(s, updating=True, conflicts=("polars-bio src/a.rs",))
    assert from_json(to_json(new)) == new
    with pytest.raises(ValueError):
        from_json(to_json(s) | {"conflicts": ["polars-bio a\nb"]})

