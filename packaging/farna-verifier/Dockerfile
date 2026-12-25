FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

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
