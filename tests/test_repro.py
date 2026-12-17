"""Tests for repro/run.sh.

Tests marked `docker` run real containers and install polars-bio from PyPI.
The others either stop before Docker is used or replace it with a stub.
"""

import os
import signal
import subprocess
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

REPRO = Path(__file__).resolve().parents[1] / "repro"
RUN_SH = REPRO / "run.sh"
IMAGE = "bug-pipeline-repro"
VERSION = "0.38.0"
MAX_OUTPUT = 20_000

docker = pytest.mark.docker


@dataclass(frozen=True)
class Result:
    status: str
    output: str
    size: int
    seconds: float


def read_status(out_dir: Path) -> str:
    return (out_dir / "status").read_text().strip()


@pytest.fixture
def run(tmp_path):
    """Run run.sh on some code and read what it wrote."""

    def _run(code, *, package=VERSION, repeat=1, **env) -> Result:
        script = tmp_path / "script.py"
        script.write_text(code)
        script.chmod(0o600)  # the container user is not the owner
        out_dir = tmp_path / "out"
        start = time.monotonic()
        subprocess.run(
            [RUN_SH, str(package), script, str(repeat), out_dir],
            env=os.environ | env,
            check=True,
            timeout=600,
        )
        seconds = time.monotonic() - start
        output = (out_dir / "output.txt").read_bytes()
        return Result(
            read_status(out_dir),
            output.decode(errors="replace"),
            len(output),
            seconds,
        )

    return _run


# Arguments: refused before Docker is used


@pytest.mark.parametrize(
    "package,repeat,message",
    [
        ("latest", "1", "version"),
        ("", "1", "version"),
        ("0.38.0 --index-url=http://x", "1", "version"),
        ("--pre", "1", "version"),
        ("0.38.0\n0.1", "1", "version"),
        ("/missing/polars_bio-0.38.0-py3-none-any.whl", "1", "wheel"),
        (VERSION, "0", "repeat"),
        (VERSION, "51", "repeat"),
        (VERSION, "-1", "repeat"),
        (VERSION, "two", "repeat"),
        (VERSION, "", "repeat"),
        (VERSION, "a[$(touch injected)]", "repeat"),
    ],
)
def test_invalid_arguments_give_error(run, package, repeat, message):
    result = run("", package=package, repeat=repeat)
    assert result.status == "error"
    assert message in result.output


@pytest.mark.parametrize(
    "name,value",
    [("REPRO_TIMEOUT_SECONDS", "soon"), ("REPRO_MEMORY", "12g --privileged")],
)
def test_invalid_settings_give_error(run, name, value):
    result = run("", **{name: value})
    assert result.status == "error"
    assert name in result.output


def test_missing_script_gives_error(tmp_path):
    out_dir = tmp_path / "out"
    subprocess.run(
        [RUN_SH, VERSION, tmp_path / "missing.py", "1", out_dir], check=True
    )
    assert read_status(out_dir) == "error"
    assert "script" in (out_dir / "output.txt").read_text()


def test_output_folder_that_cannot_be_written(tmp_path):
    script = tmp_path / "script.py"
    script.write_text("")
    blocker = tmp_path / "file"
    blocker.write_text("")
    for arguments in ([VERSION, script, "1", blocker / "out"], [VERSION, script, "1"]):
        done = subprocess.run([RUN_SH, *arguments], capture_output=True, text=True)
        assert done.returncode != 0
        assert done.stderr


# Repeats, with a stub in place of Docker


@pytest.mark.parametrize(
    "exit_codes,status,deciding_run",
    [
        ([0, 0, 0], "absent", 3),
        ([0, 0, 42, 1], "present", 3),
        ([1, 0, 42], "present", 3),
        ([0, 1, 0, 2], "error", 2),
        ([125], "error", 1),
        ([127], "error", 1),
        ([139], "error", 1),
    ],
)
def test_run_that_decides(run, tmp_path, exit_codes, status, deciding_run):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "codes").write_text("".join(f"{code}\n" for code in exit_codes))
    stub = bin_dir / "docker"
    stub.write_text(
        f"""#!/bin/bash
case "$*" in
  run*script.py*)
    echo x >>"{tmp_path}/runs"
    number=$(($(wc -l <"{tmp_path}/runs")))
    echo "run $number"
    exit "$(sed -n "${{number}}p" "{tmp_path}/codes")"
    ;;
esac
"""
    )
    stub.chmod(0o755)
    result = run(
        "", repeat=len(exit_codes), PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    )
    assert (result.status, result.output) == (status, f"run {deciding_run}\n")
    runs = len((tmp_path / "runs").read_text().splitlines())
    assert runs == (deciding_run if status == "present" else len(exit_codes))


# Real containers


def docker_objects() -> set[str]:
    """Containers (running or not) and volumes that run.sh created."""
    found = set()
    for command in (["ps", "-a", "--format", "{{.Names}}"], ["volume", "ls", "-q"]):
        done = subprocess.run(
            ["docker", *command, "--filter", f"name={IMAGE}"],
            check=True,
            capture_output=True,
            text=True,
        )
        found |= set(done.stdout.split())
    return found


@pytest.fixture(scope="session")
def image():
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, REPRO], check=True)


@pytest.fixture
def containers(image):
    """Needs the image, and fails the test if anything is left in Docker."""
    before = docker_objects()
    yield
    assert docker_objects() <= before


