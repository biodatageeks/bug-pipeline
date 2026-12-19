import base64
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from bugpipe import loop
from bugpipe.bump import Bump
from bugpipe.config import load_config
from bugpipe.github import GitHub, Unreadable
from bugpipe.merge_checks import (
    APPROVAL_CHECK,
    is_bump,
    PINS_CHECK,
    OpenPull,
    Report,
    due_reports,
    reading_order,
    wanted_reports,
)
from bugpipe.sets import FixSet
from fake_gh import NO_NETWORK, FakeGh, failure, http_error, pages

CONFIG = load_config(Path("config/pipeline.toml"))
APP = CONFIG.app
HEAD, QUEUE = "a" * 40, "b" * 40
TAG = 'datafusion-bio-formats = { git = "https://github.com/biodatageeks/datafusion-bio-formats", tag = "v1.2.3" }\n'
REV = TAG.replace('tag = "v1.2.3"', 'rev = "' + "c" * 40 + '"')
FUNCS_REV = REV.replace("bio-formats", "bio-functions")
BRANCH = TAG.replace('tag = "v1.2.3"', 'branch = "x"')


def pull(repo="polars-bio", author="alice", reviews=None, manifests=None, queue=None, number=600, head=HEAD, **more):
    return OpenPull(repo, number, head, author, reviews or {}, manifests or {}, queue, **more)


def landing(status="landing", heads=None):
    return FixSet(
        issue_repo="functions", number=1, size="S", status=status, round=1,
        base={}, prs={"polars-bio": 600, "functions": 400},
        heads=heads or {"polars-bio": HEAD, "functions": HEAD},
        open_findings=(), updated=datetime(2026, 12, 19, tzinfo=UTC),
    )


def conclusions(pulls, sets=(), name=APPROVAL_CHECK):
    return [r.conclusion for r in wanted_reports(pulls, list(sets), CONFIG) if r.name == name]


def test_app_pr_green_only_for_a_landing_set_and_its_head():
    p = pull(author=APP, reviews={"biodatageek": ("APPROVED", HEAD)})
    assert conclusions([p], [landing()]) == ["success"]
    assert conclusions([p], [replace(landing(), stopping="why")]) == ["failure"]  # it may still be in the queue
    assert conclusions([p], [landing("ready")]) == ["failure"]  # an approval on GitHub does not help
    assert conclusions([p], []) == ["failure"]
    assert conclusions([p], [landing(heads={"polars-bio": "d" * 40})]) == ["failure"]
    assert conclusions([p], [replace(landing(), prs={"polars-bio": 7})]) == ["failure"]


BUMP = Bump("v1.17.2", "waiting", 400, HEAD, None, datetime(2026, 12, 19, tzinfo=UTC), "")
BUMP_PR = OpenPull("functions", 400, HEAD, APP, {}, {}, QUEUE, branch="pipeline/bump-formats")


def bump_approval(p=BUMP_PR, b=BUMP, exact=True):
    found = [r for r in wanted_reports([p], [], CONFIG, b, exact) if r.name == APPROVAL_CHECK]
    return {r.commit: r.conclusion for r in found}


def test_the_exact_bump_needs_no_approval():
    assert bump_approval() == {HEAD: "success", QUEUE: "success"}
    assert bump_approval(b=replace(BUMP, status="queued")) == {HEAD: "success", QUEUE: "success"}


@pytest.mark.parametrize("p, b, exact", [
    (BUMP_PR, BUMP, False),  # one more changed line: test_bump.py has what is not exact
    (replace(BUMP_PR, head="d" * 40), BUMP, True),
    (replace(BUMP_PR, branch="pipeline/other"), BUMP, True),
    (replace(BUMP_PR, branch=None), BUMP, True),  # the branch of a fork
    (replace(BUMP_PR, author="alice"), BUMP, True),
    (replace(BUMP_PR, author="mwiewior"), BUMP, True),
    (replace(BUMP_PR, author="other-app[bot]"), BUMP, True),
    (replace(BUMP_PR, number=401), BUMP, True),
    (replace(BUMP_PR, repo="polars-bio"), BUMP, True),
    (replace(BUMP_PR, repo="formats"), BUMP, True),
    (BUMP_PR, None, True),
    (BUMP_PR, replace(BUMP, stopping=True), True),
    *((BUMP_PR, replace(BUMP, status=status), True) for status in ("making", "merged", "released", "stopped")),
])  # fmt: skip
def test_anything_but_the_exact_bump_is_red(p, b, exact):
    assert set(bump_approval(p, b, exact).values()) == {"failure"}


def test_the_bump_to_another_base_gets_no_report():
    assert bump_approval(replace(BUMP_PR, base="release")) == {}
    assert not is_bump(replace(BUMP_PR, base="release"), BUMP, CONFIG)


