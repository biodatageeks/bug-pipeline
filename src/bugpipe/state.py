"""The record of triage runs: `triage.json` on the branch `state`.

It is read and written through the GitHub API, so no checkout is needed. A
missing record is an error: taken for an empty one, it would make every issue new.
"""

import base64
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

from bugpipe.github import PIPELINE_REPO, GhError, Runner, api, run_gh
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, Status

BRANCH = "state"
FILE = "triage.json"
KEEP = timedelta(days=30)

_FIELDS = {"repo": str, "number": int, "reporter": str, "at": str, "status": str}


class StateError(Exception):
    """The record cannot be read, or must not be written now."""


class StateConflict(StateError):
    """Another run changed the record since it was loaded. Load it again and retry."""


class State:
    def __init__(self, repo: str = PIPELINE_REPO, runner: Runner = run_gh) -> None:
        self._base = f"repos/{repo}"
        self._runner = runner
        self._sha: str | None = None  # version of the file that was loaded

    def _api(self, method: str, path: str, payload: Any = None) -> Any:
        return api(self._runner, method, f"{self._base}/{path}", payload)

    def load_entries(self) -> list[Entry]:
        self._sha = None
        try:
            data = self._api("GET", f"contents/{FILE}?ref={BRANCH}")
        except GhError as e:
            if e.status != 404:
                raise
            raise StateError(
                f"there is no {FILE} on the branch {BRANCH}; "
                "if it was never created, run `bugpipe init-state`"
            ) from e
        entries, self._sha = _parse(data), data["sha"]
        return entries

    def create(self) -> None:
        """Create the record without entries. Never replaces one that exists."""
        try:
            # Both ways fail when the file is there after all.
            if self._branch_exists():
                self._put(_format([]))
            else:
                self._create_branch(_format([]))
        except GhError as e:
            if e.status in (409, 422):
                raise StateError(f"{FILE} was not created, because it exists already") from e
            raise

    def save_entries(self, entries: list[Entry], now: datetime | None = None) -> None:
        """Replace the version that was loaded, without entries that are too old to matter.

        Raises StateConflict when another run saved in the meantime.
        """
        if not self._sha:
            raise StateError("load the entries before saving them")
        text = _format(_without_old(entries, (now or datetime.now(UTC)) - KEEP))
        try:
            self._sha = self._put(text, self._sha)
        except GhError as e:
            if e.status == 409:  # the SHA is outdated
                raise StateConflict(f"{FILE} was changed by another run") from e
            raise

    def _branch_exists(self) -> bool:
        try:
            self._api("GET", f"git/ref/heads/{BRANCH}")
        except GhError as e:
            if e.status != 404:
                raise
            return False
        return True

    def _put(self, text: str, replaces: str | None = None) -> str:
        """Write the file. Without the SHA it replaces, GitHub refuses when there is one."""
        payload = {
            "message": "Update triage state",
            "content": base64.b64encode(text.encode()).decode(),
            "branch": BRANCH,
        }
        if replaces:
            payload["sha"] = replaces
        return self._api("PUT", f"contents/{FILE}", payload)["content"]["sha"]

    def _create_branch(self, text: str) -> None:
        """Create the branch with the file as its only content and no history."""
        file = {"path": FILE, "mode": "100644", "type": "blob", "content": text}
        tree = self._api("POST", "git/trees", {"tree": [file]})
        commit = self._api(
            "POST",
            "git/commits",
            {"message": "Start triage state", "tree": tree["sha"], "parents": []},
        )
        self._api("POST", "git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": commit["sha"]})


def _without_old(entries: list[Entry], oldest: datetime) -> list[Entry]:
    """The entries without those before `oldest` that nobody needs any more.

    The newest runs of each issue stay: they show that it was triaged, or that
    it was given up after some failures in a row. Blocked runs do not count there.
    """
    runs = defaultdict(list)
    for e in sorted(entries, key=lambda e: e.at):
        if e.status != "waiting":
            runs[e.repo, e.number].append(e)
    needed = set()
    for own in runs.values():
        needed.add(own[-1])
        needed.update([e for e in own if e.status != "blocked"][-FAILURES_TO_GIVE_UP:])
    return [e for e in entries if e.status == "waiting" or e.at >= oldest or e in needed]


def _format(entries: list[Entry]) -> str:
    items = [
        {
            "repo": e.repo,
            "number": e.number,
            "reporter": e.reporter,
            "at": e.at.astimezone(UTC).isoformat(),
            "status": e.status,
        }
        for e in entries
    ]
    return json.dumps(items, indent=2) + "\n"


def _parse(data: dict[str, Any]) -> list[Entry]:
    try:
        if data["encoding"] != "base64":
            raise ValueError(f"unexpected encoding {data['encoding']!r}")
        items = json.loads(base64.b64decode(data["content"]).decode())
        if not isinstance(items, list):
            raise ValueError("not a list")
        return [_entry(item) for item in items]
    except ValueError as e:
        raise StateError(f"{FILE} is damaged: {e}") from e


def _entry(item: Any) -> Entry:
    if not isinstance(item, dict) or item.keys() != _FIELDS.keys():
        raise ValueError("an entry has the wrong fields")
    for field, kind in _FIELDS.items():
        if type(item[field]) is not kind:
            raise ValueError(f"{field} has the wrong type")
    if item["status"] not in get_args(Status):
        raise ValueError("unknown status")
    return Entry(**item | {"at": datetime.fromisoformat(item["at"])})
