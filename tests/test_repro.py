"""Tests for repro/run.sh.

Tests marked `docker` run real containers and install polars-bio from PyPI.
The others either stop before Docker is used or replace it with a stub.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from bugpipe.verdict import InvalidAnswer, Run, parse_judge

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


def time_limit_line(seconds: int) -> str:
    return f"run.sh: stopped at the time limit of {seconds} seconds\n"


def failed_line(exit_code: int, what: str = "program") -> str:
    return f"run.sh: the {what} failed with exit code {exit_code}\n"


def read_status(out_dir: Path) -> str:
    return (out_dir / "status").read_text().strip()


@pytest.fixture
def run(tmp_path):
    """Run run.sh on some code and read what it wrote."""

    def _run(code, *, package=VERSION, repeat=1, run_sh=RUN_SH, **env) -> Result:
        script = tmp_path / "script.py"
        script.write_text(code)
        script.chmod(0o600)  # the container user is not the owner
        out_dir = tmp_path / "out"
        start = time.monotonic()
        subprocess.run(
            [run_sh, str(package), script, str(repeat), out_dir],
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


# A stub in place of Docker


@pytest.fixture
def stub_docker(tmp_path):
    """Put a `docker` command in front of the real one; returns the new PATH.

    The body is bash. $phase is "install" or "script" for `docker run`, and
    otherwise empty.
    """

    def _stub(body: str) -> str:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text(
            """#!/bin/bash
phase=
case "$*" in
  run*/repro/script.py*) phase=script ;;
  run*) phase=install ;;
esac
"""
            + body
        )
        stub.chmod(0o755)
        return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    return _stub


def with_constants(tmp_path: Path, **constants: int) -> Path:
    """A copy of run.sh with other values for its constants."""
    text = RUN_SH.read_text()
    for name, value in constants.items():
        text, count = re.subn(
            rf"^readonly {name}=\d+$", f"readonly {name}={value}", text, flags=re.M
        )
        assert count == 1, name
    copy = tmp_path / "run.sh"
    copy.write_text(text)
    copy.chmod(0o755)
    return copy


@pytest.mark.parametrize(
    "exit_codes,status,deciding_run",
    [
        ([0, 0, 0], "absent", 3),
        ([0, 42, 1], "present", 2),
        ([1, 42], "present", 2),
        ([0, 1, 0, 2], "error", 2),
        ([125], "error", 1),
        ([127], "error", 1),
        ([139], "error", 1),
    ],
)
def test_run_that_decides(
    run, stub_docker, tmp_path, exit_codes, status, deciding_run
):
    (tmp_path / "codes").write_text("".join(f"{code}\n" for code in exit_codes))
    path = stub_docker(
        f"""
if [ "$phase" = script ]; then
  echo x >>"{tmp_path}/runs"
  number=$(($(wc -l <"{tmp_path}/runs")))
  echo "run $number"
  exit "$(sed -n "${{number}}p" "{tmp_path}/codes")"
fi
"""
    )
    result = run("", repeat=len(exit_codes), PATH=path)
    expected = f"run {deciding_run}\n"
    if status == "error":
        expected += failed_line(exit_codes[deciding_run - 1])
    assert (result.status, result.output) == (status, expected)
    runs = len((tmp_path / "runs").read_text().splitlines())
    assert runs == (deciding_run if status == "present" else len(exit_codes))


@docker  # needs no Docker, but takes too long for the plain suite
def test_docker_client_that_hangs(run, stub_docker, tmp_path):
    path = stub_docker(
        """
trap '' HUP INT TERM
if [ "$phase" = script ] || [ "$1" = rm ]; then
  while true; do sleep 1; done
fi
"""
    )
    run_sh = with_constants(tmp_path, GRACE_SECONDS=1, DOCKER_COMMAND_SECONDS=1)
    result = run("", run_sh=run_sh, PATH=path, REPRO_TIMEOUT_SECONDS="1")
    assert (result.status, result.output) == ("error", time_limit_line(1))
    assert result.seconds < 30


def test_time_limit_of_the_install_step(run, stub_docker, tmp_path):
    # `docker rm` ends the install, as it does with a real container.
    path = stub_docker(
        f"""
if [ "$phase" = install ]; then
  printf 'Collecting polars-bio'
  until [ -e "{tmp_path}/removed" ]; do sleep 0.1; done
  exit 137
elif [ "$1" = rm ]; then
  touch "{tmp_path}/removed"
fi
"""
    )
    run_sh = with_constants(tmp_path, INSTALL_TIMEOUT_SECONDS=1)
    result = run("", run_sh=run_sh, PATH=path)
    assert result.status == "error"
    assert result.output == "Collecting polars-bio\n" + time_limit_line(1)


def test_time_limit_after_an_earlier_error(run, stub_docker, tmp_path):
    path = stub_docker(
        f"""
