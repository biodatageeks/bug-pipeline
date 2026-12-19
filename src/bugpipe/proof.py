"""The proof that a fix removes the reported bug: the file proof.json.

Command line, for a job that runs no code of a fix:

    python -m bugpipe.proof <plan.json> <runs> <proof.json>

plan.json is a list of `Planned`, one per check. Each has a folder in <runs> with what
repro/run.sh, run-rust.sh or run-tests.sh wrote. Writes proof.json, a list of `Check`,
prints what is missing, and exits with 1 if the proof does not hold.
"""

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from bugpipe.versions import COMMIT, REPOS

KINDS = ("script", "rust", "python")
SIDES = {"start": "on the starting point", "fix": "with the fix"}
_TESTED = {"start": "the commit with the new tests", "fix": "the commit with the patch"}
_STATUSES = {
    "script": ("present", "absent", "error", "unavailable"),
    "rust": ("passed", "failed", "error"),
    "python": ("passed", "failed", "error"),
}
_REASONS = ("compile", "not-found", "not-run", "after-end", "other", "time-limit")
_WHEELS = ("wheels.yml", "build-wheel.sh")  # what scripts/build_wheel.sh writes
_WANTED = {
    ("script", "start"): "present", ("script", "fix"): "absent",
    ("rust", "start"): "failed", ("rust", "fix"): "passed",
    ("python", "start"): "failed", ("python", "fix"): "passed",
}  # fmt: skip
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)*")
_TEST_FILES = {
    "script": re.compile(""),
    "rust": re.compile(r"datafusion/[a-z0-9-]+/tests/[A-Za-z0-9_-]+\.rs"),
    "python": re.compile(r"tests/([A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py"),
}
_FOLDER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def patch_digest(patches: Mapping[str, bytes]) -> str:
    """What binds a proof to the patches it tested: one digest of the full patch of every repo
    of the set, as take_patch.sh wrote them. pulls.py writes it into heads.json for what it
    pushed; the plan must carry it for what the checks tested."""
    lines = sorted(f"{repo}\0{hashlib.sha256(data).hexdigest()}\n" for repo, data in patches.items())
    return hashlib.sha256("".join(lines).encode()).hexdigest()


class InvalidPlan(ValueError):
    """The plan was refused. The message never contains a value from it."""


@dataclass(frozen=True)
class Planned:
    kind: str  # "script", "rust" or "python"
    name: str  # of the test; "script" for the reporter's script
    test_file: str  # in the repo, for Rust with the crate in it; empty for the script
    side: str  # "start" or "fix"
    repo: str
    commit: str  # the starting point, on both sides
    repeat: int  # how often the script was to run; 1 for a test
    folder: str  # in the folder with the runs
    round: int  # of the set, whose patches were tested
    patch: str  # patch_digest of the patches of the set that were tested


@dataclass(frozen=True)
class Check:
    kind: str
    name: str
    test_file: str
    side: str
    repo: str
    commit: str
    tested: str  # the commit and what was added to it, in words
    repeat: int  # `absent` means that all these runs had no bug; `present` ends them
    wheel: str  # what built the wheel: "wheels.yml" or "build-wheel.sh"; empty if none
    status: str
    reason: str  # a word of run-tests.sh, or empty
    file: str  # the output, as a path in the folder with the runs; empty if there is none
    round: int  # as in the plan
    patch: str  # as in the plan


def _word(file: Path, words: Iterable[str], other: str) -> str:
    """What a file says, if it is one of the words."""
    if file.is_symlink() or not file.is_file():
        return other
    with file.open("rb") as f:
        text = f.read(50).decode(errors="replace").removesuffix("\n")
    return text if text in words else other


def collect(planned: Sequence[Planned], runs: Path) -> list[Check]:
    """The result of each check. One without a result is an error."""
    found = []
    for p in planned:
        folder = runs / p.folder
        status = _word(folder / "status", _STATUSES[p.kind], "error")
        reason = ""
        if (folder / "reason").exists() or (status == "error" and p.kind != "script"):
            reason = _word(folder / "reason", _REASONS, "other")
            if reason == "other":
                status = "error"
        output = folder / "output.txt"
        file = f"{p.folder}/output.txt" if output.is_file() and not output.is_symlink() else ""
        found.append(
            Check(
                kind=p.kind, name=p.name, test_file=p.test_file, side=p.side, repo=p.repo,
                commit=p.commit, tested=_TESTED[p.side], repeat=p.repeat,
                wheel=_word(folder / "wheel", _WHEELS, ""), status=status, reason=reason, file=file,
                round=p.round, patch=p.patch,
            )
        )  # fmt: skip
    return found


def has_no_result(check: Check) -> bool:
    """Whether the check did not run to an end: each one that did leaves its output. Its runner was
    lost, or the job failed before the test, as without network."""
    return check.status == "error" and not check.file


def as_wanted(check: Check) -> Check:
    """The check with the result that it must have."""
    return replace(check, status=_WANTED[check.kind, check.side], reason="")


