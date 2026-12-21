import base64
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import get_args

import pytest

from bugpipe import cli
from bugpipe import sets as module
from bugpipe.config import load_config
from bugpipe.github import GhError, OpenIssue
from bugpipe.reviews import Finding, Review
from bugpipe.sets import (
    Facts,
    FixSet,
    Sets,
    SetStatus,
    branch,
    comment_key,
    new_set,
    next_step,
    rounds_left,
    run_ended,
    sets_to_start,
    stuck_sets,
)
from bugpipe.state import State, StateConflict, StateError
from bugpipe.verdict import ISSUE_REPOS
from fake_gh import NO_NETWORK, FakeGh, gateway_error, http_error

CONFIG = replace(
    load_config(Path("config/pipeline.toml")),
    approvers=("mary",),
    app="pipeline[bot]",
    sets_fixing=3,
    sets_open=8,
    rounds=5,
    rounds_without_progress=2,
    fix_rounds_per_day=10,
)
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
PUSHED = {"functions": "f1", "polars-bio": "p1"}
OLD = {"functions": "f0", "polars-bio": "p0"}
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def after(s, step, f, now):
    return module.after(s, step, f, CONFIG, now)


def fix_set(status="reviewing", **change):
    made = FixSet(
        issue_repo="functions",
        number=345,
        size="S",
        status=status,
        round=1,
        base={"functions": "b1", "polars-bio": "b2"},
        prs={"functions": 400, "polars-bio": 600},
        heads=PUSHED,
        open_findings=(),
        updated=NOW - HOUR,
    )
    return replace(made, **change)


def review(findings=0, commits=PUSHED, status="done", severity="blocking", by="claude", first=0):
    """`first`: the number of the first id. Claude's next review keeps the id of a finding that is still open."""
    found = [Finding(f"{by}-{n}", "functions", "a.rs", 1, severity, "bad") for n in range(first, first + findings)]
    return Review(status, commits, tuple(found))


def ids(by, n):
    """The ids of the first `n` findings of `review` or `codex`."""
    return tuple(f"{by}-{i}" for i in range(n))


def codex(findings=0, commits=PUSHED, status="done"):
    """One review for each PR, with all findings on the first."""
    return {
        repo: review(0 if n else findings, {repo: sha}, status, by="codex")
        for n, (repo, sha) in enumerate(commits.items())
    }


def disputed(findings=1, others=0):
    """Findings of Codex that the fix disputes, and some that it does not."""
    reviews = codex(findings + others)
    found = reviews["functions"].findings
    changed = tuple(replace(x, disputed=n < findings) for n, x in enumerate(found))
    return reviews | {"functions": replace(reviews["functions"], findings=changed)}


MISSING = Review("missing", {}, ())


def facts(**change):
    """Everything is green, unless `change` says something else."""
    green = Facts(
        issue_open=True,
        issue_labels=frozenset({"confirmed", "size:S"}),
        heads=PUSHED,
        prs_open={"functions": True, "polars-bio": True},
        other_fix_prs=(),
        ci={"functions": "passed", "polars-bio": "passed"},
        evidence="passed",
        claude=review(),
        codex=codex(),
        running=False,
        full_ci={"functions": "passed", "polars-bio": "passed"},
        removed_by={"needs-human": "mary"},
    )
    return replace(green, **change)


def ci(state):
    return {"functions": "passed", "polars-bio": state}


NEEDS_HUMAN = frozenset({"confirmed", "size:S", "needs-human"})
ONE_CLOSED = {"functions": False, "polars-bio": True}
ALL_CLOSED = {"functions": False, "polars-bio": False}
ASKED = (NOW - 59 * MINUTE,)
ASKED_AN_HOUR_AGO = (NOW - HOUR,)
ASKED_TWICE = (NOW - 3 * HOUR + MINUTE, NOW - 2 * HOUR)
ASKED_TOO_LONG_AGO = (NOW - 3 * HOUR, NOW - 2 * HOUR)


def started(ago, attempts=1, status="reviewing", **change):
    return fix_set(status, started=NOW - ago, updated=NOW - ago, attempts=attempts, **change)


# --- the next step ---


