# shellcheck shell=bash
# The parts that run.sh and run-rust.sh share: containers, time limits, output
# and clean-up. The script sets these constants before it reads this file:
#
#   SELF                    its name, for messages
#   GRACE_SECONDS           how long a Docker client may take to end after its
#                           container is removed, and how long clean-up is tried
#   DOCKER_COMMAND_SECONDS  how long other Docker commands may take
#
# Must work with bash 3.2 and without GNU timeout (macOS).

readonly MAX_OUTPUT_BYTES=20000
readonly BUG_PRESENT=42
# How long to look for containers that Docker creates after its client is gone.
readonly LATE_CONTAINER_SECONDS=3

timeout_seconds=${REPRO_TIMEOUT_SECONDS:-1200}
memory=${REPRO_MEMORY:-12g}

# The script sets these from its arguments.
repeat=
out_dir=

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

# Check the settings that both scripts have.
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
