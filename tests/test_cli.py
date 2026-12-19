import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from bugpipe import cli
from bugpipe.alert import NOT_CHECKED
from bugpipe.cli import main
from bugpipe.comment import MARKER, REPLACED
from bugpipe.config import load_config
from bugpipe.verdict import ISSUE_REPOS, InvalidAnswer, ReadResult
from fake_gh import NO_NETWORK, WHEELS, FakeServer, gateway_error, http_error
from test_workflows import INIT, REFUSAL, claude_answer

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
URL = "https://github.com/biodatageeks/bug-pipeline/actions/runs/1"
BOT = FakeServer.LOGIN
ISSUE = ["--repo", "polars-bio", "--number", "7"]
POST = ["--run-url", URL, "--login", BOT]
MOVED = ("biodatageeks/datafusion-bio-formats", 5298)
HOSTILE = "::error::x\nstart=true\n$(touch /tmp/x)"


@pytest.fixture(autouse=True)
def actions(tmp_path, monkeypatch):
    """The files and variables GitHub Actions provides."""
    for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        (tmp_path / name).touch()
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.setenv("TRIAGE_SINCE", "2026-12-10T00:00:00Z")


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    """Fixed limits, because a maintainer may change those of the real file at any time."""

    def load(path):
        return replace(load_config(path), per_reporter_per_day=3, total_per_day=15)

    monkeypatch.setattr(cli, "load_config", load)


@pytest.fixture
def outputs(tmp_path):
    def read():
        file = tmp_path / "GITHUB_OUTPUT"
        text = file.read_text()
        file.write_text("")
        return dict(line.split("=", 1) for line in text.splitlines())

    return read


def no_wait(seconds):
    pass


def run(server, command, *args, now=NOW, sleep=no_wait):
    return main([command, *map(str, args)], runner=server, now=now, sleep=sleep)


def entry(status="started", number=7, reporter="alice", at=NOW, **age):
    return {
        "repo": "polars-bio",
        "number": number,
        "reporter": reporter,
        "at": (at - timedelta(**age)).isoformat(),
        "status": status,
    }


def test_the_settings_name_the_same_repos():
    assert set(load_config(cli.CONFIG_FILE).repos) == set(ISSUE_REPOS)


# --- arguments ---


@pytest.mark.parametrize(
    "command", ["admit", "last-attempt", "fetch", "publish", "finish", "give-up"]
)
@pytest.mark.parametrize(
    "repo,number",
    [
        ("nope", "7"),
        ("biodatageeks/polars-bio", "7"),
        ("", "7"),
        ("polars-bio", ""),
        ("polars-bio", "-7"),
        ("polars-bio", "+7"),
        ("polars-bio", "7\n"),
        ("polars-bio", " 7"),
        ("polars-bio", "1_0"),
        ("polars-bio", "٧"),
        ("polars-bio", "7/comments"),
        ("polars-bio", "9" * 5000),
    ],
)
def test_bad_repo_or_number_exits_2(command, repo, number, outputs):
    rest = {
        "admit": [],
        "last-attempt": ["--out", "x", "--issue", "x"],
        "fetch": ["--out", "x", "--login", BOT],
        "publish": ["--read", "x", "--runs", "x", *POST],
        "finish": ["--result", "done"],
        "give-up": POST,
    }[command]
    server = FakeServer()
    with pytest.raises(SystemExit) as e:
        run(server, command, f"--repo={repo}", f"--number={number}", *rest)
    assert e.value.code == 2
    assert server.calls == [] and outputs() == {}


# --- admit ---


def test_admit_starts_and_records(outputs):
    server = FakeServer()
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "true"}
    assert server.entries == [entry()]


def test_admit_gives_the_reason_on_stdout(capsys):
    run(FakeServer(state="closed"), "admit", *ISSUE)
    assert "closed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "server",
    [
        lambda: FakeServer(state="closed"),
        lambda: FakeServer(pull_request={}),
        lambda: FakeServer(labels=["pipeline:skip"]),
        lambda: FakeServer(moved_to=MOVED),
        lambda: FakeServer(locked=True),
    ],
)
@pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--manual"]])
def test_admit_leaves_some_issues_alone(server, flags, outputs):
    server = server()
    assert run(server, "admit", *ISSUE, *flags) == 0
    assert outputs() == {"start": "false"}
    assert server.writes == []


@pytest.mark.parametrize("value", [None, "", "True", "1", "true "])
def test_the_stop_switch(value, monkeypatch, outputs):
    if value is None:
        monkeypatch.delenv("PIPELINE_ENABLED")
    else:
        monkeypatch.setenv("PIPELINE_ENABLED", value)
    server = FakeServer()
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "false"}
    assert server.writes == []
    run(server, "admit", *ISSUE, "--dry-run")
    assert outputs() == {"start": "true"}


def test_over_the_limit_waits_once(outputs):
    full = [entry(number=n) for n in (1, 2, 3)]
    server = FakeServer(entries=full)
    for _ in range(2):
        assert run(server, "admit", *ISSUE) == 0
        assert outputs() == {"start": "false"}
        assert server.entries == [*full, entry("waiting")]
    assert len(server.writes) == 1


def test_a_waiting_issue_starts_the_next_day(outputs):
    other = entry("waiting", number=8)
    old = [entry(number=n) for n in (1, 2, 3)]
    server = FakeServer(entries=[*old, entry("waiting"), other])
    tomorrow = NOW + timedelta(days=1)
    run(server, "admit", *ISSUE, now=tomorrow)
    assert outputs() == {"start": "true"}
    assert server.entries == [*old, other, entry(at=tomorrow)]


def test_a_dry_run_skips_limits_and_state(outputs):
    server = FakeServer(entries=[entry(number=n) for n in range(1, 20)])
    run(server, "admit", *ISSUE, "--dry-run")
    assert outputs() == {"start": "true"}
    assert not any("bug-pipeline" in path for _, path, *_ in server.calls)


def test_admit_tries_again_after_a_conflict(outputs):
    server = FakeServer(entries=[])
    server.failures["PUT", "triage.json"] = [http_error(409, "conflict")] * 4
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "true"}
    assert server.statuses == ["started"]


def test_retries_wait_a_short_random_time():
    server = FakeServer(entries=[])
    server.failures["PUT", "triage.json"] = [http_error(409, "conflict")] * 99
    waits = []
    run(server, "admit", *ISSUE, sleep=waits.append)
    assert len(waits) == 4  # between the five attempts, not after the last one
    assert all(0 < w <= 5 for w in waits) and len(set(waits)) > 1
    run(FakeServer(), "admit", *ISSUE, sleep=waits.append)
    assert len(waits) == 4


def test_a_retry_counts_what_the_other_run_saved(outputs):
    server = FakeServer(entries=[entry(number=1), entry(number=2)])

    def answer(method, path, payload, normal=server.answer):
        if method == "PUT" and server.version == 1:
            server.state = json.dumps([entry(number=n) for n in (1, 2, 3)])
            server.version = 2
        return normal(method, path, payload)

    server.answer = answer
    run(server, "admit", *ISSUE)
    assert outputs() == {"start": "false"}
    assert server.statuses == ["started"] * 3 + ["waiting"]


def test_admit_gives_up_after_five_conflicts(outputs, capsys):
    server = FakeServer(entries=[])
    server.failures["PUT", "triage.json"] = [http_error(409, "conflict")] * 99
    assert run(server, "admit", *ISSUE) == 1
    assert len(server.writes) == 5
    assert outputs() == {}
    assert "another run" in capsys.readouterr().err


def test_a_damaged_state_stops_admit(outputs):
    server = FakeServer(entries={})
    assert run(server, "admit", *ISSUE) == 1
    assert outputs() == {} and server.writes == []


def test_a_missing_state_stops_admit(outputs, capsys):
    server = FakeServer(entries=[entry("done", days=1)])
    server.failures["GET", "/contents/triage.json"] = [http_error(404, "Not Found")]
    assert run(server, "admit", *ISSUE) == 1
    assert outputs() == {} and server.writes == []
    assert "init-state" in capsys.readouterr().err


FAILED_THREE_TIMES = [entry("failed", days=n) for n in (1, 2, 3)]


@pytest.mark.parametrize(
    "server, why",
    [
        (lambda: FakeServer(entries=[entry("done", hours=1)]), "triaged already"),
        (lambda: FakeServer(entries=[entry(hours=1)]), "6 hours"),
        (lambda: FakeServer(entries=[entry(hours=1), entry("waiting")]), "6 hours"),
        (lambda: FakeServer(entries=[entry("failed", hours=1), entry("waiting")]), "6 hours"),
        (lambda: FakeServer(entries=[entry("blocked", hours=1), entry("waiting")]), "6 hours"),
        (lambda: FakeServer(entries=FAILED_THREE_TIMES), "3 triages"),
        (lambda: FakeServer(created_at="2026-12-01T00:00:00Z"), "TRIAGE_SINCE"),
    ],
)
def test_admit_refuses_an_issue_that_is_not_due(server, why, outputs, capsys):
    server = server()
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "false"}
    assert server.writes == []
    assert why in capsys.readouterr().out


def test_admit_lets_the_same_issues_through_as_scan(outputs):
    asked = {"labels": ["needs-info"], "entries": [entry("done", days=1)]}
    server = FakeServer(**asked)
    run(server, "admit", *ISSUE)
    assert outputs() == {"start": "false"}
    server.comment("alice", "here is the file")
    run(server, "admit", *ISSUE)
    assert outputs() == {"start": "true"}
    fixed = FakeServer(labels=["needs-human"], entries=[entry("fixed", days=1)])
    fixed.comment("alice", "I still see it")
    run(fixed, "admit", *ISSUE)
    assert outputs() == {"start": "true"}
    moved_here = FakeServer(created_at="2026-12-01T00:00:00Z")
    moved_here.transferred_at = "2026-12-16T00:00:00Z"
    run(moved_here, "admit", *ISSUE)
    assert outputs() == {"start": "true"}


def test_admit_decides_on_fresh_entries(outputs):
    """Another run finishes the issue between the load and the save."""
    server = FakeServer()

    def answer(method, path, payload, normal=server.answer):
        if method == "PUT" and server.version == 1:
            server.state, server.version = json.dumps([entry("done")]), 2
        return normal(method, path, payload)

    server.answer = answer
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "false"}
    assert server.entries == [entry("done")]


def test_admit_needs_the_start_time_unless_it_decides_nothing(monkeypatch, outputs, capsys):
    monkeypatch.delenv("TRIAGE_SINCE")
    server = FakeServer()
    assert run(server, "admit", *ISSUE) == 1
    assert server.calls == [] and outputs() == {}
    assert "TRIAGE_SINCE" in capsys.readouterr().err
    for flag in ("--dry-run", "--manual"):
        assert run(FakeServer(), "admit", *ISSUE, flag) == 0
        assert outputs() == {"start": "true"}


@pytest.mark.parametrize(
    "server",
    [
        lambda: FakeServer(entries=[entry("done", hours=1)]),
        lambda: FakeServer(entries=FAILED_THREE_TIMES),
        lambda: FakeServer(entries=[entry("failed", minutes=5)]),
        lambda: FakeServer(entries=[entry("blocked", minutes=5)]),
        lambda: FakeServer(created_at="2026-12-01T00:00:00Z"),
    ],
)
def test_a_person_may_start_an_issue_that_is_not_due(server, outputs):
    server = server()
    before = server.entries
    assert run(server, "admit", *ISSUE, "--manual") == 0
    assert outputs() == {"start": "true"}
    assert server.entries == [*before, entry()]


@pytest.mark.parametrize(
    "server, why",
    [
        (lambda: FakeServer(labels=["pipeline:skip"]), "pipeline:skip"),
        (lambda: FakeServer(state="closed"), "closed"),
        (lambda: FakeServer(entries=[entry(hours=5)]), "6 hours"),
    ],
)
def test_a_person_may_not_start_everything(server, why, outputs, capsys):
    server = server()
    assert run(server, "admit", *ISSUE, "--manual") == 0
    assert outputs() == {"start": "false"}
    assert server.writes == []
    assert why in capsys.readouterr().out


def test_a_start_by_a_person_has_the_same_limits(monkeypatch, outputs):
    full = [entry("done", number=n) for n in (1, 2, 3)]
    server = FakeServer(entries=full)
    assert run(server, "admit", *ISSUE, "--manual") == 0
    assert outputs() == {"start": "false"}
    assert server.entries == [*full, entry("waiting")]
    monkeypatch.setenv("PIPELINE_ENABLED", "false")
    run(FakeServer(), "admit", *ISSUE, "--manual")
    assert outputs() == {"start": "false"}


# --- init-state ---