@pytest.mark.parametrize(
    "fix, seen, step, reason",
    [
        # 1. The end.
        (fix_set(), facts(issue_open=False), "close", "issue is closed"),
        (fix_set(), facts(prs_open=ALL_CLOSED), "close", "were closed"),
        (fix_set("ready"), facts(prs_open=ALL_CLOSED, prs_merged=frozenset(PUSHED)), "close", "merged"),
        (fix_set("needs_human"), facts(issue_open=False, issue_labels=NEEDS_HUMAN), "close", "issue"),
        (started(HOUR), facts(issue_open=False, running=True), "close", "issue is closed"),
        (fix_set("closed"), facts(issue_open=False), "wait", "closed"),
        # 2. A person took part.
        (fix_set(), facts(heads=PUSHED | {"functions": "x"}), "hand_over", "functions"),
        (fix_set("ready"), facts(heads=PUSHED | {"functions": "x"}), "hand_over", "functions"),
        (fix_set(), facts(other_fix_prs=(77,)), "hand_over", "#77"),
        (started(HOUR), facts(other_fix_prs=(77,), running=True), "hand_over", "#77"),
        (fix_set(), facts(prs_open=ONE_CLOSED), "hand_over", "functions"),
        (fix_set(), facts(issue_labels=NEEDS_HUMAN), "hand_over", "needs-human"),
        (fix_set(), facts(issue_labels=frozenset({"pipeline:skip"}), evidence="failed"), "wait", "skip"),
        # The maintainer merges a ready set one by one, and moves the last PR to the new tag.
        (
            fix_set("ready"),
            facts(prs_open=ONE_CLOSED, prs_merged=frozenset({"functions"}), heads=PUSHED | {"polars-bio": "x"}),
            "wait",
            "merg",
        ),
        (fix_set("ready"), facts(prs_open=ONE_CLOSED), "hand_over", "functions"),
        (fix_set(), facts(removed_by={"needs-human": "mallory"}), "hand_over", "needs-human"),
        (fix_set(), facts(removed_by={"needs-human": "pipeline[bot]"}), "mark_ready", "green"),
        (fix_set(), facts(removed_by={"pipeline:skip": "pipeline[bot]"}), "wait", "skip"),
        (fix_set(), facts(removed_by={"pipeline:skip": "mary"}), "mark_ready", "green"),
        # 3. A run is under way, or it ended without a word.
        (started(5 * HOUR), facts(running=True, evidence="failed"), "wait", "run"),
        (started(5 * MINUTE), facts(claude=MISSING), "wait", "run"),  # GitHub may not list it yet
        (started(HOUR), facts(claude=MISSING), "start_review", "Claude"),
        (started(6 * HOUR), facts(running=True, claude=MISSING), "start_review", "Claude"),
        (started(6 * HOUR, 2), facts(claude=MISSING), "start_review", "Claude"),
        (started(6 * HOUR, 3), facts(claude=MISSING), "hand_over", "3 runs"),
        (started(6 * HOUR, 1, "fixing"), facts(), "start_fix_round", "not finish"),
        (started(6 * HOUR, 3, "fixing"), facts(), "hand_over", "3 runs"),
        (started(5 * HOUR, 3, "fixing"), facts(running=True), "wait", "run"),
        # The third one worked after all.
        (fix_set(attempts=3), facts(), "mark_ready", "green"),
        # The run pushes before it records what it pushed.
        (started(HOUR, 1, "fixing"), facts(running=True, heads=PUSHED | {"functions": "x"}), "wait", "run"),
        (started(HOUR, 1, "fixing"), facts(heads=PUSHED | {"functions": "x"}), "hand_over", "functions"),
        # 4. Evidence and CI come before the reviews.
        (fix_set(), facts(evidence="failed", claude=MISSING), "start_fix_round", "evidence"),
        (fix_set(), facts(ci=ci("failed"), claude=MISSING), "start_fix_round", "polars-bio"),
        (fix_set(round=5), facts(ci=ci("failed")), "hand_over", "5 rounds"),
        # 5. The reviews.
        (fix_set(), facts(claude=MISSING, codex={}), "start_review", "Claude"),
        (fix_set(), facts(claude=review(commits=OLD)), "start_review", "Claude"),
        (fix_set(), facts(claude=review(commits={"functions": "f1"})), "start_review", "Claude"),
        (fix_set(), facts(claude=review(status="running")), "start_review", "Claude"),
        (fix_set(), facts(codex={}), "request_codex", "functions, polars-bio"),
        (fix_set(), facts(codex=codex(commits=OLD)), "request_codex", "functions"),
        (fix_set(), facts(codex=codex() | {"polars-bio": MISSING}), "request_codex", "in polars-bio"),
        (fix_set(), facts(codex=codex(status="running")), "wait", "Codex"),
        (fix_set(codex_asked=ASKED), facts(codex={}), "wait", "Codex"),
        (fix_set(codex_asked=ASKED_AN_HOUR_AGO), facts(codex={}), "request_codex", "once more"),
        (fix_set(codex_asked=ASKED_AN_HOUR_AGO), facts(codex=codex(status="running")), "wait", "Codex"),
        (fix_set(codex_asked=ASKED_TWICE), facts(codex={}), "wait", "Codex"),
        (fix_set(codex_asked=ASKED_TOO_LONG_AGO), facts(codex={}), "hand_over", "Codex"),
        (fix_set(codex_asked=ASKED_TOO_LONG_AGO), facts(codex=codex(status="running")), "hand_over", "Codex"),
        (fix_set(codex_asked=ASKED_TOO_LONG_AGO), facts(), "mark_ready", "green"),
        # With the reason why what Codex wrote does not count.
        (fix_set(codex_asked=ASKED_TOO_LONG_AGO), facts(codex={"functions": replace(MISSING, why="bob wrote")}),
         "hand_over", "3 hours in functions, polars-bio; bob wrote"),
        # A scan came late.
        (fix_set(codex_asked=(NOW - 5 * HOUR,)), facts(codex={}), "request_codex", "once more"),
        (fix_set(codex_asked=(NOW - 5 * HOUR, NOW - MINUTE)), facts(codex={}), "wait", "Codex"),
        # 6. Open findings.
        (fix_set(), facts(claude=review(1, severity="critical")), "start_fix_round", "1 open"),
        (fix_set(), facts(claude=review(2), codex=codex(1)), "start_fix_round", "3 open findings"),
        (fix_set(round=4), facts(claude=review(1)), "start_fix_round", "1 open finding"),
        (fix_set(round=5), facts(claude=review(1)), "hand_over", "5 rounds"),
        # No progress: a finding is still open after 2 more rounds. Fewer findings do not change that.
        (fix_set(round=3, open_findings=(3, 3), open_ids=(ids("codex", 3),) * 2), facts(codex=codex(3)),
         "hand_over", "no progress in 2 rounds: 3 open findings"),
        (fix_set(round=3, open_findings=(3, 5), open_ids=(ids("codex", 3), ids("codex", 5))), facts(codex=codex(4)),
         "hand_over", "2 rounds"),
        (fix_set(round=3, open_findings=(3, 3), open_ids=(ids("codex", 3),) * 2), facts(codex=codex(1)),
         "hand_over", "2 rounds"),
        # Each of them was fixed once, in one round or the other.
        (fix_set(round=3, open_findings=(3, 1), open_ids=(ids("codex", 3), ("codex-9",))), facts(codex=codex(1)),
         "start_fix_round", "1 open"),
        (fix_set(round=3, open_findings=(1, 1), open_ids=(("codex-0",), ("codex-9",))), facts(codex=codex(1)),
         "start_fix_round", "1 open"),
        (fix_set(round=2, open_findings=(3,), open_ids=(ids("codex", 3),)), facts(codex=codex(3)),
         "start_fix_round", "3 open"),
        # A record from before the ids were kept: what it counted is progress.
        (fix_set(round=3, open_findings=(3, 3)), facts(codex=codex(3)), "start_fix_round", "3 open"),
        (fix_set(round=4, open_findings=(3, 3, 3), open_ids=(ids("codex", 3),)), facts(codex=codex(3)),
         "start_fix_round", "3 open"),
        # Notes count like all others: the rounds go on until a review finds nothing.
        (fix_set(), facts(claude=review(2, severity="note")), "start_fix_round", "2 open findings"),
        (fix_set(round=5), facts(claude=review(1, severity="note")), "hand_over", "5 rounds"),
        (fix_set(round=3, open_findings=(2, 2), open_ids=(ids("claude", 2),) * 2),
         facts(claude=review(2, severity="note")), "hand_over", "2 rounds"),
        (fix_set(), facts(claude=review(2, severity="note"), review_accepted=True), "mark_ready", "green"),
        (fix_set("full_ci"), facts(claude=review(1, severity="note")), "back_to_draft", "1 open finding"),
        # Nobody but a person can decide about a finding of Codex that the fix disputes.
        (fix_set(), facts(codex=disputed()), "hand_over", "disputes"),
        (fix_set(round=5), facts(codex=disputed(2)), "hand_over", "disputes"),
        (fix_set(), facts(codex=disputed(), claude=review(1, severity="note")), "start_fix_round", "2 open"),
        (fix_set(), facts(codex=disputed(1, others=1)), "start_fix_round", "2 open"),
        (fix_set(), facts(codex=disputed(), claude=review(1)), "start_fix_round", "2 open"),
        (fix_set(), facts(codex=disputed(), evidence="failed"), "start_fix_round", "evidence"),
        (fix_set(), facts(codex=disputed(), review_accepted=True), "mark_ready", "green"),
        # A person saw it and let the set go on, so it is to be fixed. Then the same again.
        (fix_set(round=2, resumed_round=2), facts(codex=disputed()), "start_fix_round", "1 open"),
        (fix_set(round=3, resumed_round=2), facts(codex=disputed()), "hand_over", "disputes"),
        (fix_set(round=5), facts(claude=review(2), codex={}, review_accepted=True), "mark_ready", "green"),
        # 7. From green to ready.
        (fix_set(), facts(), "mark_ready", "green"),
        (fix_set(round=5), facts(), "mark_ready", "green"),
        (fix_set(), facts(ci=ci("running")), "wait", "CI"),
        (fix_set(), facts(ci={}), "wait", "CI"),
        (fix_set(), facts(evidence="missing"), "wait", "evidence"),
        (fix_set("full_ci"), facts(full_ci=ci("running")), "wait", "CI"),
        (fix_set("full_ci"), facts(full_ci=ci("failed")), "back_to_draft", "polars-bio"),
        (fix_set("full_ci", round=5), facts(full_ci=ci("failed")), "back_to_draft", "polars-bio"),
        (fix_set("full_ci"), facts(), "announce_ready", "green"),
        (fix_set("full_ci"), facts(full_ci={}), "wait", "CI"),  # the short one is not enough
        # O2: Codex never reviews by itself, also not in full_ci after accept:review was withdrawn.
        (fix_set("full_ci"), facts(codex=codex(status="running")), "wait", "Codex"),
        (fix_set("full_ci"), facts(codex={}), "request_codex", "missing"),
        (fix_set("full_ci", codex_asked=ASKED), facts(codex={}), "wait", "Codex"),
        (fix_set("full_ci", codex_asked=ASKED_AN_HOUR_AGO), facts(codex={}), "request_codex", "once more"),
        (fix_set("full_ci", codex_asked=ASKED_TWICE), facts(codex={}), "wait", "Codex"),
        (fix_set("full_ci", codex_asked=ASKED_TOO_LONG_AGO), facts(codex={}), "hand_over", "Codex"),
        (fix_set("full_ci", updated=NOW - 6 * HOUR), facts(codex={}), "request_codex", "missing"),
        (fix_set("full_ci"), facts(codex=codex(1)), "back_to_draft", "1 open finding"),
        # O2: accept:review was withdrawn after mark_ready, so Claude reviews: no hand-over every 6 hours.
        (fix_set("full_ci"), facts(claude=MISSING), "start_review", "Claude"),
        (fix_set("full_ci", updated=NOW - 6 * HOUR), facts(claude=MISSING), "start_review", "Claude"),
        (fix_set("ready"), facts(), "wait", "merge"),
        (fix_set("ready", updated=NOW - 900 * HOUR), facts(), "wait", "merge"),
        # It became ready when notes did not count. An approval does not make up for them.
        (fix_set("ready"), facts(claude=review(1, severity="note")), "back_to_draft", "1 open finding"),
        (fix_set("ready", round=9), facts(claude=review(2, severity="note"), approval="valid"), "back_to_draft", "2 open"),
        (fix_set("ready"), facts(claude=review(1, severity="note"), review_accepted=True), "wait", "merge"),
        (fix_set("ready"), facts(claude=review(1, severity="note"), issue_labels=NEEDS_HUMAN), "wait", "needs-human"),
        (fix_set("ready"), facts(claude=review(1, severity="note", commits={"functions": "old"})), "wait", "merge"),
        (fix_set("ready"), facts(claude=MISSING), "wait", "merge"),
        # Nothing moves and nobody was told.
        (fix_set(updated=NOW - 6 * HOUR), facts(ci=ci("missing")), "hand_over", "6 hours"),
        (fix_set(updated=NOW - 6 * HOUR), facts(evidence="missing"), "hand_over", "6 hours"),
        (fix_set(updated=NOW - 6 * HOUR), facts(codex=codex(status="running")), "hand_over", "6 hours"),
        (fix_set("full_ci", updated=NOW - 6 * HOUR), facts(full_ci=ci("running")), "hand_over", "6 hours"),
        (fix_set(updated=NOW - 6 * HOUR), facts(running=True, ci=ci("missing")), "hand_over", "6 hours"),
        (fix_set(prs={}, heads={}), facts(heads={}, prs_open={}, ci={}), "hand_over", "no PR"),
    ],
)
def test_next_step(fix, seen, step, reason):
    found, why = next_step(fix, seen, CONFIG, NOW)
    assert (found, reason in why) == (step, True), why


def test_a_set_for_a_person_waits_until_the_label_is_gone():
    stopped = fix_set("needs_human", stopped_in="reviewing", round=5, updated=NOW - 900 * HOUR)
    bad = facts(claude=review(1))
    assert next_step(stopped, replace(bad, issue_labels=NEEDS_HUMAN), CONFIG, NOW)[0] == "wait"
    assert next_step(stopped, bad, CONFIG, NOW)[0] == "start_fix_round"


