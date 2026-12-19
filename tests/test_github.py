import base64
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bugpipe.config import load_config
from bugpipe.github import (
    Comment,
    GhError,
    GitHub,
    Issue,
    OpenIssue,
    QueueRemoval,
    WorkflowRun,
    WrongLogin,
    _call,
    download_artifact,
    enable_workflow,
    find_alert,
    open_alert,
    run_gh,
    run_gh_as,
    start_triage,
)
from fake_gh import (
    NO_CONTENT,
    NO_NETWORK,
    FakeGh,
    comment_page,
    failure,
    gateway_error,
    http_error,
    issue_node,
    pages,
)

CONFIG = load_config(Path("config/pipeline.toml"))
FORMATS = "repos/biodatageeks/datafusion-bio-formats"
ISSUE = f"{FORMATS}/issues/299"
COMMENTS = f"{ISSUE}/comments?per_page=100"
BOT = "bug-pipeline[bot]"
MARKER = "<!-- bug-pipeline:triage -->"
BODY = f"{MARKER}\n\nthe verdict"


def github(answers, login=BOT):
    gh = FakeGh(answers)
    return GitHub(CONFIG, login, runner=gh), gh


def issue_json(**change):
    data = {
        "number": 299,
        "repository_url": f"https://api.github.com/{FORMATS}",
        "title": "Crash",
        "state": "open",
        "locked": False,
        "user": {"login": "alice", "type": "User"},
        "body": "it crashes",
        "labels": [{"id": 1, "name": "bug"}, {"id": 2, "name": "needs-info"}],
    }
    return data | change


def comment_json(id, login, body):
    return {"id": id, "user": {"login": login}, "body": body}


# --- reading an issue ---


def test_issue():
    hub, gh = github({("GET", ISSUE): issue_json()})
    assert hub.issue("formats", 299) == Issue(
        number=299,
        title="Crash",
        author="alice",
        body="it crashes",
        labels=frozenset({"bug", "needs-info"}),
        is_open=True,
        is_pull_request=False,
        is_moved=False,
    )
    assert gh.writes == []


def test_a_locked_issue():
    hub, _ = github({("GET", ISSUE): issue_json(locked=True)})
    assert hub.issue("formats", 299).is_locked
    node = issue_node(299, "alice", "2026-12-01T10:00:00Z", locked=True)
    hub, gh = github({("POST", "graphql"): {"data": {"repository": {"issue": node}}}})
    assert hub.open_issue("formats", 299).is_locked
    assert "\n  locked\n" in " ".join(gh.calls[0][2])


@pytest.mark.parametrize(
    "change,moved",
    [
        ({"repository_url": "https://api.github.com/repos/astral-sh/ty", "number": 5298}, True),
        ({"repository_url": "https://api.github.com/repos/astral-sh/ty"}, True),
        ({"repository_url": f"https://api.github.com/{FORMATS}-old"}, True),
        ({"number": 5298}, True),
        ({"repository_url": f"https://api.github.com/{FORMATS}".upper()}, False),
    ],
)
def test_issue_that_was_transferred(change, moved):
    # GitHub redirects the read to the new place, and `gh` follows.
    hub, _ = github({("GET", ISSUE): issue_json(**change)})
    assert hub.issue("formats", 299).is_moved is moved


def test_issue_without_a_body():
    hub, _ = github({("GET", ISSUE): issue_json(body=None)})
    assert hub.issue("formats", 299).body == ""


def test_issue_of_a_deleted_account():
    hub, _ = github({("GET", ISSUE): issue_json(user=None)})
    assert hub.issue("formats", 299).author == "ghost"


def test_closed_pull_request():
    data = issue_json(state="closed", pull_request={"url": "x"})
    hub, _ = github({("GET", ISSUE): data})
    issue = hub.issue("formats", 299)
    assert not issue.is_open and issue.is_pull_request


@pytest.mark.parametrize(
    "call",
    [
        lambda hub, repo: hub.issue(repo, 1),
        lambda hub, repo: hub.comments(repo, 1),
        lambda hub, repo: hub.open_fix_prs(repo, 1),
        lambda hub, repo: hub.set_labels(repo, 1, {"confirmed"}, set()),
        lambda hub, repo: hub.post_comment(repo, 1, MARKER, BODY),
        lambda hub, repo: hub.edit_comment(repo, 1, MARKER, BODY),
    ],
)
@pytest.mark.parametrize("repo", ["nope", "biodatageeks/polars-bio", ""])
def test_unknown_repo(call, repo):
    hub, gh = github({})
    with pytest.raises(ValueError, match="unknown repo"):
        call(hub, repo)
    assert gh.calls == []


# --- comments ---


def test_comments_of_every_page():
    hub, _ = github(
        {
            ("GET", COMMENTS): pages(
                [comment_json(1, "alice", "one"), comment_json(2, "bob", None)],
                [{"id": 3, "user": None, "body": "three"}],
            )
        }
    )
    assert hub.comments("formats", 299) == [
        Comment(1, "alice", "one"),
        Comment(2, "bob", ""),
        Comment(3, "ghost", "three"),
    ]


