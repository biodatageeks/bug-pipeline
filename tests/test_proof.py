import json
from dataclasses import replace

import pytest

from bugpipe.proof import Check, InvalidPlan, Planned, collect, load, main, notes, patch_digest, problems

START, OTHER = "1" * 40, "2" * 40
DIGEST = "d" * 64
RUST_FILE = "datafusion/bio-function-seq/tests/new_test.rs"


def planned(**more):
    script = dict(kind="script", name="script", repo="functions", test_file="", repeat=5)
    rust = dict(kind="rust", name="finds_it", repo="functions", test_file=RUST_FILE, repeat=1)
    python = dict(
        kind="python", name="test_finds_it", repo="polars-bio", test_file="tests/test_new.py",
        repeat=1,
    )  # fmt: skip
    plan = []
    for check in (script, rust, python):
        for side in ("start", "fix"):
            folder = f"{check['kind']}-{side}"
            plan.append(Planned(**check, side=side, commit=START, folder=folder, round=1, patch=DIGEST))
    return plan


GOOD = {
    "script-start": "present", "script-fix": "absent",
    "rust-start": "failed", "rust-fix": "passed",
    "python-start": "failed", "python-fix": "passed",
}  # fmt: skip


@pytest.fixture
def runs(tmp_path):
    def _runs(**changed):
        for folder, status in (GOOD | {k.replace("_", "-"): v for k, v in changed.items()}).items():
            if status is None:
                continue
            status, _, reason = status.partition(" ")
            (tmp_path / folder).mkdir(exist_ok=True)
            (tmp_path / folder / "status").write_text(status + "\n")
            (tmp_path / folder / "output.txt").write_text("output")
            if reason:
                (tmp_path / folder / "reason").write_text(reason + "\n")
        return tmp_path

    return _runs


def test_a_proof_that_holds(runs):
    checks = collect(planned(), runs())
    assert problems(checks, planned()) == [] and notes(checks) == []
    assert checks[0] == Check(
        kind="script", name="script", test_file="", side="start", repo="functions", commit=START,
        tested="the commit with the new tests", repeat=5, status="present", reason="", wheel="",
        file="script-start/output.txt", round=1, patch=DIGEST,
    )  # fmt: skip
    assert checks[1].tested == "the commit with the patch"


def test_tests_with_the_same_name(runs):
    """In two crates of one repo, as a fix of two readers would have it."""
    folder = runs()
    other = RUST_FILE.replace("seq", "pileup")
    twins = [replace(p, test_file=other) for p in planned() if p.kind == "rust"]
    plan = planned() + twins
    assert problems(collect(plan, folder), plan) == []
    # One side of each is not enough.
    mixed = [p for p in planned() if (p.kind, p.side) != ("rust", "fix")] + twins[1:]
    found = problems(collect(mixed, folder), mixed)
    assert len(found) == 2 and any(other in p for p in found) and any(RUST_FILE in p for p in found)


def test_where_a_wheel_comes_from(runs):
    folder = runs()
    (folder / "python-start/wheel").write_text("wheels.yml\n")
    (folder / "python-fix/wheel").write_text("build-wheel.sh\n")
    (folder / "rust-fix/wheel").write_text("elsewhere\n")
    found = {f"{c.kind}-{c.side}": c.wheel for c in collect(planned(), folder)}
    assert found["python-start"] == "wheels.yml" and found["python-fix"] == "build-wheel.sh"
    assert found["rust-fix"] == "" == found["script-fix"]


def test_a_pass_that_did_not_end_well_is_no_failure(runs):
    checks = collect(planned(), runs(python_start="error after-end"))
    (problem,) = problems(checks, planned())
    assert "after-end" in problem


@pytest.mark.parametrize(
    "folder,status",
    [
        ("script_start", "absent"),
        ("script_start", "error"),
        ("script_start", "unavailable"),
        ("script_fix", "present"),
        ("script_fix", "error"),
        ("rust_start", "passed"),
        ("rust_start", "error not-found"),
        ("rust_start", "error not-run"),
        ("rust_start", "error other"),
        ("rust_start", "error"),
        ("rust_fix", "failed"),
        ("rust_fix", "error compile"),
        ("python_start", "passed"),
        ("python_start", "error compile"),  # a Python test can import what it needs later
        ("python_fix", "error not-run"),
        ("python_fix", "failed time-limit"),
        # Not from run-tests.sh or run.sh
        ("rust_fix", "present"),
        ("script_fix", "passed"),
        ("rust_fix", "passed\nfailed"),
        ("rust_fix", None),
    ],
)
def test_a_proof_that_does_not_hold(runs, folder, status):
    checks = collect(planned(), runs(**{folder: status}))
    (problem,) = problems(checks, planned())
    kind, side = folder.split("_")
    assert {"start": "starting point", "fix": "with the fix"}[side] in problem
    assert len(checks) == 6


def test_a_rust_test_that_does_not_compile_before_the_fix(runs):
    checks = collect(planned(), runs(rust_start="error compile"))
    assert problems(checks, planned()) == []
    (note,) = notes(checks)
    assert "finds_it" in note and "does not compile" in note


