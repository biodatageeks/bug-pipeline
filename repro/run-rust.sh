#!/usr/bin/env bash
# Run an untrusted Rust program against one crate of datafusion-bio-formats or
# datafusion-bio-functions.
#
#   repro/run-rust.sh <checkout> <crate> <script.rs> <repeat> <out-dir>
#
# <checkout> is a git checkout of the repo and is not changed. <crate> is the
# name of a folder in its datafusion folder. The program has a main function and
# becomes an example of that crate: it can use the crate, its dependencies and
# its dev-dependencies.
#
# Four steps, each in a new container:
#   fetch    download the toolchain and the dependencies, without the program
#   crate    build the crate in release mode with all its features, without the
#            program and without network; if that fails, with its default features
#   compile  build the program in the same way, without network
#   script   run the program, once for each repeat
#
# Writes to <out-dir>:
#   status      present (a run exited 42), absent (all runs exited 0), error, or
#               unavailable if the checkout does not have the crate
#   output.txt  the last 20,000 bytes printed by the run that decided the status,
#               or by the step before it that failed. It ends with a line from
#               run-rust.sh if Cargo.lock changed, and one if the crate was built
#               with its default features. If the status is error or unavailable,
#               the last line is from run-rust.sh and gives the reason
#
# Exits 0 whatever the status is, and non-zero only if <out-dir> cannot be
# written or the call is interrupted.
#
# Settings (environment variables, none of them reach the container):
#   REPRO_RUST_IMAGE               image built from repro/rust/Dockerfile
#                                  [bug-pipeline-repro-rust]
#   REPRO_COMPILE_TIMEOUT_SECONDS  time limit for the crate and compile steps
#                                  together [2400]
#   REPRO_TIMEOUT_SECONDS          time limit for all repeats together [1200]
#   REPRO_MEMORY                   memory limit of a container [12g]
#   REPRO_KIND                     "feature" if the script is for a feature
#                                  request. Then a program that does not compile
#                                  only because an item it calls is missing
#                                  (rustc errors E0425, E0412, E0422, E0405,
#                                  E0432, E0433, E0599, E0560, E0609, E0061) gets the status present
#                                  [bug]
#
# Must work with bash 3.2 and without GNU timeout (macOS).

set -u
export LC_ALL=C

readonly SELF=run-rust.sh
readonly FETCH_TIMEOUT_SECONDS=600
# A program of a few lines can make the compiler write files of any size. The
# build steps may not write larger ones than this.
readonly MAX_FILE_BYTES=1073741824
# The examples that are added to the crate: the program, and one that only links
# the crate. Both need the same dependencies, so after the crate step only the
# program is left to compile.
readonly PROGRAM=bug_pipeline_repro
readonly EMPTY_PROGRAM=bug_pipeline_empty
# See common.sh.
readonly GRACE_SECONDS=30
readonly DOCKER_COMMAND_SECONDS=10

# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/common.sh" || exit 1

image=${REPRO_RUST_IMAGE:-bug-pipeline-repro-rust}
compile_timeout_seconds=${REPRO_COMPILE_TIMEOUT_SECONDS:-2400}

# The crate and compile steps. Arguments: the crate, the example and options for
# Cargo. All code of the example goes into one object file, so that
# MAX_FILE_BYTES limits it as a whole. A target in the configuration of the
# checkout would change the output folder, so the target is always given, and the
# example gets a link in a fixed place.
# shellcheck disable=SC2016 # expanded in the container
readonly BUILD='
set -eu
crate=$1 example=$2
shift 2
cd /repro/source
if [ -d "$CARGO_HOME/rustup" ]; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
fi
target=$(rustc -vV | sed -n "s/^host: //p")
cargo rustc --frozen --release --target "$target" \
  --manifest-path "datafusion/$crate/Cargo.toml" --example "$example" "$@" \
  -- -C codegen-units=1
ln -f "$CARGO_TARGET_DIR/$target/release/examples/$example" \
  "$CARGO_TARGET_DIR/$example"
'

# only_missing_items <build output>: succeeds if every compiler error is about an
# item that does not exist, and there is at least one. Cargo's closing lines
# ("could not compile", "aborting due to") are no errors of their own.
only_missing_items() {
  local errors
  errors=$(grep -E '^error(\[E[0-9]+\])?:' "$1" |
    grep -vE '^error: (could not compile|aborting due to)') || return 1
  [ -n "$errors" ] || return 1
  ! grep -qvE '^error\[E(0425|0412|0422|0405|0432|0433|0599|0560|0609|0061)\]:' <<<"$errors"
}

