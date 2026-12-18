"""Every part of the pipeline must know the same outcomes.

They are written down in the schema and the prompt for the judge, in verdict.py
(checks and labels), comment.py (first sentence), publish.py and cli.py (how the
run is recorded), and the workflow passes the record on to `bugpipe finish`.
"""

import ast
import json
import re
from pathlib import Path
from typing import get_args

import pytest
import yaml

from bugpipe import cli, limits, scan
from bugpipe.comment import render
from bugpipe.verdict import Kind, Outcome, ReadResult, Run, Verdict, labels_for, verdict_without_run

ROOT = Path(__file__).resolve().parents[1]
OUTCOMES = set(get_args(Outcome))
KINDS = set(get_args(Kind))
NEVER_PUBLISHED = {"script_invalid"}
READ = ReadResult("bug", "print(1)", 1, (), None)


def schema(name, field):
    return set(json.loads((ROOT / f"schemas/{name}.json").read_text())["properties"][field]["enum"])


def listed(name, title):
    """The values that a prompt explains in a list, in the section with this title."""
    text = (ROOT / f"prompts/{name}.md").read_text()
    (section,) = re.findall(rf"^## `{title}`\n(.*?)(?=^## )", text, re.S | re.M)
    return re.findall(r"^- `(\w+)`: ", section, re.M)


def test_the_schema_and_the_prompt_for_the_judge():
    assert schema("judge", "outcome") == OUTCOMES
    assert sorted(listed("judge", "outcome")) == sorted(OUTCOMES)


def test_the_schema_and_the_prompt_for_reading():
    assert schema("read", "kind") == KINDS
    assert sorted(listed("read", "kind")) == sorted(KINDS)


def compared(file):
    """The values that the code compares an outcome with."""
    found = set()
    for node in ast.walk(ast.parse((ROOT / "src/bugpipe" / file).read_text())):
        if isinstance(node, ast.Compare) and ast.unparse(node.left) in ("o", "outcome", "v.outcome", "verdict.outcome"):
            found |= {c.value for c in ast.walk(node) if isinstance(c, ast.Constant)}
    return found


@pytest.mark.parametrize("file", ["verdict.py", "comment.py", "publish.py", "cli.py"])
def test_no_code_knows_another_outcome(file):
    assert compared(file) and compared(file) <= OUTCOMES


def verdict(outcome):
    return Verdict(outcome, "S", ("formats",), "because", (), None)


@pytest.mark.parametrize("outcome", sorted(OUTCOMES))
def test_every_outcome_has_labels_and_a_comment_or_neither(outcome):
    v = verdict(outcome)
    if outcome in NEVER_PUBLISHED:
        for part in (lambda: labels_for(v), lambda: render(v, [], READ, "url", "polars-bio")):
            with pytest.raises(ValueError):
                part()
    else:
        assert bool(labels_for(v)) == (outcome != "not_a_bug")
        assert "because" in render(v, [Run("master", "absent", "")], READ, "url", "polars-bio")


def test_an_outcome_that_nobody_knows_has_no_labels_and_no_comment():
    with pytest.raises(ValueError):
        labels_for(verdict("other"))
    with pytest.raises(ValueError):
        render(verdict("other"), [], READ, "url", "polars-bio")


def test_a_report_without_a_run_gets_a_known_outcome():
    for kind in KINDS - {"bug", "feature"}:
        v = verdict_without_run(ReadResult(kind, "", 1, ("x",), None, "why"))
        assert v.outcome in OUTCOMES - NEVER_PUBLISHED


def test_the_records_of_a_run():
    """What `publish` and the workflow say, `finish` accepts, and scan knows the result."""
    (finish,) = [
        a
        for action in cli._parser()._subparsers._group_actions
        for a in action.choices["finish"]._actions
        if a.dest == "result"
    ]
    workflow = yaml.safe_load((ROOT / ".github/workflows/triage.yml").read_text())
    (step,) = [s for s in workflow["jobs"]["finish"]["steps"] if s.get("id") == "finish"]
    given = set(re.findall(r"(?:&&|\|\|) '(\w+)'", step["env"]["RESULT"]))
    assert given == {"waiting", "failed"}
    assert {cli.record_of(verdict(o), "text") for o in OUTCOMES - NEVER_PUBLISHED} == {"done", "fixed"}
    assert cli.record_of(verdict("reproduced"), None) == "skipped"
    assert set(finish.choices) == given | {"done", "fixed", "skipped"}
    assert set(finish.choices) - {"waiting"} <= set(get_args(limits.Status))
    source = Path(scan.__file__).read_text()
    assert all(f'"{status}"' in source for status in set(get_args(limits.Status)) - {"done"})
