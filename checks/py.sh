#!/usr/bin/env bash
# Temporary, for docs/check-results.md. py.sh <name> <build|test|change-polars-bio|patch|change-formats>
W=$GITHUB_WORKSPACE; name=$1
cd "$W" || exit 1
say() { echo "$*" | tee -a logs/results.txt; }
free() { df -BM --output=avail "$W" | tail -1 | tr -d ' M'; }
source venv/bin/activate
if [ -n "$CLAUDECODE" ] && [ -z "$UV_CACHE_DIR" ]; then echo "UV_CACHE_DIR did not arrive"; export UV_CACHE_DIR=/tmp/uv-cache; fi
SECONDS=0
case $2 in
  build)
    cd source/polars-bio || exit 1
    maturin develop >"$W/logs/$name.log" 2>&1; code=$?; took=$SECONDS
    cd "$W" || exit 1
    say "$name: exit $code, $took s, compiled $(grep -c '^ *Compiling' "logs/$name.log") crates, free $(free) MB, target $(du -sm source/polars-bio/target | cut -f1) MB, library $(du -m source/polars-bio/polars_bio/*.so | cut -f1) MB"
    say "$name: changes in the library: one $(grep -c made-up-one source/polars-bio/polars_bio/*.so), two $(grep -c made-up-two source/polars-bio/polars_bio/*.so)"
    [ $code = 0 ] || tail -12 "logs/$name.log" | cut -c1-400
    grep -E '^error|Permission|Read-only|WARNING|warning: unused|Finished|Installed' "logs/$name.log" | head -15
    grep '^ *Compiling' "logs/$name.log" | grep -E 'bio|polars_bio' | sed 's/(.*source/(source/' ;;
  test)
    cd source/polars-bio || exit 1
    python -m pytest -q -p no:cacheprovider tests/test_bed_regressions.py tests/test_io_fasta.py >"$W/logs/$name.log" 2>&1; code=$?; took=$SECONDS
    cd "$W" || exit 1
    say "$name: exit $code, $took s, $(tail -1 "logs/$name.log")"
    [ $code = 0 ] || tail -30 "logs/$name.log" ;;
  change-polars-bio)
    sed -i 's/Failed to register table: /Failed to register table made-up-one: /' source/polars-bio/src/lib.rs
    grep -c made-up-one source/polars-bio/src/lib.rs ;;
  patch)
    cp source/polars-bio/Cargo.lock logs/Cargo.lock.before
    cp logs/patched.toml source/.cargo/config.toml; grep -c path source/.cargo/config.toml
    cd source/polars-bio || exit 1
    # The lockfile names the commit of the tag. Without an update cargo does not use the patch.
    crates=$(grep -B2 'datafusion-bio-formats' Cargo.lock | sed -n 's/^name = "\(.*\)"/\1/p' | sort -u)
    # shellcheck disable=SC2086
    cargo update $crates 2>&1 | tail -30
    echo "unused: $(grep -A1 'patch.unused' Cargo.lock | grep -c name), formats crates from git: $(grep -c 'source = .*datafusion-bio-formats' Cargo.lock)"
    cargo tree -i datafusion-bio-format-core --depth 1 2>/dev/null | cut -c1-160 | head -5 ;;
  touch) touch source/polars-bio/src/lib.rs ;;
  change-formats)
    sed -i 's/"BED record {count}: /"BED record made-up-two {count}: /' source/formats/datafusion/bio-format-bed/src/physical_exec.rs
    grep -c made-up-two source/formats/datafusion/bio-format-bed/src/physical_exec.rs
    diff logs/Cargo.lock.before source/polars-bio/Cargo.lock | grep -c '^[<>]' | sed 's/^/lines changed in Cargo.lock by the patch: /' ;;
  change-formats-again) sed -i 's/made-up-two/made-up-two-b/' source/formats/datafusion/bio-format-bed/src/physical_exec.rs ;;
esac
exit 0
