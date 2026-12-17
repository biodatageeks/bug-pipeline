#!/usr/bin/env bash
# Put the source of one of the three repos into a folder, for Claude to read.
#
#   scripts/get_source.sh <folder> <polars-bio|formats|functions> <tag, commit or HEAD>
#
# The result is <folder>/<repo>, without .git and without symbolic links, so that
# nothing in it leads out of the folder.

set -euo pipefail

# Test data in Git LFS stays a pointer: nobody needs it, and it cannot be fetched by URL.
export GIT_LFS_SKIP_SMUDGE=1

case $2 in
  polars-bio) name=polars-bio ;;
  formats | functions) name=datafusion-bio-$2 ;;
  *)
    echo "get_source.sh: unknown repo" >&2
    exit 1
    ;;
esac
to=$1/$2
git init --quiet "$to"
git -C "$to" fetch --quiet --depth 1 "https://github.com/biodatageeks/$name.git" "$3"
git -C "$to" checkout --quiet --detach FETCH_HEAD
rm -rf "$to/.git"
find "$to" -type l -delete
