import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bugpipe import alert
from bugpipe.cli import main
from bugpipe.config import load_config
from bugpipe.github import OpenIssue
from bugpipe.limits import Entry
from bugpipe.status import build, clean_title, must_write
from fake_gh import FakeServer, gateway_error, http_error

NOW = datetime(2026, 12, 17, 12, 0, 30, 123456, tzinfo=UTC)
CONFIG = replace(
    load_config(Path("config/pipeline.toml")),
    approvers=("someone",),
    per_reporter_per_day=3,
    total_per_day=15,
    repos={
        "polars-bio": "biodatageeks/polars-bio",
        "formats": "biodatageeks/datafusion-bio-formats",
        "functions": "biodatageeks/datafusion-bio-functions",
    },
)
NOTHING = {
    "triaged": 0,
    "confirmed": 0,
    "needs_info": 0,
    "fixing": 0,
    "waiting": 0,
    "bugs": {"confirmed": 0, "needs_info": 0, "other": 0, "retrying": 0},
    "features": {
        "exists": 0,
        "became_bug": 0,
        "new": 0,
        "sizes": {"S": 0, "M": 0, "L": 0, "XL": 0},
    },
}


def issue(number, *labels, repo="polars-bio", title="It crashes"):
    return OpenIssue(repo, number, "alice", NOW, frozenset(labels), title=title)


def entry(status, number=7, repo="polars-bio", **age):
    return Entry(repo, number, "alice", NOW - timedelta(**age), status)


def status(issues=(), entries=(), alert_number=None, enabled=True):
    return build(list(issues), list(entries), alert_number, enabled, CONFIG, NOW)


def verdict(number, kind, outcome, repo="polars-bio"):
    return Entry(repo, number, "alice", NOW - timedelta(hours=1), "done", kind, outcome)


# --- what it says ---


def test_the_form_when_there_is_nothing():
    assert status() == {
        "version": 1,
        "updated": "2026-12-17T12:00:30+00:00",
        "enabled": True,
        "today": {"used": 0, "limit": 15},
        "repos": {"polars-bio": NOTHING, "formats": NOTHING, "functions": NOTHING},
        "sizes": {"S": 0, "M": 0, "L": 0, "XL": 0},
        "waiting": [],
        "fixes": [],
        "fixes_limit": 3,
    }
    assert status(enabled=False)["enabled"] is False


def test_the_runs_of_today_are_counted_as_the_limit_does():
    runs = [entry("done"), entry("started", 8), entry("blocked", 9), entry("waiting", 10)]
    assert status(entries=[*runs, entry("done", 11, hours=13)])["today"] == {"used": 3, "limit": 15}


def test_an_issue_is_triaged_once_one_of_its_triages_worked():
    runs = [
        entry("done", 1, days=3),
        entry("fixed", 1, days=2),
        entry("failed", 1),
        entry("fixed", 2),
        *[entry(s, 3) for s in ("started", "skipped", "failed", "blocked", "waiting")],
        entry("done", 1, "formats"),
    ]
    repos = status(entries=runs)["repos"]
    assert [repos[r]["triaged"] for r in repos] == [2, 1, 0]


def test_labels_are_counted():
    found = status(
        [
            issue(1, "confirmed", "size:S"),
            issue(2, "confirmed", "size:XL", "bug"),
            issue(3, "needs-info"),
            issue(4, "confirmed", "size:S", repo="functions"),
        ]
    )
    assert found["repos"] == {
        "polars-bio": NOTHING | {"confirmed": 2, "needs_info": 1},
        "formats": NOTHING,
        "functions": NOTHING | {"confirmed": 1},
    }
    assert found["sizes"] == {"S": 2, "M": 0, "L": 0, "XL": 1}


def test_bugs_and_features_are_counted_apart():
    issues, entries = [], []
    n = 0

    def add(kind, outcome, *labels):
        nonlocal n
        n += 1
        issues.append(issue(n, *labels))
        entries.append(verdict(n, kind, outcome))

    for outcome in ("reproduced", "fixed_upstream", "fixed_on_master", "reproduced"):
        add("bug", outcome, "confirmed")
    add("bug", "not_reproduced", "needs-info")
    add("too_thin", "not_reproduced")
    add("bug", "duplicate")
    add("needs_private_or_large_data", "needs_private_or_large_data")
    add("feature", "feature_exists", "enhancement")
    add("feature", "reproduced", "confirmed")
    add("feature", "fixed_upstream")
    for size in ("S", "S", "M", "XL", "L"):
        add("feature", "feature_new", "enhancement", f"size:{size}")
    repo = status(issues, entries)["repos"]["polars-bio"]
    assert repo["bugs"] == {"confirmed": 4, "needs_info": 2, "other": 2, "retrying": 0}
    assert repo["features"] == {
        "exists": 1,
        "became_bug": 2,
        "new": 5,
        "sizes": {"S": 2, "M": 1, "L": 1, "XL": 1},
    }


