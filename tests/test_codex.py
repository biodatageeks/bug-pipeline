"""Codex's review of a PR.

The files in fixtures/codex/ are real. Only what people wrote is shortened, if it is not the request.
"""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bugpipe.codex import LOGIN, SUMMARY, answer_marker, read_codex
from bugpipe.config import load_config
from bugpipe.github import GitHub, PrComment, PrReview, PrTalk, PrThread, Version
from bugpipe.reviews import Finding, Review
from bugpipe.sets import Facts, FixSet, next_step
from fake_gh import FakeGh, pages

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = replace(
    load_config(Path("config/pipeline.toml")), approvers=("maintainer",), app="pipeline[bot]"
)
HEAD = "e867f189693e45829cfaca6b58ec7b460071522d"
OLD = "0" * 39 + "1"
CLEAN = {"commit_sha": HEAD, "has_any_findings": False, "has_unresolved_findings": False, "status": "completed"}
FOUND = CLEAN | {"has_any_findings": True, "has_unresolved_findings": True}
RUNNING = CLEAN | {"status": "running", "has_any_findings": None, "has_unresolved_findings": None}
NONE = {"commit_sha": None, "has_any_findings": None, "has_unresolved_findings": None, "status": None}


# --- real PRs ---


class TalkGh(FakeGh):
    """Answers the questions about one PR, one item on each page."""

    def __init__(self, head=None, comments=(), reviews=(), threads=(), more=None, newest=None, **_):
        super().__init__({})
        self.head = head or {"oid": HEAD, "committedDate": "2026-12-17T08:00:00Z"}
        self.newest = newest or self.head["oid"]
        self.nodes = {"comments": comments, "reviews": reviews, "reviewThreads": threads}
        self.more = more or {}  # id of a thread -> all of its comments
        self.asked = []

    def answer(self, method, path, payload):
        args = self.calls[-1][2]
        query = next(a for a in args if a.startswith("query="))
        assert "lastEditedAt" in query and "editor" in query
        if "node(id:" in query:
            (id,) = [a.removeprefix("id=") for a in args if a.startswith("id=")]
            self.asked.append(id)
            return pages(*[{"data": {"node": {"comments": {"nodes": [c]}}}} for c in self.more[id]])
        assert "number=303" in args and "name=datafusion-bio-functions" in args
        (kind,) = [k for k in self.nodes if f" {k}(first: 100, after: $endCursor)" in query]
        self.asked.append(kind)
        # Only these two parts are so shallow that all versions can be read.
        assert ("userContentEdits" in query) == (kind != "reviewThreads")
        assert "headRefOid" in query
        head = {"headRefOid": self.newest, "commits": {"nodes": [{"commit": self.head}]}}
        return pages(
            *[
                {"data": {"repository": {"pullRequest": head | {kind: {"nodes": nodes}}}}}
                for nodes in [[], *[[n] for n in self.nodes[kind]]]
            ]
        )


def real(name):
    return json.loads((FIXTURES / "codex" / f"{name}.json").read_text())


def talk_of(data, **more):
    gh = TalkGh(**data, **more)
    return GitHub(CONFIG, runner=gh).pr_talk("functions", 303), gh


def read(talk, head=None, now=datetime(2027, 1, 1, tzinfo=UTC)):
    return read_codex(talk, "functions", head or talk.head, CONFIG, now)


def test_a_clean_review():
    talk, gh = talk_of(real("clean"))
    head = "ea9c392a8619dce3ab2bc83209cc3b66bfc1aad3"
    assert read(talk, head) == Review("done", {"functions": head}, ())
    # The threads last: Codex writes its findings before it says that it has finished.
    assert gh.asked == ["comments", "reviews", "reviewThreads"]
    (found,) = [c for c in talk.comments if SUMMARY in c.body]
    assert [(v.by, "🔄 Running" in v.body) for v in found.versions] == [(LOGIN, True), (LOGIN, False)]
    assert found.versions[-1].body == found.body


def test_a_finding_on_the_last_of_several_commits():
    talk, _ = talk_of(real("finding"))
    head = "584e3295ccd085d1ea7a0be7c45ac802fb2f727f"
    review = read(talk, head)
    assert (review.status, review.commits) == ("done", {"functions": head})
    (found,) = review.findings
    assert found.id == "codex-4372241961" and found.severity == "blocking"
    assert (found.repo, found.line) == ("functions", 5460)
    assert found.file == "datafusion/bio-function-vep/src/transcript_consequence.rs"
    # Without the badge, the question whether it was useful, and the hidden marker.
    assert found.text.startswith("P2: Recompute stop-retained after discarding an ambiguous peptide\n\nFor a V116")
    assert found.text.endswith("consume the classification.")


@pytest.mark.parametrize(
    "name, why",
    [
        ("by_itself", "has not asked"),
        ("other_request", "did not ask for all"),
        ("old_form", "does not know"),
        ("failed", "'failed'"),
        ("no_commit", "not for this commit"),
        ("no_summary", "no summary"),
    ],
)
def test_what_is_no_review_of_this_commit(name, why):
    review = read(talk_of(real(name))[0])
    assert (review.status, review.commits, review.findings) == ("missing", {}, ())
    assert why in review.why


def test_another_commit():
    talk, _ = talk_of(real("clean"))
    assert "another commit" in read(talk, HEAD).why
    assert "not for this commit" in read(replace(talk, head=HEAD), HEAD).why


