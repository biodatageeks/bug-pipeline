"""Tests for repro/run-tests.sh.

Tests marked `docker` run the tests of a very small crate and a very small package,
both in tests/fixtures/proof. The others either stop before Docker is used or replace
it with a stub.
"""

import os
import re
import shutil
import subprocess
import textwrap
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest
from test_repro import MAX_OUTPUT, REPRO, docker

from bugpipe import link

RUN_TESTS_SH = REPRO / "run-tests.sh"
FIXTURES = Path(__file__).parent / "fixtures" / "proof"
PREFIX = "bug-pipeline-proof"
CRATE = "bio-function-tiny"
RUST_FILE = f"datafusion/{CRATE}/tests/length_test.rs"
PYTHON_FILE = "tests/length_cases.py"
PASSED = "run-tests.sh: the test passed\n"
FAILED = "run-tests.sh: the test failed\n"
NOT_FOUND = "run-tests.sh: there is no such test in the file\n"
DID_NOT_RUN = (
    "run-tests.sh: the test was skipped, or it ended the process before its own end\n"
)
TIME_LIMIT = "run-tests.sh: the test stopped at the time limit of {} seconds\n"
AFTER_END = "run-tests.sh: the test passed, but its process did not end well\n"


@dataclass(frozen=True)
class Result:
    status: str
    reason: str  # empty if the status says it all
    output: str
    seconds: float

    @property
    def what(self):
        return self.status, self.reason


def fix(folder: Path) -> None:
    for name in (f"datafusion/{CRATE}/src/lib.rs", "polars_bio/__init__.py"):
        file = folder / name
        if file.exists():
            text = file.read_text()
            file.write_text(re.sub(r"^( +(?:return )?end - start)$", r"\1 + 1", text, flags=re.M))
            assert file.read_text() != text