if [ "$1" = rm ] && [ -e "{tmp_path}/second" ]; then
  touch "{tmp_path}/removed"
elif [ "$phase" = script ] && [ ! -e "{tmp_path}/first" ]; then
  touch "{tmp_path}/first"
  echo "first error"
  exit 1
elif [ "$phase" = script ]; then
  touch "{tmp_path}/second"
  echo "second run"
  until [ -e "{tmp_path}/removed" ]; do sleep 0.1; done
  exit 137
fi
"""
    )
    result = run("", repeat=3, PATH=path, REPRO_TIMEOUT_SECONDS="1")
    assert result.status == "error"
    assert result.output == "first error\n" + failed_line(1) + time_limit_line(1)


def test_install_step_that_fails(run, stub_docker):
    path = stub_docker(
        """
if [ "$phase" = install ]; then
  printf 'the reason'
  exit 42
fi
"""
    )
    result = run("", PATH=path)
    assert result.status == "error"
    assert result.output == "the reason\n" + failed_line(42, "install step")


@pytest.mark.parametrize("ending", ["{fake}", "{fake}\\n", "{fake}\\r", "{fake}\\n\\n", ""])
@pytest.mark.parametrize("code,accepted", [(1, False), (139, False), (3, True)])
def test_a_script_cannot_fake_how_it_ended(run, stub_docker, ending, code, accepted):
    """`feature_new` after an error depends on the last line, which must be ours."""
    text = ending.format(fake=failed_line(3).rstrip())
    path = stub_docker(f'if [ "$phase" = script ]; then printf "{text}"; exit {code}; fi')
    result = run("", PATH=path)
    answer = dict(
        outcome="feature_new", size="M", repos=["polars-bio"], summary="x", cause=[], fix=[],
        related=[], missing=[], duplicate_of=None,
    )  # fmt: skip
    runs = [Run("release", "present", ""), Run("master", result.status, result.output)]
    if accepted:
        parse_judge(json.dumps(answer), runs, "polars-bio", "feature")
    else:
        with pytest.raises(InvalidAnswer, match="stop on purpose"):
            parse_judge(json.dumps(answer), runs, "polars-bio", "feature")


def test_volume_that_cannot_be_created(run, stub_docker):
    path = stub_docker('if [ "$1 $2" = "volume create" ]; then echo "the reason"; exit 1; fi')
    result = run("", PATH=path)
    assert result.status == "error"
    assert result.output == "the reason\nrun.sh: could not create a volume\n"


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


@pytest.fixture
def small_wheel(tmp_path) -> Path:
    """Takes the place of polars-bio where the test is not about the package."""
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
    wheel.chmod(0o600)  # the container user is not the owner
    return wheel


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
    assert result.output.endswith(time_limit_line(5)) == bool(env)
    last = result.output.splitlines()[-1:]
    failed = bool(last) and "run.sh: the program failed with exit code" in last[0]
    assert failed == (status == "error" and not env)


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
def test_docker_client_proxies_stay_outside(containers, run, small_wheel, tmp_path):
    address = "http://user:marker-value@proxy.invalid:3128"
    names = ("httpProxy", "httpsProxy", "ftpProxy", "noProxy", "allProxy")
    config = tmp_path / "docker-config"
    config.mkdir()
    (config / "config.json").write_text(
        json.dumps({"proxies": {"default": dict.fromkeys(names, address)}})
    )
    # The current context is part of the configuration that is replaced here.
    host = subprocess.run(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    result = run(
        "import os; print({k: v for k, v in os.environ.items() if 'proxy' in k.lower()})",
        package=small_wheel,
        DOCKER_CONFIG=str(config),
        DOCKER_HOST=host,
    )
    assert result.status == "absent", result.output
    assert "marker-value" not in result.output


MEMORY = 12 * 2**30


@docker
@pytest.mark.parametrize(
    "expression,expected",
    [
        ("os.getuid() != 0 and os.geteuid() != 0", True),
        ("read_only('/')", True),
        ("read_only('/opt/polars-bio')", True),
        ("read_only('/repro/script.py')", True),
        ("size('/tmp')", 4 * 2**30),
        ("cgroup('memory.max')", str(MEMORY)),
        ("cgroup('memory.swap.max')", "0"),
        ("cgroup('pids.max')", "512"),
        ("(status('CapEff'), status('CapBnd'))", ("0" * 16, "0" * 16)),
        ("status('NoNewPrivs')", "1"),
    ],
)
def test_container_is_locked_down(containers, run, small_wheel, expression, expected):
    result = run(
        f"""
import os

def read_only(path):
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)

def size(path):
    return os.statvfs(path).f_blocks * os.statvfs(path).f_frsize

def cgroup(name):
    return open("/sys/fs/cgroup/" + name).read().strip()

def status(name):
    lines = open("/proc/self/status").read().splitlines()
    return dict(line.split(":", 1) for line in lines)[name].strip()

