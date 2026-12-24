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
| Variable | `LANDING_ENABLED` | not set yet; only `true` lets the pipeline merge and release, see [Landing](#the-switch) |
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

These secrets exist in this repository only, never in the three source repositories. The key of the release App is the
other way round, see [Landing](#the-release-app).

## The three source repositories

- Labels, the same in all three: `confirmed`, `needs-info`, `fixed-on-master`, `needs-human`, `pipeline:skip`,
  `size:S`, `size:M`, `size:L`, `size:XL`, `repo:polars-bio`, `repo:formats`, `repo:functions`. Also `accept:review` and
  `approved:merge`, `approved:feature` and, on polars-bio, `approved:spec` and `approved:implementation`, see [Landing](#the-labels) and [Fixes](#fixes).
- `master` is protected in all three: one approval, no force push, and only admins may push. In formats and functions
  the release App may push too. The [rulesets](#rulesets-and-the-merge-queue) replace this.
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

**Warning.** With Pull requests: write this token can approve, edit and close PRs in the maintainer's name. So it stays
in its one job: the job `codex` of `review.yml`, which checks out nothing, runs no AI and no code of a PR, and makes one
call for each PR, the comment `@codex review`. It cannot merge, as it has no Contents: write. But an approval with it
looks like the maintainer's: GitHub does not name the App of a review. So approvals of this account (`request_user` in
`config/pipeline.toml`) do not count for `bug-pipeline/approval`. Never give the token to another job, and replace it at
once if it may have leaked.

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
- A feature request of size S or M gets a set too, if all of this holds: the issue has `enhancement` and `size:S` or
  `size:M`, set by the App or an approver, and no `confirmed` (an issue with `confirmed` is always a bug); and it has
  `approved:feature`, set by a name in `approvers`. The label of the App never counts. L and XL features use [OpenSpec proposals](#openspec-proposals).
  A set keeps the kind it started with. If an approved feature is later confirmed as a bug, the feature set keeps
  refusing. A maintainer can then build it by hand, or close the issue's set.
- **The proof of a feature.** A feature set starts only if the newest readable triage of the issue judged it
  `feature_new`, with a script, and that script ended `present` on master (exit 42: the feature is missing). Otherwise
  the set is handed over once (`needs-human`), with a comment that says the triage could not show on master that the
  feature is missing, and no round runs. The same holds if no triage can be read. The comment says that a maintainer
  can build the feature by hand, or re-run the triage; once a new triage shows the feature missing on master, removing
  `needs-human` lets the change go on, and without a new triage the answer is the same. A refused feature set
  (`needs-human`, no PR) still counts toward `sets_open` until the issue is closed, the same as a refused Rust set. The limits are shared with bugs, the branch is `bugfix/<repo>-<number>`, and
  the prompts of the fix and the review have a section "A feature request".
- Limits (`config/pipeline.toml`): 3 sets in work, 8 open, 5 rounds, 2 rounds without progress, 30 fix rounds a day.
  No progress is a finding that is still open after 2 more rounds, also if others were fixed; new findings in each round
  are progress. A finding of Codex keeps the id of its thread, and Claude's review keeps the id of its own that is still
  open. This holds since 2026-12-21: rounds recorded before count as progress.
- A set is ready only when the reviews have no finding left, also no note. This holds since 2026-12-20. A set that was
  ready before with notes goes back to draft by itself, with all its rounds. `accept:review` keeps the notes as they are.
  Bugs that were there before and are no part of the report are not findings: the review names them under `siblings`.
- When a set needs a person, the issue and the first PR get `needs-human`, and one comment on the issue says why and
  names the ways on that help in that state: remove `needs-human` to let it go on (and what must change first, if it
  would only stop again), add `accept:review` to overrule the reviews of the current commits (only if nothing but the
  reviews holds it up), or close the PRs to end it. A label that somebody else removed is put back.
- A feature set in formats or functions gets no fix round, whatever the triage found: its script is
  Rust, which a round cannot prove. `fix-admit` hands the issue over at once (`needs-human` and one comment, the job
  `refuse`, then `fix-refused` records it). If that fails, the set waits 6 hours and is tried again; no round is spent.
  Feature requests in polars-bio are fixed as before, if they have the proof above.
- If Claude gives no answer, the run is tried again every 6 hours, and after 24 hours `scan.yml` opens the issue
  "Fixes are stuck" here.
- When a set is ready, a maintainer merges its PRs by hand, in the order formats, functions, polars-bio, or lets the
  pipeline do it, see [Landing](#landing).
- A set in work follows `master`. If `master` gets other pins or code, so that GitHub cannot merge a PR of the set and
  starts no CI, the scan starts `fix.yml` with `update`. The PRs of the set then get a commit of the App that merges the
  newest `master`, and the proof, the evidence comment and the reviews are made again. This costs no round. If the fix
  itself conflicts with `master`, a normal round follows. It also works while `LANDING_ENABLED` is off, but not for a
  set that is ready already.
- When a set ends, the App deletes its branch `bugfix/<repo>-<number>` in each repo, so that a later set for the issue
  can push. A branch stays if its PR is still open, or if its newest commit is not the pipeline's.
- If all PRs of the set were merged, the issue gets `fixed-on-master` and stays open. The pipeline closes the issue with a
  comment and takes the label off when the newest release has the fix:
  - an issue of polars-bio: the newest version of polars-bio on PyPI;
  - an issue of formats or functions: the newest GitHub release (no draft, no pre-release) of that same repo, which must
    have the merge commit of the set's PR there. A release of polars-bio alone does not close it. A set without a PR in
    the issue's own repo waits for polars-bio as above.

  It leaves an issue alone that somebody closed, reopened after that, or took the label off.

### OpenSpec proposals

Create `approved:spec` and `approved:implementation` on polars-bio. Set both
`PIPELINE_ENABLED` and `FIXES_ENABLED` to `true`. The usual App, Claude and
Codex credentials suffice. Only direct label events by configured approvers count.

1. Add `approved:spec` to an open, unlocked polars-bio enhancement with a trusted
   `size:L` or `size:XL` label. The normal stop labels, a competing fix PR or
   `confirmed` prevent admission. The issue form may have set `enhancement`.
2. Run `gh workflow run spec.yml` on main or wait for the half-hourly schedule.
   Each run advances one proposal. Only Markdown for a single new change is
   allowed. Generated documents must pass strict OpenSpec validation. To seed a
   proposal yourself, validate it with `openspec validate <change> --strict --no-interactive`
   and open one non-draft PR from `spec/polars-bio-<issue>` to master in the same
   repository. Use `Refs #<issue>` in the description so the issue stays open.
3. Review the proposal and add `approved:implementation` on that PR. Leave
   `approved:spec` on the issue. The scan verifies the label after the last push,
   the original PR, a clean Codex review and a spec-only diff. Reapply the PR
   label after any proposal revision. An ambiguous or closed PR, an orphaned
   branch, a missing review or the configured commit limit requires inspection.
   Check the spec workflow log. A missing Codex request is retried automatically.
4. The normal scan records the PR number and approved commit in the feature set.
   Implementation uses the ordinary triage proof and M budget of 400 changed lines
   excluding tests, pins and lockfiles. The issue retains its L or XL label.
   Changes requiring another repository or a larger patch need a maintainer.
   Each push preserves the approved files. Claude and Codex review the implementation.
   Add `approved:merge` only after the PR is ready. The usual landing and release
   process follows. Do not downgrade the pipeline while proposal sets are active,
   since older versions discard the proposal commit and branch information.

## Landing

Landing means that the pipeline merges the PRs of an approved set, one after another, and releases formats and functions
after their merges. The job `sets` of `scan.yml` decides each step, so each step can take 10 minutes or more. Only a
maintainer changes Apps, rulesets, environments and variables; the pipeline never does. To switch landing on for the
first time, read this section once and then follow "The first landings" at its end.

### The release App

`biodatageeks-release` (app id 6299952) pushes the version change and the tag of a release to `master` of formats and
functions.

- Repository permissions: Contents: read and write, and nothing else. Installed on `datafusion-bio-formats` and
  `datafusion-bio-functions` only, not on polars-bio and not here.
- Its key exists only in the environment `release` of these two repositories, as the secrets `RELEASE_APP_ID` and
  `RELEASE_APP_KEY`. Only runs on `master` may use this environment. **Never put the key into bug-pipeline.**
- Only the job `publish` of `release.yml` there uses it. That job runs no code of the repository, and pushes only if
  nothing but version numbers changes.
- The pipeline has no part in this key: it only asks `release.yml` for a patch release, with the event
  `bug-pipeline-release`. A maintainer can start the same workflow by hand, also for a minor or major release.

To replace the key, make a new one in the App's settings, run this for both repositories, and delete the old key:

```
gh secret set RELEASE_APP_KEY -R biodatageeks/datafusion-bio-formats --env release
gh secret set RELEASE_APP_KEY -R biodatageeks/datafusion-bio-functions --env release
```

### Rulesets and the merge queue

A ruleset for `master` in each of the three repositories lets a PR merge only through the merge queue, and only with
these checks:

| Check | Reported by | Required in | Green when |
| --- | --- | --- | --- |
| `ci-ok` | GitHub Actions (app id 15368) | all three | CI of the repository is green |
| `bug-pipeline/approval` | the PR App (app id 6262214) | all three | see below |
| `bug-pipeline/pins` | the PR App (app id 6262214) | functions, polars-bio | no changed `Cargo.toml` takes formats or functions from a `rev` or a `branch`, only from a `tag` |

The scan reports the two checks of the App on each open PR to `master`, also while landing is switched off. It writes at
most 40 in one scan. `bug-pipeline/approval` is green for:

- A PR of somebody else, if an approver approved its newest commit in a review, and no approver asks for changes. After
  a new commit it needs a new approval. An approval by `request_user` does not count, see the warning
  [above](#codex), but this account can still ask for changes. So these PRs need the other approver, or an
  admin who merges them.
- Any PR that is not the pipeline's (of somebody else, of a fork, or an approver's own) and not a draft, if an
  approver added the label `approved:merge` after its newest commit was pushed. The newest `labeled` event of the
  label counts, so it must be the approver's own, not one through an App. The scan then puts the PR into the merge
  queue with the PR App, once, and its queue commit gets the check too. When the newest commit was pushed is the
  newest of its commit time, a force push, and the runs of `pull_request` workflows on it, which GitHub starts at each
  push: a commit time alone can be old. After a new commit the check is red again until an approver adds the label
  again; GitHub takes a PR out of the queue when it gets a new commit, and its queue commit would get the red check
  too. A PR that left the queue after the label (red CI, a person) is not put back until the label is added again.
  A PR that changes a file under `.github/` stays red with the label: the PR App may not change workflows, so an
  admin merges it. An approver's request for changes still wins over the label.
- A PR of the pipeline, only while its set is landing and its newest commit is the recorded one.
- The automatic bump, see below.

So these PRs stay red, and only an admin can merge them, past the rules:

- a PR that an approver opened, also if another approver approved it, unless it has `approved:merge`
- a PR that changes `.github/` and has no approval in a review
- a PR of the pipeline that is not landing

```
gh pr merge <number> -R biodatageeks/<repository> --squash --admin
```

Any other green PR goes into the queue with the button on its page, or with the same command without `--squash --admin`.
The queue makes a commit of its own for each PR, and the checks are needed on that commit too. So a PR in the queue
waits for one more scan.

Everybody with write access to the repository can put a green PR into the queue, not only admins. So the check
`bug-pipeline/approval` is what protects `master`.

**Switch the rulesets on only after the checks are on the open PRs** (step 1 of "The first landings"). Before that,
nobody but admins could merge. Maintainer only. The function `ruleset` takes the repository, whether it needs the check
of the pins, and whether the release App pushes to it:

```
ruleset() {
  jq -n --argjson pins "$2" --argjson release "$3" '{
    name: "master: merge queue", target: "branch", enforcement: "active",
    conditions: {ref_name: {include: ["refs/heads/master"], exclude: []}},
    bypass_actors: (
      [{actor_id: 5, actor_type: "RepositoryRole", bypass_mode: "always"}]
      + if $release then [{actor_id: 6299952, actor_type: "Integration", bypass_mode: "always"}] else [] end),
    rules: [
      {type: "deletion"},
      {type: "non_fast_forward"},
      {type: "pull_request", parameters: {
        required_approving_review_count: 0, dismiss_stale_reviews_on_push: false, require_code_owner_review: false,
        require_last_push_approval: false, required_review_thread_resolution: false,
        allowed_merge_methods: ["squash"]}},
      {type: "required_status_checks", parameters: {
        strict_required_status_checks_policy: false,
        required_status_checks: (
          [{context: "ci-ok", integration_id: 15368}, {context: "bug-pipeline/approval", integration_id: 6262214}]
          + if $pins then [{context: "bug-pipeline/pins", integration_id: 6262214}] else [] end)}},
      {type: "merge_queue", parameters: {
        merge_method: "SQUASH", grouping_strategy: "ALLGREEN", check_response_timeout_minutes: 180,
        max_entries_to_build: 1, max_entries_to_merge: 1, min_entries_to_merge: 1,
        min_entries_to_merge_wait_minutes: 0}}
    ]}' | gh api --method POST "repos/biodatageeks/$1/rulesets" --input -
}
ruleset datafusion-bio-formats false true
ruleset datafusion-bio-functions true true
ruleset polars-bio true false
```

The role 5 is the admins of the repository. The PR App is not on the list, so it can merge only through the queue. The
old branch protection asks for a review and lets only admins push, which would stop the App. Delete it once the new
ruleset of the repository is there. Each repository must show `master: merge queue: active` here:

```
gh api repos/biodatageeks/datafusion-bio-formats/rulesets --jq '.[] | "\(.name): \(.enforcement)"'
gh api repos/biodatageeks/datafusion-bio-functions/rulesets --jq '.[] | "\(.name): \(.enforcement)"'
gh api repos/biodatageeks/polars-bio/rulesets --jq '.[] | "\(.name): \(.enforcement)"'
```

**Delete nothing in a repository that does not show it:** its `master` would be open. Leave the older rulesets as they
are: they apply to no branch. `protect-master` of functions has no bypass, so with `master` as its target it would stop
everybody.

```
gh api --method DELETE repos/biodatageeks/datafusion-bio-formats/branches/master/protection
gh api --method DELETE repos/biodatageeks/datafusion-bio-functions/branches/master/protection
gh api --method DELETE repos/biodatageeks/polars-bio/branches/master/protection
```

### The labels

`approvers` in `config/pipeline.toml` names who may set them. Only the newest event of a label counts. It must be by an
approver in person: a label that was set through an App, also with the maintainer's token of Codex, does not count.

| Label | Where | What it does |
| --- | --- | --- |
| `approved:merge` | the first PR of a ready set, in the order formats, functions, polars-bio | Approves the merge of the whole set, at its newest commits. It must be newer than these commits. It does nothing while `LANDING_ENABLED` is not `true` |
| `approved:spec` | polars-bio issue | Authorizes a proposal for a size L or XL enhancement |
| `approved:implementation` | Open proposal PR | Approves the current proposal for implementation on the same PR |
| `approved:feature` | the issue | Lets the pipeline build this feature request (size S or M), if triage also proved on master that the feature is missing, see [Fixes](#fixes). It does not approve a merge |
| `accept:review` | the issue | Overrules the findings of Claude and Codex for the newest commits. It must be newer than these commits. CI and the proof must still be green. It does not approve the merge |

If `approved:merge` on a ready set does not count, the App removes it, and a comment on that PR says why. If somebody
who is no approver removes it from a landing set, the App puts it back.

### The switch

```
gh variable set LANDING_ENABLED -R biodatageeks/bug-pipeline --body true
```

- **Not set, or anything but `true`:** `approved:merge` does nothing, no bump starts, and the pipeline merges and
  releases nothing. The two checks are still reported. Maintainers merge by hand.
- **Switched on:** the next scan starts to land each ready set with a valid `approved:merge`, also if the label was set
  while landing was off. If functions is behind the newest release of formats, the bump starts.
- **Switched off during a landing:** the next scan stops each landing. It takes the PRs out of the merge queue, removes
  `approved:merge`, and hands the set over with the reason "landing is switched off". A bump under way stops too. What
  is merged stays merged, and a release that was asked for still runs.

`PIPELINE_ENABLED` must be `true` as well. What happens without it is in [Stop everything](#stop-everything).

### Approve a set

When a set is ready, a comment on the issue lists its PRs. Read their newest commits, then set the label on the first
one, on its page or with:

```
gh pr edit <number> -R biodatageeks/<repository> --add-label approved:merge
```

Then this happens, without another approval:

1. A comment on the issue names the approver and the commits that may merge.
2. The first PR goes into the merge queue, once CI, the proof and the App's checks are green on its newest commit. In
   each repository only one set is in the queue at a time.
3. After a merge in formats or functions, the pipeline asks for a patch release there. One release is for all sets that
   wait for it, so it waits while another landing set still has its next PR in that repository.
4. `land.yml` gives the next PR a landing commit: it merges `master` into the PR and moves the pins to the releases. The
   proof and CI run again on it, and the evidence comment says "Run again after the pins moved to ...". Then this PR
   goes into the queue. A PR without a release to pin goes there as it is.
5. After the last merge the issue gets the label `fixed-on-master` and stays open. An issue of polars-bio is closed when
   the polars-bio version with the fix is on PyPI; an issue of formats or functions when a release of its own repo has
   the fix.

The pipeline never releases polars-bio.

**Stop one landing:** remove `approved:merge` from the first PR (approvers only), or add `needs-human` or
`pipeline:skip` to the issue. The next scan takes the PRs out of the queue and hands the set over. A PR in the queue may
merge before that. If it must not, take it out of the queue on its page first, which also ends in a hand-over.

**Stop all landings:** switch `LANDING_ENABLED` off, and take PRs out of the queue by hand if they cannot wait for the
next scan:

```
gh variable set LANDING_ENABLED -R biodatageeks/bug-pipeline --body false
```

### After a hand-over

The pipeline also stops by itself, for example if CI or the proof fails, if somebody else pushes to a PR or closes it,
if GitHub removes it from the queue, if `master` conflicts in more than the manifests and `Cargo.lock`, if a release
failed twice, or if there is no progress for 6 hours.

The issue then has `needs-human`, and so has the first PR if it is still open. The last comment on the issue says why,
after "Why:", and links failed releases. The runs of `land.yml` are called `land <repo> <number>`:

```
gh run list -R biodatageeks/bug-pipeline --workflow land.yml
```

To let the pipeline go on:

1. Remove the cause.
2. An approver removes `needs-human` **from the issue**, and `pipeline:skip`, if it is there. The App removes
   `needs-human` from the PR.
3. An approver adds `approved:merge` to the first PR again, also if that PR is merged already. The old approval does not
   count any more.

The pipeline goes on with what is not merged and released yet. It cannot go on in these cases:

- **The proof does not hold on a landing commit, or the files of the last fix round have expired** (after 30 days). A
  new approval ends in the same hand-over.
- **A person's commit is the newest one in a PR.** Put the branch back to the pipeline's commit, or finish by hand.
- **A maintainer merged one of the PRs by hand after the hand-over.** Then the pipeline leaves the others to the
  maintainer.

To finish by hand, merge the PRs that are left as an admin, in the order formats, functions, polars-bio. After each of
the first two, start the release, and move the pins in the next PR to it. This is the release of formats, for functions
use `datafusion-bio-functions`:

```
gh workflow run release.yml -R biodatageeks/datafusion-bio-formats -f version_type=patch
```

Or close the issue, which ends the set. An issue never gets a second set.

### The bump of formats in functions

After a release of formats, `bump.yml` moves the formats pins of functions to it, in a PR from the branch
`pipeline/bump-formats`.

- **It starts** if both switches are `true`, and `master` of functions pins an older version than the newest release of
  formats. It does not matter who made the release. Drafts and pre-releases do not count.
- **It changes** only the formats pins in the manifests, and `Cargo.lock`. The text of the PR lists the crates from
  crates.io that move with it.
- **It merges without an approval**, as the fixes in the release were approved already. For this PR alone
  `bug-pipeline/approval` is green if its newest commit is the recorded one and is exactly this change, and if the
  release is on `master` of formats. It needs the other checks and the queue like any other PR. Then the pipeline asks
  for a release of functions.
- **It stops** if CI fails, somebody else pushes, the PR is closed or leaves the queue, the release is not on `master`
  of formats, three runs or two releases fail, there is no progress for 6 hours, or `LANDING_ENABLED` is switched off.
  The label `needs-human` or `pipeline:skip` on the PR stops it too.
- **After a stop** the PR has `needs-human` and a comment that says why. An approver removes the label from the PR, and
  `pipeline:skip`, if it is there, to let it go on. The next release of formats starts a new bump by itself.
- **It is not needed** if `master` of functions gets the pins in another way first. Then the App closes the PR.

If it stopped before it had a PR, the issue "The bump of formats in functions stopped" in this repository says why. Then
start it by hand. The first command only shows the commit, the second one makes it. Both do nothing if functions is not
behind. The second one also does nothing if a switch is off, a bump is under way, or a stopped bump has a PR:

```
gh workflow run bump.yml -R biodatageeks/bug-pipeline
gh workflow run bump.yml -R biodatageeks/bug-pipeline -f dry_run=false
```

### The first landings

For maintainers. Do the steps in this order.

1. **The checks.** Keep `LANDING_ENABLED` unset. Wait for a few scans: the first ones have more checks to write than fit
   into one. Then list the checks of all open PRs:

   ```
   for repo in polars-bio datafusion-bio-formats datafusion-bio-functions; do
     echo "$repo"
     gh pr list -R "biodatageeks/$repo" --base master --limit 200 --json number,title,statusCheckRollup --jq '
       .[] | "\(.number) \(.title): " + ([.statusCheckRollup[]
         | select((.name // "") | . == "ci-ok" or startswith("bug-pipeline/"))
         | "\(.name) \(.conclusion)"] | unique | join(", "))'
   done
   ```

   Red is normal for `bug-pipeline/approval`: no PR of the pipeline is landing yet, and the others wait for an approval.
   This shows why the checks of one PR are red:

   ```
   gh api "repos/biodatageeks/<repository>/commits/refs/pull/<number>/head/check-runs?app_id=6262214" \
     --jq '.check_runs[] | "\(.name): \(.conclusion), \(.output.title)"'
   ```

2. **The labels.** `approved:merge` and `approved:feature` are new, and `accept:review` was missing on 2026-12-19:

   ```
   for repo in polars-bio datafusion-bio-formats datafusion-bio-functions; do
     gh label create approved:merge -R "biodatageeks/$repo" --description "An approver lets the pipeline merge this set"
     gh label create approved:feature -R "biodatageeks/$repo" --description "A maintainer lets the pipeline build this feature request (size S or M)"
     gh label create accept:review -R "biodatageeks/$repo" --description "An approver overrules the reviews of this fix"
   done
   ```

3. **The rulesets.** Switch them on, and delete the old branch protection, see [above](#rulesets-and-the-merge-queue).
   Check the output before you delete anything. Then merge one ordinary PR through the queue. Take one that no approver
   opened and that has a green `ci-ok` (if it has none, see step 4). Approve it as the approver who is not
   `request_user`, wait for the next scan, and queue it:

   ```
   gh pr review <number> -R biodatageeks/<repository> --approve
   gh pr merge <number> -R biodatageeks/<repository>
   ```

4. **PRs of the pipeline without `ci-ok`.** A PR whose newest commit is older than the job `ci-ok` (2026-12-19) does not
   have this check, and the queue refuses it. In formats and functions, closing and reopening the PR starts CI again.
   The pipeline must not see it closed, or it stops the set, or ends it for good if no PR is open. So switch the
   pipeline off first, and wait until no scan is running:

   ```
   gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body false
   gh run list -R biodatageeks/bug-pipeline --workflow scan.yml --limit 5
   ```

   Then, for each such PR in formats and functions:

   ```
   gh pr close <number> -R biodatageeks/<repository>
   gh pr reopen <number> -R biodatageeks/<repository>
   gh pr checks <number> -R biodatageeks/<repository> --watch
   ```

   If `ci-ok` is not in the list, wait a moment and run the last command again.

   Switch the pipeline on again when all PRs are open and have `ci-ok`:

   ```
   gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body true
   ```

   For other people's PRs the same works without the switch. **Never close a PR of Dependabot:** it deletes the branch
   then, and the PR cannot be reopened. Write the comment `@dependabot rebase` on it instead. That should make a new
   commit, which starts CI and needs a new approval. It was not tried here.

   In polars-bio reopening starts no CI. A landing commit
   starts it there. For a set with only a PR in polars-bio, edit the text of the PR instead, which needs no switch.

5. **A dry run** for a ready set with a PR in formats and one in polars-bio. `repo` and `number` are those of the
   issue, not of a PR:

   ```
   gh workflow run land.yml -R biodatageeks/bug-pipeline -f repo=formats -f number=<number>
   ```

   The summary of the run shows what the landing commit changes on top of the merge: only the pins and `Cargo.lock`. It
   takes the newest releases, as if they had the fix already. Nothing is pushed, and no proof is made.

6. **One set.** First check that no other ready set has `approved:merge`, as the switch lands them all. Then switch
   `LANDING_ENABLED` on, approve one ready set, and watch it to the end. Expected: one release for each upstream
   repository of the set, the polars-bio PR with the new pins, the issue open with `fixed-on-master`, and no run of the
   PyPI job.

   Look at the job `push` of
   the first run of `land.yml`: the PR App has no Workflows permission, and it was not tried yet whether GitHub takes a
   commit that brings newer workflow files from `master`. If GitHub refuses it, the set is handed over after three runs,
   and this PR does not merge. Finish it by hand, see [After a hand-over](#after-a-hand-over).

7. **The other sets.** Approve several ready sets together. They share the releases.

8. **After that.** Note for each set in `evals/fixes.csv` the hours from the approval to the
   last merge, the releases, and the hand-overs with their reason. From then on merge PRs of the pipeline by label, and
   keep `--admin` for emergencies.

### Going back to an older version of the pipeline

To stop merging only, switch `LANDING_ENABLED` off. Nothing has to be taken back for that.

The fields of landing and of everything after it are written to `sets.json` when they are used first. That does not wait
for an approval:

- `release_seen`, `release_done` and `release_refused`: on closed sets. The first scan writes `release_seen` already, if
  the issue of a closed set waits for a release. Closed sets stay in the file, so these fields stay for good.
- `updating` and `conflicts`: while a set is updated with `master`, or has a recorded conflict. They go away with the
  next push.
- `push_refused`: when the checks of a push job refused the last push. It goes away with the next run.
- `approvals`, from the first answer to `approved:merge`, also a refusal. After an approval many more, and the status
  `landing`.

**What the older code does with them** depends on the commit of main that you go back to:

| Code | New fields | A set with `landing` |
|---|---|---|
| `d5f8b38` ("older code reads a sets.json with newer fields") or later | It drops them and works. | It refuses the whole file and names the set. |
| before `d5f8b38` | It refuses the whole file: "a set has the wrong fields". | The same. |

A refused file stops **all** sets, and no triage starts either. A revert of the merge of plan 3 gives code that has
`d5f8b38`. So before the first approval such a revert works by itself, and after it as long as no set has `landing` in
`status` or `stopped_in`.

**Features.** A feature set has `kind` and, while a finding is open, `open_ids`; a bug set has neither in the file. Code
from before the feature sets ignores `kind`, so it reads a feature set as a bug. The same code drops `open_ids` (code with `d5f8b38` or later; before it, the file is refused as
above). Take `approved:feature` off open issues before you
go back.

**What is lost.** The first save of the older code removes the new fields from all sets, for good:

- `release_seen`, `release_done`, `release_refused`: the older code closes no issue after a release. A newer version
  looks at all closed sets again. It reads from GitHub which issues it closed already, so it closes none twice.
- `updating` and `conflicts`: the older code does not update a PR with `master`. Such a set ends with a person. A newer
  version finds the conflict again.
- `push_refused`: the comment of a hand-over then does not say why the last push was refused.
- The approvals, and what landing did: which commits were approved, merged, pushed and released.

**The steps:**

1. Stop the landings. Switch `LANDING_ENABLED` off, and leave the pipeline on. The next scans take the PRs out of the
   queue and hand the sets over. Wait until the second command prints nothing. Skip this if nothing was ever approved.

   ```
   gh variable set LANDING_ENABLED -R biodatageeks/bug-pipeline --body false
   gh api -H 'Accept: application/vnd.github.raw+json' 'repos/biodatageeks/bug-pipeline/contents/sets.json?ref=state' | jq -c '.[] | select(.status == "landing" or (.stopping // "") != "") | [.issue_repo, .number, .status, .stopping]'
   ```

2. Switch the pipeline off, and wait until no run is under way except `ci.yml`. A run goes on with the code it started
   with, and could write the new fields again. The second command lists what is under way:

   ```
   gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body false
   gh run list -R biodatageeks/bug-pipeline -L 200 --json status,workflowName,displayTitle --jq '.[] | select(.status != "completed") | "\(.status) \(.workflowName): \(.displayTitle)"'
   ```

3. Look at what is in the file. This prints each set that has a new field or `landing`:

   ```
   cd "$(mktemp -d)"
   gh api 'repos/biodatageeks/bug-pipeline/contents/sets.json?ref=state' --jq .sha > sha.txt
   gh api -H 'Accept: application/vnd.github.raw+json' 'repos/biodatageeks/bug-pipeline/contents/sets.json?ref=state' > before.json
   jq 'map(del(.approved, .approved_by, .approved_at, .approvals, .merged, .tags, .queued, .release_asked, .landed, .land_problem, .reached, .land_error, .stopping, .updating, .conflicts, .push_refused, .release_seen, .release_done, .release_refused) | if .status == "landing" then .status = "ready" else . end | if .stopped_in == "landing" then .stopped_in = "ready" else . end)' before.json > after.json
   jq -c --slurpfile after after.json 'to_entries[] | select(.value != $after[0][.key]) | .value | [.issue_repo, .number, .status, .stopped_in]' before.json
   ```

   If it prints nothing, go to step 5. With code from `d5f8b38` on, go there too if `landing` is in no line. `ready`
   means for the older code that a person merges the PRs, which is what is left to do for such a set.

4. Write the file back. Keep `before.json`: it is the only copy of what was approved, besides the history of the branch
   `state`. GitHub refuses the write if somebody changed the file since step 3; then start again there.

   ```
   jq -n --rawfile text after.json --rawfile sha sha.txt '{message: "sets: back to an older version", branch: "state", sha: ($sha | rtrimstr("\n")), content: ($text | @base64)}' > put.json
   gh api -X PUT repos/biodatageeks/bug-pipeline/contents/sets.json --input put.json --jq .commit.sha
   ```

5. Revert on main, wait for its CI, and switch on again. The next scan must not say "sets.json is damaged".

   ```
   gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body true
   ```

**What is left behind on GitHub.** The older code cleans up none of this:

- The checks `bug-pipeline/approval` and `bug-pipeline/pins` on open PRs. With the rulesets on, nobody reports them on
  new commits, so only admins can merge. Switch the rulesets off first.
- From the first approval on: PRs that still sit in a merge queue, if step 1 was skipped; sets of which only some PRs
  are merged; the landing commits on the branches, which the older code takes for a push by somebody else and hands the set
  over; releases that were started; the PR of a bump, and `bumps.json`.
- The label `approved:merge`. Take it off all open PRs before you go forward again. The record of used approvals is
  gone, so a newer version could take an old label for a new approval.

**To deploy any new version,** choose a moment when no run of `fix.yml`, `review.yml` or `land.yml` is under way. Such a
run goes on with its old code, and may not be able to record its end. If it pushed, the scan reads the result from the
files of the run. A refusal or a usage limit is not recorded, and costs one more run.

## Stop everything

```
gh variable set PIPELINE_ENABLED -R biodatageeks/bug-pipeline --body false
```

Then a scan starts nothing, also one that Home Assistant starts, and no wheels are built. Only `status.json` is still
written, so that a dashboard shows that the pipeline is switched off.

With the rulesets on, this also means:

- Nobody reports `bug-pipeline/approval` and `bug-pipeline/pins`. A new PR or a new commit does not get them, so only
  admins can merge it.
- The scan takes no PR out of the merge queue. A PR there still merges if the checks were reported on the queue's commit
  already. If not, it waits, and GitHub removes it after about 180 minutes, the time limit in the ruleset. If it must
  not merge, take it out by hand, or switch `LANDING_ENABLED` off and wait for a scan before you switch the pipeline
  off.
- A release or a run of `land.yml` that has started goes on.
- A landing that had no progress for 6 hours is handed over when the pipeline is switched on again.

To keep the pipeline away from one issue, give that issue the label `pipeline:skip`.
