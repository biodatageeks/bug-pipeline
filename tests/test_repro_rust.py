"""Tests for repro/run-rust.sh.

Tests marked `docker` run real containers on a very small workspace. The others
either stop before Docker is used or replace it with a stub.

run-rust.sh shares the handling of containers, time limits and clean-up with
run.sh, see repro/common.sh; more of that is tested in test_repro.py.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from bugpipe.verdict import InvalidAnswer, Run, parse_judge
from test_repro import (
    MAX_OUTPUT,
    MEMORY,
    REPRO,
    Result,
    docker,
    docker_objects,
    read_status,
)

RUN_RUST_SH = REPRO / "run-rust.sh"
IMAGE = "bug-pipeline-repro-rust"
CRATE = "bio-function-tiny"
STEPS = ("fetch", "crate", "compile", "script")
# How a program exits with the number that the crate returns.
USES_CRATE = "fn main() { std::process::exit(bio_function_tiny::forty_two()) }"


DEFAULT_FEATURES = (
    "run-rust.sh: the crate does not build with all its features, so only its "
    "default features are used\n"
)
LOCKFILE_CHANGED = (
    "run-rust.sh: Cargo.lock was out of date and changed in the fetch step\n"
)


def step_line(step: str, what: str) -> str:
    return f"run-rust.sh: the {step} step {what}\n"


def failed_line(exit_code: int) -> str:
    return f"run-rust.sh: the program failed with exit code {exit_code}\n"


@pytest.fixture
def checkout(tmp_path) -> Path:
    """A git checkout that looks like formats or functions, but very small."""
    root = tmp_path / "checkout"
    crate = root / "datafusion" / CRATE
    (crate / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text(
        f'[workspace]\nresolver = "2"\nmembers = ["datafusion/{CRATE}"]\n'
    )
    (crate / "Cargo.toml").write_text(
        f'[package]\nname = "{CRATE}"\nversion = "0.1.0"\nedition = "2021"\n'
    )
    (crate / "src" / "lib.rs").write_text("pub fn forty_two() -> i32 { 42 }\n")
    # actions/checkout can leave a token here.
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("git-marker\n")
    return root


def contents(folder: Path) -> dict[str, object]:
    return {
        str(path.relative_to(folder)): (path.lstat().st_mode, path.read_bytes())
        if path.is_file()
        else path.lstat().st_mode
        for path in sorted(folder.rglob("*"))
    }


@pytest.fixture
def run(tmp_path, checkout):
    """Run run-rust.sh on a program and read what it wrote."""

    def _run(program, *, crate=CRATE, repeat=1, run_sh=RUN_RUST_SH, **env) -> Result:
        script = tmp_path / "script.rs"
        script.write_text(program)
        script.chmod(0o600)  # the container user is not the owner
        temporary = tmp_path / "temporary"
        temporary.mkdir(exist_ok=True)
        out_dir = tmp_path / "out"
        before = contents(checkout)
        start = time.monotonic()
        subprocess.run(
            [run_sh, checkout, crate, script, str(repeat), out_dir],
            env=os.environ | {"TMPDIR": str(temporary)} | env,
            check=True,
            timeout=600,
        )
        seconds = time.monotonic() - start
        assert contents(checkout) == before
        assert list(temporary.iterdir()) == []
        output = (out_dir / "output.txt").read_bytes()
        return Result(
            read_status(out_dir),
            output.decode(errors="replace"),
            len(output),
            seconds,
        )

    return _run


# Arguments: refused before Docker is used


@pytest.fixture
def no_docker(tmp_path, monkeypatch):
    """Fails the test if Docker is used."""
    bin_dir = tmp_path / "no-docker"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(f'#!/bin/sh\ntouch "{tmp_path}/docker-was-used"\n')
    (bin_dir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield
    assert not (tmp_path / "docker-was-used").exists()


@pytest.mark.parametrize(
    "crate",
    [
        "",
        ".",
        "..",
        "../datafusion/bio-function-tiny",
        "bio-function-tiny/",
        "Bio-function-tiny",
        "bio_function_tiny",
        "--help",
        "bio-function-tiny\n",
        "a" * 61,
    ],
)
def test_invalid_crate_gives_error(no_docker, run, crate):
    result = run("", crate=crate)
    assert result.status == "error"
    assert "crate" in result.output


@pytest.mark.parametrize("crate", ["bio-function-missing", "bio-function-no-manifest"])
def test_crate_that_this_version_does_not_have(no_docker, run, checkout, crate):
    (checkout / "datafusion" / "bio-function-no-manifest").mkdir()
    result = run("", crate=crate)
    assert result.status == "unavailable"
    assert result.output == (
        f"run-rust.sh: there is no crate in the folder datafusion/{crate} of this version\n"
    )


@pytest.mark.parametrize("repeat", ["0", "51", "two", "a[$(touch injected)]"])
def test_invalid_repeat_gives_error(no_docker, run, repeat):
    result = run("", repeat=repeat)
    assert result.status == "error"
    assert "repeat" in result.output


@pytest.mark.parametrize(
    "name,value",
    [
        ("REPRO_TIMEOUT_SECONDS", "soon"),
        ("REPRO_COMPILE_TIMEOUT_SECONDS", "0"),
        ("REPRO_COMPILE_TIMEOUT_SECONDS", "a[$(touch injected)]"),
        ("REPRO_MEMORY", "12g --privileged"),
    ],
)
def test_invalid_settings_give_error(no_docker, run, name, value):
    result = run("", **{name: value})
    assert result.status == "error"
    assert name in result.output


@pytest.mark.parametrize("missing", ["checkout", "script"])
def test_missing_files_give_error(no_docker, checkout, tmp_path, missing):
    script = tmp_path / "script.rs"
    script.write_text("")
    paths = {"checkout": checkout, "script": script} | {missing: tmp_path / "missing"}
    out_dir = tmp_path / "out"
    subprocess.run(
        [RUN_RUST_SH, paths["checkout"], CRATE, paths["script"], "1", out_dir],
        check=True,
    )
    assert read_status(out_dir) == "error"
    assert missing in (out_dir / "output.txt").read_text()


def test_call_that_cannot_write_a_status(no_docker, checkout, tmp_path):
    script = tmp_path / "script.rs"
    script.write_text("")
    blocker = tmp_path / "file"
    blocker.write_text("")
    call = [RUN_RUST_SH, checkout, CRATE, script, "1"]
    for arguments in (call, [*call, blocker / "out"]):
        done = subprocess.run(arguments, capture_output=True, text=True)
        assert done.returncode != 0
        assert done.stderr


@pytest.mark.parametrize(
    "link,target",
    [
        (f"datafusion/{CRATE}/examples", "{outside}"),
        (f"datafusion/{CRATE}/examples", "../../../outside"),
        (f"datafusion/{CRATE}/examples", "../../../checkout/datafusion"),
        (f"datafusion/{CRATE}/data", "../../../outside/file"),
        (f"datafusion/{CRATE}/data", "../../../outside/missing"),
        ("data", "{checkout}/datafusion"),
        ("data", ".."),
        ("data", "datafusion/../.."),
        ("a name with\na line break", "../outside"),
    ],
)
def test_link_out_of_the_checkout_gives_error(
    no_docker, run, checkout, tmp_path, link, target
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("")
    (checkout / link).symlink_to(target.format(outside=outside, checkout=checkout))
    result = run("")
    assert result.status == "error"
    assert "symbolic link" in result.output.splitlines()[-1]
    assert [path.name for path in outside.iterdir()] == ["file"]


# A stub in place of Docker


@pytest.fixture
def stub_docker(tmp_path):
    """Put a `docker` command in front of the real one; returns the new PATH.

    The body is bash. $step is "fetch", "crate", "crate-default", "compile" or
    "script" for `docker run`, and otherwise empty.
    """

    def _stub(body: str) -> str:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text(
            """#!/bin/bash