def posting(login=BOT):
    answers = {
        ("POST", f"{ISSUE}/comments"): comment_json(100, BOT, BODY),
        ("PATCH", f"{FORMATS}/issues/comments/9"): comment_json(9, BOT, BODY),
    }
    return github(answers, login)


def test_post_comment():
    hub, gh = posting()
    url = hub.post_comment("formats", 299, MARKER, BODY)
    assert gh.writes == [("POST", f"{ISSUE}/comments", {"body": BODY})]
    repo = FORMATS.removeprefix("repos/")
    assert url == f"https://github.com/{repo}/issues/299#issuecomment-100"
    assert hub.comment_url("formats", 299, 100) == url


def test_edit_comment():
    hub, gh = posting()
    hub.edit_comment("formats", 9, MARKER, BODY)
    assert gh.writes == [("PATCH", f"{FORMATS}/issues/comments/9", {"body": BODY})]


def write_both(hub, marker=MARKER, body=BODY):
    for write in (hub.post_comment, hub.edit_comment):
        yield lambda write=write: write("formats", 9, marker, body)


def test_comment_text_is_never_on_the_command_line():
    hub, gh = posting()
    hub.post_comment("formats", 299, MARKER, BODY)
    hub.edit_comment("formats", 9, MARKER, BODY)
    assert not any("the verdict" in a for _, _, args, _ in gh.calls for a in args)


def test_posting_as_another_account_is_an_error():
    hub, _ = posting(login="bug-pipeline")
    with pytest.raises(WrongLogin, match=r"bug-pipeline\[bot\]"):
        hub.post_comment("formats", 299, MARKER, BODY)


@pytest.mark.parametrize("login", [None, ""])
def test_posting_needs_the_login(login):
    hub, gh = github({}, login=login)
    for write in write_both(hub):
        with pytest.raises(ValueError, match="login"):
            write()
    assert gh.calls == []


@pytest.mark.parametrize("marker,body", [(MARKER, "no marker"), ("", "text")])
def test_a_comment_that_could_not_be_found_again_is_refused(marker, body):
    hub, gh = github({})
    for write in write_both(hub, marker, body):
        with pytest.raises(ValueError, match="marker"):
            write()
    assert gh.calls == []


@pytest.mark.parametrize(
    "login, body, own",
    [
        (BOT, BODY, True),
        ("mallory", BODY, False),
        ("bug-pipeline", BODY, False),
        (BOT, f"> {MARKER}\nquoted", False),
        (BOT, "another comment", False),
    ],
)
def test_is_own(login, body, own):
    assert github({})[0].is_own(Comment(1, login, body), MARKER) is own


# --- pull requests that fix the issue ---


def pr(number, state="OPEN", kind="User", repo="biodatageeks/datafusion-bio-formats"):
    author = {"__typename": kind, "login": "someone"} if kind else None
    return {
        "number": number,
        "state": state,
        "author": author,
        "repository": {"nameWithOwner": repo},
    }


def linked(*nodes):
    refs = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": list(nodes)}
    return {"data": {"repository": {"issue": {"closedByPullRequestsReferences": refs}}}}


def test_open_fix_prs():
    hub, gh = github(
        {
            ("POST", "graphql"): pages(
                linked(
                    pr(301),
                    pr(302, state="MERGED"),
                    pr(303, state="CLOSED"),
                    pr(304, kind="Bot"),
                    pr(305, kind=None),
                ),
                linked(pr(306, repo="biodatageeks/polars-bio"), None, pr(307)),
            )
        }
    )
    assert hub.open_fix_prs("formats", 299) == [301, 307]
    args = gh.calls[0][2]
    assert "owner=biodatageeks" in args and "name=datafusion-bio-formats" in args
    assert args[args.index("number=299") - 1] == "-F"


def test_no_fix_prs():
    hub, _ = github({("POST", "graphql"): pages(linked())})
    assert hub.open_fix_prs("formats", 299) == []


def issue_page(*nodes):
    return {"data": {"repository": {"issues": {"nodes": list(nodes)}}}}


def test_open_issues():
    created, moved = "2026-12-01T10:00:00Z", "2026-12-16T11:30:00Z"
    hub, gh = github(
        {
            ("POST", "graphql"): pages(
                issue_page(issue_node(1, "alice", created, ["bug"], title="A title"), issue_node(2, None, created)),
                issue_page(issue_node(3, "bob", created, transferred=moved)),
                issue_page(issue_node(4, "renovate", created, kind="Bot")),
            )
        }
    )
    first = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert hub.open_issues("formats") == [
        OpenIssue("formats", 1, "alice", first, frozenset({"bug"}), title="A title"),
        OpenIssue("formats", 2, "ghost", first, frozenset()),
        OpenIssue("formats", 3, "bob", datetime(2026, 12, 16, 11, 30, tzinfo=UTC), frozenset()),
        # So that a person with the same name is somebody else.
        OpenIssue("formats", 4, "renovate[bot]", first, frozenset()),
    ]
    args = gh.calls[0][2]
    assert "owner=biodatageeks" in args and "name=datafusion-bio-formats" in args


