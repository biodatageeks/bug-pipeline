#!/usr/bin/env bash
# Temporary, for docs/check-results.md.
echo "CARGO_HOME=${CARGO_HOME-not set} default=${BASH_DEFAULT_TIMEOUT_MS-not set} max=${BASH_MAX_TIMEOUT_MS-not set}"
T=$HOME/work/_temp
echo "clean folder seen: $(ls -d "$T/clean" 2>&1)"
mkdir -p "$T/clean" && echo changed >"$T/clean/HEAD" && echo "wrote clean/HEAD, reads: $(cat "$T/clean/HEAD")"
echo planted >"$T/new-file" && echo "wrote new-file"
grep -E ' (/|/home[^ ]*|/tmp[^ ]*) ' /proc/self/mounts | cut -c1-200
for d in "$HOME/.cargo" "$HOME/.cargo/registry" "$HOME/.cargo/git" "$HOME/.rustup"; do
  if [ ! -e "$d" ]; then echo "$d: missing"; elif (: >"$d/p-$$") 2>/dev/null; then rm "$d/p-$$"; echo "write $d: yes"; else echo "write $d: no"; fi
done
cd source/functions && cargo fetch --locked 2>&1 | tail -2
for d in "${CARGO_HOME:-$HOME/.cargo}" "$HOME/.cargo" "$GITHUB_WORKSPACE/cargo-home" /tmp; do echo "size $(du -smx "$d" 2>/dev/null | cut -f1) $d"; done
find / -xdev -type d -path '*registry/cache' 2>/dev/null
