from pathlib import Path

from bugpipe.config import load_config


def test_shipped_settings():
    c = load_config(Path("config/pipeline.toml"))
    assert c.approvers == ("mwiewior", "biodatageek")
    assert (c.per_reporter_per_day, c.total_per_day) == (10, 15)
    assert c.repos["formats"] == "biodatageeks/datafusion-bio-formats"
    assert (c.app, c.app_id) == ("biodatageeks-bug-pipeline[bot]", 6262214)
    assert (c.sets_fixing, c.sets_open, c.fix_rounds_per_day) == (3, 8, 30)
    assert (c.rounds, c.rounds_without_progress) == (5, 2)
    assert c.request_app == "biodatageeks-codex-request"
    # A name that is no approver would let approvals with the Codex token count.
    assert c.request_user == "mwiewior" and c.request_user in c.approvers


def test_request_user_may_be_empty(tmp_path):
    text = Path("config/pipeline.toml").read_text(encoding="utf-8")
    file = tmp_path / "pipeline.toml"
    file.write_text(text.replace('request_user = "mwiewior"', 'request_user = ""'), encoding="utf-8")
    assert load_config(file).request_user == ""