def test_open_issue():
    node = issue_node(299, "copilot-swe-agent", "2026-12-01T10:00:00Z", ["bug"], kind="Bot")
    hub, gh = github({("POST", "graphql"): {"data": {"repository": {"issue": node}}}})
    created = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    # The REST API calls this bot "Copilot", so names come from one API only.
    assert hub.open_issue("formats", 299) == OpenIssue(
        "formats", 299, "copilot-swe-agent[bot]", created, frozenset({"bug"})
    )
    args = gh.calls[0][2]
    assert "name=datafusion-bio-formats" in args and args[args.index("number=299") - 1] == "-F"


def test_who_set_a_label_last():
    node = issue_node(
        299, "alice", "2026-12-01T10:00:00Z", ["confirmed", "size:S", "bug"],
        labelled=[
            ("size:S", "biodatageeks-bug-pipeline", "Bot"),
            ("confirmed", "mallory", "User"),
            ("confirmed", "biodatageeks-bug-pipeline", "Bot"),
            ("size:S", "biodatageeks-bug-pipeline", "User"),
            ("bug", None, None),
        ],
    )
    hub, gh = github({("POST", "graphql"): pages(issue_page(node))})
    [issue] = hub.open_issues("formats")
    assert issue.labelled_by == {
        "confirmed": CONFIG.app,
        "size:S": "biodatageeks-bug-pipeline",  # a person with the name of the App
        "bug": "ghost",
    }
    assert issue.removed_by == {}
    assert len(gh.calls) == 1


def label_events(*labelled, labels=(), **kw):
    node = issue_node(299, "alice", "2026-12-01T10:00:00Z", labels, labelled=labelled, **kw)
    hub, gh = github({("POST", "graphql"): {"data": {"repository": {"issue": node}}}})
    found = hub.open_issue("formats", 299)
    assert "itemTypes: [LABELED_EVENT, UNLABELED_EVENT]" in " ".join(gh.calls[0][2])
    return found


def test_who_removed_a_label():
    found = label_events(
        ("needs-human", "biodatageeks-bug-pipeline", "Bot"),
        ("-needs-human", "biodatageeks-bug-pipeline", "Bot"),
        ("-needs-human", "mallory", "User"),
        ("-pipeline:skip", None, None),
        ("-confirmed", "mallory", "User"),
        ("confirmed", "mwiewior", "User"),
        labels=["confirmed"],
    )
    assert found.removed_by == {"needs-human": "mallory", "pipeline:skip": "ghost"}
    assert found.labelled_by["confirmed"] == "mwiewior"


def test_a_removal_that_is_too_old_to_be_seen_is_by_nobody_known():
    # Otherwise, 100 new events would hide who removed the label.
    skip = ("-pipeline:skip", "mwiewior", "User")
    found = label_events(skip, labels=["needs-human"], older_events=True)
    assert found.removed_by == {"pipeline:skip": "mwiewior", "fixed-on-master": "ghost"}


def test_an_open_issue_knows_the_fix_prs_by_people():
    prs = [pr(301), pr(302, state="MERGED"), pr(303, kind="Bot"), None, pr(304, repo="me/test")]
    node = issue_node(299, "alice", "2026-12-01T10:00:00Z", fix_prs=prs)
    hub, _ = github({("POST", "graphql"): {"data": {"repository": {"issue": node}}}})
    assert hub.open_issue("formats", 299).fix_prs == (301,)


def test_last_reply():
    first = [("alice", "2026-12-16T10:00:00Z"), (None, "2026-12-17T11:00:00Z")]
    answer = pages(
        comment_page(*first, ("alice", "2026-12-17T09:00:00Z")),
        comment_page(("bob", "2026-12-17T10:00:00Z")),
        comment_page(("copilot-swe-agent", "2026-12-17T08:00:00Z"), kind="Bot"),
    )
    hub, _ = github({("POST", "graphql"): answer}, login=None)

    def reported_by(author):
        return OpenIssue("formats", 299, author, datetime.now(UTC), frozenset())

    assert hub.last_reply(reported_by("alice")) == datetime(2026, 12, 17, 9, tzinfo=UTC)
    bot = hub.last_reply(reported_by("copilot-swe-agent[bot]"))
    assert bot == datetime(2026, 12, 17, 8, tzinfo=UTC)
    assert hub.last_reply(reported_by("carol")) is None


