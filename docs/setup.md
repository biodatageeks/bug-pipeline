# Setup

Every setting the pipeline needs outside the code, as made on 2026-12-17. No secret value belongs in this file.

## GitHub App

`biodatageeks-bug-pipeline` (app id 6262214), without a webhook. It writes the comments and labels, so that they do
not appear under a person's name.

- Repository permissions: Contents, Issues, Pull requests and Checks: read and write. Actions and Commit statuses: read.
- No Workflows permission: the pipeline must not change workflow files.
- Installed on selected repositories only: `bug-pipeline`, `polars-bio`, `datafusion-bio-formats` and
  `datafusion-bio-functions`.

## This repository

| Kind | Name | Value |
| --- | --- | --- |
| Secret | `PR_APP_ID` | the id of the App |
| Secret | `PR_APP_KEY` | a private key of the App |
| Secret | `CLAUDE_CODE_OAUTH_TOKEN` | made with `claude setup-token`, used only here |
| Secret | `CODEX_REQUEST_TOKEN` | a user token of the App `biodatageeks-codex-request`, for the maintainer's account, see "Codex" |
| Variable | `PIPELINE_ENABLED` | `false`; only `true` lets the pipeline start work |
| Variable | `FIXES_ENABLED` | not set yet; only `true` lets the scan start new sets of fixes |
| Variable | `TRIAGE_SINCE` | not set yet; a UTC time, older issues are left alone |

| Date | Value |
| --- | --- |
| Claude's login (`CLAUDE_CODE_OAUTH_TOKEN`) expires | not recorded yet |

Make a new login and set the secret before that date, then change the date here. After it, no triage gets an answer from
Claude: the reports wait, and after 24 hours `scan.yml` opens the issue "Triage is stuck" in this repository.

The workflow token is read-only by default. Each job asks for the rights it needs.

Set a secret with `gh secret set NAME -R biodatageeks/bug-pipeline`, which asks for the value, so that it does not end
up in the history of the shell. To replace the App's key, make a new one in the App's settings, set the secret, and
delete the old key there.

The secrets exist in this repository only, never in the three source repositories.

## The three source repositories

- Labels, the same in all three: `confirmed`, `needs-info`, `fixed-on-master`, `needs-human`, `pipeline:skip`,
  `accept:review`, `size:S`, `size:M`, `size:L`, `size:XL`, `repo:polars-bio`, `repo:formats`, `repo:functions`.
- `master` of `datafusion-bio-formats` is protected: one approval, no force push, no deletion. Admins can bypass it.
  Its release workflow pushes the version change to `master` with the workflow's own token, and that push is now refused.
- No workflow of the pipeline is stored there. Issues and new commits are found by `scan.yml` in this repository.

## What starts the scans

Home Assistant on the maintainer's Raspberry Pi starts `scan.yml` every 10 minutes through `workflow_dispatch`, because
GitHub's timers are many hours late for this organization. Its fine-grained token has only Actions: read and write, and
only on this repository. GitHub's own timer in `scan.yml` is the fallback.

`wheels.yml` has no timer. The scan starts it when it is needed, so nothing is built while the pipeline is switched off.

## The status for a dashboard

The job `status` of `scan.yml` writes `status.json` on the branch `state`. It needs no setup and no secret: the file is
made at the first scan, and everybody can read it. GitHub caches it for about 5 minutes.

What a reader must know:

- The titles are written by strangers. Invisible characters are removed, but a reader must escape the titles, and must
  check an address before it opens it. A title can be empty, so show the number too.
- `waiting` has at most 20 items. The numbers in `repos.*.waiting` are not cut.
- The item with the action `stuck` is an issue of this repository. Its `repo` is `bug-pipeline`, which is no key of
  `repos`, so no number there counts it. It is always the first item.
- `updated` is the time of the last write and not of the last scan. Without a change it can be about an hour old while
  the scans run normally.
- `enabled` is the stop switch.

From a shell, use `bugpipe status --out`. Without `--out` the command refuses to write if `PIPELINE_ENABLED` is not set,
because it would tell everybody that the pipeline is switched off. With `--out`, `enabled` is `false` then.

## Codex

Code review is switched on for this repository in the Codex settings. Codex reviews when the maintainer asks, but refuses
the App, see [check-results.md](check-results.md). Triage does not use Codex.

