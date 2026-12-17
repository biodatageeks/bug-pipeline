#!/usr/bin/env bash
# Run the script of a triage against one version, in the containers of repro/.
#
#   scripts/reproduce.sh <target> <prepared-dir> <read-dir> <out-dir>
#
# <target> is release, master or upstream, <prepared-dir> comes from
# triage_versions.py and <read-dir> from `bugpipe check-read`. Takes REPO, CRATE
# and REPEAT from the environment. Writes status and output.txt to <out-dir>, as
# repro/run.sh and repro/run-rust.sh do; the status is `unavailable` if there is
# no such version, or if it does not have the crate. Exits non-zero only if the
# triage has to be tried again.

set -euo pipefail

# Test data in Git LFS stays a pointer: nobody needs it, and it cannot be fetched by URL.
export GIT_LFS_SKIP_SMUDGE=1

target=$1 prepared=$2 read=$3 out=$4
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# version <repo>: its tag or commit for this target, empty if there is none
version() {
  jq -r --arg target "$target" --arg repo "$1" '.[$target][$repo] // ""' "$prepared/versions.json"
}

unavailable() {
  mkdir -p "$out"
  echo unavailable >"$out/status"
  echo "$target is unavailable"
  exit 0
}

if [ "$REPO" = polars-bio ]; then
  if [ "$target" = release ]; then
    package=$(version polars-bio)
  else
    package=$(find "$prepared" -path "*/wheels/$target/*.whl")
  fi
  [ -n "$package" ] || unavailable
  docker build --quiet -t bug-pipeline-repro "$pipeline/repro"
  "$pipeline/repro/run.sh" "$package" "$read/script.py" "$REPEAT" "$out"
else
  commit=$(version "$REPO")
  [ -n "$commit" ] || unavailable
  git init --quiet checkout
  git -C checkout fetch --quiet --depth 1 "https://github.com/biodatageeks/datafusion-bio-$REPO.git" "$commit"
  git -C checkout checkout --quiet --detach FETCH_HEAD
  if [ "$target" = upstream ]; then
    # One pin per line, in the Cargo.toml of every crate that uses formats.
    files=$(git -C checkout grep -lE '^[^#]*github\.com/biodatageeks/datafusion-bio-formats' -- '*Cargo.toml')
    while read -r file; do
      PYTHONPATH="$pipeline/src" python3 -m bugpipe.repin "checkout/$file" --formats "$(version formats)"
    done <<<"$files"
  fi
  docker build --quiet -t bug-pipeline-repro-rust "$pipeline/repro/rust"
  "$pipeline/repro/run-rust.sh" checkout "$CRATE" "$read/script.rs" "$REPEAT" "$out"
fi
# One of the fixed words; the output is not printed.
echo "$target is $(cat "$out/status")"
