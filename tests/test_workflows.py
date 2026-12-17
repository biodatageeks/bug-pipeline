"""Rules that every workflow must keep, and the scripts and prompts it uses."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
WORKFLOWS = {
    p.name: yaml.safe_load(p.read_text()) for p in sorted((ROOT / ".github/workflows").glob("*.yml"))
}
JOBS = [
    pytest.param(workflow, job, id=f"{name}:{job_name}")
    for name, workflow in WORKFLOWS.items()
    for job_name, job in workflow["jobs"].items()
]
STEPS = [
    pytest.param(step, id=f"{name}:{job_name}:{i}")
    for name, workflow in WORKFLOWS.items()
    for job_name, job in workflow["jobs"].items()
    for i, step in enumerate(job["steps"])
]
CLAUDE = "anthropics/claude-code-action@6ecb39ef105a633e22b4d25fe2739fa3dcad4367"
APP_TOKEN = "actions/create-github-app-token@"
LIVE = "!inputs.dry_run"


def triage():
    return WORKFLOWS["triage.yml"]["jobs"]


def jobs_with(text):
    """The jobs of triage.yml and scan.yml that contain the text anywhere."""
    return {
        job_name
        for name in ("scan.yml", "triage.yml")
        for job_name, job in WORKFLOWS[name]["jobs"].items()
        if text in json.dumps(job)
    }


def step_using(job_name, action):
    (step,) = [s for s in triage()[job_name]["steps"] if s.get("uses", "").startswith(action)]
    return step


def triggers(name):
    return WORKFLOWS[name][True]  # YAML reads the key `on` as true


# --- every workflow ---


@pytest.mark.parametrize("workflow, job", JOBS)
def test_job(workflow, job):
    assert workflow["permissions"] == {}
    assert isinstance(job["permissions"], dict)
    assert job["runs-on"] == "ubuntu-24.04"


@pytest.mark.parametrize("step", STEPS)
def test_step(step):
    if "uses" in step:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"])
    if step.get("uses", "").startswith("actions/checkout@"):
        assert step["with"]["persist-credentials"] is False
    # Values reach a script through env, never as a part of its text.
    assert "${{" not in step.get("run", "")


# --- triage.yml and scan.yml ---


def test_triage_starts_by_hand_or_from_the_scan():
    assert set(triggers("triage.yml")) == {"workflow_dispatch"}
    inputs = triggers("triage.yml")["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"repo", "number", "dry_run"}
    assert inputs["repo"]["options"] == ["polars-bio", "formats", "functions"]
    assert inputs["dry_run"]["type"] == "boolean" and inputs["dry_run"]["default"] is True


def test_one_triage_per_issue_at_a_time():
    concurrency = WORKFLOWS["triage.yml"]["concurrency"]
    assert "inputs.repo" in concurrency["group"] and "inputs.number" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_permissions():
    read = {"contents": "read"}
    assert {name: job["permissions"] for name, job in triage().items()} == {
        "admit": {"contents": "write"},
        "read": read,
        "prepare": {"contents": "read", "actions": "read"},
        "run": {},
        "judge": read,
        "publish": read,
        "finish": {"contents": "write"},
        "give-up": read,
    }


def test_every_job_has_a_time_limit():
    for name in ("scan.yml", "triage.yml"):
        assert all(job["timeout-minutes"] <= 90 for job in WORKFLOWS[name]["jobs"].values())
    assert triage()["read"]["timeout-minutes"] == 20
    assert triage()["judge"]["timeout-minutes"] == 30


def test_no_secret_is_given_to_a_whole_workflow_or_job():
    for name in ("scan.yml", "triage.yml"):
        workflow = WORKFLOWS[name]
        assert "secrets" not in workflow  # a key of this name would pass them all on
        for part in [workflow, *workflow["jobs"].values()]:
            env = json.dumps(part.get("env", {}))
            assert "secrets." not in env and "token" not in env.lower()


def test_where_the_secrets_are():
    assert jobs_with("secrets.CLAUDE_CODE_OAUTH_TOKEN") == {"read", "judge"}
    assert jobs_with(CLAUDE) == {"read", "judge"}
    assert jobs_with("secrets.PR_APP_KEY") == {"publish", "give-up"}
    assert jobs_with("secrets.PR_APP_ID") == {"publish", "give-up"}
    assert jobs_with(APP_TOKEN) == {"publish", "give-up"}
    assert jobs_with("secrets.") == {"read", "judge", "publish", "give-up"}
    # `secrets: inherit`, `toJSON(secrets)` and `secrets['X']` would hide a name.
    for name in ("scan.yml", "triage.yml"):
        text = json.dumps(WORKFLOWS[name])
        assert not re.search(r"secrets(?!\.(CLAUDE_CODE_OAUTH_TOKEN|PR_APP_ID|PR_APP_KEY)\b)", text)


def test_the_job_that_runs_reported_code_has_no_token():
    assert jobs_with("scripts/reproduce.sh") == {"run"}
    text = json.dumps(triage()["run"]).lower()
    assert "secrets" not in text and "token" not in text
    assert triage()["run"]["strategy"] == {
        "fail-fast": False,
        "matrix": {"target": ["release", "master", "upstream"]},
    }


def test_what_each_job_waits_for():
    """The whole conditions: a result that is not checked here could be published."""
    found = {name: (job.get("needs"), job.get("if")) for name, job in triage().items()}
    started = "needs.admit.outputs.start == 'true'"
    assert found == {
        "admit": (None, None),
        "read": ("admit", started),
        "prepare": ("read", "needs.read.outputs.run == 'true'"),
        # Without an `if`, a job runs only if all jobs before it worked.
        "run": (["read", "prepare"], None),
        "judge": (["read", "prepare", "run"], None),
        "publish": (
            ["read", "run", "judge"],
            "!cancelled() && needs.read.result == 'success' && "
            "(needs.read.outputs.run == 'false' || needs.judge.result == 'success')",
        ),
        "finish": (
            ["admit", "read", "prepare", "run", "judge", "publish"],
            f"always() && {LIVE} && {started}",
        ),
        "give-up": ("finish", f"always() && {LIVE} && needs.finish.outputs.give_up == 'true'"),
    }
    (finish,) = [s for s in triage()["finish"]["steps"] if s.get("id") == "finish"]
    assert " ".join(finish["env"]["RESULT"].split()) == (
        "${{ needs.publish.result == 'success' && needs.publish.outputs.result || "
        "(needs.read.outputs.waiting || needs.prepare.outputs.waiting || "
        "needs.judge.outputs.waiting) == 'true' && 'waiting' || 'failed' }}"
    )
    outputs = {name: triage()[name]["outputs"] for name in ("read", "prepare", "judge", "publish")}
    assert outputs["publish"] == {"result": "${{ steps.publish.outputs.result }}"}
    assert outputs["prepare"] == {"waiting": "${{ steps.versions.outputs.waiting }}"}
    for name in ("read", "judge"):
        assert outputs[name]["waiting"] == "${{ steps.answer.outputs.waiting }}"


@pytest.mark.parametrize("job_name", ["read", "judge"])
def test_the_answer_is_looked_for_also_if_claude_failed(job_name):
    steps = triage()[job_name]["steps"]
    claude = next(i for i, s in enumerate(steps) if s.get("id") == "claude")
    step = steps[claude + 1]
    assert step["id"] == "answer"
    # Not if an earlier step failed: that says nothing about Claude.
    assert step["if"] == "${{ !cancelled() && steps.claude.outcome != 'skipped' }}"
    assert step["env"] == {
        "LOG": "${{ steps.claude.outputs.execution_file }}",
        "OUTCOME": "${{ steps.claude.outcome }}",
    }
    assert step["run"].startswith('bug-pipeline/scripts/claude_answer.sh "$OUTCOME" "$LOG" ')
    assert all("if" not in s for s in steps[claude + 2 :])


INSTALL = "uv sync --locked --no-dev --project bug-pipeline"
TOKEN = re.compile(r"secrets\.|github\.token|outputs\.token")


@pytest.mark.parametrize("name", ["scan.yml", "triage.yml"])
def test_no_step_with_a_token_installs_or_builds(name):
    for job in WORKFLOWS[name]["jobs"].values():
        installed = False
        for step in job["steps"]:
            run = step.get("run", "")
            if re.search(r"\buv sync\b|\buvx\b|\bpip\b", run):
                assert run == INSTALL and not TOKEN.search(json.dumps(step))
                installed = True
            for call in re.findall(r"\buv run\b.*", run):
                assert installed
                assert call.startswith("uv run --no-sync --project bug-pipeline bugpipe ")


def test_the_build_backend_is_pinned():
    requires = tomllib.loads((ROOT / "pyproject.toml").read_text())["build-system"]["requires"]
    assert requires and all(re.fullmatch(r"[a-z]+==[0-9.]+", r) for r in requires)


@pytest.mark.parametrize("job_name", ["publish", "give-up"])
def test_app_token(job_name):
    step = step_using(job_name, APP_TOKEN)
    live = {"publish": step, "give-up": triage()["give-up"]}[job_name]
    assert LIVE in live["if"]
    given = step["with"]
    assert given["owner"] == "biodatageeks" and given["repositories"] == "${{ env.ISSUE_REPO }}"
    assert {k: v for k, v in given.items() if k.startswith("permission-")} == {
        "permission-issues": "write",
        "permission-pull-requests": "read",
    }


def test_admit_knows_who_started_the_run():
    (step,) = [s for s in triage()["admit"]["steps"] if s.get("id") == "admit"]
    assert step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PIPELINE_ENABLED": "${{ vars.PIPELINE_ENABLED }}",
        "TRIAGE_SINCE": "${{ vars.TRIAGE_SINCE }}",
        "MANUAL_FLAG": "${{ github.actor != 'github-actions[bot]' && '--manual' || '' }}",
    }
    assert '${MANUAL_FLAG:+"$MANUAL_FLAG"}' in step["run"]


def test_a_dry_run_records_nothing():
    assert LIVE in triage()["finish"]["if"]
    for job_name in ("admit", "publish"):
        (step,) = [s for s in triage()[job_name]["steps"] if "bugpipe" in s.get("run", "")]
        assert "$DRY_RUN_FLAG" in step["run"]
    # Anything but a real `false` is a dry run.
    assert WORKFLOWS["triage.yml"]["env"]["DRY_RUN_FLAG"] == "${{ inputs.dry_run && '--dry-run' || '' }}"


def test_a_triage_that_did_not_start_is_not_finished():
    # `finish` changes the newest started entry of the issue, which would be another run's.
    finish, give_up = triage()["finish"], triage()["give-up"]
    assert "admit" in finish["needs"]
    parts = finish["if"].split(" && ")
    assert "needs.admit.outputs.start == 'true'" in parts and "||" not in finish["if"]
    # Skipped with `finish`, which then has no outputs.
    assert give_up["needs"] == "finish"
    parts = give_up["if"].split(" && ")
    assert "needs.finish.outputs.give_up == 'true'" in parts and "||" not in give_up["if"]


def test_one_login():
    assert WORKFLOWS["triage.yml"]["env"]["BOT_LOGIN"] == "biodatageeks-bug-pipeline[bot]"
    text = (ROOT / ".github/workflows/triage.yml").read_text()
    assert text.count("biodatageeks-bug-pipeline[bot]") == 1
    for command in ("fetch", "publish", "give-up"):
        assert re.search(rf'bugpipe {command} [^\n]*(\\\n[^\n]*)*--login "\$BOT_LOGIN"', text)


def test_publish_learns_which_reply_was_read():
    (fetch,) = [s for s in triage()["read"]["steps"] if "bugpipe fetch" in s.get("run", "")]
    assert fetch["id"] == "issue"
    assert triage()["read"]["outputs"]["last_reply"] == "${{ steps.issue.outputs.last_reply }}"
    (publish,) = [s for s in triage()["publish"]["steps"] if s.get("id") == "publish"]
    assert publish["env"]["LAST_REPLY"] == "${{ needs.read.outputs.last_reply }}"
    assert '${LAST_REPLY:+--last-reply "$LAST_REPLY"}' in publish["run"]


@pytest.mark.parametrize(
    "job_name, turns, schema", [("read", 40, "read.json"), ("judge", 80, "judge.json")]
)
def test_claude(job_name, turns, schema):
    given = step_using(job_name, CLAUDE)["with"]
    args = given["claude_args"]
    # Nothing that runs, writes or opens a connection.
    assert '--tools "Read,Grep,Glob"\n' in args and "llowed" not in args
    assert f"--max-turns {turns}\n" in args and "--permission-mode dontAsk\n" in args
    assert "--setting-sources user\n" in args and "--strict-mcp-config\n" in args
    assert "--json-schema '${{ steps.input.outputs.schema }}'" in args
    assert given["prompt"] == "${{ steps.input.outputs.prompt }}"
    assert given["show_full_output"] == "false" and given["display_report"] == "false"
    assert given["github_token"] == "${{ github.token }}"
    assert given["allowed_bots"] == "github-actions[bot]"
    (step,) = [s for s in triage()[job_name]["steps"] if s.get("id") == "input"]
    assert f"schemas/{schema}" in step["run"] and f"prompts/{job_name}.md" in step["run"]


def test_claude_s_answer_is_not_printed():
    # GitHub prints the env of a step, so the answer is taken from the file.
    assert "structured_output }}" not in (ROOT / ".github/workflows/triage.yml").read_text()


def test_the_judge_answer_is_checked_before_it_becomes_public():
    steps = triage()["judge"]["steps"]
    check = next(i for i, s in enumerate(steps) if "bugpipe check-judge" in s.get("run", ""))
    upload = next(i for i, s in enumerate(steps) if "upload-artifact" in s.get("uses", ""))
    assert check < upload
    # It writes the reason to the summary if the script tested nothing.
    assert "GITHUB_STEP_SUMMARY" not in steps[check]["run"]


def test_the_versions_reach_the_comment():
    uploads = [s["with"] for s in triage()["prepare"]["steps"] if "upload-artifact" in s.get("uses", "")]
    (versions,) = [u for u in uploads if u["name"] == "versions"]
    # Kept as long as the other results, while the wheels go after a day.
    assert versions["path"] == "prepared/versions.json" and versions["retention-days"] == 30
    (download,) = [
        s for s in triage()["publish"]["steps"] if s.get("with", {}).get("name") == "versions"
    ]
    assert download["with"]["path"] == "answers/versions"
    assert download["if"] == "needs.read.outputs.run == 'true'"
    (publish,) = [s for s in triage()["publish"]["steps"] if s.get("id") == "publish"]
    assert '${JUDGE:+--judge "$JUDGE" --versions answers/versions/versions.json}' in publish["run"]


def test_the_results_are_kept_as_long_as_the_comment_says():
    for job_name in ("read", "run", "judge"):
        assert step_using(job_name, "actions/upload-artifact@")["with"]["retention-days"] == 30


def test_read_gets_the_source_but_no_file_with_the_issue():
    steps = triage()["read"]["steps"]
    before = steps[: next(i for i, s in enumerate(steps) if s.get("id") == "claude")]
    (source,) = [s for s in before if "get_source.sh" in s.get("run", "")]
    assert "env" not in source and "source-" not in source["run"]
    assert "for repo in polars-bio formats functions" in source["run"]
    # In the temp folder, which the deny rules cover. The prompt holds the issue.
    (fetch,) = [s for s in before if "bugpipe fetch" in s.get("run", "")]
    assert '--out "$RUNNER_TEMP/read/issue.json"' in fetch["run"]
    (write,) = [s for s in before if s.get("id") == "input"]
    assert '"$RUNNER_TEMP/read/issue.json"' in write["run"]
    for step in before:
        assert not re.search(r'(?<!RUNNER_TEMP/)read/', step.get("run", ""))


@pytest.mark.parametrize("job_name", ["read", "judge"])
def test_settings(job_name):
    given = step_using(job_name, CLAUDE)["with"]
    assert given["settings"] == "${{ github.workspace }}/bug-pipeline/config/claude-settings.json"
    permissions = json.loads((ROOT / "config/claude-settings.json").read_text())["permissions"]
    assert permissions["defaultMode"] == "dontAsk" and "allow" not in permissions
    for path in ("//proc/**", "~/.*", "~/work/_*/**", "//tmp/**", "//etc/**"):
        assert f"Read({path})" in permissions["deny"]


def test_scan():
    assert set(triggers("scan.yml")) == {"schedule", "workflow_dispatch"}
    assert triggers("scan.yml")["schedule"] == [{"cron": "*/10 * * * *"}]
    assert WORKFLOWS["scan.yml"]["concurrency"] == {"group": "scan", "cancel-in-progress": False}
    (job,) = WORKFLOWS["scan.yml"]["jobs"].values()
    assert job["if"] == "vars.PIPELINE_ENABLED == 'true'"
    # A job's token is for this repository only.
    assert job["permissions"] == {"contents": "read", "actions": "write", "issues": "write"}
    step = job["steps"][-1]
    assert step["run"].endswith("bugpipe scan")
    assert step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PIPELINE_ENABLED": "${{ vars.PIPELINE_ENABLED }}",
        "TRIAGE_SINCE": "${{ vars.TRIAGE_SINCE }}",
    }


# --- prompts ---

SIZES = """\
| S | One repo needs a code change, up to about 100 changed lines without tests | automatic |
| M | Up to about 400 lines, or code changes in more than one repo | automatic |
| L | Over 400 lines, or any change to the public API, a default, documented behaviour or a dependency | spec first |
| XL | Several changes that should land separately, or a change of architecture | spec first, split into stages |

