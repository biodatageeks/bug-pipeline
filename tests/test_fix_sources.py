"""Tests for scripts/fix_sources.sh, with small repos in place of those on GitHub."""

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fix_sources.sh"
POLARS_BIO = (Path(__file__).parent / "fixtures" / "polars_bio_Cargo.toml").read_text()
FORMATS = "https://github.com/biodatageeks/datafusion-bio-formats.git"


def git(folder, *arguments):
    done = subprocess.run(
        ["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t", *arguments],
        check=True, capture_output=True, text=True,
    )  # fmt: skip
    return done.stdout


def crate(name, dependencies=""):
    return f'[package]\nname = "datafusion-{name}"\n\n[dependencies]\n{dependencies}'


REPOS = {
    "formats": {
        "Cargo.toml": "[workspace]\n",
        "datafusion/bio-format-core/Cargo.toml": crate("bio-format-core"),
        "datafusion/bio-format-core/src/lib.rs": "old\n",
    },
    "functions": {
        "Cargo.toml": "[workspace]\n",
        "datafusion/bio-function-seq/Cargo.toml": crate("bio-function-seq"),
        "datafusion/bio-function-pileup/Cargo.toml": crate(
            "bio-function-pileup",
            f'datafusion-bio-format-core = {{ git = "{FORMATS}", tag = "v1.17.1" }}\n',
        ),
        "datafusion/bio-function-pileup/src/lib.rs": "old\n",
    },
    "polars-bio": {
        "Cargo.toml": POLARS_BIO,
        "polars_bio/__init__.py": "old\n",
        "tests/data": "a\n",
    },
}


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """The three repos with one commit each. Returns their commits."""
    (tmp_path / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/remote/"]\n\tinsteadOf = https://github.com/biodatageeks/\n'
        "[uploadpack]\n\tallowAnySHA1InWant = true\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    commits = {}
    for repo, files in REPOS.items():
        name = repo if repo == "polars-bio" else f"datafusion-bio-{repo}"
        folder = tmp_path / "remote" / f"{name}.git"
        for file, text in files.items():
            (folder / file).parent.mkdir(parents=True, exist_ok=True)
            (folder / file).write_text(text)
        git(folder, "init", "-q")
        git(folder, "add", ".")
        git(folder, "commit", "-qm", "x")
        commits[repo] = git(folder, "rev-parse", "HEAD").strip()
    return commits


def new_file(path, text):
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+{text}\n"


def old_to_new(path):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"


PATCHES = {
    "formats": (
        new_file("datafusion/bio-format-core/tests/new_test.rs", "test"),
        old_to_new("datafusion/bio-format-core/src/lib.rs"),
    ),
    "functions": (
        new_file("datafusion/bio-function-pileup/tests/new_test.rs", "test"),
        old_to_new("datafusion/bio-function-pileup/src/lib.rs"),
    ),
    "polars-bio": (new_file("tests/test_new.py", "test"), old_to_new("polars_bio/__init__.py")),
}


@pytest.fixture
def sources(tmp_path, remote):
    def _sources(side, patched, unpatched=()):
        folder = tmp_path / "set"
        for repo in (*patched, *unpatched):
            (folder / repo).mkdir(parents=True, exist_ok=True)
            (folder / repo / "commit").write_text(remote[repo] + "\n")
        for repo in patched:
            tests, rest = PATCHES[repo]
            (folder / repo / "tests.patch").write_text(tests)
            (folder / repo / "rest.patch").write_text(rest)
        out = tmp_path / side
        subprocess.run([SCRIPT, folder, side, out], check=True)
        return out

    return _sources


def patches(file):
    return tomllib.loads(file.read_text()).get("patch", {})


def test_one_repo(sources, remote):
    for side, text in (("start", "old\n"), ("fix", "new\n")):
        out = sources(side, ["formats"])
        assert [path.name for path in out.iterdir()] == ["formats"]
        core = out / "formats/datafusion/bio-format-core"
        assert (core / "src/lib.rs").read_text() == text
        assert (core / "tests/new_test.rs").read_text() == "test\n"


def test_functions_use_the_formats_of_the_set(sources, remote):
    for side in ("start", "fix"):
        functions = sources(side, ["formats", "functions"]) / "functions"
        pin = (functions / "datafusion/bio-function-pileup/Cargo.toml").read_text()
        assert f'rev = "{remote["formats"]}"' in pin and "v1.17.1" not in pin
        nested = functions / ".bug-pipeline/formats"
        if side == "start":
            assert patches(functions / "Cargo.toml") == {} and not nested.exists()
        else:
            path = ".bug-pipeline/formats/datafusion/bio-format-core"
            assert patches(functions / "Cargo.toml") == {
                FORMATS: {"datafusion-bio-format-core": {"path": path}}
            }
            assert (functions / path / "src/lib.rs").read_text() == "new\n"
            assert not (nested / ".git").exists()
            workspace = tomllib.loads((functions / "Cargo.toml").read_text())["workspace"]
            assert workspace["exclude"] == [".bug-pipeline"]


def test_polars_bio_with_both(sources, remote):
    commits = {name.replace("-", "_"): commit for name, commit in remote.items()}
    start = sources("start", ["formats", "functions", "polars-bio"])
    assert json.loads((start / "commits.json").read_text()) == commits
    assert patches(start / "polars-bio/Cargo.toml") == {}
    assert (start / "polars-bio/polars_bio/__init__.py").read_text() == "old\n"
    assert (start / "polars-bio/tests/test_new.py").read_text() == "test\n"

    fix = sources("fix", ["formats", "functions", "polars-bio"])
    assert json.loads((fix / "commits.json").read_text()) == commits | {
        "patched": ["formats", "functions", "polars-bio"]
    }
    assert len(patches(fix / "polars-bio/Cargo.toml")) == 2
    nested = fix / "polars-bio/.bug-pipeline"
    for repo, name in (("formats", "bio-format-core"), ("functions", "bio-function-pileup")):
        assert (nested / repo / "datafusion" / name / "src/lib.rs").read_text() == "new\n"
    # A [patch] counts only in the Cargo.toml of the build.
    assert patches(nested / "functions/Cargo.toml") == {}


def test_polars_bio_alone_keeps_its_pins(sources, remote):
    out = sources("start", ["polars-bio"])
    assert (out / "polars-bio/Cargo.toml").read_text() == POLARS_BIO
    assert json.loads((out / "commits.json").read_text()) == {
        "formats": "v1.17.0", "functions": "v0.27.0", "polars_bio": remote["polars-bio"],
    }  # fmt: skip


def test_repo_without_a_patch_is_only_pinned(sources, remote):
    """Such as the functions commit of the wheel that wheels.yml has built."""
    out = sources("fix", ["formats", "polars-bio"], ["functions"])
    assert set(patches(out / "polars-bio/Cargo.toml")) == {FORMATS}
    found = json.loads((out / "commits.json").read_text())
    assert found["functions"] == remote["functions"]
    assert found["patched"] == ["formats", "polars-bio"]


def test_nested_functions_use_the_formats_of_the_set(sources, remote):
    """Else there would be two copies of formats in the wheel, if only its pin moves."""
    out = sources("fix", ["functions", "polars-bio"], ["formats"])
    nested = out / "polars-bio/.bug-pipeline/functions/datafusion/bio-function-pileup/Cargo.toml"
    assert f'rev = "{remote["formats"]}"' in nested.read_text()


def test_pin_in_a_new_file_of_the_patch(sources, tmp_path, remote):
    out = sources("start", ["formats", "functions"])
    path = "datafusion/bio-function-new/Cargo.toml"
    lines = crate("bio-function-new", f'x = {{ git = "{FORMATS}", tag = "v1.17.1" }}\n')
    body = "".join(f"+{line}\n" for line in lines.splitlines())
    (tmp_path / "set/functions/rest.patch").write_text(
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines.splitlines())} @@\n{body}"
    )
    out = tmp_path / "out"
    subprocess.run([SCRIPT, tmp_path / "set", "fix", out], check=True)
    assert f'rev = "{remote["formats"]}"' in (out / "functions" / path).read_text()