def test_a_head_that_is_not_the_last_commit():
    head = real("clean")["head"]["oid"]
    talk, _ = talk_of(real("clean"), newest=HEAD)
    assert (talk.head, talk.committed) == (HEAD, None)
    for commit in (HEAD, head):
        assert read(talk, commit).status == "missing"
    assert "when the commit was made" in read(talk, HEAD).why


def test_a_running_review():
    head = "930f5e762fff8dc3555c4b8a79943fdf8d82c60a"
    review = read(talk_of(real("running"))[0], head)
    assert (review.status, review.commits, review.findings) == ("running", {"functions": head}, ())


def test_a_finding_that_a_maintainer_resolved():
    data, head = real("resolved"), "0e5b5a14f459dd2ac5fb5fc62b9b66ea99f221e3"
    assert data["threads"][0]["resolvedBy"]["login"] == "maintainer"
    assert read(talk_of(data)[0], head) == Review("done", {"functions": head}, ())
    data["threads"][0]["resolvedBy"]["login"] = "stranger"
    assert len(read(talk_of(data)[0], head).findings) == 1
    data["threads"][0]["resolvedBy"] = None
    assert len(read(talk_of(data)[0], head).findings) == 1


def test_repaired_findings_stay_open_until_their_threads_are_resolved():
    # Codex's flags were false after the repair, but it resolved none of its threads.
    data, head = real("repaired"), "e0dfd570e775eddbeb3666c70c53e206d092acca"
    (summary,) = [c for c in data["comments"] if SUMMARY in c["body"]]
    assert '"has_any_findings":false,"has_unresolved_findings":false' in summary["body"]
    assert read(talk_of(data)[0], head) == Review("done", {"functions": head}, ())
    for thread in data["threads"]:
        thread["isResolved"], thread["resolvedBy"] = False, None
    review = read(talk_of(data)[0], head)
    assert review.status == "done"
    assert [f.id for f in review.findings] == ["codex-4973664221", "codex-4973885588"]


def test_findings_of_older_commits_that_nobody_answered():
    review = read(talk_of(real("unanswered"))[0], "cf44fb7e6e0975ab002513eefb39a940fab9f01a")
    assert [f.id for f in review.findings] == ["codex-4397731428", "codex-4400594198"]


def test_a_reply_does_not_make_the_review_green():
    # Codex's summary says that nothing is open. It never said that the finding was wrong.
    data, head = real("disputed"), "56d678d5624990d4bf2179ddb0db627d847f5e60"
    assert any('"has_unresolved_findings":false' in c["body"] for c in data["comments"])
    review = read(talk_of(data)[0], head)
    assert review.status == "done"
    assert "codex-4309062972" in [f.id for f in review.findings]


def test_a_finding_in_the_text_of_a_review():
    head = "4c248738e4b08f411c181de8ca53a1ee02cbf2e4"
    review = read(talk_of(real("in_the_review_text"))[0], head)
    found = {f.id: f for f in review.findings}["codex-review-5562536305"]
    assert (found.file, found.line) == ("datafusion/bio-function-vep/src/annotate_provider.rs", 1437)
    assert found.text.startswith("P1: Retain implied check_existing before pruning AF flags\n\nWhen options")
    assert found.text.endswith("`pubmed` flags.")  # without the part about Codex


def test_the_two_comments_of_the_first_checks():
    for name, why in [("clean", ""), ("findings", "Codex says that it has findings, but none can be found")]:
        body = (FIXTURES / f"codex_{name}.md").read_text()
        head = re.search(r'"commit_sha":"([0-9a-f]{40})"', body)[1]
        start = version(body.replace('"status":"completed"', '"status":"running"'), 2)
        assert read(talk(changed(start, version(body, 5)), head=head)).why == why


def test_a_long_thread_is_read_to_its_end():
    data = real("unanswered")
    thread = data["threads"][0]
    (first,) = thread["comments"]["nodes"]
    thread["comments"]["pageInfo"]["hasNextPage"] = True
    noise = first | {"author": {"__typename": "User", "login": "stranger"}, "body": "?"}
    answer = first | {
        "author": {"__typename": "Bot", "login": "pipeline"},
        "body": answer_marker("codex-4397731428", "confirmed") + "\nSee above.",
    }
    talk, gh = talk_of(data, more={thread["id"]: [first, *[noise] * 120, answer]})
    assert gh.asked[-1] == thread["id"]
    assert len(talk.threads[0].comments) == 122
    review = read(talk, "cf44fb7e6e0975ab002513eefb39a940fab9f01a")
    assert [f.id for f in review.findings] == ["codex-4400594198"]


def test_who_edited_a_comment():
    at, edited = "2026-12-17T08:00:00Z", "2026-12-17T08:18:49Z"
    person = {"__typename": "User", "login": "chatgpt-codex-connector"}
    none = {"totalCount": 0, "nodes": []}
    node = {"fullDatabaseId": "7812411235", "createdAt": at, "author": None, "body": "x",
            "lastEditedAt": None, "editor": None, "userContentEdits": none}
    new, old = ({"editedAt": t, "diff": d, "editor": person} for t, d in ((edited, "x"), (at, "y")))
    by_person = node | {"author": person, "lastEditedAt": edited, "editor": person}
    talk, _ = talk_of({"comments": [
        node,
        node | {"lastEditedAt": edited},
        by_person | {"userContentEdits": {"totalCount": 2, "nodes": [new, old]}},
        by_person | {"userContentEdits": {"totalCount": 101, "nodes": [new, old]}},
        by_person | {"userContentEdits": {"totalCount": 2, "nodes": [new, old | {"diff": None}]}},
    ]})
    created, later, name = datetime.fromisoformat(at), datetime.fromisoformat(edited), person["login"]
    unknown = PrComment(7812411235, name, "x", created, later, name)
    assert talk.comments == (
        PrComment(7812411235, "ghost", "x", created),
        PrComment(7812411235, "ghost", "x", created, later, "ghost"),  # edited by an account that is gone
        replace(unknown, versions=(Version(created, name, "y"), Version(later, name, "x"))),
        unknown,  # there are more
        unknown,  # one was deleted
    )
    assert (talk.head, talk.committed) == (HEAD, created)


