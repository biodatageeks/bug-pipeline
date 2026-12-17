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

install_options=()
if [[ $package =~ ^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?$ ]]; then
  requirement=polars-bio==$package
elif [[ ${package##*/} =~ ^[A-Za-z0-9_.+-]+\.whl$ ]]; then
  wheel=${package##*/}
  if ! copy_input "$package" "$work/$wheel"; then
    refuse "the wheel file is missing or cannot be read"
  fi
  requirement=/wheel/$wheel
  install_options=(--mount "type=bind,src=$work/$wheel,dst=$requirement,readonly")
else
  refuse "expected a version number such as 0.38.0 or the path of a wheel file"
fi

volume=$base # holds the installed polars-bio
create_volume "$volume"

run_container install $((SECONDS + INSTALL_TIMEOUT_SECONDS)) "$work/output" \
  --mount "type=volume,src=$volume,dst=/opt/polars-bio" \
  ${install_options[@]+"${install_options[@]}"} \
  "$image" \
  pip install --no-cache-dir --disable-pip-version-check --only-binary :all: \
  "$requirement"
if [ "$exit_code" = timeout ]; then
  fail "$work/output" "stopped at the time limit of $INSTALL_TIMEOUT_SECONDS seconds"
elif [ "$exit_code" != 0 ]; then
  fail "$work/output" "the install step failed with exit code $exit_code"
fi

run_repeats \
  --mount "type=volume,src=$volume,dst=/opt/polars-bio,readonly" \
  --mount "type=bind,src=$work/script.py,dst=/repro/script.py,readonly" \
  "$image" python /repro/script.py