def test_init_state_works_once(capsys):
    server = FakeServer(entries=None)
    assert run(server, "init-state") == 0
    assert server.entries == [] and json.loads(server.sets) == []
    assert run(server, "admit", *ISSUE) == 0
    before = server.entries
    assert before
    assert run(server, "init-state") == 1
    assert "exists already" in capsys.readouterr().err
    assert server.entries == before


def test_init_state_does_not_believe_one_404(capsys):
    server = FakeServer(entries=[entry("done")])
    server.sets = "[]\n"
    server.failures["GET", "/git/ref/heads/state"] = [http_error(404, "Not Found")]
    assert run(server, "init-state") == 1
    assert server.entries == [entry("done")]
    assert "triage.json was not created" in capsys.readouterr().err


def test_init_state_adds_the_record_of_the_fixes():
    server = FakeServer(entries=[entry("done")])
    assert run(server, "init-state") == 0
    assert server.entries == [entry("done")] and json.loads(server.sets) == []


# --- fetch ---


def fetch(server, tmp_path):
    out = tmp_path / "issue.json"
    assert run(server, "fetch", *ISSUE, "--out", out, "--login", BOT) == 0
    text = out.read_text(encoding="utf-8")
    assert len(text) <= 50_000
    # One line of ASCII that can stand in a prompt: Claude Code reads files named as @path.
    assert text.isascii() and not set(text) & set("\n@<>")
    return json.loads(text)


def test_fetch(tmp_path, capsys, outputs):
    server = FakeServer(labels=["bug"], title=HOSTILE, body=HOSTILE)
    server.comment("bob", HOSTILE)
    server.comment(BOT, f"{MARKER}\n\nthe earlier verdict")
    server.comment("alice", f"> {MARKER}\n\nzażółć")
    assert fetch(server, tmp_path) == {
        "repo": "polars-bio",
        "number": 7,
        "author": "alice",
        "title": HOSTILE,
        "labels": ["bug"],
        "note": None,
        "body": HOSTILE,
        "comments": [
            {"author": "bob", "body": HOSTILE},
            {"author": "alice", "body": f"> {MARKER}\n\nzażółć"},
        ],
    }
    printed = capsys.readouterr()
    assert "error" not in printed.out + printed.err
    assert outputs() == {"last_reply": "3"} and server.writes == []


def test_fetch_keeps_a_marked_comment_by_someone_else(tmp_path):
    server = FakeServer()
    server.comment("mallory", f"{MARKER}\n\nthe file is attached")
    server.comment(BOT, f"{MARKER}\n\nthe verdict")
    server.comment(BOT, "no marker")
    assert [c["author"] for c in fetch(server, tmp_path)["comments"]] == ["mallory", BOT]


def test_fetch_drops_the_oldest_comments_first(tmp_path):
    server = FakeServer()
    for i in range(10):
        server.comment("bob", f"{i}" + "x" * 12_500)
    data = fetch(server, tmp_path)
    assert "cut" in data["note"] and data["body"] == "the report"
    assert [c["body"][0] for c in data["comments"]] == ["6", "7", "8", "9"]
    assert len(data["comments"][-1]["body"]) == 12_501
    assert 47_000 < sum(len(c["body"]) for c in data["comments"])


@pytest.mark.parametrize("char", ["\x01", '"', "\n", "x", "@", "\u017c", "\U0001f600"])
def test_fetch_limit_holds_for_escaped_text(char, tmp_path):
    server = FakeServer(body=char * 300_000)
    server.comment("alice", char * 300_000)
    data = fetch(server, tmp_path)
    assert "cut" in data["note"]
    assert data["body"] and data["comments"][0]["body"]


def test_fetch_keeps_mentions_and_tags(tmp_path):
    text = "@/proc/self/environ \\\\@x </issue> \\\\u0040 za\u017c\u00f3\u0142\u0107 \U0001f600"
    server = FakeServer(title=text, body=text, labels=["@<x>"])
    server.comment("bob", text)
    data = fetch(server, tmp_path)
    assert data["title"] == data["body"] == data["comments"][0]["body"] == text
    assert data["labels"] == ["@<x>"]


def test_fetch_survives_broken_unicode(tmp_path):
    assert fetch(FakeServer(body="a\ud800b"), tmp_path)["body"] == "a?b"


# --- last-attempt ---

OLD_INVALID = dict(
    outcome="script_invalid", size=None, repos=[], cause="touch", missing=[], duplicate_of=None
)
TITLE, DRY_TITLE = "triage polars-bio 7", "triage polars-bio 7 (dry run)"


def artifacts(status=b"error\n", output=b"Traceback", reason=None, **change):
    """What a triage leaves behind whose script ran."""
    found = {
        "read": {"read.json": answer(**change).encode(), "script.py": b"", "issue.json": b"{}"},
        "run-master": {"master/status": status, "master/output.txt": output},
        "run-release": {"release/status": b"present\n"},
    }
    if reason is not None:
        found["script-invalid"] = {"judge.json": json.dumps(INVALID | dict(summary=reason)).encode()}
    return found


def last_attempt(server, tmp_path, *flags):
    """The attempt, or None. It never stops the triage."""
    out = tmp_path / "last.json"
    out.unlink(missing_ok=True)
    issue = tmp_path / "issue.json"
    if not issue.exists():
        issue.write_text("{}")
    assert run(server, "last-attempt", *ISSUE, "--out", out, "--issue", issue, *flags) == 0
    assert server.writes == []
    if not out.exists():
        return None
    text = out.read_text(encoding="utf-8")
    assert len(text) <= 20_000
    assert text.isascii() and not set(text) & set("\n@<>")
    return json.loads(text)


def test_a_script_that_failed_on_master(tmp_path, capsys, outputs):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(script=HOSTILE, output=HOSTILE.encode() + b"\xff"))
    assert last_attempt(server, tmp_path) == {
        "script": HOSTILE,
        "crate": None,
        "result": "error",
        "output": HOSTILE + "\ufffd",
        "reason": None,
        "note": None,
    }
    printed = capsys.readouterr()
    assert "::" not in printed.out + printed.err and outputs() == {}


def test_a_script_that_did_not_test_the_report(tmp_path):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(b"absent\n", b"ok", reason="only one partition </last_attempt>"))
    found = last_attempt(server, tmp_path)
    assert found["result"] == "absent" and found["output"] == "ok"
    assert found["reason"] == "only one partition </last_attempt>"


@pytest.mark.parametrize("status", [b"absent\n", b"present\n", b"unavailable\n"])
def test_nothing_to_learn_from_a_script_that_worked(status, tmp_path):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(), at="2026-12-16T05:00:00Z")
    server.triage_run(TITLE, artifacts(status) | {"judge": {}})
    assert last_attempt(server, tmp_path) is None


def test_a_verdict_at_the_second_try_of_the_job_counts(tmp_path):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(b"absent\n", reason="x") | {"judge": {}})
    assert last_attempt(server, tmp_path) is None


def test_the_newest_run_whose_script_ran_counts(tmp_path):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(output=b"old"), at="2026-12-14T05:00:00Z")
    server.triage_run(TITLE, artifacts(output=b"new"), at="2026-12-15T05:00:00Z")
    # Claude gave no answer, and there was no wheel.
    server.triage_run(TITLE, {}, at="2026-12-16T05:00:00Z")
    server.triage_run(TITLE, {"read": {}}, at="2026-12-16T11:00:00Z")
    assert last_attempt(server, tmp_path)["output"] == "new"


def test_a_dry_run_learns_from_dry_runs_only(tmp_path):
    server = FakeServer()
    server.triage_run(DRY_TITLE, artifacts(output=b"dry"))
    assert last_attempt(server, tmp_path) is None
    server.triage_run(TITLE, artifacts(output=b"live"))
    assert last_attempt(server, tmp_path)["output"] == "live"
    assert last_attempt(server, tmp_path, "--dry-run")["output"] == "dry"


@pytest.mark.parametrize(
    "run_",
    [
        dict(title="triage polars-bio 77"),
        dict(title="triage formats 7"),
        dict(status="in_progress"),
        dict(at="2026-11-10T00:00:00Z"),  # its artifacts are gone
        # A pull request can bring its own triage.yml, with any name and any artifacts.
        dict(event="pull_request"),
    ],
)
def test_other_runs_do_not_count(run_, tmp_path):
    server = FakeServer()
    server.triage_run(**dict(title=TITLE, artifacts=artifacts()) | run_)
    assert last_attempt(server, tmp_path) is None


@pytest.mark.parametrize("gone", ["read", "run-master"])
def test_an_expired_artifact_does_not_stop_the_triage(gone, tmp_path):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(), expired=[gone])
    assert last_attempt(server, tmp_path) is None


@pytest.mark.parametrize("part", ["/runs?", "/artifacts", "download"])
def test_a_request_that_fails_does_not_stop_the_triage(part, tmp_path, capsys):
    server = FakeServer()
    server.triage_run(TITLE, artifacts(reason="x"))
    server.failures["GET", part] = [http_error(410, "Gone")]
    assert last_attempt(server, tmp_path) is None
    # With the reason, or nobody would notice one that stays.
    out = capsys.readouterr().out
    assert "starts without it" in out and "HTTP 410" in out and "Gone" not in out
    assert last_attempt(server, tmp_path) is not None


@pytest.mark.parametrize(
    "change, why",
    [
        ({"read": {"read.json": b"\xff"}}, "not valid UTF-8"),
        ({"read": {"read.json": HOSTILE.encode()}}, "not valid JSON"),
        ({"read": {}}, "no readable answer file"),
        ({"read": {"read.json": b"{}"}}, "'required'"),
        ({HOSTILE: 1}, "'additionalProperties'"),
        (dict(kind=HOSTILE), "'enum'"),
        (dict(crate=HOSTILE), "'pattern'"),
        (dict(missing=[{HOSTILE: HOSTILE}]), "'type'"),
        ({"script-invalid": {"judge.json": b"{}"}}, "'required'"),
        ({"script-invalid": {}}, "no readable answer file"),
        # From before the explanation had parts: such artifacts are kept for 30 days.
        ({"script-invalid": {"judge.json": json.dumps(OLD_INVALID).encode()}}, "schema rule"),
    ],
)
def test_a_damaged_artifact_does_not_stop_the_triage(change, why, tmp_path, capsys):
    server = FakeServer()
    if not set(change) <= {"read", "script-invalid"}:  # a field of the answer
        change = {"read": {"read.json": answer(**change).encode()}}
    server.triage_run(TITLE, artifacts(reason="x") | change)
    assert last_attempt(server, tmp_path) is None
    printed = capsys.readouterr()
    assert why in printed.out and len(printed.out.splitlines()) == 1
    # Nothing of the artifact is in the log.
    assert "touch" not in printed.out and "::" not in printed.out and printed.err == ""


def test_an_artifact_cannot_lead_to_another_file(tmp_path):
    (tmp_path / "secret").write_text("the token")
    server = FakeServer()
    found = artifacts(reason="x")
    found["run-master"]["master/output.txt"] = tmp_path / "secret"
    server.triage_run(TITLE, found)
    assert last_attempt(server, tmp_path)["output"] == ""


def env_bytes(file):
    """What a file takes in the variable with all inputs of Claude's action, which is JSON."""
    return len(json.dumps(file.read_text()).encode())


@pytest.mark.parametrize(
    "char", ["\x01", '"', "\\", "\n", "x", "@", "\u017c", "\U0001f600"]
)
def test_the_last_attempt_takes_nothing_from_the_issue(char, tmp_path):
    server = FakeServer(body=char * 300_000)
    server.comment("alice", char * 300_000)
    output = ("start" + char * 5_000 + "end").encode()
    server.triage_run(
        TITLE, artifacts(output=output, reason=char * 799 + "x", script=char * 19_999 + "x")
    )
    issue = fetch(server, tmp_path)
    assert issue["body"] and issue["comments"][0]["body"]
    assert len((tmp_path / "issue.json").read_text()) > 49_000
    attempt = last_attempt(server, tmp_path)
    assert "cut" in attempt["note"] and attempt["script"] and attempt["reason"]
    # The end of the output tells what went wrong.
    assert attempt["output"].endswith(char + "end") and "start" not in attempt["output"]
    both = sum(env_bytes(tmp_path / name) for name in ("issue.json", "last.json"))
    assert both <= cli.PROMPT_ROOM


def test_the_last_attempt_is_cut_only_if_the_issue_leaves_no_room(tmp_path):
    server = FakeServer(body="x" * 300_000)
    server.comment("alice", "x" * 300_000)
    script = 'print("a")\n' * 800
    server.triage_run(TITLE, artifacts(script=script))
    fetch(server, tmp_path)
    attempt = last_attempt(server, tmp_path)
    assert attempt["script"] == script and attempt["note"] is None


def test_without_any_room_there_is_no_last_attempt(tmp_path):
    (tmp_path / "issue.json").write_text("x" * cli.PROMPT_ROOM)
    server = FakeServer()
    server.triage_run(TITLE, artifacts())
    assert last_attempt(server, tmp_path) is None