def test_a_bump_that_could_not_be_checked_gets_no_report_in_this_scan():
    assert bump_approval(exact=None) == {}
    # But another PR of the App with the same commit that is not approved is red.
    both = wanted_reports([BUMP_PR, replace(BUMP_PR, number=401)], [], CONFIG, BUMP, None)
    assert {r.conclusion for r in both if r.name == APPROVAL_CHECK} == {"failure"}


def test_another_bot_is_any_other_pr():
    p = pull(author="dependabot[bot]", reviews={"biodatageek": ("APPROVED", HEAD)})
    assert conclusions([p]) == ["success"]
    assert conclusions([pull(author=APP.replace("bug-pipeline", "other"))], [landing()]) == ["failure"]


@pytest.mark.parametrize(
    "reviews, author, expected",
    [
        ({"biodatageek": ("APPROVED", HEAD)}, "alice", "success"),
        ({"BiodataGeek": ("APPROVED", HEAD)}, "alice", "success"),
        ({"biodatageek": ("APPROVED", "d" * 40)}, "alice", "failure"),  # an older commit
        ({"bob": ("APPROVED", HEAD)}, "alice", "failure"),  # a collaborator, no approver
        ({}, "alice", "failure"),
        ({"biodatageek": ("CHANGES_REQUESTED", HEAD)}, "alice", "failure"),
        ({"biodatageek": ("APPROVED", HEAD), "mwiewior": ("CHANGES_REQUESTED", "d" * 40)}, "alice", "failure"),
        ({"biodatageek": ("APPROVED", HEAD), "bob": ("CHANGES_REQUESTED", HEAD)}, "alice", "success"),
        ({"biodatageek": ("APPROVED", HEAD)}, "mwiewior", "failure"),  # an approver's own PR
    ],
)
def test_approval_of_other_prs(reviews, author, expected):
    assert conclusions([pull(author=author, reviews=reviews)]) == [expected]


@pytest.mark.parametrize("login", ["mwiewior", "MWiewior"])
def test_an_approval_that_the_codex_token_could_have_made_does_not_count(login):
    # GitHub names the account of a review, but not the App behind it.
    approved, (who, opinion) = {login: ("APPROVED", HEAD)}, ("biodatageek", ("APPROVED", HEAD))
    assert conclusions([pull(reviews=approved)]) == ["failure"]
    assert conclusions([pull(reviews=approved | {who: opinion})]) == ["success"]
    for config in (replace(CONFIG, request_user=""), replace(CONFIG, request_user="BiodataGeek")):
        (r,) = wanted_reports([pull("formats", reviews=approved)], [], config)
        assert r.conclusion == "success"


def test_the_account_of_the_codex_token_can_still_block():
    reviews = {"mwiewior": ("CHANGES_REQUESTED", HEAD), "biodatageek": ("APPROVED", HEAD)}
    assert conclusions([pull(reviews=reviews)]) == ["failure"]


def test_a_missing_approval_says_what_to_do():
    def title(config, reviews=None):
        (r,) = wanted_reports([pull("formats", reviews=reviews)], [], config)
        assert r.conclusion == "failure"
        return r.title

    # The same before and after the approval that does not count: a red report is not written again.
    said = title(CONFIG)
    assert said == title(CONFIG, {"mwiewior": ("APPROVED", HEAD)})
    assert said == "Needs an approval of this commit by biodatageek, or a merge by an admin. One by mwiewior does not count"
    assert title(replace(CONFIG, request_user="")) == (
        "Needs an approval of this commit by mwiewior or biodatageek, or a merge by an admin"
    )
    assert title(replace(CONFIG, approvers=("mwiewior",))) == "Needs a merge by an admin. An approval by mwiewior does not count"


def test_pins():
    def pins(repo, text):
        return conclusions([pull(repo, manifests={"Cargo.toml": text})], name=PINS_CHECK)

    # the functions pin of a manifest of polars-bio, and the formats pin of one of functions
    assert pins("polars-bio", FUNCS_REV) == ["failure"]
    assert pins("functions", FUNCS_REV) == ["failure"]

    assert pins("polars-bio", TAG) == ["success"]
    assert pins("polars-bio", REV) == ["failure"]
    assert pins("functions", BRANCH) == ["failure"]
    assert pins("polars-bio", "# " + REV) == ["success"]
    assert conclusions([pull("polars-bio")], name=PINS_CHECK) == ["success"]  # no manifest changed
    assert conclusions([pull("formats", manifests={"Cargo.toml": REV})], name=PINS_CHECK) == []


def test_queue_commit_gets_the_same_reports():
    both = wanted_reports([pull(queue=QUEUE, reviews={"biodatageek": ("APPROVED", HEAD)})], [], CONFIG)
    assert {(r.commit, r.name) for r in both} == {(c, n) for c in (HEAD, QUEUE) for n in (APPROVAL_CHECK, PINS_CHECK)}
    formats = wanted_reports([pull("formats", queue=QUEUE)], [], CONFIG)
    assert len(formats) == 2 and {r.name for r in formats} == {APPROVAL_CHECK}


