"""One run of land.yml: who may start, the landing commit, the proof of it, and its record.

The world of the scan is that of tests/test_loop.py, and the remotes are those of
tests/test_land_merge.py.
"""
# ruff: noqa: F811  fixtures

import json
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bugpipe import cli, loop, pulls, rounds
from bugpipe.cargo_lock import NoIndex
from bugpipe.evidence import main as evidence_main
from bugpipe.github import GhError
from bugpipe.sets import from_json, to_json
from source_repo import git, git_env
from test_land_merge import (  # noqa: F401  fixtures
    LOCKS,
    NEW,
    NEW_COMMIT,
    landing,
    on_branch,
    on_master,
    proposal,
    tagged,
    world,
)
from test_land_merge import start_world  # noqa: F401  a fixture
from test_loop import APP, CONFIG, DIGEST, MINUTE, NOW, LandSim, sha
from test_pulls import LOGIN

@pytest.fixture
def outputs(tmp_path, monkeypatch):
    """The step outputs of the last command."""
    file = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(file))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))

    def read():
        lines = file.read_text().splitlines() if file.exists() else []
        file.unlink(missing_ok=True)
        return dict(line.split("=", 1) for line in lines)

    return read


# --- land-admit ---


class Waiting(LandSim):
    """Stops where the scan has started land.yml: the run is recorded and nothing else."""

    def land_run(self, n):
        self.due = n


ARTIFACTS = {"fix": {"fix.json": "{}", "read/script.rs": "fn main() {}"}, "input": {"meta/run.json": '{"repeat": 2, "crate": "bio-format-bed"}'}}


class Admit:
    """land-admit on the simulated world, with the sets in memory instead of on the branch."""

    def __init__(self, monkeypatch, tmp_path, outputs):
        self.sim = Waiting(approved=(299,))
        self.sim.due = None
        while self.sim.due is None:
            self.sim.scan()
        self.sim.change = self.change
        self.out, self.outputs = tmp_path / "land", outputs
        self.change(fix_run=77)
        self.stored = {77: dict(ARTIFACTS)}
        w = self.sim.world
        w.artifact = self.artifact
        w.newest_tag = lambda repo: {"formats": "v1.17.9"}[repo]
        w.tag_commit = lambda repo, tag: sha(tag[-1] + "0")
        self.saves = 0
        monkeypatch.setenv("PIPELINE_ENABLED", "true")
        monkeypatch.setenv("LANDING_ENABLED", "true")
        monkeypatch.setattr(loop, "Reader", lambda *a: w)
        monkeypatch.setattr(cli, "load_config", lambda file: CONFIG)
        monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: list(self.sim.sets)))
        monkeypatch.setattr(cli, "_update_sets", self.update)

    def artifact(self, run, name, folder):
        for path, text in self.stored[run].get(name, {}).items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        return name in self.stored[run]

    def update(self, env, change):
        new = change(list(self.sim.sets))
        self.saves += new != self.sim.sets
        self.sim.sets = new

    @property
    def s(self):
        return self.sim.set_of(299)

    def change(self, **kw):
        self.sim.sets = [replace(x, **kw) if x.number == 299 else x for x in self.sim.sets]

    def run(self, *flags):
        args = cli._parser().parse_args(
            ["land-admit", "--repo", "formats", "--number", "299", "--out", str(self.out), *flags]
        )
        args.command(args, cli.Env(None, self.sim.world.clock, lambda s: None))
        return self.outputs()

    def file(self, name):
        return json.loads((self.out / name).read_text())


@pytest.fixture
def admit(monkeypatch, tmp_path, outputs):
    return Admit(monkeypatch, tmp_path, outputs)


def test_an_approved_landing_starts_with_what_its_jobs_need(admit):
    before = admit.s
    found = admit.run()
    assert found["start"] == "true" and found["target"] == "polars-bio"
    assert found["started"] == cli._microseconds(before.started)
    # What the job that pushes takes from here: the artifact could be replaced by another job.
    assert found["master"] == "master" and json.loads(found["pins"]) == {"formats": "v1.17.2"}
    assert admit.file("pins.json") == {"formats": "v1.17.2"}
    assert admit.file("land.json") == {
        "repo": "polars-bio", "master": "master", "pins": {"formats": "v1.17.2"},
        # The merged repo is tested as it was released, the other one as its PR is.
        "ends": {"formats": sha("20"), "polars-bio": before.heads["polars-bio"]},
    }  # fmt: skip
    assert from_json(admit.file("set.json")) == before == admit.s and admit.saves == 0
    assert admit.file("run.json") == {"repeat": 2, "crate": "bio-format-bed"}
    assert (admit.out / "round/read/script.rs").is_file()


def test_the_pin_is_never_older_than_master_s(admit):
    admit.sim.world.master_pin = "v1.17.5"
    admit.run()
    assert admit.file("pins.json") == {"formats": "v1.17.5"}
    assert admit.file("land.json")["ends"]["formats"] == sha("50")