def test_removing_the_label_gives_five_more_rounds():
    s = fix_set(round=5, open_findings=(9, 8, 8, 7))
    bad = facts(claude=review(7))
    assert next_step(s, bad, CONFIG, NOW)[0] == "hand_over"
    s = after(s, "hand_over", bad, NOW)
    for left in range(50, 45, -1):  # other findings in each round
        bad = facts(claude=review(left, first=100 * left))
        assert next_step(s, bad, CONFIG, NOW)[0] == "start_fix_round"
        s = run_ended(after(s, "start_fix_round", bad, NOW), NOW, s.prs, s.heads)
    assert s.round == 10
    assert next_step(s, facts(claude=review(1)), CONFIG, NOW)[0] == "hand_over"


def rounds_with(*reviews):
    """A set through one round for each review of Claude, and the step after the last review."""
    s = fix_set()
    for found in reviews:
        bad = facts(claude=found)
        step, reason = next_step(s, bad, CONFIG, NOW)
        if step != "start_fix_round":
            return s, step, reason
        s = run_ended(after(s, step, bad, NOW), NOW, s.prs, s.heads)
    return s, "start_fix_round", reason


def test_new_findings_each_round_are_progress():
    # 1, 1 and 2 findings, but each round fixed the earlier ones: Claude's ids are new.
    s, step, _ = rounds_with(review(1, first=101), review(1, first=201), review(2, first=301))
    assert (step, s.round) == ("start_fix_round", 4)
    assert s.open_ids == (("claude-101",), ("claude-201",), ("claude-301", "claude-302"))
    assert s.open_findings == (1, 1, 2)
    # The limit of rounds still stops it.
    s, step, reason = rounds_with(*(review(1, first=100 * n + 1) for n in range(1, 7)))
    assert (step, s.round) == ("hand_over", 5) and reason.startswith("not green after 5 rounds")


def test_the_same_finding_open_for_two_rounds_hands_over():
    # claude-101 is open after round 1, 2 and 3, while the others were fixed.
    s, step, reason = rounds_with(review(2, first=101), review(1, first=101), review(2, first=201))
    assert (step, s.round) == ("start_fix_round", 4)  # claude-101 was fixed in round 3
    s, step, reason = rounds_with(review(2, first=101), review(1, first=101), review(1, first=101))
    assert (step, s.round) == ("hand_over", 3) and reason == "no progress in 2 rounds: 1 open finding"
    assert s.open_ids == (("claude-101", "claude-102"), ("claude-101",))
    # A thread of Codex keeps its id across rounds too.
    s = fix_set(round=3, open_findings=(1, 2), open_ids=(("codex-0",), ("codex-0", "claude-201")))
    assert next_step(s, facts(codex=codex(1)), CONFIG, NOW)[0] == "hand_over"
    assert next_step(s, facts(codex=codex(1), claude=review(1)), CONFIG, NOW)[0] == "hand_over"


def test_the_ids_are_kept_and_dropped_with_the_counts():
    bad = facts(claude=review(2, first=301))
    s = after(fix_set(round=3, open_findings=(1, 1), open_ids=(("a",), ("b",))), "start_fix_round", bad, NOW)
    assert (s.open_findings, s.open_ids) == ((1, 1, 2), (("a",), ("b",), ("claude-301", "claude-302")))
    # Without both reviews, nothing is noted: a failed CI or proof is no finding.
    one = dict(open_findings=(1,), open_ids=(("a",),))
    s = after(fix_set(**one), "start_fix_round", facts(evidence="failed", codex={}), NOW)
    assert (s.open_findings, s.open_ids) == ((1,), (("a",),))
    # A round without findings starts again. So do a person who lets the set go on, and a ready set.
    s = after(fix_set(**one), "start_fix_round", facts(ci=ci("failed")), NOW)
    assert (s.open_findings, s.open_ids) == ((), ())
    now_open = ((2,), (("claude-301", "claude-302"),))
    s = after(fix_set("needs_human", stopped_in="reviewing", **one), "start_fix_round", bad, NOW)
    assert (s.open_findings, s.open_ids) == now_open
    s = after(fix_set("ready", **one), "back_to_draft", bad, NOW)
    assert (s.open_findings, s.open_ids) == now_open


def test_the_findings_before_a_person_let_the_set_go_on_do_not_count():
    bad = facts(claude=review(3))
    s = after(fix_set(round=3, open_findings=(3, 3), open_ids=(ids("claude", 3),) * 2), "hand_over", bad, NOW)
    s = after(s, "start_fix_round", bad, NOW)
    assert (s.round, s.open_findings, s.open_ids) == (4, (3,), (ids("claude", 3),))


def test_a_first_round_that_failed_is_tried_again_as_the_first_round():
    s = started(6 * HOUR, 3, "fixing", prs={}, heads={})
    none = facts(heads={}, prs_open={}, ci={}, evidence="missing", claude=MISSING, codex={})
    s = after(s, "hand_over", none, NOW)
    assert next_step(s, none, CONFIG, NOW)[0] == "start_fix_round"
    s = after(s, "start_fix_round", none, NOW)
    assert (s.status, s.round, s.attempts, s.resumed_round) == ("fixing", 1, 1, 0)


def test_letting_a_set_go_on_starts_its_clock_again():
    waiting = facts(full_ci=ci("running"))
    s = fix_set("needs_human", stopped_in="full_ci", updated=NOW - 50 * HOUR)
    assert next_step(s, waiting, CONFIG, NOW)[0] == "wait"
    s = after(s, "wait", waiting, NOW)
    assert (s.status, s.updated) == ("full_ci", NOW)
    assert next_step(s, waiting, CONFIG, NOW + 6 * HOUR)[0] == "hand_over"


@pytest.mark.parametrize("removed_by", [{}, {"needs-human": "mallory"}, {"needs-human": "pipeline[bot]"}])
def test_only_a_maintainer_lets_a_set_go_on(removed_by):
    # Triage removes the label as the App, when the reporter replied.
    s = fix_set("needs_human", stopped_in="reviewing")
    f = facts(removed_by=removed_by)
    assert next_step(s, f, CONFIG, NOW)[0] == "wait"
    assert after(s, "wait", f, NOW) == s


def test_a_set_that_was_skipped_goes_on_where_it_was():
    skipped = facts(issue_labels=frozenset({"pipeline:skip"}), codex={})
    s, saves, now = fix_set(codex_asked=ASKED_TWICE, updated=NOW), 0, NOW
    for _ in range(6 * 24):
        now += 10 * MINUTE
        assert next_step(s, skipped, CONFIG, now)[0] == "wait"
        before, s = s, after(s, "wait", skipped, now)
        saves += s != before
    assert saves <= 8  # each is a commit
    assert next_step(s, facts(ci=ci("running")), CONFIG, now)[0] == "wait"
    assert next_step(s, facts(codex={}), CONFIG, now)[0] == "request_codex"


def test_waiting_changes_nothing():
    for status in get_args(SetStatus):
        assert after(fix_set(status), "wait", facts(issue_labels=NEEDS_HUMAN), NOW) == fix_set(status)


def test_accept_review_goes_on_although_the_label_is_there():
    s = fix_set("needs_human", stopped_in="reviewing", round=5)
    bad = facts(claude=review(1), issue_labels=NEEDS_HUMAN, review_accepted=True)
    assert next_step(s, bad, CONFIG, NOW)[0] == "mark_ready"
    s = after(s, "mark_ready", bad, NOW)
    assert next_step(s, bad, CONFIG, NOW)[0] == "announce_ready"
    # It does not overrule CI, and does not start rounds that nobody asked for.
    for red in (replace(bad, ci=ci("failed")), replace(bad, evidence="failed")):
        assert next_step(fix_set("needs_human", stopped_in="reviewing"), red, CONFIG, NOW)[0] == "wait"


def test_a_failed_full_ci_is_not_forgotten():
    # As a draft, the same commit has only the short CI, which is green.
    s = after(fix_set("full_ci", round=2), "back_to_draft", facts(full_ci=ci("failed")), NOW)
    assert (s.status, s.round) == ("fixing", 3)
    assert next_step(s, facts(), CONFIG, NOW)[0] == "start_fix_round"
    s = after(s, "start_fix_round", facts(), NOW)
    assert (s.round, s.attempts) == (3, 1)


def test_a_ready_set_with_notes_gets_all_its_rounds_again():
    noted = facts(claude=review(2, severity="note"), codex={})
    s = after(fix_set("ready", round=8, resumed_round=3, open_findings=(1,)), "back_to_draft", noted, NOW)
    assert (s.status, s.round, s.resumed_round, s.open_findings) == ("fixing", 9, 8, ())
    assert next_step(s, noted, CONFIG, NOW)[0] == "start_fix_round"


def test_a_failed_full_ci_after_the_last_round_is_for_a_person():
    s = after(fix_set("full_ci", round=5), "back_to_draft", facts(full_ci=ci("failed")), NOW)
    assert next_step(s, facts(), CONFIG, NOW)[0] == "hand_over"
    s = after(s, "hand_over", facts(), NOW)
    assert next_step(s, facts(), CONFIG, NOW)[0] == "start_fix_round"


