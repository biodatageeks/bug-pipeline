"""A small repo like the three real ones: what Claude changes, and the clean git folder."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

TAKE_PATCH = Path(__file__).resolve().parents[1] / "scripts/take_patch.sh"
FORMATS_URL = "https://github.com/biodatageeks/datafusion-bio-formats.git"
FUNCTIONS_URL = "https://github.com/biodatageeks/datafusion-bio-functions.git"
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
TAG_COMMIT = "1" * 40

CARGO_TOML = f"""\
[package]
name = "polars_bio"
version = "0.38.0"

[dependencies]
arrow = "59.3.2"
datafusion-bio-format-bed = {{ git = "{FORMATS_URL}", tag = "v1.17.0" }}
datafusion-bio-format-core = {{ git = "{FORMATS_URL}", tag = "v1.17.0" }}
datafusion-bio-function-seq = {{ git = "{FUNCTIONS_URL}", tag = "v0.27.0" }}
"""
CARGO_LOCK = f"""\
version = 4

[[package]]
name = "arrow"
version = "59.3.2"
source = "{CRATES_IO}"

[[package]]
name = "datafusion-bio-format-bed"
version = "1.17.0"
source = "git+{FORMATS_URL}?tag=v1.17.0#{TAG_COMMIT}"

[[package]]
name = "datafusion-bio-function-seq"
version = "0.27.0"
source = "git+{FUNCTIONS_URL}?tag=v0.27.0#{TAG_COMMIT}"

[[package]]
name = "polars_bio"
version = "0.38.0"
"""
PYPROJECT = """\
[build-system]
requires = ["maturin>=1.0,<2.0"]

[project]
name = "polars-bio"
version = "0.38.0"
dependencies = ["polars>=1.40.0,<2.2"]

[dependency-groups]
benchmark = ["pyranges @ git+https://github.com/pyranges/pyranges.git@4f0a1533"]
"""
FILES = {
    ".gitattributes": "tests/data/** -text\n",
    ".gitignore": "target/\nCargo.lock\n",
    ".github/workflows/ci.yml": "on: push\n",
    "AGENTS.md": "rules\n",
    "CHANGELOG.md": "# Changelog\n",
    "Cargo.toml": CARGO_TOML,
    "Cargo.lock": CARGO_LOCK,
    "pyproject.toml": PYPROJECT,
    "uv.lock": "version = 1\n",
    "requirements.txt": "polars\n",
    "polars_bio/__init__.py": 'import polars\n\n__version__ = "0.38.0"\n',
    "src/lib.rs": "".join(f"// line {i}\n" for i in range(1, 21)),
    "src/old.rs": "fn old() {}\n",
    "run.sh": "#!/bin/sh\n",
    "datafusion/bio-format-bed/Cargo.toml": '[package]\nname = "bed"\nversion = "1.17.0"\n',
    "datafusion/bio-format-bed/src/lib.rs": "fn bed() {}\n",
    "datafusion/bio-format-bed/tests/old_test.rs": "#[test]\nfn old() {}\n",
    "tests/test_old.py": "def test_old():\n    pass\n",
}


@dataclass(frozen=True)
class Source:
    tree: Path  # where Claude works
    clean: Path  # the git folder that was made before
    out: Path

    def write(self, name: str, content: str | bytes) -> None:
        path = self.tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)

    def replace(self, name: str, old: str, new: str) -> None:
        text = (self.tree / name).read_text()
        assert old in text
        self.write(name, text.replace(old, new))

    def take(self, repo: str = "polars-bio", **env) -> Path:
        """The patch. The file is missing if nothing has changed."""
        done = self.run(repo, **env)
        assert done.returncode == 0, done.stderr
        assert done.stdout == ""
        return self.out / f"{repo}.patch"

    def with_lockfiles(self) -> Path:
        """A patch in the same form, but with the lockfiles, which take_patch.sh leaves out."""
        here = ("--git-dir", self.clean, "--work-tree", self.tree)
        git(*here, "add", "--all", cwd=self.tree)
        options = ("--cached", "--binary", "--full-index", "--no-renames")
        self.out.mkdir(exist_ok=True)
        patch = self.out / "with-lockfiles.patch"
        patch.write_text(git(*here, "diff", *options, "HEAD", cwd=self.tree))
        return patch

    def run(self, repo: str = "polars-bio", tree: Path | str | None = None, **env):
        return subprocess.run(
            [TAKE_PATCH, repo, tree or self.tree, self.clean, self.out],
            capture_output=True, text=True, env=git_env() | env,
        )  # fmt: skip


def git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(*args: str | Path, cwd: Path) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    return subprocess.run(
        ["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True, env=git_env()
    ).stdout


def make_source(folder: Path, files: dict[str, str] = FILES) -> Source:
    s = Source(folder / "source", folder / "clean", folder / "patches")
    s.tree.mkdir()
    for name, content in files.items():
        s.write(name, content)
    (s.tree / "run.sh").chmod(0o755)
    # What the job does before Claude starts: the git folder goes where Claude cannot write.
    git("init", "--quiet", cwd=s.tree)
    git("add", "--all", "--force", cwd=s.tree)
    git("commit", "--quiet", "-m", "start", cwd=s.tree)
    (s.tree / ".git").rename(s.clean)
    return s
