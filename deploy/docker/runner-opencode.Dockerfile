# syntax=docker/dockerfile:1
#
# ghcr.io/farnalabs/farna-control/runner-opencode — the Bundled Runner first-party image (FAR-590, D4).
#
# Contains everything a Farna Control sandbox_agent node needs to execute opencode
# (or script-mode commands) inside a hardened workspace container:
#   - git + common CLIs a script mode run may need
#   - opencode (version pinned via the OPENCODE_VERSION build arg; advancing that
#     pin is a pending GA item — see "Pin-advance process" below)
#
# Pin-advance process (ADR 029 / plan D4):
#   1. TODAY the release job (release-unified.yml, cut/recut) builds this
#      Dockerfile at its pinned OPENCODE_VERSION / BASE_IMAGE, smoke-checks the
#      published image (`docker run --entrypoint opencode ... --version`) and
#      resolves its manifest digest. It does NOT bump OPENCODE_VERSION, and it
#      does NOT scan the image (no trivy/grype, no container-structure-test).
#      publish-images.yml does not build this image at all.
#   2. PENDING GA: the release job will advance OPENCODE_VERSION to the current
#      opencode minor on each release, and scan the built image (trivy/grype
#      failing on high/critical) and run container-structure-test before it is
#      published.
#   3. The release job resolves the pushed image's manifest digest and bakes it
#      into BUNDLED_RUNNER_IMAGE_REF
#      (backend/src/farna/db/bundled_runner_template.py) IN THE CI CHECKOUT,
#      then gates it with scripts/check_released_runner_image_ref.py. The
#      rewritten value is never committed: the committed default on main is the
#      all-zero placeholder digest.
#   4. Support window: the image supports the CURRENT opencode minor and
#      N-1. A pin advance that moves past N-1 is a release-note item.
#   5. Rows still pointing at the first-party runner repository at any digest
#      are template-owned: a later release surfaces as drift and an apply
#      advances them. An operator image in another repository is never touched.

# FROM digest-pinned base (FAR-590 D4 blocking criterion). debian:12-slim keeps
# the image small while glibc keeps opencode + python wheels happy. No workflow
# advances this digest today: bump it by hand when the base image is re-scanned
# (the automated re-scan/advance is part of the pending GA item above).
# Pin by DIGEST ONLY (no :tag) so the base image reference is unambiguous and
# cannot silently drift to a different tag.
ARG BASE_IMAGE=debian@sha256:3cda3ca472ce45507a5109c6a3907093e24d9ae67d55954c9a07a45665dafba2

FROM ${BASE_IMAGE}

ARG OPENCODE_VERSION=1.18.29
ARG NODE_MAJOR=22
ARG OPENCODE_ARCH=x64

ENV DEBIAN_FRONTEND=noninteractive \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    EDITOR=/bin/vi

# Common CLIs: git (runner identity separation), curl/wget for probes,
# unzip/xz for installs, tini for signal-correct PID 1, vi for interactive
# debugging, procps for ps-based diagnostics in script mode.
# ca-certificates before anything that talks TLS.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    gnupg2 \
    jq \
    openssh-client \
    procps \
    tini \
    unzip \
    vim-tiny \
    wget \
    xz-utils \
    && rm -rf /var/lib/apt/lists/*

# opencode needs Node (the vendored runtime is a JS CLI). Install Node LTS from
# NodeSource, then the pinned opencode binary via npm. The NodeSource setup
# script is a downloaded artifact and MUST NOT be executed (SonarCloud S5038:
# executing downloaded artifacts without verification). Instead the official
# NodeSource signing key + apt source are added directly, so no downloaded
# script ever runs inside the build. npm lifecycle scripts stay disabled; the
# pinned package's exact postinstall is invoked explicitly below so only the
# verified native-binary installer can execute.
RUN curl --proto '=https' --tlsv1.2 -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
        | gpg --dearmor -o /usr/share/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_${NODE_MAJOR}.x nodistro main" \
        > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g --ignore-scripts "opencode-ai@${OPENCODE_VERSION}" \
    && OPENCODE_PACKAGE_DIR="$(npm root -g)/opencode-ai" \
    && test -f "$OPENCODE_PACKAGE_DIR/postinstall.mjs" \
    && node "$OPENCODE_PACKAGE_DIR/postinstall.mjs" \
    && groupadd -g 1001 runner && useradd -m -u 1001 -g runner -s /bin/bash runner

# Non-root user (ADR 029 workspace hardening): uid 1001, writable session dirs
# are handed to the container as tmpfs mounts on workdir/$HOME (the provider
# mounts tmpfs at provision), so the image itself stays immutable.
USER runner
WORKDIR /home/user
ENV HOME=/home/user \
    PATH=/usr/local/bin:/usr/bin:/bin

# The workspace keep-alive command is `sleep infinity` (the provider keeps the
# container alive for exec sessions). tini stays in ENTRYPOINT as PID 1 so
# signal handling is correct, while the keep-alive lives in CMD: Docker
# concatenates ENTRYPOINT with any runtime-provided Cmd, and the provider
# creates containers with `Cmd: ["sleep", "infinity"]`. Putting the keep-alive
# in both would run `tini -- sleep infinity sleep infinity` (FAR-1770), which
# exits 1. A bare `docker run <image>` still stays alive via this CMD.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sleep", "infinity"]

LABEL org.opencontainers.image.base.name="debian:12-slim" \
    org.opencontainers.image.description="Farna Control Bundled Runner workspace image (opencode)" \
    org.opencontainers.image.licenses="BUSL-1.1" \
    modulo.runner.minor-support="current+n-1"