def test_only_tests_in_a_patch_need_no_link(sources, tmp_path, remote):
    sources("start", ["formats", "polars-bio"])
    (tmp_path / "set/formats/rest.patch").write_text("")
    subprocess.run([SCRIPT, tmp_path / "set", "fix", tmp_path / "out"], check=True)
    assert patches(tmp_path / "out/polars-bio/Cargo.toml") == {}


@pytest.mark.parametrize("what", ["commit", "patch", "side", "outside", "folder"])
def test_what_cannot_be_used_is_an_error(tmp_path, remote, what):
    folder = tmp_path / "set/formats"
    folder.mkdir(parents=True)
    (folder / "commit").write_text("--upload-pack=x" if what == "commit" else remote["formats"])
    path = {"outside": "../../outside", "folder": ".bug-pipeline/functions"}.get(what)
    if what in ("patch", "outside", "folder"):
        text = new_file(path, "x") if path else old_to_new("missing.rs")
        (folder / "rest.patch").write_text(text)
    side = "both" if what == "side" else "fix"
    done = subprocess.run(
        [SCRIPT, tmp_path / "set", side, tmp_path / "out"], capture_output=True, text=True,
        env=os.environ,
    )  # fmt: skip
    assert done.returncode != 0 and done.stderr
    assert not (tmp_path / "outside").exists()


