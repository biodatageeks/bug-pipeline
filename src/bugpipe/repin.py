"""Move the datafusion-bio-formats / -functions pins in polars-bio's Cargo.toml.

Command line, used by the wheels workflow:

    python -m bugpipe.repin Cargo.toml --formats <sha|tag> --functions <sha|tag>
    python -m bugpipe.repin Cargo.toml --show
"""

import argparse
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path

REPOS = {
    "formats": "datafusion-bio-formats",
    "functions": "datafusion-bio-functions",
}

_COMMIT = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"v[0-9][A-Za-z0-9._+-]*")
_RELEASE = re.compile(r"v[0-9]+(?:\.[0-9]+)*")
# The pin of a dependency: tag = "...", rev = "..." or branch = "...".
_PIN = re.compile(r"""\b(tag|rev|branch)(\s*=\s*)(["'])([^"'\n]*)\3""")


def _git_url(repo: str) -> re.Pattern[str]:
    return re.compile(
        r"""\bgit\s*=\s*["']https://github\.com/biodatageeks/"""
        + re.escape(repo)
        + r"""(?:\.git)?/?["']"""
    )


def _check(name: str, value: str) -> None:
    if not (_COMMIT.fullmatch(value) or _TAG.fullmatch(value)):
        raise ValueError(
            f"{name}: expected a 40-character lowercase commit or a tag like "
            f"v1.17.1, got {value!r}"
        )


def _dependency_lines(cargo_toml: str, repo: str) -> list[int]:
    """Indexes of the lines that depend on `repo`; commented lines do not count."""
    url = _git_url(repo)
    return [
        i
        for i, line in enumerate(cargo_toml.splitlines(keepends=True))
        if not line.lstrip().startswith("#") and url.search(line)
    ]


def repin(cargo_toml: str, formats: str | None, functions: str | None) -> str:
    """Return cargo_toml with every pin of the given repos set to the new value.

    None leaves that repo alone. Only lines that name the repo's git URL are
    edited, so comments, order and other options on the line stay as they are.
    """
    wanted = {"formats": formats, "functions": functions}
    for name, value in wanted.items():
        if value is not None:
            _check(name, value)

    lines = cargo_toml.splitlines(keepends=True)
    for name, value in wanted.items():
        if value is None:
            continue
        indexes = _dependency_lines(cargo_toml, REPOS[name])
        if not indexes:
            raise ValueError(f"no dependency on {REPOS[name]} found ({name})")
        key = "rev" if _COMMIT.fullmatch(value) else "tag"
        for i in indexes:
            new, count = _PIN.subn(
                lambda m: f"{key}{m.group(2)}{m.group(3)}{value}{m.group(3)}",
                lines[i],
                count=1,
            )
            if not count:
                raise ValueError(f"line has no tag, rev or branch: {lines[i]!r}")
            lines[i] = new
    return "".join(lines)


def _pin_of(manifests: Iterable[str], name: str) -> str | None:
    """The one pin of a repo in all the files, or None if no file uses it."""
    found = set()
    for text in manifests:
        lines = text.splitlines()
        for i in _dependency_lines(text, REPOS[name]):
            m = _PIN.search(lines[i])
            if not m or m.group(1) == "branch":
                raise ValueError(f"{name}: no tag or rev on line {lines[i]!r}")
            found.add(m.group(4))
    if not found:
        return None
    if len(found) != 1:
        raise ValueError(f"{name}: expected exactly one pin, found {sorted(found)}")
    (value,) = found
    _check(name, value)
    return value


def pins(cargo_toml: str) -> dict[str, str]:
    """The pin of each repo: one commit or tag, the same on every line.

    Raises ValueError when a repo has no pin, a branch, or different pins, so
    that the result can always be written to commits.json as is.
    """
    out = set_pins([cargo_toml])
    for name in REPOS:
        if name not in out:
            raise ValueError(f"{name}: expected exactly one pin, found none")
    return out


def set_pins(manifests: Iterable[str]) -> dict[str, str]:
    """Like `pins`, over several files. A repo that none of them uses is left out."""
    texts = list(manifests)
    return {name: value for name in REPOS if (value := _pin_of(texts, name)) is not None}


def newer_tag(a: str, b: str) -> str:
    """The newer of two release tags, by their numbers: v1.17.10 is newer than v1.17.9.

    Raises ValueError for anything else, like a commit or a tag before a release.
    """

    def numbers(tag: str) -> list[int]:
        if not _RELEASE.fullmatch(tag):
            raise ValueError(f"expected a release tag like v1.17.1, got {tag!r}")
        return [int(n) for n in tag[1:].split(".")]

    return b if numbers(b) > numbers(a) else a


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bugpipe.repin")
    parser.add_argument("cargo_toml", type=Path)
    parser.add_argument("--formats")
    parser.add_argument("--functions")
    parser.add_argument(
        "--show", action="store_true", help="print the current pins as JSON"
    )
    args = parser.parse_args(argv)
    text = args.cargo_toml.read_bytes().decode()  # the line ends stay as they are
    if args.show:
        print(json.dumps(pins(text)))
        return 0
    args.cargo_toml.write_bytes(repin(text, args.formats, args.functions).encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