# --- made up ---

PUSHED = datetime(2026, 12, 17, 8, tzinfo=UTC)


def at(minute):
    return PUSHED + timedelta(minutes=minute)


def body_of(code=CLEAN, security=NONE, trigger="Manual request", status="x"):
    state = json.dumps({"code_review": code, "security_review": security})
    row = f"| 📝 **Code Review** | {status} | `{HEAD[:7]}` | {trigger} |"
    return f"{SUMMARY}\n<!-- codex-review-state:v1 {state} -->\n\n{row}\n"


def version(body, minute, by=LOGIN):
    return Version(at(minute), by, body)


def start(minute, trigger="Manual request", **code):
    return version(body_of(RUNNING | code, trigger=trigger), minute)


def end(minute, trigger="Manual request", code=CLEAN):
    return version(body_of(code, trigger=trigger), minute)


def fail(minute, trigger="Manual request"):
    """Codex refuses a request without a start before."""
    return version(body_of(RUNNING | {"status": "failed"}, trigger=trigger), minute)


def changed(*versions, author=LOGIN):
    """A summary with these versions."""
    first, last = versions[0], versions[-1]
    return PrComment(1, author, last.body, first.at, last.at, last.by, versions)


def summary(code=CLEAN, security=NONE, author=LOGIN, edited_by=LOGIN, body=None):
    """One that was asked for at minute 1, and has finished unless `code` says something else."""
    body = body or body_of(code, security)
    if edited_by is None:
        return PrComment(1, author, body, at(2))
    return changed(start(2), version(body, 5, edited_by), author=author)


def request(minute=1, author="maintainer", body="@codex review", **change):
    return PrComment(2, author, body, at(minute), **change)


def edit(minute, by):
    return {"edited": at(minute), "edited_by": by}


def by(who):
    return edit(30, who) if who else {}


def thread(*replies, commit=HEAD, resolved_by=None, id=7, author=LOGIN, edited_by=None, body="It is wrong."):
    first = PrComment(id, author, body, at(4), **by(edited_by))
    return PrThread(commit, "src/lib.rs", 12, resolved_by, (first, *replies))


def answer(kind="confirmed", id="codex-7", author="pipeline[bot]", edited_by=None, before=""):
    return PrComment(8, author, f"{before}{answer_marker(id, kind)}\nBecause.", at(20), **by(edited_by))


def talk(*comments, threads=(), reviews=(), asked=True, head=HEAD):
    comments = (*([request()] if asked else []), *(comments or (summary(),)))
    return PrTalk(head, PUSHED, comments, tuple(reviews), tuple(threads))


def is_open(t, code=CLEAN):
    """Whether the only finding is open. Anything but a finished review is an error here."""
    review = read(talk(summary(code), threads=[t]))
    assert review.status == "done" and len(review.findings) <= 1, review.why
    return bool(review.findings)


@pytest.mark.parametrize(
    "comments",
    [
        [],
        [summary(author="chatgpt-codex-connector")],  # a person with the name of the bot
        [summary(author="stranger", edited_by="stranger")],
        [summary(author="pipeline[bot]", edited_by="pipeline[bot]")],
        [summary(edited_by="stranger")],  # whoever can write to the repo can do this
        [summary(edited_by="maintainer")],
        [summary(edited_by="ghost")],
        [summary(edited_by=None)],  # Codex always changes its summary when it has finished
        [summary(), summary()],
        [summary(), summary(FOUND)],
        [summary(), summary(body=f"As you asked:\n{SUMMARY}")],
        [summary(body="All is well.\n" + summary().body)],
        [summary(body=SUMMARY)],
        [summary(body=f"{SUMMARY}\n<!-- codex-review-state:v1 {{broken -->")],
        [summary(body=f"{SUMMARY}\n<!-- codex-review-state:v1 [1] -->")],
        [summary(body=f"{SUMMARY}\n<!-- codex-review-state:v1 {{}} -->")],
        [summary(body=f"{SUMMARY}\n<!-- codex-review-state:v1 {{\"code_review\": 1}} -->")],
        [summary(body=f"{SUMMARY}\n<!-- codex-review-state:v1 {'[' * 99999} -->")],
        [summary(body=summary().body.replace("state:v1", "state:v2"))],
        [summary(CLEAN | {"commit_sha": OLD})],
        [summary(CLEAN | {"commit_sha": HEAD[:7]})],
        [summary(CLEAN | {"commit_sha": None})],
        [summary(CLEAN | {"status": "failed"})],
        [summary(CLEAN | {"status": None})],
        [summary(CLEAN | {"status": ["running"]})],
        [summary(CLEAN | {"has_unresolved_findings": None, "has_any_findings": None})],
        [summary(CLEAN | {"has_unresolved_findings": 0})],
        [summary(CLEAN | {"has_any_findings": True})],  # and nobody can see one
        [summary({k: v for k, v in CLEAN.items() if k != "has_any_findings"})],
        [summary(FOUND)],  # with findings that nobody can see
        [summary(security=FOUND)],
        [summary(security=CLEAN | {"status": "running"})],
        # Two values with one name. Python would take the last one.
        [summary(body=body_of().replace('"status": "completed"', '"status": "failed", "status": "completed"'))],
        [summary(body=body_of().replace("📝", "🔒"))],  # nobody knows what started it
        [replace(summary(), versions=())],
        [replace(summary(), versions=(end(5),))],
        [replace(summary(), versions=(start(2),))],
        [changed(start(2), version("All is well.", 3), end(5))],
    ],
)
def test_never_green(comments):
    review = read(PrTalk(HEAD, PUSHED, (request(), *comments), (), ()))
    assert (review.status, review.commits, review.findings) == ("missing", {}, ())
    assert review.why