REFUSED = {
    "the switch of landing": lambda a, env: env.delenv("LANDING_ENABLED"),
    "the switch of the pipeline": lambda a, env: env.setenv("PIPELINE_ENABLED", "false"),
    "not landing": lambda a, env: a.change(status="ready"),
    "handed over": lambda a, env: a.change(status="needs_human", stopped_in="landing"),
    "stops": lambda a, env: a.change(stopping="the label is gone"),
    "no start recorded": lambda a, env: a.change(started=None),
    "no approval": lambda a, env: a.sim.world.label("formats", 306, loop.APPROVE, "mary", present=False),
    "a stranger's approval": lambda a, env: a.sim.world.label("formats", 306, loop.APPROVE, "eve"),
    "needs-human": lambda a, env: a.sim.world.label("formats", 299, "needs-human", "mary"),
    "skipped": lambda a, env: a.sim.world.label("formats", 299, "pipeline:skip", "mary"),
    "somebody else pushed": lambda a, env: setattr(a.sim.world.prs["polars-bio", 542], "head", sha("e")),
    "the PR was closed": lambda a, env: setattr(a.sim.world.prs["polars-bio", 542], "open", False),
    "the PR pins the tag": lambda a, env: setattr(a.sim.world.prs["polars-bio", 542], "pins", {"formats": "v1.17.2"}),
}


@pytest.mark.parametrize("why", REFUSED)
def test_a_landing_is_refused(why, admit, monkeypatch):
    REFUSED[why](admit, monkeypatch)
    before = admit.s
    assert admit.run() == {"start": "false"}
    assert admit.s == before and admit.saves == 0 and not admit.out.exists()


def test_a_person_starts_a_landing_run_and_it_is_recorded(admit):
    assert admit.run("--manual") == {"start": "false"}  # the run of the scan is under way
    admit.change(started=None, attempts=0)
    found = admit.run("--manual")
    assert found["start"] == "true" and admit.saves == 1
    assert (admit.s.started, admit.s.attempts) == (admit.sim.world.clock, 1)
    assert found["started"] == cli._microseconds(admit.s.started)
    assert from_json(admit.file("set.json")) == admit.s


def test_a_set_that_changed_meanwhile_does_not_start(admit, monkeypatch):
    read = rounds.read_facts

    def slow(r, s, *a, **kw):
        found = read(r, s, *a, **kw)
        admit.change(stopping="why")
        return found

    monkeypatch.setattr(rounds, "read_facts", slow)
    assert admit.run() == {"start": "false"} and admit.s.land_problem == ""


@pytest.mark.parametrize("gone", ["fix", "input", "run", "none"])
def test_expired_artifacts_stop_the_landing_and_say_so(gone, admit, monkeypatch):
    if gone in ("run", "none"):  # none: the set has no fix run, and GitHub knows no run 0
        admit.change(fix_run=0 if gone == "none" else 77)
        def deleted(*a):
            raise GhError(1, "GET artifacts", 404, "", 1)
        admit.sim.world.artifact = deleted
    else:
        del admit.stored[77][gone]
    assert admit.run() == {"start": "false"}
    assert "expired" in admit.s.land_problem and "30 days" in admit.s.land_problem
    assert admit.s.started is None and admit.s.landed == {}
    admit.sim.scan()
    assert admit.s.status == "needs_human" and "expired" in admit.sim.said(299)[-1]


def test_an_error_of_github_is_no_expired_artifact(admit):
    def broken(*a):
        raise GhError(1, "GET artifacts", 502, "", 1)

    admit.sim.world.artifact = broken
    before = admit.s
    with pytest.raises(GhError):
        admit.run()
    assert admit.s == before


def test_a_dry_run_needs_no_landing_set_no_approval_and_no_switch(admit, monkeypatch):
    monkeypatch.delenv("LANDING_ENABLED")
    monkeypatch.delenv("PIPELINE_ENABLED")
    admit.sim.world.label("formats", 306, loop.APPROVE, "mary", present=False)
    admit.change(status="ready", started=None, approved={}, merged={}, tags={})
    before = admit.s
    found = admit.run("--dry-run")
    assert (found["start"], found["target"]) == ("true", "polars-bio")
    assert admit.file("pins.json") == {"formats": "v1.17.9"}  # the newest release, with the fix or not
    assert admit.s == before and admit.saves == 0


def test_a_dry_run_of_a_set_without_a_landing_commit_says_so(admit, capsys):
    admit.change(prs={"polars-bio": 542}, heads={"polars-bio": sha("542")})
    assert admit.run("--dry-run") == {"start": "false"}
    assert "no landing commit" in capsys.readouterr().out
    admit.change(number=300)
    with pytest.raises(StopIteration):
        admit.s
    assert admit.run("--dry-run") == {"start": "false"}


def test_a_dry_run_with_expired_artifacts_records_nothing(admit):
    admit.stored[77] = {}
    before = admit.s
    assert admit.run("--dry-run") == {"start": "false"}
    assert admit.s == before and admit.saves == 0


