#!/usr/bin/env bash
# Write the inputs of Claude's action to $GITHUB_OUTPUT: `schema` and `prompt`.
#
#   scripts/claude_input.sh <prompt.md> <schema.json> [<issue.json>]
#
# The issue, as `bugpipe fetch` writes it, is put at the end of the prompt.

set -euo pipefail

schema=$(jq -c . "$2")
prompt=$(cat "$1")

if [ $# -gt 2 ]; then
  issue=$(cat "$3")
  # Claude Code reads the file after an @, also without any tools, and a < could
  # end the <issue> part. `bugpipe fetch` escapes them; refuse a file without that.
  if [[ -z $issue || $issue == *[@\<\>]* || $issue == *$'\n'* ]]; then
    echo "claude_input.sh: the issue file is not one escaped line" >&2
    exit 1
  fi
  # GitHub prints the inputs of every step. This replaces the issue with ***.
  echo "::add-mask::${issue//'%'/%25}"
  prompt="$prompt

<issue>
$issue
</issue>"
fi

# A random end marker, so that no text in the prompt can add another output.
end=$(uuidgen)
{
  echo "schema=$schema"
  echo "prompt<<$end"
  printf '%s\n' "$prompt"
  echo "$end"
} >>"$GITHUB_OUTPUT"
