"""When the scan brings a set in work up to date with master, and how that ends."""

import json
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from bugpipe import cli, loop, rounds
from bugpipe.github import MergeState
from bugpipe.sets import PUSH_REFUSALS, after, from_json, new_set, next_step, run_ended, to_json
from test_loop import BASE, CONFIG, DIGEST, NOW, Pr, Sim, World, check, proof_files, sha

FILE = "polars-bio src/seq_plugin.rs"
NEW = {"polars-bio": "1" * 40, "formats": "2" * 40, "functions": "3" * 40}


class Merging(World):
    """GitHub that cannot merge a head made on an older master, and starts no CI for it."""

    def __init__(self):
        super().__init__()
        self.master = dict(BASE)
        self.on = {}  # head -> commit of master that it has
        self.unknown = False
        self.asked = []

    def newest(self, repo):
        return self.master[repo]

    def merge_state(self, repo, n):
        self.asked.append(repo)
        head = self.prs[repo].head
        fits = repo != "polars-bio" or self.on.get(head, BASE[repo]) == self.master[repo]
        return MergeState(False, None if self.unknown else fits, None, None, ())


class Updating(Sim):
    """With the run that fix.yml makes for an update. `conflict`: the files that it finds."""

    def __init__(self, world, findings, conflict=(), lose=0):
        super().__init__(world, findings)
        self.conflict, self.lose, self.updates, self.land_in_round = conflict, lose, 0, None

    def fix_run(self):
        s = self.the_set()
        if s.updating:
            return self.update_run(s)
        self.base = dict(self.world.master)
        if s.round == self.land_in_round:  # a landing of another set moves master while this round runs
            self.world.master = dict(NEW)
        super().fix_run()
        for repo, head in self.the_set().heads.items():
            self.world.on[head] = self.base[repo]
        self.no_ci_for_conflicts()

    def proven(self, s, prs, heads):
        """By the real check, of a proof on the base of this run, while the record has the old one."""
        with tempfile.TemporaryDirectory() as temp:
            for name, text in proof_files(replace(s, base=self.base)).items():
                (Path(temp) / name).write_text(text)
            pushed = loop.Pushed(prs, heads, DIGEST, True, self.base)
            return {"holds": loop.proof_holds(Path(temp), s, pushed), "base": self.base}

    def no_ci_for_conflicts(self):
        p = self.world.prs["polars-bio"]
        if self.world.on[p.head] != self.world.master["polars-bio"]:
            self.world.checks_of[p.head] = []

    def update_run(self, s):
        w = self.world
        self.updates += 1
        _, admitted = rounds.admit_fix(
            self.sets, "functions", 345, manual=False, size=None, base=None, config=CONFIG, now=self.clock, update=True
        )
        assert admitted.s is not None, admitted.reason
        w.run(loop.FIX, loop.fix_title("functions", 345), self.clock)
        if self.lose:
            self.lose -= 1
            return
        if self.conflict:
            self.sets = rounds.update_conflicts(
                self.sets, "functions", 345, started=s.started, conflicts=self.conflict, now=self.clock
            )
            return
        heads = {r: sha(f"{r}-{self.updates}-{s.round}") for r in s.prs}
        for repo, head in heads.items():
            w.prs[repo].head, w.prs[repo].draft = head, True  # as every push, see `_pull_request`
            w.on[head] = w.master[repo]
            w.checks_of[head] = [check("rust_tests", started=self.clock)]
        self.base = dict(w.master)
        self.sets = rounds.finish_fix(
            self.sets, "functions", 345, started=s.started, run=7, result="fix", record=(dict(s.prs), heads),
            size="S", told=False, config=CONFIG, now=self.clock, **self.proven(s, dict(s.prs), heads),
        )  # fmt: skip


def run(sim, scans=12, until="ready"):
    for _ in range(scans):
        sim.scan([("functions", 345, "S")] if not sim.sets else ())
        sim.full_ci()
        if sim.the_set().status == until:
            return
    raise AssertionError((sim.the_set().status, sim.steps))


