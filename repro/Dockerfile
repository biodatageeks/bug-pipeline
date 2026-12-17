# Image for repro/run.sh. Build it with: docker build -t bug-pipeline-repro repro
# python:3.12-slim-trixie, for linux/amd64 and linux/arm64
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update \
    && apt-get install -y --no-install-recommends bcftools samtools \
    && rm -rf /var/lib/apt/lists/*

# Versions that polars-bio 0.38.0 accepts (polars<2.2, pandas>=3, pyarrow<25).
RUN pip install --no-cache-dir --only-binary :all: \
    polars==2.1.0 \
    pandas==3.1.2 \
    pyarrow==24.0.0 \
    pysam==0.24.1

# run.sh mounts a new volume here and installs polars-bio into it. Docker fills
# a new volume with the contents and the owner of this folder.
RUN python -m venv --system-site-packages /opt/polars-bio \
    && chown -R nobody:nogroup /opt/polars-bio

ENV PATH=/opt/polars-bio/bin:$PATH HOME=/tmp PYTHONUNBUFFERED=1
WORKDIR /tmp
USER nobody
