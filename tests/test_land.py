from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bugpipe.config import load_config
from bugpipe.github import QueueRemoval, WorkflowRun
from bugpipe.land import (
    APPROVE,
    Approval,
    LandFacts,
    approval_state,
    behind,
    land_step,
    last_progress,
    left_queue,
    releases_due,
    wanted_pins,
)
from bugpipe.reviews import Review
from bugpipe.sets import Facts, FixSet, after, next_step

CONFIG = replace(load_config(Path("config/pipeline.toml")), approvers=("mwiewior", "biodatageek"))
PUSHED = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
AFTER = PUSHED + timedelta(minutes=5)
BEFORE = PUSHED - timedelta(minutes=5)
APP_NAME = CONFIG.app
CODEX = f"mwiewior via {CONFIG.request_app}"


def label(by, at):
    return Approval(True, by, at, None)


def removed(by):
    return Approval(False, "mwiewior", BEFORE, by)


def test_the_label_is_named_as_the_plan_says():
    assert APPROVE == "approved:merge"
    assert CONFIG.approvers == ("mwiewior", "biodatageek")


@pytest.mark.parametrize(
    "approval, pushed, state",
    [
        (label("mwiewior", AFTER), PUSHED, "valid"),
        (label("biodatageek", AFTER), PUSHED, "valid"),
        (label("mwiewior", BEFORE), PUSHED, "too_early"),
        (label("biodatageek", BEFORE), PUSHED, "too_early"),
        # While landing, the pipeline's own commits are younger than the approval.
        (label("mwiewior", BEFORE), None, "valid"),
        (label(CODEX, AFTER), PUSHED, "stranger"),
        (label(CODEX, AFTER), None, "stranger"),
        (label("a-collaborator", AFTER), PUSHED, "stranger"),
        (label(APP_NAME, AFTER), PUSHED, "stranger"),
        # While landing, the App only puts back what somebody else took away from an approver.
        (label(APP_NAME, AFTER), None, "valid"),
        (label("a-collaborator", BEFORE), PUSHED, "stranger"),  # not an approver, so not "too early"
        (label(None, None), PUSHED, "stranger"),
        (removed("biodatageek"), PUSHED, "withdrawn"),
        (removed("mwiewior"), None, "withdrawn"),
        (removed("a-collaborator"), PUSHED, "taken"),
        (removed(CODEX), PUSHED, "taken"),
        (removed(APP_NAME), PUSHED, "none"),  # the App took it away itself
        (Approval(False, None, None, None), PUSHED, "none"),
    ],
)
def test_approval_state(approval, pushed, state):
    assert approval_state(approval, pushed, CONFIG) == state


# --- the next step of a landing ---

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
HEADS = {"formats": "f1", "polars-bio": "p1"}
APPROVED = label("mwiewior", NOW - 5 * HOUR)
GREEN = frozenset({"bug-pipeline/approval", "bug-pipeline/pins"})
TAG = "v1.17.2"


def landing_set(**change):
    made = FixSet(
        issue_repo="formats", number=299, size="S", status="landing", round=1, base={},
        prs={"formats": 306, "polars-bio": 542}, heads=HEADS, open_findings=(), updated=NOW - HOUR,
        approved=HEADS, approved_by="mwiewior", approved_at=NOW - 5 * HOUR, approvals=1,
    )  # fmt: skip
    return replace(made, **change)


def land(**change):
    """The first PR may be queued."""
    green = LandFacts(
        approval=APPROVED, queued=frozenset(), removed={}, merged={}, tags={}, releases={}, pins={},
        master_pins={}, mergeable={"formats": True, "polars-bio": True}, ci_ok={"formats": "passed"},
        reported={"formats": GREEN}, at=NOW,
    )  # fmt: skip
    return replace(green, **change)


def upstream_done(**change):
    """formats is merged and released, and the PR of polars-bio has the release and may be queued."""
    done = dict(
        merged={"formats": "m1"}, tags={"formats": TAG}, pins={"polars-bio": {"formats": TAG}},
        master_pins={"polars-bio": {"formats": "v1.17.1"}}, ci_ok={"polars-bio": "passed"},
        reported={"polars-bio": GREEN},
    )  # fmt: skip
    return land(**done | change)


