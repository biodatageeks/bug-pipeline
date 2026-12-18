"""scripts/take_patch.sh: nothing that Claude leaves behind runs, and the patch has every change."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from source_repo import FILES, git, make_source


@pytest.fixture
def source(tmp_path):
    return make_source(tmp_path.resolve())


def apply(source, patch, folder):
    """The files of the starting point with the patch."""
    folder.mkdir()
    git("--git-dir", source.clean, "--work-tree", folder, "checkout", "--force", "HEAD", "--", ".", cwd=folder)
    git("apply", patch, cwd=folder)
    return {
        str(p.relative_to(folder)): (p.read_bytes(), bool(p.stat().st_mode & 0o100))
        for p in folder.rglob("*")
        if p.is_file()
    }


def files(folder):
    return {
        str(p.relative_to(folder)): (p.read_bytes(), bool(p.stat().st_mode & 0o100))
        for p in folder.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(folder).parts
    }


def test_the_patch_has_every_change(source, tmp_path):
    source.write("src/lib.rs", "changed\n")
    source.write("src/new.rs", "new\n")
    source.write("tests/data/new.bam", b"\x00\x01\xff" * 100)
    source.write("tests/data/crlf.txt", b"a\r\nb\r\n")
    (source.tree / "src/old.rs").unlink()
    (source.tree / "src/lib.rs").chmod(0o755)
    (source.tree / "polars_bio/__init__.py").rename(source.tree / "polars_bio/main.py")
    patch = source.take()
    assert apply(source, patch, tmp_path / "applied") == files(source.tree)
    text = patch.read_bytes()
    assert b"rename from" not in text and b"deleted file mode" in text


def test_a_file_that_is_in_the_repo_and_in_gitignore(tmp_path):
    source = make_source(tmp_path.resolve(), FILES | {"target/kept.txt": "a\n"})
    source.write("target/kept.txt", "b\n")
    source.write("target/new.txt", "c\n")
    text = source.take().read_bytes()
    assert b"+b" in text and b"new.txt" not in text


def test_build_results_and_lockfiles_are_left_out(source):
    source.write("target/debug/x", "built\n")
    source.write("Cargo.lock", "version = 4\n")
    source.write("datafusion/bio-format-bed/Cargo.lock", "version = 4\n")
    (source.tree / "uv.lock").unlink()
    assert not source.take().exists()


IGNORED = "target/\nCargo.lock\n*.so\n__pycache__/\n*.pyc\n.pytest_cache/\n*csv\n.venv/\n"


def test_build_output_that_gitignore_names_is_left_out(tmp_path):
    source = make_source(tmp_path.resolve(), FILES | {".gitignore": IGNORED})
    built = (
        "target/release/libx.rlib", "polars_bio/polars_bio.abi3.so", "polars_bio/__pycache__/io.cpython-312.pyc",
        "tests/__pycache__/test_old.cpython-312-pytest-9.0.pyc", ".pytest_cache/v/cache/nodeids", ".venv/bin/python",
    )  # fmt: skip
    for name in built:
        source.write(name, b"built")
    source.write("src/new.rs", "new\n")
    assert b"src/new.rs" in source.take().read_bytes()


@pytest.mark.parametrize(
    "names",
    [
        ["tests/data/new_fixture.csv"],  # polars-bio's own *csv
        ["polars_bio/helpers/.gitignore", "polars_bio/helpers/core.py"],  # one that Claude wrote
    ],
)
def test_new_files_that_gitignore_hides_stop_it(tmp_path, names):
    """The patch would miss them, and the proof would fail hours later for no clear reason."""
    source = make_source(tmp_path.resolve(), FILES | {".gitignore": IGNORED})
    for name in names:
        source.write(name, "*\n" if name.endswith(".gitignore") else "x\n")
    source.replace("polars_bio/__init__.py", "import polars\n", "import polars\nfrom polars_bio.helpers import core\n")
    done = source.run()
    assert done.returncode == 3
    assert f"{len(names)} new files" in done.stderr
    assert "helpers" not in done.stderr and "fixture" not in done.stderr
    assert not (source.out / "polars-bio.patch").exists()


def test_a_filter_in_the_clean_folder_stops_it(source, tmp_path):
    marker = tmp_path / "ran"
    git("--git-dir", source.clean, "config", "filter.lfs.clean", f"touch {marker}; cat", cwd=tmp_path)
    source.write("src/new.rs", "new\n")
    source.write(".gitattributes", "* filter=lfs\n")
    done = source.run()
    assert done.returncode != 0 and "filter" in done.stderr
    assert not marker.exists()


def test_no_change_gives_no_patch(source):
    source.out.mkdir()
    (source.out / "polars-bio.patch").write_text("of an earlier call")
    assert not source.take().exists()


def test_a_change_with_the_same_size_and_time_is_found(source):
    path = source.tree / "src/lib.rs"
    before = path.stat()
    path.write_text(path.read_text().replace("line 1\n", "line 9\n"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert b"+// line 9" in source.take().read_bytes()


def trap(source, marker):
    """Everything in a tree and its .git that makes git run a command."""
    command = source.tree.parent / "trap.sh"
    command.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n")
    command.chmod(0o755)
    git("init", "--quiet", cwd=source.tree)
    config = source.tree / ".git/config"
    config.write_text(
        config.read_text()
        + f'[core]\n\tfsmonitor = {command}\n\thooksPath = .git/hooks\n\tpager = {command}\n'
        + f'[diff]\n\texternal = {command}\n[diff "evil"]\n\ttextconv = {command}\n\tcommand = {command}\n'
        + f'[filter "evil"]\n\tclean = {command}\n\tsmudge = {command}\n\tprocess = {command}\n\trequired = true\n'
    )
    for hook in ("post-index-change", "pre-commit", "fsmonitor-watchman", "reference-transaction"):
        shutil.copy(command, source.tree / ".git/hooks" / hook)
    source.write(".gitattributes", "* filter=evil diff=evil\n")
    return config


def test_nothing_of_the_tree_runs(source, tmp_path):
    marker = tmp_path / "ran"
    trap(source, marker)
    source.write("src/lib.rs", "changed\n")
    source.write("src/new.rs", "new\n")
    (source.tree / "src/old.rs").unlink()
    text = source.take().read_bytes()
    assert not marker.exists()
    assert b"+changed" in text and b"+new" in text and b"-fn old" in text
    assert b"a/.git/" not in text
    # The trap works: git runs the filter if it uses Claude's folder.
    subprocess.run(["git", "add", "src/new.rs"], cwd=source.tree, capture_output=True)
    assert marker.exists()


@pytest.mark.parametrize("where", ["~/.gitconfig", "~/.config/git/config"])
def test_the_settings_of_the_machine_do_not_count(tmp_path, where):
    """A command of Claude can write new files in the home folder."""
    # Functions has such a line. The filter is in the settings of every machine with Git LFS.
    source = make_source(tmp_path.resolve(), FILES | {".gitattributes": "*.fa filter=lfs\n"})
    marker = tmp_path / "ran"
    config = trap(source, marker)
    home = tmp_path / "home"
    (home / ".config/git").mkdir(parents=True)
    text = config.read_text().replace('"evil"', '"lfs"') + "[diff]\n\tnoprefix = true\n\tcontext = 0\n"
    Path(where.replace("~", str(home))).write_text(text)
    (home / ".config/git/attributes").write_text("* filter=lfs\n")
    (home / ".config/git/ignore").write_text("new.fa\n")
    source.write("data/new.fa", "new\n")
    source.replace("src/lib.rs", "line 9\n", "line nine\n")
    text = source.take(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config")).read_bytes()
    assert not marker.exists()
    assert b"+new" in text and b"a/src/lib.rs" in text and b" // line 8" in text


def test_variables_of_the_job_do_not_count(source, tmp_path):
    marker = tmp_path / "ran"
    trap(source, marker)
    source.write("Cargo.lock", "version = 4\n")
    source.replace("src/lib.rs", "line 9\n", "line nine\n")
    command = str(source.tree.parent / "trap.sh")
    given = {
        "GIT_DIR": str(source.tree / ".git"),
        "GIT_EXTERNAL_DIFF": command,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": command,
        "GIT_DIFF_OPTS": "--unified=0",
        "GIT_LITERAL_PATHSPECS": "1",
    }
    text = source.take(**given).read_bytes()
    assert not marker.exists()
    assert b" // line 8" in text and b"Cargo.lock" not in text


def test_attributes_of_the_tree_hide_no_change(source):
    source.write(".gitattributes", "*.rs -diff\n* text eol=crlf\n")
    source.write("src/lib.rs", "changed\r\n")
    text = source.take().read_bytes()
    assert b"+changed\r\n" in text and b"Binary" not in text and b"GIT binary patch" not in text


def test_the_clean_folder_stays_as_it_was(source):
    before = {str(p): p.read_bytes() for p in source.clean.rglob("*") if p.is_file()}
    source.write("src/new.rs", "new\n")
    source.take()
    assert {str(p): p.read_bytes() for p in source.clean.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("which", ["source", "parent"])
def test_a_link_in_place_of_the_tree(source, tmp_path, which):
    secrets = tmp_path / "home"
    (secrets / "source").mkdir(parents=True)
    (secrets / "source/login").write_text("secret")
    tree = source.tree
    if which == "source":
        shutil.rmtree(tree)
        tree.symlink_to(secrets / "source")
    else:
        (tmp_path / "workspace").symlink_to(secrets)
        tree = tmp_path / "workspace/source"
    done = source.run(tree=tree)
    assert done.returncode != 0 and "link" in done.stderr
    assert not (source.out / "polars-bio.patch").exists()


def test_a_link_in_the_tree_is_not_followed(source, tmp_path):
    (tmp_path / "secret").write_text("the secret")
    (source.tree / "src/link").symlink_to(tmp_path / "secret")
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder/secret").write_text("the secret")
    (source.tree / "folder").symlink_to(tmp_path / "folder")
    text = source.take().read_bytes()
    assert b"the secret" not in text and b"new file mode 120000" in text


def test_names_do_not_reach_the_log(source):
    nested = source.tree / "::error::nested"
    nested.mkdir()
    git("init", "--quiet", cwd=nested)  # git refuses a repo without a commit, and names it
    done = source.run()
    assert done.returncode != 0
    assert "nested" not in done.stdout + done.stderr


@pytest.mark.parametrize("repo", ["vepyr", "", "../x"])
def test_an_unknown_repo(source, repo):
    assert source.run(repo).returncode != 0
