"""The commands that the workflows run, one per step.

In GitHub Actions, text from an issue, an AI answer or a reproduction is never
printed and never written to $GITHUB_OUTPUT, because some lines have a meaning there.
"""

import argparse
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

from bugpipe import alert, bump, loop, proof, release, rounds, specs
from bugpipe import status as dashboard
from bugpipe.codex import answer_marker
from bugpipe.review_answer import require_diffs
from bugpipe.fix_answer import free_text, parse_fix, render_pr_body
from bugpipe.comment import MARKER, script_invalid
from bugpipe.config import load_config
from bugpipe.github import (
    Comment,
    GhError,
    GitHub,
    Issue,
    OpenIssue,
    Runner,
    WrongLogin,
    artifact_names,
    download_artifact,
    enable_workflow,
    find_alert,
    finished_triages,
    open_alert,
    run_gh,
    run_gh_as,
    api,
    start_triage,
    start_wheels,
    start_workflow,
    wheel_builds,
)
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, failures_in_a_row, may_start
from bugpipe.publish import give_up, publish, skip_reason
from bugpipe.scan import (
    ASKING_LABELS,
    WHEELS_AGE,
    check,
    check_running,
    check_wheels,
    dropped,
    due,
    entries_of,
    Stuck,
    newest_wheels,
    stuck,
    undecided,
)
from bugpipe.evidence import put_evidence
from bugpipe.pulls import GitError, Pulls
from bugpipe.sets import PUSH_REFUSALS, FixSet, Sets, SetKind, comment_key, from_json, kind_of, land_ended, stuck_sets, to_json
from bugpipe.state import State, StateConflict, StateError
from bugpipe.verdict import (
    ISSUE_REPOS,
    InvalidAnswer,
    Kind,
    Outcome,
    ReadResult,
    Run,
    Status,
    Target,
    Verdict,
    parse_judge,
    parse_read,
    verdict_without_run,
)
from bugpipe.versions import InvalidVersions, Versions, load

RELEASED = "released.json"  # beside the plan: the fixed issues to close, and what became of them
QUEUE_FILE = "queue.json"  # beside the checks: the PRs that approved:merge puts into the merge queue
CONFIG_FILE = Path(__file__).resolve().parents[2] / "config" / "pipeline.toml"

SAVE_ATTEMPTS = 5
RETRY_SECONDS = (0.5, 3.0)  # a random wait, so that two runs do not collide again
STARTS_PER_SCAN = 5
COMMIT_LENGTH = 12  # of each commit in the title of a build; wheels.yml checks it

# Characters in the file that `fetch` writes, and in the issue text within it.
FETCH_LIMIT = 50_000
FETCH_BODY_LIMIT = 25_000
CUT_NOTE = "The report is very long. Some text was cut, and the oldest comments may be missing."

# The files of `fetch` and `last-attempt` become part of a prompt. Claude's action puts it as
# JSON into an environment variable, which can hold 128 KiB. These are the bytes for both
# files there; the rest is for the prompt itself. The issue comes first: its file takes at
# most two bytes for each character.
PROMPT_ROOM = 110_000

# Characters for the parts of the file that `last-attempt` writes, if the issue leaves the room.
SCRIPT_LIMIT = 12_000
OUTPUT_LIMIT = 4_000
REASON_LIMIT = 3_000
ATTEMPT_CUT_NOTE = "Some text was cut: the end of the script or of the reason is missing."
RUNS_TO_TRY = 10  # how many runs to look through for one whose script ran
ARTIFACTS_KEPT = timedelta(days=30)


class CommandError(Exception):
    """The command cannot do its work. The message is safe to print."""


@dataclass(frozen=True)
class Env:
    """What a command gets from outside, replaced in tests."""

    runner: Runner
    now: datetime
    sleep: Callable[[float], None]


