"""A fixed issue stays open until its fix is in a release of polars-bio on PyPI."""

import base64
import json
import shutil
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bugpipe import cli, loop, release
from bugpipe.github import GhError, GitHub, MergeState
from bugpipe.release import FIXED, IssueState, ReleaseAction
from bugpipe.rounds import admit_fix
from bugpipe.sets import after, from_json, new_set, next_step, sets_to_start, to_json
from fake_gh import FakeGh, pages
from test_loop import APP, CONFIG, NOW, LandHub, LandPr, LandSim, LandWorld, sha
from test_sets import issue as open_issue

HOUR = timedelta(hours=1)
POLARS = "repos/biodatageeks/polars-bio"


def fixed_set(number=299, prs=None, repo="polars-bio", **more):
    prs = prs if prs is not None else {"formats": 306, "polars-bio": 542}
    s = new_set(repo, number, "S", {}, NOW)
    return replace(s, status="closed", started=None, prs=prs, heads={r: sha(f"{n}") for r, n in prs.items()}, **more)


def answer(*names, **more):
    """PyPI's answer for versions with one good file, and for others as they are given."""
    files = {name: [{"yanked": False}] for name in names} | more
    return json.dumps({"info": {"version": "9.9.9"}, "releases": files}).encode()


# --- the versions on PyPI ---


@pytest.mark.parametrize("found, newest", [
    (answer("0.9.0", "0.38.0", "0.10.0"), "0.38.0"),  # by number, and not the version in `info`
    (answer("0.38.0", "0.39.0rc1", "0.39.0.dev2", "0.39.0a1", "0.39.0.post1", "v0.40.0"), "0.38.0"),
    (answer("0.38.0", **{"0.39.0": [{"yanked": True}, {"yanked": True}]}), "0.38.0"),
    (answer("0.38.0", **{"0.39.0": [{"yanked": False}, {"yanked": True}]}), "0.38.0"),
    (answer("0.38.0", **{"0.39.0": []}), "0.38.0"),  # its files were deleted
])  # fmt: skip
def test_only_a_final_version_that_is_not_yanked_counts(found, newest):
    assert release.newest_version(found) == newest


@pytest.mark.parametrize("found", [
    b"", b"<html>", b"\xff\xfe", b"[]", b"{}", b'{"releases": []}', b'{"releases": {}}', answer("1.0rc1"),
    answer("0.38.0", **{"0.39.0": {}}), answer("0.38.0", **{"0.39.0": [1]}), answer("0.38.0", **{"0.39.0": [{}]}),
    answer("0.38.0", **{"0.39.0": [{"yanked": "no"}]}), b"[" * 100_000,
])  # fmt: skip
def test_an_answer_of_another_form_is_refused(found):
    with pytest.raises(ValueError):
        release.newest_version(found)


def test_pypi_gets_one_request_without_a_name_and_a_long_answer_is_refused(monkeypatch):
    asked = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def read(self, most):
            return b"x" * min(most, size)

    def urlopen(request, timeout):
        asked.append((request.full_url, dict(request.header_items()), timeout))
        return Answer()

    monkeypatch.setattr(loop.urllib.request, "urlopen", urlopen)
    r = loop.Reader(CONFIG, None)
    size = 10
    assert r.pypi() == b"x" * 10
    ((url, headers, timeout),) = asked
    assert url == "https://pypi.org/pypi/polars-bio/json" and 0 < timeout <= 30
    assert "@" not in str(headers) and "mwiewior" not in str(headers) and "GH_TOKEN" not in str(headers)
    size = 10**9
    with pytest.raises(ValueError):
        r.pypi()


# --- whose issue it is ---


ISSUES = {
    "waits": (IssueState(True, True, False, False), ""),
    "never had the label, as before this rule": (IssueState(True, False, False, False), ""),
    "a person closed it": (IssueState(False, True, False, False), "closed"),
    "the label was taken off": (IssueState(True, False, True, False), FIXED),
    "reopened after the pipeline closed it": (IssueState(True, False, True, True), "reopened"),
    "the same while the label is still there": (IssueState(True, True, False, True), "reopened"),
    "the pipeline closed it, and the label is still there": (IssueState(False, True, False, True), ""),
    "the pipeline did everything": (IssueState(False, False, True, True), "closed"),
}


@pytest.mark.parametrize("name", ISSUES)
def test_which_issues_are_left_alone(name):
    state, why = ISSUES[name]
    found = release.left_alone(state)
    assert bool(found) == bool(why) and why in found


# --- the calls to GitHub ---


