#!/usr/bin/env bash
# Write the inputs of Claude's action to $GITHUB_OUTPUT: `schema` and `prompt`.
#
#   scripts/claude_input.sh <prompt.md> <schema.json> [<issue.json> [<last_attempt.json>]]
#
# The issue, as `bugpipe fetch` writes it, is put at the end of the prompt, and after
# it the last failed attempt, as `bugpipe last-attempt` writes it, if that file exists.

set -euo pipefail

schema=$(jq -c . "$2")
prompt=$(cat "$1")

# add_data <tag> <file>: put the file at the end of the prompt, between the tags
add_data() {
  local data
  data=$(cat "$2")
  # Claude Code reads the file after an @, also without any tools, and a < could
  # end the part between the tags. `bugpipe` escapes them; refuse a file without that.
  if [[ -z $data || $data == *[@\<\>]* || $data == *$'\n'* ]]; then
    echo "claude_input.sh: the file for <$1> is not one escaped line" >&2
    exit 1
  fi
  # GitHub prints the inputs of every step. This replaces the text with ***.
  echo "::add-mask::${data//'%'/%25}"
  prompt="$prompt

<$1>
$data
</$1>"
}

if [ $# -gt 2 ]; then
  add_data issue "$3"
fi
if [ $# -gt 3 ] && [ -e "$4" ]; then
  add_data last_attempt "$4"
fi

# A random end marker, so that no text in the prompt can add another output.
end=$(uuidgen)
{
  echo "schema=$schema"
  echo "prompt<<$end"
  printf '%s\n' "$prompt"
  echo "$end"
} >>"$GITHUB_OUTPUT"
