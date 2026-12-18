"""The steps of fix.yml and review.yml that are not GitHub's: who may start, what Claude
gets, what its answer becomes, and how a run is recorded.

Free text here comes from Claude, Codex or a reporter. It is written to files and to
artifacts, never to the step outputs or the log.
"""

import json
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from bugpipe import proof as proofs
from bugpipe.cargo_graph import used_crates
from bugpipe.config import Config
from bugpipe.github import CheckRun, GhError
from bugpipe.fix_answer import FixAnswer, check_set, parse_fix
from bugpipe.evidence import evidence, load_proof
from bugpipe.loop import (
    ORDER,
    PROOF_ARTIFACT,
    Reader,
    facts_from_json,
    neutral_facts,
    read_facts,
    read_heads,
)
from bugpipe.patch import LIMITS, InvalidPatch, PatchFacts, TooLarge, check_patch, parts
from bugpipe.review_answer import ClaudeReview, parse_review
from bugpipe.reviews import Finding
from bugpipe.sets import _FIXING, CODEX_ASK_AGAIN, FixSet, after, new_set, rounds_left, run_ended, to_json
from bugpipe.verdict import ISSUE_REPOS, InvalidAnswer, _load

UPSTREAM = ("formats", "functions")


class RoundError(Exception):
    """The run cannot go on. The message is safe to print."""


def _find(sets: Sequence[FixSet], repo: str, number: int) -> FixSet | None:
    return next((s for s in sets if (s.issue_repo, s.number) == (repo, number)), None)


# --- who may start ---


@dataclass(frozen=True)
class Admitted:
    s: FixSet | None  # the set as this run works on it, or None if it may not start
    reason: str


def admit_fix(
    sets: list[FixSet],
    repo: str,
    number: int,
    *,
    manual: bool,
    size: str | None,
    base: Mapping[str, str] | None,
    config: Config,
    now: datetime,
) -> tuple[list[FixSet], Admitted]:
    """Whether a fix run may start, and the sets with its start recorded.

    The scan records a run before it starts it, so a run of the scan only checks that.
    A person's run is recorded here: in a set that exists a new round, or a new set.
    `size` is the size label of the issue, `base` the newest commits.
    """
    s = _find(sets, repo, number)
    if not manual:
        if s is None or s.status != "fixing" or s.started is None:
            return sets, Admitted(None, "the scan did not record a start of this set")
        return sets, Admitted(s, "started by the scan")
    if s is not None and s.status == "closed":
        return sets, Admitted(None, "the set of this issue is closed, and an issue gets one set only")
    if s is not None and s.status == "needs_human":
        return sets, Admitted(None, "the set waits for a person: remove the label needs-human first")
    if s is not None and s.started is not None:
        return sets, Admitted(None, "a run of this set is under way")
    if rounds_left(sets, config, now) <= 0:
        return sets, Admitted(None, "the fix rounds of the day are used up")
    if s is None:
        if size not in LIMITS or base is None:
            return sets, Admitted(None, "the issue needs exactly one of the labels size:S and size:M")
        if sum(x.status in _FIXING for x in sets) >= config.sets_fixing:
            return sets, Admitted(None, f"{config.sets_fixing} sets are in work already")
        if sum(x.status != "closed" for x in sets) >= config.sets_open:
            return sets, Admitted(None, f"{config.sets_open} sets are open already")
        made = new_set(repo, number, size, base, now)  # type: ignore[arg-type]
        return [*sets, made], Admitted(made, "a new set, started by a person")
    changed = after(s, "start_fix_round", neutral_facts(s), config, now)
    return [changed if x is s else x for x in sets], Admitted(changed, "started by a person")


def admit_review(
    sets: list[FixSet], repo: str, number: int, *, manual: bool, ask: str, config: Config, now: datetime
) -> tuple[list[FixSet], Admitted]:
    """Whether a review run may start. A person's run is recorded here, as the scan does."""
    s = _find(sets, repo, number)
    if s is None or not s.prs or s.status not in ("reviewing", "full_ci"):
        return sets, Admitted(None, "the set has no PRs that wait for a review")
    if not manual:
        if ask == "codex":
            # The scan recorded only its request: Codex is asked alone, and no run is under way.
            if not s.codex_asked or not timedelta(0) <= now - s.codex_asked[-1] < CODEX_ASK_AGAIN:
                return sets, Admitted(None, "the scan did not record a request to Codex just now")
            return sets, Admitted(s, "Codex asked by the scan")
        if s.started is None:
            return sets, Admitted(None, "the scan did not record a start of this review")
        return sets, Admitted(s, "started by the scan")
    changed = s
    if ask in ("both", "claude"):
        changed = after(changed, "start_review", neutral_facts(s), config, now)
    if ask in ("both", "codex"):
        changed = after(changed, "request_codex", neutral_facts(s), config, now)
    return [changed if x is s else x for x in sets], Admitted(changed, "started by a person")


