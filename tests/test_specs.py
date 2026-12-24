"""One proposal, personal approval, then the ordinary implementation and landing on the same PR."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from bugpipe import loop, spec_workflow as workflow, specs
from bugpipe.config import load_config
from bugpipe.github import LabelEvents, OpenIssue, PrComment, PrTalk
from bugpipe.merge_checks import APPROVAL_CHECK, OpenPull, to_queue, wanted_reports
from bugpipe.reviews import Finding, Review
from bugpipe.rounds import case_set
from bugpipe.sets import branch, from_json, to_json
from bugpipe.specs import BUILD, REPO, SPEC, Proposal, Proposals, approved
from fake_gh import NO_NETWORK

CONFIG = load_config(Path("config/pipeline.toml"))
BY = CONFIG.approvers[0]
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
EARLY = NOW - timedelta(hours=1)
HEAD = "a" * 40
CHANGE = "add-samples"
PATHS = {"proposal.md": "a", "tasks.md": "b", "specs/vcf/spec.md": "c"}
ISSUE = OpenIssue(REPO, 537, "reporter", EARLY, frozenset({"size:L", "enhancement", SPEC}))
LABELS = LabelEvents({SPEC: BY, "size:L": CONFIG.app, "enhancement": "reporter"}, {}, {SPEC: EARLY})
APPROVAL = LabelEvents({BUILD: BY}, {}, {BUILD: NOW})
PR = Proposal(557, HEAD, CHANGE, PATHS, 1)
PULL = OpenPull(REPO, PR.number, HEAD, BY, {}, {}, None, branch=specs.branch(537),
                labels=frozenset({BUILD}), pushed=EARLY)


@pytest.fixture
def store():
    result = Proposals(CONFIG, NO_NETWORK)
    result.hub = Mock()
    result.hub.open_pulls.return_value = [PULL]
    result.hub.pushed_at.return_value = EARLY
    result.hub.label_events.side_effect = lambda repo, n: LABELS if n == 537 else APPROVAL
    result.find = Mock(return_value=PR)
    result.clean = Mock(return_value=True)
    return result


@pytest.mark.parametrize("size", ["L", "XL"])
def test_issue_gate(size):
    issue = replace(ISSUE, labels=ISSUE.labels - {"size:L"} | {f"size:{size}"})
    events = replace(LABELS, labelled_by={SPEC: BY, f"size:{size}": CONFIG.app})
    assert approved(issue, events, CONFIG) == EARLY
    for extra in ("confirmed", "size:S", "pipeline:skip", "needs-human", "fixed-on-master"):
        assert not approved(replace(issue, labels=issue.labels | {extra}), events, CONFIG)
    for who in ("stranger", CONFIG.app, f"{BY} via {CONFIG.request_app}"):
        for label in (SPEC, f"size:{size}"):
            if who == CONFIG.app and label != SPEC:
                continue
            assert not approved(issue, replace(events, labelled_by=events.labelled_by | {label: who}), CONFIG)
    assert not approved(replace(issue, is_locked=True), events, CONFIG)
    assert not approved(replace(issue, fix_prs=(4,)), events, CONFIG)
    assert not approved(issue, replace(events, removed_by={"pipeline:skip": "stranger"}), CONFIG)


def test_build_label_only_on_current_pr_after_push_and_codex(store):
    assert store.implementation(ISSUE, NOW) == PR
    for labels in [set(), {BUILD, "approved:merge"}]:
        store.hub.open_pulls.return_value = [replace(PULL, labels=labels)]
        assert not store.implementation(replace(ISSUE, labels=ISSUE.labels | {BUILD}), NOW)
    store.hub.open_pulls.return_value = [PULL]
    for pushed in [None, NOW, NOW + timedelta(seconds=1)]:
        store.hub.pushed_at.return_value = pushed
        assert not store.implementation(ISSUE, NOW)
    store.hub.pushed_at.return_value = EARLY
    for ev in (replace(APPROVAL, removed_by={BUILD: BY}), replace(APPROVAL, labelled_by={BUILD: CONFIG.app}),
               replace(APPROVAL, labelled_by={BUILD: BY + " via app"})):
        store.hub.label_events.side_effect = [LABELS, ev]
        assert not store.implementation(ISSUE, NOW)
    store.hub.label_events.side_effect = [LABELS, APPROVAL, LABELS, APPROVAL]
    store.find.return_value = replace(PR, head="b" * 40)
    assert not store.implementation(ISSUE, NOW)
    store.find.return_value = PR
    store.clean.return_value = False
    assert not store.implementation(ISSUE, NOW)


def test_regular_flow_and_no_early_merge(store, monkeypatch):
    monkeypatch.setattr(specs, "Proposals", lambda *args: store)
    reader = loop.Reader(CONFIG, NO_NETWORK)
    candidates = loop.new_candidates(reader, [ISSUE], [], CONFIG, NOW)
    assert candidates == [(REPO, 537, "M", "feature", PR)]
    plan = loop.plan([], {}, {}, CONFIG, NOW, candidates, {REPO: "b" * 40})
    (s,) = plan.sets
    assert from_json(to_json(s)) == s
    assert case_set(s, [])["proposal"] == CHANGE
    assert branch(s) == PULL.branch and s.prs == {REPO: 557} and s.heads == {REPO: HEAD}
    assert s.proposal_head == HEAD and s.proposal == CHANGE
    assert not loop.new_candidates(reader, [ISSUE], [s], CONFIG, NOW)
    pull = replace(PULL, labels={"approved:merge"}, labelled=(BY, NOW))
    assert not to_queue(pull, CONFIG)
    for sets, expected in (([], "failure"), ([s], "failure"), ([replace(s, status="landing")], "success")):
        reports = wanted_reports([pull], sets, CONFIG, None, False)
        assert [x.conclusion for x in reports if x.name == APPROVAL_CHECK] == [expected]


def test_writes_once_then_asks_then_revises_only_on_findings(store, monkeypatch):
    store.find.return_value = None
    store.hub.branch_head.return_value = None
    store.hub.newest_commit.return_value = HEAD
    assert workflow.next_step(store, ISSUE, NOW)[0] == workflow.Step("write", 537, HEAD)
    store.hub.branch_head.return_value = HEAD
    with pytest.raises(ValueError):
        workflow.next_step(store, ISSUE, NOW)
    store.find.return_value = PR
    talk = PrTalk(HEAD, EARLY, (), (), ())
    store.hub.pr_talk.return_value = talk
    assert workflow.next_step(store, ISSUE, NOW)[0].action == "ask"
    store.hub.pr_talk.return_value = replace(talk, comments=(PrComment(1, BY, "@codex review", EARLY),))
    for status in ("running", "missing", "done"):
        monkeypatch.setattr(workflow, "read_codex", lambda *a: Review(status, {}, ()))
        assert workflow.next_step(store, ISSUE, NOW)[0] is None
    findings = (Finding("codex-1", REPO, "tasks.md", 3, "blocking", "Missing case"),)
    monkeypatch.setattr(workflow, "read_codex", lambda *a: Review("done", {REPO: HEAD}, findings))
    assert workflow.next_step(store, ISSUE, NOW) == (workflow.Step("write", 537, HEAD, 557), findings)
    store.find.return_value = replace(PR, commits=CONFIG.rounds)
    with pytest.raises(ValueError, match="limit"):
        workflow.next_step(store, ISSUE, NOW)


@pytest.mark.parametrize("path", ["../x", "/tmp/file", "specs/../../x/spec.md", "src/lib.rs", "tasks.md"])
def test_rejects_non_documents_and_duplicates(tmp_path, path):
    answer = tmp_path / "answer.json"
    files = [{"path": name, "markdown": "text"} for name in PATHS]
    answer.write_text(json.dumps({"change": CHANGE, "files": files}))
    assert workflow.materialize(answer, tmp_path) == CHANGE
    files.append({"path": path, "markdown": "text"})
    answer.write_text(json.dumps({"change": CHANGE, "files": files}))
    with pytest.raises(ValueError):
        workflow.documents(answer)


def test_rejects_ambiguous_closed_fork_or_mixed_pr():
    store = Proposals(CONFIG, NO_NETWORK)
    store.files_at = Mock(return_value=PATHS)
    files = [{"filename": f"openspec/changes/{CHANGE}/{p}", "status": "added", "sha": sha} for p, sha in PATHS.items()]
    pr = {"number": 557, "base": {"ref": "master"}, "user": {"login": BY}, "draft": False,
          "head": {"ref": PULL.branch, "sha": HEAD, "repo": {"full_name": CONFIG.repos[REPO]}},
          "state": "open", "changed_files": 3, "commits": 1}
    store.call = Mock(side_effect=[[pr], pr, files])
    assert store.find(537) == PR
    for responses in [
        [[pr, pr]], [[pr], pr | {"state": "closed"}],
        [[pr], pr | {"head": pr["head"] | {"repo": {"full_name": "other/repo"}}}],
        [[pr], pr | {"user": {"login": "other"}}],
        [[pr], pr, [*files[:2], files[2] | {"filename": ".github/workflows/test.yml"}]],
        [[pr], pr, [*files[:2], files[2] | {"status": "modified"}]],
    ]:
        store.call = Mock(side_effect=responses)
        with pytest.raises(ValueError):
            store.find(537)


def test_publish_validates_branch_and_reuses_the_pr(store, tmp_path, monkeypatch):
    answer = tmp_path / "answer.json"
    files = [{"path": name, "markdown": "text"} for name in PATHS]
    answer.write_text(json.dumps({"change": CHANGE, "files": files}))
    store.hub.issue.return_value = Mock(is_open=True, is_moved=False, is_pull_request=False)
    store.hub.open_issue.return_value = ISSUE
    store.hub.branch_head.return_value = HEAD
    store.files_at = Mock(return_value={})
    step = workflow.Step("write", 537, HEAD)
    monkeypatch.setattr(workflow, "next_step", lambda *args: (step, ()))
    tree = {"tree": {"sha": "base"}}
    store.call = Mock(side_effect=[tree, {"sha": "tree"}, {"sha": "new"}, {}, {"number": 557}])
    assert workflow.publish(store, step, NOW, answer) == 557
    created = store.call.call_args_list[-1].args
    assert created[:2] == ("POST", "pulls")
    assert created[2]["head"] == PULL.branch and "Refs #537" in created[2]["body"]
    step = replace(step, pr=557)
    store.call = Mock(side_effect=[tree, {"sha": "tree"}, {"sha": "new"}, {}])
    assert workflow.publish(store, step, NOW, answer) == 557
    store.call.assert_called_with("PATCH", f"git/refs/heads/{PULL.branch}", {"sha": "new", "force": False})
    store.call.reset_mock()
    with pytest.raises(ValueError, match="changed"):
        workflow.publish(store, replace(step, head="b" * 40), NOW, answer)
    store.call.assert_not_called()


def test_standalone_confirmation_posts_only_for_the_reviewed_finding(store, tmp_path, monkeypatch):
    store.hub.issue.return_value = Mock(is_open=True, is_moved=False, is_pull_request=False)
    store.hub.open_issue.return_value = ISSUE
    store.hub.branch_head.return_value = HEAD
    store.call = Mock()
    finding = Finding("codex-review-9", REPO, "", None, "blocking", "Missing case")
    step = workflow.Step("write", 537, HEAD, 557, finding.id)
    monkeypatch.setattr(workflow, "next_step", lambda *args: (step, (finding,)))
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps({"change": CHANGE, "files": [], "confirmed": [finding.id]}))
    with pytest.raises(ValueError):
        workflow.documents(answer)
    with pytest.raises(ValueError):
        workflow.documents(answer, "codex-review-8")
    assert workflow.publish(store, step, NOW, answer) is None
    store.hub.post_comment.assert_called_once()
    assert store.hub.post_comment.call_args.args[:3] == (REPO, 557, "<!-- bug-pipeline:answer codex-review-9 confirmed -->")
    store.call.assert_not_called()
