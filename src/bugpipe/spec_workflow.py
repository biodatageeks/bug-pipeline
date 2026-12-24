"""One proposal per run of spec.yml. The branch and the PR are the record of progress."""

import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import jsonschema

from bugpipe.codex import REQUEST, answer_marker, older_standalone, read_codex, threads_to_resolve
from bugpipe.config import load_config
from bugpipe.github import GhError, OpenIssue, run_gh
from bugpipe.sets import Sets
from bugpipe.specs import CHANGE, REPO, SPEC, Proposals, allowed, approved, branch

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Step:
    action: str
    number: int
    head: str
    pr: int = 0
    verify: str = ""  # the precise older findings Claude may confirm on this head


def next_step(store: Proposals, issue: OpenIssue, now: datetime):
    n = issue.number
    hub, config = store.hub, store.config
    if not approved(issue, hub.label_events(REPO, n), config):
        return None, ()
    pr = store.find(n)
    if not pr:
        if hub.branch_head(REPO, branch(n)) is not None:
            raise ValueError("a branch without a PR needs a person")
        return Step("write", n, hub.newest_commit(REPO)), ()
    talk = hub.pr_talk(REPO, pr.number)
    if talk.head != pr.head or not talk.committed:
        return None, ()
    if not any(c.author in config.approvers and c.body.strip() == REQUEST and not c.edited
               and c.created >= talk.committed for c in talk.comments):
        return Step("ask", n, pr.head, pr.number), ()
    resolved = threads_to_resolve(talk, pr.head, config, now)
    if resolved:
        return Step("resolve", n, pr.head, pr.number), resolved
    review = read_codex(talk, REPO, pr.head, config, now)
    if review.status == "done" and review.findings:
        if older_standalone(talk, pr.head, config, now, review.findings):
            ids = ",".join(sorted(f.id for f in review.findings))
            return Step("write", n, pr.head, pr.number, ids), review.findings
        if pr.commits >= config.rounds:
            raise ValueError("round limit reached")
        return Step("write", n, pr.head, pr.number), review.findings
    return None, ()


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"{name}={json.dumps(value, separators=(',', ':'))}", file=out)


def plan(store, now):
    taken = {s.number for s in Sets().load_sets() if s.issue_repo == REPO}
    issues = [i for i in store.hub.open_issues(REPO) if SPEC in i.labels and i.number not in taken]
    # Rotate first place so a validation failure cannot starve the next proposal.
    if issues:
        offset = int(os.environ["GITHUB_RUN_NUMBER"]) % len(issues)
        issues = issues[offset:] + issues[:offset]
    for issue in issues:
        try:
            step, findings = next_step(store, issue, now)
            if not step:
                continue
            if step.action == "write":
                current = store.hub.issue(REPO, issue.number)
                data = {"number": issue.number, "title": current.title, "body": current.body,
                        "verify": step.verify, "findings": [asdict(x) for x in findings]}
                Path("case.json").write_text(json.dumps(data, indent=2))
            output("step", asdict(step))
            return
        except (GhError, ValueError, KeyError, TypeError):
            print(f"::warning::Cannot advance proposal for issue {issue.number}. Check the PR, branch and round limit.")


def documents(path: Path, verify: str = "") -> tuple[str, dict[str, str]]:
    if path.is_symlink() or path.stat().st_size > 500000:
        raise ValueError("invalid answer")
    answer = json.loads(path.read_bytes())
    jsonschema.validate(answer, json.loads((ROOT / "schemas/spec.json").read_text()))
    change = answer["change"]
    if answer.get("confirmed"):
        if (not verify or sorted(answer["confirmed"]) != verify.split(",") or answer["files"]
                or not CHANGE.fullmatch(change) or len(change) > 80):
            raise ValueError("unexpected confirmation")
        return change, {}
    files = {f["path"]: f["markdown"] for f in answer["files"]}
    if len(files) != len(answer["files"]) or not allowed(change, set(files)):
        raise ValueError("unexpected proposal paths")
    if any(not body.strip() or "\0" in body or len(body.encode()) > 64000 for body in files.values()):
        raise ValueError("invalid proposal file")
    if sum(len(body.encode()) for body in files.values()) > 200000:
        raise ValueError("proposal is too large")
    return change, files