def facts(of=None, **change):
    of = land() if of is None else of
    green = Facts(
        issue_open=True, issue_labels=frozenset(), heads=HEADS,
        prs_open={repo: repo not in of.merged for repo in HEADS}, other_fix_prs=(), ci={}, evidence="passed",
        claude=Review("missing", {}, ()), codex={}, running=False, prs_merged=frozenset(of.merged),
        approval="valid", approval_by="mwiewior", approval_at=NOW - 5 * HOUR, land=of,
    )  # fmt: skip
    return replace(green, **change)


def run(id, created, done=True, worked=False):
    return WorkflowRun(id, "bug-pipeline-release", created, done, worked)


OTHER = landing_set(number=301, prs={"formats": 307, "polars-bio": 545}, approved_at=NOW - HOUR)
ALONE = dict(prs={"polars-bio": 542}, heads={"polars-bio": "p1"}, approved={"polars-bio": "p1"})
ALL = {"formats": "m1", "polars-bio": "m2"}
MERGED = {"formats": "m1"}
FAILED = (run(1, NOW - 2 * HOUR), run(2, NOW - HOUR))
LANDED = dict(heads=HEADS | {"polars-bio": "p2"}, landed={"polars-bio": "p2"})

RULES = {
    # 1
    "withdrawn": ({}, facts(land(approval=removed("mwiewior")), approval="withdrawn"), "hand_over", "`mwiewior`"),
    "stranger": ({}, facts(approval="stranger", approval_by="eve"), "hand_over", "`eve`"),
    "label gone": ({}, facts(approval="none"), "hand_over", "approved:merge"),
    "label taken": ({}, facts(approval="taken"), "enqueue", "formats"),
    "head of somebody else": ({}, facts(heads=HEADS | {"polars-bio": "x"}), "hand_over", "polars-bio"),
    "head not approved": (dict(approved=HEADS | {"polars-bio": "p0"}), facts(), "hand_over", "polars-bio"),
    "closed": ({}, facts(prs_open={"formats": True, "polars-bio": False}), "hand_over", "closed"),
    "land problem": (dict(land_problem="conflict in a.py"), facts(), "hand_over", "conflict in a.py"),
    "somebody else's head stops also during a run": (
        dict(started=NOW - MINUTE), facts(running=True, heads=HEADS | {"formats": "x"}), "hand_over", "formats"),
    # 2
    "run under way": (dict(started=NOW - HOUR), facts(running=True), "wait", "under way"),
    "run not listed yet": (dict(started=NOW - MINUTE), facts(), "wait", "under way"),
    "run has pushed and goes on": (
        dict(started=NOW - HOUR, merged=MERGED, tags={"formats": TAG}),
        facts(upstream_done(), running=True, heads=HEADS | {"polars-bio": "p2"}, unrecorded=frozenset({"polars-bio"})),
        "wait", "under way"),
    "pushed but not recorded": (
        {}, facts(upstream_done(), heads=HEADS | {"polars-bio": "p2"}, unrecorded=frozenset({"polars-bio"})),
        "start_land", "recorded"),
    "second lost run": (
        dict(started=NOW - HOUR, attempts=2), facts(upstream_done(pins={})), "start_land", "polars-bio"),
    "third lost run": (dict(started=NOW - HOUR, attempts=3), facts(upstream_done(pins={})), "hand_over", "3 runs"),
    # 3
    "left the queue": (
        dict(queued={"formats": NOW - HOUR}), facts(land(removed={"formats": "merge_conflict"})),
        "hand_over", "merge_conflict"),
    "the App took it out": (dict(queued={"formats": NOW - HOUR}), facts(), "enqueue", "formats"),
    "queued for too long": (
        dict(queued={"formats": NOW - 4 * HOUR - MINUTE}), facts(land(queued=frozenset({"formats"}))),
        "hand_over", "4 hours"),
    # 4
    "in the queue": (
        dict(queued={"formats": NOW - 4 * HOUR}), facts(land(queued=frozenset({"formats"}))), "wait", "queue"),
    # 5
    "no tag yet": ({}, facts(upstream_done(tags={})), "wait", "release of formats"),
    "one release failed": ({}, facts(upstream_done(tags={}, releases={"formats": FAILED[:1]})), "wait", "release"),
    "two releases failed": (
        {}, facts(upstream_done(tags={}, releases={"formats": FAILED})), "hand_over", "release of formats"),
    "they failed before the approval": (
        dict(approved_at=NOW - MINUTE), facts(upstream_done(tags={}, releases={"formats": FAILED})), "wait", "release"),
    # 6
    "mergeable is not known": ({}, facts(land(mergeable={})), "wait", "conflicts"),
    "formats conflicts": ({}, facts(land(mergeable={"formats": False})), "hand_over", "conflicts with master"),
    "pins a commit": (
        {}, facts(upstream_done(pins={"polars-bio": {"formats": "a" * 40}})), "start_land", TAG),
    "master has a newer tag": (
        {}, facts(upstream_done(master_pins={"polars-bio": {"formats": "v1.17.10"}})), "start_land", "v1.17.10"),
    "polars-bio conflicts": (
        {}, facts(upstream_done(mergeable={"polars-bio": False})), "start_land", "conflicts with master"),
    "no upstream repo, conflicts": (
        ALONE, facts(land(mergeable={"polars-bio": False})), "hand_over", "conflicts with master"),
    "no upstream repo": (
        ALONE, facts(land(ci_ok={"polars-bio": "passed"}, reported={"polars-bio": GREEN})), "enqueue", "polars-bio"),
    "pins of the landing commit are not readable": (LANDED, facts(
        upstream_done(pins={}), heads=LANDED["heads"]), "hand_over", "pins"),
    # After a lost answer, the recorded landing commit may be an earlier one.
    "landing commit on an older tag": (LANDED, facts(
        upstream_done(pins={"polars-bio": {"formats": "v1.17.1"}}), heads=LANDED["heads"]), "start_land", TAG),
    "landing commit on an older master": (LANDED, facts(
        upstream_done(mergeable={"polars-bio": False}), heads=LANDED["heads"]), "start_land", "conflicts with master"),
    # 7
    "evidence failed": ({}, facts(evidence="failed"), "hand_over", "evidence"),
    "evidence missing": ({}, facts(evidence="missing"), "wait", "evidence"),
    "ci-ok failed": ({}, facts(land(ci_ok={"formats": "failed"})), "hand_over", "CI failed"),
    "ci-ok failed, but a new run goes on": (
        {}, facts(land(ci_ok={"formats": "failed"}, busy=frozenset({"formats"}))), "wait", "CI"),
    "ci-ok is green, but a run goes on": ({}, facts(land(busy=frozenset({"formats"}))), "wait", "CI"),
    "no ci-ok": ({}, facts(land(ci_ok={})), "wait", "ci-ok"),
    "ci-ok runs": ({}, facts(land(ci_ok={"formats": "running"})), "wait", "ci-ok"),
    "no approval report": ({}, facts(land(reported={})), "wait", "bug-pipeline/approval"),
    "no pins report": (
        {}, facts(upstream_done(reported={"polars-bio": frozenset({"bug-pipeline/approval"})})),
        "wait", "bug-pipeline/pins"),
    "formats has no pins report": (
        {}, facts(land(reported={"formats": frozenset({"bug-pipeline/approval"})})), "enqueue", "formats"),
    # 9
    "ready": ({}, facts(), "enqueue", "formats"),
    "its own landing commit": (LANDED, facts(upstream_done(), heads=LANDED["heads"]), "enqueue", "polars-bio"),
    # 10
    "all merged, no tag": ({}, facts(land(merged=ALL)), "wait", "release of formats"),
    "all merged, releases failed": (
        {}, facts(land(merged=ALL, releases={"formats": FAILED})), "hand_over", "release of formats"),
    "all merged and released": ({}, facts(land(merged=ALL, tags={"formats": TAG})), "finish_landing", "merged"),
}  # fmt: skip


