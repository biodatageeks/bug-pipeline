#!/usr/bin/env bash
# Run an untrusted reproduction script against one build of polars-bio.
#
#   repro/run.sh <wheel-or-version> <script.py> <repeat> <out-dir>
#
# Writes to <out-dir>:
#   status      present (a run exited 42), absent (all runs exited 0) or error
#   output.txt  the last 20,000 bytes printed by the run that decided the status
#
# Exits 0 whatever the status is, and non-zero only if <out-dir> cannot be
# written or the call is interrupted.
#
# Settings (environment variables, none of them reach the container):
#   REPRO_IMAGE            image built from repro/Dockerfile [bug-pipeline-repro]
#   REPRO_TIMEOUT_SECONDS  time limit for all repeats together [1200]
#   REPRO_MEMORY           memory limit of a container [12g]
#
# Must work with bash 3.2 and without GNU timeout (macOS).

set -u
export LC_ALL=C

readonly MAX_OUTPUT_BYTES=20000
readonly INSTALL_TIMEOUT_SECONDS=300
readonly BUG_PRESENT=42

image=${REPRO_IMAGE:-bug-pipeline-repro}
timeout_seconds=${REPRO_TIMEOUT_SECONDS:-1200}
memory=${REPRO_MEMORY:-12g}

work=      # temporary folder; its name is also the prefix of all Docker names
volume=    # holds the installed polars-bio
container= # the container that may exist right now
client=    # process that ends when the output of that container ends

# finish <status> <file with the output>
finish() {
  if cat "$2" >"$out_dir/output.txt" && echo "$1" >"$out_dir/status"; then
    exit 0
  fi
  echo "run.sh: cannot write to $out_dir" >&2
  exit 1
}

# refuse <message>: the call cannot be carried out
refuse() {
  echo "run.sh: $1" >"$work/message"
  finish error "$work/message"
}

# Docker may still be creating the container when it is told to remove it, so
# try until the client is gone, and once more after that.
remove_container() {
  while [ -n "$client" ] && kill -0 "$client" 2>/dev/null; do
    docker rm --force "$container" >/dev/null 2>&1
    sleep 0.1
  done
  if [ -n "$container" ]; then
    docker rm --force "$container" >/dev/null 2>&1
  fi
  client=
  container=
}

# shellcheck disable=SC2329 # called by the trap
clean_up() {
  trap '' HUP INT TERM
  remove_container
  if [ -n "$volume" ]; then
    docker volume rm --force "$volume" >/dev/null ||
      echo "run.sh: could not remove the volume $volume" >&2
  fi
  if [ -n "$work" ]; then
    rm -rf "$work"
  fi
}

# run_container <name> <deadline> <output file> <docker run arguments>...
# Sets exit_code to the exit code reported by Docker, or to "timeout".
run_container() {
  local name=$1 deadline=$2 output=$3
  shift 3
  exit_code=
  rm -f "$work/exit_code"
  container=$volume-$name
  # Docker stores no log, and tail keeps only the end in memory.
  {
    docker run --rm --init --pull never --log-driver none --name "$container" \
      --cap-drop ALL --security-opt no-new-privileges --read-only \
      --tmpfs /tmp:size=4g --memory "$memory" --pids-limit 512 "$@" 2>&1
    echo "$?" >"$work/exit_code"
  } </dev/null | tail -c "$MAX_OUTPUT_BYTES" >"$output" &
  client=$!
  while kill -0 "$client" 2>/dev/null; do
    if ((SECONDS > deadline)); then
      exit_code="timeout"
      echo "run.sh: time limit reached, stopping $name" >&2
      break
    fi
    sleep 0.1
  done
  remove_container
  if [ -z "$exit_code" ]; then
    exit_code=$(cat "$work/exit_code")
  fi
}

if [ $# -lt 4 ]; then
  echo "usage: run.sh <wheel-or-version> <script.py> <repeat> <out-dir>" >&2
  exit 2
fi
package=$1 script=$2 repeat=$3 out_dir=$4

# Until the end of this call the status is "error", whatever happens to it.
if ! { mkdir -p "$out_dir" && echo error >"$out_dir/status" &&
  echo "run.sh: did not finish" >"$out_dir/output.txt"; }; then
  echo "run.sh: cannot write to $out_dir" >&2
  exit 1
fi

trap clean_up EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if ! work=$(mktemp -d "${TMPDIR:-/tmp}/bug-pipeline-repro.XXXXXXXXXX"); then
  echo "run.sh: cannot create a temporary folder" | tee "$out_dir/output.txt" >&2
  exit 0
fi

if [ $# -gt 4 ]; then
  refuse "expected 4 arguments, got $#"
fi
if ! [[ $repeat =~ ^[1-9][0-9]?$ ]] || ((repeat > 50)); then
  refuse "repeat must be a number from 1 to 50"
fi
if ! [[ $timeout_seconds =~ ^[1-9][0-9]{0,4}$ ]]; then
  refuse "REPRO_TIMEOUT_SECONDS must be a number from 1 to 99999"
fi
if ! [[ $memory =~ ^[1-9][0-9]*[bkmg]?$ ]]; then
  refuse "REPRO_MEMORY must be a size such as 12g"
fi

# The container user may not be allowed to read the original files.
if ! { [ -f "$script" ] && cp -- "$script" "$work/script.py" &&
  chmod 444 "$work/script.py"; }; then
  refuse "the script file is missing or cannot be read"
fi

install_options=()
if [[ $package =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?$ ]]; then
  requirement=polars-bio==$package
elif [[ ${package##*/} =~ ^[A-Za-z0-9_.+-]+\.whl$ ]]; then
  wheel=${package##*/}
  if ! { [ -f "$package" ] && cp -- "$package" "$work/$wheel" &&
    chmod 444 "$work/$wheel"; }; then
    refuse "the wheel file is missing or cannot be read"
  fi
  requirement=/wheel/$wheel
  install_options=(--mount "type=bind,src=$work/$wheel,dst=$requirement,readonly")
else
  refuse "expected a version number such as 0.38.0 or the path of a wheel file"
fi

volume=${work##*/}
if ! docker volume create "$volume" >"$work/output" 2>&1; then
  finish error "$work/output"
fi

run_container install $((SECONDS + INSTALL_TIMEOUT_SECONDS)) "$work/output" \
  --mount "type=volume,src=$volume,dst=/opt/polars-bio" \
  ${install_options[@]+"${install_options[@]}"} \
  "$image" \
  pip install --no-cache-dir --disable-pip-version-check --only-binary :all: \
  "$requirement"
if [ "$exit_code" != 0 ]; then
  finish error "$work/output"
fi

status=absent
deadline=$((SECONDS + timeout_seconds))
for ((i = 1; i <= repeat; i++)); do
  run_container "script-$i" "$deadline" "$work/output" \
    --mount "type=volume,src=$volume,dst=/opt/polars-bio,readonly" \
    --mount "type=bind,src=$work/script.py,dst=/repro/script.py,readonly" \
    "$image" python /repro/script.py
  if [ "$exit_code" = "$BUG_PRESENT" ]; then
    finish present "$work/output"
  fi
  # The first error decides, unless a later run shows the bug.
  if [ "$status" = absent ]; then
    mv "$work/output" "$work/deciding_output"
    if [ "$exit_code" != 0 ]; then
      status=error
    fi
  fi
  if [ "$exit_code" = timeout ]; then
    break
  fi
done
finish "$status" "$work/deciding_output"
