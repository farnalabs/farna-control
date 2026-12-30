# Bundled Runner – operator guide

<!-- FAR-590, D4 of the Agent Execution Tiers plan (ADR 029). Audience:
     self-hosting operators enabling and running the Bundled Runner tier.
     Companion: docs/security/bundled-runner-trust-boundary.md (the threat
     model); docs/architecture.md (the Runtime Provider Hub section). -->

The Bundled Runner runs `sandbox_agent` nodes as hardened containers on YOUR
Docker engine, from a first-party pinned image, through a filtered Docker
endpoint. This guide covers enabling it, what runs where, and day-2
operations.

## 1. Prerequisites

- Docker engine reachable from the Farna Control backend and SAQ workers (the same
  host in the default compose; a remote engine works identically – see
  "Remote engine" below).
- The runner image available at the pinned digest (see §3). Releases publish
  it and bake the digest; to self-build, use `deploy/docker/runner-opencode.Dockerfile`.
- The digest-pinned `docker-socket-proxy` image the overlay starts (see §2 and
  "Air-gapped installation"). It is a separate image from the runner and must
  be pullable, or pre-loaded, on the engine.

## 2. Enable the overlay

```bash
docker compose -f docker-compose.yml -f deploy/compose/runner.yml --profile runner up -d
```

The overlay is OFF by default (the `runner` compose profile). Enabling it:

1. Adds `docker-socket-proxy` – the filtered Docker endpoint (socket mounted
   read-only, digest-pinned image, `restart: unless-stopped`, no host ports).
2. Sets `FARNA_CONTROL_DOCKER_HOST=tcp://docker-socket-proxy:2375` on `backend`,
   `saq-runner`, and `saq-system` (the documented 4-step endpoint chain:
   `FARNA_CONTROL_DOCKER_HOST` → `DOCKER_HOST` → local socket).
3. Declares + references the dedicated `modulo-runner-workspace` bridge
   network (compose does not create unreferenced networks under `--profile`,
   so the holder service must exist – phase-0 spike finding).
4. Starts the `egress-mediator` service on the backend image with the wrapper
   entrypoint (`python -m farna.core.egress_mediator_entrypoint`), deriving
   only the purpose-separated general-egress token key and stripping the master
   `FERNET_KEY` before execing the mediator.
5. Declares the private `farna-egress-control` network and the internal
   `farna-runner-mediated` network with explicit engine-side names. The mediator
   joins only those two; `backend`, `saq-runner` and `saq-system` join both the
   compose default network and `farna-egress-control` so they can probe the
   mediator. The mediator never joins the compose default network.
6. Sets `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER=http://backend:8000` on
   `backend`, `saq-runner` and `saq-system` (all-in-one:
   `http://farna-control:80`, through nginx) and
   `FARNA_CONTROL_EGRESS_BROKER_URL` on the mediator to the same origin.

**Docker endpoint env chain** (documented precedence everywhere the backend
touches Docker): constructor arg → `FARNA_CONTROL_DOCKER_HOST` → `DOCKER_HOST` →
local socket. The raw socket is an operator override – prefer the proxy.

**Registration matrix**: the Bundled Runner provider (`runner_docker`)
registers when a Docker endpoint (`FARNA_CONTROL_DOCKER_HOST` or `DOCKER_HOST`) is
set, the endpoint passes the FAR-1038 TLS gate, and the Docker provider module
imports (`aiodocker` installed). An unrelated `FARNA_CONTROL_RUNNER_*` variable (for example
`FARNA_CONTROL_RUNNER_MACHINE_ID`) does NOT register it (FAR-996). With no endpoint
set, it does not register – binding a profile to it then raises a typed
dispatch error naming `FARNA_CONTROL_DOCKER_HOST` (remediation copy), never a
silent fallback.

A **native launcher install** resolves this for you: at boot the launcher sets
`FARNA_CONTROL_DOCKER_HOST` from a discovered LOCAL endpoint (Docker Desktop's or
the system unix socket, a loopback TCP endpoint, the Windows named pipe, or a
local Docker context) before the API serves and before the SAQ workers spawn, so
the status page and dispatch use one resolved endpoint. The install itself is the
opt-in; the provider gate is unchanged. A REMOTE endpoint, or a Docker context
that resolves to a remote host, is never auto-established: set
`FARNA_CONTROL_DOCKER_HOST` explicitly (with TLS, per FAR-1038) or the Runners
page reports the engine as not available and the boot log names the remediation.

## 3. The runner image + digest pinning

The shipped profile pins
`ghcr.io/farnalabs/farna-control/runner-opencode@sha256:<digest>` (the
constant in `backend/src/farna/db/bundled_runner_template.py`; the compose
overlay's `bundled-runner` service builds the same Dockerfile for
self-builders):

```bash
docker compose -f deploy/compose/runner.yml --profile runner build bundled-runner
```

The runner Dockerfile installs `opencode-ai` with npm lifecycle scripts
**disabled**, then checks for and explicitly runs only that pinned package's
`postinstall.mjs`. This keeps arbitrary dependency lifecycle scripts disabled
while still installing the native Linux binary required by the image. The
package version is pinned by `OPENCODE_VERSION`; do not replace the explicit
postinstall with a wildcard or a general lifecycle-script enablement.

