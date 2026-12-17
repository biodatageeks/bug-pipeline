#!/usr/bin/env bash
# Put everything the judge reads into the current folder:
#
#   scripts/judge_files.sh <prepared-dir> <read-dir> <runs-dir>
#
#   case/                    the issue, the script, the versions, the runs, and what
#                            is known about the source of the release
#   source/<repo>            the three repos at the versions of `master`
#   source-upstream/<repo>   a repo whose version differs for `upstream`
#   source-release/<repo>    a repo whose code differs for `release`

set -euo pipefail

prepared=$1 read=$2 runs=$3
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# A job that ran a stranger's code could have replaced any of these files: follow
# no link out of them, and check the versions again before git gets them.
find "$prepared" "$read" "$runs" -type l -delete
python3 "$scripts/triage_versions.py" --check "$prepared/versions.json"

mkdir case
# One array item per line of text: the Read tool cuts very long lines.
jq '.body |= split("\n") | .comments[].body |= split("\n")' "$read/issue.json" >case/issue.json
jq 'del(.script)' "$read/read.json" >case/read.json
cp "$read"/script.* "$prepared/versions.json" case/
cp -R "$runs" case/runs

list=$(jq -r '.upstream as $u | .release as $r | .master | to_entries[] |
  "\(.key) \(.value) \($u[.key]) \($r[.key])"' case/versions.json)
while read -r repo master upstream release; do
  "$scripts/get_source.sh" source "$repo" "$master"
  if [ "$upstream" != null ] && [ "$upstream" != "$master" ]; then
    "$scripts/get_source.sh" source-upstream "$repo" "$upstream"
  fi
  # Only one more thing for the judge, so the triage goes on without it.
  if [ "$release" = null ]; then
    found="version not known"
  elif [ "$release" = "$master" ]; then
    found="same code as master"
  elif ! "$scripts/get_source.sh" source-release "$repo" "$release"; then
    rm -rf "source-release/$repo"
    found="could not be fetched"
  elif diff -r "source/$repo" "source-release/$repo" >/dev/null; then
    # A tag and a commit can be the same code.
    rm -r "source-release/$repo"
    found="same code as master"
  else
    found=here
  fi
  echo "$repo: $found" >>case/source-release.txt
done <<<"$list"
