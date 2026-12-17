"""The record of triage runs: `triage.json` on the branch `state`.

It is read and written through the GitHub API, so no checkout is needed.
"""

import base64
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from bugpipe.github import PIPELINE_REPO, GhError, Runner, api, run_gh
from bugpipe.limits import FAILURES_TO_GIVE_UP, Entry

BRANCH = "state"
FILE = "triage.json"
KEEP = timedelta(days=30)

_FIELDS = {"repo": str, "number": int, "reporter": str, "at": str, "status": str}
_STATUSES = ("started", "waiting", "done")


class StateError(Exception):
    """The record cannot be read, or must not be written now."""


class StateConflict(StateError):
    """Another run changed the record since it was loaded. Load it again and retry."""


class State:
    def __init__(self, repo: str = PIPELINE_REPO, runner: Runner = run_gh) -> None:
        self._base = f"repos/{repo}"
        self._runner = runner
        self._loaded = False
        self._sha: str | None = None  # version of the file; None when there is no file

    def _api(self, method: str, path: str, payload: Any = None) -> Any:
        return api(self._runner, method, f"{self._base}/{path}", payload)

    def load_entries(self) -> list[Entry]:
        """The saved entries; none when the branch or the file does not exist yet."""
        self._loaded = False
        try:
            data = self._api("GET", f"contents/{FILE}?ref={BRANCH}")
        except GhError as e:
            if e.status != 404:
                raise
            entries, sha = [], None
        else:
            entries, sha = _parse(data), data["sha"]
        self._loaded, self._sha = True, sha
        return entries

    def save_entries(self, entries: list[Entry], now: datetime | None = None) -> None:
        """Replace the version that was loaded, without entries that are too old to matter.

        Raises StateConflict when another run saved in the meantime.
        """
        if not self._loaded:
            raise StateError("load the entries before saving them")
        text = _format(_without_old(entries, (now or datetime.now(UTC)) - KEEP))
        # GitHub answers 409 when the SHA is outdated, and 422 when the file or
        # the branch should not exist yet but does.
        conflicts = (409,) if self._sha else (409, 422)
        try:
            if self._sha or self._branch_exists():
                self._sha = self._put(text)
            else:
                self._sha = self._create_branch(text)
        except GhError as e:
            if e.status in conflicts:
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

    def _put(self, text: str) -> str:
        payload = {
            "message": "Update triage state",
            "content": base64.b64encode(text.encode()).decode(),
            "branch": BRANCH,
        }
        if self._sha:
            payload["sha"] = self._sha
        return self._api("PUT", f"contents/{FILE}", payload)["content"]["sha"]

    def _create_branch(self, text: str) -> str:
        """Create the branch with the file as its only content and no history."""
        file = {"path": FILE, "mode": "100644", "type": "blob", "content": text}
        tree = self._api("POST", "git/trees", {"tree": [file]})
        commit = self._api(
            "POST",
            "git/commits",
            {"message": "Start triage state", "tree": tree["sha"], "parents": []},
        )
        self._api("POST", "git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": commit["sha"]})
        return tree["tree"][0]["sha"]


def _without_old(entries: list[Entry], oldest: datetime) -> list[Entry]:
    """The entries without those before `oldest` that nobody needs any more.

    The newest runs of each issue stay: they show that it was triaged, or that
    it was given up after some failures in a row.
    """
    times = defaultdict(list)
    for e in entries:
        if e.status != "waiting":
            times[e.repo, e.number].append(e.at)
    return [
        e
        for e in entries
        if e.status == "waiting"
        or e.at >= oldest
        or e.at in sorted(times[e.repo, e.number])[-FAILURES_TO_GIVE_UP:]
    ]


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
    if item["status"] not in _STATUSES:
        raise ValueError("unknown status")
    return Entry(**item | {"at": datetime.fromisoformat(item["at"])})
