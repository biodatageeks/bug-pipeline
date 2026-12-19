"""The merge of a PR with master, as git objects only: no work tree, no hook, no driver.

Both jobs of a landing use it, so that they mean the same merge: the one that runs cargo
(scripts/land_merge.sh, through the command line) and the one with the key, which computes it
again (`push_landing` in pulls.py). It needs nothing but Python and git.

    python3 -m bugpipe.merge_tree <git folder> <head> <master> <conflicts.txt>

prints the tree of the merge, in which every Cargo.toml and the Cargo.lock are master's, and
writes the other files with a conflict to conflicts.txt, one a line. Both commits must be in
the folder, with their history.
"""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Runs git with the arguments, as `_Git._git` in pulls.py: also takes `stdin`, `env`, `check`.
Run = Callable[..., subprocess.CompletedProcess[bytes]]

# GIT_ATTR_SOURCE is in git since 2.41, and `merge-tree --write-tree` since 2.38.
_MIN_GIT = (2, 41)
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Attributes of the repo or the machine would choose how files are merged: `merge=union` hides
# a conflict. So they are read from an empty tree.
_NO_ATTRIBUTES = {"GIT_ATTR_SOURCE": _EMPTY_TREE, "GIT_ATTR_NOSYSTEM": "1"}


class MergeError(Exception):
    """There is no merge. The message holds nothing that git or a file said."""


def is_manifest(path: str) -> bool:
    return path == "Cargo.toml" or path.endswith("/Cargo.toml")


def is_masters(path: str) -> bool:
    """Whether a landing takes the file from master: a manifest, or the lockfile."""
    return path == "Cargo.lock" or is_manifest(path)


def check_version(run: Run) -> None:
    m = re.match(rb"git version (\d+)\.(\d+)", run("--version").stdout)
    if not m or (int(m[1]), int(m[2])) < _MIN_GIT:
        raise MergeError("git is too old for the merge of a landing: it needs 2.41 or newer")


def merge(run: Run, head: str, master: str) -> tuple[str, list[str]]:
    """The tree of the merge, and the paths with a conflict, which have marks or one side in it."""
    tree, found = conflicts(run, head, master)
    return tree, sorted(found)


def conflicts(run: Run, head: str, master: str, base: str | None = None) -> tuple[str, dict[str, set[str]]]:
    """As `merge`, with the kinds of conflict of each path, in git's words. With `base`, that is
    the commit from which both sides started, whatever their history says."""
    check_version(run)
    args = (*((f"--merge-base={base}",) if base else ()), head, master)
    done = run("merge-tree", "--write-tree", "-z", "--name-only", *args, env=_NO_ATTRIBUTES, check=False)
    if done.returncode not in (0, 1):
        raise MergeError("git cannot merge the PR and master")
    tree, _, rest = done.stdout.decode("utf-8", "surrogateescape").partition("\0")
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise MergeError("git merge-tree gave no tree")
    if done.returncode == 0:
        return tree, {}
    # The files in conflict, an empty field, and the messages: the number of paths, the paths,
    # the kind and a text. Some conflicts (a renamed folder) are only among the messages.
    fields = rest.split("\0")
    try:
        end = fields.index("")
        paths: dict[str, set[str]] = {path: set() for path in fields[:end]}
        fields = fields[end + 1 :]
        while len(fields) > 1:
            n = int(fields[0])
            if fields[n + 1].startswith("CONFLICT"):
                for path in fields[1 : n + 1]:
                    paths.setdefault(path, set()).add(fields[n + 1])
            fields = fields[n + 3 :]
    except (ValueError, IndexError):
        raise MergeError("git merge-tree answered in an unknown form") from None
    if not paths:
        raise MergeError("git found a conflict and named no file")
    return tree, paths


def entries(run: Run, tree: str) -> dict[str, tuple[str, str]]:
    """Mode and id of every file of a commit or tree."""
    out = run("ls-tree", "-r", "-z", tree).stdout.decode("utf-8", "surrogateescape")
    found = {}
    for line in out.split("\0"):
        if line:
            what, _, path = line.partition("\t")
            mode, _, sha = what.split()
            found[path] = (mode, sha)
    return found


def with_masters(run: Run, tree: str, master: str) -> str:
    """The tree, but with the manifests and the lockfile of master, and no other ones."""
    ours, theirs = entries(run, tree), entries(run, master)
    lines = []
    for path in sorted(p for p in ours.keys() | theirs.keys() if is_masters(p)):
        mode, sha = theirs.get(path, ("0", "0" * 40))
        lines.append(f"{mode} {sha}\t{path}\0")
    run("read-tree", tree)
    run("update-index", "-z", "--index-info", stdin="".join(lines).encode("utf-8", "surrogateescape"))
    return run("write-tree").stdout.decode().strip()


def _printable(path: str) -> str:
    """One line, whatever the name of the file has in it."""
    return path if path.isprintable() else path.encode("unicode_escape", "surrogatepass").decode()


def main(argv: list[str] | None = None) -> int:
    folder, head, master, conflicts = sys.argv[1:] if argv is None else argv
    git_dir = Path(folder).resolve() / ".git"
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_DIR": str(git_dir), "GIT_INDEX_FILE": str(git_dir / "merge-index"),
    }  # fmt: skip

    def run(
        *args: str, stdin: bytes = b"", env: dict[str, str] | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        command = ["git", "-c", "core.attributesFile=/dev/null", *args]  # else those of the user count
        done = subprocess.run(command, input=stdin, capture_output=True, env=clean | (env or {}), cwd=folder)
        if check and done.returncode:
            raise MergeError(f"git {args[0]} failed")
        return done

    try:
        tree, paths = merge(run, head, master)
        others = [p for p in paths if not is_masters(p)]
        Path(conflicts).write_text("".join(f"{_printable(p)}\n" for p in others), encoding="utf-8")
        print(tree if others else with_masters(run, tree, master))
    except MergeError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
