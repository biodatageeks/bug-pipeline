"""The public summary for a dashboard: `status.json` on the branch `state`.

It is made anew from the record and the open issues, and nothing reads it back but
the check whether it has changed. So a damaged file is replaced, and a write that
fails is left to the next scan. Readers take a file that is over 90 minutes old as
out of date.
"""

import base64
import json
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

from bugpipe import alert
from bugpipe.config import Config
from bugpipe.github import PIPELINE_REPO, GhError, OpenIssue, Runner, api
from bugpipe.limits import Entry, runs_of_day
from bugpipe.state import BRANCH

VERSION = 1  # of the form of the file; a reader depends on it
FILE = "status.json"
REWRITE = timedelta(minutes=50)  # an unchanged file is written again after this time
ITEMS = 20  # in each list
TITLE_LENGTH = 80
MARKS = 2  # combining marks in a row; more of them would cover the lines around the title
SIZES = ("S", "M", "L", "XL")
# Kinds that are bugs. Any other kind (not_a_bug, feature, one that is unknown) is no bug.
_BUG_KINDS = ("bug", "too_thin", "needs_private_or_large_data")
_CONFIRMED = ("reproduced", "fixed_upstream", "fixed_on_master")
# These show nothing either, but Unicode counts them as letters, marks or symbols.
_BLANK = {0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}
_BLANK.update(range(0x180B, 0x1810), range(0xFE00, 0xFE10), range(0xE0100, 0xE01F0))


def build(
    issues: list[OpenIssue],
    entries: list[Entry],
    alert_number: int | None,
    enabled: bool,
    config: Config,
    now: datetime,
) -> dict[str, Any]:
    """The content of the file. `issues` are the open ones of all repos.

    `alert_number` is the open issue of this repository that says that triage is stuck.
    """
    # The sets of fixes will be put in here, each with the fields repo, number, size, prs,
    # stage, round, rounds, claude and codex. A set that can be merged also goes into
    # `waiting`, with the action "merge".
    fixes: list[dict[str, Any]] = []

    triaged = {(e.repo, e.number) for e in entries if e.status in ("done", "fixed")}
    asking = [i for i in issues if "needs-human" in i.labels]
    waiting = [
        _waiting(i.repo, config.repos[i.repo], i.number, clean_title(i.title), "decide")
        for i in asking
    ]
    if alert_number is not None:  # first, so that it is never cut off
        name = PIPELINE_REPO.split("/")[1]
        waiting.insert(0, _waiting(name, PIPELINE_REPO, alert_number, alert.TITLE, "stuck"))

    last = _last_triage(entries)
    open_issues = {(i.repo, i.number): i for i in issues}

    by_issue: dict[tuple[str, int], list[Entry]] = {}
    for e in entries:
        by_issue.setdefault((e.repo, e.number), []).append(e)

    def retrying(repo: str) -> int:
        return sum(k[0] == repo and k in open_issues and _is_retrying(v) for k, v in by_issue.items())

    def verdicts(repo: str) -> list[tuple[Entry, OpenIssue]]:
        return [(e, open_issues[k]) for k, e in last.items() if k[0] == repo and k in open_issues]

    def labelled(label: str, repo: str | None = None) -> int:
        return sum(label in i.labels and repo in (None, i.repo) for i in issues)

    return {
        "version": VERSION,
        "updated": now.astimezone(UTC).isoformat(timespec="seconds"),
        "enabled": enabled,
        "today": {"used": len(runs_of_day(entries, now)), "limit": config.total_per_day},
        "repos": {
            repo: {
                "triaged": sum(r == repo for r, _ in triaged),
                "confirmed": labelled("confirmed", repo),
                "needs_info": labelled("needs-info", repo),
                "fixing": sum(f["repo"] == repo for f in fixes),
                "waiting": sum(w["repo"] == repo for w in waiting),
                "bugs": _bugs(verdicts(repo), retrying(repo)),
                "features": _features(verdicts(repo)),
            }
            for repo in config.repos
        },
        "sizes": {
            size: sum({"confirmed", f"size:{size}"} <= i.labels for i in issues)
            for size in SIZES
        },
        "waiting": waiting[:ITEMS],
        "fixes": fixes[:ITEMS],
        "fixes_limit": config.sets_fixing,
    }


def _last_triage(entries: list[Entry]) -> dict[tuple[str, int], Entry]:
    """The last `done` or `fixed` entry of each issue."""
    last: dict[tuple[str, int], Entry] = {}
    for e in sorted(entries, key=lambda e: e.at):
        if e.status in ("done", "fixed"):
            last[(e.repo, e.number)] = e
    return last