@pytest.mark.parametrize("change, seen, step, why", RULES.values(), ids=RULES)
def test_land_step(change, seen, step, why):
    s = landing_set(**change)
    found, reason = land_step(s, seen, [s], NOW)
    assert (found, why in reason) == (step, True), reason


# 8


@pytest.mark.parametrize(
    "other, step",
    [
        (replace(OTHER, queued={"formats": NOW}), "wait"),
        (replace(OTHER, queued={"formats": NOW}, merged=MERGED), "enqueue"),  # it is through
        (replace(OTHER, queued={"polars-bio": NOW}), "enqueue"),  # another queue
        (OTHER, "enqueue"),
    ],
)
def test_one_pr_of_the_pipeline_at_a_time_in_each_queue(other, step):
    s = landing_set()
    assert land_step(s, facts(), [s, other], NOW)[0] == step
    assert behind(s, facts(), [s, other], NOW) is (step == "wait")


# --- the pins ---


def test_the_newer_tag_is_wanted_and_only_of_repos_of_the_set():
    s = landing_set(
        prs={"formats": 1, "functions": 2, "polars-bio": 3}, heads=HEADS | {"functions": "u1"},
    )  # fmt: skip
    f = land(
        tags={"formats": "v1.17.10", "functions": "v0.27.1"},
        master_pins={"functions": {"formats": "v1.17.9"}, "polars-bio": {"formats": "v1.17.9", "functions": "v0.28.0"}},
    )
    assert wanted_pins(s, f, "polars-bio") == {"formats": "v1.17.10", "functions": "v0.28.0"}
    assert wanted_pins(s, f, "functions") == {"formats": "v1.17.10"}
    assert wanted_pins(s, f, "formats") == {}
    assert wanted_pins(landing_set(), f, "polars-bio") == {"formats": "v1.17.10"}  # functions is not of this set
    # A commit on master is no release that could be newer.
    commit = replace(f, master_pins={"polars-bio": {"formats": "a" * 40}})
    assert wanted_pins(landing_set(), commit, "polars-bio") == {"formats": "v1.17.10"}