step=
if [ "$1" = run ]; then
  case "$*" in
    *"-fetch "*) step=fetch ;;
    *"-crate "*) step=crate ;;
    *"-crate-default "*) step=crate-default ;;
    *"-compile "*) step=compile ;;
    *"-script-"*) step=script ;;
  esac
fi
"""
            + body
        )
        stub.chmod(0o755)
        return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    return _stub


def test_steps_and_their_mounts(run, checkout, stub_docker, tmp_path):
    (checkout / "inside").symlink_to(f"datafusion/{CRATE}/src")
    path = stub_docker(
        f"""
if [ -n "$step" ]; then
  printf '%s\\n' "$@" >"{tmp_path}/$step.$(ls "{tmp_path}" | grep -c '^script\\.[0-9]')"
fi
if [ "$step" = fetch ]; then
  for argument; do
    case $argument in
      type=bind,*)
        folder=${{argument#*src=}}
        cp -RP "${{folder%%,*}}" "{tmp_path}/seen" ;;
    esac
  done
fi
"""
    )
    assert run("// program-marker", repeat=2, PATH=path).status == "absent"

    calls = {
        name: (tmp_path / name).read_text().splitlines()
        for name in ("fetch.0", "crate.0", "compile.0", "script.0", "script.1")
    }
    options, mounts = {}, {}
    for name, arguments in calls.items():
        rest = arguments[: arguments.index(IMAGE)]
        mounts[name] = [
            re.sub(r"src=[^,]*(-source|-cargo|-target|/[^/,]+),", r"src=\1,", value)
            for option, value in zip(rest, rest[1:])
            if option == "--mount"
        ]
        options[name] = [
            argument
            for option, argument in zip(["", *rest], rest)
            if not {"--mount", "--name"} & {option, argument}
        ]
    program = f"/repro/source/datafusion/{CRATE}/examples/bug_pipeline_repro.rs"
    run_mounts = [
        "type=volume,src=-source,dst=/repro/source,readonly",
        "type=volume,src=-target,dst=/repro/target,readonly",
    ]
    build_mounts = [
        "type=volume,src=-source,dst=/repro/source,readonly",
        "type=volume,src=-cargo,dst=/repro/cargo,readonly",
        "type=volume,src=-target,dst=/repro/target",
    ]
    assert mounts == {
        "fetch.0": [
            "type=bind,src=/source,dst=/repro/checkout,readonly",
            "type=volume,src=-source,dst=/repro/source",
            "type=volume,src=-cargo,dst=/repro/cargo",
        ],
        "crate.0": build_mounts,
        "compile.0": [
            *build_mounts,
            f"type=bind,src=/script.rs,dst={program},readonly",
        ],
        "script.0": run_mounts,
        "script.1": run_mounts,
    }
    assert not (tmp_path / "crate-default.0").exists()
    # The same isolation for every step, and more for the compiler.
    isolation = (
        "run --rm --init --pull never --log-driver none --cap-drop ALL "
        "--security-opt no-new-privileges --read-only --tmpfs /tmp:size=4g "
        "--memory 12g --memory-swap 12g --pids-limit 512"
    ).split()
    for kind in ("HTTP", "HTTPS", "FTP", "NO", "ALL"):
        isolation += ["--env", f"{kind}_PROXY="]
    for kind in ("http", "https", "ftp", "no", "all"):
        isolation += ["--env", f"{kind}_proxy="]
    build = [*isolation, "--network", "none", "--ulimit", f"fsize={2**30}"]
    assert options == {
        "fetch.0": isolation,
        "crate.0": build,
        "compile.0": build,
        "script.0": isolation,
        "script.1": isolation,
    }

    # What the first step gets of the checkout.
    seen = tmp_path / "seen"
    assert not (seen / ".git").exists()
    assert (seen / "inside").is_symlink()
    example = seen / "datafusion" / CRATE / "examples" / "bug_pipeline_repro.rs"
    assert example.read_text() == ""


@pytest.mark.parametrize("step", ["fetch", "compile"])
@pytest.mark.parametrize("code", [1, 42, 125])
def test_step_that_fails(run, stub_docker, tmp_path, step, code):
    path = stub_docker(
        f"""
echo "$step" >>"{tmp_path}/steps"
if [ "$step" = {step} ]; then
  printf 'the reason'
  exit {code}
fi
"""
    )
    result = run("", PATH=path)
    assert result.status == "error"
    assert result.output == "the reason\n" + step_line(
        step, f"failed with exit code {code}"
    )
    # A program that does not compile costs no second build of the crate.
    steps = (tmp_path / "steps").read_text().split()
    assert steps == list(STEPS[: STEPS.index(step) + 1])


@pytest.mark.parametrize("ending", ["{fake}", "{fake}\\n", "{fake}\\r", "{fake}\\n\\n", ""])
@pytest.mark.parametrize("code,accepted", [(1, False), (101, False), (3, True)])
def test_a_script_cannot_fake_how_it_ended(run, stub_docker, ending, code, accepted):
    """`feature_new` after an error depends on the last line, which must be ours."""
    text = ending.format(fake=failed_line(3).rstrip())
    path = stub_docker(f'if [ "$step" = script ]; then printf "{text}"; exit {code}; fi')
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


@pytest.mark.parametrize("default_features_work", [True, False])
def test_crate_that_fails_with_all_features(
    run, stub_docker, tmp_path, default_features_work
):
    path = stub_docker(
        f"""
if [ -n "$step" ]; then
  features=
  case "$*" in *--all-features*) features=" all" ;; esac
  echo "$step$features" >>"{tmp_path}/steps"
fi
echo "output of $step"
case $step in
  crate) exit 101 ;;
  crate-default) exit {0 if default_features_work else 101} ;;
