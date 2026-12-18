# shellcheck shell=bash
# The parts that the scripts in this folder share: containers, time limits,
# output, clean-up, and the steps before something is run. The script sets these
# constants before it reads this file:
#
#   SELF                    its name, for messages
#   GRACE_SECONDS           how long a Docker client may take to end after its
#                           container is removed, and how long clean-up is tried
#   DOCKER_COMMAND_SECONDS  how long other Docker commands may take
#   FETCH_TIMEOUT_SECONDS    only for fetch_crate
#   INSTALL_TIMEOUT_SECONDS  only for install_polars_bio
#
# Must work with bash 3.2 and without GNU timeout (macOS).

readonly MAX_OUTPUT_BYTES=20000
readonly BUG_PRESENT=42
readonly LOCKFILE_CHANGED="lockfile changed"
# Where the proof goes that tested code has come to its end.
readonly END=/tmp/bug-pipeline-end
# Exit codes of SUPERVISE.
readonly NOT_RUN=3 AFTER_END=5 TIME_LIMIT=6
# How long to look for containers that Docker creates after its client is gone.
readonly LATE_CONTAINER_SECONDS=3

timeout_seconds=${REPRO_TIMEOUT_SECONDS:-1200}
memory=${REPRO_MEMORY:-12g}

# The script sets these from its arguments.
repeat=
out_dir=
image=
# For fetch_crate.
crate=
source= # a copy of the checkout

work=      # temporary folder
base=      # its name, and the prefix of all Docker names
volumes=() # all volumes that were created
container= # the last container that was started
notes=     # what the reader of the output must know, in complete lines

# Empty values win over the proxies in the Docker client configuration, which
# may contain a password.
no_proxies=()
for name in HTTP_PROXY HTTPS_PROXY FTP_PROXY NO_PROXY ALL_PROXY \
  http_proxy https_proxy ftp_proxy no_proxy all_proxy; do
  no_proxies+=(--env "$name=")
done

# finish <status> <file with the output> [<lines>]: the output ends with the notes
# and the lines. Whenever the status is "error" there must be such a line: the
# program can print anything, but the last line is never from the program.
finish() {
  local ending=$notes${3:-}
  if [ -n "$ending" ]; then
    add_ending "$2" "$ending"
  fi
  if cat "$2" >"$out_dir/output.txt" && echo "$1" >"$out_dir/status"; then
    exit 0
  fi
  echo "$SELF: cannot write to $out_dir" >&2
  exit 1
}

# fail <file with the output> <message>
fail() {
  finish error "$1" "$SELF: $2
"
}

# refuse <message>: the call cannot be carried out
refuse() {
  : >"$work/message"
  fail "$work/message" "$1"
}

