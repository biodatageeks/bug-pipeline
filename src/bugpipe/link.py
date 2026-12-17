"""Build with changed sources of formats and functions, before a commit has them.

Command line, used by scripts/fix_sources.sh:

    python3 -m bugpipe.link <checkout>/Cargo.toml <formats|functions>...

The changed sources must be in <checkout>/.bug-pipeline/<repo>. Adds them as [patch]
to Cargo.toml: Cargo then takes these crates from there, wherever a crate in the build
depends on the repo and whatever commit or tag is pinned. Which of them the build does not
use is seen only by Cargo, so the fetch step in repro/common.sh takes those out again.
"""

import argparse
import re
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path

from bugpipe.repin import REPOS

FOLDER = ".bug-pipeline"
_URL = "https://github.com/biodatageeks/{}.git"
_CRATE = {
    "formats": re.compile(r"datafusion-bio-format-[a-z0-9-]+"),
    "functions": re.compile(r"datafusion-bio-function-[a-z0-9-]+"),
}


def crates(source: Path) -> dict[str, str]:
    """The crates of formats or functions: name -> folder in the source."""
    found = {}
    for file in sorted(source.glob("datafusion/*/Cargo.toml")):
        name = tomllib.loads(file.read_text(encoding="utf-8")).get("package", {}).get("name")
        found[str(name)] = file.parent.relative_to(source).as_posix()
    return found


def _same_repo(url: str, repo: str) -> bool:
    """Cargo does not see a difference between these either."""
    return url.lower().rstrip("/").removesuffix(".git") == _URL.format(repo).removesuffix(".git")


def _exclude(cargo_toml: str) -> str:
    """Keep the sources out of the workspace of the checkout, because they have their own."""
    before = tomllib.loads(cargo_toml)
    if "workspace" not in before:
        return cargo_toml
    if "exclude" in before["workspace"]:
        pattern, new = r"^(exclude[ \t]*=[ \t]*\[)", rf'\1"{FOLDER}", '
    else:
        pattern, new = r"^([ \t]*\[workspace\][^\n]*\n)", rf'\1exclude = ["{FOLDER}"]\n'
    text = re.sub(pattern, new, cargo_toml, count=1, flags=re.M)
    wanted = [FOLDER, *before["workspace"].get("exclude", [])]
    before["workspace"]["exclude"] = wanted
    # Also finds a list of that name in another table.
    if tomllib.loads(text) != before:
        raise ValueError("the sources could not be kept out of the [workspace]")
    return text


def link(cargo_toml: str, sources: Mapping[str, Mapping[str, str]]) -> str:
    """Return cargo_toml with a [patch] per repo: repo -> name of a crate -> its path."""
    there = tomllib.loads(cargo_toml).get("patch", {})
    added = {}
    text = _exclude(cargo_toml).rstrip("\n") + "\n"
    for name, paths in sources.items():
        if name not in REPOS:
            raise ValueError(f"unknown repo {name!r}")
        if any(_same_repo(url, REPOS[name]) for url in there):
            raise ValueError(f"{name}: Cargo.toml already has a [patch] for it")
        if not paths:
            raise ValueError(f"{name}: there are no crates")
        url = _URL.format(REPOS[name])
        text += f'\n[patch."{url}"]\n'
        for crate, path in paths.items():
            if not _CRATE[name].fullmatch(crate) or not re.fullmatch(r"[A-Za-z0-9._/-]+", path):
                raise ValueError(f"{name}: unexpected name or folder of a crate: {crate!r}")
            text += f'{crate} = {{ path = "{path}" }}\n'
        added[url] = {crate: {"path": path} for crate, path in paths.items()}
    if tomllib.loads(text).get("patch", {}) != there | added:
        raise ValueError("the [patch] could not be added")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m bugpipe.link")
    parser.add_argument("cargo_toml", type=Path)
    parser.add_argument("repos", nargs="+", choices=sorted(REPOS))
    args = parser.parse_args(argv)
    if args.cargo_toml.is_symlink():
        raise ValueError("Cargo.toml is a symbolic link")
    sources = {}
    for repo in args.repos:
        folder = f"{FOLDER}/{repo}"
        found = crates(args.cargo_toml.parent / folder)
        sources[repo] = {name: f"{folder}/{path}" for name, path in found.items()}
    text = args.cargo_toml.read_text(encoding="utf-8")
    args.cargo_toml.write_text(link(text, sources), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
