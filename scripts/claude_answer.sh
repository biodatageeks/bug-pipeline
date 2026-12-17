#!/usr/bin/env bash
# Take the answer out of the log of Claude's action.
#
#   scripts/claude_answer.sh <outcome of the action's step> <log> <answer.json>
#
# Fails if there is no answer. `waiting=true` goes to $GITHUB_OUTPUT only if that is
# surely not the fault of the issue: the usage limit, the login or an outage, which
# the log shows as an HTTP status, or no log at all. Such an issue is tried again
# without an end. Everything else counts as a failure, above all what a stranger can
# cause with a report: one that Claude refuses, or that is too long.
# Prints nothing from the log, which holds the issue.

set -euo pipefail

outcome=$1 log=$2 answer=$3

# last <jq filter>: apply the filter to the last message about the result
last() {
  jq -e "[arrays[] | objects | select(.type == \"result\")][-1] | $1" "$log" 2>/dev/null
}

if [ "$outcome" = success ]; then
  if last .structured_output >"$answer"; then
    exit 0
  fi
  rm -f "$answer"
elif [ ! -e "$log" ] || last '.terminal_reason == "api_error" and
    (.api_error_status | . == 401 or . == 403 or . == 429 or
      (type == "number" and . >= 500 and . <= 599))' >/dev/null; then
  echo "waiting=true" >>"$GITHUB_OUTPUT"
  echo "claude_answer.sh: Claude did not work. Its usage limit may be reached, or its login expired." >&2
  exit 1
fi
echo "claude_answer.sh: Claude gave no answer that can be used" >&2
exit 1
