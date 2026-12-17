# bug-pipeline

Tooling that will triage bug reports for three repositories: `polars-bio`, `datafusion-bio-formats` and `datafusion-bio-functions`.

Status: under construction. Nothing runs on issues yet.

## Layout

- `src/bugpipe/` - the Python package with the pipeline logic.
- `tests/` - unit tests for the package.
- `repro/` - runs a reproduction script in a locked-down container (`run.sh`) and the image for it.
- `config/` - shipped settings (`pipeline.toml`).
- `.github/workflows/` - GitHub Actions workflows (for now only CI).

## Running the tests

Install [uv](https://docs.astral.sh/uv/), then:

```
uv run pytest -q
uv run actionlint
```

The tests that run real containers need Docker and a network connection. They build the image `bug-pipeline-repro`:

```
uv run pytest -m docker -q
```

Run strangers' scripts in CI and not on your laptop: a script in the container has network access and can reach services on your own machine.
