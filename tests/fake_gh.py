"""A stand-in for the function that runs `gh`."""

import base64
import json
import re
import subprocess
from collections import defaultdict


def http_error(status, message):
    """What `gh api` gives for an HTTP error: the answer on stdout, a summary on stderr."""
    body = json.dumps({"message": message, "status": str(status)})
    return subprocess.CompletedProcess(["gh"], 1, body, f"gh: {message} (HTTP {status})\n")


def failure(code, stderr, stdout=""):
    return subprocess.CompletedProcess(["gh"], code, stdout, stderr)


class FakeGh:
    """Answers `gh api` calls from a table of (method, path) and records every call.

    An answer is JSON data, a prepared CompletedProcess, or a list wrapped in
    `pages(...)` for a paginated read.
    """

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, args, stdin=None):
        assert args[0] == "api"
        assert all(isinstance(a, str) for a in args)
        if args[1] == "graphql":
            method, path = "POST", "graphql"
        else:
            assert args[1] == "--method"
            method, path = args[2], args[3]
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
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(answer), "")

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


class Pages(tuple):
    """What `gh api --paginate --slurp` prints: one item per page."""


def pages(*items):
    return Pages(items)


class FakeServer(FakeGh):
    """A small GitHub with one issue, its comments and the `state` branch.

    `failures[method, part of the path]` holds answers that are given first,
    one per call, before the request has any effect. With `moved_to`, a repo and
    a number, reading the issue gives that other issue, as GitHub does after a
    transfer. `poster` is the account that posts.
    """

    LOGIN = "bug-pipeline[bot]"

    def __init__(
        self, labels=(), entries=None, fix_prs=(), moved_to=None, poster=LOGIN, **issue
    ):
        super().__init__({})
        self.poster = poster
        repo, number = moved_to or ("biodatageeks/polars-bio", 7)
        self.issue = {
            "number": number,
            "repository_url": f"https://api.github.com/repos/{repo}",
            "title": "It crashes",
            "state": "open",
            "user": {"login": "alice"},
            "body": "the report",
        } | issue
        self.labels = set(labels)
        self.comments = []
        self.fix_prs = fix_prs
        self.state = None if entries is None else json.dumps(entries)
        self.version = 1
        self.failures = defaultdict(list)

    def comment(self, login, body):
        self.comments.append({"id": len(self.comments) + 1, "user": {"login": login}, "body": body})

    @property
    def entries(self):
        return json.loads(self.state)

    @property
    def statuses(self):
        return [e["status"] for e in self.entries]

    def answer(self, method, path, payload):
        for (failing, part), answers in self.failures.items():
            if answers and failing == method and part in path:
                return answers.pop(0)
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
        if path.startswith("repos/biodatageeks/bug-pipeline/"):
            return self._state(method, path, payload)
        return self._issue(method, path, payload)

    def _state(self, method, path, payload):
        if method == "GET" and "/contents/triage.json?ref=state" in path:
            if self.state is None:
                return http_error(404, "Not Found")
            content = base64.b64encode(self.state.encode()).decode()
            return {"encoding": "base64", "content": content, "sha": f"v{self.version}"}
        if method == "GET" and path.endswith("/git/ref/heads/state"):
            return {"ref": "refs/heads/state"}
        assert method == "PUT" and path.endswith("/contents/triage.json")
        if self.state is not None and payload.get("sha") != f"v{self.version}":
            return http_error(409, "does not match")
        self.state = base64.b64decode(payload["content"]).decode()
        self.version += 1
        return {"content": {"sha": f"v{self.version}"}}

    def _issue(self, method, path, payload):
        issues = "repos/biodatageeks/polars-bio/issues"
        if (method, path) == ("GET", f"{issues}/7"):
            return self.issue | {"labels": [{"name": name} for name in sorted(self.labels)]}
        if (method, path) == ("GET", f"{issues}/7/comments?per_page=100"):
            return pages(self.comments)
        if (method, path) == ("POST", f"{issues}/7/comments"):
            self.comment(self.poster, payload["body"])
            return self.comments[-1]
        if (method, path) == ("POST", f"{issues}/7/labels"):
            self.labels |= set(payload["labels"])
            return []
        if method == "DELETE" and path.startswith(f"{issues}/7/labels/"):
            self.labels.remove(path.rsplit("/", 1)[1].replace("%3A", ":"))
            return []
        edited = re.fullmatch(f"{issues}/comments/([0-9]+)", path)
        assert method == "PATCH" and edited, (method, path)
        self.comments[int(edited[1]) - 1]["body"] = payload["body"]
        return self.comments[int(edited[1]) - 1]