# --- the releases ---


def due(*pairs, now=NOW):
    return releases_due([s for s, _ in pairs], {(s.issue_repo, s.number): f for s, f in pairs if f}, now)


WAITING = land(merged=MERGED)


def test_a_release_is_due_for_a_merge_without_a_tag():
    assert due((landing_set(), WAITING)) == ["formats"]
    assert due((landing_set(), upstream_done())) == []
    assert due((landing_set(), land())) == []
    assert due((landing_set(status="needs_human"), WAITING)) == []


def test_a_release_waits_for_the_next_pr_of_another_landing_set():
    assert due((landing_set(), WAITING), (OTHER, land())) == []
    assert due((landing_set(), WAITING), (OTHER, None)) == []  # its facts could not be read
    assert due((landing_set(), WAITING), (replace(OTHER, merged=MERGED), None)) == ["formats"]
    assert due((landing_set(), WAITING), (OTHER, WAITING)) == ["formats"]  # one for both
    # A set that was handed over blocks no release.
    assert due((landing_set(), WAITING), (replace(OTHER, status="needs_human"), land())) == ["formats"]


def test_one_release_at_a_time_and_not_asked_twice():
    going = replace(WAITING, releases={"formats": (run(1, NOW, done=False),)})
    assert due((landing_set(), WAITING), (OTHER, going)) == []
    for ago, found in ((timedelta(0), []), (15 * MINUTE, []), (16 * MINUTE, ["formats"])):
        # Whichever set has the request.
        asked = replace(OTHER, release_asked={"formats": NOW - ago})
        assert due((landing_set(), WAITING), (asked, WAITING)) == found


def test_a_release_is_tried_twice():
    once, twice = (replace(WAITING, releases={"formats": FAILED[:n]}) for n in (1, 2))
    assert due((landing_set(), once)) == ["formats"]
    assert due((landing_set(), twice)) == []
    # Runs before the approval do not count, and a set that came later has its own tries.
    assert due((landing_set(approved_at=NOW - MINUTE), twice)) == ["formats"]
    assert due((landing_set(), twice), (OTHER, once)) == ["formats"]


# --- the record, and how long a set waits ---


def test_a_wait_keeps_what_was_merged_and_released():
    s = landing_set(queued={"formats": NOW - HOUR})
    found = after(s, "wait", facts(upstream_done()), CONFIG, NOW)
    assert (found.merged, found.tags, found.queued, found.updated) == (MERGED, {"formats": TAG}, {}, NOW)
    assert after(found, "wait", facts(upstream_done()), CONFIG, NOW + HOUR) == found


def test_a_queued_pr_that_no_record_knows_is_recorded():
    seen = facts(land(queued=frozenset({"formats"})))
    assert after(landing_set(), "wait", seen, CONFIG, NOW).queued == {"formats": NOW}
    s = landing_set(queued={"formats": NOW - HOUR}, reached={"queued formats": NOW - HOUR})
    assert after(s, "wait", seen, CONFIG, NOW) == s


