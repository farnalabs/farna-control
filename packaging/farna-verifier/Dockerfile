FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ARG VERIFIER_VERSION
ARG REVISION

LABEL org.opencontainers.image.source="https://github.com/farnalabs/farna-control" \
      org.opencontainers.image.version="${VERIFIER_VERSION}" \
      org.opencontainers.image.revision="${REVISION}"

RUN groupadd --system --gid 10001 verifier \
    && useradd --system --uid 10001 --gid verifier --create-home verifier \
    && python -m pip install --no-cache-dir --disable-pip-version-check \
       "farna-verifier==${VERIFIER_VERSION}"

USER verifier
WORKDIR /home/verifier
ENTRYPOINT ["farna-verifier"]
