#!/usr/bin/env python3
"""Package the self-hosted production compose stack into a release asset bundle (FAR-2345).

Bundles:
- docker-compose.prod.yml (with hard-pinned immutable tag ghcr.io/farnalabs/farna-control:<TAG>)
- docker-compose.yml (identical copy for direct `docker compose up -d`)
- runner-all-in-one.yml (opt-in Bundled Runner executor overlay for the all-in-one stack)
- .env.example (working evaluation environment configuration)
- quickstart.md (getting started instructions)
- init-env.sh (generates the required secrets)
- compose-restore.sh (verified snapshot restore; leaves the stack stopped)
- compose-rollback.sh (starts the previous release, overriding the pinned image)
- SHA256SUMS (checksums over the packaged files)

Produces:
- farna-control-<VERSION>-compose.tar.gz
"""

from __future__ import annotations

import argparse
import hashlib
import io
import re
import sys
import tarfile
from pathlib import Path

import yaml

_GIT_SHA_PATTERN = re.compile(r"^[\da-fA-F]{7,40}$", re.ASCII)
_SEMVER_PATTERN = re.compile(r"^v?\d+\.\d+\.\d+(-[a-zA-Z\d.]+)?$", re.ASCII)
_COMPOSE_FILENAME = "docker-compose.prod.yml"
_COMPOSE_RESTORE_FILENAME = "compose-restore.sh"
_COMPOSE_ROLLBACK_FILENAME = "compose-rollback.sh"
_BUNDLED_OVERLAY_FILENAME = "runner-all-in-one.yml"
_FARNA_CONTROL_SERVICE = "farna-control"
_MEDIATED_NETWORK = "farna-runner-mediated"
_EGRESS_CONTROL_NETWORK = "farna-egress-control"


def validate_release_tag(tag: str) -> str:
    """Validate that the container image tag is immutable, non-empty, and not a git SHA.

    Raises ValueError if invalid.
    """
    clean_tag = tag.strip()
    if not clean_tag:
        raise ValueError("Release tag cannot be empty")
    if clean_tag.lower() in {"latest", ":latest"}:
        raise ValueError("Release tag cannot be mutable ':latest'")
    if _GIT_SHA_PATTERN.match(clean_tag):
        raise ValueError(f"Release tag cannot be a git SHA: '{clean_tag}'")
    return clean_tag


def transform_compose_content(content: str, tag: str) -> str:
    """Transform docker-compose.prod.yml for a standalone evaluator release bundle.

    1. Hard-pins `image: ghcr.io/farnalabs/farna-control:<TAG>` on the farna-control service.
    2. Removes the repo-internal watchdog service (which requires local source build ../watchdog).
    3. Validates the resulting YAML structure.
    """
    valid_tag = validate_release_tag(tag)

    # 1. Hard-pin image tag on the farna-control service
    image_pattern = re.compile(
        r"(^\s*image:\s*ghcr\.io/farnalabs/farna-control:)[^\r\n]+",
        re.MULTILINE,
    )
    if not image_pattern.search(content):
        raise ValueError("Could not find 'image: ghcr.io/farnalabs/farna-control:...' in compose content")

    transformed = image_pattern.sub(rf"\1{valid_tag}", content, count=1)

    # 2. Remove the repo-internal watchdog service block if present.
    #
    # Text surgery, not a YAML round-trip: this file carries the reasoning for
    # every setting in its comments, and re-dumping the parsed document would
    # throw all of it away - the comments are most of the value for an operator
    # reading the bundle. The block runs from its explanatory comment to the
    # next top-level key (a line starting in column 0). The result is
    # re-parsed and asserted below, so a mis-cut fails loudly instead of
    # shipping a subtly broken compose file.
    watchdog_comments = re.compile(r"(?m)(?:^[ \t]*#[^\n]*\n)+(?=^[ \t]*watchdog:)")
    watchdog_service = re.compile(r"(?m)^[ \t]*watchdog:\n(?:^[ \t]+.*(?:\n|$)|^\n)*")
    transformed = watchdog_comments.sub("", transformed, count=1)
    transformed = watchdog_service.sub("", transformed, count=1)

    # 3. Validate parsed YAML
    data = yaml.safe_load(transformed)
    if not isinstance(data, dict):
        raise ValueError("Transformed compose content did not parse as a YAML mapping")

    services = data.get("services", {})
    if "postgres" not in services:
        raise ValueError("Transformed compose is missing 'postgres' service")
    if "redis" not in services:
        raise ValueError("Transformed compose is missing 'redis' service")
    if _FARNA_CONTROL_SERVICE not in services:
        raise ValueError("Transformed compose is missing 'farna-control' service")

    app_image = services[_FARNA_CONTROL_SERVICE].get("image", "")
    expected_image = f"ghcr.io/farnalabs/farna-control:{valid_tag}"
    if app_image != expected_image:
        raise ValueError(f"Expected application image '{expected_image}', got '{app_image}'")

    if "watchdog" in services:
        raise ValueError("Watchdog service was not removed from standalone release compose")

    volumes = data.get("volumes", {})
    if "postgres_data" not in volumes or "redis_data" not in volumes:
        raise ValueError("Transformed compose is missing required volumes")

    return transformed


