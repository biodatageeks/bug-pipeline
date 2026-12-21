"""fix-admit refuses a round for a feature request of a Rust repo, and hands the issue over."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from bugpipe import cli, loop
from bugpipe.config import load_config
from bugpipe.loop import neutral_facts
from bugpipe.sets import new_set, next_step, rounds_left, to_json

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
CONFIG = load_config(cli.CONFIG_FILE)
BASE = {"polars-bio": "a" * 40, "formats": "b" * 40, "functions": "c" * 40}


class FakeSets:
    """The record of the sets, in memory and shared by all instances."""

    saved: list = []

    def __init__(self, repo=None, runner=None):
        pass

    def load_sets(self):
        return list(FakeSets.saved)

    def save_sets(self, sets):
        FakeSets.saved = list(sets)


class FakeHub:
    labels = ["confirmed", "size:S"]

    def __init__(self, *a, **k):
        pass

    def issue(self, repo, number):
        return SimpleNamespace(
            is_moved=False, is_pull_request=False, is_open=True, is_locked=False, labels=list(FakeHub.labels)
        )


class FakeReader:
    def __init__(self, *a, **k):
        pass

    def newest(self, repo):
        return BASE[repo]


@pytest.fixture
def admit(tmp_path, monkeypatch):
    FakeSets.saved = []
    output = tmp_path / "output"
    output.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.setattr(cli, "Sets", FakeSets)
    monkeypatch.setattr(cli, "GitHub", FakeHub)
    monkeypatch.setattr(loop, "Reader", FakeReader)
    monkeypatch.setattr(cli, "_newest_wheels", lambda *a: False)

    def inputs(args, env, r, hub, s, before, config):
        # What _fix_inputs does with the triage, without the issue and the findings.
        cli._write_json(args.out / "set" / "set.json", to_json(s))
        judged = cli._triage_files(env, args.repo, args.number, args.out)
        cli._write_json(args.out / "case" / "set.json", {"local": judged})

    monkeypatch.setattr(cli, "_fix_inputs", inputs)

    def triage(kind, outcome, repo):
        judge = dict(outcome=outcome, size="S", repos=[repo], summary="x", cause=[], fix=[],
                     related=[], missing=[], duplicate_of=None)  # fmt: skip
        crate = {"formats": "bio-format-bed", "functions": "bio-function-pileup"}.get(repo)
        script = "raise SystemExit(42)\n" if repo == "polars-bio" else "fn main() {}\n"
        read = dict(kind=kind, script=script, repeat=2, missing=[], crate=crate, reason=None)

        def fetch(runner, run, name, folder):
            folder.mkdir(parents=True)
            (folder / f"{name}.json").write_text(json.dumps(judge if name == "judge" else read))

        monkeypatch.setattr(cli, "finished_triages", lambda *a: [1])
        monkeypatch.setattr(cli, "artifact_names", lambda *a: {"read", "judge"})
        monkeypatch.setattr(cli, "download_artifact", fetch)

    def run(repo, *flags):
        out = tmp_path / "input"
        argv = ["fix-admit", "--repo", repo, "--number", "7", "--out", str(out), "--wheels", str(tmp_path / "w"),
                "--login", "bot", *flags]  # fmt: skip
        code = cli.main(argv, runner=None, now=NOW)  # type: ignore[arg-type]
        found = dict(line.split("=", 1) for line in output.read_text().splitlines())
        output.write_text("")
        return code, found, out

    def scan_started(repo):
        """What scan.yml records before it starts the run."""
        FakeSets.saved = [new_set(repo, 7, "S", BASE, NOW)]

    return SimpleNamespace(triage=triage, run=run, scan_started=scan_started)


def _started(found):
    return cli._started(found["started"])


def _refused_by_admit(admit):
    admit.triage("feature", "fixed_upstream", "functions")
    admit.scan_started("functions")
    code, found, out = admit.run("functions")
    assert code == 0 and found["start"] == "false" and found["refused"] == "true"
    return found, out


def _fix_refused(found, handed):
    argv = ["fix-refused", "--repo", "functions", "--number", "7", "--started", found["started"],
            "--handed", handed]  # fmt: skip
    assert cli.main(argv, runner=None, now=NOW) == 0  # type: ignore[arg-type]


def _scan_decides(s, *, labelled, now=NOW, running=False):
    """What the scan does with the set when an approver removed needs-human some time ago."""
    f = replace(
        neutral_facts(s),
        issue_labels=frozenset({"needs-human"} if labelled else ()),
        removed_by={} if labelled else {"needs-human": CONFIG.approvers[0]},
        running=running,
    )
    return next_step(s, f, CONFIG, now)[0]


def test_admit_records_no_hand_over_before_the_label_is_there(admit):
    found, out = _refused_by_admit(admit)
    (s,) = FakeSets.saved
    # The label goes first: the set is still the round that the scan started.
    assert s.status == "fixing" and s.started == _started(found) and s.hand_overs == 0
    assert json.loads((out / "set" / "set.json").read_text())["status"] == "fixing"


def test_a_refuse_that_worked_hands_the_set_over_and_nothing_starts_it_again(admit):
    found, _ = _refused_by_admit(admit)
    _fix_refused(found, "true")
    (s,) = FakeSets.saved
    assert s.status == "needs_human" and s.stopped_in == "fixing" and s.started is None and s.hand_overs == 1
    # The round of the scan does not count.
    assert s.attempts == 0 and s.fix_starts == () and rounds_left(FakeSets.saved, CONFIG, NOW) == CONFIG.fix_rounds_per_day
    assert _scan_decides(s, labelled=True) == "wait"
    # A second run of the scan or of a person does not start it.
    code, again, _ = admit.run("functions")
    assert code == 0 and again == {"start": "false"}
    code, again, _ = admit.run("functions", "--manual")
    assert code == 0 and again == {"start": "false"}
    assert FakeSets.saved == [s]


def test_a_refuse_that_failed_leaves_a_set_that_the_scan_does_not_start(admit):
    """The label step failed, and an approver removed needs-human on the issue some time ago."""
    found, _ = _refused_by_admit(admit)
    _fix_refused(found, "false")
    (s,) = FakeSets.saved
    # Not handed over (no label), and not a running round: it waits like a set that Claude's limit stopped.
    assert s.status == "fixing" and s.started is None and s.hand_overs == 0
    assert s.attempts == 0 and s.fix_starts == () and s.blocked == (NOW,)
    assert rounds_left(FakeSets.saved, CONFIG, NOW) == CONFIG.fix_rounds_per_day
    for minutes in (0, 10, 20, 60, 300):
        later = NOW + timedelta(minutes=minutes)
        assert _scan_decides(s, labelled=False, now=later) == "wait"
    # After 6 hours it is tried again, and `fix-admit` refuses again: it never runs a round.
    assert _scan_decides(s, labelled=False, now=NOW + timedelta(hours=7)) == "start_fix_round"


def test_a_dry_run_records_nothing(admit):
    admit.triage("feature", "reproduced", "formats")
    code, found, _ = admit.run("formats", "--dry-run")
    assert code == 0 and found == {"start": "false", "refused": "false"} and FakeSets.saved == []


@pytest.mark.parametrize("repo, kind, outcome", [
    ("polars-bio", "feature", "fixed_upstream"),
    ("polars-bio", "feature", "reproduced"),
    ("functions", "bug", "reproduced"),
    ("formats", "bug", "reproduced"),
])  # fmt: skip
def test_the_others_are_admitted_as_before(admit, repo, kind, outcome):
    admit.triage(kind, outcome, repo)
    admit.scan_started(repo)
    code, found, _ = admit.run(repo)
    assert code == 0 and found["start"] == "true" and "refused" not in found
    (s,) = FakeSets.saved
    assert s.status == "fixing" and s.started is not None and s.attempts == 1


def test_fix_tell_labels_and_comments(tmp_path, monkeypatch):
    s = new_set("functions", 7, "S", BASE, NOW)
    (tmp_path / "set.json").write_text(json.dumps(to_json(s)))
    calls = []

    class Writer:
        def __init__(self, *a):
            pass

        def add_labels(self, repo, n, labels):
            calls.append(("label", repo, n, list(labels)))

        def remove_label(self, *a):
            calls.append(("remove", *a))

        def comment_once(self, repo, n, key, text):
            calls.append(("comment", repo, n, key, text))

    monkeypatch.setattr(loop, "Writer", Writer)
    out = tmp_path / "output"
    out.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cli.main(["fix-tell", "--round", str(tmp_path), "--result", "rust-feature", "--login", "bot"],
                    runner=None, now=NOW) == 0  # fmt: skip
    assert calls[0] == ("label", "functions", 7, ["needs-human"])
    kind, repo, n, key, text = calls[1]
    assert (kind, repo, n, key) == ("comment", "functions", 7, "hand_over-1")
    assert "feature requests in formats and functions by itself yet" in text
    assert "by hand, or close the issue" in text
    assert "Ways on" not in text and "This happened in" not in text


@pytest.mark.parametrize("labels, kind", [
    (["enhancement", "size:S", "approved:feature"], "feature"),
    (["enhancement", "size:S", "approved:feature", "confirmed"], "bug"),
    (["confirmed", "size:S"], "bug"),
])  # fmt: skip
def test_a_manual_admit_gives_the_set_the_kind_of_the_issue(admit, monkeypatch, labels, kind):
    monkeypatch.setattr(FakeHub, "labels", labels)
    monkeypatch.setattr(
        cli, "_fix_inputs", lambda args, *a: cli._write_json(args.out / "case" / "set.json", {"local": []})
    )
    code, found, _ = admit.run("polars-bio", "--manual")
    assert code == 0 and found["start"] == "true"
    (s,) = FakeSets.saved
    assert s.kind == kind


def test_fix_inputs_gives_the_kind_of_the_set_to_the_triage(tmp_path, monkeypatch):
    seen = []

    class Stop(Exception):
        pass

    def triage(env, repo, number, out, kind="bug"):
        seen.append(kind)
        raise Stop

    monkeypatch.setattr(cli, "_triage_files", triage)
    monkeypatch.setattr(cli, "_report", lambda *a: json.dumps({"body": "", "comments": []}))
    hub = SimpleNamespace(issue=lambda *a: None, comments=lambda *a: [])
    args = SimpleNamespace(out=tmp_path / "input", repo="polars-bio", number=7, login="bot")
    for kind in ("feature", "bug"):
        s = new_set("polars-bio", 7, "S", BASE, NOW, kind=kind)
        with pytest.raises(Stop):
            cli._fix_inputs(args, cli.Env(runner=None, now=NOW, sleep=lambda x: None), None, hub, s, None, CONFIG)  # type: ignore[arg-type]
    assert seen == ["feature", "bug"]