esac
"""
    )
    result = run("", PATH=path)
    steps = (tmp_path / "steps").read_text().splitlines()
    if default_features_work:
        assert steps == ["fetch", "crate all", "crate-default", "compile", "script"]
        assert result.status == "absent"
        assert result.output == "output of script\n" + DEFAULT_FEATURES
    else:
        assert steps == ["fetch", "crate all", "crate-default"]
        assert result.status == "error"
        assert result.output == (
            "output of crate-default\n"
            + DEFAULT_FEATURES
            + step_line("crate", "failed with exit code 101")
        )


def test_builds_share_one_time_limit(run, stub_docker, tmp_path):
    path = stub_docker(
        f"""
case $step in
  crate) sleep 2; exit 101 ;;
  crate-default) sleep 2 ;;
  compile)
    touch "{tmp_path}/started"
    until [ -e "{tmp_path}/removed" ]; do sleep 0.1; done
    exit 137 ;;
esac
if [ "$1" = rm ] && [ -e "{tmp_path}/started" ]; then
  touch "{tmp_path}/removed"
fi
"""
    )
    result = run("", PATH=path, REPRO_COMPILE_TIMEOUT_SECONDS="6")
    assert result.status == "error"
    assert result.output == DEFAULT_FEATURES + step_line(
        "compile", "stopped at the time limit of 6 seconds"
    )
    assert result.seconds < 10


def with_constants(tmp_path: Path, **constants: int) -> Path:
    """A copy of run-rust.sh with other values for its constants."""
    text = RUN_RUST_SH.read_text()
    for name, value in constants.items():
        text, count = re.subn(
            rf"^readonly {name}=\d+$", f"readonly {name}={value}", text, flags=re.M
        )
        assert count == 1, name
    copy = tmp_path / "run-rust.sh"
    copy.write_text(text)
    copy.chmod(0o755)
    return copy


@pytest.mark.parametrize("step", ["fetch", "crate", "compile"])
def test_time_limit_of_a_step(run, stub_docker, tmp_path, step):
    # `docker rm` ends the step, as it does with a real container.
    path = stub_docker(
        f"""
