import json
from argparse import Namespace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from bugpipe import cli
from bugpipe.cli import CommandError
from bugpipe.github import Issue
from bugpipe.sets import FixSet


class Hub:
    def issue(self, repo, number):
        return Issue(number, "t", "someone", "body", frozenset(), True, False, False)

    def comments(self, repo, number):
        return []


@pytest.mark.parametrize("kind", ["bug", "feature"])
def test_the_review_case_says_what_kind_of_set_it_is(tmp_path, kind):
    now = datetime(2026, 12, 21, tzinfo=UTC)
    s = FixSet("functions", 1, "S", "reviewing", 1, {"functions": "a"}, {"functions": 3}, {"functions": "b"}, (), now, kind=kind)
    args = Namespace(out=tmp_path / "out", repo="functions", number=1, login="bot")
    with pytest.raises(CommandError):  # the set has no fix run: the inputs before that are written
        cli._review_inputs(args, SimpleNamespace(), SimpleNamespace(), Hub(), s)
    data = json.loads((tmp_path / "out" / "case" / "set.json").read_text())
    assert data == {"repos": ["functions"], "size": "S", "kind": kind}