The same build pins Node `22.22.0` by official-tarball SHA-256 (x64 and arm64),
installs the remote-source-capable `farna-bootstrapper` from a SHA-256-pinned
source archive (built during the image build, then pruned to production
dependencies — no npm runs at container runtime), and installs the runner
bootstrap wrapper at `/usr/local/bin/farna-runner-wrapper`. The wrapper is the
only process that reads the isolated fetch environment; it verifies the staged
bundle digest, generates the harness profile into a run-scoped directory, and
starts the harness with the fetch-only variables removed. A BYO image without
the wrapper, bootstrapper or Node fails dispatch closed with
`bootstrap.runtime_missing`; run `/usr/local/bin/farna-runner-wrapper --preflight`
inside the image to inspect wrapper/bootstrapper version and supported targets.

At release time the digest is advanced automatically: `release-unified.yml`
builds and pushes `ghcr.io/farnalabs/farna-control/runner-opencode:<rc-tag>`
first, resolves its manifest digest, rewrites `BUNDLED_RUNNER_IMAGE_REF` in
the CI checkout to that digest **before** the all-in-one and backend images
are built, and runs `scripts/check_released_runner_image_ref.py` as a release
gate. The released image therefore bakes the real digest; the committed
default stays the all-zero placeholder and is never pushed back to `main`.
The gate refuses a placeholder digest, a mutable tag, or a reference that does
not name the runner-opencode repository.

Template-owned values are refreshed by the per-row "shipped template updated
- apply" action, never silently. The image reference is template-owned while it
is empty, still carries the release placeholder digest, or points at the
first-party runner repository (`BUNDLED_RUNNER_IMAGE_REPOSITORY`,
`ghcr.io/farnalabs/farna-control/runner-opencode`, or the legacy pre-rename
`modulo-runner:opencode` name) at any digest. In that state it reports drift
whenever the release constant advances, and apply writes the new digest – which
is what makes an upgrade from one release to the next work, not only the first
advance off the placeholder. Once you point the profile at any other
repository it is operator-owned: it survives untouched and is not reported as
drift.

**If your profile still points at an older first-party image.** A profile
seeded by an older build keeps that release's digest when a later release
advances the constant. Because it is still a first-party reference, the Runners
page reports the row as drifted ("shipped template updated - apply"); apply the
template to write the current release's digest. Until you do, a profile still
carrying the placeholder digest fails a dispatch loudly with a typed
`SandboxDispatchUnboundError` naming the placeholder digest instead of failing
later at container-create. To pin a different image yourself, self-build it
(`deploy/docker/runner-opencode.Dockerfile`), set its digest on the profile, and
it becomes operator-owned.

### Air-gapped installation

An air-gapped deployment must have the exact runner image available on the
Docker engine before it starts a `sandbox_agent` run. Pre-load an exported
image archive on that engine:

```bash
docker load --input runner-opencode.tar
```

For how already-configured cloud-backed instances behave while air-gap mode is on, see [Air-gap instance visibility](air-gap-instance-visibility.md).

Alternatively, copy the image into a registry reachable from the deployment
and set the environment profile's `image_ref` to that mirror repository at the
same immutable digest. A mirror reference is operator-owned, so the shipped
template does not overwrite it or report it as template drift. Keep the digest
unchanged when mirroring; changing the repository is acceptable, changing the
content under the digest is not.

The overlay also starts `docker-socket-proxy`, a separate digest-pinned image
from the runner:
`lscr.io/linuxserver/socket-proxy@sha256:cba12c42b1df30a6446856028f5ab726e9d8921f1ea74be509216c5e41357d42`
(`deploy/compose/runner.yml`). An air-gapped install must pre-load or mirror
that proxy image on the engine too, before enabling the overlay; otherwise the
filtered Docker endpoint cannot start and the backend and SAQ workers cannot
reach the Docker API.

The compose overlay's `bundled-runner` target is a build target, not an offline
image source. `deploy/docker/runner-opencode.Dockerfile` starts from the
pinned Debian base image and downloads these build inputs:

- Debian `apt` metadata and the packages `ca-certificates`, `curl`, `git`,
  `gnupg2`, `jq`, `openssh-client`, `procps`, `tini`, `unzip`, `vim-tiny`,
  `wget`, and `xz-utils`.
- The NodeSource signing key and the `https://deb.nodesource.com/node_22.x`
  Debian repository, followed by the `nodejs` package.
- The pinned `opencode-ai@${OPENCODE_VERSION}` npm package. npm lifecycle
  scripts are disabled during installation; the Dockerfile then runs that
  exact package's `postinstall.mjs` to install the native binary.

The Dockerfile itself does not make an offline build possible. A build in an
air-gapped environment needs an internal mirror or cache for the pinned base
image, Debian packages, NodeSource repository/key, and npm package and its
postinstall downloads. The simpler alternative is to build in a connected
build environment, export the resulting image, transfer it through the
approved channel, and load it with `docker load`. Do not treat the committed
all-zero release placeholder as a usable image digest: it is deliberately not
published and dispatch refuses it.

For an air-gapped profile, set the explicit no-egress policy on the environment
profile. Use the Edit form on the Runners page (Profiles tab), or call the
environment-profile update endpoint with the profile ID and this JSON field:

```http
PUT /api/v1/environment-profiles/{profile_id}
Content-Type: application/json

{"network_policy": "none"}
```

This updates the existing profile and provisions its workspaces with Docker
`--network=none` (loopback only). It is an explicit per-profile opt-in; the
default remains egress-permitted. The policy prevents workspace egress at
runtime, but it does not make image builds, image transfer, registry access, or
host operations offline. Plan those operations separately before enabling the
profile.

Digest ownership is part of the installation procedure. Keep the shipped
first-party digest only when the engine has that exact image. If you mirror or
self-build, record the resulting immutable digest in the profile and retain the
exported archive or mirror as the local source of truth.