# --- python -m bugpipe.pulls land ---


class Land:
    """The job `push`: its files, and its call."""

    def __init__(self, tmp_path, world, s, master, lock, pins=NEW):
        self.world, self.s = world, s
        self.dir = tmp_path / "job"
        (self.dir / "land").mkdir(parents=True)
        (self.dir / "land/set.json").write_text(json.dumps(to_json(s)))
        self.master, self.pins, self.head = master, pins, s.heads["polars-bio"]
        if lock is not None:
            (self.dir / "polars-bio.lock.patch").write_bytes(lock)

    def run(self, *flags):
        argv = ["land", "--set", self.dir / "land/set.json", "--repo", "polars-bio",
                "--head", self.head, "--master", self.master, "--pins", json.dumps(self.pins),
                "--lock", self.dir / "polars-bio.lock.patch", "--out", self.dir / "pushed",
                "--login", LOGIN, "--work", self.dir / "work", *flags]  # fmt: skip
        return pulls.main([str(a) for a in argv], self.world.hub, self.world.remote)

    def file(self, name):
        return (self.dir / "pushed" / name).read_text() if (self.dir / "pushed" / name).exists() else None


@pytest.fixture(autouse=True)
def no_index(monkeypatch):
    def index(*a):
        raise AssertionError("these lockfiles have no new crate")

    monkeypatch.setattr(pulls.cargo_lock, "crates_index", index)


def test_land_pushes_the_commit_and_keeps_the_record(landing, tmp_path):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    job = Land(tmp_path, world, s, master, proposal(world, s, master))
    assert job.run() == 0
    record = json.loads(job.file("heads.json"))
    assert record["heads"]["polars-bio"] == world.head("polars-bio") != s.heads["polars-bio"]
    assert record["digest"] is None and record["complete"] is True
    assert job.file("problem.txt") is None


def test_a_set_with_another_head_than_the_first_job_found_is_refused(landing, tmp_path, capsys):
    """set.json is an artifact, which code in the job `merge` might replace (review-task-7, N2)."""
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    job = Land(tmp_path, world, s, master, proposal(world, s, master))
    job.head = sha("f")
    assert job.run() == 1
    assert world.head("polars-bio") == s.heads["polars-bio"] and "another head" in capsys.readouterr().err
    # It says nothing about the PR, so no person is asked.
    assert job.file("heads.json") is None and job.file("problem.txt") is None


def test_a_dry_run_checks_and_shows_the_diff_and_pushes_nothing(landing, tmp_path, monkeypatch):
    world, s = landing
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    master = on_master(world, {"docs.md": "new\n"})
    job = Land(tmp_path, world, s, master, proposal(world, s, master))
    writes = len(world.hub.writes)
    assert job.run("--dry-run") == 0
    assert world.head("polars-bio") == s.heads["polars-bio"] and len(world.hub.writes) == writes
    assert job.file("heads.json") is None and job.file("problem.txt") is None
    text = summary.read_text()
    assert "v1.17.1" in text and "Cargo.lock" in text and "```" in text
    # The checks are those of a real run.
    evil = proposal(world, s, master, edit=lambda tree: (tree / "evil.rs").write_text("x\n"))
    (job.dir / "polars-bio.lock.patch").write_bytes(evil)
    assert job.run("--dry-run") == 1


def test_a_conflict_is_a_problem_with_plain_paths(landing, tmp_path, capsys):
    world, s = landing
    name = "src/a`@eve\n::error::b.rs"
    s = on_branch(world, s, {"src/lib.rs": "ours\n", name: "ours\n"})
    master = on_master(world, {"src/lib.rs": "theirs\n", name: "theirs\n"})
    job = Land(tmp_path, world, s, master, None)  # land_merge.sh found the conflict too
    assert job.run() == 1
    text = job.file("problem.txt")
    assert "conflicts with master in" in text and "`src/lib.rs`" in text and "`src/a??eve???error??b.rs`" in text
    assert job.file("heads.json") is None and world.head("polars-bio") == s.heads["polars-bio"]
    out = capsys.readouterr()
    assert "lib.rs" not in out.out + out.err  # no text of the repo in the log


def test_many_paths_are_cut():
    text = pulls.landing_problem(pulls.LandConflict("polars-bio", [f"src/{i}.rs" for i in range(40)] + ["y" * 500]))
    assert text.count(".rs`") == 20 and text.endswith("and 21 more") and len(text) < 1000