@docker
@pytest.mark.parametrize(
    "code,status,env",
    [
        ("import sys; sys.exit(42)", "present", {}),
        ("import polars_bio", "absent", {}),
        ("raise RuntimeError", "error", {}),
        ("while True: pass", "error", {"REPRO_TIMEOUT_SECONDS": "5"}),
        ("while True: print('x' * 1000)", "error", {"REPRO_TIMEOUT_SECONDS": "5"}),
        ("open('/etc/x', 'w')", "error", {}),
        ("import os; os.kill(os.getpid(), 9)", "error", {}),
    ],
)
def test_status(containers, run, code, status, env):
    result = run(code, **env)
    assert result.status == status, result.output
    assert result.size <= MAX_OUTPUT


@docker
def test_container_sees_no_secrets(containers, run, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "marker-value")
    result = run(
        "import os; print(dict(os.environ)); "
        "print(os.path.exists('/var/run/docker.sock'))"
    )
    assert result.status == "absent"
    assert "marker-value" not in result.output and "False" in result.output


@docker
def test_container_is_locked_down(containers, run):
    result = run(
        """
import os, pathlib, polars_bio

assert os.getuid() != 0 and os.geteuid() != 0
status = dict(
    line.split(":", 1) for line in open("/proc/self/status").read().splitlines()
)
assert int(status["CapEff"], 16) == int(status["CapBnd"], 16) == 0
assert int(status["NoNewPrivs"]) == 1

package = pathlib.Path(polars_bio.__file__)
for path in (pathlib.Path(__file__), package, package.with_name("new.py")):
    for change in (lambda: path.open("a"), path.unlink, lambda: path.chmod(0o777)):
        try:
            change()
        except OSError:
            continue
        raise SystemExit(f"{path} can be changed")

pathlib.Path("scratch").write_text("the working folder can be written")
"""
    )
    assert (result.status, result.output) == ("absent", "")


@docker
def test_tools_next_to_polars_bio(containers, run):
    result = run(
        """
import subprocess
import polars, pyarrow, pysam
for command in (["python", "-m", "pip", "check"], ["samtools", "--version"],
                ["bcftools", "--version"]):
    subprocess.run(command, check=True)
"""
    )
    assert result.status == "absent", result.output


@docker
def test_output_keeps_the_end(containers, run):
    result = run("print('start' + 'x' * 100_000); print('the end')")
    expected = "x" * 100_000 + "\nthe end\n"
    assert (result.status, result.output) == ("absent", expected[-MAX_OUTPUT:])


@docker
def test_endless_output_keeps_the_end(containers, run):
    result = run(
        "import itertools\nfor i in itertools.count(): print(i)",
        REPRO_TIMEOUT_SECONDS="5",
    )
    assert result.status == "error"
    assert 0 < result.size <= MAX_OUTPUT
    # 10,000 numbers are far more than 20,000 bytes, so the start is gone.
    assert int(result.output.splitlines()[1]) > 10_000


@docker
def test_both_streams_are_kept(containers, run):
    result = run("import sys; print('one'); print('two', file=sys.stderr)")
    assert sorted(result.output.split()) == ["one", "two"]


@docker
@pytest.mark.parametrize("other", [0, 1])
def test_bug_that_shows_up_sometimes(containers, run, other):
    # 50 repeats all miss with a probability of 0.7 ** 50, about 2e-8.
    result = run(
        f"import random, sys; sys.exit(42 if random.random() < 0.3 else {other})",
        repeat=50,
    )
    assert result.status == "present"


@docker
def test_nothing_is_kept_between_repeats(containers, run):
    result = run(
        """
import pathlib, sys
marker = pathlib.Path("/tmp/marker")
if marker.exists():
    sys.exit(42)
marker.touch()
""",
        repeat=3,
    )
    assert result.status == "absent"


@docker
def test_time_limit_covers_all_repeats(containers, run):
    result = run(
        "import time; time.sleep(2)", repeat=50, REPRO_TIMEOUT_SECONDS="5"
    )
    assert result.status == "error"
    assert result.seconds < 80  # 50 repeats would take 100 seconds


@docker
def test_wheel_file(containers, run, tmp_path):
    wheel = tmp_path / "polars_bio-9.9.9-py3-none-any.whl"
    info = "polars_bio-9.9.9.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("polars_bio/__init__.py", "origin = 'this wheel'\n")
        archive.writestr(
            f"{info}/METADATA", "Metadata-Version: 2.1\nName: polars-bio\nVersion: 9.9.9\n"
        )
        archive.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{info}/RECORD", "")
    wheel.chmod(0o600)
    result = run("import polars_bio; print(polars_bio.origin)", package=wheel)
    assert (result.status, result.output) == ("absent", "this wheel\n")


@docker
def test_version_that_does_not_exist(containers, run):
    result = run("", package="0.0.999")
    assert result.status == "error"
    assert "No matching distribution" in result.output


@docker
def test_image_that_does_not_exist(containers, run):
    result = run("", REPRO_IMAGE="bug-pipeline-repro-missing")
    assert result.status == "error"
    assert "No such image" in result.output


@docker
@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT])
def test_interruption_leaves_nothing(containers, tmp_path, stop):
    script = tmp_path / "script.py"
    script.write_text("import time; print('started'); time.sleep(600)")
    out_dir = tmp_path / "out"
    before = docker_objects()
    process = subprocess.Popen([RUN_SH, VERSION, script, "1", out_dir])
    try:
        deadline = time.monotonic() + 300
        while not any("-script-" in name for name in docker_objects() - before):
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.2)
        process.send_signal(stop)
        assert process.wait(timeout=60) == 128 + stop
    finally:
        process.kill()
    assert read_status(out_dir) == "error"