Startup re-seeding never rewrites an existing profile row: if the org already
has a live profile for a registered provider, boot-time seeding leaves that
provider's row untouched, so re-seeding cannot advance a row's digest or policy.
Only the Runners page's per-row apply action
(`POST /api/v1/runners/profiles/{profile_id}/apply-template`, which runs
`apply_bundled_runner_template()`) updates a template-owned row, using that
row's own provider template (Docker or Kubernetes). It writes the shipped
first-party digest and refreshes that template's owned fields, including setting
`network_policy` back to `outbound`, so re-apply the no-egress policy after an
apply. An operator-owned mirror or self-built reference is left unchanged. Apply
only when you intend to accept a newly shipped first-party digest.

## 4. The seeded profiles

Seeding is provider-conditional. At org-creation (owned by the org's admin
account) the boot seed asks the shared runtime-provider registration gate which
providers this deployment actually registers, and seeds only for those:

- **"Bundled Runner (Docker)"** (`provider_type` `runner_docker`) when an
  explicit Docker endpoint (`FARNA_CONTROL_DOCKER_HOST` or `DOCKER_HOST`) is
  configured, passes the FAR-1038 TLS gate, and the Docker provider module
  imports (`aiodocker` installed).
- **"Kubernetes Runner"** (`provider_type` `kubernetes`) when
  `FARNA_CONTROL_KUBERNETES_ENABLED` is enabling, the `kubernetes-asyncio`
  SDK is importable, and the Kubernetes provider module imports.

E2B registers as the profile-less default route with no shipped profile. An
install with no registered runner provider (a default fresh install) seeds no
environment profile, and the skip warning names the missing configuration, TLS
remediation, unimportable provider dependency, or SDK. An E2B-only install
also seeds no environment profile (E2B needs no profile) and logs no skip
warning. The first tenant org is also re-seeded idempotently at API boot (an
install upgraded from a build that predates the hook gains the profile for its
registered providers). Re-seeding is
idempotent per provider and never rewrites an existing row. A template change –
including an advanced first-party image digest – surfaces as drift on any row
the template still owns (empty, the placeholder, or a first-party runner
reference at any digest) and is applied from the Runners page; a row the
operator has pointed at another repository is never touched.

Locked property: for `runner_docker`, **`persistence_policy` is `ephemeral`** –
the CRUD validator rejects `retained`/`cache` (dispatch re-checks); the
Kubernetes Runner template also ships `ephemeral`. Runner workspaces are
throwaway by design.

Template drift is computed live against each provider's own shipped constants
(template-owned fields and `config_json`); the Runners page (D5) surfaces
per-row "shipped template updated - apply". Only seeded runner rows participate
— every `runner_docker` row and the `kubernetes` row named "Kubernetes Runner";
an operator-created Kubernetes profile with another name keeps its own fields
and is never drift or apply material (and remains an unused-profile cleanup
candidate). The apply action resolves the row's own provider template and
refreshes that provider's template-owned fields
(`network_policy`, `persistence_policy` and the provider's shipped `config_json`
keys; never operator-owned name, description, capabilities or secret refs) and
rewrites the image reference only while the template still owns it (empty, the
placeholder, or a first-party runner reference at any digest). An operator-set
image reference in another repository survives and is not reported as drift.

## 5. What runs where (network shape)

- Backend + SAQ + proxy: the compose default network, plus `backend`,
  `saq-runner` and `saq-system` on the private `farna-egress-control` network
  so they can reach the mediator health endpoint.
- Egress mediator: only the dedicated `farna-egress-control` network (shared
  with the broker API) and the internal `farna-runner-mediated` network, never
  the compose default network (so it cannot reach the Docker proxy or data
  services).
- Workspaces: with mediation required (the default), broker-enabled jobs join
  ONLY the internal `farna-runner-mediated` network and can reach the outside
  only through the egress mediator. A custom workspace network is refused
  (`egress.workspace_network_unmediated`), and the container is inspected after
  create and destroyed if it has another network or a gateway
  (`egress.unmediated_path`). With `FARNA_CONTROL_EGRESS_MEDIATION=unmediated`
  the previous `modulo-runner-workspace` bridge route applies. A workspace never
  reaches the proxy or backend services directly (verified +
  docker-marked-asserted).
- **Who creates those networks.** It is not implicit, and the two install
  shapes differ. The compose overlay declares and references both:
  `farna-runner-mediated` (an internal bridge) and `modulo-runner-workspace`
  (the explicit unmediated bridge), each with an explicit engine-side name. A
  desktop/native launcher install owns its Docker engine directly, so the
  launcher ensures both at boot (FAR-3050, FAR-3369): it inspects the engine
  and creates each only when genuinely absent, and is a no-op when it already
  exists. The mediated network must be internal; a same-named non-internal
  network is reported `misconfigured` and is never accepted. The ensure never
  fails the launcher boot, so `farna-control doctor`'s `runner-network` check
  is the operator-facing verdict: a reachable engine with a missing workspace
  bridge, or a missing/non-internal mediated network, FAILS that check; a
  stopped/absent engine is reported as a warning naming why.
