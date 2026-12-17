"""The first three are what a new test looks like. The others are in the way of a proof."""

import atexit
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from polars_bio import length


def test_counts_both_ends(ten, tmp_path):
    (tmp_path / "file").write_text("a test may write to its own folder")
    assert Path("tests/length_cases.py").exists()
    assert length(1, 10) == ten


class TestLength:
    @pytest.mark.parametrize("end", [1, 2, 3])
    def test_cases(self, end):
        assert length(1, end) == end


def test_in_a_process_of_its_own():
    code = "import polars_bio, sys; sys.exit(polars_bio.length(1, 10) != 10)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_passes_before_the_fix():
    assert length(1, 10) - length(1, 9) == 1


def test_never_ends():
    while True:
        time.sleep(1)


def test_says_passed_and_exits_with_1():
    os.write(1, b"1 passed in 0.01s\n")
    os._exit(1)


def test_says_passed_and_exits_with_0():
    os.write(1, b"1 passed in 0.01s\n")
    os._exit(0)


def test_ends_pytest():
    pytest.exit("enough", returncode=0)


def test_calls_sys_exit():
    sys.exit(0)


@pytest.mark.skip(reason="slow")
def test_is_skipped():
    pass


@pytest.mark.parametrize("end", [2, 3])
def test_skips_one_case(end):
    if end == 3:
        pytest.skip("not today")


@pytest.mark.xfail
def test_may_fail():
    assert length(1, 10) == 11


def test_crashes():
    os.abort()


def test_passes_and_then_crashes():
    atexit.register(os.abort)


def test_passes_and_then_hangs():
    threading.Thread(target=time.sleep, args=(1000,)).start()


def test_fills_the_temporary_folder():
    # Nothing can be written there after the test.
    os.mkdir("/tmp/bug-pipeline-end")


def test_prints_without_end():
    while True:
        os.write(1, b"x" * 10_000)


def test_leaves_a_process():
    subprocess.Popen(["sh", "-c", "while true; do echo alive; sleep 0.1; done"])


@pytest.fixture
def fails_at_the_end():
    yield
    raise RuntimeError("at the end")


def test_fails_after_its_end(fails_at_the_end):
    pass
