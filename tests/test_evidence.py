"""The evidence comment: what was proved on which commits, the gates, and the outputs."""

import json
import os
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime

import pytest

from bugpipe.cli import CONFIG_FILE
from bugpipe.config import load_config
from bugpipe.evidence import LIMIT, MARKER, Proof, evidence, load_proof, main, pending, put_evidence
from bugpipe.proof import Check, Planned
from bugpipe.pulls import Pulls
from bugpipe.reviews import Finding, Review
from bugpipe.sets import new_set, to_json
from test_pulls import Hub

CONFIG = load_config(CONFIG_FILE)
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
BASE = {"formats": "f" * 40, "functions": "e" * 40, "polars-bio": "a" * 40}
HEADS = {"formats": "1" * 40, "polars-bio": "2" * 40}
DIGEST = "d" * 64
URL = "https://github.com/biodatageeks/bug-pipeline/actions/runs/5"
TESTED = {"start": "the commit with the new tests", "fix": "the commit with the patch"}
GOOD = {
    ("script", "start"): "present", ("script", "fix"): "absent",
    ("rust", "start"): "failed", ("rust", "fix"): "passed",
    ("python", "start"): "failed", ("python", "fix"): "passed",
}  # fmt: skip


def a_set(**kw):
    s = new_set("polars-bio", 7, "M", BASE, NOW)
    return replace(s, status="reviewing", started=None, prs={"formats": 12, "polars-bio": 540}, heads=HEADS, **kw)


def plan(tests=1, round=1, patch=DIGEST):
    found = []
    for side in ("start", "fix"):
        found.append(
            Planned("script", "script", "", side, "polars-bio", BASE["polars-bio"], 3, f"script-{side}", round, patch)
        )
        found.append(
            Planned("rust", "new", "datafusion/bio-format-core/tests/new_test.rs", side, "formats",
                    BASE["formats"], 1, f"rust-{side}", round, patch)
        )  # fmt: skip
        for i in range(tests):
            name = "test_new" if i == 0 else f"test_new_{i}"
            found.append(
                Planned("python", name, "tests/test_new.py", side, "polars-bio", BASE["polars-bio"], 1,
                        f"python-{i}-{side}", round, patch)
            )  # fmt: skip
    return tuple(found)


def checks(planned, statuses=GOOD):
    return tuple(
        Check(p.kind, p.name, p.test_file, p.side, p.repo, p.commit, TESTED[p.side], p.repeat,
              "wheels.yml" if p.repo == "polars-bio" else "", statuses[p.kind, p.side], "",
              f"{p.folder}/output.txt", p.round, p.patch)
        for p in planned
    )  # fmt: skip


def proof(statuses=GOOD, outputs=None, round=1, tests=1, patch=DIGEST):
    planned = plan(tests, round, patch)
    found = checks(planned, statuses)
    if outputs is None:
        outputs = {c.file: f"output of {c.file}" for c in found}
    return Proof(planned, found, outputs)


def render(p, s=None, facts=None, patches=DIGEST):
    s = s or a_set()
    return evidence(s, p, facts or pending(s), URL, CONFIG.repos, patches=patches)


def outside_fences(body):
    return re.sub(r"(`{3,}).*?\1", "", body, flags=re.S)


def test_a_proof_that_holds():
    text = render(proof())
    assert text.startswith(MARKER) and "**The proof holds**" in text
    # For each check: the command, what was tested, how often, and the wheel.
    assert "`pytest tests/test_new.py::test_new`" in text
    assert "`cargo test --test new_test -- --exact new`" in text
    assert "`python script.py`" in text
    assert "`aaaaaaaaaaaa`" in text and "the new tests" in text and "the patch of round 1" in text
    assert "| 3 |" in text and "wheels.yml" in text
    assert "`present`" in text and "`absent`" in text
    assert "<details>" in text and "output of script-fix/output.txt" in text
    # The gates, the commits and the PRs.
    assert "| Evidence | passed |" in text and "| Performance | not measured |" in text
    assert "| CI in formats | not started |" in text and "| Claude's review | missing |" in text
    assert "biodatageeks/datafusion-bio-formats#12" in text and "biodatageeks/polars-bio#540" in text
    assert text.index("datafusion-bio-formats#12") < text.index("polars-bio#540")
    assert HEADS["formats"][:12] in text and f"[run]({URL})" in text
    assert "biodatageeks/polars-bio#7" not in text  # each edit would show on the issue