def test_enhancement_sizes_stay_out_of_bug_sizes():
    found = status(
        [issue(1, "confirmed", "size:S"), issue(2, "enhancement", "size:S", "size:M")],
        [verdict(1, "bug", "reproduced"), verdict(2, "feature", "feature_new")],
    )
    assert found["sizes"] == {"S": 1, "M": 0, "L": 0, "XL": 0}
    assert found["repos"]["polars-bio"]["features"]["sizes"] == {"S": 1, "M": 1, "L": 0, "XL": 0}


def test_feature_sizes_need_the_enhancement_label_and_a_new_feature():
    found = status(
        [issue(1, "size:S"), issue(2, "enhancement", "size:L"), issue(3, "enhancement", "size:M")],
        [
            verdict(1, "feature", "feature_new"),
            verdict(2, "feature", "feature_exists"),
            verdict(3, "feature", "feature_new"),
        ],
    )
    assert found["repos"]["polars-bio"]["features"]["sizes"] == {"S": 0, "M": 1, "L": 0, "XL": 0}


def test_unknown_kind_counts_only_as_triaged():
    entries = [
        verdict(1, "not_a_bug", "not_a_bug"),
        verdict(2, "idea", "reproduced"),  # unknown, kept as it is
        Entry("polars-bio", 3, "alice", NOW, "done"),  # an old entry without a kind
        verdict(4, "bug", "something_new"),  # unknown outcome of a bug
    ]
    found = status([issue(n) for n in range(1, 5)], entries)["repos"]["polars-bio"]
    assert found["triaged"] == 4
    assert found["bugs"] == NOTHING["bugs"] | {"other": 1}
    assert found["features"] == NOTHING["features"]


def test_closed_issues_are_not_counted_in_bugs_and_features():
    found = status([], [verdict(1, "bug", "reproduced"), verdict(2, "feature", "feature_new")])
    assert found["repos"]["polars-bio"] == NOTHING | {"triaged": 2}


def test_the_last_triage_of_an_issue_decides():
    entries = [
        replace(verdict(1, "bug", "not_reproduced"), at=NOW - timedelta(days=2)),
        verdict(1, "feature", "feature_new"),
    ]
    found = status([issue(1)], entries)["repos"]["polars-bio"]
    assert found["bugs"] == NOTHING["bugs"]
    assert found["features"]["new"] == 1


def test_retrying_counts_waiting_and_failed_issues():
    day = datetime(2026, 12, 18, 7, 10, tzinfo=UTC)

    def run(repo, number, status, hours, **kw):
        return Entry(repo, number, "bob", day + timedelta(hours=hours), status, **kw)

    entries = [
        run("formats", 298, "failed", 0),
        run("functions", 346, "failed", 0),
        run("functions", 346, "done", 1, kind="bug", outcome="reproduced"),
        run("polars-bio", 5, "waiting", 0),
        run("polars-bio", 6, "failed", 0),
        run("polars-bio", 6, "blocked", 1),
        run("polars-bio", 7, "done", 0, kind="bug", outcome="reproduced"),
        run("polars-bio", 7, "waiting", 1),
        run("polars-bio", 8, "failed", 0),  # closed
    ]
    issues = [
        issue(5, repo="polars-bio"),
        issue(6),
        issue(7),
        issue(298, repo="formats"),
        issue(346, repo="functions"),
    ]
    repos = status(issues, entries)["repos"]
    assert repos["formats"]["bugs"]["retrying"] == 1
    assert repos["functions"]["bugs"]["retrying"] == 0
    assert repos["functions"]["bugs"]["confirmed"] == 1
    assert repos["polars-bio"]["bugs"]["retrying"] == 3


def test_old_fields_are_kept():
    found = status(
        [issue(1, "confirmed"), issue(2, "needs-info"), issue(3, "needs-human")],
        [verdict(1, "bug", "reproduced")],
    )
    assert {k: found["repos"]["polars-bio"][k] for k in NOTHING if k not in ("bugs", "features")} == {
        "triaged": 1,
        "confirmed": 1,
        "needs_info": 1,
        "fixing": 0,
        "waiting": 1,
    }
    assert found["version"] == 1


