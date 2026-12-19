#!/usr/bin/env bash
# Run one new test of a fix, in the containers of repro/.
#
#   scripts/run_new_test.sh <start|fix> <prepared-dir> <out-dir>
#
# <prepared-dir> is the one of reproduce.sh. Takes TEST_REPO, TEST_KIND (rust or python),
# TEST_CRATE (only for rust), TEST_FILE and TEST_NAME from the environment. Writes what
# repro/run-tests.sh writes, and for python the file wheel, which says where the wheel
# comes from. Exits non-zero only if there is no result.

set -euo pipefail

side=$1 prepared=$2 out=$3
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=scripts/docker_retry.sh
. "$pipeline/scripts/docker_retry.sh"

case $TEST_KIND in
  rust)
    docker_build_retry --quiet -t bug-pipeline-repro-rust "$pipeline/repro/rust"
    what=$TEST_CRATE
    ;;
  python)
    docker_build_retry --quiet -t bug-pipeline-repro "$pipeline/repro"
    docker_build_retry --quiet -t bug-pipeline-repro-pytest "$pipeline/repro/pytest"
    what=$(find "$prepared/wheels/$side" -maxdepth 1 -name '*.whl')
    ;;
  *)
    echo "TEST_KIND must be rust or python" >&2
    exit 1
    ;;
esac
"$pipeline/repro/run-tests.sh" "$prepared/$side/$TEST_REPO" "$TEST_KIND" "$what" \
  "$TEST_FILE" "$TEST_NAME" "$out"
if [ "$TEST_KIND" = python ]; then
  cp "$prepared/wheels/$side/source" "$out/wheel"
fi
# One of the fixed words; the output is not printed.
echo "the new test on $side is $(cat "$out/status")"
