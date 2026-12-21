"""The evidence comment on every PR of a set: what was proved, on which commits, and the gates.

It is replaced on every push, and whenever a gate changes. The outputs of the checks were
written by code of the fix, so they are only shown in code fences, cleaned like the output
of a triage, and cut so that the comment fits. A proof that is missing, of another round or
of other commits, or that does not hold, is shown as such and never as green.

Command line, for the job with the PR App's key, after `python -m bugpipe.pulls push`:

    python -m bugpipe.evidence --set set.json --record heads.json --plan plan.json \\
        --proof proof.json --runs <dir> --run-url <url> --login <app> [--land land.json]

With `--land`, after `python -m bugpipe.pulls land`: the proof of a landing commit.
"""

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from bugpipe.comment import DISCLAIMER, block, clean_output, fit, plain
from bugpipe.config import load_config
from bugpipe.github import GhError, Runner, WrongLogin, run_gh
from bugpipe.proof import (
    _WANTED, SIDES, Check, InvalidPlan, Planned, as_wanted, has_no_result, load, notes, parse_plan, problems,
)  # fmt: skip
from bugpipe.pulls import CONFIG_FILE, ORDER, Pulls, PublishError
from bugpipe.repin import _TAG, REPOS
from bugpipe.reviews import Review
from bugpipe.sets import Facts, FixSet, from_json, to_json

MARKER = "<!-- bug-pipeline:evidence -->"
LIMIT = 60_000  # characters; GitHub takes 65,536
OUTPUT_LIMITS = (4_000, 2_000, 1_000, 500)  # for each output, tried in this order
OUTPUT_READ = 64_000  # bytes from the end of an output file

_CI = {"missing": "not started", "running": "running", "passed": "passed", "failed": "failed"}
_KINDS = {"script": "script of the report", "rust": "new Rust test", "python": "new Python test"}


@dataclass(frozen=True)
class Proof:
    """What the proof of one round found. `outputs`: the file of a check -> its text.

    Each check says which round and which patches it tested; `round` and `patch` are those of
    all checks, or None if they differ or there are none.
    """

    planned: tuple[Planned, ...]
    checks: tuple[Check, ...]
    outputs: Mapping[str, str] = field(default_factory=dict)

    @property
    def round(self) -> int | None:
        found = {c.round for c in (*self.planned, *self.checks)}
        return found.pop() if len(found) == 1 else None

    @property
    def patch(self) -> str | None:
        found = {c.patch for c in (*self.planned, *self.checks)}
        return found.pop() if len(found) == 1 else None


def load_proof(plan: Path, proof: Path, runs: Path) -> Proof | None:
    """plan.json, proof.json and the outputs in `runs`, or None if they cannot be read."""
    try:
        planned = parse_plan(plan.read_text(encoding="utf-8"))
        checks = load(proof.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, InvalidPlan):
        return None
    outputs = {}
    for c in checks:
        if c.file and (text := _tail(runs, c.file)) is not None:
            outputs[c.file] = text
    return Proof(tuple(planned), tuple(checks), outputs)