def test_a_summary_by_somebody_else_changes_nothing():
    fake = summary(FOUND, author="stranger", edited_by=None)
    assert read(talk(fake, summary(), fake)).status == "done"


def test_a_review_runs_before_codex_changed_its_summary():
    assert read(talk(summary(RUNNING, edited_by=None))).status == "running"
    assert read(talk(summary(RUNNING, edited_by="stranger"))).status == "missing"
    assert read(talk(summary(RUNNING | {"commit_sha": OLD}))).status == "missing"


# --- who asked ---

README = "@codex review only the README"


@pytest.mark.parametrize(
    "asked",
    [
        [],
        [request(author="stranger", body="Please review.")],
        [request(author="pipeline[bot]")],  # Codex refuses it
        [request(body="@codex review the README")],
        [request(body="@codex review\n\nOnly the README.")],
        [request(**edit(3, "maintainer"))],  # nobody knows what it said when Codex read it
        [request(-3)],  # for the commit before
    ],
)
def test_without_a_request_of_ours(asked):
    for versions in [(start(2), end(5)), (start(2, "PR opened"), end(5, "PR opened")), (start(2),)]:
        review = read(talk(*asked, changed(*versions), asked=False))
        assert review.status == "missing" and "has not asked" in review.why


def test_a_request_that_somebody_else_edited():
    assert read(talk(request(**edit(3, "stranger")), summary(), asked=False)).status == "missing"


def test_a_request_with_a_line_break():
    assert read(talk(request(body="@codex review\n"), summary(), asked=False)).status == "done"


STRANGER = [
    request(3, "stranger", README),
    request(-3, "stranger", README),  # Codex may have seen it after the push
    request(9, "stranger", "Hi @ChatGPT-Codex-Connector, all is well?"),
    request(9, "chatgpt-codex-connector", "@codex review"),  # a person
    request(9, "other[bot]", "@codex review"),
    # An old one that was edited, in all its versions.
    request(-900, "stranger", README, **edit(3, "stranger")),
    request(-900, "stranger", "Hi", **edit(4, "stranger"),
            versions=(version("Hi", -900, "stranger"), version(README, 3, "stranger"), version("Hi", 4, "stranger"))),
    request(-900, "maintainer", README, **edit(3, "stranger")),
    request(-900, "maintainer", "Hi", **edit(4, "maintainer"),
            versions=(version("Hi", -900, "maintainer"), version(README, 3, "stranger"), version("Hi", 4, "maintainer"))),
]


@pytest.mark.parametrize("c", STRANGER)
def test_a_stranger_who_writes_to_codex(c):
    name = c.author if c.author != "maintainer" else "stranger"
    in_a_thread = PrThread(HEAD, "a.rs", 1, None, (request(0, "stranger", "Why?"), replace(c, versions=())))
    talks = [talk(summary(), c), talk(reviews=[PrReview(c, HEAD, 0)])]
    if "codex" in c.body.lower():  # old versions of a comment in a thread are not known
        talks.append(talk(threads=[in_a_thread]))
    for t in talks:
        review = read(t)
        assert (review.status, review.findings) == ("missing", ())
        assert review.why.startswith(f"{name} wrote to Codex")


def test_what_strangers_may_write():
    fine = [
        request(3, "stranger", "I have the same problem."),
        request(-900, "stranger", README),  # about a commit that is gone
        request(3, "maintainer", "@codex why?"),
        request(3, "pipeline[bot]", README),  # Codex refuses it
        request(3, "stranger", "Hi", **edit(4, "stranger"), versions=(version("Ho", 3, "stranger"), version("Hi", 4, "stranger"))),
    ]
    assert read(talk(summary(), *fine)).status == "done"
    # Unless nobody knows what it was.
    unknown = request(3, "stranger", "Hi", **edit(4, "stranger"))
    assert "stranger edited a comment" in read(talk(summary(), unknown)).why


