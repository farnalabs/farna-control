# syntax=docker/dockerfile:1.29
FROM python:3.14-slim

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    UV_LINK_MODE=copy

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends postgresql-client
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --only-binary :all: uv==0.11.13

COPY pyproject.toml uv.lock ./
# --extra docker (FAR-1201): installs aiodocker — required by the SAQ system
# worker's runner_workspace_reconcile sweep and the DockerRuntimeProvider.
# docker-compose (saq-system) and the Helm chart run
# `python -m farna.core.saq_worker` from THIS image, so without the extra
# every reconcile tick fails with "No module named 'aiodocker'" and the
# advisory runner_workspace_reconcile check on /healthz/ready is permanently
# degraded (matches backend/Dockerfile.fly, which already passes the extra).
#
# --no-build (docker:S8541): never execute sdist setup scripts during
# installation. ibm-cos-sdk (a langchain-ibm dependency) publishes sdist-only,
# so `--no-build` alone hard-fails; the three hash-pinned ibm-cos-sdk
# distributions are re-allowed individually with --no-binary-package. Every
# other dependency must install from a pre-built wheel. NOSONAR comments are
# not supported in Dockerfiles, hence the explicit flags.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra docker --no-install-project --no-build \
    --no-binary-package ibm-cos-sdk \
    --no-binary-package ibm-cos-sdk-core \
    --no-binary-package ibm-cos-sdk-s3transfer

COPY alembic.ini entrypoint.sh ./
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --extra docker --no-build \
    --no-binary-package ibm-cos-sdk \
    --no-binary-package ibm-cos-sdk-core \
    --no-binary-package ibm-cos-sdk-s3transfer \
    --no-binary-package farna-control && \
    uv pip install --only-binary :all: psycopg2-binary==2.9.12 && \
    chmod +x entrypoint.sh

RUN useradd --create-home --uid 10001 appuser && \
    chown -R appuser:appuser /app && \
    # FAR-2911: the evidence signing key lives here. Compose mounts a named
    # volume and Helm mounts a PVC at this path; Docker seeds a fresh named
    # volume from this directory, so creating it here (owned by the runtime
    # user) is what makes the mounted volume writable on first boot. The
    # entrypoint mints into it and exports FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE.
    mkdir -p /var/lib/farna/evidence && \
    chown -R appuser:appuser /var/lib/farna
# FAR-2911: the read-only `evidence public-key` command discovers the minted key
# here in a `docker compose exec` shell. This does NOT drive the mint (that stays
# FARNA_CONTROL_EVIDENCE_KEY_DIR in the entrypoints).
ENV FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR=/var/lib/farna/evidence
USER appuser

CMD ["./entrypoint.sh"]