if [ "$step" = {step} ]; then
  touch "{tmp_path}/started"
  echo "so far"
  until [ -e "{tmp_path}/removed" ]; do sleep 0.1; done
  exit 137
elif [ "$1" = rm ] && [ -e "{tmp_path}/started" ]; then
  touch "{tmp_path}/removed"
fi
"""
    )
    run_sh = with_constants(tmp_path, FETCH_TIMEOUT_SECONDS=1)
    result = run("", run_sh=run_sh, PATH=path, REPRO_COMPILE_TIMEOUT_SECONDS="1")
    assert result.status == "error"
    assert result.output == "so far\n" + step_line(
        step, "stopped at the time limit of 1 seconds"
    )


@pytest.mark.parametrize(
    "exit_codes,status", [([0, 0], "absent"), ([1, 42], "present"), ([0, 101], "error")]
)
def test_run_that_decides(run, stub_docker, tmp_path, exit_codes, status):
    (tmp_path / "codes").write_text("".join(f"{code}\n" for code in exit_codes))
    path = stub_docker(
        f"""
if [ "$step" = script ]; then
  echo x >>"{tmp_path}/runs"
  number=$(($(wc -l <"{tmp_path}/runs")))
  echo "run $number"
  exit "$(sed -n "${{number}}p" "{tmp_path}/codes")"
fi
echo "$step"
"""
    )
    result = run("", repeat=2, PATH=path)
    expected = "run 2\n" + (failed_line(101) if status == "error" else "")
    assert (result.status, result.output) == (status, expected)


# Real containers


@pytest.fixture(scope="session")
def image():
    subprocess.run(
        ["docker", "build", "-q", "-t", IMAGE, REPRO / "rust"], check=True
    )


@pytest.fixture
def containers(image):
    """Needs the image, and fails the test if anything is left in Docker."""
    before = docker_objects()
    yield
    # Leave out those of run.sh, which may be in use on the same machine.
    left = docker_objects() - before
    assert {name for name in left if name.startswith(IMAGE)} == set()


@docker
@pytest.mark.parametrize(
    "program,status,output",
    [
        (USES_CRATE, "present", ""),
        ('fn main() { println!("fine") }', "absent", "fine\n"),
        ('fn main() { panic!("broken") }', "error", "broken"),
        ("fn main() { std::process::abort() }", "error", ""),
        ("fn main() { not_a_crate::run() }", "error", "unresolved module"),
    ],
)
def test_status(containers, run, program, status, output):
    result = run(program)
    assert result.status == status, result.output
    assert output in result.output
    if "not_a_crate" in program:
        last = step_line("compile", "failed with exit code 101")
    elif status == "error":
        last = failed_line(134 if "abort" in program else 101)
    else:
        last = output
    assert result.output.endswith(last)
    assert DEFAULT_FEATURES not in result.output


@docker
def test_last_line_of_a_failed_run_is_not_from_the_program(containers, run):
    fake = step_line("fetch", "failed with exit code 1")
    result = run(f"fn main() {{ print!({json.dumps(fake)}); std::process::exit(1) }}")
    assert (result.status, result.output) == ("error", fake + failed_line(1))


@docker
def test_time_limit_covers_the_runs_only(containers, run):
    program = 'fn main() { println!("started"); loop {} }'
    result = run(program, repeat=2, REPRO_TIMEOUT_SECONDS="1")
    assert result.status == "error"
    line = "run-rust.sh: stopped at the time limit of 1 seconds\n"
    assert result.output == "started\n" + line


# Prints one fact per line, as "name=value".
PROBE = """#!/bin/sh
status() { sed -n "s/^$1:[[:space:]]*//p" /proc/self/status; }
mounted() {
  awk -v path="$1" '$5 == path { mode = substr($6, 1, 2) }
                    END { print mode ? mode : "absent" }' /proc/self/mountinfo
}
exec 2>&1
echo
echo "user=$(id -u):$(id -g)"
echo "CapEff=$(status CapEff)"
echo "CapBnd=$(status CapBnd)"
echo "NoNewPrivs=$(status NoNewPrivs)"
echo "memory.max=$(cat /sys/fs/cgroup/memory.max)"
echo "memory.swap.max=$(cat /sys/fs/cgroup/memory.swap.max)"
echo "pids.max=$(cat /sys/fs/cgroup/pids.max)"
echo "tmp=$(($(stat -f -c '%b * %S' /tmp)))"
for path in / /repro/checkout /repro/source /repro/cargo /repro/target; do
  echo "$path=$(mounted "$path")"
