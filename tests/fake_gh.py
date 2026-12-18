"""A stand-in for the function that runs `gh`."""

import base64
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def http_error(status, message):
    """What `gh api` gives for an HTTP error: the answer on stdout, a summary on stderr."""
    body = json.dumps({"message": message, "status": str(status)})
    return subprocess.CompletedProcess(["gh"], 1, body, f"gh: {message} (HTTP {status})\n")


def gateway_error(status):
    """The same when the answer is no JSON, as from a gateway: there are no brackets."""
    return failure(1, f"gh: HTTP {status}\n", "<html>")


def failure(code, stderr, stdout=""):
    return subprocess.CompletedProcess(["gh"], code, stdout, stderr)


NO_NETWORK = failure(1, 'Post "https://api.github.com/x": EOF\n')

# What GitHub answers when there is nothing to say (HTTP 204).
NO_CONTENT = subprocess.CompletedProcess(["gh"], 0, "", "")

# The newest commit of each repository.
HEADS = {
    "polars-bio": "a1" * 20,
    "datafusion-bio-formats": "b2" * 20,
    "datafusion-bio-functions": "c3" * 20,
}
# How a run of wheels.yml for them is called.
WHEELS = "wheels a1a1a1a1a1a1 b2b2b2b2b2b2 c3c3c3c3c3c3"


class FakeGh:
    """Answers `gh api` calls from a table of (method, path) and records every call.

    An answer is JSON data, a prepared CompletedProcess, or a list wrapped in
    `pages(...)` for a paginated read.
    """

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, args, stdin=None):
        if args[:2] == ["run", "download"]:
            return self.download(args)
        assert args[0] == "api"
        assert all(isinstance(a, str) for a in args)
        if args[1] == "graphql":
            method, path = "POST", "graphql"
        else:
            assert args[1] == "--method"
            method = args[2]
            path = next(a for a in args[3:] if not a.startswith("--"))
        assert ("--input" in args) == (stdin is not None)
        self.calls.append((method, path, args, stdin))
        answer = self.answer(method, path, json.loads(stdin) if stdin else None)
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        if isinstance(answer, Pages):
            assert "--paginate" in args and "--slurp" in args
            answer = list(answer)
        else:
            assert "--paginate" not in args
        text = json.dumps(answer)
        if path == "graphql" and not re.search(r"\btitle\b", " ".join(args)):
            # GitHub gives only what the query asks for.
            text = json.dumps(json.loads(text, object_hook=_without_title))
        return subprocess.CompletedProcess(["gh", *args], 0, text, "")

    def answer(self, method, path, payload):
        return self.answers[method, path]

    @property
    def writes(self):
        """(method, path, payload) of every call that changes something."""
        return [
            (method, path, json.loads(stdin) if stdin is not None else None)
            for method, path, _, stdin in self.calls
            if method != "GET" and path != "graphql"
        ]


def _without_title(node):
    return {k: v for k, v in node.items() if k != "title"}


class Pages(tuple):
    """What `gh api --paginate --slurp` prints: one item per page."""


def pages(*items):
    return Pages(items)


def issue_node(
    number, login, created, labels=(), transferred=None, kind="User", locked=False,
    title="", labelled=(), fix_prs=(), older_events=False,
):
    """An issue in the GraphQL list of open issues.

    `labelled` has (label, login, kind of account) of every label that was added or, with
    a "-" before the label, removed. With `older_events`, there were more before.
    """
    events = [
        {
            "__typename": "UnlabeledEvent" if name.startswith("-") else "LabeledEvent",
            "actor": {"__typename": of, "login": by} if by else None,
            "label": {"name": name.removeprefix("-")},
        }
        for name, by, of in labelled
    ]
    return {
        "number": number,
        "title": title,
        "createdAt": created,
        "locked": locked,
        "author": {"__typename": kind, "login": login} if login else None,
        "labels": {"nodes": [{"name": name} for name in sorted(labels)]},
        "timelineItems": {"nodes": [{"createdAt": transferred}] if transferred else []},
        "labelEvents": {"pageInfo": {"hasPreviousPage": older_events}, "nodes": events},
        "closedByPullRequestsReferences": {"nodes": list(fix_prs)},
    }


def comment_page(*comments, kind="User"):
    """A page of comments in GraphQL, from (login, time)."""
    nodes = [
        {"createdAt": at, "author": {"__typename": kind, "login": login} if login else None}
        for login, at in comments
    ]
    return {"data": {"repository": {"issue": {"comments": {"nodes": nodes}}}}}