def transform_runner_overlay_content(content: str, tag: str) -> str:
    """Hard-pin every Farna Control image in the all-in-one overlay to *tag*.

    The overlay's ``egress-mediator`` runs the same release image as the
    application; leaving ``${TAG}`` in the shipped overlay would let a mutable
    value from the operator's environment select a different image.
    """
    valid_tag = validate_release_tag(tag)
    image_pattern = re.compile(
        r"(^\s*image:\s*ghcr\.io/farnalabs/farna-control:)[^\r\n]+",
        re.MULTILINE,
    )
    if not image_pattern.search(content):
        raise ValueError("Could not find a 'ghcr.io/farnalabs/farna-control:...' image in the runner overlay")
    return image_pattern.sub(rf"\1{valid_tag}", content)


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _require_mediator_image(image: object) -> None:
    _require(isinstance(image, str) and image.startswith("ghcr.io/farnalabs/farna-control:") and "${" not in image, "Bundled Runner overlay must hard-pin the egress-mediator image")


def _require_mediator_network_contract(mediator: dict[str, object], app_service: dict[str, object]) -> None:
    mediator_nets = mediator.get("networks") or []
    _require(_EGRESS_CONTROL_NETWORK in mediator_nets and _MEDIATED_NETWORK in mediator_nets and "default" not in mediator_nets, "Bundled Runner overlay must attach the egress mediator only to farna-egress-control and farna-runner-mediated")
    _require(_EGRESS_CONTROL_NETWORK in (app_service.get("networks") or []), "Bundled Runner overlay must attach farna-control to farna-egress-control")


