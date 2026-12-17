#!/usr/bin/env bash
# Run an untrusted reproduction script against one build of polars-bio.
#
#   repro/run.sh <wheel-or-version> <script.py> <repeat> <out-dir>
#
# Writes to <out-dir>:
#   status      present (a run exited 42), absent (all runs exited 0) or error
#   output.txt  the last 20,000 bytes printed by the run that decided the status.
#               If the status is error, the last line is from run.sh and gives
#               the reason
#
# Exits 0 whatever the status is, and non-zero only if <out-dir> cannot be
# written or the call is interrupted.
#
# Settings (environment variables, none of them reach the container):
#   REPRO_IMAGE            image built from repro/Dockerfile [bug-pipeline-repro]
#   REPRO_TIMEOUT_SECONDS  time limit for all repeats together [1200]
#   REPRO_MEMORY           memory limit of a container [12g]
#   REPRO_PROOF            not empty for the proof of a fix, where the wheel is not
#                          trusted. Then nothing in the wheel can take the place of
#                          Python, and the status is error and not absent if the
#                          process ends with 0 before the script does []
#
# Must work with bash 3.2 and without GNU timeout (macOS).

set -u
export LC_ALL=C

readonly SELF=run.sh
readonly INSTALL_TIMEOUT_SECONDS=300
# See common.sh.
readonly GRACE_SECONDS=30
readonly DOCKER_COMMAND_SECONDS=10

# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/common.sh" || exit 1

image=${REPRO_IMAGE:-bug-pipeline-repro}

if [ $# -lt 4 ]; then
  echo "usage: run.sh <wheel-or-version> <script.py> <repeat> <out-dir>" >&2
  exit 2
fi
package=$1 script=$2 repeat=$3 out_dir=$4
begin bug-pipeline-repro

if [ $# -gt 4 ]; then
  refuse "expected 4 arguments, got $#"
fi
check_settings

if ! copy_input "$script" "$work/script.py"; then
  refuse "the script file is missing or cannot be read"
fi

install_polars_bio "$package"

if [ -n "${REPRO_PROOF:-}" ]; then
  if ! copy_input "$(dirname -- "${BASH_SOURCE[0]}")/run_python.py" "$work/run_python.py"; then
    refuse "cannot copy run_python.py"
  fi
  wheel_only
  # The time limit here is later than that of run_repeats, which counts.
  run_repeats "${mounts[@]}" \
    --mount "type=bind,src=$work/script.py,dst=/repro/script.py,readonly" \
    --mount "type=bind,src=$work/run_python.py,dst=/repro/run_python.py,readonly" \
    "$image" "${CLEAN[@]}" /bin/bash -c "$SUPERVISE" supervise \
    $((timeout_seconds + 60)) "$BUG_PRESENT" \
    /usr/local/bin/python3 -I -u /repro/run_python.py script /repro/script.py
fi

run_repeats \
  --mount "type=volume,src=$volume,dst=/opt/polars-bio,readonly" \
  --mount "type=bind,src=$work/script.py,dst=/repro/script.py,readonly" \
  "$image" python /repro/script.py
