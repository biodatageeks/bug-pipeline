#!/usr/bin/env bash
# Temporary, for docs/check-results.md. build.sh <probe|functions|polars-bio>
# Writes to logs/ in the workspace. Never prints the value of a variable.
W=$GITHUB_WORKSPACE
cd "$W" || exit 1
say() { echo "$*" | tee -a logs/results.txt; }
free() { df -BM --output=avail "$W" | tail -1 | tr -d ' M'; }
case $1 in
  probe)
    say "names that look like a login: $(env | cut -d= -f1 | grep -iE 'token|secret|passw|auth|_key' | sort | tr '\n' ' ')"
    for d in "$HOME/.cargo/bin" "$HOME/.claude" "$HOME/work/_temp" "$W/bug-pipeline" "$W/source/functions" "$W/cargo-home" "$W" /tmp; do
      if (: >"$d/probe-$$") 2>/dev/null; then say "write $d: yes"; rm -f "$d/probe-$$"; else say "write $d: no"; fi
    done
    for f in "$HOME/.claude/settings.json" "$HOME/work/_temp" "$HOME/actions-runner" "$HOME/runners" /etc/hostname /proc/self/status; do
      if [ -d "$f" ]; then n=$(ls -A "$f" 2>/dev/null | wc -l); say "entries in $f: $n"
      elif head -c1 "$f" >/dev/null 2>&1; then say "read $f: yes"; else say "read $f: no"; fi
    done
    for h in crates.io index.crates.io static.crates.io github.com codeload.github.com objects.githubusercontent.com static.rust-lang.org pypi.org example.com; do
      say "host $h: $(curl -sS -o /dev/null -m 20 -w '%{http_code}' "https://$h/" 2>&1 | tr '\n' ' ' | cut -c1-120)"
    done
    say "tools: $(cargo --version) / $(rustc --version) / $(protoc --version) / jobs $(nproc)" ;;
  functions) cmd=(cargo test --locked -p datafusion-bio-function-pileup) ;;
  polars-bio) cmd=(cargo check --locked) ;;
esac
if [ -n "${cmd[*]}" ]; then
  cd "source/$1" || exit 1
  free >"$W/logs/low-$1"
  (low=999999; while sleep 5; do f=$(free); if [ "$f" -lt "$low" ]; then low=$f; echo "$low" >"$W/logs/low-$1"; fi; done) & watch=$!
  say_start=$(free); SECONDS=0
  "${cmd[@]}" >"$W/logs/$1.log" 2>&1; code=$?
  took=$SECONDS; kill $watch
  cd "$W" || exit 1
  say "$1: exit $code, $took seconds, free MB before $say_start, lowest $(cat "logs/low-$1"), after $(free), target $(du -sm "source/$1/target" | cut -f1), cargo-home $(du -sm cargo-home | cut -f1)"
  grep -E '^test result|^error' "logs/$1.log" | head -20
fi
exit 0
