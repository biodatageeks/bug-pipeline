"""Move the datafusion-bio-formats / -functions pins in polars-bio's Cargo.toml.

Command line, used by the wheels workflow:

    python -m bugpipe.repin Cargo.toml --formats <sha|tag> --functions <sha|tag>
    python -m bugpipe.repin Cargo.toml --show
"""

import argparse
import json
import re
import sys
from pathlib import Path

REPOS = {
    "formats": "datafusion-bio-formats",
    "functions": "datafusion-bio-functions",
}

_COMMIT = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"v[0-9][A-Za-z0-9._+-]*")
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


def pins(cargo_toml: str) -> dict[str, str]:
    """The pin of each repo: one commit or tag, the same on every line.

    Raises ValueError when a repo has no pin, a branch, or different pins, so
    that the result can always be written to commits.json as is.
    """
    lines = cargo_toml.splitlines()
    out = {}
    for name, repo in REPOS.items():
        found = set()
        for i in _dependency_lines(cargo_toml, repo):
            m = _PIN.search(lines[i])
            if not m or m.group(1) == "branch":
                raise ValueError(f"{name}: no tag or rev on line {lines[i]!r}")
            found.add(m.group(4))
        if len(found) != 1:
            raise ValueError(
                f"{name}: expected exactly one pin, found {sorted(found) or 'none'}"
            )
        (value,) = found
        _check(name, value)
        out[name] = value
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bugpipe.repin")
    parser.add_argument("cargo_toml", type=Path)
    parser.add_argument("--formats")
    parser.add_argument("--functions")
    parser.add_argument(
        "--show", action="store_true", help="print the current pins as JSON"
    )
    args = parser.parse_args(argv)
    text = args.cargo_toml.read_text()
    if args.show:
        print(json.dumps(pins(text)))
        return 0
    args.cargo_toml.write_text(repin(text, args.formats, args.functions))
    return 0


if __name__ == "__main__":
    sys.exit(main())