def test_a_round_from_its_start_to_its_end():
    bad = facts(claude=review(2), codex=codex(1))
    s = after(fix_set(codex_asked=ASKED, attempts=2), "start_fix_round", bad, NOW)
    assert (s.status, s.round, s.started, s.attempts) == ("fixing", 2, NOW, 1)
    assert (s.open_findings, s.fix_starts, s.updated) == ((3,), (NOW,), NOW)
    # It failed: the same round again.
    later = NOW + HOUR
    s = after(run_ended(s, later), "start_fix_round", bad, later)
    assert (s.round, s.attempts, s.open_findings, s.fix_starts) == (2, 2, (3,), (NOW, later))
    new = {"functions": "f2", "polars-bio": "p2"}
    s = run_ended(s, later, s.prs, new)
    assert (s.status, s.heads, s.started, s.attempts, s.codex_asked) == ("reviewing", new, None, 0, ())
    # The reviews are of the commits before.
    assert next_step(s, facts(heads=new), CONFIG, later)[0] == "start_review"


def test_a_round_without_findings_starts_the_comparison_again():
    # Both reviews were green, but the full CI was red.
    s = after(fix_set("full_ci"), "back_to_draft", facts(full_ci=ci("failed")), NOW)
    for left in (5, 1):
        s = run_ended(after(s, "start_fix_round", facts(), NOW) if left == 5 else s, NOW, s.prs, s.heads)
        bad = facts(claude=review(left))
        assert next_step(s, bad, CONFIG, NOW)[0] == "start_fix_round"
        s = after(s, "start_fix_round", bad, NOW)
    assert s.open_findings == (5, 1)
    assert after(fix_set(open_findings=(4,)), "start_fix_round", facts(ci=ci("failed")), NOW).open_findings == ()


def test_the_findings_count_only_if_both_reviews_are_done():
    s = after(fix_set(), "start_fix_round", facts(claude=review(2), codex={}, evidence="failed"), NOW)
    assert s.open_findings == ()


def test_a_run_that_ends_after_the_set_was_handed_over_keeps_what_it_pushed():
    s = after(started(HOUR, 1, "fixing"), "hand_over", facts(), NOW)
    new = {"functions": "f2", "polars-bio": "p2"}
    s = run_ended(s, NOW, s.prs, new)
    assert (s.status, s.stopped_in, s.heads) == ("needs_human", "reviewing", new)
    closed = run_ended(after(started(HOUR, 1, "fixing"), "close", facts(), NOW), NOW, s.prs, new)
    assert (closed.status, closed.heads) == ("closed", new)


def test_a_run_without_a_pr_failed():
    s = run_ended(started(HOUR, 1, "fixing", prs={}, heads={}), NOW)
    assert (s.status, s.attempts, s.started) == ("fixing", 1, None)


@pytest.mark.parametrize(
    "prs, heads",
    [
        ({"polars-bio": 600}, {"polars-bio": "p2"}),  # only what was pushed
        ({"functions": 400, "polars-bio": 600}, {"polars-bio": "p2"}),
        ({"functions": 400}, None),
        (None, {"functions": "f2"}),
        ({}, {}),
    ],
)
def test_a_run_must_name_all_prs_of_the_set(prs, heads):
    with pytest.raises(ValueError, match="all PRs"):
        run_ended(started(HOUR, 1, "fixing"), NOW, prs, heads)


def test_a_run_may_add_a_pr():
    s = run_ended(started(HOUR, 1, "fixing", prs={"functions": 400}, heads={"functions": "f1"}),
                  NOW, {"functions": 400, "polars-bio": 600}, PUSHED)
    assert (s.prs.keys(), s.heads) == (PUSHED.keys(), PUSHED)


# --- Claude's usage limit ---


def test_a_blocked_run_does_not_count():
    s = run_ended(new_set("functions", 345, "S", {}, NOW), NOW + MINUTE, blocked=True)
    assert (s.status, s.round, s.attempts, s.fix_starts) == ("fixing", 1, 0, ())
    none = facts(heads={}, prs_open={}, ci={}, evidence="missing", claude=MISSING, codex={})
    for late in (MINUTE, 5 * HOUR, 6 * HOUR):
        step, why = next_step(s, none, CONFIG, NOW + late)
        assert (step, "usage limit" in why) == ("wait", True)
    assert next_step(s, none, CONFIG, NOW + 6 * HOUR + MINUTE)[0] == "start_fix_round"


def test_a_blocked_run_keeps_the_failures_before():
    two = started(HOUR, 2, "fixing", fix_starts=(NOW - 9 * HOUR, NOW - HOUR))
    s = run_ended(two, NOW, blocked=True)
    assert (s.attempts, s.fix_starts) == (1, (NOW - 9 * HOUR,))
    # A review is no start of a fix run.
    s = run_ended(started(HOUR, 2, fix_starts=(NOW - 9 * HOUR,)), NOW, blocked=True)
    assert (s.attempts, s.fix_starts) == (1, (NOW - 9 * HOUR,))
    assert next_step(s, facts(claude=MISSING), CONFIG, NOW + HOUR)[0] == "wait"
    # What needs no Claude goes on.
    assert next_step(s, facts(codex={}), CONFIG, NOW + HOUR)[0] == "request_codex"


def test_blocked_runs_never_stop_a_set():
    s, now, starts = fix_set(), NOW, 0
    waiting = facts(claude=MISSING)
    for _ in range(14 * 24 * 6):
        step = next_step(s, waiting, CONFIG, now)[0]
        assert step in ("wait", "start_review")
        s = after(s, step, waiting, now)
        if step == "start_review":
            starts += 1
            s = run_ended(s, now + MINUTE, blocked=True)
            last = now + MINUTE
        now += 10 * MINUTE
    assert 50 <= starts <= 56  # every 6 hours
    assert (s.status, s.attempts) == ("reviewing", 0)
    assert s.blocked == (NOW + MINUTE, last)  # not one for each of them


def test_sets_that_are_blocked_for_a_day_are_found():
    old = (NOW - 25 * HOUR, NOW - HOUR)
    found = stuck_sets([fix_set(blocked=old), fix_set("fixing", number=1, blocked=old[1:])], NOW)
    assert found == [("functions", 345, old[0])]
    # It may work again, or it does not wait for Claude.
    assert stuck_sets([fix_set(blocked=old, started=NOW), fix_set("ready", number=1, blocked=old)], NOW) == []


def test_a_skipped_set_forgets_the_blocked_runs():
    skipped = facts(issue_labels=frozenset({"pipeline:skip"}))
    s = after(fix_set(blocked=(NOW - HOUR,)), "wait", skipped, NOW)
    assert s.blocked == ()
    assert after(s, "wait", skipped, NOW + HOUR) == s


def test_a_run_that_was_not_blocked_ends_the_count():
    s = started(HOUR, blocked=(NOW - 23 * HOUR,))
    assert run_ended(s, NOW).blocked == ()
    assert run_ended(s, NOW, s.prs, s.heads).blocked == ()
    with pytest.raises(ValueError, match="blocked"):
        run_ended(s, NOW, s.prs, s.heads, blocked=True)


# --- heads that are recorded late ---

NEW = {"functions": "f2", "polars-bio": "p2"}


def test_late_heads_after_a_lost_run():
    lost = started(7 * HOUR, 1, "fixing")
    s = run_ended(lost, NOW, lost.prs, NEW)
    assert (s.status, s.attempts) == ("reviewing", 0)
    assert next_step(s, facts(heads=NEW, claude=MISSING), CONFIG, NOW)[0] == "start_review"
    # It was recorded as failed before.
    s = run_ended(run_ended(lost, NOW), NOW, lost.prs, NEW)
    assert (s.status, s.heads) == ("reviewing", NEW)


def test_late_heads_show_that_nobody_else_pushed():
    lost, seen = started(HOUR, 1, "fixing"), facts(heads=NEW)
    assert next_step(lost, seen, CONFIG, NOW)[0] == "hand_over"
    stopped = after(lost, "hand_over", seen, NOW)
    s = run_ended(stopped, NOW, lost.prs, NEW)
    assert (s.status, s.heads, s.stopped_in, s.moved) == ("reviewing", NEW, None, {})
    # The App takes its label away again.
    mine = facts(heads=NEW, claude=MISSING, removed_by={"needs-human": "pipeline[bot]"})
    assert next_step(s, mine, CONFIG, NOW)[0] == "start_review"
    # There is one more commit, by somebody else.
    other = run_ended(stopped, NOW, lost.prs, NEW | {"functions": "f3"})
    assert (other.status, other.stopped_in) == ("needs_human", "reviewing")


def test_late_heads_count_in_the_last_round_too():
    lost = started(HOUR, 1, "fixing", round=5)
    seen = facts(heads=NEW, evidence="failed")
    s = run_ended(after(lost, "hand_over", seen, NOW), NOW, lost.prs, NEW)
    assert (s.status, s.round, s.resumed_round) == ("reviewing", 5, 0)


