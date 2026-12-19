#!/usr/bin/env bash
# Get the sources of a set of fixes, without the fixes or with them.
#
#   scripts/fix_sources.sh <set> <start|fix> <out-dir>
#
# <set> has a folder for each repo of the set (polars-bio, formats, functions) with:
#   commit       the starting point
#   tests.patch  the part of the patch that only has tests; may be missing or empty
#   rest.patch   all the rest; may be missing or empty
# A repo without a patch can have a folder too: then the others use that commit of it.
#
# Writes <out-dir>/<repo>, a checkout of the starting point with the tests, and for `fix`
# with the rest of the patch. Each checkout can be used on its own:
#   - In functions and polars-bio, the pins of the repos before them are those of the set.
#   - For `fix`, the patched sources of these repos are in .bug-pipeline/<repo>, and a
#     [patch] in Cargo.toml makes Cargo use them. No patch may have such a folder.
# If polars-bio is there, writes <out-dir>/commits.json like wheels.yml. For `fix` it also
# has `patched`, the repos with a patch, so it is never the same as one of wheels.yml.
#
# Runs nothing from the sources.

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

set_dir=$1 side=$2 out=$3
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$pipeline/src"

case $side in
  start) parts=(tests) ;;
  fix) parts=(tests rest) ;;
  *)
    echo "fix_sources.sh: expected start or fix" >&2
    exit 1
    ;;
esac

# patched <repo>: whether its source differs from the commit, apart from tests
patched() {
  [ "$side" = fix ] && [ -s "$set_dir/$1/rest.patch" ]
}

# get <repo> <folder>: the starting point with the patch, without links to other repos
get() {
  local name=$1 commit part
  [ "$1" = polars-bio ] || name=datafusion-bio-$1
  commit=$(cat "$set_dir/$1/commit")
  if ! [[ $commit =~ ^[0-9a-f]{40}$ ]]; then
    echo "fix_sources.sh: the commit of $1 is not a commit" >&2
    exit 1
  fi
  git init --quiet "$2"
  fetch_retry git -C "$2" fetch --quiet --depth 1 "https://github.com/biodatageeks/$name.git" "$commit"
  git -C "$2" checkout --quiet --detach FETCH_HEAD
  for part in "${parts[@]}"; do
    if [ -s "$set_dir/$1/$part.patch" ]; then
      git -C "$2" apply --whitespace=nowarn - <"$set_dir/$1/$part.patch"
    fi
  done
  if [ -e "$2/.bug-pipeline" ] || [ -L "$2/.bug-pipeline" ]; then
    echo "fix_sources.sh: $1 has something in the place for the other repos" >&2
    exit 1
  fi
}

# pin <repo> <checkout>: pin the repo to its commit in the set, if it is there
pin() {
  local files file
  [ -f "$set_dir/$1/commit" ] || return 0
  # One pin per line, in the Cargo.toml of every crate that uses the repo. The patch
  # can have added one of these files, and git does not know it yet.
  files=$(git -C "$2" grep --untracked --no-exclude-standard -lE \
    "^[^#]*github\.com/biodatageeks/datafusion-bio-$1" -- '*Cargo.toml' ':!.bug-pipeline')
  while read -r file; do
    python3 -m bugpipe.repin "$2/$file" "--$1" "$(cat "$set_dir/$1/commit")"
  done <<<"$files"
}

# use <repo> <checkout>: make the checkout use this repo as it is in the set
use() {
  pin "$1" "$2"
  if patched "$1"; then
    get "$1" "$2/.bug-pipeline/$1"
    if [ "$1" = functions ]; then
      pin formats "$2/.bug-pipeline/functions"
    fi
    rm -rf "$2/.bug-pipeline/$1/.git"
    python3 -m bugpipe.link "$2/Cargo.toml" "$1"
  fi
}

mkdir -p "$out"
for repo in formats functions polars-bio; do
  if [ -f "$set_dir/$repo/commit" ]; then
    get "$repo" "$out/$repo"
  fi
done
if [ -d "$out/functions" ]; then
  use formats "$out/functions"
fi
if [ -d "$out/polars-bio" ]; then
  use formats "$out/polars-bio"
  use functions "$out/polars-bio"
  names=()
  for repo in formats functions polars-bio; do
    if patched "$repo"; then
      names+=("$repo")
    fi
  done
  python3 -m bugpipe.repin "$out/polars-bio/Cargo.toml" --show |
    jq --arg polars_bio "$(cat "$set_dir/polars-bio/commit")" \
      '. + {polars_bio: $polars_bio} + if $ARGS.positional == [] then {}
        else {patched: $ARGS.positional} end' \
      --args ${names[@]+"${names[@]}"} >"$out/commits.json"
fi
