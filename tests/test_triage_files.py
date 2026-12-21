"""_triage_files: the triage that fix-admit takes the verdict and the script from."""

import json
from datetime import UTC, datetime

import pytest

from bugpipe import cli, rounds
from bugpipe.cli import CommandError, Env, RustFeature, _triage_files
from bugpipe.sets import new_set

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
READ = {"kind": "bug", "script": "print(1)\n", "repeat": 2, "crate": None, "reason": None, "missing": []}
JUDGE = {
    "outcome": "reproduced", "size": "S", "repos": ["polars-bio"], "summary": "It breaks.",
    "cause": ["a line"], "fix": ["change it"], "related": [], "missing": [], "duplicate_of": None,
}  # fmt: skip
# The format of the first triages: no summary, fix and related; cause is a string.
OLD_JUDGE = {"outcome": "reproduced", "size": "S", "repos": ["polars-bio"], "cause": "a string", "missing": []}


runs_master: list = [None]


@pytest.fixture
def triages(monkeypatch):
    """Set the runs of the triage: {run id: (read answer, judge answer)}."""
    runs: dict[int, tuple[dict, dict]] = {}
    master: dict[int, str | None] = {}  # run id -> status of run-master; None: no such artifact

    def download(runner, run, name, folder):
        folder.mkdir(parents=True)
        if name == "run-master":
            (folder / "master").mkdir()
            (folder / "master" / "status").write_text(master[run] or "")
            return
        read, judge = runs[run]
        (folder / f"{name}.json").write_text(json.dumps(read if name == "read" else judge))

    monkeypatch.setattr(cli, "finished_triages", lambda *a: sorted(runs, reverse=True))
    monkeypatch.setattr(
        cli, "artifact_names", lambda r, run: {"read", "judge"} | ({"run-master"} if master.get(run) else set())
    )
    monkeypatch.setattr(cli, "download_artifact", download)
    runs_master[0] = master
    return runs


def env():
    return Env(runner=None, now=NOW, sleep=lambda s: None)  # type: ignore[arg-type]


def test_a_run_in_an_older_format_is_skipped(triages, tmp_path, capsys):
    triages[1] = (READ, JUDGE)
    triages[2] = (READ, OLD_JUDGE)
    assert _triage_files(env(), "polars-bio", 538, tmp_path) == ["polars-bio"]
    assert "run 2" in capsys.readouterr().out
    assert json.loads((tmp_path / "case/judge.json").read_text())["summary"] == ["It breaks."]


def test_no_run_that_qualifies_says_to_triage_again(triages, tmp_path, capsys):
    triages[2] = (READ, OLD_JUDGE)
    with pytest.raises(CommandError, match="re-run the triage of polars-bio 538"):
        _triage_files(env(), "polars-bio", 538, tmp_path)
    out = capsys.readouterr().out
    assert "run 2" in out and "older format" in out


def test_a_read_in_an_older_format_is_skipped(triages, tmp_path, capsys):
    triages[2] = ({"kind": "bug", "script": "x"}, JUDGE)
    with pytest.raises(CommandError, match="re-run the triage"):
        _triage_files(env(), "polars-bio", 538, tmp_path)
    assert "run 2" in capsys.readouterr().out


FEATURE_READ = {**READ, "kind": "feature"}
FEATURE_JUDGE = {**JUDGE, "outcome": "feature_new"}


def test_a_feature_set_takes_the_new_feature_triage(triages, tmp_path):
    triages[1] = (FEATURE_READ, FEATURE_JUDGE)
    runs_master[0][1] = "present"
    assert _triage_files(env(), "polars-bio", 538, tmp_path, "feature") == ["polars-bio"]
    assert (tmp_path / "case/script.py").read_text() == "print(1)\n"
    assert json.loads((tmp_path / "case/judge.json").read_text())["summary"] == ["It breaks."]


@pytest.mark.parametrize("status", ["error", "absent", None])
def test_a_feature_set_refuses_a_triage_not_shown_on_master(triages, tmp_path, status):
    triages[1] = (FEATURE_READ, FEATURE_JUDGE)
    runs_master[0][1] = status
    with pytest.raises(RustFeature):
        _triage_files(env(), "polars-bio", 538, tmp_path, "feature")


def test_a_feature_set_without_a_readable_triage_is_refused_once(triages, tmp_path):
    with pytest.raises(RustFeature, match="did not show on master"):
        _triage_files(env(), "polars-bio", 538, tmp_path, "feature")
    with pytest.raises(CommandError, match="re-run the triage of polars-bio 538"):
        _triage_files(env(), "polars-bio", 538, tmp_path)


def test_a_feature_set_of_a_rust_repo_is_refused(triages, tmp_path):
    triages[1] = (FEATURE_READ, FEATURE_JUDGE)
    runs_master[0][1] = "present"
    with pytest.raises(RustFeature, match="Rust repo"):
        _triage_files(env(), "formats", 538, tmp_path, "feature")


def test_a_bug_set_still_skips_a_new_feature_triage(triages, tmp_path):
    triages[1] = (FEATURE_READ, FEATURE_JUDGE)
    runs_master[0][1] = "present"
    with pytest.raises(CommandError, match="re-run the triage of polars-bio 538"):
        _triage_files(env(), "polars-bio", 538, tmp_path)


def test_the_case_set_has_the_kind():
    base = {"polars-bio": "a" * 40}
    assert rounds.case_set(new_set("polars-bio", 1, "S", base, NOW, kind="feature"), [])["kind"] == "feature"
    assert rounds.case_set(new_set("polars-bio", 1, "S", base, NOW), [])["kind"] == "bug"


@pytest.mark.parametrize(
    "newest",
    [(FEATURE_READ, {**JUDGE, "outcome": "reproduced"}), (READ, JUDGE)],
    ids=["reproduced-feature", "bug"],
)
def test_a_feature_set_takes_only_the_newest_triage(triages, tmp_path, newest):
    triages[1] = (FEATURE_READ, FEATURE_JUDGE)
    runs_master[0][1] = "present"
    triages[2] = newest
    runs_master[0][2] = "present"
    with pytest.raises(RustFeature):
        _triage_files(env(), "polars-bio", 538, tmp_path, "feature")
    assert not (tmp_path / "case").exists()