class FakeServer(FakeGh):
    """A small GitHub with one issue, its comments and the `state` branch.

    `failures[method, part of the path]` holds answers that are given first,
    one per call, before the request has any effect; None lets one call through.
    `lost` is the same for requests that work although the answer is a failure.
    `entries` is None when there is no branch `state` yet. With `moved_to`, a repo and
    a number, reading the issue gives that other issue, as GitHub does after a
    transfer. `poster` is the account that posts. `alerts` are the issues of
    bug-pipeline itself, `status` is the text of status.json, and `enabled` the workflows that were enabled. `runs` are
    the runs of triage.yml, see `triage_run`, and `builds` those of wheels.yml, see
    `build`. At first there is one that worked, for the newest commits, which are `heads`.
    """

    LOGIN = "bug-pipeline[bot]"

    def __init__(
        self, labels=(), entries=(), fix_prs=(), moved_to=None, poster=LOGIN, **issue
    ):
        super().__init__({})
        self.poster = poster
        repo, number = moved_to or ("biodatageeks/polars-bio", 7)
        self.issue = {
            "number": number,
            "repository_url": f"https://api.github.com/repos/{repo}",
            "title": "It crashes",
            "state": "open",
            "locked": False,
            "user": {"login": "alice"},
            "body": "the report",
            "created_at": "2026-12-16T00:00:00Z",
        } | issue
        self.labels = set(labels)
        self.comments = []
        self.fix_prs = fix_prs
        self.transferred_at = None
        self.more_issues = []  # numbers, each by another reporter, without comments
        self.more_created = self.issue["created_at"]
        self.labelled = []  # (label, time) of every label that was ever added
        self.unlabelled = []  # the same for every label that was removed
        self.started = []  # inputs of the workflow runs
        self.enabled = []
        self.alerts = []
        self.runs = []
        self.heads = dict(HEADS)
        self.builds = []
        self.build(WHEELS)
        self.state = None if entries is None else json.dumps(entries)
        self.sets = None  # the text of sets.json
        self.version = 1
        self.status = None  # the text of status.json
        self.status_version = 0
        self.failures = defaultdict(list)
        self.lost = defaultdict(list)

    def comment(self, login, body, at="2026-12-17T11:00:00Z"):
        n = len(self.comments) + 1
        self.comments.append({"id": n, "user": {"login": login}, "body": body, "created_at": at})

    def alert(self, login, title, body):
        number = len(self.alerts) + 1
        self.alerts.append(
            {"number": number, "user": {"login": login}, "title": title, "body": body, "state": "open"}
        )

    def triage_run(
        self, title, artifacts, at="2026-12-17T05:00:00Z", event="workflow_dispatch",
        status="completed", expired=(),
    ):
        """A run of triage.yml. `artifacts` has the files of each one, as {path: bytes}."""
        id = len(self.runs) + 100
        self.runs.append(
            {"id": id, "display_title": title, "created_at": at, "event": event, "status": status,
             "artifacts": artifacts, "expired": expired}
        )
        return id

    def build(
        self, title, conclusion="success", at="2026-12-17T05:00:00Z", ended=None,
        event="workflow_dispatch", branch="main", status="completed",
        artifacts=("wheel-master", "wheel-upstream"), expired=(),
    ):
        """A run of wheels.yml."""
        self.builds.append(
            {"id": len(self.builds) + 500, "artifacts": artifacts, "expired": expired,
             "display_title": title, "created_at": at, "run_started_at": at, "updated_at": ended or at,
             "event": event, "head_branch": branch, "status": status,
             "conclusion": conclusion if status == "completed" else None}
        )

    def _listed(self, runs, query):
        """GitHub gives the newest first, here one on each page."""
        found = [
            {k: v for k, v in r.items() if k not in ("artifacts", "expired")}
            for r in sorted(runs, key=lambda r: r["created_at"], reverse=True)
            if query.get("event", [r["event"]]) == [r["event"]]
            and query.get("status", [r["status"]]) == [r["status"]]
            and ("branch" not in query or query["branch"] == [r["head_branch"]])
            and r["created_at"][:10] >= query["created"][0].removeprefix(">=")
        ]
        return pages({"workflow_runs": []}, *[{"workflow_runs": [r]} for r in found])

    def download(self, args):
        run, (repo, name, folder) = args[2], (args[args.index(o) + 1] for o in ("--repo", "--name", "--dir"))
        assert repo == "biodatageeks/bug-pipeline" and len(args) == 9
        self.calls.append(("GET", f"download {run} {name}", args, None))
        failures = self.failures["GET", "download"]
        if failures and (failed := failures.pop(0)) is not None:
            return failed
        (found,) = [r for r in self.runs if str(r["id"]) == run]
        assert name not in found["expired"]
        for path, content in found["artifacts"][name].items():
            file = Path(folder) / path
            file.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, Path):
                file.symlink_to(content)
            else:
                file.write_bytes(content)
        return NO_CONTENT

    @property
    def entries(self):
        return json.loads(self.state)

    @property
    def statuses(self):
        return [e["status"] for e in self.entries]

    def answer(self, method, path, payload):
        for (failing, part), answers in self.failures.items():
            if answers and failing == method and part in path:
                failed = answers.pop(0)
                if failed is not None:
                    return failed
        done = self._carry_out(method, path, payload)
        for (failing, part), answers in self.lost.items():
            if answers and failing == method and part in path:
                return answers.pop(0)
        return done

    def _carry_out(self, method, path, payload):
        query = " ".join(self.calls[-1][2]) if path == "graphql" else ""
        if "states: OPEN" in query:
            return self._open_issues()
        if "TRANSFERRED_EVENT" in query:
            n = self._number()
            return {"data": {"repository": {"issue": self._node() if n == 7 else self._other(n)}}}
        if "LABELED_EVENT" in query:
            # GitHub gives only the types that were asked for, and only fields of `... on` the type.
            types = re.search(r"itemTypes: \[?([A-Z_, ]+)", query)[1].split(", ")
            events = [("LABELED_EVENT", "LabeledEvent", *e) for e in self.labelled]
            events += [("UNLABELED_EVENT", "UnlabeledEvent", *e) for e in self.unlabelled]
            found = [
                {"createdAt": at, "label": {"name": name}} if f"... on {kind} " in query else {}
                for type, kind, name, at in events
                if type in types and self._number() == 7
            ]
            return {"data": {"repository": {"issue": {"timelineItems": {"nodes": found}}}}}
        if "comments(" in query:
            return self._comment_pages()
        if path == "graphql":
            nodes = [
                {
                    "number": n,
                    "state": "OPEN",
                    "author": {"__typename": "User"},
                    "repository": {"nameWithOwner": "biodatageeks/polars-bio"},
                }
                for n in self.fix_prs
            ]
            refs = {"closedByPullRequestsReferences": {"nodes": nodes}}
            return pages({"data": {"repository": {"issue": refs}}})
        if method == "GET" and (head := re.fullmatch(r"repos/biodatageeks/([^/]+)/commits/(\w+)", path)):
            # HEAD is the default branch.
            assert head[2] == ("master" if head[1] == "polars-bio" else "HEAD")
            return {"sha": self.heads[head[1]], "commit": {"message": "::error::a stranger's text"}}
        if path.startswith("repos/biodatageeks/bug-pipeline/"):
            return self._state(method, path, payload)
        return self._issue(method, path, payload)

    def _open_issues(self):
        def page(*nodes):
            return {"data": {"repository": {"issues": {"nodes": nodes}}}}

        if "name=polars-bio" not in self.calls[-1][2]:
            return pages(page())
        more = [self._other(n) for n in self.more_issues]
        if self.issue["state"] != "open" or self.issue["number"] != 7:
            return pages(page(*more))
        return pages(page(self._node()), page(*more))

    def _number(self):
        return int(next(a for a in self.calls[-1][2] if a.startswith("number=")).split("=")[1])

    def _other(self, number):
        return issue_node(number, f"u{number}", self.more_created)

    def _node(self):
        login, created = self.issue["user"]["login"], self.issue["created_at"]
        locked = self.issue["locked"]
        return issue_node(7, login, created, self.labels, self.transferred_at, locked=locked,
                          title=self.issue["title"])

    def _comment_pages(self):
        mine = self.comments if self._number() == 7 else []
        return pages(*[comment_page((c["user"]["login"], c["created_at"])) for c in mine])

    def _state(self, method, path, payload):
        if method == "POST" and path.endswith("/actions/workflows/triage.yml/dispatches"):
            self.started.append(payload)
            return NO_CONTENT
        if method == "POST" and path.endswith("/actions/workflows/wheels.yml/dispatches"):
            assert set(payload) == {"ref", "inputs"} and payload["ref"] == "main"
            assert set(payload["inputs"]) == {"commits"}
            self.build(f"wheels {payload['inputs']['commits']}", status="queued")
            return NO_CONTENT
        if method == "PUT" and (name := re.search(r"/actions/workflows/([^/]+)/enable$", path)):
            self.enabled.append(name[1])
            return NO_CONTENT
        if method == "GET" and "/actions/workflows/triage.yml/runs?" in path:
            return self._listed(self.runs, parse_qs(urlsplit(path).query))
        if method == "GET" and "/actions/workflows/wheels.yml/runs?" in path:
            return self._listed(self.builds, parse_qs(urlsplit(path).query))
        if method == "GET" and (run := re.search(r"/actions/runs/([0-9]+)/artifacts\?", path)):
            (found,) = [r for r in self.runs + self.builds if str(r["id"]) == run[1]]
            return {
                "artifacts": [
                    {"name": name, "expired": name in found["expired"]} for name in found["artifacts"]
                ]
            }
        if method == "GET" and path.endswith("/bug-pipeline/issues?state=open&per_page=100"):
            return pages([a for a in self.alerts if a["state"] == "open"])
        if method == "POST" and path.endswith("/bug-pipeline/issues"):
            assert set(payload) == {"title", "body"}
            self.alert("github-actions[bot]", **payload)
            return self.alerts[-1]
        # sets.json of the fixes: missing unless a test gives it.
        if method == "GET" and "/contents/sets.json?ref=state" in path:
            if self.sets is None:
                return http_error(404, "Not Found")
            content = base64.b64encode(self.sets.encode()).decode()
            return {"encoding": "base64", "content": content, "sha": "s1"}
        if method == "PUT" and path.endswith("/contents/sets.json"):
            if self.sets is not None and payload.get("sha") != "s1":
                return http_error(422, "sha wasn't supplied")
            self.sets = base64.b64decode(payload["content"]).decode()
            return {"content": {"sha": "s2"}}
        if method == "GET" and "/contents/triage.json?ref=state" in path:
            if self.state is None:
                return http_error(404, "Not Found")
            content = base64.b64encode(self.state.encode()).decode()
            return {"encoding": "base64", "content": content, "sha": f"v{self.version}"}
        if path.partition("?")[0].endswith("/contents/status.json"):
            return self._status_file(method, path, payload)
        if method == "GET" and path.endswith("/git/ref/heads/state"):
            return http_error(404, "Not Found") if self.state is None else {}
        if method == "POST" and path.endswith("/git/trees"):
            self.tree = payload["tree"]
            return {"sha": "tree1", "tree": [{"sha": "v1"}]}
        if method == "POST" and path.endswith("/git/commits"):
            return {"sha": "commit1"}
        if method == "POST" and path.endswith("/git/refs"):
            if self.state is not None:
                return http_error(422, "Reference already exists")
            self.state = self.tree[0]["content"]
            return {}
        assert method == "PUT" and path.endswith("/contents/triage.json")
        if "sha" not in payload:
            return http_error(422, "sha wasn't supplied")
        if payload["sha"] != f"v{self.version}":
            return http_error(409, "does not match")
        self.state = base64.b64decode(payload["content"]).decode()
        self.version += 1
        return {"content": {"sha": f"v{self.version}"}}

    def _status_file(self, method, path, payload):
        sha = f"s{self.status_version}"
        if method == "GET":
            assert path.endswith("?ref=state")
            if self.status is None:
                return http_error(404, "Not Found")
            content = base64.b64encode(self.status.encode("latin-1")).decode()
            return {"encoding": "base64", "content": content, "sha": sha}
        assert method == "PUT" and payload["branch"] == "state"
        if self.status is not None and "sha" not in payload:
            return http_error(422, "sha wasn't supplied")
        if payload.get("sha", sha) != sha:
            return http_error(409, "does not match")
        self.status = base64.b64decode(payload["content"]).decode()
        self.status_version += 1
        return {"content": {"sha": f"s{self.status_version}"}}

    def _issue(self, method, path, payload):
        issues = "repos/biodatageeks/polars-bio/issues"
        if (method, path) == ("GET", f"{issues}/7"):
            return self.issue | {"labels": [{"name": name} for name in sorted(self.labels)]}
        other = re.fullmatch(f"{issues}/([0-9]+)", path)
        if method == "GET" and other and int(other[1]) in self.more_issues:
            number = int(other[1])
            return self.issue | {"number": number, "user": {"login": f"u{number}"}, "labels": []}
        if (method, path) == ("GET", f"{issues}/7/comments?per_page=100"):
            return pages(self.comments)
        if (method, path) == ("POST", f"{issues}/7/comments"):
            self.comment(self.poster, payload["body"])
            return self.comments[-1]
        if (method, path) == ("POST", f"{issues}/7/labels"):
            self.labels |= set(payload["labels"])
            return []
        if method == "DELETE" and path.startswith(f"{issues}/7/labels/"):
            label = path.rsplit("/", 1)[1].replace("%3A", ":")
            if label not in self.labels:
                return http_error(404, "Label does not exist")
            self.labels.remove(label)
            return []
        edited = re.fullmatch(f"{issues}/comments/([0-9]+)", path)
        assert method == "PATCH" and edited, (method, path)
        self.comments[int(edited[1]) - 1]["body"] = payload["body"]
        return self.comments[int(edited[1]) - 1]