# add_example <name> <content>: add an example to the copy of the crate
add_example() {
  local file=examples/$1.rs
  mkdir -p "$crate_dir/examples" && rm -f "$crate_dir/$file" &&
    printf '%s' "$2" >"$crate_dir/$file" &&
    printf '\n[[example]]\nname = "%s"\npath = "%s"\n' "$1" "$file" \
      >>"$crate_dir/Cargo.toml"
}

# build <name> <example> <docker run arguments>...: build an example of the crate
# with the options in features. All builds share one deadline.
build() {
  local name=$1 example=$2
  shift 2
  run_step "$name" "$build_deadline" "$compile_timeout_seconds" \
    --network none --ulimit "fsize=$MAX_FILE_BYTES" \
    --mount "type=volume,src=$base-source,dst=/repro/source,readonly" \
    --mount "type=volume,src=$base-cargo,dst=/repro/cargo,readonly" \
    --mount "type=volume,src=$base-target,dst=/repro/target" \
    "$@" "$image" bash -c "$BUILD" build "$crate" "$example" \
    ${features[@]+"${features[@]}"}
}

if [ $# -lt 5 ]; then
  echo "usage: run-rust.sh <checkout> <crate> <script.rs> <repeat> <out-dir>" >&2
  exit 2
fi
checkout=$1 crate=$2 script=$3 repeat=$4 out_dir=$5
begin bug-pipeline-repro-rust

if [ $# -gt 5 ]; then
  refuse "expected 5 arguments, got $#"
fi
check_settings
check_seconds REPRO_COMPILE_TIMEOUT_SECONDS "$compile_timeout_seconds"
if ! [[ $crate =~ ^[a-z0-9][a-z0-9-]{0,59}$ ]]; then
  refuse "the crate must be a folder name such as bio-format-vcf"
fi

if ! copy_input "$script" "$work/script.rs"; then
  refuse "the script file is missing or cannot be read"
fi

source=$work/source
copy_checkout "$checkout" "$source"
crate_dir=$source/datafusion/$crate
if ! [ -f "$crate_dir/Cargo.toml" ]; then
  # An older version may not have the crate yet. That is no failure of the script.
  : >"$work/message"
  finish unavailable "$work/message" "$SELF: there is no crate in the folder \
datafusion/$crate of this version
"
fi
# An empty file takes the place of the program until the compile step.
if ! { add_example "$EMPTY_PROGRAM" $'fn main() {}\n' && add_example "$PROGRAM" ""; }; then
  refuse "cannot add an example to the crate"
fi

for name in source cargo target; do
  create_volume "$base-$name"
done

fetch_crate "datafusion/$crate/examples/$EMPTY_PROGRAM.rs"

# The program is not there yet, so only the crate itself can cause the fallback.
build_deadline=$((SECONDS + compile_timeout_seconds))
features=(--all-features)
build crate "$EMPTY_PROGRAM"
if [ -n "$problem" ] && [ "$exit_code" != timeout ]; then
  notes="$notes$SELF: the crate does not build with all its features, \
so only its default features are used
"
  features=()
  build crate-default "$EMPTY_PROGRAM"
fi
compiled=
if [ -z "$problem" ]; then
  compiled=yes
  build compile "$PROGRAM" --mount "type=bind,src=$work/script.rs,\
dst=/repro/source/datafusion/$crate/examples/$PROGRAM.rs,readonly"
fi
if [ -n "$problem" ]; then
  if [ -n "$compiled" ] && [ "${REPRO_KIND:-}" = feature ] &&
    [ "$exit_code" != timeout ] && only_missing_items "$work/output"; then
    # For a feature request, the item it asks for is not there: that is the answer.
    finish present "$work/output" "$SELF: the program does not compile, because \
an item that it calls does not exist
"
  fi
  fail "$work/output" "$problem"
fi

# The crate's files stay within reach, for example its test data.
run_repeats \
  --mount "type=volume,src=$base-source,dst=/repro/source,readonly" \
  --mount "type=volume,src=$base-target,dst=/repro/target,readonly" \
  "$image" "/repro/target/$PROGRAM"