So `review.yml` asks Codex with `CODEX_REQUEST_TOKEN`. How it is made:

- The App `biodatageeks-codex-request`, installed on the four repositories, with Issues: write and Pull requests: write.
  Device Flow is off in its settings.
- The secret is a user-to-server token of this App for the maintainer's account: the maintainer authorizes the App, and
  the token acts in the maintainer's name, through the App.

**Warning.** With Pull requests: write this token can approve, edit and close PRs in the maintainer's name, and an
approval of the maintainer is what protects `master` of formats. So it stays in its one job: the job `codex` of
`review.yml`, which checks out nothing, runs no AI and no code of a PR, and makes one call for each PR, the comment
`@codex review`. Only admins may merge into `master` of the three source repositories. Never give the token to another
job, and replace it at once if it may have leaked.

Codex never reviews by itself here: not when a PR is opened, not after new commits, not when the App marks a draft as
ready (`docs/check-results.md`, section 9). So the pipeline asks once for each new head of a PR, and once more if there is no
answer. Labels set or removed with this token do not count as the maintainer's: the pipeline reads who did it from the
REST events of the issue, where GitHub names the App (`performed_via_github_app`); GraphQL shows the maintainer. Its slug
is `request_app` in `config/pipeline.toml`.

When a finding was repaired, Codex's next review says "Didn't find any major issues", but leaves its threads open. Then,
and only then, the job `sets-steps` of `scan.yml` resolves Codex's threads of older commits, with the PR App's key, and
records them in the set (`resolved`).

The job `admit` of `fix.yml` also makes an App token with only `actions: read`, for the repos of the PRs. `fix-admit` reads with it the logs of failed CI jobs (`LOG_TOKEN`), as the token of the workflow has no access to them. The job runs no code of a fix and no AI.

## Fixes

A set of fixes is one issue with one PR in each repo that the fix changes. The job `sets` of `scan.yml` decides its next
step, starts `fix.yml` and `review.yml`, and the jobs after it mark PRs as ready, hand a set over, or close it. The record is
`sets.json` on the branch `state`.

- Before the first set: run `uv run bugpipe init-state` once, with a `GH_TOKEN` that can write to this repository. It
  creates `sets.json` on the branch `state`, and any other record that is missing, and it leaves files that exist alone.
  Without `sets.json`, `fix-admit` stops with "there is no sets.json on the branch state".
- The scan starts new sets only if `FIXES_ENABLED` and `PIPELINE_ENABLED` are both `true`, for issues with `confirmed`
  and one of `size:S` and `size:M`, set by the App or a maintainer. A maintainer can start `fix.yml` by hand at any time;
  by default it is a dry run, which shows the PRs in its summary and pushes nothing.
- Limits (`config/pipeline.toml`): 3 sets in work, 8 open, 5 rounds, 2 rounds without progress, 10 fix rounds a day.
- When a set needs a person, the issue and the first PR get `needs-human`, and one comment on the issue says why. Then:
  remove `needs-human` to let it go on, add `accept:review` to overrule the reviews of the current commits, or close the
  PRs to end it. A label that somebody else removed is put back.
- A feature request in formats or functions that triage found broken or fixed upstream gets no fix round: its script is
  Rust, which a round cannot prove. `fix-admit` hands the issue over at once (`needs-human` and one comment, the job
  `refuse`, then `fix-refused` records it). If that fails, the set waits 6 hours and is tried again; no round is spent.
  Feature requests in polars-bio are fixed as before.
- If Claude gives no answer, the run is tried again every 6 hours, and after 24 hours `scan.yml` opens the issue
  "Fixes are stuck" here.
- The maintainer reviews and merges the PRs by hand, in the order formats, functions, polars-bio. Nothing is released by
  the pipeline.
- When a set ends, the App deletes its branch `bugfix/<repo>-<number>` in each repo, so that a later set for the issue
  can push. A branch stays if its PR is still open, or if its newest commit is not the pipeline's.

## Stop everything

```
gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body false
```

Then a scan starts nothing, also one that Home Assistant starts, and no wheels are built. Only `status.json` is still
written, so that a dashboard shows that the pipeline is switched off.

To keep the pipeline away from one issue, give that issue the label `pipeline:skip`.
