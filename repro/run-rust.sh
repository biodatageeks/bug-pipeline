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
# Three steps, each in a new container:
#   fetch    download the toolchain and the dependencies, without the program
#   compile  build the program in release mode, without network
#   script   run the program, once for each repeat
#
# Writes to <out-dir>:
#   status      present (a run exited 42), absent (all runs exited 0) or error
#   output.txt  the last 20,000 bytes printed by the run that decided the status,
#               or by the fetch or compile step if it failed. In that case, and
#               if a time limit was reached, the last line says so
#
# Exits 0 whatever the status is, and non-zero only if <out-dir> cannot be
# written or the call is interrupted.
#
# Settings (environment variables, none of them reach the container):
#   REPRO_RUST_IMAGE               image built from repro/rust/Dockerfile
#                                  [bug-pipeline-repro-rust]
#   REPRO_COMPILE_TIMEOUT_SECONDS  time limit of the compile step [2400]
#   REPRO_TIMEOUT_SECONDS          time limit for all repeats together [1200]
#   REPRO_MEMORY                   memory limit of a container [12g]
#
# Must work with bash 3.2 and without GNU timeout (macOS).

set -u
export LC_ALL=C

readonly SELF=run-rust.sh
readonly FETCH_TIMEOUT_SECONDS=600
# A program of a few lines can make the compiler write files of any size. The
# compile step may not write larger ones than this.
readonly MAX_FILE_BYTES=1073741824
readonly EXAMPLE=bug_pipeline_repro
# See common.sh.
readonly GRACE_SECONDS=30
readonly DOCKER_COMMAND_SECONDS=10

# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/common.sh" || exit 1

image=${REPRO_RUST_IMAGE:-bug-pipeline-repro-rust}
compile_timeout_seconds=${REPRO_COMPILE_TIMEOUT_SECONDS:-2400}

# The fetch step: copies the checkout, because Cargo may have to write the
# lockfile. The image has one Rust version; if the checkout wants another one,
# it is kept with the dependencies.
# shellcheck disable=SC2016 # expanded in the container
readonly FETCH='
set -eu
cp -R /repro/checkout/. /repro/source
cd /repro/source
if ! cargo --version >/dev/null 2>&1; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
  rustup toolchain install --profile minimal --no-self-update
fi
cargo fetch --target "$(rustc -vV | sed -n "s/^host: //p")"
'

# The compile step, with the crate as its argument. All code of the program goes
# into one object file, so that MAX_FILE_BYTES limits it as a whole.
# shellcheck disable=SC2016 # expanded in the container
readonly COMPILE='
set -eu
cd /repro/source
if [ -d "$CARGO_HOME/rustup" ]; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
fi
exec cargo rustc --frozen --release --manifest-path "datafusion/$1/Cargo.toml" \
  --example '$EXAMPLE' -- -C codegen-units=1
'

# check_links <folder>: refuse symbolic links that lead out of it
check_links() {
  local root link target resolved
  root=$(cd -P -- "$1" && pwd -P)
  while IFS= read -r -d '' link; do
    target=$(readlink "$link")
    resolved=
    if [ "${target#/}" = "$target" ]; then
      # If it is not a folder, look at the folder that it is in. Further links
      # on the way are checked on their own.
      resolved=$(cd -P -- "$link" 2>/dev/null && pwd -P) ||
        resolved=$(cd -P -- "$(dirname -- "$link")/$(dirname -- "$target")" \
          2>/dev/null && pwd -P)
    fi
    if [ "${resolved#"$root"}" = "$resolved" ]; then
      refuse "a symbolic link leads out of the checkout: ${link#"$root"/}"
    fi
  done < <(find "$root" -type l -print0)
}

# run_step <name> <seconds> <docker run arguments>...: the call ends here if the
# step fails
run_step() {
  local name=$1 seconds=$2 problem
  shift 2
  run_container "$name" $((SECONDS + seconds)) "$work/output" "$@"
  case $exit_code in
    0) return ;;
    timeout) problem="stopped at the time limit of $seconds seconds" ;;
    *) problem="failed with exit code $exit_code" ;;
  esac
  add_last_line "$work/output" "$SELF: the $name step $problem"
  finish error "$work/output"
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

# The .git folder may contain a token.
source=$work/source
if ! { [ -d "$checkout" ] && mkdir "$source" &&
  (set -o pipefail && tar -C "$checkout" --exclude .git -cf - . |
    tar -C "$source" -xf -) && chmod -R u+w,a+rX "$source"; }; then
  refuse "the checkout folder is missing or cannot be copied"
fi
check_links "$source"
crate_dir=$source/datafusion/$crate
if ! [ -f "$crate_dir/Cargo.toml" ]; then
  refuse "there is no crate in the folder datafusion/$crate of the checkout"
fi
# An empty file takes the place of the program until the compile step.
example=examples/$EXAMPLE.rs
if ! { mkdir -p "$crate_dir/examples" && rm -f "$crate_dir/$example" &&
  : >"$crate_dir/$example" && printf '\n[[example]]\nname = "%s"\npath = "%s"\n' \
    "$EXAMPLE" "$example" >>"$crate_dir/Cargo.toml"; }; then
  refuse "cannot add an example to the crate"
fi

for name in source cargo target; do
  create_volume "$base-$name"
done

run_step fetch "$FETCH_TIMEOUT_SECONDS" \
  --mount "type=bind,src=$source,dst=/repro/checkout,readonly" \
  --mount "type=volume,src=$base-source,dst=/repro/source" \
  --mount "type=volume,src=$base-cargo,dst=/repro/cargo" \
  "$image" bash -c "$FETCH"

run_step compile "$compile_timeout_seconds" \
  --network none --ulimit "fsize=$MAX_FILE_BYTES" \
  --mount "type=volume,src=$base-source,dst=/repro/source,readonly" \
  --mount "type=volume,src=$base-cargo,dst=/repro/cargo,readonly" \
  --mount "type=volume,src=$base-target,dst=/repro/target" \
  --mount "type=bind,src=$work/script.rs,dst=/repro/source/datafusion/$crate/$example,readonly" \
  "$image" bash -c "$COMPILE" compile "$crate"

# The crate's files stay within reach, for example its test data.
run_repeats \
  --mount "type=volume,src=$base-source,dst=/repro/source,readonly" \
  --mount "type=volume,src=$base-target,dst=/repro/target,readonly" \
  "$image" "/repro/target/release/examples/$EXAMPLE"