def test_who_closed_an_issue_comes_with_its_label_events():
    def event(name, who, at, via=None, **more):
        return {"event": name, "actor": {"login": who, "type": "Bot" if who.endswith("[bot]") else "User"},
                "performed_via_github_app": {"slug": via} if via else None, "created_at": f"2026-12-19T{at}Z"} | more  # fmt: skip

    path = "repos/biodatageeks/datafusion-bio-formats/issues/299/events?per_page=100"
    label = {"label": {"name": FIXED}}
    listed = [event("labeled", APP, "10:00:00", **label), event("closed", APP, "11:00:00", APP.removesuffix("[bot]")),
              event("reopened", "eve", "12:00:00"), event("closed", "mary", "13:00:00", "some-app")]  # fmt: skip
    found = GitHub(CONFIG, APP, FakeGh({("GET", path): pages(listed)})).label_events("formats", 299)
    assert found.closed_by == {APP, "mary via some-app"} and dict(found.labelled_by) == {FIXED: APP}


def test_the_lockfile_of_a_tag_names_release_and_commit():
    commit = "d" * 40
    lock = "\n".join([
        f'source = "git+https://github.com/biodatageeks/datafusion-bio-formats.git?tag=v1.17.2#{"a" * 40}"',
        f'source = "git+https://github.com/biodatageeks/datafusion-bio-formats.git?rev={"b" * 40}#{"b" * 40}"',
        f'source = "git+https://github.com/biodatageeks/datafusion-bio-functions.git?tag=v0.27.4#{"c" * 40}"',
    ])  # fmt: skip
    path = f"{POLARS}/contents/Cargo.lock?ref={commit}"
    hub = GitHub(CONFIG, APP, FakeGh({("GET", path): {"content": base64.b64encode(lock.encode()).decode()}}))
    assert hub.locked_pins("polars-bio", "formats", commit) == {("v1.17.2", "a" * 40)}


def test_whether_a_commit_is_in_the_history_of_another():
    for status, there in (("ahead", True), ("identical", True), ("behind", False), ("diverged", False)):
        path = f"{POLARS}/compare/{'a' * 40}...{'b' * 40}?per_page=1"
        hub = GitHub(CONFIG, APP, FakeGh({("GET", path): {"status": status}}))
        assert hub.has_commit("polars-bio", "a" * 40, "b" * 40) is there


# --- whether a version has the fix ---


class Releases(LandWorld):
    """GitHub and PyPI once the PRs are merged. `tagged`: tag of polars-bio -> commits in its history."""

    def __init__(self):
        super().__init__()
        self.queue["functions"] = []
        self.on_pypi = ["0.38.0"]
        self.tagged = {"0.38.0": {"old"}}
        self.locks = {}  # tag of polars-bio -> upstream repo -> its release
        self.has = {}  # (upstream repo, release) -> commits in its history
        self.asked_pypi = 0
        self.calls = []  # what was read from GitHub for a release
        self.broken = None  # PyPI gives this error
        self.unread = set()  # names of calls that GitHub does not answer
        self.history = {}  # issue -> who closed it
        self.released = {}  # upstream repo -> the tag of its newest release

    def _read(self, name):
        self.calls.append(name)
        if name in self.unread:
            raise GhError(1, f"GET {name}", 502)

    def pypi(self):
        self.asked_pypi += 1
        if self.broken:
            raise self.broken
        return answer(*self.on_pypi)

    def issue(self, repo, n):
        self._read("issue")
        return super().issue(repo, n)

    def labels(self, repo, n):
        self._read("labels")
        return replace(super().labels(repo, n), closed_by=frozenset(self.history.get((repo, n), ())))

    def merge_state(self, repo, n):
        self._read("merge_state")
        return super().merge_state(repo, n)

    def newest_release(self, repo):
        self._read("newest_release")
        assert repo in ("formats", "functions")
        return self.released.get(repo)

    def tag_commit(self, repo, tag):
        self._read("tag_commit")
        assert repo == "polars-bio"
        if tag not in self.tagged:
            raise GhError(1, "GET the tag", 404)
        return f"commit of {tag}"

    def has_commit(self, repo, commit, ref):
        self._read("has_commit")
        if repo == "polars-bio":
            return commit in self.tagged[ref.removeprefix("commit of ")]
        return commit in self.has[repo, ref]

    def locked_pins(self, repo, upstream, ref):
        self._read("locked_pins")
        assert repo == "polars-bio"
        pin = self.locks.get(ref.removeprefix("commit of "), {}).get(upstream)
        return frozenset({(pin, pin)} if pin else ())

    def close(self, repo, n, who):
        self.closed.append((repo, n))
        self.history.setdefault((repo, n), []).append(who)

    def merge(self, repo, n, commit):
        self.prs[repo, n] = LandPr(0, sha(f"{n}"), merged=commit, merged_at=NOW, open=False)


class ReleaseHub(LandHub):
    def close_issue(self, repo, n):
        self.world.close(repo, n, APP)


def writer_of(world):
    w = loop.Writer.__new__(loop.Writer)
    w.config, w.hub = CONFIG, ReleaseHub(world)
    return w


