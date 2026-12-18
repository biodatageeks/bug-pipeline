#!/usr/bin/env bash
# Run one new test of a fix: a Rust test of a crate of datafusion-bio-formats or
# datafusion-bio-functions, or a Python test against a wheel of polars-bio.
#
#   repro/run-tests.sh <checkout> rust <crate> <file> <test name> <out-dir>
#   repro/run-tests.sh <checkout> python <wheel> <file> <test name> <out-dir>
#
# <checkout> is a checkout of the repo with the test in it, and is not changed.
# <crate> is the name of a folder in its datafusion folder. <file> is a path in the
# checkout: datafusion/<crate>/tests/<name>.rs or tests/<name>.py. <test name> is
# the whole name without the file, such as `reads_it`, `inner::reads_it` or
# `TestReader::test_it`. For a Python test with parameters it means all its cases.
#
# The test has no network, and cannot write to the checkout.
#
# Each step runs in a new container:
#   fetch, crate, compile  for Rust, as in run-rust.sh, but as a test in the dev
#                          profile, as in the CI of the repos
#   install                for Python, as in run.sh
#   find                   look for the test in the file
#   test                   run it
#
# Writes to <out-dir>:
#   status      passed, failed or error. It is `failed` too if the test crashed or
#               did not end, and `error` if it was not there or did not run
#   reason      only if there is more to say, one of these words:
#                 compile     error: the compiler has found a mistake in the file,
#                             but builds the crate with all its features, or a
#                             Python file cannot be imported
#                 not-found   error: the file has no such test
#                 not-run     error: the test is ignored or skipped, or it ended the
#                             process with exit code 0 before its own end
#                 after-end   error: the test passed, but its process crashed or
#                             did not end
#                 other       error: anything else. Says nothing about the test
#                 time-limit  failed: the test did not end in time
#   output.txt  the last 20,000 bytes of the step that decided the status. The
#               last line is always from run-tests.sh
#
# The status comes from the exit codes of the containers and never from the
# output, which the test can write as it likes.
#
# Exits 0 whatever the status is, and non-zero only if <out-dir> cannot be
# written or the call is interrupted.
#
# Settings (environment variables, none of them reach the container):
#   REPRO_RUST_IMAGE               image built from repro/rust/Dockerfile
#                                  [bug-pipeline-repro-rust]
#   REPRO_PYTEST_IMAGE             image built from repro/pytest/Dockerfile
#                                  [bug-pipeline-repro-pytest]
#   REPRO_COMPILE_TIMEOUT_SECONDS  time limit for the crate and compile steps
#                                  together [2400]
#   REPRO_TIMEOUT_SECONDS          time limit for the find and test steps
#                                  together [1200]
#   REPRO_MEMORY                   memory limit of a container [12g]
#
# Must work with bash 3.2 and without GNU timeout (macOS).

set -u
export LC_ALL=C

readonly SELF=run-tests.sh
readonly FETCH_TIMEOUT_SECONDS=600
readonly INSTALL_TIMEOUT_SECONDS=300
# As in run-rust.sh. Larger, because a program in the dev profile is.
readonly MAX_FILE_BYTES=2147483648
# The tests that are added to the crate: the file with the new test, whatever the
# crate says about it, and one that only links the crate.
readonly TEST=bug_pipeline_test
readonly EMPTY_TEST=bug_pipeline_empty
# The test that is added to the file. Tests run in the order of their names.
readonly END_TEST=zzzz_bug_pipeline_end
# Exit codes of the find step, next to those in common.sh, and of the compile step.
readonly NOT_FOUND=2 NOT_IMPORTED=4 NOT_COMPILED=4
# See common.sh.
readonly GRACE_SECONDS=30
readonly DOCKER_COMMAND_SECONDS=10

here=$(dirname -- "${BASH_SOURCE[0]}")
# shellcheck source-path=SCRIPTDIR source=common.sh
. "$here/common.sh" || exit 1