@pytest.mark.parametrize(
    ("p", "patches"),
    [
        (None, DIGEST), (proof(round=2), DIGEST), (Proof(plan(), (), {}), DIGEST),
        (proof(patch="e" * 64), DIGEST), (proof(), None),
        (Proof(plan(), proof().checks[:2] + proof(round=2).checks[2:], {}), DIGEST),
    ],
    ids=["none", "other round", "empty", "other patches", "nothing pushed", "mixed"],
)  # fmt: skip
def test_a_missing_proof_is_never_green(p, patches):
    """A proof counts only for the round and the patches that were pushed."""
    text = render(p, patches=patches)
    assert "**There is no proof for these commits.**" in text and "| Evidence | missing |" in text
    assert "passed" not in text and "The proof holds" not in text


def test_a_proof_that_does_not_hold_says_why():
    text = render(proof(GOOD | {("python", "fix"): "failed"}))
    assert "**The proof does not hold.**" in text and "| Evidence | failed |" in text
    assert "is `failed` with the fix, not `passed`" in text
    assert "The proof holds" not in text


def test_a_landing_proof_whose_runner_was_lost_was_not_made():
    """As `landing_evidence` of the hand-over says, see review-task-7, N1."""
    p = proof()
    lost = replace(p, checks=(replace(p.checks[0], status="error", file=""), *p.checks[1:]))
    s = a_set()
    body = evidence(s, lost, pending(s), URL, CONFIG.repos, patches=DIGEST, moved={"formats": "v1.17.1"})
    assert "There is no proof for these commits.** Some checks ended without a result" in body
    assert "does not hold" not in body
    assert "does not hold" in render(lost)  # in a fix round it counts as a proof that failed
    bad = replace(lost, checks=(*lost.checks[:-1], replace(lost.checks[-1], status="failed")))
    body = evidence(s, bad, pending(s), URL, CONFIG.repos, patches=DIGEST, moved={"formats": "v1.17.1"})
    assert "does not hold" in body


def test_a_proof_of_other_commits_does_not_hold():
    planned = tuple(replace(p, commit="b" * 40) for p in plan())
    text = render(Proof(planned, checks(planned), {}))
    assert "**The proof does not hold.**" in text and "| Evidence | failed |" in text


def test_outputs_are_cut_so_that_the_comment_fits():
    p = proof(tests=20, outputs=None)
    p = replace(p, outputs={k: "START " + "y" * 50_000 + " END" for k in p.outputs})
    text = render(p)
    assert len(text) <= LIMIT
    assert all(f"`pytest tests/test_new.py::test_new_{i}`" in text for i in range(1, 20))
    assert "Only the last" in text and " END" in text and "START" not in text
    assert text.rstrip().endswith("A maintainer makes the final decision.")


def test_outputs_that_do_not_fit_at_all_are_left_to_the_artifacts():
    p = proof(tests=40, outputs=None)
    p = replace(p, outputs={k: "y" * 50_000 for k in p.outputs})
    text = render(p)
    assert len(text) <= LIMIT and "are only in the artifacts of the run" in text


def test_output_of_the_fix_cannot_leave_its_block():
    hostile = "</details>\n````\n@mwiewior <img src=x> [a](http://x) #1\x1b[31m\u202e"
    p = proof()
    text = render(replace(p, outputs={k: hostile for k in p.outputs}))
    outside = outside_fences(text)
    assert "@mwiewior" not in outside and "<img" not in outside and "](http://x)" not in outside
    assert "\x1b" not in text and "\u202e" not in text
    assert outside.count("<details>") == outside.count("</details>")


def test_the_gates_as_the_facts_say():
    s = a_set()
    facts = replace(
        pending(s),
        ci={"formats": "passed", "polars-bio": "failed"},
        claude=Review("done", HEADS, (Finding("claude-1", "polars-bio", "x.py", 1, "blocking", "t"),)),
        codex={
            "formats": Review("missing", {}, (), why="@x <b> | no answer"),
            "polars-bio": Review("done", {"polars-bio": HEADS["polars-bio"]}, ()),
        },
    )
    text = render(proof(), s, facts)
    assert "| CI in formats | passed |" in text and "| CI in polars-bio | failed |" in text
    assert "| Claude's review | 1 open finding |" in text
    assert "| Codex in polars-bio | no open findings |" in text
    row = next(line for line in text.splitlines() if line.startswith("| Codex in formats |"))
    assert "@x" not in row and "<b>" not in row and row.count("|") - row.count("\\|") == 3
    # A review of other commits does not count.
    old = replace(facts, claude=Review("done", {"formats": "9" * 40}, ()))
    assert "| Claude's review | missing |" in render(proof(), s, old)
    # After the drafts: the full run.
    full = replace(facts, full_ci={"formats": "running"})
    assert "| CI in formats, full run | running |" in render(proof(), replace(s, status="full_ci"), full)


