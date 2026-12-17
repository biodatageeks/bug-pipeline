"""Tests for repro/build-wheel.sh and scripts/build_wheel.sh.

The test marked `docker` builds the very small package in tests/fixtures/proof/wheel,
which uses a crate of formats and one of functions from .bug-pipeline.
"""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from test_repro import REPRO, RUN_SH, docker

ROOT = REPRO.parent
BUILD_WHEEL_SH = REPRO / "build-wheel.sh"
FIXTURE = Path(__file__).parent / "fixtures" / "proof" / "wheel"
PREFIX = "bug-pipeline-wheel"
SOURCES = "/repro/source/.bug-pipeline"
TREE = f"""datafusion-bio-format-tiny v0.1.0 ({SOURCES}/formats/datafusion/bio-format-tiny)
datafusion-bio-function-tiny v0.1.0 ({SOURCES}/functions/datafusion/bio-function-tiny)
"""


@pytest.fixture
def build(tmp_path):
    def _build(*arguments, **env):
        out = tmp_path / "out"
        temporary = tmp_path / "temporary"
        temporary.mkdir(exist_ok=True)
        subprocess.run(
            [BUILD_WHEEL_SH, *map(str, arguments), out],
            env=os.environ | {"TMPDIR": str(temporary)} | env, check=True, timeout=900,
        )  # fmt: skip
        assert list(temporary.iterdir()) == []
        wheels = [path.name for path in out.glob("*.whl")]
        return (out / "status").read_text().strip(), (out / "output.txt").read_text(), wheels

    return _build


@pytest.fixture
def stub_docker(tmp_path):
    """The body is bash. $step is the name of the container for `docker run`, and $wheels
    the folder for the wheel in the copy step."""

    def _stub(body):
        folder = tmp_path / "bin"
        folder.mkdir(exist_ok=True)
        (folder / "docker").write_text(
            f"""#!/bin/bash
step= wheels=
if [ "$1" = run ]; then
  for word; do
    case $word in
      {PREFIX}.*-*) step=${{word##*-}} ;;
      type=bind,*dst=/repro/wheels) wheels=${{word#*src=}} wheels=${{wheels%%,*}} ;;
    esac
  done
  echo "$step" >>"{tmp_path}/steps"
  printf '%s\\n' "$@" >"{tmp_path}/$step.arguments"
fi
{body}
"""
        )
        (folder / "docker").chmod(0o755)
        return f"{folder}{os.pathsep}{os.environ['PATH']}"

    (tmp_path / "tree").write_text(TREE)
    return _stub


GOOD = """
case $step in
  tree) cat "{tmp}/tree" ;;
  build) echo "built it" ;;
  copy) echo wheel >"$wheels/polars_bio-9.9.9-cp311-abi3-manylinux_2_41_x86_64.whl" ;;
esac
"""


def test_steps_of_a_build(build, stub_docker, tmp_path):
    path = stub_docker(GOOD.format(tmp=tmp_path))
    status, output, wheels = build(FIXTURE, "patched", "patched", PATH=path)
    assert (status, output) == ("built", "built it\n")
    assert wheels == ["polars_bio-9.9.9-cp311-abi3-manylinux_2_41_x86_64.whl"]
    assert (tmp_path / "steps").read_text().split() == ["fetch", "tree", "build", "copy"]
    arguments = {
        step: (tmp_path / f"{step}.arguments").read_text().splitlines()
        for step in ("fetch", "tree", "build", "copy")
    }
    assert "--network" not in arguments["fetch"]
    for step in ("tree", "build", "copy"):
        words = arguments[step]
        assert words[words.index("--network") + 1] == "none"
    # The folder of this machine is there only when nothing of the build runs.
    binds = {s for s, words in arguments.items() if any("type=bind" in w for w in words)}
    assert binds == {"fetch", "copy"}