# --- what Claude gets ---


def lines(text: str) -> list[str]:
    """A text as a list of lines: the Read tool cuts very long ones."""
    return text.split("\n")


_LOG_TIME = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_LOG_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_LOG_MATTERS = re.compile(r"(?i:error)|FAILED|panicked|warning:")  # only `error` in any case
_LOG_AFTER = 8  # lines after a matching line: the source and the help of a compiler message
_LOG_TAIL = 40  # lines when nothing matches
LOG_MAX_LINES = 80
LOG_MAX_CHARS = 6000


def log_lines(raw: str) -> list[str]:
    """The lines of the log of a failed job that tell why it failed.

    Without time and colours. The lines with an error, and 8 lines after each, in log order;
    the last 40 lines if there is none. At most 80 lines and 6000 characters: the end stays.
    """
    clean = []
    for line in raw.removeprefix("\ufeff").splitlines():
        line = _LOG_ANSI.sub("", _LOG_TIME.sub("", line)).rstrip()
        if line.startswith(("##[group]", "##[endgroup]", "##[start-action", "##[end-action")):
            continue
        clean.append(line)
    keep: set[int] = set()
    for i, line in enumerate(clean):
        if _LOG_MATTERS.search(line):  # also `##[error]`
            keep.update(range(i, min(i + _LOG_AFTER + 1, len(clean))))
    kept = [clean[i] for i in sorted(keep)] or clean[-_LOG_TAIL:]
    # Over the cap the end stays: the step that failed is the last one.
    out: list[str] = []
    size = 0
    for line in reversed(kept):
        size += len(line) + 1
        if len(out) >= LOG_MAX_LINES or size > LOG_MAX_CHARS:
            out.append("… (cut)")
            break
        out.append(line)
    out.reverse()
    return out


def ci_finding_text(r: Reader, repo: str, runs: Sequence[CheckRun]) -> list[str]:
    """The text of the finding about the failed checks of a PR: the names, and the log of each."""
    text = ["CI failed on the last commit of the PR in these checks:", *(c.name for c in runs)]
    for c in runs:
        try:
            log = r.job_log(repo, c.id)
        except (GhError, ValueError) as e:  # ValueError: a log that cannot be decoded
            # The names alone are as good as before, but say so.
            print(f"Could not read the log of {c.name} in {repo}: {e}")
            continue
        if shown := log_lines(log):
            text += [f"Log of {c.name}:", *shown]
    return text


def finding_item(f: Finding) -> dict[str, Any]:
    return {
        "id": f.id, "repo": f.repo, "file": f.file, "line": f.line, "severity": f.severity,
        "text": lines(f.text),
    }  # fmt: skip


def round_findings(r: Reader, s: FixSet, config: Config, now: datetime, temp: Path) -> list[dict[str, Any]]:
    """What the fixer must answer in this round: the open findings of both reviews of the
    last commits, a proof that did not hold, and CI that failed.

    `s` is the set before the round was started, with the heads of the last one.
    """
    if not s.prs:
        return []
    seen = read_facts(r, replace(s, status="reviewing"), config, now)  # with Codex
    f = seen.facts
    found = [x for x in f.claude.findings if x.severity == "blocking"] if seen.claude else []
    for repo in ORDER:
        review = f.codex.get(repo)
        if review and review.status == "done" and review.commits.get(repo) == s.heads.get(repo):
            found += [x for x in review.findings if x.severity == "blocking"]
    items = [finding_item(x) for x in found]
    if s.evidence == "failed":
        # Also when the push stopped half way: then the proof did not count for what was pushed.
        problems = ["The proof was not there, or the round was not pushed in full."]
        folder = temp / "last-proof"
        if s.fix_run and r.artifact(s.fix_run, PROOF_ARTIFACT, folder):
            try:
                planned = proofs.parse_plan((folder / "plan.json").read_text(encoding="utf-8"))
                checks = proofs.load((folder / "proof.json").read_text(encoding="utf-8"))
                problems = proofs.problems(checks, planned) or problems
            except (OSError, ValueError):
                pass
        items.append({
            "id": f"proof-{s.round}", "repo": s.issue_repo, "file": "", "line": None, "severity": "blocking",
            "text": ["The proof of the last round did not hold:", *problems],
        })  # fmt: skip
    for repo, red in seen.red.items():
        if red:
            text = ci_finding_text(r, repo, seen.red_runs[repo])
            items.append({
                "id": f"ci-{repo}-{s.round}", "repo": repo, "file": "", "line": None, "severity": "blocking",
                "text": text,
            })  # fmt: skip
    return items


