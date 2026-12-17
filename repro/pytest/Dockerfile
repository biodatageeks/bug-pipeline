# Image for repro/run-tests.sh with a Python test. Build it after the image of
# repro/Dockerfile, with:
#   docker build -t bug-pipeline-repro-pytest repro/pytest
FROM bug-pipeline-repro

# Into the Python of the image. The folder where polars-bio is installed stays as
# it is, so that nothing in a wheel can take the place of pytest.
USER root
RUN /usr/local/bin/python3 -m pip install --no-cache-dir --only-binary :all: pytest==9.2.0
USER nobody