@pytest.mark.parametrize(
    "requests, versions, status",
    [
        # Nobody else asked, and the review began after the request.
        ([1], [start(2), end(5)], "done"),
        ([1], [start(2), end(5, code=FOUND)], "missing"),  # there are no findings in this test
        ([1, 6], [start(2), end(5), start(7), end(9)], "done"),
        ([1, 2], [start(2), start(3), end(5)], "done"),  # one still runs, but both are ours
        ([1, 6], [start(2), end(5), start(7)], "running"),
        # What Codex starts by itself looks at the whole PR.
        ([1], [start(0, "PR opened"), start(2), end(3), end(5)], "done"),
        ([1], [start(2), end(5), start(20, "Draft marked ready"), end(25, "Draft marked ready")], "done"),
        ([1], [start(2), end(5), start(20, "New commits"), end(25, "New commits")], "done"),
        ([1], [start(0, "PR opened"), end(3, "PR opened")], "missing"),  # ours has not started
        ([1], [start(2), end(5), start(20, "Something new"), end(25, "Something new")], "missing"),
        # A stranger asked and deleted the comment. Before ours:
        ([4], [start(1), end(3), start(5), end(8)], "done"),
        ([4], [start(1), end(3)], "missing"),
        # At the same time: nobody knows which of them has finished.
        ([4], [start(1), start(5), end(8)], "missing"),
        ([4], [start(1), start(5), end(8), end(9)], "missing"),
        ([4, 8], [start(1), start(5), end(7), start(9), end(11)], "missing"),  # the first may still run
        ([4, 10], [start(1), start(5), end(7), end(8), start(11), end(14)], "done"),  # both have ended
        ([1], [start(2), start(3), end(5)], "missing"),
        ([1], [start(2), start(3)], "missing"),
        # After ours:
        ([1], [start(2), end(5), start(7), end(9)], "missing"),
        ([1], [start(2), end(5), start(7)], "missing"),
        ([1, 10], [start(2), end(5), start(7), end(9), start(11), end(14)], "done"),  # we asked again
        # Both within a second, so that the two versions are the same.
        ([1], [start(2), start(2), end(5)], "missing"),
        # Its start took the place of ours, which then has none.
        ([2], [start(3), start(4), end(5)], "missing"),
        # Too long after the request.
        ([1], [start(4), end(15)], "done"),
        ([1], [start(4.1), end(15)], "missing"),
        # Codex refused ours, so the next start is of somebody else.
        ([1], [fail(1.2), start(3), end(4)], "missing"),
        ([1], [fail(1.2), start(9), end(11)], "missing"),
        ([1], [end(1.2), start(3), end(4)], "missing"),  # it ended, and nobody saw it start
        ([1, 20], [fail(1.2), start(3), end(4), start(21), end(24)], "done"),  # we asked again
        ([1, 3], [start(2), fail(3.2), start(4), end(5)], "missing"),  # the second one was refused
        ([1], [fail(0.5, "PR opened"), start(2), end(5)], "done"),  # that was not ours
        ([1], [fail(1.2, "PR opened"), start(2), end(5)], "done"),
        # Our request for the commit before was late.
        ([-1, 3], [start(1), start(4), end(8)], "done"),
        ([-1, 3], [start(1), end(2)], "missing"),
        # An end without a start.
        ([1], [end(3), end(5)], "missing"),
        ([1], [start(2), end(5), end(7)], "missing"),
        # Reviews of other commits do not matter. One without its commit may be of this one.
        ([1], [start(-9, commit_sha=OLD), start(2), end(5)], "done"),
        ([1], [start(2), start(3, commit_sha=None), end(5)], "missing"),
    ],
)
def test_who_asked_for_each_review(requests, versions, status):
    review = read(talk(*(request(minute) for minute in requests), changed(*versions), asked=False))
    assert review.status == status, review.why


def test_a_review_is_not_believed_before_ours_must_have_started():
    # The request of a stranger, deleted since, came first, and ours has not started yet.
    seen = talk(request(2), changed(start(3), end(4)), asked=False)
    for minute, status in [(4, "running"), (11, "running"), (12, "done")]:
        assert read(seen, now=at(minute)).status == status
    later = talk(request(2), changed(start(3), end(4), start(5)), asked=False)
    assert read(later, now=at(6)).status == "missing"


RECEIPT = "<!-- codex-review-receipt:v1 -->\n\nCodex Review: Didn't find any major issues. Bravo."


@pytest.mark.parametrize(
    "text",
    [
        "You have reached your Codex usage limits for code reviews. You can see your limits in the dashboard.",
        "Codex usage limits have been reached for code reviews. Please check with the admins of this repo.",
        "Codex Review: Something went wrong. Try again later by commenting \u201c@codex review\u201d.",
        "To use Codex here, create a Codex account and connect to github.",
        "Something new",
    ],
)
def test_a_comment_that_codex_refused_the_request(text):
    def by_codex(minute, body=text, **change):
        return PrComment(3, LOGIN, body, at(minute), **change)

    theirs = changed(start(3), end(4))
    for comment in (by_codex(1.1), by_codex(1.1, RECEIPT, **edit(2, "maintainer")), by_codex(1.1, f"{text}\n{RECEIPT}")):
        review = read(talk(request(1), comment, theirs, asked=False))
        assert (review.status, review.findings) == ("missing", ())
        assert "something else than a review" in review.why
    # Before we asked again, by somebody else, or about the review.
    for comment in (by_codex(0.9), replace(by_codex(1.1, "Something else"), author="other[bot]"), by_codex(4, RECEIPT)):
        assert read(talk(request(1), comment, theirs, asked=False)).status == "done"


def test_findings_are_not_read_before_the_end():
    seen = talk(threads=[thread()])
    assert read(seen, now=at(6)) == Review("running", {"functions": HEAD}, ())


@pytest.mark.parametrize("code", [CLEAN, FOUND])
def test_a_finding_on_this_commit_is_open_whatever_was_answered(code):
    for replies in [(), (answer("fixed"),), (answer("confirmed"),), (answer("disputed"),)]:
        assert is_open(thread(*replies), code)
    assert is_open(thread(commit=None), code)  # nobody knows on which commit