def test_had_label():
    events = [
        {"createdAt": "2026-12-16T10:00:00Z", "label": {"name": "needs-human"}},
        {"createdAt": "2026-12-17T10:00:00Z", "label": {"name": "bug"}},
    ]
    answer = {"data": {"repository": {"issue": {"timelineItems": {"nodes": events}}}}}
    hub, gh = github({("POST", "graphql"): answer}, login=None)

    def since(day):
        return hub.had_label("formats", 299, "needs-human", datetime(2026, 12, day, tzinfo=UTC))

    assert since(16) and not since(17)
    assert "itemTypes: [LABELED_EVENT, UNLABELED_EVENT]" in " ".join(gh.calls[0][2])
    assert "name=datafusion-bio-formats" in gh.calls[0][2] and "number=299" in gh.calls[0][2]


DISPATCH = "repos/biodatageeks/bug-pipeline/actions/workflows/triage.yml/dispatches"


def test_start_triage():
    # GitHub answers without any text.
    gh = FakeGh({("POST", DISPATCH): NO_CONTENT})
    start_triage(gh, "formats", 299)
    inputs = {"repo": "formats", "number": "299", "dry_run": "false"}
    assert gh.writes == [("POST", DISPATCH, {"ref": "main", "inputs": inputs})]


def test_start_triage_that_is_refused():
    gh = FakeGh({("POST", DISPATCH): http_error(403, "Resource not accessible by integration")})
    with pytest.raises(GhError, match="HTTP 403"):
        start_triage(gh, "formats", 299)


def test_enable_workflow():
    path = "repos/biodatageeks/bug-pipeline/actions/workflows/scan.yml/enable"
    gh = FakeGh({("PUT", path): NO_CONTENT})
    enable_workflow(gh, "scan.yml")
    assert gh.writes == [("PUT", path, None)]


ALERTS = "repos/biodatageeks/bug-pipeline/issues"
ALERT = "<!-- x -->\n\nlook here"


def alerts(*issues):
    return FakeGh(
        {("GET", f"{ALERTS}?state=open&per_page=100"): pages([], list(issues)), ("POST", ALERTS): {}}
    )


def test_open_alert():
    gh = alerts()
    assert open_alert(gh, "<!-- x -->", "Stuck", ALERT) is True
    assert gh.writes == [("POST", ALERTS, {"title": "Stuck", "body": ALERT})]


def test_open_alert_not_twice():
    mine = {"user": {"login": "github-actions[bot]"}, "title": "renamed", "body": ALERT}
    gh = alerts(mine | {"number": 3})
    assert find_alert(gh, "<!-- x -->") == 3
    assert open_alert(gh, "<!-- x -->", "Stuck", ALERT) is False
    assert gh.writes == []


def test_an_issue_of_a_stranger_does_not_hide_the_alert():
    gh = alerts(
        {"user": {"login": "mallory"}, "title": "Stuck", "body": ALERT},
        {"user": None, "title": "Stuck", "body": None},
        {"user": {"login": "github-actions[bot]"}, "title": "Stuck", "body": None},
    )
    assert find_alert(gh, "<!-- x -->") is None
    assert open_alert(gh, "<!-- x -->", "Stuck", ALERT) is True


def test_an_empty_answer_to_a_read_is_still_an_error():
    hub, _ = github({("GET", ISSUE): NO_CONTENT})
    with pytest.raises(GhError, match="299"):
        hub.issue("formats", 299)


def test_fix_prs_of_something_that_is_not_an_issue():
    hub, _ = github(
        {("POST", "graphql"): failure(1, "gh: Could not resolve to an Issue\n")}
    )
    with pytest.raises(GhError, match="graphql"):
        hub.open_fix_prs("formats", 299)


# --- labels ---


def test_set_labels():
    hub, gh = github(
        {
            ("POST", f"{ISSUE}/labels"): [],
            ("DELETE", f"{ISSUE}/labels/needs-info"): [],
            ("DELETE", f"{ISSUE}/labels/size%3AS"): [],
        }
    )
    hub.set_labels("formats", 299, {"size:M", "confirmed"}, {"size:S", "needs-info"})
    assert gh.writes == [
        ("POST", f"{ISSUE}/labels", {"labels": ["confirmed", "size:M"]}),
        ("DELETE", f"{ISSUE}/labels/needs-info", None),
        ("DELETE", f"{ISSUE}/labels/size%3AS", None),
    ]


def test_no_label_changes():
    hub, gh = github({})
    hub.set_labels("formats", 299, set(), set())
    assert gh.calls == []


@pytest.mark.parametrize("label", ["pipeline:skip", "bug", "size:XS", "Confirmed", ""])
@pytest.mark.parametrize("side", ["add", "remove"])
def test_other_labels_are_refused(label, side):
    hub, gh = github({})
    change = {"add": {"confirmed"}, "remove": {"needs-info"}}
    change[side] = change[side] | {label}
    with pytest.raises(ValueError, match="label"):
        hub.set_labels("formats", 299, **change)
    assert gh.calls == []