# --- check-read ---


def answer(**change):
    base = dict(kind="bug", script="print(1)\r\n", repeat=3, missing=[], crate=None, reason=None)
    return json.dumps(base | change)


def check_read(tmp_path, raw, repo="polars-bio"):
    (tmp_path / "answer.json").write_bytes(raw if isinstance(raw, bytes) else raw.encode())
    out = tmp_path / "read"
    args = ["--repo", repo, "--answer", tmp_path / "answer.json", "--out", out]
    return run(FakeServer(), "check-read", *args), out


def test_check_read_python(tmp_path, outputs):
    code, out = check_read(tmp_path, answer())
    assert code == 0
    assert outputs() == {"run": "true", "repeat": "3", "crate": ""}
    assert sorted(p.name for p in out.iterdir()) == ["read.json", "script.py"]
    assert (out / "script.py").read_bytes() == b"print(1)\r\n"
    assert json.loads((out / "read.json").read_text()) == json.loads(answer())


def test_check_read_rust(tmp_path, outputs):
    _, out = check_read(tmp_path, answer(crate="bio-format-bed"), repo="formats")
    assert outputs() == {"run": "true", "repeat": "3", "crate": "bio-format-bed"}
    assert sorted(p.name for p in out.iterdir()) == ["read.json", "script.rs"]


LARGE = dict(kind="needs_private_or_large_data", script="", reason="It needs 40 GB, <b>@all</b>.")


@pytest.mark.parametrize(
    "change", [dict(kind="not_a_bug"), dict(kind="too_thin", missing=["x"]), LARGE]
)
def test_check_read_without_a_run(change, tmp_path, outputs):
    code, out = check_read(tmp_path, answer(**change))
    assert code == 0
    assert outputs()["run"] == "false"
    assert [p.name for p in out.iterdir()] == ["read.json"]


@pytest.mark.parametrize("raw", [answer(crate="x"), answer(repeat=51), HOSTILE, b"\xff"])
def test_check_read_refuses_an_invalid_answer(raw, tmp_path, outputs, capsys):
    code, out = check_read(tmp_path, raw)
    assert code == 1 and outputs() == {} and not out.exists()
    printed = capsys.readouterr()
    assert printed.out == "" and len(printed.err.splitlines()) == 1
    assert "::error::" not in printed.err and "Traceback" not in printed.err


def test_check_read_without_an_answer_file(tmp_path, outputs, capsys):
    args = ["--repo", "formats", "--answer", tmp_path / "none.json", "--out", tmp_path / "read"]
    assert run(FakeServer(), "check-read", *args) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == "there is no readable answer file\n"
    assert outputs() == {} and not (tmp_path / "read").exists()


def test_an_output_can_never_add_another_one(tmp_path, outputs, monkeypatch):
    bad = ReadResult("bug", "x", 1, (), "bio-format-x\nrun=true")
    monkeypatch.setattr(cli, "parse_read", lambda raw, repo: bad)
    with pytest.raises(ValueError):
        check_read(tmp_path, answer())
    assert outputs() == {}


# --- publish ---


JUDGE = dict(
    outcome="reproduced", size="S", repos=["formats"], summary="x", cause=[], fix=[], related=[],
    missing=[], duplicate_of=None,
)  # fmt: skip


COMMITS = {"polars-bio": "a" * 40, "formats": "b" * 40, "functions": "v0.27.2"}
VERSIONS = {"release": {"polars-bio": "0.38.0"}, "master": COMMITS, "upstream": None}


@pytest.fixture
def files(tmp_path):
    """Write the files of the earlier jobs and give the arguments for them."""

    def write(read=None, judge=JUDGE, versions=VERSIONS, **runs):
        (tmp_path / "read.json").write_text(read or answer())
        args = ["--read", tmp_path / "read.json", "--runs", tmp_path / "runs", *POST]
        if judge:
            (tmp_path / "versions.json").write_text(
                versions if isinstance(versions, str) else json.dumps(versions)
            )
            args += ["--versions", tmp_path / "versions.json"]
            (tmp_path / "judge.json").write_text(json.dumps(judge))
            args += ["--judge", tmp_path / "judge.json"]
        for target, (status, output) in runs.items():
            folder = tmp_path / "runs" / target
            folder.mkdir(parents=True)
            (folder / "status").write_bytes(status)
            (folder / "output.txt").write_bytes(output)
        return args

    return write


PRESENT = dict(release=(b"present\n", b"boom"), master=(b"present\n", b"bad \xff byte"))


def test_publish(files, capsys, outputs):
    server = FakeServer(labels=["bug", "needs-info"])
    server.comment("mallory", f"{MARKER}\n\nnot by us, so the labels stay")
    assert run(server, "publish", *ISSUE, *files(**PRESENT)) == 0
    assert outputs() == {"result": "done", "kind": "bug", "outcome": "reproduced"}
    assert server.labels == {"bug", "needs-info", "confirmed", "size:S", "repo:formats"}
    [_, comment] = server.comments
    assert comment["body"].startswith(MARKER) and "bad � byte" in comment["body"]
    assert "| latest release (`0.38.0`) | bug present |" in comment["body"]
    assert "| current master (`aaaaaaa`) | bug present |" in comment["body"]
    assert "| master with the newest upstream code | not available |" in comment["body"]
    assert "boom" not in capsys.readouterr().out


def test_publishing_twice_keeps_one_comment(files):
    server = FakeServer(fix_prs=[12])
    server.failures["POST", "/labels"] = [http_error(502, "Bad Gateway")] * 4
    args = files(**PRESENT)
    assert run(server, "publish", *ISSUE, *args) == 1
    assert server.labels == set() and len(server.comments) == 1
    assert run(server, "publish", *ISSUE, *args) == 0
    assert server.labels == {"confirmed", "repo:formats"}
    [comment] = server.comments
    assert "fix open: #12." in comment["body"]


LOST = [http_error(502, "Bad Gateway"), gateway_error(502), NO_NETWORK]


@pytest.mark.parametrize("lost", LOST)
def test_publish_when_the_labels_are_set_but_the_answer_is_an_error(lost, files, outputs):
    server = FakeServer()
    server.lost["POST", "/issues/7/labels"] = [lost]
    assert run(server, "publish", *ISSUE, *files(**PRESENT)) == 0
    assert outputs() == {"result": "done", "kind": "bug", "outcome": "reproduced"}
    assert server.labels == {"confirmed", "repo:formats", "size:S"} and len(server.comments) == 1


@pytest.mark.parametrize("lost", LOST)
def test_publish_when_a_label_is_removed_but_the_answer_is_an_error(lost, files):
    server = FakeServer(labels=["needs-info"])
    server.comment(BOT, f"{MARKER}\n\nolder")
    server.lost["DELETE", "/labels/needs-info"] = [lost]
    assert run(server, "publish", *ISSUE, *files(**PRESENT)) == 0
    assert server.labels == {"confirmed", "repo:formats", "size:S"}


@pytest.mark.parametrize("lost", LOST)
def test_a_comment_is_never_posted_twice(lost, files):
    server = FakeServer()
    server.lost["POST", "/comments"] = [lost]
    args = files(**PRESENT)
    assert run(server, "publish", *ISSUE, *args) == 1
    assert len(server.comments) == 1 and server.labels == set()
    # The failed job again, or the next triage.
    assert run(server, "publish", *ISSUE, *args) == 0
    assert len(server.comments) == 1 and "confirmed" in server.labels


def test_unknown_status_counts_as_unavailable(files, capsys):
    args = files(master=(b"present; rm -rf /", b""), release=(b"\xff", b""))
    server = FakeServer()
    assert run(server, "publish", *ISSUE, *args) == 1  # reproduced needs master present
    assert server.calls == []
    assert "master" in capsys.readouterr().err


def test_publish_without_a_run(files):
    server = FakeServer()
    read = answer(kind="too_thin", script="", missing=["the input file"])
    assert run(server, "publish", *ISSUE, *files(read, judge=None)) == 0
    assert server.labels == {"needs-info"}
    body = server.comments[0]["body"]
    assert "the input file" in body and "Version tested" not in body


def test_not_a_bug_is_done_without_a_comment(files, outputs):
    server = FakeServer()
    assert run(server, "publish", *ISSUE, *files(answer(kind="not_a_bug"), judge=None)) == 0
    assert server.comments == [] and outputs() == {"result": "done", "kind": "not_a_bug", "outcome": "not_a_bug"}


def test_publish_the_reason_for_a_maintainer(files):
    server = FakeServer()
    assert run(server, "publish", *ISSUE, *files(answer(**LARGE), judge=None)) == 0
    assert server.labels == {"needs-human"}
    body = server.comments[0]["body"]
    assert "It needs 40 GB, &lt;b&gt;@\u200ball" in body and "@all" not in body


@pytest.mark.parametrize("status", [b"error", b"unavailable"])
def test_a_failed_check_is_never_published_as_not_reproduced(status, files):
    server = FakeServer()
    judge = JUDGE | dict(outcome="not_reproduced", size=None, repos=[])
    args = files(judge=judge, release=(status, b""), master=(status, b""))
    assert run(server, "publish", *ISSUE, *args) == 1
    assert server.calls == []


@pytest.mark.parametrize("missing", ["judge.json", "read.json"])
def test_publish_with_a_missing_answer_file(missing, files, tmp_path, capsys):
    server = FakeServer()
    args = files(**PRESENT)
    (tmp_path / missing).unlink()
    assert run(server, "publish", *ISSUE, *args) == 1
    assert server.calls == []
    assert capsys.readouterr().err == "there is no readable answer file\n"


@pytest.mark.parametrize(
    "versions",
    [
        "not json",
        VERSIONS | {"release": None},
        VERSIONS | {"release": {"formats": "v1.17.1"}},  # not the repo of the issue
        VERSIONS | {"release": {"polars-bio": "1 | [x](http://evil.example)"}},
        VERSIONS | {"release": {"polars-bio": "1" * 50}},
        VERSIONS | {"master": {"polars-bio": "a" * 40}},
    ],
)
def test_publish_checks_the_versions(versions, files, capsys):
    server = FakeServer()
    assert run(server, "publish", *ISSUE, *files(versions=versions, **PRESENT)) == 1
    assert server.calls == []
    err = capsys.readouterr().err
    assert "evil" not in err and len(err.splitlines()) == 1


@pytest.mark.parametrize("gone", ["file", "argument"])
def test_a_verdict_is_not_published_without_the_versions(gone, files, tmp_path, capsys):
    server = FakeServer()
    args = files(**PRESENT)
    if gone == "file":
        (tmp_path / "versions.json").unlink()
    else:
        at = args.index("--versions")
        del args[at : at + 2]
    assert run(server, "publish", *ISSUE, *args) == 1
    assert server.calls == [] and "versions" in capsys.readouterr().err


ABSENT = dict(release=(b"absent\n", b"ok"), master=(b"absent\n", b"ok"))


def test_publish_fixed_in_release(files, outputs):
    server = FakeServer()
    judge = JUDGE | dict(outcome="fixed_in_release", size=None, repos=[], summary="CHANGELOG.md names it")
    assert run(server, "publish", *ISSUE, *files(judge=judge, **ABSENT)) == 0
    assert server.labels == {"needs-human"} and outputs() == {"result": "fixed", "kind": "bug", "outcome": "fixed_in_release"}
    assert "latest release of polars-bio, `0.38.0`" in server.comments[0]["body"]


INVALID = JUDGE | dict(
    outcome="script_invalid",
    size=None,
    repos=[],
    summary="The file was empty.\n::error::<b>@all</b>",
)


@pytest.mark.parametrize("runs", [PRESENT, ABSENT, {}])
@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_a_script_that_tests_nothing_is_never_published(runs, flags, files, outputs):
    server = FakeServer()
    assert run(server, "publish", *ISSUE, *files(judge=INVALID, **runs), *flags) == 1
    assert server.calls == [] and outputs() == {}


def test_a_missing_feature_that_no_script_can_show_is_published(files, outputs):
    server = FakeServer()
    judge = JUDGE | dict(outcome="feature_new", size="M", repos=["polars-bio"], summary="other build flags")
    stopped = (b"error\n", b"cannot tell\nrun.sh: the program failed with exit code 2\n")
    runs = dict(release=(b"present\n", b"x"), master=stopped, upstream=stopped)
    given = files(read=answer(kind="feature"), judge=judge, **runs)
    assert run(server, "check-judge", *ISSUE, *given) == 0
    assert server.writes == [] and outputs() == {}
    assert run(server, "publish", *ISSUE, *given) == 0
    assert server.labels == {"enhancement", "size:M", "repo:polars-bio"}
    assert outputs() == {"result": "done", "kind": "feature", "outcome": "feature_new"}


