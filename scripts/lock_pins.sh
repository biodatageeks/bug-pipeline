#!/usr/bin/env bash
# Pin the new heads of the set in one repo and update its Cargo.lock for them.
#
#   scripts/lock_pins.sh <functions|polars-bio> <commit> <patch> <heads.json> <out-dir>
#
# <commit> is the starting point of the repo, <patch> its checked patch, and heads.json the
# record of `python -m bugpipe.pulls push`, whose `lock` names this repo and whose `pins`
# are the heads to pin. Writes <out-dir>/<repo>.lock.patch, the changes of Cargo.toml files
# and Cargo.lock on top of the patch. The job that pushes checks it again: only the pins
# may change in the manifests, and only the crates of the pinned repos in the lockfile.
#
# Cargo reads the manifests of the fix, so this runs in a job without any secret. It runs
# no build script: `cargo update` and `cargo tree` only resolve. For polars-bio the graph
# must have one copy of each crate of the set, from the pinned commit.

set -euo pipefail

# Run a git fetch from GitHub, again after 15 s and 30 s if it fails: the network breaks now and then.
fetch_retry() {
  local attempt wait
  for attempt in 1 2 3; do
    "$@" && return 0
    case $attempt in 1) wait=15 ;; 2) wait=30 ;; *) wait= ;; esac
    if [ -n "$wait" ]; then
      echo "git fetch failed (attempt $attempt of 3), trying again in $wait s" >&2
      sleep "$wait"
    else
      echo "git fetch failed (attempt 3 of 3)" >&2
    fi
  done
  return 1
}

fail() {
  echo "lock_pins.sh: $1" >&2
  exit 1
}

case $1 in
  functions | polars-bio) repo=$1 ;;
  *) fail "only functions and polars-bio pin other repos" ;;
esac
commit=$2 patch=$3 record=$4 out=$5
[[ $commit =~ ^[0-9a-f]{40}$ ]] || fail "the starting point is not a commit"

# Test data in Git LFS stays a pointer, and no filter of the repo runs.
export GIT_LFS_SKIP_SMUDGE=1
# A rust-toolchain.toml of the fix cannot name a program as its toolchain.
export RUSTUP_TOOLCHAIN=stable
pipeline=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="$pipeline/src"
safe_git() {
  git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.attributesFile=/dev/null \
    -c filter.lfs.smudge= -c filter.lfs.clean= -c filter.lfs.process= -c filter.lfs.required=false \
    -c user.name=bug-pipeline -c user.email=bug-pipeline@invalid "$@"
}

# The pins, as `<repo> <commit>` lines, if the record asks for this repo.
pins=$(python3 - "$record" "$repo" <<'EOF'
import json, re, sys
record = json.load(open(sys.argv[1]))
if record.get("lock") != sys.argv[2] or not record.get("pins"):
    sys.exit("lock_pins.sh: heads.json does not ask for the lockfile of this repo")
for name, sha in record["pins"].items():
    if name not in ("formats", "functions") or not re.fullmatch(r"[0-9a-f]{40}", sha):
        sys.exit("lock_pins.sh: heads.json has a pin of an unknown form")
    print(name, sha)
EOF
)

name=$repo
[ "$repo" = polars-bio ] || name=datafusion-bio-$repo
mkdir -p "$out"
out=$(cd "$out" && pwd)
tree=$(mktemp -d)
trap 'rm -rf "$tree"' EXIT
safe_git init --quiet "$tree"
fetch_retry safe_git -C "$tree" fetch --quiet --depth 1 "https://github.com/biodatageeks/$name.git" "$commit"
safe_git -C "$tree" checkout --quiet --detach FETCH_HEAD
if [ -s "$patch" ]; then
  safe_git -C "$tree" apply --whitespace=nowarn - <"$patch"
fi
safe_git -C "$tree" add --all
safe_git -C "$tree" commit --quiet --allow-empty -m patch

crates=()
while read -r pinned sha; do
  url=https://github.com/biodatageeks/datafusion-bio-$pinned.git
  # Every Cargo.toml that uses the repo, as fix_sources.sh pins them.
  files=$(safe_git -C "$tree" grep -lE "^[^#]*github\.com/biodatageeks/datafusion-bio-$pinned" -- '*Cargo.toml' || true)
  [ -n "$files" ] || fail "$repo does not use $pinned"
  while read -r file; do
    python3 -m bugpipe.repin "$tree/$file" "--$pinned" "$sha"
  done <<<"$files"
  # The crates of the repo in the lockfile: only those are updated.
  while read -r crate; do
    crates+=(-p "$crate")
  done < <(python3 - "$tree/Cargo.lock" "$url" <<'EOF'
import sys, tomllib
lock = tomllib.load(open(sys.argv[1], "rb"))
for p in lock.get("package", []):
    if str(p.get("source", "")).startswith(f"git+{sys.argv[2]}?"):
        print(p["name"])
EOF
  )
done <<<"$pins"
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
  --no-color --src-prefix=a/ --dst-prefix=b/ HEAD >"$out/$repo.lock.patch"
