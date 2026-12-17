import shutil
from pathlib import Path

import pytest

COMMON_SH = Path(__file__).resolve().parents[1] / "repro" / "common.sh"


@pytest.fixture(autouse=True)
def common_sh(request):
    """Tests put changed copies of the scripts in repro/ into tmp_path.

    Those copies look for common.sh in their own folder.
    """
    if "tmp_path" in request.fixturenames and COMMON_SH.exists():
        shutil.copy(COMMON_SH, request.getfixturevalue("tmp_path"))
