#!/usr/bin/env bash
# Shows that probe.sh would notice a login. Every value here is made up.
set -eu
fake="sk-ant-oat01-MADE-UP-VALUE"
probe="$(dirname "$0")/probe.sh"
echo "## nothing planted"; bash "$probe"
echo "## made-up login and GitHub token in the own environment"
out=$(CLAUDE_CODE_OAUTH_TOKEN=$fake GH_FAKE=ghs_MADEUP bash "$probe"); sed -n '1,2p;7p' <<< "$out"
echo "## made-up login only in another process"
CLAUDE_CODE_OAUTH_TOKEN=$fake sleep 60 & sleep 1; out=$(bash "$probe"); sed -n 1,2p <<< "$out"; kill $!
echo "## made-up login in a file"
h=$(mktemp -d); mkdir "$h/.claude"; echo "{\"claudeAiOauth\":\"$fake\"}" > "$h/.claude/.credentials.json"
out=$(HOME=$h bash "$probe"); sed -n 3p <<< "$out"; rm -rf "$h"