done
echo "network=$(awk 'NR > 1' /proc/net/route | grep -q . && echo yes || echo no)"
echo "fsize=$(sed -n 's/^Max file size  *\\([^ ]*\\) .*/\\1/p' /proc/self/limits)"
echo "docker.sock=$(test -e /var/run/docker.sock && echo yes || echo no)"
echo "secrets=$(env | grep -c secret-marker)"
echo "git=$(grep -rl 'git-marke[r]' /repro | wc -l)"
echo "program=$(grep -rl --include='*.rs' 'program-marke[r]' /repro | wc -l)"
"""

LOCKED_DOWN = {
    "user": "65534:65534",
    "CapEff": "0" * 16,
    "CapBnd": "0" * 16,
    "NoNewPrivs": "1",
    "memory.max": str(MEMORY),
    "memory.swap.max": "0",
    "pids.max": "512",
    "tmp": str(4 * 2**30),
    "/": "ro",
    "docker.sock": "no",
    "secrets": "0",
    "git": "0",
}


@docker
@pytest.mark.parametrize(
    "step,expected",
    [
        (
            "fetch",
            {
                "/repro/checkout": "ro",
                "/repro/source": "rw",
                "/repro/cargo": "rw",
                "/repro/target": "absent",
                "network": "yes",
                "fsize": "unlimited",
                "program": "0",
            },
        ),
        (
            "crate",
            {
                "/repro/checkout": "absent",
                "/repro/source": "ro",
                "/repro/cargo": "ro",
                "/repro/target": "rw",
                "network": "no",
                "fsize": str(2**30),
                "program": "0",
            },
        ),
        (
            "compile",
            {
                "/repro/checkout": "absent",
                "/repro/source": "ro",
                "/repro/cargo": "ro",
                "/repro/target": "rw",
                "network": "no",
                "fsize": str(2**30),
                "program": "1",
            },
        ),
        (
            "script",
            {
                "/repro/checkout": "absent",
                "/repro/source": "ro",
                "/repro/cargo": "absent",
                "/repro/target": "ro",
                "network": "yes",
                "fsize": "unlimited",
                "program": "0",
            },
        ),
    ],
)
def test_containers_are_locked_down(
    containers, run, checkout, monkeypatch, step, expected
):
    monkeypatch.setenv("GITHUB_TOKEN", "secret-marker")
    crate = checkout / "datafusion" / CRATE
    (checkout / "probe.sh").write_text(PROBE)
    (checkout / "probe.sh").chmod(0o755)
    start_probe = 'std::process::Command::new("/repro/source/probe.sh")'
    program = "// program-marker\nfn main() {}"
    if step == "fetch":
        # Cargo asks the compiler about the target, and shows why it failed.
        (checkout / "probe.sh").write_text(PROBE + "exit 1\n")
        (checkout / ".cargo").mkdir()
        (checkout / ".cargo" / "config.toml").write_text(
            '[build]\nrustc = "/repro/source/probe.sh"\n'
        )
    elif step == "crate":
        (crate / "build.rs").write_text(
            f"fn main() {{ {start_probe}.status().unwrap(); panic!() }}"
        )
    elif step == "compile":
        # Cargo starts this in place of the compiler for the program only.
        (checkout / "probe.sh").write_text(
            """#!/bin/sh
case "$*" in
  *"--crate-name bug_pipeline_repro "*) ;;
  *) exec "$@" ;;