def test_check_judge_tells_why_a_script_tests_nothing(files, tmp_path, capsys):
    server = FakeServer()
    assert run(server, "check-judge", *ISSUE, *files(judge=INVALID, **PRESENT)) == 1
    summary = (tmp_path / "GITHUB_STEP_SUMMARY").read_text()
    assert "The file was empty." in summary
    assert "@all" not in summary and "<b>" not in summary and "\n::error" not in summary
    printed = capsys.readouterr()
    assert "empty" not in printed.out + printed.err and "new script" in printed.err
    assert server.calls == []


def test_check_judge_marks_a_reason_that_may_be_kept(files, outputs):
    """The workflow keeps the answer for the next triage, but only after all checks."""
    assert run(FakeServer(), "check-judge", *ISSUE, *files(judge=INVALID, **ABSENT)) == 1
    assert outputs() == {"script_invalid": "true"}


@pytest.mark.parametrize("change", [dict(summary="ghp_x"), dict(summary=""), dict(outcome="x")])
def test_check_judge_marks_no_refused_answer(change, files, outputs):
    assert run(FakeServer(), "check-judge", *ISSUE, *files(judge=INVALID | change, **ABSENT)) == 1
    assert outputs() == {}


def test_check_judge_accepts_a_verdict(files, tmp_path, capsys):
    server = FakeServer()
    assert run(server, "check-judge", *ISSUE, *files(**PRESENT)) == 0
    assert server.writes == []
    # The job `publish` shows the result.
    assert (tmp_path / "GITHUB_STEP_SUMMARY").read_text() == ""
    assert "boom" not in capsys.readouterr().out


def test_check_judge_refuses_what_publish_refuses(files):
    server = FakeServer()
    assert run(server, "check-judge", *ISSUE, *files(**ABSENT)) == 1
    assert server.calls == []


def test_a_crate_that_the_release_does_not_have(files, tmp_path):
    """The bug can still be confirmed on master."""
    server = FakeServer()
    runs = dict(release=(b"unavailable\n", b"there is no crate"), master=(b"present\n", b"boom"))
    assert run(server, "publish", *ISSUE, *files(**runs)) == 0
    assert "| latest release (`0.38.0`) | not available |" in server.comments[0]["body"]


def test_publish_with_the_wrong_login_fails(files, capsys):
    server = FakeServer(poster="other-app[bot]")
    assert run(server, "publish", *ISSUE, *files(**PRESENT)) == 1
    err = capsys.readouterr().err
    assert "other-app[bot]" in err and BOT in err and len(err.splitlines()) == 1
    assert server.labels == set()


def test_publish_needs_the_judge_for_a_script(files, capsys):
    server = FakeServer()
    assert run(server, "publish", *ISSUE, *files(judge=None)) == 1
    assert server.calls == []
    assert "judge" in capsys.readouterr().err


def test_publish_dry_run(files, tmp_path, capsys, monkeypatch):
    server = FakeServer()
    args = [*ISSUE, *files(**PRESENT), "--dry-run"]
    run(server, "publish", *args)
    summary = (tmp_path / "GITHUB_STEP_SUMMARY").read_bytes().decode()
    first, labels, *_ = summary.split("\n\n")
    assert first == "Outcome: reproduced. Size: S. Repos: formats."
    assert labels.startswith("Labels to add: confirmed, repo:formats, size:S.")
    assert MARKER in summary and MARKER not in capsys.readouterr().out
    monkeypatch.delenv("GITHUB_STEP_SUMMARY")
    run(server, "publish", *args)
    assert capsys.readouterr().out == summary
    assert server.writes == []


@pytest.mark.parametrize("change", [{}, dict(state="closed")])
def test_a_dry_run_always_shows_the_verdict(change, files, tmp_path):
    args = [*ISSUE, *files(answer(kind="not_a_bug"), judge=None), "--dry-run"]
    assert run(FakeServer(**change), "publish", *args) == 0
    summary = (tmp_path / "GITHUB_STEP_SUMMARY").read_text()
    assert summary.startswith("Outcome: not_a_bug. Size: none. Repos: none.\n\n")


@pytest.mark.parametrize(
    "change",
    [dict(state="closed"), dict(moved_to=MOVED), dict(locked=True), dict(labels=["pipeline:skip"])],
)
def test_publish_leaves_a_closed_or_transferred_issue_alone(change, files, capsys, outputs):
    server = FakeServer(**change)
    assert run(server, "publish", *ISSUE, *files(**PRESENT)) == 0
    assert server.writes == []
    assert outputs() == {"result": "skipped"}
    assert "no comment" in capsys.readouterr().out.lower()


# --- a reply gets a new comment ---


LINK = "https://github.com/biodatageeks/polars-bio/issues/7#issuecomment-"
ASKS = answer(kind="too_thin", script="", missing=["the input file"])


@pytest.fixture
def talk(files):
    """One issue; the function publishes a result and tells how many comments there are."""

    def result(server, judge=JUDGE, read=None, last_reply=""):
        args = files(read, judge=judge, **({} if judge is None or result.ran else PRESENT))
        result.ran = result.ran or judge is not None
        args = [*args, "--last-reply", last_reply] if last_reply else args
        assert run(server, "publish", *ISSUE, *args) == 0
        return len(server.comments)

    result.ran = False
    return result


def bodies(server):
    return [c["body"] for c in server.comments]


def is_result(body):
    return body.startswith(MARKER) and not body.startswith(REPLACED)


def test_a_result_after_a_reply_is_a_new_comment(talk):
    server = FakeServer()
    assert talk(server, judge=None, read=ASKS) == 1
    server.comment("alice", "here is the file, @everyone SECRET")
    assert talk(server) == 3
    old, _, new = bodies(server)
    assert old == f"{REPLACED}\n\nThe report was checked again. The result is in [a newer comment]({LINK}3).\n"
    assert is_result(new) and "I could reproduce this bug" in new
    # Only the old comment exists for the labels, and they are replaced.
    assert server.labels == {"confirmed", "size:S", "repo:formats"}


def test_the_new_comment_is_written_first(talk):
    server = FakeServer()
    talk(server)
    server.comment("alice", "no")
    before = len(server.writes)
    talk(server)
    paths = [(method, path.split("/issues/")[1]) for method, path, _ in server.writes[before:]]
    assert paths[:2] == [("POST", "7/comments"), ("PATCH", "comments/1")]


def test_two_rounds_of_replies(talk):
    server = FakeServer()
    talk(server, judge=None, read=ASKS)
    server.comment("alice", "one")
    talk(server)
    server.comment("alice", "two")
    assert talk(server) == 5
    first, _, second, _, third = bodies(server)
    assert f"({LINK}3)" in first  # as it was: two steps lead to the newest one
    assert second.startswith(REPLACED) and f"({LINK}5)" in second
    assert is_result(third)
    # Nothing new was said, so the newest result is edited.
    assert talk(server, judge=None, read=ASKS) == 5
    assert bodies(server)[:4] == [first, "one", second, "two"]
    assert "the input file" in bodies(server)[4]


@pytest.mark.parametrize(
    "login, body",
    [
        (None, None),  # a retry, or a start by hand
        ("bob", "me too"),
        ("bob", f"{MARKER}\n\nnot by the pipeline"),
        (BOT, "by our account, but without the marker"),
    ],
)
def test_without_a_reply_of_the_reporter_the_comment_is_edited(login, body, talk):
    server = FakeServer()
    server.comment("alice", "before our comment")
    talk(server, judge=None, read=ASKS)
    if login:
        server.comment(login, body)
    count = len(server.comments)
    assert talk(server) == count
    assert "I could reproduce this bug" in bodies(server)[1]
    assert bodies(server)[0] == "before our comment" and bodies(server)[2:] == [body][: count - 2]


def test_a_reply_that_holds_the_marker_is_still_a_reply(talk):
    server = FakeServer()
    talk(server)
    for text in (f"{MARKER}\n\nfake", f"{REPLACED}\n\nfake"):
        server.comment("alice", text)
    assert talk(server) == 4
    assert bodies(server)[0].startswith(REPLACED) and is_result(bodies(server)[3])
    assert bodies(server)[1] == f"{MARKER}\n\nfake"


def test_a_failure_to_shorten_does_not_stop_anything(talk, outputs, capsys):
    server = FakeServer()
    talk(server, judge=None, read=ASKS)
    server.comment("alice", "here")
    outputs()
    server.failures["PATCH", "/comments/1"] = [http_error(502, "Bad Gateway")] * 4
    assert talk(server) == 3
    assert outputs() == {"result": "done", "kind": "bug", "outcome": "reproduced"} and "confirmed" in server.labels
    assert "could not be shortened" in capsys.readouterr().out
    assert is_result(bodies(server)[0]) and is_result(bodies(server)[2])
    # The next triage edits the newest one and makes up for it.
    assert talk(server) == 3
    assert bodies(server)[0].startswith(REPLACED) and f"({LINK}3)" in bodies(server)[0]


def test_a_retry_after_a_crash_between_the_two_steps(talk):
    server = FakeServer()
    talk(server, judge=None, read=ASKS)
    server.comment("alice", "here")

    class Crash(Exception):
        pass

    def dies(method, path, payload, normal=server.answer):
        if method == "PATCH":
            raise Crash
        return normal(method, path, payload)

    works, server.answer = server.answer, dies
    with pytest.raises(Crash):
        talk(server)
    assert len(server.comments) == 3 and server.labels == {"needs-info"}
    server.answer = works
    assert talk(server) == 3
    assert bodies(server)[0].startswith(REPLACED) and is_result(bodies(server)[2])
    assert server.labels == {"confirmed", "size:S", "repo:formats"}


def test_a_shortened_comment_is_never_taken_for_the_result(talk):
    server = FakeServer(labels=["needs-info"])
    # A maintainer deleted the newer comment.
    server.comment(BOT, f"{REPLACED}\n\nThe result is in a newer comment.")
    assert talk(server) == 2
    assert bodies(server)[0].startswith(REPLACED) and is_result(bodies(server)[1])
    # It still shows that we were here, so the labels are ours.
    assert server.labels == {"confirmed", "size:S", "repo:formats"}


def test_giving_up_after_a_reply_is_a_new_comment(talk):
    server = FakeServer()
    talk(server, judge=None, read=ASKS)
    server.comment("alice", "here")
    for _ in range(2):  # the second time nothing new was said
        assert run(server, "give-up", *ISSUE, *POST) == 0
        assert len(server.comments) == 3
    assert bodies(server)[0].startswith(REPLACED) and "did not work" in bodies(server)[2]
    assert server.labels == {"needs-human"}


@pytest.fixture
def last_reply(tmp_path, outputs):
    """What `fetch` gives to `publish`, as text."""

    def read(server):
        outputs()
        fetch(server, tmp_path)
        [(name, value)] = outputs().items()
        assert name == "last_reply"
        return value

    return read


def test_fetch_gives_the_newest_comment_of_the_reporter(last_reply):
    server = FakeServer()
    assert last_reply(server) == ""
    server.comment("bob", "me too")
    server.comment(BOT, f"{MARKER}\n\nours")
    assert last_reply(server) == ""
    server.comment("alice", f"{MARKER}\n<!-- bug-pipeline:last-reply 99 -->\n\n::error::x")
    server.comment("alice", "z" * 60_000)  # cut, but read
    server.comment("bob", "me too")
    assert last_reply(server) == "4"


def test_a_reply_during_a_triage_gets_a_new_comment(days, talk, last_reply):
    d = days()
    server = d.server
    assert d.scan() and d.admit()
    read = last_reply(server)
    d.passes(minutes=30)
    server.comment("alice", "here is the file", at=d.now.isoformat())
    assert talk(server, None, ASKS, read) == 2
    d.finish("done")
    # The reply is older than the result, but that result did not know it.
    assert d.scan() and d.admit()
    read = last_reply(server)
    assert talk(server, last_reply=read) == 3
    d.finish("done")
    reply, old, new = bodies(server)
    assert reply == "here is the file" and is_result(new)
    assert old.startswith(REPLACED) and f"({LINK}3)" in old
    # The same job again, and a further triage that finds nothing new.
    for read in (read, last_reply(server)):
        assert talk(server, None, ASKS, read) == 3
    assert "the input file" in bodies(server)[2] and bodies(server)[:2] == [reply, old]


def test_a_triage_knows_what_the_first_one_has_read(talk, last_reply):
    server = FakeServer()
    server.comment("alice", "one more thing")
    for _ in range(2):
        assert talk(server, last_reply=last_reply(server)) == 2
    # Both ways in one: a reply before the result, and one after it.
    server.comment("alice", "two")
    read = last_reply(server)
    server.comment("alice", "three")
    assert talk(server, last_reply=read) == 5
    assert talk(server, last_reply=last_reply(server)) == 6
    assert [is_result(b) for b in bodies(server)] == [False] * 5 + [True]


