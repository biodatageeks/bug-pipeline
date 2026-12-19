"""The records on the branch `state`, and the one of triage runs, `triage.json`.

They are read and written through the GitHub API, so no checkout is needed. A
missing record is an error: taken for an empty one, it would make every issue new.
"""

import base64
import json
import re
import sys
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

from bugpipe.github import PIPELINE_REPO, GhError, Runner, api, run_gh
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry, Status

BRANCH = "state"
FILE = "triage.json"
KEEP = timedelta(days=30)

_FIELDS = {"repo": str, "number": int, "reporter": str, "at": str, "status": str}
# Entries from before the kind was recorded have neither.
_OPTIONAL = ("kind", "outcome")


class StateError(Exception):
    """The record cannot be read, or must not be written now."""


class NoRecord(StateError):
    """The file was never created."""


class StateConflict(StateError):
    """Another run changed the record since it was loaded. Load it again and retry."""


class Record:
    """A file on the branch that holds a list as JSON."""

    def __init__(self, file: str, repo: str = PIPELINE_REPO, runner: Runner = run_gh) -> None:
        self.file = file
        self._base = f"repos/{repo}"
        self._runner = runner
        self._sha: str | None = None  # version of the file that was loaded

    def _api(self, method: str, path: str, payload: Any = None) -> Any:
        return api(self._runner, method, f"{self._base}/{path}", payload)

    def load[T](self, parse: Callable[[list[Any]], T]) -> T:
        """Read the file. `parse` raises ValueError if the list is not as it should be."""
        self._sha = None
        try:
            data = self._api("GET", f"contents/{self.file}?ref={BRANCH}")
        except GhError as e:
            if e.status != 404:
                raise
            raise NoRecord(
                f"there is no {self.file} on the branch {BRANCH}; "
                "if it was never created, run `bugpipe init-state`"
            ) from e
        try:
            parsed = parse(_items(data))
        except ValueError as e:
            raise StateError(f"{self.file} is damaged: {e}") from e
        self._sha = data["sha"]
        return parsed

    def create(self) -> None:
        """Create the record with an empty list. Never replaces one that exists."""
        try:
            # Both ways fail when the file is there after all.
            if self._branch_exists():
                self._put(_text([]))
            else:
                self._create_branch(_text([]))
        except GhError as e:
            if e.status in (409, 422):
                raise StateError(f"{self.file} was not created, because it exists already") from e
            raise

    def save(self, items: list[Any]) -> None:
        """Replace the version that was loaded.

        Raises StateConflict when another run saved in the meantime.
        """
        if not self._sha:
            raise StateError(f"load {self.file} before saving it")
        try:
            self._sha = self._put(_text(items), self._sha)
        except GhError as e:
            if e.status == 409:  # the SHA is outdated
                raise StateConflict(f"{self.file} was changed by another run") from e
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
            "message": f"Update {self.file}",
            "content": base64.b64encode(text.encode()).decode(),
            "branch": BRANCH,
        }
        if replaces:
            payload["sha"] = replaces
        return self._api("PUT", f"contents/{self.file}", payload)["content"]["sha"]

    def _create_branch(self, text: str) -> None:
        """Create the branch with the file as its only content and no history."""
        file = {"path": self.file, "mode": "100644", "type": "blob", "content": text}
        tree = self._api("POST", "git/trees", {"tree": [file]})
        commit = self._api(
            "POST",
            "git/commits",
            {"message": f"Start {self.file}", "tree": tree["sha"], "parents": []},
        )
        self._api("POST", "git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": commit["sha"]})


class State(Record):
    """The triage runs."""

    def __init__(self, repo: str = PIPELINE_REPO, runner: Runner = run_gh) -> None:
        super().__init__(FILE, repo, runner)

    def load_entries(self) -> list[Entry]:
        return self.load(lambda items: [_entry(item) for item in items])

    def save_entries(self, entries: list[Entry], now: datetime | None = None) -> None:
        """Save the entries, without those that are too old to matter."""
        kept = _without_old(entries, (now or datetime.now(UTC)) - KEEP)
        self.save([_item(e) for e in kept])


def _text(items: list[Any]) -> str:
    return json.dumps(items, indent=2) + "\n"


def _items(data: dict[str, Any]) -> list[Any]:
    """The list in a file, from GitHub's answer."""
    if data["encoding"] != "base64":
        raise ValueError(f"unexpected encoding {data['encoding']!r}")
    items = json.loads(base64.b64decode(data["content"]).decode())
    if not isinstance(items, list):
        raise ValueError("not a list")
    return items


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


def _item(e: Entry) -> dict[str, Any]:
    item = {
        "repo": e.repo,
        "number": e.number,
        "reporter": e.reporter,
        "at": e.at.astimezone(UTC).isoformat(),
        "status": e.status,
    }
    for field in _OPTIONAL:
        if getattr(e, field) is not None:
            item[field] = getattr(e, field)
    return item


def _entry(item: Any) -> Entry:
    if not isinstance(item, dict) or not _FIELDS.keys() <= item.keys() <= {*_FIELDS, *_OPTIONAL}:
        raise ValueError("an entry has the wrong fields")
    for field, kind in _FIELDS.items():
        if type(item[field]) is not kind:
            raise ValueError(f"{field} has the wrong type")
    if item["status"] not in get_args(Status):
        raise ValueError("unknown status")
    item = dict(item)
    for field in _OPTIONAL:
        # A value that this code does not know stays as it is: a newer run may have written it.
        if field in item and not _opaque(item[field]):
            print(f"Dropped the {field} of {item['repo']}#{item['number']}: not a short word.", file=sys.stderr)
            del item[field]
    return Entry(**item | {"at": datetime.fromisoformat(item["at"])})


def _opaque(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z_]{1,40}", value) is not None