esac
"""
            + PROBE
            + "exit 1\n"
        )
        (checkout / ".cargo").mkdir()
        (checkout / ".cargo" / "config.toml").write_text(
            '[build]\nrustc-wrapper = "/repro/source/probe.sh"\n'
        )
    else:
        program = f"// program-marker\nfn main() {{ {start_probe}.status().unwrap(); }}"
    result = run(program)
    assert result.status == ("absent" if step == "script" else "error"), result.output
    facts = dict(re.findall(r"^ *([\w./]+)=(.*)$", result.output, flags=re.M))
    assert facts == LOCKED_DOWN | expected, result.output


@docker
def test_dependencies_are_fetched_before_the_program_is_there(
    containers, run, checkout
):
    with (checkout / "datafusion" / CRATE / "Cargo.toml").open("a") as manifest:
        manifest.write('\n[dev-dependencies]\nitoa = "1"')
    program = """
fn main() {
    assert_eq!(itoa::Buffer::new().format(7), "7");
    let lock = concat!(env!("CARGO_MANIFEST_DIR"), "/../../Cargo.lock");
    assert!(std::fs::read_to_string(lock).unwrap().contains("itoa"));
}
"""
    result = run(program)
    assert result.status == "absent", result.output


@docker
def test_committed_lockfile_is_kept(containers, run, checkout):
    with (checkout / "datafusion" / CRATE / "Cargo.toml").open("a") as manifest:
        manifest.write('\n[dependencies]\nitoa = "1"\n')
    (checkout / "Cargo.lock").write_text(
        f"""# This file is automatically @generated by Cargo.
# It is not intended for manual editing.
version = 4

[[package]]
name = "{CRATE}"
version = "0.1.0"
dependencies = [
 "itoa",
]

[[package]]
name = "itoa"
version = "1.0.10"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "b1a46d1a171d865aa5f83f92695765caa047a9b4cbae2cbf37dbd613a793fd4c"
"""
    )
    result = run(
        'fn main() { print!("{}", include_str!("../../../Cargo.lock")) }'
    )
    assert result.status == "absent", result.output
    assert result.output == (checkout / "Cargo.lock").read_text()


@docker
def test_toolchain_of_the_checkout(containers, run, checkout):
    """One that the image does not have: step 1 downloads it, not a later one."""
    (checkout / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.93.0"\n')
    program = """
fn main() {
    let program = std::fs::read(std::env::current_exe().unwrap()).unwrap();
    assert!(program.windows(20).any(|part| part == b"rustc version 1.93.0"));
}
"""
    result = run(program)
    assert result.status == "absent", result.output


@pytest.fixture
def old_lockfile(checkout):
    """The crate has a dependency that is not in the lockfile."""
    with (checkout / "datafusion" / CRATE / "Cargo.toml").open("a") as manifest:
        manifest.write('\n[dependencies]\nitoa = "1"\n')
    (checkout / "Cargo.lock").write_text(
        f"""# This file is automatically @generated by Cargo.
# It is not intended for manual editing.
version = 4

[[package]]
name = "{CRATE}"
version = "0.1.0"
"""
    )


@docker
def test_lockfile_that_is_out_of_date(containers, run, old_lockfile):
    result = run('fn main() { println!("{}", itoa::Buffer::new().format(7)) }')
    assert (result.status, result.output) == ("absent", "7\n" + LOCKFILE_CHANGED)
    result = run("fn main() { missing() }")
    assert result.status == "error"
    assert result.output.endswith(
        LOCKFILE_CHANGED + step_line("compile", "failed with exit code 101")
    )


@docker
def test_changed_lockfile_when_stderr_is_late(
    containers, run, old_lockfile, stub_docker
):
    """Docker does not keep the order between the two streams of a container."""
    path = stub_docker(
        f"""
if [ "$step" = fetch ]; then
  exec 2> >(text=$(cat); sleep 1; printf '%s' "$text" >&2)