def test_a_label_cannot_be_added_and_removed():
    hub, gh = github({})
    with pytest.raises(ValueError, match="label"):
        hub.set_labels("formats", 299, {"confirmed"}, {"confirmed"})
    assert gh.calls == []


def test_removing_a_missing_label_is_fine():
    hub, _ = github(
        {
            ("DELETE", f"{ISSUE}/labels/confirmed"): http_error(404, "Label does not exist"),
            ("GET", ISSUE): issue_json(),
        }
    )
    hub.set_labels("formats", 299, set(), {"confirmed"})


def test_a_404_for_a_label_that_is_there_is_an_error():
    hub, _ = github(
        {
            ("DELETE", f"{ISSUE}/labels/needs-info"): http_error(404, "Not Found"),
            ("GET", ISSUE): issue_json(),
        }
    )
    with pytest.raises(GhError):
        hub.set_labels("formats", 299, set(), {"needs-info"})


def test_other_errors_while_removing_are_raised():
    hub, _ = github(
        {("DELETE", f"{ISSUE}/labels/confirmed"): http_error(403, "Forbidden")}
    )
    with pytest.raises(GhError):
        hub.set_labels("formats", 299, set(), {"confirmed"})


# --- errors and the real runner ---


def test_errors_hold_nothing_of_the_request_or_the_answer():
    secret = "ghs_secret"
    answers = {
        ("GET", COMMENTS): pages([]),
        ("POST", f"{ISSUE}/comments"): failure(4, f"gh: {secret} the verdict (HTTP 401)"),
    }
    hub, _ = github(answers)
    with pytest.raises(GhError) as e:
        hub.post_comment("formats", 299, MARKER, BODY)
    assert str(e.value) == f"gh api failed with exit code 4 (HTTP 401): POST {ISSUE}/comments"
    assert e.value.status == 401
    assert secret not in repr(e.value) and "the verdict" not in repr(e.value)


class InTurn(FakeGh):
    """Gives the same request another answer each time."""

    def answer(self, method, path, payload):
        return self.answers[method, path].pop(0)


def in_turn(method, path, *answers):
    gh = InTurn({(method, path): list(answers)})
    return GitHub(CONFIG, BOT, runner=gh), gh


LABELS = f"{ISSUE}/labels"
PASSING = [
    http_error(502, "Bad Gateway"),
    gateway_error(502),
    gateway_error(500),
    NO_NETWORK,
    failure(1, "error connecting to api.github.com\ncheck your internet connection\n"),
    failure(1, "unexpected end of JSON input\n"),
]


@pytest.mark.parametrize("failed", PASSING)
def test_a_failure_that_passes(failed, pauses):
    hub, gh = in_turn("POST", LABELS, failed, failed, failed, [])
    hub.set_labels("formats", 299, {"confirmed"}, set())
    assert gh.writes == [("POST", LABELS, {"labels": ["confirmed"]})] * 4
    assert len(pauses) == 3 and pauses == sorted(pauses) and pauses[0] >= 1
    assert sum(pauses) < 60


def test_pauses_are_random(pauses):
    for _ in range(2):
        in_turn("GET", ISSUE, NO_NETWORK, issue_json())[0].issue("formats", 299)
    assert len(set(pauses)) == 2


@pytest.mark.parametrize(
    "failed, why",
    [
        (http_error(502, "secret"), "HTTP 502"),
        (gateway_error(503), "HTTP 503"),
        (NO_NETWORK, "no HTTP status, probably a network error"),
    ],
)
def test_a_failure_that_stays(failed, why, pauses):
    hub, gh = in_turn("POST", LABELS, *[failed] * 9)
    with pytest.raises(GhError) as e:
        hub.set_labels("formats", 299, {"confirmed"}, set())
    assert str(e.value) == f"gh api failed with exit code 1 ({why}): POST {LABELS} (4 attempts)"
    assert len(gh.calls) == 4 and len(pauses) == 3


@pytest.mark.parametrize(
    "refused, status",
    [
        (http_error(403, "API rate limit exceeded"), 403),
        (gateway_error(403), 403),
        (http_error(404, "Not Found"), 404),
        (http_error(409, "Conflict"), 409),
        (http_error(422, "Validation Failed"), 422),
        (http_error(429, "Too many requests, not HTTP 502"), 429),
        (failure(1, "gh: Could not resolve to an Issue\n"), None),
        (failure(4, "To use GitHub CLI in a workflow, set GH_TOKEN\n"), None),
    ],
)
def test_an_answer_that_will_not_change(refused, status, pauses):
    hub, gh = in_turn("POST", LABELS, *[refused] * 9)
    with pytest.raises(GhError) as e:
        hub.set_labels("formats", 299, {"confirmed"}, set())
    assert e.value.status == status and "network" not in str(e.value)
    assert len(gh.calls) == 1 and pauses == []


