# shellcheck shell=bash
# Source this from a script that runs from a checkout of the pipeline:
#
#   . "$pipeline/scripts/docker_retry.sh"
#
# docker_build_retry <docker build arguments>: runs `docker build`, again after 15 s and
# 30 s if it fails, because the registry has short outages (a 502 on the manifest of a
# base image). Returns the status of the last try, so a caller fails as it does without
# the retry. What docker writes on stdout is not touched; the messages go to stderr.
# Call it as a plain command, not in `if` or `||`: then `set -e` of the caller sees the
# failure.

docker_build_retry() {
  local attempt wait status=0
  for attempt in 1 2 3; do
    status=0
    docker build "$@" || status=$?
    [ "$status" -eq 0 ] && return 0
    case $attempt in 1) wait=15 ;; 2) wait=30 ;; *) wait= ;; esac
    if [ -n "$wait" ]; then
      echo "docker build failed (attempt $attempt of 3), trying again in $wait s" >&2
      sleep "$wait"
    else
      echo "docker build failed (attempt 3 of 3)" >&2
    fi
  done
  return "$status"
}
