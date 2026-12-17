"""The commands that the workflows run, one per step.

In GitHub Actions, text from an issue, an AI answer or a reproduction is never
printed and never written to $GITHUB_OUTPUT, because some lines have a meaning there.
"""

import argparse
import json
import os
import random
import re
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

from bugpipe import alert
from bugpipe import status as dashboard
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
    start_triage,
    start_wheels,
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
    newest_wheels,
    stuck,
    undecided,
)
from bugpipe.sets import FixSet, Sets
from bugpipe.state import State, StateConflict, StateError
from bugpipe.verdict import (
    ISSUE_REPOS,
    InvalidAnswer,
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

    p = add("give-up", _give_up)
    p.add_argument("--run-url", required=True)
    p.add_argument("--login", required=True)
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
    """create the empty record of runs, once"""
    State(runner=env.runner).create()
    print("Created an empty record.")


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
        failures = failures_in_a_row([*runs[:-1], ended])
        giving_up = status == "failed" and failures >= FAILURES_TO_GIVE_UP
        again = status in ("failed", "blocked") and not giving_up
        entries = [ended if e is runs[-1] else e for e in entries if again or e not in waiting]
        if again and not waiting:
            entries.append(Entry(args.repo, args.number, ended.reporter, env.now, "waiting"))
        return entries

    _update(env, change)
    _output(give_up=_true_or_false(giving_up))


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
            reason = parse_judge(_read_answer(folder / "judge" / "judge.json"), [], repo).summary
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
    has_script = read.kind == "bug"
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
        verdict = parse_judge(_read_answer(args.judge), runs, args.repo)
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
        print("Comment written." if text else "No comment written.")


def _give_up(args: argparse.Namespace, env: Env) -> None:
    """tell the reporter that a maintainer takes over"""
    hub = GitHub(load_config(CONFIG_FILE), args.login, env.runner)
    written = give_up(hub, args.repo, args.number, args.run_url)
    print("Comment written." if written else "No comment written.")
