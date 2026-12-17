from pathlib import Path

from bugpipe.config import load_config


def test_shipped_settings():
    c = load_config(Path("config/pipeline.toml"))
    assert c.approvers == ("mwiewior",)
    assert (c.per_reporter_per_day, c.total_per_day) == (10, 15)
    assert c.repos["formats"] == "biodatageeks/datafusion-bio-formats"
