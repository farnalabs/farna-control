# syntax=docker/dockerfile:1

# The published build context is the repository root so the runner wrapper is
# shipped from the product source tree, not downloaded at runtime.
#
# ghcr.io/farnalabs/farna-control/runner-opencode — the Bundled Runner first-party image (FAR-590, D4).
#
# Contains everything a Farna Control sandbox_agent node needs to execute opencode
# (or script-mode commands) inside a hardened workspace container:
#   - git + common CLIs a script mode run may need
#   - opencode (version pinned via the OPENCODE_VERSION build arg; advancing that
#     pin is a pending GA item — see "Pin-advance process" below)
#   - the Langfuse OpenCode observability plugin, preinstalled at build time
#     under /opt/farna-opencode-plugins (version pinned via the
#     LANGFUSE_OPENCODE_PLUGIN_VERSION build arg) so the opt-in agent trace
#     plugin resolves locally without npm egress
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
ARG BASE_IMAGE=debian@sha256:db311a288aef4e4e0a3c2c1de9a948150774c7a16ac449fc117c899faff8902c

FROM ${BASE_IMAGE}

ARG OPENCODE_VERSION=1.18.29
ARG NODE_VERSION=22.22.0
ARG OPENCODE_ARCH=x64
ARG BOOTSTRAPPER_VERSION=0.5.1
# Remote-source mode (FAR-3514) landed after the npm-published 0.5.1 tarball,
# so pin the exact source archive commit plus its SHA-256 and build it at image
# build time (no runtime npm / no floating latest).
ARG BOOTSTRAPPER_TARBALL=https://github.com/farnalabs/farna-bootstrapper/archive/e519f304e8d360e6b9663fbf0cfc105a591e168a.tar.gz
ARG BOOTSTRAPPER_TARBALL_SHA256=817f68b386844b2c1de6d9d3c89d0e69a15aae47d820bb81cfbcaaad1ca1a324
ARG NODE_TARBALL_SHA256_X64=9aa8e9d2298ab68c600bd6fb86a6c13bce11a4eca1ba9b39d79fa021755d7c37
ARG NODE_TARBALL_SHA256_ARM64=1bf1eb9ee63ffc4e5d324c0b9b62cf4a289f44332dfef9607cea1a0d9596ba6f
# The opt-in Langfuse OpenCode observability plugin is preinstalled at build
# time (FAR-3807) so a sandbox with a restricted egress allowlist does not need
# npm access at runtime. The installed package version is verified below.
ARG LANGFUSE_OPENCODE_PLUGIN_VERSION=0.7.0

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
    openssl \
    procps \
    python3 \
    tini \
    unzip \
    vim-tiny \
    wget \
    xz-utils \
    && rm -rf /var/lib/apt/lists/*


# opencode needs Node (the vendored runtime is a JS CLI). Install the exact
# pinned official Node tarball into /usr/local and verify its SHA-256 against
# the version-pinned digest before extraction (a changed or compromised tarball
# from the same URL must fail closed). Then install the pinned opencode binary
# and the pinned remote-source-capable farna-bootstrapper, both with integrity
# pinning and no runtime npm install. The pinned Langfuse OpenCode
# observability plugin is preinstalled into /opt/farna-opencode-plugins with
# its installed package version verified at build time. npm lifecycle scripts
# stay disabled; the pinned opencode package's exact postinstall is invoked
# explicitly so only the verified native-binary installer can execute.
RUN set -eu; \
    case "${OPENCODE_ARCH}" in \
      x64) NODE_TARBALL_SHA256="${NODE_TARBALL_SHA256_X64}" ;; \
      arm64) NODE_TARBALL_SHA256="${NODE_TARBALL_SHA256_ARM64}" ;; \
      *) echo "unsupported OPENCODE_ARCH ${OPENCODE_ARCH}" >&2; exit 1 ;; \
    esac; \
    curl --proto '=https' --tlsv1.2 -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${OPENCODE_ARCH}.tar.xz" -o /tmp/node.tar.xz; \
    echo "${NODE_TARBALL_SHA256}  /tmp/node.tar.xz" | sha256sum -c -; \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1; \
    rm /tmp/node.tar.xz; \
    node --version | grep -Fx "v${NODE_VERSION}"; \
    npm install -g --ignore-scripts "opencode-ai@${OPENCODE_VERSION}"; \
    OPENCODE_PACKAGE_DIR="$(npm root -g)/opencode-ai"; \
    test -f "$OPENCODE_PACKAGE_DIR/postinstall.mjs"; \
    node "$OPENCODE_PACKAGE_DIR/postinstall.mjs"; \
    mkdir -p /opt/farna-bootstrapper; \
    curl --proto '=https' --tlsv1.2 -fsSL "$BOOTSTRAPPER_TARBALL" -o /tmp/farna-bootstrapper.tgz; \
    echo "${BOOTSTRAPPER_TARBALL_SHA256}  /tmp/farna-bootstrapper.tgz" | sha256sum -c -; \
    tar -xzf /tmp/farna-bootstrapper.tgz -C /opt/farna-bootstrapper --strip-components=1; \
    rm /tmp/farna-bootstrapper.tgz; \
    cd /opt/farna-bootstrapper; \
    npm ci --ignore-scripts; \
    npm run build; \
    npm prune --omit=dev --ignore-scripts; \
    mkdir -p /opt/farna-opencode-plugins; \
    npm install --prefix /opt/farna-opencode-plugins --ignore-scripts --no-audit --no-fund --no-save "@langfuse/opencode-observability-plugin@${LANGFUSE_OPENCODE_PLUGIN_VERSION}"; \
    chmod -R a+rX /opt/farna-opencode-plugins; \
    test -f /opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js; \
    test "$(node -p 'require("/opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/package.json").version')" = "${LANGFUSE_OPENCODE_PLUGIN_VERSION}"; \
    npm cache clean --force; \
    test "$(node -p 'require("/opt/farna-bootstrapper/package.json").version')" = "${BOOTSTRAPPER_VERSION}"; \
    chmod 0755 /opt/farna-bootstrapper/dist/cli/main.js; \
    ln -s /opt/farna-bootstrapper/dist/cli/main.js /usr/local/bin/farna-bootstrapper; \
    node --version | grep -Fx "v${NODE_VERSION}"; \
    farna-bootstrapper --version >/dev/null; \
    groupadd -g 1001 runner && useradd -m -u 1001 -g runner -s /bin/bash runner


# Non-root user (ADR 029 workspace hardening): uid 1001, writable session dirs
# are handed to the container as tmpfs mounts on workdir/$HOME (the provider
# mounts tmpfs at provision), so the image itself stays immutable.
COPY backend/src/farna/core/bundled_runner/runner_wrapper.py /usr/local/bin/farna-runner-wrapper
RUN chmod 0755 /usr/local/bin/farna-runner-wrapper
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
