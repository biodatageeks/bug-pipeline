#!/usr/bin/env bash
# Get a token of your own account for the App `biodatageeks-codex-request`, and store it.
#
#   scripts/app_user_token.sh <client id of the App>
#
# Shows a code for https://github.com/login/device. After you have confirmed it there, the
# token goes straight into the secret CODEX_REQUEST_TOKEN of biodatageeks/bug-pipeline.
# It is never shown, written to a file or put on a command line.
# Needs curl, jq, and `gh` logged in as somebody who may set secrets there.

set +x # a trace would show the token
set -euo pipefail

repo=biodatageeks/bug-pipeline secret=CODEX_REQUEST_TOKEN
url=${LOGIN_URL:-https://github.com} # the tests use another one

fail() {
  echo "app_user_token.sh: $1" >&2
  exit 1
}

# post <path> <form data>: the data goes through stdin, because others can see a command line
post() {
  printf '%s' "$2" |
    curl --silent --fail --max-time 30 -H "Accept: application/json" --data @- "$url$1" ||
    fail "GitHub did not answer as expected"
}

# field <name>: one value of $answer, empty if there is none
field() {
  # Not with <<<, for which an old bash writes a file.
  printf '%s' "$answer" | jq -r --arg name "$1" '.[$name] // empty' 2>/dev/null ||
    fail "GitHub did not answer as expected"
}

# Only the errors of the device flow, so that nothing unknown is printed.
known_error() {
  case $1 in
    access_denied | expired_token | device_flow_disabled | incorrect_client_credentials | \
      incorrect_device_code | unsupported_grant_type) fail "GitHub refused: $1" ;;
    *) fail "GitHub did not give a token, for a reason this script does not know" ;;
  esac
}

if [ $# -ne 1 ] || [[ ! $1 =~ ^[A-Za-z0-9._-]+$ ]]; then
  fail "give the client id of the App, as its settings page shows it"
fi
client=$1

# Before the code is shown, so that no token is made that cannot be stored.
gh secret list -R "$repo" >/dev/null || fail "gh may not set secrets in $repo"

answer=$(post /login/device/code "client_id=$client")
error=$(field error)
if [ -n "$error" ]; then known_error "$error"; fi
device=$(field device_code) code=$(field user_code) page=$(field verification_uri)
interval=$(field interval) left=$(field expires_in)
if [[ -z $device || -z $code || ! $interval =~ ^[0-9]+$ || ! $left =~ ^[0-9]+$ ]]; then
  fail "GitHub did not answer as expected"
fi

echo "Open $page and enter the code $code"
echo "Waiting for you to confirm it ..."

while true; do
  left=$((left - interval))
  if [ "$left" -lt 0 ]; then fail "the code is too old, start again"; fi
  sleep "$interval"
  answer=$(post /login/oauth/access_token \
    "client_id=$client&device_code=$device&grant_type=urn:ietf:params:oauth:grant-type:device_code")
  error=$(field error)
  case $error in
    "") break ;;
    authorization_pending) ;;
    slow_down)
      asked=$(field interval)
      if [[ $asked =~ ^[0-9]+$ ]]; then interval=$asked; else interval=$((interval + 5)); fi
      ;;
    *) known_error "$error" ;;
  esac
done

if [ -z "$(field access_token)" ]; then fail "GitHub gave no token"; fi
if [ -n "$(field expires_in)" ]; then
  fail "the token expires. Switch off the expiry of user tokens in the App's settings, then start again"
fi
field access_token | tr -d '\n' | gh secret set "$secret" -R "$repo" >/dev/null ||
  fail "the secret was not set"
echo "The secret $secret is set in $repo."
