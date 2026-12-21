"""The ways on in the comment of a hand-over: each one that is offered works, as `next_step` decides."""

from dataclasses import replace

import pytest

from bugpipe import loop
from bugpipe.sets import next_step
from test_loop import LandSim, approve_again, check, sha, stopped
from test_sets import (
    ALL_CLOSED,
    ASKED_TOO_LONG_AGO,
    CONFIG,
    HOUR,
    MISSING,
    NEEDS_HUMAN,
    NOW,
    ONE_CLOSED,
    PUSHED,
    after,
    ci,
    codex,
    disputed,
    facts,
    fix_set,
    ids,
    review,
    started,
)

GO_ON = "- Remove the label needs-human: the set goes on"
FIRST = "- First this has to change, or the set stops here again: "
ACCEPT = f"- Add the label {loop.ACCEPT}"
END = "- Close the PRs, which ends the set."
LET_GO = {"issue_labels": frozenset({"confirmed", "size:S"}), "removed_by": {"needs-human": "mary"}}
WAITED = {"updated": NOW - 7 * HOUR}


def ways(text):
    return text.split("**Ways on:**\n")[1].split("\n\n")[0].split("\n")


def handed(s, f):
    """The ways on that the comment offers, and the set after the hand-over."""
    step, reason = next_step(s, f, CONFIG, NOW)
    assert step == "hand_over", (step, reason)
    return ways(loop.hand_over_text(s, reason, f, CONFIG)), after(s, "hand_over", f, NOW)


@pytest.mark.parametrize(
    "s, f, accept",
    [
        (fix_set(), facts(issue_labels=NEEDS_HUMAN), False),
        (fix_set(), facts(issue_labels=NEEDS_HUMAN, claude=review(1)), True),
        (fix_set(round=5), facts(claude=review(1)), True),
        (fix_set(round=5), facts(claude=review(1), ci=ci("running")), True),  # it counts once CI is green
        (fix_set(round=5), facts(ci=ci("failed")), False),
        (fix_set(round=5), facts(evidence="failed"), False),
        (fix_set(round=5, conflicts=("polars-bio a.py",)), facts(), False),
        (fix_set("fixing", round=6), facts(claude=review(1)), False),
        (fix_set(round=3, open_findings=(3, 3), open_ids=(ids("codex", 3),) * 2), facts(codex=codex(3)), True),
        (fix_set(), facts(codex=disputed()), True),
        (fix_set(codex_asked=ASKED_TOO_LONG_AGO), facts(codex={}), True),
        (started(6 * HOUR, 3), facts(claude=MISSING), True),
        (started(6 * HOUR, 3, "fixing"), facts(), False),
        (started(6 * HOUR, 3, updating=True), facts(), False),
        (fix_set(attempts=3), facts(conflicting=frozenset({"functions"})), False),
    ],
)  # fmt: skip
def test_the_set_goes_on_without_the_label_and_accept_is_offered_only_if_it_changes_something(s, f, accept):
    offered, stopped_set = handed(s, f)
    assert offered[0].startswith(GO_ON) and offered[-1] == END
    assert any(x.startswith(ACCEPT) for x in offered) == accept and len(offered) == 2 + accept
    step, why = next_step(stopped_set, replace(f, **LET_GO), CONFIG, NOW)
    assert step not in ("hand_over", "close"), why
    # The label alone, as soon as CI is green.
    green = replace(f, issue_labels=NEEDS_HUMAN, removed_by={}, review_accepted=True)
    green = replace(green, ci=f.full_ci if accept else f.ci)
    assert (next_step(stopped_set, green, CONFIG, NOW)[0] == "mark_ready") == (accept or f == facts(issue_labels=NEEDS_HUMAN))


@pytest.mark.parametrize(
    "s, f, first, changed",
    [
        (fix_set(), facts(other_fix_prs=(77,)), "a person opened a fix PR", {"other_fix_prs": ()}),
        (fix_set("ready"), facts(other_fix_prs=(77,)), "a person opened a fix PR", {"other_fix_prs": ()}),
        (fix_set(), facts(prs_open=ONE_CLOSED), "the PR in functions was closed", {"prs_open": facts().prs_open}),
        (fix_set(), facts(heads=PUSHED | {"functions": "x"}), "somebody else pushed", {"heads": PUSHED}),
        (fix_set(**WAITED), facts(ci=ci("missing")), "CI has not finished in polars-bio", {"ci": ci("passed")}),
        (fix_set(**WAITED), facts(evidence="missing"), "the evidence is missing", {"evidence": "passed"}),
    ],
)
def test_what_must_change_first_is_said(s, f, first, changed):
    offered, stopped_set = handed(s, f)
    assert offered[0].startswith(FIRST + first) and offered[0].endswith("Then remove the label needs-human.")
    assert offered[1:] == [END]
    f = replace(f, **LET_GO)
    assert next_step(stopped_set, f, CONFIG, NOW)[0] in ("hand_over", "wait")
    ends = next_step(stopped_set, replace(f, **changed), CONFIG, NOW)
    assert ends[0] == "mark_ready" or ends == ("wait", "a person has to merge the PRs")