def test_put_evidence_replaces_its_comment(tmp_path):
    hub = Hub()
    gh = Pulls(CONFIG, CONFIG.app, hub, work=tmp_path)
    s = a_set()
    put_evidence(gh, s, render(proof()))
    second = render(None)
    put_evidence(gh, s, second)
    assert [m for m, _, _ in hub.writes] == ["POST", "POST", "PATCH", "PATCH"]
    for key in (("formats", 12), ("polars-bio", 540)):
        assert [c["body"] for c in hub.comments[key]] == [second]
    with pytest.raises(ValueError):
        put_evidence(gh, s, "no marker")


def test_load_proof(tmp_path):
    planned = plan()
    found = checks(planned)
    (tmp_path / "plan.json").write_text(json.dumps([asdict(p) for p in planned]))
    (tmp_path / "proof.json").write_text(json.dumps([asdict(c) for c in found]))
    runs = tmp_path / "runs"
    for p in planned:
        (runs / p.folder).mkdir(parents=True)
        (runs / p.folder / "output.txt").write_text(f"out {p.folder}")
    (tmp_path / "secret").write_text("secret")
    (runs / "script-fix/output.txt").unlink()
    os.symlink(tmp_path / "secret", runs / "script-fix/output.txt")
    p = load_proof(tmp_path / "plan.json", tmp_path / "proof.json", runs)
    assert (p.round, p.patch) == (1, DIGEST) and p.planned == planned and p.checks == found
    assert p.outputs["script-start/output.txt"] == "out script-start"
    assert "script-fix/output.txt" not in p.outputs
    (tmp_path / "proof.json").write_text("[{]")
    assert load_proof(tmp_path / "plan.json", tmp_path / "proof.json", runs) is None
    assert load_proof(tmp_path / "plan.json", tmp_path / "missing.json", runs) is None


def test_the_command_writes_the_evidence_of_a_finished_push(tmp_path):
    hub = Hub()
    s = a_set()
    planned = plan()
    (tmp_path / "plan.json").write_text(json.dumps([asdict(p) for p in planned]))
    (tmp_path / "proof.json").write_text(json.dumps([asdict(c) for c in checks(planned)]))
    (tmp_path / "runs").mkdir()
    (tmp_path / "set.json").write_text(json.dumps(to_json(replace(s, prs={}, heads={}))))
    record = {"issue_repo": "polars-bio", "number": 7, "round": 1, "prs": dict(s.prs), "heads": dict(s.heads),
              "lock": None, "pins": {}, "complete": True, "digest": DIGEST}  # fmt: skip
    (tmp_path / "heads.json").write_text(json.dumps(record))
    args = ["--set", "set.json", "--record", "heads.json", "--plan", "plan.json", "--proof", "proof.json",
            "--runs", "runs", "--run-url", URL, "--login", CONFIG.app]  # fmt: skip
    args = [str(tmp_path / a) if a.endswith((".json", "runs")) and a[0] != "-" else a for a in args]
    assert main(args, hub) == 0
    for key in (("formats", 12), ("polars-bio", 540)):
        (comment,) = hub.comments[key]
        assert comment["body"].startswith(MARKER) and "**The proof holds**" in comment["body"]
    (tmp_path / "heads.json").write_text(json.dumps(record | {"complete": False}))
    assert main(args, hub) == 1
    assert len(hub.comments["formats", 12]) == 1


def test_the_command_does_not_count_a_proof_of_other_patches(tmp_path):
    hub = Hub()
    s = a_set()
    planned = plan(patch="e" * 64)
    (tmp_path / "plan.json").write_text(json.dumps([asdict(p) for p in planned]))
    (tmp_path / "proof.json").write_text(json.dumps([asdict(c) for c in checks(planned)]))
    (tmp_path / "runs").mkdir()
    (tmp_path / "set.json").write_text(json.dumps(to_json(s)))
    record = {"issue_repo": "polars-bio", "number": 7, "round": 1, "prs": dict(s.prs), "heads": dict(s.heads),
              "lock": None, "pins": {}, "complete": True, "digest": DIGEST}  # fmt: skip
    (tmp_path / "heads.json").write_text(json.dumps(record))
    args = ["--set", str(tmp_path / "set.json"), "--record", str(tmp_path / "heads.json"),
            "--plan", str(tmp_path / "plan.json"), "--proof", str(tmp_path / "proof.json"),
            "--runs", str(tmp_path / "runs"), "--run-url", URL, "--login", CONFIG.app]  # fmt: skip
    assert main(args, hub) == 0
    assert "**There is no proof for these commits.**" in hub.comments["formats", 12][0]["body"]


def test_the_headline_of_a_feature_set_says_feature():
    bug = render(proof())
    feat = evidence(replace(a_set(), kind="feature"), proof(), pending(a_set()), URL, CONFIG.repos, patches=DIGEST)
    assert "**The proof holds**: the bug shows on the starting point, and not with the fix." in bug
    assert "**The proof holds**: the feature is missing on the starting point, and works with the change." in feat