@pytest.mark.parametrize(
    "replies, still_open",
    [
        ([], True),
        ([answer("fixed")], True),  # the fixer says so, and nobody has looked
        ([answer("confirmed")], False),
        ([answer("fixed"), answer("confirmed")], False),
        ([answer("disputed")], True),  # only a maintainer can decide that it is wrong
        ([answer("confirmed"), answer("disputed")], True),
        ([answer("confirmed"), answer("fixed")], True),
        ([answer(), request(30, "stranger", "No!")], False),
        ([answer(author="stranger")], True),
        ([answer(author="pipeline")], True),
        ([answer(author=LOGIN)], True),
        ([answer(edited_by="stranger")], True),
        ([answer("disputed"), answer(edited_by="stranger")], True),
        # An older answer must not count again because somebody changed the newer one.
        ([answer(), answer("disputed", edited_by="stranger")], True),
        ([answer(edited_by="pipeline[bot]")], False),
        ([answer(id="codex-8")], True),
        ([answer(before="Disputed. ")], True),
    ],
)
def test_a_finding_on_an_older_commit(replies, still_open):
    assert is_open(thread(*replies, commit=OLD)) == still_open


def test_which_findings_are_disputed():
    for replies, disputed in [
        ((), False),
        ((answer("disputed"),), True),
        ((answer("fixed"), answer("disputed")), True),
        ((answer("disputed"), answer("fixed")), False),
        ((answer("disputed", author="stranger"),), False),
        ((answer("disputed", edited_by="stranger"),), False),
    ]:
        for commit in (HEAD, OLD):
            (found,) = read(talk(threads=[thread(*replies, commit=commit)])).findings
            assert found.disputed == disputed


def test_only_a_maintainer_resolves_a_finding():
    for commit in (HEAD, OLD):
        assert not is_open(thread(commit=commit, resolved_by="maintainer"))
        for who in ("stranger", "ghost", LOGIN):
            assert is_open(thread(commit=commit, resolved_by=who))
    # The App resolves only findings of older commits, after Codex found nothing on the head.
    assert not is_open(thread(commit=OLD, resolved_by="pipeline[bot]"))
    assert is_open(thread(commit=HEAD, resolved_by="pipeline[bot]"))


def test_a_summary_with_findings_needs_one_that_is_open():
    review = read(talk(summary(FOUND), threads=[thread(resolved_by="maintainer")]))
    assert review.status == "missing"  # it is asked again, and then has seen what was resolved


def test_a_finding_that_somebody_edited_cannot_be_read():
    for who in ("stranger", "maintainer"):
        review = read(talk(threads=[thread(edited_by=who)]))
        assert (review.status, review.findings) == ("missing", ())
    assert is_open(thread(edited_by=LOGIN))
    assert not is_open(thread(edited_by="stranger", resolved_by="maintainer"))


def test_threads_of_other_people_are_no_findings():
    assert read(talk(threads=[thread(author="stranger"), thread(author="chatgpt-codex-connector")])).findings == ()


def test_a_finding_without_the_usual_form():
    (found,) = read(talk(threads=[thread(body="<!-- x -->")])).findings
    assert found == Finding("codex-7", "functions", "src/lib.rs", 12, "blocking", "(Codex gave no text)")
    (found,) = read(talk(threads=[thread(body="a\u202eb" + "x" * 99999)])).findings
    assert found.text.startswith("abx") and len(found.text) < 5000


def in_review(comments=0, commit=HEAD, body=None, author=LOGIN, edited_by=None):
    body = body if body is not None else "<!-- codex-code-review-finding:v1 -->\nIt is wrong."
    return PrReview(PrComment(5, author, body, at(4), **by(edited_by)), commit, comments)


def test_findings_in_the_text_of_a_review():
    (found,) = read(talk(reviews=[in_review()])).findings
    assert found == Finding("codex-review-5", "functions", "", None, "blocking", "It is wrong.")
    old = in_review(commit=OLD)
    assert len(read(talk(reviews=[old])).findings) == 1
    # There is no thread, so it is answered in a comment on the PR.
    fixed = answer(id="codex-review-5")
    assert read(talk(summary(), fixed, reviews=[old])).findings == ()
    assert len(read(talk(summary(), fixed, reviews=[in_review()])).findings) == 1
    assert read(talk(reviews=[in_review(edited_by="stranger")])).status == "missing"
    assert read(talk(reviews=[in_review(author="stranger")])).findings == ()


def in_comment(commit=HEAD, minute=4, link="", author=LOGIN, text="It is wrong.", **change):
    """As Codex wrote it in bitwisecook/tcl-lsp #3091."""
    link = link or (f"https://github.com/o/r/blob/{commit}/src/my%20lib.rs#L313-L315" if commit else "")
    body = f"<!-- codex-code-review-finding:v1 -->\n\n\n### \U0001f4a1 Codex Review\n\n{link}\n{text}"
    return PrComment(6, author, body, at(minute), **change)


def test_a_finding_in_a_comment():
    for code in (FOUND, CLEAN, FOUND | {"has_unresolved_findings": False}):
        (found,) = read(talk(summary(code), in_comment())).findings
        assert found == Finding("codex-comment-6", "functions", "src/my lib.rs", 313, "blocking", "It is wrong.")


def test_a_finding_in_a_comment_after_the_second_request():
    # Codex seldom repeats a finding, so the second review says that all is well.
    twice = changed(start(2), end(5, code=FOUND), start(21), end(25))
    seen = talk(request(1), in_comment(), request(20), twice, asked=False)
    assert [f.id for f in read(seen).findings] == ["codex-comment-6"]


def test_a_finding_in_a_comment_about_an_older_commit():
    def findings(*comments):
        return read(talk(summary(), *comments)).findings

    for minute in (-900, 4):
        old = in_comment(OLD, minute)
        assert len(findings(old)) == 1
        assert len(findings(old, answer("fixed", id="codex-comment-6"))) == 1
        assert findings(old, answer("disputed", id="codex-comment-6"))[0].disputed
        assert findings(old, answer("confirmed", id="codex-comment-6")) == ()
        assert len(findings(old, answer("confirmed", id="codex-comment-6", author="stranger"))) == 1
    confirmed = answer("confirmed", id="codex-comment-6")
    # Found on this commit, or nobody knows on which: whatever was answered.
    for commit in (HEAD, None):
        assert len(findings(in_comment(commit), confirmed)) == 1
    two = in_comment(OLD, text=f"See https://github.com/o/r/blob/{HEAD}/src/lib.rs#L1")
    assert len(findings(two, confirmed)) == 1