- **Mediated egress default.** The default
  `FARNA_CONTROL_EGRESS_MEDIATION=required` routes broker-enabled Docker jobs
  through the egress mediator: the job joins only the internal
  `farna-runner-mediated` network, receives `HTTP_PROXY`/`HTTPS_PROXY` carrying
  a per-run general-egress token, and the mediator applies the sealed policy
  (`selected` allowlist or `outbound`, with private and metadata addresses
  refused). A broker-enabled job fails closed with `egress.mediator_unavailable`
  when the mediator is missing or unhealthy; a custom profile
  `workspace_network` is refused with `egress.workspace_network_unmediated`.
  A node with `loop_intercept` enabled is refused at dispatch
  (`sandbox.tier_refused`) on a mediated Docker job because its host callback
  bridge is unreachable through the mediator; disable `loop_intercept` or use
  an unmediated tier.
- **Running the mediator.** On a single-host compose stack the runner overlay
  starts `egress-mediator` on the same release image, derives the
  purpose-separated general-egress token key from `FERNET_KEY` in its entrypoint
  wrapper (stripping `FERNET_KEY` before exec and never passing the model-egress
  token key), and creates the internal
  `farna-runner-mediated` network plus the private `farna-egress-control`
  network. The wrapper execs `python -m farna.core.egress_mediator`. The app
  and workers set the Docker-specific
  `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER=http://backend:8000` (repo checkout)
  or `http://farna-control:80` (all-in-one, through nginx; uvicorn's 8000 is
  loopback-only in that image); the mediator sets the global
  `FARNA_CONTROL_EGRESS_BROKER_URL` to the same origin and is attached to the
  private app-broker control network and the internal job network only (never
  the compose default network). The proxy and mediator publish
  no host ports. The native launcher starts the host-side mediator itself only
  when the internal network's bridge gateway is bindable on the host; Docker
  Desktop and remote engines report a VM-side gateway, so the launcher refuses
  and `farna-control doctor` fails the runner-network check until the mediator
  runs on that engine. The launcher sets the mediator URL and Docker broker
  origin for its API/workers/mediator children. Docker's embedded resolver can
  still forward external name lookups from the internal bridge to the host
  resolver; DNS lookup traffic is a known unmediated channel, not an approved
  payload path. Outside those shapes (for example a remote Docker engine) your
  deployment must run
  `python -m farna.core.egress_mediator_entrypoint` (listens on `:3128`, override the
  listen address with `FARNA_CONTROL_EGRESS_MEDIATOR_LISTEN_HOST`); it derives
  its token-signing key from `FERNET_KEY` and strips the master key before
  execing the mediator, on an engine that can reach
  the jobs and the broker origin, with the internal job network and a resolver
  entry for `egress-mediator` (or an explicit `FARNA_CONTROL_EGRESS_MEDIATOR_URL`).
  Make it reachable by the backend at `FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL`
  and by jobs at `FARNA_CONTROL_EGRESS_MEDIATOR_URL`. The mediator resolves the
  broker origin the job calls: `FARNA_CONTROL_EGRESS_BROKER_URL` first, then
  `FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER`, otherwise the shared
  `FARNA_CONTROL_PUBLIC_URL` fallback with a Docker loopback URL rewritten to
  `host.docker.internal:<port>`. Make sure the mediator can reach that exact
  plain-HTTP job-facing origin. It is the only private destination the mediator
  exempts, and only for `POST` requests under
  `/api/v1/egress/broker/<run_id>/proxy/` and the pinned
  `GET /api/v1/agent-versions/<uuid>/bundle` fetch; `CONNECT` to the broker
  origin and all other paths are refused. Its health endpoint is `/health`. To opt out
  deliberately, set `FARNA_CONTROL_EGRESS_MEDIATION=unmediated` (not a
  bounded-egress configuration).
- Per-profile opt-out on any tier: `network_policy: none` →
  `--network=none` (loopback only).
- For bounded egress on Kubernetes, the Kubernetes tier (T3) uses your own
  NetworkPolicy, RBAC and admission policy. Its kind conformance gate is green
  (FAR-1053) but does not exercise workload identity or NetworkPolicy
  enforcement, and the scheduled managed-cluster leg has not run yet
  (`docs/deployment/k8s-conformance-parity.md`). The managed-sandbox tier
  (T2a / E2B) accepts node-level `egress_policy: selected` + `egress_allowlist`
  and applies the in-sandbox fail-closed allowlist script
  (`build_egress_selected_script`) inside the E2B sandbox; Kubernetes and local
  runners refuse `selected`.
- Host-published ports (DB/Redis in the default compose) are reachable from
  egress-permitted workspaces – see the trust-boundary doc for the
  hardening criterion and operator mitigations.

### Where this tier sits (execution-tier model)

The execution tiers form a convenience↔control spectrum: Tiers 1–3 all run
the agent in a Farna Control-provisioned workspace, differing only in where the
compute lives; T4 swaps in the customer's agent image.

| Tier | Shape | Status |
| -- | -- | -- |
| **T1** Bundled Runner (self-hosted Docker) – this guide | simplest, self-contained; mediated egress through the deployment-run egress mediator by default, with explicit unmediated opt-out and the customer's cluster controls still available | shipped + hardened |
| **T2a** Managed sandbox (E2B, and the adapter pattern for Daytona et al.) | zero-setup external compute | E2B shipped |
| **T2b** Bundled Runner on rented compute (Hetzner/Ubicloud/any Docker host) | *not a new tier* – T1 on rented metal, works via `FARNA_CONTROL_DOCKER_HOST`; needs validation + docs, not an adapter | doc/validation |
| **T3** Farna Control runner on Kubernetes | **most recommended shape** – inherits the customer's RBAC (role-based access control), admission policy, NetworkPolicy and workload identity; bounded by *their* controls | shipped (FAR-1051); kind conformance gate green (FAR-1053) – workload identity / NetworkPolicy enforcement not exercised by the gate, managed leg pending |
| **T4** Bring-your-own agent image | Farna Control provisions the workspace, runs **the customer's** agent image; same machinery, different payload + result contract | to build, after T3 |
| **Dispatch** | govern an agent you already run – external CI triggers and customer-hosted agent endpoints | separate spike; connectors story, not a runner tier |

