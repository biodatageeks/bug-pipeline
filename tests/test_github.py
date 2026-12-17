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
    WrongLogin,
    enable_workflow,
    open_alert,
    run_gh,
    start_triage,
)
from fake_gh import NO_CONTENT, FakeGh, comment_page, failure, http_error, issue_node, pages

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
        lambda hub, repo: hub.upsert_comment(repo, 1, MARKER, BODY),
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


def upsert(*comments, login=BOT):
    answers = {
        ("GET", COMMENTS): pages(list(comments[:1]), list(comments[1:])),
        ("POST", f"{ISSUE}/comments"): comment_json(100, login, BODY),
    }
    for c in comments:
        answers["PATCH", f"{FORMATS}/issues/comments/{c['id']}"] = c
    hub, gh = github(answers, login)
    hub.upsert_comment("formats", 299, MARKER, BODY)
    return gh


def test_first_comment_is_created():
    gh = upsert(comment_json(1, "alice", "me too"))
    assert gh.writes == [("POST", f"{ISSUE}/comments", {"body": BODY})]


def test_second_comment_replaces_the_first():
    gh = upsert(comment_json(1, "alice", "hi"), comment_json(2, BOT, f"{MARKER}\nold"))
    assert gh.writes == [("PATCH", f"{FORMATS}/issues/comments/2", {"body": BODY})]


def test_newest_of_several_is_updated():
    gh = upsert(
        comment_json(5, BOT, f"{MARKER}\nolder"),
        comment_json(9, BOT, f"{MARKER}\nnewest"),
        comment_json(7, BOT, f"{MARKER}\nmiddle"),
    )
    assert [path for _, path, _ in gh.writes] == [f"{FORMATS}/issues/comments/9"]


@pytest.mark.parametrize(
    "login,body",
    [
        ("mallory", f"{MARKER}\nfake"),
        ("bug-pipeline", f"{MARKER}\nfake"),
        (BOT, f"> {MARKER}\nquoted"),
        (BOT, "another comment"),
    ],
)
def test_other_comments_are_left_alone(login, body):
    gh = upsert(comment_json(1, login, body))
    assert gh.writes == [("POST", f"{ISSUE}/comments", {"body": BODY})]


def test_comment_text_is_never_on_the_command_line():
    gh = upsert(comment_json(2, BOT, f"{MARKER}\nold"))
    assert not any("the verdict" in a for _, _, args, _ in gh.calls for a in args)


def test_posting_as_another_account_is_an_error():
    answers = {
        ("GET", COMMENTS): pages([]),
        ("POST", f"{ISSUE}/comments"): comment_json(100, BOT, BODY),
    }
    hub, _ = github(answers, login="bug-pipeline")
    with pytest.raises(WrongLogin, match=r"bug-pipeline\[bot\]"):
        hub.upsert_comment("formats", 299, MARKER, BODY)


@pytest.mark.parametrize("login", [None, ""])
def test_posting_needs_the_login(login):
    hub, gh = github({}, login=login)
    with pytest.raises(ValueError, match="login"):
        hub.upsert_comment("formats", 299, MARKER, BODY)
    assert gh.calls == []


@pytest.mark.parametrize("marker,body", [(MARKER, "no marker"), ("", "text")])
def test_a_comment_that_could_not_be_found_again_is_refused(marker, body):
    hub, gh = github({})
    with pytest.raises(ValueError, match="marker"):
        hub.upsert_comment("formats", 299, marker, body)
    assert gh.calls == []


def test_own_comment():
    mine = comment_json(2, BOT, f"{MARKER}\nold")
    answers = {("GET", COMMENTS): pages([comment_json(1, "bob", f"{MARKER}\nfake"), mine])}
    assert github(answers)[0].own_comment("formats", 299, MARKER).id == 2
    assert github(answers, login="x")[0].own_comment("formats", 299, MARKER) is None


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
                issue_page(issue_node(1, "alice", created, ["bug"]), issue_node(2, None, created)),
                issue_page(issue_node(3, "bob", created, transferred=moved)),
                issue_page(issue_node(4, "renovate", created, kind="Bot")),
            )
        }
    )
    first = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert hub.open_issues("formats") == [
        OpenIssue("formats", 1, "alice", first, frozenset({"bug"})),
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


def test_was_labelled():
    events = [
        {"createdAt": "2026-12-16T10:00:00Z", "label": {"name": "needs-human"}},
        {"createdAt": "2026-12-17T10:00:00Z", "label": {"name": "bug"}},
    ]
    answer = {"data": {"repository": {"issue": {"timelineItems": {"nodes": events}}}}}
    hub, gh = github({("POST", "graphql"): answer}, login=None)

    def since(day):
        return hub.was_labelled("formats", 299, "needs-human", datetime(2026, 12, day, tzinfo=UTC))

    assert since(16) and not since(17)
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
    gh = alerts({"user": {"login": "github-actions[bot]"}, "title": "renamed", "body": ALERT})
    assert open_alert(gh, "<!-- x -->", "Stuck", ALERT) is False
    assert gh.writes == []


def test_an_issue_of_a_stranger_does_not_hide_the_alert():
    gh = alerts(
        {"user": {"login": "mallory"}, "title": "Stuck", "body": ALERT},
        {"user": None, "title": "Stuck", "body": None},
        {"user": {"login": "github-actions[bot]"}, "title": "Stuck", "body": None},
    )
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


def test_errors_name_the_path_and_exit_code_only():
    secret = "ghs_secret"
    answers = {
        ("GET", COMMENTS): pages([]),
        ("POST", f"{ISSUE}/comments"): failure(4, f"gh: {secret} the verdict (HTTP 401)"),
    }
    hub, _ = github(answers)
    with pytest.raises(GhError) as e:
        hub.upsert_comment("formats", 299, MARKER, BODY)
    assert str(e.value) == f"gh api failed with exit code 4 (HTTP 401): {ISSUE}/comments"
    assert e.value.status == 401
    assert secret not in repr(e.value) and "the verdict" not in repr(e.value)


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
