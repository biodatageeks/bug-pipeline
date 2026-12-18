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
from collections.abc import Callable
from typing import Any
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

from bugpipe import alert, loop, proof, rounds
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
from bugpipe.pulls import Pulls
from bugpipe.sets import FixSet, Sets, comment_key, from_json, stuck_sets, to_json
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
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _fix_commands(add: Callable[..., argparse.ArgumentParser]) -> None:
    p = add("sets", _sets, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True, help="what the job with the App's key does")

    p = add("sets-steps", _sets_steps, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--done", type=Path, required=True)
    p.add_argument("--login", required=True)

    p = add("sets-record", _sets_record, repo=False, number=False)
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--done", type=Path, required=True)

    p = add("fix-admit", _fix_admit)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true", help="a person started this")
    p.add_argument("--out", type=Path, required=True)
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
            found, facts = loop.look(r, s, config, env.now)
        except GhError as e:
            print(f"Left out {s.issue_repo} {s.number}: {e}")
            continue
        if found:
            ended[s.issue_repo, s.number] = found
        seen[s.issue_repo, s.number] = (s, facts)
    new: list[tuple[str, int, str]] = []
    base = None
    if _fixes_enabled():
        issues = [i for repo in config.repos for i in r.open_issues(repo)]
        new = loop.new_candidates(r, issues, loaded, config, env.now)
        if new:
            base = {repo: r.newest(repo) for repo in ISSUE_REPOS}
    else:
        print("No new set starts: FIXES_ENABLED is not true.")
    planned: list[loop.Plan] = []

    def change(sets: list[FixSet]) -> list[FixSet]:
        planned[:] = [loop.plan(sets, seen, ended, config, env.now, new, base)]
        return planned[0].sets

    _update_sets(env, change)
    if not planned:
        return
    result = planned[0]
    for line in result.lines:
        print(line)
    args.plan.write_text(loop.actions_json(result.actions), encoding="utf-8")
    _output(steps=_true_or_false(bool(result.actions)))
    for start in result.starts:
        try:
            start_workflow(env.runner, start.file, dict(start.inputs))
        except GhError as e:
            # The set is recorded as started; after 15 minutes without a run it counts as failed.
            print(f"::warning::{start.file} for {start.inputs['repo']} {start.inputs['number']} did not start: {e}")
    stuck_now = stuck_sets(result.sets, env.now)
    if stuck_now and open_alert(env.runner, SETS_ALERT_MARKER, SETS_ALERT_TITLE, _sets_alert(stuck_now)):
        print(f"Opened an issue in this repository: {len(stuck_now)} sets are stuck.")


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
    """carry out the steps that need the App: comments, labels and drafts"""
    actions = loop.actions_from_json(args.plan.read_text(encoding="utf-8"))
    config = load_config(CONFIG_FILE)
    done = loop.carry_out(loop.Writer(config, args.login, env.runner), actions, env.now)
    _write_json(args.done, done)
    print(f"Carried out {len(done)} of {len(actions)} steps.")
    if len(done) < len(actions):
        raise CommandError("some steps failed; the next scan takes them again")


def _sets_record(args: argparse.Namespace, env: Env) -> None:
    """record the steps that the App has carried out"""
    actions = loop.actions_from_json(args.plan.read_text(encoding="utf-8"))
    done = json.loads(args.done.read_text(encoding="utf-8")) if args.done.is_file() else []
    if not all(type(i) is int and 0 <= i < len(actions) for i in done):
        raise CommandError("the list of steps that were done is damaged")
    config = load_config(CONFIG_FILE)
    _update_sets(env, lambda sets: loop.record_done(sets, actions, done, config, env.now))
    print(f"Recorded {sum(actions[i].step in loop.APP_STEPS for i in done)} steps.")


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
    manual = args.manual or args.dry_run
    base = None if own or not manual else {repo: r.newest(repo) for repo in ISSUE_REPOS}
    # First what Claude gets: if that fails, nothing is recorded.
    _, first = rounds.admit_fix(
        loaded, args.repo, args.number, manual=manual, size=size, base=base, config=config, now=env.now
    )
    if first.s is None:
        _output(start="false")
        print(f"Not started: {first.reason}.")
        return
    refusal = None
    try:
        _fix_inputs(args, env, r, hub, first.s, own[0] if own else None, config)
    except RustFeature as e:
        refusal = str(e)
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
                sets, args.repo, args.number, manual=args.manual, size=size, base=base, config=config, now=env.now
            )
            found[:] = [decided]
            return changed

        _update_sets(env, change)
        admitted = found[0] if found else first
        if admitted.s is None or admitted.s.round != first.s.round:
            _output(start="false")
            print(f"Not started: {admitted.reason or 'another run changed the set'}.")
            return
        _write_json(args.out / "set" / "set.json", to_json(admitted.s))
    s = admitted.s
    assert s is not None and s.started is not None
    if refusal:
        _output(start="false", refused="true", started=_microseconds(s.started))
        print(f"Not started: {refusal}. The issue {args.repo} {args.number} goes to a maintainer.")
        return
    _output(start="true", started=_microseconds(s.started), round=str(s.round), wheels=_true_or_false(wheels))
    _output_text("local", " ".join(json.loads((args.out / "case/set.json").read_text())["local"]), r"[a-z -]*")
    print(f"Started round {s.round} of the set of {args.repo} {args.number}: {admitted.reason}.")


