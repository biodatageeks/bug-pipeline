"""Check the patch of a fix before anything else uses it.

The patch comes from a folder in which Claude worked on a stranger's report, so it
may be hostile. What it does is never read off its text: git applies it to the
starting point, in an index of its own, and the rules look at the difference between
the two trees. So a rename, a quoted path, a mode change without a hunk or two
headers that name different files cannot hide a change. After that, git writes the
difference again, and the text must be exactly that. So the text holds nothing that
git would skip, and `parts` can split it.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from bugpipe.repin import _PIN, REPOS, _git_url
from bugpipe.verdict import ISSUE_REPOS, InvalidAnswer, looks_like_token

LIMITS = {"S": 100, "M": 400}  # changed lines without tests, lockfiles and pins
MAX_BINARY = 200_000  # bytes
MAX_PATCH = 5_000_000  # bytes

# No path may have a part with one of these names, at any depth and in any case.
PROTECTED = (
    ".github", ".gitattributes", ".gitmodules", "CODEOWNERS", "CHANGELOG.md",
    # Instructions and settings for agents and reviewers: Claude Code, Codex and others.
    "AGENTS.md", "AGENTS.*.md", ".agents.md", ".agents", ".codex",
    "CLAUDE.md", "CLAUDE.*.md", ".claude", ".claude-plugin", ".mcp.json", "REVIEW.md",
    "GEMINI.md", ".gemini", "copilot-instructions.md", ".cursor", ".cursorrules",
    ".windsurf", ".windsurfrules", ".devin", ".clinerules",
    "AGENT.md", ".rules", "CONVENTIONS.md", ".aider*", ".continue", ".roo", ".roo*", ".kiro",
    ".junie", ".amazonq", ".opencode", "opencode.json", "opencode.jsonc", ".vscode", ".idea", ".zed",
    # What runs when the branch is opened or committed.
    ".devcontainer", ".pre-commit-config.yaml", ".envrc",
    # Another source of dependencies, or another toolchain.
    ".cargo", "uv.toml", "pip.conf", "rust-toolchain", "rust-toolchain.toml",
    ".bug-pipeline",  # the proof puts the other repos there
)  # fmt: skip
# All files of the three repos have such names.
_NAME = re.compile(r"[A-Za-z0-9._+/-]+")
# Tests and their data. formats and functions keep data in testing/, polars-bio in tests/data/.
_TEST = re.compile(r"(?:datafusion/[^/]+/)?(?:tests|testing)/.+")
_CRATE = re.compile(r"datafusion/([^/]+)/.+")
_LOCKFILES = frozenset({"cargo.lock", "uv.lock", "poetry.lock"})
# A NUL in such a file would hide its change from a reviewer.
_CODE = (".rs", ".py", ".pyi", ".toml", ".lock", ".md", ".sh", ".sql", ".yml", ".yaml", ".c", ".h")

_CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
_DEPENDENCIES = frozenset(
    f"{kind}{dash}dependencies" if kind else "dependencies"
    for kind in ("", "dev", "build")
    for dash in "-_"
)
# Python dependencies, and a conda recipe.
_DEPENDENCY_FILE = re.compile(
    r"(?:requirements|constraints)[^/]*\.(?:txt|in)|environment[^/]*\.ya?ml|meta\.yaml|pipfile"
)
# The parts of pyproject.toml that name dependencies or say how the package is built.
_PYPROJECT_DEPENDENCIES = (
    ("build-system",), ("project", "dependencies"), ("project", "optional-dependencies"),
    ("dependency-groups",), ("tool", "uv"), ("tool", "poetry"), ("tool", "pdm"), ("tool", "maturin"),
    ("tool", "setuptools"), ("tool", "hatch"),
)  # fmt: skip
# Where the tests are chosen. A change could leave out old tests.
# pytest 9 reads its settings from these, and from [tool.pytest] in pyproject.toml.
_TEST_SETTINGS = re.compile(r"\.?pytest\.(?:ini|toml)|tox\.ini|setup\.cfg|conftest\.py|\.?nextest\.toml")
# A test that is skipped, ignored or left out, in an added line of Python or Rust.
_SKIP = re.compile(
    r"pytest\s*\.\s*(?:mark\s*\.\s*)?(?:skip|skipif|xfail|importorskip)\b|\bimportorskip\b|\bxfail\b"
    r"|\bunittest\s*\.\s*(?:skip\w*|expectedFailure)\b|\bskipTest\b|\bfrom\s+pytest\s+import\b.*\bskip"
    r"|--deselect|\bcollect_ignore|\bpytest_(?:collection_modifyitems|ignore_collect|deselected)\b"
    r"|#\s*!?\[\s*(?:ignore\b|cfg_attr\s*\(.*\bignore\b|cfg\s*\(\s*any\s*\(\s*\))"
)
_SKIP_IN = (".py", ".rs", ".toml", ".ini", ".cfg")
# Code that a file outside the tests takes from elsewhere, so that the size could miss it.
# For Rust, see _rust_includes. Python:
_FROM_TESTS = {
    ".py": re.compile(r"^\s*(?:from|import)\s+(?:tests|testing)\b|\bsys\s*\.\s*path\b"),
}
# A Rust comment, string or char literal, which _rust_includes leaves out.
_RUST_SKIP = re.compile(
    r'//[^\n]*|/\*|b?r(#*)"(?:.|\n)*?"\1|b?"(?:\\.|[^"\\])*"|'
    r"b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]{1,6}\}|.)|[^\\'\n])'",
    re.S,
)
_INCLUDE = re.compile(r"(?<![A-Za-z0-9_])include![(\[{]")
_PATH_IN_ATTRIBUTE = re.compile(r"(?<![A-Za-z0-9_])path=")
# A function that the test harness runs: #[test], #[tokio::test(...)], #[rstest] and so on.
_TEST_ATTRIBUTE = re.compile(r"#\s*\[\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*::\s*)*(?:test|rstest|test_case)\b")
_BUILD_SCRIPT = re.compile(r"(?:datafusion/[^/]+/)?build\.rs")
_TEST_FOLDER = re.compile(r"(?:^|[\"'/\\])(?:tests|testing)[/\\]")
# What the proof does not have: see repro/Dockerfile.
_NOT_IN_THE_PROOF = re.compile(
    r"^\s*(?:from\s+(?:bioframe|cooler|hypothesis)\b|import\s+[\w., ]*\b(?:bioframe|cooler|hypothesis)\b)"
    r"|\b(?:import_module|__import__)\s*\(\s*[\"'](?:bioframe|cooler|hypothesis)\b",
    re.M,
)
_PYTHON_TEST = re.compile(r"tests/(?:.+/)?test_[^/]+\.py")
_VERSION_LINE = {
    ".py": re.compile(r"^\s*__version__\s*[:=].*", re.M),
    "meta.yaml": re.compile(r"^\s*(?:version\s*:|\{%-?\s*set\s+version\b).*", re.M),
}

# The options of scripts/take_patch.sh.
_DIFF = (
    "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
    "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
)  # fmt: skip
_EMPTY = "0" * 40


def _invisible(text: str) -> Counter[str]:
    """Characters that change what a reviewer sees, without being seen: Trojan Source."""
    return Counter(
        c for c in text.removeprefix("\ufeff") if unicodedata.category(c) in ("Cf", "Zl", "Zp")
    )


class InvalidPatch(InvalidAnswer):
    """The patch was refused. The message never contains text of the patch."""


class TooLarge(InvalidPatch):
    """The patch is fine but above its size. `needs` is the size that it has."""

    def __init__(self, lines: int, reason: str = "") -> None:
        self.lines = lines
        self.needs = "M" if lines <= LIMITS["M"] else "L"
        super().__init__(reason or f"{lines} changed lines are too many for this size")


@dataclass(frozen=True)
class PatchFacts:
    repo: str
    tree: str  # git's id of all files with the patch: `git write-tree` must give the same later
    files: tuple[str, ...]
    new_files: frozenset[str]
    crates: frozenset[str]  # the folders in datafusion/ that change outside of their tests
    lines: int  # those that count for the size
    only_tests: bool


@dataclass(frozen=True)
class _Change:
    path: str
    old_mode: str
    new_mode: str
    old: bytes | None  # the content, None if there is no such file
    new: bytes | None

    @property
    def name(self) -> str:
        return self.path.rpartition("/")[2].lower()


class _Start:
    """The starting point. New objects go to a temporary folder, and the repo is not changed."""

    def __init__(self, tree: Path, work: Path) -> None:
        self._work = work
        self._env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(tree.resolve().parent),
        }
        if sys.platform == "linux":  # as in take_patch.sh
            self._env["PATH"] = "/usr/bin:/bin"
        ask = ("-C", tree, "rev-parse", "--path-format=absolute")
        self._dir = self._git(*ask, "--git-dir").decode().strip()
        objects = self._git(*ask, "--git-path", "objects").decode().strip()
        (work / "objects").mkdir()
        self._env |= {
            "GIT_DIR": self._dir,
            "GIT_OBJECT_DIRECTORY": str(work / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
        }

    def _git(self, *args: str | Path, stdin: bytes = b"") -> bytes:
        options = (
            "core.hooksPath=/dev/null", "core.fsmonitor=false", "core.attributesFile=/dev/null",
            "core.protectHFS=true", "core.protectNTFS=true", "core.quotePath=true",
            # Nothing here reads files of a work tree, but in case that changes.
            "filter.lfs.process=", "filter.lfs.clean=", "filter.lfs.smudge=", "filter.lfs.required=false",
        )  # fmt: skip
        command = ["git", *(x for o in options for x in ("-c", o)), *args]
        return subprocess.run(
            command, input=stdin, capture_output=True, check=True, env=self._env, cwd=self._work
        ).stdout

    def apply(self, patch: bytes) -> str:
        """The id of the tree with the patch."""
        self._env["GIT_INDEX_FILE"] = str(self._work / "index")
        self._git("read-tree", "HEAD")
        try:
            self._git("apply", "--cached", "--whitespace=nowarn", "-", stdin=patch)
        except subprocess.CalledProcessError:
            raise InvalidPatch("git cannot apply the patch to the starting point") from None
        return self._git("write-tree").decode().strip()

    def _diff(self, tree: str, *options: str) -> bytes:
        # With --attr-source, as in take_patch.sh, the attributes are those of the start.
        return self._git(
            "--attr-source=HEAD", "diff", "--no-ext-diff", "--no-textconv", *options, "HEAD", tree, "--"
        )

    def text(self, tree: str) -> bytes:
        return self._diff(tree, *_DIFF)

    def entries(self, tree: str) -> list[tuple[bytes, str, str, str, str]]:
        """Path, modes and ids of every file that differs."""
        fields = self._diff(tree, "--raw", "-z", "--no-abbrev", "--no-renames").split(b"\0")
        out = []
        for head, path in zip(fields[:-1:2], fields[1::2], strict=True):
            old_mode, new_mode, old, new, _ = head.decode().lstrip(":").split()
            out.append((path, old_mode, new_mode, old, new))
        return out

    def counts(self, tree: str) -> dict[str, int]:
        """Added and deleted lines of every file, 0 for one that git takes for binary."""
        out = {}
        for line in self._diff(tree, "--numstat", "-z", "--no-renames").split(b"\0")[:-1]:
            added, deleted, path = line.decode().split("\t")
            out[path] = 0 if added == "-" else int(added) + int(deleted)
        return out

    def names(self, tree: str) -> list[str]:
        return self._git("ls-tree", "-r", "-z", "--name-only", tree).decode("utf-8", "replace").split("\0")[:-1]

    def content(self, blob: str) -> bytes | None:
        return None if blob == _EMPTY else self._git("cat-file", "blob", blob)


def check_patch(
    repo: str, patch: Path, tree: Path, size: str, pins: frozenset[str] = frozenset()
) -> PatchFacts:
    """What the patch does, or InvalidPatch. TooLarge only if nothing else is wrong.

    `tree` is the starting point: the clean git folder of take_patch.sh, or a checkout
    whose HEAD is that commit. Never the folder in which Claude worked.

    `pins` are the commits and tags that a pin on formats or functions may move to: only
    ones that the pipeline has found itself. GitHub serves the commits of every fork under
    the address of our repo, so any other commit could be a stranger's code. For a tag,
    its commit must be there too, because the lockfile names it. Leave `pins` out for what
    take_patch.sh wrote: Claude moves no pins, and there is no lockfile in it.
    """
    if repo not in ISSUE_REPOS or size not in LIMITS:
        raise ValueError(f"repo must be one of {ISSUE_REPOS}, size one of {tuple(LIMITS)}")
    data = _read(patch)
    # Not in /tmp, where commands that Claude started can still write.
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as work:
        start = _Start(tree, Path(work))
        after = start.apply(data)
        changes = []
        for raw, old_mode, new_mode, old, new in start.entries(after):
            path = _check_path(raw)
            _check_modes(old_mode, new_mode)
            changes.append(
                _Change(path, old_mode, new_mode, start.content(old), start.content(new))
            )
        if not changes:
            raise InvalidPatch("the patch changes nothing")
        if start.text(after) != data:
            raise InvalidPatch("the patch does not have the form that take_patch.sh writes")
        added = _added_lines(data)
        for change in changes:
            _check_content(change, pins, added.get(change.path, []))
        _check_tokens(data)
        _check_case(start.names(after), {c.path for c in changes if c.old is None})
        tests, _ = parts(patch)
        if tests:
            start.apply(tests)  # as the proof does
        counts = start.counts(after)

    code = [c for c in changes if not _TEST.fullmatch(c.path)]
    # New test files do not count, unless the code names one: then it could be code.
    named = "\n".join(line for c in code for line in added.get(c.path, []))
    # A new Rust file in a test folder without a test in it could be code: it counts.
    counted = code + [
        c for c in changes
        if _TEST.fullmatch(c.path) and (
            c.old is not None
            or _named(c.path.rpartition("/")[2], named)
            or (c.name.endswith(".rs") and not _TEST_ATTRIBUTE.search(_text(c.new)))
        )
    ]  # fmt: skip
    lines = sum(counts[c.path] for c in counted if c.name not in _LOCKFILES) - _pin_lines(data)
    facts = PatchFacts(
        repo=repo,
        tree=after,
        files=tuple(c.path for c in changes),
        new_files=frozenset(c.path for c in changes if c.old is None),
        crates=frozenset(m[1] for c in code if (m := _CRATE.fullmatch(c.path))),
        lines=lines,
        only_tests=not code,
    )
    if lines > LIMITS[size]:
        raise TooLarge(lines)
    return facts


def parts(patch: Path) -> tuple[bytes, bytes]:
    """The patch in two: only the tests, and the rest.

    Tests are the files in tests/, testing/ and datafusion/<crate>/tests/, with their
    data. Tests inside src/ belong to the rest. For a patch that check_patch has accepted.
    """
    tests, rest = [], []
    for path, text in _sections(_read(patch)):
        (tests if _TEST.fullmatch(path) else rest).append(text)
    return b"".join(tests), b"".join(rest)


def _read(patch: Path) -> bytes:
    if patch.stat().st_size > MAX_PATCH:
        raise InvalidPatch(f"the patch is too large: over {MAX_PATCH} bytes")
    return patch.read_bytes()


def _sections(data: bytes) -> Iterator[tuple[str, bytes]]:
    """The path and the text of every file in the patch.

    Inside a hunk, every line starts with a space, "+", "-" or a backslash, and a line
    of a binary file has no space, so this header is always the start of a file.
    """
    texts = re.split(rb"^(?=diff --git )", data, flags=re.M)
    if texts.pop(0) or not texts:
        raise InvalidPatch("the patch does not start with a file")
    for text in texts:
        header = text.partition(b"\n")[0].decode("ascii", "replace")
        m = re.fullmatch(rf"diff --git a/({_NAME.pattern}) b/({_NAME.pattern})", header)
        if not m or m[1] != m[2]:
            raise InvalidPatch("the patch has a file with two names, or an unusual one")
        yield m[1], text


def _named(name: str, text: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", text) is not None


def _added_lines(data: bytes) -> dict[str, list[str]]:
    """The added lines of every file, for a patch in the form of take_patch.sh."""
    out = {}
    for path, text in _sections(data):
        _, _, hunks = text.partition(b"\n@@")
        out[path] = [
            line[1:].decode("utf-8", "replace") for line in hunks.split(b"\n") if line.startswith(b"+")
        ]
    return out


# `git merge` writes these, each with seven signs.
_MARK = re.compile(r"(?:<{7}|>{7}|\|{7})(?: |$)|={7}\r?$")
_PLAIN = re.compile(r"[^A-Za-z0-9._+/-]")


def conflict_name(repo: str, path: str) -> str:
    """A file with a conflict, as a set keeps it. The name is text of the repo: what is not in a
    usual name becomes a `?`, so that it means nothing in a prompt or a comment."""
    return f"{repo} {_PLAIN.sub('?', path)[:200]}"


def has_marks(content: bytes) -> bool:
    """Whether git has written a whole conflict into the text."""
    if _is_binary(content):
        return False
    found = {line[:7] for line in content.decode("utf-8", "replace").split("\n") if _MARK.match(line)}
    return {"<" * 7, "=" * 7, ">" * 7} <= found


def check_markers(repo: str, patch: bytes, conflicts: Sequence[str]) -> None:
    """Raises InvalidPatch if a file that had conflict marks, see `conflict_name`, still has one."""
    for path, lines in _added_lines(patch).items():
        if conflict_name(repo, path) in conflicts and any(_MARK.match(line) for line in lines):
            raise InvalidPatch(f"there are still conflict marks in {conflict_name(repo, path)}")


def _check_case(names: list[str], new: set[str]) -> None:
    """A new file or folder whose name differs from another only in case."""
    spelled: dict[str, set[str]] = {}
    for name in names:
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            spelled.setdefault(prefix.lower(), set()).add(prefix)
    for name in new:
        parts = name.split("/")
        if any(len(spelled["/".join(parts[:i]).lower()]) > 1 for i in range(1, len(parts) + 1)):
            raise InvalidPatch("a new name differs from another only in case")


def _check_path(raw: bytes) -> str:
    path = raw.decode("utf-8", "replace")
    for part in path.lower().split("/"):
        for name in PROTECTED:
            if fnmatchcase(part.rstrip("."), name.lower()):
                raise InvalidPatch(f"a fix may not touch {name}")
    if looks_like_token(path):
        raise InvalidPatch("the name of a file looks like a token")
    if not _NAME.fullmatch(path):
        raise InvalidPatch("the name of a file may only have letters, digits and . _ + -")
    return path


def _check_modes(old: str, new: str) -> None:
    if "160000" in (old, new):
        raise InvalidPatch("the patch has a submodule or a folder with its own .git")
    if new == "120000":
        raise InvalidPatch("the patch has a symbolic link")
    if new not in ("100644", "100755", "000000"):
        raise InvalidPatch("the patch has a file of an unknown kind")


def _is_binary(content: bytes) -> bool:
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return b"\0" in content


def _check_content(c: _Change, pins: frozenset[str], added: list[str]) -> None:
    is_test = bool(_TEST.fullmatch(c.path))
    if c.new is None and is_test:
        raise InvalidPatch("a fix may not delete a test or its data")
    if c.new is not None and _is_binary(c.new):
        if not is_test:
            raise InvalidPatch("a binary file may only be test data")
        if len(c.new) > MAX_BINARY:
            raise InvalidPatch(f"the patch has a binary file over {MAX_BINARY} bytes")
        if c.name.endswith(_CODE) and b"\0" in c.new:
            raise InvalidPatch("a file with code is binary, so nobody could review it")
        if looks_like_token(c.new.decode("latin-1")):
            raise InvalidPatch("a binary file contains something that looks like a token")
    elif c.new is not None and _invisible(_text(c.new)) - _invisible(_text(c.old)):
        raise InvalidPatch("the patch adds invisible characters, which a reviewer would not see")
    if _TEST_SETTINGS.fullmatch(c.name):
        raise InvalidPatch("a fix may not change the settings of the tests")
    if c.name.endswith(_SKIP_IN) and any(_SKIP.search(line) for line in added):
        raise InvalidPatch("a fix may not skip, ignore or leave out a test")
    if not is_test:
        _check_code_from_tests(c, added)
    if c.name == "cargo.toml":
        _check_cargo_toml(_toml(c.old), _toml(c.new), c.old is None, pins)
    elif c.name == "cargo.lock":
        _check_cargo_lock(_toml(c.old), _toml(c.new), pins)
    elif c.name in _LOCKFILES:
        raise InvalidPatch("a fix may not change which Python packages are used")
    elif c.name == "pyproject.toml":
        _check_pyproject(_toml(c.old), _toml(c.new), c.old is None)
    elif _DEPENDENCY_FILE.fullmatch(c.name):
        raise InvalidPatch("a fix may not change a dependency: that needs the maintainer")
    if c.old is None and _PYTHON_TEST.fullmatch(c.path) and _NOT_IN_THE_PROOF.search(_text(c.new)):
        raise InvalidPatch("a new Python test may not use bioframe, cooler or hypothesis")
    for ending, line in _VERSION_LINE.items():
        if c.name.endswith(ending) and c.old is not None:
            _same_version(line.findall(_text(c.old)), line.findall(_text(c.new)))


def _rust_tokens(text: str) -> str:
    """Rust code without comments and whitespace; strings and chars stay as empty quotes."""
    out, i = [], 0
    while i < len(text):
        m = _RUST_SKIP.match(text, i)
        if not m:
            out.append(text[i])
            i += 1
        elif m[0] == "/*":  # block comments nest
            depth, i = 1, i + 2
            while i < len(text) and depth:
                depth += {"/*": 1, "*/": -1}.get(text[i : i + 2], 0)
                i += 2 if text[i : i + 2] in ("/*", "*/") else 1
        else:
            out.append("" if m[0].startswith("/") else '""')
            i = m.end()
    return re.sub(r"\s+", "", "".join(out))


def _rust_includes(text: str) -> int:
    """The calls of include! and the path settings in attributes, which can bring in code."""
    code = _rust_tokens(text)
    count = len(_INCLUDE.findall(code))
    for m in re.finditer(r"#!?\[", code):
        depth, j = 1, m.end()
        while j < len(code) and depth:
            depth += {"[": 1, "]": -1}.get(code[j], 0)
            j += 1
        count += len(_PATH_IN_ATTRIBUTE.findall(code, m.end(), j))
    return count


def _check_code_from_tests(c: _Change, added: list[str]) -> None:
    """Code in a test folder does not count for the size, so the code may not use it.

    For Rust, the whole file is read, so that no comment or line break hides an include!
    or a #[path]. include_str! and include_bytes! take data, which the unit tests of
    formats read from testing/: they are allowed.
    """
    if c.name.endswith(".rs") and c.new is not None:
        if _rust_includes(_text(c.new)) > _rust_includes(_text(c.old)):
            raise InvalidPatch("code may not come from a test folder, an include! or a #[path]")
    pattern = next((p for ending, p in _FROM_TESTS.items() if c.name.endswith(ending)), None)
    found = pattern is not None and any(pattern.search(line) for line in added)
    if _BUILD_SCRIPT.fullmatch(c.path):
        found = found or any(_TEST_FOLDER.search(line) for line in added)
    if found:
        raise InvalidPatch("code may not come from a test folder, an include! or a #[path]")


def _check_tokens(data: bytes) -> None:
    """In the added lines. What is taken away or stays is public already."""
    added = b"\n".join(line[1:] for line in data.split(b"\n") if line.startswith(b"+"))
    if looks_like_token(added.decode("utf-8", "replace")):
        raise InvalidPatch("the patch adds something that looks like a token")


# --- versions, dependencies and pins ---


def _text(content: bytes | None) -> str:
    return (content or b"").decode("utf-8", "replace")


def _toml(content: bytes | None) -> dict[str, Any]:
    try:
        return tomllib.loads((content or b"").decode("utf-8"))
    except (ValueError, RecursionError):
        raise InvalidPatch("a manifest or lockfile is not valid TOML") from None


def _get(table: Any, *keys: str) -> Any:
    for key in keys:
        table = table.get(key) if isinstance(table, dict) else None
    return table


def _same_version(old: Any, new: Any) -> None:
    if old != new:
        raise InvalidPatch("a fix may not change a version number")


def _our_repo(spec: Any) -> str | None:
    git = spec.get("git") if isinstance(spec, dict) else None
    for repo in REPOS.values():
        if isinstance(git, str) and _git_url(repo).fullmatch(f'git = "{git}"'):
            return repo
    return None


def _cargo_dependencies(table: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[str, Any]]:
    """Every dependency, [patch] and [replace], at any depth: (where, what)."""
    if not isinstance(table, dict):
        return
    for key, value in table.items():
        if key in ("patch", "replace"):
            yield json.dumps([*path, key]), value
        elif key in _DEPENDENCIES and isinstance(value, dict):
            for name, spec in value.items():
                yield json.dumps([*path, key, name]), spec
        else:
            yield from _cargo_dependencies(value, (*path, key))


_PIN_KEYS = ("tag", "rev", "branch")


def _without_pins(value: Any) -> Any:
    if isinstance(value, dict):
        pins = _PIN_KEYS if _our_repo(value) else ()
        return {k: _without_pins(v) for k, v in value.items() if k not in pins}
    if isinstance(value, list):
        return [_without_pins(v) for v in value]
    return value


def _check_cargo_toml(old: dict, new: dict, is_new: bool, pins: frozenset[str]) -> None:
    """Nothing may change, except that a pin moves to one that is known.

    A bug fix needs no other change, and many would matter: a dependency, a version, or
    targets and features that leave out old tests.
    """
    if is_new or _without_pins(old) != _without_pins(new):
        raise InvalidPatch(
            "a fix may not change a Cargo.toml, other than a pin: no dependency, version, target "
            "or feature. That needs the maintainer"
        )
    before, after = dict(_cargo_dependencies(old)), dict(_cargo_dependencies(new))
    # The pins of a repo that are in the manifest already, and those that the pipeline named.
    known = {(_our_repo(spec), str(spec[k])) for spec in before.values() for k in _PIN_KEYS
             if _our_repo(spec) and k in spec}  # fmt: skip
    for key, spec in after.items():
        if spec == before[key]:
            continue
        repo = _our_repo(spec)
        unpinned = [{k: v for k, v in x.items() if k not in _PIN_KEYS} for x in (spec, before[key])
                    if isinstance(x, dict)]  # fmt: skip
        if not repo or len(unpinned) != 2 or unpinned[0] != unpinned[1]:
            raise InvalidPatch("a fix may not change a dependency: that needs the maintainer")
        pin = [(k, str(spec[k])) for k in _PIN_KEYS if k in spec]
        named = len(pin) == 1 and pin[0][0] in ("tag", "rev") and pin[0][1] in pins
        if len(pin) != 1 or not ((repo, pin[0][1]) in known or named):
            raise InvalidPatch("a pin moves to a version that the pipeline did not name")


def _locked(lock: dict) -> set[tuple[str, str | None]]:
    packages = lock.get("package")
    if not isinstance(packages, list):
        return set()
    return {(str(_get(p, "name")), _get(p, "source") and str(_get(p, "source"))) for p in packages}


def _check_cargo_lock(old: dict, new: dict, pins: frozenset[str]) -> None:
    before, after = _locked(old), _locked(new)
    known = {source for _, source in before} | {_CRATES_IO, None}
    for pin in pins:
        for repo in REPOS.values():
            url = f"git+https://github.com/biodatageeks/{repo}.git"
            known |= {f"{url}?{kind}={pin}#{commit}" for kind in ("tag", "rev") for commit in pins}
    if not {source for _, source in after} <= known:
        raise InvalidPatch("Cargo.lock has a package from a new source")
    local = {name for name, source in before if source is None}
    if {name for name, source in after if source is None} & {name for name, _ in before} - local:
        raise InvalidPatch("Cargo.lock was left from a build with a local folder")


def _check_pyproject(old: dict, new: dict, is_new: bool) -> None:
    for keys in _PYPROJECT_DEPENDENCIES:
        if _get(old, *keys) != _get(new, *keys):
            raise InvalidPatch("a fix may not change a dependency or the build: that needs the maintainer")
    if _get(old, "tool", "pytest") != _get(new, "tool", "pytest"):
        raise InvalidPatch("a fix may not change the settings of the tests")
    if not is_new:
        _same_version(_get(old, "project", "version"), _get(new, "project", "version"))


def _pin_lines(data: bytes) -> int:
    """The changed lines of every Cargo.toml in which only the pin is another one."""
    ours = [_git_url(repo) for repo in REPOS.values()]
    total = 0
    for path, text in _sections(data):
        if path.rpartition("/")[2] != "Cargo.toml" or _TEST.fullmatch(path):
            continue
        found = {"-": Counter(), "+": Counter()}
        _, _, hunks = text.decode("utf-8", "replace").partition("\n@@")
        for line in hunks.split("\n"):
            if line[:1] in found and any(url.search(line) for url in ours):
                found[line[0]][_PIN.sub("pin", line[1:])] += 1
        total += 2 * (found["-"] & found["+"]).total()
    return total
