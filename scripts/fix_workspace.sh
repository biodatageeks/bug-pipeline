#!/usr/bin/env bash
# Prepare the workspace in which Claude writes a fix. Runs before Claude, outside its sandbox.
#
#   bug-pipeline/scripts/fix_workspace.sh <input>
#
# <input> is the artifact of `bugpipe fix-admit`: set/set.json, case/ and meta/. Run from the
# workspace. Writes there:
#   source/<repo>   each of the three repos at the starting point of the set, with .git. That
#                   .git is a copy: the clean one is in $RUNNER_TEMP/clean/<repo>, for take_patch.sh.
#                   From round 2 on, the last patch is applied after the first build, without
#                   a commit.
#   source/.cargo/config.toml   the build profile, and a [patch] for the repos in `local`
#   venv/           Python with the test extras and a build of polars-bio
#   case/           what Claude reads
#
# Builds and runs only the starting points, which are the maintainer's code: a build script
# of the last patch could leave a program behind that waits for Claude's login.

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

input=$1
work=$GITHUB_WORKSPACE
clean=$RUNNER_TEMP/clean
export GIT_LFS_SKIP_SMUDGE=1

name() {
  case $1 in
    polars-bio) echo polars-bio ;;
    formats | functions) echo "datafusion-bio-$1" ;;
  esac
}

# Room for three builds, and what the sandbox needs (docs/check-results.md, sections 5 and 8).
sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc /opt/hostedtoolcache/CodeQL
sudo apt-get install --yes --quiet bubblewrap socat protobuf-compiler > /dev/null
sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 > /dev/null
mkdir -p ~/.cache ~/.composer ~/.docker ~/.dotnet ~/.npm ~/.nvm ~/.cargo
touch ~/.cargo/config ~/.cargo/config.toml ~/.curlrc
sudo systemctl disable --now docker.socket docker

mkdir -p "$clean" "$work/source/.cargo"
for repo in polars-bio formats functions; do
  commit=$(jq -r --arg repo "$repo" '.base[$repo]' "$input/set/set.json")
  [[ $commit =~ ^[0-9a-f]{40}$ ]] || {
    echo "fix_workspace.sh: no starting point for $repo" >&2
    exit 1
  }
  to=$work/source/$repo
  git init --quiet "$to"
  fetch_retry git -C "$to" fetch --quiet --depth 1 "https://github.com/biodatageeks/$(name "$repo").git" "$commit"
  git -C "$to" checkout --quiet --detach FETCH_HEAD
  mv "$to/.git" "$clean/$repo"
  cp -R "$clean/$repo" "$to/.git"
  (cd "$to" && rustup toolchain install > /dev/null && rustup component add clippy rustfmt > /dev/null)
done

cat > "$work/source/.cargo/config.toml" << 'TOML'
[profile.dev]
debug = "line-tables-only"
[profile.dev.package."*"]
debug = false
TOML
for repo in $(jq -r '.local[]' "$input/case/set.json"); do
  case $repo in formats | functions) ;; *) exit 1 ;; esac
  {
    echo "[patch.\"https://github.com/biodatageeks/$(name "$repo").git\"]"
    (cd "$work/source/$repo" && cargo metadata --no-deps --format-version 1) |
      jq -r '.packages[] | "\(.name) = { path = \"\(.manifest_path | rtrimstr("/Cargo.toml"))\" }"'
  } >> "$work/source/.cargo/config.toml"
  crates=$(grep -B2 "$(name "$repo")" "$work/source/polars-bio/Cargo.lock" | sed -n 's/^name = "\(.*\)"/\1/p' | sort -u)
  # shellcheck disable=SC2086 # one argument for each crate
  (cd "$work/source/polars-bio" && cargo update --quiet $crates)
  # Else the old code would be tested. Not with `!`, which `set -e` ignores.
  if grep -q "source = .*$(name "$repo")" "$work/source/polars-bio/Cargo.lock"; then
    echo "fix_workspace.sh: Cargo still takes $repo from git" >&2
    exit 1
  fi
done

export UV_PROJECT_ENVIRONMENT=$work/venv UV_PYTHON=/usr/bin/python3.12 UV_LINK_MODE=copy
(cd "$work/source/polars-bio" && uv sync --quiet --locked --no-install-project --extra test --extra pandas)
uv pip install --quiet --python "$work/venv" pip
# Only into a file: the output is long, and GitHub takes some lines as commands.
# UV_PYTHON is only for `uv sync`: it beats the activated venv, and then the `uv pip install` of
# maturin goes to the system Python, which refuses it ("externally managed").
# shellcheck disable=SC1091 # made just above
if ! (unset UV_PYTHON && source "$work/venv/bin/activate" && cd "$work/source/polars-bio" && maturin develop > "$RUNNER_TEMP/build.txt" 2>&1); then
  echo "fix_workspace.sh: the first build of polars-bio failed; the last 80 lines of its output follow" >&2
  # The output is of the maintainer's code, but GitHub still takes lines that start with `::`
  # as commands: switch them off between two lines with a token that nothing could guess.
  stop=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
  echo "::stop-commands::$stop"
  tail -n 80 "$RUNNER_TEMP/build.txt" || true
  echo
  echo "::$stop::"
  exit 1
fi

# The patch of the last round, from round 2 on. Only now: its code was written by an AI, and
# only Claude builds it, in its sandbox. Nothing of it runs here.
for repo in polars-bio formats functions; do
  if [ -f "$input/case/patch/$repo.patch" ]; then
    git -C "$work/source/$repo" apply --whitespace=nowarn "$input/case/patch/$repo.patch"
  fi
done

cp -R "$input/case" "$work/case"