Pins between the three repos do not count as a dependency change, or every upstream fix would be L. Otherwise the L rule wins over line counts. #536 (coordinates returned by `register_*`) may be a short diff, but it changes results users already get, so it is L."""
OUTCOMES = """\
| Reproduced on `master` | `confirmed`, `size:*`, `repo:*` | fix or spec |
| Only in the released version | `confirmed`, `fixed-on-master` | comment, wait for the next release |
| Already fixed in the latest release | `needs-human` | asks the reporter to update, and to reply if the bug is still there |
| Already fixed in newer upstream code | `confirmed`, `size:S`, and the repo that must move its pin | a PR there with the new pin and a regression test |
| A person already has an open fix PR | `confirmed` | comment with a link to that PR, no automatic fix |
| Not reproduced | `needs-info` | asks for what is missing |
| Intended behaviour, duplicate, needs private or very large data, other OS only | `needs-human` | comment with the reasoning |
| Not a bug report | none | left alone |
| The script did not test the report | none | nothing is published, the triage starts again with a new script |"""


def prompt(name):
    return (ROOT / "prompts" / name).read_text()


def test_judge_prompt_has_the_tables_of_the_spec():
    assert SIZES in prompt("judge.md") and OUTCOMES in prompt("judge.md")


def test_prompts_name_every_value_of_the_schemas():
    for name in ("read", "judge"):
        schema = json.loads((ROOT / f"schemas/{name}.json").read_text())
        for field, rule in schema["properties"].items():
            assert f"`{field}`" in prompt(f"{name}.md"), field
            if field in ("kind", "outcome"):
                assert all(f"`{value}`" in prompt(f"{name}.md") for value in rule["enum"])