def test_late_heads_do_not_undo_what_a_person_decided():
    lost, labels = started(HOUR, 1, "fixing"), NEEDS_HUMAN
    for seen in (facts(heads=NEW, issue_labels=labels), facts(heads=NEW, other_fix_prs=(7,)), facts()):
        s = run_ended(after(lost, "hand_over", seen, NOW), NOW, lost.prs, NEW)
        assert (s.status, s.stopped_in) == ("needs_human", "reviewing")
        assert next_step(s, replace(seen, heads=NEW, other_fix_prs=(), issue_labels=frozenset(), claude=MISSING),
                         CONFIG, NOW)[0] == "start_review"


def test_every_comment_has_its_own_key():
    s = fix_set(round=2)
    first = comment_key(s, "hand_over")
    assert comment_key(s, "hand_over") == first  # the same one again, if it was not recorded
    s = after(s, "hand_over", facts(), NOW)
    assert comment_key(s, "hand_over") != first
    assert comment_key(s, "announce_ready") != comment_key(replace(s, round=3), "announce_ready")
    with pytest.raises(ValueError):
        comment_key(s, "wait")


def test_two_sets_never_share_a_branch():
    names = [branch(fix_set(issue_repo=r, number=n)) for r in ISSUE_REPOS for n in (1, 11, 345)]
    assert len(set(names)) == 9 and "bugfix/functions-345" in names


# --- no set is stuck ---

CI = ("missing", "running", "passed", "failed")
CODEX = ({}, codex(commits=OLD), codex(status="running"), codex(), codex(1))
CLAUDE = (MISSING, review(commits=OLD), review(), review(1))


def live(s, seen, hours=24 * 30, run=lambda s, now: s):
    """Scan every 30 minutes while no person does anything. Gives the set and its comments."""
    said, now = Counter(), NOW
    for _ in range(hours * 2):
        now += 30 * MINUTE
        s = run(s, now)
        f = seen(s)
        step, _ = next_step(s, f, CONFIG, now)
        if step in ("hand_over", "announce_ready", "close"):
            said[comment_key(s, step)] += 1
        s = after(s, step, f, now)
    return s, said


@pytest.mark.parametrize("status", ["fixing", "reviewing", "full_ci"])
def test_a_set_that_nobody_changes_ends_with_a_word(status):
    for ci_state, evidence, claude, of_codex, running, accepted in product(
        CI, ("missing", "passed", "failed"), CLAUDE, CODEX, (False, True), (False, True)
    ):
        same = facts(
            ci=ci(ci_state), full_ci=ci(ci_state), evidence=evidence, claude=claude, codex=of_codex, running=running,
            review_accepted=accepted,
        )

        def seen(s):
            stopped = s.status == "needs_human"
            return replace(same, issue_labels=NEEDS_HUMAN) if stopped else same

        s, said = live(fix_set(status), seen, hours=24 * 4)
        assert s.status in ("needs_human", "ready"), same
        # Not again and again. With accept:review, the set may go on once more.
        assert 1 <= sum(said.values()) <= 1 + accepted and set(said.values()) == {1}, (said, same)


@pytest.mark.parametrize(
    "left, first, rounds",
    [
        (lambda n: 2, lambda n: 0, 3),  # the same two stay open
        (lambda n: 2, lambda n: 100 * n, 5),  # two new ones in each round
        (lambda n: 20 - n, lambda n: 100 * n, 5),
    ],
)
def test_rounds_that_work_but_never_end_green(left, first, rounds):
    def run(s, now):
        if s.status != "fixing" or not s.started:
            return s
        return run_ended(s, now, s.prs, {r: f"{r}-{s.round}" for r in s.prs})

    def seen(s):
        labels = NEEDS_HUMAN if s.status == "needs_human" else frozenset()
        return facts(
            heads=s.heads, issue_labels=labels, claude=review(left(s.round), s.heads, first=first(s.round)),
            codex=codex(commits=s.heads),
        )

    s, said = live(fix_set(), seen, run=run)
    assert (s.status, s.round, sum(said.values())) == ("needs_human", rounds, 1)


# --- which sets to start ---


def issue(number=1, labels=("confirmed", "size:S"), by="pipeline[bot]", repo="formats", **change):
    made = OpenIssue(
        repo, number, "alice", NOW - timedelta(days=100 - number), frozenset(labels),
        labelled_by={name: by for name in labels},
    )
    return replace(made, **change)


def numbers(issues, sets=(), now=NOW):
    return [f.number for f in sets_to_start(issues, list(sets), CONFIG, now)]


def others(count, status="reviewing", **change):
    return [fix_set(status, number=1000 + n, **change) for n in range(count)]


def test_the_oldest_issue_first():
    assert numbers([issue(3), issue(1), issue(2, ("confirmed", "size:M"))]) == [1, 2, 3]
    assert sets_to_start([issue(1)], [], CONFIG, NOW)[0][:2] == ("formats", 1)


@pytest.mark.parametrize(
    "change",
    [
        {"labels": ("size:S",)},
        {"labels": ("confirmed",)},
        {"labels": ("confirmed", "size:L")},
        {"labels": ("confirmed", "size:S", "size:L")},
        {"labels": ("confirmed", "size:S", "needs-human")},
        {"labels": ("confirmed", "size:S", "fixed-on-master")},
        {"labels": ("confirmed", "size:S", "pipeline:skip")},
        {"by": "mallory"},
        {"by": "pipeline"},  # a person with the name of the App
        {"labelled_by": {"confirmed": "mary", "size:S": "mallory"}},
        {"labelled_by": {"confirmed": "mallory", "size:S": "mary"}},
        {"labelled_by": {"confirmed": "mary"}},
        {"removed_by": {"needs-human": "mallory"}},
        {"removed_by": {"fixed-on-master": "mallory"}},
        {"removed_by": {"pipeline:skip": "mallory"}},
        {"removed_by": {"pipeline:skip": "pipeline[bot]"}},  # only people set it
        {"removed_by": {"needs-human": "ghost"}},
        {"fix_prs": (9,)},
        {"is_locked": True},
    ],
)
def test_issues_that_get_no_set(change):
    assert numbers([issue(1, **change), issue(2)]) == [2]


def test_a_maintainer_may_set_the_labels():
    assert numbers([issue(by="mary")]) == [1]
    other = {"confirmed": "pipeline[bot]", "size:S": "mary", "bug": "mallory"}
    assert numbers([issue(labels=("confirmed", "size:S", "bug"), labelled_by=other)]) == [1]


def test_a_stopped_issue_may_be_let_go():
    ours = {"confirmed": "pipeline[bot]", "size:S": "pipeline[bot]"}
    app = {"needs-human": "pipeline[bot]", "fixed-on-master": "pipeline[bot]"}
    assert numbers([issue(labelled_by=ours | app, removed_by=app)]) == [1]
    by = {"needs-human": "mary", "pipeline:skip": "mary", "bug": "mallory"}
    assert numbers([issue(removed_by=by)]) == [1]


@pytest.mark.parametrize("label", ["needs-human", "fixed-on-master", "pipeline:skip"])
@pytest.mark.parametrize("by", ["mary", "mallory", None])
def test_the_app_cannot_undo_what_a_person_stopped(label, by):
    # A triage after a reply removes all labels of triage, also those of a maintainer.
    labelled = {"confirmed": "pipeline[bot]", "size:S": "pipeline[bot]"} | ({label: by} if by else {})
    assert numbers([issue(labelled_by=labelled, removed_by={label: "pipeline[bot]"})]) == []


FOUR = [issue(n) for n in (1, 2, 3, 4)]


def test_the_limit_on_sets_being_fixed():
    assert numbers(FOUR) == [1, 2, 3]
    active = [*others(1, "fixing"), fix_set("full_ci", number=999)]
    assert numbers(FOUR, active) == [1]
    assert numbers(FOUR, others(4)) == []
    assert numbers(FOUR, others(3, "ready") + others(2, "closed")) == [1, 2, 3]


def test_the_limit_on_open_sets():
    waiting = others(4, "needs_human") + [fix_set("ready", number=n) for n in (1, 2, 3)]
    assert numbers(FOUR, waiting) == [1]
    assert numbers(FOUR, others(8, "ready")) == []


def test_the_limit_of_the_day():
    today = NOW.replace(hour=0)
    many = others(1, "closed", fix_starts=(today,) * 8 + (today - MINUTE,) * 5)
    assert rounds_left(many, CONFIG, NOW) == 2
    assert numbers(FOUR, many) == [1, 2]
    assert numbers(FOUR, others(2, "closed", fix_starts=(today,) * 6)) == []
    assert numbers(FOUR, others(2, "closed", fix_starts=(today,) * 6), NOW + 12 * HOUR) == [1, 2, 3]


@pytest.mark.parametrize("status", ["closed", "needs_human"])
def test_an_issue_that_had_a_set_gets_no_other(status):
    had = fix_set(status, issue_repo="formats", number=1)
    assert numbers([issue(1), issue(2), issue(1, repo="functions")], [had]) == [1, 2]
    found = sets_to_start([issue(1), issue(1, repo="functions")], [had], CONFIG, NOW)
    assert [f.repo for f in found] == ["functions"]


def test_a_new_set():
    s = new_set("functions", 345, "S", {"functions": "b1"}, NOW)
    assert (s.status, s.round, s.attempts, s.started, s.fix_starts) == ("fixing", 1, 1, NOW, (NOW,))
    none = facts(heads={}, prs_open={}, ci={}, evidence="missing", claude=MISSING, codex={})
    assert next_step(s, replace(none, running=True), CONFIG, NOW + HOUR)[0] == "wait"
    assert next_step(s, none, CONFIG, NOW + HOUR)[0] == "start_fix_round"


