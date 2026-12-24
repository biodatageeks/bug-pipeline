# bug-pipeline

Triages bug reports for three repositories: `polars-bio`, `datafusion-bio-formats` and `datafusion-bio-functions`.

Status: triage is live since 2026-12-17 for issues opened after that. Older issues are only triaged when a maintainer starts it by hand. It writes comments and labels. Fixes are built (`fix.yml`, `review.yml`), but switched off until `FIXES_ENABLED` is set.

## How it works

`scan.yml` looks for new issues and starts `triage.yml` for each. Locked issues and issues with the label `pipeline:skip` are left alone. Home Assistant on the maintainer's Raspberry Pi starts a scan every 10 minutes. GitHub's timer is the fallback, because it is often many hours late.

The scan also starts `wheels.yml`, which builds the wheels of `polars-bio`, when the newest wheels are not of the newest commits of the three repositories, or are 5 days old. If a build failed, or gave no wheel for upstream, the same commits are built again after 6 hours.

After each scan, the job `status` writes `status.json` on the branch `state`: the numbers of the day, how many issues have which label, and what waits for a person. A dashboard can read it [without a login](https://raw.githubusercontent.com/biodatageeks/bug-pipeline/state/status.json). The job writes only if something has changed or the file is 50 minutes old, and if it fails, the scan is not affected. `updated` is the time of the last write, so a file that is over 90 minutes old is out of date. To see what it would write, without writing it:

```
uv run bugpipe status --out status.json
```

A triage has these jobs:

1. `admit` checks the stop switch and the daily limits and records the start on the branch `state`.
2. `read`: Claude reads the report and the source of the three repos, and writes a script that exits with 42 if the bug is there. If the last script for this report did not work, Claude gets it too, with its output on master and the reason of `judge`.
3. `prepare` finds the versions to test and gets the wheels that `wheels.yml` builds.
4. `run` starts the script in a container, against the latest release, master, and master with the newest upstream code.
5. `judge`: Claude first decides whether the script tested the report at all. If not, nothing is published, the reason is in the summary of the run, and the triage counts as failed. A requested feature that the source shows to be missing needs no such script if none could show it, for example other build settings of the wheels. Otherwise it reads the results and the source, also that of the latest release, and gives a verdict.
6. `publish` checks the verdict against the results, then writes a comment and the labels. A later result replaces the text of that comment. But if the reporter has replied since, or while the last triage was running, it goes into a new comment, because GitHub tells nobody about an edit, and the earlier comment is shortened to a link. Labels that a maintainer set before the first comment stay.
7. `finish` records the end. After three failures in a row, `give-up` hands the issue to a maintainer.

What happens next depends on how a triage ended:

| End | Next |
| --- | --- |
| Failed, also because Claude refused the report or found no answer | Tried again after 6 hours, at most three times in a row |
| No answer from Claude (limit, login, outage), or no wheel for master | Tried again every 6 hours and never given up. After 24 hours `scan.yml` opens an issue in this repository |
| Given up, but the job `give-up` failed | The same issue names the report |
| Closed, locked or given `pipeline:skip` meanwhile | Triaged again when it is open and not skipped |
| The comment asks for details, or says that the latest release has the fix | Triaged again when the reporter replies |

Every triage counts for the limits of the day. After a failure nobody has to wait: start `triage.yml` by hand, or start the failed jobs of the run again. An issue that was given up can be started by hand too, and then gets one more try.

Reports are written by strangers. So no job that runs Claude or the script has a token that can write, and no job that can write runs either of them.

Try it on an issue, without writing anything to it. The result is in the summary of the run:

```
gh workflow run triage.yml -f repo=polars-bio -f number=535
```

## Fixes

For a confirmed issue of size S or M, the job `sets` of `scan.yml` starts a set of fixes: one PR in each repo that the fix changes, in the order formats, functions, polars-bio. Each round:

1. `fix.yml`: `admit` checks the switches and the limits and records the round. `write`: Claude changes the code in a sandbox, with tools that can build and test but a token that only reads. Its patches and answer are checked before they are kept. `build` and `prove` run the script of the report and each new test without the fix and with it, in jobs without any secret. The `push-N` jobs, with the PR App's key, push the branch `bugfix/<repo>-<number>` and open or update draft PRs, also when the proof failed; cargo writes the lockfiles in `lock-N`, without a secret. The issue gets one comment once the first PR of the set is open. `evidence` shows the proof on the PRs, and `finish` records the result.
   If master got other pins or code in the meantime, so that GitHub cannot merge a PR of the set and starts no CI for it, `admit` carries the last patches over to the newest master. Before a round, Claude then starts from there, with conflict marks in the files that conflict. After a push, the scan starts `fix.yml` with `update`: the same proof and push without Claude, which does not count as a round. If the patch itself conflicts, a normal round follows; a conflict that no file can show goes to a person. So does an update that the checks refuse, at once and with the cause, as another try would end the same way.
2. `review.yml`: Claude reviews the PRs with tools that only read, and Codex is asked on each PR. The App answers Codex where Claude found its finding fixed, shows Claude's review on the first PR, and updates the evidence comment with the gates of that moment.
3. The scan starts the next round while there are findings, a failed proof or failed CI. Notes of a review count like blocking findings: a set is ready only when a review has neither. When all is green it marks the PRs as ready, which starts the full CI of polars-bio, and then tells the maintainer on the issue. A maintainer reviews them, and merges by hand or lets the pipeline do it, see [Landing](#landing). When the set ends (its PRs merged or closed, or its issue closed), the App deletes its branches, unless a PR is still open or somebody else pushed to them. If all PRs were merged, the issue gets `fixed-on-master` and stays open; the pipeline closes it when a release has the fix. For an issue of polars-bio that is a version of polars-bio on PyPI; for an issue of formats or functions, a release of that repo on GitHub (a tag such as v1.17.3) that has the merge of its PR there.

A feature request of size S or M can get a set too. The issue needs `enhancement` and `size:S` or `size:M` (both set by the App or an approver), no `confirmed`, and the label `approved:feature`, set by a name in `approvers`; the label of the App never counts. An issue with `confirmed` is always a bug, and a feature of size L or XL needs the proposal flow below. The set starts only if the newest readable triage judged the issue `feature_new`, with a script, and that script ended `present` on master (exit 42: the feature is missing). Otherwise the set is handed over once, with a comment that says the triage could not show on master that the feature is missing, and no round runs. Feature requests in formats and functions are refused as before, because their Rust scripts cannot prove a feature. The limits are those of bugs, the branch is `bugfix/<repo>-<number>`, and the comments say "feature" and "change".

A set that cannot go on gets `needs-human`, with one comment that says why: after 5 rounds, if a finding is still open after 2 more rounds, if the fix disputes all findings, if somebody else pushed, or if Claude gave up. Commits that the pipeline pushed in a run whose end was not recorded do not count as somebody else's: the next round pushes on top of them. See [docs/setup.md](docs/setup.md#fixes) for what a maintainer can do then.

Try a fix on an issue without pushing anything (the PRs are in the summary of the run):

```
gh workflow run fix.yml -f repo=polars-bio -f number=535
```

## One PR from proposal to implementation

For a polars-bio enhancement of size L or XL, use these labels in order.

| Label | Where | What happens |
| --- | --- | --- |
| `approved:spec` | Issue | Claude drafts an OpenSpec change on `spec/polars-bio-<number>`. Strict validation runs before publication. Codex reviews the PR and Claude revises it when there are findings. |
| `approved:implementation` | Same PR | A maintainer accepts the current proposal. After a clean Codex review the scan starts the ordinary feature flow. The first implementation push converts the PR to draft and keeps the approved spec and discussion. |
| `approved:merge` | Same PR, once ready | The normal landing checks and merge queue run on the completed feature. |

Leave the issue and PR open throughout. Keep `approved:spec` on the issue. If the
proposal changes before implementation starts, review the new commit and remove
and reapply `approved:implementation`. A proposal alone cannot pass the pipeline
merge check. See [setup](docs/setup.md#openspec-proposals) for limits and recovery.

## Landing

While the repository variable `LANDING_ENABLED` is `true`, a maintainer can let the pipeline merge a ready set: with the label `approved:merge` on its first PR. The scan then puts the PRs into the merge queues of their repos, one after another, and asks for the release of an upstream repo once its PR is merged. A PR that pins a commit never merges. `land.yml` first merges master into it and moves the pins to the releases: `merge` runs cargo without a secret, `push` checks the result with the PR App's key and pushes it, and then the proof runs again on the new commit. Every failure hands the set over with one comment. Without the variable the label does nothing, and maintainers merge by hand. The pipeline never releases polars-bio.

The same label on any other open PR to master that is not a draft, also of a fork, makes its check `bug-pipeline/approval` green and the scan puts it into the merge queue, if an approver added it after the newest commit was pushed. After a new commit an approver must add it again, and a PR that changes `.github/` needs an admin. A review approval by `biodatageek` counts as before; see [docs/setup.md](docs/setup.md#rulesets-and-the-merge-queue).

Landing needs rulesets in the three repos. With them a PR merges only through the queue, after CI and the checks that the scan reports on all open PRs; only admins can bypass them. [docs/setup.md](docs/setup.md#landing) says how to switch landing on, approve a set, stop a landing, and go on after a hand-over.

See the landing commit that a ready set would get from the newest releases, without pushing anything. The number is that of the issue:

```
gh workflow run land.yml -f repo=formats -f number=<number>
```

While `LANDING_ENABLED` is `true`, `bump.yml` follows the releases of formats, whoever made them. It opens one PR in functions that moves the formats pins to it. This PR needs no label, because the fixes in the release were approved already. So it merges only if it is exactly the commit that the pipeline made: the pins, their lockfile and nothing else, and if the release was made from master of formats. If master of functions gets the pins in another way first, the PR is closed. If it stops, its PR has `needs-human` and a comment; removing the label lets it go on. If it stops before it has a PR, an issue in this repository says so. See the commit that it would push, if functions is behind:

```
gh workflow run bump.yml
```

## Going live

1. Check that the secrets in [docs/setup.md](docs/setup.md) are there, and write down when Claude's login expires.
2. Enable the workflows and build the first wheels: `gh workflow enable scan.yml`, `gh workflow enable wheels.yml`, `gh workflow run wheels.yml`. Wait until the whole run is finished, not only its job `master`: a triage takes the wheels of the newest run that has ended. Without a wheel, every report about `polars-bio` waits. The next scan builds the wheels once more, because it does not know the commits of a build that was started by hand.
3. Run `uv run bugpipe init-state` once, with a `GH_TOKEN` that can write to this repository. It creates the empty records of runs and of sets of fixes; without them every triage stops with an error. Run it again to add a record that is missing.
4. Set the repository variable `TRIAGE_SINCE` to a UTC time such as `2026-12-17T12:00:00Z`. Older issues are left alone.
5. Set the repository variable `PIPELINE_ENABLED` to `true`. Any other value stops new work.
6. To let the pipeline merge, follow [The first landings](docs/setup.md#the-first-landings). Set `LANDING_ENABLED` only after the rulesets are on.

GitHub disables the timer of `scan.yml` after 60 days without activity. While the pipeline is switched on, `scan.yml` prevents that. After a long time off, start again at step 2, but leave out `init-state`.

## Layout

- `src/bugpipe/` - the Python package with the pipeline logic.
- `tests/` - unit tests for the package.
- `repro/` - runs a reproduction in locked-down containers, and the images for it: a Python script against polars-bio (`run.sh`), or a Rust program against a crate of the other two repositories (`run-rust.sh`). For a fix, it also runs one new test (`run-tests.sh`) and builds a wheel of polars-bio from changed sources (`build-wheel.sh`).
- `scripts/` - the steps of the workflows that are longer than a few lines.
- `prompts/` and `schemas/` - what Claude is asked, and the form of its answers.
- `evals/` - the trial on the issues in `triage.csv`: the last verdict of the pipeline next to the one the maintainer accepted. The last five rows are feature requests that wait for a live run. The maintainer looked at a table of verdicts from Claude and Codex and gave none of their own before. An empty cell means that the maintainer has not judged the last verdict. `fixes.csv` has a row for each finished set: the rounds and why there was more than one, the hours from the start to ready, the blocking findings of both reviewers in all rounds that were reviewed, what the maintainer changed or rejected, and for sets that landed by label the approval, the hours from it to the last merge, the releases and the hand-overs while landing. Rounds named as not recorded have no review text left in the history of the PR.
- `config/` - the limits (`pipeline.toml`), what Claude may not read (`claude-settings.json`), and the sandbox of the job that writes fixes (`fix-settings.json`).
- `.github/workflows/` - GitHub Actions workflows.

## Running the tests

Install [uv](https://docs.astral.sh/uv/), then:

```
uv run pytest -q
uv run actionlint
```

The tests that run real containers need Docker and a network connection. They build the images `bug-pipeline-repro`, `bug-pipeline-repro-pytest`, `bug-pipeline-repro-rust` and `bug-pipeline-repro-wheel`:

```
uv run pytest -m docker -q
```

Run strangers' scripts in CI and not on your laptop: a script in the container has network access and can reach services on your own machine.