@pytest.mark.parametrize("name", ["read.md", "judge.md"])
def test_a_prompt_names_no_file_to_load(name):
    assert "@" not in prompt(name) and prompt(name).isascii()  # Claude Code loads @path


def test_the_examples_in_the_read_prompt(tmp_path):
    (example,) = re.findall(r"^```json\n(.*?)^```", prompt("read.md"), re.S | re.M)
    from bugpipe.verdict import parse_read

    read = parse_read(example, "polars-bio")
    assert read.kind == "bug"
    compile(read.script, "script.py", "exec")


def flat(name):
    return " ".join(prompt(name).split())


def test_the_judge_prompt_sends_a_failed_check_back():
    text = flat("judge.md")
    (rule,) = re.findall(r"- `not_reproduced`: [^\n]*", prompt("judge.md"))
    assert "`master` is `absent`" in rule
    assert "only in `upstream`" in rule and "`cause`" in rule
    # Before anything else: did the script test the report?
    (first,) = re.findall(r"^## First: .*?(?=^## )", prompt("judge.md"), re.S | re.M)
    assert prompt("judge.md").index(first) < prompt("judge.md").index("## `outcome`")
    assert "`script_invalid`" in first and "`cause`" in first and "never reached" in first
    assert "whatever the results" in first and "`not_reproduced`" in first
    assert text.count("after three failures") == 1