def validate_runner_overlay(content: str) -> str:
    """Re-parse the Bundled Runner overlay and assert its packaged contract.

    The overlay carries the reasoning for the executor posture, so packaging
    rewrites only the hard-pinned image tag. A bundle whose overlay drifted -
    a published proxy port, a missing app endpoint, an unpinned network name,
    a missing internal mediated network or mediator - would still extract
    cleanly, so fail the package build instead.
    """
    data = yaml.safe_load(content)
    _require(isinstance(data, dict), "Bundled Runner overlay did not parse as a YAML mapping")

    services = data.get("services", {})
    _require("docker-socket-proxy" in services, "Bundled Runner overlay is missing the 'docker-socket-proxy' service")
    _require(_FARNA_CONTROL_SERVICE in services, "Bundled Runner overlay does not target the packaged 'farna-control' service")
    _require("egress-mediator" in services, "Bundled Runner overlay is missing the 'egress-mediator' service")

    proxy = services["docker-socket-proxy"]
    _require(not proxy.get("ports"), "Bundled Runner overlay publishes a proxy port; the filtered endpoint must stay private")
    proxy_env = proxy.get("environment") or {}
    _require(proxy_env.get("LOG_LEVEL") == "info", "Bundled Runner overlay must keep the filtered proxy at LOG_LEVEL=info")

    app_env = services[_FARNA_CONTROL_SERVICE].get("environment") or {}
    expected_endpoint = "tcp://docker-socket-proxy:2375"
    _require(app_env.get("FARNA_CONTROL_DOCKER_HOST") == expected_endpoint, f"Bundled Runner overlay must set FARNA_CONTROL_DOCKER_HOST={expected_endpoint} on 'farna-control'")
    expected_broker = "http://farna-control:80"
    _require(app_env.get("FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER") == expected_broker, f"Bundled Runner overlay must set FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER={expected_broker} on 'farna-control'")
    _require("FARNA_CONTROL_EGRESS_BROKER_URL" not in app_env, "Bundled Runner overlay must not set the provider-global FARNA_CONTROL_EGRESS_BROKER_URL on 'farna-control'")

    mediator = services["egress-mediator"]
    _require_mediator_image(mediator.get("image"))
    _require(not mediator.get("ports"), "Bundled Runner overlay must not publish the egress mediator port")
    _require(mediator.get("restart") == "unless-stopped", "Bundled Runner overlay must restart the egress mediator unless stopped")
    expected_mediator_argv = ["python", "-m", "farna.core.egress_mediator_entrypoint"]
    _require(mediator.get("entrypoint") == expected_mediator_argv and not mediator.get("command"), "Bundled Runner overlay must override the egress-mediator entrypoint to derive its token key before running the mediator")
    mediator_env = mediator.get("environment") or {}
    _require("FERNET_KEY" in mediator_env and bool(mediator_env.get("FERNET_KEY")), "Bundled Runner overlay must pass the master key only to the mediator entrypoint wrapper for derivation")
    _require(mediator_env.get("FARNA_CONTROL_EGRESS_BROKER_URL") == expected_broker, f"Bundled Runner overlay must set FARNA_CONTROL_EGRESS_BROKER_URL={expected_broker} on 'egress-mediator'")
    _require_mediator_network_contract(mediator, services[_FARNA_CONTROL_SERVICE])

    networks = data.get("networks") or {}
    pinned = [key for key, value in networks.items() if isinstance(value, dict) and value.get("name") == key]
    _require(set(pinned) == {"modulo-runner-workspace", _MEDIATED_NETWORK}, "Bundled Runner overlay must declare both the workspace and mediated networks with explicit 'name:' pins")
    mediated_network = networks.get(_MEDIATED_NETWORK) or {}
    _require(mediated_network.get("internal") is True and mediated_network.get("name") == _MEDIATED_NETWORK, "Bundled Runner overlay must declare farna-runner-mediated as an internal name-pinned network")

    referenced_networks = {name for service in services.values() for name in (service.get("networks") or [])}
    missing_networks = [name for name in ("modulo-runner-workspace", _MEDIATED_NETWORK) if name not in referenced_networks]
    _require(not missing_networks, f"Bundled Runner overlay declares pinned network(s) no service references (compose will not create them): {missing_networks}")

    return content


