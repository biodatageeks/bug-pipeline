"""scripts/docker_retry.sh, and the scripts that use it: a `docker build` is tried up to
3 times, because the registry has short outages (a 502 on the manifest of a base image)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
RETRY = ROOT / "scripts/docker_retry.sh"
BAD_GATEWAY = "502 Bad Gateway from registry-1.docker.io"


@pytest.fixture
def flaky_docker(tmp_path, monkeypatch):
    """A `docker` that fails its first N builds, and a `sleep` that only writes down its time."""
    bin = tmp_path / "fake-bin"
    bin.mkdir()
    (bin / "docker").write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{tmp_path}/calls"\n'
        f'n=$(( $(wc -l < "{tmp_path}/calls") ))\n'
        f'if [ "$n" -le "$(cat "{tmp_path}/failures")" ]; then\n'
        f'  echo "{BAD_GATEWAY} (try $n)" >&2; exit $((100 + n))\n'
        "fi\n"
        "echo sha256:image\n"
    )
    (bin / "sleep").write_text(f'#!/bin/bash\necho "$1" >> "{tmp_path}/sleeps"\n')
    for name in ("docker", "sleep"):
        (bin / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}:{os.environ['PATH']}")

    def failures(count):
        (tmp_path / "failures").write_text(str(count))

    def calls():
        file = tmp_path / "calls"
        return file.read_text().splitlines() if file.exists() else []

    def sleeps():
        file = tmp_path / "sleeps"
        return file.read_text().split() if file.exists() else []

    return failures, calls, sleeps


def run_helper(*body):
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail\n. "{RETRY}"\n' + "\n".join(body)],
        capture_output=True, text=True,
    )  # fmt: skip


def test_one_failure_then_success(flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(1)
    done = run_helper("docker_build_retry --quiet -t x dir")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "sha256:image\n"  # only the image id of the good try
    assert calls() == ["build --quiet -t x dir"] * 2
    assert sleeps() == ["15"]
    assert "docker build failed (attempt 1 of 3), trying again in 15 s" in done.stderr


def test_three_failures_give_the_last_status(flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(99)
    done = run_helper("docker_build_retry --quiet -t x dir", "echo not reached")
    assert done.returncode == 103  # fails as docker does, set -e stops the script
    assert "not reached" not in done.stdout
    assert len(calls()) == 3
    assert sleeps() == ["15", "30"]
    assert f"{BAD_GATEWAY} (try 3)" in done.stderr
    assert "docker build failed (attempt 2 of 3), trying again in 30 s" in done.stderr
    assert "docker build failed (attempt 3 of 3)" in done.stderr


def test_first_success_never_sleeps(flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(0)
    done = run_helper("docker_build_retry -t x dir")
    assert done.returncode == 0 and done.stderr == ""
    assert len(calls()) == 1 and sleeps() == []


# The scripts, with their own docker lines.


@pytest.fixture
def bench(tmp_path):
    pipeline = tmp_path / "bug-pipeline"
    shutil.copytree(ROOT / "scripts", pipeline / "scripts")
    repro = pipeline / "repro"
    repro.mkdir()
    for name in ("run-tests.sh", "run.sh", "run-rust.sh", "build-wheel.sh"):
        (repro / name).write_text("#!/bin/bash\nexit 0\n")
        (repro / name).chmod(0o755)
    return pipeline


def test_run_new_test_retries(bench, tmp_path, flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(1)
    (tmp_path / "prepared/fix/r").mkdir(parents=True)
    out = tmp_path / "out"
    out.mkdir()
    (out / "status").write_text("present\n")
    done = subprocess.run(
        [bench / "scripts/run_new_test.sh", "fix", "prepared", "out"], cwd=tmp_path,
        capture_output=True, text=True,
        env=os.environ | {"TEST_REPO": "r", "TEST_KIND": "rust", "TEST_CRATE": "c",
                          "TEST_FILE": "f", "TEST_NAME": "n"},
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert len(calls()) == 2 and sleeps() == ["15"]
    assert done.stdout == "sha256:image\nthe new test on fix is present\n"  # as without the retry


def test_run_new_test_fails_after_three(bench, tmp_path, flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(99)
    done = subprocess.run(
        [bench / "scripts/run_new_test.sh", "fix", "prepared", "out"], cwd=tmp_path,
        capture_output=True, text=True,
        env=os.environ | {"TEST_REPO": "r", "TEST_KIND": "rust", "TEST_CRATE": "c",
                          "TEST_FILE": "f", "TEST_NAME": "n"},
    )  # fmt: skip
    assert done.returncode == 103 and len(calls()) == 3


def test_build_wheel_retries_each_build(bench, tmp_path, flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(1)
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources/commits.json").write_text(json.dumps({"formats": "a", "functions": "b"}))
    done = subprocess.run(
        [bench / "scripts/build_wheel.sh", "sources", "out/start"], cwd=tmp_path,
        capture_output=True, text=True,
    )  # fmt: skip
    # The fake build-wheel.sh writes nothing, so the script ends there; the three builds ran.
    assert len(calls()) == 4  # 1 failure + retry + 2 other builds
    assert sleeps() == ["15"]
    assert "attempt 1 of 3" in done.stderr


def test_reproduce_retries(bench, tmp_path, flaky_docker):
    failures, calls, sleeps = flaky_docker
    failures(1)
    (tmp_path / "prepared/wheels/fix").mkdir(parents=True)
    (tmp_path / "prepared/wheels/fix/p-1.whl").touch()
    (tmp_path / "prepared/wheels/fix/source").write_text("x")
    (tmp_path / "read").mkdir()
    done = subprocess.run(
        [bench / "scripts/reproduce.sh", "fix", "prepared", "read", "out"], cwd=tmp_path,
        capture_output=True, text=True,
        env=os.environ | {"REPO": "polars-bio", "CRATE": "", "REPEAT": "1"},
    )  # fmt: skip
    assert len(calls()) == 2 and sleeps() == ["15"]
    assert "attempt 1 of 3" in done.stderr
