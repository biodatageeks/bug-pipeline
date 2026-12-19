#!/usr/bin/env bash
# Get the wheel of polars-bio for one side of a proof.
#
#   scripts/build_wheel.sh <sources> <out-dir> [<wheels>]
#
# <sources> comes from fix_sources.sh. <wheels> has the artifacts of wheels.yml, each in
# a folder of its own. If one of them is of the same commits, it is taken and nothing is
# built. Otherwise the wheel is built in containers and has to pass smoke_wheel.py.
#
# Writes to <out-dir> the wheel, commits.json and source, which has the name of what built
# the wheel: wheels.yml (on the runner) or build-wheel.sh (in containers). Writes the end of the output of the build
# to <out-dir>.txt. That output is not printed, because the code of a fix can write in it,
# and GitHub takes some lines as commands. Exits non-zero if there is no wheel.

set -euo pipefail

sources=$1 out=$2 wheels=${3:-}
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=scripts/docker_retry.sh
. "$pipeline/scripts/docker_retry.sh"
commits=$sources/commits.json

mkdir -p "$out"
if [ -n "$wheels" ]; then
  for other in "$wheels"/*/commits.json; do
    if [ -f "$other" ] && jq -es '.[0] == .[1]' "$other" "$commits" >/dev/null; then
      cp "$(dirname "$other")"/*.whl "$commits" "$out/"
      echo wheels.yml >"$out/source"
      echo "The wheel of wheels.yml is of the same commits."
      exit 0
    fi
  done
fi

# source_of <repo>: its commit or tag, or `patched`
source_of() {
  jq -r --arg repo "$1" \
    'if .patched // [] | index($repo) then "patched" else .[$repo] end' "$commits"
}

repro=$pipeline/repro
docker_build_retry --quiet -t bug-pipeline-repro-rust "$repro/rust"
docker_build_retry --quiet -t bug-pipeline-repro-wheel "$repro/wheel"
docker_build_retry --quiet -t bug-pipeline-repro "$repro"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
"$repro/build-wheel.sh" "$sources/polars-bio" \
  "$(source_of formats)" "$(source_of functions)" "$work/build"
cp "$work/build/output.txt" "$out.txt"
if [ "$(cat "$work/build/status")" != built ]; then
  echo "The build failed." >&2
  exit 1
fi
wheel=$(echo "$work/build"/*.whl)
REPRO_TIMEOUT_SECONDS=300 "$repro/run.sh" "$wheel" "$pipeline/scripts/smoke_wheel.py" 1 "$work/smoke"
if [ "$(cat "$work/smoke/status")" != absent ]; then
  cp "$work/smoke/output.txt" "$out.txt"
  echo "The wheel does not work in the image for the scripts." >&2
  exit 1
fi
cp "$wheel" "$commits" "$out/"
echo build-wheel.sh >"$out/source"
echo "The wheel is built."