def generate_quickstart_md(version: str, tag: str) -> str:
    """Generate quickstart instructions for the compose release bundle."""
    return f"""# Farna Control Self-Hosted Production Quickstart (v{version})

This package contains everything required to run the Farna Control all-in-one
production stack on your own infrastructure with Docker Compose.

**Image pinned:** `ghcr.io/farnalabs/farna-control:{tag}`

## Prerequisites

- [Docker](https://docs.docker.com/get-docker/) 24.0+
- [Docker Compose](https://docs.docker.com/compose/) v2.20+

## Quick Start (3 steps)

1. **Generate the environment file.** `init-env.sh` copies `.env.example` to
   `.env` and fills every REQUIRED secret with a freshly generated value:
   ```bash
   ./init-env.sh
   ```

   The default first-run flow creates the first administrator in the browser
   (step 3). The shipped compose enables that screen with
   `FARNA_CONTROL_FIRST_RUN_SETUP=1`, and it only accepts a browser on the local
   machine or a private (RFC1918) address. For a **public or automated install**,
   or a private host served behind a TLS reverse proxy (the setup route refuses
   an https Origin by design), where the browser screen is unreachable, use the
   env-seed fallback instead: uncomment and set this line in the `.env` that
   `init-env.sh` wrote **before** starting the stack:
   ```
   FARNA_CONTROL_USERS=admin:<strong password>
   ```
   The first human account on the instance - whether created in the browser in
   step 3 or seeded here - becomes the organisation admin role AND the instance
   system admin, whatever its email address. A later account keeps the legacy
   rule (admin role for the literal `admin` address and the seeder's built-in
   first-party admin address, otherwise runner). The plaintext password is
   bcrypt-hashed at seed time. Confirm the env-seed login:
   `POST /api/v1/auth/login` must answer `200`; a `401` means no account exists
   or the password is wrong:
   ```bash
   curl -s -i -X POST http://localhost/api/v1/auth/login \\
     -H 'Content-Type: application/json' \\
     -d '{{"email":"admin","password":"<strong password>"}}'
   ```

2. **Start the stack:**
   ```bash
   docker compose up -d
   ```
   *(equivalently: `docker compose -f docker-compose.prod.yml up -d`)*

3. **Open the UI and create the first administrator.** Wait for readiness, then
   open the UI:
   ```bash
   curl -f http://localhost:80/healthz/ready
   ```
   Once that returns `200`, open [http://localhost](http://localhost). On a fresh
   install with no account yet, the UI routes to the first-run setup screen -
   create the first administrator there. (If you used the `FARNA_CONTROL_USERS`
   fallback in step 1, the account already exists, the setup screen does not
   appear, and you sign in with that account instead.)

> **Do not reuse these secrets for a real deployment without review.**
> `init-env.sh` generates unique random values on the machine that runs it, but
> a production stack should keep them in your own secret store and rotate them
> on the schedule your policy requires.

## Shipped Services

- **farna-control** - all-in-one application: FastAPI backend, Vue 3 SPA served by
  nginx, two `runs` SAQ workers (two independent consumers of the `runs` queue)
  and the system SAQ worker that fires cron and polling triggers
- **postgres** - PostgreSQL 16, persisted in the `postgres_data` volume
- **redis** - Redis 8, persisted in the `redis_data` volume

`runner-all-in-one.yml` is an opt-in compose overlay, not a service. Leave it
unused for the stack above, or apply it to enable the Bundled Runner executor
(next section).

## Optional: enable the Bundled Runner executor

To run `sandbox_agent` nodes on THIS host's Docker engine, enable the Bundled
Runner executor with the shipped overlay:

```bash
docker compose -f docker-compose.prod.yml -f runner-all-in-one.yml up -d
```

The overlay adds a filtered, digest-pinned Docker socket proxy (no published
ports; the engine socket is mounted read-only) and points the all-in-one
`farna-control` container - the API and all three SAQ workers (two `runs`
workers + the system worker) - at it. It also starts the egress mediator on
the same release image and creates the internal `farna-runner-mediated`
network, so mediated jobs reach the outside only through the mediator. The
dedicated `modulo-runner-workspace` bridge is declared under a fixed
engine-side name for explicitly unmediated jobs; neither job network joins the
stack's default network. The mediator is reachable only on the compose network
(no published port).

It is off by default: without `-f runner-all-in-one.yml` the stack behaves
exactly as before. Once enabled, repeat BOTH `-f` flags on every compose
command you run against this directory (logs, ps, pull, up, down). To turn the
executor back off, start the base file alone again:

```bash
docker compose -f docker-compose.prod.yml up -d
```

**Pull requests on this tier.** The shipped runner image has no `gh` command, so
the one-PR-per-run `gh` guard does not take effect here and `gh pr create` fails
with "not found". A pipeline on this tier opens a pull request either by calling
the GitHub REST API from the agent (`curl` with the run-scoped `GITHUB_TOKEN`,
which is scoped to github.com), or - preferably - by pushing its branch and
letting a separate connector or API step open the PR. The post-run check that
flags a run reporting more than one pull request still applies.

## Operations

- Follow logs: `docker compose logs -f farna-control`
- Show status: `docker compose ps`
- Stop: `docker compose down`
- Stop and delete all data: `docker compose down -v`

## Upgrades and recovery

This bundle's `docker-compose.prod.yml` pins the image to *this* release, so
`docker compose up -d` always starts the version in this directory's bundle.
`TAG` is not a way to upgrade: it selects no image, and only labels
`FARNA_CONTROL_VERSION`, the name of the snapshot directory.

To upgrade, download the next release's bundle and extract it over this
directory (it ships `.env.example`, never your `.env`, so your secrets are
kept), then start it from there:

```bash
docker compose up -d
```

If you enabled the Bundled Runner executor, start the upgrade with both files
instead:

```bash
docker compose -f docker-compose.prod.yml -f runner-all-in-one.yml up -d
```

The farna-control container is recreated on the new release's image and its
pending migrations run at start. BEFORE they run, and only when a migration is
pending, the container takes a verified `pg_dump` snapshot of the database into
the `snapshot_data` volume (mounted at
`/backups`) and prints its path. Retention keeps the two newest verified
snapshots, the snapshot the upgrade just wrote, and the newest snapshot that
records the database's current schema revision (the recovery point). A snapshot
from an older schema is pruned once it is neither of the two newest nor that
current-schema recovery point.

If the new release fails after migrating, restore the snapshot and then start
the previous release:

```bash
./compose-restore.sh --confirm /backups/<snapshot-printed-by-the-upgrade>
./compose-rollback.sh <previous-version>
```

`compose-rollback.sh` starts the previous release through a one-off compose
override for the version you name, leaving this bundle's pinned
`docker-compose.prod.yml` and its checksum untouched.

If you enabled the executor, the rollback helper starts the previous
application image from the base compose file only - it does not carry the
overlay, so the executor is off on the rolled-back release. To keep it on, use
the same one-off image override the helper writes, together with both compose
files:

```bash
previous=v0.3.0
override="$(mktemp).yml"
printf 'services:\\n  farna-control:\\n    image: ghcr.io/farnalabs/farna-control:%s\\n  egress-mediator:\\n    image: ghcr.io/farnalabs/farna-control:%s\\n' "$previous" "$previous" > "$override"
docker compose -f docker-compose.prod.yml -f runner-all-in-one.yml -f "$override" up -d
```

`compose-restore.sh` requires the explicit `--confirm` argument. It then
verifies the snapshot's manifest and checksums in a one-off container, refuses
a corrupt, missing or foreign dump and a target database that is not the one
the snapshot came from, restores the database, and leaves everything stopped
so you choose when to start. It never restarts the stack for you, and it
prints the start command even when the restore fails.

A snapshot on the same host as the database is not a backup:
`docker compose down -v` deletes both. Copy snapshots off the host, and use
`farna-control backup` (or `scripts/backup.py`) for off-host retention.

## Integrity Verification

Every shipped file is listed in `SHA256SUMS`:
```bash
sha256sum --check SHA256SUMS
```
"""


