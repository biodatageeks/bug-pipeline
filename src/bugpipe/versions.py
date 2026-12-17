"""The versions that a triage tests: the file versions.json.

scripts/triage_versions.py writes it and runs without the package, so this module
needs nothing but the standard library.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path

REPOS = {
    "polars-bio": "polars-bio",
    "formats": "datafusion-bio-formats",
    "functions": "datafusion-bio-functions",
}
COMMIT = re.compile(r"[0-9a-f]{40}")
TAG = re.compile(r"v?[0-9][0-9A-Za-z.]{0,38}")  # also the number of a release

# For each target the tag or commit of each repo. None if there is nothing to test.
Versions = Mapping[str, Mapping[str, str] | None]


class InvalidVersions(ValueError):
    """The file was refused. The message never contains a value from it."""


def parse(text: str) -> Versions:
    try:
        found = json.loads(text)
    except (ValueError, RecursionError):
        raise InvalidVersions("versions.json is not valid JSON") from None
    check(found)
    return found


def check(found: object) -> None:
    """Refuse anything that versions.json may not hold.

    The values become arguments of git and pip, and a part of the comment.
    """
    if not isinstance(found, dict) or set(found) != {"release", "master", "upstream"}:
        raise InvalidVersions("versions.json does not have the three targets")
    for target, versions in found.items():
        if target == "upstream" and versions is None:
            continue
        if not isinstance(versions, dict) or not versions or not set(versions) <= set(REPOS):
            raise InvalidVersions("a target does not name the repos")
        if target != "release" and set(versions) != set(REPOS):
            raise InvalidVersions("a target does not name all three repos")
        if not all(is_version(v) for v in versions.values()):
            raise InvalidVersions("a version has an unexpected shape")


def is_version(value: object) -> bool:
    return isinstance(value, str) and bool(COMMIT.fullmatch(value) or TAG.fullmatch(value))


def load(file: Path, issue_repo: str) -> Versions:
    """The versions for an issue in this repo, from a file that another job has passed on."""
    try:
        text = file.read_bytes().decode()
    except (OSError, UnicodeDecodeError):
        raise InvalidVersions("there is no readable versions.json") from None
    found = parse(text)
    if issue_repo not in found["release"]:
        raise InvalidVersions("the release in versions.json is of another repo")
    return found


def short(version: str) -> str:
    return version[:7] if COMMIT.fullmatch(version) else version
