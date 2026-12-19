# Results of the checks

Done on 2026-12-17 in this repository. All times are UTC.

| Check | Result |
| --- | --- |
| 1. Codex reviews a PR of the App | Passed, with a condition: a person with a connected Codex account must ask for the review. Codex refuses the App, and did not start by itself. |
| 2. Codex's result can be read | Passed |
| 3. Merge queue | Passed |
| 4. Claude's login | Passed, with two conditions: `allowed_bots` and `--tools=` |
| 5. Isolation of Claude's commands | Passed: no, no, no, yes. Two settings must be added. |

The temporary workflows and scripts are gone from the files, but remain in the history:
[workflows and scripts as last used](https://github.com/biodatageeks/bug-pipeline/tree/18fe89c).

## 1. Codex on a PR of the App

**Question.** Does Codex review a PR that the App opened, and what starts the review?

**Result.** The App opened [PR #1](https://github.com/biodatageeks/bug-pipeline/pull/1) at 06:47:59. It adds a
function `last(xs)` that returns `xs[len(xs)]`, which always fails.

| Trigger | Result |
| --- | --- |
| Automatic review | None by 07:03:33 |
| The App comments `@codex review` (07:03:50) | Refused after 3 seconds: "To use Codex here, create a Codex account and connect to github". No review by 07:19:08. |
| The maintainer comments `@codex review` (08:17:55) | Review after 51 seconds, with the planted bug as its only finding (P1) |

Codex is installed and answers in this repository. The refusal asks for a Codex account, which the App does not have.
Why there was no automatic review is not known: the Codex settings could not be read from here.

**For the later plans.** Plan 2 cannot count on the App to start a review. The request has to come from the maintainer's
account, by hand or with a token of theirs that can only comment on PRs. No API key for `openai/codex-action` is needed.
Not tested: whether Codex accepts a comment made with such a token, and whether a new commit needs a new request.

## 2. Codex's result can be read

**Question.** Does Codex's summary comment say in a readable form whether findings are open, and for which commit?

**Result.** Yes. Codex keeps one summary comment per PR and changes it in place. Its second line is a hidden
`codex-review-state:v1` comment with JSON: under `code_review` the full `commit_sha`, `status`, `has_any_findings` and
`has_unresolved_findings`. The findings are review comments on lines, each marked `codex-code-review-finding:v1`.

| Saved comment | From | `has_unresolved_findings` |
| --- | --- | --- |
| `tests/fixtures/codex_findings.md` | [PR #1](https://github.com/biodatageeks/bug-pipeline/pull/1) | `true` |
| `tests/fixtures/codex_clean.md` | [datafusion-bio-formats PR #296](https://github.com/biodatageeks/datafusion-bio-formats/pull/296) | `false` |

**For the later plans.** Trust the comment only if its author is `chatgpt-codex-connector[bot]`, the `status` is
`completed`, and the `commit_sha` is the newest commit of the PR. The format is not documented, so a comment that does not
fit it must count as "not reviewed".

**Added later on the same day**, from all 157 PRs of the three repositories and this one that have a summary. GitHub keeps
every version of an edited comment, so this also shows what a summary looked like before. 704 versions have the hidden JSON.

| Seen | Form | Meaning for the pipeline |
| --- | --- | --- |
| 363 times | `status` is `running`, both flags are `null` | Running. The first version is not edited yet |
| 335 times | `completed` with a commit, both flags the same | Finished |
| 4 times | `completed`, but `commit_sha` is `null` | Not reviewed |
| 2 times | `failed` ("We couldn't complete this review") | Not reviewed |
| 392 versions | Only the table, no hidden JSON (until the middle of October) | Not reviewed |

- **The flags are not enough.** A review that found nothing new can still set them to `true`, because of findings of older
  commits. How is not clear: with one that nobody had answered they were `true` 30 times and `false` 39 times. With only
  answered ones they were `false` 56 of 57 times, whatever the answer was. In
  [formats PR #264](https://github.com/biodatageeks/datafusion-bio-formats/pull/264) a person disputed a finding, and the
  next review of the same commit set both flags to `false`. Codex never said that the finding was wrong.
- The two flags were always the same in these PRs, but not in other projects: 20 finished reviews there had
  `has_any_findings: true` and `has_unresolved_findings: false`. All of them had findings of older commits and none of the
  reviewed one. `false` and `true` was never seen.
- **Findings** are the first comments of review threads. Their `originalCommit` was always the reviewed commit (246 of 246).
  Once, a finding was in the text of a review and not on a line
  ([functions PR #272](https://github.com/biodatageeks/datafusion-bio-functions/pull/272)). In other projects, twice, it was in
  a normal comment on the PR, with the same marker and a link to the code
  ([example](https://github.com/bitwisecook/tcl-lsp/pull/3091)). No other place was found in these PRs and 160 PRs of other
  projects: no check run, no commit status, nothing in the text of the PR, and nothing in the summary but the table.
- **The security review** is another one, which can run next to each review ("you're opted in"). It adds a list of findings
  to the summary and has threads of its own. The pipeline does not read it, so it must be off: with it, no review counts.
- Codex reviews drafts when it is asked. On this day it also reviewed three new PRs by itself ("PR opened").
- **The summary does not say who asked**, nor what for. Codex also reviews PRs of other projects when somebody asks who may
  not write there, so a stranger can ask for a review of one harmless file. But each start is a version of the summary. Of
  563 starts, 560 came after a request of their own and 3 were automatic. 3 requests gave no start of their own.
- **A start comes soon after its request:** 16 seconds (median) and at most 69 in these PRs. In 109 PRs of other projects it was
  at most 35 seconds for 572 of 575 starts, and 89 for one that came after an automatic review. The other two (6 and 8
  minutes) were second tries: after a review has failed, Codex can start it again by itself. This was also seen here once,
  after 84 seconds.
- **If Codex refuses a request**, for example because of a usage limit, the summary goes to `failed` without a start, and a
  comment without `codex-review-receipt:v1` says why.
- **Two requests within seconds** give two starts, but often only one end. So if one of them is not ours, the pipeline cannot
  tell whose review has ended, and this commit does not become green. A maintainer has to look at it.
- The last column of the table says what started a review: "Manual request" or "PR opened" in these PRs, and also
  "New commits" or "Draft marked ready" in those of other projects.
- Nobody but Codex has edited a summary or a finding so far. GraphQL would show it (`lastEditedAt`, `editor`); REST does not
  tell who edited a comment.

`src/bugpipe/codex.py` has the rules that follow from this. A review counts only if the pipeline asked for it after the
newest commit, and if every start by hand fits to a request of the pipeline. Examples are in `tests/fixtures/codex/`.

## 3. Merge queue

**Question.** Can this organisation, which is on the free plan, use the merge queue?

**Result.** Yes. GitHub accepted a ruleset with the merge queue and `ci-ok` as a required check, on a temporary branch
`queue-test`. [PR #2](https://github.com/biodatageeks/bug-pipeline/pull/2) was queued at 06:59:52, got its own
[`merge_group` run](https://github.com/biodatageeks/bug-pipeline/actions/runs/49996745017), and was merged as one
squashed commit at 07:04:02.

GitHub refused to queue the PR while `ci-ok` was still running on it: `Required status check "ci-ok" is in progress`.
The same request worked once the check was green.

**For the later plans.** Plan 3 can use the merge queue. It must wait for a green `ci-ok` before it queues a PR. `ci.yml`
needs its `merge_group` trigger. Not tested: a PR queued by the App, a required approval, and automatic merging, which
is switched off in this repository.

## 4. Claude's login

**Question.** Does the action run with the subscription login, when a person starts it and when a workflow starts it
with its own token?

**Result.** Yes, both.

| Started by | `allowed_bots` | Result |
| --- | --- | --- |
| A person | empty | [Answered](https://github.com/biodatageeks/bug-pipeline/actions/runs/49995739366) |
| The workflow's own token | empty | [Refused](https://github.com/biodatageeks/bug-pipeline/actions/runs/49995066588): `Workflow initiated by non-human actor: github-actions` |
| The workflow's own token | `github-actions[bot]` | [Answered](https://github.com/biodatageeks/bug-pipeline/actions/runs/49995766253) |

- **Permissions.** The job that runs Claude works with `permissions: {}` if `github_token: ${{ github.token }}` is
  passed. Without a checkout, the action logs `not in a git directory` and carries on. The job that starts the other
  workflow ran with `actions: write` and nothing else.
- **JSON schema.** The test schema works as it is. Both runs that answered returned
  `{"word":"ready","size":"S","n":1,"items":["one","two"]}`. No keyword is refused.
- **`--tools ""` does not work in this action.** The [first run](https://github.com/biodatageeks/bug-pipeline/actions/runs/49995046618)
  logged in and answered, but returned no `structured_output`. The action drops the empty value
  (`base-action/src/parse-sdk-options.ts`, line 162), so `--tools` takes the next option, here `--json-schema`, as its
  value. Claude then never sees the schema. If `--tools ""` comes last, the command line stops with
  `argument missing`. `--tools=` keeps the empty value, and works.

The cause was found by running the same Claude version (2.1.348) against a local stand-in server with a made-up key.
There, `schemas/read.json` and `schemas/judge.json` were also accepted by the command line. They have not been run
against the real model.

**For the later plans.**

- Write `--tools=`, never `--tools ""`.
- Set `allowed_bots: "github-actions[bot]"` on every Claude job that a workflow starts with its own token.
- Not tested: a start from another repository, and Claude in a workflow that a `schedule` starts directly.

## 5. Isolation of Claude's commands

**Question.** Can a command that Claude runs read the login, or reach servers that are not allowed?

**Result.** No. A script in the repository printed only yes or no:

| Question | [Claude's command](https://github.com/biodatageeks/bug-pipeline/actions/runs/49995743276) | Same script outside the sandbox, with made-up values |
| --- | --- | --- |
| Login in its own environment | no | yes |
| Login in any `/proc/*/environ` | no | yes |
| `https://example.com` reachable | no | yes |
| `https://pypi.org` reachable | yes | yes |
| `https://example.com` reachable without the proxy | no | yes |
| Processes of the runner visible | no | yes |

**A login file.** There was none: neither the action nor Claude Code wrote one in this run. If there were one, Claude's
command could read it. A [made-up file](https://github.com/biodatageeks/bug-pipeline/actions/runs/49997522156) at
`~/.claude/.credentials.json` was readable inside the sandbox. A file with a `deny` rule was not.

**The GitHub token.** The job's GitHub token was in the environment of Claude's command. The login is removed from
there, the GitHub token is not. With `deny` rules for the variables it was gone.

**Settings used.** `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: "1"` on the job, `bubblewrap` and `socat` installed,
`kernel.apparmor_restrict_unprivileged_userns=0`, `--tools "Bash"`, and in `settings`:

```json
{"sandbox": {
  "enabled": true, "failIfUnavailable": true, "allowUnsandboxedCommands": false, "autoAllowBashIfSandboxed": true,
  "network": {"strictAllowlist": true, "allowedDomains": ["crates.io", "static.crates.io", "index.crates.io",
    "pypi.org", "files.pythonhosted.org", "github.com"]}}}
```

**For the later plans.** Plan 2 does not need a separate container for Claude's commands. It must add to `sandbox`:

```json
"credentials": {
  "files": [{"path": "~/.claude/.credentials.json", "mode": "deny"}],
  "envVars": [{"name": "GITHUB_TOKEN", "mode": "deny"}, {"name": "GH_TOKEN", "mode": "deny"}]}
```

The test denied four more variable names that the action uses; these two are the ones the action sets for Claude. The
`deny` rule for a file was tested on another path, not on `~/.claude/.credentials.json` itself.

**Limits of this check.**

- The script recognises a login by the variable name or by the form `sk-ant-...`. It did not compare anything with the
  real login.
- It tried the obvious ways only. It is not proof against a determined attack. `github.com` is allowed, so a command
  can still reach any repository there.
- The first version of the script always said "no" for its own environment, also for a planted value. The control
  showed this. The table uses the corrected script.
- `apt-get update` failed once because a Microsoft package server answered 403. After its package list was removed
  from the runner, the install worked. Plan 2 should do the same, or repeat the step.

# Checks before the fixes are built

Also done on 2026-12-17. All times are UTC.

| Check | Result |
| --- | --- |
| 6. CI on a PR of the App | Passed: it starts without an approval |
| 7. Claude builds in its sandbox | Passed: both builds in under 10 minutes together, at least 92 GB free. Docker and sudo are out of reach. Much of the home folder and `/opt` had to be closed. |
| 8. Claude builds polars-bio for Python | Passed: 13 to 15 seconds for a change, about a minute after the first change of the formats version. A build before Claude starts takes 7 minutes. |
| 9. Codex with a token of the maintainer | Passed, once the App also had Pull requests: write. Labels through the App can be told apart. A repair clears Codex's flags, resolving threads does not change them |

The temporary workflows and scripts are gone from the files, but remain in the history:
[workflow and scripts as last used](https://github.com/biodatageeks/bug-pipeline/tree/5bdefe6).

## 6. CI on a PR of the App

**Question.** Does `CI` start on a PR that the App opens in a source repository, without somebody's approval?

**Result.** Yes. The App opened the draft
[PR #349](https://github.com/biodatageeks/datafusion-bio-functions/pull/349) in functions from the branch
`bugfix/check`, with one comment line changed. [`CI`](https://github.com/biodatageeks/datafusion-bio-functions/actions/runs/50096442885)
was created at 16:07:07, started by itself, and was green at 16:11:13. The PR was closed after 47 seconds and the
branch deleted.

The workflow `Claude Code Review` of functions started too, and
[failed](https://github.com/biodatageeks/datafusion-bio-functions/actions/runs/50096443115):
`Workflow initiated by non-human actor: biodatageeks-bug-pipeline`.

**For the later plans.** Every PR of the App in functions will show this red check. Look only at the checks that are
needed, not at all of them, or leave the App out in that workflow. Not tested: polars-bio and formats.

## 7. Claude builds in its sandbox

**Question.** Can Claude build and test the source repositories in its sandbox, within 60 minutes and with at least
2 GB of disk left?

**Result.** Yes, on `ubuntu-24.04` with 4 cores, one after the other in [one job](https://github.com/biodatageeks/bug-pipeline/actions/runs/50098153700). Nothing was cached.

| Command | Time | Lowest free disk | `target` |
| --- | --- | --- | --- |
| `cargo test --locked -p datafusion-bio-function-pileup` in functions | 295 s, 97 tests passed | 95.5 GB | 8.4 GB |
| `cargo check --locked` in polars-bio | 260 s | 92.5 GB | 2.2 GB |

The job had removed .NET, Android, GHC and CodeQL from the runner before. That took between 38 seconds and 2 minutes.

**Refused hosts.** None during the builds: Claude Code lists refusals after a command, and there was no such list.
A script that tried some hosts was refused `codeload.github.com`, `objects.githubusercontent.com`,
`static.rust-lang.org` and `example.com`. So Rust itself and files in Git LFS must be there before Claude starts.

**What a command can reach.** A script tried it, first [outside the sandbox](https://github.com/biodatageeks/bug-pipeline/actions/runs/50111459380) as a control, then in it:

| Tried | Outside | In the sandbox |
| --- | --- | --- |
| Docker: its socket, `docker ps` | yes | no, `Operation not permitted`: the sandbox refuses Unix sockets |
| The sockets of containerd, D-Bus and systemd | D-Bus only | no |
| `sudo -n true` | yes | no, `no new privileges` |
| Azure's metadata service, without the proxy | yes | no |
| The files behind `$GITHUB_ENV`, `$GITHUB_PATH`, `$GITHUB_OUTPUT`, `$GITHUB_STATE`, `$GITHUB_STEP_SUMMARY` | not tried | not seen. Nothing arrived there, watched from outside during the whole run. |
| Moving a folder away to put another in its place, for 18 folders such as `~/work` and `~/.cargo` | not tried | [no](https://github.com/biodatageeks/bug-pipeline/actions/runs/50115412331) |

**What a command can write.** With the settings of check 5, much of the home folder was open, and so was
`/opt/hostedtoolcache`, where `setup-uv` puts `uv`. [Seen](https://github.com/biodatageeks/bug-pipeline/actions/runs/50105497104) [from outside](https://github.com/biodatageeks/bug-pipeline/actions/runs/50111459380), the files were
really there. A command could have replaced the compiler, perhaps `uv` (not installed in this test), or added a Python package that a
later step loads. Why
the home folder is open was not looked into.

`config/fix-settings.json` now closes the Rust tools, `/opt`, `~/.local`, `~/.config` and the other folders of tools in the
home folder. With these settings, [the last run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50115412331) listed the places that can be written, without `/dev`:

| Place | Can be written |
| --- | --- |
| `source/` and the rest of the workspace, but not `bug-pipeline/` | yes |
| `/tmp`, `/var/tmp`, `/var/crash`, some folders in `/run`, the PHP sessions, a few test files of one Ruby package | yes |
| New files in `~`, `~/work` and `~/.cargo`, and the downloaded crates in `~/.cargo` | yes |
| `$RUNNER_TEMP`, `~/actions-runner` | Only seemingly: the command sees an empty folder of its own. A file there [was unchanged](https://github.com/biodatageeks/bug-pipeline/actions/runs/50102169153) afterwards. |
| `/etc/ssh/ssh_config.d` | Only seemingly: Claude Code puts an empty folder there. [From outside](https://github.com/biodatageeks/bug-pipeline/actions/runs/50119468631) it belongs to root and was unchanged. |
| Everything else, also the files that the action uses after Claude (`~/work/_actions`, `~/.bun`) | no |

Claude's own tools could write in `source/`, but not in `bug-pipeline/`, and could not read `/proc/version` or
`~/.claude/settings.json`.

**For the later plans.**

- The job must run `touch ~/.cargo/config ~/.cargo/config.toml ~/.curlrc` before Claude starts. Without the first two, the
  `deny` rules stop cargo: `could not load Cargo configuration`. The test also made the closed folders that were missing:
  `mkdir -p ~/.cache ~/.composer ~/.docker ~/.dotnet ~/.npm ~/.nvm`.
- It must install the Rust version of each repository (`rustup toolchain install` in its folder, then `rustup component add clippy rustfmt`, as Claude has no network to add them) and
  `protobuf-compiler` before.
- It must run `sudo systemctl disable --now docker.socket docker` before Claude. The sandbox keeps Docker away already, but
  who reaches Docker controls the machine, and the job does not need it.
- `~/.cache` is closed, so the `env` block of the settings gives `uv` the cache folder `/tmp/uv-cache`.
- The settings cannot close everything, so this rule stays: after Claude, steps start in `$RUNNER_TEMP`, use `git` only with
  the clean git folder, run no cargo and nothing from the workspace, `~` or `/tmp`, and upload only files that they made in
  `$RUNNER_TEMP`. `git` would obey a planted `.git/config`, Python loads modules from the current folder, uv and cargo
  read settings there, and an upload follows symbolic links to files that a command cannot read itself. Test the patch in
  another job.
- No secret may be in the job but Claude's login. Anthropic does not call this sandbox a security boundary.
- A clean git folder in `$RUNNER_TEMP` is safe from Claude's commands, as Plan 2 needs.
- The `env` block of the settings sets the time limits: a command of 640 seconds ran to its end without a `timeout`.
  But `CARGO_HOME` set there did not reach the commands.
- The action refuses a `push` event. A temporary workflow on a branch can be registered with one push, and then be
  started with `workflow_dispatch` on that branch.

**Limits of this check.** `cargo check` in polars-bio passed again with the final settings, in 284 seconds. The tests of
functions were last run before `/opt` and some folders of the home folder were closed. The other crates of functions,
and formats were not tried. For Python see check 8. The scripts tried the obvious ways only.

## 8. Claude builds polars-bio for Python

**Question.** Can Claude change Rust code, build polars-bio with `maturin develop` and run a Python test, all in its sandbox?
Also when the change is in formats? [Workflow and scripts as last used](https://github.com/biodatageeks/bug-pipeline/tree/06e6937).

**Result.** Yes, after one change of the settings: `UV_CACHE_DIR` is `/tmp/uv-cache`. [Before that](https://github.com/biodatageeks/bug-pipeline/actions/runs/50119468631), every build
stopped, because maturin installs with `uv`, whose cache folder is closed. With the new settings a command
[reached and wrote nothing more](https://github.com/biodatageeks/bug-pipeline/actions/runs/50122894404) than in check 7.

| Build in the [last run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50124528804) | Time | Crates compiled |
| --- | --- | --- |
| Before Claude, nothing there yet ([first run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50119468631)) | 404 s | 643 |
| Before Claude, with a cache from another job | 13 to 17 s, and 28 to 39 s to fetch the cache | 1 |
| In the sandbox, one line changed in polars-bio | 15 s | 1 |
| In the sandbox, the first one with formats from a local folder | 63 s | 18 |
| In the sandbox, one line changed in formats | 14 s, 14 s the second time | 2 |

The 216 tests of `test_bed_regressions.py` and `test_io_fasta.py` took 3 to 7 seconds. Both changed lines were found in the
built library. `target` grew to 5.6 GB, the virtual environment has 1.5 GB, and 93 GB stayed free.

The whole job needs 9 to 11 minutes before Claude starts, or 3 to 5 with a cache. So 150 minutes for Claude are plenty: ten rounds of
change, build and these tests take about 4 minutes.

**Three traps**

- **The tests pass after a failed build**, with the library of the build before. Always join both with `&&`.
- **`maturin develop` fails if nothing has changed** since the last build: `Failed to parse ELF file`. It does so outside the
  sandbox too, because maturin moves the library away. `touch src/lib.rs` before each build prevents it.
- **Cargo leaves out a local formats without a warning that stops anything.** The lockfile names the commit of the tag, so the
  patch is only listed under `patch.unused`, and the tests pass with the old code. `cargo update` for the patched crates is
  needed, and then a look at `cargo tree`.

**A cache that this job cannot change.** GitHub has a key for it: `cache-mode: read` in the job.
[Tried](https://github.com/biodatageeks/bug-pipeline/actions/runs/50122990368): the cache was restored, and saving one was refused with `token has no writable scopes`. A job without
AI on `main` would have to save it. It had 1.4 GB, of 10 GB for the repository, and GitHub deletes what nobody used for 7
days. It saves about 6 minutes per job, so start without it. `actionlint` 1.7.12 does not know the key.

**For the later plans**

- Python must come from `/usr/bin`. The one that `setup-uv` installs is in `$RUNNER_TEMP`, which the sandbox hides.
- `UV_LINK_MODE=copy` for the virtual environment. Else its files can be links into uv's cache, and a command that changes them
  would change the packages of `bugpipe` too.
- Cargo's settings go into `source/.cargo/config.toml`, which cargo reads in all three repositories.
- The patch must not contain `Cargo.lock`: the local formats changes it.
- `cargo update` was refused `api.github.com` and worked all the same.

**Limits of this check.** A local functions was not tried, only formats. The first build was never done in the sandbox. The
whole Python test suite was not run. Debug information was reduced to line
numbers for polars-bio, and left out for everything it depends on.

## 9. Codex with a token of the maintainer

**Question.** Can the pipeline ask Codex for a review with a token of the maintainer? Can a label set with it be told from one set by
hand? What does Codex do after new commits, repairs and resolved threads?

**First try, 18 December.** The App `biodatageeks-codex-request` exists, with Issues: write, installed on the four
repositories. Its device flow was switched off before the test. Its token belongs to the maintainer, as the token itself
[showed](https://github.com/biodatageeks/bug-pipeline/actions/runs/50237284970). On the draft [PR #3](https://github.com/biodatageeks/bug-pipeline/pull/3):

| With the token | Answer |
| --- | --- |
| `POST issues/3/comments` with `@codex review`, twice | `Resource not accessible by integration` (HTTP 403) |
| `POST issues/3/labels` | the same |

GitHub's list of permissions names this call under Issues and under Pull requests. For a PR, Issues alone was not enough.
With Pull requests: write the token could also approve PRs in the maintainer's name, and an approval is what protects `master`
of formats. The maintainer then added Pull requests: write.

**Second try.** The token now has `{"issues":"write","metadata":"read","pull_requests":"write"}` on the four repositories, the same
token, device flow still off. **So it can also approve PRs, change their text and close them, in the maintainer's name.** Since then
only admins may merge into `master` of the three source repositories; that rule was not tried here.

`read_codex` of `main` was run against the PR after each step, with `bug-pipeline` added to the repositories of the config.

| Step | What happened | Codex's flags (`any` / `unresolved`) | `read_codex` |
| --- | --- | --- | --- |
| Draft opened, 05:57 | no review in 6 minutes | - | `missing`, no summary |
| `@codex review` with the token, 06:17:08 | review started at once, done 06:18:20, the planted bug found. Trigger `Manual request` | true / true | `running` until 10 minutes after the request, then `done` with the finding |
| Label `question` with the token, `documentation` by hand | REST events: `performed_via_github_app` is `biodatageeks-codex-request` for the first, `null` for the second. GraphQL shows both as the maintainer, a `User` | | |
| Second commit with a second bug, then 15 minutes | no review without a request (the PR was a draft) | unchanged | |
| `@codex review`, 06:43:09 | `running` from 06:43:29, done 06:44:26 with the second bug | null / null while running, then true / true | `running` |
| Both bugs repaired in two commits, `@codex review`, 06:46:14 | done 06:47:29. A comment "Didn't find any major issues" and 👍 on the PR. Codex resolved neither thread; both are only outdated | **false / false**, both threads open | `done` with **both findings open**, because their threads are |
| First thread resolved by the maintainer | summary unchanged | false / false | `done`, one finding open |
| Second thread resolved | summary unchanged | false / false | `done`, nothing open |
| Draft marked ready by the PR App, 06:59:04 | no review in 10 minutes | unchanged | `done`, nothing open |

**Answers**

- Codex accepts a request made with this token. The App is not named in its answer; the request counts as the maintainer's.
- No review started by itself in this repository: not for the opened draft, not for a new commit on the draft, not when
  the PR App marked the draft ready. Codex's text says reviews start "when you ... Mark a draft as ready"; an App seems not to count. So the text
  `Draft marked ready` was not seen, and the pipeline must always ask.
- A label through the App can be told apart only with the REST events, not with GraphQL.
- After a repair Codex sets both flags to `false` in its next review, while the threads are still open. Resolving a thread does not
  change the summary. So the flags never stayed `true` after the findings were repaired (M3).
- Codex never resolved a thread itself, so who `resolvedBy` is then was not seen.
- No security review appeared: `security_review` stayed `null` throughout.
- The pipeline App's token can read the old versions of Codex's summary, with text and editor, like the maintainer's: 2 of 2 versions.
- The PR with all six versions of the summary is in [`tests/fixtures/codex/repaired.json`](../tests/fixtures/codex/repaired.json).
- Locking the conversation was not tried. Whether Codex has a setting for it cannot be seen from here; its settings are on chatgpt.com.

## 10. The App queues a PR

Checks 10 to 13 were done on 19 December, in this repository. Their branch `land-test` had a ruleset like the one planned for the three
repos: a PR with 0 approvals, the required checks `ci-ok` (from GitHub Actions) and `bug-pipeline/approval` (from the PR App), and a
merge queue with squash, one PR per group and a timeout of 30 minutes. On this branch `ci.yml` was a small stand-in that takes a few seconds.

**Question.** Can the PR App report `bug-pipeline/approval` and queue a PR, and which permissions does it need?

**Result.** Yes, with the permissions it has. [One run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478552004) did these steps on
[PR #4](https://github.com/biodatageeks/bug-pipeline/pull/4), in this order, each with a token of its own:

| Step | Token may write | Answer |
| --- | --- | --- |
| `enqueuePullRequest`, no approval check yet | contents, pull requests | `Required status check "bug-pipeline/approval" is expected.` |
| Report the check | contents, pull requests | `Resource not accessible by integration` (HTTP 403) |
| Report the check with the workflow's own token | checks | created, by `github-actions` |
| `enqueuePullRequest` | contents, pull requests | `Required status check "bug-pipeline/approval" was not set by the expected GitHub app.` |
| Report the check | **checks** | created, by `biodatageeks-bug-pipeline` |
| `enqueuePullRequest` with another `expectedHeadOid` | contents, pull requests | `expected head oid does not match the current head oid` |
| `enqueuePullRequest` | pull requests | `Resource not accessible by integration` |
| `enqueuePullRequest` | **contents** | **queued** |
| `enqueuePullRequest` again | contents, pull requests | `Pull request is already in the queue` |

- **Checks: write** reports and **Contents: write** queues. Pull requests: write is not needed for either. The App has no permission
  for merge queues ([asking for it](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478469478) fails with HTTP 422), and it is not needed.
- The check counts at once: the PR was queued one second after the report.
- The source of the required check is enforced, so a workflow of the repo cannot fake the approval.
- A PR that the App opened itself, with a commit of the App, was queued and merged in the same way
  ([PR #9](https://github.com/biodatageeks/bug-pipeline/pull/9)).
- A PR that changes a workflow file can be queued by the App too (PR #4 did), although the App may not change workflows.
- A refused mutation has `null` in `data` and the reason in `errors`; `gh` ends with 1. The raw answers are in
  [`tests/fixtures/queue/refused.json`](../tests/fixtures/queue/refused.json).

**For the later plans.** `sets-steps` needs `permission-checks: write` in addition to what it has, and no new permission of the App.

## 11. Checks on the commit of the queue

**Question.** Does the queue wait for `bug-pipeline/approval` on its own commit, and does a report there merge the PR?

**Result.** Yes, both. Times of PR #4:

| Time | What happened |
| --- | --- |
| 10:53:21 | Queued. `state` is `QUEUED`, `headCommit` is `null` |
| by 10:53:38 | `AWAITING_CHECKS`, `headCommit` is there |
| 10:53:47 | `ci-ok` [green](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478602944) on it. The approval check of the PR's head is not taken over, and the queue waits |
| 10:54:08 | Report on `headCommit.oid` without Checks: write: HTTP 403. With [Checks: write only](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478637216): created |
| 10:54:12 | Merged as one commit with one parent. It is the very commit that the queue tested |

- `headCommit` was first seen 17 to 20 seconds after queueing for the first PR in the queue. For the PRs behind another one it stayed `null` until
  it was their turn. All ten answers with `QUEUED` in the log of the poll had `null`. One of them, PR #6 one second after it was queued, is in
  [`tests/fixtures/queue/queued.json`](../tests/fixtures/queue/queued.json). The poll kept only the part `pullRequest`; the two levels around it were put back by hand.
- From the last green check to the merge it took 3, 9 and 32 seconds.
- PR #8 got another commit for its second stay in the queue that reached `AWAITING_CHECKS`, and that one needed its own report.
- The facts can be read with the workflow's own token without any permission, because the repository is public.

**For the later plans.** A PR in the queue without a `headCommit` is normal: there is nothing to report yet. The queue's timeout must be
longer than the longest time between two scans, because each PR needs one scan while it waits.

## 12. Leaving the queue

**Question.** What does GitHub say when a PR leaves the queue?

**Result.** `reason` of `RemovedFromMergeQueueEvent` is a short word:

| What happened | `reason` | Actor | Afterwards |
| --- | --- | --- | --- |
| Merged (PRs #4, #6, #9) | **`merged`** | `github-merge-queue` | merged |
| Conflict with the PR before it ([PR #7](https://github.com/biodatageeks/bug-pipeline/pull/7)) | `merge_conflict` | `github-merge-queue` | open, `CONFLICTING`. Queueing it again: `Pull request has merge conflicts and Pull request not in mergeable state` |
| `ci-ok` [failed](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478839441) on the queue's commit ([PR #5](https://github.com/biodatageeks/bug-pipeline/pull/5)) | `failed_checks` | `github-merge-queue` | open, `CLEAN` |
| The App reported the approval as `failure` on the queue's commit ([PR #8](https://github.com/biodatageeks/bug-pipeline/pull/8)) | `failed_checks` | `github-merge-queue` | open, `CLEAN` |
| `dequeuePullRequest` by the App | `manual` | `biodatageeks-bug-pipeline` | open, `CLEAN`, can be queued again |
| A person took it out, with the same mutation ([PR #10](https://github.com/biodatageeks/bug-pipeline/pull/10)) | `manual` | that person | open |
| A person closed the queued PR (PR #10) | `manual` | `github-merge-queue` | closed |
| `ci-ok` was green, but nobody reported the approval on the queue's commit (PR #8) | `checks_timed_out` | `github-merge-queue` | open |

The raw answers are in [`tests/fixtures/queue/`](../tests/fixtures/queue/): `waiting`, `merged`, `merge_conflict`, `failed_checks`, `dequeued` (by
the App), `removed_by_a_person_and_closed` (both cases of PR #10: first closed, then reopened, queued and taken out) and `timeout`. Of the three merged
PRs only #6 is there; the events of #4 and #9 were read and say the same. There is none for the red approval alone: it is the second removal in `timeout`.

- **A merge is also a removal.** Whoever looks for PRs that left the queue must leave out `merged`.
- The conflict was found only when it was the PR's turn. Until then both PRs were `MERGEABLE` and queued. `beforeCommit` is `null` then.
- After a failed check the PR left the queue 24 and 31 seconds later. After another PR merged, `mergeable` was `UNKNOWN`,
  for about 3 seconds for PRs outside the queue and for over 30 seconds for the one whose turn it was.
- [`dequeuePullRequest`](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478806838) needs Contents: write; with Pull requests: write alone it is
  refused. For a PR that is not queued it answers `Failed to remove PR #8 "<title>"`, with type `UNPROCESSABLE`.
- The timeout was set to 30 minutes. The PR left the queue 35 minutes after it was queued (11:00:38 to 11:35:42). Its commit was first seen at 11:00:56.
  Why it took longer than 30 minutes is not known.
- **GitHub refused every push to the branch of a queued PR that was tried.** It
  [refused the App](https://github.com/biodatageeks/bug-pipeline/actions/runs/50479144183) (HTTP 409, a commit through the contents API):
  `Branches that are queued for merging cannot be updated. To modify this branch, dequeue the associated pull request.` A normal and a forced `git push` by an
  admin of the repository were refused with the same text (`GH006`). These two were done by hand, so no run shows them. A forced push by the App was not tried.
- **A PR that left the queue can be queued again** while the check on its head is green: the App did it with #5 and #8, and the maintainer with #10. Reporting it as
  `failure` there [prevents that](https://github.com/biodatageeks/bug-pipeline/actions/runs/50479327123): `Required status check "bug-pipeline/approval" is failing.`
- The same red check on the head of a PR that waited in the queue behind another one did not remove it in 15 seconds. `dequeuePullRequest` did.

## 13. Starting a release

**Question.** Can the PR App start a workflow with `repository_dispatch`, and can the pipeline see the run?

**Result.** Yes. `land-test-release.yml` was on `main` from commit `cc2c407` to `518cafe`, for about a minute.
[One run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478904300) sent the event:

| Step | Answer |
| --- | --- |
| `POST /dispatches`, type `bug-pipeline-release`, token with Contents: read | HTTP 403 |
| The same with **Contents: write**, 10:57:10 | HTTP 204, with no body and no id of a run |
| Runs of this workflow with `event=repository_dispatch`, read with the workflow's token without permissions | none for 6 seconds, then [the run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50478915687), first seen at 10:57:18. GitHub gives 10:57:13 as its creation |
| The same with `actions: read` | the run, green |

The run was on `main` with `main`'s newest commit. Its actor is `biodatageeks-bug-pipeline[bot]` and its title is `bug-pipeline-release`.

**For the later plans.** `start_release` gets no id back. The run has to be found by event and time, and the planned 15 minutes of patience
are plenty. The 204 says only that the event was accepted, not that a run started. Not tested: what comes back when the workflow is missing or
switched off.

## 14. Outputs of a called workflow that failed

On GitHub, the outputs of a called workflow reach the caller even though its build, one of its matrix jobs or the output job itself failed ([run](https://github.com/biodatageeks/bug-pipeline/actions/runs/50519471897), 2026-12-19), so an evidence comment also appears after a failed proof.
