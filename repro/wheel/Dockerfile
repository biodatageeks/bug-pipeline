# Image for repro/build-wheel.sh. Build it after the image of repro/rust/Dockerfile,
# with:
#   docker build -t bug-pipeline-repro-wheel repro/wheel
#
# The Python is that of repro/Dockerfile, where the wheel is used, and so is the
# version of Debian: the wheel fits the libraries there.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS python

FROM bug-pipeline-repro-rust
USER root
COPY --from=python /usr/local /usr/local
RUN ldconfig \
    && python3.12 -m pip install --no-cache-dir --only-binary :all: maturin==1.16.0
USER nobody
