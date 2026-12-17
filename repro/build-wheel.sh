#!/usr/bin/env bash
# Build the wheel of polars-bio from a checkout that is not trusted: the code of a
# fix runs during the build too.
#
#   repro/build-wheel.sh <checkout> <formats> <functions> <out-dir>
#
# <checkout> comes from scripts/fix_sources.sh and is not changed. <formats> and
# <functions> are the commit or tag of these repos that the build must use, or
# `patched` if it must use the sources in <checkout>/.bug-pipeline.
#
# Each step runs in a new container:
#   fetch  download the toolchain and the dependencies. Cargo changes the lockfile
#          only for what comes from another place than before
#   tree   list the crates of datafusion-bio-* in the build, without network. The
#          build stops if one comes from elsewhere or is there twice
#   build  build the wheel as wheels.yml does, without network
#   copy   take the wheel out of the folder of the build
#
# Writes to <out-dir>:
#   status      built or error
#   output.txt  the last 20,000 bytes of the step that decided the status. If the
#               status is error, the last line is from build-wheel.sh
#   *.whl       the wheel, if the status is built
#
# Exits 0 whatever the status is, and non-zero only if <out-dir> cannot be
# written or the call is interrupted.
#
# Settings (environment variables, none of them reach the container):
#   REPRO_WHEEL_IMAGE            image built from repro/wheel/Dockerfile
#                                [bug-pipeline-repro-wheel]
#   REPRO_BUILD_TIMEOUT_SECONDS  time limit for all steps together [7200]
#   REPRO_MEMORY                 memory limit of a container [12g]
#
# Must work with bash 3.2 and without GNU timeout (macOS). Needs python3.

set -u
export LC_ALL=C

readonly SELF=build-wheel.sh
# See common.sh.
readonly GRACE_SECONDS=30
readonly DOCKER_COMMAND_SECONDS=10

here=$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source-path=SCRIPTDIR source=common.sh
. "$here/common.sh" || exit 1

image=${REPRO_WHEEL_IMAGE:-bug-pipeline-repro-wheel}
build_timeout_seconds=${REPRO_BUILD_TIMEOUT_SECONDS:-7200}

# maturin also looks at the dependencies for other targets.
readonly FETCH_ALL=$FETCH_SOURCE'
cargo fetch
'

# The graph that is built: default features, this target, no dev dependencies, the
# lockfile as it is. The whole list would not fit into the output.
# shellcheck disable=SC2016 # expanded in the container
readonly TREE='
set -eu -o pipefail
cd /repro/source
if [ -d "$CARGO_HOME/rustup" ]; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
fi
cargo tree --frozen --target "$(rustc -vV | sed -n "s/^host: //p")" -e normal,build \
  --prefix none --format "{p}" >/tmp/tree
grep datafusion-bio- /tmp/tree | sort -u
'

# The target is not given, as in wheels.yml.
# shellcheck disable=SC2016 # expanded in the container
readonly BUILD='
set -eu
cd /repro/source
if [ -d "$CARGO_HOME/rustup" ]; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
fi
maturin build --frozen --release --out /repro/target/bug-pipeline-wheels \
  --interpreter python3.12
'

# step <name> <docker run arguments>...: stop if the step fails
step() {
  local name=$1
  shift
  run_step "$name" "$deadline" "$build_timeout_seconds" "$@"
  if [ "$exit_code" = timeout ]; then
    problem="$problem for all steps"
  fi
  if [ -n "$problem" ]; then
    fail "$work/output" "$problem"
  fi
}

if [ $# -lt 4 ]; then
  echo "usage: build-wheel.sh <checkout> <formats> <functions> <out-dir>" >&2
  exit 2
fi
checkout=$1 formats=$2 functions=$3 out_dir=$4
repeat=1 # for check_settings
begin bug-pipeline-wheel

if [ $# -gt 4 ]; then
  refuse "expected 4 arguments, got $#"
fi
check_settings
check_seconds REPRO_BUILD_TIMEOUT_SECONDS "$build_timeout_seconds"
deadline=$((SECONDS + build_timeout_seconds))
source=$work/source
copy_checkout "$checkout" "$source"
for name in source cargo target; do
  create_volume "$base-$name"
done

step fetch \
  --mount "type=bind,src=$source,dst=/repro/checkout,readonly" \
  --mount "type=volume,src=$base-source,dst=/repro/source" \
  --mount "type=volume,src=$base-cargo,dst=/repro/cargo" \
  "$image" /bin/bash -c "$FETCH_ALL"

sources=(
  --network none
  --mount "type=volume,src=$base-source,dst=/repro/source,readonly"
  --mount "type=volume,src=$base-cargo,dst=/repro/cargo,readonly"
)
step tree "${sources[@]}" "$image" /bin/bash -c "$TREE"
if [ "$formats" = patched ]; then
  formats=/repro/source/.bug-pipeline/formats
fi
if [ "$functions" = patched ]; then
  functions=/repro/source/.bug-pipeline/functions
fi
if ! PYTHONPATH="$here/../src" python3 -m bugpipe.cargo_graph "$work/output" \
  --formats "$formats" --functions "$functions" >"$work/problems" 2>&1; then
  fail "$work/problems" "the build would not use the sources it has to use"
fi

step build "${sources[@]}" \
  --mount "type=volume,src=$base-target,dst=/repro/target" \
  "$image" /bin/bash -c "$BUILD"
mv "$work/output" "$work/build_output"

# The user of the container is not the owner of this folder. Nothing of the build
# runs while it is mounted.
mkdir "$work/wheels" && chmod 777 "$work/wheels"
step copy --network none \
  --mount "type=volume,src=$base-target,dst=/repro/target,readonly" \
  --mount "type=bind,src=$work/wheels,dst=/repro/wheels" \
  "$image" /bin/bash -c 'cp -P /repro/target/bug-pipeline-wheels/*.whl /repro/wheels/'
wheels=("$work/wheels"/*)
wheel=${wheels[0]}
if [ ${#wheels[@]} -ne 1 ] || [ -L "$wheel" ] || ! [ -f "$wheel" ] ||
  ! [[ ${wheel##*/} =~ ^polars_bio-[A-Za-z0-9_.+-]+\.whl$ ]]; then
  fail "$work/build_output" "the build did not make exactly one wheel of polars-bio"
fi
if ! cp -- "$wheel" "$out_dir/"; then
  fail "$work/build_output" "could not copy the wheel"
fi
finish built "$work/build_output"