@pytest.mark.parametrize(
    "broken, problem",
    [
        ("head", "somebody else"),
        ("lock", "lockfile patch changes other files"),
        ("index", None),
        ("github", None),
        ("git", None),
        ("no lock", None),  # the jobs do not agree whether there is a conflict: nothing is known about the PR
    ],
)
def test_only_what_the_pr_is_to_blame_for_is_a_problem(broken, problem, landing, tmp_path, monkeypatch):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    lock = proposal(world, s, master)
    if broken == "head":
        world.push_as_somebody("polars-bio", s.heads["polars-bio"])
    elif broken == "lock":
        lock = proposal(world, s, master, edit=lambda tree: (tree / "evil.rs").write_text("x\n"))
    elif broken == "no lock":
        lock = None
    elif broken == "index":
        def check(*a):
            raise NoIndex("crates.io does not answer")
        monkeypatch.setattr(pulls.cargo_lock, "check_crates", check)
    elif broken == "github":
        def gone(*a, **kw):
            raise GhError(1, "GET tags", 502, "", 1, "a stranger's title")
        monkeypatch.setattr(pulls.GitHub, "tag_commit", gone)
    elif broken == "git":
        monkeypatch.setattr(pulls._Git, "history", lambda *a: (_ for _ in ()).throw(pulls.GitError("git fetch failed")))
    before = world.head("polars-bio")
    job = Land(tmp_path, world, s, master, lock)
    assert job.run() == 1
    assert world.head("polars-bio") == before and job.file("heads.json") is None
    assert (problem in job.file("problem.txt")) if problem else job.file("problem.txt") is None


def test_an_earlier_landing_commit_is_recorded_as_usual(landing, tmp_path):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    job = Land(tmp_path, world, s, master, proposal(world, s, master))
    assert job.run() == 0
    first = json.loads(job.file("heads.json"))
    (job.dir / "pushed/heads.json").unlink()
    assert job.run() == 0  # its answer was lost
    assert json.loads(job.file("heads.json")) == first


@pytest.mark.parametrize(
    "pins", ["", "[]", "{}", "{", '{"formats": 1}', '{"formats": "master"}', '{"polars-bio": "v1.0.0"}', '{"x": "v1.0.0"}']
)  # fmt: skip
def test_pins_of_another_form_are_refused(pins, landing, tmp_path, monkeypatch):
    world, s = landing
    master = on_master(world, {"docs.md": "new\n"})
    job = Land(tmp_path, world, s, master, proposal(world, s, master))
    real = json.dumps
    monkeypatch.setattr(json, "dumps", lambda x, **kw: pins if x is job.pins else real(x, **kw))
    assert job.run() == 1 and world.head("polars-bio") == s.heads["polars-bio"]


# --- land-round ---

ANSWER = {
    "prs": {
        r: {"title": "Keep the last row", "problem": "The reader drops the last row.", "changes": ["Read on."]}
        for r in ("formats", "polars-bio")
    },
    "tests": [
        {"repo": "polars-bio", "kind": "python", "name": "test_rows", "file": "tests/test_rows.py", "crate": None}
    ],
    "siblings": [], "replies": [], "give_up": None,
}  # fmt: skip


def released(world, s, tag="v1.17.1"):
    """formats: its PR is merged and released, with the work of somebody else."""
    tree = world.clone("formats", s.heads["formats"])
    odd = "testing/data/näm e.txt"
    (tree / odd).parent.mkdir(parents=True, exist_ok=True)
    (tree / odd).write_bytes(b"\0\1binary")
    for path, text in {"src/other.rs": "pub fn other() {}\n", "Cargo.lock": "# other\n"}.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text)
    git("add", "--all", cwd=tree)
    git("commit", "--quiet", "-m", "release", cwd=tree)
    git("push", "--quiet", "origin", "HEAD:refs/heads/master", cwd=tree)
    return git("rev-parse", "HEAD", cwd=tree).strip()


class Round:
    """The job `round`: the files of admit and push, and its call."""

    def __init__(self, tmp_path, world, s, ends, head, answer, monkeypatch):
        self.dir, self.world, self.s = tmp_path / "round-job", world, s
        land, pushed = self.dir / "land", self.dir / "pushed"
        (land / "round/read").mkdir(parents=True)
        pushed.mkdir()
        (land / "set.json").write_text(json.dumps(to_json(s)))
        pins = {"formats": "v1.17.1"}
        (land / "land.json").write_text(json.dumps({"repo": "polars-bio", "master": "m", "pins": pins, "ends": ends}))
        (land / "run.json").write_text('{"repeat": 3, "crate": null}')
        (land / "round/fix.json").write_text(json.dumps(answer))
        (land / "round/findings.json").write_text("[]")
        (land / "round/read/script.py").write_text("raise SystemExit(0)\n")
        record = {
            "issue_repo": s.issue_repo, "number": s.number, "round": s.round, "prs": dict(s.prs),
            "heads": dict(s.heads) | {"polars-bio": head}, "lock": None, "pins": {}, "complete": True, "digest": None,
        }  # fmt: skip
        (pushed / "heads.json").write_text(json.dumps(record))
        monkeypatch.setattr(cli, "Pulls", lambda *a, **kw: pulls.Pulls(*a, **kw, remote=world.remote))

    def run(self):
        args = cli._parser().parse_args(["land-round", *(str(a) for a in (
            "--land", self.dir / "land", "--pushed", self.dir / "pushed", "--work", self.dir / "work",
            "--out", self.dir / "fix", "--record", self.dir / "heads/heads.json",
        ))])  # fmt: skip
        args.command(args, cli.Env(None, NOW, lambda s: None))

    def side(self, repo, parts):
        """The tree that fix_sources.sh makes, without its pins and lockfiles."""
        folder = self.dir / "fix/proofset" / repo
        tree = self.world.clone(repo, (folder / "commit").read_text().strip())
        for part in parts:
            patch = folder / f"{part}.patch"
            if patch.stat().st_size:
                subprocess.run(["git", "apply", patch], cwd=tree, env=git_env(), check=True)
        return {
            str(p.relative_to(tree)): p.read_bytes() for p in tree.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(tree).parts and p.name != "Cargo.lock"
        }  # fmt: skip

    def commit(self, repo, rev):
        tree = self.world.clone(repo, rev)
        return {
            str(p.relative_to(tree)): p.read_bytes() for p in tree.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(tree).parts and p.name != "Cargo.lock"
        }  # fmt: skip