def test_a_pr_that_left_the_queue_turns_red_when_its_set_is_not_landing():
    p = pull(author=APP)
    assert conclusions([p], [landing()]) == ["success"]
    assert conclusions([p], [landing("needs_human")]) == ["failure"]


APPROVED = {"biodatageek": ("APPROVED", HEAD)}


def keys(reports):
    return [(r.repo, r.commit, r.name) for r in reports]


def test_one_report_for_a_commit_and_a_check():
    # a pipeline PR without a landing set and a person's PR with the same head, which is approved
    both = [pull(author=APP, number=600), pull(author="alice", number=601, reviews=APPROVED)]
    reports = wanted_reports(both, [], CONFIG)
    assert len(set(keys(reports))) == len(reports)
    assert conclusions(both) == ["failure"]
    assert conclusions(both[::-1]) == ["failure"]  # whatever the order
    # a landing pipeline PR and a stranger's PR from a fork with the same commit
    both = [pull(author="mallory", number=602), pull(author=APP, number=600)]
    assert conclusions(both, [landing()]) == ["success"]
    # persons only: approved if one of the PRs is
    both = [pull(number=601, reviews=APPROVED), pull(number=602)]
    assert conclusions(both) == ["success"] and conclusions(both[::-1]) == ["success"]
    # and a scan without a change writes nothing
    for pulls in (both, [pull(author=APP), pull(number=601, reviews=APPROVED)]):
        wanted = wanted_reports(pulls, [], CONFIG)
        assert due_reports(wanted, {k: r.conclusion for k, r in zip(keys(wanted), wanted)}) == []


def test_the_commit_of_the_queue_is_decided_like_the_head():
    both = [pull(author=APP, number=600, queue=QUEUE), pull(number=601, head=QUEUE, reviews={"biodatageek": ("APPROVED", QUEUE)})]
    reports = wanted_reports(both, [], CONFIG)
    assert len(set(keys(reports))) == len(reports)
    assert {r.conclusion for r in reports if r.commit == QUEUE and r.name == APPROVAL_CHECK} == {"failure"}


def test_only_prs_to_master_count():
    feature = pull(number=601, reviews=APPROVED, base="feature")
    assert wanted_reports([feature], [], CONFIG) == []
    assert conclusions([feature, pull(number=600)]) == ["failure"]  # an approval for another base does not help
    assert conclusions([feature, pull(number=600, reviews=APPROVED)]) == ["success"]