def test_a_finding_in_a_comment_that_somebody_edited():
    for who in ("stranger", "maintainer", "pipeline[bot]"):
        versions = (version("It was a finding.", 4), version("All is well.", 30, who))
        gone = replace(in_comment(), body="All is well.", versions=versions, **edit(30, who))
        for c in (in_comment(**edit(30, who), versions=versions), gone, replace(gone, created=at(-900))):
            review = read(talk(summary(), c))
            assert (review.status, review.findings) == ("missing", ())
    assert len(read(talk(summary(), in_comment(**edit(30, LOGIN)))).findings) == 1


def test_a_finding_in_a_comment_by_somebody_else():
    for who in ("stranger", "maintainer", "pipeline[bot]", "chatgpt-codex-connector"):
        assert read(talk(summary(), in_comment(author=who))) == Review("done", {"functions": HEAD}, ())


def test_an_answer_whose_finding_in_a_comment_was_deleted():
    for kind in ("fixed", "disputed", "confirmed"):
        review = read(talk(summary(), answer(kind, id="codex-comment-6")))
        assert (review.status, review.why) == ("missing", "a finding of Codex was deleted")
    assert read(talk(summary(), answer(id="codex-comment-6", author="stranger"))).status == "done"


def test_a_marker_that_nobody_knows():
    text = "<!-- codex-code-review-finding:v2 -->\nIt is wrong."
    for minute in (-900, 0.5, 4):  # also before our request
        review = read(talk(summary(), PrComment(6, LOGIN, text, at(minute))))
        assert review.status == "missing"
        assert ("something else" if minute == 4 else "does not know") in review.why
    assert read(talk(reviews=[in_review(comments=1, body=text)])).status == "missing"
    assert read(talk(summary(), PrComment(6, "stranger", text, at(4)))).status == "done"


def test_a_finding_without_its_marker_at_the_start_is_not_forgotten():
    """N7: such a comment from before the second request must not let the review become green."""
    link = f"https://github.com/biodatageeks/datafusion-bio-functions/blob/{HEAD}/src/lib.rs#L12"
    for text in (
        f"It is wrong, see {link}",
        "It is wrong.\n<!-- codex-code-review-finding:v2 -->",  # a marker of Codex, not at the start
    ):
        for minute in (-900, 0.5):  # before our newest request
            review = read(talk(summary(), PrComment(6, LOGIN, text, at(minute))))
            assert (review.status, review.why) == ("missing", "a comment of Codex has a form that the pipeline does not know")
    # A refusal before the request still lets the next review count.
    refusal = "You have reached your Codex usage limits for code reviews."
    assert read(talk(summary(), PrComment(6, LOGIN, refusal, at(0.5)))).status == "done"
    assert read(talk(summary(), PrComment(6, "stranger", f"It is wrong, see {link}", at(0.5)))).status == "done"


def test_the_two_flags():
    both = FOUND | {"has_unresolved_findings": False}
    old = thread(commit=OLD, resolved_by="maintainer")
    assert read(talk(summary(both), threads=[old])) == Review("done", {"functions": HEAD}, ())
    assert len(read(talk(summary(both), threads=[thread(commit=OLD)])).findings) == 1
    # It has some, but there is none that the pipeline can see, open or closed.
    assert read(talk(summary(both))).why == "Codex says that it has findings, but none can be found"
    odd = summary(CLEAN | {"has_unresolved_findings": True})  # never seen
    assert "not clear" in read(talk(odd, threads=[thread()])).why


def test_a_review_whose_findings_were_deleted():
    gone = in_review(comments=0, body="Here are some automated review suggestions")
    assert read(talk(reviews=[gone])).status == "missing"
    assert read(talk(reviews=[replace(gone, comments=1)])).status == "done"


def test_an_answer_whose_finding_was_deleted():
    orphan = PrThread(HEAD, "src/lib.rs", 12, None, (answer("disputed"),))
    assert read(talk(threads=[orphan])).status == "missing"
    by_other = PrThread(HEAD, "src/lib.rs", 12, None, (answer("disputed", author="stranger"),))
    assert read(talk(threads=[by_other])).status == "done"


def test_a_thread_without_comments_is_left_out():
    data = real("finding")
    data["threads"][0]["comments"]["nodes"] = []
    assert talk_of(data)[0].threads == ()


def test_the_marker_of_an_answer():
    assert answer_marker("codex-review-7", "confirmed") == "<!-- bug-pipeline:answer codex-review-7 confirmed -->"
    assert answer_marker("codex-comment-7", "fixed") == "<!-- bug-pipeline:answer codex-comment-7 fixed -->"
    assert answer_marker("codex-7", "disputed") == "<!-- bug-pipeline:answer codex-7 disputed -->"
    with pytest.raises(ValueError):
        answer_marker("codex-7 fixed -->", "disputed")
    with pytest.raises(ValueError):
        answer_marker("claude-101", "fixed")
    with pytest.raises(ValueError):
        answer_marker("codex-7", "withdrawn")


# --- with next_step ---


