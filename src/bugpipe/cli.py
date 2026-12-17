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
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

from bugpipe import alert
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
    enable_workflow,
    open_alert,
    run_gh,
    start_triage,
)
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, failures_in_a_row, may_start
from bugpipe.publish import give_up, publish, skip_reason
from bugpipe.scan import (
    ASKING_LABELS,
    check,
    check_running,
    dropped,
    due,
    entries_of,
    stuck,
    undecided,
)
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

# Characters in the file that `fetch` writes, and in the issue text within it.
# The file becomes part of a prompt, which must fit in an environment variable (128 KiB).
FETCH_LIMIT = 50_000
FETCH_BODY_LIMIT = 25_000
CUT_NOTE = "The report is very long. Some text was cut, and the oldest comments may be missing."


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

    p = add("admit", _admit)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--manual", action="store_true", help="a person started this")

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
    """start a triage for the issues that need one"""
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
    _report_stuck(hub, issues, entries, env)
    _keep_schedules_alive(env)


def _report_stuck(
    hub: GitHub, issues: list[OpenIssue], entries: list[Entry], env: Env
) -> None:
    waiting = stuck(issues, entries, env.now)
    # A maintainer may have taken the label away since.
    given_up = [
        s
        for s in dropped(issues, entries, env.now)
        if not hub.was_labelled(s.repo, s.number, "needs-human", s.since)
    ]
    if not waiting and not given_up:
        return
    if open_alert(env.runner, alert.MARKER, alert.TITLE, alert.text(waiting, given_up)):
        print(
            f"Opened an issue in this repository: {len(waiting)} reports are stuck, "
            f"and {len(given_up)} were given up without a word."
        )


def _keep_schedules_alive(env: Env) -> None:
    """GitHub disables the timers of a repository after 60 days without activity.

    One scan a day falls into these ten minutes, or none if GitHub is late.
    """
    if env.now.hour == 3 and 30 <= env.now.minute < 40:
        for file in ("scan.yml", "wheels.yml"):
            enable_workflow(env.runner, file)


def _triage_since() -> datetime:
    """The time in TRIAGE_SINCE. Without it, the whole backlog would be triaged."""
    try:
        since = datetime.fromisoformat(os.environ.get("TRIAGE_SINCE", ""))
    except ValueError:
        since = None
    if since is None or since.utcoffset() != timedelta(0):
        raise CommandError("TRIAGE_SINCE must be a UTC time such as 2026-12-17T12:00:00Z")
    return since


# --- the record of runs ---


def _update(env: Env, change: Callable[[list[Entry]], list[Entry]]) -> None:
    """Apply `change` to the saved entries, again on the new ones if another run saved first."""
    state = State(runner=env.runner)
    for attempt in range(SAVE_ATTEMPTS):
        if attempt:
            env.sleep(random.uniform(*RETRY_SECONDS))
        before = state.load_entries()
        after = change(before)
        if after == before:
            return
        try:
            state.save_entries(after, env.now)
            return
        except StateConflict:
            continue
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