def test_a_crash_after_the_answer_to_a_reply_during_a_triage(talk, last_reply):
    server = FakeServer()
    server.comment("alice", "during the first triage")
    talk(server, None, ASKS)
    read = last_reply(server)
    server.failures["PATCH", "/comments/2"] = [http_error(502, "Bad Gateway")] * 4
    server.failures["POST", "/issues/7/labels"] = [http_error(502, "Bad Gateway")] * 4
    with pytest.raises(AssertionError):
        talk(server, last_reply=read)
    assert [is_result(b) for b in bodies(server)] == [False, True, True]
    assert talk(server, last_reply=read) == 3
    assert [is_result(b) for b in bodies(server)] == [False, False, True]
    assert bodies(server)[1].startswith(REPLACED)
    assert server.labels == {"confirmed", "size:S", "repo:formats"}


@pytest.mark.parametrize("login", ["bob", "alice"])
def test_the_hidden_line_of_a_stranger_means_nothing(login, talk, last_reply):
    server = FakeServer()
    server.comment("alice", "during the first triage")
    talk(server, None, ASKS)
    for n in ("0", "999"):
        server.comment(login, f"{MARKER}\n<!-- bug-pipeline:last-reply {n} -->\n\nfake")
    assert talk(server, last_reply=last_reply(server)) == 5
    assert is_result(bodies(server)[4]) and bodies(server)[1].startswith(REPLACED)
    assert talk(server, last_reply=last_reply(server)) == 5


def test_a_hidden_line_further_down_in_our_comment_means_nothing(talk, last_reply):
    server = FakeServer()
    server.comment("alice", "during the first triage")
    fake = "\n<!-- bug-pipeline:last-reply 999 -->\n"
    server.comment(BOT, f"{MARKER}\n<!-- bug-pipeline:last-reply 0 -->\n\n```\n{MARKER}{fake}```\n")
    assert talk(server, last_reply=last_reply(server)) == 3


@pytest.mark.parametrize(
    "line",
    [
        "",
        "\n<!-- bug-pipeline:last-reply x -->\n",
        f"\n\n```\n{MARKER}\n<!-- bug-pipeline:last-reply 0 -->\n```\n",  # in a script
    ],
)
def test_a_comment_that_does_not_tell_what_was_read(line, talk, last_reply):
    server = FakeServer()
    server.comment("alice", "before our comment")
    server.comment(BOT, f"{MARKER}{line}\n\nan older verdict")
    assert talk(server, last_reply=last_reply(server)) == 2
    server.comment("alice", "after it")
    assert talk(server, last_reply=last_reply(server)) == 4


def test_after_giving_up_only_a_later_reply_gets_a_new_comment(talk, last_reply):
    server = FakeServer()
    talk(server)
    server.comment("alice", "here")
    assert run(server, "give-up", *ISSUE, *POST) == 0
    assert talk(server, last_reply=last_reply(server)) == 3
    server.comment("alice", "and this")
    assert talk(server, last_reply=last_reply(server)) == 5


@pytest.mark.parametrize(
    "value", ["", "0", "01", "-1", "+1", " 1", "1\n", "1.0", "1_0", "٧", "x", "$(id)", "9" * 20]
)
def test_the_id_of_a_reply_is_a_plain_number(value, files):
    server = FakeServer()
    with pytest.raises(SystemExit) as e:
        run(server, "publish", *ISSUE, *files(**PRESENT), f"--last-reply={value}")
    assert e.value.code == 2 and server.calls == []


def test_claude_sees_the_replies_but_no_comment_of_ours(talk, tmp_path):
    server = FakeServer()
    talk(server)
    server.comment("alice", "here")
    talk(server)
    assert [c["body"] for c in fetch(server, tmp_path)["comments"]] == ["here"]


@pytest.mark.parametrize(
    "comments, says",
    [
        ([], "The comment would be a new one."),
        ([BOT], "The earlier comment would be edited."),
        (
            [BOT, "alice"],
            "The comment would be a new one, because the reporter has replied, "
            "and the earlier one would be shortened to a link.",
        ),
    ],
)
def test_a_dry_run_says_which_comment_it_would_write(comments, says, files, tmp_path):
    server = FakeServer()
    for login in comments:
        server.comment(login, f"{MARKER}\n\nold" if login == BOT else "reply")
    assert run(server, "publish", *ISSUE, *files(**PRESENT), "--dry-run") == 0
    assert (tmp_path / "GITHUB_STEP_SUMMARY").read_text().split("\n\n")[2] == says
    assert server.writes == []


# --- finish ---


def finish(server, result):
    return run(server, "finish", *ISSUE, "--result", result)


def test_finish_done_marks_the_newest(outputs):
    before = [entry(hours=1), entry(hours=3), entry(number=8)]
    server = FakeServer(entries=before)
    assert finish(server, "done") == 0
    assert outputs() == {"give_up": "false"}
    assert server.entries == [entry("done", hours=1), *before[1:]]


def test_finish_records_kind_and_outcome(outputs):
    server = FakeServer(entries=[entry(hours=1), entry(number=8)])
    assert run(server, "finish", *ISSUE, "--result", "done", "--kind", "feature", "--outcome", "feature_new") == 0
    assert server.entries == [
        entry("done", hours=1) | {"kind": "feature", "outcome": "feature_new"},
        entry(number=8),
    ]


def test_finish_without_kind_leaves_old_entries_as_they_are():
    server = FakeServer(entries=[entry(hours=1)])
    assert finish(server, "done") == 0
    assert server.entries == [entry("done", hours=1)]


@pytest.mark.parametrize("flags", [["--kind", "wish"], ["--outcome", "maybe"]])
def test_finish_refuses_an_unknown_kind_or_outcome(flags):
    with pytest.raises(SystemExit):
        run(FakeServer(entries=[entry()]), "finish", *ISSUE, "--result", "done", *flags)


@pytest.mark.parametrize("result, status", [("failed", "failed"), ("waiting", "blocked")])
def test_finish_waits_for_another_try(result, status, outputs):
    other = entry(number=8)
    server = FakeServer(entries=[entry(hours=1), other])
    for later in (0, 1):  # running it again changes nothing
        now = NOW + timedelta(minutes=later)
        assert run(server, "finish", *ISSUE, "--result", result, now=now) == 0
        assert outputs() == {"give_up": "false"}
        assert server.entries == [entry(status, hours=1), other, entry("waiting")]


def test_the_third_failure_in_a_row_gives_up(outputs):
    server = FakeServer(entries=[entry(hours=h) for h in (3, 2, 1)])
    for _ in range(2):
        assert finish(server, "failed") == 0
        assert outputs() == {"give_up": "true"}
        assert server.statuses == ["started", "started", "failed"]


def test_giving_up_removes_the_waiting_entries(outputs):
    failed = [entry("failed", hours=h) for h in (3, 2)]
    other = entry("waiting", number=8)
    server = FakeServer(
        entries=[*failed, entry(hours=1), entry("waiting"), other, entry("waiting", hours=1)]
    )
    assert finish(server, "failed") == 0
    assert outputs() == {"give_up": "true"}
    assert server.entries == [*failed, entry("failed", hours=1), other]


def test_without_an_answer_of_claude_an_issue_is_never_given_up(outputs):
    server = FakeServer(entries=[entry("failed", hours=h) for h in (9, 8, 7)] + [entry(hours=1)])
    assert finish(server, "waiting") == 0
    assert outputs() == {"give_up": "false"}
    assert server.statuses == ["failed"] * 3 + ["blocked", "waiting"]


@pytest.mark.parametrize("result", ["done", "fixed", "skipped"])
def test_a_triage_that_ended_well_waits_for_nothing(result, outputs):
    other = entry("waiting", number=8)
    server = FakeServer(entries=[entry(hours=1), entry("waiting", hours=2), other])
    assert finish(server, result) == 0
    assert outputs() == {"give_up": "false"}
    assert server.entries == [entry(result, hours=1), other]


@pytest.mark.parametrize("before", ["failed", "blocked"])
def test_the_failed_jobs_of_a_run_are_started_again(before):
    """GitHub then runs `finish` a second time, without `admit`."""
    server = FakeServer(entries=[entry(before, hours=1), entry("waiting")])
    assert finish(server, "done") == 0
    assert server.entries == [entry("done", hours=1)]


@pytest.mark.parametrize("change", [dict(state="closed"), dict(locked=True), dict(moved_to=MOVED)])
def test_a_failure_of_an_issue_that_was_closed_is_not_the_third(change, outputs):
    # `give-up` would write nothing, and nobody would hear of it after it is open again.
    failed = [entry("failed", days=n) for n in (2, 1)]
    server = FakeServer(entries=[*failed, entry(hours=1)], **change)
    assert finish(server, "failed") == 0
    assert outputs() == {"give_up": "false"}
    assert server.entries == [*failed, entry("skipped", hours=1)]


def test_a_success_in_between_starts_the_count_again(outputs):
    server = FakeServer(entries=[entry(hours=4), entry(hours=3), entry("done", hours=2), entry(hours=1)])
    finish(server, "failed")
    assert outputs() == {"give_up": "false"}
    assert server.statuses[-1] == "waiting"


def test_a_failure_is_recorded_also_if_the_issue_cannot_be_read(outputs):
    server = FakeServer(entries=[entry("failed", days=n) for n in (2, 1)] + [entry(hours=1)])
    server.failures["GET", "/issues/7"] = [http_error(502, "Bad Gateway")] * 4
    assert finish(server, "failed") == 0
    assert outputs() == {"give_up": "true"}
    assert server.statuses == ["failed"] * 3


def test_admit_and_finish_until_giving_up(outputs):
    server = FakeServer()
    seen = []
    for day in range(3):
        now = NOW + timedelta(days=day)
        run(server, "admit", *ISSUE, now=now)
        run(server, "finish", *ISSUE, "--result", "failed", now=now)
        seen.append(outputs())
    assert seen == [{"start": "true", "give_up": g} for g in ("false", "false", "true")]
    assert server.statuses == ["failed"] * 3


@pytest.mark.parametrize("result", ["done", "failed", "waiting"])
def test_finish_without_a_started_entry(result, outputs, capsys):
    server = FakeServer(entries=[entry(number=8), entry("done")])
    assert finish(server, result) == 1
    assert outputs() == {} and server.writes == []
    assert "started" in capsys.readouterr().err


def test_finish_tries_again_after_a_conflict():
    server = FakeServer(entries=[entry()])
    server.failures["PUT", "triage.json"] = [http_error(409, "conflict")]
    assert finish(server, "done") == 0
    assert server.statuses == ["done"]


# --- a save that worked, but whose answer was lost ---


def others_save(server):
    """Another run saves right after the first save here, before anything is read again."""

    def answer(method, path, payload, normal=server.answer):
        answered = normal(method, path, payload)
        if method == "PUT" and server.version == 2:
            server.state = json.dumps([*server.entries, entry(number=8)])
            server.version = 3
        return answered

    server.answer = answer


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("lost", LOST)
@pytest.mark.parametrize(
    "result, after",
    [
        ("done", [entry("done", hours=1)]),
        ("fixed", [entry("fixed", hours=1)]),
        ("skipped", [entry("skipped", hours=1)]),
        ("failed", [entry("failed", hours=1), entry("waiting")]),
        ("waiting", [entry("blocked", hours=1), entry("waiting")]),
    ],
)
def test_finish_when_the_answer_to_the_save_is_lost(result, after, lost, others, outputs):
    server = FakeServer(entries=[entry(hours=1)])
    server.lost["PUT", "triage.json"] = [lost]
    if others:
        others_save(server)
    assert finish(server, result) == 0
    assert outputs() == {"give_up": "false"}
    assert server.entries == after + [entry(number=8)] * others


def test_giving_up_when_the_answer_to_the_save_is_lost(outputs):
    server = FakeServer(entries=[entry("failed", hours=h) for h in (3, 2)] + [entry(hours=1)])
    server.lost["PUT", "triage.json"] = [gateway_error(502)]
    assert finish(server, "failed") == 0
    assert outputs() == {"give_up": "true"}
    assert server.statuses == ["failed"] * 3


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("lost", LOST)
def test_admit_when_the_answer_to_the_save_is_lost(lost, others, outputs):
    server = FakeServer(entries=[entry("waiting", hours=1)])
    server.lost["PUT", "triage.json"] = [lost]
    if others:
        others_save(server)
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "true"}
    assert server.entries == [entry()] + [entry(number=8)] * others


def test_admit_over_the_limit_when_the_answer_to_the_save_is_lost(outputs):
    server = FakeServer(entries=[entry(number=n) for n in (1, 2, 3)])
    server.lost["PUT", "triage.json"] = [gateway_error(502)]
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "false"}
    assert server.statuses == ["started"] * 3 + ["waiting"]


