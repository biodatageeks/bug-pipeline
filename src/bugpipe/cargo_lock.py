"""What a Cargo.lock must hold to be pushed without a review, next to `check_lock` of pulls.py.

Only a landing uses this: there the lockfile comes from a job that ran cargo and is not
trusted, and nobody looks at the result. So each rule is checked without that job and
without cargo, against master's lockfile and the index of crates.io.
"""

import http.client
import json
import re
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from bugpipe.repin import REPOS

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
# The lines of a crate in the index, one a version, or None if there is no such crate.
Index = Callable[[str], "str | None"]

_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ID = r"[0-9A-Za-z.-]+"
_VERSION = re.compile(rf"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-({_ID}))?(?:\+({_ID}))?", re.ASCII)
_DEPENDENCY = re.compile(r"(?P<name>\S+)(?: (?P<version>\S+))?(?: \((?P<source>\S+)\))?")
_KEYS = ("name", "version", "source", "checksum")
_PINNED = tuple(f"git+https://github.com/biodatageeks/{repo}.git?" for repo in REPOS.values())
_GIT_COMMIT = re.compile(r"git\+[^#]*#([0-9a-f]{40})")

_MOST = 50_000_000  # bytes of an answer of the index; the longest ones have a few million

Package = Mapping[str, Any]


class BadLock(Exception):
    """The lockfile was refused. The message has no text of it but names of crates in a plain form."""


class NoIndex(OSError):
    """The index of crates.io gave no answer. Another try may get one."""


def _ids(text: str | None) -> list[tuple[int, int, str]]:
    return [(0, int(x), x) if x.isdecimal() else (1, 0, x) for x in text.split(".")] if text else []


def _order(version: str) -> tuple[Any, ...]:
    """The key by which cargo sorts versions, as semver does, with the build at the end."""
    m = _VERSION.fullmatch(version)
    if not m:
        raise BadLock("Cargo.lock has a version of an unknown form")
    return (int(m[1]), int(m[2]), int(m[3])), m[4] is None, _ids(m[4]), _ids(m[5])


def _range(version: str) -> tuple[int, ...]:
    """Versions with the same one replace each other in cargo: 1.x, 0.3.x, 0.0.7."""
    major, minor, patch = _order(version)[0]
    if major:
        return (major,)
    return (0, minor) if minor else (0, 0, patch)


def _packages(lock: Mapping[str, Any]) -> list[Package]:
    found = lock.get("package")
    if set(lock) != {"version", "package"} or type(lock["version"]) is not int or not isinstance(found, list):
        raise BadLock("Cargo.lock has more than a version and packages")
    for p in found:
        if not isinstance(p, dict) or not {"name", "version"} <= set(p) <= {*_KEYS, "dependencies"}:
            raise BadLock("Cargo.lock has a package with unknown keys")
        deps = p.get("dependencies", [])
        if not all(isinstance(p[k], str) for k in _KEYS if k in p) or not isinstance(deps, list):
            raise BadLock("Cargo.lock has a package of an unknown form")
    return found


def _written(p: Package) -> str:
    """The source as cargo writes it in `dependencies`: without the commit of a git source."""
    return p.get("source", "").partition("#")[0]


def _links(packages: list[Package]) -> list[list[int]]:
    """For each package the places of those in its `dependencies`."""
    by_name: dict[str, list[int]] = {}
    for i, p in enumerate(packages):
        by_name.setdefault(p["name"], []).append(i)
    links = []
    for p in packages:
        mine = []
        for d in p.get("dependencies", []):
            m = _DEPENDENCY.fullmatch(d) if isinstance(d, str) else None
            found = [
                i for i in by_name.get(m["name"], [])
                if m["version"] in (None, packages[i]["version"]) and m["source"] in (None, _written(packages[i]))
            ] if m else []  # fmt: skip
            if len(found) != 1:
                raise BadLock("Cargo.lock has a dependency that is not exactly one of its packages")
            mine += found
        links.append(mine)
    return links


def render(lock: Mapping[str, Any], header: str) -> str:
    """The lockfile as cargo writes it: sorted, and each dependency as short as it can be."""
    packages = _packages(lock)
    versions: dict[str, list[str]] = {}
    for p in packages:
        versions.setdefault(p["name"], []).append(p["version"])

    def short(p: Package) -> tuple[str, str, str]:
        same = versions[p["name"]]
        if same.count(p["version"]) > 1:
            return p["name"], p["version"], _written(p)
        return p["name"], p["version"] if len(set(same)) > 1 else "", ""

    blocks = []
    for p, links in zip(packages, _links(packages), strict=True):
        lines = ["[[package]]", *(f'{k} = "{p[k]}"' for k in _KEYS if k in p)]
        if links:
            deps = sorted({short(packages[i]) for i in links})
            written = (n + (f" {v}" if v else "") + (f" ({s})" if s else "") for n, v, s in deps)
            lines += ["dependencies = [", *(f' "{d}",' for d in written), "]"]
        blocks.append(((p["name"], _order(p["version"]), p.get("source", "")), "\n".join(lines) + "\n"))
    if len({key[0] + "\0" + p["version"] + "\0" + key[2] for (key, _), p in zip(blocks, packages, strict=True)}) < len(blocks):
        raise BadLock("Cargo.lock has a package twice")
    return f"{header}version = {lock['version']}\n\n" + "\n".join(text for _, text in sorted(blocks))


def header_of(text: str) -> str:
    """The comments at the top, which cargo writes and keeps."""
    return re.match(r"(?:#[^\r\n]*\n)*", text)[0]  # type: ignore[index]