def test_a_landing_moves_the_pins_while_another_set_is_in_round_2():
    world = Merging()
    sim = Updating(world, [1, 0, 0])
    sim.land_in_round = 2
    run(sim)
    s = sim.the_set()
    assert (sim.updates, s.round, s.base) == (1, 2, NEW)
    assert len(s.fix_starts) == 2  # the update does not count as a round, nor in the limit of the day
    assert sim.steps.count("start_update") == 1 and "hand_over" not in sim.steps
    assert (s.updating, s.conflicts) == (False, ())


def reviewing(world=None, **kw):
    s = new_set("functions", 345, "S", BASE, NOW)
    prs, heads = {"functions": 400, "polars-bio": 600}, {"functions": sha("f1"), "polars-bio": sha("p1")}
    return replace(s, status="reviewing", prs=prs, heads=heads, evidence="passed", updated=NOW, fix_run=1, started=None, **kw)


def conflicted():
    world = Merging()
    s = reviewing()
    world.prs = {r: Pr(n, s.heads[r]) for r, n in s.prs.items()}
    world.checks_of[s.heads["functions"]] = [check("rust_tests")]
    world.master = dict(NEW)
    return world, s


def test_only_a_ci_that_never_started_makes_the_scan_ask_and_update():
    world, s = conflicted()
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    assert world.asked == ["polars-bio"]  # one call, for the PR without CI
    assert facts.conflicting == {"polars-bio"}
    assert next_step(s, facts, CONFIG, NOW)[0] == "start_update"
    assert loop.facts_from_json(loop.facts_json(facts)) == facts
    # Not known yet: the next scan looks again, and nothing is counted.
    world.unknown = True
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    assert facts.conflicting == frozenset() and next_step(s, facts, CONFIG, NOW)[0] == "start_review"
    # With a CI there is no call at all.
    world.asked.clear()
    world.checks_of[s.heads["polars-bio"]] = [check("linux", status="in_progress", conclusion=None)]
    assert loop.read_facts(world, s, CONFIG, NOW).facts.conflicting == frozenset() and world.asked == []


@pytest.mark.parametrize("status", ["fixing", "ready", "needs_human", "landing"])
def test_other_sets_are_not_updated(status):
    world, s = conflicted()
    s = replace(s, status=status)
    if status == "landing":
        s = replace(s, approved=dict(s.heads), approved_at=NOW)
    if status == "fixing":
        s = replace(s, round=2)
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    assert facts.conflicting == frozenset()
    assert next_step(s, replace(facts, land=None), CONFIG, NOW)[0] != "start_update"


def test_the_full_ci_that_never_started_is_seen_too():
    world, s = conflicted()
    s = replace(s, status="full_ci")
    for p in world.prs.values():
        p.draft, p.ready_at = False, NOW
    world.checks_of[s.heads["polars-bio"]] = [check("short", started=NOW - timedelta(hours=1))]
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    step, _ = next_step(s, facts, CONFIG, NOW)
    assert step == "start_update"
    before, s = s, after(s, step, facts, CONFIG, NOW)
    assert (s.status, s.updating, s.started, s.fix_starts) == ("full_ci", True, NOW, before.fix_starts)
    done = run_ended(s, NOW, s.prs, {r: "9" * 40 for r in s.prs}, base=NEW)
    # The push put the PRs back to draft, and a draft has no full CI: `mark_ready` must come again.
    assert (done.status, done.updating, done.base) == ("reviewing", False, NEW)
    stopped = replace(s, status="needs_human", stopped_in="full_ci")  # a person stopped it during the run
    done = run_ended(stopped, NOW, s.prs, {r: "9" * 40 for r in s.prs}, base=NEW)
    assert (done.status, done.stopped_in) == ("needs_human", "reviewing")
    # Not before the last push of the update: only then is it over.
    part = run_ended(s, NOW, s.prs, {r: "9" * 40 for r in s.prs}, base=NEW, complete=False)
    assert (part.status, part.updating) == ("full_ci", True)