fi
exec "{shutil.which("docker")}" "$@"
"""
    )
    result = run("fn main() {}", PATH=path)
    assert (result.status, result.output) == ("absent", LOCKFILE_CHANGED)


@docker
def test_all_features_of_the_crate(containers, run, checkout):
    crate = checkout / "datafusion" / CRATE
    with (crate / "Cargo.toml").open("a") as manifest:
        manifest.write(
            '\n[features]\nextra = ["dep:itoa"]\n'
            '[dependencies]\nitoa = { version = "1", optional = true }\n'
        )
    with (crate / "src" / "lib.rs").open("a") as library:
        library.write(
            '#[cfg(feature = "extra")]\n'
            "pub fn extra() -> String { itoa::Buffer::new().format(7).into() }\n"
        )
    result = run('fn main() { println!("{}", bio_function_tiny::extra()) }')
    assert (result.status, result.output) == ("absent", "7\n")


@docker
def test_crate_that_does_not_build_with_all_features(containers, run, checkout):
    crate = checkout / "datafusion" / CRATE
    with (crate / "Cargo.toml").open("a") as manifest:
        manifest.write("\n[features]\nbroken = []\n")
    with (crate / "src" / "lib.rs").open("a") as library:
        library.write('#[cfg(feature = "broken")]\ncompile_error!("broken");\n')
    result = run(USES_CRATE)
    assert (result.status, result.output) == ("present", DEFAULT_FEATURES)


@docker
@pytest.mark.parametrize("library", ["bio_function_tiny", "another_name"])
def test_feature_that_needs_a_missing_system_library(
    containers, run, checkout, library
):
    """The crate itself compiles, but no program that uses it can be linked."""
    crate = checkout / "datafusion" / CRATE
    with (crate / "Cargo.toml").open("a") as manifest:
        manifest.write(f'\n[lib]\nname = "{library}"\n[features]\nnative = []\n')
    with (crate / "src" / "lib.rs").open("a") as source:
        source.write(
            '#[cfg(feature = "native")]\n#[link(name = "not_installed")]\n'
            'extern "C" {}\n'
        )
    result = run(USES_CRATE.replace("bio_function_tiny", library))
    assert (result.status, result.output) == ("present", DEFAULT_FEATURES)


@docker
def test_target_that_the_checkout_sets(containers, run, checkout):
    (checkout / ".cargo").mkdir()
    (checkout / ".cargo" / "config.toml").write_text(
        '[build]\ntarget = "wasm32-unknown-unknown"\n'
    )
    result = run(USES_CRATE)
    assert (result.status, result.output) == ("present", "")


@docker
@pytest.mark.parametrize("broken", ["crate", "program"])
def test_release_build_without_lto(containers, run, checkout, broken):
    """Whatever the repo sets. The compiler's arguments are printed on a failure."""
    with (checkout / "Cargo.toml").open("a") as manifest:
        manifest.write(
            '[profile.release]\nlto = "fat"\ndebug = true\nincremental = true\n'
        )
    (checkout / ".cargo").mkdir()
    (checkout / ".cargo" / "config.toml").write_text(
        '[build]\nrustc-wrapper = "/repro/source/wrapper.sh"\n'
    )
    wrapper = checkout / "wrapper.sh"
    wrapper.write_text('#!/bin/sh\necho "$(hostname) runs: $*" >&2\nexec "$@"\n')
    wrapper.chmod(0o755)
    if broken == "crate":
        library = checkout / "datafusion" / CRATE / "src" / "lib.rs"
        library.write_text('compile_error!("broken");')
    result = run("fn main() { missing() }")
    calls = re.findall(r"^(\S+) runs: (.*--crate-name b.*)$", result.output, flags=re.M)
    # Cargo repeats what it printed in the step before, so look at the container
    # of the last call. It does not build the crate again for the program.
    calls = [call for host, call in calls if host == calls[-1][0]]
    expected = "bio_function_tiny" if broken == "crate" else "bug_pipeline_repro"
    assert [re.findall(r"--crate-name (\S+)", call) for call in calls] == [[expected]]
    assert "opt-level=3" in calls[0]
    for unwanted in ("lto", "linker-plugin", "debuginfo=2", "incremental"):
        assert unwanted not in calls[0]
    # One object file, so that the limit for a file holds for the program.
    assert ("codegen-units=1" in calls[0]) == (broken == "program")


@docker
def test_program_and_crate_cannot_be_changed(containers, run):
    program = """
use std::{env, fs, fs::OpenOptions, path::Path};

fn main() {
    let program = env::current_exe().unwrap();
    let library = Path::new(env!("CARGO_MANIFEST_DIR")).join("src/lib.rs");
    for path in [program, library] {
        assert!(path.exists());
        assert!(OpenOptions::new().append(true).open(&path).is_err());
        assert!(fs::remove_file(&path).is_err());
        assert!(fs::write(path.with_file_name("new"), "").is_err());
    }
    // Nothing is kept between repeats.
    assert!(!Path::new("scratch").exists());
    fs::write("scratch", "").unwrap();
}
"""
    result = run(program, repeat=2)
    assert (result.status, result.output) == ("absent", "")


# A program that attacks the compiler


@docker
def test_compiler_that_never_ends(containers, run):
    program = "#![allow(long_running_const_eval)]\nconst _: () = loop {};\nfn main() {}"
    result = run(program, REPRO_COMPILE_TIMEOUT_SECONDS="10")
    assert result.status == "error"
    assert result.output.endswith(
        step_line("compile", "stopped at the time limit of 10 seconds")
    )
    assert result.seconds < 60


@docker
def test_macro_that_never_ends(containers, run):
    program = """
#![recursion_limit = "1000000"]
macro_rules! double { ($($x:tt)*) => { double!($($x)* $($x)*); } }
double!(x);
fn main() {}
"""
    result = run(program, REPRO_COMPILE_TIMEOUT_SECONDS="60", REPRO_MEMORY="1g")
    assert result.status == "error"
    assert "run-rust.sh: the compile step" in result.output.splitlines()[-1]