def _parse(text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except ValueError:
        raise BadLock("Cargo.lock is not valid TOML") from None


def check_form(old: str, new: str) -> None:
    """Whether `new` is what cargo writes for its packages, under the comments of master's `old`,
    and moves no dependency from git other than the pinned repos. Raises BadLock."""
    before, after = _parse(old), _parse(new)
    if render(after, header_of(old)) != new:
        raise BadLock("Cargo.lock is not in the form that cargo writes")
    _check_git(_packages(before), _packages(after))


def check_crates(old: str, new: str, index: Index) -> None:
    """Whether the crates of `new` may follow those of master's `old`. Raises BadLock, or
    NoIndex if the index gave no answer, which says nothing about the lockfile.

    That the crates of the pinned repos come from their tags, and that nothing else changes
    than what they use, is for `check_lock`. Here:
    - a crate that master has in the same version keeps its source and checksum;
    - no crate goes to a lower version in its compatible range (1.x, 0.3.x, 0.0.7);
    - any other version of a crate is in the index of crates.io, with that checksum, not yanked;
    - the workspace uses each package, directly or not.
    """
    olds, news = _packages(_parse(old)), _packages(_parse(new))
    known: dict[tuple[str, str], list[Package]] = {}
    for p in olds:
        known.setdefault((p["name"], p["version"]), []).append(p)
    left = {(p["name"], p["version"], p.get("source")) for p in news}
    added = []
    for p in news:
        if p.get("source") != CRATES_IO:
            continue
        if same := known.get((p["name"], p["version"])):
            if not any(p["source"] == q.get("source") and p.get("checksum") == q.get("checksum") for q in same):
                raise BadLock("Cargo.lock has another source or checksum for a version that master has")
            continue
        for q in olds:
            # One from git counts only if it is gone: a fork may be there next to the crate.
            replaced = q.get("source") == CRATES_IO or (q["name"], q["version"], q.get("source")) not in left
            if q["name"] == p["name"] and replaced and _range(q["version"]) == _range(p["version"]):
                if _order(p["version"]) < _order(q["version"]):
                    raise BadLock("Cargo.lock has a lower version of a crate than master")
        added.append(p)
    _check_used(news)
    for name in sorted({p["name"] for p in added}):
        versions = _versions(index(name))
        for p in added:
            if p["name"] == name and versions.get(p["version"]) != (p.get("checksum"), False):
                raise BadLock("Cargo.lock has a version that is not in the index of crates.io, or is yanked, or has another checksum")


def moved_crates(old: str, new: str) -> list[tuple[str, list[str], list[str]]]:
    """The crates from crates.io of which `new` has a version that `old` has not: the name, the
    versions before (none for a new crate) and the new versions. Both lockfiles passed the checks."""

    def versions(lock: str) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for p in _packages(_parse(lock)):
            if p.get("source") == CRATES_IO:
                found.setdefault(p["name"], set()).add(p["version"])
        return found

    olds, news = versions(old), versions(new)
    return [
        (name, sorted(olds.get(name, ()), key=_order), sorted(added, key=_order))
        for name, there in sorted(news.items()) if (added := there - olds.get(name, set()))
    ]  # fmt: skip


def _check_git(olds: list[Package], news: list[Package]) -> None:
    """Names a dependency from git that moves: a person has to update the lockfile then."""
    kept = {(p["name"], p["version"], p.get("source")) for p in olds}
    for p in news:
        m = _GIT_COMMIT.fullmatch(p.get("source", ""))
        # What is in a pinned repo has to move, and check_lock knows where to.
        if not m or (p["name"], p["version"], p["source"]) in kept or p["source"].startswith(_PINNED):
            continue
        name = p["name"] if _NAME.fullmatch(p["name"]) else "of an odd name"
        earlier = {f[1] for q in olds if q["name"] == p["name"] and (f := _GIT_COMMIT.fullmatch(q.get("source", "")))}
        was = f"moves from {' and '.join(sorted(earlier))} to" if earlier else "is new, at"
        raise BadLock(f"the git dependency {name} {was} {m[1]}: a person has to update Cargo.lock")


def _check_used(packages: list[Package]) -> None:
    links = _links(packages)
    todo = [i for i, p in enumerate(packages) if "source" not in p]  # the workspace's own
    used: set[int] = set()
    while todo:
        if (i := todo.pop()) not in used:
            used.add(i)
            todo += links[i]
    if len(used) != len(packages):
        raise BadLock("Cargo.lock has a package that no package uses")


def _versions(lines: str | None) -> dict[str, tuple[str, bool]]:
    """Version -> checksum and whether it is yanked, from the lines of the index."""
    if lines is None:
        return {}
    try:
        found = {e["vers"]: (e["cksum"], e["yanked"]) for e in map(json.loads, lines.splitlines())}
    except (ValueError, KeyError, TypeError):
        found = {}
    if not found:
        raise NoIndex("the index of crates.io gave an answer of an unknown form")
    return found


def crates_index(name: str) -> str | None:
    """Ask the index, up to three times. It takes no login and gets nothing but the name."""
    if not _NAME.fullmatch(name):
        raise BadLock("Cargo.lock has a crate with a name that crates.io does not allow")
    low = name.lower()
    folder = {1: "1", 2: "2", 3: f"3/{low[0]}"}.get(len(low), f"{low[:2]}/{low[2:4]}")
    request = urllib.request.Request(f"https://index.crates.io/{folder}/{low}", headers={"User-Agent": "cargo-lock-check"})
    for wait in (2, 10, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                data = answer.read(_MOST + 1)
            if len(data) > _MOST:
                break
            return data.decode()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410, 451):  # as cargo reads them: there is no such crate
                return None
        except (OSError, http.client.HTTPException, UnicodeDecodeError):
            pass
        if wait:
            time.sleep(wait)
    raise NoIndex("the index of crates.io gave no answer")