#: Generated into every bundle. Deliberately carries no secret of its own: it
#: derives all five REQUIRED values on the machine that runs it, so a published
#: release asset never ships a shared signing key or database password.
_INIT_ENV_SH = r"""#!/bin/sh
# Generate .env for the Farna Control production stack.
#
# Fills the five REQUIRED values the compose refuses to start without:
#   FARNA_CONTROL_DB_PASSWORD, SECRET_KEY, FERNET_KEY, SAQ_AUTH_USERNAME, SAQ_AUTH_PASSWORD
#
# Usage:
#   ./init-env.sh          create .env (refuses to overwrite an existing one)
#   ./init-env.sh --force  recreate .env from scratch
#
# No dependency beyond a POSIX shell: openssl is used when present, otherwise
# /dev/urandom. Note: `set -e` only - these generators normally exit non-zero
# with SIGPIPE once `head` has the bytes it wants, and `pipefail` would turn
# that into a spurious failure.
set -eu

if [ "${1:-}" != "--force" ] && [ -f .env ]; then
  echo "init-env: .env already exists; refusing to overwrite it (use --force to recreate)." >&2
  exit 1
fi

if [ ! -f .env.example ]; then
  echo "init-env: .env.example is missing - run this from the extracted bundle directory." >&2
  exit 1
fi

gen_b64() {
  # $1 = number of random bytes; prints standard base64 (no trailing newline).
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 "$1" | tr -d '\n'
  else
    head -c "$1" /dev/urandom | base64 | tr -d '\n'
  fi
}

gen_hex() {
  # $1 = number of hex characters; URL-safe so it can be embedded in a DB URL.
  tr -dc 'a-f0-9' < /dev/urandom | head -c "$1"
}

# FARNA_CONTROL_DB_PASSWORD is embedded in DATABASE_URL, so it must survive a URL
# unescaped: hex only.
DB_PASSWORD="$(gen_hex 48)"
# SECRET_KEY needs >= 32 bytes; 48 bytes of base64 satisfies Settings' length
# check without colliding with its blocked-placeholder list.
SECRET_KEY="$(gen_b64 48)"
# FERNET_KEY must decode to exactly 32 bytes (cryptography rejects anything
# else on first credential use). `openssl rand -base64 32` emits exactly that.
FERNET_KEY="$(gen_b64 32)"
SAQ_AUTH_PASSWORD="$(gen_b64 24)"

cp .env.example .env

# `|` delimiter: base64 can contain `/` and `+` but never `|`.
sed -i.bak \
  -e "s|^FARNA_CONTROL_DB_PASSWORD=.*|FARNA_CONTROL_DB_PASSWORD=${DB_PASSWORD}|" \
  -e "s|^SECRET_KEY=.*|SECRET_KEY=${SECRET_KEY}|" \
  -e "s|^FERNET_KEY=.*|FERNET_KEY=${FERNET_KEY}|" \
  -e "s|^SAQ_AUTH_USERNAME=.*|SAQ_AUTH_USERNAME=admin|" \
  -e "s|^SAQ_AUTH_PASSWORD=.*|SAQ_AUTH_PASSWORD=${SAQ_AUTH_PASSWORD}|" \
  .env
rm -f .env.bak

missing=""
for name in FARNA_CONTROL_DB_PASSWORD SECRET_KEY FERNET_KEY SAQ_AUTH_USERNAME SAQ_AUTH_PASSWORD; do
  if ! grep -q "^${name}=..*" .env; then
    missing="${missing} ${name}"
  fi
done
if [ -n "$missing" ]; then
  echo "init-env: failed to populate REQUIRED variable(s):${missing}" >&2
  exit 1
fi

chmod 0600 .env
echo "init-env: wrote .env with freshly generated secrets (mode 0600)."
echo "Next: docker compose up -d"
"""