def test_what_waits_for_a_person():
    found = status([issue(5, "needs-human", repo="formats", title="A\nB"), issue(6)], alert_number=9)
    assert found["waiting"] == [
        {
            "repo": "bug-pipeline",
            "number": 9,
            "title": "Triage is stuck",
            "action": "stuck",
            "url": "https://github.com/biodatageeks/bug-pipeline/issues/9",
        },
        {
            "repo": "formats",
            "number": 5,
            "title": "A B",
            "action": "decide",
            "url": "https://github.com/biodatageeks/datafusion-bio-formats/issues/5",
        },
    ]
    assert found["repos"]["formats"]["waiting"] == 1


def test_a_long_list_is_cut_but_the_counts_are_not():
    found = status([issue(n, "needs-human") for n in range(30)], alert_number=9)
    assert len(found["waiting"]) == 20
    assert found["waiting"][0]["action"] == "stuck"
    assert found["repos"]["polars-bio"]["waiting"] == 30


@pytest.mark.parametrize(
    "title, shown",
    [
        ("  It \t crashes\r\n::error::x ", "It crashes ::error::x"),
        ("a\x00b\x1b[31mc\x7f", "ab[31mc"),
        ("a\u202eb\u200bc\ufeffd\u2066e\U000e0041f", "abcdef"),
        ("a\ufe0fb\u3164c\u2800d\U000e0100e\u034ff", "abcdef"),
        ("a\ud800b\ue000c\u0378d", "abcd"),
        ("a\u2028b\u0085c", "a b c"),
        ("<b>żółw</b> & @x", "<b>żółw</b> & @x"),
        ("x" * 80, "x" * 80),
        ("x" * 81, "x" * 79 + "…"),
        ("x" * 78 + " yyy", "x" * 78 + "…"),
        ("\u200b", ""),
        ("a" + "\u0301" * 120 + "b", "a\u0301\u0301b"),
        ("a" + "\u0301\u200b\u0489" * 60, "a\u0301\u0489"),
        ("e\u0301e\u0301e\u0301", "e\u0301e\u0301e\u0301"),
    ],
)
def test_titles_are_cleaned_and_cut(title, shown):
    assert clean_title(title) == shown


# --- when it is written ---


def test_it_is_written_for_a_change_or_after_50_minutes():
    def old(minutes, **change):
        at = (NOW - timedelta(minutes=minutes)).isoformat()
        return status() | {"updated": at} | change

    assert not must_write(old(10), status(), NOW)
    assert not must_write(old(50), status(), NOW)
    assert must_write(old(51), status(), NOW)
    assert must_write(old(10, enabled=False), status(), NOW)
    assert must_write(old(-5), status(), NOW)  # it would look new for too long


@pytest.mark.parametrize(
    "old", [None, [], "x", {}, {"updated": 5}, {"updated": "x"}, {"updated": "2026-12-17T12:00:00"}]
)
def test_a_file_that_makes_no_sense_is_replaced(old):
    if isinstance(old, dict):
        old = status() | old if old else old
    assert must_write(old, status(), NOW)


# --- the command ---


@pytest.fixture(autouse=True)
def switch(monkeypatch):
    monkeypatch.setenv("PIPELINE_ENABLED", "true")


def run(server, *args, now=NOW):
    return main(["status", *map(str, args)], runner=server, now=now)


def record(status="done", number=7):
    return {"repo": "polars-bio", "number": number, "reporter": "alice",
            "at": NOW.isoformat(), "status": status}


def test_the_command_writes_only_its_own_file(capsys):
    server = FakeServer(labels=["needs-human"], entries=[record()], title="::error::bad\ntitle")
    server.alert("github-actions[bot]", alert.TITLE, alert.MARKER)
    server.alert("mallory", alert.TITLE, alert.MARKER)
    before = server.state
    assert run(server) == 0
    [(method, path, payload)] = server.writes
    assert (method, path) == ("PUT", "repos/biodatageeks/bug-pipeline/contents/status.json")
    assert payload["branch"] == "state" and "sha" not in payload
    found = json.loads(server.status)
    assert found["repos"]["polars-bio"] == NOTHING | {"triaged": 1, "waiting": 1}
    assert [(w["repo"], w["number"], w["title"]) for w in found["waiting"]] == [
        ("bug-pipeline", 1, "Triage is stuck"),
        ("polars-bio", 7, "::error::bad title"),
    ]
    assert server.state == before
    assert "bad" not in capsys.readouterr().out  # no text of strangers in the log