@pytest.fixture
def round_job(landing, tmp_path, monkeypatch, outputs):
    world, s = landing
    tag = released(world, s)
    master = on_master(world, {"docs.md": "new\n", "tests/test_other.py": "def test_other():\n    pass\n"})
    moved = pulls.push_landing(world.pulls(), s, "polars-bio", master, NEW, proposal(world, s, master))
    job = Round(tmp_path, world, s, {"formats": tag, "polars-bio": s.heads["polars-bio"]}, moved, ANSWER, monkeypatch)
    job.tag, job.moved = tag, moved
    return job


def test_the_patches_reach_the_release_of_a_merged_repo_and_the_new_head_of_the_other(round_job, outputs):
    round_job.run()
    for repo, end in (("formats", round_job.tag), ("polars-bio", round_job.moved)):
        start, with_fix = round_job.side(repo, ["tests"]), round_job.side(repo, ["tests", "rest"])
        assert with_fix == round_job.commit(repo, end)
        base = round_job.commit(repo, round_job.s.base[repo])
        # Without the fix only files of tests differ from the starting point.
        changed = {p for p in start.keys() | base.keys() if start.get(p) != base.get(p)}
        assert changed and all(p.startswith(("tests/", "testing/", "datafusion/")) for p in changed)
        assert all("/tests/" in f"/{p}" or "/testing/" in f"/{p}" for p in changed)
        patches = [(round_job.dir / "fix/proofset" / repo / f"{x}.patch").read_bytes() for x in ("tests", "rest")]
        assert not any(b"Cargo.lock" in p for p in patches)
    found = outputs()
    assert found["wheels"] == "true"
    checks = json.loads(found["checks"])
    assert [(c["kind"], c["side"], c["repeat"]) for c in checks] == [
        ("script", "start", 3), ("python", "start", 1), ("script", "fix", 3), ("python", "fix", 1)
    ]  # fmt: skip
    assert (round_job.dir / "fix/read/script.py").is_file()


def test_the_proof_of_the_new_patches_counts_and_that_of_the_fix_round_does_not(round_job):
    round_job.run()
    s = round_job.s
    record = round_job.dir / "heads/heads.json"
    pushed = loop.read_heads(record, s)
    assert loop.landed_head(s, pushed) == ("polars-bio", round_job.moved)
    plan = json.loads((round_job.dir / "fix/plan.json").read_text())
    assert {p["patch"] for p in plan} == {pushed.digest} and {p["round"] for p in plan} == {s.round}
    assert pushed.digest != round_job.world.record()["digest"]
    assert "crate" not in plan[0]


def test_a_record_that_moves_another_head_makes_no_round(round_job):
    file = round_job.dir / "pushed/heads.json"
    heads = {"formats": sha("e"), "polars-bio": round_job.moved}
    file.write_text(json.dumps(json.loads(file.read_text()) | {"heads": heads}))
    with pytest.raises(cli.CommandError, match="no landing commit"):
        round_job.run()


def test_a_landing_commit_that_is_recorded_gets_its_proof_again(round_job):
    """`pulls land` returned the commit that the set has."""
    s = replace(round_job.s, heads=dict(round_job.s.heads) | {"polars-bio": round_job.moved}, merged={"formats": sha("3")})
    (round_job.dir / "land/set.json").write_text(json.dumps(to_json(s)))
    round_job.run()
    pushed = loop.read_heads(round_job.dir / "heads/heads.json", s)
    assert loop.landed_head(s, pushed) == ("polars-bio", round_job.moved) and pushed.digest


def test_a_fetch_that_fails_is_tried_again(round_job, monkeypatch):
    fetch, tries = pulls._Git.fetch, []

    def flaky(self, *commits):
        tries.append(1)
        if len(tries) < 3:
            raise pulls.GitError("git fetch failed")
        return fetch(self, *commits)

    monkeypatch.setattr(pulls._Git, "fetch", flaky)
    round_job.run()
    assert (round_job.dir / "fix/plan.json").is_file()
    shutil.rmtree(round_job.dir / "fix")
    monkeypatch.setattr(pulls._Git, "fetch", lambda self, *c: (_ for _ in ()).throw(pulls.GitError("git fetch failed")))
    with pytest.raises(cli.CommandError, match="git fetch failed"):
        round_job.run()