def local_repos(s: FixSet, judged: Sequence[str]) -> list[str]:
    """The repos that polars-bio is built with from source/ before Claude starts."""
    return [repo for repo in UPSTREAM if repo in s.prs or repo in judged]


def case_set(s: FixSet, judged: Sequence[str]) -> dict[str, Any]:
    """case/set.json: one file for both prompts."""
    repos = [r for r in ORDER if r in s.prs] or [r for r in ORDER if r in judged] or [s.issue_repo]
    return {"repos": repos, "size": s.size, "local": local_repos(s, judged)}


def judge_file(raw: str) -> dict[str, Any]:
    """case/judge.json from the answer of the triage's judge, which was checked when it was made."""
    data = _load(raw, "judge.json")
    return {
        "size": data["size"], "repos": data["repos"], "summary": lines(data["summary"]),
        "cause": data["cause"], "fix": data["fix"],
    }  # fmt: skip


# --- Claude's answer ---


@dataclass(frozen=True)
class Checked:
    result: str  # fix, give_up, too_large or refused
    reason: str  # for the summary; the text of give_up is in the answer
    size: str
    answer: FixAnswer | None = None
    facts: Mapping[str, PatchFacts] | None = None


def check_fix(
    s: FixSet, raw: str, findings: Sequence[str], patches: Mapping[str, Path], clean: Path, hidden: int = 0
) -> Checked:
    """Check Claude's answer and the patches. Only the starting points in `clean` are read."""
    try:
        answer = parse_fix(raw, frozenset(ISSUE_REPOS), frozenset(findings))
        if answer.give_up is not None:
            check_set(answer, {}, s.size, frozenset())
            if patches:
                raise InvalidAnswer("give_up is set, but there is a patch")
            return Checked("give_up", "Claude gave up", s.size, answer)
        if hidden:
            raise InvalidPatch(f"{hidden} new files are ignored by .gitignore, so the patch would miss them")
        lock = clean / "polars-bio"
        used = used_crates(_show(lock, "Cargo.lock")) if lock.is_dir() else frozenset()
        for size in ("S", "M") if s.size == "S" else ("M",):
            try:
                facts = {repo: check_patch(repo, patch, clean / repo, size) for repo, patch in patches.items()}
                check_set(answer, facts, size, used)
            except TooLarge as e:
                if e.needs == "L" or size == "M":
                    return Checked("too_large", f"{e.lines} changed lines need size L", s.size, answer)
                continue
            return Checked("fix", "the patches were checked", size, answer, facts)
    except InvalidAnswer as e:  # InvalidPatch too. The messages hold no text of the answer.
        return Checked("refused", str(e), s.size)
    raise AssertionError("not reached")


def _show(clean: Path, path: str) -> str:
    import subprocess

    done = subprocess.run(
        ["git", f"--git-dir={clean}", "show", f"HEAD:{path}"],
        capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"},
    )  # fmt: skip
    if done.returncode:
        raise RoundError(f"{path} of the starting point cannot be read")
    return done.stdout


def proof_plan(s: FixSet, answer: FixAnswer, repeat: int, crate: str | None, patch: str) -> list[dict[str, Any]]:
    """The checks of the proof, as `python -m bugpipe.proof` and the matrix of `prove` want them.

    `patch`: the patch_digest of the patches that the checks test and that the push gets.
    """
    planned = []
    for side in ("start", "fix"):
        planned.append(
            {"folder": f"script-{side}", "kind": "script", "name": "script", "test_file": "", "side": side,
             "repo": s.issue_repo, "commit": s.base[s.issue_repo], "repeat": repeat, "crate": crate or "",
             "round": s.round, "patch": patch}
        )  # fmt: skip
        for i, t in enumerate(answer.tests, 1):
            planned.append(
                {"folder": f"test-{i}-{side}", "kind": t.kind, "name": t.name, "test_file": t.file,
                 "side": side, "repo": t.repo, "commit": s.base[t.repo], "repeat": 1, "crate": t.crate or "",
                 "round": s.round, "patch": patch}
            )  # fmt: skip
    return planned