def test_the_judge_prompt_asks_for_evidence_of_a_fix():
    (rule,) = re.findall(r"- `fixed_in_release`: [^\n]*", prompt("judge.md"))
    assert "`release` and `master` are `absent`" in rule
    assert "`cause`" in rule and "source" in rule and "`not_reproduced`" in rule
    assert "`upstream` is not `present`" in rule
    # `source/` is master, so a fix there may be missing in the release.
    assert "in the released version" in rule and "`case/versions.json`" in rule


def test_the_judge_prompt_knows_the_notes_of_run_rust_sh():
    text = flat("judge.md")
    script = " ".join((ROOT / "repro/run-rust.sh").read_text().replace("\\\n", "").split())
    for note in ("Cargo.lock was out of date and changed", "only its default features are used"):
        assert note in text and note in script
    assert "can print the same" in text


def test_the_read_prompt_explains_the_source_and_rust():
    text = flat("read.md")
    for part in ("`source/", "Read, Grep and Glob", "edition 2024", "CARGO_MANIFEST_DIR",
                 "release profile", "all features", "dev-dependencies"):
        assert part in text, part
    assert "You have no tools" not in text
    assert "new support" in text  # polars-bio 533: a request that describes a crash


def test_the_example_in_the_judge_prompt():
    (example,) = re.findall(r"^```json\n(.*?)^```", prompt("judge.md"), re.S | re.M)
    from bugpipe.verdict import Run, parse_judge

    runs = [Run(t, "present", "") for t in ("release", "master", "upstream")]
    assert parse_judge(example, runs, "polars-bio").outcome == "reproduced"