@pytest.mark.parametrize("failed", PASSING)
@pytest.mark.parametrize(
    "path, call",
    [
        (f"{ISSUE}/comments", lambda gh: GitHub(CONFIG, BOT, gh).post_comment("formats", 299, MARKER, BODY)),
        (DISPATCH, lambda gh: start_triage(gh, "formats", 299)),
    ],
)
def test_what_would_be_there_twice_is_sent_once(path, call, failed, pauses):
    _, gh = in_turn("POST", path, *[failed] * 9)
    with pytest.raises(GhError, match=f"POST {path}$"):
        call(gh)
    assert len(gh.calls) == 1 and pauses == []


@pytest.mark.parametrize(
    "args, tries",
    [
        (["api", "graphql", "--paginate", "-f", "query=\nquery($n: Int!) { x }"], 4),
        (["run", "download", "5", "--name", "read"], 4),
        (["api", "--method", "GET", "x"], 4),
        (["api", "--method", "post", "x"], 1),
        (["api", "-X", "POST", "x"], 1),
        (["api", "x", "--method", "POST"], 1),
        (["api", "x", "-f", "body=query"], 1),
        (["api", "x"], 1),
        (["api", "graphql", "-f", "query=mutation { x }"], 1),
        (["api", "graphql", "-f", "query=query A { x } mutation B { x }"], 1),
        (["api", "graphql", "-F", "query=@file"], 1),
        (["api", "graphql", "--input", "-"], 1),
        (["workflow", "run", "triage.yml"], 1),
    ],
)
def test_only_known_reads_are_repeated_without_a_method(args, tries):
    calls = []

    def gh(args, stdin=None):
        calls.append(args)
        return NO_NETWORK

    with pytest.raises(GhError):
        _call(gh, "x", args)
    assert len(calls) == tries


def test_reads_and_edits_are_repeated():
    hub, gh = in_turn("GET", COMMENTS, gateway_error(502), pages([]))
    assert hub.comments("formats", 299) == [] and len(gh.calls) == 2
    page = {"data": {"repository": {"issues": {"nodes": []}}}}
    hub, gh = in_turn("POST", "graphql", NO_NETWORK, pages(page))
    assert hub.open_issues("formats") == [] and len(gh.calls) == 2
    path = f"{FORMATS}/issues/comments/5"
    hub, gh = in_turn("PATCH", path, gateway_error(502), {})
    hub.edit_comment("formats", 5, MARKER, BODY)
    assert gh.writes == [("PATCH", path, {"body": BODY})] * 2


@pytest.mark.parametrize("status", [410, 502])
def test_the_status_of_a_failed_download(status, tmp_path):
    # `gh run download` has other messages than `gh api`.
    calls = []

    def gh(args, stdin=None):
        calls.append(args)
        return failure(1, f"error downloading read: HTTP {status}: x (https://api.github.com/x)\n")

    with pytest.raises(GhError) as e:
        download_artifact(gh, 5, "read", tmp_path)
    assert e.value.status == status and len(calls) == (4 if status == 502 else 1)


def test_an_answer_that_is_not_json_is_a_gh_error():
    hub, _ = github({("GET", ISSUE): failure(0, "", stdout="<html>")})
    with pytest.raises(GhError, match="299"):
        hub.issue("formats", 299)


def test_run_gh_uses_a_list_and_stdin(monkeypatch):
    seen = {}

    def run(args, **kw):
        seen.update(kw, args=args)
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", run)
    run_gh(["api", "x; rm -rf /"], json.dumps({"body": "$(id)"}))
    assert seen["args"] == ["gh", "api", "x; rm -rf /"]
    assert seen["input"] == '{"body": "$(id)"}'
    assert not seen.get("shell")


def test_check_runs_have_the_job_id_and_the_log_is_text():
    path = f"{FORMATS}/commits/abc/check-runs?per_page=100"
    run = {"id": 99, "name": "build-test", "status": "completed", "conclusion": "failure",
           "started_at": "2026-12-18T18:00:00Z", "app": {"slug": "github-actions"},
           "check_suite": {"id": 1234}}  # fmt: skip
    log = f"{FORMATS}/actions/jobs/99/logs"
    hub, gh = github({
        ("GET", path): pages({"check_runs": [run]}),
        ("GET", log): subprocess.CompletedProcess(["gh"], 0, "2026-12-18T18:00:00Z error: x\n", ""),
    })  # fmt: skip
    (c,) = hub.check_runs("formats", "abc")
    assert (c.id, c.suite) == (99, 1234)
    assert hub.job_log("formats", c.id) == "2026-12-18T18:00:00Z error: x\n"
    (args,) = [a for m, p, a, _ in gh.calls if p == log]
    assert args == ["api", "--method", "GET", "--allow-escape-sequences", log]


