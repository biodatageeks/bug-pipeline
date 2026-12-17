"""Check Claude's answers and derive labels.

Answers come from an AI that read text written by a stranger, and the results
are posted in public. Only fixed values are accepted, and a verdict must agree
with the exit codes of the reproduction runs.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import jsonschema

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"

FORBIDDEN_TOKENS = ("sk-ant-", "ghp_", "gho_", "ghs_", "github_pat_")

IssueRepo = Literal["polars-bio", "formats", "functions"]
ISSUE_REPOS = ("polars-bio", "formats", "functions")
# A crate folder in the repo of the issue; polars-bio issues have none.
_CRATE_PREFIX = {"formats": "bio-format-", "functions": "bio-function-"}
_CRATE_NAME = re.compile(r"[a-z0-9-]{1,60}")

Kind = Literal["bug", "not_a_bug", "too_thin", "needs_private_or_large_data"]
Target = Literal["release", "master", "upstream"]
Status = Literal["present", "absent", "error", "unavailable"]
Outcome = Literal[
    "reproduced",
    "fixed_on_master",
    "fixed_in_release",
    "fixed_upstream",
    "not_reproduced",
    "intended",
    "duplicate",
    "needs_private_or_large_data",
    "other_os",
    "not_a_bug",
    "script_invalid",  # never published: the triage failed and is tried again
]


class InvalidAnswer(ValueError):
    """Claude's answer was refused. The message never contains the answer."""


@dataclass(frozen=True)
class ReadResult:
    kind: Kind
    script: str
    repeat: int
    missing: tuple[str, ...]
    crate: str | None
    reason: str | None = None  # only for needs_private_or_large_data


@dataclass(frozen=True)
class Run:
    target: Target
    status: Status
    output: str


@dataclass(frozen=True)
class Verdict:
    outcome: Outcome
    size: str | None
    repos: tuple[str, ...]
    cause: str
    missing: tuple[str, ...]
    duplicate_of: int | None


_MAINTAINER_OUTCOMES = frozenset(
    {"fixed_in_release", "intended", "duplicate", "needs_private_or_large_data", "other_os"}
)


def _schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMA_DIR / name).read_text())


def _load(raw: str, schema_name: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise InvalidAnswer("answer is not valid JSON") from None
    validator = jsonschema.Draft202012Validator(_schema(schema_name))
    # Name the rule and the field only: the instance is never echoed.
    errors = sorted(
        validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path]
    )
    if errors:
        e = errors[0]
        field = "/".join(str(p) for p in e.absolute_path) or "answer"
        raise InvalidAnswer(f"{field} breaks the schema rule {e.validator!r}")
    return data


