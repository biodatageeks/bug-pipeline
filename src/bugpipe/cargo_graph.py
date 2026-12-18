"""Check that the dependency graph of a build contains the formats and functions
code that commits.json claims.

Input is the output of `cargo tree` for the build as it is made (same features,
same target, lockfile already updated):

    cargo tree --locked --target x86_64-unknown-linux-gnu -e normal,build \\
        --prefix none --format '{p}' > tree.txt
    python -m bugpipe.cargo_graph tree.txt --formats <sha|tag> --functions <sha|tag>

Exit status 1, with the problems on stderr, when a datafusion-bio-format-* or
datafusion-bio-function-* crate comes from more than one source, from a source
other than its repo, or from another commit or tag than the one given. If the folder
of a source (an absolute path) is given instead, all its crates must come from there.
"""

import argparse
import re
import sys
import tomllib
from pathlib import Path

from bugpipe.repin import REPOS, _check

URL = "https://github.com/biodatageeks/{}.git"
# name v1.2.3 (source) [(*)] [(proc-macro)]; --prefix none puts nothing in front.
_LINE = re.compile(r"^(?P<name>[A-Za-z0-9_-]+) v(?P<version>\S+)(?: \((?P<source>[^)]*)\))?")
_GIT = re.compile(r"^(?P<url>[^?#]+)\?(?P<kind>tag|rev|branch)=(?P<ref>[^#]+)#(?P<sha>[0-9a-f]+)$")
_CRATE_PREFIX = {
    "formats": "datafusion-bio-format-",
    "functions": "datafusion-bio-function-",
}


def _owner(name: str, source: str | None) -> str | None:
    """'formats' or 'functions' when the package belongs to that repo's family."""
    for key, repo in REPOS.items():
        if name.startswith(_CRATE_PREFIX[key]):
            return key
        if source and source.startswith(URL.format(repo) + "?"):
            return key
    return None


def check_graph(tree: str, formats: str, functions: str) -> list[str]:
    """Problems found in the `cargo tree` output; an empty list means all is well."""
    wanted = {"formats": formats, "functions": functions}
    for key, value in wanted.items():
        if not value.startswith("/"):
            _check(key, value)

    # package name -> set of (version, source); repo key -> set of (kind, ref, sha)
    sources: dict[str, set[tuple[str, str | None]]] = {}
    refs: dict[str, set[tuple[str, str, str]]] = {key: set() for key in REPOS}
    problems: list[str] = []
    for line in tree.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        name, source = m["name"], m["source"]
        key = _owner(name, source)
        if key is None:
            continue
        sources.setdefault(name, set()).add((m["version"], source))
        git = _GIT.match(source or "")
        if wanted[key].startswith("/"):
            if (source or "").startswith(wanted[key] + "/"):
                refs[key].add(("path", wanted[key], ""))
            else:
                problems.append(f"{name} comes from {source or 'a registry'}, not from {wanted[key]}")
        elif git and git["url"] == URL.format(REPOS[key]):
            refs[key].add((git["kind"], git["ref"], git["sha"]))
        elif name.startswith(_CRATE_PREFIX[key]):
            problems.append(
                f"{name} v{m['version']} comes from {source or 'a registry'}, "
                f"not from {URL.format(REPOS[key])}"
            )

    for name, found in sorted(sources.items()):
        if len(found) > 1:
            listing = "; ".join(f"v{v} ({s})" for v, s in sorted(found, key=str))
            problems.append(f"{name} is built from more than one source: {listing}")

    for key, value in wanted.items():
        found_refs = refs[key]
        if not found_refs:
            problems.append(f"{key}: no crate of {REPOS[key]} in the graph")
            continue
        if len(found_refs) > 1:
            problems.append(f"{key}: more than one pin in the graph: {sorted(found_refs)}")
        for kind, ref, sha in sorted(found_refs):
            if kind == "path":
                ok = ref == value
            elif re.fullmatch(r"[0-9a-f]{40}", value):
                # cargo tree prints only the first 8 hex digits of the commit
                ok = value.startswith(sha)
            else:
                ok = kind == "tag" and ref == value
            if not ok:
                problems.append(
                    f"{key}: the graph has {kind} {ref} ({sha}), commits.json says {value}"
                )
    return problems


def used_crates(cargo_lock: str) -> frozenset[str]:
    """The crates of formats and functions in polars-bio's Cargo.lock, by the name of their folder.

    The lockfile names only what a build of polars-bio can contain, and reading it runs
    nothing. Take it from the starting point, not from the folder Claude worked in.
    """
    prefix = "datafusion-"
    names = {p["name"] for p in tomllib.loads(cargo_lock).get("package", [])}
    found = {n.removeprefix(prefix) for n in names if n.startswith(tuple(_CRATE_PREFIX.values()))}
    if not found:
        raise ValueError("the lockfile names no datafusion-bio crate")
    return frozenset(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bugpipe.cargo_graph")
    parser.add_argument("tree", type=Path, help="output of cargo tree")
    parser.add_argument("--formats", required=True)
    parser.add_argument("--functions", required=True)
    args = parser.parse_args(argv)
    problems = check_graph(args.tree.read_text(), args.formats, args.functions)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