def test_the_records_of_the_steps():
    s = landing_set(attempts=2)
    later = facts(land(at=NOW - MINUTE))
    # The time of the facts: the queue may drop the PR before the record is written.
    assert after(s, "enqueue", later, CONFIG, NOW).queued == {"formats": NOW - MINUTE}
    started = after(s, "start_land", facts(upstream_done()), CONFIG, NOW)
    assert (started.started, started.attempts, started.merged) == (NOW, 3, MERGED)
    asked = after(s, "release", facts(WAITING), CONFIG, NOW)
    assert (asked.release_asked, last_progress(asked)) == ({"formats": NOW}, NOW)
    # Each kind of progress counts once: what is only repeated is handed over after 6 hours.
    again = after(asked, "release", facts(WAITING), CONFIG, NOW + HOUR)
    assert (again.release_asked, last_progress(again)) == ({"formats": NOW + HOUR}, NOW)
    for step, seen in (("enqueue", facts()), ("start_land", facts(upstream_done()))):
        once = after(replace(s, land_error="refused"), step, seen, CONFIG, NOW)
        assert (last_progress(once), once.land_error) == (NOW, "")  # it worked this time
        assert last_progress(after(once, step, seen, CONFIG, NOW + HOUR)) == NOW
    assert after(s, "finish_landing", facts(land(merged=ALL, tags={"formats": TAG})), CONFIG, NOW).status == "closed"


def test_a_hand_over_forgets_the_approval_and_keeps_what_is_done():
    s = landing_set(
        queued={"formats": NOW}, release_asked={"formats": NOW}, land_problem="x", landed={"polars-bio": "p1"},
    )  # fmt: skip
    found = after(s, "hand_over", facts(upstream_done()), CONFIG, NOW)
    assert (found.status, found.stopped_in) == ("needs_human", "landing")
    assert (found.approved, found.queued, found.land_problem) == ({}, {}, "")
    assert found.release_asked == {"formats": NOW}  # the release may still come, and others wait for it
    assert (found.merged, found.tags) == (MERGED, {"formats": TAG})


def test_an_approval_starts_with_all_tries():
    ready = landing_set(status="ready", approved={}, attempts=2, landed={"polars-bio": "p0"})
    ready = replace(ready, land_error="of the last approval", release_asked={"formats": NOW - 16 * MINUTE, "functions": NOW - MINUTE})
    found = after(ready, "approve", facts(), CONFIG, NOW)
    assert (found.attempts, found.approved, found.landed, last_progress(found)) == (0, HEADS, {}, NOW)
    assert found.land_error == ""
    assert found.release_asked == {"functions": NOW - MINUTE}  # older ones hold nothing up


QUEUEING = "putting the PR in formats into the merge queue (GitHub said: a conversation is open)"
RELEASING = "starting the release of formats (GitHub said: not allowed)"
DONE = dict(merged=ALL, tags={"formats": TAG})


@pytest.mark.parametrize(
    "seen, step, error",
    [
        (land(ci_ok={}), "wait", ""),
        (land(), "enqueue", QUEUEING),
        (upstream_done(pins={}), "start_land", ""),
        (upstream_done(tags={}), "wait", RELEASING),
        (land(**DONE), "finish_landing", "closing the issue (GitHub said: not allowed)"),
    ],
)
def test_no_step_of_a_landing_is_repeated_for_ever(seen, step, error):
    known = {"approved": NOW - 9 * HOUR, "queued formats": NOW - 6 * HOUR + MINUTE}
    known |= {f"{what} {repo}": NOW - 9 * HOUR for what in ("merged", "released") for repo in HEADS}
    s = landing_set(reached=known)
    assert next_step(s, facts(seen), CONFIG, NOW)[0] == step
    late = replace(s, updated=NOW, land_error=error)  # other changes of the record are no progress
    found, why = next_step(late, facts(seen), CONFIG, NOW + MINUTE)
    assert (found, "6 hours" in why, error in why) == ("hand_over", True, True)
    assert ("everything is merged and released" in why) == (step == "finish_landing")
    assert "GitHub" not in next_step(s, facts(seen), CONFIG, NOW + MINUTE)[1]


def test_what_a_late_scan_finds_is_progress():
    s = landing_set(reached={"approved": NOW - 9 * HOUR})
    assert next_step(s, facts(land(**DONE)), CONFIG, NOW)[0] == "finish_landing"
    assert next_step(s, facts(upstream_done()), CONFIG, NOW)[0] == "enqueue"
    assert next_step(replace(s, reached=s.reached | {"merged formats": NOW - 9 * HOUR}, merged=MERGED),
                     facts(upstream_done(tags={})), CONFIG, NOW)[0] == "hand_over"  # fmt: skip