# --- the evidence comment ---


def test_the_evidence_says_that_it_ran_again_after_the_pins_moved(landing, tmp_path):
    world, s = landing
    s = replace(s, merged={"formats": sha("3")})
    files = {"set.json": to_json(s), "heads.json": world.record() | {"digest": DIGEST},
             "land.json": {"repo": "polars-bio", "pins": NEW, "master": "m", "ends": {}}}  # fmt: skip
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data))
    argv = ["--set", tmp_path / "set.json", "--record", tmp_path / "heads.json", "--land", tmp_path / "land.json",
            "--plan", tmp_path / "x", "--proof", tmp_path / "x", "--runs", tmp_path / "x",
            "--run-url", "https://example.org/1", "--login", LOGIN]  # fmt: skip
    assert evidence_main([str(a) for a in argv], world.hub) == 0
    for repo, n in s.prs.items():
        (text,) = [c["body"] for c in world.hub.comments[repo, n] if "## Evidence" in c["body"]]
        assert "Run again after the pins moved to formats v1.17.1." in text
        assert f"#{s.prs['formats']} (merged)" in text and f"#{s.prs['polars-bio']} (open)" in text
        assert "| Claude's review | not run again |" in text and "| Codex in polars-bio | not run again |" in text


@pytest.mark.parametrize("prs", [{"formats": 1}, {"formats": 1, "polars-bio": 999}, {}])
def test_the_evidence_goes_only_to_the_prs_of_the_set(prs, landing, tmp_path, capsys):
    """heads-2 is from a job that has no key."""
    world, s = landing
    heads = {repo: s.heads[repo] for repo in prs}
    files = {"set.json": to_json(s), "heads.json": world.record() | {"digest": DIGEST, "prs": prs, "heads": heads},
             "land.json": {"repo": "polars-bio", "pins": NEW, "master": "m", "ends": {}}}  # fmt: skip
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data))
    argv = ["--set", tmp_path / "set.json", "--record", tmp_path / "heads.json", "--land", tmp_path / "land.json",
            "--plan", tmp_path / "x", "--proof", tmp_path / "x", "--runs", tmp_path / "x",
            "--run-url", "https://example.org/1", "--login", LOGIN]  # fmt: skip
    writes = len(world.hub.writes)
    assert evidence_main([str(a) for a in argv], world.hub) == 1
    assert len(world.hub.writes) == writes and "other PRs" in capsys.readouterr().err


# --- land-finish ---


class Finish:
    def __init__(self, admit, tmp_path):
        self.admit, self.heads, self.proof = admit, tmp_path / "heads", tmp_path / "proof"
        self.started = admit.s.started

    def pushed(self, name="heads-2", digest=DIGEST, head=sha("cd")):
        s = self.admit.s
        data = {
            "issue_repo": "formats", "number": 299, "round": s.round, "prs": dict(s.prs),
            "heads": dict(s.heads) | {"polars-bio": head}, "complete": True, "digest": digest,
        }  # fmt: skip
        self.write(self.heads / name / "heads.json", json.dumps(data))
        return head

    def write(self, file, text):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def run(self):
        args = cli._parser().parse_args([
            "land-finish", "--repo", "formats", "--number", "299", "--started", cli._microseconds(self.started),
            "--heads", str(self.heads), "--proof", str(self.proof),
        ])  # fmt: skip
        args.command(args, cli.Env(None, self.admit.sim.world.clock, lambda s: None))


@pytest.fixture
def finish(admit, tmp_path):
    return Finish(admit, tmp_path)


def proven(finish):
    return lambda folder, s, pushed: "passed" if folder == finish.proof and pushed.digest == DIGEST else "missing"


def test_a_landing_that_worked_goes_on_to_the_queue(finish, monkeypatch):
    head = finish.pushed()
    finish.pushed("heads-1", digest=None)
    monkeypatch.setattr(loop, "landing_evidence", proven(finish))
    finish.run()
    s = finish.admit.s
    assert (s.heads["polars-bio"], s.landed, s.evidence) == (head, {"polars-bio": head}, "passed")
    assert (s.started, s.attempts, s.status) == (None, 0, "landing")
    pr = finish.admit.sim.world.prs["polars-bio", 542]
    pr.head, pr.pins = head, {"formats": "v1.17.2"}
    finish.admit.sim.scan(go_on=False)
    assert finish.admit.sim.log[-1] == (299, "enqueue")


def test_a_landing_without_its_proof_is_recorded_as_not_proven(finish):
    head = finish.pushed("heads-1", digest=None)
    finish.run()
    assert finish.admit.s.landed == {"polars-bio": head} and finish.admit.s.evidence == "missing"
    assert finish.admit.s.attempts == 1