PIN_CASES = [
    ('[dependencies.x]\ngit = "https://github.com/biodatageeks/datafusion-bio-formats"\nrev = "' + "c" * 40 + '"\n', "failure"),
    ('[workspace.dependencies.x]\ngit = "https://github.com/biodatageeks/datafusion-bio-formats"\nbranch = "m"\n', "failure"),
    ('[dependencies]\nx.git = "https://github.com/biodatageeks/datafusion-bio-formats"\nx.rev = "' + "c" * 40 + '"\n', "failure"),
    ('[patch."https://github.com/biodatageeks/datafusion-bio-formats"]\nx = { git = "https://github.com/someone/datafusion-bio-formats", tag = "v1.0.0" }\n', "failure"),
    ('[dev-dependencies]\nx = { git = "ssh://git@github.com/biodatageeks/datafusion-bio-formats.git", rev = "' + "c" * 40 + '" }\n', "failure"),
    ('[build-dependencies]\nx = { git = "https://www.github.com/BiodataGeeks/DataFusion-Bio-Formats/", rev = "' + "c" * 40 + '" }\n', "failure"),
    ('[target.\'cfg(unix)\'.dependencies]\nx = { git = "git@github.com:biodatageeks/datafusion-bio-formats.git", branch = "m" }\n', "failure"),
    ('[replace]\n"x:1.0.0" = { git = "https://github.com/biodatageeks/datafusion-bio-functions", rev = "' + "c" * 40 + '" }\n', "failure"),
    ('[dependencies]\n"x" = { "git" = "https://github.com/biodatageeks/datafusion-bio-formats", "rev" = "' + "c" * 40 + '" }\n', "failure"),
    ('[dependencies]\nx = { git = "https://github.com/biodatageeks/datafusion-bio-formats" }\n', "failure"),  # follows master
    ('[dependencies]\nx = { git = "https://github.com/biodatageeks/datafusion-bio-formats", tag = "v1.0.0" }\n', "success"),
    ('[dependencies]\nx = { git = "https://github.com/biodatageeks/datafusion-bio-formats.git/", tag = "v1.0.0" } # was rev = "1"\n', "success"),
    ('[dependencies]\nx = { git = "https://github.com/other/unrelated", rev = "' + "c" * 40 + '" }\n', "success"),
    ('[dependencies]\nx = "1"\n', "success"),
    ("this is = not [toml", "failure"),
]
U = "https://github.com/biodatageeks/datafusion-bio-formats"
PIN_CASES += [
    (f'[dependencies]\nx = {{ git = "{U}#x", tag = "v1.0.0" }}\n', "failure"),
    (f'[dependencies]\nx = {{ git = "{U}?x=1", tag = "v1.0.0" }}\n', "failure"),
    (f'[dependencies]\nx = {{ git = "{U}/.", tag = "v1.0.0" }}\n', "failure"),
    ('[dependencies]\nx = { git = "https://github.com/biodatageeks/datafusion-bio-%66ormats", tag = "v1.0.0" }\n', "failure"),
    (f'[dependencies]\nx = {{ git = " {U} ", tag = "v1.0.0" }}\n', "failure"),
    (f'[dependencies]\nx = {{ git = "{U}.git", tag = "v1.0.0" }}\n', "success"),
    (f'[dependencies]\nx = {{ git = "{U}/", tag = "v1.0.0" }}\n', "success"),
    (f'[dependencies]\nx = {{ git = "{U}//", tag = "v1.0.0" }}\n', "failure"),
    (f'[dependencies]\nx = {{ git = "{U}", tag = "v1.0.0", rev = "{"c" * 40}" }}\n', "failure"),
    # a patch for a crate of these repos is red, whatever it points to
    (f'[patch."{U}"]\nx = {{ git = "https://github.com/someone/other", tag = "v1" }}\n', "failure"),
    (f'[patch."{U}"]\nx = {{ path = "../x" }}\n', "failure"),
    (f'[dependencies]\nbio-bam = {{ git = "{U}", tag = "v1.0.0" }}\n[patch.crates-io]\nbio-bam = {{ path = "../x" }}\n', "failure"),
    (f'[dependencies]\nz = {{ package = "bio-bam", git = "{U}", tag = "v1.0.0" }}\n[patch.crates-io]\nbio-bam = {{ path = "../x" }}\n', "failure"),
    (f'[dependencies]\nbio-bam = {{ git = "{U}", tag = "v1.0.0" }}\n[replace]\n"bio-bam:1.0.0" = {{ path = "../x" }}\n', "failure"),
    ('[patch.crates-io]\nserde = { path = "../serde" }\n', "success"),
    (f'[dependencies]\nbio-bam = {{ git = "{U}", tag = "v1.0.0" }}\n[patch.crates-io]\nserde = {{ path = "../serde" }}\n', "success"),
]
ODD = [
    'a = { git = "" }', 'a = { git = "/" }', 'a = { git = ":" }', "a = " + "9" * 5000, "a = " + "[" * 5000 + "]" * 5000,
    "a" + ".a" * 3000 + " = 1", '[patch.""]\nx = { git = "" }', "a = 1\x00",
]


@pytest.mark.parametrize("text, expected", PIN_CASES)
def test_pins_read_toml(text, expected):
    assert conclusions([pull(manifests={"Cargo.toml": text})], name=PINS_CHECK) == [expected]


@pytest.mark.parametrize("text", ODD)
def test_whatever_a_manifest_holds_the_pins_are_red_and_the_others_go_on(text):
    other = pull(number=601, head=QUEUE, manifests={"Cargo.toml": TAG}, reviews={"biodatageek": ("APPROVED", QUEUE)})
    reports = wanted_reports([pull(manifests={"Cargo.toml": text}), other], [], CONFIG)
    by = {(r.commit, r.name): r for r in reports}
    assert by[(HEAD, PINS_CHECK)].conclusion == "failure" and by[(HEAD, PINS_CHECK)].title
    assert by[(QUEUE, PINS_CHECK)].conclusion == "success" and by[(QUEUE, APPROVAL_CHECK)].conclusion == "success"


def test_a_long_title_is_cut():
    many = "".join(f'[dependencies.d{i}]\ngit = "{U}"\nrev = "{"c" * 40}"\n' for i in range(40))
    (r,) = [r for r in wanted_reports([pull(manifests={"Cargo.toml": many})], [], CONFIG) if r.name == PINS_CHECK]
    assert len(r.title) <= 300


def test_a_manifest_that_cannot_be_read_is_a_red_pin_and_a_normal_approval():
    p = pull(reviews=APPROVED, unreadable="Cargo.toml is a symlink")
    reports = {r.name: r for r in wanted_reports([p], [], CONFIG)}
    assert reports[PINS_CHECK].conclusion == "failure" and "symlink" in reports[PINS_CHECK].title
    assert reports[APPROVAL_CHECK].conclusion == "success"
    assert wanted_reports([pull(repo="formats", unreadable="x")], [], CONFIG)[0].name == APPROVAL_CHECK


def test_reviews_that_are_cut_off_are_never_green():
    assert conclusions([pull(reviews=APPROVED, reviews_cut=True)]) == ["failure"]


def test_author_login_case():
    assert conclusions([pull(author="MWiewior", reviews={"biodatageek": ("APPROVED", HEAD)})]) == ["failure"]



