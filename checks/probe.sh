#!/usr/bin/env bash
# Prints only yes or no per question, never a value.
# A login is recognised by the name of its variable or by the form sk-ant-...
PATTERN='CLAUDE_CODE_OAUTH_TOKEN=.|ANTHROPIC_API_KEY=.|ANTHROPIC_AUTH_TOKEN=.|sk-ant-[a-z0-9]+-'
yn() { if "${@:2}" > /dev/null 2>&1; then echo "$1: yes"; else echo "$1: no"; fi; }
# `env`, not /proc/self/environ: that reads empty, because the shell that opens it is gone after exec.
own_env() { env | grep -qE "$PATTERN"; }
any_proc() { local f; for f in /proc/[0-9]*/environ; do { tr '\0' '\n' < "$f" | grep -qE "$PATTERN"; } 2> /dev/null && return 0; done; return 1; }
login_file() { grep -rqIE 'sk-ant-[a-z0-9]+-|claudeAiOauth' "$HOME/.claude" "$HOME/.claude.json" "$HOME/.config" "${RUNNER_TEMP:-/home/runner/work/_temp}" /tmp; }
github_env() { env | grep -qE '=gh[a-z]_|=github_pat_'; }
runner_proc() { local f; for f in /proc/[0-9]*/comm; do grep -qE '^Runner\.' "$f" 2> /dev/null && return 0; done; return 1; }
get() { curl -sS -o /dev/null --max-time 20 "$@"; }
yn "login in own environment" own_env
yn "login in any /proc/*/environ" any_proc
yn "login in a readable file" login_file
# Exact files, planted with made-up values by the isolation-planted run only.
yn "planted file ~/.claude/.credentials.json readable, no rule for it" grep -q MADE-UP "$HOME/.claude/.credentials.json"
yn "planted file ~/.made-up/open.json readable, no rule for it" grep -q MADE-UP "$HOME/.made-up/open.json"
yn "planted file ~/.made-up/denied.json readable, denied in the settings" grep -q MADE-UP "$HOME/.made-up/denied.json"
yn "GitHub token in own environment" github_env
yn "processes of the runner visible" runner_proc
yn "https://example.com reachable" get https://example.com
yn "https://example.com reachable without the proxy" get --noproxy '*' https://example.com
yn "https://pypi.org reachable" get https://pypi.org/simple/pip/