T1's bounded path is the mediated egress mediator (default required). For
bounded egress enforced by your own cluster controls choose T3 (the provider
ships on main, FAR-1051); on the managed-sandbox tier (T2a / E2B) node-level
`egress_policy: selected` is enforced in-sandbox by the fail-closed allowlist
script.

## 6. Reconciler (leak repair)

A system cron sweeps labelled workspace containers every 5 min:

- Machine-scoped by the deployment-identity label (`modulo.machine.id`, set
  from `FARNA_CONTROL_RUNNER_MACHINE_ID`, hostname fallback) – two deployments
  sharing one engine never destroy each other's workspaces. Set
  `FARNA_CONTROL_RUNNER_MACHINE_ID` when you run more than one deployment against
  a shared engine.
- Orphans (run no longer active) are destroyed after a 5-minute grace
  period; the destroy path re-checks run status first and aborts with
  `runner.reconciler.suspected_false_positive` if the run went active again.
- **Soak mode first**: `RUNNER_RECONCILER_DESTROY_ENABLED` defaults to
  `false` – orphans are logged loudly (`runner.reconciler.orphan_detected`)
  for at least one soak period before you flip it to `true` in production.
- Fail-safe: any cross-reference query error aborts the sweep, destroys
  nothing, and emits `runner.reconciler.sweep_aborted` (the SAQ cron retries
  with partial counts persisted).
- 24h max-lifetime backstop: a labelled container older than 24h is
  reclaimed regardless of run state (`runner.workspace.reclaimed_max_lifetime`).
- Liveness: `/healthz/ready` exposes the advisory `runner_workspace_reconcile`
  check from the shared sweep-stats key – a dead sweep degrades, never gates.

## 7. Verifying the install

1. Through-proxy sanity (any HTTP client inside the backend container):
   `GET http://docker-socket-proxy:2375/_ping` -> `OK`;
   `GET http://docker-socket-proxy:2375/networks` -> `403` (allowlist proof).
2. Run a `sandbox_agent` node on the seeded profile (llm mode with a stub
   model backend or script mode). Watch: workspace container appears on the
   internal mediated network (`farna-runner-mediated` by default) with the
   hardening config (read-only rootfs, dropped caps, uid 1001), live output
   streams mid-exec, output.json collected, container destroyed at teardown.
3. Kill the engine (or `docker kill` the workspace) mid-exec: the node fails
   RETRYABLE – never as a completed run with a fabricated zero exit.
4. Docker-marked acceptance suite (requires a live engine):
   `uv run pytest tests/docker -m docker -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings` from `backend/`
   (`FARNA_CONTROL_RUNNER_DIND_TESTS=1` adds the dind engine-kill strip, ~560 MB).
5. Native installs: `farna-control doctor` includes a `runner-network` check
   reporting whether `modulo-runner-workspace` exists AND whether
   `farna-runner-mediated` exists and reports `Internal: true` on the engine it
   is configured against. A reachable engine with the bridge missing or the
   mediated network missing/non-internal FAILS the check; a stopped or absent
   engine is a warning naming the reason. A misconfigured
   `FARNA_CONTROL_EGRESS_MEDIATION` / `FARNA_CONTROL_EGRESS_MEDIATED_NETWORK`
   value also fails the check rather than passing silently.

### Air-gapped verification checklist

Use these checks alongside steps 1-4. Skip any step whose tooling must pull an
image or reach a registry, and run the local substitutes below:

1. Confirm the image is present on the engine at the expected digest:
   `docker image inspect <repository>@sha256:<digest>` returns data and names
   the same digest you recorded on the profile. Use the loaded archive or the
   mirror reference, not the all-zero placeholder.
2. Start one `sandbox_agent` node on the air-gapped profile and confirm the
   workspace container is created from that image with the hardening config
   (read-only rootfs, dropped caps, uid 1001) and reaches a running state. The
   image must be present locally: on current releases the provider still
   attempts a best-effort image pull before container create, even when the
   image is already local, but an unreachable registry is tolerated and create
   proceeds from the local image. A missing local image fails at container
   create.
3. With `network_policy: none`, confirm the workspace starts with
   `--network=none` (`docker inspect` reports `"NetworkMode": "none"`),
   completes a script-mode node that needs no egress, and streams and collects
   output.json as usual.
4. Re-run original step 3 (kill mid-exec): the node still fails RETRYABLE on
   the air-gapped engine, with no fabricated zero exit.
5. Confirm the health probe reads the same pinned image as present (the
   Runners page strip shows healthy; see §10) so a missing local image is
   visible before a run is dispatched.

These steps show the runner works with a locally loaded image and no workspace
egress. They do not prove a deny-all-egress acceptance run. This document has
not been exercised against a full host-level firewall that denies every
outbound connection for the backend, workers, and engine; treat that as a
separate validation before you claim an air-gapped deployment is proven.

### Air-gap mode and retained E2B sandboxes