def test_a_refusal_is_kept_only_while_it_is_why_the_set_waits():
    going = {"formats": (run(3, NOW, done=False),)}
    for seen, error, kept in (
        (land(ci_ok={}), QUEUEING, False),
        (land(queued=frozenset({"formats"})), QUEUEING, False),
        (upstream_done(tags={}), RELEASING, True),
        (upstream_done(tags={}), QUEUEING, False),
        (upstream_done(tags={}, releases=going), RELEASING, False),
        (upstream_done(ci_ok={}), RELEASING, False),
    ):
        s = landing_set(land_error=error, reached={"approved": NOW - 9 * HOUR})
        assert after(s, "wait", facts(seen), CONFIG, NOW).land_error == (error if kept else "")
    late = landing_set(land_error=QUEUEING, reached={"approved": NOW - 9 * HOUR})
    assert "GitHub" not in next_step(late, facts(land(ci_ok={})), CONFIG, NOW)[1]
    assert "GitHub" not in next_step(late, facts(upstream_done(pins={}), ), CONFIG, NOW)[1]


def test_a_stop_that_has_begun_goes_before_everything():
    s = landing_set(stopping="why it stopped", queued={"formats": NOW}, reached={"approved": NOW})
    for seen in (facts(), facts(land(off=True)), facts(upstream_done()), facts(land(**DONE)),
                 facts(issue_labels=frozenset({"pipeline:skip", "needs-human"}))):  # fmt: skip
        assert next_step(s, seen, CONFIG, NOW) == ("hand_over", "why it stopped")
    assert next_step(s, facts(issue_open=False), CONFIG, NOW)[0] == "close"
    assert next_step(s, facts(land(**DONE), issue_open=False), CONFIG, NOW)[0] == "hand_over"
    # Whichever of the two parts worked first, the set is stopped, and the other part is still to come.
    stopped = after(s, "hand_over", facts(land(queued=frozenset({"formats"}))), CONFIG, NOW)
    assert (stopped.status, stopped.stopping, stopped.queued) == ("needs_human", s.stopping, s.queued)
    skipped = facts(issue_labels=frozenset({"pipeline:skip"}))
    let_go = facts(removed_by={"needs-human": "mwiewior"})
    for seen in (facts(), skipped, let_go):
        assert next_step(stopped, seen, CONFIG, NOW)[0] == "clean_up"
    clean = after(stopped, "clean_up", let_go, CONFIG, NOW)
    assert (clean.status, clean.stopping, clean.queued) == ("needs_human", "", {})
    first = after(s, "clean_up", facts(), CONFIG, NOW)
    assert (first.status, first.stopping, first.queued) == ("landing", s.stopping, {})


def test_a_stopping_set_lets_others_go_on():
    merged = landing_set(merged=MERGED)
    seen = facts(upstream_done(tags={}))
    assert behind(merged, seen, [OTHER], NOW)
    assert not behind(merged, seen, [replace(OTHER, stopping="x")], NOW)
    # Its PR is still in the merge queue, with a limit.
    stopped = replace(OTHER, status="needs_human", stopping="x", queued={"formats": NOW}, reached={"queued formats": NOW})
    assert land_step(landing_set(), facts(), [stopped], NOW + 5 * HOUR)[0] == "wait"
    assert behind(landing_set(), facts(), [stopped], NOW + 5 * HOUR)
    assert land_step(landing_set(), facts(), [stopped], NOW + 6 * HOUR)[0] == "enqueue"


@pytest.mark.parametrize("seen", [facts(), facts(land(queued=frozenset({"formats"}))), facts(land(merged=ALL))])
def test_skip_and_the_switch_stop_a_landing(seen):
    s = landing_set()
    step, why = next_step(s, replace(seen, issue_labels=frozenset({"pipeline:skip"})), CONFIG, NOW)
    assert (step, "pipeline:skip" in why) == ("hand_over", True)
    step, why = next_step(s, replace(seen, land=replace(seen.land, off=True)), CONFIG, NOW)
    assert (step, "switched off" in why) == ("hand_over", True)
    # Other sets only wait, as before.
    ready = replace(s, status="ready", approved={})
    skipped = facts(issue_labels=frozenset({"pipeline:skip"}))
    assert next_step(ready, skipped, CONFIG, NOW)[0] == "wait"