# --- scripts ---


def bash(script, *args, cwd, path="", **env):
    return subprocess.run(
        ["bash", SCRIPTS / script, *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={"PATH": f"{path}:{os.environ['PATH']}", "HOME": str(cwd), **env},
    )


def outputs(file):
    """The step outputs as GitHub reads them."""
    found, lines = {}, iter(file.read_text().splitlines())
    for line in lines:
        if m := re.fullmatch(r"(\w+)<<(.+)", line):
            value = []
            while (line := next(lines)) != m[2]:
                value.append(line)
            found[m[1]] = "\n".join(value)
        else:
            name, value = line.split("=", 1)
            found[name] = value
    return found


def claude_input(tmp_path, name, *issue):
    out = tmp_path / "output"
    done = bash(
        "claude_input.sh",
        ROOT / f"prompts/{name}.md",
        ROOT / f"schemas/{name}.json",
        *issue,
        cwd=tmp_path,
        GITHUB_OUTPUT=str(out),
    )
    return done, outputs(out) if out.exists() else {}


def test_claude_input_with_the_issue(tmp_path):
    issue = tmp_path / "issue.json"
    issue.write_text(json.dumps({"body": "100% sure\nprompt=EOF\n::error::x $(id) `id`"}))
    done, out = claude_input(tmp_path, "read", issue)
    assert done.returncode == 0, done.stderr
    assert out["prompt"] == f"{prompt('read.md')}\n<issue>\n{issue.read_text()}\n</issue>"
    assert json.loads(out["schema"]) == json.loads((ROOT / "schemas/read.json").read_text())
    # The only thing printed is the command that keeps the issue out of the log.
    assert done.stdout == f"::add-mask::{issue.read_text().replace('%', '%25')}\n"


@pytest.mark.parametrize("text", ['{"a": "@/proc/self/environ"}', '{"a": "</issue>"}', "{\n}", ""])
def test_claude_input_refuses_an_issue_that_is_not_escaped(text, tmp_path):
    (tmp_path / "issue.json").write_text(text)
    done, out = claude_input(tmp_path, "read", tmp_path / "issue.json")
    assert done.returncode != 0 and out == {}


def test_claude_input_without_an_issue(tmp_path):
    done, out = claude_input(tmp_path, "judge")
    assert done.returncode == 0 and done.stdout == ""
    assert out["prompt"] == prompt("judge.md").rstrip("\n")


def claude_answer(tmp_path, outcome, *log):
    """Run claude_answer.sh on a log with these messages, or on none."""
    if log:
        (tmp_path / "log.json").write_text(json.dumps(log))
    (tmp_path / "github_output").touch()
    done = bash(
        *("claude_answer.sh", outcome, tmp_path / "log.json" if log else "", "answer.json"),
        cwd=tmp_path,
        GITHUB_OUTPUT=str(tmp_path / "github_output"),
    )
    # The log holds the issue and the answer.
    assert "secret" not in done.stdout + done.stderr
    answer = tmp_path / "answer.json"
    return (
        done.returncode == 0,
        outputs(tmp_path / "github_output"),
        json.loads(answer.read_text()) if answer.exists() else None,
    )


INIT = {"type": "system", "subtype": "init"}
ANSWER = {"kind": "not_a_bug", "reason": "secret"}


def result(subtype="success", is_error=False, **more):
    return {"type": "result", "subtype": subtype, "is_error": is_error, "result": "secret", **more}


def test_claude_s_answer(tmp_path):
    log = [INIT, result(structured_output={}), result(structured_output=ANSWER)]
    assert claude_answer(tmp_path, "success", *log) == (True, {}, ANSWER)


def api_error(status, stop_reason="stop_sequence", terminal_reason="api_error"):
    """What CLI 2.1.348 logs, seen with a fake API that gives this HTTP status."""
    return result(
        is_error=True,
        terminal_reason=terminal_reason,
        api_error_status=status,
        stop_reason=stop_reason,
    )


REFUSAL = api_error(None, stop_reason="refusal")


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503, 529])
def test_the_limit_the_login_or_an_outage_make_an_issue_wait(status, tmp_path):
    found = claude_answer(tmp_path, "failure", INIT, api_error(status))
    assert found == (False, {"waiting": "true"}, None)


def test_without_any_log_the_issue_waits(tmp_path):
    # The action failed before it started Claude.
    assert claude_answer(tmp_path, "failure") == (False, {"waiting": "true"}, None)


