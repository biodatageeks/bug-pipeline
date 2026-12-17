#!/usr/bin/env bash
# Temporary, for docs/check-results.md. Outside the sandbox, before Claude.
set -euo pipefail
W=$GITHUB_WORKSPACE
cd "$W"
t() { local s=$SECONDS; "$@"; echo "PREPARE $1 ${2-}: $((SECONDS - s)) s"; }
mkdir -p logs ~/.cache ~/.composer ~/.docker ~/.dotnet ~/.npm ~/.nvm
touch ~/.cargo/config ~/.cargo/config.toml ~/.curlrc
t sudo systemctl disable --now docker.socket docker
get() {
  for repo in polars-bio formats functions; do bug-pipeline/scripts/get_source.sh source "$repo" HEAD; done
}
t get
rust() { for repo in polars-bio formats functions; do (cd "source/$repo" && rustup toolchain install); done; }
t rust
# Read by cargo in every folder below source/, in the sandbox too, where a variable might not arrive.
mkdir -p source/.cargo
cat > source/.cargo/config.toml <<'TOML'
[profile.dev]
debug = "line-tables-only"
[profile.dev.package."*"]
debug = false
TOML
(
  cat source/.cargo/config.toml
  for repo in formats; do
    echo "[patch.\"https://github.com/biodatageeks/datafusion-bio-$repo.git\"]"
    (cd "source/$repo" && cargo metadata --no-deps --format-version 1) |
      jq -r '.packages[] | "\(.name) = { path = \"\(.manifest_path | rtrimstr("/Cargo.toml"))\" }"'
  done
) > logs/patched.toml
venv() {
  # The system's Python: the one of setup-uv is in $RUNNER_TEMP, which the sandbox hides.
  # Copies, because links into uv's cache would let a command change the packages of bugpipe.
  export UV_PROJECT_ENVIRONMENT=$W/venv UV_PYTHON=/usr/bin/python3.12 UV_LINK_MODE=copy
  (cd source/polars-bio && uv sync --quiet --locked --no-install-project --extra test --extra pandas)
  uv pip install --quiet --python "$W/venv" pip
}
t venv
du -sm venv | sed 's/^/PREPARE venv MB: /'
