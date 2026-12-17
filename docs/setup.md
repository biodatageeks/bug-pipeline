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
| Variable | `PIPELINE_ENABLED` | `false`; only `true` lets the pipeline start work |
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
  `size:S`, `size:M`, `size:L`, `size:XL`, `repo:polars-bio`, `repo:formats`, `repo:functions`.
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

## Stop everything

```
gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body false
```

Then a scan starts nothing, also one that Home Assistant starts, and no wheels are built. Only `status.json` is still
written, so that a dashboard shows that the pipeline is switched off.

To keep the pipeline away from one issue, give that issue the label `pipeline:skip`.
