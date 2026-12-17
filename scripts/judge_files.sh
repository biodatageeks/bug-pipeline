#!/usr/bin/env bash
# Put everything the judge reads into the current folder:
#
#   scripts/judge_files.sh <prepared-dir> <read-dir> <runs-dir>
#
#   case/                    the issue, the script, the versions and the runs
#   source/<repo>            the three repos at the versions of `master`
#   source-upstream/<repo>   a repo whose version differs for `upstream`

set -euo pipefail

prepared=$1 read=$2 runs=$3

# The runs come from a job that ran a stranger's code: follow no link out of them.
find "$prepared" "$read" "$runs" -type l -delete

mkdir case
# One array item per line of text: the Read tool cuts very long lines.
jq '.body |= split("\n") | .comments[].body |= split("\n")' "$read/issue.json" >case/issue.json
jq 'del(.script)' "$read/read.json" >case/read.json
cp "$read"/script.* "$prepared/versions.json" case/
cp -R "$runs" case/runs

# get <folder> <repo> <tag or commit>
get() {
  local name=polars-bio
  [ "$2" = polars-bio ] || name=datafusion-bio-$2
  git init --quiet "$1/$2"
  git -C "$1/$2" fetch --quiet --depth 1 "https://github.com/biodatageeks/$name.git" "$3"
  git -C "$1/$2" checkout --quiet --detach FETCH_HEAD
  rm -rf "$1/$2/.git"
}

list=$(jq -r '.upstream as $u | .master | to_entries[] | "\(.key) \(.value) \($u[.key])"' case/versions.json)
while read -r repo master upstream; do
  get source "$repo" "$master"
  if [ "$upstream" != null ] && [ "$upstream" != "$master" ]; then
    get source-upstream "$repo" "$upstream"
  fi
done <<<"$list"
find source* -type l -delete