print({expression})
""",
        package=small_wheel,
    )
    assert (result.status, result.output) == ("absent", f"{expected}\n")


@docker
def test_script_and_package_cannot_be_changed(containers, run):
    result = run(
        """
import pathlib, polars_bio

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
def test_pandas_frames(containers, run):
    """polars-bio 123: the script began like the report, with `import pandas`."""
    result = run(
        """
import pandas as pd
import polars_bio as pb

one = pd.DataFrame({"chrom": ["chr1", "chr1"], "start": [1, 20], "end": [5, 30]})
two = pd.DataFrame({"chrom": ["chr1"], "start": [4], "end": [8]})
for frame in (one, two):
    frame.attrs["coordinate_system_zero_based"] = True
found = pb.overlap(one, two, output_type="pandas.DataFrame")
assert isinstance(found, pd.DataFrame) and len(found) == 1, found
assert (found["start_1"][0], found["start_2"][0]) == (1, 4), found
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
    assert result.output.endswith("\n" + time_limit_line(5))
    # 10,000 numbers are far more than 20,000 bytes, so the start is gone.
    assert int(result.output.splitlines()[1]) > 10_000


@docker
def test_last_line_of_a_failed_run_is_not_from_the_script(containers, run):
    fake = "run.sh: the install step failed with exit code 1"
    result = run(f"import os; os.write(1, b'{fake}' + b'x' * 30_000 + b'{fake}'); os.abort()")
    assert (result.status, result.size) == ("error", MAX_OUTPUT)
    assert result.output.endswith(f"x{fake}\n" + failed_line(134))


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
def test_wheel_file(containers, run, small_wheel):
    result = run("import polars_bio; print(polars_bio.origin)", package=small_wheel)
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
    process = subprocess.Popen(
        [RUN_SH, VERSION, script, "1", out_dir],
        # bash cannot trap a signal that was ignored when it started, as SIGINT
        # is when the tests run in the background of a script.
        preexec_fn=lambda: signal.signal(stop, signal.SIG_DFL),
    )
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


@docker
@pytest.mark.parametrize("phase", ["install", "script"])
def test_group_signal_while_docker_creates_a_container(
    containers, stub_docker, small_wheel, tmp_path, phase
):
    """GNU timeout and others signal run.sh and the Docker client together."""
    started = tmp_path / "started"
    path = stub_docker(
        f"""
if [ "$phase" = {phase} ]; then
  touch "{started}"
fi
exec "{shutil.which("docker")}" "$@"
"""
    )
    script = tmp_path / "script.py"
    script.write_text("import time; time.sleep(600)")
    before = docker_objects()
    for delay in (0, 0.04, 0.06, 0.08, 0.1):
        started.unlink(missing_ok=True)
        process = subprocess.Popen(
            [RUN_SH, small_wheel, script, "1", tmp_path / "out"],
            env=os.environ | {"PATH": path},
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 60
            while not started.exists():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.005)
            time.sleep(delay)
            os.killpg(process.pid, signal.SIGTERM)
            assert process.wait(timeout=90) == 128 + signal.SIGTERM
        finally:
            process.kill()
    time.sleep(2)  # Docker may finish creating a container late
    assert docker_objects() <= before


@docker
@pytest.mark.parametrize("client_is_signalled", [False, True])
def test_container_that_docker_creates_late(
    containers, stub_docker, small_wheel, tmp_path, client_is_signalled
):
    """The worst moment: Docker creates it just after it was told to remove it."""
    started, removed, created = (tmp_path / n for n in ("started", "rm", "created"))
    real = shutil.which("docker")
    path = stub_docker(
        f"""
wait_for() {{
  for _ in $(seq 600); do
    "$@" && return
    sleep 0.05
  done
}}
container_exists() {{
  [ -n "$("{real}" ps -aq --filter "name=$name")" ]
}}
if [ "$phase" = script ]; then
  set -m  # this part stands for the Docker daemon: no signal reaches it
  (wait_for [ -e "{removed}" ]; exec "{real}" "$@") &
  echo "$$" >"{started}.new"
  mv "{started}.new" "{started}"
  wait
elif [ "$1" = rm ] && [ -e "{started}" ] && [ ! -e "{created}" ]; then
  name=$3
  touch "{removed}"
  wait_for container_exists
  touch "{created}"
else
  exec "{real}" "$@"
fi
"""
    )
    script = tmp_path / "script.py"
    script.write_text("import time; time.sleep(600)")
    process = subprocess.Popen(
        [RUN_SH, small_wheel, script, "1", tmp_path / "out"],
        env=os.environ | {"PATH": path},
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not started.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGTERM)
        if client_is_signalled:
            os.kill(int(started.read_text()), signal.SIGKILL)
        assert process.wait(timeout=90) == 128 + signal.SIGTERM
    finally:
        process.kill()
    time.sleep(2)