@pytest.fixture
def flaky_git(tmp_path, monkeypatch):
    """A `git` that fails its first N fetches, and a `sleep` that only writes down its time."""
    # Not a pyenv shim: it would find the fake git again.
    real = next(
        str(c) for d in os.environ["PATH"].split(":")
        if "shims" not in d and os.access(c := Path(d) / "git", os.X_OK)
    )  # fmt: skip
    bin = tmp_path / "fake-bin"
    bin.mkdir()
    (bin / "git").write_text(
        "#!/bin/bash\n"
        'case " $* " in *" fetch "*)\n'
        f'  n=$(cat "{tmp_path}/fetches" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/fetches"\n'
        f'  if [ "$n" -lt "$(cat "{tmp_path}/failures")" ]; then\n'
        "    echo \"fatal: unable to access: SSL connection timeout\" >&2; exit 128\n"
        "  fi ;;\n"
        f'esac\nexec "{real}" "$@"\n'
    )
    (bin / "sleep").write_text(f'#!/bin/bash\necho "$1" >> "{tmp_path}/sleeps"\n')
    for name in ("git", "sleep"):
        (bin / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}:{os.environ['PATH']}")

    def failures(count):
        (tmp_path / "failures").write_text(str(count))

    return failures


def run_formats(tmp_path, remote):
    folder = tmp_path / "set/formats"
    folder.mkdir(parents=True)
    (folder / "commit").write_text(remote["formats"])
    return subprocess.run(
        [SCRIPT, tmp_path / "set", "start", tmp_path / "out"], capture_output=True, text=True
    )  # fmt: skip


def test_fetch_is_tried_again(tmp_path, remote, flaky_git):
    flaky_git(2)
    done = run_formats(tmp_path, remote)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "sleeps").read_text().split() == ["15", "30"]
    assert "git fetch failed (attempt 1 of 3), trying again in 15 s" in done.stderr
    assert "git fetch failed (attempt 2 of 3), trying again in 30 s" in done.stderr


def test_fetch_gives_up_after_three_attempts(tmp_path, remote, flaky_git):
    flaky_git(99)
    done = run_formats(tmp_path, remote)
    assert done.returncode != 0
    assert (tmp_path / "fetches").read_text().strip() == "3"
    assert (tmp_path / "sleeps").read_text().split() == ["15", "30"]