def test_an_update_in_full_ci_ends_in_ready_without_a_person():
    """A landing moves the pins of master after the PRs became ready, before their full CI started."""
    world = Merging()
    sim = Updating(world, [0, 0])
    for _ in range(12):
        sim.scan([("functions", 345, "S")] if not sim.sets else ())
        if sim.the_set().status == "full_ci":
            break
    world.master = dict(NEW)
    sim.no_ci_for_conflicts()
    run(sim)
    assert sim.updates == 1 and "hand_over" not in sim.steps
    assert sim.steps.count("mark_ready") == 2
    assert not any(p.draft for p in world.prs.values())


def test_heads_that_a_running_update_pushed_are_no_stranger_s():
    world, s = conflicted()
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    s = after(s, "start_update", facts, CONFIG, NOW)
    moved = replace(facts, heads=dict(s.heads) | {"functions": "9" * 40}, running=True)
    assert next_step(s, moved, CONFIG, NOW)[0] == "wait"
    # The record was lost: the next update pushes on top, but not on a commit of a person.
    late = NOW + timedelta(hours=1)
    assert next_step(s, replace(moved, running=False, unrecorded=frozenset({"functions"})), CONFIG, late)[0] == "start_update"
    assert next_step(s, replace(moved, running=False), CONFIG, late)[0] == "hand_over"


def test_the_scan_reads_whose_the_commits_of_a_lost_update_are(monkeypatch):
    world, s = conflicted()
    asked = []
    monkeypatch.setattr(world, "unrecorded", lambda s, repo, head: asked.append(repo) or True, raising=False)
    world.prs["functions"].head = "9" * 40
    assert loop.read_facts(world, s, CONFIG, NOW).facts.unrecorded == frozenset() and asked == []
    s = replace(s, updating=True)
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    assert facts.unrecorded == {"functions"} and asked == ["functions"]
    assert next_step(s, facts, CONFIG, NOW)[0] == "start_update"


def test_three_lost_updates_hand_the_set_over():
    sim = Updating(Merging(), [0, 0, 0, 0], lose=9)
    sim.land_in_round = 1
    run(sim, 40, "needs_human")
    assert sim.updates == 3 and sim.the_set().round == 1


def end(s, refused="", **kw):
    """The record after a run of fix.yml whose push job wrote `refused`."""
    (done,) = rounds.finish_fix(
        [s], "functions", 345, started=s.started, run=7, result="fix", size="S", told=False, config=CONFIG, now=NOW,
        refused=refused, **({"record": None, "holds": False} | kw),
    )  # fmt: skip
    return done


@pytest.mark.parametrize("cause", PUSH_REFUSALS)
@pytest.mark.parametrize("updating", [True, False])
def test_three_refused_pushes_hand_the_set_over_with_the_cause(updating, cause):
    world, s = conflicted()
    s = replace(s, updating=updating, attempts=0, status="reviewing" if updating else "fixing")
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    for _ in range(3):
        step, reason = next_step(s, facts, CONFIG, NOW)
        assert step == ("start_update" if updating else "start_fix_round") and PUSH_REFUSALS[cause] not in reason
        s = after(s, step, facts, CONFIG, NOW)
        assert s.push_refused == ""
        s = from_json(to_json(end(s, cause)))
        assert s.push_refused == cause
    step, reason = next_step(s, facts, CONFIG, NOW)
    assert step == "hand_over" and "3 runs in a row" in reason
    assert f"The last push was refused: {PUSH_REFUSALS[cause]}" in loop.hand_over_text(s, reason, facts, CONFIG)


def test_only_a_refusal_of_the_last_run_is_the_cause():
    world, s = conflicted()
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    s = end(after(replace(s, attempts=1), "start_update", facts, CONFIG, NOW), "base")
    s = end(after(s, "start_update", facts, CONFIG, NOW))  # the third one failed in another way
    step, reason = next_step(s, facts, CONFIG, NOW)
    assert step == "hand_over" and "refused" not in reason and "push_refused" not in to_json(s)


def test_a_refusal_after_the_first_push_counts_only_for_an_update():
    _, s = conflicted()
    heads = dict(s.heads) | {"functions": "9" * 40}
    half = {"record": (dict(s.prs), heads), "complete": False, "base": NEW}
    s = replace(s, started=NOW, attempts=1)
    assert end(replace(s, updating=True), "lock", **half).push_refused == "lock"
    # A round that stopped half way is a failed round, and a new one follows.
    assert end(replace(s, status="fixing"), "lock", **half).push_refused == ""


