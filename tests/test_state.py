import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from bugpipe.github import GhError
from bugpipe.limits import Entry, Status
from bugpipe.state import State, StateConflict, StateError
from fake_gh import FakeGh, http_error

REPO = "repos/biodatageeks/bug-pipeline"
LOAD = ("GET", f"{REPO}/contents/triage.json?ref=state")
PUT = ("PUT", f"{REPO}/contents/triage.json")
REF = ("GET", f"{REPO}/git/ref/heads/state")
NOW = datetime(2026, 12, 17, 12, 0, 30, 123456, tzinfo=UTC)
STARTED = Entry("polars-bio", 7, "alice", NOW, "started")
WAITING = Entry("formats", 8, "bob", NOW - timedelta(hours=1), "waiting")
NO_FILE = http_error(404, "Not Found")
NO_BRANCH = http_error(404, "No commit found for the ref state")


def file_json(text, sha="abc", **change):
    # GitHub wraps the base64 text at 60 characters.
    content = base64.encodebytes(text.encode()).decode()
    return {"type": "file", "encoding": "base64", "content": content, "sha": sha} | change


def saved(payload):
    return json.loads(base64.b64decode(payload["content"]))


def state(answers, **kw):
    gh = FakeGh(answers)
    return State(runner=gh, **kw), gh


# --- loading ---


@pytest.mark.parametrize("answer", [NO_FILE, NO_BRANCH])
def test_a_missing_record_is_an_error_and_not_an_empty_one(answer):
    # GitHub may also answer 404 for a moment when the file is there.
    s, gh = state({LOAD: answer})
    with pytest.raises(StateError, match="init-state"):
        s.load_entries()
    with pytest.raises(StateError, match="load"):
        s.save_entries([], now=NOW)
    assert gh.writes == []


def test_round_trip():
    s, gh = state({LOAD: file_json("[]"), PUT: {"content": {"sha": "def"}}})
    s.load_entries()
    s.save_entries([STARTED, WAITING], now=NOW)
    text = json.dumps(saved(gh.writes[0][2]))
    again, _ = state({LOAD: file_json(text)})
    assert again.load_entries() == [STARTED, WAITING]


def test_other_errors_are_not_an_empty_list():
    s, _ = state({LOAD: http_error(500, "Server Error")})
    with pytest.raises(GhError):
        s.load_entries()


GOOD = {
    "repo": "formats",
    "number": 1,
    "reporter": "alice",
    "at": "2026-12-17T12:00:00+00:00",
    "status": "done",
}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{",
        "null",
        "{}",
        "[1]",
        json.dumps([{}]),
        json.dumps([GOOD | {"extra": 1}]),
        json.dumps([GOOD | {"status": "paused"}]),
        json.dumps([GOOD | {"status": []}]),
        json.dumps([GOOD | {"number": "1"}]),
        json.dumps([GOOD | {"number": True}]),
        json.dumps([GOOD | {"reporter": None}]),
        json.dumps([GOOD | {"at": "yesterday"}]),
        json.dumps([GOOD | {"at": 5}]),
        json.dumps([GOOD | {"at": "2026-12-17T12:00:00"}]),
    ],
)
def test_a_damaged_file_is_never_replaced(text):
    s, gh = state({LOAD: file_json(text)})
    with pytest.raises(StateError, match="triage.json"):
        s.load_entries()
    with pytest.raises(StateError):
        s.save_entries([], now=NOW)
    assert gh.writes == []


@pytest.mark.parametrize(
    "change",
    [
        {"encoding": "none", "content": ""},  # GitHub does this above 1 MB
        {"content": "!"},
        {"content": base64.b64encode(b"\xff").decode()},
    ],
)
def test_an_unreadable_file_is_an_error(change):
    s, _ = state({LOAD: file_json("[]", **change)})
    with pytest.raises(StateError, match="triage.json"):
        s.load_entries()


# --- saving ---