def test_the_command_leaves_an_unchanged_file_alone():
    server = FakeServer(entries=[])
    assert run(server) == 0
    assert run(server, now=NOW + timedelta(minutes=10)) == 0
    assert len(server.writes) == 1
    assert run(server, now=NOW + timedelta(minutes=51)) == 0
    assert len(server.writes) == 2
    assert server.writes[1][2]["sha"] == "s1"  # the version that was read
    server.labels.add("confirmed")
    assert run(server, now=NOW + timedelta(minutes=52)) == 0
    assert len(server.writes) == 3


# GitHub gives an empty text for a repository variable that does not exist.
@pytest.mark.parametrize("value", ["false", "True", ""])
def test_the_switch_is_shown(value, monkeypatch):
    monkeypatch.setenv("PIPELINE_ENABLED", value)
    server = FakeServer(entries=[])
    assert run(server) == 0
    assert json.loads(server.status)["enabled"] is False


def test_without_the_switch_nothing_is_written_to_the_branch(tmp_path, monkeypatch, capsys):
    """A shell does not have the variable, and a wrong "switched off" would be public."""
    monkeypatch.delenv("PIPELINE_ENABLED")
    server = FakeServer(entries=[])
    assert run(server) == 1
    assert server.calls == []
    assert "PIPELINE_ENABLED" in capsys.readouterr().err
    assert run(server, "--out", tmp_path / "status.json") == 0
    assert json.loads((tmp_path / "status.json").read_text())["enabled"] is False


@pytest.mark.parametrize("text", ["{", "", "[]", "\xff"])
def test_a_damaged_file_is_replaced(text):
    server = FakeServer(entries=[])
    server.status = text
    assert run(server) == 0
    assert json.loads(server.status)["version"] == 1


def test_a_write_at_the_same_time_is_left_to_the_next_scan(capsys):
    server = FakeServer(entries=[])
    server.failures["PUT", "/contents/status.json"] = [http_error(409, "is at x but expected y")]
    assert run(server) == 0
    assert len(server.writes) == 1 and server.status is None
    assert "next scan" in capsys.readouterr().out


def test_a_write_whose_answer_is_lost():
    server = FakeServer(entries=[record()])
    # A new file has no version to name, so GitHub refuses the second try with 422 and not 409.
    for minutes, exit_code in ((0, 1), (51, 0)):
        server.lost["PUT", "/contents/status.json"] = [gateway_error(502)]
        now = NOW + timedelta(minutes=minutes)
        assert run(server, now=now) == exit_code
        assert json.loads(server.status)["updated"] == now.isoformat(timespec="seconds")
        writes = len(server.writes)
        assert run(server, now=now + timedelta(minutes=10)) == 0
        assert len(server.writes) == writes  # the next scan finds nothing to do
    assert server.entries == [record()]


def test_a_write_that_did_not_work_is_repeated():
    server = FakeServer(entries=[])
    server.failures["PUT", "/contents/status.json"] = [gateway_error(502)]
    assert run(server) == 0 and json.loads(server.status)["version"] == 1


@pytest.mark.parametrize(
    "method, part, error",
    [
        ("GET", "/contents/status.json", http_error(500, "Server Error")),
        ("GET", "/contents/triage.json", http_error(404, "Not Found")),
        ("GET", "/issues?state=open", http_error(500, "Server Error")),
        ("POST", "graphql", http_error(502, "Bad Gateway")),
        ("PUT", "/contents/status.json", http_error(403, "Forbidden")),
    ],
)
def test_wrong_numbers_are_never_written(method, part, error):
    server = FakeServer(entries=[])
    server.failures[method, part] = [error] * 4  # every try
    assert run(server) == 1
    assert server.status is None


def test_out_writes_to_a_file_and_not_to_the_branch(tmp_path):
    server = FakeServer(entries=[record()])
    assert run(server, "--out", tmp_path / "status.json") == 0
    assert json.loads((tmp_path / "status.json").read_text())["today"] == {
        "used": 1,
        "limit": 15,
    }
    assert server.writes == []


def test_the_file_is_ascii():
    server = FakeServer(labels=["needs-human"], entries=[], title="żółw")
    assert run(server) == 0
    assert base64.b64decode(server.writes[0][2]["content"]).isascii()
    assert json.loads(server.status)["waiting"][0]["title"] == "żółw"