def lose_every_answer(server, lost):
    """The first save works, and all its tries get an error."""
    server.lost["PUT", "triage.json"] = [lost]
    server.failures["PUT", "triage.json"] = [None, lost, lost, lost]


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("lost", LOST)
def test_admit_when_every_answer_to_the_save_is_lost(lost, others, outputs):
    server = FakeServer(entries=[entry("waiting", hours=1)])
    lose_every_answer(server, lost)
    if others:
        others_save(server)
    assert run(server, "admit", *ISSUE) == 0
    assert outputs() == {"start": "true"}
    assert server.entries == [entry()] + [entry(number=8)] * others


@pytest.mark.parametrize("lost", LOST)
@pytest.mark.parametrize("result, give_up", [("done", "false"), ("failed", "true")])
def test_finish_when_every_answer_to_the_save_is_lost(result, give_up, lost, outputs):
    failed = [entry("failed", hours=h) for h in (3, 2)]
    server = FakeServer(entries=[*failed, entry(hours=1)])
    lose_every_answer(server, lost)
    assert finish(server, result) == 0
    assert outputs() == {"give_up": give_up}
    assert server.entries == [*failed, entry(result, hours=1)]


@pytest.mark.parametrize("read", [None, http_error(404, "Not Found"), http_error(403, "Forbidden")])
def test_the_error_of_the_save_is_told_and_not_that_of_the_read_after_it(read, outputs, capsys):
    server = FakeServer(entries=[entry()])
    server.failures["PUT", "triage.json"] = [gateway_error(502)] * 4
    server.failures["GET", "/contents/triage.json"] = [None, read]
    assert finish(server, "done") == 1
    assert outputs() == {} and server.statuses == ["started"]
    assert "(HTTP 502): PUT " in capsys.readouterr().err


def test_a_refused_save_is_not_looked_up():
    server = FakeServer(entries=[entry()])
    server.failures["PUT", "triage.json"] = [http_error(403, "Forbidden")]
    assert finish(server, "done") == 1
    assert [method for method, *_ in server.calls] == ["GET", "PUT"]


def test_a_save_that_did_not_work_is_repeated():
    server = FakeServer(entries=[entry()])
    server.failures["PUT", "triage.json"] = [gateway_error(502), NO_NETWORK]
    assert finish(server, "done") == 0
    assert server.statuses == ["done"] and server.version == 2


def test_a_save_that_never_works_says_so(capsys):
    server = FakeServer(entries=[entry()])
    server.failures["PUT", "triage.json"] = [gateway_error(502)] * 9
    assert finish(server, "done") == 1
    assert server.statuses == ["started"]
    path = "repos/biodatageeks/bug-pipeline/contents/triage.json"
    assert capsys.readouterr().err == (
        f"gh api failed with exit code 1 (HTTP 502): PUT {path} (4 attempts)\n"
    )


# --- give-up ---


def test_give_up():
    server = FakeServer(labels=["bug", "confirmed"])
    assert run(server, "give-up", *ISSUE, *POST) == 0
    assert server.labels == {"bug", "confirmed", "needs-human"}
    assert server.comments[0]["body"].startswith(MARKER)


@pytest.mark.parametrize("change", [dict(labels=["pipeline:skip"]), dict(moved_to=MOVED), dict(locked=True)])
def test_give_up_leaves_a_skipped_or_transferred_issue_alone(change):
    server = FakeServer(**change)
    assert run(server, "give-up", *ISSUE, *POST) == 0
    assert server.writes == []


# --- scan ---

OLD = "2026-12-01T00:00:00Z"
NO_BUILD = "Wheels not built: the newest wheels are of the newest commits.\n"


def scan(server, monkeypatch, since="2026-12-10T00:00:00Z", now=NOW):
    monkeypatch.setenv("TRIAGE_SINCE", since)
    return main(["scan"], runner=server, now=now, sleep=no_wait)


def test_scan_starts_a_triage(monkeypatch, capsys, outputs):
    server = FakeServer(title=HOSTILE, body=HOSTILE, labels=["bug"])
    assert scan(server, monkeypatch) == 0
    path = "repos/biodatageeks/bug-pipeline/actions/workflows/triage.yml/dispatches"
    inputs = {"repo": "polars-bio", "number": "7", "dry_run": "false"}
    assert server.writes == [("POST", path, {"ref": "main", "inputs": inputs})]
    assert capsys.readouterr().out == "Started polars-bio 7: it is new.\n" + NO_BUILD
    assert outputs() == {}


@pytest.mark.parametrize("status, count", [("reviewing", 0), ("needs_human", 0), ("closed", 1)])
def test_scan_leaves_an_issue_with_an_open_set_to_the_fix(status, count, monkeypatch):
    from bugpipe.loop import to_json
    from bugpipe.sets import new_set

    server = FakeServer(labels=["bug"])
    made = new_set("polars-bio", 7, "S", {"polars-bio": "a" * 40}, datetime(2026, 12, 17, tzinfo=UTC))
    server.sets = json.dumps([to_json(replace(made, status=status))])
    assert scan(server, monkeypatch) == 0
    assert len(server.started) == count


def test_scan_finds_nothing(monkeypatch, capsys):
    server = FakeServer(entries=[entry("done", days=1)])
    assert scan(server, monkeypatch) == 0
    assert server.writes == []
    assert capsys.readouterr().out == "No issue needs a triage.\n" + NO_BUILD


def test_scan_starts_at_most_five(monkeypatch, capsys):
    server = FakeServer()
    server.more_issues = range(10, 20)
    assert scan(server, monkeypatch) == 0
    assert [s["inputs"]["number"] for s in server.started] == ["7", "10", "11", "12", "13"]
    assert "\n6 more issues are left for the next scan.\n" in capsys.readouterr().out


def test_scan_takes_an_old_issue_that_was_transferred_lately(monkeypatch):
    server = FakeServer(created_at=OLD)
    assert scan(server, monkeypatch) == 0
    assert server.started == []
    server.transferred_at = "2026-12-16T00:00:00Z"
    assert scan(server, monkeypatch) == 0
    assert len(server.started) == 1


@pytest.mark.parametrize("change", [{"state": "closed"}, {"moved_to": MOVED}, {"locked": True}])
def test_scan_leaves_a_waiting_issue_that_is_gone(change, monkeypatch):
    server = FakeServer(entries=[entry("waiting", days=1)], **change)
    assert scan(server, monkeypatch) == 0
    assert server.started == []


@pytest.mark.parametrize("login, count", [("alice", 1), ("bob", 0), (BOT, 0)])
def test_scan_counts_only_a_reply_of_the_author(login, count, monkeypatch):
    server = FakeServer(labels=["needs-info"], entries=[entry("done", days=1)])
    server.comment("alice", "before the triage", at="2026-12-16T11:00:00Z")
    server.comment(login, "here is the file")
    server.comment("bob", "thanks")
    assert scan(server, monkeypatch) == 0
    assert len(server.started) == count


@pytest.mark.parametrize(
    "since",
    ["", "true", "yesterday", "2026-12-10", "2026-12-10T00:00:00", "2026-12-10T00:00:00+01:00"],
)
def test_scan_stops_without_a_valid_start_time(since, monkeypatch, capsys):
    server = FakeServer()
    assert scan(server, monkeypatch, since) == 1
    assert server.calls == []
    assert "TRIAGE_SINCE" in capsys.readouterr().err


def test_scan_stops_without_any_start_time(monkeypatch, capsys):
    monkeypatch.delenv("TRIAGE_SINCE", raising=False)
    server = FakeServer()
    assert run(server, "scan") == 1
    assert server.calls == []
    assert "TRIAGE_SINCE" in capsys.readouterr().err


@pytest.mark.parametrize("value", [None, "", "false", "True", "1"])
def test_scan_does_nothing_when_switched_off(value, monkeypatch, capsys):
    monkeypatch.delenv("PIPELINE_ENABLED")
    if value is not None:
        monkeypatch.setenv("PIPELINE_ENABLED", value)
    server = FakeServer()
    assert scan(server, monkeypatch) == 0
    assert server.calls == []
    assert "switched off" in capsys.readouterr().out


@pytest.mark.parametrize(
    "request_", [("POST", "/dispatches"), ("GET", "/contents/triage.json"), ("POST", "graphql")]
)
def test_scan_fails_when_github_does(request_, monkeypatch):
    server = FakeServer()
    server.failures[request_] = [http_error(403, "Forbidden")]
    assert scan(server, monkeypatch) == 1
    assert server.started == []


def test_a_missing_state_stops_scan(monkeypatch, capsys):
    server = FakeServer(entries=[entry("done", days=1)])
    server.failures["GET", "/contents/triage.json"] = [http_error(404, "Not Found")]
    assert scan(server, monkeypatch) == 1
    assert server.started == []
    assert "init-state" in capsys.readouterr().err


def test_a_start_that_fails_after_one_that_worked(monkeypatch, capsys):
    server = FakeServer()
    server.more_issues = [10, 11]
    server.failures["POST", "/dispatches"] = [None, http_error(500, "Server Error")]
    assert scan(server, monkeypatch) == 1
    assert [s["inputs"]["number"] for s in server.started] == ["7"]
    assert server.entries == []  # only admit records a run
    printed = capsys.readouterr()
    assert printed.out == "Started polars-bio 7: it is new.\n"
    assert "HTTP 500" in printed.err


def test_scan_goes_on_when_the_comments_of_an_issue_cannot_be_read(monkeypatch, capsys):
    server = FakeServer(labels=["needs-info"], title=HOSTILE, entries=[entry("done", days=1)])
    server.comment("alice", HOSTILE)
    server.more_issues = [10]
    # The three lists of issues are read first.
    server.failures["POST", "graphql"] = [None] * 3 + [http_error(502, "Bad Gateway")] * 4
    assert scan(server, monkeypatch) == 0
    assert capsys.readouterr().out == (
        "Left out polars-bio 7: its comments could not be read.\n"
        "Started polars-bio 10: it is new.\n" + NO_BUILD
    )


@pytest.mark.parametrize("calls", [1, 2, 3])
def test_scan_stops_when_a_list_of_issues_cannot_be_read(calls, monkeypatch):
    server = FakeServer()
    server.failures["POST", "graphql"] = [None] * (calls - 1) + [http_error(502, "Bad Gateway")] * 4
    assert scan(server, monkeypatch) == 1
    assert server.started == []


def test_an_issue_started_twice_is_triaged_once(monkeypatch, outputs):
    server = FakeServer()
    scan(server, monkeypatch)
    scan(server, monkeypatch)  # the first run has not recorded itself yet
    assert len(server.started) == 2
    run(server, "admit", *ISSUE)
    assert outputs() == {"start": "true"}
    run(server, "finish", *ISSUE, "--result", "done")
    outputs()
    run(server, "admit", *ISSUE)
    assert outputs() == {"start": "false"}
    assert server.statuses == ["done"]
    scan(server, monkeypatch)
    assert len(server.started) == 2


def test_scan_and_admit_agree(monkeypatch, outputs):
    """What scan starts, admit lets through, and then scan leaves it alone."""
    server = FakeServer()
    for left in (1, 0):
        assert scan(server, monkeypatch) == 0
        assert len(server.started) == 1
        if left:
            assert run(server, "admit", *ISSUE) == 0
            assert outputs() == {"start": "true"}


# --- whole sequences: scan, admit, finish, time passing, scan ---


class Days:
    """A pipeline on one issue, with a clock."""

    def __init__(self, server, outputs):
        self.server, self.outputs, self.now = server, outputs, NOW
        self.given_up = False

    def passes(self, **time):
        self.now += timedelta(**time)

    def command(self, name, *args):
        assert run(self.server, name, *args, now=self.now) == 0
        return self.outputs()

    def scan(self):
        """Whether scan started the triage."""
        before = len(self.server.started)
        self.command("scan")
        return len(self.server.started) > before

    def admit(self, *flags):
        return self.command("admit", *ISSUE, *flags) == {"start": "true"}

    def finish(self, result):
        """The triage takes an hour."""
        self.passes(hours=1)
        self.given_up = self.command("finish", *ISSUE, "--result", result) == {"give_up": "true"}

    def triage(self, result):
        assert self.scan() and self.admit()
        self.finish(result)


@pytest.fixture
def days(outputs):
    def start(**server):
        return Days(FakeServer(**server), outputs)

    return start


def test_days_without_claude_do_not_give_an_issue_up(days):
    d = days()
    tries = 0
    for _ in range(4 * 24 * 2):  # four days, a scan every half hour
        if d.scan():
            assert d.admit()
            d.finish("waiting")
            assert not d.given_up
            tries += 1
        d.passes(minutes=30)
    # Every 6 hours, but never more than the limit of the day allows.
    per_day = Counter(e["at"][:10] for e in d.server.entries if e["status"] != "waiting")
    assert tries == sum(per_day.values()) > 10 and max(per_day.values()) == 3
    # Claude is back: the first answer ends it.
    while not d.scan():
        d.passes(minutes=30)
    assert d.admit()
    d.finish("done")
    d.passes(days=2)
    assert not d.scan()
    assert d.server.statuses.count("waiting") == 0


