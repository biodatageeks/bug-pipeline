#!/usr/bin/env bash
# Run the script of a triage against one version, in the containers of repro/.
#
#   scripts/reproduce.sh <target> <prepared-dir> <read-dir> <out-dir>
#
# <target> is release, master or upstream, <prepared-dir> comes from
# triage_versions.py and <read-dir> from `bugpipe check-read`.
#
# For the proof of a fix, <target> is start or fix. Then <prepared-dir> has the result
# of fix_sources.sh in <target>, or that of build_wheel.sh in wheels/<target> if the
# issue is in polars-bio. If it is missing, this fails. Then <out-dir> also has the
# file wheel, which says where the wheel comes from. Takes REPO, CRATE
# and REPEAT from the environment. Writes status and output.txt to <out-dir>, as
# repro/run.sh and repro/run-rust.sh do; the status is `unavailable` if there is
# no such version, or if it does not have the crate. Exits non-zero only if the
# triage has to be tried again.

set -euo pipefail

# Run a git fetch from GitHub, again after 15 s and 30 s if it fails: the network breaks now and then.
fetch_retry() {
  local attempt wait
  for attempt in 1 2 3; do
    "$@" && return 0
    case $attempt in 1) wait=15 ;; 2) wait=30 ;; *) wait= ;; esac
    if [ -n "$wait" ]; then
      echo "git fetch failed (attempt $attempt of 3), trying again in $wait s" >&2
      sleep "$wait"
    else
      echo "git fetch failed (attempt 3 of 3)" >&2
    fi
  done
  return 1
}

# Test data in Git LFS stays a pointer: nobody needs it, and it cannot be fetched by URL.
export GIT_LFS_SKIP_SMUDGE=1

target=$1 prepared=$2 read=$3 out=$4
# For a feature request, run-rust.sh counts a missing item as the feature being missing.
REPRO_KIND=$(jq -r '.kind // ""' "$read/read.json" 2>/dev/null || true)
export REPRO_KIND
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=scripts/docker_retry.sh
. "$pipeline/scripts/docker_retry.sh"

# version <repo>: its tag or commit for this target, empty if there is none
version() {
  jq -r --arg target "$target" --arg repo "$1" '.[$target][$repo] // ""' "$prepared/versions.json"
}

proof=
if [ "$target" = start ] || [ "$target" = fix ]; then
  proof=yes
fi

unavailable() {
  mkdir -p "$out"
  echo unavailable >"$out/status"
  echo "$target is unavailable"
  exit 0
}

if [ "$REPO" = polars-bio ]; then
  if [ -n "$proof" ]; then
    package=$(find "$prepared/wheels/$target" -maxdepth 1 -name '*.whl' 2>/dev/null || true)
    # The wheel is not trusted. See repro/run.sh.
    export REPRO_PROOF=1
  elif [ "$target" = release ]; then
    package=$(version polars-bio)
  else
    package=$(find "$prepared" -path "*/wheels/$target/*.whl")
  fi
  if [ -z "$package" ] && [ -n "$proof" ]; then
    echo "there is no wheel for $target" >&2
    exit 1
  fi
  [ -n "$package" ] || unavailable
  docker_build_retry --quiet -t bug-pipeline-repro "$pipeline/repro"
  "$pipeline/repro/run.sh" "$package" "$read/script.py" "$REPEAT" "$out"
  if [ -n "$proof" ]; then
    cp "$prepared/wheels/$target/source" "$out/wheel"
  fi
elif [ -n "$proof" ]; then
  docker_build_retry --quiet -t bug-pipeline-repro-rust "$pipeline/repro/rust"
  "$pipeline/repro/run-rust.sh" "$prepared/$target/$REPO" "$CRATE" "$read/script.rs" \
    "$REPEAT" "$out"
else
  commit=$(version "$REPO")
  [ -n "$commit" ] || unavailable
  git init --quiet checkout
  fetch_retry git -C checkout fetch --quiet --depth 1 "https://github.com/biodatageeks/datafusion-bio-$REPO.git" "$commit"
  git -C checkout checkout --quiet --detach FETCH_HEAD
  if [ "$target" = upstream ]; then
    # One pin per line, in the Cargo.toml of every crate that uses formats.
    files=$(git -C checkout grep -lE '^[^#]*github\.com/biodatageeks/datafusion-bio-formats' -- '*Cargo.toml')
    while read -r file; do
      PYTHONPATH="$pipeline/src" python3 -m bugpipe.repin "checkout/$file" --formats "$(version formats)"
    done <<<"$files"
  fi
  docker_build_retry --quiet -t bug-pipeline-repro-rust "$pipeline/repro/rust"
  "$pipeline/repro/run-rust.sh" checkout "$CRATE" "$read/script.rs" "$REPEAT" "$out"
fi
# One of the fixed words; the output is not printed.
echo "$target is $(cat "$out/status")"