def test_after_a_merge_by_hand_only_the_other_prs_are_left():
    f = facts(prs_open=ONE_CLOSED, prs_merged=frozenset({"functions"}))
    offered, stopped_set = handed(fix_set(), f)
    assert offered == [
        "- Merge the PRs that are left by hand, in this order, which ends the set.",
        "- Close the PRs that are left, which ends the set.",
    ]
    f = replace(f, **LET_GO)
    assert next_step(stopped_set, f, CONFIG, NOW)[0] == "hand_over"
    for merged in ({"functions"}, set(PUSHED)):
        done = replace(f, prs_open=ALL_CLOSED, prs_merged=frozenset(merged))
        assert next_step(stopped_set, done, CONFIG, NOW)[0] == "close"


@pytest.mark.parametrize("result", ["update", "conflict"])
def test_a_refused_update_says_that_the_label_alone_does_not_help(result):
    s = fix_set(updating=True)
    text = loop.hand_over_text(s, "why", loop.neutral_facts(s), CONFIG, result)
    first, by_hand, end = ways(text)
    assert first.startswith("- Remove the label needs-human only after `master` has changed") and "again" in first
    assert "yourself" in by_hand and "merge them by hand, in this order" in by_hand and end == END
    assert loop.ACCEPT not in text and "more rounds" not in text


@pytest.mark.parametrize("result", ["give-up", "too-large"])
def test_after_claude_gave_up_a_comment_on_the_issue_comes_first(result):
    s = fix_set("fixing", prs={}, heads={})
    offered = ways(loop.hand_over_text(s, "why", loop.neutral_facts(s), CONFIG, result))
    assert "in a comment on this issue" in offered[0] and "Then remove the label needs-human" in offered[0]
    # No PR is there to close.
    assert offered[1:] == ["- Close this issue, which ends the set."]
    assert ways(loop.hand_over_text(fix_set("fixing"), "why", facts(), CONFIG, result))[1:] == [END]


# --- landing ---

AGAIN = "- Remove the label needs-human, then add `approved:merge` to the first PR again"


def red(sim):
    sim.world.checks = lambda repo, commit: [check("ci-ok", conclusion="failure")]


def switched_off(sim):
    sim.switch = False


def skipped(sim):
    sim.world.label("formats", 299, "pipeline:skip", "mary")


def other_pr(sim):
    sim.world.fix_prs = lambda repo, n: [77] if n == 299 else []
    sim.world.label("formats", 299, "needs-human", "mary")


def moved(sim):
    sim.world.prs["polars-bio", 542].head = sha("fee")


@pytest.mark.parametrize(
    "change, first",
    [
        (red, "CI failed in formats"),
        (switched_off, "landing is switched off"),
        (skipped, "the issue has the label pipeline:skip"),
        (other_pr, "a person opened a fix PR"),
        (moved, "somebody else pushed to the branch in polars-bio"),
    ],
)
def test_a_landing_that_would_stop_again_says_what_must_change_first(change, first):
    sim = LandSim(approved=(299,))
    sim.scan()
    change(sim)
    offered = ways(stopped(sim))
    assert offered[0].startswith(FIRST + first)
    assert "Then remove the label needs-human, and add `approved:merge` to the first PR again" in offered[0]
    assert offered[1:] == ["- Merge the other PRs by hand, in this order.", "- Close this issue, which ends the set."]


def test_a_landing_that_a_person_stopped_goes_on_with_a_new_approval():
    sim = LandSim(approved=(299,))
    sim.scan()
    sim.world.label("formats", 299, "needs-human", "mary")
    assert ways(stopped(sim))[0].startswith(AGAIN)
    approve_again(sim)
    sim.run()
    assert sim.status()[299] == "closed"


def test_a_problem_of_the_landing_commit_comes_again():
    sim = LandSim(approved=(299,))
    sim.scan()
    s = replace(sim.set_of(299), land_problem="the PR in polars-bio conflicts with master in `a.py`")
    f = loop.read_facts(sim.world, s, CONFIG, sim.world.clock, landing=True).facts
    assert s.status == "landing"
    assert ways(loop.hand_over_text(s, s.land_problem, f, CONFIG))[0].startswith(FIRST + "the PR in polars-bio")