def waiting_world():
    """The PRs of 299 were merged by hand, as 306 in formats and 542 in polars-bio."""
    w = Releases()
    w.merge("formats", 306, "m306")
    w.merge("polars-bio", 542, "m542")
    w.label("formats", 299, FIXED, "mary")
    w.label("polars-bio", 299, FIXED, "mary")
    w.on_pypi.append("0.39.0")
    w.tagged["0.39.0"] = {"old", "m542"}
    return w


def look(w, *sets, now=NOW):
    return loop.look_for_release(w, list(sets), CONFIG, now)


def outcome(w, s):
    """What one scan decides about the set: a step with its version, or what it records."""
    found = look(w, s)
    if found.actions:
        (a,) = found.actions
        assert a.set == s and not found.notes
        return a.step, a.version
    if not found.notes:
        return "nothing", ""
    ((before, new),) = found.notes
    assert before == s
    return ("left", "") if new.release_done else ("seen", new.release_seen)


def test_the_merge_commit_of_the_polars_bio_pr_must_be_in_the_tag():
    w = waiting_world()
    assert outcome(w, fixed_set()) == ("close", "0.39.0")
    assert outcome(w, fixed_set(merged={"formats": "m306", "polars-bio": "m542"})) == ("close", "0.39.0")
    w.tagged["0.39.0"] = {"old"}
    w.locks["0.39.0"], w.has["formats", "v1.17.2"] = {"formats": "v1.17.2"}, {"m306"}
    assert outcome(w, fixed_set()) == ("seen", "0.39.0")  # the fix upstream alone is not all of it


@pytest.mark.parametrize("pin, inside, step", [
    ("v1.17.2", {"m306"}, "close"), ("v1.17.1", set(), "seen"), (None, {"m306"}, "seen"),
])  # fmt: skip
def test_without_a_polars_bio_pr_the_lockfile_of_the_tag_decides(pin, inside, step):
    w = waiting_world()
    w.locks["0.39.0"], w.has["formats", pin] = {"formats": pin}, inside
    assert outcome(w, fixed_set(prs={"formats": 306})) == (step, "0.39.0")


def test_each_upstream_repo_of_the_set_must_be_in_the_lockfile():
    w = waiting_world()
    w.merge("functions", 352, "m352")
    s = fixed_set(prs={"formats": 306, "functions": 352})
    w.locks["0.39.0"] = {"formats": "v1.17.2", "functions": "v0.27.4"}
    w.has |= {("formats", "v1.17.2"): {"m306"}, ("functions", "v0.27.4"): set()}
    assert outcome(w, s) == ("seen", "0.39.0")
    w.has["functions", "v0.27.4"] = {"m352"}
    assert outcome(w, s) == ("close", "0.39.0")


def test_a_tag_alone_is_not_enough_and_a_version_without_a_tag_changes_nothing():
    w = waiting_world()
    w.on_pypi.pop()
    assert outcome(w, fixed_set()) == ("seen", "0.38.0")
    assert outcome(w, fixed_set(release_seen="0.38.0")) == ("nothing", "")
    w.on_pypi.append("0.39.0")
    del w.tagged["0.39.0"]
    assert outcome(w, fixed_set(release_seen="0.38.0")) == ("nothing", "")


def test_a_set_whose_prs_are_not_all_merged_is_left_alone():
    w = waiting_world()
    w.prs["polars-bio", 542] = LandPr(0, sha("542"), open=False)
    assert outcome(w, fixed_set()) == ("left", "")
    assert outcome(w, fixed_set(prs={})) == ("left", "")


def test_a_merge_without_its_commit_is_not_known_yet(monkeypatch):
    w = waiting_world()
    monkeypatch.setattr(w, "merge_state", lambda repo, n: MergeState(False, None, None, NOW, ()))
    assert outcome(w, fixed_set()) == ("nothing", "")


@pytest.mark.parametrize("what", ["closed", "reopened", "label off"])
def test_an_issue_that_is_a_persons_is_left_alone_for_good(what):
    w = waiting_world()
    if what == "label off":
        w.label("polars-bio", 299, FIXED, "reporter", present=False)
    else:
        w.close("polars-bio", 299, "mary" if what == "closed" else APP)
    if what == "reopened":
        w.closed.clear()
    assert outcome(w, fixed_set()) == ("left", "")
    ((_, new),) = look(w, fixed_set()).notes
    w.on_pypi.append("0.40.0")
    w.calls.clear()
    assert look(w, new) == loop.ReleaseSeen() and w.calls == []


def test_one_call_to_pypi_and_none_to_github_without_a_new_version():
    w = waiting_world()
    sets = [replace(fixed_set(n), release_seen="0.39.0") for n in (299, 301, 302)]
    assert look(w, *sets) == loop.ReleaseSeen() and (w.asked_pypi, w.calls) == (1, [])
    # An older one is not new either, as when the newest one was yanked.
    w.on_pypi.pop()
    assert look(w, *sets) == loop.ReleaseSeen() and w.calls == []
    # And PyPI is not asked while no issue waits.
    w.asked_pypi = 0
    look(w, *(replace(s, release_done=True) for s in sets), replace(sets[0], status="landing"))
    assert (w.asked_pypi, w.calls) == (0, [])