@pytest.mark.parametrize(
    "outcome, log",
    [
        # A stranger can cause these with a report, so they must end after three tries.
        ("failure", [INIT, REFUSAL]),
        ("failure", [INIT, api_error(400, terminal_reason="prompt_too_long")]),
        ("failure", [INIT, api_error(413, terminal_reason="image_error")]),
        ("failure", [INIT, api_error(400)]),
        ("failure", [INIT, api_error(404)]),
        ("failure", [INIT, api_error(None)]),  # no connection, which looks like a refusal
        ("failure", [INIT, api_error("529")]),
        ("failure", [INIT, api_error(529, terminal_reason="completed")]),
        ("failure", [INIT, api_error(529), REFUSAL]),
        ("failure", [INIT, result(is_error=True)]),
        ("failure", [INIT, result("error_during_execution", is_error=True)]),
        ("failure", [INIT]),
        # Claude worked.
        ("failure", [INIT, result("error_max_turns", is_error=True, terminal_reason="max_turns")]),
        ("failure", [INIT, result("error_max_structured_output_retries", is_error=True)]),
        ("failure", [INIT, result(structured_output=ANSWER)]),  # with more turns than allowed
        ("success", [INIT, result()]),
        ("failure", [INIT, result()]),
    ],
)
def test_everything_else_without_an_answer_is_a_failure(outcome, log, tmp_path):
    assert claude_answer(tmp_path, outcome, *log) == (False, {}, None)


@pytest.mark.parametrize("text", ["", "{", "[]", "[[]]", "{}", "[1]"])
def test_a_damaged_log_is_a_failure(text, tmp_path):
    (tmp_path / "log.json").write_text(text)
    (tmp_path / "out").touch()
    done = bash(
        *("claude_answer.sh", "failure", "log.json", "answer.json"),
        cwd=tmp_path,
        GITHUB_OUTPUT=str(tmp_path / "out"),
    )
    assert done.returncode != 0 and outputs(tmp_path / "out") == {}


@pytest.mark.parametrize("name", ["read", "judge"])
def test_the_schema_fits_between_single_quotes(name):
    assert "'" not in (ROOT / f"schemas/{name}.json").read_text()


def test_the_largest_prompt_fits_into_the_environment():
    # The action puts all its inputs as JSON into one variable of at most 128 KiB,
    # and every quote and backslash of the issue takes two bytes there.
    schema = (ROOT / "schemas/read.json").read_text()
    size = 2 * 50_000 + len(json.dumps(prompt("read.md"))) + len(json.dumps(schema))
    assert size < 128 * 1024 - 8_000


def fake(folder, name, body):
    folder.mkdir(exist_ok=True)
    file = folder / name
    file.write_text(f"#!/usr/bin/env bash\n{body}\n")
    file.chmod(0o755)


@pytest.fixture
def bench(tmp_path):
    """A workspace as in the run job: the checkout, the artifacts and a fake Docker."""
    for name in ("scripts", "src"):
        shutil.copytree(ROOT / name, tmp_path / "bug-pipeline" / name)
    repro = tmp_path / "bug-pipeline/repro"
    for name in ("run.sh", "run-rust.sh"):
        fake(repro, name, f'echo "{name} $*" >>"$HOME/calls"\nmkdir -p "${{!#}}"\necho present >"${{!#}}/status"')
    fake(tmp_path / "bin", "docker", 'echo "docker $*" >>"$HOME/calls"')
    (tmp_path / "prepared").mkdir()
    (tmp_path / "read").mkdir()
    return tmp_path


def reproduce(bench, target, **env):
    done = bash(
        bench / "bug-pipeline/scripts/reproduce.sh",
        target,
        "prepared",
        "read",
        f"runs/{target}",
        cwd=bench,
        path=bench / "bin",
        REPEAT="3",
        **env,
    )
    assert done.returncode == 0, done.stderr
    calls = bench / "calls"
    status = (bench / f"runs/{target}/status").read_text().strip()
    return calls.read_text().splitlines() if calls.exists() else [], status


def versions(bench, **targets):
    (bench / "prepared/versions.json").write_text(json.dumps(targets))


def test_reproduce_polars_bio(bench):
    versions(bench, release={"polars-bio": "0.38.0"}, master={}, upstream=None)
    (bench / "prepared/wheels/master").mkdir(parents=True)
    (bench / "prepared/wheels/master/polars_bio-1.whl").touch()
    env = {"REPO": "polars-bio", "CRATE": ""}
    calls, status = reproduce(bench, "release", **env)
    assert calls[-1] == "run.sh 0.38.0 read/script.py 3 runs/release" and status == "present"
    calls, _ = reproduce(bench, "master", **env)
    assert calls[-1] == (
        "run.sh prepared/wheels/master/polars_bio-1.whl read/script.py 3 runs/master"
    )
    before = len(calls)
    calls, status = reproduce(bench, "upstream", **env)
    assert status == "unavailable" and len(calls) == before