def _tail(runs: Path, name: str) -> str | None:
    file = runs / name
    if file.is_symlink() or file.parent.is_symlink() or not file.is_file():
        return None
    with file.open("rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - OUTPUT_READ))
        return f.read().decode("utf-8", "replace")


def pending(s: FixSet) -> Facts:
    """The facts right after a push: no gate has a result for the new commits yet."""
    return Facts(
        issue_open=True, issue_labels=frozenset(), heads=dict(s.heads),
        prs_open={repo: True for repo in s.prs}, other_fix_prs=(), ci={}, evidence="missing",
        claude=Review("missing", {}, ()), codex={}, running=False,
    )  # fmt: skip


def proof_state(s: FixSet, proof: Proof | None, patches: str | None) -> tuple[str, list[str]]:
    """"passed", "failed" or "missing", and why it failed. `patches`: the patch_digest of what
    was pushed in this round. A proof of another round or of other patches is missing."""
    if proof is None or not proof.checks or patches is None:
        return "missing", []
    if proof.round != s.round or proof.patch != patches:
        return "missing", []
    found = problems(proof.checks, proof.planned)
    for repo, commit in dict.fromkeys((c.repo, c.commit) for c in proof.checks):
        if s.base.get(repo) != commit:
            found.append(f"{repo} was tested on `{commit[:12]}`, which is not the starting point of the set")
    return ("failed" if found else "passed"), found


def landing_state(s: FixSet, proof: Proof | None, patches: str | None) -> tuple[str, list[str]]:
    """As `proof_state`, for a landing commit. There "missing" means that the proof was not made,
    so that another run may make it: there is none for these patches, or nothing in it fails but
    checks without a result (a lost runner, no network)."""
    state, found = proof_state(s, proof, patches)
    if state == "failed" and proof:
        made = replace(proof, checks=tuple(as_wanted(c) if has_no_result(c) else c for c in proof.checks))
        if proof_state(s, made, patches)[0] == "passed":
            return "missing", found
    return state, found


def _command(c: Check) -> str:
    if c.kind == "script":
        return "`python script.py`" if c.repo == "polars-bio" else "`script.rs`, a program that uses the crate"
    if c.kind == "python":
        return f"`pytest {c.test_file}::{c.name}`"
    crate, _, file = c.test_file.partition("/tests/")
    return f"`cargo test --test {Path(file).stem} -- --exact {c.name}` in `{crate}`"


def _result(c: Check | None) -> str:
    if c is None:
        return "not run"
    wanted = _WANTED[c.kind, c.side]
    text = f"`{c.status}`" + (f" ({c.reason})" if c.reason else "")
    if (c.kind, c.side, c.status, c.reason) == ("rust", "start", "error", "compile"):
        return text + ", accepted: the test needs the fix to compile"
    return text if c.status == wanted else f"{text}, expected `{wanted}`"


def _checks(s: FixSet, proof: Proof) -> str:
    rows = [
        "| Check | Command | Repo | Tested | Runs | Wheel | Starting point | With the fix |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    groups: dict[tuple[str, str, str, str], dict[str, Check]] = {}
    for c in proof.checks:
        groups.setdefault((c.kind, c.name, c.test_file, c.repo), {})[c.side] = c
    for sides in groups.values():
        c = sides.get("start") or sides["fix"]
        tested = f"`{c.commit[:12]}` with the new tests; with the fix also the patch of round {c.round:d}"
        wheel = " / ".join(dict.fromkeys(x.wheel for x in sides.values() if x.wheel)) or "none"
        rows.append(
            f"| {_KINDS[c.kind]} | {_command(c)} | {c.repo} | {tested} | {c.repeat:d} | {wheel} "
            f"| {_result(sides.get('start'))} | {_result(sides.get('fix'))} |"
        )
    return "\n".join(rows)


def _review(review: Review | None, heads: Mapping[str, str]) -> str:
    if review is None:
        return "missing"
    current = all(review.commits.get(repo) == commit for repo, commit in heads.items())
    if review.status == "done" and current:
        n = len(review.findings)
        return "no open findings" if n == 0 else f"{n} open finding{'s' if n > 1 else ''}"
    if review.status == "running" and current:
        return "running"
    why = plain(review.why, 300)[0] if review.why else ""
    return f"missing: {why}" if why else "missing"


def _gates(s: FixSet, facts: Facts, state: str, landing: bool) -> str:
    def review(found: Review | None, heads: Mapping[str, str]) -> str:
        return "not run again" if landing else _review(found, heads)

    full = s.status == "full_ci"
    ci = facts.full_ci if full else facts.ci
    rows = ["| Gate | State |", "| --- | --- |"]
    for repo in (r for r in ORDER if r in s.prs):
        rows.append(f"| CI in {repo}{', full run' if full else ''} | {_CI[ci.get(repo, 'missing')]} |")
    rows += [
        f"| Evidence | {state} |",
        "| Performance | not measured |",
        "| Spec | not checked yet |",
        f"| Claude's review | {review(facts.claude, s.heads)} |",
    ]
    for repo in (r for r in ORDER if r in s.prs):
        rows.append(f"| Codex in {repo} | {review(facts.codex.get(repo), {repo: s.heads.get(repo, '')})} |")
    return "\n".join(rows)


def _prs(s: FixSet, facts: Facts, repos: Mapping[str, str]) -> str:
    rows = ["| Repo | PR | Starting point | Newest commit |", "| --- | --- | --- | --- |"]
    for repo in (r for r in ORDER if r in s.prs):
        state = "merged" if repo in facts.prs_merged else "open" if facts.prs_open.get(repo) else "closed"
        head = s.heads.get(repo, "")
        rows.append(
            f"| {repo} | {repos[repo]}#{s.prs[repo]:d} ({state}) | `{s.base[repo][:12]}` | `{head[:12]}` |"
        )
    return "\n".join(rows)


def _output(title: str, text: str, limit: int) -> str:
    content, cut = fit(text, limit, limit + 40, keep_end=True)
    note = (
        f"Only the last {len(content)} characters are shown; the whole output is in the artifacts of the run.\n\n"
        if cut
        else ""
    )
    return f"<details>\n<summary>{title}</summary>\n\n{note}{block(content)}\n\n</details>"


def _outputs(proof: Proof, room: int) -> str:
    items = []
    for c in proof.checks:
        text = clean_output(proof.outputs.get(c.file, "")).strip("\n")
        if text.strip():
            what = "the script" if c.kind == "script" else f"{c.name} in {c.test_file}"
            items.append((f"Output of {what}, {SIDES[c.side]}", text))
    if not items:
        return ""
    for limit in OUTPUT_LIMITS:
        blocks = [_output(title, text, limit) for title, text in items]
        if sum(len(b) + 2 for b in blocks) <= room:
            return "\n\n".join(blocks)
    kept: list[str] = []
    used = 300  # for the note
    for b in blocks:
        if used + len(b) + 2 > room:
            break
        kept.append(b)
        used += len(b) + 2
    kept.append(f"The outputs of {len(blocks) - len(kept)} more checks are only in the artifacts of the run.")
    return "\n\n".join(kept)


def evidence(
    s: FixSet,
    proof: Proof | None,
    facts: Facts,
    run_url: str,
    repos: Mapping[str, str] | None = None,
    *,
    patches: str | None = None,
    moved: Mapping[str, str] | None = None,
) -> str:
    """The comment. `repos`: short name -> owner/name, by default those of the settings.
    `patches`: the `digest` in heads.json of the push; without it no proof counts. `moved`: for a
    landing commit, the release tags that it pins."""
    repos = repos or load_config(CONFIG_FILE).repos
    state, found = (landing_state if moved else proof_state)(s, proof, patches)
    head = [MARKER, f"## Evidence of round {s.round:d}"]
    if moved:
        tags = " and ".join(f"{repo} {moved[repo]}" for repo in ORDER if repo in moved)
        head.append(f"Run again after the pins moved to {tags}.")
    if state == "passed":
        head.append(
            "**The proof holds**: the feature is missing on the starting point, and works with the change."
            if s.kind == "feature"
            else "**The proof holds**: the bug shows on the starting point, and not with the fix."
        )
    elif state == "failed":
        lines = [f"- {plain(x, 500)[0]}" for x in found]
        head.append("\n".join(["**The proof does not hold.**", *lines]))
    else:
        why = " Some checks ended without a result, so the proof was not made." if found else ""
        head.append("**There is no proof for these commits.**" + why)
    if state != "missing":
        head.append(_checks(s, proof))
        if extra := notes(proof.checks):
            head.append("\n".join(f"- {plain(x, 500)[0]}" for x in extra))
    head += [_prs(s, facts, repos), _gates(s, facts, state, bool(moved))]
    tail = [f"The checks ran in this [run]({run_url}).", DISCLAIMER]
    fixed = len("\n\n".join(head + tail)) + 4
    if fixed > LIMIT:
        raise ValueError("the evidence does not fit into a comment")
    outputs = _outputs(proof, LIMIT - fixed - 10) if state != "missing" else ""
    text = "\n\n".join(head + ([outputs] if outputs else []) + tail) + "\n"
    assert len(text) <= LIMIT
    return text


def put_evidence(gh: Pulls, s: FixSet, text: str) -> None:
    """Write the comment on every PR of the set: edit the App's one, or post it."""
    if not text.startswith(MARKER + "\n"):
        raise ValueError("the evidence must start with its marker")
    for repo in ORDER:
        n = s.prs.get(repo)
        if n is None:
            continue
        own = sorted((c for c in gh.hub.comments(repo, n) if gh.hub.is_own(c, MARKER)), key=lambda c: c.id)
        if own:
            gh.hub.edit_comment(repo, own[-1].id, MARKER, text)
        else:
            gh.hub.post_comment(repo, n, MARKER, text)


def main(argv: Sequence[str] | None = None, runner: Runner = run_gh) -> int:
    parser = argparse.ArgumentParser(prog="python -m bugpipe.evidence", allow_abbrev=False)
    parser.add_argument("--set", type=Path, required=True, help="the set as the push got it")
    parser.add_argument("--record", type=Path, required=True, help="heads.json of the push")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--proof", type=Path, required=True)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--login", required=True)
    parser.add_argument("--land", type=Path, help="land.json, if the push was a landing commit")
    args = parser.parse_args(argv)
    try:
        s = from_json(json.loads(args.set.read_text(encoding="utf-8")))
        record = json.loads(args.record.read_text(encoding="utf-8"))
        same = (record.get("issue_repo"), record.get("number"), record.get("round")) == (s.issue_repo, s.number, s.round)
        if not same or record.get("complete") is not True:
            raise PublishError("heads.json is not of a push of this round that finished")
        if args.land and record["prs"] != dict(s.prs):  # a landing opens none, and the file is from a job without a key
            raise PublishError("heads.json is about other PRs than those of the set")
        s = from_json(to_json(s) | {"prs": record["prs"], "heads": record["heads"]})
        proof = load_proof(args.plan, args.proof, args.runs)
        digest = record.get("digest")
        facts = pending(s)
        moved = None
        if args.land:
            moved = json.loads(args.land.read_text(encoding="utf-8"))["pins"]
            if not all(r in REPOS and _TAG.fullmatch(tag) for r, tag in moved.items()):
                raise PublishError("land.json has a pin of an unknown form")
            facts = replace(facts, prs_merged=frozenset(s.merged))
        patches = digest if isinstance(digest, str) else None
        text = evidence(s, proof, facts, args.run_url, patches=patches, moved=moved)
        put_evidence(Pulls(load_config(CONFIG_FILE), args.login, runner), s, text)
    except (PublishError, GhError, WrongLogin, ValueError, OSError) as e:
        print(e, file=sys.stderr)
        return 1
    print(f"Evidence written: the proof is {(landing_state if moved else proof_state)(s, proof, patches)[0]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