@pytest.mark.parametrize("broken", [OSError("down"), TimeoutError(), loop.http.client.IncompleteRead(b""), ValueError("x")])
def test_pypi_that_does_not_answer_changes_nothing(broken):
    w = waiting_world()
    w.broken = broken
    found = look(w, fixed_set())
    assert (found.actions, found.notes, w.calls) == ([], [], []) and "PyPI" in found.lines[0]


@pytest.mark.parametrize("call", ["tag_commit", "issue", "labels", "merge_state", "has_commit"])
def test_github_that_does_not_answer_changes_nothing(call):
    w = waiting_world()
    w.unread = {call}
    assert outcome(w, fixed_set()) == ("nothing", "")


def test_an_issue_that_cannot_be_read_costs_the_others_nothing(monkeypatch):
    w = waiting_world()
    w.label("formats", 301, FIXED, "mary")
    real = w.issue

    def issue(repo, n):
        if n == 299:
            return {}["an answer of another form"]
        return real(repo, n)

    monkeypatch.setattr(w, "issue", issue)
    found = look(w, fixed_set(299), fixed_set(301))
    assert [a.set.number for a in found.actions] == [301] and found.notes == []


# --- how a set ends ---


def test_a_set_that_ends_with_all_prs_merged_waits_for_its_release():
    from test_sets import ALL_CLOSED, PUSHED, facts, fix_set

    merged = facts(prs_open=ALL_CLOSED, prs_merged=frozenset(PUSHED))
    ready = fix_set("ready")
    assert next_step(ready, merged, CONFIG, NOW) == ("close", "all PRs are merged")
    action = loop._step_action(ready, "close", "all PRs are merged", merged, CONFIG, False)
    assert action.add == ((ready.issue_repo, ready.number, FIXED),)
    text = action.comment[3]
    assert "all PRs are merged" in text and FIXED in text and "stays open" in text and "PyPI" not in text
    assert "the next release of datafusion-bio-functions" in text
    assert release.waits(after(ready, "close", merged, CONFIG, NOW))
    for other in (facts(prs_open=ALL_CLOSED), replace(merged, issue_open=False)):
        step, why = next_step(ready, other, CONFIG, NOW)
        action = loop._step_action(ready, step, why, other, CONFIG, False)
        assert step == "close" and action.add == () and FIXED not in action.comment[3]
        assert not release.waits(after(ready, "close", other, CONFIG, NOW))


def test_old_records_load_and_a_set_that_waits_is_written_as_before():
    s = fixed_set()
    names = {"release_seen", "release_done", "release_refused"}
    assert not names & to_json(s).keys() and from_json(to_json(s)) == s and release.waits(s)
    full = replace(s, release_seen="0.39.0", release_done=True, release_refused=NOW)
    assert names <= to_json(full).keys() and from_json(json.loads(json.dumps(to_json(full)))) == full
    for bad in ({"release_done": 1}, {"release_seen": "v1"}, {"release_seen": 3}, {"release_refused": "now"}):
        with pytest.raises(ValueError):
            from_json(to_json(s) | bad)


def test_an_issue_that_is_reopened_gets_no_second_fix():
    issue = open_issue(by=APP)  # confirmed, size S, and fixed-on-master is gone
    s = fixed_set(issue.number, repo=issue.repo, release_done=True)
    assert sets_to_start([issue], [], CONFIG, NOW) and not sets_to_start([issue], [s], CONFIG, NOW)
    _, admitted = admit_fix(
        [s], s.issue_repo, s.number, manual=True, size="S", base={}, config=CONFIG, now=NOW
    )  # fmt: skip
    assert admitted.s is None and "one set only" in admitted.reason


# --- the file for the job with the App's key ---


CLOSE = ReleaseAction(fixed_set(), "close", "0.39.0")