def test_due_reports_write_nothing_twice():
    wanted = wanted_reports([pull(queue=QUEUE, reviews={"biodatageek": ("APPROVED", HEAD)})], [], CONFIG)
    existing = {(r.repo, r.commit, r.name): r.conclusion for r in wanted}
    assert due_reports(wanted, existing) == []
    existing[("polars-bio", HEAD, APPROVAL_CHECK)] = "failure"  # withdrawn and approved again
    assert [(r.commit, r.name) for r in due_reports(wanted, existing)] == [(HEAD, APPROVAL_CHECK)]
    assert due_reports(wanted, {}) == wanted


# ---- GitHub ----

POLARS = "repos/biodatageeks/polars-bio"
BASE_CONTENTS = f"{POLARS}/contents/Cargo.toml?ref={HEAD}"


def node(number=600, login="alice", kind="User", reviews=(), files=(), queue=None, more_files=False,
         fork="biodatageeks/polars-bio", base="master", changed=None, reviewer_kind="User", base_changed=None):
    return {
        "number": number, "headRefOid": HEAD, "baseRefName": base,
        "author": {"__typename": kind, "login": login},
        "headRepository": {"nameWithOwner": fork} if fork else None,
        "mergeQueueEntry": {"headCommit": {"oid": queue} if queue else None} if queue is not None else None,
        "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"state": s, "author": {"__typename": reviewer_kind, "login": a}, "commit": {"oid": c}, "submittedAt": (t[0] if t else "2026-12-01T00:00:00Z")}
            for a, s, c, *t in reviews]},
        "timelineItems": {"nodes": [{"createdAt": base_changed}] if base_changed else []},
        "changedFiles": len(files) if changed is None else changed,
        "files": {"pageInfo": {"hasNextPage": more_files}, "nodes": [{"path": p, "changeType": t} for p, t in files]},
    }


def listing(*nodes_per_page):
    return pages(*({"data": {"repository": {"pullRequests": {"pageInfo": {}, "nodes": n}}}} for n in nodes_per_page))


def hub(answers):
    gh = FakeGh(answers)
    return GitHub(CONFIG, APP, runner=gh), gh


def opened(h, repo, landing=()):
    """The open PRs, with the manifests that a scan with enough time reads."""
    pulls = h.open_pulls(repo)
    done = {p.number: h.read_pins(p) for p in reading_order(pulls, landing)}
    return [done.get(p.number, p) for p in pulls]


def contents(text, **more):
    return {"type": "file", "size": len(text), "encoding": "base64", "content": base64.b64encode(text.encode()).decode(), **more}


def read(files, answer, repo="polars-bio", **more):
    answers = {("POST", "graphql"): listing([node(files=files, **more)])}
    if answer is not None:
        answers[("GET", BASE_CONTENTS)] = answer
    return opened(hub(answers)[0], repo)[0]


def test_open_pulls():
    n1 = node(300, "dependabot", "Bot", [("BiodataGeek", "APPROVED", HEAD), ("bob", "COMMENTED", HEAD), ("eve", "DISMISSED", HEAD)],
              [("Cargo.toml", "MODIFIED"), ("old/Cargo.toml", "DELETED"), ("src/a.rs", "MODIFIED")], queue=QUEUE)
    n2 = node(301, fork="alice/polars-bio", files=[("sub/Cargo.toml", "ADDED")], queue=None)
    h, gh = hub({
        ("POST", "graphql"): listing([n1], [n2]),
        ("GET", BASE_CONTENTS): contents(REV),
        ("GET", f"{POLARS}/contents/sub/Cargo.toml?ref={HEAD}"): contents(TAG),  # of a fork: through the base repo
    })
    first, second = opened(h, "polars-bio")
    assert first == OpenPull("polars-bio", 300, HEAD, "dependabot[bot]", {"biodatageek": ("APPROVED", HEAD)}, {"Cargo.toml": REV}, QUEUE)
    assert second.manifests == {"sub/Cargo.toml": TAG} and second.queue_commit is None and second.author == "alice"
    assert first.base == "master" and first.unreadable is None and not first.reviews_cut
    assert len(gh.calls) == 3


def test_open_pulls_of_formats_read_no_manifest():
    h, gh = hub({("POST", "graphql"): listing([node(files=[("Cargo.toml", "MODIFIED")])])})
    assert opened(h, "formats")[0].manifests == {}
    assert len(gh.calls) == 1


def test_the_base_is_read():
    h, _ = hub({("POST", "graphql"): listing([node(base="feature")])})
    assert opened(h, "formats")[0].base == "feature"


def test_a_deleted_fork_does_not_matter():
    p = read([("Cargo.toml", "ADDED")], contents(TAG), fork=None)
    assert p.manifests == {"Cargo.toml": TAG} and p.unreadable is None