compile_timeout_seconds=${REPRO_COMPILE_TIMEOUT_SECONDS:-2400}

# The crate and compile steps. Arguments: the crate, the test and options for
# Cargo. The target is given for the reason in run-rust.sh. Cargo ends with the same
# exit code if the linker fails or the disk is full, so look at the messages: only
# those of the compiler itself point to a place in the source.
# shellcheck disable=SC2016 # expanded in the container
readonly BUILD='
set -u -o pipefail
crate=$1 test=$2
shift 2
cd /repro/source || exit 1
if [ -d "$CARGO_HOME/rustup" ]; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
fi
target=$(rustc -vV | sed -n "s/^host: //p") || exit 1
cargo test --no-run --frozen --target "$target" \
  --manifest-path "datafusion/$crate/Cargo.toml" --test "$test" "$@" \
  --message-format json >/tmp/messages
code=$?
jq -jR "fromjson? | select(.reason? == \"compiler-message\") | .message.rendered // empty" \
  /tmp/messages
if [ "$code" != 0 ]; then
  if jq -eRn --arg test "$test" "any(inputs | fromjson?;
    .reason? == \"compiler-message\" and .target.name == \$test
    and .message.level == \"error\" and (.message.spans | length) > 0)" \
    /tmp/messages >/dev/null; then
    exit '$NOT_COMPILED'
  fi
  exit "$code"
fi
program=$(jq -rR --arg test "$test" "fromjson? | select(.reason? == \"compiler-artifact\"
  and .target.name == \$test) | .executable // empty" /tmp/messages) &&
  ln -f "$program" "$CARGO_TARGET_DIR/$test"
'

# The test harness stops after the first test that fails, so the test at the end of
# the file runs only if the new one has passed. The variable makes the harness take
# an option that is not stable. It is set only where nothing is compiled.
readonly HARNESS=(-Z unstable-options --fail-fast --test-threads=1 --exact)
readonly UNSTABLE=RUSTC_BOOTSTRAP=1

# The find step for Rust. Arguments: the program, the name of the test and the options
# of the test step. If the harness does not know them, this step fails.
# shellcheck disable=SC2016 # expanded in the container
readonly FIND='
program=$1 name=$2
shift 2
found=$("$program" "$@" --list --format terse "$name") || exit 1
if [ "$found" != "$name: test" ]; then
  echo "The tests in the file:"
  "$program" --list --format terse
  exit '$NOT_FOUND'
fi
ignored=$("$program" "$@" --ignored --list --format terse "$name") || exit 1
if [ -n "$ignored" ]; then
  echo "The test is ignored."
  exit '$NOT_RUN'
fi
'

# because <word>: the reason for the status
because() {
  echo "$1" >"$out_dir/reason"
}

# A call that cannot be carried out, and every step before the test: "other",
# unless the step says more.
fail() {
  if ! [ -e "$out_dir/reason" ]; then
    because other
  fi
  finish error "$1" "$SELF: $2
"
}

# add_test <name> <file>: make a file in the crate a test that cargo can build.
# It has the usual test harness, even if the crate turns that off for the file.
add_test() {
  printf '\n[[test]]\nname = "%s"\npath = "tests/%s"\n' "$1" "$2" \
    >>"$crate_dir/Cargo.toml"
}

# build <step> <test>: with the options in features
build() {
  run_step "$1" "$build_deadline" "$compile_timeout_seconds" \
    --network none --ulimit "fsize=$MAX_FILE_BYTES" \
    --env CARGO_PROFILE_DEV_DEBUG=false --env CARGO_PROFILE_TEST_DEBUG=false \
    --mount "type=volume,src=$base-source,dst=/repro/source,readonly" \
    --mount "type=volume,src=$base-cargo,dst=/repro/cargo,readonly" \
    --mount "type=volume,src=$base-target,dst=/repro/target" \
    "$image" /bin/bash -c "$BUILD" build "$crate" "$2" \
    ${features[@]+"${features[@]}"}
}