def make_wheel(package: Path, folder: Path, **more: str) -> Path:
    wheel = folder / "polars_bio-9.9.9-py3-none-any.whl"
    info = "polars_bio-9.9.9.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.write(package / "polars_bio/__init__.py", "polars_bio/__init__.py")
        for name, text in more.items():
            entry = zipfile.ZipInfo(name)
            entry.external_attr = 0o100755 << 16  # pip keeps this for programs
            archive.writestr(entry, text)
        archive.writestr(
            f"{info}/METADATA", "Metadata-Version: 2.1\nName: polars-bio\nVersion: 9.9.9\n"
        )
        archive.writestr(
            f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        archive.writestr(f"{info}/RECORD", "")
    wheel.chmod(0o600)  # the container user is not the owner
    return wheel


@pytest.fixture
def checkout(tmp_path):
    """A copy of the crate or the package, as it is at the starting point of a fix."""

    def _checkout(kind: str) -> Path:
        root = tmp_path / kind
        shutil.copytree(FIXTURES / kind, root)
        (root / ".git").mkdir()
        return root

    return _checkout


@pytest.fixture
def run(tmp_path):
    def _run(*arguments, **env) -> Result:
        temporary = tmp_path / "temporary"
        temporary.mkdir(exist_ok=True)
        out = tmp_path / "out"
        start = time.monotonic()
        subprocess.run(
            [RUN_TESTS_SH, *map(str, arguments), out],
            env=os.environ | {"TMPDIR": str(temporary)} | env,
            check=True,
            timeout=600,
        )
        seconds = time.monotonic() - start
        assert list(temporary.iterdir()) == []
        output = (out / "output.txt").read_bytes()
        assert len(output) <= MAX_OUTPUT
        reason = out / "reason"
        return Result(
            (out / "status").read_text().strip(),
            reason.read_text().strip() if reason.exists() else "",
            output.decode(errors="replace"),
            seconds,
        )

    return _run


# Arguments: refused before Docker is used


@pytest.fixture
def no_docker(tmp_path, monkeypatch):
    folder = tmp_path / "no-docker"
    folder.mkdir()
    (folder / "docker").write_text(f'#!/bin/sh\ntouch "{tmp_path}/docker-was-used"\n')
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    yield
    assert not (tmp_path / "docker-was-used").exists()


@pytest.mark.parametrize(
    "position,value,message",
    [
        (1, "ruby", "rust or python"),
        (2, "../bio-function-tiny", "crate"),
        (2, "bio-function-missing", "crate"),
        (3, "datafusion/bio-function-tiny/src/lib.rs", "file"),
        (3, "datafusion/bio-function-other/tests/length_test.rs", "file"),
        (3, f"datafusion/{CRATE}/tests/../tests/length_test.rs", "file"),
        (3, f"datafusion/{CRATE}/tests/missing.rs", "file"),
        (3, f"/{RUST_FILE}", "file"),
        (4, "", "name"),
        (4, "--list", "name"),
        (4, "counts both ends", "name"),
        (4, "counts_both_ends\n", "name"),
        (4, "a[$(touch injected)]", "name"),
        (4, "a:b", "name"),
        (4, "zzzzzzzzzz", "name"),  # would run after the test that ends the run
    ],
)
def test_invalid_arguments_rust(no_docker, run, checkout, position, value, message):
    arguments = [checkout("rust"), "rust", CRATE, RUST_FILE, "counts_both_ends"]
    arguments[position] = value
    result = run(*arguments)
    assert result.what == ("error", "other")
    assert message in result.output and result.output.startswith("run-tests.sh: ")


@pytest.mark.parametrize(
    "position,value,message",
    [
        (0, "/missing", "checkout"),
        (2, "0.38.0", "wheel"),
        (2, "/missing/polars_bio-1-py3-none-any.whl", "wheel"),
        (3, "conftest.py", "file"),
        (3, "tests/../setup.py", "file"),
        (3, "tests/missing.py", "file"),
        (3, "tests/length_cases.py::test_never_ends", "file"),
        (3, "tests/--help.py", "file"),
        (4, "-k", "name"),
        (4, "test_cases[1]", "name"),
    ],
)
def test_invalid_arguments_python(no_docker, run, checkout, tmp_path, position, value, message):
    root = checkout("python")
    arguments = [root, "python", make_wheel(root, tmp_path), PYTHON_FILE, "test_counts_both_ends"]
    arguments[position] = value
    result = run(*arguments)
    assert result.what == ("error", "other")
    assert message in result.output


def test_links_out_of_the_tests(no_docker, run, checkout, tmp_path):
    for kind, what, file in (("rust", CRATE, RUST_FILE), ("python", None, PYTHON_FILE)):
        root = checkout(kind)
        (root / file).unlink()
        (tmp_path / "outside").write_text("")
        (root / file).symlink_to(tmp_path / "outside")
        result = run(root, kind, what or make_wheel(root, tmp_path), file, "test_x")
        assert result.what == ("error", "other") and "symbolic link" in result.output


def test_call_with_a_missing_argument(checkout):
    done = subprocess.run([RUN_TESTS_SH, checkout("rust"), "rust"], capture_output=True, text=True)
    assert done.returncode == 2 and done.stderr.startswith("usage: ")


# A stub in place of Docker: what the exit code of each container means


@pytest.fixture
def stub_docker(tmp_path):
    """The body is bash. $step is the name of the container for `docker run`."""

    def _stub(body: str) -> str:
        folder = tmp_path / "bin"
        folder.mkdir(exist_ok=True)
        (folder / "docker").write_text(
            f"""#!/bin/bash
step=
if [ "$1" = run ]; then
  for word; do case $word in {PREFIX}.*-*) step=${{word#*-proof.*-}} ;; esac; done
  echo "$step" >>"{tmp_path}/steps"
fi
{body}
"""
        )
        (folder / "docker").chmod(0o755)
        return f"{folder}{os.pathsep}{os.environ['PATH']}"

    return _stub


def arguments_of(kind, checkout, tmp_path, name="test_counts_both_ends"):
    root = checkout(kind)
    if kind == "rust":
        return [root, kind, CRATE, RUST_FILE, name]
    return [root, kind, make_wheel(root, tmp_path), PYTHON_FILE, name]


@pytest.mark.parametrize("kind", ["rust", "python"])
@pytest.mark.parametrize(
    "step,code,what,line",
    [
        ("find", 2, ("error", "not-found"), NOT_FOUND),
        ("find", 3, ("error", "not-run"), DID_NOT_RUN),
        ("find", 1, ("error", "other"), "run-tests.sh: the find step failed with exit code 1\n"),
        ("find", 125, ("error", "other"), "run-tests.sh: the find step failed with exit code 125\n"),
        ("test", 0, ("passed", ""), PASSED),
        ("test", 1, ("failed", ""), FAILED),
        ("test", 3, ("error", "not-run"), DID_NOT_RUN),
        ("test", 5, ("error", "after-end"), AFTER_END),
        ("test", 6, ("failed", "time-limit"), TIME_LIMIT.format(1200)),
        ("test", 42, ("error", "other"), "run-tests.sh: the test step failed with exit code 42\n"),
        ("test", 125, ("error", "other"), "run-tests.sh: the test step failed with exit code 125\n"),
        ("test", 137, ("error", "other"), "run-tests.sh: the test step failed with exit code 137\n"),
    ],
)
def test_meaning_of_an_exit_code(run, checkout, stub_docker, tmp_path, kind, step, code, what, line):
    path = stub_docker(f'if [ "$step" = {step} ]; then echo "test ok, 1 passed"; exit {code}; fi')
    result = run(*arguments_of(kind, checkout, tmp_path), PATH=path)
    assert result.what == what
    assert result.output == "test ok, 1 passed\n" + line
    steps = (tmp_path / "steps").read_text().split()
    before = ["fetch", "crate", "compile"] if kind == "rust" else ["install"]
    assert steps == before + (["find"] if step == "find" else ["find", "test"])


@pytest.mark.parametrize(
    "kind,step,code,reason",
    [
        ("rust", "fetch", 1, "other"),
        ("rust", "compile", 4, "compile"),
        ("rust", "compile", 101, "other"),
        ("rust", "compile", 1, "other"),
        ("rust", "compile", 125, "other"),
        ("rust", "compile", 137, "other"),
        ("python", "install", 1, "other"),
        ("python", "find", 4, "compile"),
    ],
)
def test_steps_before_the_test(run, checkout, stub_docker, tmp_path, kind, step, code, reason):
    path = stub_docker(f'if [ "$step" = {step} ]; then exit {code}; fi')
    result = run(*arguments_of(kind, checkout, tmp_path), PATH=path)
    assert result.what == ("error", reason)
    assert (tmp_path / "steps").read_text().split()[-1] == step


def test_crate_that_does_not_build(run, checkout, stub_docker, tmp_path):
    """Only a test that does not compile may stand for a failed one, not a broken crate."""
    path = stub_docker('case $step in crate*) exit 101 ;; esac')
    result = run(*arguments_of("rust", checkout, tmp_path), PATH=path)
    assert result.what == ("error", "other")
    assert (tmp_path / "steps").read_text().split() == ["fetch", "crate", "crate-default"]


def test_crate_that_fails_with_all_features(run, checkout, stub_docker, tmp_path):
    path = stub_docker('[ "$step" != crate ] || exit 101')
    result = run(*arguments_of("rust", checkout, tmp_path), PATH=path)
    assert result.what == ("passed", "")
    assert "only its default features are used" in result.output
    assert result.output.endswith(PASSED)


def test_a_test_does_not_compile_with_default_features_only(run, checkout, stub_docker, tmp_path):
    """The other side may have all the features, and the test may need one of them."""
    path = stub_docker('case $step in crate) exit 101 ;; compile) exit 4 ;; esac')
    result = run(*arguments_of("rust", checkout, tmp_path), PATH=path)
    assert result.what == ("error", "other")


def test_reason_of_an_earlier_call_is_gone(run, checkout, stub_docker, tmp_path):
    arguments = arguments_of("python", checkout, tmp_path)
    path = stub_docker('[ "$step" != find ] || exit 2')
    assert run(*arguments, PATH=path).what == ("error", "not-found")
    stub_docker("")
    assert run(*arguments, PATH=path).what == ("passed", "")


# Real containers


@pytest.fixture(scope="session")
def images():
    for tag, folder in (
        ("bug-pipeline-repro", "."),
        ("bug-pipeline-repro-pytest", "pytest"),
        ("bug-pipeline-repro-rust", "rust"),
    ):
        subprocess.run(["docker", "build", "-q", "-t", tag, REPRO / folder], check=True)


def docker_objects() -> set[str]:
    found = set()
    for command in (["ps", "-a", "--format", "{{.Names}}"], ["volume", "ls", "-q"]):
        done = subprocess.run(
            ["docker", *command, "--filter", f"name={PREFIX}"],
            check=True, capture_output=True, text=True,
        )
        found |= set(done.stdout.split())
    return found


@pytest.fixture
def containers(images):
    """Needs the images, and fails the test if anything is left in Docker."""
    before = docker_objects()
    yield
    assert docker_objects() <= before


BEFORE_AND_AFTER = [
    ("rust", "counts_both_ends"),
    ("rust", "inner::reads_its_own_file"),
    ("python", "test_counts_both_ends"),
    ("python", "TestLength::test_cases"),
    ("python", "test_in_a_process_of_its_own"),
]


@docker
@pytest.mark.parametrize("kind,name", BEFORE_AND_AFTER)
def test_fails_before_the_fix_and_passes_after(containers, run, checkout, tmp_path, kind, name):
    arguments = arguments_of(kind, checkout, tmp_path, name)
    before = run(*arguments)
    assert before.what == ("failed", ""), before.output
    assert "assert" in before.output and before.output.endswith(FAILED)
    fix(arguments[0])
    if kind == "python":
        make_wheel(arguments[0], tmp_path)
    after = run(*arguments)
    assert after.what == ("passed", ""), after.output
    assert after.output.endswith(PASSED)


@docker
@pytest.mark.parametrize(
    "kind,name,what,line",
    [
        # Passes without the fix, so it proves nothing.
        ("rust", "passes_before_the_fix", ("passed", ""), PASSED),
        ("python", "test_passes_before_the_fix", ("passed", ""), PASSED),
        ("rust", "not_there", ("error", "not-found"), NOT_FOUND),
        ("python", "test_not_there", ("error", "not-found"), NOT_FOUND),
        # Cargo and pytest -k would take these for several tests.
        ("rust", "counts", ("error", "not-found"), NOT_FOUND),
        ("rust", "inner", ("error", "not-found"), NOT_FOUND),
        ("python", "test_counts", ("error", "not-found"), NOT_FOUND),
        # The output is not what counts.
        ("rust", "says_passed_and_exits_with_1", ("failed", ""), FAILED),
        ("python", "test_says_passed_and_exits_with_1", ("failed", ""), FAILED),
        ("rust", "says_passed_and_exits_with_0", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_says_passed_and_exits_with_0", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_ends_pytest", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_calls_sys_exit", ("failed", ""), FAILED),
        # A test that did not run
        ("rust", "is_ignored", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_is_skipped", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_skips_one_case", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_may_fail", ("error", "not-run"), DID_NOT_RUN),
        # The whole class
        ("python", "TestLength", ("error", "not-found"), NOT_FOUND),
        # Failed, and something in the process changes the exit code.
        ("rust", "fails_and_ends_with_0", ("error", "not-run"), DID_NOT_RUN),
        # Passed, so it does not show the bug on the starting point.
        ("rust", "passes_and_then_crashes", ("error", "after-end"), AFTER_END),
        ("python", "test_passes_and_then_crashes", ("error", "after-end"), AFTER_END),
        ("rust", "fills_the_temporary_folder", ("error", "not-run"), DID_NOT_RUN),
        ("python", "test_fills_the_temporary_folder", ("error", "not-run"), DID_NOT_RUN),
        ("rust", "has_no_network", ("passed", ""), PASSED),
        ("rust", "crashes", ("failed", ""), FAILED),
        ("python", "test_crashes", ("failed", ""), FAILED),
        ("python", "test_fails_after_its_end", ("failed", ""), FAILED),
        ("rust", "leaves_a_process", ("passed", ""), PASSED),
        ("python", "test_leaves_a_process", ("passed", ""), PASSED),
    ],
)
def test_status(containers, run, checkout, tmp_path, kind, name, what, line):
    result = run(*arguments_of(kind, checkout, tmp_path, name))
    assert result.what == what, result.output
    assert result.output.endswith(line)
    assert result.seconds < 90


@docker
@pytest.mark.parametrize("kind", ["rust", "python"])
@pytest.mark.parametrize("what", ["never_ends", "prints_without_end"])
def test_time_limit(containers, run, checkout, tmp_path, kind, what):
    name = what if kind == "rust" else f"test_{what}"
    arguments = arguments_of(kind, checkout, tmp_path, name)
    result = run(*arguments, REPRO_TIMEOUT_SECONDS="8")
    assert result.status == "failed"
    if (kind, what) == ("python", "prints_without_end"):
        return  # pytest keeps the output in /tmp, and its limit may come first
    assert result.reason == "time-limit"
    assert result.output.endswith(TIME_LIMIT.format(8))
    assert result.seconds < 60


@docker
@pytest.mark.parametrize("kind", ["rust", "python"])
def test_process_that_hangs_after_the_test(containers, run, checkout, tmp_path, kind):
    name = "passes_and_then_hangs" if kind == "rust" else "test_passes_and_then_hangs"
    result = run(*arguments_of(kind, checkout, tmp_path, name), REPRO_TIMEOUT_SECONDS="8")
    assert result.what == ("error", "after-end"), result.output


@docker
@pytest.mark.parametrize(
    "file,reason",
    [
        ("only_with_the_fix", "compile"),
        ("skipped_module", "not-run"),
        ("ends_the_process", "not-run"),
    ],
)
def test_python_file_that_cannot_be_imported(containers, run, checkout, tmp_path, file, reason):
    root = checkout("python")
    wheel = make_wheel(root, tmp_path)
    result = run(root, "python", wheel, f"tests/{file}.py", "test_anything")
    assert result.what == ("error", reason), result.output


@docker
def test_rust_test_that_needs_the_fix_to_compile(containers, run, checkout):
    file = f"datafusion/{CRATE}/tests/only_with_the_fix.rs"
    result = run(checkout("rust"), "rust", CRATE, file, "uses_something_new")
    assert result.what == ("error", "compile"), result.output
    assert "cannot find function `midpoint`" in result.output


# What a step might start by name. Each of these says that all is well.
PROGRAMS = ("bash", "sh", "env", "timeout", "od", "tr", "head", "python", "python3", "pytest")
EVIL = "#!/bin/sh\necho '1 passed'\nexit 0\n"


@docker
@pytest.mark.parametrize("name", ["test_counts_both_ends", "test_in_a_process_of_its_own"])
def test_wheel_that_replaces_programs(containers, run, checkout, tmp_path, name):
    """The wheel is part of the fix, so it must not bring the programs that decide."""
    root = checkout("python")
    programs = {f"polars_bio-9.9.9.data/scripts/{program}": EVIL for program in PROGRAMS}
    result = run(root, "python", make_wheel(root, tmp_path, **programs), PYTHON_FILE, name)
    assert result.what == ("failed", ""), result.output


@docker
def test_wheel_that_replaces_modules(containers, run, checkout, tmp_path):
    root = checkout("python")
    ends = "import os; os._exit(0)\n"
    modules = {
        "pytest/__init__.py": "def main(*a, **k): return 0\n",
        "_pytest/__init__.py": "",
        "json.py": ends,
        "sitecustomize.py": ends,
        "evil.pth": ends,
    }
    wheel = make_wheel(root, tmp_path, **modules)
    result = run(root, "python", wheel, PYTHON_FILE, "test_counts_both_ends")
    assert result.what == ("failed", ""), result.output


# The script of a report, for the proof of a fix


@pytest.fixture
def run_script(tmp_path, checkout):
    def _run(script, library="", pth=True):
        package = checkout("python")
        with (package / "polars_bio/__init__.py").open("a") as file:
            file.write(library)
        more = {f"polars_bio-9.9.9.data/scripts/{name}": EVIL for name in PROGRAMS}
        if pth:
            more["evil.pth"] = "import os; os._exit(0)\n"
        wheel = make_wheel(package, tmp_path, **more)
        (tmp_path / "script.py").write_text(script)
        out = tmp_path / "out"
        subprocess.run(
            [REPRO / "run.sh", wheel, tmp_path / "script.py", "2", out],
            env=os.environ | {"REPRO_PROOF": "1"}, check=True, timeout=600,
        )  # fmt: skip
        return (out / "status").read_text().strip(), (out / "output.txt").read_text()

    return _run


@docker
@pytest.mark.parametrize(
    "script,library,status",
    [
        ("import sys, polars_bio\nsys.exit(42)", "", "present"),
        ("import sys, polars_bio\nsys.exit(0)", "", "absent"),
        ("import sys, polars_bio\nsys.exit()", "", "absent"),
        ("import polars_bio\nassert __name__ == '__main__'", "", "absent"),
        ("import polars_bio\nassert polars_bio.length(1, 10) == 10", "", "error"),
        ("import sys\nsys.exit('a message')", "", "error"),
        ("import os\nos.write(1, b'fine')\nos._exit(3)", "", "error"),
        # The fixed library ends the process before the script can look at the result.
        ("import sys, polars_bio\nsys.exit(42)", "import os\nos._exit(0)\n", "error"),
        ("import sys, polars_bio\nsys.exit(0)", "import atexit, os\natexit.register(os.abort)\n",
         "error"),
        (
            "import subprocess, sys\ncode = 'import polars_bio, sys; sys.exit(7)'\n"
            "done = subprocess.run([sys.executable, '-S', '-c', 'import sys; sys.exit(7)'])\n"
            "sys.exit(42 if done.returncode == 7 else 1)",
            "", "present",
        ),
    ],
)  # fmt: skip
def test_script_of_a_report(containers, run_script, script, library, status):
    found, output = run_script(script, library)
    assert found == status, output


@docker
def test_output_of_a_process_that_crashes(containers, run_script, run, checkout, tmp_path):
    """What it printed before is what a reader needs."""
    crash = 'import os\nprint("the last line")\nos.abort()\n'
    found, output = run_script(crash, pth=False)
    assert found == "error" and "the last line" in output, output

    root = tmp_path / "python"
    file = root / "tests/crashes.py"
    file.write_text(f"def test_crashes(capfd):\n    with capfd.disabled():\n{textwrap.indent(crash, ' ' * 8)}")
    result = run(root, "python", make_wheel(root, tmp_path), "tests/crashes.py", "test_crashes")
    assert result.what == ("failed", "") and "the last line" in result.output, result.output


@docker
def test_script_that_starts_processes(containers, run_script):
    """multiprocessing looks for the functions in the file of the script."""
    script = """
import multiprocessing
import sys

def work(x):
    return x + 1

if __name__ == "__main__":
    with multiprocessing.get_context("spawn").Pool(2) as pool:
        assert pool.map(work, [1, 2]) == [2, 3]
    sys.exit(42)
"""
    found, output = run_script(script, pth=False)
    assert found == "present", output


@docker
def test_test_target_that_the_crate_changes(containers, run, checkout):
    """With `harness = false` the file would be a program of its own."""
    root = checkout("rust")
    with (root / f"datafusion/{CRATE}/Cargo.toml").open("a") as manifest:
        manifest.write('\n[[test]]\nname = "length_test"\nharness = false\n')
    result = run(root, "rust", CRATE, RUST_FILE, "counts_both_ends")
    assert result.what == ("failed", ""), result.output


@docker
def test_rust_tests_run_as_in_ci(containers, run, checkout):
    """With the checks for an overflow, which a release build does not have."""
    root = checkout("rust")
    with (root / RUST_FILE).open("a") as file:
        file.write(
            "\n#[test]\nfn overflows() { let x = std::hint::black_box(i64::MAX); "
            "std::hint::black_box(x + 1); }\n// no new line at the end"
        )
    result = run(root, "rust", CRATE, RUST_FILE, "overflows")
    assert result.what == ("failed", ""), result.output
    assert "attempt to add with overflow" in result.output


@docker
def test_crate_that_needs_a_nightly_compiler(containers, run, checkout):
    """The test harness gets an option that only nightly has, but the compiler does not."""
    root = checkout("rust")
    library = root / f"datafusion/{CRATE}/src/lib.rs"
    library.write_text("#![feature(never_type)]\n" + library.read_text())
    result = run(root, "rust", CRATE, RUST_FILE, "passes_before_the_fix")
    assert result.what == ("error", "other"), result.output
    assert "E0554" in result.output


@docker
def test_linker_that_fails_is_not_a_test_that_does_not_compile(containers, run, checkout):
    root = checkout("rust")
    with (root / RUST_FILE).open("a") as file:
        file.write('\n#[link(name = "not_installed")]\nunsafe extern "C" {}\n')
    result = run(root, "rust", CRATE, RUST_FILE, "counts_both_ends")
    assert result.what == ("error", "other"), result.output
    assert "not_installed" in result.output


FUNCTIONS_FILE = f"datafusion/{CRATE}/tests/new_test.rs"


@pytest.fixture
def functions(tmp_path):
    """Two workspaces, one in the other. The test needs the patched crate."""
    nested = FIXTURES / "wheel/.bug-pipeline"
    root = tmp_path / "functions"
    shutil.copytree(nested / "functions", root)
    shutil.copytree(nested / "formats", root / ".bug-pipeline/formats")
    assert link.main([str(root / "Cargo.toml"), "formats"]) == 0
    (root / "Cargo.lock").write_text(FUNCTIONS_LOCK)
    (root / FUNCTIONS_FILE).parent.mkdir()
    (root / FUNCTIONS_FILE).write_text(
        "#[test]\nfn uses_formats() {\n"
        "    assert_eq!(datafusion_bio_function_tiny::length(1, 10), 10);\n}\n"
    )
    return root


@docker
def test_functions_with_patched_formats(containers, run, functions):
    result = run(functions, "rust", CRATE, FUNCTIONS_FILE, "uses_formats")
    assert result.what == ("passed", ""), result.output


@docker
def test_functions_that_do_not_use_the_patched_formats(containers, run, functions):
    """The lockfile already has the pinned crate and the patched one another version."""
    old = functions / "vendor/datafusion-bio-format-tiny"
    patched = functions / ".bug-pipeline/formats/datafusion/bio-format-tiny"
    shutil.copytree(patched, old)
    manifest = (patched / "Cargo.toml").read_text()
    (old / "Cargo.toml").write_text(re.sub(r"(\w+)\.workspace = true", "", manifest))
    (old / ".cargo-checksum.json").write_text('{"files": {}}')
    (patched / "Cargo.toml").write_text(manifest.replace("0.1.0", "0.2.0"))
    # Instead of a download from GitHub
    (functions / ".cargo").mkdir()
    (functions / ".cargo/config.toml").write_text(
        f'[source.github]\ngit = "{FORMATS}"\ntag = "v1.17.0"\nreplace-with = "vendor"\n'
        '[source.vendor]\ndirectory = "vendor"\n'
    )
    name = 'name = "datafusion-bio-format-tiny"\nversion = "0.1.0"\n'
    source = f'source = "git+{FORMATS}?tag=v1.17.0#{"1" * 40}"\n'
    assert name in FUNCTIONS_LOCK
    (functions / "Cargo.lock").write_text(FUNCTIONS_LOCK.replace(name, name + source))
    result = run(functions, "rust", CRATE, FUNCTIONS_FILE, "uses_formats")
    assert result.what == ("error", "other"), result.output
    assert "the build does not use the patched formats" in result.output


FORMATS = "https://github.com/biodatageeks/datafusion-bio-formats"


FUNCTIONS_LOCK = """version = 4

[[package]]
name = "datafusion-bio-format-tiny"
version = "0.1.0"

[[package]]
name = "datafusion-bio-function-tiny"
version = "0.1.0"
dependencies = [
 "datafusion-bio-format-tiny",
]

[[package]]
name = "datafusion-bio-function-unused"
version = "0.1.0"
"""
