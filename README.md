# bug-pipeline

Triages bug reports for three repositories: `polars-bio`, `datafusion-bio-formats` and `datafusion-bio-functions`.

Status: under construction. Triage is not live: nothing runs on issues unless a maintainer starts it by hand.

## How it works

`scan.yml` looks for new issues every 10 minutes and starts `triage.yml` for each. A triage has these jobs:

1. `admit` checks the stop switch and the daily limits and records the start on the branch `state`.
2. `read`: Claude reads the report and the source of the three repos, and writes a script that exits with 42 if the bug is there.
3. `prepare` finds the versions to test and gets the wheels that `wheels.yml` builds.
4. `run` starts the script in a container, against the latest release, master, and master with the newest upstream code.
5. `judge`: Claude reads the results and the source, and gives a verdict. If the script did not work, the triage fails and is tried again with a new one.
6. `publish` checks the verdict against the results, then writes one comment and the labels.
7. `finish` records the end. After three failures in a row, `give-up` hands the issue to a maintainer.

Reports are written by strangers. So no job that runs Claude or the script has a token that can write, and no job that can write runs either of them.

Try it on an issue, without writing anything to it. The result is in the summary of the run:

```
gh workflow run triage.yml -f repo=polars-bio -f number=535
```

## Going live

1. Run `uv run bugpipe init-state` once, with a `GH_TOKEN` that can write to this repository. It creates the empty record of runs; without it every triage stops with an error.
2. Set the repository variable `TRIAGE_SINCE` to a UTC time such as `2026-12-17T12:00:00Z`. Older issues are left alone.
3. Set the repository variable `PIPELINE_ENABLED` to `true`. Any other value stops new work.

## Layout

- `src/bugpipe/` - the Python package with the pipeline logic.
- `tests/` - unit tests for the package.
- `repro/` - runs a reproduction in locked-down containers, and the images for it: a Python script against polars-bio (`run.sh`), or a Rust program against a crate of the other two repositories (`run-rust.sh`).
- `scripts/` - the steps of the workflows that are longer than a few lines.
- `prompts/` and `schemas/` - what Claude is asked, and the form of its answers.
- `config/` - the limits (`pipeline.toml`) and what Claude may not read (`claude-settings.json`).
- `.github/workflows/` - GitHub Actions workflows.

## Running the tests

Install [uv](https://docs.astral.sh/uv/), then:

```
uv run pytest -q
uv run actionlint
```

The tests that run real containers need Docker and a network connection. They build the images `bug-pipeline-repro` and `bug-pipeline-repro-rust`:

```
uv run pytest -m docker -q
```

Run strangers' scripts in CI and not on your laptop: a script in the container has network access and can reach services on your own machine.