def needs_wheels(s: FixSet, answer: FixAnswer) -> bool:
    return s.issue_repo == "polars-bio" or any(t.kind == "python" for t in answer.tests)


def write_round(out: Path, s: FixSet, checked: Checked, patches: Mapping[str, Path], raw: str,
                findings: Path, read: Path, repeat: int, crate: str | None) -> list[dict[str, str]]:
    """The artifact `fix`, and the matrix of the proof. Only after all checks."""
    out.mkdir(parents=True)
    s = replace(s, size=checked.size)  # type: ignore[arg-type]
    (out / "set.json").write_text(json.dumps(to_json(s)), encoding="utf-8")
    (out / "fix.json").write_text(raw, encoding="utf-8")
    shutil.copyfile(findings, out / "findings.json")
    (out / "read").mkdir()
    for script in read.glob("script.*"):
        shutil.copyfile(script, out / "read" / script.name)
    if checked.result != "fix" or checked.answer is None:
        return []
    (out / "patches").mkdir()
    for repo, patch in patches.items():
        shutil.copyfile(patch, out / "patches" / f"{repo}.patch")
        tests, rest = parts(patch)
        folder = out / "proofset" / repo
        folder.mkdir(parents=True)
        (folder / "commit").write_text(s.base[repo] + "\n", encoding="utf-8")
        (folder / "tests.patch").write_bytes(tests)
        (folder / "rest.patch").write_bytes(rest)
    # Exactly what `python -m bugpipe.pulls push` reads and puts into heads.json.
    kept = {r: p.read_bytes() for r in ORDER if (p := out / "patches" / f"{r}.patch").is_file()}
    matrix = proof_plan(s, checked.answer, repeat, crate, proofs.patch_digest(kept))
    plan = [{k: v for k, v in m.items() if k != "crate"} for m in matrix]
    proofs.parse_plan(json.dumps(plan))  # the same checks as the job that reads it
    (out / "plan.json").write_text(json.dumps(plan, indent=1), encoding="utf-8")
    return matrix


# --- the end of a fix run ---


def finish_fix(
    sets: list[FixSet],
    repo: str,
    number: int,
    *,
    started: datetime,
    run: int,
    result: str,
    record: tuple[dict[str, int], dict[str, str]] | None,
    holds: bool,
    size: str,
    told: bool,
    config: Config,
    now: datetime,
) -> list[FixSet]:
    """The sets after a fix run. Only the run that this set started counts.

    `result` is that of the job `write`: fix, give_up, too_large, refused, waiting (no answer
    from Claude) or failed. `record` are the PRs and heads of a push that finished, `told`
    whether the App has told a person that the set stops.
    """
    s = _find(sets, repo, number)
    if s is None or s.started != started:
        return sets  # recorded already, by this job before or by the scan
    if result == "waiting":
        changed = run_ended(s, now, blocked=True)
    elif record is not None:
        prs, heads = record
        changed = run_ended(s, now, prs, heads)
        changed = replace(changed, evidence="passed" if holds else "failed", fix_run=run, size=size)
    else:
        changed = run_ended(s, now)
        if result in ("give_up", "too_large") and told:
            changed = after(changed, "hand_over", neutral_facts(changed), config, now)
    return [changed if x is s else x for x in sets]


def finish_review(
    sets: list[FixSet], repo: str, number: int, *, started: datetime, waiting: bool, now: datetime
) -> list[FixSet]:
    s = _find(sets, repo, number)
    if s is None or s.started != started:
        return sets
    changed = run_ended(s, now, blocked=waiting)
    return [changed if x is s else x for x in sets]


def finish_refused(
    sets: list[FixSet], repo: str, number: int, *, started: datetime, handed: bool, config: Config, now: datetime
) -> list[FixSet]:
    """The sets after a round that `fix-admit` refused: no run was made, so the round is given back.

    `handed`: the job `refuse` put needs-human on the issue, so the set may be recorded as handed
    over (the label first, as in every hand-over). If not, the set waits for 6 hours as when Claude's
    limit stopped a run, and then `fix-admit` refuses again. No scan starts a round for it before.
    """
    s = _find(sets, repo, number)
    if s is None or s.started != started:
        return sets
    if handed:
        counted = s.started is not None
        before = replace(
            s,
            started=None,
            updated=now,
            attempts=max(0, s.attempts - counted),
            fix_starts=tuple(at for at in s.fix_starts if at != s.started),
        )
        changed = after(before, "hand_over", neutral_facts(before), config, now)
    else:
        changed = run_ended(s, now, blocked=True)
    return [changed if x is s else x for x in sets]