# --- the record ---

REPO = "repos/biodatageeks/bug-pipeline"
LOAD = ("GET", f"{REPO}/contents/sets.json?ref=state")
PUT = ("PUT", f"{REPO}/contents/sets.json")
FULL = fix_set(
    "needs_human", stopped_in="full_ci", started=NOW, attempts=2, codex_asked=ASKED_TWICE,
    resumed_round=1, hand_overs=3, blocked=(NOW,), moved={"functions": "x"}, fix_starts=(NOW,), open_findings=(2, 1), round=3,
    open_ids=(("claude-101", "codex-4309062972"), ("codex-4309062972",)),
)


def file_json(text, sha="abc"):
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode(), "sha": sha}


def text_of(*sets):
    gh = FakeGh({LOAD: file_json("[]"), PUT: {"content": {"sha": "def"}}})
    record = Sets(runner=gh)
    record.load_sets()
    record.save_sets(list(sets))
    [(_, _, payload)] = gh.writes
    assert (payload["sha"], payload["branch"]) == ("abc", "state")
    return base64.b64decode(payload["content"]).decode()


def test_round_trip():
    sets = [FULL, fix_set(number=1), new_set("formats", 2, "M", {}, NOW)]
    assert Sets(runner=FakeGh({LOAD: file_json(text_of(*sets))})).load_sets() == sets


def changed(**change):
    return json.dumps([json.loads(text_of(FULL))[0] | change])


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "{}",
        "[1]",
        "[{}]",
        changed(issue_repo="other"),
        changed(number=True),
        changed(number=0),
        changed(size="L"),
        changed(status="paused"),
        changed(status=[]),
        changed(stopped_in="closed"),
        changed(round="1"),
        changed(round=0),
        changed(attempts=-1),
        changed(base=[]),
        changed(base={"other": "b1"}),
        changed(prs={"functions": "400", "polars-bio": 600}),
        changed(prs={"functions": 400}),
        changed(heads={"functions": 1, "polars-bio": "p1"}),
        changed(open_findings=[None]),
        changed(open_findings=3),
        changed(open_ids="claude-101"),
        changed(open_ids=["claude-101"]),
        changed(open_ids=[["claude-101", 1]]),
        changed(open_ids=[[""]]),
        changed(updated="2026-12-17T12:00:00"),
        changed(updated=None),
        changed(started="yesterday"),
        changed(codex_asked=[5]),
        changed(blocked=["2026-12-17T12:00:00"]),
        changed(moved={"functions": 1}),
        json.dumps([{k: v for k, v in json.loads(text_of(FULL))[0].items() if k != "heads"}]),
        json.dumps(json.loads(text_of(FULL)) * 2),  # two sets would share a branch
    ],
)
def test_a_damaged_record_is_never_replaced(text):
    gh = FakeGh({LOAD: file_json(text)})
    record = Sets(runner=gh)
    with pytest.raises(StateError, match="sets.json"):
        record.load_sets()
    with pytest.raises(StateError, match="load"):
        record.save_sets([])
    assert gh.writes == []


def test_a_record_from_before_a_field_was_added():
    old = json.loads(text_of(new_set("formats", 2, "M", {}, NOW)))
    for name in ("blocked", "moved", "hand_overs", "stopped_in", "codex_asked"):
        del old[0][name]
    loaded = Sets(runner=FakeGh({LOAD: file_json(json.dumps(old))})).load_sets()
    assert loaded == [new_set("formats", 2, "M", {}, NOW)]


def test_a_record_from_before_the_ids_were_kept_counts_as_progress():
    s = fix_set(round=3, open_findings=(3, 3))
    item = module.to_json(s)
    assert "open_ids" not in item  # omitted at its default, as the JSON was before
    loaded = module.from_json(item)
    assert loaded == s and loaded.open_ids == ()
    assert next_step(loaded, facts(codex=codex(3)), CONFIG, NOW)[0] == "start_fix_round"
    assert module.to_json(FULL)["open_ids"] == [["claude-101", "codex-4309062972"], ["codex-4309062972"]]


def test_a_record_with_fields_of_a_newer_version():
    newer = json.loads(text_of(FULL, fix_set(number=1)))
    newer[0] |= {"later": "0.38.0", "later_flag": True, "later_list": ["formats Cargo.lock"], "later_map": {}}
    gh = FakeGh({LOAD: file_json(json.dumps(newer)), PUT: {"content": {"sha": "def"}}})
    record = Sets(runner=gh)
    loaded = record.load_sets()
    assert loaded == [FULL, fix_set(number=1)]
    record.save_sets(loaded)  # nothing has changed, so the newer fields stay in the file
    assert gh.writes == []
    record.save_sets([FULL, fix_set(number=1, round=2)])  # now they are lost, also those of the other set
    [(_, _, payload)] = gh.writes
    assert json.loads(base64.b64decode(payload["content"])) == json.loads(text_of(FULL, fix_set(number=1, round=2)))


@pytest.mark.parametrize("change", [{"status": "parked"}, {"stopped_in": "parked"}])
def test_a_status_of_a_newer_version_is_refused_by_name(change):
    record = Sets(runner=FakeGh({LOAD: file_json(changed(**change))}))
    with pytest.raises(StateError, match=r"functions #345: this version does not know the status 'parked'"):
        record.load_sets()


def test_a_field_that_is_missing_is_named():
    item = json.loads(text_of(FULL))[0]
    del item["heads"], item["prs"]
    with pytest.raises(ValueError, match="a set lacks prs, heads"):
        module.from_json(item | {"later": "0.38.0"})


def test_what_could_not_be_loaded_again_is_not_saved():
    gh = FakeGh({LOAD: file_json("[]")})
    record = Sets(runner=gh)
    record.load_sets()
    for bad in (fix_set(heads={"functions": "f1"}), fix_set(round=0), fix_set(open_findings=[1])):
        with pytest.raises(ValueError):
            record.save_sets([bad])
    assert gh.writes == []


def test_only_a_change_is_saved():
    gh = FakeGh({LOAD: file_json(text_of(FULL)), PUT: {"content": {"sha": "def"}}})
    record = Sets(runner=gh)
    with pytest.raises(StateError, match="load"):
        record.save_sets([])
    record.save_sets(record.load_sets())
    assert gh.writes == []
    for _ in range(2):
        record.save_sets([FULL, fix_set(number=1)])
    assert len(gh.writes) == 1


@pytest.mark.parametrize("field", ["updated", "started", "fix_starts", "codex_asked", "blocked"])
def test_a_time_needs_a_zone(field):
    at = NOW.replace(tzinfo=None)
    with pytest.raises(ValueError, match="zone"):
        fix_set(**{field: at if field in ("updated", "started") else (at,)})
    with pytest.raises(ValueError, match="zone"):
        rounds_left([], CONFIG, at)


def test_two_sets_of_one_issue_are_not_saved():
    gh = FakeGh({LOAD: file_json("[]")})
    record = Sets(runner=gh)
    record.load_sets()
    with pytest.raises(ValueError, match="one set"):
        record.save_sets([fix_set(), fix_set("closed")])
    assert gh.writes == []


def test_a_change_by_another_run_is_a_conflict():
    record = Sets(runner=FakeGh({LOAD: file_json("[]"), PUT: http_error(409, "does not match")}))
    record.load_sets()
    with pytest.raises(StateConflict, match="sets.json"):
        record.save_sets([FULL])


def test_create_leaves_the_record_of_triage_alone():
    ref = ("GET", f"{REPO}/git/ref/heads/state")
    gh = FakeGh({ref: {"ref": "refs/heads/state"}, PUT: {"content": {"sha": "d"}}})
    Sets(runner=gh).create()
    [(method, path, payload)] = gh.writes
    assert (method, path) == PUT and "sha" not in payload
    assert json.loads(base64.b64decode(payload["content"])) == []
    assert State(runner=gh).file == "triage.json"


class Server(FakeGh):
    """Holds sets.json. A save gives the next of `lost` as its answer, although it works.

    With `others`, another run adds a set right after the first save.
    """

    def __init__(self, sets, lost=(), others=False):
        super().__init__({})
        self.text, self.version = text_of(*sets), 1
        self.lost, self.others, self.refused = list(lost), others, []

    def answer(self, method, path, payload):
        if method == "GET":
            return file_json(self.text, f"v{self.version}")
        if self.refused:
            return self.refused.pop(0)
        if payload["sha"] != f"v{self.version}":
            return self.lost.pop(0) if self.lost else http_error(409, "does not match")
        self.text = base64.b64decode(payload["content"]).decode()
        self.version += 1
        answer = self.lost.pop(0) if self.lost else {"content": {"sha": f"v{self.version}"}}
        if self.others:
            self.text, self.others = text_of(*self.sets, fix_set(number=8)), False
            self.version += 1
        return answer

    @property
    def sets(self):
        return Sets(runner=FakeGh({LOAD: file_json(self.text)})).load_sets()