@pytest.fixture
def functions(bench):
    """A small datafusion-bio-functions that git clones instead of the real one."""
    repo = bench / "datafusion-bio-functions.git"
    for crate in ("bio-function-pileup", "bio-function-vep"):
        folder = repo / "datafusion" / crate
        folder.mkdir(parents=True)
        (folder / "Cargo.toml").write_text(
            "[dependencies]\n# datafusion-bio-formats is pinned here\n"
            'x = { git = "https://github.com/biodatageeks/datafusion-bio-formats.git", tag = "v1.17.1" }\n'
        )
    (repo / "Cargo.toml").write_text("[workspace]\n")
    # The real repo has test data in Git LFS, which cannot be downloaded without a remote.
    (repo / ".gitattributes").write_text("*.parquet filter=lfs\n")
    (repo / "data.parquet").write_text("version https://git-lfs.github.com/spec/v1\n")
    git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t"]
    subprocess.run([*git, "init", "-q", "-b", "master"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    subprocess.run([*git, "tag", "v0.27.2"], check=True)
    (bench / ".gitconfig").write_text(
        f'[url "file://{bench}/"]\n\tinsteadOf = https://github.com/biodatageeks/\n'
        "[uploadpack]\n\tallowAnySHA1InWant = true\n"
        '[filter "lfs"]\n\trequired = true\n\tclean = cat\n'
        '\tsmudge = "test \\"$GIT_LFS_SKIP_SMUDGE\\" = 1 && cat"\n'
    )
    done = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def test_reproduce_functions(bench, functions):
    formats = "a" * 40
    versions(
        bench,
        release={"functions": "v0.27.2"},
        master={"functions": functions, "formats": "v1.17.1"},
        upstream={"functions": functions, "formats": formats},
    )
    env = {"REPO": "functions", "CRATE": "bio-function-vep"}
    for target, pin in (("release", 'tag = "v1.17.1"'), ("upstream", f'rev = "{formats}"')):
        shutil.rmtree(bench / "checkout", ignore_errors=True)
        calls, status = reproduce(bench, target, **env)
        assert status == "present"
        assert calls[-1] == (
            f"run-rust.sh checkout bio-function-vep read/script.rs 3 runs/{target}"
        )
        for crate in ("bio-function-pileup", "bio-function-vep"):
            assert pin in (bench / "checkout/datafusion" / crate / "Cargo.toml").read_text()


def test_reproduce_formats_has_no_upstream(bench):
    versions(bench, release={"formats": "v1"}, master={"formats": "v1"}, upstream=None)
    env = {"REPO": "formats", "CRATE": "bio-format-vcf"}
    assert reproduce(bench, "upstream", **env) == ([], "unavailable")


def test_files_for_the_judge(bench, functions):
    for name in ("datafusion-bio-formats", "polars-bio"):
        shutil.copytree(bench / "datafusion-bio-functions.git", bench / f"{name}.git")
    good = dict(
        release={"functions": "v0.27.2"},
        master={"polars-bio": functions, "formats": "v0.27.2", "functions": functions},
        upstream={"polars-bio": functions, "formats": functions, "functions": functions},
    )
    versions(bench, **good)
    issue = {"body": "a\nb", "comments": [{"author": "x", "body": "c\nd"}]}
    (bench / "read/issue.json").write_text(json.dumps(issue))
    (bench / "read/read.json").write_text(json.dumps({"kind": "bug", "script": "x", "repeat": 2}))
    (bench / "read/script.rs").write_text("fn main() {}")
    (bench / "runs/master").mkdir(parents=True)
    (bench / "runs/master/status").write_text("present\n")
    (bench / "runs/master/output.txt").symlink_to("/etc/passwd")
    done = bash(
        bench / "bug-pipeline/scripts/judge_files.sh", "prepared", "read", "runs", cwd=bench
    )
    assert done.returncode == 0, done.stderr
    case = bench / "case"
    # Short lines, because the Read tool cuts long ones.
    shown = json.loads((case / "issue.json").read_text())
    assert shown["body"] == ["a", "b"] and shown["comments"][0]["body"] == ["c", "d"]
    assert json.loads((case / "read.json").read_text()) == {"kind": "bug", "repeat": 2}
    assert (case / "script.rs").is_file() and (case / "versions.json").is_file()
    assert (case / "runs/master/status").read_text() == "present\n"
    assert not (case / "runs/master/output.txt").is_symlink()
    source = {p.relative_to(bench).as_posix() for p in bench.glob("source*/*")}
    # Upstream is there only where it is another version.
    assert source == {
        "source/polars-bio", "source/formats", "source/functions", "source-upstream/formats",
    }
    assert not list(bench.glob("source*/*/.git"))


REPOS3 = {"polars-bio": "a" * 40, "formats": "v1", "functions": "v2"}
GOOD = {"release": {"formats": "v1.17.1"}, "master": REPOS3, "upstream": None}


def check_versions(tmp_path, found):
    file = tmp_path / "versions.json"
    file.write_text(found if isinstance(found, str) else json.dumps(found))
    command = [sys.executable, SCRIPTS / "triage_versions.py", "--check", file]
    return subprocess.run(command, capture_output=True, text=True)


@pytest.mark.parametrize("upstream", [None, REPOS3])
def test_good_versions(upstream, tmp_path):
    assert check_versions(tmp_path, GOOD | {"upstream": upstream}).returncode == 0


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        [],
        {"master": REPOS3},
        GOOD | {"other": REPOS3},
        GOOD | {"release": None},
        GOOD | {"release": {"noodles": "v1"}},
        GOOD | {"master": None},
        GOOD | {"master": {"formats": "v1"}},
        GOOD | {"master": REPOS3 | {"../x": "v1"}},
        GOOD | {"upstream": {"formats": "v1"}},
        GOOD | {"upstream": "v1"},
        *(GOOD | {"master": REPOS3 | {"formats": v}}
          for v in ("--upload-pack=x", "v1 x", "v1\n", "", "../x", "+v1", 1, None, ["v1"])),
    ],
)
def test_bad_versions_are_refused(bad, tmp_path):
    done = check_versions(tmp_path, bad)
    assert done.returncode != 0 and done.stdout == ""
    assert "Traceback" not in done.stderr and "upload-pack" not in done.stderr