def _find_repo_root() -> Path:
    """Locate repository root by walking up from this script."""
    current = Path(__file__).resolve().parent
    while current != current.parent:
        if (current / "deploy" / "compose" / _COMPOSE_FILENAME).is_file():
            return current
        current = current.parent
    return Path.cwd()


def _require_repo_file(path: Path, *, kind: str) -> Path:
    """Return `path` if it is an existing file, else raise FileNotFoundError."""
    if not path.is_file():
        raise FileNotFoundError(f"{kind} not found: {path}")
    return path


def build_compose_release(
    *,
    version: str,
    tag: str | None = None,
    output_dir: Path | str = ".",
    compose_file: Path | str | None = None,
    env_file: Path | str | None = None,
) -> Path:
    """Assemble and package the compose release bundle into a tar.gz archive.

    Returns the path to the created tar.gz file.
    """
    clean_version = version.strip().lstrip("v")
    if not clean_version:
        raise ValueError("Version cannot be empty")
    if not _SEMVER_PATTERN.match(clean_version):
        raise ValueError(f"Version must be semver X.Y.Z; got '{clean_version}'")

    effective_tag = tag.strip() if tag else f"v{clean_version}"
    valid_tag = validate_release_tag(effective_tag)

    repo_root = _find_repo_root()

    # Locate source compose file
    src_compose = Path(compose_file) if compose_file else repo_root / "deploy" / "compose" / _COMPOSE_FILENAME
    if not src_compose.is_file():
        raise FileNotFoundError(f"Source compose file not found: {src_compose}")

    # Locate source env file
    if env_file:
        src_env = Path(env_file)
    else:
        candidate_env = repo_root / "deploy" / "compose" / ".env.example"
        src_env = candidate_env if candidate_env.is_file() else repo_root / "deploy" / "compose" / ".env.prod.example"

    if not src_env.is_file():
        raise FileNotFoundError(f"Source env example file not found: {src_env}")

    # Read and transform compose file
    compose_raw = src_compose.read_text(encoding="utf-8")
    compose_transformed = transform_compose_content(compose_raw, valid_tag)

    # Read env file and canonicalise the database password key. Older source
    # examples used FARNA_CONTROL_DB_PASSWORD; the shipped compose contract uses the
    # FARNA_CONTROL_* namespace, while the application still accepts the old
    # spelling as a fallback.
    env_content = src_env.read_text(encoding="utf-8")
    env_content = re.sub(
        r"(?m)^FARNA_CONTROL_DB_PASSWORD=",
        "FARNA_CONTROL_DB_PASSWORD=",
        env_content,
    )

    # Generate quickstart instructions
    quickstart_content = generate_quickstart_md(clean_version, valid_tag)

    # FAR-2667: the documented recovery command ships WITH the artifact, so a
    # failed upgrade never depends on the operator reconstructing a
    # `docker compose run` invocation from documentation.
    restore_helper = _require_repo_file(
        repo_root / "scripts" / _COMPOSE_RESTORE_FILENAME,
        kind="Compose restore helper",
    )

    # FAR-2667: and the way BACK to the previous image ships too. The packaged
    # compose pins a literal image tag, so `TAG=` cannot move it; the helper is
    # the only instruction that actually starts the previous release.
    rollback_helper = _require_repo_file(
        repo_root / "scripts" / _COMPOSE_ROLLBACK_FILENAME,
        kind="Compose rollback helper",
    )

    # FAR-2854: the executor overlay ships with the package. The release bundle's
    # all-in-one stack has no executor wiring on its own, and the repo-checkout
    # overlay (deploy/compose/runner.yml) targets backend/saq-* services this
    # stack does not define. Ship the all-in-one overlay verbatim; without it an
    # operator starting from the package alone cannot enable the Bundled Runner.
    overlay_source = _require_repo_file(
        repo_root / "deploy" / "compose" / _BUNDLED_OVERLAY_FILENAME,
        kind="Bundled Runner all-in-one overlay",
    )
    overlay_content = validate_runner_overlay(transform_runner_overlay_content(overlay_source.read_text(encoding="utf-8"), valid_tag))

    # Prepare file bytes map for tarball
    files_to_pack: dict[str, bytes] = {
        _COMPOSE_FILENAME: compose_transformed.encode("utf-8"),
        "docker-compose.yml": compose_transformed.encode("utf-8"),
        _BUNDLED_OVERLAY_FILENAME: overlay_content.encode("utf-8"),
        ".env.example": env_content.encode("utf-8"),
        "quickstart.md": quickstart_content.encode("utf-8"),
        "init-env.sh": _INIT_ENV_SH.encode("utf-8"),
        _COMPOSE_RESTORE_FILENAME: restore_helper.read_bytes(),
        _COMPOSE_ROLLBACK_FILENAME: rollback_helper.read_bytes(),
    }
    # These are meant to be executed by the operator, so they ship 0755;
    # everything else is read-only data.
    executable = frozenset({"init-env.sh", _COMPOSE_RESTORE_FILENAME, _COMPOSE_ROLLBACK_FILENAME})

    # Compute SHA256SUMS over the files
    sums_lines: list[str] = []
    for filename in sorted(files_to_pack.keys()):
        file_hash = hashlib.sha256(files_to_pack[filename]).hexdigest()
        sums_lines.append(f"{file_hash}  {filename}\n")
    sums_content = "".join(sums_lines).encode("utf-8")
    files_to_pack["SHA256SUMS"] = sums_content

    # Target output archive
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tarball_name = f"farna-control-{clean_version}-compose.tar.gz"
    tarball_path = out_dir / tarball_name

    # Create deterministic tar.gz
    with tarfile.open(tarball_path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for filename in sorted(files_to_pack.keys()):
            data = files_to_pack[filename]
            tarinfo = tarfile.TarInfo(name=filename)
            tarinfo.size = len(data)
            tarinfo.mtime = 0
            tarinfo.mode = 0o755 if filename in executable else 0o644
            tarinfo.uid = 0
            tarinfo.gid = 0
            tarinfo.uname = ""
            tarinfo.gname = ""
            tar.addfile(tarinfo, io.BytesIO(data))

    tarball_hash = hashlib.sha256(tarball_path.read_bytes()).hexdigest()
    print(f"Created {tarball_path} ({tarball_path.stat().st_size} bytes, sha256: {tarball_hash})")
    return tarball_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Package Farna Control docker-compose release bundle (FAR-2345)",
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Release version in X.Y.Z form (e.g. 0.4.0)",
    )
    parser.add_argument(
        "--tag",
        default=None,
        help="Immutable container image tag to hard-pin (defaults to v<VERSION>)",
    )
    parser.add_argument(
        "--output-dir",
        default=".",
        help="Directory to write the release tar.gz (default: current directory)",
    )
    parser.add_argument(
        "--compose-file",
        default=None,
        help=f"Path to source {_COMPOSE_FILENAME}",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Path to source .env.example",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        build_compose_release(
            version=args.version,
            tag=args.tag,
            output_dir=args.output_dir,
            compose_file=args.compose_file,
            env_file=args.env_file,
        )
        return 0
    except Exception as exc:
        print(f"Error packaging compose release: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
