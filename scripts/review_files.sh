#!/usr/bin/env bash
# Put what Claude reviews into the workspace: source/<repo> and case/.
#
#   bug-pipeline/scripts/review_files.sh <input>
#
# <input> is the artifact of `bugpipe review-admit`. Each repo of the set is taken at the head
# of its PR, the others at the starting point, all three without .git and links (get_source.sh).
# case/diff/<repo>.patch is the whole change of a PR against the starting point of the set.

set -euo pipefail

input=$1
heads=$input/meta/heads.json
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export GIT_LFS_SKIP_SMUDGE=1

commit() { # <repo> <base|heads>
  local found
  found=$(jq -r --arg r "$1" --arg k "$2" '.[$k][$r] // empty' "$heads")
  [[ -z $found || $found =~ ^[0-9a-f]{40}$ ]] || {
    echo "review_files.sh: not a commit" >&2
    exit 1
  }
  echo "$found"
}

mkdir -p case/diff
cp -R "$input/case/." case/
for repo in polars-bio formats functions; do
  base=$(commit "$repo" base) head=$(commit "$repo" heads)
  "$here/get_source.sh" source "$repo" "${head:-$base}"
  [ -n "$head" ] || continue
  name=polars-bio
  [ "$repo" = polars-bio ] || name=datafusion-bio-$repo
  git_dir=$(mktemp -d)
  git init --quiet --bare "$git_dir"
  git -C "$git_dir" fetch --quiet --depth 1 "https://github.com/biodatageeks/$name.git" "$base" "$head"
  git -C "$git_dir" -c core.attributesFile=/dev/null diff --no-ext-diff --no-textconv --binary \
    "$base" "$head" > "case/diff/$repo.patch"
  rm -rf "$git_dir"
done
