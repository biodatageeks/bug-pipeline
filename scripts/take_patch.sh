#!/bin/bash
# Write what Claude changed in one of the three repos as a patch.
#
#   scripts/take_patch.sh <polars-bio|formats|functions> <tree> <clean git folder> <out>
#
# The result is <out>/<repo>.patch, against the commit in HEAD of the clean folder. There
# is no such file if nothing has changed. Left out are all lockfiles: a build with local
# copies of the other repos changes them, and the job that opens the PR writes them anew.
#
# Exits with 3 if there are new files that .gitignore names, other than build output: the
# patch would miss them. Only their number is shown.
#
# <clean git folder> is the .git of the starting point. The job puts it into $RUNNER_TEMP
# before Claude starts, where Claude's commands cannot write:
#
#   mv source/<repo>/.git "$RUNNER_TEMP/clean/<repo>"
#
# Claude may get a copy of it as source/<repo>/.git. That one is never used here, because
# its config and hooks can start programs.
#
# This script runs outside of Claude's sandbox, after commands that could write new files in
# the workspace, the home folder and /tmp. So it starts only programs of the system, reads
# no settings from there, and writes only to the clean folder and to <out>, which belong in
# $RUNNER_TEMP. Call it from there too, with absolute paths.

set -euo pipefail

fail() {
  echo "take_patch.sh: $1" >&2
  exit "${2:-1}"
}

case $1 in
  polars-bio | formats | functions) repo=$1 ;;
  *) fail "unknown repo" ;;
esac

# On a Mac, where only the tests run, the git of the system is too old.
if [ "$(/usr/bin/uname)" = Linux ]; then
  export PATH=/usr/bin:/bin
fi
# No setting of the job or the machine: only those in the clean folder and the ones below.
for name in "${!GIT_@}"; do
  unset "$name"
done
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_SYSTEM=/dev/null GIT_CONFIG_GLOBAL=/dev/null

clean=$(cd -P -- "$3" && pwd)
mkdir -p -- "$4"
patch=$(cd -P -- "$4" && pwd)/$repo.patch
rm -f -- "$patch"

# Claude's commands can put a link in the place of a folder. Git would follow one above
# the tree, and the patch would hold files from anywhere on the machine. From here on
# everything is relative to the folder that was checked.
case $2 in
  /*) tree=${2%/} ;;
  *) tree=$(pwd -P)/${2%/} ;;
esac
cd -P -- "$tree"
[ "$(pwd -P)" = "$tree" ] || fail "there is a link in the path of the tree"

# An index and objects of its own, so that the clean folder stays as it is. The new index
# knows no file times, so git reads every file.
work=$(mktemp -d "$clean/take-patch.XXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/objects"
export GIT_INDEX_FILE=$work/index GIT_OBJECT_DIRECTORY=$work/objects
export GIT_ALTERNATE_OBJECT_DIRECTORIES=$clean/objects

# The attributes come from the starting point, not from the tree: they could hide a change.
# What git says is not shown, because it names files of the tree.
clean_git() {
  git --git-dir="$clean" --work-tree=. --attr-source=HEAD \
    -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.untrackedCache=false \
    -c core.attributesFile=/dev/null -c core.excludesFile=/dev/null \
    -c core.autocrlf=false -c core.fileMode=true -c core.symlinks=true \
    -c filter.lfs.process= -c filter.lfs.clean= -c filter.lfs.smudge= -c filter.lfs.required=false \
    "$@" 2>/dev/null || fail "git $1 failed"
}
# A filter is a program that git starts on the files. The attributes of functions name
# the one of git-lfs, which is off above. No other may be set up in the clean folder.
if git --git-dir="$clean" config --get-regexp '^filter\.' >/dev/null 2>&1; then
  fail "the clean folder has a filter"
fi
clean_git read-tree HEAD
clean_git add --all -- .
# New files that a .gitignore names, also one that Claude wrote. Build output is no part of a fix.
ignored=$(clean_git ls-files -z --others --ignored --exclude-standard -- . \
  ':(exclude,glob)**/target/**' ':(exclude,glob)**/.venv/**' ':(exclude,glob)**/__pycache__/**' \
  ':(exclude,glob)**/.pytest_cache/**' ':(exclude,glob)**/.mypy_cache/**' ':(exclude,glob)**/.ruff_cache/**' \
  ':(exclude,glob)**/.hypothesis/**' ':(exclude,glob)**/*.egg-info/**' ':(exclude,glob)**/*.so' \
  ':(exclude,glob)**/*.pyd' ':(exclude,glob)**/*.pyc' ':(exclude,glob)**/*.dylib' ':(exclude,glob)**/.DS_Store' \
  ':(exclude,glob)**/.coverage' ':(exclude,glob)**/Cargo.lock' ':(exclude,glob)**/uv.lock' \
  ':(exclude,glob)**/poetry.lock' | tr -cd '\0' | wc -c | tr -d ' ')
if [ "$ignored" != 0 ]; then
  fail "$ignored new files are ignored by a .gitignore, so the patch would miss them" 3
fi
# check_patch in src/bugpipe/patch.py writes the patch again with the same options.
clean_git diff --cached --binary --full-index --no-renames --no-ext-diff --no-textconv \
  --no-color --src-prefix=a/ --dst-prefix=b/ HEAD -- . \
  ':(exclude,glob)**/Cargo.lock' ':(exclude,glob)**/uv.lock' ':(exclude,glob)**/poetry.lock' \
  >"$work/patch"
if [ -s "$work/patch" ]; then
  mv -- "$work/patch" "$patch"
fi