def materialize(path: Path, root: Path, verify: str = "") -> str:
    change, files = documents(path, verify)
    for name, body in files.items():
        dest = root / "openspec" / "changes" / change / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
    return change


def publish(store, expected, now, answer):
    """Repeat the decision with fresh labels and head. Never execute a file from the artifact."""
    n = expected.number
    current = store.hub.issue(REPO, n)
    if not current.is_open or current.is_moved or current.is_pull_request:
        raise ValueError("issue no longer open")
    step, details = next_step(store, store.hub.open_issue(REPO, n), now)
    if step != expected:
        raise ValueError("proposal changed since admission")
    if step.action == "resolve":
        for thread in details:
            store.hub.resolve_thread(thread)
        return
    if step.action == "ask":
        return step.pr
    change, files = documents(answer, step.verify)
    name = branch(n)
    if step.pr:
        pr = store.find(n)
        if (not pr or pr.head != step.head or pr.change != change
                or store.hub.branch_head(REPO, name) != step.head):
            raise ValueError("revision must preserve the change")
        if not files:
            for finding in details:
                marker = answer_marker(finding.id, "confirmed")
                body = f"{marker}\nClaude verified {finding.id} against `{pr.head}` after a clean Codex review."
                store.hub.post_comment(REPO, pr.number, marker, body)
            return
        if pr.commits >= store.config.rounds or not pr.files.keys() <= files.keys():
            raise ValueError("revision exceeds round limit or drops files")
    elif store.files_at(step.head, change):
        raise ValueError("change already exists")
    parent = store.call("GET", f"git/commits/{step.head}")["tree"]["sha"]
    entries = [{"path": f"openspec/changes/{change}/{path}", "mode": "100644", "type": "blob", "content": body}
               for path, body in files.items()]
    tree = store.call("POST", "git/trees", {"base_tree": parent, "tree": entries})["sha"]
    if tree == parent:
        raise ValueError("no changes")
    title = f"docs(openspec): {change} (#{n})"
    commit = store.call("POST", "git/commits", {"message": title, "tree": tree, "parents": [step.head]})["sha"]
    if step.pr:
        store.call("PATCH", f"git/refs/heads/{name}", {"sha": commit, "force": False})
        return step.pr
    store.call("POST", "git/refs", {"ref": f"refs/heads/{name}", "sha": commit})
    body = (f"Refs #{n}\n\nClaude drafted this OpenSpec proposal. Strict validation passed. "
            "After review, add `approved:implementation` to this PR to build on this branch. "
            "Reserve `approved:merge` for the completed implementation after proof, reviews and CI.")
    return store.call("POST", "pulls", {"title": title, "body": body, "base": "master", "head": name})["number"]


def main():
    command = sys.argv[1]
    if command == "validate":
        verify = json.loads(os.environ["STEP"])["verify"]
        print(materialize(Path(sys.argv[2]), Path("source/polars-bio"), verify))
        return
    store = Proposals(load_config(ROOT / "config/pipeline.toml"), run_gh)
    now = datetime.now(UTC)
    if command == "plan":
        plan(store, now)
    elif command == "publish":
        step = Step(**json.loads(os.environ["STEP"]))
        if not re.fullmatch("[0-9a-f]{40}", step.head):
            raise ValueError("invalid head")
        pr = publish(store, step, now, Path("answer/spec.json"))
        if pr:
            output("pr", int(pr))
    else:
        raise ValueError("unknown step")


if __name__ == "__main__":
    try:
        main()
    except jsonschema.ValidationError:
        sys.exit("The proposal has the wrong format.")