def test_a_landing_whose_proof_was_lost_lands_after_another_run(finish, monkeypatch, outputs):
    """The job `round` lost its network after the push (review of task 7, probe2)."""
    admit = finish.admit
    sim, head = admit.sim, finish.pushed("heads-1", digest=None)
    finish.run()
    pr = sim.world.prs["polars-bio", 542]
    pr.head, pr.pins = head, {"formats": "v1.17.2"}
    sim.due = None
    sim.scan()
    # The scan starts land.yml again, and its first job finds the same reason.
    assert sim.due == 299 and admit.s.status == "landing" and admit.s.attempts == 2
    assert admit.run()["start"] == "true"
    assert admit.file("set.json")["heads"]["polars-bio"] == head
    # `pulls land` returns the same commit, so no head moves. This time the proof is made.
    shutil.rmtree(finish.heads)
    finish.started = admit.s.started
    finish.pushed("heads-1", digest=None, head=head)
    finish.pushed(head=head)
    monkeypatch.setattr(loop, "landing_evidence", proven(finish))
    finish.run()
    assert (admit.s.evidence, admit.s.attempts, admit.s.heads["polars-bio"]) == ("passed", 0, head)
    sim.run(6)
    assert sim.status()[299] == "closed"


def test_a_single_artifact_is_not_in_a_folder_of_its_own(finish):
    head = finish.pushed("")
    finish.run()
    assert finish.admit.s.landed == {"polars-bio": head}


def test_a_conflict_becomes_the_problem_of_the_landing(finish):
    finish.write(finish.heads / "problem.txt", "the PR in polars-bio conflicts with master in `src/lib.rs`\n")
    finish.run()
    s = finish.admit.s
    assert s.land_problem == "the PR in polars-bio conflicts with master in `src/lib.rs`" and s.started is None
    finish.admit.sim.scan()
    assert finish.admit.s.status == "needs_human" and "`src/lib.rs`" in finish.admit.sim.said(299)[-1]


def test_a_problem_is_one_plain_line(finish):
    finish.write(finish.heads / "heads-1/problem.txt", "a\n::error::b\x1b[31m\u202e " + "x" * 5000)
    finish.run()
    text = finish.admit.s.land_problem
    assert text.startswith("a ::error::b[31m x") and len(text) <= 1500 and text.isprintable()


def test_a_run_that_knows_nothing_about_the_pr_leaves_the_record_as_it_is(finish):
    """crates.io or GitHub did not answer: the next scan counts the run as lost and starts another."""
    before = finish.admit.s
    finish.run()
    assert finish.admit.s == before and before.started is not None


def test_a_head_that_was_pushed_before_the_stop_is_recorded(finish):
    head = finish.pushed()
    finish.admit.change(stopping="the approval is gone")
    finish.run()
    assert finish.admit.s.landed == {"polars-bio": head} and finish.admit.s.stopping
    finish.admit.change(status="needs_human", stopped_in="landing", started=finish.started, landed={})
    finish.run()
    assert finish.admit.s.status == "needs_human" and finish.admit.s.heads["polars-bio"] == head


def test_the_finish_of_another_run_changes_nothing(finish):
    finish.pushed()
    finish.admit.change(started=finish.started + MINUTE)
    before = finish.admit.s
    finish.run()
    assert finish.admit.s == before


# --- sets and sets-steps ---


def scan_job(monkeypatch, tmp_path, landing):
    """The commands `sets` and `sets-checks` on the simulated world. Returns what was planned."""
    sim = Waiting(approved=(299,))
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.setenv("LANDING_ENABLED", "true" if landing else "false")
    monkeypatch.setattr(loop, "Reader", lambda *a: sim.world)
    monkeypatch.setattr(cli, "load_config", lambda file: CONFIG)
    monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: list(sim.sets)))
    monkeypatch.setattr(cli, "_update_sets", lambda env, change: setattr(sim, "sets", change(list(sim.sets))))
    monkeypatch.setattr(cli, "_read_bump", lambda env: (None, False))  # test_bump.py has the bump
    seen = []

    def due(r, sets, config, b, queue=None):
        seen.append((r, list(sets)))
        return [loop.Report("formats", sha("a"), loop.APPROVAL_CHECK, "failure", "no")], ["a line"]

    monkeypatch.setattr(loop, "due_checks", due)
    for argv in (["sets", "--plan", "steps/plan.json"], ["sets-checks", "--out", "steps/checks.json"]):
        args = cli._parser().parse_args([*argv[:2], str(tmp_path / argv[2])])
        args.command(args, cli.Env(None, sim.world.clock, lambda s: None))
    return sim, seen, loop.actions_from_json((tmp_path / "steps/plan.json").read_text())


