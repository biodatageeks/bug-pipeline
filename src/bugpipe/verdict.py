"""Check Claude's answers and derive labels.

Answers come from an AI that read text written by a stranger, and the results
are posted in public. Only fixed values are accepted, and a verdict must agree
with the exit codes of the reproduction runs.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import jsonschema

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"

FORBIDDEN_TOKENS = ("sk-ant-", "ghp_", "gho_", "ghs_", "ghu_", "ghr_", "github_pat_")
# The start of a token, unless a letter or digit comes before it, as in `highs_list`. An
# underscore does not save it, because that is how the name of a variable joins a token.
_TOKEN_START = re.compile(rf"(?<![a-z0-9])(?:{'|'.join(FORBIDDEN_TOKENS)})")
# Whatever comes before it: something as long as a real token, as in `%3Dghs_...`.
_WHOLE_TOKEN = re.compile(
    r"gh[posur]_(?:[a-z0-9]{30}|[0-9]+_eyj)|github_pat_[a-z0-9_]{30}|sk-ant-[a-z0-9]+-[a-z0-9_-]{30}"
)

IssueRepo = Literal["polars-bio", "formats", "functions"]
ISSUE_REPOS = ("polars-bio", "formats", "functions")
# A crate folder in the repo of the issue; polars-bio issues have none.
_CRATE_PREFIX = {"formats": "bio-format-", "functions": "bio-function-"}
_CRATE_NAME = re.compile(r"[a-z0-9-]{1,60}")

Kind = Literal["bug", "feature", "not_a_bug", "too_thin", "needs_private_or_large_data"]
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
    "feature_exists",  # a feature request that already works on master
    "feature_new",  # a feature request for something that is missing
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
    summary: str  # what happens, or the reason for the verdict
    missing: tuple[str, ...]
    duplicate_of: int | None
    # Only for a bug that is confirmed or already fixed.
    cause: tuple[str, ...] = ()
    fix: tuple[str, ...] = ()
    related: tuple[int, ...] = ()  # issues in the same repo


_BUG_OUTCOMES = ("reproduced", "fixed_on_master", "fixed_in_release", "fixed_upstream")
_FEATURE_OUTCOMES = ("feature_exists", "feature_new")
# Not possible for a feature request: its script exits 42 when the feature is missing.
_NOT_FOR_FEATURES = ("not_reproduced", "fixed_on_master", "fixed_in_release")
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


def without_invisible(text: str) -> str:
    """The text without control and format characters, as the comment shows it."""
    return "".join(c for c in text if c.isspace() or unicodedata.category(c) not in ("Cc", "Cf"))


def looks_like_token(text: str) -> bool:
    lowered = without_invisible(text).lower()
    return bool(_TOKEN_START.search(lowered) or _WHOLE_TOKEN.search(lowered))


def _refuse_secrets(field: str, text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidAnswer(f"{field} contains an unpaired surrogate") from None
    if looks_like_token(text):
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
    if kind not in ("bug", "feature") or prefix is None:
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
    if data["kind"] in ("bug", "feature") and not data["script"].strip():
        raise InvalidAnswer(f"script is empty for a {data['kind']} report")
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


# The line that repro/run-rust.sh prints when a feature script fails to compile on a missing item.
COMPILE_PROBE_LINE = "the program does not compile, because an item that it calls does not exist"


def _compile_probe(runs: list[Run]) -> bool:
    return any(r.target == "master" and r.output.rstrip().endswith(COMPILE_PROBE_LINE) for r in runs)


# The last line of an output whose status is `error`. It always comes from repro/common.sh,
# in a line of its own after the text of the script.
_PROGRAM_FAILED = re.compile(r"(?:\A|\n)run(?:-rust)?\.sh: the program failed with exit code ([0-9]{1,3})\n\Z")


def _stopped_on_purpose(output: str) -> bool:
    """Whether a script that failed chose its exit code, because it could not tell.

    Python gives 1 for an exception and Rust 101 for a panic; above are Docker and signals.
    """
    found = _PROGRAM_FAILED.search(output)
    return bool(found) and 2 <= int(found[1]) <= 100


def parse_judge(raw: str, runs: list[Run], issue_repo: IssueRepo, kind: Kind = "bug") -> Verdict:
    _check_issue_repo(issue_repo)
    targets = [r.target for r in runs]
    if len(set(targets)) != len(targets):
        raise ValueError("each run target may appear at most once")
    data = _load(raw, "judge.json")
    _require_int("duplicate_of", data["duplicate_of"])
    for number in data["related"]:
        _require_int("related", number)
    _refuse_secrets("summary", data["summary"])
    for field in ("cause", "fix", "missing"):
        for item in data[field]:
            _refuse_secrets(field, item)

    status = {r.target: r.status for r in runs}
    release = status.get("release", "unavailable")
    master = status.get("master", "unavailable")
    upstream = status.get("upstream", "unavailable")

    outcome = data["outcome"]
    size = data["size"]
    repos = tuple(data["repos"])

    if outcome in _FEATURE_OUTCOMES and kind != "feature":
        raise InvalidAnswer("this outcome is only for a feature request")
    if outcome in _NOT_FOR_FEATURES and kind == "feature":
        raise InvalidAnswer("this outcome is not possible for a feature request")

    if outcome == "feature_exists":
        if master != "absent":
            raise InvalidAnswer("feature_exists needs the script to end 0 on master")
    elif outcome == "feature_new":
        # Some features cannot be shown by a script, such as the build settings of a wheel. Then
        # the source decides. But a script that crashed proves nothing and is written again.
        output = next((r.output for r in runs if r.target == "master"), "")
        if master != "present" and not (master == "error" and _stopped_on_purpose(output)):
            raise InvalidAnswer("feature_new needs the script to end 42 on master, or to stop on purpose")
        if master == "error" and release == "absent":
            raise InvalidAnswer("feature_new contradicts the run on the release, which has the feature")
        if upstream == "absent":
            raise InvalidAnswer("feature_new contradicts the run on upstream, which has the feature")
        if size is None or not repos:
            raise InvalidAnswer("feature_new needs a size and at least one repo")
    elif outcome == "reproduced":
        if master != "present":
            raise InvalidAnswer("reproduced needs the bug present on master")
        if kind == "feature" and _compile_probe(runs):
            # An item that does not compile is missing by construction: that is case 3.
            raise InvalidAnswer(
                "reproduced is not possible when the script did not compile because an item is "
                "missing: if the item exists under another name, choose script_invalid"
            )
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
    if outcome in ("fixed_in_release", "script_invalid") and not data["summary"].strip():
        raise InvalidAnswer("summary is required for this outcome")

    verdict = Verdict(
        outcome=outcome,
        size=size,
        repos=repos,
        summary=data["summary"],
        missing=tuple(data["missing"]),
        duplicate_of=data["duplicate_of"],
    )
    if outcome not in _BUG_OUTCOMES and outcome != "feature_new":
        return verdict  # without the other parts, which is no reason to refuse the answer
    return replace(
        verdict,
        cause=tuple(data["cause"]),
        fix=tuple(data["fix"]),
        related=tuple(dict.fromkeys(data["related"])),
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
    if v.outcome == "feature_new":
        return frozenset({"enhancement", f"size:{v.size}", *(f"repo:{r}" for r in v.repos)})
    if v.outcome == "feature_exists":
        return frozenset({"needs-human"})
    if v.outcome == "fixed_on_master":
        return frozenset({"confirmed", "fixed-on-master"})
    if v.outcome == "not_reproduced":
        return frozenset({"needs-info"})
    if v.outcome in _MAINTAINER_OUTCOMES:
        return frozenset({"needs-human"})
    if v.outcome == "not_a_bug":
        return frozenset()
    raise ValueError(f"no labels for the outcome {v.outcome!r}")
