"""scripts/lock_pins.sh, with a cargo that only rewrites the lockfile as cargo would."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from bugpipe.pulls import check_lock
from source_repo import git
from test_pulls import FILES, FIXES

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/lock_pins.sh"
NAMES = {"formats": "datafusion-bio-formats", "functions": "datafusion-bio-functions", "polars-bio": "polars-bio"}
FORMATS, FUNCTIONS = "a" * 40, "b" * 40
FAKE_CARGO = r"""#!/usr/bin/env python3
import os, re, sys, tomllib
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_CARGO_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")
lock = Path("Cargo.lock")
if args[0] == "update":
    names = {args[i + 1] for i, a in enumerate(args) if a == "-p"}
    manifests = "".join(p.read_text() for p in Path(".").rglob("Cargo.toml"))
    text = lock.read_text()
    for url in re.findall(r'git = "([^"]+)"', manifests):
        rev = re.search(re.escape(url) + r'", rev = "(\w+)"', manifests)
        if rev and not os.environ.get("FAKE_CARGO_STALE"):
            for name in names:
                text = re.sub(
                    rf'(name = "{name}"\nversion = "[^"]*"\nsource = )"git\+{re.escape(url)}\?[^"]*"',
                    rf'\1"git+{url}?rev={rev[1]}#{rev[1]}"', text)
    lock.write_text(text)
    if os.environ.get("FAKE_CARGO_EVIL"):
        Path("build.rs").write_text("fn main() {}\n")
elif args[0] == "tree":
    for p in tomllib.loads(lock.read_text())["package"]:
        source = p.get("source", "")
        where = f" ({source.removeprefix('git+')})" if source.startswith("git+") else ""
        print(f"{p['name']} v{p['version']}{where}" if source else f"{p['name']} v{p['version']} (/src)")
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    remote = tmp_path / "remote"
    starts = {}
    for repo in ("functions", "polars-bio"):
        init = tmp_path / "init" / repo
        for path, text in FILES[repo].items():
            (init / path).parent.mkdir(parents=True, exist_ok=True)
            (init / path).write_text(text)
        git("init", "--quiet", "--initial-branch=master", cwd=init)
        git("add", "--all", cwd=init)
        git("commit", "--quiet", "-m", "start", cwd=init)
        git("clone", "--quiet", "--bare", init, remote / f"{NAMES[repo]}.git", cwd=tmp_path)
        starts[repo] = git("rev-parse", "HEAD", cwd=init).strip()
        for path, text in FIXES[repo].items():
            (init / path).parent.mkdir(parents=True, exist_ok=True)
            (init / path).write_text(text)
        git("add", "--all", cwd=init)
        (tmp_path / f"{repo}.patch").write_text(git("diff", "--cached", "--full-index", "--binary", cwd=init))
    (tmp_path / ".gitconfig").write_text(
        f'[url "file://{remote}/"]\n\tinsteadOf = https://github.com/biodatageeks/\n'
        "[uploadpack]\n\tallowAnySHA1InWant = true\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "cargo").write_text(FAKE_CARGO)
    (bin_dir / "cargo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CARGO_LOG", str(tmp_path / "cargo.log"))
    return tmp_path, starts


def run(world, repo, pins, lock=None, **env):
    root, starts = world
    (root / "heads.json").write_text(json.dumps({"lock": lock or repo, "pins": pins}))
    out = root / "out"
    return subprocess.run(
        [SCRIPT, repo, starts[repo], root / f"{repo}.patch", root / "heads.json", out],
        capture_output=True, text=True, env=os.environ | env,
    )  # fmt: skip


def apply(world, repo, lock_patch):
    """The starting point with the patch and the lockfile patch, as the push job builds it."""
    root, starts = world
    tree = root / f"check-{repo}"
    git("clone", "--quiet", root / "remote" / f"{NAMES[repo]}.git", tree, cwd=root)
    git("checkout", "--quiet", "--detach", starts[repo], cwd=tree)
    git("apply", root / f"{repo}.patch", cwd=tree)
    git("apply", lock_patch, cwd=tree)
    return tree


def test_polars_bio_gets_both_pins_and_their_lock(world):
    done = run(world, "polars-bio", {"formats": FORMATS, "functions": FUNCTIONS})
    assert done.returncode == 0, done.stderr
    root, _ = world
    lock_patch = root / "out/polars-bio.lock.patch"
    files = [line for line in lock_patch.read_text().splitlines() if line.startswith("diff --git")]
    assert files == ["diff --git a/Cargo.lock b/Cargo.lock", "diff --git a/Cargo.toml b/Cargo.toml"]
    tree = apply(world, "polars-bio", lock_patch)
    toml = (tree / "Cargo.toml").read_text()
    assert toml.count(f'rev = "{FORMATS}"') == 2 and toml.count(f'rev = "{FUNCTIONS}"') == 1
    check_lock(FILES["polars-bio"]["Cargo.lock"], (tree / "Cargo.lock").read_text(),
               {"formats": FORMATS, "functions": FUNCTIONS})  # fmt: skip
    calls = (root / "cargo.log").read_text().splitlines()
    assert calls[0] == (
        "update --quiet -p datafusion-bio-format-bed -p datafusion-bio-format-core -p datafusion-bio-function-seq"
    )
    assert calls[1].startswith("tree --locked --target x86_64-unknown-linux-gnu -e normal,build")


def test_functions_gets_the_pin_of_formats(world):
    done = run(world, "functions", {"formats": FORMATS})
    assert done.returncode == 0, done.stderr
    root, _ = world
    tree = apply(world, "functions", root / "out/functions.lock.patch")
    assert f'rev = "{FORMATS}"' in (tree / "datafusion/bio-function-seq/Cargo.toml").read_text()
    check_lock(FILES["functions"]["Cargo.lock"], (tree / "Cargo.lock").read_text(), {"formats": FORMATS})
    assert (root / "cargo.log").read_text().splitlines() == ["update --quiet -p datafusion-bio-format-core"]


@pytest.mark.parametrize(
    ("repo", "pins", "lock", "env", "why"),
    [
        ("polars-bio", {"formats": FORMATS}, "functions", {}, "does not ask"),
        ("polars-bio", {"formats": "x; rm -rf /"}, None, {}, "unknown form"),
        ("functions", {"functions": FUNCTIONS}, None, {}, "does not use functions"),
        ("polars-bio", {"formats": FORMATS, "functions": FUNCTIONS}, None, {"FAKE_CARGO_EVIL": "1"}, "not a manifest"),
        ("polars-bio", {"formats": FORMATS, "functions": FUNCTIONS}, None, {"FAKE_CARGO_STALE": "1"}, ""),
    ],
    ids=["other repo", "not a commit", "not used", "other file", "graph"],
)
def test_what_cannot_be_locked_is_an_error(world, repo, pins, lock, env, why):
    done = run(world, repo, pins, lock, **env)
    assert done.returncode != 0 and why in done.stderr
    root, _ = world
    assert not (root / "out" / f"{repo}.lock.patch").exists()