@pytest.mark.parametrize("formats,functions", [("patched", "a" * 40), ("v1.17.1", "patched")])
def test_build_that_would_use_other_sources(build, stub_docker, tmp_path, formats, functions):
    path = stub_docker(GOOD.format(tmp=tmp_path))
    status, output, wheels = build(FIXTURE, formats, functions, PATH=path)
    assert (status, wheels) == ("error", [])
    assert output.endswith("the build would not use the sources it has to use\n")
    assert (tmp_path / "steps").read_text().split() == ["fetch", "tree"]


@pytest.mark.parametrize("step", ["fetch", "tree", "build", "copy"])
def test_step_that_fails(build, stub_docker, tmp_path, step):
    path = stub_docker(
        f'if [ "$step" = {step} ]; then echo why; exit 3; fi' + GOOD.format(tmp=tmp_path)
    )
    status, output, wheels = build(FIXTURE, "patched", "patched", PATH=path)
    assert (status, wheels) == ("error", [])
    assert output == f"why\nbuild-wheel.sh: the {step} step failed with exit code 3\n"


@pytest.mark.parametrize(
    "command",
    [
        "true",
        'touch "$wheels/polars_bio-1-a.whl" "$wheels/polars_bio-2-a.whl"',
        'touch "$wheels/other-1-a.whl"',
        'ln -s /etc/passwd "$wheels/polars_bio-1-a.whl"',
        'mkdir "$wheels/polars_bio-1-a.whl"',
    ],
)
def test_anything_but_one_wheel(build, stub_docker, tmp_path, command):
    path = stub_docker(f'case $step in tree) cat "{tmp_path}/tree" ;; copy) {command} ;; esac')
    status, output, wheels = build(FIXTURE, "patched", "patched", PATH=path)
    assert (status, wheels) == ("error", [])
    assert "exactly one wheel" in output


def test_all_steps_share_one_time_limit(build, stub_docker, tmp_path):
    """`docker rm` ends the build, as it does with a real container."""
    path = stub_docker(
        f"""
case $step in
  fetch) sleep 3 ;;
  tree) cat "{tmp_path}/tree" ;;
  build)
    touch "{tmp_path}/started"
    until [ -e "{tmp_path}/removed" ]; do sleep 0.1; done ;;
esac
if [ "$1" = rm ] && [ -e "{tmp_path}/started" ]; then touch "{tmp_path}/removed"; fi
"""
    )
    start = time.monotonic()
    status, output, _ = build(
        FIXTURE, "patched", "patched", PATH=path, REPRO_BUILD_TIMEOUT_SECONDS="5"
    )
    assert status == "error" and time.monotonic() - start < 8
    assert output.endswith("the build step stopped at the time limit of 5 seconds for all steps\n")


def test_the_images_have_the_same_python():
    """The wheel is built for the Python and the libraries of the image that runs it."""
    (run,) = re.findall(r"^FROM (\S+)$", (REPRO / "Dockerfile").read_text(), re.M)
    (build,) = re.findall(r"^FROM (\S+) AS python$", (REPRO / "wheel/Dockerfile").read_text(), re.M)
    assert build == run


@docker
def test_build_with_patched_sources(build, tmp_path):
    for tag, folder in (
        ("bug-pipeline-repro-rust", "rust"),
        ("bug-pipeline-repro-wheel", "wheel"),
        ("bug-pipeline-repro", "."),
    ):
        subprocess.run(["docker", "build", "-q", "-t", tag, REPRO / folder], check=True)
    status, output, wheels = build(FIXTURE, "patched", "patched")
    assert status == "built", output
    (wheel,) = wheels
    script = tmp_path / "script.py"
    # 10 needs the sources of both repos: the released ones have no such crates.
    script.write_text("import polars_bio\nassert polars_bio.length(1, 10) == 10")
    subprocess.run([RUN_SH, tmp_path / "out" / wheel, script, "1", tmp_path / "run"], check=True)
    output = (tmp_path / "run/output.txt").read_text()
    assert (tmp_path / "run/status").read_text() == "absent\n", output


# scripts/build_wheel.sh


