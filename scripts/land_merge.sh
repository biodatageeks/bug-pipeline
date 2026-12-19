#!/usr/bin/env bash
# Propose the landing commit of a PR: merge master into it and move its pins to release tags.
#
#   scripts/land_merge.sh <functions|polars-bio> <head> <master> <pins.json> <out-dir>
#
# <head> is the commit of the PR, <master> one of master, and pins.json has the tags to pin:
# {"formats": "v1.17.1"}. Writes to <out-dir>:
#   result             `merged` or `conflict`, written last
#   conflicts.txt      the files with a conflict, one a line
#   <repo>.lock.patch  if merged: the pins and their Cargo.lock, on top of the merge
# In the merge every Cargo.toml and the Cargo.lock are master's, so a conflict in them is none.
# A conflict in any other file is left to a person.
#
# Cargo reads the manifests of the repo, so this runs in a job without any secret. The job
# that pushes computes the merge again and checks the patch (push_landing in pulls.py).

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

fail() {
  echo "land_merge.sh: $1" >&2
  exit 1
}

case $1 in
  functions) name=datafusion-bio-functions ;;
  polars-bio) name=polars-bio ;;
  *) fail "only functions and polars-bio pin other repos" ;;
esac
repo=$1 head=$2 master=$3 record=$4 out=$5
[[ $head =~ ^[0-9a-f]{40}$ && $master =~ ^[0-9a-f]{40}$ ]] || fail "the head or master is not a commit"

# Test data in Git LFS stays a pointer, and no filter of the repo runs.
export GIT_LFS_SKIP_SMUDGE=1
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
safe_git() {
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.attributesFile=/dev/null \
    -c filter.lfs.smudge= -c filter.lfs.clean= -c filter.lfs.process= -c filter.lfs.required=false \
    -c user.name=bug-pipeline -c user.email=bug-pipeline@invalid "$@"
}

# The pins, as `<repo>=<tag>` lines.
pins=$(python3 - "$record" "$repo" <<'PY'
import json, re, sys
pins = json.load(open(sys.argv[1]))
if not pins:
    sys.exit("land_merge.sh: there is no release tag to pin")
for name, tag in pins.items():
    if name not in ("formats", "functions") or name == sys.argv[2] or not re.fullmatch(r"v[0-9][A-Za-z0-9._+-]*", tag):
        sys.exit("land_merge.sh: pins.json has a pin of an unknown form")
    print(f"{name}={tag}")
PY
)
args=()
while read -r pin; do args+=("$pin"); done <<<"$pins"

mkdir -p "$out"
out=$(cd "$out" && pwd)
rm -f "$out/result" "$out/conflicts.txt" "$out/$repo.lock.patch"
tree=$(mktemp -d)
trap 'rm -rf "$tree"' EXIT
safe_git init --quiet --template= "$tree"
# With the history: the merge starts from the last common commit.
fetch_retry safe_git -C "$tree" fetch --quiet --no-tags "https://github.com/biodatageeks/$name.git" "$head" "$master"

merged=$(PYTHONPATH="$scripts/../src" python3 -m bugpipe.merge_tree "$tree" "$head" "$master" "$out/conflicts.txt")
if [ -s "$out/conflicts.txt" ]; then
  echo conflict >"$out/result"
  exit 0
fi
safe_git -C "$tree" checkout --quiet --detach "$(safe_git -C "$tree" commit-tree "$merged" -m merged)"

"$scripts/update_lock.sh" "$repo" "$tree" "$out/$repo.lock.patch" "${args[@]}"
echo merged >"$out/result"
