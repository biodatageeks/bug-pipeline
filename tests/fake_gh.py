"""A stand-in for the function that runs `gh`."""

import json
import subprocess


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
        answer = self.answers[method, path]
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        if isinstance(answer, Pages):
            assert "--paginate" in args and "--slurp" in args
            answer = list(answer)
        else:
            assert "--paginate" not in args
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(answer), "")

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
