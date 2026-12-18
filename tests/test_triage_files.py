"""_triage_files: the triage that fix-admit takes the verdict and the script from."""

import json
from datetime import UTC, datetime

import pytest

from bugpipe import cli
from bugpipe.cli import CommandError, Env, _triage_files

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
READ = {"kind": "bug", "script": "print(1)\n", "repeat": 2, "crate": None, "reason": None, "missing": []}
JUDGE = {
    "outcome": "reproduced", "size": "S", "repos": ["polars-bio"], "summary": "It breaks.",
    "cause": ["a line"], "fix": ["change it"], "related": [], "missing": [], "duplicate_of": None,
}  # fmt: skip
# The format of the first triages: no summary, fix and related; cause is a string.
OLD_JUDGE = {"outcome": "reproduced", "size": "S", "repos": ["polars-bio"], "cause": "a string", "missing": []}


@pytest.fixture
def triages(monkeypatch):
    """Set the runs of the triage: {run id: (read answer, judge answer)}."""
    runs: dict[int, tuple[dict, dict]] = {}

    def download(runner, run, name, folder):
        folder.mkdir(parents=True)
        read, judge = runs[run]
        (folder / f"{name}.json").write_text(json.dumps(read if name == "read" else judge))

    monkeypatch.setattr(cli, "finished_triages", lambda *a: sorted(runs, reverse=True))
    monkeypatch.setattr(cli, "artifact_names", lambda *a: {"read", "judge"})
    monkeypatch.setattr(cli, "download_artifact", download)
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