def test_many_files_are_read_from_the_rest_list():
    listed = [{"filename": f"f{i}.rs", "status": "added"} for i in range(150)] + [{"filename": "Cargo.toml", "status": "removed"}, {"filename": "sub/Cargo.toml", "status": "modified"}]
    h, _ = hub({
        ("POST", "graphql"): listing([node(files=[("a.rs", "ADDED")], more_files=True, changed=len(listed))]),
        ("GET", f"{POLARS}/pulls/600/files?per_page=100"): pages(listed[:100], listed[100:]),
        ("GET", f"{POLARS}/contents/sub/Cargo.toml?ref={HEAD}"): contents(TAG),
    })
    assert opened(h, "polars-bio")[0].manifests == {"sub/Cargo.toml": TAG}  # the removed one is not read


def test_a_file_list_that_is_cut_off_makes_the_pins_red_not_green():
    listed = [{"filename": "a.rs", "status": "added"}] * 100
    h, _ = hub({
        ("POST", "graphql"): listing([node(files=[("a.rs", "ADDED")], more_files=True, changed=3001)]),
        ("GET", f"{POLARS}/pulls/600/files?per_page=100"): pages(listed),
    })
    assert "files" in opened(h, "polars-bio")[0].unreadable


@pytest.mark.parametrize(
    "answer",
    [
        http_error(404, "Not Found"),
        http_error(414, "URI Too Long"),
        http_error(422, "Unprocessable"),
        [{"name": "Cargo.toml"}],  # a directory
        {"type": "symlink", "size": 5, "encoding": "base64", "content": "eA=="},
        {"type": "submodule", "size": 0},
        {"type": "file", "size": 2_000_000, "encoding": "none", "content": ""},
        contents("x").__class__({"type": "file", "size": 1, "encoding": "base64", "content": base64.b64encode(b"\xff\xfe").decode()}),
    ],
)
def test_a_manifest_that_cannot_be_read_is_named_and_the_others_go_on(answer, monkeypatch):
    monkeypatch.setattr("bugpipe.github.sleep", lambda s: None)
    h, _ = hub({("POST", "graphql"): listing([node(601, files=[("Cargo.toml", "MODIFIED")]), node(602)]), ("GET", BASE_CONTENTS): answer})
    bad, fine = opened(h, "polars-bio")
    assert bad.unreadable and "Cargo.toml" in bad.unreadable and bad.manifests == {}
    assert fine.unreadable is None


@pytest.mark.parametrize("answer", [http_error(401, "Bad credentials"), http_error(403, "rate limit"), http_error(429, "slow down"),
                                    http_error(500, "boom"), http_error(502, "gateway"), NO_NETWORK])
def test_a_failure_that_is_not_the_prs_fault_leaves_its_pins_out(answer, monkeypatch):
    monkeypatch.setattr("bugpipe.github.sleep", lambda s: None)
    h, _ = hub({("POST", "graphql"): listing([node(601, reviews=[("biodatageek", "APPROVED", HEAD)], files=[("Cargo.toml", "MODIFIED")]), node(602)]), ("GET", BASE_CONTENTS): answer})
    skipped, fine = opened(h, "polars-bio")
    assert skipped.pins_skipped and skipped.unreadable is None
    assert not fine.pins_skipped
    reports = wanted_reports([skipped], [], CONFIG)
    assert [r.name for r in reports] == [APPROVAL_CHECK] and reports[0].conclusion == "success"


def test_files_that_are_null_or_missing_are_no_green_pins():
    n = node(601)
    n["files"] = None
    (p,) = opened(hub({("POST", "graphql"): listing([n])})[0], "polars-bio")
    assert p.pins_skipped or p.unreadable
    assert PINS_CHECK not in [r.name for r in wanted_reports([p], [], CONFIG) if r.conclusion == "success"]


def test_an_empty_file_list_with_changed_files_is_no_green_pins():
    (p,) = opened(hub({("POST", "graphql"): listing([node(files=[], changed=7)])})[0], "polars-bio")
    assert "cut off" in p.unreadable


def test_an_approval_before_the_last_change_of_the_base_does_not_count():
    reviews = [("mwiewior", "APPROVED", HEAD, "2026-12-01T00:00:00Z"), ("biodatageek", "APPROVED", HEAD, "2026-12-15T00:00:00Z"),
               ("eve", "CHANGES_REQUESTED", HEAD, "2026-12-01T00:00:00Z")]
    (p,) = opened(hub({("POST", "graphql"): listing([node(reviews=reviews, base_changed="2026-12-10T00:00:00Z")])})[0], "formats")
    assert set(p.reviews) == {"biodatageek", "eve"}
    (p,) = opened(hub({("POST", "graphql"): listing([node(reviews=reviews)])})[0], "formats")
    assert set(p.reviews) == {"mwiewior", "biodatageek", "eve"}
    only_old = [("biodatageek", "APPROVED", HEAD, "2026-12-01T00:00:00Z")]
    (p,) = opened(hub({("POST", "graphql"): listing([node(reviews=only_old, base_changed="2026-12-10T00:00:00Z")])})[0], "formats")
    assert conclusions([p]) == ["failure"]


