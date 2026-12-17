# Image for repro/run-rust.sh. Build it with:
#   docker build -t bug-pipeline-repro-rust repro/rust
# rust:1.94.0-slim-trixie, for linux/amd64 and linux/arm64. This is the version
# in the rust-toolchain.toml of datafusion-bio-formats and -functions; if a
# checkout wants another one, run-rust.sh downloads it with the dependencies.
FROM rust:1.94.0-slim-trixie@sha256:f7bf1c266d9e48c8d724733fd97ba60464c44b743eb4f46f935577d3242d81d0

# What the build scripts of the dependencies need, and jq for run-rust.sh.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        cmake g++ jq libssl-dev make perl pkg-config protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*

# run-rust.sh mounts new volumes here. Docker gives a new volume the owner of
# the folder.
RUN mkdir -p /repro/source /repro/cargo /repro/target \
    && chown -R nobody:nogroup /repro

ENV CARGO_HOME=/repro/cargo CARGO_TARGET_DIR=/repro/target HOME=/tmp \
    RUSTUP_AUTO_INSTALL=0

# The default release profile where it matters for time and disk space, whatever
# a repo sets.
ENV CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_DEBUG=false \
    CARGO_INCREMENTAL=0

WORKDIR /tmp
USER nobody