def test_the_scan_lands_only_while_landing_is_on(monkeypatch, tmp_path, outputs):
    sim, seen, actions = scan_job(monkeypatch, tmp_path, landing=True)
    assert [a.step for a in actions] == ["approve"] and outputs() == {"steps": "true", "due": "true"}
    sim, seen, actions = scan_job(monkeypatch, tmp_path, landing=False)
    assert actions == []
    # The checks are reported all the same, on the sets as they are after this scan.
    assert seen == [(sim.world, sim.sets)] and outputs() == {"steps": "false", "due": "true"}
    assert len(loop.reports_from_json((tmp_path / "steps/checks.json").read_text())) == 1


def test_no_check_is_read_while_the_pipeline_is_off(monkeypatch, tmp_path, outputs):
    scan_job(monkeypatch, tmp_path, landing=False)
    outputs()
    monkeypatch.setenv("PIPELINE_ENABLED", "false")
    monkeypatch.setattr(loop, "due_checks", lambda *a: pytest.fail("read"))
    args = cli._parser().parse_args(["sets-checks", "--out", str(tmp_path / "off/checks.json")])
    args.command(args, cli.Env(None, NOW, lambda s: None))
    assert outputs() == {} and not (tmp_path / "off/checks.json").exists()


def test_an_error_in_the_checks_leaves_no_file_and_the_steps_are_there(monkeypatch, tmp_path, outputs):
    scan_job(monkeypatch, tmp_path, landing=True)
    (tmp_path / "steps/checks.json").unlink()
    outputs()

    def broken(*a):
        raise RuntimeError("whatever")

    monkeypatch.setattr(loop, "due_checks", broken)
    args = cli._parser().parse_args(["sets-checks", "--out", str(tmp_path / "steps/checks.json")])
    with pytest.raises(RuntimeError):
        args.command(args, cli.Env(None, NOW, lambda s: None))
    assert outputs() == {} and [p.name for p in (tmp_path / "steps").iterdir()] == ["plan.json"]


@pytest.mark.parametrize("checks", ["", '[{"repo": ', "[1]", '"x"', "broken"])
def test_checks_that_cannot_be_reported_cost_none_of_the_steps(checks, monkeypatch, tmp_path, capsys):
    sim = LandSim(approved=(299,))
    sim.scan()
    f = loop.read_facts(sim.world, sim.set_of(299), CONFIG, sim.world.clock, landing=True).facts
    queue = loop._step_action(sim.set_of(299), "enqueue", "green", f, CONFIG, False)
    plan, file, done = tmp_path / "plan.json", tmp_path / "checks.json", tmp_path / "done.json"
    plan.write_text(loop.actions_json([queue]))
    file.write_text(checks)
    if checks == "broken":
        file.write_text(loop.reports_json([loop.Report("formats", sha("a"), loop.APPROVAL_CHECK, "success", "ok")]))
        sim.writer.hub.report_check = lambda r: {}["a secret"]
    monkeypatch.setattr(loop, "Writer", lambda *a: sim.writer)
    monkeypatch.setattr(cli, "load_config", lambda file: CONFIG)
    monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: list(sim.sets)))
    args = cli._parser().parse_args(
        ["sets-steps", "--plan", str(plan), "--checks", str(file), "--done", str(done), "--login", APP]
    )
    args.command(args, cli.Env(None, sim.world.clock, lambda s: None))
    assert json.loads(done.read_text()) == {"done": [0], "errors": {}}
    out = capsys.readouterr().out
    assert "No checks" in out and "secret" not in out


def test_the_checks_are_reported_before_a_pr_is_queued_and_the_steps_are_compared(monkeypatch, tmp_path, capsys):
    sim = LandSim(approved=(299,))
    sim.scan()
    s = sim.set_of(299)
    f = loop.read_facts(sim.world, s, CONFIG, sim.world.clock, landing=True).facts
    queue = loop._step_action(s, "enqueue", "green", f, CONFIG, False)
    other = replace(queue, set=queue.set | {"heads": dict(s.heads) | {"polars-bio": sha("e")}})
    plan, checks, done = tmp_path / "plan.json", tmp_path / "checks.json", tmp_path / "done.json"
    plan.write_text(loop.actions_json([other, queue]))
    checks.write_text(loop.reports_json([loop.Report("formats", s.heads["formats"], loop.APPROVAL_CHECK, "success", "ok")]))
    order = []
    hub = sim.writer.hub
    hub.report_check = lambda r: order.append(("report", r.commit))
    enqueue = hub.enqueue
    hub.enqueue = lambda node, head: (order.append(("queue", head)), enqueue(node, head))
    monkeypatch.setattr(loop, "Writer", lambda *a: sim.writer)
    monkeypatch.setattr(cli, "load_config", lambda file: CONFIG)
    read = []
    monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: read.append(1) or list(sim.sets)))
    args = cli._parser().parse_args(
        ["sets-steps", "--plan", str(plan), "--checks", str(checks), "--done", str(done), "--login", APP]
    )
    args.command(args, cli.Env(None, sim.world.clock, lambda s: None))
    assert order == [("report", s.heads["formats"]), ("queue", s.heads["formats"])] and read == [1]
    assert json.loads(done.read_text()) == {"done": [1], "errors": {}}
    assert "left out" in capsys.readouterr().out
