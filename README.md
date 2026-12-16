# bug-pipeline

Tooling that will triage bug reports for three repositories: `polars-bio`, `datafusion-bio-formats` and `datafusion-bio-functions`.

Status: under construction. Nothing runs on issues yet.

## Layout

- `src/bugpipe/` - the Python package with the pipeline logic.
- `tests/` - unit tests for the package.
- `config/` - shipped settings (`pipeline.toml`).
- `.github/workflows/` - GitHub Actions workflows (for now only CI).

## Running the tests

Install [uv](https://docs.astral.sh/uv/), then:

```
uv run pytest -q
uv run actionlint
```