def start_review(server):
    """Record that a review was started, as the scan does. Gives how often that was decided."""
    decided = []

    def change(sets):
        decided.append(sets)
        return [after(s, "start_review", facts(), NOW) if s.number == 345 else s for s in sets]

    cli._update_sets(cli.Env(server, NOW, lambda seconds: None), change)
    return len(decided)


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("lost", [gateway_error(502), NO_NETWORK])
@pytest.mark.parametrize("times", [1, 4])  # one answer, or those of all tries
def test_a_change_whose_answer_is_lost_is_made_once(lost, others, times):
    server = Server([fix_set(number=1), fix_set()], [lost] * times, others)
    assert start_review(server) == 1
    first, changed, *more = server.sets
    assert (first, changed.attempts, len(more)) == (fix_set(number=1), 1, others)


def test_a_change_is_decided_again_after_a_conflict():
    server = Server([fix_set()])
    server.refused = [http_error(409, "does not match")]
    assert start_review(server) == 2
    assert [s.attempts for s in server.sets] == [1]


def test_a_change_that_was_not_saved_is_an_error():
    server = Server([fix_set()])
    server.refused = [gateway_error(502)] * 4
    with pytest.raises(GhError, match="502"):
        start_review(server)
    assert server.sets == [fix_set()]


def test_a_person_lets_a_set_with_a_dispute_go_on():
    seen = facts(codex=disputed())
    s = after(fix_set(), "hand_over", seen, NOW)
    assert next_step(s, replace(seen, issue_labels=NEEDS_HUMAN), CONFIG, NOW)[0] == "wait"
    assert next_step(s, seen, CONFIG, NOW)[0] == "start_fix_round"  # mary removed the label
    assert next_step(s, facts(), CONFIG, NOW)[0] == "mark_ready"  # and resolved the thread


def test_an_enhancement_with_a_size_is_not_fixed():
    # without the approval of a maintainer, an enhancement gets no set
    assert module.size_to_fix(issue(labels=("enhancement", "size:S")), CONFIG) is None


def feature(labels=("enhancement", "size:S", "approved:feature"), who="mary", **by):
    """An issue whose approval label was set by `who`, the others by the App."""
    made = issue(labels=labels)
    labelled = {**made.labelled_by, "approved:feature": who, **by}
    return replace(made, labelled_by=labelled)


def test_an_approved_feature_gets_a_set():
    i = feature()
    assert module.size_to_fix(i, CONFIG) == "S"
    assert module.kind_of(i) == "feature"
    found = sets_to_start([i], [], CONFIG, NOW)
    assert found[0].reason == "it is an approved feature request and has the size S"


@pytest.mark.parametrize(
    "i",
    [
        feature(who="alice"),  # the reporter
        feature(who="pipeline[bot]"),  # the App's own label never counts
        feature(labels=("enhancement", "size:S")),  # no approval
        feature(labels=("enhancement", "size:L", "approved:feature")),
        feature(labels=("size:S", "approved:feature")),  # no enhancement
        feature(enhancement="alice"),  # enhancement set by the reporter
    ],
    ids=["reporter", "app", "missing", "size-L", "no-enhancement", "enhancement-by-reporter"],
)
def test_features_that_get_no_set(i):
    assert module.size_to_fix(i, CONFIG) is None


def test_a_confirmed_issue_is_a_bug_also_with_the_feature_label():
    i = feature(labels=("confirmed", "size:M", "approved:feature", "enhancement"))
    assert module.size_to_fix(i, CONFIG) == "M"
    assert module.kind_of(i) == "bug"
    assert sets_to_start([i], [], CONFIG, NOW)[0].reason == "it is confirmed and has the size M"


def test_the_kind_is_kept_and_a_bug_has_none_in_json():
    base = {"functions": "b1"}
    feat = new_set("functions", 7, "S", base, NOW, kind="feature")
    bug = new_set("functions", 8, "S", base, NOW)
    assert module.to_json(feat)["kind"] == "feature"
    assert "kind" not in module.to_json(bug)
    assert module.from_json(module.to_json(feat)) == feat
    assert module.from_json(module.to_json(bug)) == bug
    assert module.from_json(module.to_json(bug)).kind == "bug"


# --- the approval of the merge ---

LANDED = {"functions": "m1"}


def approved(**change):
    return facts(approval="valid", approval_by="mary", approval_at=NOW, **change)


def test_a_valid_label_is_used_only_by_a_ready_set():
    for status, green in (("reviewing", "mark_ready"), ("full_ci", "announce_ready")):
        assert next_step(fix_set(status), approved(), CONFIG, NOW)[0] == green
        assert next_step(fix_set(status), facts(), CONFIG, NOW)[0] == green
    for state in ("valid", "stranger", "too_early"):
        step = next_step(fix_set("full_ci"), facts(approval=state), CONFIG, NOW)[0]
        assert step == "announce_ready"
    assert next_step(fix_set("ready"), facts(), CONFIG, NOW)[0] == "wait"
    for state in ("none", "withdrawn", "taken"):
        assert next_step(fix_set("ready"), facts(approval=state), CONFIG, NOW)[0] == "wait"


def test_approve_copies_the_heads_and_names_the_approver():
    s = fix_set("ready", updated=NOW - 2 * HOUR)
    assert next_step(s, approved(), CONFIG, NOW) == ("approve", "mary approved the merge")
    landing = after(s, "approve", approved(), NOW)
    assert landing.status == "landing"
    assert (landing.approved, landing.approved_by, landing.approved_at) == (PUSHED, "mary", NOW)
    assert landing.approvals == 1 and landing.heads == PUSHED
    # The key is the label event: the same event is never answered twice, a new one is.
    assert comment_key(s, "approve", NOW) == "approve-1797508800"
    assert comment_key(landing, "approve", NOW) == comment_key(s, "approve", NOW)
    assert comment_key(s, "approve", NOW + MINUTE) != comment_key(s, "approve", NOW)
    with pytest.raises(ValueError, match="time of the label event"):
        comment_key(s, "approve")


def test_a_changed_head_hands_over_instead_of_approving():
    s = fix_set("ready")
    step, why = next_step(s, approved(heads=PUSHED | {"functions": "x"}), CONFIG, NOW)
    assert (step, "functions" in why) == ("hand_over", True)


@pytest.mark.parametrize("state", ["stranger", "too_early"])
def test_a_label_that_does_not_count_is_refused_once_for_each_time_it_was_set(state):
    s = fix_set("ready")
    seen = facts(approval=state, approval_by="eve", approval_at=NOW)
    step, why = next_step(s, seen, CONFIG, NOW)
    assert step == "refuse_approval" and "eve" in why
    refused = after(s, "refuse_approval", seen, NOW)
    assert refused.status == "ready" and refused.approved == {}
    assert comment_key(refused, "refuse_approval", NOW) == "refuse_approval-1797508800"
    assert refused.approvals == 1


def test_a_landing_set_without_the_facts_of_its_landing_stops():
    s = fix_set("landing", approved=PUSHED, merged=LANDED)
    for seen in (facts(), facts(prs_open=ONE_CLOSED, prs_merged=frozenset({"functions"}))):
        assert next_step(s, seen, CONFIG, NOW) == ("hand_over", "landing is switched off")
    assert next_step(s, facts(prs_open=ALL_CLOSED, prs_merged=frozenset(PUSHED)), CONFIG, NOW)[0] == "close"
    assert next_step(s, facts(issue_open=False), CONFIG, NOW)[0] == "close"


def test_landing_counts_for_open_sets_and_not_for_fixing_sets():
    landing = [fix_set("landing", number=n) for n in (1, 2, 3)]
    issue = OpenIssue(
        "functions", 9, "reporter", NOW - HOUR, frozenset({"confirmed", "size:S"}),
        labelled_by={"confirmed": CONFIG.app, "size:S": CONFIG.app},
    )  # fmt: skip
    assert [f.number for f in sets_to_start([issue], landing, CONFIG, NOW)] == [9]
    full = [fix_set("landing", number=n) for n in range(1, 9)]
    assert sets_to_start([issue], full, CONFIG, NOW) == []


def test_a_set_that_stopped_in_landing_goes_on_as_ready_and_keeps_what_it_did():
    s = fix_set(
        "landing", approved=PUSHED, approved_by="mary", approved_at=NOW, approvals=1,
        merged=LANDED, tags={"functions": "v1.2.3"}, queued={"functions": NOW}, release_asked={"formats": NOW},
    )  # fmt: skip
    stopped = after(s, "hand_over", facts(heads=PUSHED | {"functions": "x"}), NOW)
    assert (stopped.status, stopped.stopped_in) == ("needs_human", "landing")
    letting_go = facts(removed_by={"needs-human": "mary"})
    assert next_step(stopped, letting_go, CONFIG, NOW)[0] == "wait"  # a set that is ready waits
    resumed = after(stopped, "wait", letting_go, NOW)
    assert resumed.status == "ready" and resumed.approved == {} and resumed.stopped_in is None
    # What was merged and released stays, and what was asked for. The queue belonged to the old approval.
    assert (resumed.merged, resumed.tags, resumed.queued) == (s.merged, s.tags, {})
    assert resumed.release_asked == s.release_asked
    # It needs a new approval.
    assert next_step(resumed, letting_go, CONFIG, NOW)[0] == "wait"