@docker
def test_endless_file_in_the_program(containers, run):
    program = 'static X: &[u8] = include_bytes!("/dev/zero");\nfn main() { dbg!(X); }'
    result = run(program, REPRO_MEMORY="1g")
    assert result.status == "error"
    assert "run-rust.sh: the compile step failed" in result.output.splitlines()[-1]


@docker
def test_very_large_program(containers, run):
    size = 3 * 2**29  # the limit for a file is 2**30
    program = f"""
std::arch::global_asm!(".data", ".zero {size}, 1", ".text");
fn main() {{}}
"""
    result = run(program)
    assert result.status == "error"
    assert "(signal: 25" in result.output  # SIGXFSZ, too large a file
    assert "run-rust.sh: the compile step failed" in result.output.splitlines()[-1]


@docker
def test_very_long_compiler_output(containers, run):
    errors = "\n".join(f'let x{i}: u8 = "{i}";' for i in range(2000))
    result = run(f"fn main() {{ {errors} }}")
    assert result.status == "error"
    assert 0.9 * MAX_OUTPUT < result.size <= MAX_OUTPUT
    assert result.output.endswith(step_line("compile", "failed with exit code 101"))


# Interruption


@docker
@pytest.mark.parametrize("step", STEPS)
def test_group_signal_leaves_nothing(containers, checkout, stub_docker, tmp_path, step):
    """GNU timeout and others signal run-rust.sh and the Docker client together."""
    started = tmp_path / "started"
    path = stub_docker(
        f"""
if [ "$step" = {step} ]; then
  touch "{started}"
fi
exec "{shutil.which("docker")}" "$@"
"""
    )
    script = tmp_path / "script.rs"
    script.write_text("fn main() { loop {} }")
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    process = subprocess.Popen(
        [RUN_RUST_SH, checkout, CRATE, script, "1", tmp_path / "out"],
        env=os.environ | {"PATH": path, "TMPDIR": str(temporary)},
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 120
        while not started.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.005)
        time.sleep(0.06)
        os.killpg(process.pid, signal.SIGTERM)
        assert process.wait(timeout=90) == 128 + signal.SIGTERM
    finally:
        process.kill()
    assert read_status(tmp_path / "out") == "error"
    assert list(temporary.iterdir()) == []
    time.sleep(2)  # Docker may finish creating a container late


# A feature request: an item that does not exist is the answer, not an error

CARGO_END = "error: could not compile `bio-function-tiny` (example \"x\") due to 2 previous errors\n"
MISSING = (
    "error[E0425]: cannot find function `new_thing` in crate `bio_function_tiny`\n"
    " --> x.rs:1:1\n"
    "error[E0599]: no method named `go` found for struct `Foo`\n"
    + CARGO_END
)


def failing_compile(stub_docker, tmp_path, text, steps=("compile",)):
    (tmp_path / "build-output").write_text(text)
    condition = " || ".join(f'[ "$step" = {step} ]' for step in steps)
    return stub_docker(
        f"""
if {condition}; then
  cat "{tmp_path}/build-output"
  exit 101
fi
"""
    )


@pytest.mark.parametrize(
    "kind, text, status",
    [
        ("feature", MISSING, "present"),
        ("feature", "error[E0432]: unresolved import `x`\n" + CARGO_END, "present"),
        ("feature", "error[E0412]: cannot find type `T` in this scope\nerror[E0422]: cannot find struct `O`\nerror[E0405]: cannot find trait `Tr`\n" + CARGO_END, "present"),
        ("feature", MISSING + "error[E0308]: mismatched types\n", "error"),
        ("feature", "error: expected one of `;`\n" + CARGO_END, "error"),
        ("feature", "error[E0599]: x\nerror[E0382]: borrow\n" + CARGO_END, "error"),
        ("feature", "warning: unused\n" + CARGO_END, "error"),
        ("", MISSING, "error"),
        ("bug", MISSING, "error"),
    ],
)
def test_a_missing_item_in_a_feature_script(run, stub_docker, tmp_path, kind, text, status):
    path = failing_compile(stub_docker, tmp_path, text)
    result = run("", PATH=path, REPRO_KIND=kind)
    assert result.status == status
    assert text in result.output
    if status == "present":
        assert result.output.endswith("an item that it calls does not exist\n")
    else:
        assert result.output.endswith(step_line("compile", "failed with exit code 101"))


def test_a_failed_crate_is_no_missing_item(run, stub_docker, tmp_path):
    path = failing_compile(stub_docker, tmp_path, MISSING, ("crate", "crate-default"))
    assert run("", PATH=path, REPRO_KIND="feature").status == "error"