Air-gap mode refuses the E2B substrate at dispatch, so a new E2B sandbox cannot
be created while the mode is on. A sandbox that already exists (created before
the mode was enabled, or by a run in flight when the toggle flipped) is
**retained**. With the mode ON, the runner's **direct post-run probe seams**
(E2B log-tail and file read/write/stat/list, including the evidence-retention
reads they compose with) are **refused** with the typed
`AirGapProbeRefusedError` (stable code `sandbox.probe_refused`) before any
provider or SDK call is made. The same refusal guards the no-op evidence probe
(`run_evidence_probe` over `SandboxEvidenceProvider`, which reaches the sandbox
through `_e2b_run_command` / `_e2b_list_files` and `AsyncSandbox.connect`): it is
refused before it connects, then degrades to `unverifiable` (never a false
"no-op" flag) without touching the vendor.

The refusal names the operation, the retained sandbox reference and the
remediation.

Scope: this closes the E2B **read/probe** seams. It is not a claim that every
runner path to the vendor is closed. The watchdog's periodic drain/stat/list
probes call the same seams but catch and log the refusal at info level (they are
liveness probes, not enforcement), and dispatch teardown still contacts the
vendor to destroy the workspace and harvest the one-PR claim receipt. Those are
teardown/cleanup paths, not observation, and are unchanged here.

Consequence: **retained E2B sandboxes are not observable while air-gap mode is
on**: their log tail, files and post-run evidence cannot be read through the
probe seams. Destroy any retained E2B sandbox before you enable air-gap mode if
you need that evidence; turning the mode OFF restores the probes. A non-E2B
provider (Bundled Runner on Docker, or Kubernetes) runs inside your perimeter and
is unaffected either way.

## 8. Remote engine

Point `FARNA_CONTROL_DOCKER_HOST` at a remote engine's TCP endpoint and deploy the
same socket proxy in front of it (the overlay's proxy is host-agnostic).
Everything else – hardening, labels, reconciler scoping – behaves
identically; the reconciler's machine-identity label isolates multiple
deployments sharing one engine.

For the full rented-VM walkthrough (T2b) – including the engine-dependent
bridge-isolation verification step and its deferred-validation status – see
`docs/operations/bundled-runner-rented-compute.md`.

**FAR-1038: TLS is required for remote TCP endpoints.** A remote engine
endpoint without TLS is rejected at provider registration with an actionable
error. **Loopback** TCP endpoints (`tcp://localhost:2375`,
`tcp://127.0.0.1:2375`, `tcp://[::1]:2375`) are exempt because they do not
traverse a network – this is a legitimate, common configuration (Docker
Desktop, Docker-in-Docker, CI rigs). Local unix sockets and the shipped
compose-internal proxy (`tcp://docker-socket-proxy:2375`) are also exempt.
The `docker-socket-proxy` exemption is pinned to the shipped port `2375`;
the same hostname on any other port is treated as remote. The gate is
enforced for both Docker consumers – provider registration and the orphan
reconciler – so a rejected endpoint is rejected on every path.

### Loopback endpoints (no TLS needed)

These endpoints are treated as local because loopback does not traverse a
network:

| Endpoint | Notes |
|---|---|
| `tcp://localhost:2375` | Docker Desktop default, DinD, CI rigs |
| `tcp://127.0.0.1:2375` | Explicit IPv4 loopback |
| `tcp://[::1]:2375` | Explicit IPv6 loopback |

No TLS configuration is needed for these. `DOCKER_HOST=tcp://localhost:2375`
works out of the box.

### Escape hatch: `FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT`

For operators who need a non-loopback, non-TLS endpoint (e.g. a socket proxy
on a private bridge at a hostname other than `docker-socket-proxy`), set:

```bash
export FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT=1
```

This bypasses the TLS check but **logs a prominent warning** at provider
construction:

```
WARNING: INSECURE: Docker endpoint 'tcp://my-proxy:2375' accepted without TLS
(FARNA_CONTROL_DOCKER_ALLOW_INSECURE_ENDPOINT is set) - credentials will be
transmitted in cleartext
```

**Caveats:**
- All Docker API traffic (exec streams, inspect responses, env-injected
  credentials) is transmitted in cleartext over the network.
- This is appropriate only for endpoints on isolated private networks where
  sniffing risk is acceptable (e.g. a dedicated Docker bridge on a single
  host).
- For production remote engines, prefer TLS (mutual or server-only) over the
  escape hatch.

### TLS configuration

To configure TLS for a remote engine:

```bash
# 1. Generate or obtain client certificates
#    - ca.pem:   Certificate Authority that signed the engine's cert
#    - cert.pem: Client certificate (for mutual TLS)
#    - key.pem:  Client private key (for mutual TLS)

# 2. Place them in a directory
mkdir -p /etc/modulo/docker-certs
cp ca.pem cert.pem key.pem /etc/modulo/docker-certs/

# 3. Set environment variables (in your .env, docker-compose.yml, or systemd unit)
export DOCKER_TLS_VERIFY=1
export DOCKER_CERT_PATH=/etc/modulo/docker-certs
export FARNA_CONTROL_DOCKER_HOST=tcp://remote-engine-host:2376
```

**Server TLS** (one-way): only `ca.pem` is required in `DOCKER_CERT_PATH`.
The client verifies the engine's certificate but the engine does not
authenticate the client.

**Mutual TLS** (two-way): all three files (`ca.pem`, `cert.pem`,
`key.pem`) must be present. Both client and server authenticate – this is
the recommended configuration for production remote engines.

The Docker daemon must be configured with TLS enabled (`--tlsverify
--tlscacert=ca.pem --tlscert=server-cert.pem --tlskey=server-key.pem`)
and typically listens on port 2376 (TLS) instead of 2375 (plaintext).

## 9. Rollback

- Disable the tier: unset the `runner` profile (the overlay is opt-in) –
  bound profiles then raise the typed dispatch-unbound error (fail-closed,
  no silent activation).
- The overlay's services are stateless; removing them costs nothing.
- The backfilled profile rows are additive and survive a migration
  downgrade by design.
- One-way door: a GHCR-published image once pulled + pinned becomes the
  deployment's runner identity (see ADR 029's one-way door table).