# --- the review ---


def earlier_findings(findings: Sequence[dict[str, Any]], answer: FixAnswer | None) -> list[dict[str, Any]]:
    """case/findings.json of the review: the findings of the fix round with the fixer's answers.

    Only those of the reviewers: Claude decides about them. A failed proof or CI shows anew.
    """
    replies = {x.id: x for x in answer.replies} if answer else {}
    out = []
    for item in findings:
        if not str(item["id"]).startswith(("claude-", "codex-")):
            continue
        reply = replies.get(item["id"])
        out.append(item | {
            "answer": reply.status if reply else None, "reason": lines(reply.reason) if reply else [],
        })  # fmt: skip
    return out


def as_findings(items: Sequence[dict[str, Any]]) -> list[Finding]:
    return [
        Finding(
            id=str(x["id"]), repo=str(x["repo"]), file=str(x["file"]), line=x["line"],
            severity=x["severity"], text="\n".join(x["text"]),
        )
        for x in items
    ]  # fmt: skip


def check_review(s: FixSet, raw: str, earlier: Sequence[dict[str, Any]]) -> ClaudeReview:
    said_fixed = [x["id"] for x in earlier if x.get("answer") == "fixed" and str(x["id"]).startswith("codex-")]
    return parse_review(raw, frozenset(s.prs), as_findings(earlier), said_fixed, round=s.round)


def review_record(s: FixSet, review: ClaudeReview) -> dict[str, Any]:
    """review.json in the artifacts of review.yml. The scan reads it with loop.load_review."""
    return {
        "issue_repo": s.issue_repo,
        "number": s.number,
        "round": s.round,
        "heads": dict(s.heads),
        "findings": [asdict(f) for f in review.findings],
        "decisions": [asdict(d) for d in review.decisions],
        "checks": {name: asdict(c) for name, c in review.checks.items()},
    }


def review_comment(s: FixSet, data: Mapping[str, Any], marker: str) -> str:
    """Claude's review as one comment on the lead PR."""
    from bugpipe.comment import DISCLAIMER
    from bugpipe.fix_answer import free_text

    parts = [marker, f"**Review by Claude, round {s.round}**"]
    blocking = [f for f in data["findings"] if f["severity"] == "blocking"]
    notes = [f for f in data["findings"] if f["severity"] != "blocking"]
    parts.append(f"{len(blocking)} blocking finding{'s' * (len(blocking) != 1)}, {len(notes)} note{'s' * (len(notes) != 1)}.")
    for title, found in (("Blocking", blocking), ("Notes", notes)):
        if found:
            items = [
                f"- `{f['id']}` {f['repo']} `{f['file']}`" + (f" line {f['line']}" if f["line"] else "")
                + f": {free_text(f['text'], 1_500)}"
                for f in found[:30]
            ]  # fmt: skip
            parts.append("\n".join([f"**{title}**", *items]))
    if data["decisions"]:
        items = [f"- `{d['id']}`: {d['decision']}. {free_text(d['reason'], 800)}" for d in data["decisions"][:40]]
        parts.append("\n".join(["**Earlier findings**", *items]))
    checks = [f"- {name}: {c['result']}. {free_text(c['why'], 600)}" for name, c in data["checks"].items()]
    parts.append("\n".join(["**Checks**", *checks]))
    parts.append(DISCLAIMER)
    return "\n\n".join(parts) + "\n"


def review_evidence(s: FixSet, gates: Path, run_url: str) -> str | None:
    """The evidence comment after a review, from what the job `gates` wrote: the record and
    the proof of the last push, and the facts with Claude's new review. None if the record
    is not of the reviewed commits."""
    pushed = read_heads(gates / "heads.json", s)
    if pushed is None or not pushed.complete or dict(pushed.heads) != dict(s.heads) or dict(pushed.prs) != dict(s.prs):
        return None
    facts = facts_from_json(json.loads((gates / "facts.json").read_text(encoding="utf-8")))
    proof = load_proof(gates / "proof" / "plan.json", gates / "proof" / "proof.json", gates / "proof" / "runs")
    return evidence(s, proof, facts, run_url, patches=pushed.digest)
