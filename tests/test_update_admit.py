"""fix-admit with real git: an update of a set, and a round whose PR conflicts with master."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from bugpipe import cli, loop, pulls, rounds
from bugpipe.github import MergeState
from bugpipe.sets import from_json, to_json
from source_repo import git
from test_land_merge import on_master
from test_land_merge import world as world  # noqa: PLC0414  a fixture
from test_pulls import FIXES, a_set, answer, publish
from test_pulls import world as start_world  # noqa: F401  the fixture below that one
from test_update import newest, release

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


class FakeSets:
    saved: list = []

    def __init__(self, repo=None, runner=None):
        pass

    def load_sets(self):
        return list(FakeSets.saved)

    def save_sets(self, sets):
        FakeSets.saved = list(sets)


@pytest.fixture
def admit(world, tmp_path, monkeypatch):
    """A set whose round 1 was pushed, with the artifacts of that run."""
    s = replace(a_set(world), issue_repo="polars-bio")
    patches = {r: world.patch(r, FIXES[r]) for r in ("formats", "polars-bio")}
    s = publish(world, s, answer(patches), patches)
    s = replace(s, status="reviewing", updating=True, started=NOW, attempts=1, fix_run=5, evidence="passed")
    FakeSets.saved = [s]
    raw = json.dumps({"replies": [{"id": "x", "status": "fixed", "reason": "y"}]})
    state = SimpleNamespace(mergeable=[False], slept=[], s=s, world=world, plans=[])

    class Reader:
        def __init__(self, *a, **k):
            pass

        def newest(self, repo):
            return newest(world)[repo]

        def pull(self, repo, n):
            return SimpleNamespace(head=world.head(repo))

        def merge_state(self, repo, n):
            found = state.mergeable.pop(0) if len(state.mergeable) > 1 else state.mergeable[0]
            return MergeState(False, found, None, None, ())

        def artifact(self, run, name, folder):
            if run != 5:
                return False
            if name == "input":
                (folder / "meta").mkdir(parents=True)
                (folder / "meta/run.json").write_text('{"repeat": 2, "crate": null}')
                return True
            assert name == "fix"
            (folder / "patches").mkdir(parents=True)
            (folder / "read").mkdir()
            (folder / "read/script.py").write_text("raise SystemExit(42)\n")
            (folder / "fix.json").write_text(raw)
            (folder / "set.json").write_text(json.dumps(to_json(replace(s, updating=False))))
            for repo, patch in patches.items():
                (folder / "patches" / f"{repo}.patch").write_bytes(patch.read_bytes())
            return True

    real = pulls.Pulls

    def local(config, login, runner, **kw):
        return real(config, login, runner, **kw, remote=world.remote)

    output = tmp_path / "output"
    output.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    monkeypatch.setattr(cli, "Sets", FakeSets)
    monkeypatch.setattr(cli, "Pulls", local)
    monkeypatch.setattr(loop, "Reader", Reader)
    issue = SimpleNamespace(is_moved=False, is_pull_request=False, is_open=True, is_locked=False,
                            labels=["confirmed", "size:S"])  # fmt: skip
    monkeypatch.setattr(cli, "GitHub", lambda *a, **k: SimpleNamespace(issue=lambda *a: issue))
    monkeypatch.setattr(cli, "_newest_wheels", lambda *a: False)
    # The answer and its plan have tests of their own; here it matters what they are given.
    given = answer(patches)

    def check_fix(s, raw, findings, files, clean, hidden=0):
        assert json.loads(raw)["replies"] == [] and findings == []
        facts = {}
        for repo, patch in files.items():
            facts[repo] = rounds.check_patch(repo, patch, clean / repo, "M")
        state.checked = {r: p.read_bytes() for r, p in files.items()}
        return rounds.Checked("fix", "checked", "M", given, facts)

    monkeypatch.setattr(rounds, "check_fix", check_fix)
    monkeypatch.setattr(rounds, "proof_plan", lambda s, *a: state.plans.append(s) or [])
    monkeypatch.setattr(rounds, "needs_wheels", lambda *a: True)

    def run(*flags):
        out = tmp_path / "input"
        argv = ["fix-admit", "--repo", "polars-bio", "--number", "7", "--out", str(out), "--round",
                str(tmp_path / "round"), "--wheels", str(tmp_path / "w"), "--login", "bot", *flags]  # fmt: skip
        code = cli.main(argv, runner=None, now=NOW, sleep=state.slept.append)  # type: ignore[arg-type]
        found = dict(line.split("=", 1) for line in output.read_text().splitlines())
        output.write_text("")
        return code, found

    state.run, state.out, state.round = run, tmp_path / "input", tmp_path / "round"
    return state


def saved():
    (s,) = FakeSets.saved
    return s


def test_an_update_makes_the_artifact_of_a_round_on_the_newest_master(admit):
    release(admit.world)
    code, found = admit.run("--update")
    assert code == 0
    assert (found["start"], found["update"], found["build"], found["size"]) == ("true", "true", "true", "m")
    s = from_json(json.loads((admit.round / "set.json").read_text()))
    assert s.base == newest(admit.world) and s.updating and s.round == 1
    assert {p.name for p in (admit.round / "patches").iterdir()} == {"formats.patch", "polars-bio.patch"}
    commit = (admit.round / "proofset/polars-bio/commit").read_text().strip()
    assert commit == s.base["polars-bio"]  # the proof compares this commit without the fix and with it
    assert json.loads((admit.out / "meta/run.json").read_text()) == {"repeat": 2, "crate": None}
    # The record keeps the old base until something is pushed.
    assert saved() == admit.s


def conflict(world, **kw):
    return on_master(world, {"polars_bio/__init__.py": "master's\n"}, **kw)


def test_a_conflict_ends_the_update_and_the_set_knows_the_files(admit):
    conflict(admit.world)
    code, found = admit.run("--update")
    assert code == 0 and found == {"start": "false"} and not admit.round.exists()
    s = saved()
    assert (s.conflicts, s.updating, s.started, s.status) == (("polars-bio polars_bio/__init__.py",), False, None, "reviewing")
    assert s.base == admit.s.base


def test_a_conflict_that_no_file_can_show_goes_to_a_person(admit, monkeypatch):
    on_master(admit.world, {"x": "x\n"}, edit=lambda tree: (tree / "polars_bio/__init__.py").unlink())
    code, found = admit.run("--update")
    assert code == 0 and (found["start"], found["refused"], found["refusal"]) == ("false", "true", "conflict")
    handed = admit.out / "set"
    labels, texts = [], []
    writer = SimpleNamespace(
        add_labels=lambda repo, n, names: labels.append((repo, names)),
        comment_once=lambda repo, n, key, text: texts.append(text),
    )
    monkeypatch.setattr(loop, "Writer", lambda *a: writer)
    argv = ["fix-tell", "--round", str(handed), "--result", "conflict", "--login", "bot"]
    assert cli.main(argv, runner=None, now=NOW) == 0  # type: ignore[arg-type]
    assert "`polars-bio polars_bio/__init__.py`" in texts[0] and ("polars-bio", ["needs-human"]) in labels
    argv = ["fix-refused", "--repo", "polars-bio", "--number", "7", "--started", found["started"], "--handed", "true"]
    assert cli.main(argv, runner=None, now=NOW) == 0  # type: ignore[arg-type]
    assert (saved().status, saved().stopped_in) == ("needs_human", "reviewing")


def hand_over(admit, monkeypatch, found):
    """What the jobs `refuse` and `refused` do with the artifact. Returns the comment."""
    labels, texts = [], []
    writer = SimpleNamespace(
        add_labels=lambda repo, n, names: labels.append((repo, names)),
        comment_once=lambda repo, n, key, text: texts.append(text),
    )
    monkeypatch.setattr(loop, "Writer", lambda *a: writer)
    argv = ["fix-tell", "--round", str(admit.out / "set"), "--result", found["refusal"], "--login", "bot"]
    assert cli.main(argv, runner=None, now=NOW) == 0  # type: ignore[arg-type]
    assert ("polars-bio", ["needs-human"]) in labels
    argv = ["fix-refused", "--repo", "polars-bio", "--number", "7", "--started", found["started"], "--handed", "true"]
    assert cli.main(argv, runner=None, now=NOW) == 0  # type: ignore[arg-type]
    (text,) = texts
    return text


def refusing(result, reason):
    return lambda s, *a, **k: rounds.Checked(result, reason, "M")


@pytest.mark.parametrize(
    "result, reason",
    [("refused", "a fix may not change a version number"), ("too_large", "450 changed lines need size L")],
)
def test_an_update_that_the_checks_refuse_goes_to_a_person_at_once_with_the_cause(admit, monkeypatch, result, reason):
    release(admit.world)
    monkeypatch.setattr(rounds, "check_fix", refusing(result, reason))
    code, found = admit.run("--update")
    assert code == 0 and (found["start"], found["refused"], found["refusal"]) == ("false", "true", "update")
    assert not admit.round.exists()
    text = hand_over(admit, monkeypatch, found)
    assert reason in text and "in a row" not in text
    assert (saved().status, saved().stopped_in, saved().started) == ("needs_human", "reviewing", None)


def test_the_cause_names_the_repo_whose_fix_master_has_already(admit, monkeypatch):
    on_master(admit.world, FIXES["formats"], repo="formats")
    code, found = admit.run("--update")
    assert code == 0 and found["refusal"] == "update"
    assert "master already has all of the fix in formats" in hand_over(admit, monkeypatch, found)


def test_the_cause_is_short_and_shown_as_plain_text(admit, monkeypatch):
    release(admit.world)
    monkeypatch.setattr(rounds, "check_fix", refusing("refused", "@codex <img src=x> #1 " + "x" * 5_000))
    _, found = admit.run("--update")
    text = hand_over(admit, monkeypatch, found)
    assert "@codex" not in text and "<img" not in text and "#1 " not in text
    assert text.count("x") < 700


def test_an_update_that_gets_no_answer_is_tried_again(admit, monkeypatch):
    release(admit.world)

    def down(*a, **k):
        raise pulls.GitError("git fetch failed in formats")

    monkeypatch.setattr(pulls._Git, "fetch", down)
    code, found = admit.run("--update")
    assert code != 0 and "refused" not in found and saved() == admit.s
    assert admit.slept == [15, 30]


def test_github_is_asked_again_while_it_does_not_know(admit):
    release(admit.world)
    admit.mergeable = [None, None, False]
    _, found = admit.run("--update")
    assert found["update"] == "true" and admit.slept == [5, 15]


def test_nothing_is_made_if_github_can_merge_the_prs(admit):
    admit.mergeable = [True]
    _, found = admit.run("--update")
    assert found == {"start": "false"}
    assert (saved().updating, saved().started, saved().attempts) == (False, None, 1)


def test_an_update_by_hand_or_as_a_dry_run_is_refused(admit):
    for flag in ("--manual", "--dry-run"):
        _, found = admit.run("--update", flag)
        assert found == {"start": "false"} and saved() == admit.s


@pytest.fixture
def a_round(admit, monkeypatch, world):
    s = replace(admit.s, status="fixing", updating=False, round=2)
    FakeSets.saved = [s]
    admit.s = s
    monkeypatch.setattr(cli, "_report", lambda *a: json.dumps({"body": "x", "comments": []}))
    monkeypatch.setattr(cli, "_triage_files", lambda *a: ["polars-bio"])
    monkeypatch.setattr(rounds, "round_findings", lambda *a: [])
    hub = cli.GitHub()
    monkeypatch.setattr(cli, "GitHub", lambda *a, **k: SimpleNamespace(issue=hub.issue, comments=lambda *a: []))
    return admit


def test_a_round_without_a_conflict_is_as_before(a_round):
    a_round.mergeable = [True]
    release(a_round.world)
    code, found = a_round.run()
    assert code == 0 and found["start"] == "true" and "update" not in found
    s = from_json(json.loads((a_round.out / "set/set.json").read_text()))
    assert s == a_round.s == saved()
    assert "conflicts" not in json.loads((a_round.out / "case/set.json").read_text())


def test_a_round_with_a_conflict_in_pins_starts_from_the_newest_master(a_round):
    release(a_round.world)
    _, found = a_round.run()
    s = from_json(json.loads((a_round.out / "set/set.json").read_text()))
    assert found["start"] == "true" and s.base == newest(a_round.world) and s.conflicts == ()
    assert saved().base == a_round.s.base


def test_a_round_with_another_conflict_gives_claude_the_marks_and_the_names(a_round):
    conflict(a_round.world)
    _, found = a_round.run()
    case = a_round.out / "case"
    assert found["start"] == "true"
    assert json.loads((case / "set.json").read_text())["conflicts"] == [
        {"repo": "polars-bio", "file": "polars_bio/__init__.py"}
    ]
    assert b"+<<<<<<< " in (case / "patch/polars-bio.patch").read_bytes()
    name = ("polars-bio polars_bio/__init__.py",)
    assert from_json(json.loads((a_round.out / "set/set.json").read_text())).conflicts == name == saved().conflicts
    assert saved().started == NOW


def test_a_round_with_a_conflict_that_no_file_can_show_is_refused(a_round):
    on_master(a_round.world, {"x": "x\n"}, edit=lambda tree: (tree / "polars_bio/__init__.py").unlink())
    _, found = a_round.run()
    assert (found["start"], found["refused"], found["refusal"]) == ("false", "true", "conflict")
    s = from_json(json.loads((a_round.out / "set/set.json").read_text()))
    assert s.conflicts == ("polars-bio polars_bio/__init__.py",)


@pytest.mark.parametrize("make", [conflict, release])
def test_a_dry_run_gets_the_base_that_its_patches_start_from(a_round, make):
    make(a_round.world)
    before = replace(a_round.s, status="reviewing", started=None)  # a person starts it, with no run under way
    FakeSets.saved = [before]
    code, found = a_round.run("--dry-run")
    s = from_json(json.loads((a_round.out / "set/set.json").read_text()))
    assert code == 0 and found["start"] == "true" and s.base == newest(a_round.world)
    named = json.loads((a_round.out / "case/set.json").read_text()).get("conflicts", [])
    assert [f"{x['repo']} {x['file']}" for x in named] == list(s.conflicts)
    tree = a_round.world.clone("polars-bio", s.base["polars-bio"])
    git("apply", a_round.out / "case/patch/polars-bio.patch", cwd=tree)  # as fix_workspace.sh does
    assert saved() == before


NAME = ("polars-bio polars_bio/__init__.py",)


def test_a_recorded_conflict_needs_no_answer_of_github(a_round):
    conflict(a_round.world)
    FakeSets.saved = [replace(a_round.s, conflicts=NAME)]
    a_round.mergeable = [None]
    _, found = a_round.run()
    s = from_json(json.loads((a_round.out / "set/set.json").read_text()))
    assert found["start"] == "true" and a_round.slept == []
    assert s.base == newest(a_round.world) and s.conflicts == NAME == saved().conflicts
    assert b"+<<<<<<< " in (a_round.out / "case/patch/polars-bio.patch").read_bytes()


def test_the_names_of_a_conflict_go_if_the_patches_were_not_moved(a_round, monkeypatch):
    FakeSets.saved = [replace(a_round.s, conflicts=NAME)]
    monkeypatch.setattr(cli, "_carried", lambda *a: None)
    a_round.run()
    s = from_json(json.loads((a_round.out / "set/set.json").read_text()))
    assert s.conflicts == () == saved().conflicts and s.base == a_round.s.base
    assert "conflicts" not in json.loads((a_round.out / "case/set.json").read_text())