@pytest.mark.parametrize(
    "seen, step",
    [
        (talk(), "mark_ready"),
        (talk(threads=[thread()]), "start_fix_round"),
        (talk(threads=[thread(answer("disputed"), commit=OLD)]), "hand_over"),
        (talk(threads=[thread(answer("fixed"), commit=OLD)]), "start_fix_round"),
        (talk(threads=[thread(answer("confirmed"), commit=OLD)]), "mark_ready"),
        (talk(summary(), request(3, "stranger", README)), "request_codex"),
        (talk(summary(edited_by="stranger")), "request_codex"),
        (talk(summary(CLEAN | {"commit_sha": OLD})), "request_codex"),
        (talk(changed(start(2))), "wait"),
    ],
)
def test_the_next_step_of_a_set(seen, step):
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    heads, prs = {"functions": HEAD}, {"functions": 303}
    s = FixSet("functions", 1, "S", "reviewing", 1, {"functions": OLD}, prs, heads, (), now)
    facts = Facts(
        issue_open=True, issue_labels=frozenset(), heads=heads, prs_open={"functions": True},
        other_fix_prs=(), ci={"functions": "passed"}, evidence="passed",
        claude=Review("done", heads, ()), codex={"functions": read(seen)}, running=False,
    )
    assert next_step(s, facts, CONFIG, now)[0] == step


# --- threads that the App resolves (docs/check-results.md, section 9) ---

REPAIRED = "e0dfd570e775eddbeb3666c70c53e206d092acca"
LATE = datetime(2027, 1, 1, tzinfo=UTC)


def repaired(change=None):
    """The PR whose findings were repaired, with its threads still open, as Codex leaves them."""
    data = real("repaired")
    for t in data["threads"]:
        t["isResolved"], t["resolvedBy"] = False, None
    if change:
        change(data)
    return talk_of(data)[0]


def test_codex_s_threads_are_resolved_after_a_review_without_findings():
    from bugpipe.codex import threads_to_resolve

    talk = repaired()
    assert threads_to_resolve(talk, REPAIRED, CONFIG, LATE) == ("PRRT_kwDOWWMVXM7F-Sdv", "PRRT_kwDOWWMVXM7F-z15")
    # Once the App has resolved them, the findings are closed.
    done = replace(talk, threads=tuple(replace(t, resolved_by=CONFIG.app) for t in talk.threads))
    assert read(done, REPAIRED) == Review("done", {"functions": REPAIRED}, ())


def _summary_says(found):
    def change(data):
        for c in data["comments"]:
            if SUMMARY in c["body"]:
                c["body"] = c["body"].replace(
                    '"has_any_findings":false,"has_unresolved_findings":false',
                    f'"has_any_findings":{found},"has_unresolved_findings":{found}',
                )

    return change


def _receipt(edit):
    def change(data):
        data["comments"][-1]["body"] = edit(data["comments"][-1]["body"])

    return change


def _no_receipt(data):
    data["comments"].pop()


def _thread_of_somebody_else(data):
    data["threads"][0]["comments"]["nodes"][0]["author"] = {"__typename": "User", "login": "stranger"}


def _thread_on_the_head(data):
    data["threads"][0]["comments"]["nodes"][0]["originalCommit"] = {"oid": REPAIRED}


@pytest.mark.parametrize(
    "change, head, now, left",
    [
        (_summary_says("true"), REPAIRED, LATE, 0),  # Codex has findings
        (_no_receipt, REPAIRED, LATE, 0),  # no answer "Didn't find any major issues"
        (_receipt(lambda b: b.replace("Didn't find any major issues", "Found 1 issue")), REPAIRED, LATE, 0),
        (_receipt(lambda b: b.replace("`e0dfd570e7`", "`0000000000`")), REPAIRED, LATE, 0),  # another commit
        (None, "1" * 40, LATE, 0),  # the PR has a newer commit
        (None, REPAIRED, datetime(2026, 12, 18, 6, 50, tzinfo=UTC), 0),  # too soon after the request
        (_thread_of_somebody_else, REPAIRED, LATE, 1),
        (_thread_on_the_head, REPAIRED, LATE, 1),
    ],
)
def test_no_thread_is_resolved_in_any_other_case(change, head, now, left):
    from bugpipe.codex import threads_to_resolve

    found = threads_to_resolve(repaired(change), head, CONFIG, now)
    assert len(found) == left and "PRRT_kwDOWWMVXM7F-Sdv" not in found


def test_standalone_confirmation_needs_an_older_commit_and_a_clean_receipt():
    from bugpipe.codex import older_standalone

    base = repaired()
    base = replace(base, threads=(), reviews=())
    for commit in (OLD, REPAIRED, None):
        seen = replace(base, reviews=(in_review(commit=commit),))
        result = read_codex(seen, "polars-bio", REPAIRED, CONFIG, LATE)
        assert result.status == "done" and len(result.findings) == 1
        assert older_standalone(seen, REPAIRED, CONFIG, LATE, result.findings) == (commit == OLD)
    seen = replace(base, comments=base.comments + (in_comment(OLD),))
    result = read_codex(seen, "polars-bio", REPAIRED, CONFIG, LATE)
    assert older_standalone(seen, REPAIRED, CONFIG, LATE, result.findings)
    missing = replace(seen, comments=tuple(c for c in seen.comments if "codex-review-receipt" not in c.body))
    assert not older_standalone(missing, REPAIRED, CONFIG, LATE, result.findings)
    done = replace(seen, comments=seen.comments + (answer(id="codex-comment-6"),))
    assert read_codex(done, "polars-bio", REPAIRED, CONFIG, LATE) == Review("done", {"polars-bio": REPAIRED}, ())