def test_save_names_the_version_it_replaces():
    s, gh = state({LOAD: file_json("[]", sha="abc"), PUT: {"content": {"sha": "def"}}})
    s.load_entries()
    s.save_entries([STARTED], now=NOW)
    s.save_entries([STARTED], now=NOW)
    method, path, payload = gh.writes[0]
    assert (method, path) == PUT
    assert (payload["branch"], payload["sha"]) == ("state", "abc")
    assert saved(payload) == [
        {
            "repo": "polars-bio",
            "number": 7,
            "reporter": "alice",
            "at": "2026-12-17T12:00:30.123456+00:00",
            "status": "started",
        }
    ]
    assert gh.writes[1][2]["sha"] == "def"


def test_save_before_load_is_refused():
    s, gh = state({})
    with pytest.raises(StateError, match="load"):
        s.save_entries([STARTED], now=NOW)
    assert gh.calls == []


def test_a_change_by_another_run_is_a_conflict():
    s, _ = state({LOAD: file_json("[]"), PUT: http_error(409, "does not match abc")})
    s.load_entries()
    with pytest.raises(StateConflict):
        s.save_entries([STARTED], now=NOW)


# --- creating the record ---

NEW_BRANCH = {
    REF: NO_FILE,
    ("POST", f"{REPO}/git/trees"): {"sha": "tree1", "tree": [{"path": "triage.json", "sha": "blob1"}]},
    ("POST", f"{REPO}/git/commits"): {"sha": "commit1"},
    ("POST", f"{REPO}/git/refs"): {"ref": "refs/heads/state"},
}
BRANCH_EXISTS = {REF: {"ref": "refs/heads/state"}}


def test_create_makes_a_branch_that_holds_only_the_file():
    s, gh = state(NEW_BRANCH)
    s.create()
    (_, trees, tree), (_, commits, commit), (_, refs, ref) = gh.writes
    assert trees == f"{REPO}/git/trees" and set(tree) == {"tree"}
    [file] = tree["tree"]
    assert (file["path"], file["mode"], file["type"]) == ("triage.json", "100644", "blob")
    assert json.loads(file["content"]) == []
    assert commits == f"{REPO}/git/commits"
    assert (commit["tree"], commit["parents"]) == ("tree1", [])
    assert (refs, ref) == (f"{REPO}/git/refs", {"ref": "refs/heads/state", "sha": "commit1"})


def test_create_on_a_branch_without_the_file():
    s, gh = state(BRANCH_EXISTS | {PUT: {"content": {"sha": "d"}}})
    s.create()
    [(_, _, payload)] = gh.writes
    assert saved(payload) == [] and "sha" not in payload


@pytest.mark.parametrize(
    "answers",
    [
        # Without a SHA, GitHub refuses to replace a file that exists.
        BRANCH_EXISTS | {PUT: http_error(422, 'Invalid request.\n\n"sha" wasn\'t supplied.')},
        # The branch is there, although the read before said 404.
        NEW_BRANCH | {("POST", f"{REPO}/git/refs"): http_error(422, "Reference already exists")},
    ],
)
def test_create_never_replaces_a_record(answers):
    s, _ = state(answers)
    with pytest.raises(StateError, match="exists already"):
        s.create()


def test_other_errors_while_creating():
    s, _ = state(NEW_BRANCH | {("POST", f"{REPO}/git/refs"): http_error(403, "Forbidden")})
    with pytest.raises(GhError):
        s.create()


# --- what is saved ---


def test_other_errors_while_saving_are_not_conflicts():
    s, _ = state({LOAD: file_json("[]"), PUT: http_error(403, "Forbidden")})
    s.load_entries()
    with pytest.raises(GhError):
        s.save_entries([STARTED], now=NOW)


def kept(*ages):
    """Which of the entries, given as (number, status, age in days), are still there after a save."""
    s, gh = state({LOAD: file_json("[]"), PUT: {"content": {"sha": "d"}}})
    s.load_entries()
    entries = [Entry("formats", n, "bob", NOW - timedelta(days=d), status) for n, status, d in ages]
    s.save_entries(entries, now=NOW)
    ats = [datetime.fromisoformat(e["at"]) for e in saved(gh.writes[0][2])]
    return [(NOW - at).days for at in ats]


def test_old_entries_are_dropped_except_waiting_ones():
    new = [(1, "done", day) for day in (30, 3, 2, 1)]
    assert kept(*new, (1, "done", 31), (1, "started", 32), (1, "waiting", 400)) == [30, 3, 2, 1, 400]