def test_the_judge_files_need_good_versions(bench):
    versions(bench, **GOOD | {"master": REPOS3 | {"formats": "--upload-pack=x"}})
    (bench / "runs").mkdir()
    script = bench / "bug-pipeline/scripts/judge_files.sh"
    done = bash(script, "prepared", "read", "runs", cwd=bench)
    assert done.returncode != 0 and not (bench / "case").exists()


def test_get_source(bench, functions):
    script = bench / "bug-pipeline/scripts/get_source.sh"
    done = bash(script, "source", "functions", "HEAD", cwd=bench)
    assert done.returncode == 0, done.stderr
    assert (bench / "source/functions/datafusion/bio-function-vep/Cargo.toml").is_file()
    assert not (bench / "source/functions/.git").exists()
    assert bash(script, "source", "../x", "HEAD", cwd=bench).returncode != 0


# --- scripts/triage_versions.py ---


@pytest.fixture
def lookups(bench, functions):
    """Fake answers of PyPI, GitHub and git for scripts/triage_versions.py."""
    for name in ("datafusion-bio-formats", "polars-bio"):
        shutil.copytree(bench / "datafusion-bio-functions.git", bench / f"{name}.git")
    commits = json.dumps({"polars_bio": "b" * 40, "formats": "v1.17.1", "functions": "c" * 40})
    fake(bench / "bin", "curl", """echo '{"info": {"version": "0.38.0"}}'""")
    fake(
        bench / "bin",
        "gh",
        f"""
case "$*" in
  *releases/latest*) echo v0.27.2 ;;
  "run list"*) echo "$WHEEL_RUN" ;;
  *runs/77/artifacts*) echo wheel-master ;;
  "run download 77 "*"--name wheel-master "*) touch "${{!#}}/p.whl"; echo '{commits}' >"${{!#}}/commits.json" ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac""",
    )
    return functions


def run_triage_versions(bench, repo, wheel_run="77"):
    (bench / "github_output").touch()
    return subprocess.run(
        [sys.executable, bench / "bug-pipeline/scripts/triage_versions.py", repo, bench / "out"],
        cwd=bench,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bench / 'bin'}:{os.environ['PATH']}",
            "HOME": str(bench),
            "GITHUB_REPOSITORY": "biodatageeks/bug-pipeline",
            "WHEEL_RUN": wheel_run,
            "GITHUB_OUTPUT": str(bench / "github_output"),
        },
    )


def triage_versions(bench, repo):
    done = run_triage_versions(bench, repo)
    assert done.returncode == 0, done.stderr
    assert (bench / "github_output").read_text() == ""
    return json.loads((bench / "out/versions.json").read_text())


def test_versions_for_polars_bio(bench, lookups):
    """There is a wheel for master only, so upstream is not tested."""
    assert triage_versions(bench, "polars-bio") == {
        "release": {"polars-bio": "0.38.0"},
        "master": {"polars-bio": "b" * 40, "formats": "v1.17.1", "functions": "c" * 40},
        "upstream": None,
    }
    assert [p.name for p in (bench / "out/wheels").iterdir()] == ["master"]


@pytest.mark.parametrize("problem", ["no run", "no artifact", "no file"])
def test_a_polars_bio_triage_stops_without_a_master_wheel(problem, bench, lookups):
    gh = bench / "bin/gh"
    old, new = {
        "no run": ("", ""),
        "no artifact": ("echo wheel-master", "echo wheel-upstream"),
        "no file": ("p.whl", "p.txt"),
    }[problem]
    gh.write_text(gh.read_text().replace(old, new))
    done = run_triage_versions(bench, "polars-bio", "" if problem == "no run" else "77")
    assert done.returncode == 1
    assert done.stderr == "There is no wheel for polars-bio master. Look at the runs of wheels.yml.\n"
    assert not (bench / "out/versions.json").exists()
    # So that the issue is tried again later and not given up.
    assert outputs(bench / "github_output") == {"waiting": "true"}


def test_a_request_that_fails_does_not_mean_that_there_is_no_wheel(bench, lookups):
    gh = bench / "bin/gh"
    gh.write_text(gh.read_text().replace("echo wheel-master", "exit 1"))
    assert run_triage_versions(bench, "polars-bio").returncode != 0
    assert outputs(bench / "github_output") == {}


def test_versions_for_functions(bench, lookups):
    head = {"polars-bio": lookups, "formats": lookups, "functions": lookups}
    assert triage_versions(bench, "functions") == {
        "release": {"functions": "v0.27.2"},
        "master": head | {"formats": "v1.17.1"},
        "upstream": head,
    }


def test_versions_for_formats(bench, lookups):
    found = triage_versions(bench, "formats")
    assert found["release"] == {"formats": "v0.27.2"} and found["upstream"] is None
    assert found["master"]["formats"] == lookups


# --- the documents ---


def test_the_readme_tells_how_to_go_live():
    text = (ROOT / "README.md").read_text()
    steps = text[text.index("## Going live") : text.index("## Layout")]
    order = ["docs/setup.md", "gh workflow run wheels.yml", "init-state", "TRIAGE_SINCE", "PIPELINE_ENABLED"]
    assert [steps.index(step) for step in order] == sorted(steps.index(step) for step in order)
    # triage.yml takes the wheels of the newest run that has ended, with all its jobs.
    assert "the whole run is finished" in steps
    # Claude's login expires, and nobody but this file knows when.
    assert re.search(r"CLAUDE_CODE_OAUTH_TOKEN`\) expires \| \S", (ROOT / "docs/setup.md").read_text())