def test_the_new_fields_survive_a_round_trip():
    s = fix_set(
        "landing", approved=PUSHED, approved_by="mary", approved_at=NOW, approvals=2, merged=LANDED,
        tags={"formats": "v1"}, queued={"functions": NOW}, release_asked={"formats": NOW}, land_problem="x",
        landed={"polars-bio": "p2"}, reached={"merged functions": NOW}, land_error="y", stopping="z",
    )  # fmt: skip
    assert Sets(runner=FakeGh({LOAD: file_json(text_of(s))})).load_sets() == [s]


def test_a_record_without_the_fields_of_the_approval_loads():
    old = json.loads(text_of(FULL))
    for name in ("approved", "approved_by", "approved_at", "approvals", "merged", "tags", "queued",
                 "release_asked", "landed", "land_problem",
                 "reached", "land_error", "stopping"):  # fmt: skip
        assert name not in old[0]  # a set without an approval does not even write them
    loaded = Sets(runner=FakeGh({LOAD: file_json(json.dumps(old))})).load_sets()
    assert loaded == [FULL]
    assert (loaded[0].approved, loaded[0].approvals, loaded[0].land_problem) == ({}, 0, "")


@pytest.mark.parametrize(
    "change",
    [
        {"approved": {"other": "x"}}, {"approvals": -1}, {"approved_by": 1}, {"approved_at": "2026-12-17T12:00:00"},
        {"tags": {"polars-bio": "v1"}}, {"queued": {"functions": "yesterday"}}, {"land_problem": None},
        {"reached": {"merged formats": "x"}}, {"reached": []}, {"land_error": 1}, {"stopping": None},
    ],
)  # fmt: skip
def test_a_damaged_field_of_the_approval_is_never_replaced(change):
    record = Sets(runner=FakeGh({LOAD: file_json(changed(**change))}))
    with pytest.raises(StateError, match="sets.json"):
        record.load_sets()


# --- resuming a landing set (review round 1) ---

OLD_KEYS = {
    "issue_repo", "number", "size", "status", "round", "base", "prs", "heads", "open_findings", "updated",
    "started", "attempts", "fix_starts", "blocked", "codex_asked", "resumed_round", "stopped_in",
    "hand_overs", "moved", "evidence", "fix_run", "resolved",
}  # fmt: skip
ONE_MERGED = dict(prs_open=ONE_CLOSED, prs_merged=frozenset({"functions"}))


def resumed(**change):
    """What a landing set that stopped after the merge of its first PR is when it goes on."""
    s = fix_set("landing", approved=PUSHED, approved_by="mary", approved_at=NOW - 2 * HOUR, approvals=1, merged=LANDED)
    stopped = after(s, "hand_over", facts(), NOW - HOUR)
    return replace(after(stopped, "wait", facts(removed_by={"needs-human": "mary"}), NOW), **change)


def test_a_resumed_set_with_a_merged_pr_takes_a_new_approval():
    s = resumed()
    assert (s.status, s.merged) == ("ready", LANDED)
    new = dict(approval_by="mary", approval_at=NOW)
    assert next_step(s, facts(approval="valid", **new, **ONE_MERGED), CONFIG, NOW)[0] == "approve"
    assert next_step(s, facts(approval="stranger", **new, **ONE_MERGED), CONFIG, NOW)[0] == "refuse_approval"
    assert next_step(s, facts(**ONE_MERGED), CONFIG, NOW)[0] == "wait"
    # The merged PR's head is no foreign push either.
    assert next_step(s, facts(heads=PUSHED | {"functions": "merge-commit"}, **ONE_MERGED), CONFIG, NOW)[0] == "wait"


def test_a_pr_that_a_person_merged_in_a_set_that_never_landed_behaves_as_before():
    s = fix_set("ready")
    seen = facts(approval="valid", approval_by="mary", approval_at=NOW, **ONE_MERGED)
    assert next_step(s, seen, CONFIG, NOW) == ("wait", "a person is merging the PRs")
    assert next_step(s, replace(seen, prs_open=ONE_CLOSED, heads=PUSHED | {"polars-bio": "x"}), CONFIG, NOW)[0] == "wait"


def test_a_label_that_is_not_newer_than_the_last_approval_is_not_a_new_approval():
    s = resumed()  # approved at NOW - 2 * HOUR, stopped at NOW - HOUR
    for at in (NOW - HOUR, NOW - 2 * HOUR + MINUTE, NOW - 2 * HOUR):
        old = facts(approval="valid", approval_by="mary", approval_at=at)
        assert next_step(s, old, CONFIG, NOW)[0] == "refuse_approval"  # and that says why
    new = facts(approval="valid", approval_by="mary", approval_at=NOW - HOUR + MINUTE)
    assert next_step(s, new, CONFIG, NOW)[0] == "approve"


def test_a_set_without_an_approval_is_written_with_the_old_keys():
    assert set(module.to_json(fix_set("ready"))) == OLD_KEYS
    assert set(module.to_json(new_set("formats", 2, "M", {}, NOW))) == OLD_KEYS
    landing = module.to_json(resumed(approved={}, approved_by="", approved_at=None, approvals=0, merged={}))
    assert set(landing) == OLD_KEYS
    full = module.to_json(resumed())
    assert set(full) - OLD_KEYS == {"approved_by", "approved_at", "approvals", "merged"}
    assert module.from_json(full) == resumed()
    assert module.from_json(module.to_json(fix_set("ready"))) == fix_set("ready")


def test_needs_human_always_stops_a_landing_set_and_a_ready_set_is_not_approved_first():
    landing = fix_set("landing", approved=PUSHED)
    stop = facts(issue_labels=NEEDS_HUMAN, review_accepted=True)
    assert next_step(landing, stop, CONFIG, NOW)[0] == "hand_over"
    assert next_step(landing, replace(stop, review_accepted=False), CONFIG, NOW)[0] == "hand_over"
    ready = fix_set("ready")
    seen = facts(issue_labels=NEEDS_HUMAN, approval="valid", approval_by="mary", approval_at=NOW)
    assert next_step(ready, seen, CONFIG, NOW)[0] == "wait"
    assert next_step(ready, replace(seen, approval="stranger"), CONFIG, NOW)[0] == "wait"
    # reviewing and the other states stay as they are.
    assert next_step(fix_set("reviewing"), replace(stop, review_accepted=True), CONFIG, NOW)[0] == "mark_ready"
    assert next_step(fix_set("reviewing"), replace(stop, review_accepted=False), CONFIG, NOW)[0] == "hand_over"


# --- the end of a run of land.yml ---

PUSHED_HEAD = ("polars-bio", "p2")


def landing_run(status="landing", **change):
    s = fix_set(status, approved=PUSHED, merged=LANDED, attempts=2, started=NOW - HOUR, evidence="passed", **change)
    return replace(s, updated=NOW - HOUR)


@pytest.mark.parametrize("evidence, attempts", [("passed", 0), ("failed", 0), ("missing", 2)])
def test_a_landing_run_that_pushed_records_its_head_and_the_proof_of_it(evidence, attempts):
    s = landing_run(land_problem="older")
    new = module.land_ended(s, NOW, PUSHED_HEAD, evidence, "")
    assert new.heads == PUSHED | {"polars-bio": "p2"} and new.landed == {"polars-bio": "p2"}
    assert (new.evidence, new.started, new.attempts, new.updated, new.land_problem) == (evidence, None, attempts, NOW, "")
    assert new.approved == PUSHED and new.status == "landing"


def test_a_landing_run_that_pushed_is_recorded_also_after_a_hand_over():
    stopped = landing_run("needs_human", stopped_in="landing")
    new = module.land_ended(stopped, NOW, PUSHED_HEAD, "passed", "")
    assert new.heads["polars-bio"] == new.landed["polars-bio"] == "p2"
    assert (new.status, new.stopped_in, new.started) == ("needs_human", "landing", None)
    assert new.updated == stopped.updated  # the time of the stop tells which merges were the queue's
    # One that is being handed over stays so.
    going = module.land_ended(landing_run(stopping="why"), NOW, PUSHED_HEAD, "passed", "")
    assert going.stopping == "why" and going.landed == {"polars-bio": "p2"}


def test_a_landing_run_with_a_problem_stops_the_landing_but_not_the_next_one():
    new = module.land_ended(landing_run(), NOW, None, "missing", "the PR conflicts with master in src/lib.rs")
    assert new.land_problem == "the PR conflicts with master in src/lib.rs"
    assert (new.started, new.heads, new.landed, new.evidence) == (None, PUSHED, {}, "passed")
    # After a hand-over nobody is left to tell, and a new approval starts without it.
    late = module.land_ended(landing_run("needs_human", stopped_in="landing"), NOW, None, "missing", "conflict")
    assert late.land_problem == "" and late.started is None


def test_a_landing_run_that_was_lost_still_counts_as_one():
    new = module.land_ended(landing_run(), NOW, None, "missing", "")
    assert (new.started, new.attempts, new.land_problem, new.updated) == (None, 2, "", NOW)


def test_a_landing_run_records_only_a_head_of_a_pr_of_the_set():
    with pytest.raises(ValueError, match="no PR"):
        module.land_ended(landing_run(), NOW, ("formats", "x"), "passed", "")