@pytest.fixture
def bench(tmp_path):
    """A copy of the pipeline with fake scripts in repro/ and a fake Docker."""
    pipeline = tmp_path / "bug-pipeline"
    shutil.copytree(ROOT / "scripts", pipeline / "scripts")
    (pipeline / "repro").mkdir()
    fakes = {
        pipeline / "repro/build-wheel.sh": 'echo "$*" >>"$CALLS"; mkdir -p "$4"; '
        'echo "${BUILT:-built}" >"$4/status"; echo "::error::x" >"$4/output.txt"; '
        'touch "$4/polars_bio-1-new.whl"',
        pipeline / "repro/run.sh": 'echo "$(basename "$1") $(basename "$2")" >>"$CALLS"; '
        'mkdir -p "$4"; echo "${SMOKE:-absent}" >"$4/status"; echo smoke >"$4/output.txt"',
        tmp_path / "bin/docker": "true",
    }
    for file, body in fakes.items():
        file.parent.mkdir(exist_ok=True)
        file.write_text(f"#!/bin/bash\n{body}\n")
        file.chmod(0o755)

    def _run(commits, **env):
        (tmp_path / "sources").mkdir(exist_ok=True)
        (tmp_path / "sources/commits.json").write_text(json.dumps(commits))
        done = subprocess.run(
            [pipeline / "scripts/build_wheel.sh", "sources", "out/start", "wheels"],
            cwd=tmp_path, capture_output=True, text=True,
            env=os.environ | {
                "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "CALLS": str(tmp_path / "calls"),
            } | env,
        )  # fmt: skip
        calls = tmp_path / "calls"
        found = sorted(path.name for path in (tmp_path / "out/start").glob("*"))
        return done, calls.read_text().splitlines() if calls.exists() else [], found

    return _run


COMMITS = {"polars_bio": "a" * 40, "formats": "b" * 40, "functions": "c" * 40}


def test_wheel_of_the_same_commits_is_taken(bench, tmp_path):
    for name, commits in (("master", COMMITS | {"formats": "v1"}), ("upstream", COMMITS)):
        folder = tmp_path / "wheels" / name
        folder.mkdir(parents=True)
        (folder / "commits.json").write_text(json.dumps(commits, indent=3, sort_keys=True))
        (folder / f"polars_bio-1-{name}.whl").touch()
    done, calls, found = bench(COMMITS)
    assert done.returncode == 0 and calls == []
    assert found == ["commits.json", "polars_bio-1-upstream.whl", "source"]
    assert (tmp_path / "out/start/source").read_text() == "wheels.yml\n"

    # The same commits with a patch are something else.
    shutil.rmtree(tmp_path / "out")
    done, calls, found = bench(COMMITS | {"patched": ["formats", "polars-bio"]})
    assert done.returncode == 0, done.stderr
    assert found == ["commits.json", "polars_bio-1-new.whl", "source"]
    assert calls[0].startswith(f"sources/polars-bio patched {'c' * 40} ")
    assert calls[1] == "polars_bio-1-new.whl smoke_wheel.py"


def test_wheel_is_built_if_there_is_none(bench, tmp_path):
    done, calls, found = bench(COMMITS)
    assert done.returncode == 0, done.stderr
    assert calls[0].startswith(f"sources/polars-bio {'b' * 40} {'c' * 40} ")
    assert found == ["commits.json", "polars_bio-1-new.whl", "source"]
    assert (tmp_path / "out/start/source").read_text() == "build-wheel.sh\n"
    # A line that GitHub would take as a command
    assert "::error::" not in done.stdout + done.stderr
    assert (tmp_path / "out/start.txt").read_text() == "::error::x\n"


@pytest.mark.parametrize("env", [{"BUILT": "error"}, {"SMOKE": "error"}, {"SMOKE": "present"}])
def test_no_wheel_is_an_error(bench, env):
    done, _, found = bench(COMMITS, **env)
    assert done.returncode == 1 and done.stderr and found == []