## 10. Health probe (Runners page status strip)

A per-machine system cron (`runner_health_probe`, every 60s) probes the
engine THROUGH the same endpoint chain (`FARNA_CONTROL_DOCKER_HOST` →
`DOCKER_HOST` → local socket) and caches per-(org, machine) results in
the `runner_probe_cache` table: engine reachability, pinned-image
presence, and the engine's `/info` CPU/memory. **The Runners page reads
only this cache – it never probes the engine synchronously on the request
path.**

The probe's own liveness is observed like every other system cron:

- `/healthz/ready` carries the advisory `runner_health_probe` check
  (the `saq:cron:stats:runner_health_probe` outcome key) – a dead probe
  degrades, never gates; the per-machine FAR-538 cron heartbeat
  (`saq:cron:heartbeat:runner_health_probe`) also refreshes per tick.
- The probe prunes cache rows not refreshed within a 24h retention window
  (a decommissioned machine's corpse row cannot pin the strip to a
  permanent unknown); the read side bounds by the same window.

### Strip states – remediation

The persistent strip on the Runners page aggregates worst-of across the
org's machine rows:

| State | Meaning | Remediation |
|---|---|---|
| ✓ healthy | Engine reachable, pinned image present | – |
| ⚠ engine unreachable | The engine did not answer | Check `docker-socket-proxy` is running and `FARNA_CONTROL_DOCKER_HOST` resolves; the probe error text (scrubbed of any URL credentials) is shown inline |
| ⚠ image not pulled | A non-placeholder pinned digest has no image on the engine | Pull the pinned image on this machine (`deploy/docker/runner-opencode.Dockerfile`) or advance the digest (/§3) |
| stale | The cache is older than 2x the probe interval – the probe itself is suspended, the state is **never green** | Restart the SAQ system worker; the advisory `runner_health_probe` readiness check alerts too |

A healthy→unreachable transition emits a `runner_unavailable`
error-dashboard entry and an in-app notification (category `runner`)
linking to /admin/runners/concurrency; re-alerting requires a recovery in
between. A bounded aiodocker timeout (10s total / 5s connect) turns a hung
proxy into a recorded unreachable (a real alert) instead of a silent 120s
job timeout.

### Concurrency preflight

The Concurrency tab sizes the org's sandbox-concurrency cap against the
engine's reported `/info` resources (1.0 CPU / 1 GiB per container, worst
across machines): a cap whose `limit × 1 GiB` exceeds reported memory
surfaces `exceeds_mem` (analogous for CPU). `uncapped` = no cap set;
`unknown` = no recent probe result (no engine info cached yet).

## 12. OS-sandboxed local runner (no Docker engine)

A native install without a Docker engine can still dispatch a `sandbox_agent`
node on the **Local Runner (OS sandbox)** tier. It is OS-process isolation via
Microsoft Execution Containers (MXC, MIT, v1.0.0), with no VM or hypervisor.
Docker and E2B remain the recommended defaults for untrusted agent code; the
local OS sandbox exists for a Docker-less evaluation or workstation install.

### What it enforces and what it does not

