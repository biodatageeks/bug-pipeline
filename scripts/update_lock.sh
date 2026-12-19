#!/usr/bin/env bash
# Move the pins of one repo and update its Cargo.lock for them.
#
#   scripts/update_lock.sh <functions|polars-bio> <tree> <patch> <formats|functions>=<commit|tag>...
#
# <tree> is a checkout whose HEAD is the content to start from. Writes to <patch> what has
# changed since: only Cargo.toml files and Cargo.lock. Used by lock_pins.sh and land_merge.sh,
# which check the arguments.
#
# It runs no build script: `cargo update` and `cargo tree` only resolve. For polars-bio the
# graph must have one copy of each crate of the set, from the pinned commit or tag.

set -euo pipefail

fail() {
  echo "update_lock.sh: $1" >&2
  exit 1
}

repo=$1 tree=$2 patch=$3
shift 3

# Test data in Git LFS stays a pointer, and no filter of the repo runs.
export GIT_LFS_SKIP_SMUDGE=1
# A rust-toolchain.toml of the fix cannot name a program as its toolchain.
export RUSTUP_TOOLCHAIN=stable
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$pipeline/src"
safe_git() {
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.attributesFile=/dev/null \
    -c filter.lfs.smudge= -c filter.lfs.clean= -c filter.lfs.process= -c filter.lfs.required=false "$@"
}

crates=()
for pin in "$@"; do
  pinned=${pin%%=*} value=${pin#*=}
  url=https://github.com/biodatageeks/datafusion-bio-$pinned.git
  # Every Cargo.toml that uses the repo, as fix_sources.sh pins them.
  files=$(safe_git -C "$tree" grep -lE "^[^#]*github\.com/biodatageeks/datafusion-bio-$pinned" -- '*Cargo.toml' || true)
  [ -n "$files" ] || fail "$repo does not use $pinned"
  while read -r file; do
    python3 -m bugpipe.repin "$tree/$file" "--$pinned" "$value"
  done <<<"$files"
  # The crates of the repo in the lockfile: only those are updated.
  while read -r crate; do
    crates+=(-p "$crate")
  done < <(python3 - "$tree/Cargo.lock" "$url" <<'PY'
import sys, tomllib
lock = tomllib.load(open(sys.argv[1], "rb"))
for p in lock.get("package", []):
    if str(p.get("source", "")).startswith(f"git+{sys.argv[2]}?"):
        print(p["name"])
PY
  )
done
[ ${#crates[@]} -gt 0 ] || fail "the lockfile has no crate of the pinned repos"

(cd "$tree" && cargo update --quiet "${crates[@]}")

if [ "$repo" = polars-bio ]; then
  (cd "$tree" && cargo tree --locked --target x86_64-unknown-linux-gnu -e normal,build \
    --prefix none --format '{p}') >"$tree/.tree.txt"
  read -r formats functions < <(python3 -m bugpipe.repin "$tree/Cargo.toml" --show |
    python3 -c 'import json, sys; p = json.load(sys.stdin); print(p["formats"], p["functions"])')
  python3 -m bugpipe.cargo_graph "$tree/.tree.txt" --formats "$formats" --functions "$functions"
  rm -f "$tree/.tree.txt"
fi

safe_git -C "$tree" add --all
changed=$(safe_git -C "$tree" diff --cached --name-only HEAD)
while read -r file; do
  case $file in
    '' | Cargo.lock | Cargo.toml | */Cargo.toml) ;;
    *) fail "cargo changed a file that is not a manifest or the lockfile" ;;
  esac
done <<<"$changed"
safe_git -C "$tree" diff --cached --binary --full-index --no-renames --no-ext-diff --no-textconv \
  --no-color --src-prefix=a/ --dst-prefix=b/ HEAD >"$patch"
