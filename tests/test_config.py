from pathlib import Path

from bugpipe.config import load_config


def test_shipped_settings():
    c = load_config(Path("config/pipeline.toml"))
    assert c.approvers == ("mwiewior", "biodatageek")
    assert (c.per_reporter_per_day, c.total_per_day) == (10, 15)
    assert c.repos["formats"] == "biodatageeks/datafusion-bio-formats"
    assert c.app == "biodatageeks-bug-pipeline[bot]"
    assert (c.sets_fixing, c.sets_open, c.fix_rounds_per_day) == (3, 8, 20)
    assert (c.rounds, c.rounds_without_progress) == (5, 2)
    assert c.request_app == "biodatageeks-codex-request"