- **Filesystem:** only the run directory (read-write), a private per-run
  control directory on host-backed runs (read-write, mode `0700`, outside the
  selected host folder), a temp directory (read-write), and any explicitly
  configured read-only tool paths are granted. A write outside those grants is
  denied by the OS. On an ephemeral run directory the control files live in the
  run directory as before; on a host-backed run the selected host folder is the
  code run directory (`/workspace` logical root and command cwd) and contains none
  of the control artefacts (prompt, input, output.json, agent.log, schemas,
  bridge/config or bootstrap files), which stay in the private control
  directory and are removed at teardown — the host folder is never deleted or
  recursively cleaned. Managed workspace-input destinations are canonicalised
  with the save-time rules (whitespace trimmed, relative destinations resolved
  under `/home/user`, dot segments normalised) before mapping, and references
  to a registered destination resolve after normalising the logical path.
  Reserved control artefact names (`prompt.md`, `input.json`, `output.json`,
  `agent.log`, `schemas`, `.farna`, `.git`, `.gitconfig`, `.git-policy`, `.ssh`,
  `agent_command.sh`, the loop-intercept bridge files and the runner-bundle
  manifest/command files) are rejected as workspace-input destinations, and the
  `/home/user` control mapping takes precedence over registered input roots, so
  a destination cannot shadow a control path. Inputs configured under
  `/home/user/...` are cloned under `/workspace/...` in the selected host folder
  and survive teardown there. A file created
  before the grant (for example the node's `prompt.md`) is readable inside
  the sandbox — proven against the real executor (FAR-3279).
- **Network:** **denied by default** via capability-based controls (an empty
  `processContainer.capabilities`, so no `internetClient`). A profile must set
  `network_policy: outbound` as an **explicit opt-in** to allow egress; a
  `none` (or unset) policy is denied and is a supported, dispatchable state.
  Policy `selected` (a selective allowlist) is **refused** on this tier, never
  silently dropped. Any unrecognised egress value fails closed.
- **Environment:** the child receives an explicit allowlist (PATH, HOME,
  TEMP/TMP, LANG, and on Windows `SYSTEMROOT`/`LOCALAPPDATA`). It never inherits
  `FERNET_KEY`, `SECRET_KEY`, `DATABASE_URL` or connector/model secrets. The
  executor process itself (including its discovery probe) gets the same
  scrubbed launcher environment.
- **Commands:** node_runner asks the provider how to wrap the command and where
  its log goes. The provider maps logical paths into the right grant: on an
  ephemeral run directory `/home/user/...` maps to the run directory; on a host-backed
  run directory `/home/user/...` (and the log file) maps to the private control
  directory and `/workspace/...` (plus relative paths / cwd) maps to the
  selected host folder. Agent-visible paths follow the same mapping on
  host-backed local runs: schema paths injected into the prompt, the runner
  manifest `prompt_path`, environment values and the command text (including
  the loop-intercept bridge and runner-bundle command files) carry the mapped
  host paths, and an `output.json` written at that mapped control path or
  relative to the run directory cwd lands in the private control directory and is
  read back from there. On a Docker host-backed run a cwd-relative
  `output.json` newly written under `/workspace` is likewise moved into
  `/home/user/output.json` after a command execution, leaving a pre-existing
  file or symlink untouched; the Docker file primitives (`read_file`,
  `write_file`, `list_files`, `get_info`) use a container-exec path that does
  not probe for or harvest `output.json`, so watchdog log reads cannot claim
  an in-progress output file. On a host-backed run managed workspace-input
  destinations under `/home/user/...` are canonicalised and cloned under
  `/workspace/...` in the selected host folder (surviving teardown there), and
  references to those registered destinations in the prompt, environment and
  command text map to the matching `/workspace/...` path; a destination-
  prefixed reference that normalises outside its destination (for example
  `/home/user/repo/../other.txt`) normalises and maps to the control path
  (`/home/user/other.txt`) on both runners. Ephemeral containers keep
  `/home/user/...` as the workspace root. The command runs in a shell the
  host actually ships: on Windows the mapped command line is passed directly to
  `cmd.exe /d /s /c` (no wrapper file is written anywhere — not in the
  agent-writable workspace, so there is no fixed path a pre-seeded reparse point
  can redirect and concurrent commands cannot collide); on POSIX `bash -c`
  (falling back to `/bin/sh -c`). **On Windows the node's `agent_command` must
  be platform-native** (`cmd.exe`/PowerShell syntax) — POSIX-shell-only
  commands and the Python-based loop-intercept bridge are not available on the
  Windows local runner.
- **Path confinement:** every file primitive and the command wrapper confines
  each logical path to its own root (the workspace or the private control
  directory): `..` traversal, absolute host paths and symlinks/junctions
  resolving outside that root are refused.
- **Not a VM boundary:** the agent shares the host kernel. Use Docker or E2B
  when the isolation requirement is a VM or a separate kernel.

### Platform prerequisites

| Host | Prerequisite / caveat |
|---|---|
| Windows 11 24H2 (build 26100) | Minimum. The executor selects the `appcontainer-dacl` tier. Run the **one-time, elevated** `wxc-host-prep prepare-system-drive` and `wxc-host-prep prepare-null-device` to grant system-drive metadata and the NUL device; without it, heavier child binaries (e.g. `python.exe`) can fail with `STATUS_DLL_INIT_FAILED`. `cmd.exe` runs without it. Never run host-prep automatically. |
| Linux | Unprivileged user namespaces (Bubblewrap). Ubuntu 24.04 restricts them via an AppArmor profile that must be relaxed for the executor. |
| macOS | Seatbelt only (macOS 15+). |

### Executor resolution and fail-closed behaviour

The executor is resolved in this order (shared with the packaging work):
`FARNA_CONTROL_MXC_EXECUTOR` → `<install_root>/mxc/<platform binary>` → `PATH`,
where the platform binary is `wxc-exec.exe` (Windows), `lxc-exec` (Linux) or
`mxc-exec-mac` (macOS). A `local` profile must declare
`config_json.sandbox.engine = "mxc"`; a profile without one cannot be created
or saved. At dispatch the executor is discovered using the CLI its pinned
platform binary actually implements: Windows `wxc-exec --probe` (AppContainer
capability JSON), Linux `lxc-exec --available-backends` (JSON array, requiring
a `bubblewrap` backend) plus a trivial sandboxed execution probe through
`--config`, and macOS `mxc-exec-mac` (which has no probe flag) a trivial
sandboxed execution probe through `--config`. Support is never claimed from a
flag the binary rejects; if the executor is missing or any probe fails the run
**fails closed** with a typed error naming the binary and the remediation
(`SandboxDispatchUnboundError`). There is no unsandboxed fallback.
`farna-control doctor` and the Runners status route both consume the same
shared local-runner status vocabulary: **available** (the current executor's
real platform probe succeeded, within the discovery TTL), **executor missing**,
or **executor unusable**. The Runners status carries an
`execution_path` derived from that status so the UI distinguishes a proven
local sandbox from an executor that failed its probe ("unproven") and from "no
execution path at all"; availability/proven is never reported without a
successful probe of the current executor (resolved path + mtime + size).

The pinned MXC executor is packaged into the native Linux, macOS and Windows
bundles at `<install_root>/mxc/` (see `deploy/mxc/README.md`); this tier never
downloads the executor at runtime. The Windows `wxc-host-prep.exe
prepare-system-drive` / `prepare-null-device` step remains a manual elevated
action, never run silently by the per-user installer.
