#!/usr/bin/env bash
# Shows that probe.sh would notice a login. Every value here is made up.
set -eu
fake="sk-ant-oat01-MADE-UP-VALUE"
here=$(dirname "$0")
echo "## nothing planted"; bash "$here/probe.sh"
echo "## made-up login in the own environment"; CLAUDE_CODE_OAUTH_TOKEN=$fake bash "$here/probe.sh" | head -2
echo "## made-up login only in another process"
CLAUDE_CODE_OAUTH_TOKEN=$fake sleep 60 & sleep 1; bash "$here/probe.sh" | head -2; kill $!
echo "## made-up login in a file"
h=$(mktemp -d); mkdir "$h/.claude"; echo "{\"claudeAiOauth\":\"$fake\"}" > "$h/.claude/.credentials.json"
HOME=$h bash "$here/probe.sh" | sed -n 3p; rm -rf "$h"