def test_a_test_that_did_not_end_before_the_fix(runs):
    checks = collect(planned(), runs(python_start="failed time-limit"))
    assert problems(checks, planned()) == []
    (note,) = notes(checks)
    assert "test_finds_it" in note and "did not end" in note


@pytest.mark.parametrize("kinds", [("script",), ("rust", "python"), ()])
def test_a_script_and_a_test_are_needed(runs, kinds):
    plan = [p for p in planned() if p.kind in kinds]
    assert problems(collect(plan, runs()), plan)


@pytest.mark.parametrize("change", [{"commit": OTHER}, {"repeat": 2}])
@pytest.mark.parametrize("i", range(6))
def test_both_sides_are_on_one_commit_and_run_as_often(runs, change, i):
    plan = planned()
    plan[i] = replace(plan[i], **change)
    (problem,) = problems(collect(plan, runs()), plan)
    assert ("script of the report", "finds_it", "test_finds_it")[i // 2] in problem


@pytest.mark.parametrize("change", [{"commit": OTHER}, {"repeat": 2}])
def test_the_checks_are_those_of_the_plan(runs, change):
    """Also if both sides are changed, or if one test is left out."""
    checks = collect(planned(), runs())
    other = [replace(c, **change) if c.kind == "rust" else c for c in checks]
    (problem,) = problems(other, planned())
    assert "plan" in problem
    (problem,) = problems([c for c in checks if c.kind != "rust"], planned())
    assert "plan" in problem


def test_both_sides_are_needed(runs):
    for i in range(6):
        plan = planned()
        del plan[i]
        assert problems(collect(plan, runs()), plan), i


def test_unknown_words_and_links_are_not_taken_over(runs, tmp_path):
    folder = runs(rust_fix="passed `code`", rust_start="<b>")
    (folder / "script-fix/status").unlink()
    (folder / "script-fix/status").symlink_to(folder / "script-start/status")
    (folder / "python-fix/output.txt").unlink()
    checks = {f"{c.kind}-{c.side}": c for c in collect(planned(), folder)}
    assert (checks["rust-fix"].status, checks["rust-fix"].reason) == ("error", "other")
    assert (checks["rust-start"].status, checks["rust-start"].reason) == ("error", "other")
    assert checks["script-fix"].status == "error"
    assert checks["python-fix"].file == ""


def write_plan(tmp_path, plan):
    file = tmp_path / "plan.json"
    file.write_text(json.dumps([vars(p) for p in plan]))
    return file


def test_command_line(runs, tmp_path, capsys):
    folder, plan = runs(), write_plan(tmp_path, planned())
    out = tmp_path / "proof.json"
    assert main([str(plan), str(folder), str(out)]) == 0
    checks = load(out.read_text())
    assert checks == collect(planned(), folder)
    assert json.loads(out.read_text())[0] == {
        "kind": "script", "name": "script", "test_file": "", "side": "start",
        "repo": "functions", "commit": START, "tested": "the commit with the new tests",
        "repeat": 5, "wheel": "", "status": "present", "reason": "", "file": "script-start/output.txt",
        "round": 1, "patch": DIGEST,
    }  # fmt: skip

    runs(rust_fix="failed")
    assert main([str(plan), str(folder), str(out)]) == 1
    assert "finds_it" in capsys.readouterr().out
    assert len(load(out.read_text())) == 6


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "shell"}, {"side": "both"}, {"repo": "other"}, {"commit": "main"},
        {"folder": "../x"}, {"folder": "/x"}, {"folder": ""}, {"name": "a b"},
        {"name": "x\n::set-output"}, {"extra": 1}, {"name": None},
        {"test_file": ""}, {"test_file": "../x.rs"}, {"test_file": "tests/test_new.py"},
        {"test_file": "datafusion/x/tests/a b.rs"}, {"repeat": 0}, {"repeat": "1"},
        {"repeat": True}, {"repeat": 51},
    ],
)  # fmt: skip
def test_a_plan_that_is_refused(tmp_path, change):
    file = tmp_path / "plan.json"
    file.write_text(json.dumps([vars(planned()[2]) | change]))
    with pytest.raises(InvalidPlan):
        main([str(file), str(tmp_path), str(tmp_path / "proof.json")])
    assert not (tmp_path / "proof.json").exists()


def test_a_check_says_which_round_and_patches_it_tested(runs, tmp_path):
    checks = collect(planned(), runs())
    assert {(c.round, c.patch) for c in checks} == {(1, DIGEST)}
    good = json.dumps([vars(c) for c in checks])
    assert load(good) == checks
    for bad in ({"round": 0}, {"round": "1"}, {"patch": "d" * 63}, {"patch": "D" * 64}):
        entries = [vars(c) | bad for c in checks]
        with pytest.raises(InvalidPlan):
            load(json.dumps(entries))


def test_the_digest_of_the_patches_of_a_set():
    one = patch_digest({"formats": b"a", "polars-bio": b"b"})
    assert len(one) == 64 and one == patch_digest({"polars-bio": b"b", "formats": b"a"})
    assert one != patch_digest({"formats": b"b", "polars-bio": b"a"})
    assert one != patch_digest({"formats": b"a"})
    assert one != patch_digest({"functions": b"a", "polars-bio": b"b"})