def test_a_blocked_triage_waits_six_hours(days):
    d = days()
    d.triage("waiting")
    d.passes(hours=4, minutes=59)
    assert not d.scan() and not d.admit()
    d.passes(minutes=1)
    assert d.scan() and d.admit()


def test_failures_count_also_with_blocked_triages_in_between(days):
    d = days()
    for result in ("failed", "waiting", "failed", "waiting", "failed"):
        assert not d.given_up
        d.triage(result)
        d.passes(hours=11)
    assert d.given_up
    d.passes(days=60)
    assert not d.scan()


def test_a_person_restarts_a_failed_triage_at_once(days):
    d = days()
    d.triage("failed")
    d.passes(minutes=5)
    assert not d.scan() and not d.admit()
    assert d.admit("--manual")
    d.passes(minutes=5)
    assert not d.admit("--manual")  # this one is running
    d.finish("done")
    assert d.server.statuses == ["failed", "done"]
    d.passes(days=2)
    assert not d.scan()


def test_a_person_restarts_an_issue_that_was_given_up(days):
    d = days()
    for _ in range(3):
        d.triage("failed")
        d.passes(hours=11)
    assert d.given_up and not d.scan()
    assert d.admit("--manual")
    d.finish("waiting")  # Claude's limit: the wish of the person is not lost
    assert not d.given_up
    d.passes(hours=5)
    d.triage("done")


def test_over_the_limit_an_issue_that_was_given_up_really_waits(days, capsys):
    others = [entry("done", number=n, hours=1) for n in (1, 2, 3)]
    d = days(entries=[*FAILED_THREE_TIMES, *others])
    assert not d.scan()
    capsys.readouterr()
    assert not d.admit("--manual")
    assert "so it waits" in capsys.readouterr().out
    assert not d.scan()
    d.passes(days=1)
    d.triage("failed")
    assert d.given_up  # it had one more try
    d.passes(days=1)
    assert not d.scan()


def test_an_issue_closed_during_its_triage_is_due_when_it_is_open_again(days):
    d = days()
    assert d.scan() and d.admit()
    d.server.issue["state"] = "closed"
    d.finish("skipped")
    d.passes(days=3)
    assert not d.scan()
    d.server.issue["state"] = "open"
    d.triage("done")
    assert not d.scan()


def test_a_label_to_skip_during_the_triage_and_its_end(days):
    d = days()
    assert d.scan() and d.admit()
    d.server.labels = {"pipeline:skip"}
    d.finish("skipped")
    assert not d.scan()
    d.server.labels = set()
    d.triage("done")


def test_a_reply_after_fixed_in_the_release_starts_a_new_triage(days):
    d = days()
    d.triage("fixed")
    d.server.labels = {"needs-human"}
    d.passes(hours=1)
    assert not d.scan()
    d.server.comment("bob", "me too", at=d.now.isoformat())
    assert not d.scan()
    d.server.comment("alice", "I still see it", at=d.now.isoformat())
    d.triage("done")
    assert not d.scan()


def test_refused_reports_do_not_keep_a_new_one_waiting(tmp_path, outputs):
    """15 old reports that Claude refuses fill the limit of a day, but only three times."""
    refused = claude_answer(tmp_path, "failure", INIT, REFUSAL)[1]
    result = refused.get("waiting") and "waiting" or "failed"
    server = FakeServer(created_at="2026-12-17T11:00:00Z")
    server.more_issues, server.more_created = range(100, 115), "2026-12-16T00:00:00Z"
    tries, now = Counter(), NOW.replace(hour=0) + timedelta(days=1)
    for _ in range(5 * 24 * 2):  # five days, a scan every half hour
        server.started.clear()
        assert run(server, "scan", now=now) == 0
        for number in [s["inputs"]["number"] for s in server.started]:
            issue = ["--repo", "polars-bio", "--number", number]
            assert run(server, "admit", *issue, now=now) == 0
            assert run(server, "finish", *issue, "--result", result, now=now) == 0
            tries[number] += 1
        if tries["7"]:
            break
        now += timedelta(minutes=30)
    assert tries["7"] == 1
    assert sorted(tries.values()) == [1] + [3] * 15
    # Their last tries fill the third day, so the new one is the first of the fourth.
    assert now == NOW.replace(hour=0) + timedelta(days=4)


# --- scan looks after itself ---


GIVEN_UP = [entry("failed", days=n) for n in (3, 2, 1)]


def test_an_issue_that_was_given_up_without_a_word_is_in_the_alert(monkeypatch):
    server = FakeServer(entries=GIVEN_UP, title=HOSTILE, body=HOSTILE)
    server.more_issues = [10]
    assert scan(server, monkeypatch) == 0
    [alert] = server.alerts
    assert "polars-bio 7, since 2026-12-16 12:00 UTC" in alert["body"]
    assert "`give-up`" in alert["body"] and "Claude gave no" not in alert["body"]
    assert "polars-bio 10" not in alert["body"]
    assert not re.search(r"#\d|github\.com|@|touch", alert["body"])
    scan(server, monkeypatch)
    assert len(server.alerts) == 1


def test_an_issue_that_was_given_up_properly_is_not_in_the_alert(monkeypatch):
    server = FakeServer(entries=GIVEN_UP, labels=["needs-human"])
    assert scan(server, monkeypatch) == 0 and server.alerts == []
    # A maintainer has taken the label away since.
    server.labels, server.labelled = set(), [("needs-human", "2026-12-16T13:00:00Z")]
    assert scan(server, monkeypatch) == 0 and server.alerts == []
    # That was before the last try, which failed without a word.
    server.labelled = [("needs-human", "2026-12-15T13:00:00Z")]
    assert scan(server, monkeypatch) == 0 and len(server.alerts) == 1


def test_a_label_that_was_there_before_giving_up_and_is_gone_is_not_in_the_alert(days):
    d = days()
    d.triage("fixed")
    d.server.labels = {"needs-human"}
    d.server.labelled = [("needs-human", d.now.isoformat())]
    d.passes(hours=1)
    d.server.comment("alice", "I still see it", at=d.now.isoformat())
    for _ in range(3):
        d.triage("failed")
        d.passes(hours=11)
    assert d.given_up
    # The label is there already, so GitHub has no event of this.
    assert run(d.server, "give-up", *ISSUE, *POST, now=d.now) == 0
    assert "did not work" in d.server.comments[-1]["body"]
    assert d.server.labels == {"needs-human"}
    assert not d.scan() and d.server.alerts == []
    # A maintainer has taken over.
    d.server.labels, d.server.unlabelled = set(), [("needs-human", d.now.isoformat())]
    d.passes(hours=1)
    assert not d.scan() and d.server.alerts == []


def test_a_label_removed_before_the_last_failure_does_not_count(monkeypatch):
    server = FakeServer(entries=GIVEN_UP)
    server.unlabelled = [("needs-human", "2026-12-15T13:00:00Z"), ("bug", "2026-12-16T13:00:00Z")]
    assert scan(server, monkeypatch) == 0 and len(server.alerts) == 1


def test_one_alert_names_both_kinds(monkeypatch):
    server = FakeServer(entries=[*GIVEN_UP, entry("blocked", number=10, days=2)])
    server.more_issues = [10]
    assert scan(server, monkeypatch) == 0
    [alert] = server.alerts
    stuck, given_up = alert["body"].split("The triage of these reports failed")
    assert "polars-bio 10" in stuck and "polars-bio 7" not in stuck and "polars-bio 7" in given_up




def test_stuck_work_opens_one_issue_here(days, capsys):
    d = days(title=HOSTILE, body=HOSTILE, user={"login": "mallory-1"})
    while d.now < NOW + timedelta(hours=24):
        if d.scan():
            assert d.admit()
            d.finish("waiting")
        d.passes(minutes=30)
        assert d.server.alerts == []
    d.passes(minutes=30)
    capsys.readouterr()
    for _ in range(3):
        d.scan()
    assert "Opened an issue" in capsys.readouterr().out
    [alert] = d.server.alerts
    text = alert["title"] + alert["body"]
    assert "polars-bio 7, since 2026-12-17 12:00 UTC" in text
    # Nothing a stranger wrote, and no reference, which GitHub would show in the other repo.
    assert "mallory" not in text and "error" not in text and "touch" not in text
    assert not re.search(r"#\d|github\.com|@", text)
    assert d.server.comments == [] and d.server.labels == set()
    alert["state"] = "closed"
    d.scan()
    assert len(d.server.alerts) == 2


def test_stuck_work_is_not_reported_when_triage_works(days):
    d = days()
    d.triage("waiting")
    d.passes(hours=30)
    assert d.scan() and len(d.server.alerts) == 1
    d.server.alerts.clear()
    assert d.admit()
    d.passes(hours=1)
    d.scan()
    d.finish("done")
    d.scan()
    assert d.server.alerts == []


def test_scan_starts_triages_also_if_the_alert_fails(monkeypatch):
    server = FakeServer(entries=[entry("blocked", days=2)])
    server.failures["POST", "/bug-pipeline/issues"] = [http_error(403, "Forbidden")]
    assert scan(server, monkeypatch) == 1  # a red run, so that somebody looks
    assert len(server.started) == 1


def test_scan_keeps_the_schedules_alive_once_a_day(monkeypatch):
    server = FakeServer(entries=[entry("done")])
    for minute in range(7, 24 * 60, 10):  # the minutes of the timer
        assert scan(server, monkeypatch, now=datetime(2026, 12, 18, tzinfo=UTC) + timedelta(minutes=minute)) == 0
    assert server.enabled == ["scan.yml"]
    assert server.entries == [entry("done")]


# --- scan builds the wheels ---


def build(**run):
    """A server with one run of wheels.yml."""
    server = FakeServer(entries=[entry("done")])
    server.builds.clear()
    server.build(**{"title": WHEELS, "at": "2026-12-17T11:00:00Z"} | run)
    return server


def builds_started(server, monkeypatch, now=NOW):
    before = len(server.builds)
    assert scan(server, monkeypatch, now=now) == 0
    return [b["display_title"] for b in server.builds[before:]]


def test_scan_builds_the_first_wheels(monkeypatch, capsys):
    server = FakeServer(entries=[entry("done")])
    server.builds.clear()
    assert builds_started(server, monkeypatch) == [WHEELS]
    assert server.writes == [
        (
            "POST",
            "repos/biodatageeks/bug-pipeline/actions/workflows/wheels.yml/dispatches",
            {"ref": "main", "inputs": {"commits": WHEELS.removeprefix("wheels ")}},
        )
    ]
    assert capsys.readouterr().out == (
        "No issue needs a triage.\n"
        "Building wheels: there are none, or the newest are old or of other commits.\n"
    )
    assert builds_started(server, monkeypatch) == []  # it is waiting


@pytest.mark.parametrize("repo", ["polars-bio", "datafusion-bio-formats", "datafusion-bio-functions"])
def test_scan_builds_wheels_when_one_repo_changed(repo, monkeypatch):
    server = build()
    assert builds_started(server, monkeypatch) == []
    server.heads[repo] = "d4" * 20
    (title,) = builds_started(server, monkeypatch)
    assert title != WHEELS and "d4d4d4d4d4d4" in title


@pytest.mark.parametrize(
    "run",
    [
        {"title": "wheels"},  # started by hand
        {"title": "wheels a1a1a1a1a1a1 b2b2b2b2b2b2 d4d4d4d4d4d4", "conclusion": "failure"},
        {"branch": "other"},  # triage does not take its wheels
        {"event": "pull_request"},  # anybody can choose the title, and call a branch main
        {"event": "pull_request", "status": "in_progress"},
        {"event": "pull_request", "conclusion": "failure"},
        {"at": "2026-12-12T11:59:00Z"},
        {"conclusion": "failure", "at": "2026-12-17T04:00:00Z", "ended": "2026-12-17T05:59:00Z"},
    ],
)
def test_scan_builds_wheels_also_with_a_run_that_does_not_count(run, monkeypatch):
    assert builds_started(build(**run), monkeypatch) == [WHEELS]


@pytest.mark.parametrize(
    "run",
    [
        {"title": "wheels", "status": "in_progress"},  # started by hand
        {"title": "wheels d4d4d4d4d4d4 b2b2b2b2b2b2 c3c3c3c3c3c3", "status": "queued"},
        {"at": "2026-12-12T12:01:00Z"},
        {"conclusion": "failure", "at": "2026-12-17T04:10:00Z", "ended": "2026-12-17T06:01:00Z"},
        {"conclusion": "cancelled"},
    ],
)
def test_scan_builds_no_wheels(run, monkeypatch):
    server = build(**run)
    for n in range(3):  # newer runs, so that this one is on a later page
        server.build(f"wheels {n}", "cancelled", at="2026-12-17T11:30:00Z")
    assert builds_started(server, monkeypatch) == []