def test_an_unknown_cause_in_the_record_stops_nothing():
    s = reviewing()
    assert from_json(to_json(s) | {"push_refused": "of a newer version"}) == s


def test_a_conflict_in_code_goes_to_claude_in_a_normal_round():
    sim = Updating(Merging(), [0, 0, 0], conflict=(FILE,))
    sim.land_in_round = 1
    planned = []
    for _ in range(12):
        planned.append(sim.scan([("functions", 345, "S")] if not sim.sets else ()))
        sim.full_ci()
        if sim.the_set().status == "ready":
            break
    s = sim.the_set()
    assert (s.status, sim.updates, s.round, len(s.fix_starts)) == ("ready", 1, 2, 2)
    lines = " ".join(line for p in planned for line in p.lines)
    assert "start_fix_round, the PRs conflict with master in `polars-bio src/seq_plugin.rs`" in lines


def test_at_the_limit_of_rounds_the_comment_names_the_files():
    world, s = conflicted()
    s = replace(s, round=CONFIG.rounds, conflicts=(FILE,))
    facts = loop.read_facts(world, s, CONFIG, NOW).facts
    step, reason = next_step(s, facts, CONFIG, NOW)
    assert step == "hand_over" and "`polars-bio src/seq_plugin.rs`" in reason
    # Also if rounds were started and lost, or refused as they left the marks.
    lost = replace(s, status="fixing", round=2, attempts=3)
    step, reason = next_step(lost, facts, CONFIG, NOW)
    assert step == "hand_over" and "`polars-bio src/seq_plugin.rs`" in reason
    assert "src/seq_plugin.rs" in loop.hand_over_text(lost, reason, facts, CONFIG)


def test_an_update_whose_push_stopped_half_way_is_made_again_without_claude():
    world, s = conflicted()
    s = replace(s, updating=True, started=NOW, attempts=1)
    heads = dict(s.heads) | {"functions": "9" * 40}
    (half,) = rounds.finish_fix(
        [s], "functions", 345, started=NOW, run=7, result="fix", record=(dict(s.prs), heads), holds=False,
        size="S", told=False, config=CONFIG, now=NOW, base=NEW, complete=False,
    )  # fmt: skip
    lost = loop.Ended(NOW, 7, dict(s.prs), heads, "failed", NEW, complete=False)
    assert loop.apply_ended(s, lost, NOW) == half
    assert (half.updating, half.heads, half.base, half.fix_run, half.attempts) == (True, heads, NEW, 7, 1)
    world.prs["functions"].head = heads["functions"]
    facts = loop.read_facts(world, half, CONFIG, NOW).facts
    assert next_step(half, facts, CONFIG, NOW)[0] == "start_update"
    assert next_step(replace(half, attempts=3), facts, CONFIG, NOW)[0] == "hand_over"
    # A round of Claude that stopped half way is a failed round, as before.
    (failed,) = rounds.finish_fix(
        [replace(s, updating=False, status="fixing")], "functions", 345, started=NOW, run=7, result="fix",
        record=(dict(s.prs), heads), holds=False, size="S", told=False, config=CONFIG, now=NOW, base=NEW, complete=False,
    )  # fmt: skip
    assert (failed.status, failed.evidence, failed.attempts) == ("reviewing", "failed", 0)


def test_only_the_scan_starts_an_update():
    world, s = conflicted()

    def admit(s, manual=False):
        return rounds.admit_fix(
            [s], "functions", 345, manual=manual, size=None, base=None, config=CONFIG, now=NOW, update=True
        )[1].s

    running = replace(s, updating=True, started=NOW)
    assert admit(running) is not None
    assert admit(running, manual=True) is None and admit(s) is None and admit(replace(running, started=None)) is None
    assert admit(replace(running, status="ready")) is None