def test_what_merged_during_a_stop_is_recorded():
    stopped = after(landing_set(), "hand_over", facts(), CONFIG, NOW)
    seen = facts(land(merged=ALL), issue_labels=frozenset({"needs-human", "pipeline:skip"}))
    assert next_step(stopped, seen, CONFIG, NOW)[0] == "wait"  # not closed: the release is missing
    found = after(stopped, "wait", seen, CONFIG, NOW + HOUR)
    assert (found.merged, found.status) == (ALL, "needs_human")


def test_nobody_waits_for_ever_behind_a_set_that_cannot_be_read():
    other = replace(OTHER, queued={"formats": NOW}, reached={"queued formats": NOW - 6 * HOUR})
    s = landing_set()
    assert land_step(s, facts(), [other], NOW)[0] == "wait"
    assert behind(s, facts(), [other], NOW - MINUTE) and not behind(s, facts(), [other], NOW)
    # The same for a release that waits for the PR of another set.
    other = replace(other, queued={})
    s, seen = landing_set(merged={"formats": "m1"}), facts(land(merged={"formats": "m1"}))
    assert behind(s, seen, [other], NOW - MINUTE) and not behind(s, seen, [other], NOW)


@pytest.mark.parametrize(
    "seen, others",
    [
        (facts(), [replace(OTHER, queued={"formats": NOW})]),  # rule 8
        (facts(upstream_done(tags={})), [OTHER]),  # a release that waits for the PR of another set
    ],
)
def test_a_set_behind_another_one_is_not_handed_over(seen, others):
    s = landing_set(merged=seen.land.merged, updated=NOW - 7 * HOUR, reached={"merged formats": NOW - 7 * HOUR})
    assert next_step(s, seen, CONFIG, NOW, others)[0] == "wait"
    renewed = after(s, "wait", seen, CONFIG, NOW, others)
    assert last_progress(renewed) == NOW
    assert after(renewed, "wait", seen, CONFIG, NOW + HOUR, others) == renewed  # each save is a commit
    assert last_progress(after(renewed, "wait", seen, CONFIG, NOW + 3 * HOUR, others)) == NOW + 3 * HOUR
    assert next_step(s, seen, CONFIG, NOW)[0] == "hand_over"


def test_a_closed_issue_ends_a_landing_unless_only_its_record_was_lost():
    s = landing_set()
    assert next_step(s, facts(issue_open=False), CONFIG, NOW)[0] == "close"
    done = facts(land(merged=ALL, tags={"formats": TAG}), issue_open=False)
    assert next_step(s, done, CONFIG, NOW)[0] == "finish_landing"
    assert next_step(s, facts(land(merged=ALL), issue_open=False), CONFIG, NOW)[0] == "close"


def test_a_set_whose_prs_are_all_merged_waits_for_its_release():
    all_merged = facts(land(merged=ALL))
    assert next_step(landing_set(), all_merged, CONFIG, NOW)[0] == "wait"
    # Also if it stopped there: a new approval asks for the release again.
    stopped = landing_set(status="needs_human", stopped_in="landing", merged=ALL, approved={})
    here = replace(all_merged, issue_labels=frozenset({"needs-human"}), approval="none")
    assert next_step(stopped, here, CONFIG, NOW)[0] == "wait"
    again = replace(all_merged, removed_by={"needs-human": "mwiewior"}, approval_at=NOW)
    assert next_step(stopped, again, CONFIG, NOW)[0] == "approve"


# --- why a PR left the queue ---

QUEUE_BOT = "github-merge-queue[bot]"


@pytest.mark.parametrize(
    "reason, by, why",
    [
        ("merged", QUEUE_BOT, None),
        ("manual", APP_NAME, None),
        ("manual", "eve", "`eve` took it out"),
        ("manual", QUEUE_BOT, "the PR was closed"),
        ("merge_conflict", QUEUE_BOT, "merge_conflict"),
        ("failed_checks", QUEUE_BOT, "failed_checks"),
        ("checks_timed_out", QUEUE_BOT, "checks_timed_out"),
    ],
)
def test_left_queue(reason, by, why):
    queued = NOW - HOUR
    old = QueueRemoval(queued - MINUTE, "failed_checks", QUEUE_BOT)  # of an earlier stay
    assert left_queue((old,), queued, CONFIG) is None
    found = left_queue((old, QueueRemoval(NOW, reason, by)), queued, CONFIG)
    assert found is None if why is None else why in found