def _refuse_secrets(field: str, text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidAnswer(f"{field} contains an unpaired surrogate") from None
    lowered = text.lower()
    if any(token in lowered for token in FORBIDDEN_TOKENS):
        raise InvalidAnswer(f"{field} contains something that looks like a token")


def _require_int(field: str, value: Any) -> None:
    # jsonschema accepts 1.0 as an integer; only real ints may pass.
    if value is not None and type(value) is not int:
        raise InvalidAnswer(f"{field} must be a whole number written as an integer")


def _check_issue_repo(issue_repo: str) -> None:
    # A caller bug, not Claude's fault: never an InvalidAnswer.
    if issue_repo not in ISSUE_REPOS:
        raise ValueError(f"issue_repo must be one of {ISSUE_REPOS}")


def _check_crate(kind: str, crate: str | None, issue_repo: str) -> None:
    prefix = _CRATE_PREFIX.get(issue_repo)
    if kind != "bug" or prefix is None:
        if crate is not None:
            raise InvalidAnswer("crate must be null here")
        return
    if crate is None:
        raise InvalidAnswer("crate is required for a bug in this repo")
    # fullmatch: "$" in a pattern would let a trailing newline through.
    if not _CRATE_NAME.fullmatch(crate):
        raise InvalidAnswer("crate is not a folder name")
    if not crate.startswith(prefix) or len(crate) == len(prefix):
        raise InvalidAnswer(f"crate must start with {prefix!r} and go on")


def parse_read(raw: str, issue_repo: IssueRepo) -> ReadResult:
    _check_issue_repo(issue_repo)
    data = _load(raw, "read.json")
    _require_int("repeat", data["repeat"])
    _refuse_secrets("script", data["script"])
    for item in data["missing"]:
        _refuse_secrets("missing", item)
    if data["kind"] == "bug" and not data["script"].strip():
        raise InvalidAnswer("script is empty for a bug report")
    if data["kind"] == "too_thin" and not data["missing"]:
        raise InvalidAnswer("missing is empty for a too_thin report")
    if data["kind"] == "needs_private_or_large_data":
        if not (data["reason"] or "").strip():
            raise InvalidAnswer("reason is required for this kind")
        _refuse_secrets("reason", data["reason"])
    elif data["reason"] is not None:
        raise InvalidAnswer("reason must be null for this kind")
    _check_crate(data["kind"], data["crate"], issue_repo)
    return ReadResult(
        kind=data["kind"],
        script=data["script"],
        repeat=data["repeat"],
        missing=tuple(data["missing"]),
        crate=data["crate"],
        reason=data["reason"],
    )


def parse_judge(raw: str, runs: list[Run], issue_repo: IssueRepo) -> Verdict:
    _check_issue_repo(issue_repo)
    targets = [r.target for r in runs]
    if len(set(targets)) != len(targets):
        raise ValueError("each run target may appear at most once")
    data = _load(raw, "judge.json")
    _require_int("duplicate_of", data["duplicate_of"])
    _refuse_secrets("cause", data["cause"])
    for item in data["missing"]:
        _refuse_secrets("missing", item)

    status = {r.target: r.status for r in runs}
    release = status.get("release", "unavailable")
    master = status.get("master", "unavailable")
    upstream = status.get("upstream", "unavailable")

    outcome = data["outcome"]
    size = data["size"]
    repos = tuple(data["repos"])

    if outcome == "reproduced":
        if master != "present":
            raise InvalidAnswer("reproduced needs the bug present on master")
        if upstream == "absent":
            raise InvalidAnswer("reproduced contradicts the run on upstream, which has the fix")
        if size is None or not repos:
            raise InvalidAnswer("reproduced needs a size and at least one repo")
    elif outcome == "fixed_on_master":
        if release != "present" or master != "absent":
            raise InvalidAnswer(
                "fixed_on_master needs the bug present in the release and absent on master"
            )
    elif outcome == "fixed_in_release":
        if release != "absent" or master != "absent":
            raise InvalidAnswer(
                "fixed_in_release needs the bug absent in the release and on master"
            )
        if upstream == "present":
            raise InvalidAnswer("fixed_in_release contradicts the run on upstream")
    elif outcome == "fixed_upstream":
        if issue_repo == "formats":
            raise InvalidAnswer("fixed_upstream is not possible for a formats issue")
        if master != "present" or upstream != "absent":
            raise InvalidAnswer(
                "fixed_upstream needs the bug present on master and absent upstream"
            )
        # The repo that must move its pin: polars-bio for polars-bio, functions for functions.
        size, repos = "S", (issue_repo,)
    elif outcome == "not_reproduced":
        # A script that failed proves nothing. The triage fails and is tried again.
        if master != "absent":
            raise InvalidAnswer("not_reproduced needs the bug absent on master")
        if release == "present":
            raise InvalidAnswer("not_reproduced contradicts the run on the release")
    if outcome in ("fixed_in_release", "script_invalid") and not data["cause"].strip():
        raise InvalidAnswer("cause is required for this outcome")

    return Verdict(
        outcome=outcome,
        size=size,
        repos=repos,
        cause=data["cause"],
        missing=tuple(data["missing"]),
        duplicate_of=data["duplicate_of"],
    )


def verdict_without_run(read: ReadResult) -> Verdict | None:
    """The verdict for reports that never reach a reproduction run."""
    if read.kind == "too_thin":
        return Verdict("not_reproduced", None, (), "", read.missing, None)
    if read.kind == "not_a_bug":
        return Verdict("not_a_bug", None, (), "", (), None)
    if read.kind == "needs_private_or_large_data":
        return Verdict(read.kind, None, (), read.reason or "", (), None)
    return None


def labels_for(v: Verdict) -> frozenset[str]:
    if v.outcome in ("reproduced", "fixed_upstream"):
        return frozenset(
            {"confirmed", f"size:{v.size}", *(f"repo:{r}" for r in v.repos)}
        )
    if v.outcome == "fixed_on_master":
        return frozenset({"confirmed", "fixed-on-master"})
    if v.outcome == "not_reproduced":
        return frozenset({"needs-info"})
    if v.outcome in _MAINTAINER_OUTCOMES:
        return frozenset({"needs-human"})
    if v.outcome == "not_a_bug":
        return frozenset()
    raise ValueError(f"no labels for the outcome {v.outcome!r}")
