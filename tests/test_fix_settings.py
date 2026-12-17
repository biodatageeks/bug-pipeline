"""What config/fix-settings.json must keep: Claude's commands run in the sandbox or not at all."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = json.loads((ROOT / "config/fix-settings.json").read_text())
SANDBOX = SETTINGS["sandbox"]
WORKSPACE = "/home/runner/work/bug-pipeline/bug-pipeline"


def test_no_command_runs_outside_the_sandbox():
    assert SANDBOX["enabled"] and SANDBOX["failIfUnavailable"]
    assert SANDBOX["allowUnsandboxedCommands"] is False
    assert "excludedCommands" not in SANDBOX


def test_only_the_listed_hosts():
    assert SANDBOX["network"] == {
        "strictAllowlist": True,
        "allowedDomains": [
            "crates.io", "static.crates.io", "index.crates.io",
            "pypi.org", "files.pythonhosted.org", "github.com",
        ],
    }


def test_the_tokens_are_kept_from_the_commands():
    credentials = SANDBOX["credentials"]
    assert {"path": "~/.claude/.credentials.json", "mode": "deny"} in credentials["files"]
    assert {v["name"] for v in credentials["envVars"] if v["mode"] == "deny"} >= {
        "GITHUB_TOKEN", "GH_TOKEN",
    }


def test_claude_changes_only_the_source():
    permissions = SETTINGS["permissions"]
    assert permissions["defaultMode"] == "dontAsk"
    assert permissions["allow"] == ["Bash", f"Edit(/{WORKSPACE}/source/**)"]


def test_no_command_changes_what_runs_outside_the_sandbox():
    """Without these a command can write there: most of the home folder is open to it."""
    assert set(SANDBOX["filesystem"]["denyWrite"]) == {
        f"{WORKSPACE}/bug-pipeline", "/etc/ssh", "/home/linuxbrew", "/opt", "~/.bun", "~/.cache",
        "~/.composer", "~/.config", "~/.curlrc", "~/.docker", "~/.dotnet", "~/.local", "~/.npm",
        "~/.nvm", "~/.rustup", "~/.cargo/bin", "~/.cargo/env", "~/.cargo/config",
        "~/.cargo/config.toml", "~/work/_PipelineMapping",
    }


def test_a_build_has_an_hour():
    assert SETTINGS["env"]["BASH_DEFAULT_TIMEOUT_MS"] == "3600000"
    assert SETTINGS["env"]["BASH_MAX_TIMEOUT_MS"] == "3600000"