def _what(check: Check) -> str:
    return "the script of the report" if check.kind == "script" else f"the test {check.name} in {check.test_file}"


def _run(check: Check | Planned) -> tuple:
    return (
        check.kind, check.name, check.test_file, check.side, check.repo, check.commit, check.repeat,
    )  # fmt: skip


def _compiles_only_with_the_fix(check: Check) -> bool:
    """Good enough for Rust, where a test cannot even be built without what the fix adds."""
    return (check.kind, check.side, check.status, check.reason) == (
        "rust", "start", "error", "compile",
    )  # fmt: skip


def problems(checks: Sequence[Check], planned: Sequence[Planned]) -> list[str]:
    """Why the proof does not hold; an empty list means that it does."""
    found = []
    sides: dict[tuple[str, str, str], list[Check]] = {}  # kind, repo, words for the message
    for c in checks:
        sides.setdefault((c.kind, c.repo, _what(c)), []).append(c)
        wanted = _WANTED[c.kind, c.side]
        if c.status != wanted and not _compiles_only_with_the_fix(c):
            reason = f" ({c.reason})" if c.reason else ""
            found.append(f"{_what(c)} is `{c.status}`{reason} {SIDES[c.side]}, not `{wanted}`")
    for (_, _, what), there in sides.items():
        if sorted(c.side for c in there) != sorted(SIDES):
            found.append(f"{what} was not run once on the starting point and once with the fix")
        elif len({(c.commit, c.repeat) for c in there}) > 1:
            found.append(f"{what} has another commit or number of runs on the other side")
    if sorted(map(_run, checks)) != sorted(map(_run, planned)):
        found.append("the checks are not those of the plan")
    kinds = [kind for kind, _, _ in sides]
    if kinds.count("script") != 1:
        found.append("the script of the report was not run")
    if not set(kinds) & {"rust", "python"}:
        found.append("there is no new test")
    return found


def notes(checks: Sequence[Check]) -> list[str]:
    """What a reader has to know about checks that are good enough."""
    found = []
    for c in checks:
        if _compiles_only_with_the_fix(c):
            found.append(f"{_what(c)} does not compile {SIDES[c.side]}, so it could not fail there")
        elif c.side == "start" and c.reason == "time-limit":
            found.append(f"{_what(c)} did not end {SIDES[c.side]}")
    return found


def _read(text: str, kind: type, patterns: dict) -> list:
    try:
        entries = json.loads(text)
    except (ValueError, RecursionError):
        raise InvalidPlan("the file is not valid JSON") from None
    if not isinstance(entries, list):
        raise InvalidPlan("the file is not a list")
    found = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {f.name for f in fields(kind)}:
            raise InvalidPlan("a check does not have the right fields")
        if not all(type(entry[f.name]) is f.type for f in fields(kind)):
            raise InvalidPlan("a field of a check has the wrong type")
        if entry["kind"] not in KINDS or entry["side"] not in SIDES or entry["repo"] not in REPOS:
            raise InvalidPlan("a check has an unknown kind, side or repo")
        if not COMMIT.fullmatch(entry["commit"]) or not _NAME.fullmatch(entry["name"]):
            raise InvalidPlan("a check has an unexpected commit or name")
        if not _TEST_FILES[entry["kind"]].fullmatch(entry["test_file"]):
            raise InvalidPlan("a check has an unexpected test file")
        if not 1 <= entry["repeat"] <= 50:
            raise InvalidPlan("a check has an unexpected repeat")
        if not 1 <= entry["round"] <= 99 or not _DIGEST.fullmatch(entry["patch"]):
            raise InvalidPlan("a check has an unexpected round or patch")
        for field, accepted in patterns.items():
            if not accepted(entry):
                raise InvalidPlan(f"a check has an unexpected {field}")
        found.append(kind(**entry))
    return found


def parse_plan(text: str) -> list[Planned]:
    return _read(text, Planned, {"folder": lambda e: _FOLDER.fullmatch(e["folder"])})


def load(text: str) -> list[Check]:
    """proof.json, from another job. Raises InvalidPlan."""
    return _read(
        text,
        Check,
        {
            "status": lambda e: e["status"] in _STATUSES[e["kind"]],
            "tested": lambda e: e["tested"] == _TESTED[e["side"]],
            "wheel": lambda e: e["wheel"] in ("", *_WHEELS),
            "reason": lambda e: e["reason"] in ("", *_REASONS),
            "file": lambda e: not e["file"]
            or _FOLDER.fullmatch(e["file"].removesuffix("/output.txt")),
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bugpipe.proof")
    parser.add_argument("plan", type=Path)
    parser.add_argument("runs", type=Path)
    parser.add_argument("proof", type=Path)
    args = parser.parse_args(argv)
    planned = parse_plan(args.plan.read_text(encoding="utf-8"))
    checks = collect(planned, args.runs)
    text = json.dumps([asdict(check) for check in checks], indent=2)
    args.proof.write_text(text + "\n", encoding="utf-8")
    found = problems(checks, planned)
    print("\n".join(found) or "The proof holds.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