def test_too_many_manifests_are_not_read_one_by_one():
    files = [(f"c{i}/Cargo.toml", "ADDED") for i in range(51)]
    h, gh = hub({("POST", "graphql"): listing([node(files=files)])})
    assert "51" in opened(h, "polars-bio")[0].unreadable
    assert len(gh.calls) == 1


def test_reviewers_that_are_cut_off():
    cut = node()
    cut["latestOpinionatedReviews"]["pageInfo"]["hasNextPage"] = True
    assert opened(hub({("POST", "graphql"): listing([cut])})[0], "formats")[0].reviews_cut


def test_a_list_of_prs_that_cannot_be_read_is_one_kind_of_error(monkeypatch):
    monkeypatch.setattr("bugpipe.github.sleep", lambda s: None)
    for answer in (failure(1, "gh: Bad Gateway (HTTP 502)\n"), pages({"data": None}), pages({"data": {"repository": {"pullRequests": {"nodes": [{"number": 1}]}}}})):
        with pytest.raises(Unreadable):
            opened(hub({("POST", "graphql"): answer})[0], "polars-bio")


def test_a_bot_with_a_persons_login_is_no_approver_and_logins_are_lowered():
    n = node(reviews=[("biodatageek", "APPROVED", HEAD)], reviewer_kind="Bot")
    (p,) = opened(hub({("POST", "graphql"): listing([n])})[0], "formats")
    assert p.reviews == {"biodatageek[bot]": ("APPROVED", HEAD)}
    assert conclusions([p]) == ["failure"]


def test_a_change_request_is_read_and_stops_another_approval():
    n = node(reviews=[("biodatageek", "APPROVED", HEAD), ("mwiewior", "CHANGES_REQUESTED", HEAD)])
    (p,) = opened(hub({("POST", "graphql"): listing([n])})[0], "formats")
    assert conclusions([p]) == ["failure"]