def test_the_newest_entry_of_an_issue_is_never_dropped():
    # Without it, the issue would look as if it was never triaged.
    assert kept((1, "done", 400), (2, "done", 300), (2, "waiting", 200)) == [400, 300, 200]


def test_three_old_failures_in_a_row_are_not_forgotten():
    # With fewer, an issue that was given up would be tried again.
    assert kept((1, "started", 103), (1, "done", 104), (1, "started", 101), (1, "started", 102)) == [
        103,
        101,
        102,
    ]


def test_old_failures_are_not_forgotten_because_of_blocked_runs():
    runs = [(1, "failed", 106), (1, "failed", 105), (1, "blocked", 104), (1, "blocked", 103)]
    assert kept(*runs, (1, "failed", 102)) == [106, 105, 102]
    # The newest run stays in any case.
    assert kept(*runs) == [106, 105, 103]


@pytest.mark.parametrize("status", get_args(Status))
def test_every_status_can_be_saved_and_loaded(status):
    s, gh = state({LOAD: file_json("[]"), PUT: {"content": {"sha": "def"}}})
    s.load_entries()
    s.save_entries([replace(STARTED, status=status)], now=NOW)
    again, _ = state({LOAD: file_json(json.dumps(saved(gh.writes[0][2])))})
    assert again.load_entries() == [replace(STARTED, status=status)]


def test_another_repo():
    path = "repos/me/test/contents/triage.json?ref=state"
    s, _ = state({("GET", path): file_json("[]")}, repo="me/test")
    assert s.load_entries() == []


# --- the kind and the outcome ---

# What the file had before the kind was recorded.
OLD = [
    {"repo": "polars-bio", "number": 7, "reporter": "alice", "at": "2026-12-17T12:00:30.123456+00:00", "status": "done"},
    {"repo": "formats", "number": 8, "reporter": "bob", "at": "2026-12-17T11:00:30.123456+00:00", "status": "waiting"},
]  # fmt: skip


def test_old_entries_without_kind_load_and_save_unchanged():
    s, gh = state({LOAD: file_json(json.dumps(OLD)), PUT: {"content": {"sha": "def"}}})
    entries = s.load_entries()
    assert [(e.kind, e.outcome) for e in entries] == [(None, None)] * 2
    s.save_entries(entries, now=NOW)
    assert gh.writes[0][2]["content"] == base64.b64encode((json.dumps(OLD, indent=2) + "\n").encode()).decode()


def test_kind_and_outcome_round_trip():
    done = replace(STARTED, status="done", kind="feature", outcome="feature_new")
    s, gh = state({LOAD: file_json("[]"), PUT: {"content": {"sha": "def"}}})
    s.load_entries()
    s.save_entries([done, STARTED], now=NOW)
    items = saved(gh.writes[0][2])
    assert items[0]["kind"] == "feature" and items[0]["outcome"] == "feature_new"
    assert "kind" not in items[1] and "outcome" not in items[1]
    again, _ = state({LOAD: file_json(json.dumps(items))})
    assert again.load_entries() == [done, STARTED]


def test_an_unknown_but_well_formed_value_is_kept_unchanged():
    items = [OLD[0] | {"kind": "wish", "outcome": "maybe_later"}]
    s, gh = state({LOAD: file_json(json.dumps(items)), PUT: {"content": {"sha": "def"}}})
    s.save_entries(s.load_entries(), now=NOW)
    assert gh.writes[0][2]["content"] == base64.b64encode((json.dumps(items, indent=2) + "\n").encode()).decode()


@pytest.mark.parametrize(
    "value", [3, None, ["bug"], "Bug", "a" * 41, "", "x\ny", "not a word", "bug;"]
)
@pytest.mark.parametrize("field", ["kind", "outcome"])
def test_a_malformed_value_is_dropped_with_a_warning(field, value, capsys):
    s, _ = state({LOAD: file_json(json.dumps([OLD[0] | {field: value}, OLD[1]]))})
    first, second = s.load_entries()
    assert getattr(first, field) is None and second == s.load_entries()[1]
    assert f"Dropped the {field} of polars-bio#7" in capsys.readouterr().err