# Sets in_container to the options for a container that has the test, find to the
# command that looks for it, and run to the one that runs it.
prepare_rust() {
  local source=$work/source crate_dir name build_deadline features
  copy_checkout "$checkout" "$source"
  crate_dir=$source/datafusion/$crate
  if ! [ -f "$crate_dir/Cargo.toml" ]; then
    refuse "there is no such crate in the checkout"
  fi
  if ! [ -f "$source/$file" ]; then
    refuse "the file with the test is not in the checkout"
  fi
  if ! { printf '\n#[::core::prelude::v1::test]
fn %s() {
    let mut word = ::std::string::String::new();
    let _ = ::std::io::stdin().read_line(&mut word);
    let _ = ::std::fs::write("%s", word);
}\n' "$END_TEST" "$END" >>"$source/$file" &&
    : >"$crate_dir/tests/$EMPTY_TEST.rs" &&
    add_test "$EMPTY_TEST" "$EMPTY_TEST.rs" && add_test "$TEST" "${file##*/}"; }; then
    refuse "cannot add a test to the crate"
  fi

  for name in source cargo target; do
    create_volume "$base-$name"
  done
  fetch_crate "datafusion/$crate/tests/$EMPTY_TEST.rs"

  # The new test is not compiled yet, so only the crate can fail here.
  build_deadline=$((SECONDS + compile_timeout_seconds))
  features=(--all-features)
  build crate "$EMPTY_TEST"
  if [ -n "$problem" ] && [ "$exit_code" != timeout ]; then
    notes="$notes$SELF: the crate does not build with all its features, \
so only its default features are used
"
    features=()
    build crate-default "$EMPTY_TEST"
  fi
  if [ -z "$problem" ]; then
    build compile "$TEST"
    # With fewer features than on the other side, this would say nothing.
    if [ "$exit_code" = "$NOT_COMPILED" ] && [ ${#features[@]} -gt 0 ]; then
      because compile
    fi
  fi
  if [ -n "$problem" ]; then
    fail "$work/output" "$problem"
  fi

  # The folder and the variable are those of `cargo test`.
  in_container=(
    --mount "type=volume,src=$base-source,dst=/repro/source,readonly"
    --mount "type=volume,src=$base-target,dst=/repro/target,readonly"
    --workdir "/repro/source/datafusion/$crate"
  )
  local environment=(/usr/bin/env "$UNSTABLE"
    "CARGO_MANIFEST_DIR=/repro/source/datafusion/$crate")
  find=("${environment[@]}" /bin/bash -c "$FIND" find "/repro/target/$TEST" "$test"
    "${HARNESS[@]}")
  run=("${environment[@]}" "/repro/target/$TEST" "${HARNESS[@]}" "$test" "$END_TEST")
}

prepare_python() {
  # Only the tests: next to them, the source of polars_bio would hide the wheel.
  if ! [ -d "$checkout/tests" ]; then
    refuse "the checkout folder is missing or has no tests"
  fi
  copy_checkout "$checkout/tests" "$work/tests"
  if ! [ -f "$work/$file" ]; then
    refuse "the file with the test is not in the checkout"
  fi
  if ! copy_input "$here/run_python.py" "$work/run_python.py"; then
    refuse "cannot copy run_python.py"
  fi
  install_polars_bio "$wheel"
  wheel_only
  in_container=(
    "${mounts[@]}"
    --mount "type=bind,src=$work/tests,dst=/repro/source/tests,readonly"
    --mount "type=bind,src=$work/run_python.py,dst=/repro/run_python.py,readonly"
    --workdir /repro/source
  )
  local python=(/usr/local/bin/python3 -I -u /repro/run_python.py)
  find=("${python[@]}" find "$file" "$test")
  run=("${python[@]}" test "$file" "$test")
}

if [ $# -lt 6 ]; then
  echo "usage: run-tests.sh <checkout> <rust|python> <crate|wheel> <file> <test name> <out-dir>" >&2
  exit 2
fi
checkout=$1 kind=$2 file=$4 test=$5 out_dir=$6
repeat=1 # for check_settings
rm -f "$out_dir/reason"
begin bug-pipeline-proof

if [ $# -gt 6 ]; then
  refuse "expected 6 arguments, got $#"
fi
check_settings
check_seconds REPRO_COMPILE_TIMEOUT_SECONDS "$compile_timeout_seconds"
if ! [[ $test =~ ^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)*$ ]] || ((${#test} > 200)); then
  refuse "the test name must be one such as reads_it or inner::reads_it"
fi
case $kind in
  rust)
    crate=$3 image=${REPRO_RUST_IMAGE:-bug-pipeline-repro-rust}
    if ! [[ $crate =~ ^[a-z0-9][a-z0-9-]{0,59}$ ]]; then
      refuse "the crate must be a folder name such as bio-format-vcf"
    fi
    if ! [[ $file =~ ^datafusion/$crate/tests/[A-Za-z0-9_][A-Za-z0-9_-]*\.rs$ ]]; then
      refuse "the file must be in the tests folder of the crate, such as \
datafusion/$crate/tests/new_test.rs"
    fi
    if [[ $test > $END_TEST || $test = "$END_TEST" ]]; then
      refuse "the test name must come before $END_TEST in the alphabet"
    fi
    prepare_rust
    ;;
  python)
    wheel=$3 image=${REPRO_PYTEST_IMAGE:-bug-pipeline-repro-pytest}
    if [[ $wheel != *.whl ]]; then
      refuse "expected the path of a wheel file"
    fi
    if ! [[ $file =~ ^tests/([A-Za-z0-9_][A-Za-z0-9_-]*/)*[A-Za-z0-9_][A-Za-z0-9_-]*\.py$ ]]; then
      refuse "the file must be in the tests folder, such as tests/test_new.py"
    fi
    prepare_python
    ;;
  *) refuse "the kind of the test must be rust or python" ;;
esac

# did_not_run: for both steps
did_not_run() {
  because not-run
  fail "$work/output" "the test was skipped, or it ended the process before its own end"
}

deadline=$((SECONDS + timeout_seconds))
run_step find "$deadline" "$timeout_seconds" --network none "${in_container[@]}" \
  "$image" "${CLEAN[@]}" "${find[@]}"
case $exit_code in
  0) ;;
  "$NOT_FOUND")
    because not-found
    fail "$work/output" "there is no such test in the file"
    ;;
  "$NOT_RUN") did_not_run ;;
  "$NOT_IMPORTED")
    because compile
    fail "$work/output" "the file with the test cannot be imported"
    ;;
  *) fail "$work/output" "$problem" ;;
esac

# The limit in the container comes first, because only there it can be seen whether
# the test had come to its end.
left=$((deadline - SECONDS))
if ((left < 1)); then
  left=1
fi
run_step test $((deadline + GRACE_SECONDS)) "$timeout_seconds" --network none \
  "${in_container[@]}" "$image" "${CLEAN[@]}" \
  /bin/bash -c "$SUPERVISE" supervise "$left" 1 "${run[@]}"
case $exit_code in
  0) finish passed "$work/output" "$SELF: the test passed
" ;;
  1) finish failed "$work/output" "$SELF: the test failed
" ;;
  "$TIME_LIMIT" | timeout)
    because time-limit
    finish failed "$work/output" "$SELF: the test stopped at the time limit of $timeout_seconds seconds
"
    ;;
  "$NOT_RUN") did_not_run ;;
  "$AFTER_END")
    because after-end
    fail "$work/output" "the test passed, but its process did not end well"
    ;;
  *) fail "$work/output" "$problem" ;;
esac
