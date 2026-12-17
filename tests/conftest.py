import shutil
from pathlib import Path

import pytest

from bugpipe import github

COMMON_SH = Path(__file__).resolve().parents[1] / "repro" / "common.sh"


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """No test waits between the tries of a call to GitHub. These are the seconds it would take."""
    seconds = []
    monkeypatch.setattr(github, "sleep", seconds.append)
    return seconds


@pytest.fixture(autouse=True)
def common_sh(request):
    """Tests put changed copies of the scripts in repro/ into tmp_path.

    Those copies look for common.sh in their own folder.
    """
    if "tmp_path" in request.fixturenames and COMMON_SH.exists():
        shutil.copy(COMMON_SH, request.getfixturevalue("tmp_path"))