def _is_retrying(entries: list[Entry]) -> bool:
    """The last entry is `waiting`, or a run failed and no triage worked after it."""
    entries = sorted(entries, key=lambda e: e.at)
    if not entries:
        return False
    if entries[-1].status == "waiting":
        return True
    for e in reversed(entries):
        if e.status in ("done", "fixed"):
            return False
        if e.status == "failed":
            return True
    return False


def _bugs(found: list[tuple[Entry, OpenIssue]], retrying: int) -> dict[str, int]:
    bugs = {"confirmed": 0, "needs_info": 0, "other": 0, "retrying": retrying}
    for e, _ in found:
        if e.kind not in _BUG_KINDS:
            continue  # a feature, not_a_bug, no kind or an unknown one
        if e.outcome in _CONFIRMED:
            bugs["confirmed"] += 1
        elif e.outcome == "not_reproduced":
            bugs["needs_info"] += 1
        else:  # also no outcome, or an unknown one
            bugs["other"] += 1
    return bugs


def _features(found: list[tuple[Entry, OpenIssue]]) -> dict[str, Any]:
    features: dict[str, Any] = {
        "exists": 0,
        "became_bug": 0,
        "new": 0,
        "sizes": dict.fromkeys(SIZES, 0),
    }
    for e, i in found:
        if e.kind != "feature":
            continue
        if e.outcome == "feature_exists":
            features["exists"] += 1
        elif e.outcome in ("reproduced", "fixed_upstream"):
            features["became_bug"] += 1
        elif e.outcome == "feature_new":
            features["new"] += 1
            if "enhancement" in i.labels:
                for size in SIZES:
                    features["sizes"][size] += f"size:{size}" in i.labels
    return features


def _waiting(repo: str, full_name: str, number: int, title: str, action: str) -> dict[str, Any]:
    url = f"https://github.com/{full_name}/issues/{number:d}"
    return {"repo": repo, "number": number, "title": title, "action": action, "url": url}


def clean_title(title: str) -> str:
    """The title, which a stranger wrote, as one short line without invisible characters.

    It is not escaped: that depends on where it is shown.
    """
    line = " ".join(title.split())
    # All categories with C: control, format, half a surrogate pair, private, unassigned.
    shown = (c for c in line if unicodedata.category(c)[0] != "C" and ord(c) not in _BLANK)
    line = " ".join(_few_marks("".join(shown)).split())
    if len(line) > TITLE_LENGTH:
        line = line[: TITLE_LENGTH - 1].rstrip() + "…"
    return line


def _few_marks(text: str) -> str:
    """The text with at most MARKS combining marks in a row."""
    kept, marks = [], 0
    for c in text:
        marks = marks + 1 if unicodedata.category(c)[0] == "M" else 0
        if marks <= MARKS:
            kept.append(c)
    return "".join(kept)


def must_write(old: Any, new: dict[str, Any], now: datetime) -> bool:
    """Whether something besides the time has changed, or the file is getting old.

    There is a scan every 10 minutes, and each write is a commit.
    """
    if not isinstance(old, dict) or old | {"updated": None} != new | {"updated": None}:
        return True
    try:
        age = now - datetime.fromisoformat(old["updated"])
    except (KeyError, TypeError, ValueError):  # no time, or one without a zone
        return True
    return not timedelta(0) <= age <= REWRITE


def to_text(status: dict[str, Any]) -> str:
    return json.dumps(status, indent=2) + "\n"


def save(runner: Runner, status: dict[str, Any], now: datetime) -> str:
    """Write the file if it is needed, and say what was done.

    GitHub adds a commit for this one file to the newest one of the branch. If another run
    writes to the branch at that moment, GitHub refuses one of the two. The record matters
    more, and its writers try again, so this one does not.
    """
    path = f"repos/{PIPELINE_REPO}/contents/{FILE}"
    old, sha = None, None
    try:
        data = api(runner, "GET", f"{path}?ref={BRANCH}")
        sha = data["sha"]
        old = json.loads(base64.b64decode(data["content"]))
    except GhError as e:
        if e.status != 404:
            raise
    except ValueError:
        pass  # damaged
    if not must_write(old, status, now):
        return "The status has not changed."
    content = base64.b64encode(to_text(status).encode()).decode()
    payload = {"message": "Update status", "content": content, "branch": BRANCH}
    if sha:
        payload["sha"] = sha
    try:
        api(runner, "PUT", path, payload)
    except GhError as e:
        if e.status != 409:
            raise
        return "Another run wrote to the branch, so the status is left to the next scan."
    return "Wrote the status."