def test_a_round_that_older_code_pushed_is_recorded_after_the_deployment(tmp_path):
    """Its heads.json has no base, and its own `finish` cannot read the new sets.json any more."""
    world = World()
    s = replace(new_set("functions", 345, "S", BASE, NOW), started=NOW, attempts=1, fix_starts=(NOW,))
    prs, heads = {"functions": 400, "polars-bio": 600}, {"functions": sha("f1"), "polars-bio": sha("p1")}
    record = {"issue_repo": "functions", "number": 345, "round": 1, "prs": prs, "heads": heads,
              "lock": None, "pins": {}, "complete": True, "digest": DIGEST}  # fmt: skip
    world.prs = {r: Pr(n, heads[r]) for r, n in prs.items()}
    artifacts = {"heads-2": {"heads.json": json.dumps(record)}, "proof": proof_files(s)}
    world.run(loop.FIX, loop.fix_title("functions", 345), NOW, artifacts)
    found, facts = loop.look(world, s, CONFIG, NOW + timedelta(minutes=20))
    key = ("functions", 345)
    planned = loop.plan([s], {key: (s, facts)}, {key: found}, CONFIG, NOW + timedelta(minutes=20))
    (done,) = planned.sets
    assert (done.heads, done.prs, done.base, done.evidence) == (heads, prs, BASE, "passed")
    assert done.status == "reviewing" and to_json(done)


def moved_run(updating, proof_on=NEW):
    """A set whose run pushed on a new base, with the artifacts of that run. Its record is the old one."""
    s = replace(reviewing(), started=NOW, attempts=1, updating=updating, status="reviewing" if updating else "fixing")
    heads = {"functions": "8" * 40, "polars-bio": "9" * 40}
    record = {"issue_repo": "functions", "number": 345, "round": 1, "prs": dict(s.prs), "heads": heads,
              "lock": None, "pins": {}, "complete": True, "digest": DIGEST, "base": NEW}  # fmt: skip
    return s, heads, {"heads.json": json.dumps(record)}, proof_files(replace(s, base=proof_on))


@pytest.mark.parametrize("updating", [True, False])
def test_the_scan_takes_the_proof_of_a_run_that_moved_the_base(updating):
    s, heads, record, proof = moved_run(updating)
    world = World()
    world.run(loop.FIX, loop.fix_title("functions", 345), NOW, {"heads-2": record, "proof": proof})
    found = loop.find_ended(world, s, NOW + timedelta(minutes=20))
    assert (found.heads, found.base, found.evidence) == (heads, NEW, "passed")
    # A proof on the old base says nothing about what was pushed.
    s, _, record, proof = moved_run(updating, proof_on=BASE)
    world = World()
    world.run(loop.FIX, loop.fix_title("functions", 345), NOW, {"heads-2": record, "proof": proof})
    assert loop.find_ended(world, s, NOW + timedelta(minutes=20)).evidence == "failed"


@pytest.mark.parametrize("updating", [True, False])
def test_fix_finish_takes_the_proof_of_a_run_that_moved_the_base(updating, tmp_path, monkeypatch):
    s, heads, record, proof = moved_run(updating)
    for folder, files in (("heads", record), ("proof", proof)):
        (tmp_path / folder).mkdir()
        for name, text in files.items():
            (tmp_path / folder / name).write_text(text)
    saved = []
    monkeypatch.setattr(cli, "_update_sets", lambda env, change: saved.extend(change([s])))
    argv = ["fix-finish", "--repo", "functions", "--number", "345", "--started", cli._microseconds(NOW), "--run-id", "7",
            "--result", "fix", "--size", "s", "--told", "false", "--heads", str(tmp_path / "heads"),
            "--proof", str(tmp_path / "proof")]  # fmt: skip
    assert cli.main(argv, runner=None, now=NOW) == 0
    (done,) = saved
    assert (done.heads, done.base, done.evidence, done.status) == (heads, NEW, "passed", "reviewing")
    world = World()
    world.prs = {r: Pr(n, heads[r]) for r, n in done.prs.items()}
    facts = loop.read_facts(world, done, CONFIG, NOW).facts
    assert next_step(done, facts, CONFIG, NOW)[0] == "start_review"  # and no round of Claude
