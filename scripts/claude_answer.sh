#!/usr/bin/env bash
# Take the answer out of the log of Claude's action.
#
#   scripts/claude_answer.sh <outcome of the action's step> <log> <answer.json>
#
# Fails if there is no answer. `waiting=true` goes to $GITHUB_OUTPUT if that says
# nothing about the issue: the usage limit, an expired login or an outage. It does
# not if Claude worked on the issue, but ran out of turns or never gave an answer
# in the right form. Prints nothing from the log, which holds the issue.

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
elif ! last '(.subtype == "success" and .is_error == false)
    or .subtype == "error_max_turns"
    or .subtype == "error_max_structured_output_retries"' >/dev/null; then
  echo "waiting=true" >>"$GITHUB_OUTPUT"
  echo "claude_answer.sh: Claude did not work. Its usage limit may be reached, or its login expired." >&2
  exit 1
fi
echo "claude_answer.sh: Claude worked, but gave no answer that can be used" >&2
exit 1