def _fix_inputs(
    args: argparse.Namespace, env: Env, r: "loop.Reader", hub: GitHub, s: FixSet, before: FixSet | None, config: Any
) -> None:
    """Write the artifact `input`: the set, and the files that Claude reads in case/."""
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
    judged = _triage_files(env, args.repo, args.number, out)
    _write_json(out / "case" / "set.json", rounds.case_set(s, judged))
    with tempfile.TemporaryDirectory() as temp:
        findings = rounds.round_findings(r, before, config, env.now, Path(temp)) if before else []
        if before and before.fix_run and before.prs:
            got = r.artifact(before.fix_run, loop.ROUND_ARTIFACT, Path(temp) / "round")
            if not got:
                raise CommandError("the patches of the last round are gone")
            for repo in loop.ORDER:
                patch = Path(temp) / "round" / "patches" / f"{repo}.patch"
                if patch.is_file() and not patch.is_symlink():
                    (out / "case" / "patch").mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(patch, out / "case" / "patch" / f"{repo}.patch")
    _write_json(out / "case" / "findings.json", findings)


_FEATURE_BUG_OUTCOMES = ("reproduced", "fixed_upstream")
# The triage script of these repos is Rust. With REPRO_KIND=feature a missing item counts as
# `present`; fix.yml runs the script without that kind, so a feature of them could never be proven.
_RUST_REPOS = ("formats", "functions")
RUST_FEATURE = "it is a feature request of a Rust repo, and the pipeline does not fix those by itself yet"


class RustFeature(CommandError):
    """The triage read a feature request, and its script is Rust: no fix round can prove it."""


def _triage_files(env: Env, repo: str, number: int, out: Path) -> list[str]:
    """The verdict and script of the newest triage that has both. Returns the judged repos."""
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
        feature_bug = read.kind == "feature" and json.loads(judge_raw)["outcome"] in _FEATURE_BUG_OUTCOMES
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
    if args.result == "fix":
        label = f"size:{s.size}"
        w.add_labels(s.issue_repo, s.number, [label])
        w.remove_label(s.issue_repo, s.number, "size:S" if s.size == "M" else "size:M")
    elif args.result in ("give-up", "too-large", "rust-feature"):
        if args.result == "rust-feature":
            reason = RUST_FEATURE
        elif args.result == "give-up":
            answer = parse_fix(_read_answer(args.round / "fix.json"), frozenset(ISSUE_REPOS), frozenset(
                str(x["id"]) for x in json.loads((args.round / "findings.json").read_text(encoding="utf-8"))
            ))  # fmt: skip
            reason = f"Claude found no fix of size {s.size}: {answer.give_up}"
        else:
            reason = "the fix needs more than 400 changed lines, which is size L"
            w.add_labels(s.issue_repo, s.number, ["size:L"])
            for label in ("size:S", "size:M"):
                w.remove_label(s.issue_repo, s.number, label)
        labels = [(s.issue_repo, s.number)] + ([(lead, s.prs[lead])] if (lead := loop.lead(s)) else [])
        for repo, n in labels:
            w.add_labels(repo, n, ["needs-human"])
        if args.result == "rust-feature":
            text = loop.refused_text(s, config)
        else:
            text = loop.hand_over_text(s, reason, loop.neutral_facts(s), config)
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
    _write_json(out / "case" / "set.json", {"repos": [x for x in loop.ORDER if x in s.prs], "size": s.size})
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
    print(f"The review has {blocking} blocking findings.")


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


if __name__ == "__main__":
    sys.exit(main())