def check(id, name, app, conclusion):
    return {"id": id, "name": name, "app": {"slug": app}, "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion, "started_at": None}


def test_own_checks_are_those_of_the_app_newest_first(monkeypatch):
    monkeypatch.setattr("bugpipe.github.sleep", lambda s: None)
    path = f"{POLARS}/commits/{QUEUE}/check-runs?per_page=100"
    own = "biodatageeks-bug-pipeline"
    h, _ = hub({("GET", path): pages(
        {"check_runs": [check(7, APPROVAL_CHECK, own, "failure"), check(9, APPROVAL_CHECK, "someone-else", "success")]},
        {"check_runs": [check(5, APPROVAL_CHECK, own, "success"), check(8, PINS_CHECK, own, None), check(6, PINS_CHECK, "someone-else", "failure")]},
    )})
    # the newest of the App is id 7 although it is not last; a foreign check and a running one count for nothing
    assert h.own_checks("polars-bio", QUEUE) == {APPROVAL_CHECK: "failure"}


def test_report_check():
    h, gh = hub({("POST", f"{POLARS}/check-runs"): {"id": 1}})
    h.report_check(Report("polars-bio", QUEUE, PINS_CHECK, "failure", "Pinned"))
    ((method, path, payload),) = gh.writes
    assert (method, path) == ("POST", f"{POLARS}/check-runs")
    assert payload["head_sha"] == QUEUE and payload["conclusion"] == "failure" and payload["status"] == "completed"
    assert payload["name"] == PINS_CHECK and payload["output"]["title"] == "Pinned"


# --- the checks that are there already ---


def suites(**found):
    """The check suites of the App on a commit, as GraphQL gives them."""
    names = {"approval": APPROVAL_CHECK, "pins": PINS_CHECK}
    runs = [
        {"databaseId": i, "name": names[k], "conclusion": v, "title": title}
        for i, (k, found_) in enumerate(found.items(), 1)
        for v, title in [found_ if isinstance(found_, tuple) else (found_, "why")]
    ]
    return {"nodes": [{"checkRuns": {"nodes": runs}}] if runs else []}


def reported(head=None, queue=None, **more):
    n = node(files=[("Cargo.toml", "MODIFIED")], queue=QUEUE if queue is not None else None, **more)
    n["commits"] = {"nodes": [{"commit": {"oid": HEAD, "checkSuites": suites(**(head or {}))}}]}
    if queue is not None:
        n["mergeQueueEntry"]["headCommit"]["checkSuites"] = suites(**queue)
    return n


def test_the_checks_of_the_app_come_with_the_prs_and_are_asked_for_by_its_id():
    n = reported({"approval": "FAILURE", "pins": "SUCCESS"}, {"approval": "SUCCESS", "pins": None})
    h, gh = hub({("POST", "graphql"): listing([n]), ("GET", BASE_CONTENTS): contents(TAG)})
    (p,) = opened(h, "polars-bio")
    # One that has not finished counts for nothing.
    assert p.checks == {HEAD: {APPROVAL_CHECK: "failure", PINS_CHECK: "success"}, QUEUE: {APPROVAL_CHECK: "success"}}
    assert f"app={CONFIG.app_id}" in gh.calls[0][2]
    # The title tells a report that says "Cannot be read" from one about the manifests.
    assert "nodes { databaseId name conclusion title }" in " ".join(gh.calls[0][2])


def test_of_two_runs_of_a_check_the_newest_counts():
    n = reported({"approval": "SUCCESS"})
    (suite,) = n["commits"]["nodes"][0]["commit"]["checkSuites"]["nodes"]
    newest = {"databaseId": 9, "name": APPROVAL_CHECK, "conclusion": "FAILURE", "title": "why"}
    suite["checkRuns"]["nodes"].insert(0, newest)
    h, _ = hub({("POST", "graphql"): listing([n])})
    assert opened(h, "formats")[0].checks == {HEAD: {APPROVAL_CHECK: "failure"}}


@pytest.mark.parametrize(
    "head, queue, reads",
    [
        ({}, None, 1),
        ({"approval": "FAILURE"}, None, 1),
        ({"pins": "SUCCESS"}, None, 0),
        ({"pins": "FAILURE"}, None, 0),
        ({"pins": "SUCCESS"}, {}, 1),  # the queue tests a commit of its own, which needs the report too
        ({"pins": "SUCCESS"}, {"pins": "SUCCESS"}, 0),
        ({"pins": ("FAILURE", None)}, None, 0),
        ({"pins": ("FAILURE", "Cannot be read: a Cargo.toml cannot be read (HTTP 404)")}, None, 1),
        ({"pins": "SUCCESS"}, {"pins": ("FAILURE", "Cannot be read: the list of changed files is cut off")}, 1),
    ],
)
def test_manifests_are_not_read_again_for_commits_that_have_the_report(head, queue, reads):
    h, gh = hub({("POST", "graphql"): listing([reported(head, queue)]), ("GET", BASE_CONTENTS): contents(REV)})
    (p,) = opened(h, "polars-bio")
    assert len(gh.calls) == 1 + reads and p.pins_skipped is (reads == 0)
    found = {r.commit: r.conclusion for r in wanted_reports([p], [], CONFIG) if r.name == PINS_CHECK}
    assert found == (dict.fromkeys([HEAD, QUEUE] if queue is not None else [HEAD], "failure") if reads else {})


def scan(answer, pins=None, files=(("Cargo.toml", "MODIFIED"),), **more):
    """What a scan reports about the pins of a PR whose head has the report `pins`, and its calls."""
    n = reported({"approval": "FAILURE"} | ({"pins": pins} if pins else {}), **more)
    n["files"]["nodes"] = [{"path": p, "changeType": t} for p, t in files]
    h, gh = hub({("POST", "graphql"): listing([n]), ("GET", BASE_CONTENTS): answer})
    reader = SimpleNamespace(open_pulls=lambda repo: h.open_pulls(repo) if repo == "polars-bio" else [], read_pins=h.read_pins)
    due, _ = loop.due_checks(reader, [], CONFIG)
    assert all(r.name == PINS_CHECK for r in due)
    return [(r.conclusion.upper(), r.title) for r in due], len(gh.calls)


def test_pins_that_could_not_be_read_are_read_again_until_they_are_known():
    """GitHub may not serve the files of a commit yet that was pushed just before."""
    missing = http_error(404, "Not Found")
    (red,), _ = scan(missing)
    assert red == ("FAILURE", "Cannot be read: a Cargo.toml cannot be read (HTTP 404)")
    assert scan(missing, red) == ([], 2)  # read again, and nothing new to say
    (green,), calls = scan(contents(TAG), red)
    assert green[0] == "SUCCESS" and calls == 2
    assert scan(contents(TAG), green) == ([], 1)
    # What the manifests say is said, although the report was red before, and then it stays.
    (bad,), _ = scan(contents(REV), red)
    assert bad[0] == "FAILURE" and "not pinned by a tag" in bad[1]
    assert scan(contents(REV), bad) == ([], 1)


def test_a_list_of_files_that_was_cut_off_is_read_again():
    (red,), _ = scan(contents(TAG), files=(), changed=1)
    assert red == ("FAILURE", "Cannot be read: the list of changed files is cut off")
    (green,), _ = scan(contents(TAG), red)
    assert green[0] == "SUCCESS"


def test_a_pr_that_was_not_read_gets_no_report_of_its_pins():
    h, gh = hub({("POST", "graphql"): listing([reported()]), ("GET", BASE_CONTENTS): contents(TAG)})
    (p,) = h.open_pulls("polars-bio")
    assert p.pins_skipped and len(gh.calls) == 1
    assert PINS_CHECK not in {r.name for r in wanted_reports([p], [], CONFIG)}