def test_the_steps_survive_their_file_and_others_are_refused():
    assert release.actions_from_json(release.actions_json([CLOSE])) == [CLOSE]
    (good,) = json.loads(release.actions_json([CLOSE]))
    for bad in (
        {}, {"step": "merge"}, {"version": "0.39.0`"}, {"version": 1}, {"more": 1},
        {"set": good["set"] | {"status": "landing"}}, {"set": good["set"] | {"release_done": True}},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            release.actions_from_json(json.dumps([good | bad if bad else {}]))
    with pytest.raises(ValueError):
        release.actions_from_json("{}")


def test_the_results_are_checked():
    good = [(True, ""), (False, "closing the issue")]
    assert release.results_from_json(release.results_json(good), 2) == good
    for bad in ("{}", "[]", '[{"done": 1, "refused": ""}, {"done": true, "refused": ""}]', "[1, 2]",
                '[{"done": true, "refused": 3}, {"done": true, "refused": ""}]'):  # fmt: skip
        with pytest.raises(ValueError):
            release.results_from_json(bad, 2)


@pytest.mark.parametrize("change", ["record", "label off", "closed", "reopened"])
def test_the_app_looks_again_before_it_closes_an_issue(change):
    w = waiting_world()
    recorded = [fixed_set()]
    if change == "record":
        recorded = [fixed_set(release_seen="0.39.0")]
    elif change == "label off":
        w.label("polars-bio", 299, FIXED, "mary", present=False)
    else:
        w.close("polars-bio", 299, "mary" if change == "closed" else APP)
        if change == "reopened":
            w.closed.clear()
    before = list(w.closed)
    assert loop.close_released(writer_of(w), [CLOSE], recorded) == [(False, "")]
    assert w.talk == {} and w.closed == before


# --- scan after scan ---


class ReleaseSim(LandSim):
    """scan.yml, with the job that looks for the release. Each scan takes 10 minutes."""

    def __init__(self, approved=(299,)):
        super().__init__(approved)
        self.world = Releases()
        self.writer = writer_of(self.world)
        self.added = []  # labels that the App has set
        real = self.writer.hub.add_labels
        self.writer.hub.add_labels = lambda repo, n, labels: (self.added.append((n, *labels)), real(repo, n, labels))
        for n in approved:
            self.approve(n)
        self.lose_record = False

    def scan(self, go_on=True):
        planned = super().scan(go_on)
        w = self.world
        found = loop.look_for_release(w, self.sets, CONFIG, w.clock)
        self.sets = release.noted(self.sets, found.notes)
        actions = release.actions_from_json(release.actions_json(found.actions))
        results = loop.close_released(self.writer, actions, self.sets)
        results = release.results_from_json(release.results_json(results), len(actions))
        if not self.lose_record:
            self.sets = release.recorded(self.sets, actions, results, w.clock)
        return planned

    def until_closed(self):
        for _ in range(30):
            if self.status()[299] == "closed":
                return
            self.scan()
        raise AssertionError(self.status())

    def publish(self, version="0.39.0", tag="v1.17.3"):
        """A release of polars-bio on PyPI, and one of formats, each with what is merged."""
        merged = {r: {p.merged for (x, _), p in self.world.prs.items() if x == r and p.merged} for r in ("formats",)}
        self.world.released["formats"], self.world.has["formats", tag] = tag, {"old", *merged["formats"]}
        self.world.tagged[version] = {"old", *(p.merged for (r, _), p in self.world.prs.items() if r == "polars-bio" and p.merged)}
        self.world.on_pypi.append(version)


def fixed_labels(sim):
    return [x for x in sim.added if x == (299, FIXED)]


def test_an_issue_is_closed_when_its_fix_is_released():
    sim = ReleaseSim()
    sim.until_closed()
    w = sim.world
    assert FIXED in w.labels_on["formats", 299] and w.closed == []
    told = len(sim.said(299))
    assert "approved the merge" in sim.said(299)[0]
    finished = sim.said(299)[-1]
    assert told == 2 and FIXED in finished and "stays open" in finished and "datafusion-bio-formats" in finished
    sim.run(2)  # no release
    w.tagged["0.39.0"] = {"old", "merge-542"}  # polars-bio has the fix on PyPI: that is not the release of formats
    w.on_pypi.append("0.39.0")
    w.calls.clear()
    sim.run(2)
    assert w.closed == [] and len(sim.said(299)) == 2 and w.asked_pypi == 0
    assert "tag_commit" not in w.calls and "has_commit" not in w.calls
    sim.publish()
    sim.run(5)
    assert w.closed == [("formats", 299)] and w.history == {("formats", 299): [APP]}
    assert fixed_labels(sim) == [(299, FIXED)] and FIXED not in w.labels_on["formats", 299]
    assert len(sim.said(299)) == 3  # the approval, and the two of the end
    assert "datafusion-bio-formats v1.17.3" in sim.said(299)[-1] and "@" not in sim.said(299)[-1]
    assert not any(release.waits(s) for s in sim.sets if s.number == 299)


def test_sets_that_ended_before_this_rule_are_closed_without_a_second_comment_about_the_merge():
    sim = ReleaseSim(approved=())
    w = sim.world
    sim.sets = [replace(s, status="closed") for s in sim.sets]
    for (repo, n), p in w.prs.items():
        p.merged, p.merged_at, p.open = f"m{n}", NOW, False
    for n in (299, 301, 302):
        w.label("formats", n, FIXED, "mary")
    sim.run(3)
    assert w.closed == [] and w.talk == {} and {s.release_seen for s in sim.sets} == {""}
    sim.publish()
    sim.run(3)
    assert sorted(w.closed) == [("formats", n) for n in (299, 301, 302)]
    assert [len(sim.said(n)) for n in (299, 301, 302)] == [1, 1, 1]


def test_an_issue_that_a_person_reopens_is_not_closed_again_also_if_the_record_was_lost():
    for lost in (False, True):
        sim = ReleaseSim()
        sim.until_closed()
        sim.publish()
        sim.lose_record = lost
        sim.scan()
        assert sim.world.closed == [("formats", 299)]
        sim.lose_record = False
        sim.world.closed.clear()  # a person reopens it
        sim.publish("0.40.0")
        sim.run(3)
        assert sim.world.closed == [] and len(sim.said(299)) == 3 and sim.status()[299] == "closed"


@pytest.mark.parametrize("call", ["post_comment", "close_issue", "remove_label"])
def test_a_call_that_fails_is_tried_again_and_nothing_is_done_twice(call):
    sim = ReleaseSim()
    sim.until_closed()
    real, left = getattr(sim.writer.hub, call), [2]

    def refuse(*args):
        if left[0]:
            left[0] -= 1
            raise GhError(1, call, 502)
        return real(*args)

    setattr(sim.writer.hub, call, refuse)
    sim.publish()
    sim.run(5)
    assert sim.world.history == {("formats", 299): [APP]} and len(sim.said(299)) == 3
    assert FIXED not in sim.world.labels_on["formats", 299] and left == [0]


@pytest.mark.parametrize("status, said, stops", [(403, "Must have admin rights", True), (502, "", False), (403, "API rate limit exceeded", False)])
def test_an_issue_that_github_refuses_to_close_goes_to_a_person_after_6_hours(status, said, stops):
    sim = ReleaseSim()
    sim.until_closed()

    def refuse(*args):
        raise GhError(1, "PATCH the issue", status, said=said)

    sim.writer.hub.close_issue = refuse
    sim.publish()
    sim.run(30)
    assert len(sim.said(299)) == 3 and "needs-human" not in sim.world.labels_on["formats", 299]
    sim.run(30)
    assert ("needs-human" in sim.world.labels_on["formats", 299]) == stops
    if not stops:
        assert len(sim.said(299)) == 3 and release.waits(sim.set_of(299))
        return
    text = sim.said(299)[3]
    assert len(sim.said(299)) == 4 and said in text and "closing the issue" in text
    url = "https://github.com/biodatageeks/datafusion-bio-formats/releases/tag/v1.17.3"
    assert url in text and not release.waits(sim.set_of(299))


def test_a_landing_whose_last_label_is_refused_ends_when_a_maintainer_lets_it_go_on():
    sim = ReleaseSim()
    sim.all_work = False
    real, refused = sim.writer.hub.add_labels, [True]

    def add(repo, n, labels):
        if FIXED in labels and refused[0]:
            raise GhError(1, "POST labels", 403, said="Resource not accessible")
        real(repo, n, labels)

    sim.writer.hub.add_labels = add
    sim.run(60)
    s = sim.set_of(299)
    assert s.status == "needs_human" and f"setting the label {FIXED}" in sim.said(299)[-1]
    assert "close this issue" not in sim.said(299)[-1] and "remove the label needs-human" in sim.said(299)[-1]
    refused[0] = False
    sim.world.label("formats", 299, "needs-human", "mary", present=False)
    sim.scan()
    assert sim.status()[299] == "closed" and FIXED in sim.world.labels_on["formats", 299]
    assert sim.world.closed == [] and release.waits(sim.set_of(299))


# --- the commands ---


@pytest.fixture
def commands(tmp_path, monkeypatch):
    """sets-released, sets-steps and sets-record on one world, with the sets in `state`."""
    w = waiting_world()
    out = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("PIPELINE_ENABLED", "true")
    state = SimpleNamespace(sets=[fixed_set(), fixed_set(301)], world=w, dir=tmp_path, writer=writer_of(w))
    monkeypatch.setattr(loop, "Reader", lambda *a: w)
    monkeypatch.setattr(loop, "Writer", lambda *a: state.writer)
    monkeypatch.setattr(cli, "load_config", lambda file: CONFIG)
    monkeypatch.setattr(cli, "Sets", lambda **kw: SimpleNamespace(load_sets=lambda: list(state.sets)))
    monkeypatch.setattr(cli, "_update_sets", lambda env, change: setattr(state, "sets", change(list(state.sets))))

    def run(*argv):
        args = cli._parser().parse_args([str(a) for a in argv])
        args.command(args, cli.Env(None, w.clock, lambda s: None))
        lines = out.read_text().splitlines() if out.exists() else []
        out.unlink(missing_ok=True)
        return dict(line.split("=", 1) for line in lines)

    state.run = run
    (tmp_path / "steps").mkdir()
    (tmp_path / "steps/plan.json").write_text("[]")
    state.find = lambda: run("sets-released", "--out", tmp_path / "steps/released.json")
    state.steps = lambda: run("sets-steps", "--plan", tmp_path / "steps/plan.json", "--done", tmp_path / "done/done.json", "--login", APP)
    state.record = lambda: run("sets-record", "--plan", tmp_path / "steps/plan.json", "--done", tmp_path / "done/done.json")
    return state


def test_from_pypi_to_the_closed_issue_with_the_commands(commands):
    c = commands
    c.world.prs["polars-bio", 600] = LandPr(0, sha("600"), open=False)  # 301 ended without its merge
    c.sets[1] = fixed_set(301, prs={"polars-bio": 600})
    assert c.find() == {"due": "true"}
    assert [s.release_done for s in c.sets] == [False, True]
    c.steps()
    assert c.world.closed == [("polars-bio", 299)]
    c.record()
    assert [s.release_done for s in c.sets] == [True, True]
    shutil.rmtree(c.dir / "steps")
    assert c.find() == {"due": "false"} and c.world.asked_pypi == 1


def test_the_commands_do_nothing_while_the_pipeline_is_off(commands, monkeypatch):
    monkeypatch.setenv("PIPELINE_ENABLED", "false")
    assert commands.find() == {} and commands.world.asked_pypi == 0


def test_a_record_that_cannot_be_saved_costs_no_issue_its_closing(commands, monkeypatch):
    c = commands
    c.world.close("polars-bio", 301, "mary")

    def broken(env, change):
        raise GhError(1, "PUT sets.json", 502)

    monkeypatch.setattr(cli, "_update_sets", broken)
    with pytest.raises(GhError):
        c.find()
    c.steps()
    assert ("polars-bio", 299) in c.world.closed


@pytest.mark.parametrize("text", ["", "[1]", "{}"])
def test_a_damaged_file_costs_none_of_the_other_steps(commands, text, capsys):
    c = commands
    (c.dir / "steps/released.json").write_text(text)
    with pytest.raises(cli.CommandError):
        c.steps()
    assert (c.dir / "done/done.json").is_file() and not (c.dir / "done/released.json").exists()
    c.record()
    assert c.world.closed == [] and "No issue was closed" in capsys.readouterr().out


def test_what_github_refuses_is_recorded_by_the_commands(commands):
    c = commands
    c.sets.pop()

    def refuse(*args):
        raise GhError(1, "PATCH the issue", 403, said="no")

    c.writer.hub.close_issue = refuse
    c.find()
    with pytest.raises(cli.CommandError):
        c.steps()
    c.record()
    (s,) = c.sets
    assert (s.release_done, s.release_refused, s.land_error) == (False, c.world.clock, "closing the issue (GitHub said: no)")
    c.world.clock += 7 * HOUR
    assert look(c.world, s, now=c.world.clock).actions[0].step == "stop"
    assert look(c.world, s, now=c.world.clock - 2 * HOUR).actions[0].step == "close"


def test_the_release_comment_says_change_and_feature_for_a_feature_set():
    bug = release.comment(CLOSE)[1]
    feat = release.comment(replace(CLOSE, set=replace(CLOSE.set, kind="feature")))[1]
    assert "The fix is in polars-bio 0.39.0" in bug and "If the bug is still there in that version, reopen" in bug
    assert "The change is in polars-bio 0.39.0" in feat
    assert "If the feature still does not work in that version, reopen the issue" in feat
    stopped = replace(CLOSE, step="stop", set=replace(CLOSE.set, kind="feature", land_error="x"))
    assert "The change is in polars-bio" in release.comment(stopped)[1]


# --- an issue of formats or functions: a release of its own repo closes it ---

OWN = {"formats": (299, 306, "v1.17.3"), "functions": (345, 351, "v0.27.6")}


def own_world(repo):
    """The PRs of the set are merged: one in the repo of the issue, one in polars-bio, and polars-bio 0.39.0 has both."""
    number, pr, tag = OWN[repo]
    w = Releases()
    w.merge(repo, pr, f"m{pr}")
    w.merge("polars-bio", 540, "m540")
    w.label(repo, number, FIXED, "mary")
    w.on_pypi.append("0.39.0")
    w.tagged["0.39.0"] = {"old", "m540"}
    w.locks["0.39.0"] = {repo: tag}
    return w, fixed_set(number, {repo: pr, "polars-bio": 540}, repo, release_seen="0.38.0")


@pytest.mark.parametrize("repo", OWN)
def test_an_upstream_issue_closes_on_a_release_of_its_own_repo_with_the_fix(repo):
    w, s = own_world(repo)
    tag = OWN[repo][2]
    w.released[repo], w.has[repo, tag] = tag, {"old", f"m{OWN[repo][1]}"}
    assert outcome(w, s) == ("close", tag)  # also when the version of polars-bio that was seen is higher
    assert w.asked_pypi == 0


@pytest.mark.parametrize("repo", OWN)
def test_an_upstream_issue_stays_open_on_a_release_of_its_own_repo_without_the_fix(repo):
    w, s = own_world(repo)
    tag = OWN[repo][2]
    w.released[repo], w.has[repo, tag] = tag, {"old"}
    assert outcome(w, s) == ("seen", tag)
    w.calls.clear()
    assert outcome(w, replace(s, release_seen=tag)) == ("nothing", "")  # that release is looked at once
    assert w.calls == ["newest_release"]


@pytest.mark.parametrize("repo", OWN)
def test_an_upstream_issue_does_not_close_on_a_release_of_polars_bio_alone(repo):
    w, s = own_world(repo)
    assert outcome(w, s) == ("nothing", "")  # the repo has no release yet
    w.released[repo], w.has[repo, "v0.0.1"] = "v0.0.1", {"old"}
    assert outcome(w, s) == ("seen", "v0.0.1")
    assert w.asked_pypi == 0


def test_a_polars_bio_issue_still_waits_for_pypi_and_not_for_an_upstream_release():
    w, s = own_world("formats")
    s = replace(s, issue_repo="polars-bio")
    w.label("polars-bio", 299, FIXED, "mary")
    w.released["formats"], w.has["formats", "v1.17.3"] = "v1.17.3", {"old", "m306"}
    w.tagged["0.39.0"] = {"old"}
    assert outcome(w, s) == ("seen", "0.39.0")
    w.tagged["0.39.0"] = {"old", "m540"}
    assert outcome(w, s) == ("close", "0.39.0")
    assert "newest_release" not in w.calls


def test_an_upstream_issue_without_a_pr_in_its_own_repo_waits_for_polars_bio():
    w, s = own_world("formats")
    s = replace(s, prs={"polars-bio": 540}, heads={"polars-bio": sha("540")})
    w.released["formats"], w.has["formats", "v1.17.3"] = "v1.17.3", {"old", "m306"}
    assert outcome(w, s) == ("close", "0.39.0")


def test_the_waiting_text_names_the_repo_whose_release_closes_the_issue():
    old = (
        "The issue has the label `fixed-on-master` now: it is fixed, and waits for the next release. It stays open "
        "until a release of polars-bio with the fix is on PyPI, and then the pipeline closes it. If somebody takes the "
        "label off, the pipeline leaves the issue alone."
    )
    assert release.waiting_text() == release.waiting_text("bug", "polars-bio") == old
    assert "is done," in release.waiting_text("feature") and "with the change" in release.waiting_text("feature")
    for repo, name in (("formats", "datafusion-bio-formats"), ("functions", "datafusion-bio-functions")):
        bug, feature = release.waiting_text("bug", repo), release.waiting_text("feature", repo)
        assert f"the next release of {name}" in bug and f"a release of {name} with the fix" in bug
        assert "PyPI" not in bug and "polars-bio" not in bug
        assert "is done," in feature and f"a release of {name} with the change" in feature


def test_the_close_text_of_an_upstream_set_waits_for_its_own_release():
    s = fixed_set(345, {"functions": 351, "polars-bio": 540}, "functions")
    assert release.waiting_text("bug", "functions") in loop.close_text(s, "all PRs are merged", fixed=True)
    s = fixed_set()
    assert release.waiting_text() in loop.close_text(s, "all PRs are merged", fixed=True)


def test_the_comment_names_the_release_of_the_own_repo():
    s = fixed_set(299, {"formats": 306, "polars-bio": 540}, "formats")
    key, text = release.comment(ReleaseAction(s, "close", "v1.17.3"))
    assert key == "released"
    assert text.startswith(
        "The fix is in datafusion-bio-formats v1.17.3, which is released: "
        "https://github.com/biodatageeks/datafusion-bio-formats/releases/tag/v1.17.3\n\n"
        "So the pipeline closes this issue."
    )
    _, text = release.comment(ReleaseAction(fixed_set(), "close", "0.39.0"))
    assert text.startswith("The fix is in polars-bio 0.39.0, which is on PyPI: https://pypi.org/project/polars-bio/0.39.0/")


def test_a_step_with_the_tag_of_an_upstream_release_survives_its_file():
    s = replace(fixed_set(299, {"formats": 306}, "formats"), release_seen="v1.17.2")
    assert from_json(to_json(s)) == s
    actions = [ReleaseAction(s, "close", "v1.17.3")]
    assert release.actions_from_json(release.actions_json(actions)) == actions
    for bad in ([ReleaseAction(fixed_set(), "close", "v0.39.0")], [ReleaseAction(s, "close", "1.17.3")]):
        with pytest.raises(ValueError):
            release.actions_from_json(release.actions_json(bad))
    with pytest.raises(ValueError):
        from_json(to_json(replace(fixed_set(), release_seen="v0.39.0")))