# add_ending <file> <lines>: keeps the file within MAX_OUTPUT_BYTES
add_ending() {
  {
    tail -c $((MAX_OUTPUT_BYTES - ${#2} - 1)) "$1"
    if [ -s "$1" ] && [ "$(tail -c 1 "$1" | wc -l)" -eq 0 ]; then
      echo
    fi
    printf '%s' "$2"
  } >"$1.new"
  mv "$1.new" "$1"
}

# docker_command <arguments>...: killed if Docker does not answer in time
docker_command() {
  local give_up=$((SECONDS + DOCKER_COMMAND_SECONDS)) pid
  docker "$@" </dev/null &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if ((SECONDS > give_up)); then
      kill -KILL "$pid"
      break
    fi
    sleep 0.02
  done
  wait "$pid" 2>/dev/null
}

# Remove the container and wait for its client, but not forever. Docker may
# still be creating the container, so try until the client is gone, and once
# more after that.
remove_container() {
  local give_up=$((SECONDS + GRACE_SECONDS)) group
  while [ -n "$(jobs -rp)" ]; do
    if ((SECONDS > give_up)); then
      echo "$SELF: the Docker client does not end, killing it" >&2
      for group in $(jobs -rp); do
        kill -KILL -- "-$group"
      done
      break
    fi
    docker_command rm --force "$container" >/dev/null 2>&1
    sleep 0.05
  done
  docker_command rm --force "$container" >/dev/null 2>&1
}

# shellcheck disable=SC2329 # called by the trap
clean_up() {
  local exit_status=$? settled=-1 give_up
  trap '' HUP INT TERM
  set +m
  if ((exit_status > 128)); then
    # The signal may have hit the Docker client too, while Docker goes on.
    settled=$((SECONDS + LATE_CONTAINER_SECONDS))
  fi
  if [ -n "$container" ]; then
    remove_container
  fi
  if [ ${#volumes[@]} -gt 0 ]; then
    give_up=$((SECONDS + GRACE_SECONDS))
    # Docker keeps a volume as long as any container uses it, so once the
    # volumes are gone, the container is gone too.
    until docker_command volume rm --force "${volumes[@]}" >/dev/null 2>&1 &&
      ((SECONDS > settled)); do
      if ((SECONDS > give_up)); then
        echo "$SELF: could not remove $container and the volume ${volumes[*]}" >&2
        break
      fi
      if [ -n "$container" ]; then
        docker_command rm --force "$container" >/dev/null 2>&1
      fi
      sleep 0.1
    done
  fi
  if [ -n "$work" ]; then
    rm -rf "$work"
  fi
}

# begin <prefix>: until the end of this call the status is "error", whatever
# happens to it. Creates the temporary folder and sees to the clean-up.
begin() {
  if ! { mkdir -p "$out_dir" && echo error >"$out_dir/status" &&
    echo "$SELF: did not finish" >"$out_dir/output.txt"; }; then
    echo "$SELF: cannot write to $out_dir" >&2
    exit 1
  fi

  trap clean_up EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM

  if ! work=$(mktemp -d "${TMPDIR:-/tmp}/$1.XXXXXXXXXX"); then
    echo "$SELF: cannot create a temporary folder" | tee "$out_dir/output.txt" >&2
    exit 0
  fi
  base=${work##*/}
}

# check_seconds <name> <value>
check_seconds() {
  if ! [[ $2 =~ ^[1-9][0-9]{0,4}$ ]]; then
    refuse "$1 must be a number from 1 to 99999"
  fi
}

# Check the settings that all scripts have.
check_settings() {
  if ! [[ $repeat =~ ^[1-9][0-9]?$ ]] || ((repeat > 50)); then
    refuse "repeat must be a number from 1 to 50"
  fi
  check_seconds REPRO_TIMEOUT_SECONDS "$timeout_seconds"
  if ! [[ $memory =~ ^[1-9][0-9]*[bkmg]?$ ]]; then
    refuse "REPRO_MEMORY must be a size such as 12g"
  fi
}

# copy_input <file> <copy>: the container user may not be allowed to read the
# original file
copy_input() {
  [ -f "$1" ] && cp -- "$1" "$2" && chmod 444 "$2"
}

# create_volume <name>
create_volume() {
  volumes+=("$1")
  if ! docker_command volume create "$1" >"$work/output" 2>&1; then
    fail "$work/output" "could not create a volume"
  fi
}

# run_container <name> <deadline> <output file> <docker run arguments>...
# Sets exit_code to the exit code reported by Docker, or to "timeout".
run_container() {
  local name=$1 deadline=$2 output=$3
  shift 3
  exit_code=
  rm -f "$work/exit_code"
  container=$base-$name
  # Job control gives the client its own process group, so that a signal to the
  # group of the script does not end the client before the container is removed.
  # Docker stores no log, and tail keeps only the end in memory.
  set -m
  {
    docker run --rm --init --pull never --log-driver none --name "$container" \
      --cap-drop ALL --security-opt no-new-privileges --read-only \
      --tmpfs /tmp:size=4g --memory "$memory" --memory-swap "$memory" \
      --pids-limit 512 "${no_proxies[@]}" "$@" 2>&1
    echo "$?" >"$work/exit_code"
  } </dev/null | tail -c "$MAX_OUTPUT_BYTES" >"$output" &
  set +m
  while [ -n "$(jobs -rp)" ]; do
    if ((SECONDS > deadline)); then
      exit_code="timeout"
      break
    fi
    sleep 0.05
  done
  remove_container
  if [ -z "$exit_code" ]; then
    exit_code=$(cat "$work/exit_code")
  fi
}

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
      refuse "a symbolic link leads out of the checkout: $(printf '%q' "${link#"$root"/}")"
    fi
  done < <(find "$root" -type l -print0)
}

# copy_checkout <checkout> <copy>: the .git folder may contain a token
copy_checkout() {
  if ! { [ -d "$1" ] && mkdir "$2" &&
    (set -o pipefail && tar -C "$1" --exclude .git -cf - . |
      tar -C "$2" -xf -) && chmod -R u+w,a+rX "$2"; }; then
    refuse "the checkout folder is missing or cannot be copied"
  fi
  check_links "$2"
}

# run_step <name> <deadline> <time limit> <docker run arguments>...
# Sets problem to a message, or to nothing if the step succeeds.
run_step() {
  local name=$1 deadline=$2 seconds=$3
  shift 3
  run_container "$name" "$deadline" "$work/output" "$@"
  # The second try of the crate step is still the crate step.
  name=${name%-default}
  case $exit_code in
    0) problem= ;;
    timeout) problem="the $name step stopped at the time limit of $seconds seconds" ;;
    *) problem="the $name step failed with exit code $exit_code" ;;
  esac
}

# The start of every fetch step: copies the checkout, because Cargo may have to
# write the lockfile. The image has one Rust version; if the checkout wants
# another one, it is kept with the dependencies.
# shellcheck disable=SC2016 # expanded in the container
readonly FETCH_SOURCE='
set -eu -o pipefail
exec 2>&1
cp -R /repro/checkout/. /repro/source
cd /repro/source
if ! cargo --version >/dev/null 2>&1; then
  export RUSTUP_HOME="$CARGO_HOME/rustup"
  rustup toolchain install --profile minimal --no-self-update
fi
target=$(rustc -vV | sed -n "s/^host: //p")
cargo fetch --target "$target"
if [ -d .bug-pipeline ]; then
  # Sources from fix_sources.sh. Cargo notes in the lockfile which of their crates
  # the build does not use, but not always in the same order, and then --frozen
  # fails. Only Cargo knows which these are.
  unused=$(sed -n "/^\[\[patch\.unused\]\]/,/^\$/s/^name = \"\(.*\)\"\$/\1/p" Cargo.lock)
  for name in $unused; do
    sed -i "/^$name = { path = \"\.bug-pipeline\//d" Cargo.toml
  done
  cargo fetch --target "$target"
  # Without this, the old code would be tested if Cargo can use none of them.
  for repo in .bug-pipeline/*; do
    repo=${repo##*/}
    if grep -qiE "^source = \"git\+[^\"]*github\.com[:/]biodatageeks/datafusion-bio-$repo(\.git)?/?[?#\"]" Cargo.lock; then
      echo "the build does not use the patched $repo, or not for all crates"
      exit 1
    fi
  done
fi
'

# The fetch step for one crate. Arguments: the crate, the empty example or test of
# it and the line that says that the lockfile changed. That must be the last line,
# so everything goes to one stream: Docker does not keep the order between two.
# shellcheck disable=SC2016 # expanded in the container
readonly FETCH=$FETCH_SOURCE'
crate=$1 empty=$2 lockfile_changed=$3
# The library can have another name than the crate.
manifest=$PWD/datafusion/$crate/Cargo.toml
library=$(cargo metadata --no-deps --format-version 1 --manifest-path "$manifest" |
  jq -r --arg manifest "$manifest" ".packages[]
    | select(.manifest_path == \$manifest) | .targets[]
    | select(any(.kind[]; IN(\"lib\", \"rlib\", \"dylib\", \"proc-macro\")))
    | .name | gsub(\"-\"; \"_\")")
if [ -n "$library" ]; then
  echo "extern crate $library as _;" >>"$empty"
fi
if [ -e /repro/checkout/Cargo.lock ] &&
  ! cmp -s /repro/checkout/Cargo.lock Cargo.lock; then
  echo "$lockfile_changed"
fi
'

# fetch_crate <file>: run the fetch step on the copy of the checkout in source,
# for the crate in crate. The file is the empty example or test. Needs the
# volumes for the source and for Cargo.
fetch_crate() {
  run_step fetch $((SECONDS + FETCH_TIMEOUT_SECONDS)) "$FETCH_TIMEOUT_SECONDS" \
    --mount "type=bind,src=$source,dst=/repro/checkout,readonly" \
    --mount "type=volume,src=$base-source,dst=/repro/source" \
    --mount "type=volume,src=$base-cargo,dst=/repro/cargo" \
    "$image" bash -c "$FETCH" fetch "$crate" "$1" "$LOCKFILE_CHANGED"
  if [ -n "$problem" ]; then
    fail "$work/output" "$problem"
  fi
  if [ "$(tail -n 1 "$work/output")" = "$LOCKFILE_CHANGED" ]; then
    notes="$SELF: Cargo.lock was out of date and changed in the fetch step
"
  fi
}

# install_polars_bio <wheel or version>: run the install step. Sets volume to the
# name of the volume with the installed package.
install_polars_bio() {
  local package=$1 requirement wheel options=()
  if [[ $package =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?$ ]]; then
    requirement=polars-bio==$package
  elif [[ ${package##*/} =~ ^[A-Za-z0-9_.+-]+\.whl$ ]]; then
    wheel=${package##*/}
    if ! copy_input "$package" "$work/$wheel"; then
      refuse "the wheel file is missing or cannot be read"
    fi
    requirement=/wheel/$wheel
    options=(--mount "type=bind,src=$work/$wheel,dst=$requirement,readonly")
  else
    refuse "expected a version number such as 0.38.0 or the path of a wheel file"
  fi

  volume=$base
  create_volume "$volume"

  run_container install $((SECONDS + INSTALL_TIMEOUT_SECONDS)) "$work/output" \
    --mount "type=volume,src=$volume,dst=/opt/polars-bio" \
    ${options[@]+"${options[@]}"} \
    "$image" \
    pip install --no-cache-dir --disable-pip-version-check --only-binary :all: \
    "$requirement"
  if [ "$exit_code" = timeout ]; then
    fail "$work/output" "stopped at the time limit of $INSTALL_TIMEOUT_SECONDS seconds"
  elif [ "$exit_code" != 0 ]; then
    fail "$work/output" "the install step failed with exit code $exit_code"
  fi
}

# A clean environment for what decides about a proof: nothing from the image or from
# an installed wheel. LANG is that of the image for Python.
# shellcheck disable=SC2034 # for the scripts
readonly CLEAN=(
  /usr/bin/env -i HOME=/tmp LANG=C.UTF-8
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
)

# Runs tested code and decides about the exit code of the container. Arguments: the
# time limit in seconds, the exit code to pass on, and the command. The tested code
# can end its process with any exit code at any time, so 0 alone says nothing. The
# command gets a random word, and what runs after the tested code, if that came to
# its end and was right, writes it to a file. This shell is not the process of the
# tested code, and it starts programs of the image only. What the tested code leaves
# running ends with the container. Exit codes:
#   0           the word is there, and the process ended with 0
#   NOT_RUN     it ended with 0 without the word
#   AFTER_END   the word is there, but the process did not end with 0, or not in time
#   TIME_LIMIT  it did not end in time
#   125 to 127  it was not started
#   otherwise   the exit code to pass on if it is that one, or else 1
# shellcheck disable=SC2016,SC2034 # expanded in the container, for the scripts
readonly SUPERVISE='
limit=$1 pass_on=$2
shift 2
word=$(/usr/bin/od -An -N16 -tx1 /dev/urandom | /usr/bin/tr -d " \n")
printf "%s\n" "$word" | /usr/bin/timeout --signal=KILL "$limit" "$@"
code=${PIPESTATUS[1]}
at_end=
if [ "${#word}" = 32 ] && [ -f '$END' ] &&
  [ "$(/usr/bin/head -c 99 '$END')" = "$word" ]; then
  at_end=yes
fi
if [ "$code" = 0 ]; then
  [ -n "$at_end" ] || exit '$NOT_RUN'
  exit 0
fi
echo "The process ended with exit code $code."
if [ -n "$at_end" ]; then
  exit '$AFTER_END'
elif [ "$code" = 137 ] && ((SECONDS >= limit)); then
  exit '$TIME_LIMIT'
fi
case $code in
  "$pass_on" | 125 | 126 | 127) exit "$code" ;;
esac
exit 1
'

# wheel_only: sets mounts to the options for a container that has the installed
# packages, but not the programs that the wheel may have put in place of others. So
# python, pip and all the rest there are those of the image.
wheel_only() {
  local packages=lib/python3.12/site-packages
  # shellcheck disable=SC2034 # for the scripts
  mounts=(--mount "type=volume,src=$volume,dst=/opt/polars-bio/$packages,\
volume-subpath=$packages,readonly")
}

# run_repeats <docker run arguments>...: run the program in a new container for
# each repeat, and finish with the status
run_repeats() {
  local status=absent deadline=$((SECONDS + timeout_seconds)) i ending=
  for ((i = 1; i <= repeat; i++)); do
    run_container "script-$i" "$deadline" "$work/output" "$@"
    if [ "$exit_code" = "$BUG_PRESENT" ]; then
      finish present "$work/output"
    fi
    # The first error decides, unless a later run shows the bug.
    if [ "$status" = absent ]; then
      mv "$work/output" "$work/deciding_output"
      if [ "$exit_code" != 0 ]; then
        status=error
      fi
      if [ "$exit_code" != 0 ] && [ "$exit_code" != timeout ]; then
        ending="$SELF: the program failed with exit code $exit_code
"
      fi
    fi
    if [ "$exit_code" = timeout ]; then
      ending="$ending$SELF: stopped at the time limit of $timeout_seconds seconds
"
      break
    fi
  done
  finish "$status" "$work/deciding_output" "$ending"
}