def main(
    argv: list[str] | None = None,
    runner: Runner = run_gh,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parser().parse_args(argv)
    try:
        args.command(args, Env(runner, now or datetime.now(UTC), sleep))
    except (InvalidAnswer, InvalidVersions, CommandError, GhError, StateError, WrongLogin) as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bugpipe", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)

    def add(
        name: str, command: Callable, repo: bool = True, number: bool = True
    ) -> argparse.ArgumentParser:
        p = commands.add_parser(name, help=command.__doc__, allow_abbrev=False)
        p.set_defaults(command=command)
        if repo:
            p.add_argument("--repo", choices=ISSUE_REPOS, required=True)
        if number:
            p.add_argument("--number", type=_issue_number, required=True)
        return p

    add("init-state", _init_state, repo=False, number=False)
    add("scan", _scan, repo=False, number=False)

    p = add("status", _status, repo=False, number=False)
    p.add_argument("--out", type=Path, help="write to this file and not to the branch")

    p = add("admit", _admit)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true", help="a person started this")

    p = add("last-attempt", _last_attempt)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--issue", type=Path, required=True, help="what `fetch` wrote")
    p.add_argument("--dry-run", action="store_true", help="look for dry runs")

    p = add("fetch", _fetch)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--login", required=True)

    p = add("check-read", _check_read, number=False)
    p.add_argument("--answer", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)

    for name, command in (("check-judge", _check_judge), ("publish", _publish)):
        p = add(name, command)
        p.add_argument("--read", type=Path, required=True)
        p.add_argument("--judge", type=Path, required=command is _check_judge)
        p.add_argument("--versions", type=Path, help="versions.json, needed with --judge")
        p.add_argument("--runs", type=Path, required=True)
        p.add_argument("--run-url", required=True)
        p.add_argument("--login", required=True)
    p.add_argument("--last-reply", type=_comment_id, default=0, help="what `fetch` gave, if any")
    p.add_argument("--dry-run", action="store_true")

    p = add("finish", _finish)
    # skipped: the issue was closed, locked or skipped before there was a result.
    # waiting: Claude gave no answer, or there is no wheel.
    results = ("done", "fixed", "skipped", "waiting", "failed")
    p.add_argument("--result", choices=results, required=True)
    # What `publish` found, given only when it worked.
    p.add_argument("--kind", choices=get_args(Kind))
    p.add_argument("--outcome", choices=get_args(Outcome))

    p = add("backfill-kinds", _backfill_kinds, repo=False, number=False)
    p.add_argument("--limit", type=int, default=5, help="how many entries to fill at most")

    p = add("give-up", _give_up)
    p.add_argument("--run-url", required=True)
    p.add_argument("--login", required=True)
    _fix_commands(add)
    return parser


def _issue_number(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,10}", text):
        raise argparse.ArgumentTypeError("not an issue number")
    return int(text)


def _comment_id(text: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,18}", text):
        raise argparse.ArgumentTypeError("not the id of a comment")
    return int(text)


def _output(**values: str) -> None:
    """Write step outputs. Without GitHub Actions they go to stdout."""
    for value in values.values():
        # A newline would add an output that the caller did not mean.
        if not re.fullmatch(r"[a-z0-9-]{0,60}", value):
            raise ValueError("an output value has an unexpected shape")
    lines = "".join(f"{name}={value}\n" for name, value in values.items())
    _append("GITHUB_OUTPUT", lines)


def _append(variable: str, text: str) -> None:
    """Append to the file that the variable names, or print when it is not set."""
    file = os.environ.get(variable)
    if file:
        with open(file, "a", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text, end="")


def _switched_on() -> bool:
    return os.environ.get("PIPELINE_ENABLED") == "true"


def _true_or_false(value: bool) -> str:
    return "true" if value else "false"


# --- finding issues ---


def _scan(args: argparse.Namespace, env: Env) -> None:
    """start a triage for the issues that need one, and a build of the wheels if needed"""
    if not _switched_on():
        print("Nothing started: the pipeline is switched off.")
        return
    since = _triage_since()
    config = load_config(CONFIG_FILE)
    hub = GitHub(config, runner=env.runner)
    # The entries are read last, so that an issue that is admitted meanwhile is not new.
    issues = [issue for repo in config.repos for issue in hub.open_issues(repo)]
    # An issue with an open set belongs to the fix: a triage would change its labels and comments.
    with_set = {(s.issue_repo, s.number) for s in _sets_or_none(env) if s.status != "closed"}
    issues = [i for i in issues if (i.repo, i.number) not in with_set]
    entries = State(runner=env.runner).load_entries()
    replies = {}
    for i in undecided(issues, entries, env.now, config):
        try:
            replies[i.repo, i.number] = hub.last_reply(i)
        except GhError:
            print(f"Left out {i.repo} {i.number}: its comments could not be read.")
    found = due(issues, entries, replies, since, env.now, config)
    for repo, number, reason in found[:STARTS_PER_SCAN]:
        start_triage(env.runner, repo, number)
        print(f"Started {repo} {number}: {reason}.")
    if not found:
        print("No issue needs a triage.")
    elif len(found) > STARTS_PER_SCAN:
        print(f"{len(found) - STARTS_PER_SCAN} more issues are left for the next scan.")
    _build_wheels(hub, env)
    _report_stuck(hub, issues, entries, env)
    _keep_schedule_alive(env)


def _sets_or_none(env: Env) -> list[FixSet]:
    """The sets, or none if sets.json was never created, as before the fixes started."""
    try:
        return Sets(runner=env.runner).load_sets()
    except StateError as e:
        if isinstance(e.__cause__, GhError) and e.__cause__.status == 404:
            return []
        raise


def _build_wheels(hub: GitHub, env: Env) -> None:
    """Start wheels.yml if the newest commits have no wheels. A failed request stops nothing."""
    try:
        commits = " ".join(hub.newest_commit(repo)[:COMMIT_LENGTH] for repo in ISSUE_REPOS)
        builds = wheel_builds(env.runner, env.now - WHEELS_AGE)
        title = f"wheels {commits}"  # the `run-name` of wheels.yml
        last = newest_wheels(builds)
        names = artifact_names(env.runner, last.id) if last and last.title == title else set()
        needed, reason = check_wheels(title, builds, "wheel-upstream" in names, env.now)
        if needed:
            start_wheels(env.runner, commits)
    except GhError as e:
        # GitHub shows this line on the page of the run. The error holds no text of others.
        print(f"::warning::{alert.NOT_CHECKED}: {e}")
        return
    print(f"{'Building wheels' if needed else 'Wheels not built'}: {reason}.")


def _report_stuck(
    hub: GitHub, issues: list[OpenIssue], entries: list[Entry], env: Env
) -> None:
    waiting = stuck(issues, entries, env.now)
    # A maintainer may have taken the label away since.
    given_up = [
        s
        for s in dropped(issues, entries, env.now)
        if not hub.had_label(s.repo, s.number, "needs-human", s.since)
    ]
    if not waiting and not given_up:
        return
    if open_alert(env.runner, alert.MARKER, alert.TITLE, alert.text(waiting, given_up)):
        print(
            f"Opened an issue in this repository: {len(waiting)} reports are stuck, "
            f"and {len(given_up)} were given up without a word."
        )


def _keep_schedule_alive(env: Env) -> None:
    """GitHub disables the timer of scan.yml after 60 days without activity.

    One scan a day falls into these ten minutes, or none if GitHub is late.
    """
    if env.now.hour == 3 and 30 <= env.now.minute < 40:
        enable_workflow(env.runner, "scan.yml")


def _triage_since() -> datetime:
    """The time in TRIAGE_SINCE. Without it, the whole backlog would be triaged."""
    try:
        since = datetime.fromisoformat(os.environ.get("TRIAGE_SINCE", ""))
    except ValueError:
        since = None
    if since is None or since.utcoffset() != timedelta(0):
        raise CommandError("TRIAGE_SINCE must be a UTC time such as 2026-12-17T12:00:00Z")
    return since


def _status(args: argparse.Namespace, env: Env) -> None:
    """write the summary for the dashboard to the branch `state`, if it has changed"""
    # In the workflow it is always set, but empty if the repository variable does not exist.
    if not args.out and "PIPELINE_ENABLED" not in os.environ:
        raise CommandError("PIPELINE_ENABLED is not set, so use --out to write to a file")
    config = load_config(CONFIG_FILE)
    hub = GitHub(config, runner=env.runner)
    found = dashboard.build(
        [issue for repo in config.repos for issue in hub.open_issues(repo)],
        State(runner=env.runner).load_entries(),
        find_alert(env.runner, alert.MARKER),
        _switched_on(),
        config,
        env.now,
    )
    if args.out:
        args.out.write_text(dashboard.to_text(found), encoding="utf-8")
    else:
        print(dashboard.save(env.runner, found, env.now))


# --- the record of runs ---


def _update(env: Env, change: Callable[[list[Entry]], list[Entry]]) -> None:
    """Apply `change` to the saved triage runs."""
    state = State(runner=env.runner)
    _change(env, state.load_entries, lambda after: state.save_entries(after, env.now), change)


def _update_sets(env: Env, change: Callable[[list[FixSet]], list[FixSet]]) -> None:
    """Apply `change` to the saved sets of fixes."""
    sets = Sets(runner=env.runner)
    _change(env, sets.load_sets, sets.save_sets, change)


def _read_bump(env: Env) -> tuple[bump.Bump | None, bool]:
    """The recorded bump, and whether the record can be read: a damaged one stops only the bump."""
    try:
        return next(iter(loop.Bumps(runner=env.runner).load_bumps()), None), True
    except (StateError, GhError) as e:
        print(f"Nothing is done for the bump: {e}")
        return None, False


def _update_bump(env: Env, change: Callable[[bump.Bump | None], bump.Bump | None]) -> None:
    """Apply `change` to the saved bump."""
    record = loop.Bumps(runner=env.runner)

    def apply(bumps: list[bump.Bump]) -> list[bump.Bump]:
        new = change(bumps[0] if bumps else None)
        return [new] if new else []

    _change(env, record.load_bumps, record.save_bumps, apply)


def _save_bump(env: Env, before: bump.Bump | None, new: bump.Bump | None) -> bool:
    """Save the bump unless another run has changed it since it was read. Whether it is saved."""
    found: list[bool] = []

    def change(b: bump.Bump | None) -> bump.Bump | None:
        found[:] = [b == before]
        return new if found[0] else b

    try:
        _update_bump(env, change)
    except (StateError, GhError, CommandError) as e:
        print(f"Nothing is done for the bump: {e}")
        return False
    if not found[0]:
        print("Nothing is done for the bump: another run changed it.")
    return found[0]


def _change[T](
    env: Env,
    load: Callable[[], list[T]],
    save: Callable[[list[T]], None],
    change: Callable[[list[T]], list[T]],
) -> None:
    """Apply `change` to a record, again on the new one if another run saved first.

    A save may work although its answer is lost. The next try then names a version that is
    gone, which is a conflict, or all tries end with an error. So after both we look whether
    the change is there, because it must not be made again.
    """
    gone: list[T] = []  # what the last try took away and added
    new: list[T] = []

    def is_saved(items: list[T]) -> bool:
        if not gone and not new:
            return False
        return all(i in items for i in new) and not any(i in items for i in gone)

    for attempt in range(SAVE_ATTEMPTS):
        if attempt:
            env.sleep(random.uniform(*RETRY_SECONDS))
        before = load()
        if is_saved(before):
            return
        after = change(before)
        if after == before:
            return
        gone = [i for i in before if i not in after]
        new = [i for i in after if i not in before]
        try:
            save(after)
            return
        except StateConflict:
            continue
        except GhError as e:
            if e.status and e.status < 500:
                raise
            try:
                if is_saved(load()):
                    return
            except (GhError, StateError):
                pass  # the first error says more
            raise
    raise CommandError("the state was changed by another run on every attempt to save it")


def _init_state(args: argparse.Namespace, env: Env) -> None:
    """create the empty records of triage runs and of sets of fixes, if they are missing"""
    created = 0
    for record in (State(runner=env.runner), Sets(runner=env.runner)):
        try:
            record.create()
        except StateError as e:
            print(e, file=sys.stderr)
            continue
        created += 1
        print(f"Created an empty {record.file}.")
    if not created:
        raise CommandError("nothing was created")


def _admit(args: argparse.Namespace, env: Env) -> None:
    """decide whether a triage may start, and record it"""
    start, reason = _decide(args, env)
    _output(start=_true_or_false(start))
    print(f"{'Started' if start else 'Not started'}: {reason}.")


def _decide(args: argparse.Namespace, env: Env) -> tuple[bool, str]:
    if not args.dry_run and not _switched_on():
        return False, "the pipeline is switched off"
    by_rule = not args.dry_run and not args.manual
    since = _triage_since() if by_rule else None
    config = load_config(CONFIG_FILE)
    hub = GitHub(config, runner=env.runner)
    reason = skip_reason(hub.issue(args.repo, args.number))
    if reason:
        return False, reason
    if args.dry_run:
        return True, "this is a dry run"

    issue = hub.open_issue(args.repo, args.number)
    reply = hub.last_reply(issue) if by_rule and issue.labels & ASKING_LABELS else None
    start, why = False, ""

    def change(entries: list[Entry]) -> list[Entry]:
        nonlocal start, why
        own = entries_of(entries, args.repo, args.number)
        # An earlier run may have done the work since this one was asked for.
        if by_rule:
            start, why = check(issue, own, reply, since, env.now)
        else:
            start, why = check_running(own, env.now)
        if not start:
            return entries
        start = may_start(entries, issue.author, env.now, config)
        waiting = [e for e in own if e.status == "waiting"]
        if start:
            started = Entry(args.repo, args.number, issue.author, env.now, "started")
            return [e for e in entries if e not in waiting] + [started]
        why = "over the limit of the day, so it waits"
        if waiting:
            return entries
        return [*entries, Entry(args.repo, args.number, issue.author, env.now, "waiting")]

    _update(env, change)
    return start, "started by a person" if start and args.manual else why


def _finish(args: argparse.Namespace, env: Env) -> None:
    """record how a triage that was started has ended"""
    status = "blocked" if args.result == "waiting" else args.result
    if status == "failed":
        hub = GitHub(load_config(CONFIG_FILE), runner=env.runner)
        try:
            if skip_reason(hub.issue(args.repo, args.number)):
                status = "skipped"  # nobody could be told, so it starts again when it is open
        except GhError:
            print("The issue could not be read, so the failure counts.")
    giving_up = False

    def change(entries: list[Entry]) -> list[Entry]:
        nonlocal giving_up
        own = sorted(entries_of(entries, args.repo, args.number), key=lambda e: e.at)
        waiting = [e for e in own if e.status == "waiting"]
        runs = [e for e in own if e.status != "waiting"]
        # A person can start the failed jobs of a run again, so the run may have ended before.
        if not runs or runs[-1].status in ("done", "fixed"):
            raise CommandError("the issue has no started entry")
        ended = replace(runs[-1], status=status)
        if status in ("done", "fixed"):
            ended = replace(ended, kind=args.kind, outcome=args.outcome)
        failures = failures_in_a_row([*runs[:-1], ended])
        giving_up = status == "failed" and failures >= FAILURES_TO_GIVE_UP
        again = status in ("failed", "blocked") and not giving_up
        entries = [ended if e is runs[-1] else e for e in entries if again or e not in waiting]
        if again and not waiting:
            entries.append(Entry(args.repo, args.number, ended.reporter, env.now, "waiting"))
        return entries

    _update(env, change)
    _output(give_up=_true_or_false(giving_up))


def _backfill_kinds(args: argparse.Namespace, env: Env) -> None:
    """give the entries of triages from before the kind was recorded their kind and outcome"""
    found: dict[Entry, tuple[Kind, Outcome]] = {}
    oldest = env.now - ARTIFACTS_KEPT  # the artifacts of an older triage are gone
    todo = [
        e for e in State(runner=env.runner).load_entries()
        if e.status in ("done", "fixed") and e.kind is None and e.at >= oldest
    ]
    for e in sorted(todo, key=lambda e: e.at, reverse=True):
        if len(found) >= args.limit:
            break
        try:
            verdict = _old_verdict(env, e)
        except (GhError, InvalidAnswer) as error:
            print(f"Left out {e.repo} {e.number}: {error}")
            continue
        if verdict:
            found[e] = verdict
    if not found:
        print("No entry could be filled.")
        return

    def change(entries: list[Entry]) -> list[Entry]:
        return [
            replace(e, kind=found[e][0], outcome=found[e][1]) if e in found and e.kind is None else e
            for e in entries
        ]

    _update(env, change)
    print(f"Filled {len(found)} entries.")


def _old_verdict(env: Env, e: Entry) -> tuple[Kind, Outcome] | None:
    """The kind of the report and the outcome of the newest triage of the issue that has them."""
    title = f"triage {e.repo} {e.number}"
    for run in finished_triages(env.runner, title, env.now - ARTIFACTS_KEPT)[:RUNS_TO_TRY]:
        names = artifact_names(env.runner, run)
        if "read" not in names:
            continue
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            download_artifact(env.runner, run, "read", folder / "read")
            raw = _read_answer(folder / "read" / "read.json")
            if "judge" in names:
                # Only the outcome: triages from before 17 December 15:00 UTC lack other fields.
                download_artifact(env.runner, run, "judge", folder / "judge")
                kind, outcome = _json_field(raw, "kind"), _json_field(
                    _read_answer(folder / "judge" / "judge.json"), "outcome"
                )
            else:
                # Only the kind: older reads lack fields that the schema asks for today.
                kind = _json_field(raw, "kind")
                outcome = _WITHOUT_RUN.get(kind) if isinstance(kind, str) else None
        if kind in get_args(Kind) and outcome in get_args(Outcome) and outcome != "script_invalid":
            return kind, outcome  # type: ignore[return-value]
    return None


# The outcome of a report that never reaches a run, as `verdict_without_run` gives it.
_WITHOUT_RUN = {
    "too_thin": "not_reproduced",
    "not_a_bug": "not_a_bug",
    "needs_private_or_large_data": "needs_private_or_large_data",
}


def _json_field(raw: str, name: str) -> Any:
    try:
        data = json.loads(raw)
    except ValueError:
        raise InvalidAnswer("an artifact is not JSON") from None
    return data.get(name) if isinstance(data, dict) else None


# --- Claude's input and answer ---


def _last_attempt(args: argparse.Namespace, env: Env) -> None:
    """write the last script for the issue to a JSON file, if it did not work"""
    # Only a help for Claude, so a problem here does not stop the triage. The messages of
    # these errors hold nothing from GitHub's answer or the artifacts.
    try:
        attempt = _find_attempt(args, env)
    except (GhError, InvalidAnswer) as e:
        print(f"The last triage could not be read, so this one starts without it: {e}")
        return
    if attempt is None:
        print("There is no failed script.")
        return
    room = PROMPT_ROOM - _env_bytes(args.issue.read_text(encoding="utf-8"))
    for part in (1, 2, 4):
        text = _json(attempt.shown(part))
        if _env_bytes(text) <= room:
            args.out.write_text(text, encoding="utf-8")
            print("Found a script that did not work.")
            return
    print("Found a script that did not work, but the issue leaves no room for it.")


def _env_bytes(text: str) -> int:
    """What the text takes in the variable with the inputs of Claude's action."""
    return len(json.dumps(text).encode())


@dataclass(frozen=True)
class Attempt:
    """A script that did not work, and what is known about it."""

    script: str
    crate: str | None
    result: Status  # on master, as the output
    output: str
    reason: str | None  # of the judge

    def shown(self, part: int) -> dict[str, str | None]:
        """The fields for Claude, cut to the limits divided by `part`."""
        script = _cut(self.script, SCRIPT_LIMIT // part)
        reason = self.reason and _cut(self.reason, REASON_LIMIT // part)
        limit = OUTPUT_LIMIT // part
        return {
            "script": script,
            "crate": self.crate,
            "result": self.result,
            "output": _cut(self.output[-limit:][::-1], limit)[::-1],  # the end
            "reason": reason,
            "note": None if (script, reason) == (self.script, self.reason) else ATTEMPT_CUT_NOTE,
        }


def _find_attempt(args: argparse.Namespace, env: Env) -> Attempt | None:
    # The name that triage.yml gives to its runs.
    title = f"triage {args.repo} {args.number}{' (dry run)' if args.dry_run else ''}"
    runs = finished_triages(env.runner, title, env.now - ARTIFACTS_KEPT)
    for run in runs[:RUNS_TO_TRY]:
        names = artifact_names(env.runner, run)
        # Without these two no script ran, for example because Claude gave no answer.
        if {"read", "run-master"} <= names:
            # `judge` is there if the job worked at its second try.
            judged = "script-invalid" in names and "judge" not in names
            return _read_attempt(env.runner, run, args.repo, judged)
    return None


def _read_attempt(runner: Runner, run: int, repo: str, judged: bool) -> Attempt | None:
    """The script of a run, or None if it worked. `judged`: the judge said that it did not."""
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        download_artifact(runner, run, "run-master", folder / "runs")
        master = _read_run(folder / "runs", "master")
        if not judged and master.status != "error":
            return None
        download_artifact(runner, run, "read", folder / "read")
        read = parse_read(_read_answer(folder / "read" / "read.json"), repo)
        reason = None
        if judged:
            download_artifact(runner, run, "script-invalid", folder / "judge")
            reason = parse_judge(
                _read_answer(folder / "judge" / "judge.json"), [], repo, read.kind
            ).summary
    return Attempt(read.script, read.crate, master.status, master.output, reason)


def _fetch(args: argparse.Namespace, env: Env) -> None:
    """write the issue and its comments to a JSON file, and give the id of the last reply"""
    hub = GitHub(load_config(CONFIG_FILE), args.login, env.runner)
    issue = hub.issue(args.repo, args.number)
    comments = [c for c in hub.comments(args.repo, args.number) if not hub.is_own(c, MARKER)]
    args.out.write_text(_report(args.repo, issue, comments), encoding="utf-8")
    replies = [c.id for c in comments if c.author == issue.author]
    _output(last_reply=f"{max(replies):d}" if replies else "")


def _report(repo: str, issue: Issue, comments: list[Comment]) -> str:
    body = _cut(issue.body, FETCH_BODY_LIMIT)
    data = {
        "repo": repo,
        "number": issue.number,
        "author": issue.author,
        "title": issue.title,
        "labels": sorted(issue.labels),
        "note": CUT_NOTE,
        "body": body,
        "comments": [],
    }
    left = FETCH_LIMIT - len(_json(data))
    cut = body != issue.body
    # The newest comments matter most: they answer the questions of a triage.
    for c in reversed(comments):
        left -= len(_json({"author": c.author, "body": ""})) + len(", ")
        text = _cut(c.body, left)
        if text or not c.body and left >= 0:
            data["comments"].insert(0, {"author": c.author, "body": text})
        if text != c.body or left < 0:
            cut = True
            break
        left -= _json_length(text)
    if not cut:
        data["note"] = None
    return _json(data)


# Claude Code replaces @path in a prompt by the file, even without any tools,
# and tags could look like parts of the prompt.
_ESCAPES = str.maketrans({c: f"\\u{ord(c):04x}" for c in "@<>"})


def _json(value: object) -> str:
    """The value in JSON, as one line of ASCII without @, < and >."""
    text = json.dumps(value, ensure_ascii=False)
    text = text.encode("utf-8", "replace").decode()  # half a surrogate pair is not a character
    return json.dumps(json.loads(text)).translate(_ESCAPES)


def _json_length(text: str) -> int:
    return len(_json(text)) - 2


def _cut(text: str, limit: int) -> str:
    """The start of the text that takes at most `limit` characters in JSON."""
    if _json_length(text) <= limit:
        return text
    used = 0
    for i, char in enumerate(text):
        used += _json_length(char)
        if used > limit:
            return text[:i]
    return text


def _read_answer(file: Path) -> str:
    try:
        return file.read_bytes().decode()
    except UnicodeDecodeError:
        raise InvalidAnswer("answer is not valid UTF-8") from None
    except OSError:
        raise InvalidAnswer("there is no readable answer file") from None


def _check_read(args: argparse.Namespace, env: Env) -> None:
    """check Claude's reading of the issue and write the script for the next job"""
    read = parse_read(_read_answer(args.answer), args.repo)
    has_script = read.kind in ("bug", "feature")
    _output(
        run=_true_or_false(has_script),
        repeat=str(read.repeat),
        crate=read.crate or "",
    )
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "read.json").write_text(json.dumps(asdict(read)), encoding="utf-8")
    if has_script:
        name = "script.py" if args.repo == "polars-bio" else "script.rs"
        (args.out / name).write_bytes(read.script.encode())


# --- the result ---


def _read_run(folder: Path, target: Target) -> Run:
    def text(name: str) -> str:
        file = folder / target / name
        return file.read_text(encoding="utf-8", errors="replace") if file.is_file() else ""

    status = text("status").strip()
    if status not in get_args(Status):
        status = "unavailable"
    return Run(target, status, text("output.txt"))


@dataclass(frozen=True)
class Result:
    """What the earlier jobs found, after all checks."""

    verdict: Verdict
    runs: list[Run]
    read: ReadResult
    versions: Versions | None


def _result(args: argparse.Namespace) -> Result:
    read = parse_read(_read_answer(args.read), args.repo)
    if args.judge:
        if not args.versions:
            raise CommandError("a judge answer needs the versions that were tested")
        runs = [_read_run(args.runs, target) for target in get_args(Target)]
        verdict = parse_judge(_read_answer(args.judge), runs, args.repo, read.kind)
        return Result(verdict, runs, read, load(args.versions, args.repo))
    verdict = verdict_without_run(read)
    if verdict is None:
        raise CommandError("a report with a script needs a judge answer")
    return Result(verdict, [], read, None)


def _comment(
    args: argparse.Namespace, env: Env, r: Result, dry_run: bool, last_reply: int = 0
) -> str | None:
    if r.verdict.outcome == "script_invalid":
        raise CommandError("the script did not test the report, so it needs a new script")
    hub = GitHub(load_config(CONFIG_FILE), args.login, env.runner)
    return publish(
        hub,
        args.repo,
        args.number,
        r.verdict,
        r.runs,
        r.read,
        args.run_url,
        dry_run,
        r.versions,
        last_reply,
    )


def _check_judge(args: argparse.Namespace, env: Env) -> None:
    """check Claude's verdict, as `publish` does, without writing it anywhere"""
    result = _result(args)
    if result.verdict.outcome == "script_invalid":
        _append("GITHUB_STEP_SUMMARY", script_invalid(result.verdict))
        _output(script_invalid="true")  # the workflow keeps the answer for the next triage
    _comment(args, env, result, dry_run=True)
    print("The verdict can be published.")


def record_of(verdict: Verdict, text: str | None) -> str:
    """What `finish` has to record after `publish`."""
    if text is None:
        return "skipped"  # the issue is triaged again when it is open again
    return "fixed" if verdict.outcome == "fixed_in_release" else "done"


def _publish(args: argparse.Namespace, env: Env) -> None:
    """write the verdict to the issue"""
    result = _result(args)
    verdict = result.verdict
    text = _comment(args, env, result, args.dry_run, args.last_reply)
    if args.dry_run:
        repos = ", ".join(verdict.repos) or "none"
        found = f"Outcome: {verdict.outcome}. Size: {verdict.size or 'none'}. Repos: {repos}."
        text = text or "Nothing would be written to this issue.\n"
        _append("GITHUB_STEP_SUMMARY", f"{found}\n\n{text}")
    else:
        _output(result=record_of(verdict, text))
        if text is not None:  # otherwise nothing was published, and the issue is triaged again
            _output_text("kind", result.read.kind, r"[a-z_]{1,40}")
            _output_text("outcome", verdict.outcome, r"[a-z_]{1,40}")
        print("Comment written." if text else "No comment written.")


def _give_up(args: argparse.Namespace, env: Env) -> None:
    """tell the reporter that a maintainer takes over"""
    hub = GitHub(load_config(CONFIG_FILE), args.login, env.runner)
    written = give_up(hub, args.repo, args.number, args.run_url)
    print("Comment written." if written else "No comment written.")


# --- sets of fixes: scan.yml, fix.yml and review.yml ---

SETS_ALERT_MARKER = "<!-- bug-pipeline:sets-stuck -->"
SETS_ALERT_TITLE = "Fixes are stuck"
BUMP_ALERT_TITLE = "The bump of formats in functions stopped"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _fix_commands(add: Callable[..., argparse.ArgumentParser]) -> None:
    p = add("sets", _sets, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True, help="what the job with the App's key does")

    p = add("sets-checks", _sets_checks, repo=False, number=False)
    p.add_argument("--out", type=Path, required=True, help="the checks that the job with the App's key reports")

    p = add("sets-released", _sets_released, repo=False, number=False)
    p.add_argument("--out", type=Path, required=True, help="the issues that the job with the App's key closes")

    p = add("sets-steps", _sets_steps, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--checks", type=Path)
    p.add_argument("--done", type=Path, required=True)
    p.add_argument("--login", required=True)

    p = add("sets-record", _sets_record, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--done", type=Path, required=True)

    p = add("fix-admit", _fix_admit)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true", help="a person started this")
    p.add_argument("--update", action="store_true", help="no round: only bring the set up to date with master")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--round", type=Path, help="for the artifact `fix` of an update")
    p.add_argument("--wheels", type=Path, required=True, help="for the wheels of wheels.yml")
    p.add_argument("--login", required=True)

    p = add("fix-check", _fix_check, repo=False, number=False)
    p.add_argument("--input", type=Path, required=True, help="the artifact of `fix-admit`")
    p.add_argument("--answer", type=Path, required=True)
    p.add_argument("--patches", type=Path, required=True)
    p.add_argument("--clean", type=Path, required=True, help="the clean git folders")
    p.add_argument("--hidden", type=int, default=0, help="new files that .gitignore hides")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--dry-run", action="store_true")

    p = add("fix-proof", _fix_proof, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--runs", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)

    p = add("fix-tell", _fix_tell, repo=False, number=False)
    p.add_argument("--round", type=Path, required=True, help="the artifact `fix`")
    p.add_argument("--result", required=True)
    p.add_argument("--login", required=True)

    p = add("fix-refused", _fix_refused)
    p.add_argument("--started", type=_started, required=True)
    p.add_argument("--handed", choices=("true", "false"), required=True)

    p = add("fix-finish", _fix_finish)
    p.add_argument("--started", type=_started, required=True)
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--result", required=True)
    p.add_argument("--heads", type=Path, required=True, help="the artifacts heads-*")
    p.add_argument("--proof", type=Path, required=True, help="the artifact `proof`; it may be missing")
    p.add_argument("--size", choices=("s", "m", ""), default="")
    p.add_argument("--told", choices=("true", "false", ""), default="")
    p.add_argument("--refused", choices=("", *PUSH_REFUSALS), default="", help="why a push was refused")

    p = add("review-admit", _review_admit)
    p.add_argument("--ask", choices=("both", "claude", "codex"), required=True)
    p.add_argument("--manual", action="store_true")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--login", required=True)

    p = add("review-diffs", _review_diffs, repo=False, number=False)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--diffs", type=Path, required=True)

    p = add("review-check", _review_check, repo=False, number=False)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--answer", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)

    p = add("review-gates", _review_gates, repo=False, number=False)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--review", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)

    p = add("review-publish", _review_publish, repo=False, number=False)
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--review", type=Path, required=True)
    p.add_argument("--gates", type=Path, required=True, help="the artifact `gates`; it may be missing")
    p.add_argument("--runs-url", required=True, help="the address of the runs of this repository")
    p.add_argument("--login", required=True)

    p = add("review-finish", _review_finish)
    p.add_argument("--started", type=_started, required=True)
    p.add_argument("--waiting", choices=("true", "false", ""), default="")

    p = add("land-admit", _land_admit)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true", help="a person started this")
    p.add_argument("--out", type=Path, required=True)

    p = add("land-round", _land_round, repo=False, number=False)
    p.add_argument("--land", type=Path, required=True, help="the artifact of `land-admit`")
    p.add_argument("--pushed", type=Path, required=True, help="the folder with heads.json of the push")
    p.add_argument("--work", type=Path, required=True, help="an empty folder for git")
    p.add_argument("--out", type=Path, required=True, help="the artifact `fix` for prove.yml")
    p.add_argument("--record", type=Path, required=True, help="heads.json with the digest of the patches")

    p = add("bump-admit", _bump_admit, repo=False, number=False)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true", help="a person started this")

    p = add("bump-finish", _bump_finish, repo=False, number=False)
    p.add_argument("--started", type=_started, required=True)
    p.add_argument("--made", type=Path, required=True, help="the artifact of the push; it may be missing")

    p = add("land-finish", _land_finish)
    p.add_argument("--started", type=_started, required=True)
    p.add_argument("--heads", type=Path, required=True, help="the artifacts heads-*")
    p.add_argument("--proof", type=Path, required=True, help="the artifact `proof`; it may be missing")


def _started(text: str) -> datetime:
    """A time as `_microseconds` writes it to a step output."""
    if not re.fullmatch(r"[0-9]{1,20}", text):
        raise argparse.ArgumentTypeError("not a time")
    return _EPOCH + timedelta(microseconds=int(text))


def _microseconds(at: datetime) -> str:
    return str((at - _EPOCH) // timedelta(microseconds=1))


def _output_text(name: str, value: str, pattern: str) -> None:
    """A step output that `_output` does not allow, checked against its own pattern."""
    if "\n" in value or not re.fullmatch(pattern, value):
        raise ValueError("an output value has an unexpected shape")
    _append("GITHUB_OUTPUT", f"{name}={value}\n")


def _write_json(file: Path, value: Any) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")


def _fixes_enabled() -> bool:
    return os.environ.get("FIXES_ENABLED") == "true"


def _landing_enabled() -> bool:
    return os.environ.get("LANDING_ENABLED") == "true"


# The scan of sets: three jobs, because only one of them has the App's key.


def _sets(args: argparse.Namespace, env: Env) -> None:
    """decide the next step of every open set, record it and start the runs"""
    args.plan.parent.mkdir(parents=True, exist_ok=True)
    args.plan.write_text("[]\n", encoding="utf-8")
    if not _switched_on():
        print("Nothing done: the pipeline is switched off.")
        return
    config = load_config(CONFIG_FILE)
    r = loop.Reader(config, env.runner)
    loaded = Sets(runner=env.runner).load_sets()
    seen: dict[tuple[str, int], tuple[FixSet, loop.Seen]] = {}
    ended: dict[tuple[str, int], loop.Ended] = {}
    for s in loaded:
        if s.status == "closed":
            continue
        try:
            found, facts = loop.look(r, s, config, env.now, landing=_landing_enabled())
        except GhError as e:
            print(f"Left out {s.issue_repo} {s.number}: {e}")
            continue
        if found:
            ended[s.issue_repo, s.number] = found
        seen[s.issue_repo, s.number] = (s, facts)
    new: list[loop.Candidate] = []
    base = None
    if _fixes_enabled():
        issues = [i for repo in config.repos for i in r.open_issues(repo)]
        new = loop.new_candidates(r, issues, loaded, config, env.now)
        if new:
            base = {repo: r.newest(repo) for repo in ISSUE_REPOS}
    else:
        print("No new set starts: FIXES_ENABLED is not true.")
    with_bump = _look_for_bump(env, r, config)
    planned: list[loop.Plan] = []

    def change(sets: list[FixSet]) -> list[FixSet]:
        planned[:] = [
            loop.plan(
                sets, seen, ended, config, env.now, new, base, landing=_landing_enabled(), with_bump=with_bump
            )
        ]  # fmt: skip
        return planned[0].sets

    _update_sets(env, change)
    if not planned:
        return
    result = planned[0]
    for line in result.lines:
        print(line)
    args.plan.write_text(loop.actions_json(result.actions), encoding="utf-8")
    for start in result.starts:
        try:
            start_workflow(env.runner, start.file, dict(start.inputs))
        except GhError as e:
            # The set is recorded as started; after 15 minutes without a run it counts as failed.
            print(f"::warning::{start.file} for {start.inputs['repo']} {start.inputs['number']} did not start: {e}")
    stuck_now = stuck_sets(result.sets, env.now)
    if stuck_now and open_alert(env.runner, SETS_ALERT_MARKER, SETS_ALERT_TITLE, _sets_alert(stuck_now)):
        print(f"Opened an issue in this repository: {len(stuck_now)} sets are stuck.")
    has_step = False
    if with_bump is not None:
        try:
            has_step = _go_on_with_bump(env, with_bump, result, config, args.plan)
        except Exception as e:  # whatever it is: the steps of the sets are planned and must be done
            print(f"::warning::Left out the bump: {type(e).__name__}")
    _output(steps=_true_or_false(bool(result.actions) or has_step))


def _look_for_bump(env: Env, r: "loop.Reader", config: Any) -> "loop.BumpSeen | None":
    last, there = _read_bump(env)
    if not there:
        return None
    try:
        return loop.look_for_bump(r, last, config, env.now, _landing_enabled())
    except (GhError, KeyError, TypeError, ValueError) as e:  # an answer of an unknown form too
        print(f"Left out the bump: {e if isinstance(e, GhError) else type(e).__name__}")
        return None


def _go_on_with_bump(env: Env, seen: "loop.BumpSeen", result: "loop.Plan", config: Any, plan: Path) -> bool:
    """Record what the scan decided about the bump, and only then do it. Whether the App has a step,
    which is in bump.json beside the plan."""
    b = result.bump
    if b is None or not _save_bump(env, seen.last, b):
        return False
    if start := result.bump_start:
        try:
            start_workflow(env.runner, start.file, dict(start.inputs))
        except GhError as e:  # as for a set: it is recorded as started, and counts as lost soon
            print(f"::warning::{start.file} did not start: {e}")
    if b.stopping and b.pr is None:  # there is no PR for a comment
        try:
            open_alert(env.runner, bump.alert_marker(b), BUMP_ALERT_TITLE, bump.alert_text(b, config))
        except GhError as e:
            print(f"::warning::The issue about the bump was not opened: {e}")
        else:
            _save_bump(env, b, bump.stopped(b))
    if result.bump_step is None:
        return False
    _write_json(plan.with_name("bump.json"), bump.action_json(result.bump_step))
    return True


def _sets_checks(args: argparse.Namespace, env: Env) -> None:
    """find the checks to report on the open PRs, also while landing is off: the rulesets ask for them"""
    # A command of its own, after `sets`: it may take minutes, or fail, and no step of a set may be lost then.
    if not _switched_on():
        print("Nothing done: the pipeline is switched off.")
        return
    config = load_config(CONFIG_FILE)
    sets, (last, _) = Sets(runner=env.runner).load_sets(), _read_bump(env)
    queue: list[loop.Queued] = []
    checks, lines = loop.due_checks(loop.Reader(config, env.runner), sets, config, last, queue)
    for line in lines:
        print(line)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(loop.reports_json(checks), encoding="utf-8")
    if queue:
        args.out.with_name(QUEUE_FILE).write_text(loop.queue_json(queue), encoding="utf-8")
    _output(due=_true_or_false(bool(checks or queue)))


def _sets_released(args: argparse.Namespace, env: Env) -> None:
    """find the fixed issues to close, because a release has the fix"""
    # A command of its own, as `sets-checks`: PyPI may hang, and no other step may be lost then.
    if not _switched_on():
        print("Nothing done: the pipeline is switched off.")
        return
    config = load_config(CONFIG_FILE)
    sets = Sets(runner=env.runner).load_sets()
    found = loop.look_for_release(loop.Reader(config, env.runner), sets, config, env.now)
    for line in found.lines:
        print(line)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(release.actions_json(found.actions), encoding="utf-8")
    _output(due=_true_or_false(bool(found.actions)))
    if found.notes:
        _update_sets(env, lambda sets: release.noted(sets, found.notes))


def _sets_alert(found: list[Stuck]) -> str:
    lines = [f"- {s.repo} {s.number}, since {s.since:%Y-%m-%d %H:%M} UTC" for s in found[: alert.SHOWN]]
    return "\n\n".join([
        SETS_ALERT_MARKER,
        "Claude gave no answer to the runs of these sets of fixes for more than 24 hours:",
        "\n".join(lines),
        "They are tried again every 6 hours by themselves. Claude's usage limit may be reached, or its "
        "login has expired (see `docs/setup.md`). Close this issue when that is done.",
    ]) + "\n"  # fmt: skip


def _sets_steps(args: argparse.Namespace, env: Env) -> None:
    """carry out the steps that need the App: checks, comments, labels, drafts and the merge queue"""
    actions = loop.actions_from_json(args.plan.read_text(encoding="utf-8"))
    config = load_config(CONFIG_FILE)
    writer = loop.Writer(config, args.login, env.runner)
    if args.checks and args.checks.is_file():  # before a PR is queued: the queue asks for them
        try:
            checks = loop.reports_from_json(args.checks.read_text(encoding="utf-8"))
            print(f"Reported {loop.report_checks(writer, checks)} of {len(checks)} checks.")
        except Exception as e:  # whatever it is, the steps of the sets go on
            print(f"No checks were reported any further: {type(e).__name__}.")
        # After the checks: the queue asks for them. Not a PR of a set, so the record has nothing.
        queued = args.checks.with_name(QUEUE_FILE)
        if queued.is_file():
            try:
                found = loop.queue_from_json(queued.read_text(encoding="utf-8"))
                print(f"Put {loop.queue_labelled(writer, found)} of {len(found)} PRs with approved:merge into the merge queue.")
            except Exception as e:
                print(f"No PR with approved:merge was put into the merge queue: {type(e).__name__}.")
    errors: dict[int, str] = {}
    only = loop.recorded(actions, Sets(runner=env.runner).load_sets()) if actions else set()
    done = loop.carry_out(writer, actions, env.now, errors, only)
    args.done.parent.mkdir(parents=True, exist_ok=True)
    args.done.write_text(loop.done_json(done, errors) + "\n", encoding="utf-8")
    print(f"Carried out {len(done)} of {len(actions)} steps.")
    worked = _bump_step(env, writer, args.plan.with_name("bump.json"), args.done.with_name("bump.json"))
    closed = _close_released(env, writer, args.plan.with_name(RELEASED), args.done.with_name(RELEASED))
    if len(done) < len(only) or not worked or not closed:
        raise CommandError("some steps failed; the next scan takes them again")


def _bump_step(env: Env, writer: "loop.Writer", plan: Path, done: Path) -> bool:
    """Carry out the step of the bump, if there is one. False if it failed, but not if it was left
    out because the record has changed."""
    if not plan.is_file():
        return True
    action = bump.action_from_json(json.loads(plan.read_text(encoding="utf-8")))
    last, _ = _read_bump(env)
    worked, refused = loop.carry_out_bump(writer, action, [last] if last else [])
    _write_json(done, {"done": worked, "error": refused})
    return worked or last != action.bump


def _close_released(env: Env, writer: "loop.Writer", plan: Path, done: Path) -> bool:
    """Close the issues whose fix is released, after all other steps. False if something failed."""
    if not plan.is_file():
        return True
    try:
        actions = release.actions_from_json(plan.read_text(encoding="utf-8"))
        results = loop.close_released(writer, actions, Sets(runner=env.runner).load_sets()) if actions else []
    except (ValueError, GhError, StateError) as e:
        print(f"No issue was closed for a release: {type(e).__name__}.")
        return False
    done.write_text(release.results_json(results) + "\n", encoding="utf-8")
    return not any(refused for _, refused in results)


def _record_released(env: Env, plan: Path, done: Path) -> None:
    if not plan.is_file() or not done.is_file():
        return
    actions = release.actions_from_json(plan.read_text(encoding="utf-8"))
    results = release.results_from_json(done.read_text(encoding="utf-8"), len(actions))
    _update_sets(env, lambda sets: release.recorded(sets, actions, results, env.now))
    print(f"Recorded {sum(worked for worked, _ in results)} issues that were closed for a release.")


def _record_bump(env: Env, plan: Path, done: Path) -> None:
    if not plan.is_file() or not done.is_file():
        return
    action = bump.action_from_json(json.loads(plan.read_text(encoding="utf-8")))
    said = json.loads(done.read_text(encoding="utf-8"))
    if type(said.get("done")) is not bool or not isinstance(said.get("error"), str):
        raise CommandError("the record of the step of the bump is damaged")
    if _save_bump(env, action.bump, bump.action_done(action, said["done"], said["error"], env.now)):
        print(f"Recorded the step of the bump: {action.step}.")


def _sets_record(args: argparse.Namespace, env: Env) -> None:
    """record the steps that the App has carried out"""
    actions = loop.actions_from_json(args.plan.read_text(encoding="utf-8"))
    done, errors = [], {}
    if args.done.is_file():
        try:
            done, errors = loop.done_from_json(args.done.read_text(encoding="utf-8"), len(actions))
        except ValueError as e:
            raise CommandError("the list of steps that were done is damaged") from e
    config = load_config(CONFIG_FILE)
    _update_sets(env, lambda sets: loop.record_done(sets, actions, done, config, env.now, errors))
    print(f"Recorded {sum(actions[i].step in loop.APP_STEPS for i in done)} steps.")
    _record_bump(env, args.plan.with_name("bump.json"), args.done.with_name("bump.json"))
    _record_released(env, args.plan.with_name(RELEASED), args.done.with_name(RELEASED))


# fix.yml


def _fix_admit(args: argparse.Namespace, env: Env) -> None:
    """decide whether a fix round may start, record it, and write what Claude gets"""
    if not args.dry_run and not _switched_on():
        _output(start="false")
        print("Not started: the pipeline is switched off.")
        return
    config = load_config(CONFIG_FILE)
    # Only the logs of CI are read with the token of LOG_TOKEN, as it may read Actions in the PRs' repos.
    log_token = os.environ.get("LOG_TOKEN")
    hub = GitHub(config, args.login, env.runner, run_gh_as(log_token) if log_token else None)
    r = loop.Reader(config, env.runner, hub)
    issue = hub.issue(args.repo, args.number)
    if reason := skip_reason(issue):
        _output(start="false")
        print(f"Not started: {reason}.")
        return
    sizes = [label.removeprefix("size:") for label in issue.labels if label in ("size:S", "size:M")]
    size = sizes[0] if len(sizes) == 1 else None
    loaded = Sets(runner=env.runner).load_sets()
    own = [s for s in loaded if (s.issue_repo, s.number) == (args.repo, args.number)]
    if own and own[0].proposal and own[0].heads[args.repo] == own[0].proposal_head:
        proposals = specs.Proposals(config, env.runner)
        checked = proposals.implementation(hub.open_issue(args.repo, args.number), env.now)
        if not checked or (checked.head, checked.number) != (own[0].proposal_head, own[0].prs[args.repo]):
            _output(start="false")
            print("Not started: the proposal or its implementation approval could not be verified.")
            return
    elif not own and (specs.SPEC in issue.labels or specs.BUILD in issue.labels):
        _output(start="false")
        print("Only the scan may start an implementation from a proposal.")
        return
    manual = args.manual or args.dry_run
    kind = kind_of(issue)  # the kind of a set that a person starts
    if args.update:
        return _fix_update(args, env, r, config, loaded)
    base = None if own or not manual else {repo: r.newest(repo) for repo in ISSUE_REPOS}
    # First what Claude gets: if that fails, nothing is recorded.
    _, first = rounds.admit_fix(
        loaded, args.repo, args.number, manual=manual, size=size, base=base, config=config, now=env.now, kind=kind
    )
    if first.s is None:
        _output(start="false")
        print(f"Not started: {first.reason}.")
        return
    refusal = moved = None
    try:
        moved = _fix_inputs(args, env, r, hub, first.s, own[0] if own else None, config)
    except (RustFeature, Blocked) as e:
        refusal, why = str(e), "conflict" if isinstance(e, Blocked) else "rust-feature"
        if args.dry_run:
            _output(start="false", refused="false")
            print(f"Not started: {refusal}.")
            return
    # Recorded like a round that starts: `refuse` labels the issue and `fix-refused` then records
    # the hand-over, as the label goes first in every hand-over. If `refuse` fails, the round is
    # given back and the set waits like one that Claude's limit stopped: it is tried again in 6 hours.
    wheels = False if refusal else _newest_wheels(env, args.wheels)
    admitted = first
    if not args.dry_run:
        found: list[rounds.Admitted] = []

        def change(sets: list[FixSet]) -> list[FixSet]:
            changed, decided = rounds.admit_fix(
                sets, args.repo, args.number, manual=args.manual, size=size, base=base, config=config,
                now=env.now, kind=kind,
            )
            found[:] = [decided]
            return changed

        _update_sets(env, change)
        admitted = found[0] if found else first
        if admitted.s is None or admitted.s.round != first.s.round:
            _output(start="false")
            print(f"Not started: {admitted.reason or 'another run changed the set'}.")
            return
        # After a refusal that file names the files for `refuse`.
        if not refusal or why == "rust-feature":
            _write_json(args.out / "set" / "set.json", to_json(_on_base(admitted.s, moved)))
        now_there = _on_base(admitted.s, moved).conflicts
        if not refusal and admitted.s.conflicts != now_there:
            _record_conflicts(args, env, admitted.s, now_there)
    s = admitted.s
    assert s is not None and s.started is not None
    if refusal:
        _output(start="false", refused="true", refusal=why, started=_microseconds(s.started))
        print(f"Not started: {refusal}. The issue {args.repo} {args.number} goes to a maintainer.")
        return
    _output(start="true", started=_microseconds(s.started), round=str(s.round), wheels=_true_or_false(wheels))
    _output_text("local", " ".join(json.loads((args.out / "case/set.json").read_text())["local"]), r"[a-z -]*")
    print(f"Started round {s.round} of the set of {args.repo} {args.number}: {admitted.reason}.")


class Blocked(CommandError):
    """The last patch conflicts with master in a way that marks in a file cannot show."""

    def __init__(self, files: tuple[str, ...]) -> None:
        super().__init__(f"the last patch conflicts with master in {', '.join(files)}")
        self.files = files


@dataclass(frozen=True)
class Moved:
    """The last patches on the newest master: that commit of each repo, and where they conflict."""

    base: dict[str, str]
    conflicts: tuple[str, ...]


def _on_base(s: FixSet, moved: Moved | None) -> FixSet:
    """The set as this run goes on with it. The record gets the new base only with a push. Patches that
    were not moved have no conflict marks, so no file is named then."""
    return replace(s, base=moved.base, conflicts=moved.conflicts) if moved else replace(s, conflicts=())


def _record_conflicts(args: argparse.Namespace, env: Env, s: FixSet, conflicts: Sequence[str]) -> None:
    assert s.started is not None
    started = s.started
    _update_sets(env, lambda sets: rounds.update_conflicts(
        sets, args.repo, args.number, started=started, conflicts=conflicts, now=env.now
    ))  # fmt: skip


def _needs_master(env: Env, r: "loop.Reader", s: FixSet) -> bool:
    """Whether the patches must start from the newest master: GitHub cannot merge a PR of the set, or
    a branch is not where the record has it, as after an update whose end was not recorded. Nobody is
    asked if the set knows of a conflict already."""
    if s.conflicts:
        return True
    for repo, n in s.prs.items():
        if r.pull(repo, n).head != s.heads.get(repo):
            return True
        for wait in (5, 15, None):
            state = r.merge_state(repo, n)
            if state.mergeable is False:
                return True
            if state.mergeable or state.merged or wait is None:
                break
            env.sleep(wait)  # GitHub finds it out only when it is asked
    return False


def _carried(env: Env, r: "loop.Reader", s: FixSet, last: Path, out: Path, work: Path) -> Moved | None:
    """Put the patches of the last round (its artifact `fix` is in `last`) into `out`, on the newest
    master if that is needed. Else None, and nothing is written. Raises Blocked."""
    if not _needs_master(env, r, s):
        return None
    # Of that round, not of the set: the patches always fit it.
    old = from_json(json.loads((last / "set.json").read_text(encoding="utf-8"))).base
    patches = {
        repo: p for repo in loop.ORDER
        if (p := last / "patches" / f"{repo}.patch").is_file() and not p.is_symlink()
    }  # fmt: skip

    def tries(fetch: Callable[[], None]) -> None:
        for wait in (15, 30, None):
            try:
                return fetch()
            except GitError as e:
                if wait is None:
                    raise CommandError(str(e)) from e
                env.sleep(wait)

    base = {repo: r.newest(repo) for repo in ISSUE_REPOS}
    found = rounds.carry(Pulls(load_config(CONFIG_FILE), "", env.runner, work=work), old, base, patches, out, tries)
    if found.blocked:
        raise Blocked(found.blocked)
    return Moved(base, found.conflicts)


REFUSED_UPDATE = "refusal.json"  # why the checks refused an update, beside set.json in the artifact `refused`


def _fix_update(args: argparse.Namespace, env: Env, r: "loop.Reader", config: Any, loaded: list[FixSet]) -> None:
    """Write the artifact `fix` of an update: the last patches on the newest master, for the proof and
    the push. A conflict ends the update, and the scan then starts a round of Claude. If the checks
    refuse the patches, a person gets the set at once: the same patches would be refused again."""
    _, admitted = rounds.admit_fix(
        loaded, args.repo, args.number, manual=args.manual or args.dry_run, size=None, base=None, config=config,
        now=env.now, update=True,
    )  # fmt: skip
    s = admitted.s
    if s is None or s.started is None:
        _output(start="false")
        print(f"Not started: {admitted.reason}.")
        return
    started = _microseconds(s.started)
    if args.out.exists():
        shutil.rmtree(args.out)
    with tempfile.TemporaryDirectory() as temp:
        last, work, patches = Path(temp) / "last", Path(temp) / "work", Path(temp) / "patches"
        if not _last_round(env, r, s, last):
            raise CommandError("the patches of the last round are gone")
        try:
            moved = _carried(env, r, s, last / "round", patches, work)
        except Blocked as e:
            _write_json(args.out / "set" / "set.json", to_json(replace(s, conflicts=e.files)))
            _output(start="false", refused="true", refusal="conflict", started=started)
            print(f"Not started: {e}. The issue {args.repo} {args.number} goes to a maintainer.")
            return
        if moved is None or moved.conflicts:
            _record_conflicts(args, env, s, moved.conflicts if moved else ())
            _output(start="false")
            print("Not started: " + ("the patch conflicts with master, so a round follows." if moved else "GitHub can merge the PRs."))
            return
        s = _on_base(s, moved)
        # The answers to the reviews were given in the last round.
        raw = json.dumps(json.loads(_read_answer(last / "round" / "fix.json")) | {"replies": []})
        files = {repo: p for repo in loop.ORDER if (p := patches / f"{repo}.patch").is_file()}

        def refuse(why: str) -> None:
            _write_json(args.out / "set" / "set.json", to_json(s))
            _write_json(args.out / "set" / REFUSED_UPDATE, {"reason": why})
            _output(start="false", refused="true", refusal="update", started=started)
            print(f"Not started: {why}. The issue {args.repo} {args.number} goes to a maintainer.")

        if done := [repo for repo, p in files.items() if not p.stat().st_size]:
            return refuse(f"master already has all of the fix in {' and '.join(done)}")
        # The starting points as take_patch.sh leaves them: git folders, with the commit as HEAD.
        clean, gh = Path(temp) / "clean", Pulls(config, "", env.runner, work=work)
        clean.mkdir()
        for repo in {*files, "polars-bio"}:
            gh.git(repo).fetch(s.base[repo])
            gh.git(repo).set_start(s.base[repo])
            (clean / repo).symlink_to(gh.git(repo).folder / ".git")
        checked = rounds.check_fix(s, raw, [], files, clean)
        if checked.result != "fix" or checked.answer is None:
            return refuse(f"the checks refuse the last patches on the newest master: {checked.reason}")
        run = json.loads((last / "run.json").read_text(encoding="utf-8"))
        _write_json(args.out / "set" / "set.json", to_json(s))
        _write_json(args.out / "meta" / "run.json", run)  # the next update and the landing read it
        none = Path(temp) / "findings.json"
        _write_json(none, [])
        matrix = rounds.write_round(
            args.round, s, checked, files, raw, none, last / "round" / "read", run["repeat"], run["crate"]
        )
    _output(start="true", update="true", started=started, round=str(s.round), size=checked.size.lower())
    _output(wheels=_true_or_false(_newest_wheels(env, args.wheels)))
    _output(build=_true_or_false(rounds.needs_wheels(s, checked.answer)))
    _output_text("checks", json.dumps(matrix, separators=(",", ":")), r"\[.*\]")
    print(f"Started an update of the set of {args.repo} {args.number} with master.")


def _fix_inputs(
    args: argparse.Namespace, env: Env, r: "loop.Reader", hub: GitHub, s: FixSet, before: FixSet | None, config: Any
) -> Moved | None:
    """Write the artifact `input`: the set, and the files that Claude reads in case/. Returns the
    base if the last patches were moved to the newest master."""
    out = args.out
    if out.exists():
        shutil.rmtree(out)
    _write_json(out / "set" / "set.json", to_json(s))
    # The issue, with texts as lists of lines: the Read tool cuts long ones.
    issue = hub.issue(args.repo, args.number)
    comments = [c for c in hub.comments(args.repo, args.number) if c.author != args.login]
    report = json.loads(_report(args.repo, issue, comments))
    report["body"] = rounds.lines(report["body"])
    for c in report["comments"]:
        c["body"] = rounds.lines(c["body"])
    _write_json(out / "case" / "issue.json", report)
    if s.proposal:
        contract = specs.Proposals(config, env.runner).contract(s.proposal_head, s.proposal)
        _write_json(out / "case" / "proposal.json", contract)
    judged = _triage_files(env, args.repo, args.number, out, s.kind)
    moved = None
    with tempfile.TemporaryDirectory() as temp:
        findings = rounds.round_findings(r, before, config, env.now, Path(temp)) if before else []
        if before and before.fix_run and before.prs:
            got = r.artifact(before.fix_run, loop.ROUND_ARTIFACT, Path(temp) / "round")
            if not got:
                raise CommandError("the patches of the last round are gone")
            patches, carried = Path(temp) / "round" / "patches", Path(temp) / "carried"
            try:
                moved = _carried(env, r, before, Path(temp) / "round", carried, Path(temp) / "work")
            except Blocked as e:
                _write_json(out / "set" / "set.json", to_json(replace(s, conflicts=e.files)))
                raise
            for repo in loop.ORDER:
                patch = (carried if moved else patches) / f"{repo}.patch"
                if moved and patch.is_file() and not patch.stat().st_size:
                    continue  # master has all of it: git applies no empty patch
                if patch.is_file() and not patch.is_symlink():
                    (out / "case" / "patch").mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(patch, out / "case" / "patch" / f"{repo}.patch")
    _write_json(out / "case" / "findings.json", findings)
    # Also what a dry run goes on with: the base and the patches must fit each other.
    s = _on_base(s, moved)
    _write_json(out / "set" / "set.json", to_json(s))
    _write_json(out / "case" / "set.json", rounds.case_set(s, judged))
    return moved


_FEATURE_BUG_OUTCOMES = ("reproduced", "fixed_upstream")
# The triage script of these repos is Rust. With REPRO_KIND=feature a missing item counts as
# `present`; fix.yml runs the script without that kind, so a feature of them could never be proven.
_RUST_REPOS = ("formats", "functions")
RUST_FEATURE = "it is a feature request of a Rust repo, and the pipeline does not fix those by itself yet"


NOT_SHOWN_ON_MASTER = "the triage did not show on master that the feature is missing"


class RustFeature(CommandError):
    """No fix round can prove this feature request: its script is Rust, or the triage did not show on master that it is missing."""


def _triage_files(env: Env, repo: str, number: int, out: Path, kind: SetKind = "bug") -> list[str]:
    """The verdict and script of the newest triage that has both. Returns the judged repos.

    For a feature set the newest readable triage decides. It must have judged the feature
    `feature_new`, and its script must have ended `present` on master: that is the proof that the
    feature is missing. If no triage can be read, the set is refused like one that lacks the proof."""
    if kind == "feature" and repo in _RUST_REPOS:
        raise RustFeature(RUST_FEATURE)
    for run in finished_triages(env.runner, f"triage {repo} {number}", env.now - ARTIFACTS_KEPT)[:RUNS_TO_TRY]:
        if not {"read", "judge"} <= artifact_names(env.runner, run):
            continue
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            download_artifact(env.runner, run, "read", folder / "read")
            download_artifact(env.runner, run, "judge", folder / "judge")
            try:
                judge_raw = _read_answer(folder / "judge" / "judge.json")
                judge = rounds.judge_file(judge_raw)
                read = parse_read(_read_answer(folder / "read" / "read.json"), repo)
            except InvalidAnswer as e:
                print(f"Triage run {run} is skipped: its answer has an older format ({e}).")
                continue
        # A feature judged reproduced or fixed_upstream is a bug now: its script ends 42 when
        # the feature is missing or broken, as a bug script does. fix.yml has no read.json,
        # so the proof reads the script as for a bug.
        outcome = json.loads(judge_raw)["outcome"]
        if kind == "feature":
            # The newest triage that can be read decides: an older one must not prove the feature.
            if read.kind != "feature" or outcome != "feature_new" or not read.script:
                raise RustFeature(NOT_SHOWN_ON_MASTER)
            with tempfile.TemporaryDirectory() as temp:
                got = "run-master" in artifact_names(env.runner, run)
                if got:
                    download_artifact(env.runner, run, "run-master", Path(temp) / "runs")
                if not got or _read_run(Path(temp) / "runs", "master").status != "present":
                    raise RustFeature(NOT_SHOWN_ON_MASTER)
        else:
            feature_bug = read.kind == "feature" and outcome in _FEATURE_BUG_OUTCOMES
            if (read.kind != "bug" and not feature_bug) or not read.script:
                continue
            if feature_bug and repo in _RUST_REPOS:
                raise RustFeature(RUST_FEATURE)
        _write_json(out / "case" / "judge.json", judge)
        name = "script.py" if repo == "polars-bio" else "script.rs"
        (out / "case" / name).write_text(read.script, encoding="utf-8")
        (out / "read").mkdir(parents=True, exist_ok=True)
        (out / "read" / name).write_text(read.script, encoding="utf-8")
        _write_json(out / "meta" / "run.json", {"repeat": read.repeat, "crate": read.crate})
        return [str(x) for x in judge["repos"]]
    if kind == "feature":
        raise RustFeature(NOT_SHOWN_ON_MASTER)
    raise CommandError(
        f"there is no triage of this issue with a verdict and a script in today's format: re-run the triage of {repo} {number}"
    )


def _newest_wheels(env: Env, folder: Path) -> bool:
    """The wheels of the newest build of wheels.yml, if it worked. A proof can use them:
    build_wheel.sh takes one whose commits are those of a side."""
    try:
        last = newest_wheels(wheel_builds(env.runner, env.now - WHEELS_AGE))
        names = sorted(artifact_names(env.runner, last.id) & {"wheel-master", "wheel-upstream"}) if last else []
        for name in names:
            download_artifact(env.runner, last.id, name, folder / name)  # type: ignore[union-attr]
    except GhError as e:
        print(f"The wheels of wheels.yml are not used: {e}")
        return False
    return bool(names)


def _fix_check(args: argparse.Namespace, env: Env) -> None:
    """check Claude's answer and patches, and write the artifact `fix` and the plan of the proof"""
    s = from_json(json.loads((args.input / "set" / "set.json").read_text(encoding="utf-8")))
    findings_file = args.input / "case" / "findings.json"
    findings = [str(x["id"]) for x in json.loads(findings_file.read_text(encoding="utf-8"))]
    run = json.loads((args.input / "meta" / "run.json").read_text(encoding="utf-8"))
    patches = {
        repo: p for repo in loop.ORDER if (p := args.patches / f"{repo}.patch").is_file() and not p.is_symlink()
    }
    try:
        raw = _read_answer(args.answer)
    except InvalidAnswer as e:
        checked = rounds.Checked("refused", str(e), s.size)
    else:
        checked = rounds.check_fix(s, raw, findings, patches, args.clean, args.hidden)
    matrix: list[dict[str, Any]] = []
    if checked.answer is not None:
        matrix = rounds.write_round(
            args.out, s, checked, patches, raw, findings_file, args.input / "read", run["repeat"], run["crate"]
        )
    _output(result=checked.result.replace("_", "-"), size=checked.size.lower())
    _output(wheels=_true_or_false(checked.answer is not None and rounds.needs_wheels(s, checked.answer)))
    _output_text("checks", json.dumps(matrix, separators=(",", ":")), r"\[.*\]")
    summary = [f"Round {s.round}: {checked.result.replace('_', ' ')}, {checked.reason}. Size {checked.size}."]
    if args.dry_run and checked.answer is not None and checked.answer.give_up is None:
        issue = f"{load_config(CONFIG_FILE).repos[s.issue_repo]}#{s.number}"
        for repo, pr in checked.answer.prs.items():
            summary.append(f"### {repo}: {render_title(pr.title)}\n\n{render_pr_body(checked.answer, repo, issue)}")
    _append("GITHUB_STEP_SUMMARY", "\n\n".join(summary) + "\n")
    print(summary[0])
    if checked.result == "refused":
        raise CommandError(f"the answer or a patch was refused: {checked.reason}")


def render_title(title: str) -> str:
    """A title that parse_fix accepted, in a code span."""
    return f"`{title}`"


def _fix_proof(args: argparse.Namespace, env: Env) -> None:
    """collect the checks of the proof and say whether it holds"""
    planned = proof.parse_plan(args.plan.read_text(encoding="utf-8"))
    checks = proof.collect(planned, args.runs)
    found = proof.problems(checks, planned)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "proof.json").write_text(
        json.dumps([asdict(c) for c in checks], indent=2) + "\n", encoding="utf-8"
    )
    shutil.copyfile(args.plan, args.out / "plan.json")
    _write_json(args.out / "result.json", {"holds": not found})
    _output(holds=_true_or_false(not found))
    # The problems name tests of the answer, which passed its checks.
    lines = [f"- {p}" for p in found] or ["The proof holds."]
    _append("GITHUB_STEP_SUMMARY", "\n".join(["The proof:", *lines, *proof.notes(checks)]) + "\n")
    print("The proof holds." if not found else f"The proof does not hold: {len(found)} problems.")


def _fix_tell(args: argparse.Namespace, env: Env) -> None:
    """correct the size label, and hand the set over if it cannot go on"""
    config = load_config(CONFIG_FILE)
    s = from_json(json.loads((args.round / "set.json").read_text(encoding="utf-8")))
    w = loop.Writer(config, args.login, env.runner)
    told = False
    if args.result == "fix" and not s.proposal:
        label = f"size:{s.size}"
        w.add_labels(s.issue_repo, s.number, [label])
        w.remove_label(s.issue_repo, s.number, "size:S" if s.size == "M" else "size:M")
    elif args.result in ("give-up", "too-large", "rust-feature", "conflict", "update"):
        if args.result == "rust-feature":
            reason = RUST_FEATURE
        elif args.result == "update":
            why = json.loads((args.round / REFUSED_UPDATE).read_text(encoding="utf-8"))["reason"]
            if not isinstance(why, str):
                raise CommandError("the reason of the refused update is damaged")
            # The messages of the checks: no output of a command is in them.
            reason = f"the PRs could not be updated with master: {why if len(why) <= 500 else why[:500] + '…'}"
        elif args.result == "conflict":
            files = ", ".join(f"`{x}`" for x in s.conflicts[:20])
            reason = f"the last patch conflicts with master, and git cannot show that inside a file: {files}"
        elif args.result == "give-up":
            answer = parse_fix(_read_answer(args.round / "fix.json"), frozenset(ISSUE_REPOS), frozenset(
                str(x["id"]) for x in json.loads((args.round / "findings.json").read_text(encoding="utf-8"))
            ))  # fmt: skip
            reason = f"Claude found no fix of size {s.size}: {answer.give_up}"
        else:
            reason = "the fix needs more than 400 changed lines, which is size L"
            if not s.proposal:
                w.add_labels(s.issue_repo, s.number, ["size:L"])
            for label in ("size:S", "size:M"):
                w.remove_label(s.issue_repo, s.number, label)
        labels = [(s.issue_repo, s.number)] + ([(lead, s.prs[lead])] if (lead := loop.lead(s)) else [])
        for repo, n in labels:
            w.add_labels(repo, n, ["needs-human"])
        if args.result == "rust-feature":
            text = loop.refused_text(s, config)
        else:
            text = loop.hand_over_text(s, reason, loop.neutral_facts(s), config, args.result)
        w.comment_once(s.issue_repo, s.number, comment_key(s, "hand_over"), text)
        told = True
    _output(told=_true_or_false(told))
    print("Told a person." if told else "Nothing to tell.")


def _fix_refused(args: argparse.Namespace, env: Env) -> None:
    """record the end of a refused round: handed over if `refuse` has labelled the issue, else tried later"""
    config = load_config(CONFIG_FILE)
    handed = args.handed == "true"
    _update_sets(env, lambda sets: rounds.finish_refused(
        sets, args.repo, args.number, started=args.started, handed=handed, config=config, now=env.now
    ))  # fmt: skip
    print("Recorded the hand-over." if handed else "The hand-over failed: the set waits and is tried again later.")


def pushed_heads(folder: Path, s: FixSet) -> loop.Pushed | None:
    """What the last push of the round recorded, from the artifacts heads-* in `folder`."""
    # With one heads-* artifact, download-artifact puts its files in the folder itself.
    files = [*(folder / name / "heads.json" for name in loop.HEADS_ARTIFACTS), folder / "heads.json"]
    return next((pushed for f in files if (pushed := loop.read_heads(f, s))), None)


def _fix_finish(args: argparse.Namespace, env: Env) -> None:
    """record how a fix run has ended"""
    config = load_config(CONFIG_FILE)
    result = args.result.replace("-", "_")

    def change(sets: list[FixSet]) -> list[FixSet]:
        s = next((x for x in sets if (x.issue_repo, x.number) == (args.repo, args.number)), None)
        pushed = None
        if s is not None:
            pushed = pushed_heads(args.heads, s)
        # A push that stopped half way counts as a failed round; the next one pushes on top.
        holds = pushed is not None and pushed.complete and s is not None and loop.proof_holds(args.proof, s, pushed)
        return rounds.finish_fix(
            sets, args.repo, args.number, started=args.started, run=args.run_id, result=result,
            record=(pushed.prs, pushed.heads) if pushed else None, holds=holds,
            size=args.size.upper() or "S", told=args.told == "true", config=config, now=env.now,
            base=pushed.base if pushed else None, complete=pushed is None or pushed.complete,
            refused=args.refused,
        )  # fmt: skip

    _update_sets(env, change)
    print(f"Recorded the end of the fix run: {result}.")


# review.yml


def _review_admit(args: argparse.Namespace, env: Env) -> None:
    """decide whether a review may start, record it, and write what Claude gets"""
    if not _switched_on():
        _output(start="false", claude="false", codex="false")
        print("Not started: the pipeline is switched off.")
        return
    config = load_config(CONFIG_FILE)
    hub = GitHub(config, args.login, env.runner)
    r = loop.Reader(config, env.runner, hub)
    found: list[rounds.Admitted] = []

    def change(sets: list[FixSet]) -> list[FixSet]:
        changed, decided = rounds.admit_review(
            sets, args.repo, args.number, manual=args.manual, ask=args.ask, config=config, now=env.now
        )
        found[:] = [decided]
        return changed

    _update_sets(env, change)
    admitted = found[0] if found else rounds.Admitted(None, "nothing was decided")
    s = admitted.s
    claude = args.ask in ("both", "claude")
    # A run with Claude is recorded as started; Codex alone is only a request.
    if s is None or (claude and s.started is None):
        _output(start="false", claude="false", codex="false")
        print(f"Not started: {admitted.reason}.")
        return
    started = _microseconds(s.started) if claude and s.started else ""
    if claude:
        try:
            _review_inputs(args, env, r, hub, s)
        except (CommandError, GhError, InvalidAnswer) as e:
            print(f"Claude does not review: {e}")
            claude = False
    # Codex never reviews by itself (docs/check-results.md, section 9). It is asked once for each
    # new head: not where it has a review of the head, or is still at it.
    late = []
    if args.ask in ("both", "codex") and s.status in ("reviewing", "full_ci"):
        for repo in (x for x in loop.ORDER if x in s.prs):
            try:
                status = r.codex(repo, s.prs[repo], s.heads[repo], env.now).status
            except GhError:
                status = "missing"
            if status == "missing":
                late.append(repo)
    codex = bool(late)
    prs = " ".join(f"{config.repos[repo]}/{s.prs[repo]}" for repo in late)
    _output(start="true", started=started, claude=_true_or_false(claude), codex=_true_or_false(codex))
    _output_text("codex_prs", prs if codex else "", r"([a-z0-9-]+/[a-z0-9-]+/[0-9]+ ?)*")
    print(f"Started a review of round {s.round} of {args.repo} {args.number}: {admitted.reason}.")


def _review_inputs(args: argparse.Namespace, env: Env, r: "loop.Reader", hub: GitHub, s: FixSet) -> None:
    out = args.out
    if out.exists():
        shutil.rmtree(out)
    _write_json(out / "set" / "set.json", to_json(s))
    _write_json(out / "meta" / "heads.json", {"base": dict(s.base), "heads": dict(s.heads)})
    issue = hub.issue(args.repo, args.number)
    comments = [c for c in hub.comments(args.repo, args.number) if c.author != args.login]
    report = json.loads(_report(args.repo, issue, comments))
    report["body"] = rounds.lines(report["body"])
    for c in report["comments"]:
        c["body"] = rounds.lines(c["body"])
    _write_json(out / "case" / "issue.json", report)
    case = {"repos": [x for x in loop.ORDER if x in s.prs], "size": s.size, "kind": s.kind}
    if s.proposal:
        case["proposal"] = s.proposal
    _write_json(out / "case" / "set.json", case)
    if not s.fix_run:
        raise CommandError("the set has no fix run whose artifacts could be read")
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        if not r.artifact(s.fix_run, loop.ROUND_ARTIFACT, folder / "round"):
            raise CommandError("the answer of the last fix run is gone")
        if not r.artifact(s.fix_run, loop.PROOF_ARTIFACT, folder / "proof"):
            raise CommandError("the proof of the last fix run is gone")
        fixed = json.loads((folder / "round" / "findings.json").read_text(encoding="utf-8"))
        answer = parse_fix(
            _read_answer(folder / "round" / "fix.json"), frozenset(ISSUE_REPOS), frozenset(str(x["id"]) for x in fixed)
        )
        _write_json(out / "case" / "findings.json", rounds.earlier_findings(fixed, answer))
        shutil.copyfile(folder / "proof" / "proof.json", out / "case" / "proof.json")
        for check in proof.load((folder / "proof" / "proof.json").read_text(encoding="utf-8")):
            if not check.file:
                continue
            source = folder / "proof" / "runs" / check.file
            if source.is_file() and not source.is_symlink():
                (out / "case" / "proof" / check.file).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, out / "case" / "proof" / check.file)


def _review_diffs(args: argparse.Namespace, env: Env) -> None:
    """check that there is a diff for each PR, before Claude starts: a review of nothing finds nothing"""
    s = from_json(json.loads((args.input / "set" / "set.json").read_text(encoding="utf-8")))
    try:
        require_diffs(args.diffs, frozenset(s.prs))
    except ValueError as e:
        raise CommandError(str(e)) from None
    print(f"There is a diff for each of the {len(s.prs)} PRs.")


def _review_check(args: argparse.Namespace, env: Env) -> None:
    """check Claude's review and write it for the next jobs"""
    s = from_json(json.loads((args.input / "set" / "set.json").read_text(encoding="utf-8")))
    earlier = json.loads((args.input / "case" / "findings.json").read_text(encoding="utf-8"))
    review = rounds.check_review(s, _read_answer(args.answer), earlier)
    _write_json(args.out / "review.json", rounds.review_record(s, review))
    blocking = sum(f.severity == "blocking" for f in review.findings)
    print(f"The review has {blocking} blocking findings and {len(review.findings) - blocking} notes.")


def _review_gates(args: argparse.Namespace, env: Env) -> None:
    """read the gates of the set with Claude's new review, and the proof of its last push"""
    config = load_config(CONFIG_FILE)
    s = from_json(json.loads((args.input / "set" / "set.json").read_text(encoding="utf-8")))
    stored = loop.load_review(args.review / "review.json", s)
    if stored is None or dict(stored.heads) != dict(s.heads):
        raise CommandError("the review is not of the commits of this set")
    if not s.fix_run:
        raise CommandError("the set has no fix run whose artifacts could be read")
    r = loop.Reader(config, env.runner)
    out = args.out
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        for name in loop.HEADS_ARTIFACTS:
            if not r.artifact(s.fix_run, name, folder / name):
                continue
            if (pushed := loop.read_heads(folder / name / "heads.json", s)) and pushed.complete:
                shutil.copyfile(folder / name / "heads.json", out / "heads.json")
                break
        else:
            raise CommandError("the last fix run has no record of a push that finished")
        if r.artifact(s.fix_run, loop.PROOF_ARTIFACT, folder / "proof"):
            shutil.copytree(folder / "proof", out / "proof", symlinks=True)
    seen = loop.read_facts(r, s, config, env.now, claude=stored)
    _write_json(out / "facts.json", loop.facts_json(seen.facts))
    print(f"Read the gates of round {s.round}.")


REVIEW_MARKER = "<!-- bug-pipeline:claude-review -->"


def _review_publish(args: argparse.Namespace, env: Env) -> None:
    """confirm the findings of Codex that Claude found fixed, and show Claude's review"""
    config = load_config(CONFIG_FILE)
    s = from_json(json.loads((args.input / "set" / "set.json").read_text(encoding="utf-8")))
    data = json.loads((args.review / "review.json").read_text(encoding="utf-8"))
    stored = loop.load_review(args.review / "review.json", s)
    if stored is None or dict(stored.heads) != dict(s.heads):
        raise CommandError("the review is not of the commits of this set")
    earlier = {str(x["id"]): x for x in json.loads((args.input / "case" / "findings.json").read_text(encoding="utf-8"))}
    hub = GitHub(config, args.login, env.runner)
    # First the answers to Codex, then the record: else the next scan sees them open.
    for d in stored.decisions:
        if d["decision"] != "fixed" or not d["id"].startswith("codex-") or d["id"] not in earlier:
            continue
        repo = str(earlier[d["id"]]["repo"])
        if repo not in s.prs:
            continue
        _answer_codex(hub, config, repo, s.prs[repo], d["id"], d["reason"], args.login, env)
    first = loop.lead(s)
    if first:
        text = rounds.review_comment(s, data, REVIEW_MARKER)
        own = sorted((c for c in hub.comments(first, s.prs[first]) if hub.is_own(c, REVIEW_MARKER)), key=lambda c: c.id)
        if own:
            hub.edit_comment(first, own[-1].id, REVIEW_MARKER, text)
        else:
            hub.post_comment(first, s.prs[first], REVIEW_MARKER, text)
    print(f"Published Claude's review of round {s.round}.")
    # The evidence comment shows the gates, and Claude's review is one of them.
    shown = None
    if (args.gates / "facts.json").is_file():
        shown = rounds.review_evidence(s, args.gates, f"{args.runs_url}/{s.fix_run:d}")
    if shown is None:
        print("The gates were not read: the evidence comment stays as it was.")
        return
    put_evidence(Pulls(config, args.login, env.runner), s, shown)
    print("Updated the evidence comment.")


def _answer_codex(hub: GitHub, config: Any, repo: str, n: int, id: str, reason: str, login: str, env: Env) -> None:
    """Answer `confirmed` to a finding of Codex, once: in its thread, or on the PR."""
    marker = answer_marker(id, "confirmed")
    body = f"{marker}\n{free_text(reason, 3_000)}"
    full = config.repos[repo]
    if id.startswith(("codex-review-", "codex-comment-")):
        if any(hub.is_own(c, marker) for c in hub.comments(repo, n)):
            return
        hub.post_comment(repo, n, marker, body)
        return
    number = int(id.removeprefix("codex-"))
    path = f"repos/{full}/pulls/{n:d}/comments?per_page=100"
    pages = run_json(env.runner, path)
    answers = sorted(
        (c for page in pages for c in page if c.get("in_reply_to_id") == number and (c.get("user") or {}).get("login") == login),
        key=lambda c: c["id"],
    )  # fmt: skip
    if answers and (answers[-1]["body"] or "").partition("\n")[0] == marker:
        return
    posted = api(env.runner, "POST", f"repos/{full}/pulls/{n:d}/comments/{number:d}/replies", {"body": body})
    if (posted.get("user") or {}).get("login") != login:
        raise WrongLogin("the answer was posted by another account")


def run_json(runner: Runner, path: str) -> Any:
    from bugpipe.github import _run

    return _run(runner, path, ["api", "--method", "GET", path, "--paginate", "--slurp"])


def _review_finish(args: argparse.Namespace, env: Env) -> None:
    """record how a review run has ended"""
    waiting = args.waiting == "true"
    _update_sets(
        env,
        lambda sets: rounds.finish_review(
            sets, args.repo, args.number, started=args.started, waiting=waiting, now=env.now
        ),
    )
    print("Recorded the end of the review run" + (": Claude gave no answer." if waiting else "."))


# land.yml


def _land_admit(args: argparse.Namespace, env: Env) -> None:
    """decide whether a landing run may start, record it, and write what its jobs get"""

    def refuse(why: str) -> None:
        _output(start="false")
        print(f"Not started: {why}.")

    if not args.dry_run and not (_switched_on() and _landing_enabled()):
        return refuse("the pipeline or the landing is switched off")
    config = load_config(CONFIG_FILE)
    r = loop.Reader(config, env.runner)
    key = (args.repo, args.number)
    s = _set_of(Sets(runner=env.runner).load_sets(), key)
    if s is None:
        return refuse("there is no such set")
    if args.dry_run:
        found = rounds.dry_landing(r, s)
    else:
        found = rounds.admit_landing(r, s, args.manual, config, env.now)
    if found.landing is None:
        return refuse(found.reason)
    s, landing = found.s, found.landing
    problem = "" if _last_round(env, r, s, args.out) else rounds.EXPIRED

    if not args.dry_run:
        # The run counts only for the set that was looked at.
        same: list[bool] = []

        def change(sets: list[FixSet]) -> list[FixSet]:
            same[:] = [_set_of(sets, key) == found.before]
            if not same[0]:
                return sets
            new = land_ended(s, env.now, None, "missing", problem) if problem else s
            return [new if (x.issue_repo, x.number) == key else x for x in sets]

        _update_sets(env, change)
        if not same or not same[0]:
            shutil.rmtree(args.out, ignore_errors=True)
            return refuse("another run changed the set")
    if problem:
        return refuse(problem)
    _write_json(args.out / "set.json", to_json(s))
    _write_json(args.out / "land.json", asdict(landing))
    _write_json(args.out / "pins.json", dict(landing.pins))
    _output(start="true", target=landing.repo, head=s.heads[landing.repo], master=landing.master)
    # As an output, which no other job can replace: the job that pushes takes them from there.
    _output_text("pins", json.dumps(dict(landing.pins), separators=(",", ":")), r"\{[a-z0-9\":.,v-]+\}")
    if s.started is not None:
        _output(started=_microseconds(s.started))
    tags = ", ".join(f"{name} {tag}" for name, tag in landing.pins.items())
    print(f"The PR of {args.repo} {args.number} in {landing.repo} moves to {tags}.")


def _bump_admit(args: argparse.Namespace, env: Env) -> None:
    """decide whether a run of bump.yml may start, and say what its jobs need"""

    def refuse(why: str) -> None:
        _output(start="false")
        print(f"Not started: {why}.")

    if not args.dry_run and not (_switched_on() and _landing_enabled()):
        return refuse("the pipeline or the landing is switched off")
    r = loop.Reader(load_config(CONFIG_FILE), env.runner)
    b = None if args.dry_run else next(iter(loop.Bumps(runner=env.runner).load_bumps()), None)
    if args.dry_run or args.manual:
        if b and b.status not in ("released", "stopped"):
            return refuse("a bump is under way")
        if b and b.status == "stopped" and b.pr is not None:
            return refuse("the last bump goes on when needs-human is removed from its PR")
        newest = r.newest_release(bump.UPSTREAM)
        pinned = bump.oldest(r.locked_tags(bump.REPO, bump.UPSTREAM))
        if not newest or not pinned or not bump.bump_due({bump.UPSTREAM: pinned}, newest, None):
            return refuse(f"functions pins {pinned or 'no release'}, and the newest release is {newest}")
        before, b = b, bump.new_bump(newest, None, env.now)
        if args.manual and not args.dry_run and not _save_bump(env, before, b):
            return refuse("the start could not be recorded")
    elif b is None or b.status != "making" or b.stopping or b.started is None:
        return refuse("the scan has recorded no start of this run")
    assert b.started is not None
    _output(start="true", head=b.head or "", master=r.newest(bump.REPO), started=_microseconds(b.started))
    _output_text("tag", b.tag, r"v[0-9.]+")
    print(f"The pins of {bump.UPSTREAM} in {bump.REPO} move to {b.tag}.")


def _bump_finish(args: argparse.Namespace, env: Env) -> None:
    """record how a run of bump.yml has ended"""
    made, problem, already = loop.read_bump_run(args.made)

    def change(b: bump.Bump | None) -> bump.Bump | None:
        if b is None or b.started != args.started:
            return b  # the bump was started again, or its end is recorded
        return bump.bump_ended(b, env.now, made, _plain_line(problem), already)

    _update_bump(env, change)
    print("Recorded the end of the bump run.")


def _set_of(sets: Iterable[FixSet], key: tuple[str, int]) -> FixSet | None:
    return next((s for s in sets if (s.issue_repo, s.number) == key), None)


def _last_round(env: Env, r: "loop.Reader", s: FixSet, out: Path) -> bool:
    """Put the artifact `fix` of the last fix round into <out>/round, and run.json beside it.
    False if GitHub has deleted one of them, or if the set has no fix run: there is no run 0."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            there = r.artifact(s.fix_run, "fix", out / "round") and r.artifact(s.fix_run, "input", Path(folder))
        except GhError as e:
            if e.status not in (404, 410):
                raise
            there = False
        run = Path(folder) / "meta" / "run.json"
        if not there or not run.is_file():
            shutil.rmtree(out, ignore_errors=True)
            return False
        shutil.copyfile(run, out / "run.json")
    return True


def _land_round(args: argparse.Namespace, env: Env) -> None:
    """write the patches and the plan for the proof of a landing commit"""
    s = from_json(json.loads((args.land / "set.json").read_text(encoding="utf-8")))
    land = json.loads((args.land / "land.json").read_text(encoding="utf-8"))
    run = json.loads((args.land / "run.json").read_text(encoding="utf-8"))
    pushed = loop.read_heads(args.pushed / "heads.json", s)
    head = loop.landed_head(s, pushed) if pushed else None
    if head is None or head[0] != land["repo"]:
        raise CommandError("the push has recorded no landing commit")

    def tries(fetch: Callable[[], None]) -> None:
        for wait in (15, 30, None):
            try:
                return fetch()
            except GitError as e:
                if wait is None:
                    raise CommandError(str(e)) from e
                env.sleep(wait)

    gh = Pulls(load_config(CONFIG_FILE), "", env.runner, work=args.work)
    matrix, wheels, digest = rounds.land_round(
        gh, s, land["ends"] | dict([head]), args.land / "round", args.out, run["repeat"], run["crate"], tries
    )
    record = json.loads((args.pushed / "heads.json").read_text(encoding="utf-8"))
    _write_json(args.record, record | {"digest": digest})
    _output(wheels=_true_or_false(wheels))
    _output_text("checks", json.dumps(matrix, separators=(",", ":")), r"\[.*\]")
    print(f"The proof has {len(matrix)} checks.")


def _land_finish(args: argparse.Namespace, env: Env) -> None:
    """record how a landing run has ended"""
    problem = ""
    for file in (args.heads / "heads-1" / "problem.txt", args.heads / "problem.txt"):
        if file.is_file():
            problem = _plain_line(file.read_text(encoding="utf-8", errors="replace"))
            break

    def change(sets: list[FixSet]) -> list[FixSet]:
        s = _set_of(sets, (args.repo, args.number))
        if s is None or s.started != args.started:
            return sets  # recorded already, by the scan or by this job before
        pushed = pushed_heads(args.heads, s)
        head = loop.landed_head(s, pushed) if pushed else None
        if head is None and not problem:
            return sets  # nothing is known about the PR: the next scan counts the run as lost
        evidence = loop.landing_evidence(args.proof, s, pushed) if head and pushed else "missing"
        new = land_ended(s, env.now, head, evidence, problem)
        return [new if x is s else x for x in sets]

    _update_sets(env, change)
    print("Recorded the end of the landing run.")


def _plain_line(text: str) -> str:
    """A reason for a comment and for the log of the scan: one line, nothing invisible."""
    line = " ".join(text.split())
    return "".join(c for c in line if c.isprintable())[:1500]


if __name__ == "__main__":
    sys.exit(main())
