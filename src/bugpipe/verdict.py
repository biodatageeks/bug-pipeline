"""Check Claude's answers and derive labels.

Answers come from an AI that read text written by a stranger, and the results
are posted in public. Only fixed values are accepted, and a verdict must agree
with the exit codes of the reproduction runs.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import jsonschema

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"

FORBIDDEN_TOKENS = ("sk-ant-", "ghp_", "gho_", "ghs_", "github_pat_")

Kind = Literal["bug", "not_a_bug", "too_thin"]
Target = Literal["release", "master", "upstream"]
Status = Literal["present", "absent", "error", "unavailable"]


class InvalidAnswer(ValueError):
    """Claude's answer was refused. The message never contains the answer."""


@dataclass(frozen=True)
class ReadResult:
    kind: Kind
    script: str
    repeat: int
    missing: tuple[str, ...]


@dataclass(frozen=True)
class Run:
    target: Target
    status: Status
    output: str


@dataclass(frozen=True)
class Verdict:
    outcome: str
    size: str | None
    repos: tuple[str, ...]
    cause: str
    missing: tuple[str, ...]
    duplicate_of: int | None


_MAINTAINER_OUTCOMES = frozenset(
    {"intended", "duplicate", "needs_private_or_large_data", "other_os"}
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


def parse_read(raw: str) -> ReadResult:
    data = _load(raw, "read.json")
    _require_int("repeat", data["repeat"])
    _refuse_secrets("script", data["script"])
    for item in data["missing"]:
        _refuse_secrets("missing", item)
    if data["kind"] == "bug" and not data["script"].strip():
        raise InvalidAnswer("script is empty for a bug report")
    if data["kind"] == "too_thin" and not data["missing"]:
        raise InvalidAnswer("missing is empty for a too_thin report")
    return ReadResult(
        kind=data["kind"],
        script=data["script"],
        repeat=data["repeat"],
        missing=tuple(data["missing"]),
    )


def parse_judge(raw: str, runs: list[Run]) -> Verdict:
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
        if size is None or not repos:
            raise InvalidAnswer("reproduced needs a size and at least one repo")
    elif outcome == "fixed_on_master":
        if release != "present" or master != "absent":
            raise InvalidAnswer(
                "fixed_on_master needs the bug present in the release and absent on master"
            )
    elif outcome == "fixed_upstream":
        if master != "present" or upstream != "absent":
            raise InvalidAnswer(
                "fixed_upstream needs the bug present on master and absent upstream"
            )
        size, repos = "S", ("polars-bio",)
    elif outcome == "not_reproduced":
        if master == "present":
            raise InvalidAnswer("not_reproduced contradicts the run on master")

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
    return frozenset()