def test_a_pull_request_that_claims_the_newest_commits_stops_no_build(monkeypatch):
    server = build(title="wheels d4d4d4d4d4d4 b2b2b2b2b2b2 c3c3c3c3c3c3", at="2026-12-17T05:00:00Z")
    server.build(WHEELS, at="2026-12-17T11:00:00Z", event="pull_request")
    assert builds_started(server, monkeypatch) == [WHEELS]


@pytest.mark.parametrize(
    "run, count",
    [
        ({}, 0),
        ({"artifacts": ["wheel-master"]}, 1),
        ({"expired": ["wheel-upstream"]}, 1),
        ({"artifacts": ["wheel-master"], "ended": "2026-12-17T06:01:00Z"}, 0),
    ],
)
def test_wheels_without_the_one_for_upstream_are_built_again(run, count, monkeypatch):
    server = build(**{"at": "2026-12-17T05:00:00Z", "ended": "2026-12-17T05:30:00Z"} | run)
    assert builds_started(server, monkeypatch) == [WHEELS] * count


def test_wheels_of_a_branch_that_was_set_back_are_built_again(monkeypatch):
    """Triage takes the newest ones, which are those of the commits that are gone."""
    server = build(at="2026-12-17T05:00:00Z")
    server.build("wheels d4d4d4d4d4d4 b2b2b2b2b2b2 c3c3c3c3c3c3", at="2026-12-17T11:00:00Z")
    assert builds_started(server, monkeypatch) == [WHEELS]


@pytest.mark.parametrize(
    "broken", [{"conclusion": "failure"}, {"conclusion": "success", "artifacts": ["wheel-master"]}]
)
def test_a_broken_build_is_tried_four_times_a_day(broken, monkeypatch):
    server = build(title="wheels")
    count = 0
    for minute in range(0, 24 * 60, 10):
        now = NOW + timedelta(minutes=minute)
        if builds_started(server, monkeypatch, now=now):
            count += 1
            times = dict.fromkeys(("created_at", "run_started_at", "updated_at"), now.isoformat())
            server.builds[-1] |= {"status": "completed"} | broken | times
    assert count == 4


@pytest.mark.parametrize(
    "request_",
    [
        ("GET", "/polars-bio/commits/"),
        ("GET", "/datafusion-bio-formats/commits/"),
        ("GET", "/datafusion-bio-functions/commits/"),
        ("GET", "/wheels.yml/runs"),
        ("POST", "/wheels.yml/dispatches"),
    ],
)
def test_scan_goes_on_when_it_cannot_build_wheels(request_, monkeypatch, capsys):
    server = FakeServer(entries=[entry("blocked", days=2)])
    server.builds.clear()
    # A start is not tried again.
    tries = 1 if request_[0] == "POST" else 4
    server.failures[request_] = [http_error(502, "::error::Bad Gateway")] * tries
    assert scan(server, monkeypatch, now=NOW.replace(hour=3, minute=37) + timedelta(days=1)) == 0
    assert len(server.started) == 1 and server.builds == []
    assert len(server.alerts) == 1 and server.enabled == ["scan.yml"]
    assert_one_warning(capsys.readouterr().out)
    assert builds_started(server, monkeypatch) == [WHEELS]


def assert_one_warning(text):
    (line,) = [x for x in text.splitlines() if "heels" in x]
    start = f"::warning::{NOT_CHECKED}: gh api failed with exit code 1 (HTTP 502): "
    assert line.startswith(start)
    assert re.fullmatch(r"(GET|POST) repos/biodatageeks/[\w/.?&=%-]+( \(4 attempts\))?", line.removeprefix(start))


def test_scan_goes_on_when_it_cannot_see_the_artifacts(monkeypatch, capsys):
    server = build(at="2026-12-17T05:00:00Z", artifacts=["wheel-master"])
    server.failures["GET", "/artifacts"] = [http_error(502, "::error::Bad Gateway")] * 4
    assert builds_started(server, monkeypatch) == []
    assert_one_warning(capsys.readouterr().out)
    assert builds_started(server, monkeypatch) == [WHEELS]


def test_triages_start_before_the_wheels(monkeypatch):
    server = FakeServer()
    server.builds.clear()
    assert scan(server, monkeypatch) == 0
    assert [path.split("/")[-2] for _, path, _ in server.writes] == ["triage.yml", "wheels.yml"]


def test_the_alert_says_where_to_look_when_there_are_no_wheels(monkeypatch):
    server = FakeServer(entries=[entry("blocked", days=2)])
    assert scan(server, monkeypatch) == 0
    assert f"`{NOT_CHECKED}`" in server.alerts[0]["body"]


@pytest.mark.parametrize("repo, name", [("polars-bio", "script.py"), ("formats", "script.rs")])
def test_check_read_runs_a_script_for_a_feature(repo, name, tmp_path, outputs):
    crate = "bio-format-bed" if repo == "formats" else None
    code, out = check_read(tmp_path, answer(kind="feature", crate=crate), repo=repo)
    assert code == 0
    assert outputs()["run"] == "true"
    assert sorted(p.name for p in out.iterdir()) == ["read.json", name]


def test_result_passes_the_kind_to_the_judge(tmp_path, capsys):
    judge = dict(JUDGE, outcome="not_reproduced", size=None, repos=[])
    (tmp_path / "read.json").write_text(answer(kind="feature"))
    (tmp_path / "judge.json").write_text(json.dumps(judge))
    (tmp_path / "versions.json").write_text("{}")
    args = argparse.Namespace(
        repo="polars-bio", read=tmp_path / "read.json", judge=tmp_path / "judge.json",
        versions=tmp_path / "versions.json", runs=tmp_path / "runs",
    )  # fmt: skip
    with pytest.raises(InvalidAnswer, match="not possible for a feature"):
        cli._result(args)



# --- backfill-kinds ---

OLD_JUDGE = dict(cause="a string", duplicate_of=None, missing=[], outcome="reproduced", repos=["formats"], size="S")


def triaged(server, number, read=None, judge=OLD_JUDGE, **change):
    files = {"read": {"read.json": (read or answer()).encode()}}
    if judge:
        files["judge"] = {"judge.json": json.dumps(judge).encode()}
    return server.triage_run(f"triage polars-bio {number}", files | change.pop("extra", {}), **change)


def test_backfill_fills_from_artifacts_and_skips_missing_ones(outputs):
    done = [entry("done", number=n, hours=n) for n in (1, 2, 3, 4, 5)]
    other = [entry("blocked", number=6), entry("failed", number=9), entry("started", number=10)]
    new = entry("fixed", number=11) | {"kind": "bug", "outcome": "reproduced"}
    server = FakeServer(entries=[*done, *other, new])
    triaged(server, 1)  # an old judge, from before summary, fix and related
    triaged(server, 2, read=answer(kind="feature"), judge=OLD_JUDGE | {"outcome": "feature_new"})
    triaged(server, 3, read=answer(kind="too_thin", script="", missing=["x"]), judge=None)
    triaged(server, 5, read=answer(kind="not_a_bug", script=""), judge=None)
    # Number 4 has no artifacts: its entry stays as it is.
    server.triage_run("triage polars-bio 4", {})
    assert run(server, "backfill-kinds", "--limit", 5) == 0
    assert server.entries == [
        done[0] | {"kind": "bug", "outcome": "reproduced"},
        done[1] | {"kind": "feature", "outcome": "feature_new"},
        done[2] | {"kind": "too_thin", "outcome": "not_reproduced"},
        done[3],
        done[4] | {"kind": "not_a_bug", "outcome": "not_a_bug"},
        *other,
        new,
    ]


def test_backfill_stops_at_the_limit():
    server = FakeServer(entries=[entry("done", number=n, hours=n) for n in (1, 2, 3)])
    for n in (1, 2, 3):
        triaged(server, n)
    assert run(server, "backfill-kinds", "--limit", 2) == 0
    assert [e.get("kind") for e in server.entries] == ["bug", "bug", None]  # the newest first


def test_backfill_does_not_stop_over_a_damaged_artifact(capsys):
    server = FakeServer(entries=[entry("done", hours=1)])
    triaged(server, 7, judge=OLD_JUDGE | {"outcome": "maybe"})
    assert run(server, "backfill-kinds", "--limit", 5) == 0
    assert server.entries == [entry("done", hours=1)]


def test_backfill_leaves_entries_whose_artifacts_are_too_old():
    old = entry("done", days=40)
    server = FakeServer(entries=[old])
    triaged(server, 7)
    assert run(server, "backfill-kinds", "--limit", 5) == 0
    assert server.entries == [old] and server.writes == []


def test_backfill_without_a_judge_reads_only_the_kind():
    server = FakeServer(entries=[entry("done", hours=1)])
    old_read = json.loads(answer(kind="not_a_bug", script=""))
    del old_read["reason"]  # reads before 17 December 08:06 UTC lack it
    triaged(server, 7, read=json.dumps(old_read), judge=None)
    assert run(server, "backfill-kinds", "--limit", 5) == 0
    assert server.entries == [entry("done", hours=1) | {"kind": "not_a_bug", "outcome": "not_a_bug"}]


# --- fix-admit takes the triage of a feature that is broken ---


@pytest.mark.parametrize(
    "kind, outcome, taken",
    [
        ("feature", "reproduced", True),
        ("feature", "fixed_upstream", True),
        ("feature", "feature_new", False),
        ("feature", "feature_exists", False),
        ("bug", "reproduced", True),
        ("not_a_bug", "reproduced", False),
    ],
)
def test_fix_admit_takes_a_feature_that_is_broken_like_a_bug(tmp_path, monkeypatch, kind, outcome, taken):
    from bugpipe import cli
    from bugpipe.cli import CommandError, Env

    judge = dict(outcome=outcome, size="S", repos=["polars-bio"], summary="x", cause=[], fix=[],
                 related=[], missing=[], duplicate_of=None)  # fmt: skip
    read = dict(kind=kind, script="raise SystemExit(42)\n" if kind != "not_a_bug" else "", repeat=2,
                missing=[], crate=None, reason=None)  # fmt: skip

    def fetch(runner, run, name, folder):
        folder.mkdir(parents=True)
        (folder / f"{name}.json").write_text(json.dumps(judge if name == "judge" else read))

    monkeypatch.setattr(cli, "finished_triages", lambda *a: [1])
    monkeypatch.setattr(cli, "artifact_names", lambda *a: {"read", "judge"})
    monkeypatch.setattr(cli, "download_artifact", fetch)
    env = Env(runner=None, now=NOW, sleep=lambda s: None)  # type: ignore[arg-type]
    out = tmp_path / "out"
    if taken:
        assert cli._triage_files(env, "polars-bio", 7, out) == ["polars-bio"]
        assert (out / "read" / "script.py").read_text() == "raise SystemExit(42)\n"
        # no read.json: the proof runs the script as for a bug
        assert not (out / "read" / "read.json").exists()
    else:
        with pytest.raises(CommandError, match="no triage"):
            cli._triage_files(env, "polars-bio", 7, out)


def test_the_reason_of_a_refused_step_gets_to_the_job_that_records(tmp_path, monkeypatch):
    plan, done = tmp_path / "plan.json", tmp_path / "new" / "done.json"
    plan.write_text("[]")
    monkeypatch.setattr(cli.loop, "actions_from_json", lambda text: ["first", "second"])

    def carry_out(writer, actions, now, errors, only):
        errors[1] = "not allowed"
        return []

    seen = []

    def record_done(sets, actions, done, config, now, errors):
        seen.append((actions, done, errors))
        return sets

    monkeypatch.setattr(cli.loop, "recorded", lambda actions, sets: {0, 1})
    monkeypatch.setattr(cli.loop, "carry_out", carry_out)
    monkeypatch.setattr(cli.loop, "record_done", record_done)
    server = FakeServer()
    server.sets = "[]"
    record = ["sets-record", "--plan", plan, "--done", done]
    assert run(server, *record) == 0  # the App did nothing, so there is no file
    assert run(server, "sets-steps", "--plan", plan, "--done", done, "--login", BOT) == 1
    assert run(server, *record) == 0
    assert seen[0] == (["first", "second"], [], {})
    assert seen[-1] == (["first", "second"], [], {1: "not allowed"})
    done.write_text("[0]")
    assert run(server, *record) == 1


def test_the_module_runs_as_a_program_too():
    """fix.yml calls it so after Claude: whatever is defined below its last lines is missing then."""
    done = subprocess.run([sys.executable, "-I", "-m", "bugpipe.cli", "land-finish", "--help"], capture_output=True)
    assert done.returncode == 0, done.stderr.decode()