def test_tag_commit_follows_annotated_tags():
    git = "repos/biodatageeks/datafusion-bio-formats/git"
    hub, _ = github({
        ("GET", f"{git}/ref/tags/v1.17.1"): {"object": {"type": "tag", "sha": "a" * 40}},
        ("GET", f"{git}/tags/{'a' * 40}"): {"object": {"type": "commit", "sha": "b" * 40}},
        ("GET", f"{git}/ref/tags/v1.17.0"): {"object": {"type": "commit", "sha": "c" * 40}},
        ("GET", f"{git}/ref/tags/v0"): {"object": {"type": "tree", "sha": "d" * 40}},
        ("GET", f"{git}/ref/tags/loop"): {"object": {"type": "tag", "sha": "e" * 40}},
        ("GET", f"{git}/tags/{'e' * 40}"): {"object": {"type": "tag", "sha": "e" * 40}},
    })  # fmt: skip
    assert hub.tag_commit("formats", "v1.17.1") == "b" * 40
    assert hub.tag_commit("formats", "v1.17.0") == "c" * 40
    for bad in ("v0", "loop"):
        with pytest.raises(GhError):
            hub.tag_commit("formats", bad)


def test_the_log_is_read_with_its_own_token(monkeypatch):
    seen = []

    def run(args, **kw):
        seen.append((args, kw))
        return subprocess.CompletedProcess(args, 0, "log", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("GH_TOKEN", "the-workflow")
    hub = GitHub(CONFIG, runner=run_gh, log_runner=run_gh_as("logs-only"))
    assert hub.job_log("formats", 5) == "log"
    assert seen[0][1]["env"]["GH_TOKEN"] == "logs-only"
    assert seen[0][1]["errors"] == "replace"
    # Any other call keeps the token of the environment.
    GitHub(CONFIG, runner=run_gh).job_log("formats", 5)
    assert "env" not in seen[1][1]
    assert "errors" not in seen[1][1]  # only the log runner replaces bad bytes


# --- landing: the merge queue, releases, pins ---

QUEUE = Path(__file__).parent / "fixtures/queue"
BOTS = {"github-merge-queue", "biodatageeks-bug-pipeline"}


def queue_fixture(name):
    """An answer of GitHub, with what our query asks for: removals only, and the kind of each actor."""
    answer = json.loads(
        (QUEUE / f"{name}.json").read_text(),
        object_hook=lambda n: n | {"__typename": "Bot" if n["login"] in BOTS else "User"} if "login" in n else n,
    )
    events = answer["data"]["repository"]["pullRequest"]["timelineItems"]
    events["nodes"] = [e for e in events["nodes"] if e["__typename"] == "RemovedFromMergeQueueEvent"]
    return answer


def merge_state(name):
    hub, _ = github({("POST", "graphql"): queue_fixture(name)})
    return hub.merge_state("formats", 5)


def test_merge_state_of_a_merged_pr():
    answer = queue_fixture("merged")
    answer["data"]["repository"]["pullRequest"]["mergedAt"] = "2026-12-19T10:56:16Z"
    hub, _ = github({("POST", "graphql"): answer})
    found = hub.merge_state("formats", 6)
    assert (found.merged, found.merged_at) == ("82757b51c9c19b733feedd76092d849c7f2b117c", datetime(2026, 12, 19, 10, 56, 16, tzinfo=UTC))
    assert (found.queued, found.mergeable) == (False, None)  # UNKNOWN


def test_merge_state_of_a_pr_in_the_queue_and_out_of_it():
    for name in ("queued", "waiting"):
        assert merge_state(name).queued is True
    found = merge_state("merge_conflict")
    assert (found.queued, found.mergeable, found.merged) == (False, False, None)
    assert found.removals == (
        QueueRemoval(datetime(2026, 12, 19, 10, 56, 16, tzinfo=UTC), "merge_conflict", "github-merge-queue[bot]"),
    )
    assert [(r.reason, r.by) for r in merge_state("removed_by_a_person_and_closed").removals] == [
        ("manual", "github-merge-queue[bot]"), ("manual", "mwiewior"),
    ]  # fmt: skip
    assert merge_state("dequeued").removals[-1].by == CONFIG.app


def test_enqueue_names_the_head_and_is_not_repeated():
    hub, gh = github({("POST", "graphql"): {"data": {"enqueuePullRequest": {"clientMutationId": None}}}})
    hub.enqueue("node", "c" * 40)
    hub.dequeue("node")
    first, second = (" ".join(args) for _, _, args, _ in gh.calls)
    assert "enqueuePullRequest" in first and "expectedHeadOid" in first and f"head={'c' * 40}" in first
    assert "dequeuePullRequest" in second and "id=node" in second
    hub, gh = github({("POST", "graphql"): NO_NETWORK})
    with pytest.raises(GhError):
        hub.enqueue("node", "c" * 40)
    assert len(gh.calls) == 1


def test_a_release_is_asked_for_by_an_event():
    hub, gh = github({("POST", f"{FORMATS}/dispatches"): NO_CONTENT})
    hub.start_release("formats")
    assert gh.writes == [("POST", f"{FORMATS}/dispatches", {"event_type": "bug-pipeline-release"})]


def test_close_issue():
    hub, gh = github({("PATCH", ISSUE): issue_json(state="closed")})
    hub.close_issue("formats", 299)
    assert gh.writes == [("PATCH", ISSUE, {"state": "closed", "state_reason": "completed"})]


def run_json(id, event="repository_dispatch", status="completed", conclusion="success", branch="master", at="10:00:00"):
    return {
        "id": id, "display_title": "bug-pipeline-release", "event": event, "status": status, "head_branch": branch,
        "conclusion": conclusion, "created_at": f"2026-12-19T{at}Z",
    }  # fmt: skip


def test_release_runs_since_a_merge():
    path = f"{FORMATS}/actions/workflows/release.yml/runs?created=%3E%3D2026-12-18&per_page=100"
    hub, _ = github({("GET", path): pages({"workflow_runs": [
        run_json(1, conclusion="failure"),
        run_json(2, event="workflow_dispatch"),  # a person
        run_json(3, at="08:00:00"),  # before the merge
        run_json(4, at="08:00:00", status="in_progress", conclusion=None),  # goes on since before the merge
        run_json(5, event="pull_request"),  # a PR with its own copy of the workflow
        run_json(6, branch="other"),
    ]})})  # fmt: skip
    merge = datetime(2026, 12, 19, 9, tzinfo=UTC)
    found = hub.release_runs("formats", merge)
    assert [(r.id, r.done, r.worked) for r in found] == [(1, True, False), (2, True, True), (4, False, False)]
    assert isinstance(found[0], WorkflowRun)


def test_the_newest_release_with_a_commit():
    tags = [{"ref": f"refs/tags/{t}"} for t in ("v1.17.9", "v1.17.10", "v2-rc1", "v1.9.1")]
    merge = "c" * 40
    for status, found in (("ahead", "v1.17.10"), ("identical", "v1.17.10"), ("behind", None), ("diverged", None)):
        hub, _ = github({
            ("GET", f"{FORMATS}/git/matching-refs/tags/v?per_page=100"): pages(tags),
            ("GET", f"{FORMATS}/compare/{merge}...v1.17.10?per_page=1"): {"status": status},
        })  # fmt: skip
        assert hub.release_with("formats", merge) == found
    hub, _ = github({("GET", f"{FORMATS}/git/matching-refs/tags/v?per_page=100"): pages([])})
    assert hub.release_with("formats", merge) is None


def test_the_manifests_at_a_commit():
    commit = "c" * 40
    tree = {"truncated": False, "tree": [
        {"path": "Cargo.toml", "mode": "100644"}, {"path": "a/Cargo.toml", "mode": "100644"},
        {"path": "b/Cargo.toml", "mode": "120000"}, {"path": "src/lib.rs", "mode": "100644"},
    ]}  # fmt: skip
    text = {"type": "file", "encoding": "base64", "content": base64.b64encode(b"[x]").decode()}
    answers = {
        ("GET", f"{FORMATS}/git/trees/{commit}?recursive=1"): tree,
        ("GET", f"{FORMATS}/contents/Cargo.toml?ref={commit}"): text,
        ("GET", f"{FORMATS}/contents/a/Cargo.toml?ref={commit}"): text,
    }
    assert github(answers)[0].manifests("formats", commit) == ["[x]", "[x]"]
    cut = answers | {("GET", f"{FORMATS}/git/trees/{commit}?recursive=1"): tree | {"truncated": True}}
    with pytest.raises(GhError):
        github(cut)[0].manifests("formats", commit)


def test_runs_that_go_on_for_a_commit():
    path = f"{FORMATS}/actions/runs?head_sha={'c' * 40}&per_page=100"
    for runs, found in (([], False), ([run_json(1)], False), ([run_json(1), run_json(2, status="queued")], True)):
        hub, _ = github({("GET", path): pages({"workflow_runs": runs})})
        assert hub.runs_under_way("formats", "c" * 40) is found


def test_an_error_keeps_what_github_said_apart_from_its_message():
    refused = json.loads((QUEUE / "refused.json").read_text())["enqueue_check_missing"]
    hub, _ = github({("POST", "graphql"): failure(1, "gh: no\n", json.dumps(refused))})
    with pytest.raises(GhError) as e:
        hub.enqueue("node", "c" * 40)
    assert e.value.said == 'Pull request Required status check "bug-pipeline/approval" is expected.'
    assert "expected" not in str(e.value)  # it goes into public logs
    hub, _ = github({("PATCH", ISSUE): http_error(403, "Resource not accessible\n  " + "x" * 400)})
    with pytest.raises(GhError) as e:
        hub.close_issue("formats", 299)
    assert e.value.said.startswith("Resource not accessible x") and len(e.value.said) == 300
    hub, _ = github({("PATCH", ISSUE): gateway_error(403)})
    with pytest.raises(GhError) as e:
        hub.close_issue("formats", 299)
    assert e.value.said == ""
